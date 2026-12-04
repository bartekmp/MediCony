"""Specialties in /watch_add are ranked by the patient's visit history and the account's watches."""

import datetime
import time
from unittest.mock import AsyncMock, MagicMock, patch

from aiogram.fsm.context import FSMContext

from src.bot.commands.watch_add import (
    FAVOURITE_MARK,
    parse_specialty_id,
    register_add_watch_handler,
    specialty_button,
)
from src.config import MediConyConfig
from src.id_value_util import IdValue
from src.medicover.api_client import HISTORY_CACHE_TTL_SECONDS, MediAPI
from src.medicover.appointment import Appointment
from src.medicover.services.watch_service import WatchService
from src.medicover.watch import Watch, WatchTimeRange, WatchType
from tests.utils import DummyMessage

SPECIALTIES = [
    {"id": "3", "value": "Dermatolog dorośli"},
    {"id": "9", "value": "Internista"},
    {"id": "16", "value": " Neurolog dorośli"},
    {"id": "26", "value": "Reumatolog dorośli"},
    {"id": "2", "value": "Chirurg dorośli "},
]


def _visit(specialty_id: str, date: str) -> dict:
    return {"specialty": {"id": specialty_id, "name": "x"}, "appointmentDate": date}


def _watch(specialty_id: int, account: str | None) -> Watch:
    return Watch(
        id=1,
        region=IdValue(204),
        city="Warszawa",
        specialty=[IdValue(specialty_id)],
        start_date=datetime.date(2030, 1, 1),
        end_date=None,
        time_range=WatchTimeRange("00:00:00-*"),
        auto_book=False,
        type=WatchType.STANDARD,
        account=account,
    )


def _service(history, watches=()) -> WatchService:
    api = MediAPI(MagicMock(), alias="main")
    api.get_appointment_history = AsyncMock(return_value=history)
    db = MagicMock()
    db.get_watches.return_value = list(watches)
    return WatchService(api_client=api, db_client=db)


async def test_most_used_first_then_alphabetical():
    service = _service(
        history=[
            _visit("9", "2029-05-01T10:00:00"),
            _visit("26", "2029-01-01T10:00:00"),
            _visit("26", "2029-02-01T10:00:00"),
        ],
        watches=[_watch(3, "main"), _watch(16, "other")],
    )

    ranked, favourites = await service.sort_specialties_by_history(SPECIALTIES, "main")

    assert [s["id"] for s in ranked] == ["26", "9", "3", "2", "16"]
    assert favourites == {"26", "9", "3"}


async def test_ties_broken_by_most_recent_visit():
    service = _service(history=[_visit("3", "2029-01-01T10:00:00"), _visit("9", "2029-06-01T10:00:00")])

    ranked, _ = await service.sort_specialties_by_history(SPECIALTIES, None)

    assert [s["id"] for s in ranked][:2] == ["9", "3"]


async def test_default_alias_matches_unaliased_watches():
    service = _service(history=[], watches=[_watch(16, "default"), _watch(2, None)])

    _, favourites = await service.sort_specialties_by_history(SPECIALTIES, "main")

    assert favourites == {"16", "2"}


async def test_history_failure_falls_back_to_alphabetical():
    service = _service(history=[])
    service.api_client.get_appointment_history = AsyncMock(side_effect=RuntimeError("boom"))

    ranked, favourites = await service.sort_specialties_by_history(SPECIALTIES, "main")

    assert [s["id"] for s in ranked] == ["2", "3", "9", "16", "26"]
    assert favourites == set()


async def test_history_request_covers_planned_and_past():
    client = MagicMock()
    planned, past = MagicMock(), MagicMock()
    planned.json.return_value = {"items": [_visit("9", "2030-01-01T10:00:00")]}
    past.json.return_value = {"items": [_visit("3", "2029-01-01T10:00:00")]}
    client.get = AsyncMock(side_effect=[planned, past])
    api = MediAPI.__new__(MediAPI)
    api.http_client = client
    api.current_alias = "main"
    api.default_alias = "main"
    api._appointment_history = {}
    api._accounts = {"main": (MagicMock(), client)}

    visits = await api.get_appointment_history()

    assert [v["specialty"]["id"] for v in visits] == ["9", "3"]
    states = [call.args[1]["AppointmentState"] for call in client.get.await_args_list]
    assert states == ["Planned", "Past"]


