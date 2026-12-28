"""배차 엔진: 매칭 작업의 소유권, 제안 확보, 기사 위치, 제외 쌍 (02 배차 설계 11.2)."""
from alembic import op

revision = "0013"
down_revision = "0012"

OPEN = "where decision is null and closed_at is null"
CHANGED = "calls, proposals, offer_parties, driver_requests, shifts, call_events, dispatch_events, trip_events"
ADDED = "dispatch_context, dispatch_quotes, dispatch_member_holds, dispatch_exclusions, dispatch_presence, dispatch_pickup_policy"


def lock(tables):
    """배차 쓰기를 멈추고 자료를 확인한다. 먼저 들어온 쓰기는 끝나기를 기다리고, 5초 안에 못 얻으면 아무것도 바꾸지 않고 실패한다."""
    op.execute("set local lock_timeout = '5s'")
    op.execute("select pg_advisory_xact_lock(2, 1)")  # dispatch.repository.lock과 같은 잠금
    op.execute(f"lock table {tables} in access exclusive mode")  # 이 잠금을 쓰지 않는 쓰기도 막는다. 순서는 배차 코드의 잠금 순서다


def upgrade():
    lock(f"{CHANGED}, outbox")
    # 누구의 요청인지 복원할 수 없는 진행 건은 고치지 않고 멈춘다. 먼저 기존 경로에서 끝내야 한다
    op.execute("""
        do $$
        declare bad text;
        begin
          select string_agg(proposal_id || '#' || attempt_no, ', ' order by proposal_id, attempt_no) into bad
            from driver_requests where decision is null or attempt_no not between 1 and 3;
          if bad is not null then
            raise exception '응답을 기다리거나 차례 번호가 1~3을 벗어난 기사 요청이 있어 멈춥니다: %', bad;
          end if;
        end $$""")

    # 결과는 한 번에 채운다
    op.execute("""
        create table dispatch_jobs (
          job_id         text primary key,
          request_body   jsonb not null,
          result_body    jsonb,
          selection_body jsonb,
          received_at    timestamptz,
          check (num_nonnulls(result_body, selection_body, received_at) in (0, 3))
        )""")
    # version은 호출 조건, dispatch_generation은 매칭 작업의 소유권, state_version은 앱에 보내는 순서다
    op.execute("""
        alter table calls
          add dispatch_job_id     text references dispatch_jobs,
          add dispatch_generation bigint not null default 0,
          add active_proposal_id  text,
          add state_version       bigint not null default 0,
          add constraint calls_held_offer_fk foreign key (active_proposal_id, call_id) references offer_parties (proposal_id, call_id),
          add constraint calls_held_owner_ck check (active_proposal_id is null or (status = 'PROVISIONAL' and dispatch_job_id is null))""")
    op.execute("""
        alter table shifts
          add state_version bigint not null default 0,
          add constraint shifts_dispatch_ids unique (shift_id, driver_id, vehicle_id)""")
    for table, key, kind in (("calls", "call_id", "CALL"), ("shifts", "shift_id", "SHIFT")):
        op.execute(f"""
            update {table} t set state_version = o.last
              from (select entity_key, max(state_version) as last from outbox where entity_kind = '{kind}' group by entity_key) o
             where o.entity_key = t.{key} and o.last is not null""")

    op.execute("""
        create table dispatch_pickup_policy (
          zone_id             text primary key references zones,
          pickup_point_id     text not null unique,
          stop_seconds        int not null check (stop_seconds > 0),
          cutoff_lead_seconds int not null check (cutoff_lead_seconds >= 0),
          revision            bigint not null check (revision > 0)
        )""")
    # 근무마다 마지막 위치 한 건. WAITING은 확인된 도착 기록이 있을 때만 쓴다
    op.execute("""
        create table dispatch_presence (
          shift_id    text primary key references shifts,
          recorded_at timestamptz not null,
          seq         bigint not null,
          received_at timestamptz not null,
          position    geography(point, 4326) not null,
          zone_id     text references zones,
          phase       text not null check (phase in ('WAITING', 'INBOUND', 'NEARBY')),
          arrived_at  timestamptz,
          check ((phase = 'WAITING') = (arrived_at is not null)),
          check (phase = 'NEARBY' or zone_id is not null)
        )""")
    op.execute("""
        create table dispatch_context (
          proposal_id  text primary key references proposals,
          job_id       text not null references dispatch_jobs,
          candidate_id text not null,
          zone_id      text not null references dispatch_pickup_policy,
          held_at      timestamptz not null,
          rep_by       timestamptz check (rep_by > held_at),
          secure_by    timestamptz not null,
          quote_id     text not null,
          quote_until  timestamptz not null,
          snapshot     jsonb not null,
          unique (job_id, candidate_id),
          check (secure_by > held_at and quote_until > held_at)
        )""")
    # E에 견적을 물은 조건과 그 회신. 한 견적은 물었던 요청 하나에만 묶인다
    op.execute("""
        create table dispatch_quotes (
          quote_request_id text primary key,
          job_id           text not null references dispatch_jobs,
          candidate_id     text not null,
          basis            jsonb not null,
          requested_at     timestamptz not null,
          quote_id         text unique,
          quote_body       jsonb,
          received_at      timestamptz,
          check (num_nonnulls(quote_id, quote_body, received_at) in (0, 3))
        )""")
    op.execute("""
        create table dispatch_member_holds (
          member_id   text primary key references members,
          proposal_id text not null,
          call_id     text not null,
          foreign key (proposal_id, call_id) references offer_parties (proposal_id, call_id)
        )""")
    op.execute("create index dispatch_members_owner on dispatch_member_holds (proposal_id)")
    # 대표가 거절했거나 응답하지 않은 쌍. 호출이 살아 있는 동안 다시 제안하지 않는다
    op.execute("""
        create table dispatch_exclusions (
          call_lo     text not null references calls,
          call_hi     text not null references calls,
          proposal_id text not null references proposals,
          primary key (call_lo, call_hi),
          check (call_lo collate "C" < call_hi collate "C")
        )""")

    # 한 트랜잭션에서 남긴 이력은 시각이 같다. 운영 화면이 저장한 순서로 보여 줄 번호
    for table in ("call_events", "dispatch_events", "trip_events"):
        op.execute(f"alter table {table} add event_no bigint not null generated always as identity")

    op.execute("alter table offer_parties add reply_receipt jsonb")
    # 기사와 차량이 모두 빈 줄은 결정이 끝난 예전 기록만 허용한다. 배차 엔진은 항상 둘 다 채운다
    op.execute("""
        alter table driver_requests
          add reply_receipt jsonb,
          add driver_id     text references drivers,
          add vehicle_id    text references vehicles,
          add closed_at     timestamptz,
          add close_reason  text,
          add constraint dr_shift_fk foreign key (shift_id, driver_id, vehicle_id) references shifts (shift_id, driver_id, vehicle_id),
          add constraint dr_attempt_ck check (attempt_no between 1 and 3),
          add constraint dr_identity_ck check (
            (driver_id is null and vehicle_id is null and decision is not null)
            or (driver_id is not null and vehicle_id is not null and requested_at < expires_at
                and ((closed_at is null and decision is null and replied_at is null and close_reason is null)
                  or (closed_at is not null and close_reason is not null
                      and ((decision is null and replied_at is null)
                        or (decision is not null and replied_at is not null and replied_at >= requested_at and replied_at < expires_at)))))),
          add constraint dr_distinct_driver unique (proposal_id, driver_id)""")
    for name, column in (("dr_open_proposal", "proposal_id"), ("dr_open_shift", "shift_id"), ("dr_open_driver", "driver_id"),
                         ("dr_open_vehicle", "vehicle_id")):
        op.execute(f"create unique index {name} on driver_requests ({column}) {OPEN}")
    op.execute(f"create index dr_due on driver_requests (expires_at) {OPEN}")
    op.execute("create index dispatch_hold_due on proposals (expires_at) where status in ('REP_PENDING', 'DRIVER_PENDING')")
    op.execute("create index calls_wait_due on calls (wait_limit_at) where status = 'REQUESTED'")


