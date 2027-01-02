"""승차 지점 계획(v4.1): 지점·도로 구간, 통제 상태, 계획과 목표, 운행 전 약속. 추천은 0020의 표를 넓혀 쓴다.

0020의 zone_recommendations는 승차장마다 한 줄인 배분(zone_allocations)을 가리켜야 했다. 한 구역에 지점이 여럿이거나
목표가 0대인 계획은 그 표에 담을 수 없어, 추천은 배분과 계획 가운데 정확히 하나를 가리킨다.
"""
from alembic import op

revision = "0021"
down_revision = "0020"

PERMISSION = "text not null check (permission in ('UNKNOWN', 'APPROVED', 'BLOCKED'))"
# 계획에서 나온 추천에 모두 있어야 하는 칸
PLANNED = ("plan_id", "area_id", "candidate_id", "place_key", "control_version", "policy_revision", "seat_count", "is_pool", "taxi_type")
# 배분에서 나온 추천에도 있어야 하는 칸. 넣는 쪽이 비워 두면 근무와 배분에서 채운다
SHARED = ("driver_id", "vehicle_id", "event_venue_id", "zone_id", "slot_at", "slot_end")
# [[시작, 끝], ...]. 값이 하나라도 이 모양이 아니면 그 장소의 통제 반영이 모두 멈춘다
BAD_RANGE = """strict $[*] ? (@.type() != "array" || @.size() != 2 || @[0].type() != "number" || @[1].type() != "number" || @[0] < 0 || @[1] <= @[0] || @[1] > 100000)"""
# 0021에서 생긴 기록. 하나라도 있으면 되돌리지 않는다
KEPT = {
    "승차 지점": "planning_places", "진입로": "planning_lanes", "계획": "planning_runs", "운행 전 약속": "planning_call_holds",
    "추천의 종료 사유": "zone_recommendations where close_reason is not null"}


ANY = "insert or update or delete or truncate"
MAP_CHANGES = ((ANY, "planning_places"), (ANY, "planning_curbs"), (ANY, "planning_lanes"), ("update of location, event_venue_id", "zones"),
               ("insert or delete or update of zone_id", "bays"))
# 잠금을 기다린 뒤에도 처음 시점의 값만 보이면, 그사이 커밋된 기록을 없다고 보고 지운다
READ_COMMITTED = """
    do $$ begin
      if current_setting('transaction_isolation') <> 'read committed' then raise exception '격리 수준이 READ COMMITTED인 연결에서 실행하세요'; end if;
    end $$"""


