"""차량·심사·근무와 승차 구역 표 (피그마 ERD 06·08번).

ERD에서 ?가 없는 칸은 not null이다. 만들 때 아직 알 수 없는 끝 시각과 결과만 비워 둘 수 있게 했다.
상태 값은 상태 전이도에 적힌 것만 제한한다. 적혀 있지 않은 것은 담당자가 정한 뒤 제한을 더한다.
"""
from alembic import op

from migrations.ids import text_id

revision = "0004"
down_revision = "0003"


def upgrade():
    op.execute("create extension if not exists btree_gist")  # 0005의 정차 칸 시간 겹침 금지에 쓴다
    op.execute(f"""
        create table vehicles (
          vehicle_id       {text_id("veh")},
          driver_id        text not null references drivers,
          plate_number     text not null unique,
          taxi_type        text not null,
          capacity         int not null check (capacity > 0),
          status           text not null,
          registration_ref text not null
        )""")
    op.execute(f"""
        create table applications (
          application_id {text_id("app")},
          driver_id      text not null references drivers,
          vehicle_id     text references vehicles,
          operator_id    text references operators,
          status         text not null default 'SUBMITTED'
                         check (status in ('SUBMITTED', 'APPROVED', 'NEEDS_INFO', 'REJECTED')),
          request_data   jsonb not null,
          reason         text,
          submitted_at   timestamptz not null default now(),
          reviewed_at    timestamptz
        )""")
    op.execute(f"""
        create table documents (
          document_id    {text_id("doc")},
          application_id text not null references applications,
          kind           text not null,
          storage_ref    text not null,
          checked_at     timestamptz,
          owner_match    boolean,
          result         text
        )""")
    op.execute(f"""
        create table registrations (
          registration_id {text_id("reg")},
          vehicle_id      text not null references vehicles,
          application_id  text not null unique references applications,
          plate           text not null,
          taxi_type       text not null,
          capacity        int not null check (capacity > 0),
          valid_from      timestamptz not null,
          valid_to        timestamptz check (valid_to > valid_from),
          unique (vehicle_id, registration_id)
        )""")
    # 지금 유효한 등록은 번호판마다, 차량마다 하나다
    op.execute("create unique index registrations_current_plate on registrations (plate) where valid_to is null")
    op.execute("create unique index registrations_current_vehicle on registrations (vehicle_id) where valid_to is null")
    op.execute(f"""
        create table shifts (
          shift_id        {text_id("shift")},
          driver_id       text not null references drivers,
          vehicle_id      text not null references vehicles,
          registration_id text not null,
          duty_status     text not null default 'ONLINE' check (duty_status in ('OFFLINE', 'ONLINE', 'ASSIGNED', 'ON_TRIP')),
          online_at       timestamptz not null default now(),
          offline_at      timestamptz,
          last_seen_at    timestamptz not null default now(),
          check ((duty_status = 'OFFLINE') = (offline_at is not null)),
          foreign key (vehicle_id, registration_id) references registrations (vehicle_id, registration_id)
        )""")
    op.execute("create unique index shifts_active_driver on shifts (driver_id) where offline_at is null")
    op.execute("create unique index shifts_active_vehicle on shifts (vehicle_id) where offline_at is null")

    op.execute(f"""
        create table zones (
          zone_id     {text_id("zone")},
          name        text not null,
          location    geography(point, 4326) not null,
          access_note text not null default '',
          status      text not null,
          updated_at  timestamptz not null default now()
        )""")
    op.execute(f"""
        create table bays (
          bay_id  {text_id("bay")},
          zone_id text not null references zones,
          bay_no  text not null,
          status  text not null,
          unique (zone_id, bay_no)
        )""")
    op.execute(f"""
        create table zone_controls (
          control_id  {text_id("ctl")},
          zone_id     text not null references zones,
          operator_id text not null references operators,
          starts_at   timestamptz not null,
          ends_at     timestamptz check (ends_at > starts_at),
          reason      text not null,
          status      text not null
        )""")
    op.execute(f"""
        create table zone_metrics (
          metric_id     {text_id("met")},
          zone_id       text not null references zones,
          bucket_at     timestamptz not null,
          waiting       int not null,
          inbound       int not null,
          occupied_bays int not null,
          boarded       int not null,
          unique (zone_id, bucket_at)
        )""")
    op.execute(f"""
        create table forecasts (
          forecast_id       {text_id("fc")},
          zone_id           text not null references zones,
          as_of             timestamptz not null,
          horizon_min       int not null check (horizon_min > 0),
          model_ver         text not null,
          waiting_est       numeric not null,
          wait_min          numeric not null,
          capacity_left_est numeric not null
        )""")

    for target in ["vehicles (driver_id)", "applications (driver_id, submitted_at desc)", "documents (application_id)",
                   "shifts (driver_id, online_at desc)", "zone_controls (zone_id)", "forecasts (zone_id, as_of desc)"]:
        op.execute(f"create index on {target}")


def downgrade():
    op.execute("""
        drop table forecasts, zone_metrics, zone_controls, bays, zones,
                   shifts, registrations, documents, applications, vehicles""")
