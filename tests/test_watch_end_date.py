"""Notifications stay within the watch end date."""

import datetime
from unittest.mock import MagicMock, patch

import pytest

from src.app.medicover_app import MedicoverApp
from src.id_value_util import IdValue
from src.medicover.appointment import Appointment
from src.medicover.watch import Watch, WatchTimeRange, WatchType


def _slot(day: int) -> Appointment:
    return Appointment.initialize(
        IdValue(10, "Clinic"), f"2030-01-{day:02d}T09:00:00", IdValue(20, "Doctor"), IdValue(158, "Pediatra")
    )


def _watch(end_date: datetime.date | None) -> Watch:
    return Watch(
        id=7,
        region=IdValue(204),
        city="Warszawa",
        specialty=[IdValue(158, "Pediatra")],
        start_date=datetime.date(2030, 1, 1),
        end_date=end_date,
        time_range=WatchTimeRange("00:00:00-*"),
        type=WatchType.STANDARD,
    )


@pytest.mark.parametrize("end_date,days", [(datetime.date(2030, 1, 5), [4, 5]), (None, [4, 5, 6])])
@patch("src.app.medicover_app.notify")
def test_slots_after_the_end_date_are_neither_saved_nor_reported(notify, end_date, days):
    app = MedicoverApp.__new__(MedicoverApp)
    app.db_client = MagicMock()
    app.db_client.save_appointments_and_filter_old.side_effect = lambda appointments: appointments

    app.filter_and_notify(_watch(end_date), [_slot(4), _slot(5), _slot(6)])

    saved = app.db_client.save_appointments_and_filter_old.call_args.args[0]
    assert [a.date_time.day for a in saved] == days
    assert [a.date_time.day for a in notify.call_args.args[0]] == days
