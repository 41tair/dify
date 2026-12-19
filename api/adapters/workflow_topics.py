from __future__ import annotations

import json
import time
from collections.abc import Callable, Generator, Iterable

from enums.app import AppMode
from extensions.ext_redis import get_pubsub_broadcast_channel
from libs.broadcast_channel.channel import Subscription, SupportsPreparedSubscription, Topic
from libs.broadcast_channel.exc import SubscriptionClosedError
from runtime_contracts.generation_events import StreamEvent, StreamTopicEvent

# Internal transport signal, consumed before decoding public stream events.
STREAM_COMPLETE_SIGNAL = b"__dify_app_stream_complete__"


def stream_topic_events(
    *,
    subscription: Subscription,
    idle_timeout: float,
    ping_interval: float | None = None,
    on_subscribe: Callable[[], None] | None = None,
    terminal_events: Iterable[str | StreamEvent] | None = None,
) -> Generator[StreamTopicEvent | str]:
    """Yield JSON topic events until a terminal event, transport completion, closure, or idle timeout.

    The subscription must deliver JSON payloads or ``STREAM_COMPLETE_SIGNAL`` in publish order.
    Object payloads are decoded into ``StreamTopicEvent`` once here, so callers read the event
    keywords without re-checking the decoded shape; a payload that is not an object is yielded
    unchanged, because publishers forward plain stream strings as JSON strings too.
    The completion signal closes the subscription without becoming a public event, regardless
    of the selected terminal events. Invalid JSON and subscription errors other than closure
    propagate to the caller; an entered subscription is closed on exit.
    """
    # send a PING event immediately to prevent the connection staying in pending state for a long time.
    #
    # This simplify the debugging process as the DevTools in Chrome does not
    # provide complete curl command for pending connections.
    yield StreamEvent.PING.value

    terminal_values = _normalize_terminal_events(terminal_events)
    last_msg_time = time.time()
    last_ping_time = last_msg_time
    with subscription as sub:
        # on_subscribe fires only after the Redis subscription is active.
        # This is used to gate task start and reduce pub/sub race for the first event.
        if on_subscribe is not None:
            on_subscribe()
        while True:
            try:
                msg = sub.receive(timeout=1)
            except SubscriptionClosedError:
                return
            if msg is None:
                current_time = time.time()
                if current_time - last_msg_time > idle_timeout:
                    return
                if ping_interval is not None and current_time - last_ping_time >= ping_interval:
                    yield StreamEvent.PING.value
                    last_ping_time = current_time
            elif msg == STREAM_COMPLETE_SIGNAL:
                return
            else:
                last_msg_time = time.time()
                last_ping_time = last_msg_time
                decoded = json.loads(msg)
                if isinstance(decoded, dict):
                    event: StreamTopicEvent = StreamTopicEvent(**decoded)
                    yield event
                    if event.get("event") in terminal_values:
                        return
                else:
                    yield decoded


def _normalize_terminal_events(terminal_events: Iterable[str | StreamEvent] | None) -> set[str]:
    if terminal_events is None:
        return {StreamEvent.WORKFLOW_FINISHED.value, StreamEvent.WORKFLOW_PAUSED.value}
    values: set[str] = set()
    for item in terminal_events:
        if isinstance(item, StreamEvent):
            values.add(item.value)
        else:
            values.add(str(item))
    return values


class WorkflowTopics:
    """Use the publishing channel key and prepare a reconnect subscription before iteration."""

    @staticmethod
    def _make_channel_key(app_mode: AppMode, workflow_run_id: str) -> str:
        return f"channel:{app_mode}:{workflow_run_id}"

    @classmethod
    def get_response_topic(cls, app_mode: AppMode, workflow_run_id: str) -> Topic:
        """Use one channel key for publishers, initial generation, cancellation and replay of the same run."""
        key = cls._make_channel_key(app_mode, workflow_run_id)
        return get_pubsub_broadcast_channel().topic(key)

    @classmethod
    def retrieve_events(
        cls,
        app_mode: AppMode,
        workflow_run_id: str,
        idle_timeout: float | None = None,
        ping_interval: float | None = 10.0,
        on_subscribe: Callable[[], None] | None = None,
        terminal_events: Iterable[str | StreamEvent] | None = None,
    ) -> Generator[StreamTopicEvent | str]:
        """Prepare the subscription before dispatch, propagating setup failures without starting a task.

        An unspecified idle timeout keeps the five-minute limit for both surfaces.
        Reconnects send periodic heartbeats. Initial generation passes None to emit only the opening ping.
        """
        topic = cls.get_response_topic(app_mode, workflow_run_id)
        subscriber = topic.as_subscriber()
        subscription = (
            subscriber.prepare_subscription()
            if isinstance(subscriber, SupportsPreparedSubscription)
            else subscriber.subscribe()
        )
        return stream_topic_events(
            subscription=subscription,
            idle_timeout=300 if idle_timeout is None else idle_timeout,
            ping_interval=ping_interval,
            on_subscribe=on_subscribe,
            terminal_events=terminal_events,
        )
