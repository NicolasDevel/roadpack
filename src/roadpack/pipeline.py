"""The whole pipeline: OSM extract -> drivable ways -> compact graph -> contraction hierarchy -> .gmap file."""
import time
from pathlib import Path

import numpy as np

from .ch import build_graph_ch
from .format import CHUNK_SIZE, write_chunks, write_gmap
from .graph import CELL_DEG, SIMPLIFY_TOLERANCE_M, build_graph, split_restricted_nodes
from .osm import Profile, load_roads


def _log(message):
    print(message, flush=True)


def build(pbf: Path, bbox, profile: Profile, out: Path, chunk_dir: Path | None = None, chunk_size=CHUNK_SIZE,
          cell_deg=CELL_DEG, simplify_tolerance_m=SIMPLIFY_TOLERANCE_M, restrictions=True, log=_log) -> dict:
    """Build out (a .gmap) from pbf, and split it into chunk_dir if given. Returns the build statistics."""
    t0 = time.time()
    log(f"Reading {pbf} (bbox {', '.join(f'{v:g}' for v in bbox)}, profile {profile.name}) ...")
    network = load_roads(pbf, bbox, profile, restrictions)
    t_load = time.time() - t0
    log(f"  {network.way_count:,} drivable ways, {network.node_count:,} OSM nodes ({t_load:.0f} s)")

    graph = build_graph(network, cell_deg, simplify_tolerance_m)
    graph = split_restricted_nodes(graph, network.way_ids, network.restrictions)
    del network
    log(f"  graph: {graph.node_count:,} nodes, {graph.edge_count:,} edges ({graph.stats['graph_seconds']:.0f} s); "
        "contracting ...")
    st = graph.stats
    if st["restrictions"]:
        log(f"  turn restrictions: {st['restrictions_applied']:,} of {st['restrictions']:,} applied "
            f"({st['restrictions_not_found']:,} outside the network, {st['restrictions_ambiguous']:,} ambiguous, "
            f"{st['restrictions_unsupported']:,} unsupported); {st['node_copies']:,} junction copies, "
            f"{st['edge_copies']:,} extra edges")

    t_ch = time.time()
    ch = build_graph_ch(graph, log)
    t_ch = time.time() - t_ch
    log(f"  contraction hierarchy: {ch.forward_arcs:,} forward + {ch.backward_arcs:,} backward arcs ({t_ch:.0f} s)")

    sections = write_gmap(graph, ch, out)
    stats = {
        **graph.stats,
        "nodes": graph.node_count,
        "edges": graph.edge_count,
        "ch_forward_arcs": ch.forward_arcs,
        "ch_backward_arcs": ch.backward_arcs,
        "sections": sections,
        "load_seconds": t_load,
        "ch_seconds": t_ch,
    }
    if chunk_dir is not None:
        stats["chunks"] = write_chunks(out, chunk_dir, chunk_size)
    stats["total_seconds"] = time.time() - t0
    return stats


# Bytes of contraction hierarchy (both sections) per directed edge across the 22 benchmark regions: lowest, median,
# highest. Everything else in a .gmap is computed exactly from the graph.
CH_BYTES_PER_EDGE = (29.4, 32.9, 41.2)


def osm_header(pbf: Path) -> dict:
    """What the extract says about itself: the date of its data, the box it covers and what wrote it."""
    import osmium

    reader = osmium.io.Reader(str(pbf), osmium.osm.osm_entity_bits.NOTHING)
    try:
        h = reader.header()
        box = h.box()
        bounds = None
        if box.valid():
            bounds = [box.bottom_left.lat, box.bottom_left.lon, box.top_right.lat, box.top_right.lon]
        return {"data_timestamp": h.get("osmosis_replication_timestamp") or None, "bounds": bounds,
                "generator": h.get("generator") or None}
    finally:
        reader.close()


def summarize(pbf: Path, bbox, profile: Profile, restrictions=True, cell_deg=CELL_DEG,
              simplify_tolerance_m=SIMPLIFY_TOLERANCE_M, log=_log) -> dict:
    """What a build of pbf would contain, without the contraction hierarchy: roads by class, turn restrictions,
    the graph, and the size of the .gmap (exact but for the hierarchy, which is estimated from the edges)."""
    import os
    from types import SimpleNamespace

    from .format.spec import ROAD_CLASSES

    t0 = time.time()
    log(f"Reading {pbf} (bbox {', '.join(f'{v:g}' for v in bbox)}, profile {profile.name}) ...")
    network = load_roads(pbf, bbox, profile, restrictions)
    graph = build_graph(network, cell_deg, simplify_tolerance_m)  # ValueError if there are no drivable roads
    graph = split_restricted_nodes(graph, network.way_ids, network.restrictions)

    # Each segment (a piece of road between two junctions) once, whatever its directions.
    segments, first = np.unique(graph.segment, return_index=True)
    road_class = graph.flags[first] & 0x0F
    km = np.bincount(road_class, weights=graph.seg_length[segments], minlength=len(ROAD_CLASSES)) / 1000
    oneway_km = graph.seg_length[segments][np.bincount(graph.segment)[segments] == 1].sum() / 1000
    # The writer itself, with an empty hierarchy and nowhere to write, gives the exact size of every other section.
    sections = write_gmap(graph, SimpleNamespace(forward=b"", backward=b""), Path(os.devnull))
    low, mid, high = (sections["total"] + graph.edge_count * b for b in CH_BYTES_PER_EDGE)  # total: alignment too
    st = graph.stats
    return {
        "profile": profile.name,
        "drivable_ways": network.way_count,
        "osm_nodes": network.node_count,
        "km": float(km.sum()),
        "oneway_km": float(oneway_km),
        "km_by_class": {ROAD_CLASSES[c]: float(v) for c, v in enumerate(km) if v},
        "restrictions": {k: st[k] for k in ("restrictions", "restrictions_applied", "restrictions_not_found",
                                            "restrictions_ambiguous", "restrictions_unsupported", "node_copies")},
        "nodes": graph.node_count,
        "edges": graph.edge_count,
        "bounds": list(graph.bounds),
        "gmap_bytes_estimate": {"low": int(low), "likely": int(mid), "high": int(high)},
        "sections_without_ch": {k: v for k, v in sections.items() if not k.startswith("ch_") and k != "total"
                                and k not in ("unique_names", "grid_cells")},
        "seconds": time.time() - t0,
    }
