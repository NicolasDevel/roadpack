"""The roadpack command, end to end."""
import json
import re

import pytest

from roadpack.cli import main

from conftest import TOWN_BBOX

BBOX = ",".join(str(v) for v in TOWN_BBOX)


@pytest.fixture(scope="module")
def built(town, tmp_path_factory):
    out = tmp_path_factory.mktemp("cli") / "town.gmap"
    main(["build", str(town.osm), "--bbox", BBOX, "-o", str(out), "--stats-json", str(out.with_suffix(".json"))])
    return out


def test_build_writes_the_map_chunks_and_stats(built):
    assert built.exists()
    assert sorted(p.name for p in built.with_suffix("").glob("*.bin")) == ["0000.bin"]
    stats = json.loads(built.with_suffix(".json").read_text())
    assert stats["sections"]["total"] == built.stat().st_size


def test_build_chunk_dir(town, tmp_path):
    main(["build", str(town.osm), "--bbox", BBOX, "-o", str(tmp_path / "m.gmap"), "--chunk-dir", str(tmp_path / "sd")])
    assert [p.name for p in (tmp_path / "sd").iterdir()] == ["0000.bin"] and not (tmp_path / "m").exists()


def test_build_summary(town, tmp_path, capsys):
    main(["build", str(town.osm), "--bbox", BBOX, "-o", str(tmp_path / "m.gmap"), "--no-chunks",
          "--profile", "car"])
    out = capsys.readouterr().out
    assert "profile car" in out and "directed edges" in out and "ch_forward" in out
    assert not (tmp_path / "m").exists()


def test_info_json(built, capsys):
    from roadpack.format import Gmap
    main(["info", str(built), "--json"])
    info = json.loads(capsys.readouterr().out)
    assert info["size"] == built.stat().st_size
    g = Gmap(built)
    assert (info["nodes"], info["edges"], info["version"]) == (g.node_count, g.edge_count, 3)
    assert sum(info["sections"].values()) == info["size"]
    assert set(info["edges_by_class"]) <= {"trunk", "primary", "secondary", "residential"}


def test_info_reads_a_chunk_directory(built, capsys):
    main(["info", str(built.with_suffix(""))])
    assert "nodes" in capsys.readouterr().out


def test_inspect_tells_a_gmap_by_its_content(built, tmp_path, capsys):
    renamed = tmp_path / "map.bin"
    renamed.write_bytes(built.read_bytes())
    main(["inspect", str(renamed), "--json"])
    assert json.loads(capsys.readouterr().out)["size"] == built.stat().st_size
    with pytest.raises(SystemExit, match="nothing.gmap: no such file"):
        main(["inspect", str(tmp_path / "nothing.gmap")])


def test_inspect_an_extract_matches_its_build(town, built, capsys):
    """Everything inspect says about an extract is what build makes of it, but for the hierarchy's size."""
    from roadpack.format import Gmap
    from roadpack.pipeline import CH_BYTES_PER_EDGE
    main(["inspect", str(town.osm), "--bbox", BBOX, "--json"])
    s = json.loads(capsys.readouterr().out)
    g = Gmap(built)
    stats = json.loads(built.with_suffix(".json").read_text())
    assert (s["nodes"], s["edges"]) == (g.node_count, g.edge_count)
    assert (s["drivable_ways"], s["osm_nodes"]) == (stats["osm_ways"], stats["osm_nodes"])
    assert s["bounds"] == pytest.approx([g.min_lat, g.min_lon, g.max_lat, g.max_lon], abs=1e-6)
    assert s["size"] == town.osm.stat().st_size
    real = g.section_sizes()
    for name, size in s["sections_without_ch"].items():
        assert size == real[name] or name == "names" and 0 <= real[name] - size < 4  # names: then padding to 4
    km = sum(g.length[e] for e in range(g.edge_count)) / 1000  # every direction: two-way roads count twice
    assert s["km"] * 2 - s["oneway_km"] == pytest.approx(km, rel=0.01)
    assert sum(s["km_by_class"].values()) == pytest.approx(s["km"])
    # The estimate is the built file to the byte, except for the hierarchy (estimated per edge).
    est = s["gmap_bytes_estimate"]
    not_ch = len(g.data) - real["ch_forward"] - real["ch_backward"]
    for key, per_edge in zip(("low", "likely", "high"), CH_BYTES_PER_EDGE):
        assert est[key] - int(g.edge_count * per_edge) == not_ch
    assert s["data_date"] is None and s["file"] == str(town.osm)


def test_inspect_text(town, capsys):
    main(["inspect", str(town.osm), "--bbox", BBOX, "--profile", "car"])
    out = capsys.readouterr().out
    assert "car: " in out and "km of road" in out and "graph:" in out and "exact but for the contraction" in out
    assert re.search(r"\n    residential +[\d,]+ km +[\d.]+%", out)  # one row per road class


def test_sizes_are_decimal_mb():
    from roadpack.cli import _mb
    assert _mb(255_763_092) == "255.8 MB"  # in MiB it would be 243.9


