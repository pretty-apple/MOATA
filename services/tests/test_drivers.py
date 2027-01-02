import asyncio
from concurrent.futures import ThreadPoolExecutor
from itertools import count
from types import SimpleNamespace

import pytest
from core.http import ApiError
from core.passwords import hash_now
from test_accounts import PW, join_driver, key, new_phone  # noqa: F401

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 20
KINDS = ["DRIVER_LICENSE", "DRIVER_PHOTO", "TAXI_LICENSE", "VEHICLE_REGISTRATION"]
HASH = hash_now(PW)
numbers = count(1000)


def new_plate():
    return f"서울 33바 {next(numbers)}"  # 32바는 test_boarding이 쓴다


@pytest.fixture(autouse=True)
def folder(tmp_path, monkeypatch):
    from drivers import files
    monkeypatch.setattr(files, "FOLDER", tmp_path)
    monkeypatch.setattr(files, "BUCKET", None)
    return tmp_path


@pytest.fixture
def operator(api):
    def go(role="DRIVER_REVIEWER"):
        account = f"op-{next(numbers)}"
        api.sql("insert into operators (auth_subject, password_hash, display_name, role) values (%s, %s, '이하늘', %s)", account, HASH, role)
        return api("POST", "/admin/auth/sessions", json={"operator_account": account, "password": PW})
    return go


def upload(api, token, kind, status=201, error=None, data=PNG, name="a.png"):
    return api("POST", "/driver/documents", token, status, error, data={"kind": kind}, files={"file": (name, data)})


def docs(api, token, kinds=KINDS):
    return [upload(api, token, kind)["document_id"] for kind in kinds]


def form(plate, ids, **kw):
    return {"type": "SIGNUP", "taxi_license_no": "서울-12-4821", "plate_number": plate, "taxi_type": "MEDIUM", "capacity": 4, "document_ids": ids, **kw}


def apply(api, token, status=201, error=None, headers=None, **body):
    return api("POST", "/driver/applications", token, status, error, json=body, headers=headers or key())


def decide(api, op, app, decision="APPROVED", status=200, error=None, headers=None, version=1, **kw):
    return api("POST", f"/admin/applications/{app['application_id']}/decisions", op["access_token"], status, error,
               json={"decision": decision, "version": version, **kw}, headers=headers or key())


@pytest.fixture
def applied(api, join_driver):  # noqa: F811
    def go(plate=None):
        me = join_driver()
        me["app"] = apply(api, me["access_token"], **form(plate or new_plate(), docs(api, me["access_token"])))
        return me
    return go


@pytest.fixture
def approved(api, applied, operator):
    def go():
        me = applied()
        decide(api, operator(), me["app"])
        return me
    return go


def change(api, me, plate=None, **kw):
    ids = docs(api, me["access_token"], KINDS[3:])
    return apply(api, me["access_token"], **form(plate or new_plate(), ids, type="VEHICLE_CHANGE", taxi_license_no=None, **kw))


def test_upload(api, join_driver, folder):  # noqa: F811
    me = join_driver()["access_token"]
    for data in (PNG, b"\xff\xd8\xff\xe0abc", b"%PDF-1.7"):
        assert upload(api, me, "TAXI_LICENSE", data=data)["kind"] == "TAXI_LICENSE"
    assert len([f for f in folder.rglob("*") if f.is_file()]) == 3
    upload(api, me, "TAXI_LICENSE", 415, "UNSUPPORTED_FILE_TYPE", data=b"<html>", name="a.png")
    upload(api, me, "TAXI_LICENSE", 415, "UNSUPPORTED_FILE_TYPE", data=b"")
    assert upload(api, me, "DRIVER_PHOTO", data=b"\xff\xd8\xff\xe0abc")["kind"] == "DRIVER_PHOTO"
    upload(api, me, "DRIVER_PHOTO", 415, "UNSUPPORTED_FILE_TYPE", data=b"%PDF-1.7")
    upload(api, me, "PASSPORT", 400, "INVALID_REQUEST")
    upload(api, None, "TAXI_LICENSE", 401, "UNAUTHORIZED")
    api("POST", "/driver/documents", me, 400, "INVALID_REQUEST", data={"kind": "TAXI_LICENSE"})
    api("POST", "/driver/documents", me, 400, "INVALID_REQUEST", json={"kind": "TAXI_LICENSE"})


