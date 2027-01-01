"""예측에 쓰는 실제 관측의 수정 이력과, 예측마다 무엇을 썼는지 남기는 실행 이력.

관측은 고치거나 지우지 않는다. 정정과 철회도 새 revision으로 쌓는다.

0022나 0023을 이미 적용한 DB가 있으면 어느 쪽의 down_revision도 바꾸지 않는다. 0021(#569)은 병합
revision으로 합친다. 방법은 docs/contracts/prediction-observations.md의 마이그레이션에 있다.
"""
from alembic import op

revision = "0023"
down_revision = "0022"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        create table prediction_observations (
            source text not null check (source <> ''),
            source_event_id text not null check (source_event_id <> ''),
            revision bigint not null check (revision >= 0),
            schema_version int not null,
            event_session_id text,
            kind text not null,
            op text not null check (op in ('UPSERT', 'CANCEL')),
            observed_at timestamptz,
            received_at timestamptz not null,
            payload jsonb not null check (jsonb_typeof(payload) = 'object'),
            ingested_at timestamptz not null default clock_timestamp(),
            primary key (source, source_event_id, revision)
        )""")
    op.execute("create index prediction_observations_session on prediction_observations (event_session_id, observed_at)")
    op.execute("""
        create function refuse_observation_change() returns trigger language plpgsql as $$
        begin
            raise exception 'OBSERVATION_IMMUTABLE' using errcode = 'restrict_violation';
        end $$""")
    op.execute("""
        create trigger prediction_observations_immutable before update or delete on prediction_observations
            for each row execute function refuse_observation_change()""")
    op.execute("""
        create table prediction_runs (
            forecast_id text primary key,
            as_of timestamptz not null,
            model_version text not null,
            events jsonb not null check (jsonb_typeof(events) = 'array'),
            inputs jsonb not null check (jsonb_typeof(inputs) = 'array'),
            elapsed_ms integer not null check (elapsed_ms >= 0)
        )""")


def downgrade():
    op.execute("drop table prediction_runs")
    op.execute("drop table prediction_observations")
    op.execute("drop function refuse_observation_change()")
