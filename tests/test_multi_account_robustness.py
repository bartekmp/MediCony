"""One failing account must not break the others (credential decoding, switching, /watch_list)."""

import base64
import datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.config import parse_medicover_accounts
from src.id_value_util import IdValue
from src.medicover.api_client import MediAPI
from src.medicover.auth import LoginError
from src.medicover.services.watch_service import WatchService
from src.medicover.watch import Watch, WatchTimeRange, WatchType
from tests.test_db import SqliteDbClient


def _b64(value: str) -> str:
    return base64.b64encode(value.encode()).decode()


def test_decoded_credentials_strip_trailing_newline():
    userdata = f"main@{_b64('111')}:{_b64('secret')};kid@{_b64('222')}:{_b64('kidpass' + chr(10))}"
    accounts, default = parse_medicover_accounts(userdata)
    assert default == "main"
    assert accounts["kid"] == ("222", "kidpass")


def test_decoded_credentials_strip_crlf_but_keep_inner_whitespace():
    userdata = f"main@{_b64('111')}:{_b64('pa ss' + chr(13) + chr(10))};"
    accounts, _ = parse_medicover_accounts(userdata)
    assert accounts["main"] == ("111", "pa ss")


def _client(headers=None, auth_side_effect=None):
    client = MagicMock()
    client.headers = headers
    client.auth = AsyncMock(side_effect=auth_side_effect)
    client.get = AsyncMock()
    client.re_auth = AsyncMock()
    return client


def _api_with_accounts(main_client, kid_client) -> MediAPI:
    api = MediAPI.__new__(MediAPI)
    api._accounts = {"main": (MagicMock(), main_client), "kid": (MagicMock(), kid_client)}
    api.current_alias = "main"
    api.default_alias = "main"
    api._appointment_history = {}
    api.http_client = main_client
    return api


async def test_failed_switch_keeps_previous_account():
    main = _client(headers={"Authorization": "Bearer x"})
    kid = _client(auth_side_effect=LoginError("Invalid login credentials provided"))
    api = _api_with_accounts(main, kid)

    with pytest.raises(LoginError):
        await api.use_account("kid")

    assert api.current_alias == "main"
    assert api.http_client is main


async def test_use_account_maps_literal_default():
    main = _client(headers={"Authorization": "Bearer x"})
    kid = _client(headers={"Authorization": "Bearer y"})
    api = _api_with_accounts(main, kid)
    api.current_alias = "kid"
    api.http_client = kid

    await api.use_account("default")

    assert api.current_alias == "main"
    assert api.http_client is main


async def test_find_filters_uses_requested_account_without_switching():
    main = _client(headers={"Authorization": "Bearer x"})
    kid = _client(headers={"Authorization": "Bearer y"})
    response = MagicMock(status_code=200)
    response.json.return_value = {"specialties": [{"id": "158", "value": "Pediatra - dzieci chore"}]}
    kid.get.return_value = response
    api = _api_with_accounts(main, kid)

    result = await api.find_filters(region=204, account="kid")

    assert result["specialties"][0]["id"] == "158"
    kid.get.assert_awaited_once()
    main.get.assert_not_awaited()
    assert api.current_alias == "main"


def _watch(watch_id: int, account: str) -> Watch:
    return Watch(
        id=watch_id,
        region=IdValue(204),
        city="Warszawa",
        specialty=[IdValue(158)],
        start_date=datetime.date(2030, 1, 7),
        end_date=None,
        time_range=WatchTimeRange("08:00:00-*"),
        auto_book=False,
        type=WatchType.STANDARD,
        account=account,
    )


async def test_name_cache_refresh_survives_failure_of_one_account():
    db = SqliteDbClient(":memory:")
    db.get_watches = lambda: [_watch(1, "main"), _watch(2, "kid")]
    api = MediAPI(MagicMock(), alias="main")

    async def find_filters(**kwargs):
        if kwargs["account"] == "kid":
            raise LoginError("Invalid login credentials provided")
        return {"specialties": [{"id": "158", "value": "Internista"}]}

    api.find_filters = AsyncMock(side_effect=find_filters)
    service = WatchService(api_client=api, db_client=db)

    await service.refresh_name_cache()
    watches = await service.get_all_watches()

    assert [w.id for w in watches] == [1, 2]
    assert watches[0].specialty[0].value == "Internista"
    assert watches[1].specialty[0].value is None


async def test_list_available_filters_passes_account():
    api = MagicMock()
    api.find_filters = AsyncMock(return_value={"specialties": [{"id": "1", "value": "A"}]})
    service = WatchService(api_client=api, db_client=MagicMock())

    result = await service.list_available_filters("specialties", region=204, account="kid")

    assert result == [{"id": "1", "value": "A"}]
    assert api.find_filters.await_args.kwargs["account"] == "kid"


async def test_found_appointments_are_tagged_with_current_account():
    kid = _client(headers={"Authorization": "Bearer y"})
    response = MagicMock(status_code=200)
    response.json.return_value = {
        "items": [
            {
                "appointmentDate": "2030-01-07T09:00:00",
                "clinic": {"id": "1", "name": "Centrum Medicover Warszawa"},
                "doctor": {"id": "2", "name": "Doctor"},
                "specialty": {"id": "158", "name": "Pediatra - dzieci chore"},
                "visitType": "Center",
                "bookingString": "x",
            }
        ]
    }
    kid.get.return_value = response
    api = _api_with_accounts(_client(headers={"Authorization": "Bearer x"}), kid)
    api.current_alias = "kid"
    api.http_client = kid

    appointments = await api.find_appointments(204, "Warszawa", 158, None, datetime.date(2030, 1, 7))

    assert [a.account for a in appointments] == ["kid"]