def test_upload_size_limit(api, join_driver):  # noqa: F811
    me = join_driver()["access_token"]
    limit = 10 * 1024 * 1024
    upload(api, me, "TAXI_LICENSE", data=PNG.ljust(limit, b"0"))
    upload(api, me, "TAXI_LICENSE", 413, "FILE_TOO_LARGE", data=PNG.ljust(limit + 1, b"0"))
    upload(api, me, "TAXI_LICENSE", 413, "FILE_TOO_LARGE", data=PNG.ljust(limit * 2, b"0"))


def test_apply_and_read(api, join_driver):  # noqa: F811
    me = join_driver()["access_token"]
    assert api("GET", "/driver/applications/current", me) is None
    assert api("GET", "/driver/vehicle-registrations/current", me) is None
    plate, h = new_plate(), key()
    body = form(plate.replace(" ", ""), docs(api, me))
    app = apply(api, me, headers=h, **body)
    assert (app["status"], app["type"], app["reason"], app["reviewed_at"]) == ("SUBMITTED", "SIGNUP", None, None)
    assert app["vehicle"] == {"plate_number": plate, "taxi_type": "MEDIUM", "capacity": 4, "ownership": "PERSONAL", "company_name": None, "model": None, "color": None}
    assert [(d["kind"], d["result"]) for d in app["documents"]] == [(k, "PENDING") for k in KINDS]
    assert apply(api, me, headers=h, **body) == app
    apply(api, me, 409, "IDEMPOTENCY_KEY_REUSED", headers=h, **{**body, "capacity": 3})
    assert api("GET", "/driver/applications/current", me) == app
    apply(api, me, 409, "APPLICATION_IN_REVIEW", **form(new_plate(), docs(api, me)))


def test_apply_errors(api, join_driver, applied):  # noqa: F811
    me, other = join_driver()["access_token"], applied()
    ids = docs(api, me)
    apply(api, me, 400, "REQUIRED_DOCUMENT_MISSING", **form(new_plate(), ids[:3]))
    apply(api, me, 400, "REQUIRED_DOCUMENT_MISSING", **form(new_plate(), [ids[0], *ids[2:]]))
    for bad in ({"taxi_license_no": None}, {"plate_number": "서울 1234"}, {"capacity": 0}, {"type": "VEHICLE_CHANGE"},
                {"document_ids": [*ids[:3], ids[0]]}, {"document_ids": [*ids, "doc_none"]},
                {"document_ids": [*ids[:3], other["app"]["documents"][3]["document_id"]]},
                {"document_ids": [*ids, upload(api, me, KINDS[0])["document_id"]]},
                {"previous_application_id": other["app"]["application_id"]}):
        apply(api, me, 400, "INVALID_REQUEST", **form(new_plate(), ids) | bad)


def test_plate_of_other_driver(api, join_driver, approved):  # noqa: F811
    taken = approved()["app"]["vehicle"]["plate_number"]
    me = join_driver()["access_token"]
    apply(api, me, 409, "PLATE_NUMBER_DUPLICATED", **form(taken.replace(" ", ""), docs(api, me)))


def test_same_driver_applies_twice_at_once(api, join_driver):  # noqa: F811
    me = join_driver()["access_token"]
    bodies = [form(new_plate(), docs(api, me)) for _ in range(2)]

    def send(body):
        return api.client.post("/api/v1/driver/applications", json=body, headers={**key(), "Authorization": f"Bearer {me}"}).status_code
    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(send, bodies)) == [201, 409]


