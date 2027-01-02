from alembic import op

revision = "0025"
down_revision = "0024"


def upgrade():
    op.execute("""
        alter table registrations add column ownership text not null default 'PERSONAL'
          check (ownership in ('PERSONAL', 'CORPORATE'))""")
    op.execute("drop index registrations_current_plate")
    op.execute("create unique index registrations_current_plate on registrations (plate) where valid_to is null and ownership = 'PERSONAL'")
    op.execute("""
        alter table vehicles drop constraint vehicles_plate_number_key, drop constraint vehicles_boarding_code_key,
          add constraint vehicles_plate_driver unique (plate_number, driver_id)""")
    op.execute("alter table shifts add column active_plate text")
    op.execute("update shifts s set active_plate = v.plate_number from vehicles v where v.vehicle_id = s.vehicle_id and s.offline_at is null")
    op.execute("""
        create function set_shift_plate() returns trigger language plpgsql as $$
        begin
          new.active_plate := (select plate_number from vehicles where vehicle_id = new.vehicle_id);
          return new;
        end $$""")
    op.execute("create trigger shifts_plate before insert or update of vehicle_id on shifts for each row execute function set_shift_plate()")
    op.execute("drop index shifts_active_vehicle")
    op.execute("create unique index shifts_active_vehicle on shifts (active_plate) where offline_at is null")


def downgrade():
    op.execute("drop index shifts_active_vehicle")
    op.execute("create unique index shifts_active_vehicle on shifts (vehicle_id) where offline_at is null")
    op.execute("drop trigger shifts_plate on shifts")
    op.execute("drop function set_shift_plate")
    op.execute("alter table shifts drop column active_plate")
    op.execute("""
        alter table vehicles drop constraint vehicles_plate_driver,
          add constraint vehicles_plate_number_key unique (plate_number), add constraint vehicles_boarding_code_key unique (boarding_code)""")
    op.execute("drop index registrations_current_plate")
    op.execute("create unique index registrations_current_plate on registrations (plate) where valid_to is null")
    op.execute("alter table registrations drop column ownership")
