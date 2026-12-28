import json

import pytest

from navigation.graph import load_graph
from test_nav_engine import AROUND, DIVIDED, build, divided  # noqa: F401


@pytest.fixture
def files(build, tmp_path):  # noqa: F811
    build(DIVIDED, divided() | {6: AROUND, 7: ("xp", {"highway": "service"})})
    return tmp_path / "roads.osm", tmp_path / "roads.graph"


def test_file_keeps_the_whole_graph(files):
    made, read = (load_graph(str(path)) for path in files)
    assert read == made
    assert list(read.edges) == list(made.edges)
    assert read.turns and read.uturns
    assert {edge.service_area for edge in read.edges} > {None}


def test_edges_work_like_a_list(files):
    edges = load_graph(str(files[1])).edges
    assert edges[-1] == edges[len(edges) - 1]
    with pytest.raises(IndexError):
        edges[len(edges)]


def test_rejects_other_formats_and_cut_files(files):
    path = files[1]
    whole = path.read_bytes()
    head, _, body = whole.partition(b"\n")
    for change in {"format": 0}, {"byteorder": "?"}:
        path.write_bytes(json.dumps(json.loads(head) | change).encode() + b"\n" + body)
        with pytest.raises(ValueError):
            load_graph(str(path))
    path.write_bytes(whole[:-1])
    with pytest.raises((EOFError, ValueError)):
        load_graph(str(path))
    path.write_bytes(whole + b"\0")
    with pytest.raises(ValueError):
        load_graph(str(path))
