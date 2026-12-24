"""모든 서비스가 같이 쓰는 환경 변수와 DB 주소."""
import os
from urllib.parse import quote

REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379/0")
HOLD_SECONDS = int(os.getenv("HOLD_SECONDS", "60"))


def database_url():
    """로컬은 DATABASE_URL 하나로, AWS는 비밀번호를 Secrets Manager에서 따로 받아 조립한다."""
    if url := os.getenv("DATABASE_URL"):
        return url
    if not os.getenv("DB_HOST"):
        return "postgresql://nmm:nmm_local@localhost:5432/nmm"
    user = quote(os.environ["DB_USER"], safe="")
    password = quote(os.environ["DB_PASSWORD"], safe="")  # 특수문자가 주소를 깨지 않게
    port = os.getenv("DB_PORT", "5432")
    name = os.getenv("DB_NAME", "nmm")
    return f"postgresql://{user}:{password}@{os.environ['DB_HOST']}:{port}/{name}"
