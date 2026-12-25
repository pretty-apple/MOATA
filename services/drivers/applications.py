from uuid import UUID

from psycopg import AsyncConnection
from psycopg.types.json import Jsonb

from core.auth import unauthorized
from core.db import db
from core.http import ApiError, utc_z
from core.idempotency import once
from drivers import files
from drivers.schemas import ApplicationIn

REQUIRED = {"SIGNUP": ["DRIVER_LICENSE", "DRIVER_PHOTO", "TAXI_LICENSE", "VEHICLE_REGISTRATION"], "VEHICLE_CHANGE": ["VEHICLE_REGISTRATION"]}
MAX_UNUSED = 30
VEHICLE = ("plate_number", "taxi_type", "capacity")


def invalid() -> ApiError:
    return ApiError(400, "INVALID_REQUEST", "유효하지 않은 요청입니다.")


def plate_duplicated() -> ApiError:
    return ApiError(409, "PLATE_NUMBER_DUPLICATED", "이미 등록된 차량번호입니다.")


def vehicle_of(data: dict) -> dict:
    return {name: data[name] for name in VEHICLE}


async def current_registration(conn: AsyncConnection, driver_id: str) -> tuple | None:
    return await (await conn.execute(
        "select r.registration_id, r.plate, r.taxi_type, r.capacity, r.valid_from from registrations r join applications a using (application_id)"
        " where a.driver_id = %s and r.valid_to is null", (driver_id,))).fetchone()


async def _view(conn: AsyncConnection, driver_id: str) -> dict | None:
    row = await (await conn.execute(
        "select application_id, type, status, reason, submitted_at, reviewed_at, request_data from applications"
        " where driver_id = %s order by submitted_at desc limit 1", (driver_id,))).fetchone()
    if not row:
        return None
    cur = await conn.execute("select document_id, kind, result from documents where application_id = %s order by kind", (row[0],))
    return {"application_id": row[0], "type": row[1], "status": row[2], "reason": row[3], "submitted_at": utc_z(row[4]),
            "reviewed_at": row[5] and utc_z(row[5]), "vehicle": vehicle_of(row[6]),
            "documents": [{"document_id": d[0], "kind": d[1], "result": d[2]} for d in await cur.fetchall()]}


async def check_unused(driver_id: str) -> None:
    async with db.connection() as conn:
        unused = await (await conn.execute("select count(*) from documents where driver_id = %s and application_id is null", (driver_id,))).fetchone()
    if unused[0] >= MAX_UNUSED:
        raise ApiError(429, "TOO_MANY_ATTEMPTS", "올린 서류가 너무 많습니다. 고객센터에 문의해 주세요.")


async def save_document(driver_id: str, kind: str, data: bytes) -> dict:
    ref = await files.save(driver_id, data)
    async with db.connection() as conn:
        cur = await conn.execute("insert into documents (driver_id, kind, storage_ref) values (%s, %s, %s) returning document_id, uploaded_at",
                                 (driver_id, kind, ref))
        document_id, uploaded_at = await cur.fetchone()
    return {"document_id": document_id, "kind": kind, "uploaded_at": utc_z(uploaded_at)}


async def submit(driver_id: str, body: ApplicationIn, key: UUID, request_hash: str) -> dict:
    async with db.connection() as conn:
        return await once(conn, driver_id, key, request_hash, lambda: _submit(conn, driver_id, body))


async def _submit(conn: AsyncConnection, driver_id: str, body: ApplicationIn) -> dict:
    driver = await (await conn.execute(
        "select approval_status from drivers where driver_id = %s and status in ('PENDING', 'ACTIVE') for update", (driver_id,))).fetchone()
    if not driver:
        raise unauthorized()
    last = await (await conn.execute(
        "select application_id, type, status, request_data from applications where driver_id = %s order by submitted_at desc limit 1",
        (driver_id,))).fetchone()
    if last and last[2] == "SUBMITTED":
        raise ApiError(409, "APPLICATION_IN_REVIEW", "이미 심사 중인 신청이 있습니다.")
    if (driver[0] == "APPROVED") != (body.type == "VEHICLE_CHANGE"):
        raise invalid()
    previous = None
    if body.previous_application_id:
        if not last or last[:2] != (body.previous_application_id, body.type) or last[2] == "APPROVED":
            raise invalid()
        previous = last[3]

    data = body.model_dump(include=set(VEHICLE))
    if body.type == "SIGNUP":
        data["taxi_license_no"] = body.taxi_license_no or (previous and previous["taxi_license_no"])
        if not data["taxi_license_no"]:
            raise invalid()
    taken = await (await conn.execute(
        "select 1 from registrations r join applications a using (application_id) where r.plate = %s and r.valid_to is null and a.driver_id <> %s",
        (body.plate_number, driver_id))).fetchone()
    if taken:
        raise plate_duplicated()

    cur = await conn.execute(
        "select kind from documents where document_id = any(%s) and driver_id = %s and application_id is null for update", (body.document_ids, driver_id))
    kinds = [row[0] for row in await cur.fetchall()]
    required = REQUIRED[body.type]
    if len(kinds) != len(body.document_ids) or len(set(kinds)) != len(kinds) or not set(kinds) <= set(required):
        raise invalid()
    kept = []
    if previous and last[2] == "NEEDS_INFO":
        cur = await conn.execute("select document_id, kind from documents where application_id = %s and result = 'VERIFIED'", (last[0],))
        changed = {"VEHICLE_REGISTRATION": vehicle_of(previous) != vehicle_of(data),
                   "TAXI_LICENSE": previous.get("taxi_license_no") != data.get("taxi_license_no")}
        kept = [(document_id, kind) for document_id, kind in await cur.fetchall() if kind not in kinds and not changed.get(kind)]
    if {*kinds, *(kind for _, kind in kept)} != set(required):
        raise ApiError(400, "REQUIRED_DOCUMENT_MISSING", "필요한 서류를 모두 올려 주세요.")

    cur = await conn.execute(
        "insert into applications (type, previous_application_id, driver_id, request_data, submitted_at)"
        " values (%s, %s, %s, %s, clock_timestamp()) returning application_id",
        (body.type, body.previous_application_id, driver_id, Jsonb(data)))
    application_id = (await cur.fetchone())[0]
    await conn.execute("update documents set application_id = %s where document_id = any(%s)", (application_id, body.document_ids))
    await conn.execute(
        "insert into documents (driver_id, application_id, kind, storage_ref, uploaded_at, checked_at, owner_match, result)"
        " select driver_id, %s, kind, storage_ref, uploaded_at, checked_at, owner_match, result from documents where document_id = any(%s)",
        (application_id, [document_id for document_id, _ in kept]))
    if body.type == "SIGNUP":
        await conn.execute("update drivers set approval_status = 'PENDING' where driver_id = %s", (driver_id,))
    return await _view(conn, driver_id)


async def read_current(driver_id: str) -> dict | None:
    async with db.connection() as conn:
        return await _view(conn, driver_id)


async def read_vehicle(driver_id: str) -> dict | None:
    async with db.connection() as conn:
        row = await current_registration(conn, driver_id)
        if not row:
            return None
        pending = await (await conn.execute("select application_id from applications where driver_id = %s and status = 'SUBMITTED'", (driver_id,))).fetchone()
    return {"registration_id": row[0], "plate_number": row[1], "taxi_type": row[2], "capacity": row[3], "valid_from": utc_z(row[4]),
            "pending_application_id": pending and pending[0]}
