"""행사장별 수요 예측 문서와 격자 행. 기존 forecasts는 그대로 둔다.

0021은 #500(#569)이 쓴다. 0022나 0023을 어느 DB에도 적용하지 않았을 때만 down_revision을 0021로 바꾼다.
한 곳이라도 적용했으면 바꾸지 않고 병합 revision을 따로 더한다. 방법은
docs/contracts/prediction-observations.md의 마이그레이션에 있다.
"""
from alembic import op

revision = "0022"
down_revision = "0020"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        create table demand_forecasts (
            forecast_id text primary key,
            event_venue_id text not null references event_venues,
            model_version text not null,
            as_of timestamptz not null,
            issued_at timestamptz not null,
            valid_until timestamptz not null,
            status text not null,
            reason text,
            dispatch_enabled boolean not null default false check (not dispatch_enabled),
            check (as_of <= issued_at),
            check (issued_at < valid_until and valid_until - issued_at <= interval '120 seconds'),
            check (case status when 'OK' then reason is null when 'UNKNOWN' then reason is not null else false end)
        )""")
    op.execute("create index demand_forecasts_latest on demand_forecasts (event_venue_id, issued_at desc)")
    op.execute("""
        create table demand_forecast_rows (
            forecast_id text not null references demand_forecasts on delete cascade,
            start_at timestamptz not null,
            origin text not null,
            status text not null,
            reason text,
            exits int,
            taxi_people int,
            parties jsonb,
            primary key (forecast_id, start_at, origin),
            check (case status
                when 'OK' then reason is null and exits is not null and taxi_people is not null and parties is not null
                    and exits >= 0 and taxi_people >= 0 and jsonb_typeof(parties) = 'array'
                when 'UNKNOWN' then reason is not null and exits is null and taxi_people is null and parties is null
                else false end)
        )""")


def downgrade():
    op.execute("drop table demand_forecast_rows")
    op.execute("drop table demand_forecasts")
