"""Local evidence and a durable one-shot claim. No cloud or transfer commands here."""
from contextlib import closing
from hashlib import sha256
from http.client import HTTPConnection, HTTPSConnection
import json
from pathlib import Path
import re
import sqlite3
import time
from urllib.parse import urlencode, urlsplit

from app.sdk.config import settings

_HEX = re.compile("[0-9a-f]{64}")


def configuration(config):
    if config.get("cms_enabled") is not True:
        return None
    try:
        url = urlsplit(config.get("cms_url", "").strip())
        token = config.get("cms_token", "").strip()
        if (url.scheme not in ("https", "http") or not url.hostname or url.username is not None
                or url.port == 0 or url.query or url.fragment or url.path.strip("/")
                or "\\" in url.netloc or not token or len(token) > 1024):
            return None
        return url, token
    except (ValueError, AttributeError, TypeError):
        return None


def _notify(config):
    """A single attempt. Never redirect, proxy, retry, or log a request URL."""
    url, token = config
    connect = HTTPSConnection if url.scheme == "https" else HTTPConnection
    with closing(connect(url.hostname, url.port, timeout=5)) as conn:
        query = urlencode({"type": "lift_sync", "token": token})
        conn.request("GET", "/api/sync/lift_by_token?" + query, headers={"Cache-Control": "no-store"})
        with conn.getresponse() as response:
            raw = response.read(16385)
            return (200 <= response.status < 300 and len(raw) <= 16384
                    and json.loads(raw).get("code") == 200)


