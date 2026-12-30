from fastapi import Request

from core.audit import audit
from core.auth import Admin
from core.db import db
from core.http import ApiError

PERMISSIONS = {
    "CUSTOMER_SUPPORT": ["CASE_READ", "CASE_WRITE", "CUSTOMER_READ", "DRIVER_READ", "TRIP_READ", "PAYMENT_READ", "SANCTION_READ"],
    "DRIVER_REVIEWER": ["DRIVER_READ", "DRIVER_REVIEW", "TRIP_READ"],
    "ADMIN": ["CASE_READ", "CASE_WRITE", "CUSTOMER_READ", "DRIVER_READ", "DRIVER_REVIEW", "TRIP_READ", "PAYMENT_READ", "PAYMENT_WRITE", "AUDIT_READ", "SANCTION_READ", "SANCTION_WRITE", "EVENT_WRITE"],
}


def allowed(permission: str):
    async def operator_id(request: Request, user: Admin) -> str:
        async with db.connection() as conn:
            row = await (await conn.execute("select role from operators where operator_id = %s", (user,))).fetchone()
            if permission in PERMISSIONS.get(row[0], []):
                return user
            await audit(conn, user, permission, "DENIED", "API", request.url.path[:200], "FAILED", "PERMISSION_DENIED")
        raise ApiError(403, "PERMISSION_DENIED", "이 작업을 할 권한이 없습니다.")
    return operator_id
