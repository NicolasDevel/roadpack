"""Geofabrik extracts: the region index and downloads.

https://download.geofabrik.de/ is a free service run by Geofabrik GmbH. Be gentle with it: the index is cached
for a day and an extract is only downloaded again when it changed.
"""
import difflib
import glob
import hashlib
import http.client
import json
import re
import shutil
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from pathlib import Path

from . import __version__

INDEX_URL = "https://download.geofabrik.de/index-v1-nogeom.json"
INDEX_MAX_AGE = 24 * 3600  # seconds
TIMEOUT = 15  # seconds without an answer before giving up
USER_AGENT = f"roadpack/{__version__} (+https://github.com/NicolasDevel/roadpack)"
BLOCK = 1 << 20
DATED_NAME = re.compile(r"-(\d\d)(\d\d)(\d\d)\.osm\.pbf$")  # colombia-261205.osm.pbf: data of 2026-12-05


@dataclass(frozen=True)
class Region:
    id: str  # "colombia", "us/california"
    name: str
    parent: str | None
    pbf: str  # URL of the -latest extract


@dataclass(frozen=True)
class Extract:
    """What a -latest URL points to right now."""
    url: str  # the dated file, e.g. .../colombia-261205.osm.pbf
    filename: str
    size: int
    date: str  # of the data: from the dated name (colombia-261205), else Last-Modified; "" if unknown


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


# Network failures while downloading: the .part stays and the same command continues it. Disk errors are not here.
NETWORK_ERRORS = (http.client.HTTPException, urllib.error.URLError, TimeoutError, ConnectionError, ssl.SSLError)


def _open(url, headers=None, follow=True):
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, **(headers or {})})
    try:
        if follow:
            return urllib.request.urlopen(request, timeout=TIMEOUT)
        return urllib.request.build_opener(_NoRedirect).open(request, timeout=TIMEOUT)
    except urllib.error.URLError as e:
        if isinstance(e.reason, ssl.SSLCertVerificationError):
            raise OSError(_certificate_help(url, e.reason)) from None
        raise


def _certificate_help(url, reason):
    """Python from python.org on macOS has no CA certificates until "Install Certificates.command" is run."""
    host = urllib.parse.urlparse(url).hostname
    v = f"{sys.version_info.major}.{sys.version_info.minor}"
    why = getattr(reason, "verify_message", None) or reason
    return (f"cannot verify the certificate of {host} ({why}). This Python has no CA "
            f"certificates: with Python from python.org on macOS, run \"/Applications/Python {v}/Install "
            f"Certificates.command\"; or `pip install certifi` and set SSL_CERT_FILE=$(python3 -m certifi)")


def _cache_file():
    from .ch.builder import cache_dir
    return cache_dir() / "geofabrik-index.json"


def load_index(url=None, cache=None, max_age=INDEX_MAX_AGE) -> list[Region]:
    """Every region of Geofabrik. The index is cached for a day; if it cannot be fetched, an older copy is used."""
    url = url or INDEX_URL
    cache = Path(cache) if cache else _cache_file()
    fresh = cache.exists() and time.time() - cache.stat().st_mtime < max_age
    if not fresh:
        try:
            with _open(url) as r:
                data = r.read()
            json.loads(data)  # never cache a broken answer
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_bytes(data)
        except (OSError, ValueError) as e:
            if not cache.exists():
                raise OSError(f"cannot fetch the Geofabrik index ({e})") from None
            print(f"roadpack: cannot refresh the Geofabrik index ({e}); using the copy from "
                  f"{time.strftime('%Y-%m-%d', time.localtime(cache.stat().st_mtime))}", file=sys.stderr)
    regions = []
    for feature in json.loads(cache.read_bytes())["features"]:
        p = feature["properties"]
        if "pbf" in p.get("urls", {}):
            regions.append(Region(p["id"], p["name"], p.get("parent"), p["urls"]["pbf"]))
    return regions


