import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from unittest.mock import patch

import pytest

from adapters.app_rate_limit import RateLimit
from domain.model_runtime.errors import AppInvokeQuotaExceededError, AppInvokeQuotaWaitTimeoutError
from libs.generation_stream import RateLimitGenerator


class TestRateLimit:
    """Core rate limiting functionality tests."""

    def test_should_return_same_instance_for_same_client_id(self, redis_patch):
        """Test singleton behavior for same client ID."""
        redis_patch.configure_mock(
            **{
                "exists.return_value": False,
                "setex.return_value": True,
            }
        )

        rate_limit1 = RateLimit("client1", 5)
        rate_limit2 = RateLimit("client1", 10)  # Second instance with different limit

        assert rate_limit1 is rate_limit2
        # Current implementation: last constructor call overwrites max_active_requests
        # This reflects the actual behavior where __init__ always sets max_active_requests
        assert rate_limit1.max_active_requests == 10

    def test_should_create_different_instances_for_different_client_ids(self, redis_patch):
        """Test different instances for different client IDs."""
        redis_patch.configure_mock(
            **{
                "exists.return_value": False,
                "setex.return_value": True,
            }
        )

        rate_limit1 = RateLimit("client1", 5)
        rate_limit2 = RateLimit("client2", 10)

        assert rate_limit1 is not rate_limit2
        assert rate_limit1.client_id == "client1"
        assert rate_limit2.client_id == "client2"

    def test_should_initialize_with_valid_parameters(self, redis_patch):
        """Test normal initialization."""
        redis_patch.configure_mock(
            **{
                "exists.return_value": False,
                "setex.return_value": True,
            }
        )

        rate_limit = RateLimit("test_client", 5)

        assert rate_limit.client_id == "test_client"
        assert rate_limit.max_active_requests == 5
        assert hasattr(rate_limit, "initialized")
        redis_patch.setex.assert_called_once()

    def test_should_skip_initialization_if_disabled(self):
        """Test no initialization when rate limiting is disabled."""
        rate_limit = RateLimit("test_client", 0)

        assert rate_limit.disabled()
        assert not hasattr(rate_limit, "initialized")

    def test_should_flush_cache_when_reinitializing_existing_instance(self, redis_patch):
        """Test existing instance refreshes Redis cache on reinitialization."""
        redis_patch.configure_mock(
            **{
                "exists.return_value": False,
                "setex.return_value": True,
            }
        )

        RateLimit("client1", 5)
        redis_patch.reset_mock()

        RateLimit("client1", 10)

        redis_patch.setex.assert_called_once_with(
            "dify:rate_limit:client1:max_active_requests",
            timedelta(days=1),
            10,
        )

    def test_should_reinitialize_after_being_disabled(self, redis_patch):
        """Test disabled instance can be reinitialized and writes max_active_requests to Redis."""
        redis_patch.configure_mock(
            **{
                "exists.return_value": False,
                "setex.return_value": True,
            }
        )

        # First construct with max_active_requests = 0 (disabled), which should skip initialization.
        RateLimit("client1", 0)

        # Redis should not have been written to during disabled initialization.
        redis_patch.setex.assert_not_called()
        redis_patch.reset_mock()

        # Reinitialize with a positive max_active_requests value; this should not raise
        # and must write the max_active_requests key to Redis.
        RateLimit("client1", 10)

        redis_patch.setex.assert_called_once_with(
            "dify:rate_limit:client1:max_active_requests",
            timedelta(days=1),
            10,
        )

    def test_should_be_disabled_when_max_requests_is_zero_or_negative(self):
        """Test disabled state for zero or negative limits."""
        rate_limit_zero = RateLimit("client1", 0)
        rate_limit_negative = RateLimit("client2", -5)

        assert rate_limit_zero.disabled()
        assert rate_limit_negative.disabled()

    def test_should_set_redis_keys_on_first_flush(self, redis_patch):
        """Test Redis keys are set correctly on initial flush."""
        redis_patch.configure_mock(
            **{
                "exists.return_value": False,
                "setex.return_value": True,
            }
        )

        RateLimit("test_client", 5)

        expected_max_key = "dify:rate_limit:test_client:max_active_requests"
        redis_patch.setex.assert_called_with(expected_max_key, timedelta(days=1), 5)

    def test_should_sync_max_requests_from_redis_on_subsequent_flush(self, redis_patch):
        """Test max requests syncs from Redis when key exists."""
        redis_patch.configure_mock(
            **{
                "exists.return_value": True,
                "get.return_value": b"10",
                "expire.return_value": True,
            }
        )

        rate_limit = RateLimit("test_client", 5)
        rate_limit.flush_cache()

        assert rate_limit.max_active_requests == 10

    @patch("time.time")
    def test_should_clean_timeout_requests_from_active_list(self, mock_time, redis_patch):
        """Test cleanup of timed-out requests."""
        current_time = 1000.0
        mock_time.return_value = current_time

        # Setup mock Redis with timed-out requests
        timeout_requests = {
            b"req1": str(current_time - 700).encode(),  # 700 seconds ago (timeout)
            b"req2": str(current_time - 100).encode(),  # 100 seconds ago (active)
        }

        redis_patch.configure_mock(
            **{
                "exists.return_value": True,
                "get.return_value": b"5",
                "expire.return_value": True,
                "hgetall.return_value": timeout_requests,
                "hdel.return_value": 1,
            }
        )

        rate_limit = RateLimit("test_client", 5)
        redis_patch.reset_mock()  # Reset to avoid counting initialization calls
        rate_limit.flush_cache()

        # Verify timeout request was cleaned up
        redis_patch.hdel.assert_called_once()
        call_args = redis_patch.hdel.call_args[0]
        assert call_args[0] == "dify:rate_limit:test_client:active_requests"
        assert b"req1" in call_args  # Timeout request should be removed
        assert b"req2" not in call_args  # Active request should remain


