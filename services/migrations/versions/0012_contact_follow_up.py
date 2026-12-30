from alembic import op

revision = "0012"
down_revision = "0011"


def upgrade():
    op.execute("alter table contact_attempts add follow_up_question text")


def downgrade():
    op.execute("alter table contact_attempts drop follow_up_question")
