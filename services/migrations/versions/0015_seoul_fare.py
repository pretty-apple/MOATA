import json

from alembic import op

revision = "0015"
down_revision = "0014"

POLICY = "서울 기본"
RULE = {
    "meters": {
        "MEDIUM": {
            "base_krw": 4800, "base_meters": 1600, "step_krw": 100, "step_meters": 131, "step_seconds": 30, "slow_percent": 25,
            "surcharges": [
                {"starts": "22:00", "ends": "23:00", "percent": 20},
                {"starts": "23:00", "ends": "02:00", "percent": 40},
                {"starts": "02:00", "ends": "04:00", "percent": 20},
            ],
        },
        "DELUXE": {
            "base_krw": 7000, "base_meters": 3000, "step_krw": 200, "step_meters": 151, "step_seconds": 36, "slow_percent": 25,
            "surcharges": [{"starts": "22:00", "ends": "04:00", "percent": 20}],
        },
    },
    "pool": {
        "levels": [
            {"waiting_per_taxi": 0, "driver_percent": 30, "idle_seconds": 480, "extra_seconds": 240},
            {"waiting_per_taxi": 1, "driver_percent": 45, "idle_seconds": 330, "extra_seconds": 360},
            {"waiting_per_taxi": 2, "driver_percent": 60, "idle_seconds": 180, "extra_seconds": 480},
        ],
        "min_discount_percent": 10, "min_driver_gain_percent": 5, "cap_margin_krw": 800, "fee_cap_krw": 4000,
        "pickup_seconds": 180, "return_percent": 50,
    },
    "cancel_fee_krw": 2000,
}


def upgrade():
    op.get_bind().exec_driver_sql(
        "insert into fare_policies (policy_name, version, region, valid_from, eligibility, fare_rule)"
        " values (%s, 1, '서울', '2023-02-01 04:00+09', '{}', %s::jsonb)", (POLICY, json.dumps(RULE)))


def downgrade():
    op.get_bind().exec_driver_sql("delete from fare_policies where policy_name = %s and version = 1", (POLICY,))
