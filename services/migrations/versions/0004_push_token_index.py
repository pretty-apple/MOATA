"""푸시 주소로 사용자를 찾는 인덱스. 주소를 등록할 때마다 같은 주소를 가진 다른 사용자를 찾는다."""
from alembic import op

revision = "0004"
down_revision = "0003"


def upgrade():
    op.execute("create index users_push_token on users (push_token) where push_token is not null")


def downgrade():
    op.execute("drop index users_push_token")
