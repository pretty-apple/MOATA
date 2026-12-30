from alembic import op

from migrations.ids import text_id

revision = "0018"
down_revision = "0017"


def upgrade():
    op.execute(f"""
        create table event_replays (
          replay_id        {text_id("rpl")},
          scenario_id      text not null,
          event_venue_id   text not null references event_venues,
          story_started_at timestamptz not null,
          started_at       timestamptz not null,
          extra_taxi_count int not null default 0 check (extra_taxi_count >= 0),
          created_at       timestamptz not null default now(),
          ended_at         timestamptz check (ended_at >= created_at)
        )""")
    op.execute("create unique index event_replays_running on event_replays (event_venue_id) where ended_at is null")
    op.execute(f"""
        create table event_sessions (
          event_session_id {text_id("evs")},
          event_venue_id   text not null references event_venues,
          replay_id        text references event_replays,
          name             text not null,
          kind             text not null check (kind in ('BASEBALL', 'CONCERT', 'FAN_MEETING', 'OTHER')),
          starts_at        timestamptz not null,
          expected_end_at  timestamptz not null check (expected_end_at > starts_at),
          attendance       int not null check (attendance >= 0),
          inning           int check (inning > 0),
          score_gap        int check (score_gap >= 0)
        )""")
    op.execute("""
        create table egress_forecasts (
          event_session_id text not null references event_sessions,
          computed_at      timestamptz not null,
          bucket_at        timestamptz not null,
          leaving_people   int not null,
          taxi_people      int not null check (taxi_people between 0 and leaving_people),
          primary key (event_session_id, computed_at, bucket_at)
        )""")
    op.execute("""
        create table egress_forecast_zones (
          event_session_id text not null,
          computed_at      timestamptz not null,
          bucket_at        timestamptz not null,
          zone_id          text not null references zones,
          taxi_people      int not null check (taxi_people >= 0),
          primary key (event_session_id, computed_at, bucket_at, zone_id),
          foreign key (event_session_id, computed_at, bucket_at) references egress_forecasts
        )""")
    for target in ["event_sessions (event_venue_id, expected_end_at)", "event_sessions (replay_id)"]:
        op.execute(f"create index on {target}")


def downgrade():
    op.execute("drop table egress_forecast_zones, egress_forecasts, event_sessions, event_replays")
