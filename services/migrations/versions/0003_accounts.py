"""계정 표: 승객·기사·운영자와 로그인 세션, 약관 동의, 인증 이력 (피그마 ERD 14번, 노션 ID 33·62~66·114)."""
from alembic import op

from migrations.ids import text_id

revision = "0003"
down_revision = "0002"


# 승객이나 기사 중 정확히 한 명의 줄이다
OWNER = """
          member_id text references members,
          driver_id text references drivers,
          check (num_nonnulls(member_id, driver_id) = 1)"""


def upgrade():
    op.execute(f"""
        create table members (
          member_id             {text_id("mem")},
          phone                 text not null check (phone ~ '^010[0-9]{{8}}$'),
          name                  text not null check (name <> ''),
          gender                text not null check (gender in ('FEMALE', 'MALE')),
          birth_date            date not null,
          status                text not null default 'ACTIVE' check (status in ('ACTIVE', 'SUSPENDED', 'WITHDRAWN')),
          phone_verified        boolean not null default false,
          identity_verified     boolean not null default false,
          notification_settings jsonb not null default '{{}}',
          joined_at             timestamptz not null default now(),
          updated_at            timestamptz not null default now(),
          withdrawn_at          timestamptz,
          withdrawal_reason     text,
          member_no             bigint not null unique generated always as identity,
          check ((status = 'WITHDRAWN') = (withdrawn_at is not null))
        )""")
    # 탈퇴한 줄은 운행·결제 이력 때문에 남으므로, 같은 번호의 재가입을 막지 않게 뺀다
    op.execute("create unique index members_phone_key on members (phone) where status <> 'WITHDRAWN'")
    op.execute("""
        create table local_accounts (
          member_id     text primary key references members,
          login_id      text not null unique,
          password_hash text not null
        )""")
    # 탈퇴할 때 이 줄을 지워야 같은 카카오 계정으로 다시 가입할 수 있다
    op.execute(f"""
        create table social_accounts (
          social_account_id {text_id("soc")},
          member_id         text not null references members,
          provider          text not null,
          provider_user_id  text not null,
          linked_at         timestamptz not null default now(),
          unique (provider, provider_user_id)
        )""")
    op.execute(f"""
        create table verifications (
          verification_id   {text_id("ver")},
          member_id         text not null references members,
          verification_type text not null check (verification_type in ('SMS', 'IDENTITY')),
          provider          text not null,
          result            text not null,
          verified_at       timestamptz
        )""")

    # 로그인은 phone으로 한다. auth_subject는 ERD에 있어 두지만 아직 쓰는 곳이 없어 비워 둘 수 있다.
    # 근무 상태(ONLINE 등)는 여기가 아니라 근무(Shift) 표에 둔다
    op.execute(f"""
        create table drivers (
          driver_id                        {text_id("drv")},
          auth_subject                     text unique,
          phone                            text not null check (phone ~ '^010[0-9]{{8}}$'),
          password_hash                    text not null,
          name                             text not null check (name <> ''),
          license_ref                      text,
          approval_status                  text not null default 'PENDING'
                                           check (approval_status in ('PENDING', 'APPROVED', 'NEEDS_INFO', 'REJECTED')),
          status                           text not null default 'PENDING' check (status in ('PENDING', 'ACTIVE', 'SUSPENDED', 'WITHDRAWN')),
          approved_at                      timestamptz,
          withdrawn_at                     timestamptz,
          affiliation                      text,
          is_dispatch_notification_enabled boolean not null default true,
          is_pool_dispatch_enabled         boolean not null default true,
          dispatch_preferences_updated_at  timestamptz not null default now(),
          driver_no                        bigint not null unique generated always as identity,
          check ((status = 'WITHDRAWN') = (withdrawn_at is not null))
        )""")
    op.execute("create unique index drivers_phone_key on drivers (phone) where status <> 'WITHDRAWN'")

    # 갱신 토큰은 원문 대신 해시만 둔다. 갱신할 때 바꿔 쓰면 이전 토큰은 못 쓴다
    op.execute(f"""
        create table sessions (
          session_id         {text_id("ses")},{OWNER},
          device             text,
          refresh_token_hash text not null unique,
          issued_at          timestamptz not null default now(),
          expires_at         timestamptz not null,
          revoked_at         timestamptz
        )""")
    op.execute("create index on sessions (member_id, issued_at desc)")
    op.execute("create index on sessions (driver_id, issued_at desc)")
    # 로그인한 기기마다 하나다. 보낼 때 sessions를 함께 보아 로그아웃·만료된 기기를 뺀다
    op.execute(f"""
        create table push_tokens (
          push_token_id {text_id("pst")},
          session_id    text not null unique references sessions,
          device_id     text not null,
          platform      text not null check (platform in ('IOS', 'ANDROID')),
          push_token    text not null unique,
          app_version   text,
          registered_at timestamptz not null default now()
        )""")
    op.execute(f"""
        create table consent_events (
          consent_event_id {text_id("con")},{OWNER},
          terms_code       text not null,
          terms_version    text not null,
          action           text not null check (action in ('AGREED', 'REVOKED')),
          occurred_at      timestamptz not null default now()
        )""")

    # auth_subject가 사내 계정이다 (API의 operator_account)
    op.execute(f"""
        create table operators (
          operator_id   {text_id("op")},
          auth_subject  text not null unique,
          password_hash text not null,
          display_name  text not null,
          role          text not null,
          status        text not null default 'ACTIVE' check (status in ('ACTIVE', 'DISABLED')),
          last_login_at timestamptz
        )""")
    op.execute(f"""
        create table admin_sessions (
          admin_session_id {text_id("ads")},
          operator_id      text not null references operators,
          role             text not null,
          issued_at        timestamptz not null default now(),
          expires_at       timestamptz not null,
          revoked_at       timestamptz,
          status           text not null default 'AUTHENTICATED' check (status in ('AUTHENTICATED', 'UNAUTHENTICATED'))
        )""")


def downgrade():
    op.execute("""
        drop table admin_sessions, operators, consent_events, push_tokens, sessions, drivers,
                   verifications, social_accounts, local_accounts, members""")