def test_approve_signup(api, applied, operator):
    me, op = applied(), operator()
    h = key()
    done = decide(api, op, me["app"], headers=h)
    assert (done["status"], done["version"], done["reason"]) == ("APPROVED", 2, None)
    assert decide(api, op, me["app"], headers=h) == done
    car = api("GET", "/driver/vehicle-registrations/current", me["access_token"])
    assert {k: car[k] for k in me["app"]["vehicle"]} == me["app"]["vehicle"]
    assert car["pending_application_id"] is None
    assert {d["result"] for d in api("GET", "/driver/applications/current", me["access_token"])["documents"]} == {"VERIFIED"}
    assert api.sql("select status, approval_status, license_ref, approved_at is not null from drivers where driver_id = %s", me["driver_id"]) \
        == [("ACTIVE", "APPROVED", "서울-12-4821", True)]
    app_id = me["app"]["application_id"]
    assert api.sql("select action_group, operator_id, before, after from audit_logs where target_key = %s and action_group = 'CHANGE'", app_id) \
        == [("CHANGE", op["operator_id"], {"status": "SUBMITTED"}, {"status": "APPROVED"})]
    assert api.sql("select entity_kind, state_version, payload from outbox where event_type = 'application.reviewed' and entity_key = %s", me["driver_id"]) \
        == [("DRIVER", 2, {"application_id": app_id, "status": "APPROVED", "reason": None})]


def test_decision_errors(api, applied, operator):
    me, op = applied(), operator()
    app = me["app"]
    decide(api, op, {"application_id": "app_none"}, status=404, error="APPLICATION_NOT_FOUND")
    decide(api, op, app, version=9, status=409, error="VERSION_CONFLICT")
    decide(api, op, app, "NEEDS_INFO", status=400, error="DECISION_REASON_REQUIRED")
    decide(api, op, app, "REJECTED", status=400, error="DECISION_REASON_REQUIRED", reason="  ")
    decide(api, op, app, "NEEDS_INFO", status=400, error="INVALID_REQUEST", reason="흐려요", resubmit_document_ids=["doc_none"])
    decide(api, op, app, status=400, error="INVALID_REQUEST", resubmit_document_ids=[app["documents"][0]["document_id"]])
    api.sql("update documents set owner_match = false where document_id = %s", app["documents"][0]["document_id"])
    decide(api, op, app, status=422, error="DOCUMENT_OWNER_MISMATCH")
    decide(api, op, app, "REJECTED", reason="본인 서류가 아니에요.")
    assert api("GET", f"/admin/applications/{app['application_id']}", op["access_token"])["reason"] == "본인 서류가 아니에요."
    decide(api, op, app, status=409, error="VERSION_CONFLICT")
    decide(api, op, app, version=2, status=409, error="INVALID_APPLICATION_STATUS")
    assert api("GET", "/driver/vehicle-registrations/current", me["access_token"]) is None


def test_resubmit_keeps_checked_documents(api, applied, operator):
    me, op = applied(), operator()
    token, app = me["access_token"], me["app"]
    bad = app["documents"][2]["document_id"]
    decide(api, op, app, "NEEDS_INFO", reason="자격증이 흐려요.", resubmit_document_ids=[bad])
    now = api("GET", "/driver/applications/current", token)
    assert (now["status"], now["reason"], [d["result"] for d in now["documents"]]) == ("NEEDS_INFO", "자격증이 흐려요.", ["VERIFIED", "VERIFIED", "RESUBMIT", "VERIFIED"])
    assert api.sql("select approval_status from drivers where driver_id = %s", me["driver_id"]) == [("NEEDS_INFO",)]
    plate, last = app["vehicle"]["plate_number"], app["application_id"]
    again = {"previous_application_id": last, "taxi_license_no": None}
    apply(api, token, 400, "REQUIRED_DOCUMENT_MISSING", **form(plate, [], **again))
    new = docs(api, token, KINDS[2:3])
    apply(api, token, 400, "REQUIRED_DOCUMENT_MISSING", **form(new_plate(), new, **again))
    apply(api, token, 400, "REQUIRED_DOCUMENT_MISSING", **form(plate, new, **again) | {"capacity": 3})
    second = apply(api, token, **form(plate, new, **again))
    assert [(d["kind"], d["result"]) for d in second["documents"]] == list(zip(KINDS, ["VERIFIED", "VERIFIED", "PENDING", "VERIFIED"]))
    assert api.sql("select approval_status from drivers where driver_id = %s", me["driver_id"]) == [("PENDING",)]
    assert api.sql("select status, reason from applications where application_id = %s", last) == [("NEEDS_INFO", "자격증이 흐려요.")]
    seen = api("GET", f"/admin/applications/{second['application_id']}", op["access_token"])
    assert seen["taxi_license_no"] == "서울-12-4821"
    assert [(p["application_id"], p["status"], p["reason"]) for p in seen["previous_applications"]] == [(last, "NEEDS_INFO", "자격증이 흐려요.")]
    decide(api, op, second)


