"""운영자가 보는 대기 인원 추이와 모델별 오차(O01)."""

from core.db import db
from core.http import utc_z

TREND_MINUTES = 30

# 한 구역이라도 값이 없는 분은 뺀다. 더하면 사람이 줄어든 것처럼 보인다
ACTUAL = """select z.event_venue_id, m.bucket_at, sum(m.waiting)::int
    from zones z join zone_metrics m using (zone_id)
    where m.bucket_at > now() - make_interval(mins => %(minutes)s)
      and (%(venue)s::text is null or z.event_venue_id = %(venue)s)
    group by 1, 2 having count(*) = (select count(*) from zones where event_venue_id =
        z.event_venue_id)
    order by 1, 2"""
# 구역마다 최신 예측 한 줄. 구역별 반올림은 승차장 현황(field.py)과 같다
EXPECTED = """select event_venue_id, horizon_min, max(as_of), sum(round(waiting_est))::int
    from (select distinct on (zone_id, horizon_min) * from forecasts join zones using
        (zone_id) where as_of > now() - interval '5 minutes' and horizon_min in (5, 10)
        and (%(venue)s::text is null or event_venue_id = %(venue)s)
        order by zone_id, horizon_min, as_of desc) f
    group by 1, 2 having count(*) = (select count(*) from zones where event_venue_id =
        f.event_venue_id)
    order by 1, 2"""
# 예측한 시각이 되었을 때의 실제 인원과 비교한다. "그대로"는 그때 인원이 변하지 않는다고
# 찍었을 때의 오차다. 모델이 이보다 나쁘면 쓸 이유가 없다
ACCURACY = """select f.model_ver, f.horizon_min, count(*)::int,
      round(avg(abs(f.waiting_est - later.waiting)), 1)::float,
      round(avg(f.waiting_est - later.waiting), 1)::float,
      round(avg(abs(at_first.waiting - later.waiting)), 1)::float, max(f.as_of)
    from forecasts f join zone_metrics later on later.zone_id = f.zone_id and
        later.bucket_at = f.as_of + make_interval(mins => f.horizon_min)
      join zone_metrics at_first on at_first.zone_id = f.zone_id and
          at_first.bucket_at = f.as_of
    where f.as_of > now() - make_interval(hours => %s)
      and not exists (select 1 from event_replays r join zones z using (event_venue_id)
        where z.zone_id = f.zone_id and r.created_at < later.bucket_at
          and coalesce(r.ended_at, 'infinity') > f.as_of)
    group by 1, 2 order by max(f.as_of) desc, 1, 2"""


async def list_trends(venue: str | None) -> dict:
    asked = {"venue": venue, "minutes": TREND_MINUTES}
    async with db.connection() as conn:
        actual = await (await conn.execute(ACTUAL, asked)).fetchall()
        expected = await (await conn.execute(EXPECTED, asked)).fetchall()
    venues = {
        row[0]: {"event_venue_id": row[0], "actual": [], "forecast": []}
        for row in [*actual, *expected]
    }
    for key, at, waiting in actual:
        venues[key]["actual"].append(
            {"measured_at": utc_z(at), "waiting_passenger_count": waiting}
        )
    for key, horizon, as_of, waiting in expected:
        venues[key]["forecast"].append(
            {
                "horizon_min": horizon,
                "as_of": utc_z(as_of),
                "waiting_passenger_count": waiting,
            }
        )
    return {"minutes": TREND_MINUTES, "items": list(venues.values())}


async def list_accuracy(hours: int) -> dict:
    names = (
        "model_ver",
        "horizon_min",
        "sample_count",
        "mean_abs_error",
        "mean_error",
        "unchanged_abs_error",
    )
    async with db.connection() as conn:
        rows = await (await conn.execute(ACCURACY, (hours,))).fetchall()
    return {
        "hours": hours,
        "items": [
            {**dict(zip(names, row)), "last_as_of": utc_z(row[-1])} for row in rows
        ],
    }
