from test_nav_engine import BLOCK, at, block, build
from tools.nav_check import compare, random_pairs, report


def test_compare(build):
    graph = build(BLOCK, block())
    good, far, unknown = [(at(-100, 0), end) for end in (at(500, 0), at(500, 9000), at(400, 0))]
    osrm = {good: (300, 60), far: (9000, 900), unknown: None}
    results = compare(graph, [good, far, unknown], lambda *pair: osrm[pair])
    assert [r.pair for r in results] == [good, far, unknown]
    assert round(results[0].distance_ratio, 2) == 2.0
    assert results[0].time_ratio == results[0].path.seconds / 60
    assert results[1].path is None and results[1].distance_ratio is None
    assert results[2].osrm is None and results[2].distance_ratio is None


def test_report_skips_zero_distance_and_time(build, capsys):
    graph = build(BLOCK, block())
    same = at(100, 0), at(100, 0)
    away = at(-100, 0), at(500, 0)
    report(compare(graph, [same], lambda *pair: (0.0, 0.0)))
    report(compare(graph, [same, away], lambda *pair: (300.0, 0.0)))
    printed = capsys.readouterr().out
    assert "1쌍: 둘 다 성공 1" in printed
    assert "2쌍: 둘 다 성공 2" in printed
    assert "중앙값 2.00" in printed


def test_random_pairs_are_repeatable():
    assert random_pairs(5) == random_pairs(5)
    assert len(set(random_pairs(5))) == 5
