"""사용자 (카카오 로그인). 기사는 운영자가 role을 바꿔 승인한다. push_token은 Expo 푸시 주소."""
from alembic import op

revision = "0003"
down_revision = "0002"


def upgrade():
    op.execute("""
        create table users (
          user_id    text primary key, -- 'kakao:<카카오 회원번호>'
          role       text not null default 'passenger' check (role in ('passenger', 'driver', 'operator')),
          push_token text,
          created_at timestamptz not null default now()
        )""")


def downgrade():
    op.execute("drop table users")
