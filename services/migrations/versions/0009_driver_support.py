from alembic import op

revision = "0009"
down_revision = "0008"


def text_id(prefix):
    return f"text primary key default '{prefix}_' || replace(gen_random_uuid()::text, '-', '')"


def upgrade():
    op.execute("alter table drivers add withdrawal_reason text")
    op.execute("create index cases_driver on cases (driver_id, created_at desc) where driver_id is not null")
    op.execute(f"""
        create table location_shares (
          location_share_id {text_id("loc")},
          ride_id           text not null references trip_passengers,
          location          geography(point, 4326) not null,
          note              text,
          shared_at         timestamptz not null default now()
        )""")
    op.execute(f"""
        create table safe_number_calls (
          safe_call_id {text_id("snc")},
          trip_id      text not null references trips,
          call_id      text not null references calls,
          safe_number  text not null,
          expires_at   timestamptz not null,
          created_at   timestamptz not null default now()
        )""")


def downgrade():
    op.execute("drop table safe_number_calls, location_shares")
    op.execute("drop index cases_driver")
    op.execute("alter table drivers drop withdrawal_reason")
