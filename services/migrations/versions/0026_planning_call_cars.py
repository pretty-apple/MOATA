from alembic import op

revision = "0026"
down_revision = "0025"


def upgrade():
    op.execute("""
        create table planning_call_cars (
          call_id text primary key references calls,
          recommendation_id text not null references zone_recommendations
        )""")
    op.execute("create index on planning_call_cars (recommendation_id)")


def downgrade():
    op.execute("drop table planning_call_cars")
