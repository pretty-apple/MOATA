"""서울시 실시간 도시데이터를 받은 그대로가 아니라 예측에 쓰는 값만 남긴다.

나중에 모델이 신청 기록과 짝지어 배운다.
"""

from alembic import op

revision = "0016"
down_revision = "0015"


def upgrade():
    op.execute("""
        create table city_snapshots (
          area            text not null,
          fetched_at      timestamptz not null default now(),
          observed_at     timestamptz not null,
          population      int not null check (population >= 0),
          population_next jsonb not null,
          rain_mm         numeric,
          rain_type       text,
          subway_board_10m int,
          road_kmh        numeric,
          primary key (area, fetched_at)
        )""")


def downgrade():
    op.execute("drop table city_snapshots")