def test_new_license_number_needs_new_license_document(api, applied, operator):
    me = applied()
    app = me["app"]
    decide(api, operator(), app, "NEEDS_INFO", reason="면허증이 흐려요.", resubmit_document_ids=[app["documents"][0]["document_id"]])
    body = form(app["vehicle"]["plate_number"], docs(api, me["access_token"], KINDS[:1]), previous_application_id=app["application_id"])
    apply(api, me["access_token"], 400, "REQUIRED_DOCUMENT_MISSING", **body | {"taxi_license_no": "서울-99-0001"})
    apply(api, me["access_token"], **body)


def test_rejected_needs_every_document_again(api, applied, operator):
    me = applied()
    app, token = me["app"], me["access_token"]
    decide(api, operator(), app, "REJECTED", reason="자격이 없어요.")
    again = {"previous_application_id": app["application_id"]}
    apply(api, token, 400, "REQUIRED_DOCUMENT_MISSING", **form(app["vehicle"]["plate_number"], docs(api, token, KINDS[:3]), **again))
    apply(api, token, **form(app["vehicle"]["plate_number"], docs(api, token), **again))


def test_rejected_after_resubmit_needs_every_document_again(api, applied, operator):
    me, op = applied(), operator()
    app, token = me["app"], me["access_token"]
    plate = app["vehicle"]["plate_number"]
    decide(api, op, app, "NEEDS_INFO", reason="흐려요.", resubmit_document_ids=[app["documents"][0]["document_id"]])
    second = apply(api, token, **form(plate, docs(api, token, KINDS[:1]), previous_application_id=app["application_id"]))
    decide(api, op, second, "REJECTED", reason="자격이 없어요.")
    apply(api, token, 400, "REQUIRED_DOCUMENT_MISSING", **form(plate, docs(api, token, KINDS[:1]), previous_application_id=second["application_id"]))


def test_withdrawn_driver_cannot_be_approved(api, applied, operator):
    me, op = applied(), operator()
    api.sql("update drivers set status = 'WITHDRAWN', withdrawn_at = now() where driver_id = %s", me["driver_id"])
    decide(api, op, me["app"], status=409, error="INVALID_APPLICATION_STATUS")
    decide(api, op, me["app"], "REJECTED", reason="탈퇴한 기사예요.")


def test_vehicle_change(api, approved, operator):
    me, op = approved(), operator()
    token, old = me["access_token"], api("GET", "/driver/vehicle-registrations/current", me["access_token"])
    apply(api, token, 400, "INVALID_REQUEST", **form(new_plate(), docs(api, token)))
    app = change(api, me, taxi_type="LARGE", capacity=8)
    assert api("GET", "/driver/vehicle-registrations/current", token) == {**old, "pending_application_id": app["application_id"]}
    seen = api("GET", f"/admin/applications/{app['application_id']}", op["access_token"])
    assert (seen["current_vehicle"], seen["requested_vehicle"]) == (me["app"]["vehicle"], app["vehicle"])
    decide(api, op, app)
    new = api("GET", "/driver/vehicle-registrations/current", token)
    assert (new["plate_number"], new["capacity"], new["pending_application_id"]) == (app["vehicle"]["plate_number"], 8, None)
    assert new["registration_id"] != old["registration_id"]
    assert api.sql("select count(*) filter (where valid_to is null), count(*) from registrations r join applications a using (application_id)"
                   " where a.driver_id = %s", me["driver_id"]) == [(1, 2)]
    decide(api, op, change(api, me, app["vehicle"]["plate_number"], capacity=6))
    assert api("GET", "/driver/vehicle-registrations/current", token)["capacity"] == 6


