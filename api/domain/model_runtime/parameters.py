"""Normalize model parameters without mutating stored application settings."""


def normalize_completion_params(completion_params: dict[str, object]) -> tuple[dict[str, object], list[str]]:
    """
    Normalize raw completion params into invocation parameters and stop sequences.

    This mirrors the app-model access path by separating ``stop`` from provider
    parameters before invocation, then drops non-positive token limits because
    some plugin-backed models reject ``0`` after mapping ``max_tokens`` to their
    provider-specific output-token field.
    """
    normalized_parameters = dict(completion_params)
    stop_value = normalized_parameters.pop("stop", [])
    stop = stop_value if isinstance(stop_value, list) and all(isinstance(item, str) for item in stop_value) else []

    for token_limit_key in ("max_tokens", "max_output_tokens"):
        token_limit = normalized_parameters.get(token_limit_key)
        if isinstance(token_limit, int | float) and token_limit <= 0:
            normalized_parameters.pop(token_limit_key, None)

    return normalized_parameters, stop
