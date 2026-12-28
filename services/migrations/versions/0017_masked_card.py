"""진짜 결제사는 카드 끝자리도 일부를 가려서 준다(예: 123*).

가린 자리를 *로 저장할 수 있게 한다.
"""

from alembic import op

revision = "0017"
down_revision = "0016"


def _digits(pattern):
    op.execute(
        "alter table payment_methods drop constraint payment_methods_last_four_check"
    )
    op.execute(
        "alter table payment_methods add constraint payment_methods_last_four_check"
        f" check (last_four ~ '{pattern}')"
    )


def upgrade():
    _digits("^[0-9*]{4}$")


def downgrade():
    op.execute(
        "update payment_methods set last_four = translate(last_four, '*', '0') where"
        " last_four like '%*%'"
    )
    _digits("^[0-9]{4}$")
