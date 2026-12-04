import asyncio
import random
from collections.abc import Callable

import requests
import tenacity
from requests import Session

from src.http_session import TimeoutSession
from src.logger import log
from src.medicover.auth import Authenticator, LoginError, MfaGateError, MfaVerificationError, MfaLimitExceededError


class HTTPClient:
    def __init__(self, authenticator: Authenticator):
        self.authenticator = authenticator
        self.session: Session = TimeoutSession()
        self.headers = None
        self._auth_lock = asyncio.Lock()

    @tenacity.retry(
        wait=tenacity.wait_fixed(30),
        stop=tenacity.stop_after_attempt(7),
        retry=tenacity.retry_if_not_exception_type((
            MfaGateError,
            MfaVerificationError,
            MfaLimitExceededError,
            LoginError,
        )),
    )
    async def auth(self):
        if self.authenticator.refresh_token:
            log.info("Using saved device refresh key for authentication")
            if await self.authenticator.refresh_access_token():
                self.headers = self.authenticator.headers
                return
        self.session = await self.authenticator.login()
        self.headers = self.authenticator.headers

    async def re_auth(self):
        stale_headers = self.headers
        async with self._auth_lock:
            # Already re-authenticated by a concurrent caller (refresh tokens are single-use)
            if self.headers is not stale_headers:
                return
            if await self.authenticator.refresh_access_token():
                self.headers = self.authenticator.headers
                return
            await self.auth()

    async def _send(self, send: Callable[..., requests.Response], url: str, **kwargs) -> requests.Response:
        """Call a session method (e.g. `self.session.post`) after a random delay, off the event loop."""
        await asyncio.sleep(random.randint(0, 2))
        return await asyncio.to_thread(send, url, headers=self.headers, **kwargs)

    @tenacity.retry(
        wait=tenacity.wait_fixed(2),
        stop=tenacity.stop_after_attempt(3),
        retry=tenacity.retry_if_exception_type((requests.exceptions.ConnectionError, RuntimeError)),
        reraise=True,
    )
    async def get(self, url, params):
        await asyncio.sleep(random.randint(0, 2))
        loop = asyncio.get_event_loop()
        response = await loop.run_in_executor(None, lambda: self.session.get(url, headers=self.headers, params=params))
        if response.status_code == 401:
            log.warning("Response 401. Re-authenticating")
            await self.re_auth()
            raise RuntimeError("Re-authenticated after 401, retrying request")
        response.raise_for_status()
        return response

    async def post(self, url: str, payload: dict) -> dict:
        response = await self._send(self.session.post, url, json=payload)
        if response.status_code == 200:
            return response.json()
        elif response.status_code == 401:
            log.warning("Response 401. Re-authenticating")
            await self.re_auth()
            return await self.post(url, payload)
        else:
            log.error(f"Error {response.status_code}: {response.text}")
            return {}

    async def post_with_status(self, url: str, payload: dict) -> tuple[int, dict]:
        """Like post(), but returns (status_code, body) on errors too."""
        response = await self._send(self.session.post, url, json=payload)
        if response.status_code == 401:
            log.warning("Response 401. Re-authenticating")
            await self.re_auth()
            response = await self._send(self.session.post, url, json=payload)
        if response.status_code != 200:
            log.error(f"Error {response.status_code}: {response.text}")
        try:
            body = response.json()
        except ValueError:
            body = None
        return response.status_code, body if isinstance(body, dict) else {}

    async def delete(self, url: str) -> dict:
        response = await self._send(self.session.delete, url)
        if response.status_code == 200:
            # Cancellation returns 200 with an empty body
            return response.json() if response.content else {"status": "Success"}
        elif response.status_code == 401:
            log.warning("Response 401. Re-authenticating")
            await self.re_auth()
            return await self.delete(url)
        else:
            log.error(f"Error {response.status_code}: {response.text}")
            return {}
