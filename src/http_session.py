import requests

DEFAULT_TIMEOUT = (10, 30)  # (connect, read) seconds


class TimeoutSession(requests.Session):
    """requests.Session with a default timeout."""

    def request(self, method, url, **kwargs):
        kwargs.setdefault("timeout", DEFAULT_TIMEOUT)
        return super().request(method, url, **kwargs)