def _tables(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS cms_parts (
            id TEXT PRIMARY KEY, batch TEXT, members INTEGER, binding TEXT,
            inventory TEXT, ready INTEGER, expires INTEGER);
        CREATE INDEX IF NOT EXISTS cms_batch ON cms_parts(batch);
        CREATE TABLE IF NOT EXISTS cms_delivery (batch TEXT PRIMARY KEY, outcome TEXT);
    """)


def _binding(config, wash):
    return sha256(json.dumps([config[0].geturl(), config[1], str(wash)]).encode()).hexdigest()


def _complete(batch, inventory, files, ids):
    # Top-level files are already a closed set of individual 115 IDs. A
    # directory ID on its own says nothing about the number of children.
    video_ids = {fid for _, fid in files}
    if not video_ids or not video_ids.issubset(inventory):
        return False
    if set(inventory) == set(ids) == video_ids and not batch.get("manifest") and not batch.get("bytes"):
        return True
    hashes, size = [], 0
    for path, length in inventory.values():
        if type(length) is not int or length <= 0:
            return False
        hashes.append(sha256(json.dumps([Path(path).name, length]).encode()).hexdigest())
        size += length
    if batch.get("manifest"):
        return sha256("".join(sorted(hashes)).encode()).hexdigest() == batch["manifest"]
    # The completed download's total includes non-video entries. Never use
    # rounded card sizes or progress percentages to certify a folder.
    return len(ids) == 1 and type(batch.get("bytes")) is int and size == batch["bytes"]


def register(db, payload, config, wash, files, observed, new, expires):
    """Remember the union before a move. No late opt-in of pre-existing jobs."""
    _tables(db)
    batch, key = payload["batch"], payload["key"]
    if not isinstance(batch, dict):
        return "blocked"
    digest, count = batch.get("digest"), batch.get("count")
    if (not isinstance(digest, str) or not _HEX.fullmatch(digest)
            or type(count) is not int or not 1 <= count <= 512):
        return "blocked"
    binding = _binding(config, wash)
    signature = json.dumps([binding, batch], sort_keys=True)
    row = db.execute("SELECT binding,inventory,ready FROM cms_parts WHERE id=?", (key,)).fetchone()
    if (not row and not new) or (row and row[0] != signature):
        return "blocked"
    if row and row[2] < 0:
        return "blocked"
    inventory = json.loads(row[1]) if row else {}
    for fid, path, size in observed:
        if fid in inventory and inventory[fid] != [path, size]:
            with db:
                db.execute("UPDATE cms_parts SET ready=-1 WHERE id=?", (key,))
            return "blocked"
        inventory[fid] = [path, size]
    if len(inventory) > 2048 or len({item[0] for item in inventory.values()}) != len(inventory):
        with db:
            db.execute("UPDATE cms_parts SET ready=-1 WHERE id=?", (key,))
        return "blocked"
    ready = _complete(batch, inventory, files, payload["ids"])
    if row and row[2] == int(ready) and row[1] == json.dumps(inventory):
        return "waiting" if ready else "incomplete"
    with db:
        if new:
            db.execute("DELETE FROM cms_parts WHERE expires < ?", (int(time.time()) - 86400,))
        db.execute("""INSERT INTO cms_parts VALUES(?,?,?,?,?,?,?)
            ON CONFLICT(id) DO UPDATE SET inventory=excluded.inventory, ready=excluded.ready
            WHERE cms_parts.ready>=0""",
            (key, digest, count, signature, json.dumps(inventory), int(ready), expires))
    return "waiting" if ready else "incomplete"


def _histories(rows, host, version, config, wash, require_partial=False):
    seen, destinations = set(), set()
    binding = _binding(config, wash)
    video_success = False
    video_failure = False
    for key, signature, inventory, request, files in rows:
        if json.loads(signature)[0] != binding:
            return False
        _, _, upgrade, _ = json.loads(request)
        media = {fid for _, fid in json.loads(files)}
        for fid, (path, size) in json.loads(inventory).items():
            if fid in seen or not any(Path(path).is_relative_to(root) for root in host.roots):
                return False
            seen.add(fid)
            if fid not in media and Path(path).suffix.lower() not in (
                    set(settings.RMT_SUBEXT) | set(settings.RMT_AUDIOEXT)):
                continue
            row = host.result(path, fid)
            if not row:
                return False
            recorded_size = (row.src_fileitem or {}).get("size")
            if size and recorded_size and str(size) != str(recorded_size):
                return False
            if row.status is False:
                if not host.finished_failure(path, row):
                    return False
                video_failure |= fid in media
                continue
            if not row.status or host.pending(path):
                return False
            dest_item = row.dest_fileitem or {}
            target = dest_item.get("path") or getattr(row, "dest", None)
            if (not target or target in destinations or not Path(target).is_absolute()
                    or ".." in Path(target).parts or any(Path(target).is_relative_to(root) for root in host.roots)
                    or dest_item.get("storage") not in (None, "u115")
                    or (upgrade and fid in media and not Path(target).stem.endswith(version(fid)))):
                return False
            destinations.add(target)
            video_success |= fid in media
    return video_success and (not require_partial or video_failure)


def settle(db, digest, host, plugin, version, *, recovery=False):
    previous = db.execute("SELECT outcome FROM cms_delivery WHERE batch=?", (digest,)).fetchone()
    if previous:
        return previous[0]
    now = int(time.time())
    rows = db.execute("""SELECT p.id,p.binding,p.inventory,j.request,j.files,p.members,p.expires
        FROM cms_parts p JOIN jobs j ON j.id=p.id WHERE p.batch=? AND p.ready=1 AND p.expires>?
        ORDER BY p.id""", (digest, now - (86400 if recovery else 0))).fetchall()
    if (not rows or any(r[5] != len(rows) for r in rows)
            or sha256("".join(r[0] for r in rows).encode()).hexdigest() != digest):
        return "waiting"
    with plugin._lock:
        config, wash = plugin._cms, plugin._root
    if not config or not wash:
        return "blocked"
    if not _histories([r[:5] for r in rows], host, version, config, wash,
                      require_partial=any(r[6] <= now for r in rows)):
        return "waiting"
    # Persist before I/O. An interrupted call must stay unknown across restarts.
    with plugin._lock:
        if not plugin._bridge or plugin._cms != config or plugin._root != wash:
            return "blocked"
        with db:
            claimed = db.execute("INSERT OR IGNORE INTO cms_delivery VALUES(?, 'unknown')", (digest,)).rowcount
    if claimed:
        try:
            if _notify(config):
                with db:
                    db.execute("UPDATE cms_delivery SET outcome='accepted' WHERE batch=?", (digest,))
        except Exception:
            pass  # Even the exception text may contain the token.
    return db.execute("SELECT outcome FROM cms_delivery WHERE batch=?", (digest,)).fetchone()[0]


def wake(plugin, version, paths):
    """MP events are hints only. Never enqueue work or trust an event count."""
    from .organize import Host, _GUARD
    with _GUARD:
        file = plugin.get_data_path() / "organize.sqlite3"
        if not file.is_file():
            return
        with closing(sqlite3.connect(file, timeout=2)) as db:
            _tables(db)
            batches = db.execute("""SELECT DISTINCT p.batch FROM cms_parts p
                WHERE p.ready=1 AND p.expires>? AND NOT EXISTS
                (SELECT 1 FROM cms_delivery d WHERE d.batch=p.batch)
                AND EXISTS (SELECT 1 FROM json_each(p.inventory)
                            WHERE value->>0 IN (SELECT value FROM json_each(?)))""",
                (int(time.time()), json.dumps(list(paths)))).fetchall()
            if batches:
                host = Host()
                for digest, in batches:
                    settle(db, digest, host, plugin, version)

def recover(plugin, version):
    """Reconcile recent, fully inventoried batches without polling ROW or dispatching files."""
    from .organize import Host, _GUARD
    file = plugin.get_data_path() / "organize.sqlite3"
    if not file.is_file():
        return
    with _GUARD, closing(sqlite3.connect(file, timeout=2)) as db:
        _tables(db)
        batches = db.execute("""SELECT DISTINCT p.batch FROM cms_parts p
            WHERE ready=1 AND expires>? AND NOT EXISTS
            (SELECT 1 FROM cms_delivery d WHERE d.batch=p.batch)""",
            (int(time.time()) - 86400,)).fetchall()
    if batches:
        host = Host()
        for digest, in batches:
            with _GUARD, closing(sqlite3.connect(file, timeout=2)) as db:
                settle(db, digest, host, plugin, version, recovery=True)
