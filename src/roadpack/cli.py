"""Command line: roadpack list | download | build | inspect (info) | verify | benchmark (stats) | route."""
import argparse
import json
import sys
import time
from collections import Counter
from pathlib import Path

from . import __version__
from .format.spec import ROAD_CLASSES

def _mb(n):
    return f"{n / 1e6:,.1f} MB"  # decimal, like the README and download


def _point(text):
    try:
        lat, lon = (float(v) for v in text.split(","))
    except ValueError:
        raise argparse.ArgumentTypeError("expected lat,lon") from None
    return lat, lon


def _bbox(text):
    """"min_lat,min_lon,max_lat,max_lon" -> tuple of floats."""
    try:
        values = tuple(float(v) for v in text.split(","))
    except ValueError:
        values = ()
    if len(values) != 4 or values[0] >= values[2] or values[1] >= values[3]:
        raise argparse.ArgumentTypeError("expected min_lat,min_lon,max_lat,max_lon")
    return values


def _print_sections(sections, total, log=print):
    for name, size in sections.items():
        log(f"    {name:<12} {_mb(size):>10}  {size / total:6.1%}")


COORDINATE_OPTIONS = ("--bbox", "--from", "--to")
WHOLE_WORLD = (-90.0, -180.0, 90.0, 180.0)


def _join_coordinate_values(argv):
    """argparse takes "-12.1,-77.0" for an option: glue coordinates to their flag (--from=-12.1,-77.0)."""
    out, i = [], 0
    while i < len(argv):
        if argv[i] in COORDINATE_OPTIONS and i + 1 < len(argv):
            out.append(f"{argv[i]}={argv[i + 1]}")
            i += 2
        else:
            out.append(argv[i])
            i += 1
    return out


def cmd_list(args):
    from .geofabrik import load_index, search

    found = search(load_index(), args.filter or "")
    for r in sorted(found, key=lambda r: r.id):
        print(f"{r.id:<40} {r.name}")
    print(f"{len(found)} Geofabrik regions" + (f" matching {args.filter!r}" if args.filter else ""), file=sys.stderr)


def cmd_download(args):
    from .geofabrik import download, find, load_index

    download(find(load_index(), args.region), args.dir)


def _extract(source, data_dir, log=print):
    """(.osm.pbf path, default map name) for a file, or for a Geofabrik region: the newest extract of it already in
    data_dir (no network needed), else downloaded."""
    from . import geofabrik

    path = Path(source)
    if path.exists():
        name = geofabrik.DATED_NAME.sub("", path.name)
        return path, name.removesuffix(".pbf").removesuffix(".osm") or path.stem
    if source.endswith((".pbf", ".osm", ".bz2")):
        raise OSError(f"{source}: no such file")
    local = geofabrik.latest_local(source, data_dir)
    region = None
    if local is None:
        region = geofabrik.find(geofabrik.load_index(), source)
        local = geofabrik.latest_local(region.id, data_dir)
    if local is None:
        local = geofabrik.download(region, data_dir, log=log)
    else:
        log(f"Using {local} (data of {geofabrik.data_date(local)}; `roadpack download {region.id if region else source}` "
              "gets a newer one if Geofabrik has it)")
    return local, geofabrik.DATED_NAME.sub("", local.name)


def cmd_build(args):
    pbf, name = _extract(args.source, args.data_dir)
    output = args.output or Path("out") / f"{name}.gmap"
    chunk_dir = None if args.no_chunks else (args.chunk_dir or output.with_suffix(""))
    stats = _build(pbf, output, args, chunk_dir)
    if args.stats_json:
        args.stats_json.write_text(json.dumps(stats, indent=2) + "\n")


