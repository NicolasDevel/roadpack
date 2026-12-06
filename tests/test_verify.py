"""roadpack verify: a good map passes; each kind of damage fails the check that covers it."""
import random
import struct

import numpy as np
import pytest

from roadpack import verify as verify_module
from roadpack.cli import main
from roadpack.format import Gmap
from roadpack.format.reader import CH_ARC_DTYPE, EDGE_DTYPE, NODE_DTYPE
from roadpack.format.spec import NONE
from roadpack.verify import ORIGINAL, check_structure

from conftest import TOWN_BBOX
from test_golden import GRID_BBOX, _restricted_grid


@pytest.fixture(scope="module")
def grid(tmp_path_factory):
    """A map with shortcuts and junction copies: (path, its bytes, its reader)."""
    tmp = tmp_path_factory.mktemp("verify")
    out = tmp / "grid.gmap"
    main(["build", str(_restricted_grid(tmp)), "--bbox", ",".join(map(str, GRID_BBOX)), "-o", str(out)])
    g = Gmap(out)
    assert g.copy_count > 0
    return out, out.read_bytes(), g


@pytest.fixture(scope="module")
def town_map(town, tmp_path_factory):
    """A map with curved roads (geometry) and names."""
    out = tmp_path_factory.mktemp("verify-town") / "town.gmap"
    main(["build", str(town.osm), "--bbox", ",".join(map(str, TOWN_BBOX)), "-o", str(out), "--no-chunks"])
    return out, out.read_bytes(), Gmap(out)


def _failed(data):
    return [(name, problem) for name, problem in check_structure(data) if problem]


def test_a_good_map_passes(grid, capsys):
    path, data, _ = grid
    assert _failed(data) == []
    main(["verify", str(path), "--routes", "30"])
    main(["verify", str(path.with_suffix(""))])  # the SD card chunks
    out = capsys.readouterr().out
    assert out.count("All checks passed.") == 2 and "FAIL" not in out
    assert "contraction hierarchy = A*: " in out


def _edge_field(g, e, field):
    return g.edges_off + e * EDGE_DTYPE.itemsize + EDGE_DTYPE.fields[field][1]


def _arc_field(g, side, k, field):
    ch = g.ch_fwd if side == "forward" else g.ch_bwd
    return ch.arcs_off + k * CH_ARC_DTYPE.itemsize + CH_ARC_DTYPE.fields[field][1]


def _first_arc(g, side, original):
    ch = g.ch_fwd if side == "forward" else g.ch_bwd
    return next(k for k in range(ch.arc_count) if bool(ch.a[k] & ORIGINAL) == original)


def _damage(g, data, what):
    """data with one kind of damage, and the check that must catch it."""
    b = bytearray(data)

    def put(off, fmt, value):
        struct.pack_into(fmt, b, off, value)

    with_geom = next((e for e in range(g.edge_count) if g.geom[e] != NONE), None)
    with_name = next((e for e in range(g.edge_count) if g.name_ref[e] != NONE), None)
    if what == "truncated":
        return bytes(b[:-100]), "header and section layout"
    if what == "sections out of order":
        put(48, "<I", g.geom_off + 4)  # grid_off after geom_off
        return bytes(b), "header and section layout"
    if what == "magic":
        b[0:4] = b"PAMG"
        return bytes(b), "header and section layout"
    if what == "node outside the bounds":
        put(g.nodes_off, "<i", 900_000_000)
        return bytes(b), "nodes and edges"
    if what == "first_edge decreases":
        put(g.nodes_off + 2 * NODE_DTYPE.itemsize + 8, "<I", 0)
        return bytes(b), "nodes and edges"
    if what == "edge to a missing node":
        put(_edge_field(g, 0, "target"), "<I", g.node_count)
        return bytes(b), "nodes and edges"
    if what == "edge with weight 0":
        put(_edge_field(g, 0, "weight"), "<I", 0)
        return bytes(b), "nodes and edges"
    if what == "geometry point outside the bounds":
        put(g.geom_off + g.geom[with_geom] + 4, "<i", -900_000_000)
        return bytes(b), "nodes and edges"
    if what == "geometry past its section":
        put(_edge_field(g, with_geom, "geom"), "<I", g.names_off - g.geom_off)
        return bytes(b), "nodes and edges"
    if what == "name past its section":
        put(_edge_field(g, with_name, "name"), "<I", g.ch_fwd_off - g.names_off + 8)
        return bytes(b), "nodes and edges"
    if what == "grid lists a missing edge":
        k = int(np.frombuffer(data, "<u4", 1, g.grid_off)[0])
        put(g.grid_off + 4 + (2 * k + 1) * 4, "<I", g.edge_count)
        return bytes(b), "spatial grid"
    if what == "arc to a missing node":
        put(_arc_field(g, "forward", 0, "other"), "<I", g.node_count)
        return bytes(b), "contraction hierarchy, forward"
    if what == "original arc with another weight":
        k = _first_arc(g, "backward", True)
        put(_arc_field(g, "backward", k, "weight"), "<I", g.ch_bwd.weight[k] + 1)
        return bytes(b), "original arcs = edges"
    if what == "original arc on another edge":
        k = _first_arc(g, "forward", True)
        put(_arc_field(g, "forward", k, "a"), "<I", ORIGINAL | ((g.ch_fwd.a[k] & ~ORIGINAL) + 1) % g.edge_count)
        return bytes(b), "original arcs = edges"
    if what == "shortcut with another weight":
        k = _first_arc(g, "forward", False)
        put(_arc_field(g, "forward", k, "weight"), "<I", g.ch_fwd.weight[k] + 1)
        return bytes(b), "shortcuts"
    if what == "shortcut to another node":
        k = _first_arc(g, "forward", False)
        put(_arc_field(g, "forward", k, "other"), "<I", (g.ch_fwd.other[k] + 1) % g.node_count)
        return bytes(b), "shortcuts"
    if what == "shortcut halves swapped":
        k = next(k for k in range(g.ch_bwd.arc_count) if not g.ch_bwd.a[k] & ORIGINAL and g.ch_bwd.a[k] != g.ch_bwd.b[k])
        a, c = g.ch_bwd.a[k], g.ch_bwd.b[k]
        put(_arc_field(g, "backward", k, "a"), "<I", c)
        put(_arc_field(g, "backward", k, "b"), "<I", a)
        return bytes(b), "shortcuts"
    if what == "copy before its original":
        copy, original = struct.unpack_from("<II", b, g.copies_off)
        struct.pack_into("<II", b, g.copies_off, original, copy)
        return bytes(b), "junction copies"
    raise AssertionError(what)