def test_rejected_vehicle_change_keeps_driver_approved(api, approved, operator):
    me = approved()
    decide(api, operator(), change(api, me), "REJECTED", reason="차량이 달라요.")
    assert api.sql("select status, approval_status from drivers where driver_id = %s", me["driver_id"]) == [("ACTIVE", "APPROVED")]
    car = api("GET", "/driver/vehicle-registrations/current", me["access_token"])
    assert (car["plate_number"], car["pending_application_id"]) == (me["app"]["vehicle"]["plate_number"], None)


def start_shift(api, me, duty):
    return api.sql("insert into shifts (driver_id, vehicle_id, registration_id, duty_status) select a.driver_id, r.vehicle_id, r.registration_id, %s"
                   " from registrations r join applications a using (application_id) where a.driver_id = %s and r.valid_to is null returning shift_id",
                   duty, me["driver_id"])[0][0]


@pytest.mark.parametrize("duty", ["ASSIGNED", "ON_TRIP"])
def test_vehicle_in_use(api, approved, operator, duty):
    me = approved()
    start_shift(api, me, duty)
    app = change(api, me)
    decide(api, operator(), app, status=409, error="VEHICLE_IN_USE")
    assert api("GET", "/driver/vehicle-registrations/current", me["access_token"])["registration_id"]
    assert api.sql("select count(*) from vehicles where plate_number = %s", app["vehicle"]["plate_number"]) == [(0,)]


def test_online_shift_moves_to_new_vehicle(api, approved, operator):
    me = approved()
    old = start_shift(api, me, "ONLINE")
    api.sql("set session_replication_role = replica")
    api.sql("insert into zone_recommendations (recommendation_id, allocation_id, event_venue_id, shift_id, driver_id, vehicle_id, zone_id, slot_at, slot_end,"
            " reasons, distance_meters, drive_seconds, created_at, expires_at) select 'zrc-car', 'none', 'none', shift_id, driver_id, vehicle_id, 'none', now(),"
            " now() + interval '5 minutes', '{이유}', 1, 1, now(), now() + interval '30 seconds' from shifts where shift_id = %s", old)
    api.sql("set session_replication_role = origin")
    decide(api, operator(), change(api, me))
    assert api.sql("delete from zone_recommendations where recommendation_id = 'zrc-car' returning status, close_reason") == [("CLOSED", "SHIFT_CLOSED")]
    assert api.sql("select duty_status, offline_at is not null from shifts where shift_id = %s", old) == [("OFFLINE", True)]
    current = api("GET", "/driver/vehicle-registrations/current", me["access_token"])["registration_id"]
    assert api.sql("select registration_id, duty_status from shifts where driver_id = %s and offline_at is null", me["driver_id"]) == [(current, "ONLINE")]


def test_same_plate_approved_at_once(api, applied, operator):
    plate, op = new_plate(), operator()
    apps = [applied(plate)["app"]["application_id"] for _ in range(2)]

    def send(app_id):
        return api.client.post(f"/api/v1/admin/applications/{app_id}/decisions", json={"decision": "APPROVED", "version": 1},
                               headers={**key(), "Authorization": f"Bearer {op['access_token']}"}).json()["error"]
    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(send, apps), key=str) == [None, "PLATE_NUMBER_DUPLICATED"]


