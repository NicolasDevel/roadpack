"""Check a .gmap: every section against the format (FORMAT.md), then the contraction hierarchy against A* on random
routes. Meant for CI and for maps copied to an SD card: a damaged file fails here instead of routing wrong.
"""
from pathlib import Path

import numpy as np

from .format.chunks import join_chunks
from .format.reader import CH_ARC_DTYPE, EDGE_DTYPE, NODE_DTYPE, Gmap
from .format.spec import CLASS_MASK, HEADER, HEADER_V2, MAGIC, NONE, READ_VERSIONS, ROAD_CLASSES

ORIGINAL = 0x80000000  # CH arc: bit 31 of `a` set = an original edge


class Failed(Exception):
    pass


def _expect(ok, message):
    if not ok:
        raise Failed(message)


def _header(data):
    _expect(len(data) >= HEADER_V2.size, f"{len(data)} bytes: shorter than a header")
    h = HEADER_V2.unpack_from(data)
    magic, version, header_size, n, e = h[:5]
    _expect(magic == MAGIC, f"magic {magic!r}, expected {MAGIC!r}")
    _expect(version in READ_VERSIONS, f"version {version}, readable: {', '.join(map(str, READ_VERSIONS))}")
    expected_size = HEADER.size if version >= 3 else HEADER_V2.size
    _expect(header_size == expected_size, f"header size {header_size}, expected {expected_size}")
    file_size = h[19]
    _expect(file_size == len(data), f"header says {file_size:,} bytes, the file has {len(data):,} (truncated?)")
    offs = dict(zip(("nodes", "edges", "grid", "geometry", "names", "ch_forward", "ch_backward"), h[12:19]))
    copies_off, copy_count = HEADER.unpack_from(data)[-2:] if version >= 3 else (file_size, 0)
    offs["copies"] = copies_off
    order = [("header", header_size), *offs.items(), ("end", file_size)]
    for (a, x), (b, y) in zip(order, order[1:]):
        _expect(x <= y, f"section {b} starts at {y:,}, before {a} ({x:,})")
    _expect(offs["ch_forward"] % 4 == 0, f"ch_forward at {offs['ch_forward']:,}: not aligned to 4 bytes")
    _expect(offs["edges"] - offs["nodes"] == (n + 1) * NODE_DTYPE.itemsize, "nodes section is not (N + 1) × 12 bytes")
    _expect(offs["grid"] - offs["edges"] == e * EDGE_DTYPE.itemsize, "edges section is not E × 28 bytes")
    _expect(file_size - copies_off == copy_count * 8, "copies section is not K × 8 bytes")
    return version, n, e, h, offs, copy_count, file_size