async def test_watch_add_marks_and_accepts_favourites():
    data = {}
    state = MagicMock(spec=FSMContext)

    async def update_data(**kwargs):
        data.update(kwargs)

    state.get_data = AsyncMock(side_effect=lambda: dict(data))
    state.update_data = AsyncMock(side_effect=update_data)
    state.set_state = AsyncMock()
    state.clear = AsyncMock()

    service = _service(history=[_visit("26", "2029-02-01T10:00:00")])
    service.list_available_filters = AsyncMock(return_value=SPECIALTIES)
    config = MediConyConfig(
        sleep_period_seconds=300,
        medicover_userdata="user:pass",
        telegram_chat_id=None,
        telegram_token=None,
        telegram_add_command_suggested_properties=None,
        log_path="log/medicony.log",
        medicine_search_timeout_seconds=120,
        medicover_accounts={"default": ("user", "pass")},
        medicover_default_account="default",
    )
    dp = MagicMock()
    dp.sub_routers = []
    router = register_add_watch_handler(dp, service, config=config)

    await router.message.handlers[0].callback(DummyMessage("/watch_add"), state)
    await router.message.handlers[1].callback(DummyMessage("204"), state)
    city_msg = DummyMessage("Warszawa")
    await router.message.handlers[2].callback(city_msg, state)

    markup = next(kw["reply_markup"] for _, kw in city_msg.answered if kw.get("reply_markup") is not None)
    buttons = [button.text for row in markup.keyboard for button in row]
    favourite_button = f"{FAVOURITE_MARK}26: Reumatolog dorośli"
    assert buttons.index(favourite_button) < buttons.index("3: Dermatolog dorośli")

    await router.message.handlers[3].callback(DummyMessage(favourite_button), state)
    assert data["specialty"] == [26]


def _api_with_history(items_by_state):
    client = MagicMock()
    client.headers = {"Authorization": "Bearer x"}

    async def get(url, params):
        response = MagicMock()
        response.json.return_value = {"items": list(items_by_state.get(params["AppointmentState"], []))}
        return response

    client.get = AsyncMock(side_effect=get)
    api = MediAPI.__new__(MediAPI)
    api.http_client = client
    api.current_alias = "main"
    api.default_alias = "main"
    api._appointment_history = {}
    api._accounts = {"main": (MagicMock(), client), "kid": (MagicMock(), client)}
    return api, client


async def test_history_is_cached_per_account_until_ttl():
    api, client = _api_with_history({"Past": [_visit("3", "2029-01-01T10:00:00")]})

    await api.get_appointment_history("main")
    await api.get_appointment_history("main")
    assert client.get.await_count == 2  # Planned + Past, fetched once

    await api.get_appointment_history("kid")
    assert client.get.await_count == 4  # another account has its own entry

    with patch(
        "src.medicover.api_client.time.monotonic", return_value=time.monotonic() + HISTORY_CACHE_TTL_SECONDS + 1
    ):
        await api.get_appointment_history("main")
    assert client.get.await_count == 6


async def test_booking_drops_the_cached_history_of_that_account():
    api, client = _api_with_history({"Past": [_visit("3", "2029-01-01T10:00:00")]})
    await api.get_appointment_history("main")
    await api.get_appointment_history("kid")
    client.post = AsyncMock(
        side_effect=lambda url, payload: [{"price": "0,00 zł"}] if "visit-prices" in url else {"appointmentId": 1}
    )
    client.post_with_status = AsyncMock(return_value=(200, {"appointmentId": 1}))
    slot = Appointment.initialize(
        IdValue(10, "Clinic"), "2030-01-07T09:00:00", IdValue(20, "Doctor"), IdValue(9), booking_string="b"
    )

    assert await api.book_appointment(slot) is slot

    assert "main" not in api._appointment_history and "kid" in api._appointment_history
    await api.get_appointment_history("main")
    assert client.get.await_count == 6  # refetched for main only


def test_specialty_button_round_trip():
    favourite = specialty_button({"id": 26, "value": " Reumatolog dorośli "}, favourites={"26"})
    other = specialty_button({"id": 3, "value": "Chirurg"}, favourites={"26"})

    assert favourite == f"{FAVOURITE_MARK}26: Reumatolog dorośli"
    assert other == "3: Chirurg"
    assert [parse_specialty_id(label) for label in (favourite, other, "16")] == [26, 3, 16]
