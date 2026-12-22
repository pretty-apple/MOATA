"""신청 기록(수요 예측용)과 조원 표. trips.members 배열은 trip_members로 옮긴 뒤 뺀다."""
from alembic import op

revision = "0002"
down_revision = "0001"


def upgrade():
    op.execute("""
        create table ride_requests (
          request_id text primary key,
          origin     geography(point, 4326) not null,
          dest       geography(point, 4326) not null,
          created_at timestamptz not null default now()
        )""")
    op.execute("create index ride_requests_created_at on ride_requests (created_at)")  # 예측은 시간대별로 센다
    op.execute("""
        create table trip_members (
          group_id   text not null references trips on delete cascade,
          request_id text not null, -- ride_requests를 참조하지 않는다: 이 표가 생기기 전에 확정된 조는 신청 기록이 없다
          primary key (group_id, request_id)
        )""")
    op.execute("insert into trip_members select group_id, unnest(members) from trips")
    op.execute("alter table trips drop column members")


def downgrade():
    op.execute("alter table trips add column members text[]")
    op.execute("""
        update trips t set members = coalesce(
          (select array_agg(request_id order by request_id) from trip_members m where m.group_id = t.group_id), '{}')""")
    op.execute("alter table trips alter column members set not null")
    op.execute("drop table trip_members")
    op.execute("drop table ride_requests")
