# Changelog

## Unreleased (0.2.0)

**Breaking:** `roadpack build --region` is gone. The three named boxes (Bogotá, Cundinamarca, Colombia) were specific
to the project roadpack was built for; use `--bbox` instead, e.g. `--bbox 4.45,-74.25,4.84,-73.98` for Bogotá (the
same box, the same map byte for byte).

- `roadpack list [filter]`: the regions Geofabrik offers.
- `roadpack download <region>`: the current extract of a region, saved under the date of its data
  (`data/colombia-261205.osm.pbf`). Resumes an interrupted download, checks the MD5, does nothing if the extract is
  already there.
- `roadpack build <region>`: a Geofabrik region as well as a file. Uses the newest extract of the region in `data/`
  (no network) and downloads one only if there is none. `-o` is optional: `out/<region or file name>.gmap`.
- `roadpack inspect` (`info` is now its alias): on a `.gmap` as before; on an extract or a Geofabrik region, the
  date of the data, km of road by class, turn restrictions, the graph and the size of the `.gmap`, exact except for
  the contraction hierarchy, which is estimated. It takes `--bbox`, `--profile` and `--no-restrictions` like `build`.
- `roadpack verify <map>`: every section of a `.gmap` (or its SD card chunks) against the format, including each
  contraction hierarchy arc against its edge or its two halves, then the hierarchy against A* on random routes.
  Exit status 1 if anything fails: for CI, or for a map copied to an SD card.
- `roadpack benchmark` (`stats` is now its alias) also takes an extract or a Geofabrik region, and builds the map
  first unless an up-to-date one is in `out/` (`--rebuild` to force it).
- Sizes are printed in decimal MB everywhere (`info` and `build` used MiB and called them MB).
- The `.gmap` output is unchanged: a regression test pins the bytes of four small maps.
- Requires Pillow 10.1 or newer (`route --images`).

## 0.1.0 (2026-11-02)

First release on PyPI: `build`, `info`, `stats` and `route`; the `.gmap` v3 format with turn restrictions
([FORMAT.md](FORMAT.md); v3 readers also read v2 files); the C99 reader and router in `reader/`.