def test_plate_can_move_after_owner_changes_car(api, approved, applied, operator):
    first, op = approved(), operator()
    plate = first["app"]["vehicle"]["plate_number"]
    decide(api, op, change(api, first))
    second = applied(plate)
    decide(api, op, second["app"])
    assert api("GET", "/driver/vehicle-registrations/current", second["access_token"])["plate_number"] == plate
    assert api("GET", "/driver/vehicle-registrations/current", first["access_token"])["plate_number"] != plate


COMPANY = {"ownership": "CORPORATE", "company_name": "누리운수", "model": "쏘나타", "color": "은색"}


@pytest.fixture
def hired(api, join_driver, operator):  # noqa: F811
    """법인택시 기사. 승인까지 마친다."""
    def go(plate, **kw):
        me = join_driver()
        me["app"] = apply(api, me["access_token"], **form(plate, docs(api, me["access_token"]), **{**COMPANY, **kw}))
        decide(api, operator(), me["app"])
        return me
    return go


def car_of(api, me):
    return api("GET", "/driver/vehicle-registrations/current", me["access_token"])


def test_company_is_only_for_corporate(api, join_driver):  # noqa: F811
    me = join_driver()["access_token"]
    ids = docs(api, me)
    for bad in ({"ownership": "CORPORATE"}, {"company_name": "누리운수"}, {"ownership": "CORPORATE", "company_name": " "}, {"ownership": "RENTAL"}):
        apply(api, me, 400, "INVALID_REQUEST", **form(new_plate(), ids, **bad))


def test_corporate_signup_saves_company_and_looks(api, hired):
    me = hired(new_plate())
    car = car_of(api, me)
    assert {k: car[k] for k in COMPANY} == COMPANY
    assert api.sql("select affiliation from drivers where driver_id = %s", me["driver_id"]) == [("누리운수",)]


def test_corporate_drivers_share_a_car_in_turn(api, hired):
    plate = new_plate()
    first, second = hired(plate), hired(plate, company_name="(주)누리운수")
    assert car_of(api, first)["plate_number"] == car_of(api, second)["plate_number"] == plate
    assert api.sql("select count(*), count(distinct driver_id), count(distinct boarding_code) from vehicles where plate_number = %s", plate) == [(2, 2, 1)]
    for me in (first, second):
        assert api("GET", "/driver/auth/me", me["access_token"])["vehicle"]["plate_number"] == plate
    here = {"lat": 37.5, "lng": 127.0, "accuracy_meters": 5.0}

    def start(me, status=200, error=None):
        return api("POST", "/driver/shifts", me["access_token"], status, error, json=here)
    shift = start(first)
    start(second, 409, "VEHICLE_IN_USE")
    api("POST", "/driver/shifts/current/end", first["access_token"], json={"shift_id": shift["shift_id"]}, headers=key())
    start(second)
    start(first, 409, "VEHICLE_IN_USE")


def test_operator_sees_who_shares_the_car(api, hired, join_driver, operator):  # noqa: F811
    plate = new_plate()
    first, me = hired(plate), join_driver()
    app = apply(api, me["access_token"], **form(plate, docs(api, me["access_token"]), **COMPANY))
    seen = api("GET", f"/admin/applications/{app['application_id']}", operator()["access_token"])
    assert [(d["driver_id"], d["affiliation"]) for d in seen["sharing_drivers"]] == [(first["driver_id"], "누리운수")]


def test_personal_car_is_never_shared(api, hired, approved, join_driver):  # noqa: F811
    me = join_driver()["access_token"]
    ids = docs(api, me)
    apply(api, me, 409, "PLATE_NUMBER_DUPLICATED", **form(approved()["app"]["vehicle"]["plate_number"], ids, **COMPANY))
    plate = hired(new_plate())["app"]["vehicle"]["plate_number"]
    apply(api, me, 409, "PLATE_NUMBER_DUPLICATED", **form(plate, ids))
    apply(api, me, 409, "SHARED_VEHICLE_MISMATCH", **form(plate, ids, **COMPANY) | {"taxi_type": "LARGE"})
    apply(api, me, 409, "SHARED_VEHICLE_MISMATCH", **form(plate, ids, **COMPANY) | {"capacity": 3})
    apply(api, me, **form(plate, ids, **COMPANY))


