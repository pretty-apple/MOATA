import pytest
from test_accounts import join_driver  # noqa: F401
from test_drivers import applied, approved, change, decide, folder, new_plate, numbers, operator, start_shift  # noqa: F401

POINT, AT = "SRID=4326;POINT(127.07 37.51)", "2026-12-24T13:00:00Z"
SUBLISTS = ("applications", "calls", "cases", "trips", "vehicle-registrations")


@pytest.fixture
def add(api):
    def go(table, **columns):
        names, marks = ", ".join(columns), ", ".join(["%s"] * len(columns))
        return api.sql(f"insert into {table} ({names}) values ({marks}) returning *", *columns.values())[0][0]
    return go


@pytest.fixture
def get(api, operator):  # noqa: F811
    token = operator("ADMIN")["access_token"]

    def go(path, status=200, error=None, **params):
        return api("GET", f"/admin/{path}", token, status, error, params=params)
    return go


@pytest.fixture
def trip(api, add):
    def go(me, status="COMPLETED", riders=("ALIGHTED",), duty="OFFLINE", **columns):
        shift = start_shift(api, me, "ONLINE")
        api.sql("update shifts set duty_status = %s, offline_at = case when %s = 'OFFLINE' then now() end where shift_id = %s", duty, duty, shift)
        proposal = add("proposals", shift_id=shift, pickup_at=AT, expires_at=AT, status="CONFIRMED", route_plan="{}", entrance="1번 출구")
        policy = add("fare_policies", policy_name=f"정책 {next(numbers)}", version=1, region="서울", valid_from=AT, eligibility="{}", fare_rule="{}")
        plate = me["app"]["vehicle"]["plate_number"]
        trip_id = add("trips", **{"shift_id": shift, "final_proposal_id": proposal, "status": status, "plate_shown": plate, "assigned_at": AT, **columns})
        calls = []
        for rider in riders:
            party = add("parties", party_status="ACTIVE", mode="EXTERNAL_POOL")
            person = add("party_members", party_id=party, member_id=add("members", phone=f"0107777{next(numbers):04d}", name="김윤서",
                         gender="FEMALE", birth_date="2001-03-15"), role="REPRESENTATIVE", invite_status="ACCEPTED", invite_seq=1)
            call = add("calls", party_id=party, policy_id=policy, origin=POINT, origin_name="잠실역", mode="EXTERNAL_POOL", payment_type="CARD",
                       request_key=f"back-{next(numbers)}")
            add("offer_parties", proposal_id=proposal, call_id=call, solo_est=15000, pooled_est=9000, detour=3, wait=5)
            joined = add("trip_parties", trip_id=trip_id, accepted_proposal_id=proposal, call_id=call, pin_ref="p")
            add("trip_passengers", trip_party_id=joined, participant_id=person, status=rider)
            calls.append(call)
        return {"trip_id": trip_id, "shift_id": shift, "proposal_id": proposal, "calls": calls}
    return go


def test_permission(api, get, approved, operator):  # noqa: F811
    driver = f"/admin/drivers/{approved()['driver_id']}"
    for role, denied in (("CUSTOMER_SUPPORT", ["/admin/audit-logs", "/admin/audit-logs/aud_1"]),
                         ("DRIVER_REVIEWER", ["/admin/audit-logs", "/admin/audit-logs/aud_1", f"{driver}/cases"])):
        op = operator(role)
        for path in ["/admin/audit-logs", "/admin/audit-logs/aud_1", "/admin/drivers", driver, *(f"{driver}/{s}" for s in SUBLISTS)]:
            if path in denied:
                api("GET", path, op["access_token"], 403, "PERMISSION_DENIED")
            else:
                api("GET", path, op["access_token"])
        assert {i["target_id"] for i in get("audit-logs", operator_id=op["operator_id"], action_group="DENIED", size=100)["items"]} \
            == {f"/api/v1{path}" for path in denied}
        api("GET", "/admin/trips/trip_none", op["access_token"], 404, "TRIP_NOT_FOUND")
    for path in ("audit-logs", "drivers", "trips/trip_1"):
        api("GET", f"/admin/{path}", None, 401, "UNAUTHORIZED")


