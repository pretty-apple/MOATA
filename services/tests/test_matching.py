from matching.rules import form_groups, split_sizes

JAMSIL = (37.5148, 127.0736)
GANGNAM = (37.4979, 127.0276)   # 남서쪽
SEONGSU = (37.5446, 127.0557)   # 북쪽


def reqs(n, dest, start=0):
    return [{"id": f"r{start + i}", "lat": JAMSIL[0], "lng": JAMSIL[1],
             "dest_lat": dest[0], "dest_lng": dest[1], "created": start + i} for i in range(n)]


def test_split_sizes():
    assert split_sizes(2) == []
    assert split_sizes(3) == [3]
    assert split_sizes(5) == [4]          # 1명은 기다린다
    assert split_sizes(6) == [3, 3]
    assert split_sizes(7) == [4, 3]
    assert split_sizes(8) == [4, 4]


def test_same_direction_grouped_in_arrival_order():
    assert form_groups(reqs(6, GANGNAM)) == [["r0", "r1", "r2"], ["r3", "r4", "r5"]]


def test_different_directions_not_mixed():
    groups = form_groups(reqs(3, GANGNAM) + reqs(3, SEONGSU, start=10))
    assert sorted(map(sorted, groups)) == [["r0", "r1", "r2"], ["r10", "r11", "r12"]]


def test_too_few_waits():
    assert form_groups(reqs(2, GANGNAM)) == []
