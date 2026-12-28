import os

import pytest
from test_dispatch_views import confirm, dsn, run, w  # noqa: F401

from dispatch import recipients

needs_db = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")


def members(w, seq=1, shift="S-V1"):
    return [m for m, _ in run(w, recipients.location_messages, shift, seq)]


@needs_db
def test_recipients(w):
    confirm(w)
    out = run(w, recipients.location_messages, "S-V1", 1)
    assert [m for m, _ in out] == ["M-P1", "M-P2", "M-P3"]
    assert set(out[0][1]) == {"trip_id", "seq", "recorded_at", "lat", "lng", "heading_degrees", "eta_seconds"}


@needs_db
@pytest.mark.parametrize("change, left", [
    ("update trip_passengers set status = 'ALIGHTED' where participant_id = 'P1'", ["M-P2", "M-P3"]),
    ("update trip_parties set left_at = '2026-12-24T13:04:00Z' where call_id = 'C-1042'", ["M-P3"]),
    ("update calls set status = 'CANCELED' where call_id = 'C-1043'", ["M-P1", "M-P2"]),
    ("update trips set status = 'COMPLETED'", []),
    ("update shifts set duty_status = 'ONLINE'", []),
    ("update dispatch_presence set seq = 2", [])])
def test_dropped(w, change, left):
    confirm(w)
    w.sql(change)
    assert members(w) == left


def event(version, name=None, scope="CALL"):
    return {"event_id": name or f"e{version}", "scope": scope, "scope_id": "c1", "state_version": version}


def test_reconnect_rules():
    versions, seen = {("CALL", "c1"): 3}, set()
    steps = [recipients.next_step(versions, seen, e) for e in
             (event(4), event(4), event(3, "old"), event(6), event(5), event(1, scope="SHIFT"))]
    assert steps == ["apply", "drop", "drop", "refetch", "apply", "refetch"]
    assert versions == {("CALL", "c1"): 5}