def test_driver_token_is_not_operator(api, approved):  # noqa: F811
    api("GET", "/admin/drivers", approved()["access_token"], 401, "UNAUTHORIZED")


def test_audit_logs(api, get, applied, operator):  # noqa: F811
    me, op = applied(), operator()
    decide(api, op, me["app"], "REJECTED", reason="반려")
    mine = {"operator_id": op["operator_id"]}
    page = get("audit-logs", **mine)
    assert [(i["action"], i["target_type"], i["result"]) for i in page["items"]] \
        == [("APPLICATION_DECIDE", "APPLICATION", "SUCCEEDED"), ("LOGIN", "OPERATOR", "SUCCEEDED")]
    assert page["total_count"] == 2
    assert set(page["items"][0]) == {"audit_id", "operator_id", "action", "target_type", "target_id", "result", "created_at"}
    assert [i["action"] for i in get("audit-logs", **mine, page=2, size=1)["items"]] == ["LOGIN"]
    assert [i["action"] for i in get("audit-logs", **mine, action_group="CHANGE")["items"]] == ["APPLICATION_DECIDE"]
    app_id = me["app"]["application_id"]
    assert get("audit-logs", target_type="APPLICATION", target_id=app_id)["total_count"] == 1
    assert get("audit-logs", target_type="DRIVER", target_id=app_id)["total_count"] == 0
    assert get("audit-logs", **mine, **{"from": "2999-01-01T00:00:00Z"})["total_count"] == 0
    assert get("audit-logs", **mine, to="2000-01-01T00:00:00Z")["total_count"] == 0
    seen = get(f"audit-logs/{page['items'][0]['audit_id']}")
    assert seen == {**page["items"][0], "reason": "반려", "before": {"status": "SUBMITTED"}, "after": {"status": "REJECTED"}}
    assert get(f"audit-logs/{page['items'][1]['audit_id']}")["before"] is None
    get("audit-logs/aud_none", 404, "AUDIT_LOG_NOT_FOUND")
    for bad in ({"action_group": "X"}, {"from": "2026-01-01T00:00:00"}, {"size": 101}, {"page": 0}):
        get("audit-logs", 400, "INVALID_REQUEST", **bad)


def test_failed_login_is_listed(api, get):
    account = f"none-{next(numbers)}"
    api("POST", "/admin/auth/sessions", None, 401, "INVALID_CREDENTIALS", json={"operator_account": account, "password": "wrong-pass-1"})
    [found] = get("audit-logs", target_id=account)["items"]
    assert (found["operator_id"], found["action"], found["result"]) == (None, "LOGIN", "FAILED")


def test_search_drivers(api, get, approved, applied):  # noqa: F811
    me, waiting = approved(), applied()
    no = api.sql("update drivers set name = '한 가람', affiliation = '한빛운수' where driver_id = %s returning driver_no", me["driver_id"])[0][0]
    waiting_no = f"D-{api.sql('select driver_no from drivers where driver_id = %s', waiting['driver_id'])[0][0]:04d}"
    plate = me["app"]["vehicle"]["plate_number"]

    def ids(**params):
        found = get("drivers", size=100, **params)
        assert found["total_count"] == len(found["items"])
        return [i["driver_id"] for i in found["items"]]
    for keyword in (f"D-{no:04d}", str(no), "한가람", plate, plate.replace(" ", "")):
        assert me["driver_id"] in ids(keyword=keyword), keyword
    assert ids(keyword="한가람") == [me["driver_id"]] == ids(affiliation="한빛")
    assert ids(keyword="%") == [] == ids(affiliation="_")
    assert ids(keyword=waiting_no, account_status="PENDING") == [waiting["driver_id"]] and ids(keyword="한가람", account_status="PENDING") == []
    assert ids(keyword=waiting_no, duty_status="OFFLINE") == [waiting["driver_id"]] and ids(keyword="한가람", duty_status="OFFLINE") == [me["driver_id"]]
    start_shift(api, me, "ON_TRIP")
    assert ids(keyword="한가람", duty_status="ON_TRIP") == [me["driver_id"]] and ids(keyword="한가람", duty_status="OFFLINE") == []
    assert get("drivers", keyword="한가람")["items"] == [{
        "driver_id": me["driver_id"], "driver_no": f"D-{no:04d}", "display_name": "한 가람", "affiliation": "한빛운수",
        "approval_status": "APPROVED", "account_status": "ACTIVE", "duty_status": "ON_TRIP", "plate_number": plate}]
    [found] = get("drivers", keyword=waiting_no)["items"]
    assert (found["driver_id"], found["plate_number"]) == (waiting["driver_id"], None)
    for bad in ({"duty_status": "X"}, {"account_status": "X"}, {"size": 0}):
        get("drivers", 400, "INVALID_REQUEST", **bad)


