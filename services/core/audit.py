"""운영자 작업 이력 (audit_logs)."""
from psycopg import AsyncConnection
from psycopg.types.json import Jsonb


async def audit(conn: AsyncConnection, operator_id: str | None, action: str, group: str | None, target_type: str, target_key: str,
                result: str = "SUCCEEDED", reason: str | None = None, before: dict | None = None, after: dict | None = None) -> None:
    await conn.execute(
        "insert into audit_logs (operator_id, action, action_group, target_type, target_key, result, reason, before, after)"
        " values (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (operator_id, action, group, target_type, target_key, result, reason, before and Jsonb(before), after and Jsonb(after)))
