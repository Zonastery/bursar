"""Classify whether a provider rejection proves a mutation was declined."""


def is_definitive_provider_rejection(error: Exception) -> bool:
    status = getattr(error, "status_code", None)
    if status is None:
        status = getattr(error, "http_status", None)
    if status is None:
        status = getattr(error, "status", None)
    if status is None:
        # Paddle exposes HTTP failures through requests.HTTPError.response.
        status = getattr(getattr(error, "response", None), "status_code", None)
    return isinstance(status, int) and 400 <= status < 500 and status not in (408, 409, 429)
