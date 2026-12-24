"""일행·호출·배차·운행 표 (피그마 ERD 04·06·12번). 칸과 상태 값의 기준은 0004와 같다."""
from alembic import op

from migrations.ids import text_id

revision = "0005"
down_revision = "0004"

# 저장한 기본 조건과 신청할 때의 조건이 같은 칸을 쓴다. 한도는 분 단위다
LIMITS = """
          taxi_type    text not null,
          gender_rule  text not null,
          max_size     int not null check (max_size > 0),
          walk_limit   int not null,
          wait_limit   int not null,
          detour_limit int not null"""


def upgrade():
    # 처음 뼈대의 trips(Redis 조 확정)는 ERD의 Trip이 아니다. 이름을 비켜 준다
    op.execute("alter table trips rename to confirmed_groups")
    op.execute("alter index trips_pkey rename to confirmed_groups_pkey")

    op.execute(f"""
        create table fare_policies (
          policy_id    {text_id("pol")},
          policy_name  text not null,
          version      int not null,
          region       text not null,
          valid_from   timestamptz not null,
          valid_to     timestamptz check (valid_to > valid_from),
          eligibility  jsonb not null,
          fare_rule    jsonb not null,
          driver_bonus numeric not null,
          unique (policy_name, version)
        )""")
    op.execute(f"""
        create table favorites (
          favorite_id {text_id("fav")},
          member_id   text not null references members,
          label       text not null,
          address     text not null,
          location    geography(point, 4326) not null,
          created_at  timestamptz not null default now(),
          updated_at  timestamptz not null default now()
        )""")
    op.execute(f"""
        create table ride_preferences (
          member_id    text primary key references members,{LIMITS}
        )""")
    op.execute(f"""
        create table payment_methods (
          method_id     {text_id("pm")},
          member_id     text not null references members,
          token_ref     text not null,
          label         text not null,
          is_default    boolean not null default false,
          registered_at timestamptz not null default now(),
          disabled_at   timestamptz
        )""")
    op.execute("create unique index payment_methods_default on payment_methods (member_id) where is_default and disabled_at is null")

    op.execute(f"""
        create table parties (
          party_id      {text_id("party")},
          created_at    timestamptz not null default now(),
          party_status  text not null,
          route_version int not null default 1
        )""")
    op.execute(f"""
        create table party_members (
          participant_id          {text_id("part")},
          party_id                text not null references parties,
          member_id               text not null references members,
          method_id               text references payment_methods,
          role                    text not null,
          invite_status           text not null
                                  check (invite_status in ('PENDING', 'ACCEPTED', 'DECLINED', 'CANCELED', 'EXPIRED')),
          invite_seq              int not null,
          replied_at              timestamptz,
          preferred_seq           int,
          confirmed_route_version int,
          dropoff                 geography(point, 4326),
          dropoff_name            text,
          pool_consent_at         timestamptz,
          mixed_consent_at        timestamptz,
          unique (party_id, member_id)
        )""")
    op.execute(f"""
        create table invitation_events (
          invite_event_id {text_id("inv")},
          participant_id  text not null references party_members,
          action          text not null,
          occurred_at     timestamptz not null default now()
        )""")

    op.execute(f"""
        create table calls (
          call_id        {text_id("call")},
          party_id       text not null unique references parties,
          parent_call_id text unique references calls,
          policy_id      text not null references fare_policies,
          origin         geography(point, 4326) not null,
          origin_name    text not null,
          mode           text not null,
          via            geography(point, 4326),
          via_name       text,
          scheduled_at   timestamptz,
          requested_at   timestamptz not null default now(),
          status         text not null default 'REQUESTED'
                         check (status in ('REQUESTED', 'PROVISIONAL', 'CONFIRMED', 'BOARDED', 'COMPLETED',
                                           'CANCELED', 'UNMATCHED', 'NO_SHOW')),
          agreed_cap     int check (agreed_cap >= 0),
          version        int not null default 1,
          request_key    text not null unique
        )""")
    op.execute(f"""
        create table call_conditions (
          call_id      text primary key references calls,
          zone_id      text references zones,
          ready_at     timestamptz not null,
          headcount    int not null check (headcount > 0),{LIMITS}
        )""")
    op.execute(f"""
        create table call_events (
          event_id      {text_id("cev")},
          call_id       text not null references calls,
          before_status text,
          after_status  text not null,
          reason        text,
          actor         text not null,
          occurred_at   timestamptz not null default now()
        )""")

    op.execute(f"""
        create table proposals (
          proposal_id       {text_id("prop")},
          shift_id          text references shifts,
          prior_proposal_id text references proposals,
          target_trip_id    text,
          version           int not null default 1,
          pickup_at         timestamptz not null,
          expires_at        timestamptz not null,
          status            text not null check (status in ('HELD', 'REP_PENDING', 'DRIVER_PENDING', 'CONFIRMED', 'CLOSED')),
          route_plan        jsonb not null,
          entrance          text not null,
          change_reason     text,
          close_reason      text
        )""")
    op.execute("""
        create table driver_requests (
          proposal_id  text not null references proposals,
          attempt_no   int not null,
          shift_id     text not null references shifts,
          requested_at timestamptz not null default now(),
          expires_at   timestamptz not null,
          decision     text check (decision in ('ACCEPTED', 'DECLINED')),
          replied_at   timestamptz,
          primary key (proposal_id, attempt_no)
        )""")
    op.execute("create unique index driver_requests_one_accepted on driver_requests (proposal_id) where decision = 'ACCEPTED'")
    op.execute(f"""
        create table offer_parties (
          offer_party_id {text_id("offer")},
          proposal_id    text not null references proposals,
          call_id        text not null references calls,
          rep_id         text references party_members,
          solo_est       int not null check (solo_est >= 0),
          pooled_est     int not null check (pooled_est >= 0),
          cap            int check (cap >= 0),
          detour         int not null,
          wait           int not null,
          decision       text check (decision in ('ACCEPTED', 'DECLINED')),
          replied_at     timestamptz,
          unique (proposal_id, call_id)
        )""")
    # 같은 칸의 시간은 겹칠 수 없다. 시간이 지난 임시 점유(HELD)도 RELEASED로 바꿔야 자리가 난다
    op.execute(f"""
        create table reservations (
          reservation_id {text_id("rsv")},
          bay_id         text not null references bays,
          proposal_id    text not null unique references proposals,
          start_at       timestamptz not null,
          end_at         timestamptz not null check (end_at > start_at),
          seat_count     int not null check (seat_count > 0),
          status         text not null check (status in ('HELD', 'RESERVED', 'OCCUPIED', 'RELEASED')),
          expires_at     timestamptz not null,
          constraint reservations_no_overlap
            exclude using gist (bay_id with =, tstzrange(start_at, end_at) with &&) where (status <> 'RELEASED')
        )""")
    op.execute(f"""
        create table dispatch_events (
          dispatch_event_id {text_id("dev")},
          proposal_id       text not null references proposals,
          call_id           text not null references calls,
          kind              text not null,
          actor             text not null,
          version           int not null,
          reason            text,
          created_at        timestamptz not null default now(),
          notified_at       timestamptz
        )""")

    op.execute(f"""
        create table trips (
          trip_id             {text_id("trip")},
          shift_id            text not null references shifts,
          final_proposal_id   text not null unique references proposals,
          status              text not null default 'ASSIGNED'
                              check (status in ('ASSIGNED', 'IN_PROGRESS', 'COMPLETED', 'CANCELED', 'INTERRUPTED')),
          started_at          timestamptz,
          ended_at            timestamptz,
          interruption_reason text,
          plate_shown         text not null
        )""")
    op.execute("create unique index trips_active_shift on trips (shift_id) where status in ('ASSIGNED', 'IN_PROGRESS')")
    op.execute("alter table proposals add foreign key (target_trip_id) references trips")
    # 확정 제안과 호출은 같은 offer_parties 줄을 가리켜야 한다
    op.execute(f"""
        create table trip_parties (
          trip_party_id        {text_id("tp")},
          trip_id              text not null references trips,
          accepted_proposal_id text not null,
          call_id              text not null,
          pin_ref              text not null,
          current_rep_id       text references party_members,
          pin_checked_at       timestamptz,
          result               text,
          joined_at            timestamptz,
          left_at              timestamptz,
          unique (trip_id, call_id),
          foreign key (accepted_proposal_id, call_id) references offer_parties (proposal_id, call_id)
        )""")
    # 호출마다 유효한 참여는 하나다. 재배차나 취소 때 left_at을 채워야 새 운행에 넣을 수 있다
    op.execute("create unique index trip_parties_active_call on trip_parties (call_id) where left_at is null")
    op.execute(f"""
        create table trip_stops (
          stop_id     {text_id("stop")},
          trip_id     text not null references trips,
          sequence    int not null,
          kind        text not null,
          location    geography(point, 4326) not null,
          status      text not null,
          eta         timestamptz,
          arrived_at  timestamptz,
          meter_total int check (meter_total >= 0),
          unique (trip_id, sequence),
          unique (trip_id, stop_id)
        )""")
    op.execute(f"""
        create table trip_passengers (
          ride_id         {text_id("ride")},
          trip_party_id   text not null references trip_parties,
          participant_id  text not null references party_members,
          pickup_stop_id  text references trip_stops,
          dropoff_stop_id text references trip_stops,
          seat_no         text,
          status          text not null default 'WAITING'
                          check (status in ('WAITING', 'CHECKED_IN', 'PIN_VERIFIED', 'RECHECK', 'BOARDED', 'ALIGHTED', 'NO_SHOW')),
          boarded_at      timestamptz,
          alighted_at     timestamptz,
          unique (trip_party_id, participant_id)
        )""")
    # 구간을 열 때는 도착 정차와 요금을 비워 두고, 닫을 때 채운다
    op.execute(f"""
        create table trip_segments (
          segment_id   {text_id("seg")},
          trip_id      text not null references trips,
          from_stop_id text not null,
          to_stop_id   text,
          sequence     int not null,
          meter_fare   int check (meter_fare >= 0),
          rider_count  int not null check (rider_count >= 0),
          status       text not null default 'OPEN' check (status in ('OPEN', 'CLOSED')),
          unique (trip_id, sequence),
          check (status = 'OPEN' or num_nonnulls(to_stop_id, meter_fare) = 2),
          foreign key (trip_id, from_stop_id) references trip_stops (trip_id, stop_id),
          foreign key (trip_id, to_stop_id) references trip_stops (trip_id, stop_id)
        )""")
    op.execute(f"""
        create table trip_events (
          trip_event_id {text_id("tev")},
          trip_id       text not null references trips,
          ride_id       text references trip_passengers,
          event_type    text not null,
          reason        text,
          occurred_at   timestamptz not null default now(),
          actor         text not null
        )""")
    # 운행 중 합류용이라 1차에는 쓰지 않는다
    op.execute("""
        create table offer_votes (
          offer_party_id text not null references offer_parties,
          participant_id text not null references party_members,
          decision       text check (decision in ('ACCEPTED', 'DECLINED')),
          required_at    timestamptz not null default now(),
          replied_at     timestamptz,
          primary key (offer_party_id, participant_id)
        )""")

    op.execute(f"""
        create table check_ins (
          checkin_id     {text_id("chk")},
          call_id        text not null,
          proposal_id    text not null,
          checked_at     timestamptz not null default now(),
          invalidated_at timestamptz,
          unique (call_id, proposal_id),
          foreign key (proposal_id, call_id) references offer_parties (proposal_id, call_id)
        )""")
    op.execute("""
        create table check_in_members (
          checkin_id text not null references check_ins,
          ride_id    text not null references trip_passengers,
          arrived_at timestamptz not null default now(),
          primary key (checkin_id, ride_id)
        )""")
    op.execute(f"""
        create table meet_sessions (
          session_id  {text_id("meet")},
          ride_id     text not null references trip_passengers,
          proposal_id text not null references proposals,
          status      text not null,
          started_at  timestamptz not null default now(),
          ended_at    timestamptz
        )""")
    op.execute("""
        create table contact_attempts (
          session_id          text not null references meet_sessions,
          attempt_no          int not null,
          channel             text not null,
          message             text not null,
          location_checked_at timestamptz,
          approved_at         timestamptz,
          sent_at             timestamptz,
          result              text not null default 'PENDING'
                              check (result in ('PENDING', 'APPROVED', 'CALLING', 'COMPLETED', 'CANCELED', 'FAILED')),
          primary key (session_id, attempt_no)
        )""")
    op.execute(f"""
        create table share_links (
          link_id    {text_id("shl")},
          ride_id    text not null references trip_passengers,
          expires_at timestamptz not null,
          revoked_at timestamptz,
          scope      text not null,
          link_ref   text not null unique
        )""")
    op.execute("""
        create table reviews (
          ride_id    text primary key references trip_passengers,
          rating     int not null check (rating between 1 and 5),
          comment    text check (char_length(comment) <= 300),
          created_at timestamptz not null default now()
        )""")

    for target in ["favorites (member_id)", "payment_methods (member_id)", "party_members (member_id)",
                   "invitation_events (participant_id)", "calls (status, requested_at desc)", "call_events (call_id, occurred_at)",
                   "proposals (shift_id)", "driver_requests (shift_id)", "offer_parties (call_id)",
                   "dispatch_events (call_id, created_at)", "trips (shift_id)", "trip_parties (call_id)",
                   "trip_passengers (participant_id)", "trip_events (trip_id, occurred_at)", "meet_sessions (ride_id)",
                   "share_links (ride_id)"]:
        op.execute(f"create index on {target}")


def downgrade():
    op.execute("""
        drop table reviews, share_links, contact_attempts, meet_sessions, check_in_members, check_ins, offer_votes,
                   trip_events, trip_segments, trip_passengers, trip_stops, trip_parties, trips, dispatch_events,
                   reservations, offer_parties, driver_requests, proposals, call_events, call_conditions, calls,
                   invitation_events, party_members, parties, payment_methods, ride_preferences, favorites, fare_policies""")
    op.execute("alter table confirmed_groups rename to trips")
    op.execute("alter index confirmed_groups_pkey rename to trips_pkey")
