import psycopg
import pytest
from test_migrations import pytestmark, world  # noqa: F401


def test_each_vehicle_gets_its_own_code(world):  # noqa: F811
    world.down("0018")
    world.up("0019")
    world.sql("insert into vehicles (driver_id, plate_number, taxi_type, capacity, status, registration_ref)"
              " select driver_id, 'other', taxi_type, capacity, status, registration_ref from vehicles limit 1")
    codes = [code for (code,) in world.sql("select boarding_code from vehicles")]
    assert len(set(codes)) == len(codes) == 2 and all(len(code) == 32 for code in codes)
    with pytest.raises(psycopg.errors.UniqueViolation):
        world.sql("update vehicles set boarding_code = %s", codes[0])
