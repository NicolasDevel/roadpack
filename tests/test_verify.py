"""roadpack verify: a good map passes; each kind of damage fails the check that covers it."""
import random
import re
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


def _ch(g, side):
    return g.ch_fwd if side == "forward" else g.ch_bwd


def _arc_field(g, side, k, field):
    return _ch(g, side).arcs_off + k * CH_ARC_DTYPE.itemsize + CH_ARC_DTYPE.fields[field][1]


def _arc(g, side, original):
    """An arc of that kind; a shortcut whose two halves differ (swapping them must change something)."""
    ch = _ch(g, side)
    return next(k for k in range(ch.arc_count) if bool(ch.a[k] & ORIGINAL) == original and
                (original or ch.a[k] != ch.b[k]))


class Map:
    """Bytes of a map to damage, with the offsets a damage needs."""

    def __init__(self, g, data):
        self.g, self.b = g, bytearray(data)
        self.min_lat, self.min_lon, self.max_lat, self.max_lon = struct.unpack_from("<4i", data, 16)
        self.grid_k = struct.unpack_from("<I", data, g.grid_off)[0]
        self.geom_size, self.names_size = g.names_off - g.geom_off, g.ch_fwd_off - g.names_off

    def put(self, off, fmt, *values):
        struct.pack_into(fmt, self.b, off, *values)

    def get(self, off, fmt):
        return struct.unpack_from(fmt, self.b, off)[0]

    def record(self, many=False):
        """Offset in the geometry section of a record (one with several points if `many`), and its count."""
        for e in range(self.g.edge_count):
            off = self.g.geom[e]
            if off != NONE and (self.get(self.g.geom_off + off, "<H") > 1 or not many):
                return off, self.get(self.g.geom_off + off, "<H")
        raise AssertionError("no such record")

    def last_record(self):
        offs = sorted({self.g.geom[e] for e in range(self.g.edge_count) if self.g.geom[e] != NONE})
        return offs[-1], self.get(self.g.geom_off + offs[-1], "<H")

    def grid_start(self, i):  # offset of start[i] in the grid
        return self.g.grid_off + 4 + self.grid_k * 4 + i * 4

    def first_out(self, side, i):
        ch = _ch(self.g, side)
        return ch.first_off + i * 4


# Header fields (FORMAT.md): node and edge counts, bounds, offsets of each section, copies.
N, E, VERSION, HEADER_SIZE = 8, 12, 4, 6
NODES_OFF, GEOM_OFF, CH_FWD_OFF, COPY_COUNT = 40, 52, 60, 76
LAT, LON = 0, 4  # within a node record or a geometry point


def _node_lat_lon(m, field, value):
    """Write value into the lat or lon of a node that does not have it already."""
    n = next(n for n in range(m.g.node_count) if m.get(m.g.nodes_off + n * NODE_DTYPE.itemsize + field, "<i") != value)
    m.put(m.g.nodes_off + n * NODE_DTYPE.itemsize + field, "<i", value)


def _geom_point(m, field, value, last=False):
    off, count = m.record(many=last)
    m.put(m.g.geom_off + off + 4 + 8 * ((count - 1) if last else 0) + field, "<i", value)


