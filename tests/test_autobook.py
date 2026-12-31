"""Autobooking: booking limits, rescheduling a planned visit, and the request-level API helpers."""

import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.app.medicover_app import MAX_AUTOBOOK_ATTEMPTS, MedicoverApp
from src.http_client import HTTPClient
from src.id_value_util import IdValue
from src.medicover.api_client import FUTURE_LIMIT_REACHED, RATE_LIMIT_REACHED, MediAPI
from src.medicover.appointment import Appointment
from src.medicover.watch import Watch, WatchTimeRange, WatchType

SPECIALTY = IdValue(158, "Pediatra - dzieci chore")


def _slot(day: int, hour: int = 9) -> Appointment:
    return Appointment.initialize(
        IdValue(10, "Clinic"),
        f"2030-01-{day:02d}T{hour:02d}:00:00",
        IdValue(20, "Doctor"),
        SPECIALTY,
        booking_string=f"booking-{day}-{hour}",
    )


def _watch() -> Watch:
    return Watch(
        id=7,
        region=IdValue(204),
        city="Warszawa",
        specialty=[SPECIALTY],
        start_date=datetime.date(2030, 1, 1),
        end_date=None,
        time_range=WatchTimeRange("00:00:00-*"),
        auto_book=True,
        type=WatchType.STANDARD,
    )


def _app(limits=None, book_result=None, book_error=None, planned=None, reschedule_ok=True) -> MedicoverApp:
    app = MedicoverApp.__new__(MedicoverApp)
    api = MagicMock()
    api.last_booking_error = None
    api.check_booking_limits = AsyncMock(return_value=limits)

    async def book(appointment):
        api.last_booking_error = book_error
        return appointment if book_result is True else None

    api.book_appointment = AsyncMock(side_effect=book)
    api.list_planned_appointments = AsyncMock(return_value=planned or [])
    api.reschedule_appointment = AsyncMock(return_value=reschedule_ok)
    api.is_free_of_charge = AsyncMock(return_value=True)
    app.api_client = api
    app.db_client = MagicMock()
    app.db_client.remove_watch.return_value = True
    return app


def _planned(day: int, hour: int = 9, visit_id: str = "planned-visit") -> dict:
    return {
        "id": visit_id,
        "appointmentDate": f"2030-01-{day:02d}T{hour:02d}:00:00+01:00",
        "specialty": {"id": str(SPECIALTY.id), "name": SPECIALTY.value},
        "canReschedule": True,
    }


ALLOWED = {"isAllowedOnDayLimit": True, "isAllowedOnFutureLimit": True, "isAllowedToReschedule": False}
FUTURE_LIMIT = {"isAllowedOnDayLimit": True, "isAllowedOnFutureLimit": False, "isAllowedToReschedule": True}


@patch("src.app.medicover_app.notify")
async def test_books_earliest_slot_when_allowed(notify):
    app = _app(limits=ALLOWED, book_result=True)

    assert await app.autobook_appointment(_watch(), SPECIALTY, [_slot(9), _slot(5)]) is True

    booked = app.api_client.book_appointment.await_args.args[0]
    assert booked.date_time == datetime.datetime(2030, 1, 5, 9)
    app.db_client.remove_watch.assert_called_once_with(7)
    assert notify.call_args.args[1] == "Autobooked appointment"


@patch("src.app.medicover_app.notify")
async def test_reschedules_planned_visit_to_an_earlier_slot(notify):
    app = _app(limits=FUTURE_LIMIT, planned=[_planned(20)])

    assert await app.autobook_appointment(_watch(), SPECIALTY, [_slot(5)]) is True

    app.api_client.book_appointment.assert_not_awaited()
    visit_id, slot = app.api_client.reschedule_appointment.await_args.args
    assert visit_id == "planned-visit"
    assert slot.date_time == datetime.datetime(2030, 1, 5, 9)
    assert notify.call_args.args[1].startswith("Rescheduled appointment")
    app.db_client.remove_watch.assert_called_once_with(7)


@patch("src.app.medicover_app.notify")
async def test_keeps_planned_visit_that_is_already_earlier(notify):
    app = _app(limits=FUTURE_LIMIT, planned=[_planned(3)])

    assert await app.autobook_appointment(_watch(), SPECIALTY, [_slot(5)]) is False

    app.api_client.reschedule_appointment.assert_not_awaited()
    app.api_client.book_appointment.assert_not_awaited()
    notify.assert_not_called()


