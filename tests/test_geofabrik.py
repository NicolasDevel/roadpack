"""Geofabrik index and downloads, against a local server that behaves like download.geofabrik.de (no network)."""
import calendar
import hashlib
import http.client
import json
import os
import shutil
import ssl
import threading
import time
import urllib.error
import urllib.request
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from roadpack import geofabrik
from roadpack.cli import main

EXTRACT = bytes(range(256)) * 4000  # 1 MB, so a download takes several blocks
DATED = "/south-america/colombia/colombia-261205.osm.pbf"
LATEST = "/south-america/colombia/colombia-latest.osm.pbf"


def _index(base):
    def region(id_, name, parent, path):
        return {"properties": {"id": id_, "name": name, "parent": parent, "urls": {"pbf": base + path}}}
    return {"features": [
        region("south-america", "South America", None, "/south-america-latest.osm.pbf"),
        region("colombia", "Colombia", "south-america", LATEST),
        region("georgia", "Georgia", "europe", "/europe/georgia-latest.osm.pbf"),
        region("us/georgia", "Georgia", "us", "/north-america/us/georgia-latest.osm.pbf"),
        region("us/california", "California State", "us", "/north-america/us/california-latest.osm.pbf"),
        region("a/springfield", "Springfield", "a", "/a/springfield-latest.osm.pbf"),
        region("b/springfield", "Springfield", "b", "/b/springfield-latest.osm.pbf"),
        {"properties": {"id": "no-pbf", "name": "No extract", "urls": {}}},
    ]}


class Geofabrik(BaseHTTPRequestHandler):
    """-latest redirects to the dated file, which honors Range; the .md5 sits next to it."""
    server_version = "fake-geofabrik"

    def log_message(self, *args):
        pass

    def do_GET(self):
        try:
            self._get()
        except (BrokenPipeError, ConnectionResetError):  # the client hung up (e.g. after the 1-byte probe)
            pass

    def _get(self):
        s = self.server
        s.requests.append((self.path, self.headers.get("Range")))
        if self.path == "/index.json":
            return self._send(200, json.dumps(_index(s.base)).encode())
        if self.path == "/broken.json":  # e.g. an error page served with 200
            return self._send(200, b"<html>maintenance</html>")
        if self.path == LATEST:
            self.send_response(307)
            self.send_header("Location", s.base + DATED)
            self.send_header("Content-Length", "0")
            return self.end_headers()
        if self.path == DATED + ".md5":
            return self._send(200, f"{s.md5}  colombia-261205.osm.pbf\n".encode())
        if self.path != DATED:
            return self._send(404, b"")
        start, end = 0, len(EXTRACT) - 1
        if (rng := self.headers.get("Range")) and s.ignore_range and rng != "bytes=0-0":
            rng = None  # a server that sends the whole file to a resume
        if rng:
            a, b = rng.removeprefix("bytes=").split("-")
            start, end = int(a), int(b) if b else end
        body = EXTRACT[start:end + 1]
        self.send_response(206 if rng else 200)
        if rng:
            self.send_header("Content-Range", f"bytes {start}-{end}/{len(EXTRACT)}")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Last-Modified", formatdate(calendar.timegm((2026, 12, 6, 1, 15, 0)), usegmt=True))
        self.end_headers()
        if s.cut_after is not None and len(body) > s.cut_after:  # promise everything, send part, hang up
            self.wfile.write(body[:s.cut_after])
            s.cut_after = None
            self.close_connection = True
            return
        if s.stall_after is not None and len(body) > s.stall_after:  # send part, then nothing
            self.wfile.write(body[:s.stall_after])
            self.wfile.flush()
            s.stall_after = None
            time.sleep(1)
            self.close_connection = True
            return
        self.wfile.write(body)

    def _send(self, code, body):
        self.send_response(code)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture
def server():
    s = ThreadingHTTPServer(("127.0.0.1", 0), Geofabrik)
    s.base = f"http://127.0.0.1:{s.server_address[1]}"
    s.requests, s.cut_after, s.stall_after, s.md5 = [], None, None, hashlib.md5(EXTRACT).hexdigest()
    s.ignore_range = False
    threading.Thread(target=s.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    yield s
    s.shutdown()
    s.server_close()


@pytest.fixture
def index(server, tmp_path, monkeypatch):
    """The fake index, cached in tmp_path; the CLI uses it too."""
    cache = tmp_path / "cache" / "index.json"
    monkeypatch.setattr(geofabrik, "INDEX_URL", server.base + "/index.json")
    monkeypatch.setattr(geofabrik, "_cache_file", lambda: cache)
    return geofabrik.load_index()


def _downloads(server):
    """Requests for the extract itself, other than the 1-byte probe."""
    return [rng for path, rng in server.requests if path == DATED and rng != "bytes=0-0"]


def test_index_skips_regions_without_an_extract(index):
    assert [r.id for r in index] == ["south-america", "colombia", "georgia", "us/georgia", "us/california",
                                     "a/springfield", "b/springfield"]
    assert index[1].parent == "south-america"


def test_index_is_cached_for_a_day(server, index):
    geofabrik.load_index()
    assert [p for p, _ in server.requests].count("/index.json") == 1


def test_stale_index_is_used_when_geofabrik_is_down(server, index, tmp_path, monkeypatch, capsys):
    cache = tmp_path / "cache" / "index.json"
    old = time.time() - 2 * geofabrik.INDEX_MAX_AGE
    os.utime(cache, (old, old))
    monkeypatch.setattr(geofabrik, "INDEX_URL", server.base + "/gone.json")
    assert len(geofabrik.load_index()) == 7
    assert "cannot refresh the Geofabrik index" in capsys.readouterr().err
    cache.unlink()
    with pytest.raises(OSError, match="cannot fetch the Geofabrik index"):
        geofabrik.load_index()


def test_find(index, capsys):
    assert geofabrik.find(index, "colombia").id == "colombia"
    assert geofabrik.find(index, "COLOMBIA").id == "colombia"
    assert geofabrik.find(index, "South America").id == "south-america"  # by name
    assert geofabrik.find(index, "california").id == "us/california"  # by the end of the id (its name differs)
    assert geofabrik.find(index, "us/georgia").name == "Georgia"
    assert capsys.readouterr().err == ""
    assert geofabrik.find(index, "georgia").id == "georgia"  # an exact id wins, with a note
    assert "georgia is Georgia; there is also us/georgia" in capsys.readouterr().err
    with pytest.raises(ValueError, match="ambiguous: use one of a/springfield, b/springfield"):
        geofabrik.find(index, "springfield")
    with pytest.raises(ValueError, match="did you mean colombia"):
        geofabrik.find(index, "colmbia")
    with pytest.raises(ValueError, match="no Geofabrik region 'zzz' \\(see"):
        geofabrik.find(index, "zzz")


def test_list_command(index, capsys):
    main(["list", "geo"])
    out, err = capsys.readouterr()
    assert out.split() == ["georgia", "Georgia", "us/georgia", "Georgia"]
    assert "2 Geofabrik regions matching 'geo'" in err


def test_resolve_follows_latest_to_the_dated_file(server, index):
    extract = geofabrik.resolve(index[1].pbf)
    assert extract.filename == "colombia-261205.osm.pbf" and extract.url == server.base + DATED
    assert extract.size == len(EXTRACT) and extract.date == "2026-12-05"  # from the name, not Last-Modified


def test_download(server, index, tmp_path):
    path = geofabrik.download(index[1], tmp_path / "data", log=lambda _: None)
    assert path == tmp_path / "data" / "colombia-261205.osm.pbf"
    assert path.read_bytes() == EXTRACT
    assert path.with_name(path.name + ".md5").read_text().split() == [server.md5, path.name]
    assert not path.with_name(path.name + ".part").exists()


def test_download_twice_does_not_download_again(server, index, tmp_path):
    geofabrik.download(index[1], tmp_path, log=lambda _: None)
    lines = []
    geofabrik.download(index[1], tmp_path, log=lines.append)
    assert len(_downloads(server)) == 1
    assert "up to date" in lines[0] and "data of 2026-12-05" in lines[0]


def test_interrupted_download_continues(server, index, tmp_path):
    server.cut_after = 300_000
    with pytest.raises(OSError, match="run the same command again"):
        geofabrik.download(index[1], tmp_path, log=lambda _: None)
    part = tmp_path / "colombia-261205.osm.pbf.part"
    assert part.stat().st_size == 300_000
    lines = []
    path = geofabrik.download(index[1], tmp_path, log=lines.append)
    assert path.read_bytes() == EXTRACT
    assert _downloads(server) == [None, "bytes=300000-"]
    assert "resuming at 0.3 MB" in lines[0]


def test_wrong_md5_deletes_the_download(server, index, tmp_path):
    server.md5 = "0" * 32
    with pytest.raises(OSError, match="does not match"):
        geofabrik.download(index[1], tmp_path / "data", log=lambda _: None)
    assert list((tmp_path / "data").iterdir()) == []


def test_download_command(server, index, tmp_path, capsys):
    main(["download", "colombia", "-d", str(tmp_path)])
    assert (tmp_path / "colombia-261205.osm.pbf").read_bytes() == EXTRACT
    assert "Downloading Colombia (colombia): 1.0 MB, data of 2026-12-05" in capsys.readouterr().out
    with pytest.raises(SystemExit, match="ambiguous"):
        main(["download", "springfield", "-d", str(tmp_path)])


def test_stalled_download_keeps_the_part(server, index, tmp_path, monkeypatch):
    monkeypatch.setattr(geofabrik, "TIMEOUT", 0.3)
    server.stall_after = 300_000
    with pytest.raises(OSError, match=r"download of colombia interrupted \(.*timed out.*\); run the same command"):
        geofabrik.download(index[1], tmp_path, log=lambda _: None)
    assert (tmp_path / "colombia-261205.osm.pbf.part").stat().st_size == 300_000
    assert geofabrik.download(index[1], tmp_path, log=lambda _: None).read_bytes() == EXTRACT


@pytest.mark.parametrize("error", [ConnectionResetError(54, "Connection reset by peer"), TimeoutError("timed out"),
                                   urllib.error.URLError("network is unreachable"), ssl.SSLError("bad record")])
def test_network_errors_say_run_again(error, server, index, tmp_path, monkeypatch):
    read = http.client.HTTPResponse.read1

    def failing(self, *args):
        if getattr(self, "url", "").endswith(DATED):  # the extract, not the .md5
            failing.calls += 1
            if failing.calls == 2:
                raise error
        return read(self, *args)
    failing.calls = 0
    monkeypatch.setattr(http.client.HTTPResponse, "read1", failing)
    with pytest.raises(OSError, match="download of colombia interrupted .*run the same command again"):
        geofabrik.download(index[1], tmp_path, log=lambda _: None)
    assert 0 < (tmp_path / "colombia-261205.osm.pbf.part").stat().st_size < len(EXTRACT)


def test_disk_errors_are_not_called_interruptions(server, index, tmp_path, monkeypatch):
    def full(*args):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(geofabrik.shutil, "disk_usage", lambda _: shutil._ntuple_diskusage(1, 0, 1 << 40))
    real_open = open

    def opener(path, mode="r", *args, **kwargs):
        f = real_open(path, mode, *args, **kwargs)
        if str(path).endswith(".part"):
            f.write = full
        return f
    monkeypatch.setattr("builtins.open", opener)
    with pytest.raises(OSError, match="No space left") as e:
        geofabrik.download(index[1], tmp_path, log=lambda _: None)
    assert "interrupted" not in str(e.value)


def test_missing_certificates_say_what_to_do(index, monkeypatch):
    def no_certificates(self, request, *args, **kwargs):
        raise urllib.error.URLError(ssl.SSLCertVerificationError(1, "certificate verify failed"))
    monkeypatch.setattr(urllib.request.OpenerDirector, "open", no_certificates)
    for call in (lambda: geofabrik.resolve("https://download.geofabrik.de/x-latest.osm.pbf"),
                 lambda: geofabrik._expected_md5("https://download.geofabrik.de/x-261205.osm.pbf")):
        with pytest.raises(OSError, match="cannot verify the certificate of download.geofabrik.de") as e:
            call()
        assert "Install Certificates.command" in str(e.value) and "SSL_CERT_FILE" in str(e.value)


def test_unfinished_downloads_of_older_extracts_are_deleted(server, index, tmp_path):
    for name in ("colombia-261027.osm.pbf.part", "colombia-extra-261027.osm.pbf.part", "andorra-261027.osm.pbf.part",
                 "colombia-261027.osm.pbf"):
        (tmp_path / name).write_bytes(b"old")
    lines = []
    geofabrik.download(index[1], tmp_path, log=lines.append)
    assert sorted(p.name for p in tmp_path.iterdir() if p.name != "cache") == [
        "andorra-261027.osm.pbf.part", "colombia-261027.osm.pbf", "colombia-261205.osm.pbf",
        "colombia-261205.osm.pbf.md5", "colombia-extra-261027.osm.pbf.part"]
    assert lines[0] == "Deleting colombia-261027.osm.pbf.part: an unfinished download of an older extract"


def test_damaged_file_is_downloaded_again(server, index, tmp_path):
    path = geofabrik.download(index[1], tmp_path, log=lambda _: None)
    path.write_bytes(b"x" * len(EXTRACT))  # same size, other bytes
    lines = []
    geofabrik.download(index[1], tmp_path, log=lines.append)
    assert path.read_bytes() == EXTRACT and len(_downloads(server)) == 2
    assert lines[0].startswith("Downloading")


def test_resume_when_the_server_ignores_the_range(server, index, tmp_path):
    (tmp_path / "colombia-261205.osm.pbf.part").write_bytes(EXTRACT[:300_000])
    server.ignore_range = True
    path = geofabrik.download(index[1], tmp_path, log=lambda _: None)
    assert path.read_bytes() == EXTRACT  # started over: nothing appended twice
    assert _downloads(server) == ["bytes=300000-"]


def test_redirect_to_http_stays_on_https(monkeypatch):
    asked = []

    class Answer:
        headers = {"Content-Range": "bytes 0-0/1000", "Last-Modified": "Sat, 05 Dec 2026 23:15:39 GMT"}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

    def fake_open(url, headers=None, follow=True):
        asked.append(url)
        if url.endswith("-latest.osm.pbf"):
            raise urllib.error.HTTPError(url, 307, "Temporary Redirect",
                                         {"Location": "http://download.geofabrik.de/sa/x-261205.osm.pbf"}, None)
        return Answer()
    monkeypatch.setattr(geofabrik, "_open", fake_open)
    extract = geofabrik.resolve("https://download.geofabrik.de/sa/x-latest.osm.pbf")
    assert asked[1] == extract.url == "https://download.geofabrik.de/sa/x-261205.osm.pbf"
    assert extract.size == 1000 and extract.date == "2026-12-05"


def test_not_enough_space_is_said_before_downloading(server, index, tmp_path, monkeypatch):
    monkeypatch.setattr(geofabrik.shutil, "disk_usage", lambda _: shutil._ntuple_diskusage(1 << 40, 1 << 40, 1000))
    with pytest.raises(OSError, match=r"colombia needs 1.0 MB and .* has 0.0 MB free"):
        geofabrik.download(index[1], tmp_path / "data", log=lambda _: None)
    assert list((tmp_path / "data").iterdir()) == [] and _downloads(server) == []


def test_part_larger_than_the_extract_starts_over(server, index, tmp_path):
    (tmp_path / "colombia-261205.osm.pbf.part").write_bytes(b"x" * (len(EXTRACT) + 10))
    path = geofabrik.download(index[1], tmp_path, log=lambda _: None)
    assert path.read_bytes() == EXTRACT and _downloads(server) == [None]


@pytest.fixture
def town_pbf(town, tmp_path):
    """The test town as a Geofabrik-style extract."""
    import osmium
    data = tmp_path / "data"
    data.mkdir()
    out = data / "colombia-261205.osm.pbf"
    with osmium.SimpleWriter(str(out)) as w:
        for o in osmium.FileProcessor(str(town.osm)):
            w.add(o)
    return out


# Lat and lon deliberately different, so that swapping them shows.
HEADER_BOX = (4.55, -74.2, 4.75, -74.0)


@pytest.fixture
def town_pbf_with_header(town, tmp_path):
    """The town as an extract whose header gives a date (not the one in its name), a box and a generator."""
    import osmium
    h = osmium.io.Header()
    h.set("osmosis_replication_timestamp", "2026-12-01T00:00:00Z")
    h.set("generator", "roadpack-tests")
    min_lat, min_lon, max_lat, max_lon = HEADER_BOX
    h.add_box(osmium.osm.Box(osmium.osm.Location(min_lon, min_lat), osmium.osm.Location(max_lon, max_lat)))
    out = tmp_path / "colombia-261205.osm.pbf"
    with osmium.SimpleWriter(str(out), header=h) as w:
        for o in osmium.FileProcessor(str(town.osm)):
            w.add(o)
    return out


def test_inspect_reads_the_extract_header(town_pbf_with_header, capsys):
    main(["inspect", str(town_pbf_with_header), "--json"])
    s = json.loads(capsys.readouterr().out)
    assert s["data_date"] == "2026-12-01T00:00:00Z"  # the header wins over the name (261205)
    assert s["extract_bounds"] == list(HEADER_BOX) and s["generator"] == "roadpack-tests"
    assert s["size"] == town_pbf_with_header.stat().st_size
    main(["inspect", str(town_pbf_with_header)])
    out = capsys.readouterr().out
    assert "data of 2026-12-01T00:00:00Z" in out and "extract covers: 4.5500, -74.2000, 4.7500, -74.0000" in out


def test_inspect_json_stays_clean_while_downloading(index, town_pbf, tmp_path, monkeypatch, capsys):
    def fake_download(region, dest_dir, log=print):
        log(f"Downloading {region.name}")
        return town_pbf
    monkeypatch.setattr(geofabrik, "download", fake_download)
    main(["inspect", "south-america", "--data-dir", str(tmp_path / "empty"), "--json"])
    out, err = capsys.readouterr()
    assert json.loads(out)["file"] == str(town_pbf) and "Downloading South America" in err


def test_local_names_do_not_collide(index, tmp_path):
    georgia, us_georgia = index[2], index[3]
    assert geofabrik.local_name(georgia, "georgia-261205.osm.pbf") == "georgia-261205.osm.pbf"
    assert geofabrik.local_name(us_georgia, "georgia-261205.osm.pbf") == "us-georgia-261205.osm.pbf"
    for name in ("georgia-261001.osm.pbf", "georgia-261205.osm.pbf", "us-georgia-261210.osm.pbf",
                 "georgia-261206.osm.pbf.part", "georgia-extra-261211.osm.pbf"):
        (tmp_path / name).write_bytes(b"")
    assert geofabrik.latest_local("georgia", tmp_path).name == "georgia-261205.osm.pbf"  # newest complete one
    glob = type(tmp_path).glob
    for order in (sorted, lambda files: sorted(files, reverse=True)):  # whatever order the file system lists them in
        with pytest.MonkeyPatch.context() as m:
            m.setattr(type(tmp_path), "glob", lambda self, pattern, order=order: order(glob(self, pattern)))
            assert geofabrik.latest_local("georgia", tmp_path).name == "georgia-261205.osm.pbf"
    assert geofabrik.latest_local("us/georgia", tmp_path).name == "us-georgia-261210.osm.pbf"
    assert geofabrik.latest_local("colombia", tmp_path) is None


def test_build_a_region_already_downloaded_needs_no_network(town_pbf, tmp_path, monkeypatch, capsys):
    def offline(*args, **kwargs):
        raise AssertionError("no network expected")
    monkeypatch.setattr(geofabrik, "load_index", offline)
    monkeypatch.chdir(tmp_path)
    main(["build", "colombia", "--no-chunks"])
    out = capsys.readouterr().out
    assert "Using data/colombia-261205.osm.pbf (data of 2026-12-05;" in out
    assert "Wrote out/colombia.gmap" in out and (tmp_path / "out" / "colombia.gmap").exists()


def test_build_a_region_by_name_and_with_a_bbox(index, town_pbf, tmp_path, monkeypatch, capsys):
    from conftest import TOWN_BBOX
    us = town_pbf.with_name("us-california-261205.osm.pbf")
    town_pbf.rename(us)
    bbox = ",".join(map(str, TOWN_BBOX))
    main(["build", "california", "--data-dir", str(us.parent), "--bbox", bbox, "-o", str(tmp_path / "x.gmap")])
    assert f"Using {us}" in capsys.readouterr().out and (tmp_path / "x" / "0000.bin").exists()


def test_build_downloads_a_missing_region(index, town_pbf, tmp_path, monkeypatch):
    got = []

    def fake_download(region, dest_dir, log=print):
        got.append((region.id, dest_dir))
        return town_pbf
    monkeypatch.setattr(geofabrik, "download", fake_download)
    main(["build", "South America", "--data-dir", str(tmp_path / "elsewhere"), "-o", str(tmp_path / "sa.gmap"),
          "--no-chunks"])
    assert got == [("south-america", tmp_path / "elsewhere")] and (tmp_path / "sa.gmap").exists()


def test_build_from_a_file_names_the_map_after_it(town_pbf, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    main(["build", str(town_pbf), "--no-chunks"])
    assert (tmp_path / "out" / "colombia.gmap").exists()  # the date is not part of the map name
    with pytest.raises(SystemExit, match="nothing.osm.pbf: no such file"):
        main(["build", "nothing.osm.pbf"])


def test_broken_index_is_never_cached(server, index, tmp_path, monkeypatch, capsys):
    cache = tmp_path / "cache" / "index.json"
    good = cache.read_bytes()
    old = time.time() - 2 * geofabrik.INDEX_MAX_AGE
    os.utime(cache, (old, old))
    monkeypatch.setattr(geofabrik, "INDEX_URL", server.base + "/broken.json")
    assert len(geofabrik.load_index()) == 7  # the old copy, with a warning
    assert "cannot refresh the Geofabrik index" in capsys.readouterr().err
    assert cache.read_bytes() == good
    cache.unlink()
    with pytest.raises(OSError, match="cannot fetch the Geofabrik index"):
        geofabrik.load_index()
    assert not cache.exists()


def test_search_by_name_and_ignoring_case(index):
    assert [r.id for r in geofabrik.search(index, "south am")] == ["south-america"]  # only in the name
    assert [r.id for r in geofabrik.search(index, "State")] == ["us/california"]
    assert [r.id for r in geofabrik.search(index, "COLOM")] == ["colombia"]


def test_inspect_a_region_already_downloaded(town_pbf, tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    main(["inspect", "colombia", "--json"])
    out, err = capsys.readouterr()
    s = json.loads(out)  # only the JSON on stdout; "Using ..." goes to stderr
    assert s["file"] == "data/colombia-261205.osm.pbf" and s["data_date"] == "2026-12-05"  # from the name
    assert "Using data/colombia-261205.osm.pbf" in err


def test_benchmark_builds_a_region_once(town_pbf, tmp_path, monkeypatch, capsys):
    import roadpack.pipeline
    monkeypatch.chdir(tmp_path)
    main(["benchmark", "colombia", "--routes", "20", "--json"])
    out, err = capsys.readouterr()
    r = json.loads(out)  # building logs to stderr, stdout is only the JSON
    assert r["map"] == "out/colombia.gmap" and r["build"]["nodes"] == r["nodes"] and r["routes"] > 0
    assert "Wrote out/colombia.gmap" in err

    builds = []
    real_build = roadpack.pipeline.build
    monkeypatch.setattr(roadpack.pipeline, "build", lambda *a, **k: builds.append(a) or real_build(*a, **k))
    main(["benchmark", "colombia", "--routes", "5"])
    assert builds == [] and "Using out/colombia.gmap (newer than" in capsys.readouterr().out
    main(["benchmark", "colombia", "--routes", "5", "--rebuild"])
    main(["benchmark", "colombia", "--routes", "5", "--profile", "car"])  # another profile: never the old map
    assert len(builds) == 2 and builds[1][2].name == "car"
    main(["benchmark", "colombia", "--routes", "5", "--no-restrictions"])  # nor other restrictions
    main(["benchmark", "colombia", "--routes", "5", "--bbox", "4.59,-74.11,4.61,-74.09"])  # nor another area
    assert len(builds) == 4 and builds[3][1] == (4.59, -74.11, 4.61, -74.09)


def test_benchmark_json_and_exit_status(town_pbf, tmp_path, monkeypatch, capsys):
    import roadpack.stats
    from roadpack.format import Gmap
    monkeypatch.chdir(tmp_path)
    main(["benchmark", "colombia", "--routes", "5", "--json"])
    r = json.loads(capsys.readouterr().out)
    g = Gmap(tmp_path / "out" / "colombia.gmap")
    assert (r["size"], r["nodes"], r["edges"]) == (len(g.data), g.node_count, g.edge_count)
    real = roadpack.stats.sample_routes
    monkeypatch.setattr(roadpack.stats, "sample_routes", lambda *a, **k: {**real(*a, **k), "astar_mismatches": 1})
    for json_flag in (["--json"], []):  # a hierarchy that disagrees with A* fails in both outputs
        with pytest.raises(SystemExit) as exc:
            main(["benchmark", "out/colombia.gmap", "--routes", "5", "--check", "3", *json_flag])
        assert exc.value.code == 1


def test_benchmark_rebuilds_a_map_older_than_its_extract(town_pbf, tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    main(["benchmark", "colombia", "--routes", "5", "-o", "elsewhere/c.gmap"])
    old = time.time() - 3600
    os.utime(tmp_path / "elsewhere" / "c.gmap", (old, old))
    main(["benchmark", "colombia", "--routes", "5", "-o", "elsewhere/c.gmap"])
    assert capsys.readouterr().out.count("Wrote elsewhere/c.gmap") == 2
    with pytest.raises(SystemExit, match="nothing.gmap: no such file"):
        main(["benchmark", "nothing.gmap"])
