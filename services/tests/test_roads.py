import hashlib
import json
import os

import pytest

from navigation import graph as graph_module
from navigation.graph import load_graph
from navigation.roads import pack_rows, save_graph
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


def test_reads_osm_whatever_its_name(files):
    other = files[0].rename(files[0].with_name("roads.xml"))
    assert load_graph(str(other)) == load_graph(str(files[1]))


def test_hash_belongs_to_the_osm_that_was_read(files, monkeypatch):
    osm = files[0]
    before = hashlib.sha256(osm.read_bytes()).hexdigest()
    make = graph_module._make_edges
    monkeypatch.setattr(graph_module, "_make_edges",
                        lambda *args: osm.write_text("<osm/>") and make(*args))
    assert load_graph(str(osm)).osm_sha256 == before


def test_rows_work_like_a_list():
    rows = pack_rows([[7], [8, 9]])
    assert (rows[0], rows[-1], list(rows)) == ([7], [8, 9], [[7], [8, 9]])
    for i in 2, -3:
        with pytest.raises(IndexError):
            rows[i]


def test_failed_save_keeps_the_old_file(files, monkeypatch):
    old, graph = files[1].read_bytes(), load_graph(str(files[1]))

    def fail(*args):
        raise OSError("가득 참")

    monkeypatch.setattr(os, "replace", fail)
    with pytest.raises(OSError):
        save_graph(graph, str(files[1]))
    assert files[1].read_bytes() == old
    assert sorted(p.name for p in files[1].parent.iterdir()) == ["roads.graph", "roads.osm"]
