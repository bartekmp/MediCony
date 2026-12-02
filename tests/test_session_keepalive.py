"""Sessions are refreshed during the daemon's sleep, without logging in."""

from unittest.mock import AsyncMock, MagicMock, patch

from src.app.medicony_app import MediCony
from src.app.medicover_app import MedicoverApp
from src.medicover.api_client import MediAPI


def _account(headers, refresh_token, refresh_ok=True):
    authenticator = MagicMock()
    authenticator.refresh_token = refresh_token
    authenticator.headers = {"Authorization": "Bearer new"}
    authenticator.refresh_access_token = AsyncMock(return_value=refresh_ok)
    client = MagicMock()
    client.headers = headers
    client.auth = AsyncMock()
    return authenticator, client


def _api(**accounts) -> MediAPI:
    api = MediAPI.__new__(MediAPI)
    api._accounts = accounts
    return api


async def test_refresh_sessions_refreshes_only_authenticated_accounts():
    logged_in = _account({"Authorization": "Bearer old"}, "rt")
    never_used = _account(None, "rt")
    no_refresh_token = _account({"Authorization": "Bearer old"}, None)

    await _api(a=logged_in, b=never_used, c=no_refresh_token).refresh_sessions()

    logged_in[0].refresh_access_token.assert_awaited_once()
    assert logged_in[1].headers == {"Authorization": "Bearer new"}
    never_used[0].refresh_access_token.assert_not_awaited()
    no_refresh_token[0].refresh_access_token.assert_not_awaited()


async def test_refresh_failure_does_not_log_in():
    expired = _account({"Authorization": "Bearer old"}, "rt", refresh_ok=False)

    await _api(a=expired).refresh_sessions()

    expired[1].auth.assert_not_awaited()
    assert expired[1].headers == {"Authorization": "Bearer old"}


async def test_keep_sessions_alive_swallows_errors():
    app = MedicoverApp.__new__(MedicoverApp)
    app.api_client = MagicMock()
    app.api_client.refresh_sessions = AsyncMock(side_effect=RuntimeError("network"))

    await app.keep_sessions_alive()


@patch("src.app.medicony_app.SESSION_KEEPALIVE_INTERVAL_S", 10)
@patch("src.app.medicony_app.asyncio.sleep", new_callable=AsyncMock)
async def test_sleep_refreshes_after_every_chunk_including_the_last(sleep):
    medicony = MediCony.__new__(MediCony)
    medicony.medicover_app = MagicMock()
    medicony.medicover_app.keep_sessions_alive = AsyncMock()

    await medicony._sleep_keeping_sessions_alive(25)

    assert [call.args[0] for call in sleep.await_args_list] == [10, 10, 5]
    assert medicony.medicover_app.keep_sessions_alive.await_count == 3


def test_interval_leaves_room_for_a_search_cycle():
    from src.app.medicony_app import SESSION_KEEPALIVE_INTERVAL_S

    assert SESSION_KEEPALIVE_INTERVAL_S <= 300