def search(regions, text) -> list[Region]:
    """Regions whose id or name contains the text (all of them if it is empty)."""
    text = text.lower()
    return [r for r in regions if text in r.id.lower() or text in r.name.lower()]


def find(regions, query) -> Region:
    """The region with that id; or the only one whose id ends with it (california: us/california) or whose name
    it is. Otherwise ValueError, with suggestions. An exact id wins, with a note if others go by the same name."""
    q = query.lower()

    def same(r):
        return r.id.lower().endswith("/" + q) or r.name.lower() == q

    exact = [r for r in regions if r.id.lower() == q]
    if exact:
        if others := [r.id for r in regions if same(r) and r is not exact[0]]:
            print(f"roadpack: {exact[0].id} is {exact[0].name}; there is also {', '.join(others)}", file=sys.stderr)
        return exact[0]
    found = [r for r in regions if same(r)]
    if len(found) == 1:
        return found[0]
    if found:
        raise ValueError(f"{query!r} is ambiguous: use one of {', '.join(r.id for r in found)}")
    keys = {r.id: r for r in regions} | {r.name.lower(): r for r in regions}
    near = difflib.get_close_matches(q, keys, n=5, cutoff=0.6)
    hint = f"; did you mean {', '.join(dict.fromkeys(keys[k].id for k in near))}?" if near else ""
    raise ValueError(f"no Geofabrik region {query!r}{hint} (see: roadpack list)")


def resolve(url) -> Extract:
    """Follow the -latest redirect to the dated file and read its size and date, with a 1-byte request
    (Geofabrik does not answer HEAD on -latest)."""
    for _ in range(5):
        try:
            with _open(url, {"Range": "bytes=0-0"}, follow=False) as r:
                total = r.headers.get("Content-Range", "").rpartition("/")[2]
                size = int(total) if total.isdigit() else int(r.headers.get("Content-Length", 0))
                name = Path(urllib.parse.urlparse(url).path).name
                modified = r.headers.get("Last-Modified")
                date = data_date(name) or (parsedate_to_datetime(modified).date().isoformat() if modified else "")
                return Extract(url, name, size, date)
        except urllib.error.HTTPError as e:
            if e.code not in (301, 302, 303, 307, 308) or "Location" not in e.headers:
                raise OSError(f"{url}: HTTP {e.code}") from None
            target = urllib.parse.urljoin(url, e.headers["Location"])
            if url.startswith("https:") and target.startswith("http:"):
                target = "https:" + target[5:]  # Geofabrik redirects to plain http
            url = target
    raise OSError(f"{url}: too many redirects")


def _md5(path):
    h = hashlib.md5()
    with open(path, "rb") as f:
        while chunk := f.read(BLOCK):
            h.update(chunk)
    return h.hexdigest()


def _expected_md5(url):
    with _open(url + ".md5") as r:
        return r.read().decode().split()[0].lower()


def _mb(n):
    return f"{n / 1e6:,.1f} MB"


class _Progress:
    def __init__(self, total, start):
        self.total, self.done, self.t0, self.start = total, start, time.monotonic(), start
        self.tty = sys.stderr.isatty()

    def add(self, n):
        self.done += n
        if self.tty:
            rate = (self.done - self.start) / max(time.monotonic() - self.t0, 1e-3)
            print(f"\r  {_mb(self.done)} of {_mb(self.total)}  {self.done / max(self.total, 1):4.0%}  "
                  f"{rate / 1e6:.1f} MB/s ", end="", file=sys.stderr, flush=True)

    def close(self):
        if self.tty:
            print(file=sys.stderr)


def local_name(region, filename):
    """Name of a downloaded extract: the region id with "-" for "/" plus the date of the data, so that
    us/georgia (us-georgia-261205.osm.pbf) and the country georgia (georgia-261205.osm.pbf) do not collide."""
    m = DATED_NAME.search(filename)
    return region.id.replace("/", "-") + m[0] if m else filename


