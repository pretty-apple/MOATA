from alembic import op

from migrations.ids import text_id

revision = "0020"
down_revision = "0019"


def upgrade():
    op.execute(f"""
        create table zone_allocations (
          allocation_id         {text_id("zal")},
          event_venue_id        text not null references event_venues,
          replay_id             text references event_replays,
          zone_id               text not null references zones,
          forecast_computed_at  timestamptz not null,
          bucket_at             timestamptz not null,
          computed_at           timestamptz not null,
          arrive_by             timestamptz not null,
          expected_taxi_people  int not null check (expected_taxi_people >= 0),
          people_per_taxi       numeric not null check (people_per_taxi > 0),
          capacity              int not null check (capacity >= 0),
          existing_taxi_count   int not null check (existing_taxi_count >= 0),
          assigned_taxi_count   int not null check (assigned_taxi_count >= existing_taxi_count),
          total_taxi_count      int not null check (total_taxi_count >= assigned_taxi_count),
          unassigned_taxi_count int not null check (unassigned_taxi_count between 0 and total_taxi_count - assigned_taxi_count),
          check (assigned_taxi_count <= greatest(capacity, existing_taxi_count)),
          unique nulls not distinct (replay_id, zone_id, forecast_computed_at, bucket_at)
        )""")
    op.execute(f"""
        create table zone_recommendations (
          recommendation_id {text_id("zrc")},
          allocation_id     text not null references zone_allocations,
          shift_id          text not null references shifts,
          status            text not null default 'OFFERED' check (status in ('OFFERED', 'ACCEPTED', 'DECLINED', 'EXPIRED', 'CLOSED')),
          reasons           text[] not null,
          distance_meters   int not null check (distance_meters >= 0),
          drive_seconds     int not null check (drive_seconds >= 0),
          created_at        timestamptz not null default now(),
          expires_at        timestamptz not null check (expires_at > created_at),
          responded_at      timestamptz,
          closed_at         timestamptz,
          check ((closed_at is null) = (status in ('OFFERED', 'ACCEPTED'))),
          check (responded_at is not null or status not in ('ACCEPTED', 'DECLINED')),
          check (responded_at is null or status <> 'OFFERED')
        )""")
    op.execute("create unique index zone_recommendations_open on zone_recommendations (shift_id) where closed_at is null")
    for target in ["zone_allocations (event_venue_id, computed_at desc)", "zone_recommendations (allocation_id)"]:
        op.execute(f"create index on {target}")


def downgrade():
    op.execute("drop table zone_recommendations, zone_allocations")
