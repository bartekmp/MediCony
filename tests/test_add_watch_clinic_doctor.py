"""Clinic and doctor chosen when adding a watch are persisted."""

import datetime

from src.medicover.services.watch_service import WatchService
from tests.test_db import SqliteDbClient


class DummyAPI:
    async def update_watch_metadata(self, watch):
        return


def _add(service, **ids):
    return service.add_watch(
        region=204,
        city="Warszawa",
        specialty=[158],
        start_date=datetime.date(2030, 1, 1),
        time_range="08:00:00-*",
        auto_book=False,
        **ids,
    )


def test_bot_and_cli_keyword_names_keep_clinic_and_doctor():
    db = SqliteDbClient(":memory:")
    service = WatchService(api_client=DummyAPI(), db_client=db)  # type: ignore[arg-type]

    watch = db.get_watch(_add(service, clinic_id=111, doctor_id=222))

    assert watch.clinic.id == 111
    assert watch.doctor.id == 222


def test_short_keyword_names_still_work():
    db = SqliteDbClient(":memory:")
    service = WatchService(api_client=DummyAPI(), db_client=db)  # type: ignore[arg-type]

    watch = db.get_watch(_add(service, clinic=111, doctor=222))

    assert watch.clinic.id == 111
    assert watch.doctor.id == 222