def test_driver_detail(api, get, approved, applied):  # noqa: F811
    me = approved()
    seen = get(f"drivers/{me['driver_id']}")
    assert seen["phone"] == f"010-****-{me['phone'][-4:]}" and seen["approved_at"].endswith("Z")
    car = api("GET", "/driver/vehicle-registrations/current", me["access_token"])
    assert seen["vehicle"] == {k: car[k] for k in ("registration_id", "plate_number", "taxi_type", "capacity")}
    assert (seen["plate_number"], seen["duty_status"]) == (car["plate_number"], "OFFLINE")
    assert me["phone"] not in str(seen)
    [log] = get("audit-logs", target_type="DRIVER", target_id=me["driver_id"])["items"]
    assert log["action"] == "DRIVER_READ"
    assert api.sql("select action_group from audit_logs where audit_id = %s", log["audit_id"]) == [(None,)]
    waiting = get(f"drivers/{applied()['driver_id']}")
    assert (waiting["vehicle"], waiting["plate_number"], waiting["approved_at"]) == (None, None, None)


def test_driver_not_found(get):
    for path in ("", *(f"/{s}" for s in SUBLISTS)):
        get(f"drivers/drv_none{path}", 404, "DRIVER_NOT_FOUND")


def test_bad_id(get):
    for path in ("audit-logs", "drivers", "trips"):
        get(f"{path}/a%00", 400, "INVALID_REQUEST")


def test_party_moved_to_other_car_is_not_counted(api, get, approved, trip):  # noqa: F811
    made = trip(approved(), "ASSIGNED", ("WAITING", "WAITING"), duty="ASSIGNED")
    left = "update trip_parties set left_at = '2026-12-24T13:02:00Z' where trip_id = %s"

    def counts():
        seen = get(f"trips/{made['trip_id']}")
        return seen["party_count"], seen["passenger_count"]
    assert counts() == (2, 2)
    api.sql(left + " and call_id = %s", made["trip_id"], made["calls"][0])
    assert counts() == (1, 1)
    api.sql("update trips set status = 'CANCELED' where trip_id = %s", made["trip_id"])
    api.sql(left, made["trip_id"])
    assert counts() == (2, 2)
    api.sql("update trips set status = 'INTERRUPTED', started_at = '2026-12-24T13:10:00Z' where trip_id = %s", made["trip_id"])
    api.sql("update trip_parties set left_at = '2026-12-24T13:20:00Z' where trip_id = %s and call_id = %s", made["trip_id"], made["calls"][1])
    api.sql("update trip_passengers set status = 'BOARDED' where trip_party_id in (select trip_party_id from trip_parties where call_id = %s)", made["calls"][1])
    assert counts() == (1, 1)


def test_applications(api, get, approved, operator):  # noqa: F811
    me = approved()
    second = change(api, me)
    found = get(f"drivers/{me['driver_id']}/applications")
    assert [(i["application_id"], i["type"], i["status"]) for i in found["items"]] \
        == [(second["application_id"], "VEHICLE_CHANGE", "SUBMITTED"), (me["app"]["application_id"], "SIGNUP", "APPROVED")]
    assert set(found["items"][0]) == {"application_id", "type", "driver_id", "status", "submitted_at", "reviewed_at", "version"}
    assert found["total_count"] == 2
    assert get(f"drivers/{me['driver_id']}/applications", page=2, size=1)["items"] == found["items"][1:]