# Each kind of damage and the problem it must be reported as (not just caught by some later check).
DAMAGE = {
    "truncated": "header says",
    "sections out of order": "section geometry starts at",
    "magic": "magic",
    "node outside the bounds": "nodes outside the bounds",
    "first_edge decreases": "first_edge decreases",
    "edge to a missing node": "leads to a node that does not exist",
    "edge with weight 0": "weight 0",
    "geometry point outside the bounds": "geometry points outside the bounds",
    "geometry past its section": "geometry is outside the geometry section",
    "name past its section": "name is outside the names section",
    "grid lists a missing edge": "lists an edge that does not exist",
    "arc to a missing node": "an arc leads to a node that does not exist",
    "original arc with another weight": "does not weigh what its edge does",
    "original arc on another edge": "does not join the ends of its edge",
    "shortcut with another weight": "does not weigh the sum of its halves",
    "shortcut to another node": "does not join the ends of its halves",
    "shortcut halves swapped": "the halves of a shortcut do not meet",
    "copy before its original": "does not come after its original",
}


ON_TOWN = {"geometry point outside the bounds", "geometry past its section"}  # the grid's roads are straight


@pytest.mark.parametrize("what", DAMAGE)
def test_damage_fails_its_check(grid, town_map, what):
    _, data, g = town_map if what in ON_TOWN else grid
    bad, check = _damage(g, data, what)
    failed = _failed(bad)
    assert failed and failed[0][0] == check and DAMAGE[what] in failed[0][1], failed


def test_damaged_file_exits_with_1(grid, tmp_path, capsys):
    _, data, g = grid
    bad, _ = _damage(g, data, "shortcut with another weight")
    (tmp_path / "bad.gmap").write_bytes(bad)
    with pytest.raises(SystemExit) as exc:
        main(["verify", str(tmp_path / "bad.gmap")])
    assert exc.value.code == 1
    out = capsys.readouterr().out
    assert "FAIL  shortcuts: ch_forward: a shortcut does not weigh the sum of its halves" in out
    assert "All checks passed." not in out


def test_blocks_copied_from_elsewhere_are_caught(grid):
    """What a fake SD card did to a map: a block of the file replaced by bytes from another part of it."""
    _, data, _ = grid
    rng = random.Random(1)
    caught = 0
    for _ in range(100):
        off, src = rng.randrange(len(data) - 512), rng.randrange(len(data) - 512)
        bad = data[:off] + data[src:src + 512] + data[off + 512:]
        caught += bad == data or bool(_failed(bad))
    assert caught == 100


def test_hierarchy_that_disagrees_with_astar_fails(grid, monkeypatch, capsys):
    path, _, _ = grid
    import roadpack.stats
    real = roadpack.stats.sample_routes
    monkeypatch.setattr(roadpack.stats, "sample_routes",
                        lambda *a, **k: {**real(*a, **k), "astar_mismatches": 1})
    with pytest.raises(SystemExit):
        main(["verify", str(path)])
    assert "FAIL  contraction hierarchy = A*" in capsys.readouterr().out
    assert verify_module.verify(path, 10, log=lambda _: None) is False
    lines = []
    assert verify_module.verify(path, 0, log=lines.append) is True  # --routes 0: only the format
    assert lines[-1] == "  skip  contraction hierarchy = A* (--routes 0)"
