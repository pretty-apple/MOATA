"""승차 지점 계획(v4.1): 지점·도로 구간, 통제 상태, 계획과 목표, 운행 전 약속. 추천은 0020의 표를 넓혀 쓴다.

0020의 zone_recommendations는 승차장마다 한 줄인 배분(zone_allocations)을 가리켜야 했다. 한 구역에 지점이 여럿이거나
목표가 0대인 계획은 그 표에 담을 수 없어, 추천은 배분과 계획 가운데 정확히 하나를 가리킨다.
"""
from alembic import op

from migrations.ids import text_id

revision = "0021"
down_revision = "0020"

PERMISSION = "text not null check (permission in ('SIM_ONLY', 'UNKNOWN', 'APPROVED', 'BLOCKED'))"
# 계획에서 나온 추천에 모두 있어야 하는 칸
PLANNED = "plan_id, event_venue_id, driver_id, vehicle_id, zone_id, area_id, candidate_id, slot_at, control_version, policy_revision"


def upgrade():
    # 지점 하나는 배차 정책 하나와 짝이다. 정책의 revision이 바뀌면 다시 승인하기 전까지 쓰지 않는다
    op.execute(f"""
        create table planning_sites (
          candidate_id     text primary key check (candidate_id <> '' and position('@' in candidate_id) = 0),
          event_venue_id   text not null references event_venues,
          area_id          text not null,
          zone_id          text not null unique references zones,
          walk_point       geography(point, 4326) not null,
          approach_heading int not null check (approach_heading between 0 and 359),
          side             text not null check (side in ('left', 'right')),
          lane             text not null,
          waiting_people   int not null check (waiting_people >= 0),
          permission       {PERMISSION},
          policy_revision  bigint check (policy_revision > 0),
          valid_from       timestamptz not null,
          valid_to         timestamptz check (valid_to > valid_from),
          check (permission <> 'APPROVED' or policy_revision is not null)
        )""")
    # 구간 안에서 차 bays대가 설 자리를 옮길 수 있다. 거리는 선의 시작점부터 잰다
    op.execute(f"""
        create table planning_curbs (
          curb_id          {text_id("crb")} check (position('@' in curb_id) = 0),
          event_venue_id   text not null references event_venues,
          area_id          text not null,
          zone_id          text not null unique references zones,
          curb_line        geography(linestring, 4326) not null,
          sidewalk_line    geography(linestring, 4326) not null,
          approach_heading int not null check (approach_heading between 0 and 359),
          side             text not null check (side in ('left', 'right')),
          lane             text not null,
          bays             int not null check (bays > 0),
          bay_meters       numeric not null check (bay_meters > 0),
          margin_meters    numeric not null check (margin_meters >= 0),
          min_teams        int not null check (min_teams > 0),
          blocked_meters   jsonb not null default '[]' check (jsonb_typeof(blocked_meters) = 'array'),
          waiting_people   int not null check (waiting_people >= 0),
          permission       {PERMISSION},
          policy_revision  bigint check (policy_revision > 0),
          valid_from       timestamptz not null,
          valid_to         timestamptz check (valid_to > valid_from),
          check (permission <> 'APPROVED' or policy_revision is not null)
        )""")
    # 고정 지점과 도로 구간을 candidate_id의 '@' 앞부분으로 함께 찾는다
    op.execute("""
        create view planning_places as
          select candidate_id as place_id, event_venue_id, area_id, zone_id, permission, policy_revision, valid_from, valid_to from planning_sites
          union all
          select curb_id, event_venue_id, area_id, zone_id, permission, policy_revision, valid_from, valid_to from planning_curbs""")
    op.execute("""
        create table planning_controls (
          event_venue_id  text primary key references event_venues,
          control_version bigint not null check (control_version > 0),
          blocks          jsonb not null check (jsonb_typeof(blocks) = 'object'),
          changed_at      timestamptz not null
        )""")
    op.execute("""
        create table planning_runs (
          plan_id         text primary key,
          event_venue_id  text not null references event_venues,
          mode            text not null check (mode in ('REPLAY', 'SHADOW')),
          replay_id       text references event_replays,
          generation      bigint not null check (generation > 0),
          forecast_id     text not null,
          control_version bigint not null check (control_version > 0),
          map_version     text not null,
          model_version   text not null,
          fleet_id        text not null,
          signature       text not null,
          issued_at       timestamptz not null,
          valid_until     timestamptz not null check (valid_until > issued_at),
          bucket_at       timestamptz not null check (bucket_at >= valid_until),
          unplaced_teams  int not null check (unplaced_teams >= 0),
          review_teams    int not null check (review_teams >= 0),
          later_teams     int not null check (later_teams >= 0),
          is_published    boolean not null default true,
          check ((mode = 'REPLAY') = (replay_id is not null)),
          unique nulls not distinct (event_venue_id, mode, replay_id, generation)
        )""")
    op.execute("create unique index planning_runs_current on planning_runs (event_venue_id, mode, replay_id) nulls not distinct where is_published")
    # 기사·차량·승객 ID를 두지 않는다. 비교에는 대수만 쓴다
    op.execute("""
        create table planning_targets (
          plan_id         text not null references planning_runs,
          slot_at         timestamptz not null,
          candidate_id    text not null,
          area_id         text not null,
          zone_id         text references zones,
          vehicle_point   geography(point, 4326) not null,
          approach        text not null,
          team_count      int not null check (team_count >= 0),
          confirmed_pairs int not null check (confirmed_pairs >= 0),
          pair_savings    int not null check (pair_savings between confirmed_pairs and team_count / 2),
          target_count    int not null check (target_count = team_count - pair_savings),
          capacity        int not null check (capacity >= target_count),
          secured_count   int not null check (secured_count >= 0),
          pending_count   int not null check (pending_count between 0 and greatest(target_count - secured_count, 0)),
          primary key (plan_id, slot_at, candidate_id)
        )""")
    op.execute("""
        create table planning_call_holds (
          call_id         text primary key references calls,
          candidate_id    text not null,
          alternative_id  text check (alternative_id <> candidate_id),
          version         bigint not null check (version > 0),
          status          text not null check (status in ('HELD', 'RECONSENT_REQUIRED', 'PAUSED')),
          control_version bigint not null check (control_version > 0),
          updated_at      timestamptz not null,
          check (alternative_id is null or status = 'RECONSENT_REQUIRED')
        )""")
    op.execute("""
        alter table zone_recommendations
          alter allocation_id drop not null,
          add plan_id         text references planning_runs,
          add event_venue_id  text references event_venues,
          add replay_id       text references event_replays,
          add driver_id       text,
          add vehicle_id      text,
          add zone_id         text references zones,
          add area_id         text,
          add candidate_id    text,
          add slot_at         timestamptz,
          add control_version bigint,
          add policy_revision bigint,
          add close_reason    text,
          add cooldown_until  timestamptz check (cooldown_until >= closed_at)""")
    op.execute(f"""
        alter table zone_recommendations
          add constraint zone_recommendations_basis check (num_nonnulls(allocation_id, plan_id) = 1),
          add constraint zone_recommendations_planned check (plan_id is null or num_nonnulls({PLANNED}) = 10),
          add constraint zone_recommendations_shift foreign key (shift_id, driver_id, vehicle_id) references shifts (shift_id, driver_id, vehicle_id)""")
    # 0020의 근무당 한 건에 더해, 근무를 새로 열어도 같은 차와 기사가 두 곳에 잡히지 않게 한다
    op.execute("create unique index zone_recommendations_open_driver on zone_recommendations (driver_id) where closed_at is null")
    op.execute("create unique index zone_recommendations_open_vehicle on zone_recommendations (vehicle_id) where closed_at is null")
    for target in ["zone_recommendations (event_venue_id) where closed_at is null", "zone_recommendations (cooldown_until) where cooldown_until is not null",
                   "planning_sites (event_venue_id)", "planning_curbs (event_venue_id)"]:
        op.execute(f"create index on {target}")


def downgrade():
    # 계획에서 나온 추천은 0020의 모양으로 옮길 수 없다. 기사의 답을 조용히 지우지 않고 멈춘다
    op.execute("""
        do $$ begin
          if exists (select 1 from zone_recommendations where plan_id is not null) then
            raise exception '계획에서 나온 추천 기록이 있어 되돌리지 않습니다';
          end if;
          if exists (select 1 from planning_call_holds) then
            raise exception '운행 전 약속 기록이 있어 되돌리지 않습니다';
          end if;
        end $$""")
    op.execute("drop index zone_recommendations_open_vehicle, zone_recommendations_open_driver")
    op.execute("""
        alter table zone_recommendations
          drop constraint zone_recommendations_shift, drop constraint zone_recommendations_planned, drop constraint zone_recommendations_basis,
          drop cooldown_until, drop close_reason, drop policy_revision, drop control_version, drop slot_at, drop candidate_id, drop area_id,
          drop zone_id, drop vehicle_id, drop driver_id, drop replay_id, drop event_venue_id, drop plan_id,
          alter allocation_id set not null""")
    op.execute("drop view planning_places")
    op.execute("drop table planning_call_holds, planning_targets, planning_runs, planning_controls, planning_curbs, planning_sites")
