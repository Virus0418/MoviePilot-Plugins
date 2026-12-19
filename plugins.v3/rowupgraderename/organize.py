"""Authenticated, idempotent hand-off to MoviePilot's running directory monitor."""
import json
import re
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from threading import Lock

from app.sdk.config import settings

_GUARD = Lock()
_NUMBER = re.compile(r"[1-9][0-9]{0,19}")


class Host:
    """All version-sensitive MP interfaces are confined to this adapter."""

    def __init__(self):
        from app.monitor import Monitor
        from app.application.directory import DirectoryHelper
        from app.application.history import get_transfer_history_repository
        from app.chain.storage import StorageChain

        monitor = Monitor.get_existing_instance()
        self.dispatcher = getattr(monitor, "_dispatcher", None)
        if not callable(getattr(self.dispatcher, "handle_file", None)):
            raise RuntimeError("monitor")
        self.storage = StorageChain()
        self.history = get_transfer_history_repository()
        self.roots = {Path(d.download_path) for d in DirectoryHelper().get_download_dirs()
                      if d.storage == "u115" and d.download_path and d.library_path
                      and not Path(d.library_path).is_relative_to(Path(d.download_path))
                      and Path(d.download_path).is_absolute() and len(Path(d.download_path).parts) > 1}

    def lookup(self, path):
        return self.storage.get_file_item(storage="u115", path=path)

    def children(self, folder):
        return self.storage.list_files(fileitem=folder, recursion=False) or []

    def result(self, path, fid):
        row = self.history.get_by_src(path, storage="u115")
        if not row or str((row.src_fileitem or {}).get("fileid")) != fid:
            return None
        if not row.status:
            return "failed"
        return (row.dest_fileitem or {}).get("path") or row.dest or None

    def pending(self, path):
        return self.storage.transfer_admission_repository.get_task_id_by_identity(
            storage="u115", src_path=path)

    def dispatch(self, item):
        self.dispatcher.handle_file(storage="u115", event_path=Path(item.path),
                                    file_size=item.size, file_modify_time=item.modify_time,
                                    fileid=str(item.fileid))


def _plan(host, folder_id, selected, upgrade, wash):
    for root in sorted(host.roots):
        if (root.is_relative_to(wash)) != upgrade:
            continue
        folder = host.lookup(root)
        if (folder and folder.type == "dir" and folder.storage == "u115"
                and Path(folder.path) == root and str(folder.fileid) == folder_id):
            break
    else:
        return "directory"
    pending, files, visited = [(folder, root, 0)], [], set()
    found = set()
    while pending:
        parent, base, depth = pending.pop()
        if depth > 10 or len(visited) >= 128 or str(parent.fileid) in visited:
            return "scope"
        visited.add(str(parent.fileid))
        for item in host.children(parent):
            fid = str(item.fileid)
            if not depth and fid not in selected:
                continue
            path = Path(item.path)
            if (item.storage != "u115" or path.parent != base or ".." in path.parts
                    or path.name != item.name or not _NUMBER.fullmatch(fid)
                    or path.is_relative_to(wash) != upgrade):
                return "scope"
            if depth == 0:
                found.add(fid)
            if item.type == "dir":
                # MP promotes a BDMV stream to the entire disc directory.
                # Leave full-disc handling to native monitoring only.
                if path.name.upper() == "BDMV" or len(pending) + len(visited) >= 128:
                    return "scope"
                pending.append((item, path, depth + 1))
            elif item.type == "file" and path.suffix.lower() in settings.RMT_MEDIAEXT:
                if (not item.size or len(files) >= 512 or "BDMV" in (part.upper() for part in path.parts)
                        or not host.dispatcher.is_transfer_candidate_path(path)):
                    return "scope"
                files.append([str(path), fid])
    if found != selected or not files:
        return "missing"
    if len({x[0] for x in files}) != len(files) or len({x[1] for x in files}) != len(files):
        return "scope"
    return files


def handoff(plugin, payload, version):
    with plugin._lock:
        wash = plugin._root
        if not wash or not plugin._bridge:
            return {"state": "disabled"}
    if not _GUARD.acquire(blocking=False):
        return {"state": "busy"}
    try:
        host = Host()
        if payload == {"check": True}:
            return {"state": "ready" if host.roots else "directory", "protocol": 1}
        key, folder, ids, upgrade = (payload.get(k) for k in ("key", "folder", "ids", "upgrade"))
        if (not isinstance(key, str) or not re.fullmatch("[0-9a-f]{64}", key)
                or not isinstance(folder, str) or not _NUMBER.fullmatch(folder)
                or type(upgrade) is not bool or not isinstance(ids, list) or not 1 <= len(ids) <= 256
                or not all(isinstance(x, str) and _NUMBER.fullmatch(x) for x in ids)
                or len(set(ids)) != len(ids)):
            return {"state": "scope"}
        request = json.dumps([folder, sorted(ids), upgrade, str(wash)])
        with closing(sqlite3.connect(plugin.get_data_path() / "organize.sqlite3", timeout=2)) as db:
            db.execute("CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, request TEXT, files TEXT, created INTEGER)")
            db.execute("CREATE TABLE IF NOT EXISTS sent (id TEXT, fid TEXT, PRIMARY KEY(id,fid))")
            row = db.execute("SELECT request,files FROM jobs WHERE id=?", (key,)).fetchone()
            if not row:
                files = _plan(host, folder, set(ids), upgrade, Path(wash))
                if isinstance(files, str):
                    return {"state": files}
                with db:
                    db.execute("DELETE FROM jobs WHERE created<?", (int(time.time()) - 30 * 86400,))
                    db.execute("DELETE FROM sent WHERE id NOT IN (SELECT id FROM jobs)")
                    db.execute("INSERT OR IGNORE INTO jobs VALUES(?,?,?,?)",
                               (key, request, json.dumps(files), int(time.time())))
                row = db.execute("SELECT request,files FROM jobs WHERE id=?", (key,)).fetchone()
            if row[0] != request:
                return {"state": "scope"}
            files = json.loads(row[1])
            markers, completed, failed = [], 0, 0
            claimed = {r[0] for r in db.execute("SELECT fid FROM sent WHERE id=?", (key,))}
            budget = time.monotonic() + 5
            for path, fid in files:
                result = host.result(path, fid)
                if result and result != "failed":
                    if upgrade:
                        marker = version(fid)
                        if not Path(result).stem.endswith(marker):
                            failed += 1
                            continue
                        markers.append(marker[6:-1])
                    completed += 1
                    continue
                if host.pending(path):
                    continue
                if result == "failed":
                    failed += 1
                    continue
                if fid in claimed:
                    continue
                if time.monotonic() >= budget:
                    continue
                # Claim before calling MP. On timeout or crash only read history for that file.
                current = host.lookup(Path(path))
                if (not current or current.type != "file" or current.storage != "u115"
                        or str(current.fileid) != fid or current.path != path
                        or not any(Path(path).is_relative_to(root) for root in host.roots)):
                    continue
                with plugin._lock:
                    if not plugin._bridge or plugin._root != wash:
                        return {"state": "disabled"}
                with db:
                    inserted = db.execute("INSERT OR IGNORE INTO sent VALUES(?,?)", (key, fid)).rowcount
                if inserted:
                    host.dispatch(current)
            return {"state": "done" if completed == len(files) else "failed" if failed and failed + completed == len(files)
                    else "processing", "markers": markers, "total": len(files), "completed": completed}
    except Exception:
        # Do not leak cloud paths, account material or internal host errors to the caller.
        return {"state": "unavailable"}
    finally:
        _GUARD.release()