def _build(pbf, output, args, chunk_dir=None, log=print):
    """Build output from pbf with the --bbox, --profile and --no-restrictions of args, and print a summary."""
    from .osm import PROFILES
    from .pipeline import build

    output.parent.mkdir(parents=True, exist_ok=True)
    stats = build(pbf, args.bbox or WHOLE_WORLD, PROFILES[args.profile], output, chunk_dir,
                  restrictions=not args.no_restrictions, log=log)
    s = stats["sections"]
    log(f"\nWrote {output} ({_mb(s['total'])}) in {stats['total_seconds']:.0f} s")
    log(f"  OSM:   {stats['osm_ways']:,} drivable ways, {stats['osm_nodes']:,} nodes")
    log(f"  graph: {stats['nodes']:,} nodes ({stats['nodes'] / stats['osm_nodes']:.0%} of the OSM nodes), "
        f"{stats['edges']:,} directed edges")
    log(f"  shape: {stats['shape_points_kept']:,} of {stats['shape_points']:,} points between nodes kept")
    if stats.get("restrictions"):
        log(f"  turn restrictions: {stats['restrictions_applied']:,} of {stats['restrictions']:,} applied, "
            f"{stats['node_copies']:,} junction copies")
    log("  sections:")
    _print_sections({k: s[k] for k in ("nodes", "edges", "grid", "geometry", "names", "ch_forward", "ch_backward",
                                       "copies")}, s["total"], log)
    if chunk_dir is not None:
        log(f"  SD card: {chunk_dir}/ ({stats['chunks']} chunks) -> copy it to /maps/{chunk_dir.name}/")
    return stats


def _is_gmap(path):
    """A .gmap file or a directory of its SD card chunks, by content rather than by name."""
    from .format.spec import MAGIC

    if path.is_dir():
        return True
    with open(path, "rb") as f:
        return f.read(len(MAGIC)) == MAGIC


def cmd_inspect(args):
    path = Path(args.source)
    if path.exists() and _is_gmap(path):
        _inspect_gmap(path, args.json)
    elif path.suffix == ".gmap" and not path.exists():
        raise OSError(f"{path}: no such file")
    else:
        _inspect_osm(args)


def _inspect_osm(args):
    from .geofabrik import data_date
    from .osm import PROFILES
    from .pipeline import osm_header, summarize

    log = (lambda m: print(m, file=sys.stderr)) if args.json else print  # --json: only the JSON on stdout
    pbf, _ = _extract(args.source, args.data_dir, log)
    header = osm_header(pbf)
    s = summarize(pbf, args.bbox or WHOLE_WORLD, PROFILES[args.profile], not args.no_restrictions, log=log)
    date = header["data_timestamp"] or data_date(pbf) or None
    if args.json:
        print(json.dumps({"file": str(pbf), "size": pbf.stat().st_size, "data_date": date,
                          "extract_bounds": header["bounds"], "generator": header["generator"], **s}, indent=2))
        return
    est = s["gmap_bytes_estimate"]
    print(f"\n{pbf}: OSM extract, {_mb(pbf.stat().st_size)}" + (f", data of {date}" if date else ""))
    if header["bounds"]:
        print("  extract covers: " + ", ".join(f"{v:.4f}" for v in header["bounds"]))
    print(f"  {s['profile']}: {s['drivable_ways']:,} drivable ways, {s['osm_nodes']:,} OSM nodes, "
          f"{s['km']:,.0f} km of road ({s['oneway_km']:,.0f} km one-way)")
    for c, v in sorted(s["km_by_class"].items(), key=lambda kv: -kv[1]):
        print(f"    {c:<12} {v:>12,.0f} km  {v / s['km']:6.1%}")
    r = s["restrictions"]
    if r["restrictions"]:
        print(f"  turn restrictions: {r['restrictions_applied']:,} of {r['restrictions']:,} would apply "
              f"({r['restrictions_not_found']:,} outside the network, {r['restrictions_ambiguous']:,} ambiguous, "
              f"{r['restrictions_unsupported']:,} unsupported)")
    print(f"  graph: {s['nodes']:,} nodes, {s['edges']:,} directed edges")
    print(f"  .gmap: about {_mb(est['likely'])} ({_mb(est['low'])} to {_mb(est['high'])}): exact but for the "
          "contraction hierarchy, estimated from the benchmark regions")


