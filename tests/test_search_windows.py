"""The slots API answers with 2 days at a time: later days are requested only while nothing matches."""

import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import requests

from src.app.medicover_app import MedicoverApp
from src.id_value_util import IdValue
from src.medicover.api_client import MAX_SEARCH_WINDOWS, MediAPI
from src.medicover.watch import Watch, WatchTimeRange, WatchType

START = datetime.date(2030, 1, 1)


def _item(day: int, hour: int = 9) -> dict:
    return {
        "appointmentDate": f"2030-01-{day:02d}T{hour:02d}:00:00",
        "clinic": {"id": "1", "name": "Centrum Medicover"},
        "doctor": {"id": "2", "name": "Doctor"},
        "specialty": {"id": "158", "name": "Pediatra - dzieci chore"},
        "visitType": "Center",
        "bookingString": "x",
    }


def _api(*windows) -> MediAPI:
    """Each window is the items of one response, or the exception it raises."""
    answers = [w if isinstance(w, Exception) else MagicMock(json=MagicMock(return_value={"items": w})) for w in windows]
    api = MediAPI.__new__(MediAPI)
    api.http_client = MagicMock(get=AsyncMock(side_effect=answers))
    api.current_alias = "main"
    return api


async def _search(api: MediAPI, **kwargs):
    with patch("src.medicover.api_client.asyncio.sleep", new=AsyncMock()):
        return await api.find_appointments(204, "any", 158, None, START, **kwargs)


def _starts(api: MediAPI) -> list[str]:
    return [c.args[1]["StartTime"] for c in api.http_client.get.await_args_list]


def _afternoon(appointment) -> bool:
    return appointment.date_time.hour >= 16


async def test_later_days_are_requested_until_a_slot_matches():
    api = _api([_item(2), _item(3)], [_item(5), _item(8, hour=17)], [_item(9, hour=17)])

    found = await _search(api, is_wanted=_afternoon)

    assert _starts(api) == ["2030-01-01", "2030-01-04"]
    assert [a.date_time.day for a in found] == [2, 3, 5, 8]


async def test_without_a_predicate_only_one_request_is_made():
    api = _api([_item(2)], [_item(4)])

    await _search(api)

    assert api.http_client.get.await_count == 1


async def test_search_stops_after_the_end_date():
    api = _api([_item(2), _item(3)], [_item(5)])

    await _search(api, is_wanted=_afternoon, end_date=datetime.date(2030, 1, 3))

    assert api.http_client.get.await_count == 1


async def test_search_stops_when_nothing_more_is_published():
    api = _api([_item(2)], [])

    found = await _search(api, is_wanted=_afternoon)

    assert api.http_client.get.await_count == 2
    assert len(found) == 1


async def test_number_of_requests_is_limited():
    api = _api(*[[_item(day)] for day in range(1, MAX_SEARCH_WINDOWS + 2)])

    await _search(api, is_wanted=_afternoon)

    assert api.http_client.get.await_count == MAX_SEARCH_WINDOWS


async def test_rate_limit_on_a_later_day_keeps_the_earlier_results():
    api = _api([_item(2)], requests.HTTPError("429 Too Many Requests"))

    found = await _search(api, is_wanted=_afternoon)

    assert [a.date_time.day for a in found] == [2]


async def test_watch_search_passes_its_time_range_and_end_date():
    watch = Watch(
        id=7,
        region=IdValue(204),
        city="Warszawa",
        specialty=[IdValue(158, "Pediatra - dzieci chore")],
        start_date=datetime.date.today(),
        end_date=datetime.date(2030, 1, 31),
        time_range=WatchTimeRange("16:00:00-*"),
        type=WatchType.STANDARD,
        account="main",
    )
    app = MedicoverApp.__new__(MedicoverApp)
    app.config = MagicMock(medicover_default_account="main")
    app.default_account = "main"
    app.db_client = MagicMock()
    app.db_client.get_watches.return_value = [watch]
    app.api_client = MagicMock(current_alias="main")
    app.api_client.find_appointments = AsyncMock(return_value=[])

    with patch("src.app.medicover_app.asyncio.sleep", new=AsyncMock()):
        await app.search_appointments()

    kwargs = app.api_client.find_appointments.await_args.kwargs
    assert kwargs["end_date"] == watch.end_date
    assert kwargs["is_wanted"](MagicMock(date_time=datetime.datetime(2030, 1, 2, 17)))
    assert not kwargs["is_wanted"](MagicMock(date_time=datetime.datetime(2030, 1, 2, 9)))
