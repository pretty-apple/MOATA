"""운영자 계정을 만든다: python tools/create_operator.py OP-14 이하늘 ADMIN (비밀번호는 실행한 뒤 입력한다)."""
import sys
from getpass import getpass
from pathlib import Path

import psycopg

sys.path.insert(0, str(Path(__file__).parents[1]))
from accounts.schemas import OperatorLogin  # noqa: E402
from core.config import database_url  # noqa: E402
from core.passwords import hash_now  # noqa: E402
from core.permissions import PERMISSIONS  # noqa: E402

if __name__ == "__main__":
    if len(sys.argv) != 4 or sys.argv[3] not in PERMISSIONS:
        sys.exit(f"사용법: python tools/create_operator.py <사내 계정> <이름> <{'|'.join(PERMISSIONS)}>")
    password = getpass("비밀번호(12~64자): ")
    if not 12 <= len(password) <= 64 or password != getpass("한 번 더: "):
        sys.exit("비밀번호가 12~64자가 아니거나 서로 달라요")
    account = OperatorLogin(operator_account=sys.argv[1], password=password).operator_account  # 로그인할 때와 같은 규칙
    with psycopg.connect(database_url()) as conn:
        conn.execute("insert into operators (auth_subject, password_hash, display_name, role) values (%s, %s, %s, %s)",
                     (account, hash_now(password), sys.argv[2], sys.argv[3]))
    print(f"{account} 계정을 만들었어요")
