"""Tests for dependent (linked/child) profiles reached via OAuth token exchange."""

import base64
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.config import parse_medicover_accounts, parse_medicover_dependents
from src.medicover.api_client import MediAPI
from src.medicover.auth import LoginError
from src.medicover.dependent_auth import (
    ACCESS_TOKEN_TYPE,
    TOKEN_EXCHANGE_GRANT,
    TOKEN_URL,
    DependentAuthenticator,
)


def _b64(value: str) -> str:
    return base64.b64encode(value.encode()).decode()


ACCOUNTS, _ = parse_medicover_accounts(f"parent@{_b64('1000001')}:{_b64('pwd')};other@{_b64('1000002')}:{_b64('x')}")


def test_parse_dependents_valid():
    deps = parse_medicover_dependents("kid@parent:1000003; kid2@parent:1000004;", ACCOUNTS)
    assert deps == {"kid": ("parent", "1000003"), "kid2": ("parent", "1000004")}


def test_parse_dependents_empty():
    assert parse_medicover_dependents("", ACCOUNTS) == {}


@pytest.mark.parametrize(
    "raw, message",
    [
        ("kid@nobody:1000003", "Unknown holder"),
        ("parent@parent:1000003", "Duplicate alias"),
        ("kid@parent:1000003;kid@parent:1000004", "Duplicate alias"),
        ("kid:1000003", "expected alias@holder_alias:MRN"),
        ("kid@parent:abc", "expected alias@holder_alias:MRN"),
    ],
)
def test_parse_dependents_invalid(raw, message):
    with pytest.raises(ValueError, match=message):
        parse_medicover_dependents(raw, ACCOUNTS)


def _holder_client(token="holder-at", refresh_ok=True):
    authenticator = MagicMock()
    authenticator.headers = {"User-Agent": "UA", "Authorization": f"Bearer {token}"}
    authenticator.bearerToken = token
    authenticator.refresh_token = "holder-rt"
    authenticator.refresh_access_token = AsyncMock(return_value=refresh_ok)
    client = MagicMock()
    client.authenticator = authenticator
    client.headers = authenticator.headers
    client.auth = AsyncMock()
    return client


def _response(status=200, payload=None, text=""):
    resp = MagicMock(status_code=status, text=text)
    resp.json.return_value = payload or {}
    return resp


async def test_login_exchanges_holder_token_for_dependent_token(monkeypatch):
    monkeypatch.setattr("src.medicover.dependent_auth.asyncio.sleep", AsyncMock())
    holder = _holder_client()
    auth = DependentAuthenticator(holder, 1000003, alias="kid")
    auth.session = MagicMock()
    auth.session.post.return_value = _response(payload={"access_token": "kid-at", "refresh_token": "kid-rt"})

    session = await auth.login()

    assert session is auth.session
    url = auth.session.post.call_args.args[0]
    data = auth.session.post.call_args.kwargs["data"]
    assert url == TOKEN_URL
    assert data["grant_type"] == TOKEN_EXCHANGE_GRANT
    assert data["subject_token"] == "holder-at"
    assert data["subject_token_type"] == ACCESS_TOKEN_TYPE
    assert data["target_sub"] == "1000003"
    assert data["client_id"] == "web"
    assert data["scope"] == "offline_access"
    assert data["refresh_token"] == "holder-rt"  # the web app sends the holder's refresh token too
    assert auth.headers["Authorization"] == "Bearer kid-at"
    assert auth.refresh_token == "kid-rt"
    holder.authenticator.refresh_access_token.assert_awaited_once()


async def test_login_raises_login_error_on_rejected_exchange(monkeypatch):
    monkeypatch.setattr("src.medicover.dependent_auth.asyncio.sleep", AsyncMock())
    auth = DependentAuthenticator(_holder_client(), 1000003, alias="kid")
    auth.session = MagicMock()
    auth.session.post.return_value = _response(status=400, text='{"error":"invalid_grant"}')

    with pytest.raises(LoginError, match="kid"):
        await auth.login()


async def test_login_authenticates_holder_when_not_logged_in(monkeypatch):
    monkeypatch.setattr("src.medicover.dependent_auth.asyncio.sleep", AsyncMock())
    holder = _holder_client()
    holder.headers = None
    auth = DependentAuthenticator(holder, 1000003)
    auth.session = MagicMock()
    auth.session.post.return_value = _response(payload={"access_token": "kid-at"})

    await auth.login()

    holder.auth.assert_awaited_once()
    holder.authenticator.refresh_access_token.assert_not_awaited()


async def test_refresh_uses_own_refresh_token_and_falls_back():
    auth = DependentAuthenticator(_holder_client(), 1000003)
    auth.session = MagicMock()

    assert await auth.refresh_access_token() is False  # no own refresh token yet

    auth.refresh_token = "kid-rt"
    auth.session.post.return_value = _response(payload={"access_token": "kid-at2", "refresh_token": "kid-rt2"})
    assert await auth.refresh_access_token() is True
    assert auth.session.post.call_args.kwargs["data"]["refresh_token"] == "kid-rt"
    assert auth.refresh_token == "kid-rt2"
    assert auth.headers["Authorization"] == "Bearer kid-at2"

    auth.session.post.return_value = _response(status=400)
    assert await auth.refresh_access_token() is False
    assert auth.refresh_token is None


def test_mediapi_add_dependent_registers_alias():
    api = MediAPI(MagicMock(), alias="parent")
    api.add_dependent("kid", "parent", "1000003")

    authenticator, client = api._accounts["kid"]
    assert isinstance(authenticator, DependentAuthenticator)
    assert authenticator.holder_client is api._accounts["parent"][1]
    assert client.authenticator is authenticator

    with pytest.raises(ValueError):
        api.add_dependent("kid2", "nobody", "1000004")
