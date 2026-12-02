import asyncio
import datetime
import time
from unittest.mock import AsyncMock, MagicMock, patch

from src.http_client import HTTPClient
from src.http_session import DEFAULT_TIMEOUT, TimeoutSession
from src.id_value_util import IdValue
from src.medicover.api_client import MediAPI
from src.medicover.services.watch_service import NAME_CACHE_TTL, WatchService
from src.medicover.watch import Watch, WatchTimeRange, WatchType
from tests.test_db import SqliteDbClient


def _watch(watch_id=1, specialty=158):
    return Watch(
        id=watch_id,
        region=IdValue(204),
        city="Warszawa",
        specialty=[IdValue(specialty)],
        start_date=datetime.date(2030, 1, 7),
        time_range=WatchTimeRange("08:00:00-*"),
        type=WatchType.STANDARD,
        account="kid",
    )


FILTERS = {
    "regions": [{"id": "204", "value": "Warszawa"}],
    "specialties": [
        {"id": "158", "value": "Pediatra - dzieci chore"},
        {"id": "132", "value": "Pediatra - dzieci zdrowe"},
    ],
}


def _service(rows, filters=FILTERS):
    db = SqliteDbClient(":memory:")
    db.get_watches = lambda: [_watch(*r) for r in rows]
    api = MediAPI(MagicMock(), alias="main")
    api.find_filters = AsyncMock(return_value=filters)
    return WatchService(api_client=api, db_client=db), api, db


async def test_get_all_watches_does_not_call_api():
    service, api, _ = _service([(1, 158)])

    watches = await service.get_all_watches()

    assert watches[0].specialty[0].value is None
    api.find_filters.assert_not_awaited()


async def test_names_are_fetched_once_and_survive_restart():
    service, api, db = _service([(1, 158)])

    await service.refresh_name_cache()
    await service.refresh_name_cache()
    restarted = WatchService(api_client=MediAPI(MagicMock(), alias="main"), db_client=db)
    watches = await restarted.get_all_watches()

    assert api.find_filters.await_count == 1
    assert watches[0].specialty[0].value == "Pediatra - dzieci chore"
    assert watches[0].region.value == "Warszawa"


async def test_name_cache_is_per_account():
    service, _, db = _service([(1, 158)])
    await service.refresh_name_cache()

    assert db.get_cached_names("other") == {}


async def test_new_specialty_uses_cached_names_from_earlier_fetch():
    rows = [(1, 158)]
    service, api, _ = _service(rows)
    await service.refresh_name_cache()

    rows[0] = (1, 132)
    await service.refresh_name_cache()

    assert api.find_filters.await_count == 1
    assert (await service.get_all_watches())[0].specialty[0].value == "Pediatra - dzieci zdrowe"


async def test_stale_names_are_refetched():
    service, api, db = _service([(1, 158)])
    old = datetime.datetime.now() - NAME_CACHE_TTL - datetime.timedelta(minutes=1)
    db.save_cached_names("kid", "regions", {"204": "Warszawa"}, old)
    db.save_cached_names("kid", "specialties", {"158": "Pediatra"}, old)

    await service.refresh_name_cache()

    assert api.find_filters.await_count == 1
    assert (await service.get_all_watches())[0].specialty[0].value == "Pediatra - dzieci chore"


async def test_failed_fetch_keeps_previous_names():
    service, _, db = _service([(1, 158)], filters={})
    db.save_cached_names("kid", "specialties", {"158": "Pediatra"}, datetime.datetime(2020, 1, 1))

    await service.refresh_name_cache()

    assert (await service.get_all_watches())[0].specialty[0].value == "Pediatra"


def test_timeout_session_sets_default_timeout(monkeypatch):
    seen = {}

    def fake_request(self, method, url, **kwargs):
        seen.update(kwargs)

    monkeypatch.setattr("requests.Session.request", fake_request)
    TimeoutSession().get("https://example.invalid")

    assert seen["timeout"] == DEFAULT_TIMEOUT


async def test_concurrent_reauth_refreshes_token_once():
    auth = MagicMock()
    auth.refresh_token = "rt"
    auth.headers = {"Authorization": "new"}

    async def refresh():
        await asyncio.sleep(0.01)
        return True

    auth.refresh_access_token = AsyncMock(side_effect=refresh)
    client = HTTPClient(auth)
    client.headers = {"Authorization": "old"}

    await asyncio.gather(client.re_auth(), client.re_auth(), client.re_auth())

    assert auth.refresh_access_token.await_count == 1
    assert client.headers == {"Authorization": "new"}


async def test_daemon_keeps_running_when_startup_login_fails():
    from src.app.medicony_app import MediCony

    app = MediCony.__new__(MediCony)
    app.config = MagicMock(persist_login_sessions=False)
    app.medicine_app = None
    app.medicover_app = MagicMock()
    app.medicover_app.authenticate = AsyncMock(side_effect=ConnectionError("Medicover down"))
    shutdown = asyncio.Event()

    async def search():
        shutdown.set()

    app.medicover_app.search_appointments = AsyncMock(side_effect=search)
    app.medicover_app.watch_service.refresh_name_cache = AsyncMock()

    await app.daemon_mode(1, shutdown)

    app.medicover_app.search_appointments.assert_awaited_once()


async def test_login_request_does_not_block_event_loop():
    from src.medicover.auth import Authenticator

    auth = Authenticator.__new__(Authenticator)
    auth.headers = {}
    auth.session = MagicMock()
    auth.session.get.side_effect = lambda *a, **k: time.sleep(0.3)
    ticks = 0

    async def ticker():
        nonlocal ticks
        while True:
            await asyncio.sleep(0.02)
            ticks += 1

    task = asyncio.create_task(ticker())
    with patch("src.medicover.auth.random.randint", return_value=0):
        await auth.slack_get("https://example.invalid")
    task.cancel()

    assert ticks >= 5


async def test_name_cache_refreshes_even_when_search_fails():
    from src.app.medicony_app import MediCony

    app = MediCony.__new__(MediCony)
    app.config = MagicMock(persist_login_sessions=False)
    app.medicine_app = None
    app.medicover_app = MagicMock()
    app.medicover_app.authenticate = AsyncMock()
    shutdown = asyncio.Event()
    app.medicover_app.search_appointments = AsyncMock(side_effect=TimeoutError("read timeout"))

    async def refresh():
        shutdown.set()

    app.medicover_app.watch_service.refresh_name_cache = AsyncMock(side_effect=refresh)

    await app.daemon_mode(1, shutdown)

    app.medicover_app.watch_service.refresh_name_cache.assert_awaited_once()
