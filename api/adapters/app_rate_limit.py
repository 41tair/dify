import logging
import time
import uuid
from collections.abc import Callable, Iterator, Mapping
from datetime import timedelta
from typing import Any

from configs import dify_config
from domain.model_runtime.errors import AppInvokeQuotaExceededError, AppInvokeQuotaWaitTimeoutError
from extensions.ext_redis import redis_client
from libs.generation_stream import RateLimitGenerator
from services.app.generation_limits import active_request_limit

logger = logging.getLogger(__name__)


# Check and claim in one operation so parallel workers cannot both take the last slot.
_CLAIM_SLOT = """
if redis.call('HLEN', KEYS[1]) >= tonumber(ARGV[1]) then
    return 0
end
redis.call('HSET', KEYS[1], ARGV[2], ARGV[3])
return 1
"""


def configured_request_limit(app_limit: int | None) -> int:
    """Use the deployment default and cap for interactive, Builder and evaluation runs alike."""
    return active_request_limit(
        app_limit, default=dify_config.APP_DEFAULT_ACTIVE_REQUESTS, maximum=dify_config.APP_MAX_ACTIVE_REQUESTS
    )


class RateLimit:
    _MAX_ACTIVE_REQUESTS_KEY = "dify:rate_limit:{}:max_active_requests"
    _ACTIVE_REQUESTS_KEY = "dify:rate_limit:{}:active_requests"
    _UNLIMITED_REQUEST_ID = "unlimited_request_id"
    _REQUEST_MAX_ALIVE_TIME = 10 * 60  # 10 minutes
    _ACTIVE_REQUESTS_COUNT_FLUSH_INTERVAL = 5 * 60  # recalculate request_count from request_detail every 5 minutes
    _instance_dict: dict[str, "RateLimit"] = {}
    max_active_requests: int

    def __new__(cls, client_id: str, max_active_requests: int):
        if client_id not in cls._instance_dict:
            instance = super().__new__(cls)
            cls._instance_dict[client_id] = instance
        return cls._instance_dict[client_id]

    def __init__(self, client_id: str, max_active_requests: int):
        flush_cache = hasattr(self, "max_active_requests") and self.max_active_requests != max_active_requests
        self.max_active_requests = max_active_requests
        # Only flush here if this instance has already been fully initialized,
        # i.e. the Redis key attributes exist. Otherwise, rely on the flush at
        # the end of initialization below.
        if flush_cache and hasattr(self, "active_requests_key") and hasattr(self, "max_active_requests_key"):
            self.flush_cache(use_local_value=True)
        # must be called after max_active_requests is set
        if self.disabled():
            return
        if hasattr(self, "initialized"):
            return
        self.initialized = True
        self.client_id = client_id
        self.active_requests_key = self._ACTIVE_REQUESTS_KEY.format(client_id)
        self.max_active_requests_key = self._MAX_ACTIVE_REQUESTS_KEY.format(client_id)
        self.last_recalculate_time = float("-inf")
        self.flush_cache(use_local_value=True)

    def flush_cache(self, use_local_value=False):
        self.last_recalculate_time = time.time()
        # flush max active requests
        if use_local_value or not redis_client.exists(self.max_active_requests_key):
            redis_client.setex(self.max_active_requests_key, timedelta(days=1), self.max_active_requests)
        else:
            self.max_active_requests = int(redis_client.get(self.max_active_requests_key).decode("utf-8"))
            redis_client.expire(self.max_active_requests_key, timedelta(days=1))
        if self.disabled():
            return
        # flush max active requests (in-transit request list)
        if not redis_client.exists(self.active_requests_key):
            return
        request_details = redis_client.hgetall(self.active_requests_key)
        redis_client.expire(self.active_requests_key, timedelta(days=1))
        timeout_requests = [
            k
            for k, v in request_details.items()
            if time.time() - float(v.decode("utf-8")) > RateLimit._REQUEST_MAX_ALIVE_TIME
        ]
        if timeout_requests:
            redis_client.hdel(self.active_requests_key, *timeout_requests)

    def enter(self, request_id: str | None = None) -> str:
        if self.disabled():
            return RateLimit._UNLIMITED_REQUEST_ID
        if time.time() - self.last_recalculate_time > RateLimit._ACTIVE_REQUESTS_COUNT_FLUSH_INTERVAL:
            self.flush_cache()
        if not request_id:
            request_id = RateLimit.gen_request_key()

        claim = redis_client.register_script(_CLAIM_SLOT)
        acquired = claim(keys=[self.active_requests_key], args=[self.max_active_requests, request_id, str(time.time())])
        if not acquired:
            raise AppInvokeQuotaExceededError(
                f"Too many requests. Please try again later. The current maximum concurrent requests allowed "
                f"for {self.client_id} is {self.max_active_requests}."
            )
        return request_id

    def enter_with_wait(
        self,
        *,
        request_id: str | None = None,
        timeout_seconds: float,
        cancellation_check: Callable[[], None] | None = None,
        poll_interval_seconds: float = 0.5,
    ) -> str:
        """Wait for and acquire one app concurrency slot.

        Precondition: ``timeout_seconds`` is positive and ``poll_interval_seconds``
        is positive. ``cancellation_check`` may raise to interrupt the wait.
        Postcondition: success returns an entered request ID that the caller must
        release with :meth:`exit`; cancellation and timeout acquire no slot.
        """
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be greater than 0")
        if poll_interval_seconds <= 0:
            raise ValueError("poll_interval_seconds must be greater than 0")

        deadline = time.monotonic() + timeout_seconds
        while True:
            if cancellation_check is not None:
                cancellation_check()
            try:
                return self.enter(request_id)
            except AppInvokeQuotaExceededError as error:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise AppInvokeQuotaWaitTimeoutError(
                        f"Timed out waiting for an app concurrency slot for {self.client_id}."
                    ) from error
                time.sleep(min(poll_interval_seconds, remaining))

    def exit(self, request_id: str):
        if request_id == RateLimit._UNLIMITED_REQUEST_ID:
            return
        redis_client.hdel(self.active_requests_key, request_id)

    def disabled(self):
        return self.max_active_requests <= 0

    @staticmethod
    def gen_request_key() -> str:
        return str(uuid.uuid4())

    def generate(self, generator: Iterator[str] | Mapping[str, Any], request_id: str):
        if isinstance(generator, Mapping):
            return generator
        else:
            return RateLimitGenerator(
                rate_limit=self,
                generator=generator,
                request_id=request_id,
            )