@patch("src.app.medicover_app.notify")
async def test_no_reschedule_when_not_allowed(notify):
    app = _app(limits={**FUTURE_LIMIT, "isAllowedToReschedule": False}, planned=[_planned(20)])

    assert await app.autobook_appointment(_watch(), SPECIALTY, [_slot(5)]) is False

    app.api_client.list_planned_appointments.assert_not_awaited()
    app.api_client.reschedule_appointment.assert_not_awaited()


@patch("src.app.medicover_app.notify")
async def test_future_limit_error_without_limits_endpoint_falls_back_to_reschedule(notify):
    app = _app(limits=None, book_error=FUTURE_LIMIT_REACHED, planned=[_planned(20)])

    assert await app.autobook_appointment(_watch(), SPECIALTY, [_slot(5), _slot(6)]) is True

    assert app.api_client.book_appointment.await_count == 1  # does not hammer the remaining slots
    app.api_client.reschedule_appointment.assert_awaited_once()


@patch("src.app.medicover_app.notify")
async def test_attempts_are_capped_per_cycle(notify):
    app = _app(limits=ALLOWED, book_error="error.slotNoLongerAvailable")

    slots = [_slot(day) for day in range(2, 12)]
    assert await app.autobook_appointment(_watch(), SPECIALTY, slots) is False

    assert app.api_client.book_appointment.await_count == MAX_AUTOBOOK_ATTEMPTS
    notify.assert_not_called()


@patch("src.app.medicover_app.notify")
async def test_rate_limit_stops_the_cycle(notify):
    app = _app(limits=ALLOWED, book_error=RATE_LIMIT_REACHED)

    assert await app.autobook_appointment(_watch(), SPECIALTY, [_slot(5), _slot(6)]) is False
    assert app.api_client.book_appointment.await_count == 1


@patch("src.app.medicover_app.notify")
async def test_day_limit_skips_to_another_slot(notify):
    app = _app(book_result=True)
    app.api_client.check_booking_limits = AsyncMock(side_effect=[{**ALLOWED, "isAllowedOnDayLimit": False}, ALLOWED])

    assert await app.autobook_appointment(_watch(), SPECIALTY, [_slot(5), _slot(6)]) is True
    assert app.api_client.book_appointment.await_args.args[0].date_time.day == 6


async def test_search_notifies_when_autobooking_did_not_book():
    app = MedicoverApp.__new__(MedicoverApp)
    app.config = MagicMock(medicover_default_account="main", watch_activity_threshold_days=14)
    app.default_account = "main"
    app.db_client = MagicMock()
    watch = _watch()
    watch.start_date = datetime.date.today()  # a watch starting in the future is inactive
    watch.account = "main"
    app.db_client.get_watches.return_value = [watch]
    app.api_client = MagicMock(current_alias="main")
    app.api_client.find_appointments = AsyncMock(return_value=[_slot(5)])
    app.autobook_appointment = AsyncMock(return_value=False)
    app.filter_and_notify = MagicMock()

    with patch("src.app.medicover_app.asyncio.sleep", new=AsyncMock()):
        await app.search_appointments()

    app.autobook_appointment.assert_awaited_once()
    app.filter_and_notify.assert_called_once()


@pytest.mark.parametrize("threshold,searched", [(14, False), (30, True)])
async def test_search_uses_the_configured_activity_threshold(threshold, searched):
    app = MedicoverApp.__new__(MedicoverApp)
    app.config = MagicMock(medicover_default_account="main", watch_activity_threshold_days=threshold)
    app.default_account = "main"
    app.db_client = MagicMock()
    watch = _watch()
    watch.start_date = datetime.date.today() + datetime.timedelta(days=20)
    watch.account = "main"
    app.db_client.get_watches.return_value = [watch]
    app.api_client = MagicMock(current_alias="main")
    app.api_client.find_appointments = AsyncMock(return_value=[])

    with patch("src.app.medicover_app.asyncio.sleep", new=AsyncMock()):
        await app.search_appointments()

    assert app.api_client.find_appointments.await_count == int(searched)


# --- MediAPI request helpers -------------------------------------------------------------------


def _api(client) -> MediAPI:
    api = MediAPI(MagicMock(), alias="main")
    api.http_client = client
    return api


async def test_check_booking_limits_request():
    client = MagicMock()
    response = MagicMock(status_code=200)
    response.json.return_value = FUTURE_LIMIT
    client.get = AsyncMock(return_value=response)

    result = await _api(client).check_booking_limits(204, 158, datetime.datetime(2030, 1, 5, 9))

    url, params = client.get.await_args.args
    assert url.endswith("/appointments/api/v2/appointments/limits")
    assert params == {"regionId": 204, "specialtyId": 158, "appointmentDate": "2030-01-05T09:00:00", "serviceId": ""}
    assert result == FUTURE_LIMIT


