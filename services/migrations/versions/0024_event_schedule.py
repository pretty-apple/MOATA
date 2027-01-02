from alembic import op

revision = "0024"
down_revision = "0023"


def upgrade() -> None:
    op.execute("""
        alter table event_sessions
          alter expected_end_at drop not null,
          alter attendance drop not null,
          add capacity int check (capacity > 0),
          add kopis_hall_id text,
          add hall text,
          add source text check (source in ('KOPIS', 'FILE')),
          add source_key text,
          add status text not null default 'SCHEDULED'
            check (status in ('SCHEDULED', 'CANCELED')),
          add updated_at timestamptz not null default now(),
          add constraint event_sessions_source
            check ((source is null) = (source_key is null)),
          add constraint event_sessions_origin
            check (replay_id is null or source is null),
          add constraint event_sessions_replay
            check (replay_id is null or num_nulls(expected_end_at, attendance) = 0),
          add constraint event_sessions_source_key unique (source, source_key)
    """)
    op.execute("""
        create table event_venue_sources (
          source text not null check (source in ('KOPIS', 'FILE')),
          external_id text not null,
          event_venue_id text not null references event_venues,
          primary key (source, external_id)
        )
    """)
    op.execute("""
        create table event_schedule_receipts (
          event_venue_id text not null references event_venues,
          source text not null check (source in ('KOPIS', 'FILE')),
          covers_from date not null,
          covers_until date not null,
          received_at timestamptz not null default now(),
          primary key (event_venue_id, source),
          check (covers_from <= covers_until)
        )
    """)


def downgrade() -> None:
    op.execute("lock table event_sessions in access exclusive mode")
    op.execute("""
        do $$
        begin
          if exists (select 1 from event_sessions where source is not null) then
            raise exception '실제 회차가 있어 event_sessions를 되돌릴 수 없습니다';
          end if;
        end $$
    """)
    op.execute("drop table event_schedule_receipts, event_venue_sources")
    op.execute("""
        alter table event_sessions
          alter expected_end_at set not null,
          alter attendance set not null,
          drop constraint event_sessions_replay,
          drop capacity, drop kopis_hall_id, drop hall,
          drop source, drop source_key, drop status, drop updated_at
    """)
