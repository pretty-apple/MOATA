"""처음 구조: PostGIS와 확정된 조(trips). 예전 schema.sql로 이미 만든 로컬 DB에서도 돌도록 if not exists."""
from alembic import op

revision = "0001"
down_revision = None


def upgrade():
    op.execute("create extension if not exists postgis")
    op.execute("""
        create table if not exists trips (
          group_id     text primary key,
          members      text[] not null,
          pickup       geography(point, 4326) not null,
          confirmed_at timestamptz not null default now()
        )""")


def downgrade():
    op.execute("drop table trips")
