import psycopg
import pytest
from test_migrations import pytestmark, world  # noqa: F401

DONE = "2027-01-05T05:01:00Z"


def allocation(w, **changed):
    zone, venue = w.sql("select zone_id, event_venue_id from zones order by zone_id")[0]
    return w.add("zone_allocations", **{
        "event_venue_id": venue, "zone_id": zone, "forecast_computed_at": "2027-01-05T05:00:00Z", "bucket_at": "2027-01-05T05:10:00Z",
        "computed_at": DONE, "arrive_by": "2027-01-05T05:10:00Z", "expected_taxi_people": 27, "people_per_taxi": 1.5, "capacity": 10,
        "existing_taxi_count": 2, "assigned_taxi_count": 10, "total_taxi_count": 30, "unassigned_taxi_count": 12, **changed})


def recommendation(w, allocation_id, **changed):
    return w.add("zone_recommendations", **{
        "allocation_id": allocation_id, "shift_id": "S-V1", "status": "OFFERED", "reasons": ["팬미팅이 곧 끝나요"],
        "distance_meters": 2900, "drive_seconds": 600, "created_at": DONE, "expires_at": "2027-01-05T05:06:00Z", **changed})


def refuses(error, make, *args, **changed):
    with pytest.raises(error):
        make(*args, **changed)


def test_one_allocation_per_forecast_bucket_and_zone(world):  # noqa: F811
    assert allocation(world).startswith("zal_")
    refuses(psycopg.errors.UniqueViolation, allocation, world)
    allocation(world, bucket_at="2027-01-05T05:20:00Z", existing_taxi_count=12, assigned_taxi_count=12)
    for wrong in ({"assigned_taxi_count": 1}, {"expected_taxi_people": -1}, {"people_per_taxi": 0}, {"unassigned_taxi_count": 31}, {"assigned_taxi_count": 11},
                  {"existing_taxi_count": 12, "assigned_taxi_count": 13}):
        refuses(psycopg.errors.CheckViolation, allocation, world, bucket_at="2027-01-05T05:30:00Z", **wrong)


def test_shift_has_one_open_recommendation(world):  # noqa: F811
    made = allocation(world)
    first = recommendation(world, made)
    assert first.startswith("zrc_")
    refuses(psycopg.errors.UniqueViolation, recommendation, world, made)
    world.sql("update zone_recommendations set status = 'ACCEPTED', responded_at = %s", DONE)
    refuses(psycopg.errors.UniqueViolation, recommendation, world, made)
    world.sql("update zone_recommendations set status = 'CLOSED', closed_at = %s", DONE)
    assert recommendation(world, made) != first


@pytest.mark.parametrize("wrong", [
    {"status": "WAITING"}, {"status": "ACCEPTED"}, {"status": "DECLINED", "closed_at": DONE}, {"status": "EXPIRED"},
    {"closed_at": DONE}, {"responded_at": DONE}, {"expires_at": DONE}, {"distance_meters": -1}])
def test_recommendation_status_matches_its_times(world, wrong):  # noqa: F811
    refuses(psycopg.errors.CheckViolation, recommendation, world, allocation(world), **wrong)