def latest_local(region_id, data_dir):
    """The newest complete extract of a region already in data_dir (a download only gets its final name once its
    MD5 matches), or None."""
    prefix = region_id.lower().replace("/", "-")
    found = [p for p in Path(data_dir).glob(f"{glob.escape(prefix)}-*.osm.pbf")
             if (m := DATED_NAME.search(p.name)) and p.name[:m.start()] == prefix]
    return max(found, key=lambda p: p.name) if found else None


def data_date(path):
    """2026-12-05 for colombia-261205.osm.pbf, or "" if the name has no date."""
    m = DATED_NAME.search(Path(path).name)
    return f"20{m[1]}-{m[2]}-{m[3]}" if m else ""


def _remove_old_parts(dest_dir, filename, log):
    """Unfinished downloads of an older extract of the same region (colombia-261027.osm.pbf.part when the current
    one is colombia-261205.osm.pbf) can never be resumed: delete them."""
    m = DATED_NAME.search(filename)
    if not m or not dest_dir.is_dir():
        return
    prefix = filename[:m.start()]
    for old in dest_dir.glob(f"{glob.escape(prefix)}-*.osm.pbf.part"):
        name = old.name.removesuffix(".part")
        if name != filename and (n := DATED_NAME.search(name)) and name[:n.start()] == prefix:
            log(f"Deleting {old.name}: an unfinished download of an older extract")
            old.unlink()


def download(region: Region, dest_dir, log=print) -> Path:
    """Download the current extract of a region into dest_dir, under its dated name, and check its MD5.

    An interrupted download leaves a .part file and continues from there. If the file is already there and
    matches its .md5, nothing is downloaded."""
    dest_dir = Path(dest_dir)
    extract = resolve(region.pbf)
    path = dest_dir / local_name(region, extract.filename)
    _remove_old_parts(dest_dir, path.name, log)
    md5_path = path.with_name(path.name + ".md5")
    expected = _expected_md5(extract.url)
    date = f", data of {extract.date}" if extract.date else ""
    if path.exists() and path.stat().st_size == extract.size and _md5(path) == expected:
        log(f"{path} is up to date ({_mb(extract.size)}{date})")
        md5_path.write_text(f"{expected}  {path.name}\n")
        return path

    dest_dir.mkdir(parents=True, exist_ok=True)
    part = path.with_name(path.name + ".part")
    have = part.stat().st_size if part.exists() else 0
    if have > extract.size:
        part.unlink()
        have = 0
    free = shutil.disk_usage(dest_dir).free
    if extract.size - have > free:
        raise OSError(f"{region.id} needs {_mb(extract.size - have)} and {dest_dir} has {_mb(free)} free")
    resume = f", resuming at {_mb(have)}" if have else ""
    log(f"Downloading {region.name} ({region.id}): {_mb(extract.size)}{date}{resume}")

    progress = _Progress(extract.size, have)
    try:
        if have < extract.size:
            headers = {"Range": f"bytes={have}-"} if have else {}
            with _open(extract.url, headers) as r, open(part, "ab" if have else "wb") as f:
                if have and r.status != 206:  # the server ignored the range: start over
                    f.truncate(0)
                    progress = _Progress(extract.size, 0)
                while chunk := r.read1(BLOCK):  # what has arrived: a cut loses nothing already received
                    f.write(chunk)
                    progress.add(len(chunk))
    except NETWORK_ERRORS as e:  # the .part stays for the next run
        raise OSError(f"download of {region.id} interrupted ({e!r}); run the same command again to continue") from None
    finally:
        progress.close()

    if part.stat().st_size != extract.size:
        raise OSError(f"download of {region.id} incomplete ({_mb(part.stat().st_size)} of {_mb(extract.size)}); "
                      "run the same command again to continue")
    got = _md5(part)
    if got != expected:
        part.unlink()
        raise OSError(f"{extract.filename}: MD5 {got} does not match {expected}; deleted, try again")
    part.replace(path)
    md5_path.write_text(f"{expected}  {path.name}\n")
    log(f"{path}: MD5 verified")
    return path
