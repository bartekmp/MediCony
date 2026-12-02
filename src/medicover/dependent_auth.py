"""Linked profiles (e.g. children): OAuth2 token exchange from the holder's session, as in the OnLine24 web app."""

from __future__ import annotations

import asyncio
import random
from typing import TYPE_CHECKING

import requests

from src.logger import log
from src.medicover.auth import LoginError

if TYPE_CHECKING:
    from src.http_client import HTTPClient

LOGIN_URL = "https://login-online24.medicover.pl"
TOKEN_URL = f"{LOGIN_URL}/connect/token"
AVAILABLE_PROFILES_URL = f"{LOGIN_URL}/api/v4/available-profiles/me"
TOKEN_EXCHANGE_GRANT = "urn:ietf:params:oauth:grant-type:token-exchange"
ACCESS_TOKEN_TYPE = "urn:ietf:params:oauth:token-type:access_token"


class DependentAuthenticator:
    def __init__(self, holder_client: HTTPClient, target_mrn: str | int, alias: str | None = None):
        self.holder_client = holder_client
        self.target_mrn = str(target_mrn)
        self.alias = alias or self.target_mrn
        self.session: requests.Session = requests.Session()
        holder_headers = getattr(holder_client.authenticator, "headers", None) or {}
        self.headers = {
            "User-Agent": holder_headers.get("User-Agent", "Mozilla/5.0"),
            "Accept": "application/json",
            "Authorization": None,
        }
        self.bearerToken: str | None = None
        # Rotating, in memory only; a restart re-exchanges
        self.refresh_token: str | None = None
        # Set by MedicoverApp on every authenticator
        self.mfa_code_provider = None
        self.mfa_result_callback = None

    async def _holder_access_token(self) -> str:
        holder = self.holder_client
        if holder.headers is None:
            await holder.auth()
        elif await holder.authenticator.refresh_access_token():
            holder.headers = holder.authenticator.headers
        else:
            await holder.auth()
        token = getattr(holder.authenticator, "bearerToken", None)
        if not token:
            raise LoginError("Account holder is not authenticated, cannot switch to a dependent profile")
        return token

    def _apply_token_response(self, resp_json: dict):
        self.bearerToken = resp_json["access_token"]
        self.refresh_token = resp_json.get("refresh_token", self.refresh_token)
        self.headers["Authorization"] = f"Bearer {self.bearerToken}"

    async def login(self) -> requests.Session:
        subject_token = await self._holder_access_token()
        # As the web app: the holder's refresh token is sent too and stays valid
        data = {
            "grant_type": TOKEN_EXCHANGE_GRANT,
            "refresh_token": self.holder_client.authenticator.refresh_token,
            "scope": "offline_access",
            "target_sub": self.target_mrn,
            "subject_token": subject_token,
            "subject_token_type": ACCESS_TOKEN_TYPE,
            "client_id": "web",
        }
        if not data["refresh_token"]:
            del data["refresh_token"]
        await asyncio.sleep(random.randint(0, 1))
        response = self.session.post(TOKEN_URL, data=data, headers={"User-Agent": self.headers["User-Agent"]})
        if response.status_code != 200:
            raise LoginError(
                f"Token exchange to profile {self.alias} failed: HTTP {response.status_code} {response.text[:200]}"
            )
        self._apply_token_response(response.json())
        log.info(f"Switched to dependent profile {self.alias} via token exchange")
        return self.session

    async def refresh_access_token(self) -> bool:
        """False makes HTTPClient fall back to login(), i.e. a new exchange."""
        if not self.refresh_token:
            return False
        data = {
            "grant_type": "refresh_token",
            "refresh_token": self.refresh_token,
            "scope": "offline_access",
            "client_id": "web",
        }
        try:
            response = self.session.post(TOKEN_URL, data=data, headers={"User-Agent": self.headers["User-Agent"]})
        except requests.RequestException as e:
            log.warning(f"Refreshing dependent profile {self.alias} token failed: {e}")
            return False
        if response.status_code != 200:
            log.info(f"Dependent profile {self.alias} refresh token rejected ({response.status_code}), re-exchanging")
            self.refresh_token = None
            return False
        self._apply_token_response(response.json())
        return True


async def list_available_profiles(holder_client: HTTPClient) -> list[dict]:
    """[{mrn, name, surname, isChild, accessLevel, isMain, ...}]"""
    if holder_client.headers is None:
        await holder_client.auth()
    response = await holder_client.get(AVAILABLE_PROFILES_URL, {})
    return response.json() if response is not None else []
