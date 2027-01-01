from alembic import op

revision = "0021"
down_revision = "0020"


def upgrade():
    op.execute("""
        alter table registrations add column ownership text not null default 'PERSONAL'
          check (ownership in ('PERSONAL', 'CORPORATE'))""")
    # 법인택시는 여러 기사가 한 차를 교대로 몬다. 개인택시만 차 한 대에 유효한 등록이 하나다
    op.execute("drop index registrations_current_plate")
    op.execute("drop index registrations_current_vehicle")
    op.execute("create unique index registrations_current_plate on registrations (plate) where valid_to is null and ownership = 'PERSONAL'")
    op.execute("create unique index registrations_current_vehicle on registrations (vehicle_id) where valid_to is null and ownership = 'PERSONAL'")
    op.execute("create index registrations_shared_vehicle on registrations (vehicle_id) where valid_to is null and ownership = 'CORPORATE'")


def downgrade():
    # 한 차를 함께 쓰는 등록이 남아 있으면 예전의 유일 규칙을 만들 수 없어 여기서 멈춘다
    op.execute("drop index registrations_shared_vehicle")
    op.execute("drop index registrations_current_plate")
    op.execute("drop index registrations_current_vehicle")
    op.execute("create unique index registrations_current_plate on registrations (plate) where valid_to is null")
    op.execute("create unique index registrations_current_vehicle on registrations (vehicle_id) where valid_to is null")
    op.execute("alter table registrations drop column ownership")