def _inspect_gmap(path, as_json):
    from .format import Gmap

    g = Gmap(path)
    sections = g.section_sizes()
    total = len(g.data)
    classes = Counter(f & 0x0F for f in g.flags)
    km = sum(length for length, src in zip(g.length, g.source) if not g.is_copy(src)) / 1000  # copies: same road
    if as_json:
        print(json.dumps({
            "nodes": g.node_count, "edges": g.edge_count,
            "bounds": [g.min_lat, g.min_lon, g.max_lat, g.max_lon],
            "grid": {"cell_deg": g.cell, "cols": g.cols, "rows": g.rows, "non_empty": len(g.cell_ids)},
            "ch_arcs": {"forward": g.ch_fwd.arc_count, "backward": g.ch_bwd.arc_count},
            "directed_km": km, "sections": sections, "size": total, "version": g.version,
            "junction_copies": g.copy_count,
            "edges_by_class": {ROAD_CLASSES[c]: n for c, n in sorted(classes.items())},
        }, indent=2))
        return
    print(f"{path}: .gmap v{g.version}, {_mb(total)}")
    print(f"  {g.node_count:,} nodes, {g.edge_count:,} directed edges ({km:,.0f} km), "
          f"{total / g.node_count:.0f} bytes per node in total")
    print(f"  bounds: {g.min_lat:.4f},{g.min_lon:.4f} – {g.max_lat:.4f},{g.max_lon:.4f}")
    print(f"  grid: {g.cols} × {g.rows} cells of {g.cell:g}°, {len(g.cell_ids):,} non-empty")
    print(f"  contraction hierarchy: {g.ch_fwd.arc_count:,} forward + {g.ch_bwd.arc_count:,} backward arcs")
    if g.copy_count:
        print(f"  turn restrictions: {g.copy_count:,} junction copies")
    print("  sections:")
    _print_sections({k: v for k, v in sections.items() if k != "header"}, total)
    print("  edges by road class:")
    for c, n in sorted(classes.items()):
        print(f"    {ROAD_CLASSES[c]:<12} {n:>10,}  {n / g.edge_count:6.1%}")


def cmd_verify(args):
    from .verify import verify

    print(f"{args.gmap}:")
    if not verify(args.gmap, args.routes, args.seed):
        sys.exit(1)
    print("All checks passed.")


def cmd_benchmark(args):
    """Measure a .gmap; for an extract or a region, build its map first unless an up-to-date one is there."""
    from .format import Gmap
    from .stats import sample_routes

    source, built = Path(args.source), None
    log = (lambda m: print(m, file=sys.stderr)) if args.json else print
    if source.exists() and _is_gmap(source):
        gmap = source
    elif source.suffix == ".gmap":
        raise OSError(f"{source}: no such file")
    else:
        pbf, name = _extract(args.source, args.data_dir, log)
        gmap = args.output or Path("out") / f"{name}.gmap"
        custom = args.bbox or args.profile != "motorcycle" or args.no_restrictions
        if gmap.exists() and gmap.stat().st_mtime >= pbf.stat().st_mtime and not custom and not args.rebuild:
            log(f"Using {gmap} (newer than {pbf}; --rebuild to build it again)")
        else:
            built = _build(pbf, gmap, args, log=log)
    g = Gmap(gmap)
    r = sample_routes(g, args.routes, args.seed, args.check)
    if args.json:
        print(json.dumps({"map": str(gmap), "size": len(g.data), "nodes": g.node_count, "edges": g.edge_count,
                          **r, **({"build": built} if built else {})}, indent=2))
        if r["astar_mismatches"]:
            sys.exit(1)
        return
    if built:
        print()
    print(f"{gmap}: {g.node_count:,} nodes, {_mb(len(g.data))}")
    print(f"  {r['routes']} random routes ({r['unreachable']} pairs without a route)")
    rows = [("route length (km)", "route_km", "{:,.1f}"), ("nodes settled", "settled_nodes", "{:,}"),
            ("KB read by the query", "query_kb_read", "{:,.0f}"), ("KB read incl. geometry", "route_kb_read", "{:,.0f}"),
            ("Python time (ms)", "python_ms", "{:,.1f}")]
    print(f"    {'':<24}{'median':>10}{'p95':>10}{'max':>10}")
    for label, key, fmt in rows:
        v = r[key]
        cells = "".join(f"{fmt.format(v[q]):>10}" if v[q] is not None else f"{'-':>10}" for q in ("median", "p95", "max"))
        print(f"    {label:<24}{cells}")
    print(f"  pages of {r['page_size']} bytes; what a device reads with an empty cache")
    if r["astar_checked"]:
        verdict = "all the same cost" if not r["astar_mismatches"] else f"{r['astar_mismatches']} MISMATCHES"
        print(f"  A* on the full graph: {r['astar_checked']} routes, {verdict}, "
              f"{r['astar_settled_mean']:,.0f} nodes settled on average")
    if r["astar_mismatches"]:
        sys.exit(1)