def upgrade():
    op.execute(READ_COMMITTED)
    # 추천을 쓰는 쪽은 추천 표부터 잠근다. calls·zones를 먼저 잠그고 기다리면 호출까지 막힌다
    op.execute("lock table zone_recommendations in access exclusive mode")
    # 배분의 행사장과 구역이 어긋나면 어느 행사장의 통제도 그 추천을 찾지 못한다. 고칠 값을 사람이 정해야 해서 멈춘다
    op.execute("""
        do $$ begin
          if exists (select 1 from zone_allocations a join zones z using (zone_id) where z.event_venue_id <> a.event_venue_id) then
            raise exception '배분의 행사장과 구역의 행사장이 다릅니다';
          end if;
        end $$""")
    op.execute("""
        alter table zone_recommendations
          alter allocation_id drop not null,
          add plan_id         text,
          add event_venue_id  text,
          add driver_id       text,
          add vehicle_id      text,
          add zone_id         text,
          add area_id         text,
          add candidate_id    text,
          add place_key       text,
          add slot_at         timestamptz,
          add slot_end        timestamptz check (slot_end > slot_at),
          add seat_count      int check (seat_count > 0),
          add is_pool         boolean,
          add taxi_type       text,
          add control_version bigint,
          add policy_revision bigint,
          add close_reason    text""")
    op.execute("""
        update zone_recommendations r set driver_id = s.driver_id, vehicle_id = s.vehicle_id, event_venue_id = a.event_venue_id, zone_id = a.zone_id,
               slot_at = a.bucket_at, slot_end = a.bucket_at + interval '10 minutes', expires_at = least(r.expires_at, '2199-12-31')
          from shifts s, zone_allocations a where s.shift_id = r.shift_id and a.allocation_id = r.allocation_id""")
    # 끝난 근무에 열려 남은 추천은 같은 기사의 새 추천을 막는다
    op.execute("""
        update zone_recommendations r set status = 'CLOSED', closed_at = clock_timestamp(), close_reason = 'SHIFT_CLOSED'
          from shifts s where s.shift_id = r.shift_id and s.offline_at is not null and r.closed_at is null""")
    op.execute("""
        create function fill_zone_recommendation() returns trigger language plpgsql as $$ begin
          select coalesce(new.driver_id, s.driver_id), coalesce(new.vehicle_id, s.vehicle_id) into new.driver_id, new.vehicle_id
            from shifts s where s.shift_id = new.shift_id;
          if new.allocation_id is not null then
            select a.event_venue_id, a.zone_id, a.bucket_at, a.bucket_at + interval '10 minutes'
              into new.event_venue_id, new.zone_id, new.slot_at, new.slot_end
              from zone_allocations a where a.allocation_id = new.allocation_id;
          end if;
          return new;
        end $$""")
    op.execute("create trigger zone_recommendations_fill before insert on zone_recommendations for each row execute function fill_zone_recommendation()")
    op.execute(f"""
        alter table zone_recommendations {", ".join(f"alter {c} set not null" for c in SHARED)},
          add constraint zone_recommendations_basis check (num_nonnulls(allocation_id, plan_id) = 1),
          add constraint zone_recommendations_planned check (plan_id is null or num_nonnulls({", ".join(PLANNED)}) = {len(PLANNED)}),
          add constraint zone_recommendations_time check (least(created_at, slot_at, closed_at, responded_at) >= '2000-01-01'
            and greatest(expires_at, slot_end, closed_at, responded_at) <= '2200-01-01')""")
    # 0020의 근무당 한 건에 더해, 근무를 새로 열어도 같은 차와 기사가 두 곳에 잡히지 않게 한다
    op.execute("create unique index zone_recommendations_open_driver on zone_recommendations (driver_id) where closed_at is null")
    op.execute("create unique index zone_recommendations_open_vehicle on zone_recommendations (vehicle_id) where closed_at is null")
    for target in ["(event_venue_id) where closed_at is null", "(event_venue_id, created_at)"]:
        op.execute(f"create index on zone_recommendations {target}")
    op.execute("create index zone_recommendations_refused on zone_recommendations (closed_at) where status in ('DECLINED', 'EXPIRED')")
    # 여기부터 배차와 호출이 쓰는 표를 잠근다. 오래 걸리는 추천 이력은 위에서 먼저 끝냈다
    op.execute("alter table zones add constraint zones_venue unique (event_venue_id, zone_id)")
    op.execute("""
        alter table zone_allocations add constraint zone_allocations_place foreign key (event_venue_id, zone_id) references zones (event_venue_id, zone_id),
          add constraint zone_allocations_slot unique (allocation_id, event_venue_id, zone_id, bucket_at)""")
    op.execute("""
        create table planning_lanes (
          event_venue_id text not null references event_venues,
          lane           text not null check (lane <> ''),
          max_cars       int not null check (max_cars >= 0),
          primary key (event_venue_id, lane)
        )""")
    # 고정 지점(SITE)과 도로 구간(CURB)을 한 표에 둔다. 같은 ID나 같은 정차 칸을 두 곳이 쓰지 못한다
    op.execute(f"""
        create table planning_places (
          place_id         text primary key check (place_id <> '' and position('@' in place_id) = 0),
          kind             text not null check (kind in ('SITE', 'CURB')),
          event_venue_id   text not null,
          area_id          text not null,
          zone_id          text not null unique,
          walk_point       geography(point, 4326),
          approach_heading int not null check (approach_heading between 0 and 359),
          side             text not null check (side in ('left', 'right')),
          lane             text not null,
          waiting_people   int not null check (waiting_people >= 0),
          permission       {PERMISSION},
          policy_revision  bigint check (policy_revision > 0),
          valid_from       timestamptz not null check (valid_from between '2000-01-01' and '2200-01-01'),
          valid_to         timestamptz check (valid_to > valid_from and valid_to <= '2200-01-01'),
          check ((kind = 'SITE') = (walk_point is not null)),
          check (permission <> 'APPROVED' or policy_revision is not null),
          unique (place_id, kind),
          foreign key (event_venue_id, zone_id) references zones (event_venue_id, zone_id),
          foreign key (event_venue_id, lane) references planning_lanes
        )""")
    # 구간 안에서 차 bays대가 설 자리를 옮길 수 있다. 거리는 선의 시작점부터 잰다
    op.execute(f"""
        create table planning_curbs (
          place_id       text primary key,
          kind           text not null default 'CURB' check (kind = 'CURB'),
          curb_line      geography(linestring, 4326) not null check (st_length(curb_line) between 1 and 100000),
          sidewalk_line  geography(linestring, 4326) not null check (st_length(sidewalk_line) between 1 and 100000),
          bays           int not null check (bays between 1 and 100),
          bay_meters     numeric(5, 2) not null check (bay_meters between 1 and 100),
          margin_meters  numeric(6, 2) not null check (margin_meters between 0 and 1000),
          min_teams      int not null check (min_teams > 0),
          blocked_meters jsonb not null default '[]'
                         check (jsonb_typeof(blocked_meters) = 'array' and not jsonb_path_exists(blocked_meters, '{BAD_RANGE}')),
          foreign key (place_id, kind) references planning_places (place_id, kind)
        )""")
    op.execute("""
        create table planning_controls (
          event_venue_id  text primary key references event_venues,
          control_version bigint not null check (control_version > 0),
          blocks          jsonb not null check (jsonb_typeof(blocks) = 'array'),
          changed_at      timestamptz not null
        )""")
    # forecast_id가 비면 실제 호출만으로 세운 계획이다. 예측은 오래되면 지우므로 외래 키로 묶지 않는다
    op.execute("""
        create table planning_runs (
          plan_id         text primary key,
          event_venue_id  text not null references event_venues,
          generation      bigint not null check (generation > 0),
          forecast_id     text,
          control_version bigint not null check (control_version > 0),
          map_version     text not null,
          model_version   text,
          fleet_id        text not null,
          signature       text not null,
          issued_at       timestamptz not null,
          valid_until     timestamptz not null check (valid_until > issued_at and valid_until <= issued_at + interval '2 minutes'),
          bucket_at       timestamptz not null check (bucket_at >= valid_until),
          unplaced_teams  int not null check (unplaced_teams >= 0),
          review_teams    int not null check (review_teams >= 0),
          later_teams     int not null check (later_teams >= 0),
          unknown_cells   int not null check (unknown_cells >= 0),
          idle_taxi_count int check (idle_taxi_count >= 0),
          is_published    boolean not null default true,
          check ((forecast_id is null) = (model_version is null)),
          unique (event_venue_id, generation)
        )""")
    op.execute("create unique index planning_runs_current on planning_runs (event_venue_id) where is_published")
    # 기사·차량·승객 ID를 두지 않는다. 비교에는 대수와 인원만 쓴다
    op.execute("""
        create table planning_targets (
          plan_id         text not null references planning_runs,
          slot_at         timestamptz not null,
          candidate_id    text not null,
          area_id         text not null,
          zone_id         text not null references zones,
          vehicle_point   geography(point, 4326) not null,
          approach        text not null,
          team_count      int not null check (team_count >= 0),
          people_count    int not null check (people_count >= team_count),
          confirmed_pairs int not null check (confirmed_pairs >= 0),
          pair_savings    int not null check (pair_savings between confirmed_pairs and team_count / 2),
          target_count    int not null check (target_count = team_count - pair_savings),
          capacity        int not null check (capacity >= 0),
          secured_count   int not null check (secured_count between 0 and target_count),
          pending_count   int not null check (pending_count between 0 and target_count - secured_count),
          primary key (plan_id, slot_at, candidate_id)
        )""")
    # key는 승객이 약속했거나 본 지점의 구역·위치·방향·정책이다. 이름이 같아도 내용이 바뀌면 다시 묻는다
    op.execute("""
        create table planning_call_holds (
          call_id         text primary key references calls,
          event_venue_id  text not null references event_venues,
          candidate_id    text not null,
          place_key       text not null,
          slot_at         timestamptz not null,
          alternative_id  text,
          alternative_key text,
          version         bigint not null check (version > 0),
          status          text not null check (status in ('HELD', 'RECONSENT_REQUIRED', 'PAUSED')),
          control_version bigint not null check (control_version > 0),
          updated_at      timestamptz not null,
          check ((alternative_id is null) = (alternative_key is null)),
          check (alternative_id <> candidate_id or alternative_key is distinct from place_key),
          check (alternative_id is null or status = 'RECONSENT_REQUIRED')
        )""")
    # 호출을 센 행사장. 옆 행사장의 지도가 바뀌어도 담당이 넘어가지 않아 같은 승객에게 차를 두 번 부르지 않는다
    op.execute("""
        create table planning_call_venues (
          call_id        text primary key references calls,
          event_venue_id text not null references event_venues
        )""")
    for target in ["planning_places (event_venue_id)", "planning_call_holds (event_venue_id)", "planning_call_venues (event_venue_id)"]:
        op.execute(f"create index on {target}")
    # 배분을 고치거나 추천을 다른 배분으로 옮기면 추천에 적어 둔 구역이 낡는다. 배분의 값과 함께 묶어 막는다
    op.execute("""
        alter table zone_recommendations
          add constraint zone_recommendations_plan foreign key (plan_id) references planning_runs,
          add constraint zone_recommendations_shift foreign key (shift_id, driver_id, vehicle_id) references shifts (shift_id, driver_id, vehicle_id),
          add constraint zone_recommendations_place foreign key (event_venue_id, zone_id) references zones (event_venue_id, zone_id),
          add constraint zone_recommendations_slot foreign key (allocation_id, event_venue_id, zone_id, slot_at)
            references zone_allocations (allocation_id, event_venue_id, zone_id, bucket_at)""")
    # 지도를 바꾸는 문장은 행을 잠그기 전에 지도 잠금부터 잡는다. 수락과 계획은 같은 잠금을 함께 쥐고 확인한다.
    # 도로 위의 자리는 옆 구역의 고정 승차장에도 걸려 있어 그 구역만 잠가서는 막을 수 없다
    op.execute("""
        create function lock_planning_map() returns trigger language plpgsql as $$ begin
          perform pg_advisory_xact_lock(hashtext('planning-map'), 0);
          return null;
        end $$""")
    for event, table in MAP_CHANGES:
        op.execute(f"create trigger planning_map before {event} on {table} for each statement execute function lock_planning_map()")


