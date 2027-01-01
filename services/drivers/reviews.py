from uuid import UUID

from psycopg import AsyncConnection

from core.audit import audit
from core.db import db
from core.http import ApiError, utc_z
from core.idempotency import once
from core.outbox import add_event
from core.pages import driver_no, read_page
from drivers import files
from drivers.applications import current_registration, current_vehicle, invalid, vehicle_of
from drivers.registrations import check_shared, close_registrations
from drivers.schemas import ApplicationQuery, DecisionIn

SUMMARY = "a.application_id, a.type, a.driver_id, a.status, a.submitted_at, a.reviewed_at, a.version"


def _not_found() -> ApiError:
    return ApiError(404, "APPLICATION_NOT_FOUND", "신청을 찾을 수 없습니다.")


def summary(row: tuple) -> dict:
    return {"application_id": row[0], "type": row[1], "driver_id": row[2], "status": row[3], "submitted_at": utc_z(row[4]),
            "reviewed_at": row[5] and utc_z(row[5]), "version": row[6]}


async def read_list(query: ApplicationQuery) -> dict:
    where, values = ["true"], []
    if keyword := (query.keyword or "").replace(" ", ""):
        where.append("(d.driver_no::text = %s or position(%s in replace(d.name, ' ', '')) > 0"
                     " or position(%s in replace(a.request_data ->> 'plate_number', ' ', '')) > 0)")
        values += [driver_no(keyword), keyword, keyword]
    for condition, value in (("a.type = %s", query.type), ("a.status = %s", query.status),
                             ("a.submitted_at >= %s", query.start), ("a.submitted_at < %s", query.to)):
        if value is not None:
            where.append(condition)
            values.append(value)
    source = f"from applications a join drivers d using (driver_id) where {' and '.join(where)}"
    async with db.connection() as conn:
        return await read_page(conn, query.page, query.size, SUMMARY, source, values, "a.submitted_at, a.application_id", summary)


async def read_detail(operator_id: str, application_id: str) -> dict:
    async with db.connection() as conn:
        row = await (await conn.execute(
            f"select {SUMMARY}, a.request_data, a.previous_application_id, d.name, coalesce(a.request_data ->> 'taxi_license_no', d.license_ref), a.reason"
            " from applications a join drivers d using (driver_id) where a.application_id = %s", (application_id,))).fetchone()
        if not row:
            raise _not_found()
        current = await current_registration(conn, row[2])
        documents = await (await conn.execute(
            "select document_id, kind, storage_ref, owner_match, result from documents where application_id = %s order by kind", (application_id,))).fetchall()
        previous = await (await conn.execute(
            "with recursive p as (select a.* from applications a where application_id = %s"
            " union all select a.* from applications a join p on a.application_id = p.previous_application_id)"
            " select application_id, status, reason, submitted_at, reviewed_at from p order by submitted_at desc", (row[8],))).fetchall()
        vehicle = vehicle_of(row[7])
        sharing = await (await conn.execute(
            "select d.driver_id, d.name, d.affiliation from registrations r join applications a using (application_id) join drivers d using (driver_id)"
            " where r.plate = %s and r.valid_to is null and a.driver_id <> %s order by d.driver_no", (vehicle["plate_number"], row[2]))).fetchall()
        await audit(conn, operator_id, "APPLICATION_READ", None, "APPLICATION", application_id)
    return {**summary(row), "driver_name": row[9], "taxi_license_no": row[10], "reason": row[11], "requested_vehicle": vehicle,
            "current_vehicle": current and current_vehicle(current),
            "sharing_drivers": [{"driver_id": d[0], "driver_name": d[1], "affiliation": d[2]} for d in sharing],
            "documents": [{"document_id": d[0], "kind": d[1], "url": await files.link(d[2]), "is_owner_matched": d[3], "result": d[4]} for d in documents],
            "previous_applications": [{"application_id": p[0], "status": p[1], "reason": p[2], "submitted_at": utc_z(p[3]),
                                       "reviewed_at": p[4] and utc_z(p[4])} for p in previous]}


async def decide(operator_id: str, application_id: str, body: DecisionIn, key: UUID, request_hash: str) -> dict:
    async with db.connection() as conn:
        return await once(conn, operator_id, key, request_hash, lambda: _decide(conn, operator_id, application_id, body))