def test_registrations_stay_with_first_driver(api, get, approved, applied, operator):  # noqa: F811
    first, op = approved(), operator()
    plate = first["app"]["vehicle"]["plate_number"]
    decide(api, op, change(api, first))
    second = applied(plate)
    decide(api, op, second["app"])
    path = f"drivers/{first['driver_id']}/vehicle-registrations"
    now, old = get(path)["items"]
    assert (old["plate_number"], now["valid_to"]) == (plate, None) and old["valid_to"] == now["valid_from"]
    assert set(old) == {"registration_id", "plate_number", "taxi_type", "capacity", "valid_from", "valid_to"}
    assert get(f"drivers/{second['driver_id']}/vehicle-registrations")["total_count"] == 1
    api.sql("update registrations set valid_from = '2026-01-01Z', valid_to = '2026-02-01Z' where registration_id = %s", old["registration_id"])
    api.sql("update registrations set valid_from = '2026-02-01Z' where registration_id = %s", now["registration_id"])
    for at, expected in (("2025-12-31T23:59:59Z", []), ("2026-01-01T00:00:00Z", [old]), ("2026-02-01T00:00:00Z", [now]), ("2026-06-01T09:00:00+09:00", [now])):
        assert [i["registration_id"] for i in get(path, at=at)["items"]] == [i["registration_id"] for i in expected]
    get(path, 400, "INVALID_REQUEST", at="어제")


def test_calls(api, add, get, approved, trip):  # noqa: F811
    me, other = approved(), approved()
    made = trip(me, riders=("ALIGHTED", "ALIGHTED"))
    ask = {"proposal_id": made["proposal_id"], "expires_at": AT}
    shift = start_shift(api, other, "ONLINE")
    [(driver, vehicle)] = api.sql("select driver_id, vehicle_id from shifts where shift_id = %s", shift)
    add("driver_requests", **ask, attempt_no=1, shift_id=shift, driver_id=driver, vehicle_id=vehicle, requested_at="2026-12-24T12:59:00Z",
        closed_at=AT, close_reason="TIMEOUT")
    add("driver_requests", **ask, attempt_no=2, shift_id=made["shift_id"], requested_at=AT, decision="ACCEPTED", replied_at="2026-12-24T13:00:08Z")
    path = f"drivers/{me['driver_id']}/calls"
    [found] = get(path)["items"]
    assert sorted(found.pop("call_ids")) == sorted(made["calls"])
    assert found == {"proposal_id": made["proposal_id"], "attempt_no": 2, "decision": "ACCEPTED", "requested_at": AT, "replied_at": "2026-12-24T13:00:08Z"}
    [silent] = get(f"drivers/{other['driver_id']}/calls")["items"]
    assert (silent["attempt_no"], silent["decision"], silent["replied_at"]) == (1, None, None)
    assert get(path, **{"from": AT})["total_count"] == 1 and get(path, to=AT)["total_count"] == 0


def test_cases(api, add, get, approved, operator, trip):  # noqa: F811
    me, op = approved(), operator("ADMIN")
    driver = me["driver_id"]
    member = add("members", phone=f"0108888{next(numbers):04d}", name="김윤서", gender="FEMALE", birth_date="2001-03-15")

    def case(day, **kw):
        return add("cases", **{"member_id": member, "kind": "REPORT", "category": "DRIVING", "original": "난폭 운전이에요. " * 20,
                               "created_at": f"2026-12-{day}T00:00:00Z", **kw})
    linked, reported, by_trip, acted, unrelated = case(24), case(23, member_id=None, driver_id=driver, kind="FOUND"), case(22), case(21), case(20)
    add("case_links", case_id=linked, driver_id=driver, relation="SUBJECT")
    add("case_links", case_id=linked, driver_id=driver, relation="SUBJECT")
    add("case_links", case_id=by_trip, trip_id=trip(me)["trip_id"], relation="TRIP")
    add("case_links", case_id=unrelated, driver_id=approved()["driver_id"], relation="SUBJECT")
    signal = add("signals", case_id=acted, driver_id=driver, evidence="{}", status="ACTIONED")
    sanction = add("sanctions", signal_id=signal, operator_id=op["operator_id"], driver_id=driver, source_type="MANUAL", action="WARNING", status="ISSUED", reason="난폭 운전")
    path = f"drivers/{driver}/cases"
    found = get(path)
    assert [(i["case_id"], i["relation"], i["sanction_id"]) for i in found["items"]] \
        == [(linked, "SUBJECT", None), (reported, "REPORTER", None), (by_trip, "TRIP", None), (acted, "SUBJECT", sanction)]
    assert found["total_count"] == 4
    first, second = found["items"][:2]
    assert (first["reporter_type"], first["reporter_id"], second["reporter_type"], second["reporter_id"]) == ("CUSTOMER", member, "DRIVER", driver)
    assert first["case_no"].startswith("S-") and second["case_no"].startswith("F-") and first["summary"].startswith("난폭 운전이에요.") and len(first["summary"]) == 100
    assert set(first) == {"case_id", "case_no", "kind", "category", "summary", "reporter_type", "reporter_id", "assignee_id", "priority",
                          "status", "version", "created_at", "relation", "sanction_id"}
    assert get(path, **{"from": "2026-12-22T00:00:00Z", "to": "2026-12-24T00:00:00Z"})["total_count"] == 2
    api.sql("update sanctions set status = 'REVOKED', revoked_at = now() where sanction_id = %s", sanction)
    assert get(path)["items"][3]["sanction_id"] is None


