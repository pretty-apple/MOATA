"""문의·제재·정산·결제·알림 표와 ERD 모양의 outbox (피그마 ERD 04·06·08·12번). 칸과 상태 값의 기준은 0004와 같다.

금액은 원 단위 정수다.
"""
from alembic import op

from migrations.ids import text_id

revision = "0006"
down_revision = "0005"


def upgrade():
    op.execute(f"""
        create table cases (
          case_id        {text_id("case")},
          member_id      text references members,
          driver_id      text references drivers,
          assignee_id    text references operators,
          kind           text not null check (kind in ('INQUIRY', 'REPORT', 'LOST', 'FOUND')),
          category       text not null,
          original       text not null check (original <> ''),
          status         text not null default 'RECEIVED' check (status in ('RECEIVED', 'IN_PROGRESS', 'RESOLVED')),
          plate_reported text,
          priority       text not null default 'NORMAL' check (priority in ('NORMAL', 'HIGH', 'URGENT')),
          created_at     timestamptz not null default now(),
          version        int not null default 1,
          case_no        bigint not null unique generated always as identity,
          check (num_nonnulls(member_id, driver_id) = 1)
        )""")
    op.execute(f"""
        create table case_events (
          entry_id          {text_id("evt")},
          case_id           text not null references cases,
          operator_id       text not null references operators,
          previous_entry_id text references case_events,
          type              text not null
                            check (type in ('ASSIGN', 'LINK', 'NOTE', 'NOTE_CORRECTION', 'REPLY', 'RESOLVE', 'REOPEN')),
          note              text,
          reason            text,
          result            text,
          evidence          text,
          occurred_at       timestamptz not null default now()
        )""")
    op.execute(f"""
        create table replies (
          reply_id    {text_id("rep")},
          case_id     text not null references cases,
          operator_id text not null references operators,
          body        text not null check (body <> ''),
          status      text not null check (status in ('QUEUED', 'SENT', 'FAILED')),
          sent_at     timestamptz
        )""")

    op.execute(f"""
        create table orders (
          order_id      {text_id("ord")},
          trip_party_id text not null unique references trip_parties,
          policy_id     text not null references fare_policies,
          base_fare     int not null check (base_fare >= 0),
          agreed_cap    int check (agreed_cap >= 0),
          final_fare    int not null check (final_fare >= 0),
          status        text not null default 'ESTIMATED' check (status in ('ESTIMATED', 'FINALIZED', 'BILLED', 'VOIDED')),
          created_at    timestamptz not null default now(),
          billed_at     timestamptz
        )""")
    op.execute(f"""
        create table order_shares (
          share_id          {text_id("shr")},
          order_id          text not null references orders,
          ride_id           text not null unique references trip_passengers,
          hold_case_id      text references cases,
          amount            int not null check (amount >= 0),
          effective_amount  int not null check (effective_amount >= 0),
          basis             jsonb not null,
          status            text not null default 'UNPAID' check (status in ('UNPAID', 'PAID', 'VOIDED')),
          paid_at           timestamptz,
          billing_hold      boolean not null default false,
          booking_fee       int not null default 0 check (booking_fee >= 0),
          cancel_fee        int not null default 0 check (cancel_fee >= 0),
          settlement_status text not null default 'ESTIMATED'
                            check (settlement_status in ('ESTIMATED', 'FINALIZED', 'BILLED')),
          unique (order_id, share_id),
          unique (ride_id, share_id)
        )""")
    op.execute("""
        create table segment_shares (
          segment_id    text not null references trip_segments,
          ride_id       text not null references trip_passengers,
          share_id      text,
          base_amount   int not null check (base_amount >= 0),
          remainder_won int not null default 0 check (remainder_won >= 0),
          primary key (segment_id, ride_id),
          foreign key (ride_id, share_id) references order_shares (ride_id, share_id)
        )""")

    # 결제의 주문과 분담금은 같은 order_shares 줄이어야 한다
    op.execute(f"""
        create table payments (
          payment_id          {text_id("pay")},
          order_id            text not null,
          share_id            text not null,
          method_id           text references payment_methods,
          previous_payment_id text references payments,
          attempt_no          int not null,
          amount              int not null check (amount >= 0),
          method              text not null,
          method_label        text,
          pg_ref              text,
          status              text not null default 'PENDING' check (status in ('PENDING', 'CHECKING', 'APPROVED', 'FAILED')),
          requested_at        timestamptz not null default now(),
          approved_at         timestamptz,
          fail_reason         text,
          payment_type        text not null check (payment_type in ('INITIAL', 'RETRY', 'REPLACEMENT')),
          idempotency_key     text not null unique,
          unique (share_id, attempt_no),
          check (payment_type <> 'REPLACEMENT' or previous_payment_id is not null),
          foreign key (order_id, share_id) references order_shares (order_id, share_id)
        )""")
    # 이중 결제 방지: 앞 시도가 FAILED로 확인돼야 다시 시도한다. 카드 교체는 기존 승인(previous_payment_id)마다 하나다
    op.execute("create unique index payments_one_charge on payments (share_id) where payment_type <> 'REPLACEMENT' and status <> 'FAILED'")
    op.execute("create unique index payments_one_replacement on payments (previous_payment_id) where payment_type = 'REPLACEMENT' and status <> 'FAILED'")
    op.execute(f"""
        create table payment_tasks (
          task_id           {text_id("ptk")},
          payment_id        text not null references payments,
          operator_id       text references operators,
          case_id           text references cases,
          kind              text not null check (kind in ('REFUND', 'RECHECK', 'DUPLICATE_CORRECTION', 'CARD_CHANGE')),
          amount            int check (amount >= 0),
          status            text not null default 'QUEUED'
                            check (status in ('QUEUED', 'PROCESSING', 'CHECKING', 'SUCCEEDED', 'FAILED')),
          requested_by_type text not null check (requested_by_type in ('SYSTEM', 'CUSTOMER', 'OPERATOR')),
          reason            text not null,
          queued_at         timestamptz not null default now(),
          completed_at      timestamptz,
          fail_reason       text,
          evidence          jsonb,
          request_key       text not null unique,
          check ((requested_by_type = 'OPERATOR') = (operator_id is not null)),
          check (kind = 'RECHECK' or amount is not null),
          unique (payment_id, task_id)
        )""")
    # shortcut: 환불 합계가 승인액을 넘는지는 DB가 막지 못한다. 환불 코드가 payments 줄을 잠그고(for update) 합계를 확인한다
    op.execute(f"""
        create table refunds (
          refund_id    {text_id("rfd")},
          payment_id   text not null references payments,
          task_id      text not null unique,
          operator_id  text references operators,
          amount       int not null check (amount > 0),
          reason       text not null,
          status       text not null default 'REQUESTED'
                       check (status in ('REQUESTED', 'REVIEWING', 'PROCESSING', 'REFUNDED', 'REJECTED', 'FAILED')),
          requested_at timestamptz not null default now(),
          processed_at timestamptz,
          refund_key   text not null unique,
          foreign key (payment_id, task_id) references payment_tasks (payment_id, task_id)
        )""")
    op.execute(f"""
        create table transactions (
          transaction_id {text_id("txn")},
          payment_id     text not null references payments,
          task_id        text,
          kind           text not null check (kind in ('APPROVAL', 'CANCEL', 'REFUND')),
          amount         int not null check (amount >= 0),
          status         text not null check (status in ('PROCESSING', 'CHECKING', 'SUCCEEDED', 'FAILED')),
          occurred_at    timestamptz not null default now(),
          provider_ref   text unique,
          fail_reason    text,
          foreign key (payment_id, task_id) references payment_tasks (payment_id, task_id)
        )""")
    # 쓸 수 있는지는 benefit_entries로 계산한다. 같은 종류는 회원마다 한 번만 준다
    op.execute(f"""
        create table coupons (
          coupon_id   {text_id("cpn")},
          member_id   text not null references members,
          coupon_code text not null,
          name        text not null,
          amount      int not null check (amount > 0),
          condition   text not null,
          expires_at  timestamptz not null,
          unique (member_id, coupon_code)
        )""")
    op.execute(f"""
        create table benefit_entries (
          entry_id       {text_id("bnf")},
          member_id      text not null references members,
          participant_id text references party_members,
          share_id       text references order_shares,
          prior_entry_id text references benefit_entries,
          coupon_id      text references coupons,
          kind           text not null check (kind in ('COUPON', 'POINT')),
          action         text not null check (action in ('ISSUE', 'RESERVE', 'RELEASE', 'USE', 'RESTORE', 'EXPIRE')),
          amount         int not null,
          occurred_at    timestamptz not null default now(),
          request_key    text not null unique,
          check ((kind = 'COUPON') = (coupon_id is not null))
        )""")

    op.execute(f"""
        create table case_links (
          link_id       {text_id("lnk")},
          case_id       text not null references cases,
          call_id       text references calls,
          trip_party_id text references trip_parties,
          order_id      text references orders,
          trip_id       text references trips,
          driver_id     text references drivers,
          ride_id       text references trip_passengers,
          share_id      text references order_shares,
          linked_at     timestamptz not null default now(),
          relation      text not null,
          check (num_nonnulls(call_id, trip_party_id, order_id, trip_id, driver_id, ride_id, share_id) > 0)
        )""")
    op.execute(f"""
        create table lost_items (
          item_id      {text_id("itm")},
          case_id      text not null unique references cases,
          trip_id      text references trips,
          kind         text not null check (kind in ('LOST', 'FOUND')),
          item_name    text not null check (item_name <> ''),
          features     text,
          location     text,
          occurred_at  timestamptz,
          vehicle_hint text,
          status       text not null default 'UNMATCHED' check (status in ('UNMATCHED', 'MATCHED', 'HANDED_OVER'))
        )""")
    op.execute(f"""
        create table pairs (
          pair_id             {text_id("par")},
          lost_id             text not null references lost_items,
          found_id            text not null references lost_items check (found_id <> lost_id),
          operator_id         text not null references operators,
          status              text not null default 'MATCHED' check (status in ('MATCHED', 'HANDED_OVER', 'UNMATCHED')),
          matched_at          timestamptz not null default now(),
          reason              text,
          ended_at            timestamptz,
          handover_method     text,
          is_identity_checked boolean not null default false,
          check (status <> 'HANDED_OVER' or (is_identity_checked and num_nonnulls(handover_method, ended_at) = 2))
        )""")
    op.execute("create unique index pairs_current_lost on pairs (lost_id) where status <> 'UNMATCHED'")
    op.execute("create unique index pairs_current_found on pairs (found_id) where status <> 'UNMATCHED'")
    op.execute(f"""
        create table signals (
          signal_id {text_id("sig")},
          case_id   text references cases,
          member_id text references members,
          driver_id text references drivers,
          evidence  jsonb not null,
          status    text not null default 'NEW' check (status in ('NEW', 'DISMISSED', 'ACTIONED')),
          raised_at timestamptz not null default now()
        )""")
    # AUTO는 당일 자진 취소 제한, MANUAL은 운영자가 징후를 보고 내린 조치다
    op.execute(f"""
        create table sanctions (
          sanction_id {text_id("san")},
          signal_id   text unique references signals,
          operator_id text references operators,
          member_id   text references members,
          driver_id   text references drivers,
          source_type text not null check (source_type in ('AUTO', 'MANUAL')),
          action      text not null check (action in ('WARNING', 'SUSPENSION', 'CALL_LIMIT')),
          status      text not null check (status in ('ISSUED', 'ACTIVE', 'EXPIRED', 'REVOKED')),
          reason      text not null,
          user_reason text,
          starts_at   timestamptz not null default now(),
          ends_at     timestamptz,
          revoked_at  timestamptz,
          check (num_nonnulls(member_id, driver_id) = 1),
          check (case source_type
                   when 'AUTO' then signal_id is null and operator_id is null
                   else signal_id is not null and operator_id is not null end)
        )""")
    op.execute(f"""
        create table appeals (
          appeal_id     {text_id("apl")},
          sanction_id   text not null references sanctions,
          reviewer_id   text references operators,
          grounds       text not null,
          status        text not null default 'RECEIVED' check (status in ('RECEIVED', 'UPHELD', 'OVERTURNED')),
          result_reason text,
          received_at   timestamptz not null default now(),
          decided_at    timestamptz
        )""")
    op.execute(f"""
        create table safety_events (
          safety_event_id {text_id("sfe")},
          member_id       text not null references members,
          call_id         text not null references calls,
          trip_id         text references trips,
          case_id         text references cases,
          location        geography(point, 4326),
          plate_shown     text,
          opened_at       timestamptz not null default now()
        )""")
    # 없는 계정으로 로그인에 실패한 기록은 operator_id가 비어 있다
    op.execute(f"""
        create table audit_logs (
          audit_id     {text_id("aud")},
          operator_id  text references operators,
          action       text not null,
          action_group text check (action_group in ('LOGIN', 'CHANGE', 'DENIED')),
          target_type  text not null,
          target_key   text not null,
          reason       text,
          result       text not null,
          before       jsonb,
          after        jsonb,
          created_at   timestamptz not null default now()
        )""")

    # outbox를 ERD 모양으로 바꾼다. 알림 이력(notices)이 가리키므로 보낸 줄도 지우지 않는다
    for old, new in [("id", "outbox_id"), ("type", "event_type"), ("scope", "entity_kind"), ("scope_id", "entity_key"),
                     ("data", "payload"), ("occurred_at", "created_at")]:
        op.execute(f"alter table outbox rename column {old} to {new}")
    op.execute("""
        alter table outbox
          add published_at  timestamptz,
          add attempt_count int not null default 0,
          add dedupe_key    text not null unique default gen_random_uuid()::text""")
    op.execute("create index outbox_pending on outbox (outbox_id) where published_at is null")
    op.execute(f"""
        create table notices (
          notice_id            {text_id("ntf")},
          outbox_id            bigint not null references outbox,
          member_id            text references members,
          driver_id            text references drivers,
          category             text not null
                               check (category in ('INVITATION', 'DISPATCH', 'TRIP', 'PAYMENT', 'CASE', 'BENEFIT')),
          title                text not null,
          target_type          text,
          target_id            text,
          channel              text not null,
          result               text not null,
          sent_at              timestamptz,
          read_at              timestamptz,
          recipient_dedupe_key text not null unique,
          check (num_nonnulls(member_id, driver_id) = 1)
        )""")

    for target in ["cases (member_id, created_at desc)", "cases (driver_id, created_at desc)",
                   "cases (status, created_at desc)", "case_events (case_id, occurred_at)",
                   "replies (case_id)", "case_links (case_id)", "payment_tasks (payment_id)", "refunds (payment_id)",
                   "transactions (payment_id)", "benefit_entries (member_id, occurred_at)", "signals (status, raised_at desc)",
                   "sanctions (member_id)", "sanctions (driver_id)", "appeals (sanction_id)", "audit_logs (created_at desc)",
                   "notices (member_id)", "notices (driver_id)"]:
        op.execute(f"create index on {target}")


def downgrade():
    op.execute("""
        drop table notices, audit_logs, safety_events, appeals, sanctions, signals, pairs, lost_items, case_links,
                   benefit_entries, coupons, transactions, refunds, payment_tasks, payments, segment_shares, order_shares, orders,
                   replies, case_events, cases""")
    op.execute("delete from outbox where published_at is not null")  # 옛 워커는 남은 줄을 모두 보낸다
    op.execute("drop index outbox_pending")
    op.execute("alter table outbox drop published_at, drop attempt_count, drop dedupe_key")
    for old, new in [("outbox_id", "id"), ("event_type", "type"), ("entity_kind", "scope"), ("entity_key", "scope_id"),
                     ("payload", "data"), ("created_at", "occurred_at")]:
        op.execute(f"alter table outbox rename column {old} to {new}")