async def _decide(conn: AsyncConnection, operator_id: str, application_id: str, body: DecisionIn) -> dict:
    found = await (await conn.execute("select driver_id from applications where application_id = %s", (application_id,))).fetchone()
    if not found:
        raise _not_found()
    driver_id = found[0]
    driver = await (await conn.execute("select status from drivers where driver_id = %s for update", (driver_id,))).fetchone()
    type, status, version, data = await (await conn.execute(
        "select type, status, version, request_data from applications where application_id = %s for update", (application_id,))).fetchone()
    if version != body.version:
        raise ApiError(409, "VERSION_CONFLICT", "다른 담당자가 먼저 변경했습니다. 최신 내용을 확인해 주세요.")
    if status != "SUBMITTED" or (body.decision == "APPROVED" and driver[0] == "WITHDRAWN"):
        raise ApiError(409, "INVALID_APPLICATION_STATUS", "심사 대기 중인 신청만 결정할 수 있습니다.")
    approved, reason = body.decision == "APPROVED", body.reason or None
    if not approved and not reason:
        raise ApiError(400, "DECISION_REASON_REQUIRED", "사유를 입력해 주세요.")
    documents = await (await conn.execute(
        "select document_id, kind, storage_ref, driver_id, owner_match from documents where application_id = %s for update", (application_id,))).fetchall()
    if not set(body.resubmit_document_ids) <= {d[0] for d in documents} or (body.resubmit_document_ids and body.decision != "NEEDS_INFO"):
        raise invalid()

    vehicle_id = None
    if approved:
        if any(d[3] != driver_id or d[4] is False for d in documents):
            raise ApiError(422, "DOCUMENT_OWNER_MISMATCH", "서류의 소유자가 다릅니다.")
        registration_ref = next(d[2] for d in documents if d[1] == "VEHICLE_REGISTRATION")
        vehicle = vehicle_of(data)
        vehicle_id = await _register(conn, driver_id, application_id, vehicle, registration_ref)
        await conn.execute("update drivers set affiliation = %s where driver_id = %s", (vehicle["company_name"], driver_id))
    if body.decision != "REJECTED":
        await conn.execute(
            "update documents set result = case when document_id = any(%s) then 'RESUBMIT' else 'VERIFIED' end,"
            " owner_match = case when %s then true else owner_match end, checked_at = clock_timestamp() where application_id = %s",
            (body.resubmit_document_ids, approved, application_id))
    if type == "SIGNUP":
        await conn.execute("update drivers set approval_status = %s where driver_id = %s", (body.decision, driver_id))
        if approved:
            await conn.execute("update drivers set status = case status when 'PENDING' then 'ACTIVE' else status end, license_ref = %s,"
                               " approved_at = clock_timestamp() where driver_id = %s", (data["taxi_license_no"], driver_id))
    version, reviewed_at = await (await conn.execute(
        "update applications set status = %s, reason = %s, operator_id = %s, vehicle_id = %s, reviewed_at = clock_timestamp(), version = version + 1"
        " where application_id = %s returning version, reviewed_at", (body.decision, reason, operator_id, vehicle_id, application_id))).fetchone()
    await audit(conn, operator_id, "APPLICATION_DECIDE", "CHANGE", "APPLICATION", application_id, reason=reason,
                before={"status": status}, after={"status": body.decision})
    result = {"application_id": application_id, "status": body.decision, "reason": reason}
    await add_event(conn, "application.reviewed", "DRIVER", driver_id, result, version)
    return {**result, "reviewed_at": utc_z(reviewed_at), "version": version}


async def _register(conn: AsyncConnection, driver_id: str, application_id: str, vehicle: dict, registration_ref: str) -> str:
    shift = await (await conn.execute(
        "select shift_id, duty_status, last_seen_at from shifts where driver_id = %s and offline_at is null for update", (driver_id,))).fetchone()
    vehicle_id = (await (await conn.execute(
        "insert into vehicles (driver_id, plate_number, taxi_type, capacity, status, registration_ref)"
        " values (%(driver_id)s, %(plate_number)s, %(taxi_type)s, %(capacity)s, 'ACTIVE', %(registration_ref)s)"
        " on conflict (plate_number) do update set plate_number = excluded.plate_number returning vehicle_id",
        {**vehicle, "driver_id": driver_id, "registration_ref": registration_ref})).fetchone())[0]
    is_shared = await check_shared(conn, driver_id, vehicle)
    if shift and shift[1] != "ONLINE":
        raise ApiError(409, "VEHICLE_IN_USE", "배차 확정 또는 운행 중에는 차량을 바꿀 수 없습니다.")

    now = (await (await conn.execute("select clock_timestamp()")).fetchone())[0]
    if shift:
        await conn.execute("update shifts set duty_status = 'OFFLINE', offline_at = %s where shift_id = %s", (now, shift[0]))
    await close_registrations(conn, driver_id, now)
    if is_shared:  # 다른 기사가 쓰는 차다. 빈 모델과 색상만 채운다
        await conn.execute("update vehicles set model = coalesce(model, %s), color = coalesce(color, %s) where vehicle_id = %s",
                           (vehicle["model"], vehicle["color"], vehicle_id))
    else:
        await conn.execute(
            "update vehicles set driver_id = %s, taxi_type = %s, capacity = %s, status = 'ACTIVE', registration_ref = %s,"
            " model = coalesce(%s, model), color = coalesce(%s, color) where vehicle_id = %s",
            (driver_id, vehicle["taxi_type"], vehicle["capacity"], registration_ref, vehicle["model"], vehicle["color"], vehicle_id))
    registration_id = (await (await conn.execute(
        "insert into registrations (vehicle_id, application_id, plate, taxi_type, capacity, valid_from, ownership) values (%s, %s, %s, %s, %s, %s, %s) returning registration_id",
        (vehicle_id, application_id, vehicle["plate_number"], vehicle["taxi_type"], vehicle["capacity"], now, vehicle["ownership"]))).fetchone())[0]
    # 교대하는 기사가 그 차로 근무 중이면 새 근무를 열지 않는다. 차가 비면 기사가 직접 시작한다
    is_used = await (await conn.execute("select 1 from shifts where vehicle_id = %s and offline_at is null", (vehicle_id,))).fetchone()
    if shift and not is_used:
        await conn.execute("insert into shifts (driver_id, vehicle_id, registration_id, online_at, last_seen_at) values (%s, %s, %s, %s, %s)",
                           (driver_id, vehicle_id, registration_id, now, shift[2]))
    return vehicle_id