def cmd_route(args):
    from .format import Gmap
    from .preview import format_distance
    from .routing import maneuvers, route_astar, route_ch

    g = Gmap(args.gmap)
    start, goal = g.nearest_node(*args.origin), g.nearest_node(*args.dest)
    stats = {}
    t = time.perf_counter()
    path, cost = route_ch(g, start, goal, stats)
    elapsed = time.perf_counter() - t
    if path is None:
        sys.exit("No route between those points.")
    if not path:
        sys.exit("Both points snap to the same node.")
    ms = maneuvers(g, path)

    total_m = sum(g.length[e] for e in path)
    print(f"Route: {format_distance(total_m)}, ~{cost / 600:.0f} min, {len(path)} edges, {len(ms)} maneuvers")
    print(f"  contraction hierarchy settled {stats['settled']:,} nodes in {elapsed * 1000:.0f} ms (Python)")
    if args.check:
        astar = {}
        t = time.perf_counter()
        _, ref_cost = route_astar(g, start, goal, astar)
        elapsed = time.perf_counter() - t
        verdict = "same cost" if ref_cost == cost else f"MISMATCH: {ref_cost} vs {cost}"
        print(f"  A* on the full graph settled {astar['settled']:,} nodes in {elapsed * 1000:.0f} ms: {verdict}")
    print()
    for prev, m in zip([None, *ms], ms):
        gap = m.at_m - prev.at_m if prev else 0
        print(f"  {m.at_m / 1000:6.2f} km  (+{format_distance(gap):>7})  {m.text()}")

    if args.images:
        from .preview import render
        count = render(g, path, ms, args.images)
        print(f"\n{count} images in {args.images}/")
    if args.check and ref_cost != cost:
        sys.exit(1)


