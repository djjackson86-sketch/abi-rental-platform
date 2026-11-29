"""Bearing service counts the days a hire was CHARGED, not the scan times.

Client rule (Nov 2026): "measure it by the days charged and exclude extra hours",
and a hire shorter than 24 hours still counts as a day. The point of these tests
is that no pickup/return scan can move or delete a hire from the count - staff
regularly forget to scan a collection and the customer collects the next day.
"""
from datetime import datetime, timedelta

import pytest

from app import create_app
from app.db import get_db
from app.services import trailer_service


@pytest.fixture
def app(tmp_path):
    return create_app({"TESTING": True, "DATABASE": str(tmp_path / "charged.db"),
                       "TURSO_DATABASE_URL": "", "SECRET_KEY": "test-only",
                       "ADMIN_PASSWORD": "admin123"})


def seed(app, interval=30):
    with app.app_context():
        db = get_db()
        group = db.execute("INSERT INTO product_groups (name,created_at,updated_at) "
                           "VALUES ('3.7m Utility Trailer - 2.5 ton','','')").lastrowid
        unit = db.execute("""INSERT INTO products (name,sku,registration,branch_id,product_group_id,
                             tracking_method,created_at) VALUES ('Trailer','051','MR 72 WT GP',1,?,'individual','')""",
                          (group,)).lastrowid
        trailer_service.save_bearing_interval(group, str(interval))
        return unit


def hire(app, unit, status, start, end, *, picked_up="", extra_hours=0, revised="", returned=""):
    with app.app_context():
        db = get_db()
        oid = db.execute("""INSERT INTO orders (order_number,status,picked_up_at,start_at,end_at,
                              extra_hours,return_revised_at,hire_returned_at,collect_branch_id,created_at)
                            VALUES (lower(hex(randomblob(8))),?,?,?,?,?,?,?,1,'')""",
                         (status, picked_up, start, end, extra_hours, revised, returned)).lastrowid
        db.execute("INSERT INTO order_items (order_id,product_id,quantity) VALUES (?,?,1)", (oid, unit))
        db.commit()
        return oid


def used(app, unit, as_of):
    with app.app_context():
        return trailer_service.bearing_usage(as_of=as_of)[unit]


def test_next_day_collection_and_extra_hours_count_as_the_booked_day(app):
    """The real 051 hire: booked Thu 11:30 -> Fri 15:30, collected Fri 16:24, +4h."""
    unit = seed(app)
    hire(app, unit, "returned", "2026-11-05T11:30", "2026-11-06T15:30",
         picked_up="2026-11-06T16:24:40", extra_hours=4, revised="2026-11-06T16:27:43")
    unit_state = used(app, unit, datetime(2026, 11, 29))
    assert unit_state["used_days"] == 1
    assert unit_state["unverified_hires"] == 0


def test_return_scan_before_booked_end_is_not_dropped(app):
    """A counter scan that lands before the booked return used to read as an
    impossible hire ('returned before collected') and vanish from the count."""
    unit = seed(app)
    hire(app, unit, "returned", "2026-10-19T16:00", "2026-10-20T16:00",
         picked_up="2026-10-21T08:34:12", revised="2026-10-21T08:34:50")
    unit_state = used(app, unit, datetime(2026, 11, 29))
    assert unit_state["used_days"] == 1 and unit_state["unverified_hires"] == 0


def test_extra_hours_never_add_a_day(app):
    unit = seed(app)
    hire(app, unit, "returned", "2026-01-01T08:00", "2026-01-03T08:00", extra_hours=6,
         revised="2026-01-03T14:00")
    hire(app, unit, "returned", "2026-01-05T08:00", "2026-01-06T08:00")
    assert used(app, unit, datetime(2026, 2, 1))["used_days"] == 3


def test_short_hire_still_counts_one_day(app):
    unit = seed(app)
    hire(app, unit, "returned", "2026-01-01T08:00", "2026-01-01T11:00")
    assert used(app, unit, datetime(2026, 2, 1))["used_days"] == 1


def test_early_return_counts_the_booked_days(app):
    unit = seed(app)
    hire(app, unit, "returned", "2026-01-01T08:00", "2026-01-10T08:00", returned="2026-01-03T08:00")
    assert used(app, unit, datetime(2026, 2, 1))["used_days"] == 9


def test_hire_still_out_keeps_counting_to_today(app):
    unit = seed(app)
    hire(app, unit, "started", "2026-01-01T08:00", "2026-01-02T08:00")
    assert used(app, unit, datetime(2026, 1, 2, 8))["used_days"] == 1
    # 4 days 1 hour out -> the partial day rounds up
    assert used(app, unit, datetime(2026, 1, 5, 9))["used_days"] == 5


def test_records_without_booked_dates_are_surfaced_not_guessed(app):
    unit = seed(app)
    hire(app, unit, "returned", "2026-01-03T10:00", "2026-01-02T10:30")
    hire(app, unit, "returned", "2026-01-03T10:00", "not-a-date")
    state = used(app, unit, datetime(2026, 2, 1))
    assert (state["used_days"], state["unverified_hires"]) == (0, 2)


def test_bearing_service_still_resets_the_charged_days(app):
    unit = seed(app)
    hire(app, unit, "returned", "2026-01-01T08:00", "2026-01-11T08:00")
    with app.app_context():
        get_db().execute("""INSERT INTO trailer_service_history (product_id,service_type,service_date,created_at)
                            VALUES (?, 'Bearing service', '2026-01-06', '2026-01-06T12:00')""", (unit,))
        get_db().commit()
    assert used(app, unit, datetime(2026, 2, 1))["used_days"] == 5