def test_shared_car_stays_until_the_last_driver_leaves(api, hired, operator):
    plate = new_plate()
    first, second = hired(plate), hired(plate)
    state = lambda me: api.sql("select status from vehicles where plate_number = %s and driver_id = %s", plate, me["driver_id"])[0][0]  # noqa: E731
    decide(api, operator(), change(api, first))
    assert (state(first), state(second)) == ("INACTIVE", "ACTIVE") and car_of(api, second)["plate_number"] == plate
    assert api("GET", "/driver/auth/me", second["access_token"])["vehicle"]["plate_number"] == plate
    assert api.sql("select affiliation from drivers where driver_id = %s", first["driver_id"]) == [(None,)]
    decide(api, operator(), change(api, second))
    assert state(second) == "INACTIVE"


def test_online_driver_moving_to_a_car_in_use_goes_off_duty(api, hired, operator):
    plate = new_plate()
    first, second = hired(plate), hired(new_plate())
    start_shift(api, first, "ONLINE")
    start_shift(api, second, "ONLINE")
    decide(api, operator(), change(api, second, plate, **COMPANY))
    assert api.sql("select count(*) from shifts where driver_id = %s and offline_at is null", second["driver_id"]) == [(0,)]
    assert api.sql("select count(*) from shifts where driver_id = %s and offline_at is null", first["driver_id"]) == [(1,)]


def test_corporate_plate_approved_at_once(api, join_driver, operator):  # noqa: F811
    plate, op, apps = new_plate(), operator(), []
    for _ in range(2):
        me = join_driver()["access_token"]
        apps.append(apply(api, me, **form(plate, docs(api, me), **COMPANY))["application_id"])

    def send(app_id):
        return api.client.post(f"/api/v1/admin/applications/{app_id}/decisions", json={"decision": "APPROVED", "version": 1},
                               headers={**key(), "Authorization": f"Bearer {op['access_token']}"}).json()["error"]
    with ThreadPoolExecutor(2) as pool:
        assert list(pool.map(send, apps)) == [None, None]


def test_new_company_needs_the_registration_again_but_looks_do_not(api, join_driver, operator):  # noqa: F811
    token = join_driver()["access_token"]
    plate = new_plate()
    app = apply(api, token, **form(plate, docs(api, token), **COMPANY))
    decide(api, operator(), app, "NEEDS_INFO", reason="면허증이 흐려요.", resubmit_document_ids=[app["documents"][0]["document_id"]])
    body = form(plate, docs(api, token, KINDS[:1]), previous_application_id=app["application_id"], **COMPANY)
    apply(api, token, 400, "REQUIRED_DOCUMENT_MISSING", **body | {"company_name": "다른운수"})
    assert apply(api, token, **body | {"color": "흰색"})["vehicle"]["color"] == "흰색"


