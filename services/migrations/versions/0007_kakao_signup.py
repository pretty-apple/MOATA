from alembic import op

revision = "0007"
down_revision = "0006"


def upgrade():
    op.execute("alter table members alter phone drop not null, add constraint members_phone_verified_check check (phone is not null or not phone_verified)")


def downgrade():
    op.execute("alter table members drop constraint members_phone_verified_check, alter phone set not null")