def test_route_check_and_images(town, built, tmp_path, capsys):
    a, d = town.points["A"], town.points["north_exit"]
    main(["route", str(built), "--from", f"{a[0]},{a[1]}", "--to", f"{d[0]},{d[1]}", "--check",
          "--images", str(tmp_path / "img")])
    out = capsys.readouterr().out
    assert "same cost" in out and "3rd exit" in out and "You have arrived" in out
    assert (tmp_path / "img" / "route.png").exists()
    assert len(list((tmp_path / "img").glob("screen_*.png"))) >= 2


@pytest.mark.parametrize("argv, message", [
    (["info", "missing.gmap"], "roadpack: "),
    (["route", "{map}", "--from", "0,0", "--to", "4.6,-74.1"], "no roads near"),
])
def test_errors_are_short_messages(built, argv, message):
    with pytest.raises(SystemExit) as exc:
        main([a.replace("{map}", str(built)) for a in argv])
    assert message in str(exc.value)


def test_empty_area(town, tmp_path):
    with pytest.raises(SystemExit) as exc:
        main(["build", str(town.osm), "--bbox", "-1,-1,-0.9,-0.9", "-o", str(tmp_path / "x.gmap")])
    assert "no drivable roads" in str(exc.value)


def test_southern_and_western_coordinates_parse(tmp_path):
    # Values starting with "-" must not be taken for options (Lima, Santiago, Buenos Aires...).
    with pytest.raises(SystemExit) as exc:
        main(["route", str(tmp_path / "none.gmap"), "--from", "-12.05,-77.04", "--to", "-12.1,-77.0"])
    assert "roadpack: " in str(exc.value)  # got as far as opening the file


@pytest.mark.parametrize("argv", [
    ["build", "x.pbf", "-o", "x.gmap", "--bbox", "1,2,3"],               # bad bbox
    ["build", "x.pbf", "-o", "x.gmap", "--bbox", "5,0,4,1"],             # min lat > max lat
    ["build", "x.pbf", "-o", "x.gmap", "--bbox", "0,5,1,4"],             # min lon > max lon
    ["build", "x.pbf", "-o", "x.gmap", "--region", "bogota"],            # removed in 0.2.0: use --bbox
    ["route", "x.gmap", "--from", "4.6", "--to", "4.6,-74"],
])
def test_bad_arguments(argv):
    with pytest.raises(SystemExit) as exc:
        main(argv)
    assert exc.value.code == 2


def test_build_whole_extract_by_default(town, tmp_path):
    from roadpack.format import Gmap
    main(["build", str(town.osm), "-o", str(tmp_path / "all.gmap"), "--no-chunks"])
    g = Gmap(tmp_path / "all.gmap")
    assert "Far away" in {g.name(e) for e in range(g.edge_count)}  # outside TOWN_BBOX, inside the file


def test_stats(built, capsys):
    main(["stats", str(built), "--routes", "30", "--check", "10", "--json"])
    r = json.loads(capsys.readouterr().out)
    assert r["routes"] + r["unreachable"] <= 30 and r["routes"] > 0
    assert r["astar_checked"] == 10 and r["astar_mismatches"] == 0
    assert 0 < r["query_kb_read"]["median"] <= r["route_kb_read"]["median"]
    main(["stats", str(built), "--routes", "10"])
    assert "nodes settled" in capsys.readouterr().out


def test_version(capsys):
    with pytest.raises(SystemExit):
        main(["--version"])
    assert capsys.readouterr().out.startswith("roadpack ")


def test_inspect_counts_turn_restrictions_like_build(tmp_path, capsys):
    from roadpack.format import Gmap
    from test_golden import GRID_BBOX, _restricted_grid
    osm = _restricted_grid(tmp_path)
    bbox = ",".join(map(str, GRID_BBOX))
    main(["build", str(osm), "--bbox", bbox, "-o", str(tmp_path / "g.gmap"), "--no-chunks"])
    capsys.readouterr()
    main(["inspect", str(osm), "--bbox", bbox, "--json"])
    s = json.loads(capsys.readouterr().out)
    g = Gmap(tmp_path / "g.gmap")
    assert s["restrictions"]["restrictions_applied"] == 4 and s["restrictions"]["node_copies"] == g.copy_count > 0
    assert (s["nodes"], s["edges"]) == (g.node_count, g.edge_count)
    assert s["sections_without_ch"]["copies"] == g.section_sizes()["copies"]
    main(["inspect", str(osm), "--bbox", bbox])
    assert "turn restrictions: 4 of 4 would apply" in capsys.readouterr().out

    main(["build", str(osm), "--bbox", bbox, "-o", str(tmp_path / "plain.gmap"), "--no-chunks", "--no-restrictions"])
    capsys.readouterr()
    main(["inspect", str(osm), "--bbox", bbox, "--no-restrictions", "--json"])
    s = json.loads(capsys.readouterr().out)
    plain = Gmap(tmp_path / "plain.gmap")
    assert s["restrictions"]["restrictions_applied"] == s["restrictions"]["node_copies"] == 0
    assert (s["nodes"], s["edges"]) == (plain.node_count, plain.edge_count) != (g.node_count, g.edge_count)
