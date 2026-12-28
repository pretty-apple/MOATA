"""대역: make_quote, 단독 후보, 기사 요청 생성(#106), #91·#93 표시."""
import os

import pytest
from test_dispatch_quoting import hold, party_only
from test_dispatch_store import counts, dsn, run, w  # noqa: F401
from test_dispatch_views import request_view, trip_view

from dispatch import admin, expiry, views

pytestmark = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")


def current(w):
    return run(w, lambda c: views.driver_current(c, "D-V1", request_view, trip_view))


def detail(w):
    return run(w, lambda c: admin.call_detail(c, "OP-1", "C-1042"))


def test_party_only_from_hold_to_expiry(w):
    w.add("operators", operator_id="OP-1", auth_subject="op", password_hash="x", display_name="이하늘", role="DRIVER_REVIEWER")
    proposal = hold(w, *party_only(w))["data"]["proposal_id"]
    assert detail(w)["proposal"]["status"] == "DRIVER_PENDING" and detail(w)["call_status"] == "PROVISIONAL"

    w.add("driver_requests", proposal_id=proposal, attempt_no=1, shift_id="S-V1", driver_id="D-V1", vehicle_id="V1",
          requested_at=w.at("13:04:02"), expires_at=w.at("13:04:17"))
    assert current(w)["pending_request"]["can_respond"] is True
    with pytest.raises(views.ViewError) as e:
        run(w, lambda c: views.assignment(c, "M-P1", "C-1042"))
    assert e.value.reason == "ASSIGNMENT_NOT_READY"

    w.set("13:05:32")
    assert current(w)["pending_request"] is None or current(w)["pending_request"]["can_respond"] is False
    run(w, lambda c: expiry.settle(c))
    assert counts(w)[3] == 0
    assert detail(w)["call_status"] != "PROVISIONAL"