def downgrade():
    lock(f"dispatch_jobs, {CHANGED}, {ADDED}")
    # 되돌리면 표와 열이 사라져 복원할 수 없는 기록이 하나라도 있으면 멈춘다. 마지막 위치(dispatch_presence)는 앱이 다시 보내므로 막지 않는다
    op.execute("""
        do $$
        declare kept text;
        begin
          select string_agg(key || ' (' || reason || ')', ', ') into kept from (
            select key, reason from (
              select proposal_id as key, '진행 중인 배차 제안' as reason, 1 as step from proposals join dispatch_context using (proposal_id)
               where status in ('REP_PENDING', 'DRIVER_PENDING')
              union all select call_id, '진행 중인 호출 점유', 1 from calls where active_proposal_id is not null
              union all select proposal_id || '#' || attempt_no, '기사 요청의 기사·종료·응답 기록', 2 from driver_requests
               where num_nonnulls(driver_id, vehicle_id, closed_at, close_reason, reply_receipt) > 0
              union all select proposal_id, '확보 당시 배차 기록', 3 from dispatch_context
              union all select proposal_id || '/' || call_id, '대표 응답 기록', 4 from offer_parties where reply_receipt is not null
              union all select job_id, '매칭 작업 기록', 5 from dispatch_jobs
              union all select call_lo || '+' || call_hi, '다시 제안하지 않을 쌍', 6 from dispatch_exclusions
              union all select zone_id, '승차 지점 정책', 7 from dispatch_pickup_policy
            ) found order by step, key limit 20) first;
          if kept is not null then
            raise exception '복원할 수 없는 배차 기록이 있어 되돌리지 않습니다: %', kept;
          end if;
        end $$""")
    op.execute("drop index calls_wait_due, dispatch_hold_due, dr_due, dr_open_vehicle, dr_open_driver, dr_open_shift, dr_open_proposal")
    op.execute("""
        alter table driver_requests
          drop constraint dr_distinct_driver, drop constraint dr_identity_ck, drop constraint dr_attempt_ck, drop constraint dr_shift_fk,
          drop close_reason, drop closed_at, drop vehicle_id, drop driver_id, drop reply_receipt""")
    op.execute("alter table offer_parties drop reply_receipt")
    for table in ("trip_events", "dispatch_events", "call_events"):
        op.execute(f"alter table {table} drop event_no")
    op.execute("drop table dispatch_exclusions, dispatch_member_holds, dispatch_quotes, dispatch_context, dispatch_presence, dispatch_pickup_policy")
    op.execute("alter table shifts drop constraint shifts_dispatch_ids, drop state_version")
    op.execute("""
        alter table calls drop constraint calls_held_owner_ck, drop constraint calls_held_offer_fk,
          drop state_version, drop active_proposal_id, drop dispatch_generation, drop dispatch_job_id""")
    op.execute("drop table dispatch_jobs")