def downgrade():
    op.execute(READ_COMMITTED)
    # 확인한 뒤 지우기 전에 들어온 답까지 잃지 않도록 먼저 잠근다
    op.execute("lock table zone_recommendations, planning_call_holds, planning_places, planning_lanes, planning_runs in access exclusive mode")
    # 기사의 답, 승객의 약속, 현장 확인과 막아 둔 곳, 그때의 예측으로 만든 목표는 다시 만들 수 없다. 백업하고 비우는 일은 사람이 정한다
    for name, rows in KEPT.items():
        op.execute(f"do $$ begin if exists (select 1 from {rows}) then raise exception '{name} 기록이 있어 되돌리지 않습니다'; end if; end $$")
    op.execute("drop trigger planning_map on zones")
    op.execute("drop trigger planning_map on bays")
    op.execute("drop trigger zone_recommendations_fill on zone_recommendations")
    op.execute("drop function fill_zone_recommendation()")
    op.execute("drop index zone_recommendations_open_vehicle, zone_recommendations_open_driver, zone_recommendations_refused")
    op.execute("""
        alter table zone_recommendations
          drop constraint zone_recommendations_place, drop constraint zone_recommendations_shift,
          drop constraint zone_recommendations_planned, drop constraint zone_recommendations_basis,
          drop constraint zone_recommendations_time, drop constraint zone_recommendations_slot, drop close_reason, drop policy_revision, drop control_version, drop taxi_type,
          drop is_pool, drop seat_count, drop slot_end, drop slot_at, drop place_key, drop candidate_id, drop area_id,
          drop zone_id, drop vehicle_id, drop driver_id, drop event_venue_id, drop plan_id,
          alter allocation_id set not null""")
    op.execute("drop table planning_call_venues, planning_call_holds, planning_targets, planning_runs, planning_controls, planning_curbs, planning_places, planning_lanes")
    op.execute("drop function lock_planning_map()")
    op.execute("alter table zone_allocations drop constraint zone_allocations_slot, drop constraint zone_allocations_place")
    op.execute("alter table zones drop constraint zones_venue")