def test_trips(api, get, approved, trip):  # noqa: F811
    me = approved()
    done = trip(me, riders=("ALIGHTED", "NO_SHOW", "WAITING"), started_at="2026-12-24T13:10:00Z", ended_at="2026-12-24T13:40:00Z", assigned_at="2026-12-24T13:05:00Z")
    canceled = trip(me, "CANCELED", ("WAITING", "NO_SHOW"), assigned_at="2026-12-24T14:05:00Z")
    trip(me, "ASSIGNED", duty="ASSIGNED")
    trip(approved())
    path = f"drivers/{me['driver_id']}/trips"
    found = get(path)
    assert [(i["trip_id"], i["status"], i["party_count"], i["passenger_count"]) for i in found["items"]] \
        == [(canceled["trip_id"], "CANCELED", 2, 1), (done["trip_id"], "COMPLETED", 3, 1)]
    assert found["total_count"] == 2
    item = found["items"][1]
    assert (item["driver_id"], item["plate_number"], item["started_at"]) == (me["driver_id"], me["app"]["vehicle"]["plate_number"], "2026-12-24T13:10:00Z")
    assert item["trip_no"].startswith("T-") and found["items"][0]["started_at"] is None
    assert get(path, to="2026-12-24T14:05:00Z")["total_count"] == 1


def test_trip_detail(api, add, get, approved, operator, trip):  # noqa: F811
    me = approved()
    old = get(f"drivers/{me['driver_id']}")["vehicle"]
    shown = new_plate()
    made = trip(me, "INTERRUPTED", plate_shown=shown, interruption_reason="VEHICLE_BREAKDOWN", started_at=AT)["trip_id"]
    add("trip_stops", trip_id=made, sequence=1, kind="DROPOFF", name="선릉역", location=POINT)
    add("trip_stops", trip_id=made, sequence=0, kind="PICKUP", name="B구역 3번 칸", location=POINT, arrived_at=AT)
    decide(api, operator(), change(api, me))
    seen = get(f"trips/{made}")
    assert seen["stops"] == [{"sequence": 0, "kind": "PICKUP", "name": "B구역 3번 칸", "arrived_at": AT},
                             {"sequence": 1, "kind": "DROPOFF", "name": "선릉역", "arrived_at": None}]
    assert (seen["plate_number"], seen["shown_plate_number"], seen["registration_id"]) == (old["plate_number"], shown, old["registration_id"])
    assert (seen["interruption_reason"], seen["driver_id"], seen["passenger_count"]) == ("VEHICLE_BREAKDOWN", me["driver_id"], 1)
    get("trips/trip_none", 404, "TRIP_NOT_FOUND")


def test_case_and_trip_reads_are_audited(api, get, approved, trip):  # noqa: F811
    me = approved()
    made = trip(me)
    get(f"drivers/{me['driver_id']}/cases")
    get(f"trips/{made['trip_id']}")
    assert [i["action"] for i in get("audit-logs", target_type="DRIVER", target_id=me["driver_id"])["items"]] == ["DRIVER_CASES_READ"]
    assert [i["action"] for i in get("audit-logs", target_type="TRIP", target_id=made["trip_id"])["items"]] == ["TRIP_READ"]