def main(argv=None):
    from .osm import PROFILES

    parser = argparse.ArgumentParser(
        prog="roadpack",
        description="Compact OpenStreetMap road graphs for microcontrollers: build, inspect and test .gmap files.")
    parser.add_argument("--version", action="version", version=f"roadpack {__version__}")
    sub = parser.add_subparsers(dest="command", required=True, metavar="command")

    ls = sub.add_parser("list", help="regions that can be downloaded from Geofabrik",
                        description="Regions of https://download.geofabrik.de/: id and name.")
    ls.add_argument("filter", nargs="?", help="only regions whose id or name contains this text")
    ls.set_defaults(func=cmd_list)

    d = sub.add_parser("download", help="download a region's OSM extract from Geofabrik",
                       description="Download the current extract of a Geofabrik region under its dated name "
                                   "(e.g. colombia-261205.osm.pbf) and check its MD5. An interrupted download "
                                   "continues where it stopped; an extract already there is not downloaded again.")
    d.add_argument("region", help="Geofabrik id or name, e.g. colombia or us/california (see: roadpack list)")
    d.add_argument("-d", "--dir", type=Path, default=Path("data"), help="where to save it (default: data)")
    d.set_defaults(func=cmd_download)

    b = sub.add_parser("build", help="OSM extract -> .gmap (and SD card chunks)",
                       description="Build a .gmap from an OpenStreetMap extract: a file, or a Geofabrik region "
                                   "(the newest extract of it in --data-dir, downloaded if there is none).")
    b.add_argument("source", help="extract (.osm.pbf) or Geofabrik region, e.g. colombia or us/california")
    b.add_argument("-o", "--output", type=Path, help="output .gmap file (default: out/<region or file name>.gmap)")
    b.add_argument("--bbox", type=_bbox, metavar="MINLAT,MINLON,MAXLAT,MAXLON",
                   help="keep the roads that touch this rectangle (default: the whole extract)")
    b.add_argument("--data-dir", type=Path, default=Path("data"),
                   help="where Geofabrik extracts are looked for and downloaded (default: data)")
    b.add_argument("--profile", choices=sorted(PROFILES), default="motorcycle",
                   help="vehicle whose access and oneway rules apply (default: motorcycle)")
    b.add_argument("--chunk-dir", type=Path, help="where to write the SD card chunks (default: output without .gmap)")
    b.add_argument("--no-chunks", action="store_true", help="do not split the file into SD card chunks")
    b.add_argument("--no-restrictions", action="store_true", help="ignore OSM turn restrictions")
    b.add_argument("--stats-json", type=Path, metavar="FILE", help="also write the build statistics as JSON")
    b.set_defaults(func=cmd_build)

    i = sub.add_parser("inspect", aliases=["info"], help="what is inside a .gmap, or what an OSM extract would give",
                       description="For a .gmap (or a directory of its SD card chunks): counts, bounds and section "
                                   "sizes. For an OSM extract or a Geofabrik region: the date of the data, roads by "
                                   "class, turn restrictions, the graph and an estimate of the .gmap size, without "
                                   "building the contraction hierarchy.")
    i.add_argument("source", help=".gmap, directory of chunks, .osm.pbf or Geofabrik region")
    i.add_argument("--bbox", type=_bbox, metavar="MINLAT,MINLON,MAXLAT,MAXLON",
                   help="extract only: as in build (default: the whole extract)")
    i.add_argument("--profile", choices=sorted(PROFILES), default="motorcycle", help="extract only: as in build")
    i.add_argument("--no-restrictions", action="store_true", help="extract only: as in build")
    i.add_argument("--data-dir", type=Path, default=Path("data"), help="as in build (default: data)")
    i.add_argument("--json", action="store_true", help="machine-readable output")
    i.set_defaults(func=cmd_inspect)

    v = sub.add_parser("verify", help="check a .gmap: format, then hierarchy = A* (exit status 1 if not)",
                       description="Check every section of a .gmap against the format (bounds, offsets, edges, "
                                   "grid, geometry, names, hierarchy arcs and shortcuts, junction copies), then "
                                   "route between random pairs with the hierarchy and with A* on the full graph: "
                                   "the costs must be equal. Exit status 1 if anything fails, for CI or after "
                                   "copying a map to an SD card.")
    v.add_argument("gmap", type=Path, help=".gmap file or directory of SD card chunks")
    v.add_argument("--routes", type=int, default=100, help="random node pairs routed both ways (default: 100; 0: only the format, "
                                                       "fast even for a country)")
    v.add_argument("--seed", type=int, default=1)
    v.set_defaults(func=cmd_verify)

    st = sub.add_parser("benchmark", aliases=["stats"], help="cost of random routes: nodes settled and KB read",
                        description="Route between random pairs of nodes like a device would and report how many "
                                    "nodes the contraction hierarchy settles and how much of the file it reads. "
                                    "Given an extract or a Geofabrik region, build its map first (into "
                                    "out/<name>.gmap) unless an up-to-date one is there.")
    st.add_argument("source", help=".gmap, directory of chunks, .osm.pbf or Geofabrik region")
    st.add_argument("--routes", type=int, default=100, help="random node pairs (default: 100)")
    st.add_argument("--seed", type=int, default=1)
    st.add_argument("--check", type=int, default=0, metavar="N", help="also run A* on the first N routes")
    st.add_argument("--json", action="store_true", help="machine-readable output")
    st.add_argument("-o", "--output", type=Path, help="extract only: the map to build or reuse")
    st.add_argument("--rebuild", action="store_true", help="extract only: build even if the map is up to date")
    st.add_argument("--bbox", type=_bbox, metavar="MINLAT,MINLON,MAXLAT,MAXLON", help="extract only: as in build")
    st.add_argument("--profile", choices=sorted(PROFILES), default="motorcycle", help="extract only: as in build")
    st.add_argument("--no-restrictions", action="store_true", help="extract only: as in build")
    st.add_argument("--data-dir", type=Path, default=Path("data"), help="as in build (default: data)")
    st.set_defaults(func=cmd_benchmark)

    r = sub.add_parser("route", help="route between two points and print the maneuvers",
                       description="Route with the contraction hierarchy, like a device would.")
    r.add_argument("gmap", type=Path, help=".gmap file or directory of SD card chunks")
    r.add_argument("--from", dest="origin", required=True, type=_point, metavar="LAT,LON")
    r.add_argument("--to", dest="dest", required=True, type=_point, metavar="LAT,LON")
    r.add_argument("--check", action="store_true", help="also run A* on the full graph and compare the cost")
    r.add_argument("--images", type=Path, metavar="DIR", help="render the route and each maneuver screen as PNG")
    r.set_defaults(func=cmd_route)

    args = parser.parse_args(_join_coordinate_values(sys.argv[1:] if argv is None else argv))
    try:
        args.func(args)
    except (OSError, ValueError, RuntimeError) as e:
        sys.exit(f"roadpack: {e}")


if __name__ == "__main__":
    main()
