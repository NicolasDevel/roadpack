"""Regression: the bytes of a few small maps are pinned, so any change to the output is noticed.

Each map is compared section by section (size and SHA-256), so a failure says which section changed. When a change
is intended, check it and accept the new values with:

    ROADPACK_ACCEPT=1 pytest tests/test_golden.py
"""
import hashlib
import json
import os
from pathlib import Path

import pytest

from roadpack.format import Gmap
from roadpack.osm import PROFILES
from roadpack.pipeline import build

from conftest import TOWN_BBOX, make_town
from osm_builder import LAT0, LON0, grid_network

EXPECTED = Path(__file__).parent / "golden" / "maps.json"
ACCEPT = os.environ.get("ROADPACK_ACCEPT") == "1"
GRID_BBOX = (LAT0 - 0.01, LON0 - 0.01, LAT0 + 0.02, LON0 + 0.02)


def _restricted_grid(d):
    """A 6 × 6 grid with one restriction of each kind: no_ via a node, only_ via a node, no_u_turn, and via a way."""
    osm, ids = grid_network(6, seed=4)
    way = {frozenset(refs): wid for wid, refs, _ in osm.ways}

    def w(a, b):
        return way[frozenset((a, b))]

    osm.restriction("no_left_turn", w(ids[2][1], ids[2][2]), ids[2][2], w(ids[2][2], ids[3][2]))
    osm.restriction("only_straight_on", w(ids[1][3], ids[2][3]), ids[2][3], w(ids[2][3], ids[3][3]))
    osm.restriction("no_u_turn", w(ids[3][1], ids[3][2]), ids[3][2], w(ids[3][1], ids[3][2]))
    osm.restriction("no_u_turn", w(ids[4][1], ids[4][2]), [w(ids[4][2], ids[4][3])], w(ids[4][3], ids[3][3]))
    return osm.write(d / "grid.osm")


MAPS = {
    "town-motorcycle": (lambda d: make_town(d / "town.osm").osm, TOWN_BBOX, "motorcycle"),
    "town-car": (lambda d: make_town(d / "town.osm").osm, TOWN_BBOX, "car"),
    "grid-1": (lambda d: grid_network(8, seed=1)[0].write(d / "grid.osm"), GRID_BBOX, "motorcycle"),
    "grid-restricted": (_restricted_grid, GRID_BBOX, "motorcycle"),
}


def _fingerprint(path):
    g = Gmap(path)
    data = path.read_bytes()
    sections, start = {}, 0
    for name, size in g.section_sizes().items():
        sections[name] = {"bytes": size, "sha256": hashlib.sha256(data[start:start + size]).hexdigest()}
        start += size
    return {"sha256": hashlib.sha256(data).hexdigest(), "sections": sections}


@pytest.fixture(scope="module")
def expected():
    stored = json.loads(EXPECTED.read_text()) if EXPECTED.exists() else {}
    yield stored
    if ACCEPT:
        EXPECTED.parent.mkdir(exist_ok=True)
        EXPECTED.write_text(json.dumps(stored, indent=2, sort_keys=True) + "\n")


@pytest.mark.parametrize("name", MAPS)
def test_map_bytes_unchanged(name, expected, tmp_path):
    make_osm, bbox, profile = MAPS[name]
    out = tmp_path / "map.gmap"
    build(make_osm(tmp_path), bbox, PROFILES[profile], out, log=lambda _: None)
    got = _fingerprint(out)
    if ACCEPT:
        expected[name] = got
        return
    assert name in expected, f"no stored values for {name}: run ROADPACK_ACCEPT=1 pytest {__file__}"
    want = expected[name]
    if got["sha256"] == want["sha256"]:
        return
    changed = []
    for s, v in got["sections"].items():
        before = want["sections"].get(s, {}).get("bytes")
        if v != want["sections"].get(s):
            changed.append(f"{s} ({before} -> {v['bytes']} bytes)" if before != v["bytes"] else f"{s} (same size)")
    pytest.fail(f"{name} changed in: " + "; ".join(changed or ["(sections equal, layout differs)"]))
