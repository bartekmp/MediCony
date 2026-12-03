"""Exclusions typed as text are persisted when adding a watch."""

import datetime

from src.medicover.services.watch_service import WatchService
from tests.test_db import SqliteDbClient


def test_exclusions_string_is_persisted():
    db = SqliteDbClient(":memory:")
    service = WatchService(api_client=None, db_client=db)  # type: ignore[arg-type]

    watch_id = service.add_watch(
        region=204,
        city="Warszawa",
        specialty=[158],
        start_date=datetime.date(2030, 1, 1),
        time_range="08:00:00-*",
        auto_book=False,
        exclusions="clinic:111,222;doctor:333",
    )

    assert db.get_watch(watch_id).exclusions == {"clinic": ["111", "222"], "doctor": ["333"]}
