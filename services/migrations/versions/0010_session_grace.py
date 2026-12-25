from alembic import op

revision = "0010"
down_revision = "0009"


def upgrade():
    op.execute("alter table sessions add previous_token_hash text, add rotated_at timestamptz")
    op.execute("create index location_shares_ride on location_shares (ride_id, shared_at desc)")
    op.execute("create index case_links_case on case_links (case_id)")
    op.execute("create index signals_case on signals (case_id)")
    op.execute("create index documents_unused on documents (driver_id) where application_id is null")


def downgrade():
    op.execute("drop index location_shares_ride, case_links_case, signals_case, documents_unused")
    op.execute("alter table sessions drop previous_token_hash, drop rotated_at")
