"""Read-only road catalog validation; planning never invents a connecting edge."""
import argparse
import json
import math
from pathlib import Path


def load_catalog(path):
    catalog = json.loads(Path(path).read_text(encoding="utf-8"))
    if catalog.get("schema_version") != 1:
        raise ValueError("unsupported road schema")
    seen = set()
    for route in catalog["routes"]:
        if route["id"] in seen:
            raise ValueError("duplicate route id")
        seen.add(route["id"])
        for node in route["nodes"]:
            xy = node["xy"] if isinstance(node, dict) else node
            if len(xy) != 2 or any(not isinstance(v, (int, float)) or not math.isfinite(v) or not 0 <= v <= 1 for v in xy):
                raise ValueError("invalid normalized coordinate")
    return catalog


def executable_plan(catalog, route_id, position, zone_hash, reverse=False):
    """Only continuously replay-verified directional routes can be automated."""
    if zone_hash != catalog["zone_hash"]:
        raise ValueError("wrong coordinate context")
    route = next(r for r in catalog["routes"] if r["id"] == route_id)
    if route["status"] != "continuous_replay_verified":
        raise ValueError("route still requires survey/replay: " + route["status"])
    if reverse and not route.get("reverse_verified", False):
        raise ValueError("reverse direction not verified")
    nodes = route["nodes"][::-1] if reverse else route["nodes"]
    points = [n["xy"] if isinstance(n, dict) else n for n in nodes]
    anchor = points[0] if reverse else route.get("start_anchor", points[0])
    if math.dist(position, anchor) > catalog["policy"]["max_anchor_distance"]:
        raise ValueError("outside start anchor; surveyed connector required")
    return points


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("catalog", type=Path)
    args = parser.parse_args()
    catalog = load_catalog(args.catalog)
    for route in catalog["routes"]:
        print(route["id"], route["status"], len(route["nodes"]), "nodes")


if __name__ == "__main__":
    main()
