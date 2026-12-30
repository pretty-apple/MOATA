from alembic import op

revision = "0019"
down_revision = "0018"


def upgrade():
    op.execute("""
        alter table vehicles add column boarding_code text not null unique
          default replace(gen_random_uuid()::text, '-', '')""")


def downgrade():
    op.execute("alter table vehicles drop column boarding_code")
