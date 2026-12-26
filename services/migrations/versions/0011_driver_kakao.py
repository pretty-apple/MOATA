from alembic import op

revision = "0011"
down_revision = "0010"


def upgrade():
    op.execute("alter table drivers add kakao_id text unique, alter password_hash drop not null,"
               " add constraint drivers_login check (status = 'WITHDRAWN' or password_hash is not null or kakao_id is not null)")


def downgrade():
    op.execute("update drivers set password_hash = '00$00' where password_hash is null")
    op.execute("alter table drivers drop constraint drivers_login, drop kakao_id, alter password_hash set not null")
