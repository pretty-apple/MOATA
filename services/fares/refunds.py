from psycopg import AsyncConnection

from payments.views import PAYMENT, fetch_all, payment_not_found


async def calculate_refund(conn: AsyncConnection, payment_id: str) -> dict:
    found = await fetch_all(
        conn,
        "select a.refundable_krw, s.effective_amount as owed, s.status = 'VOIDED'"
        " as is_voided, (select sum(refundable_krw)::int from"
        f" ({PAYMENT} where p.share_id = a.share_id) k) as kept from ({PAYMENT}"
        " where p.payment_id = %s) a join order_shares s using (share_id)",
        payment_id,
    )
    if not found:
        raise payment_not_found()
    [money] = found
    overpaid = max(money["kept"] - money["owed"], 0)
    amount = min(overpaid, money["refundable_krw"])
    returns_benefits = 0 < amount == money["kept"] and not money["is_voided"]
    return {"amount_krw": amount, "returns_benefits": returns_benefits}
