from alembic import op

revision = "0008"
down_revision = "0007"

KINDS = "'DRIVER_LICENSE', 'TAXI_LICENSE', 'VEHICLE_REGISTRATION'"


def upgrade():
    op.execute(f"alter table documents drop constraint documents_kind_check, add constraint documents_kind_check check (kind in ({KINDS}, 'DRIVER_PHOTO'))")
    op.execute("create index documents_driver_photo on documents (driver_id) where kind = 'DRIVER_PHOTO'")


def downgrade():
    op.execute("drop index documents_driver_photo")
    op.execute(f"alter table documents drop constraint documents_kind_check, add constraint documents_kind_check check (kind in ({KINDS}))")