def test_list(api, applied, operator):
    first, second, op = applied(), applied(), operator()
    decide(api, op, second["app"], "REJECTED", reason="반려")
    no = api.sql("select driver_no from drivers where driver_id = %s", first["driver_id"])[0][0]

    def ids(**params):
        items, page = [], 1
        while True:
            found = api("GET", "/admin/applications", op["access_token"], params={"size": 100, "page": page, **params})
            items, page = items + found["items"], page + 1
            if len(found["items"]) < 100:
                break
        assert found["total_count"] == len(items)
        return [i["application_id"] for i in items]
    a, b = first["app"]["application_id"], second["app"]["application_id"]
    everything = ids()
    assert everything.index(a) < everything.index(b)
    assert ids(keyword=first["app"]["vehicle"]["plate_number"].replace(" ", "")) == [a]
    assert a in ids(keyword=f"D-{no:04d}") and a in ids(keyword=str(no)) and a in ids(keyword="도현") and ids(keyword="%") == []
    assert b in ids(status="REJECTED") and a not in ids(status="REJECTED")
    assert a not in ids(type="VEHICLE_CHANGE")
    assert ids(**{"from": "2999-01-01T00:00:00Z"}) == [] and ids(to="2000-01-01T00:00:00Z") == []
    page = api("GET", "/admin/applications", op["access_token"], params={"size": 1, "page": 2})
    assert (len(page["items"]), page["page"], page["size"], page["total_count"]) == (1, 2, 1, len(everything))
    assert set(page["items"][0]) == {"application_id", "type", "driver_id", "status", "submitted_at", "reviewed_at", "version"}
    for bad in ({"size": 101}, {"page": 0}, {"status": "X"}, {"from": "2026-01-01T00:00:00"}):
        api("GET", "/admin/applications", op["access_token"], 400, "INVALID_REQUEST", params=bad)


def test_detail_and_file_link(api, applied, operator):
    me, op = applied(), operator()
    app_id = me["app"]["application_id"]
    seen = api("GET", f"/admin/applications/{app_id}", op["access_token"])
    assert (seen["driver_name"], seen["taxi_license_no"], seen["current_vehicle"], seen["previous_applications"]) == ("김도현", "서울-12-4821", None, [])
    assert [(d["kind"], d["is_owner_matched"], d["result"]) for d in seen["documents"]] == [(k, None, "PENDING") for k in KINDS]
    link = seen["documents"][0]["url"]
    res = api.client.get(link)
    assert (res.status_code, res.content, res.headers["content-type"]) == (200, PNG, "image/png")
    assert api.client.get(link + "x").status_code == 401
    api("GET", "/admin/applications/app_none", op["access_token"], 404, "APPLICATION_NOT_FOUND")
    assert api.sql("select action_group, operator_id from audit_logs where target_key = %s", app_id) == [(None, op["operator_id"])]


def test_permission(api, applied, operator):
    app, op = applied()["app"], operator("CUSTOMER_SUPPORT")
    api("GET", "/admin/applications", op["access_token"], 403, "PERMISSION_DENIED")
    api("GET", f"/admin/applications/{app['application_id']}", op["access_token"], 403, "PERMISSION_DENIED")
    decide(api, op, app, status=403, error="PERMISSION_DENIED")
    assert api.sql("select result, reason from audit_logs where operator_id = %s and action_group = 'DENIED'", op["operator_id"]) \
        == [("FAILED", "PERMISSION_DENIED")] * 3
    api("GET", "/admin/applications", None, 401, "UNAUTHORIZED")


def test_s3(monkeypatch):
    from drivers import files
    calls = []
    s3 = SimpleNamespace(put_object=lambda **kw: calls.append(kw), generate_presigned_url=lambda *a, **kw: calls.append((a, kw)) or "https://signed")
    monkeypatch.setattr(files, "BUCKET", "bucket")
    monkeypatch.setattr(files, "_s3", lambda: s3)
    ref = asyncio.run(files.save("drv_1", PNG))
    assert calls[0] == {"Bucket": "bucket", "Key": ref, "Body": PNG, "ContentType": "image/png"}
    assert ref.startswith("drivers/drv_1/") and ref.endswith(".png")
    assert asyncio.run(files.link(ref)) == "https://signed"
    assert calls[1] == (("get_object",), {"Params": {"Bucket": "bucket", "Key": ref}, "ExpiresIn": 300})
    with pytest.raises(ApiError):
        files.read_local("token")


def test_unused_uploads_are_capped(api, folder, join_driver):  # noqa: F811
    me = join_driver()
    api.sql("insert into documents (driver_id, kind, storage_ref) select %s, 'DRIVER_LICENSE', 'x' from generate_series(1, 30)", me["driver_id"])
    upload(api, me["access_token"], "DRIVER_LICENSE", 429, "TOO_MANY_ATTEMPTS")