# Each damage: (map to use, stage that must fail, words of its message, what to do). The value written is the
# first invalid one, so that a check off by one fails its test.
DAMAGE = {
    "shorter than a header": ("grid", "header and section layout", "shorter than a header",
                              lambda m: m.b.__delitem__(slice(50, None))),
    "exactly a header long": ("grid", "header and section layout", "header says",  # long enough to read it
                              lambda m: m.b.__delitem__(slice(72, None))),
    "truncated": ("grid", "header and section layout", "header says", lambda m: m.b.__delitem__(slice(-100, None))),
    "magic": ("grid", "header and section layout", "magic", lambda m: m.b.__setitem__(slice(0, 4), b"PAMG")),
    "unreadable version": ("grid", "header and section layout", "version 4,", lambda m: m.put(VERSION, "<H", 4)),
    "header size": ("grid", "header and section layout", "header size 72", lambda m: m.put(HEADER_SIZE, "<H", 72)),
    "sections out of order": ("grid", "header and section layout", "section geometry starts at",
                              lambda m: m.put(48, "<I", m.g.geom_off + 4)),
    "ch_forward not aligned": ("grid", "header and section layout", "not aligned to 4 bytes",
                               lambda m: m.put(CH_FWD_OFF, "<I", m.g.ch_fwd_off + 1)),
    "nodes section size": ("grid", "header and section layout", "nodes section is not",
                           lambda m: m.put(N, "<I", m.g.node_count - 1)),
    "edges section size": ("grid", "header and section layout", "edges section is not",
                           lambda m: m.put(E, "<I", m.g.edge_count - 1)),
    "copies section size": ("grid", "header and section layout", "copies section is not",
                            lambda m: m.put(COPY_COUNT, "<I", m.g.copy_count - 1)),

    "first_edge does not end at E": ("grid", "nodes and edges", "first_edge runs from",
                                     lambda m: m.put(m.g.nodes_off + m.g.node_count * 12 + 8, "<I", m.g.edge_count - 1)),
    "first_edge decreases": ("grid", "nodes and edges", "first_edge decreases",
                             lambda m: m.put(m.g.nodes_off + 2 * NODE_DTYPE.itemsize + 8, "<I", 0)),
    "node below min lat": ("grid", "nodes and edges", "nodes outside", lambda m: _node_lat_lon(m, LAT, m.min_lat - 1)),
    "node above max lat": ("grid", "nodes and edges", "nodes outside", lambda m: _node_lat_lon(m, LAT, m.max_lat + 1)),
    "node below min lon": ("grid", "nodes and edges", "nodes outside", lambda m: _node_lat_lon(m, LON, m.min_lon - 1)),
    "node above max lon": ("grid", "nodes and edges", "nodes outside", lambda m: _node_lat_lon(m, LON, m.max_lon + 1)),
    "edge under another node": ("grid", "nodes and edges", "not listed under its source",
                                lambda m: m.put(_edge_field(m.g, 0, "source"), "<I", m.g.source[0] + 1)),
    "edge to a missing node": ("grid", "nodes and edges", "leads to a node that does not exist",
                               lambda m: m.put(_edge_field(m.g, 0, "target"), "<I", m.g.node_count)),
    "edge with weight 0": ("grid", "nodes and edges", "weight 0",
                           lambda m: m.put(_edge_field(m.g, 0, "weight"), "<I", 0)),
    "unknown road class": ("grid", "nodes and edges", "unknown road class",
                           lambda m: m.put(_edge_field(m.g, 0, "flags"), "<B", (m.g.flags[0] & 0xF0) | 8)),
    "geometry past its section": ("town", "nodes and edges", "geometry runs past the geometry section",
                                  lambda m: m.put(_edge_field(m.g, 0, "geom"), "<I", m.geom_size)),
    "geometry not aligned": ("town", "nodes and edges", "not aligned to 4 bytes",
                             lambda m: m.put(_edge_field(m.g, next(e for e in range(m.g.edge_count)
                                                                  if m.g.geom[e] != NONE), "geom"),
                                             "<I", m.record()[0] + 2)),
    "geometry record runs past its section": ("town", "nodes and edges", "runs past the geometry section",
                                              lambda m: m.put(m.g.geom_off + m.last_record()[0], "<H",
                                                              m.last_record()[1] + 1)),
    "geometry below min lat": ("town", "nodes and edges", "geometry points outside",
                               lambda m: _geom_point(m, LAT, m.min_lat - 1)),
    "geometry above max lat": ("town", "nodes and edges", "geometry points outside",
                               lambda m: _geom_point(m, LAT, m.max_lat + 1)),
    "geometry below min lon": ("town", "nodes and edges", "geometry points outside",
                               lambda m: _geom_point(m, LON, m.min_lon - 1)),
    "geometry above max lon": ("town", "nodes and edges", "geometry points outside",
                               lambda m: _geom_point(m, LON, m.max_lon + 1)),
    "last point of a record outside": ("town", "nodes and edges", "geometry points outside",
                                       lambda m: _geom_point(m, LON, m.max_lon + 1, last=True)),
    "name past its section": ("grid", "nodes and edges", "name is outside the names section",
                              lambda m: m.put(_edge_field(m.g, 0, "name"), "<I", m.names_size)),
    "name without its NUL": ("grid", "nodes and edges", "has no terminating NUL",
                             lambda m: m.b.__setitem__(slice(m.g.names_off, m.g.ch_fwd_off), b"x" * m.names_size)),
    "name not UTF-8": ("grid", "nodes and edges", "is not UTF-8",
                       lambda m: m.b.__setitem__(m.g.names_off + m.g.name_ref[0], 0xFF)),

    "grid shorter than its count": ("grid", "spatial grid", "too short for its cells",
                                    lambda m: m.put(GEOM_OFF, "<I", m.g.grid_off + 3)),
    # One cell exactly filling the section (no room for edges): its size check passes, the next one fails. The
    # grid map has no geometry, so moving the start of that section back only shortens the grid.
    "grid cells exactly filling the section": ("grid", "spatial grid", "starts do not increase",
                                               lambda m: (m.put(m.g.grid_off, "<I", 1),
                                                          m.put(GEOM_OFF, "<I", m.g.grid_off + 16))),
    "grid cells past the section": ("grid", "spatial grid", "too short for its cells",
                                    lambda m: m.put(m.g.grid_off, "<I", (m.g.geom_off - m.g.grid_off - 8) // 8 + 1)),
    "grid cells not sorted": ("grid", "spatial grid", "not sorted",
                              lambda m: m.put(m.g.grid_off + 8, "<I", m.get(m.g.grid_off + 4, "<I"))),
    "grid cell outside the grid": ("grid", "spatial grid", "outside the grid",
                                   lambda m: m.put(m.g.grid_off + 4 * m.grid_k, "<I", m.g.cols * m.g.rows)),
    "grid starts not at 0": ("grid", "spatial grid", "starts do not increase",
                             lambda m: m.put(m.grid_start(0), "<I", 1)),
    "grid cell without roads": ("grid", "spatial grid", "starts do not increase",
                                lambda m: m.put(m.grid_start(1), "<I", m.get(m.grid_start(2), "<I"))),
    "grid size does not match": ("grid", "spatial grid", "does not match its cells",
                                 lambda m: m.put(m.grid_start(m.grid_k), "<I", m.get(m.grid_start(m.grid_k), "<I") + 1)),
    "grid lists a missing edge": ("grid", "spatial grid", "lists an edge that does not exist",
                                  lambda m: m.put(m.g.geom_off - 4, "<I", m.g.edge_count)),  # the very last item

    "hierarchy size": ("grid", "contraction hierarchy, forward", "size does not match its arcs",
                       lambda m: m.put(m.g.ch_fwd_off, "<I", m.g.ch_fwd.arc_count + 1)),
    "first_out not at 0": ("grid", "contraction hierarchy, backward", "bad first_out",
                           lambda m: m.put(m.first_out("backward", 0), "<I", 1)),
    "first_out decreases": ("grid", "contraction hierarchy, forward", "bad first_out",
                            lambda m: m.put(m.first_out("forward", 1), "<I", m.g.ch_fwd.arc_count)),
    "arc to a missing node": ("grid", "contraction hierarchy, forward", "an arc leads to a node that does not exist",
                              lambda m: m.put(_arc_field(m.g, "forward", 0, "other"), "<I", m.g.node_count)),
    "original arc of a missing edge": ("grid", "contraction hierarchy, backward", "an edge that does not exist",
                                       lambda m: m.put(_arc_field(m.g, "backward", _arc(m.g, "backward", True), "a"),
                                                       "<I", ORIGINAL | m.g.edge_count)),
    "original arc with another weight": ("grid", "original arcs = edges", "does not weigh what its edge does",
                                         lambda m: m.put(_arc_field(m.g, "backward", _arc(m.g, "backward", True),
                                                                    "weight"), "<I",
                                                         m.g.ch_bwd.weight[_arc(m.g, "backward", True)] + 1)),
    "original arc on another edge": ("grid", "original arcs = edges", "does not join the ends of its edge",
                                     lambda m: m.put(_arc_field(m.g, "forward", _arc(m.g, "forward", True), "a"), "<I",
                                                     ORIGINAL | ((m.g.ch_fwd.a[_arc(m.g, "forward", True)] & ~ORIGINAL)
                                                                 + 1) % m.g.edge_count)),
    "shortcut to a missing backward arc": ("grid", "shortcuts", "refers to a missing arc",
                                           lambda m: m.put(_arc_field(m.g, "forward", _arc(m.g, "forward", False), "a"),
                                                           "<I", m.g.ch_bwd.arc_count)),
    "shortcut to a missing forward arc": ("grid", "shortcuts", "refers to a missing arc",
                                          lambda m: m.put(_arc_field(m.g, "forward", _arc(m.g, "forward", False), "b"),
                                                          "<I", m.g.ch_fwd.arc_count)),
    "shortcut with another weight": ("grid", "shortcuts", "does not weigh the sum of its halves",
                                     lambda m: m.put(_arc_field(m.g, "forward", _arc(m.g, "forward", False), "weight"),
                                                     "<I", m.g.ch_fwd.weight[_arc(m.g, "forward", False)] + 1)),
    "shortcut to another node": ("grid", "shortcuts", "does not join the ends of its halves",
                                 lambda m: m.put(_arc_field(m.g, "forward", _arc(m.g, "forward", False), "other"), "<I",
                                                 (m.g.ch_fwd.other[_arc(m.g, "forward", False)] + 1) % m.g.node_count)),
    "shortcut halves swapped": ("grid", "shortcuts", "the halves of a shortcut do not meet",
                                lambda m: m.put(_arc_field(m.g, "backward", _arc(m.g, "backward", False), "a"), "<II",
                                                m.g.ch_bwd.b[_arc(m.g, "backward", False)],
                                                m.g.ch_bwd.a[_arc(m.g, "backward", False)])),

    "copies not sorted": ("grid", "junction copies", "not sorted",
                          lambda m: m.put(m.g.copies_off + 8, "<II", *struct.unpack_from("<II", m.b, m.g.copies_off))),
    "copy of a missing node": ("grid", "junction copies", "does not come after its original",
                               lambda m: m.put(m.g.copies_off + 8 * (m.g.copy_count - 1), "<I", m.g.node_count)),
    "copy that is its own original": ("grid", "junction copies", "does not come after its original",
                                      lambda m: m.put(m.g.copies_off + 4, "<I", m.get(m.g.copies_off, "<I"))),
    "original that is a copy": ("grid", "junction copies", "original is itself a copy",
                                lambda m: m.put(m.g.copies_off + 12, "<I", m.get(m.g.copies_off, "<I"))),
}


@pytest.mark.parametrize("what", DAMAGE)
def test_damage_fails_its_check(grid, town_map, what):
    which, check, message, damage = DAMAGE[what]
    _, data, g = town_map if which == "town" else grid
    m = Map(g, data)
    damage(m)
    failed = _failed(bytes(m.b))
    assert failed and failed[0][0] == check and message in failed[0][1], failed


# On the edge but valid: a check off by one rejects these.
ON_THE_EDGE = {
    "node at min lat": ("grid", lambda m: _node_lat_lon(m, LAT, m.min_lat)),
    "node at max lat": ("grid", lambda m: _node_lat_lon(m, LAT, m.max_lat)),
    "node at min lon": ("grid", lambda m: _node_lat_lon(m, LON, m.min_lon)),
    "node at max lon": ("grid", lambda m: _node_lat_lon(m, LON, m.max_lon)),
    "geometry at min lat": ("town", lambda m: _geom_point(m, LAT, m.min_lat)),
    "geometry at max lat": ("town", lambda m: _geom_point(m, LAT, m.max_lat)),
    "geometry at min lon": ("town", lambda m: _geom_point(m, LON, m.min_lon)),
    "geometry at max lon": ("town", lambda m: _geom_point(m, LON, m.max_lon, last=True)),
    "empty name": ("grid", lambda m: m.b.__setitem__(m.g.names_off + m.g.name_ref[0], 0)),
}


@pytest.mark.parametrize("what", ON_THE_EDGE)
def test_valid_values_on_the_edge_pass(grid, town_map, what):
    which, change = ON_THE_EDGE[what]
    _, data, g = town_map if which == "town" else grid
    m = Map(g, data)
    change(m)
    assert bytes(m.b) != data and _failed(bytes(m.b)) == []


def test_damaged_file_exits_with_1(grid, tmp_path, capsys):
    _, data, g = grid
    m = Map(g, data)
    DAMAGE["shortcut with another weight"][3](m)
    bad = bytes(m.b)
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
    out = capsys.readouterr().out
    checked = int(re.search(r"of (\d+) random routes", out)[1])
    assert f"FAIL  contraction hierarchy = A*: {checked - 1} of {checked} random routes with the same cost" in out
    assert verify_module.verify(path, 10, log=lambda _: None) is False


def test_no_route_compared_is_not_a_pass(grid, monkeypatch):
    path, _, _ = grid
    import roadpack.stats
    monkeypatch.setattr(roadpack.stats, "sample_routes", lambda *a, **k: {
        "astar_checked": 0, "astar_mismatches": 0, "unreachable": 30})
    lines = []
    assert verify_module.verify(path, 30, log=lines.append) is False
    assert lines[-1].startswith("  FAIL  contraction hierarchy = A*: 0 of 0")


def test_verify_passes_routes_and_seed(grid, monkeypatch):
    path, _, _ = grid
    import roadpack.stats
    real, calls = roadpack.stats.sample_routes, []
    monkeypatch.setattr(roadpack.stats, "sample_routes", lambda *a, **k: calls.append((a[1:], k)) or real(*a, **k))
    main(["verify", str(path), "--routes", "7", "--seed", "5"])
    assert calls == [((7, 5), {"check": 7})]
    lines = []
    assert verify_module.verify(path, 0, log=lines.append) is True  # --routes 0: only the format
    assert lines[-1] == "  skip  contraction hierarchy = A* (--routes 0)"