class TestRateLimitEnterExit:
    """Rate limiting enter/exit logic tests."""

    @pytest.mark.parametrize("requested", [None, "custom_request_123"])
    def test_single_claim_uses_provided_or_generated_id(self, redis_patch, requested: str | None) -> None:
        redis_patch.exists.return_value = False
        claim = redis_patch.register_script.return_value
        claim.return_value = 1
        rate_limit = RateLimit("test_client", 5)
        with patch("adapters.app_rate_limit.time.time", return_value=123.0):
            request_id = rate_limit.enter(requested)

        if requested is None:
            assert len(request_id) == 36
        else:
            assert request_id == requested
        claim.assert_called_once_with(
            keys=["dify:rate_limit:test_client:active_requests"], args=[5, request_id, "123.0"]
        )
        redis_patch.hlen.assert_not_called()
        redis_patch.hset.assert_not_called()

    def test_should_remove_request_on_exit(self, redis_patch):
        """Test request removal on exit."""
        redis_patch.configure_mock(
            **{
                "hdel.return_value": 1,
            }
        )

        rate_limit = RateLimit("test_client", 5)
        rate_limit.exit("test_request_id")

        redis_patch.hdel.assert_called_once_with("dify:rate_limit:test_client:active_requests", "test_request_id")

    def test_should_raise_quota_exceeded_when_at_limit(self, redis_patch):
        redis_patch.exists.return_value = False
        redis_patch.register_script.return_value.return_value = 0
        rate_limit = RateLimit("test_client", 5)
        with pytest.raises(AppInvokeQuotaExceededError, match="Too many requests.*test_client"):
            rate_limit.enter()

    def test_should_allow_request_after_previous_exit(self, redis_patch):
        rate_limit = RateLimit("test_client", 1)
        first = rate_limit.enter()
        rate_limit.exit(first)
        assert rate_limit.enter() != first
        redis_patch.hdel.assert_called_once_with(rate_limit.active_requests_key, first)

    @patch("time.time")
    def test_should_flush_cache_when_interval_exceeded(self, mock_time, redis_patch):
        """Test cache flush when time interval exceeded."""
        redis_patch.configure_mock(
            **{
                "exists.return_value": False,
                "setex.return_value": True,
            }
        )

        mock_time.return_value = 1000.0
        rate_limit = RateLimit("test_client", 5)

        # Advance time beyond flush interval
        mock_time.return_value = 1400.0  # 400 seconds later
        redis_patch.reset_mock()

        rate_limit.enter()

        # Should have called setex again due to cache flush
        redis_patch.setex.assert_called()

    def test_should_return_unlimited_id_when_disabled(self):
        """Test unlimited ID return when rate limiting disabled."""
        rate_limit = RateLimit("test_client", 0)
        request_id = rate_limit.enter()

        assert request_id == RateLimit._UNLIMITED_REQUEST_ID

    def test_should_ignore_exit_for_unlimited_requests(self, redis_patch):
        """Test ignoring exit for unlimited requests."""
        rate_limit = RateLimit("test_client", 0)
        rate_limit.exit(RateLimit._UNLIMITED_REQUEST_ID)

        redis_patch.hdel.assert_not_called()

    def test_enter_with_wait_retries_until_a_slot_is_available(
        self, redis_patch, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        redis_patch.configure_mock(
            **{
                "exists.return_value": False,
                "setex.return_value": True,
                "register_script.return_value.side_effect": [0, 0, 1],
            }
        )
        sleeps: list[float] = []
        monkeypatch.setattr("adapters.app_rate_limit.time.sleep", sleeps.append)
        rate_limit = RateLimit("waiting-client", 1)

        request_id = rate_limit.enter_with_wait(
            request_id="evaluation-request",
            timeout_seconds=5,
            poll_interval_seconds=0.25,
        )

        assert request_id == "evaluation-request"
        assert sleeps == [0.25, 0.25]
        assert redis_patch.register_script.return_value.call_count == 3

    def test_enter_with_wait_raises_after_the_deadline(self, redis_patch, monkeypatch: pytest.MonkeyPatch) -> None:
        redis_patch.configure_mock(
            **{
                "exists.return_value": False,
                "setex.return_value": True,
                "register_script.return_value.return_value": 0,
            }
        )
        monotonic_values = iter([10.0, 11.0])
        monkeypatch.setattr(
            "adapters.app_rate_limit.time.monotonic",
            lambda: next(monotonic_values),
        )
        rate_limit = RateLimit("timed-out-client", 1)

        with pytest.raises(AppInvokeQuotaWaitTimeoutError, match="timed-out-client"):
            rate_limit.enter_with_wait(timeout_seconds=0.5)

        redis_patch.register_script.return_value.assert_called_once()

    def test_enter_with_wait_observes_cancellation_before_acquiring(self, redis_patch) -> None:
        redis_patch.configure_mock(
            **{
                "exists.return_value": False,
                "setex.return_value": True,
            }
        )
        rate_limit = RateLimit("cancelled-client", 1)

        def cancel() -> None:
            raise RuntimeError("evaluation cancelled")

        with pytest.raises(RuntimeError, match="evaluation cancelled"):
            rate_limit.enter_with_wait(timeout_seconds=5, cancellation_check=cancel)

        redis_patch.register_script.assert_not_called()

    @pytest.mark.parametrize(
        ("kwargs", "expected_message"),
        [
            ({"timeout_seconds": 0}, "timeout_seconds must be greater than 0"),
            (
                {"timeout_seconds": 1, "poll_interval_seconds": 0},
                "poll_interval_seconds must be greater than 0",
            ),
        ],
    )
    def test_enter_with_wait_rejects_nonpositive_intervals(
        self,
        kwargs: dict[str, float],
        expected_message: str,
    ) -> None:
        rate_limit = RateLimit(f"invalid-wait-{expected_message}", 0)

        with pytest.raises(ValueError, match=expected_message):
            rate_limit.enter_with_wait(
                timeout_seconds=kwargs["timeout_seconds"],
                poll_interval_seconds=kwargs.get("poll_interval_seconds", 0.5),
            )


class TestRateLimitGenerator:
    """Rate limit generator wrapper tests."""

    def test_should_wrap_generator_and_iterate_normally(self, redis_patch, sample_generator):
        """Test normal generator iteration with rate limit wrapper."""
        redis_patch.configure_mock(
            **{
                "exists.return_value": False,
                "setex.return_value": True,
                "hdel.return_value": 1,
            }
        )

        rate_limit = RateLimit("test_client", 5)
        generator = sample_generator()
        request_id = "test_request"

        wrapped_gen = rate_limit.generate(generator, request_id)
        result = list(wrapped_gen)

        assert result == ["item1", "item2", "item3"]
        redis_patch.hdel.assert_called_once_with("dify:rate_limit:test_client:active_requests", request_id)

    def test_should_handle_mapping_input_directly(self, sample_mapping):
        """Test direct return of mapping input."""
        rate_limit = RateLimit("test_client", 0)  # Disabled
        result = rate_limit.generate(sample_mapping, "test_request")

        assert result is sample_mapping

    def test_should_cleanup_on_exception_during_iteration(self, redis_patch, sample_generator):
        """Test cleanup when exception occurs during iteration."""
        redis_patch.configure_mock(
            **{
                "exists.return_value": False,
                "setex.return_value": True,
                "hdel.return_value": 1,
            }
        )

        rate_limit = RateLimit("test_client", 5)
        generator = sample_generator(raise_error=True)
        request_id = "test_request"

        wrapped_gen = rate_limit.generate(generator, request_id)

        with pytest.raises(ValueError, match="Test error"):
            list(wrapped_gen)

        redis_patch.hdel.assert_called_once_with("dify:rate_limit:test_client:active_requests", request_id)

    def test_should_cleanup_on_explicit_close(self, redis_patch, sample_generator):
        """Test cleanup on explicit generator close."""
        redis_patch.configure_mock(
            **{
                "exists.return_value": False,
                "setex.return_value": True,
                "hdel.return_value": 1,
            }
        )

        rate_limit = RateLimit("test_client", 5)
        generator = sample_generator()
        request_id = "test_request"

        wrapped_gen = rate_limit.generate(generator, request_id)
        assert isinstance(wrapped_gen, RateLimitGenerator)
        wrapped_gen.close()

        redis_patch.hdel.assert_called_once()

    def test_should_handle_generator_without_close_method(self, redis_patch):
        """Test handling generator without close method."""
        redis_patch.configure_mock(
            **{
                "exists.return_value": False,
                "setex.return_value": True,
                "hdel.return_value": 1,
            }
        )

        # Create a generator-like object without close method
        class SimpleGenerator:
            def __init__(self):
                self.items = ["test"]
                self.index = 0

            def __iter__(self):
                return self

            def __next__(self):
                if self.index >= len(self.items):
                    raise StopIteration
                item = self.items[self.index]
                self.index += 1
                return item

        rate_limit = RateLimit("test_client", 5)
        generator = SimpleGenerator()

        wrapped_gen = rate_limit.generate(generator, "test_request")
        assert isinstance(wrapped_gen, RateLimitGenerator)
        wrapped_gen.close()  # Should not raise error

        redis_patch.hdel.assert_called_once()

    def test_should_prevent_iteration_after_close(self, redis_patch, sample_generator):
        """Test StopIteration after generator is closed."""
        redis_patch.configure_mock(
            **{
                "exists.return_value": False,
                "setex.return_value": True,
                "hdel.return_value": 1,
            }
        )

        rate_limit = RateLimit("test_client", 5)
        generator = sample_generator()

        wrapped_gen = rate_limit.generate(generator, "test_request")
        assert isinstance(wrapped_gen, RateLimitGenerator)
        wrapped_gen.close()

        with pytest.raises(StopIteration):
            next(wrapped_gen)


class TestRateLimitConcurrency:
    """Concurrent access safety tests."""

    def test_should_handle_concurrent_instance_creation(self, redis_patch):
        """Test thread-safe singleton instance creation."""
        redis_patch.configure_mock(
            **{
                "exists.return_value": False,
                "setex.return_value": True,
            }
        )

        instances = []
        errors = []

        def create_instance():
            try:
                instance = RateLimit("concurrent_client", 5)
                instances.append(instance)
            except Exception as e:
                errors.append(e)

        threads = [threading.Thread(target=create_instance) for _ in range(10)]

        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert len(errors) == 0
        assert len({id(inst) for inst in instances}) == 1  # All same instance

    def test_should_handle_concurrent_enter_requests(self, redis_patch):
        active: set[str] = set()
        lock = threading.Lock()

        def claim(*, keys: list[str], args: tuple[int, str, str]) -> int:
            assert keys == ["dify:rate_limit:concurrent_client:active_requests"]
            limit, request_id, _ = args
            with lock:
                if len(active) >= limit:
                    return 0
                active.add(request_id)
                return 1

        redis_patch.exists.return_value = False
        redis_patch.register_script.return_value.side_effect = claim
        redis_patch.hdel.side_effect = lambda _key, field: active.remove(field)
        rate_limit = RateLimit("concurrent_client", 3)

        def try_enter(index: int) -> str | None:
            try:
                return rate_limit.enter(str(index))
            except AppInvokeQuotaExceededError:
                return None

        with ThreadPoolExecutor(max_workers=5) as pool:
            results = list(pool.map(try_enter, range(5)))
        accepted = {result for result in results if result is not None}
        assert active == accepted
        assert len(accepted) == 3
        assert results.count(None) == 2
        for request_id in accepted:
            rate_limit.exit(request_id)
        assert not active
        assert rate_limit.enter("next") == "next"