async def test_reschedule_request_and_error_title():
    client = MagicMock()
    client.post_with_status = AsyncMock(return_value=(200, {}))
    api = _api(client)
    slot = _slot(5)

    assert await api.reschedule_appointment("planned-visit", slot) is True
    url, payload = client.post_with_status.await_args.args
    assert url.endswith("/appointments/api/v2/appointments/reschedule")
    assert payload == {"appointmentId": "planned-visit", "bookingString": "booking-5-9"}

    client.post_with_status = AsyncMock(return_value=(409, {"title": "SLOT_NO_LONGER_AVAILABLE"}))
    assert await api.reschedule_appointment("planned-visit", slot) is False
    assert api.last_booking_error == "SLOT_NO_LONGER_AVAILABLE"


async def test_book_appointment_keeps_error_title():
    client = MagicMock()
    client.post = AsyncMock(return_value=[{"price": "0,00 zł"}])
    client.post_with_status = AsyncMock(return_value=(409, {"title": FUTURE_LIMIT_REACHED}))
    api = _api(client)

    assert await api.book_appointment(_slot(5)) is None
    assert api.last_booking_error == FUTURE_LIMIT_REACHED
    assert client.post.await_args.args[0].endswith("/payment-gateway/api/v2/visit-prices")


async def test_cancel_accepts_empty_success_body():
    client = MagicMock()
    planned = MagicMock(status_code=200)
    planned.json.return_value = {"items": []}
    client.get = AsyncMock(return_value=planned)
    client.delete = AsyncMock(return_value={"status": "Success"})
    api = _api(client)

    with patch("src.medicover.api_client.match_single_appointment_to_be_canceled", return_value="encoded-id"):
        assert await api.cancel_appointment(_slot(5)) is True
    assert client.delete.await_args.args[0].endswith("/appointments/api/v2/appointments/encoded-id")


async def test_http_delete_maps_empty_200_to_success():
    client = HTTPClient(MagicMock())
    response = MagicMock(status_code=200, content=b"")
    client.session = MagicMock()
    client.session.delete.return_value = response

    with patch("asyncio.sleep", new=AsyncMock()):
        assert await client.delete("https://example.invalid/x") == {"status": "Success"}
    response.json.assert_not_called()


async def test_http_post_with_status_returns_error_body():
    client = HTTPClient(MagicMock())
    response = MagicMock(status_code=409, text='{"title":"error.futureLimitReached"}')
    response.json.return_value = {"title": FUTURE_LIMIT_REACHED}
    client.session = MagicMock()
    client.session.post.return_value = response

    with patch("asyncio.sleep", new=AsyncMock()):
        assert await client.post_with_status("https://example.invalid/x", {}) == (409, {"title": FUTURE_LIMIT_REACHED})


async def test_http_post_with_status_ignores_non_dict_body():
    client = HTTPClient(MagicMock())
    response = MagicMock(status_code=200, text="[]")
    response.json.return_value = []
    client.session = MagicMock()
    client.session.post.return_value = response

    with patch("asyncio.sleep", new=AsyncMock()):
        assert await client.post_with_status("https://example.invalid/x", {}) == (200, {})


async def test_cli_cancel_awaits_api_and_handles_unknown_id():
    app = MedicoverApp.__new__(MedicoverApp)
    app.args = MagicMock(id=99)
    app.db_client = MagicMock()
    app.db_client.get_booked_appointments.return_value = []
    app.api_client = MagicMock()
    app.api_client.cancel_appointment = AsyncMock(return_value=True)

    await app.cancel_appointment()  # unknown id: must not raise
    app.api_client.cancel_appointment.assert_not_awaited()

    slot = _slot(5)
    app.db_client.get_booked_appointments.return_value = [(99, slot)]
    app.api_client.cancel_appointment = AsyncMock(return_value=False)
    with patch("src.app.medicover_app.log") as log:
        await app.cancel_appointment()
    app.api_client.cancel_appointment.assert_awaited_once_with(slot)
    log.error.assert_called_once()


async def test_http_post_with_status_retries_once_after_401():
    authenticator = MagicMock()
    client = HTTPClient(authenticator)
    unauthorized = MagicMock(status_code=401, text="")
    ok = MagicMock(status_code=200, text="{}")
    ok.json.return_value = {"appointmentId": 1}
    client.session = MagicMock()
    client.session.post.side_effect = [unauthorized, ok]
    client.re_auth = AsyncMock()

    with patch("asyncio.sleep", new=AsyncMock()):
        assert await client.post_with_status("https://example.invalid/x", {}) == (200, {"appointmentId": 1})
    client.re_auth.assert_awaited_once()
    assert client.session.post.call_count == 2
