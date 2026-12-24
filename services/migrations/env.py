"""DB 주소는 앱과 같은 규칙(core.config.database_url)으로 만든다. ORM 없이 SQL만 쓴다."""
from alembic import context
from sqlalchemy import create_engine

from core.config import database_url

url = database_url().replace("postgresql://", "postgresql+psycopg://", 1)
with create_engine(url).connect() as conn:
    context.configure(connection=conn)
    with context.begin_transaction():
        context.run_migrations()