def _nodes_and_edges(data, n, e, h, offs):
    nodes = np.frombuffer(data, NODE_DTYPE, n + 1, offs["nodes"])
    first = nodes["first_edge"].astype(np.int64)
    _expect(first[0] == 0 and first[-1] == e, f"first_edge runs from {first[0]} to {first[-1]}, expected 0 to {e}")
    _expect(bool(np.all(np.diff(first) >= 0)), "first_edge decreases")
    min_lat, min_lon, max_lat, max_lon = h[5:9]
    lat, lon = nodes["lat"][:-1], nodes["lon"][:-1]
    outside = (lat < min_lat) | (lat > max_lat) | (lon < min_lon) | (lon > max_lon)
    _expect(not outside.any(), f"{int(outside.sum()):,} nodes outside the bounds of the header")

    edges = np.frombuffer(data, EDGE_DTYPE, e, offs["edges"])
    _expect(bool(np.all(edges["source"] == np.repeat(np.arange(n), np.diff(first)))),
            "an edge is not listed under its source node")
    _expect(bool(np.all(edges["target"] < n)), "an edge leads to a node that does not exist")
    _expect(bool(np.all(edges["weight"] > 0)), "an edge has weight 0")
    _expect(bool(np.all((edges["flags"] & CLASS_MASK) < len(ROAD_CLASSES))), "an edge has an unknown road class")

    geom_size = offs["names"] - offs["geometry"]
    g = np.unique(edges["geom"][edges["geom"] != NONE]).astype(np.int64)
    _expect(bool(np.all(g % 4 == 0)), "an edge's geometry is not aligned to 4 bytes")
    section = np.frombuffer(data, np.uint8, geom_size, offs["geometry"])
    count_at = np.minimum(g, max(geom_size - 2, 0))  # a record past the section fails just below
    counts = section[count_at].astype(np.int64) | section[count_at + 1].astype(np.int64) << 8  # u16 count
    _expect(bool(np.all(g + 4 + counts * 8 <= geom_size)), "an edge's geometry runs past the geometry section")
    starts = (g // 4 + 1).astype(np.int64)  # first lat of each record, in 32-bit words
    words = np.frombuffer(data, "<i4", geom_size // 4, offs["geometry"])
    idx = np.repeat(starts, counts) + 2 * (np.arange(counts.sum()) - np.repeat(np.cumsum(counts) - counts, counts))
    plat, plon = words[idx], words[idx + 1]
    outside = (plat < min_lat) | (plat > max_lat) | (plon < min_lon) | (plon > max_lon)
    _expect(not outside.any(), f"{int(outside.sum()):,} geometry points outside the bounds of the header")

    names_size = offs["ch_forward"] - offs["names"]
    names = data[offs["names"]:offs["names"] + names_size]
    refs = np.unique(edges["name"][edges["name"] != NONE])
    _expect(bool(np.all(refs < names_size)), "an edge's name is outside the names section")
    for r in refs.tolist():
        z = names.find(b"\0", r)
        _expect(z >= 0, f"name at {r} has no terminating NUL")
        try:
            names[r:z].decode("utf-8")
        except UnicodeDecodeError:
            raise Failed(f"name at {r} is not UTF-8") from None
    return edges


def _grid(data, h, offs, e):
    cols, rows = h[10], h[11]
    off, size = offs["grid"], offs["geometry"] - offs["grid"]
    k = int(np.frombuffer(data, "<u4", 1, off)[0])
    _expect(4 + (2 * k + 1) * 4 <= size, "grid section too short for its cells")
    ids = np.frombuffer(data, "<u4", k, off + 4).astype(np.int64)
    start = np.frombuffer(data, "<u4", k + 1, off + 4 + k * 4).astype(np.int64)
    _expect(bool(np.all(np.diff(ids) > 0)), "grid cells are not sorted")
    _expect(k == 0 or ids[-1] < cols * rows, "a grid cell is outside the grid")
    _expect(start[0] == 0 and bool(np.all(np.diff(start) > 0)), "grid cell starts do not increase (only cells with "
                                                                 "roads are stored)")
    _expect(4 + (2 * k + 1) * 4 + start[-1] * 4 == size, "grid section size does not match its cells")
    items = np.frombuffer(data, "<u4", int(start[-1]), off + 4 + (2 * k + 1) * 4)
    _expect(bool(np.all(items < e)), "a grid cell lists an edge that does not exist")


def _ch(data, n, e, offs, side, end):
    off = offs[side]
    arcs = int(np.frombuffer(data, "<u4", 1, off)[0])
    _expect(off + 4 + (n + 1) * 4 + arcs * CH_ARC_DTYPE.itemsize == end, f"{side}: size does not match its arcs")
    first = np.frombuffer(data, "<u4", n + 1, off + 4).astype(np.int64)
    _expect(first[0] == 0 and first[-1] == arcs and bool(np.all(np.diff(first) >= 0)), f"{side}: bad first_out")
    recs = np.frombuffer(data, CH_ARC_DTYPE, arcs, off + 4 + (n + 1) * 4)
    _expect(bool(np.all(recs["other"] < n)), f"{side}: an arc leads to a node that does not exist")
    original = (recs["a"] & ORIGINAL) != 0
    edge = (recs["a"][original] & ~np.uint32(ORIGINAL)).astype(np.int64)
    _expect(bool(np.all(edge < e)), f"{side}: an arc is an edge that does not exist")
    owner = np.repeat(np.arange(n), np.diff(first))  # the node each arc is listed under
    return arcs, recs, original, owner, edge


def _arcs_match_edges(data, e, offs, fwd, bwd):
    """An original arc is its edge: same ends (forward n -> other, backward other -> n) and same weight."""
    edges = np.frombuffer(data, EDGE_DTYPE, e, offs["edges"])
    for name, (_, recs, original, owner, edge), (start, end) in (
            ("ch_forward", fwd, ("owner", "other")), ("ch_backward", bwd, ("other", "owner"))):
        ends = {"owner": owner[original], "other": recs["other"][original]}
        _expect(bool(np.all((edges["source"][edge] == ends[start]) & (edges["target"][edge] == ends[end]))),
                f"{name}: an original arc does not join the ends of its edge")
        _expect(bool(np.all(edges["weight"][edge] == recs["weight"][original])),
                f"{name}: an original arc does not weigh what its edge does")


def _shortcuts(fwd, bwd):
    """A shortcut u -> w is a backward arc a (u -> m, listed under m) followed by a forward arc b (m -> w, listed
    under m): both exist, meet at m, join u to w and add up to its weight. A forward shortcut is listed under u,
    a backward one under w."""
    fwd_arcs, fwd_recs, _, fwd_owner, _ = fwd
    bwd_arcs, bwd_recs, _, bwd_owner, _ = bwd
    for name, (_, recs, original, owner, _), forward in (("ch_forward", fwd, True), ("ch_backward", bwd, False)):
        s = recs[~original]
        a, b = s["a"].astype(np.int64), s["b"].astype(np.int64)
        _expect(bool(np.all((a < bwd_arcs) & (b < fwd_arcs))), f"{name}: a shortcut refers to a missing arc")
        u, w = (owner[~original], s["other"]) if forward else (s["other"], owner[~original])
        _expect(bool(np.all(bwd_owner[a] == fwd_owner[b])), f"{name}: the halves of a shortcut do not meet")
        _expect(bool(np.all((bwd_recs["other"][a] == u) & (fwd_recs["other"][b] == w))),
                f"{name}: a shortcut does not join the ends of its halves")
        _expect(bool(np.all(bwd_recs["weight"][a].astype(np.int64) + fwd_recs["weight"][b] == s["weight"])),
                f"{name}: a shortcut does not weigh the sum of its halves")


def _copies(data, n, offs, count):
    pairs = np.frombuffer(data, "<u4", 2 * count, offs["copies"]).reshape(-1, 2).astype(np.int64)
    if not count:
        return
    copy, original = pairs[:, 0], pairs[:, 1]
    _expect(bool(np.all(np.diff(copy) > 0)), "copies are not sorted")
    _expect(bool(np.all((copy < n) & (original < copy))), "a copy does not come after its original")
    _expect(not np.isin(original, copy).any(), "a copy's original is itself a copy")


def check_structure(data) -> list:
    """(check, problem or None) for each part of the file, stopping at the first that fails."""
    results = []

    def run(name, fn):
        try:
            value = fn()
            results.append((name, None))
            return value
        except Failed as err:
            results.append((name, str(err)))
            raise
        except (ValueError, IndexError, TypeError) as err:  # numpy reading past the end, etc.
            results.append((name, f"unreadable ({err})"))
            raise Failed(str(err)) from None

    try:
        version, n, e, h, offs, copy_count, end = run("header and section layout", lambda: _header(data))
        run("nodes and edges", lambda: _nodes_and_edges(data, n, e, h, offs))
        run("spatial grid", lambda: _grid(data, h, offs, e))
        fwd = run("contraction hierarchy, forward", lambda: _ch(data, n, e, offs, "ch_forward", offs["ch_backward"]))
        bwd = run("contraction hierarchy, backward", lambda: _ch(data, n, e, offs, "ch_backward", offs["copies"]))
        run("original arcs = edges", lambda: _arcs_match_edges(data, e, offs, fwd, bwd))
        run("shortcuts", lambda: _shortcuts(fwd, bwd))
        run("junction copies", lambda: _copies(data, n, offs, copy_count))
    except Failed:
        pass
    return results


def verify(path, routes=100, seed=1, log=print) -> bool:
    """Check the structure of a .gmap (file or directory of chunks), then route between `routes` random pairs with
    the hierarchy and with A* on the full graph: the costs must be equal. True if everything passed."""
    from .stats import sample_routes

    path = Path(path)
    data = join_chunks(path) if path.is_dir() else path.read_bytes()
    ok = True
    for name, problem in check_structure(data):
        log(f"  {'ok  ' if problem is None else 'FAIL'}  {name}" + (f": {problem}" if problem else ""))
        ok &= problem is None
    if not ok:
        return False
    if routes == 0:
        log("  skip  contraction hierarchy = A* (--routes 0)")
        return True
    r = sample_routes(Gmap(path), routes, seed, check=routes)
    same = r["astar_checked"] - r["astar_mismatches"]
    passed = r["astar_mismatches"] == 0 and r["astar_checked"] > 0
    log(f"  {'ok  ' if passed else 'FAIL'}  contraction hierarchy = A*: {same} of {r['astar_checked']} random routes "
        f"with the same cost ({r['unreachable']} pairs without a route)")
    return passed
