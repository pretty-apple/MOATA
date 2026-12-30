"""OSM 도로 파일을 api가 바로 읽는 지도 파일로 바꾼다.

python -m tools.pack_graph roads.osm roads.graph
"""
import sys

from navigation.graph import load_graph
from navigation.roads import save_graph

if __name__ == "__main__":
    osm, out = sys.argv[1:]
    graph = load_graph(osm)
    save_graph(graph, out)
    print(f"도로 {len(graph.edges)}개, 지도 버전 {graph.version[:12]}")
