"""Associate MP moves with ROW receipts, without re-admitting historical files."""
from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3
import time

from app.sdk.config import settings

FOLLOW = 86400
ID = re.compile(r"[1-9][0-9]{0,19}")


def tables(db):
    db.execute("""CREATE TABLE IF NOT EXISTS source_moves (
        folder TEXT, fid TEXT, path TEXT, observed INTEGER, PRIMARY KEY(folder,fid))""")
    db.execute("""CREATE TABLE IF NOT EXISTS receipt_scope (
        id TEXT PRIMARY KEY, directories TEXT, selection TEXT)""")


def remember(plugin, item):
    """TransferIntercept runs before the native mover can remove the parent."""
    from .organize import Host
    path = Path(item.path or "")
    fid = str(item.fileid)
    if (item.storage != "u115" or not path.is_absolute() or ".." in path.parts
            or not ID.fullmatch(fid) or path.suffix.lower() not in settings.RMT_MEDIAEXT):
        return
    with plugin._lock:
        activity(plugin, path)
    host = Host()
    root = max((p for p in host.roots if p in path.parents), key=lambda p: len(p.parts), default=None)
    if root is None or path.parent == root:
        return
    from .identity import lane
    if (marker := lane(path)) and path.relative_to(root).parts[0] == marker[0]:
        root = root / marker[0]
        if path.parent == root:
            return
    top = root / path.relative_to(root).parts[0]
    folder = getattr(item, "parent_fileid", None) if top == path.parent else None
    if not folder:
        entry = host.lookup(top)
        if not entry or entry.type != "dir" or entry.storage != "u115" or Path(entry.path) != top:
            return
        folder = entry.fileid
    if not ID.fullmatch(str(folder)):
        return
    now = int(time.time())
    with closing(sqlite3.connect(plugin.get_data_path() / "organize.sqlite3", timeout=.5)) as db, db:
        tables(db)
        db.execute("DELETE FROM source_moves WHERE observed<?", (now - FOLLOW,))
        db.execute("INSERT OR REPLACE INTO source_moves VALUES(?,?,?,?)", (str(folder), fid, str(path), now))


def previous(db, key):
    tables(db)
    row = db.execute("SELECT directories FROM receipt_scope WHERE id=?", (key,)).fetchone()
    return json.loads(row[0]) if row else {}


def earlier(db, host, root, selected, directories, since, upgrade, wash, known, movie=None):
    """Use an exact 115 parent, never the release title or a path prefix alone."""
    sources = {}

    def add(parent, path, fid):
        path = Path(path)
        if (parent not in selected or not ID.fullmatch(fid) or root not in path.parents
                or path.parent == root or ".." in path.parts or path.is_relative_to(wash) != upgrade
                or path.suffix.lower() not in settings.RMT_MEDIAEXT):
            return
        top = str(root / path.relative_to(root).parts[0])
        if directories.setdefault(parent, top) != top:
            raise ValueError("conflicting directory")
        sources[fid] = str(path)

    for parent, fid, path in db.execute("""SELECT folder,fid,path FROM source_moves
            WHERE folder IN (SELECT value FROM json_each(?)) AND observed>=?""",
            (json.dumps(sorted(selected)), since)):
        add(parent, path, fid)
    # Some MP providers retain parent_fileid in history even without our hook.
    # Avoid scanning the entire download tree for every ordinary progress poll.
    for parent, directory in list(directories.items()):
        if any(Path(path).is_relative_to(directory) for path, _ in known):
            continue
        for row in host.history.list_success_by_src(directory, storage="u115", recursive=True):
            item = row.src_fileitem or {}
            if row.status and row.src and str(item.get("parent_fileid")) == parent and Path(row.src).parent == Path(directory):
                fid = str(item.get("fileid"))
                if movie and Path(row.src).suffix.lower() in settings.RMT_MEDIAEXT and ID.fullmatch(fid):
                    from .identity import matches
                    if sources.get(fid, row.src) != row.src or not matches(row, movie):
                        return None
                add(parent, row.src, fid)
    return sources


def bind(db, key, directories, payload):
    selection = json.dumps([payload.get("season"), payload.get("episodes", []), payload["submitted"]])
    encoded = json.dumps(directories, sort_keys=True)
    row = db.execute("SELECT selection,directories FROM receipt_scope WHERE id=?", (key,)).fetchone()
    if row == (selection, encoded):
        return True
    if row and row[0] != selection:
        return False
    with db:
        db.execute("INSERT OR REPLACE INTO receipt_scope VALUES(?,?,?)",
                   (key, encoded, selection))
    return True


def covered(selection, spans):
    """A known subset of a season pack must not close a partially visible pack."""
    season, episodes, _ = json.loads(selection)
    spans = [span for span in spans if span]
    if not episodes or not spans:
        return True
    return all(any(s == season and start <= n <= end for s, start, end in spans) for n in episodes)


def cancel(plugin, digest):
    with plugin._lock:
        old = plugin._quiet.pop(digest, None)
        if old:
            old[0].cancel()


def activity(plugin, path):
    # Called under the plugin lock, before coalescing event bursts.
    path = Path(path)
    if path.suffix.lower() not in settings.RMT_MEDIAEXT:
        return
    for digest, (_, roots) in list(plugin._quiet.items()):
        if any(path.is_relative_to(root) for root in roots):
            cancel(plugin, digest)


def arm(plugin, digest, roots, version):
    """A timer is just a wake-up. Re-read the roster, MP and the claim at expiry."""
    from threading import Timer
    from .organize import Host, _GUARD
    from .cms_sync import settle

    def check():
        with _GUARD:
            with plugin._lock:
                if plugin._quiet.get(digest, (None,))[0] is not timer:
                    return
            try:
                with closing(sqlite3.connect(plugin.get_data_path() / "organize.sqlite3", timeout=2)) as db:
                    settle(db, digest, Host(), plugin, version, timer=timer)
            except Exception:
                from app.sdk.logging import logger
                logger.warning("ROW 暂未完成 CMS 批次复核，将等待后续查询。")
            finally:
                with plugin._lock:
                    if plugin._quiet.get(digest, (None,))[0] is timer:
                        plugin._quiet.pop(digest)

    with plugin._lock:
        if digest in plugin._quiet or not plugin._cms:
            return
        timer = Timer(5, check)
        timer.daemon = True
        plugin._quiet[digest] = timer, roots
        timer.start()
