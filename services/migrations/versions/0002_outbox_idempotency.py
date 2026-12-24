"""공통 표: 보낼 이벤트(outbox)와 중복 요청 기록(idempotency_keys)."""
from alembic import op

revision = "0002"
down_revision = "0001"


def upgrade():
    # 보낸 줄은 지운다. 그래서 표가 커지지 않는다
    op.execute("""
        create table outbox (
          id            bigint generated always as identity primary key,
          event_id      text not null default 'evt_' || replace(gen_random_uuid()::text, '-', ''),
          type          text not null,
          scope         text not null,
          scope_id      text not null,
          state_version bigint,
          occurred_at   timestamptz not null default now(),
          data          jsonb not null
        )""")
    op.execute("""
        create table idempotency_keys (
          user_id      text not null,
          key          uuid not null,
          request_hash text not null,
          response     jsonb,
          created_at   timestamptz not null default now(),
          primary key (user_id, key)
        )""")


def downgrade():
    op.execute("drop table idempotency_keys")
    op.execute("drop table outbox")
