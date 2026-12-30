"""Authenticated, idempotent hand-off to MoviePilot's running directory monitor."""
from hashlib import sha256
import json
import re
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from threading import Lock
from types import SimpleNamespace

from app.sdk.config import settings
from . import _MOVIE_RULES_LOADED, identity
from .journal import Journal, season_origin
from .protocol import PROTOCOL, compatible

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
        items = self.storage.list_files(fileitem=folder, recursion=False)
        if items is None:
            raise RuntimeError("listing")
        return items

    def result(self, path, fid):
        row = self.history.get_by_src(path, storage="u115")
        if not row or str((row.src_fileitem or {}).get("fileid")) != fid:
            return None
        return row

    def pending(self, path):
        return self.storage.transfer_admission_repository.get_task_id_by_identity(
            storage="u115", src_path=path)

    def owns(self, db, key, fid, row):
        """MP clears transfer_task_id on success and can reuse a history ID."""
        from app.db.models.transfersettlementreceipt import TransferSettlementReceipt as Receipt
        from app.db.models.outbox import OutboxMessage
        from sqlalchemy import select
        if not getattr(row, "id", None) or getattr(row, "origin", None) == "external":
            return False
        with self.storage.transfer_admission_repository._session_factory() as session:
            receipt = session.scalar(select(Receipt).where(Receipt.history_id == row.id)
                                     .order_by(Receipt.id.desc()).limit(1))
            if (not receipt or receipt.src_storage != "u115" or receipt.src != row.src
                    or receipt.history_status != row.status or not self.admitted(db, key, fid, receipt.task_id)):
                return False
            # Overwrite declined also settles as succeeded but merely reuses an older history.
            event = f"transfer.result:{receipt.task_id}:{receipt.settlement_revision}:{receipt.outcome}:v1"
            payload = session.scalar(select(OutboxMessage.payload).where(OutboxMessage.event_key == event))
            item = (payload or {}).get("fileitem") or {}
            return bool(payload and payload.get("transfer_history_id") == row.id
                        and item.get("fileid") == fid and item.get("storage") == "u115" and item.get("path") == row.src)

    @staticmethod
    def admitted(db, key, fid, task):
        return bool(task and db.execute("SELECT 1 FROM row_admissions WHERE id=? AND fid=? AND task=?",
                                        (key, fid, task)).fetchone())

    def finished_failure(self, path, row):
        """MP retains failed admissions. Require the same terminal history, never a queued retry."""
        if row.status is not False:
            return False
        task = self.pending(path)
        if not task:
            return True
        if task != getattr(row, "transfer_task_id", None) or not getattr(row, "id", None):
            return False
        from app.db.oper.transferpending import TransferPendingOper
        repository = self.storage.transfer_admission_repository
        with repository._session_factory() as session:
            pending = TransferPendingOper(db=session).get_by_task_id(task_id=task)
            return bool(pending and pending.execution_state == "failed" and not pending.lease_token
                        and pending.storage == "u115" and pending.src_path == path
                        and pending.terminal_history_id == row.id and pending.settlement_revision
                        and pending.settlement_revision == row.transfer_settlement_revision)

    def bound_failure(self, row, media, fid):
        from app.db.oper.transferpending import TransferPendingOper
        from app.schemas.types import MediaSource, MediaType
        with self.storage.transfer_admission_repository._session_factory() as session:
            pending = TransferPendingOper(db=session).get_by_task_id(task_id=row.transfer_task_id)
            if not pending or pending.terminal_history_id != row.id or pending.settlement_revision != row.transfer_settlement_revision:
                return False
            plan = pending.planning_input
            item = plan.get("source_fileitem") or {}
            return (pending.execution_state == "failed" and not pending.lease_token
                    and pending.storage == item.get("storage") == "u115" and pending.src_path == item.get("path") == row.src
                    and str(item.get("fileid")) == fid and str(plan.get("media_id")) == media["tmdb_id"]
                    and (not item.get("size") or (row.src_fileitem or {}).get("size") in (None, item["size"]))
                    and plan.get("media_source") == MediaSource.TMDB.value and plan.get("media_type") == MediaType.MOVIE.value)

    def retry_failed(self, task_id):
        from app.application.transfer.execution import TransferExecutionCommand
        from app.chain.transfer.facade import TransferChain
        command = TransferExecutionCommand(TransferChain().transfer_execution_repository)
        return command.request_retry(task_id=task_id, requested_by="row_manual",
                                     reason="ROW 管理员提交整理").accepted

    def active_under(self, directories):
        """Include admissions which are not yet visible in a directory listing."""
        if not directories:
            return False
        from app.db.models.transferpending import TransferPending
        from sqlalchemy import select
        model = TransferPending
        with self.storage.transfer_admission_repository._session_factory() as session:
            pending = session.execute(select(model.src_path).where(
                model.storage == "u115", (model.execution_state != "failed") | model.lease_token.is_not(None)))
            roots = {Path(directory) for directory in directories}
            return any(Path(path).suffix.lower() in settings.RMT_MEDIAEXT
                       and not roots.isdisjoint(Path(path).parents) for path, in pending)

    def dispatch(self, item):
        return self.dispatcher.handle_file(storage="u115", event_path=Path(item.path),
                                           file_size=item.size, file_modify_time=item.modify_time,
                                           fileid=str(item.fileid))


def _folder(host, folder_id, upgrade, wash):
    for root in sorted(host.roots):
        if (root.is_relative_to(wash)) != upgrade:
            continue
        folder = host.lookup(root)
        if (folder and folder.type == "dir" and folder.storage == "u115"
                and Path(folder.path) == root and str(folder.fileid) == folder_id):
            return folder
    return None


def _moved(host, root, ids, directories=None, movie=None):
    # Only a matching top-level ID can establish identity before the first
    # listing. Never redispatch a path reconstructed from history.
    found = {}
    for row in host.history.list_success_by_src(str(root), storage="u115", recursive=True):
        item = row.src_fileitem or {}
        fid, parent = str(item.get("fileid")), str(item.get("parent_fileid"))
        path = Path(row.src or "")
        if (not row.status or not _NUMBER.fullmatch(fid) or ".." in path.parts
                or path.suffix.lower() not in settings.RMT_MEDIAEXT):
            continue
        if directories is not None and parent in ids and path.parent.parent == root:
            if directories.setdefault(parent, str(path.parent)) != str(path.parent):
                raise ValueError("conflicting source directory")
        elif fid not in ids or path.parent != root or not host.dispatcher.is_transfer_candidate_path(path):
            continue
        if movie and (not identity.matches(row, movie) or fid in found and found[fid].src != row.src):
            return None
        found.setdefault(fid, row)
    return found


def _plan(host, folder, selected, upgrade, wash, known, observed=None, receipt=None, admission=None, stats=None, *, listing=None, renamed=None, review=False):
    root = Path(folder.path)
    movie = admission[2] if admission and admission[2]["kind"] == "movie" else None
    pending, files, visited = [(folder, root, 0)], [], set()
    candidates = []
    count = 0
    identifiers = set()
    found = set()
    if receipt:
        from .receipts import earlier
        db, directories, since = receipt
    while pending:
        parent, base, depth = pending.pop()
        if depth > 10 or len(visited) >= 128 or str(parent.fileid) in visited:
            return "scope"
        visited.add(str(parent.fileid))
        entries = host.children(parent)
        if depth and not entries and not receipt and not any(Path(path).is_relative_to(base) for path, _ in known):
            return "missing"
        for item in entries:
            fid = str(item.fileid)
            if not depth and fid not in selected:
                continue
            path = Path(item.path)
            if (item.storage != "u115" or path.parent != base or ".." in path.parts
                    or path.name != item.name or not _NUMBER.fullmatch(fid)
                    or path.is_relative_to(wash) != upgrade):
                return "scope"
            if admission:
                parent_id = getattr(item, "parent_fileid", None)
                if (item.type not in ("file", "dir") or fid in identifiers or identity.lane(path.relative_to(root))
                        or parent_id and str(parent_id) != str(parent.fileid)):
                    return "scope"
                identifiers.add(fid)
                if listing is not None:
                    listing[fid] = [str(parent.fileid), str(path), item.size, item.type]
            if depth == 0:
                found.add(fid)
            if receipt and not depth and item.type == "dir":
                if directories.setdefault(fid, str(path)) != str(path):
                    return "scope"
            if item.type == "file":
                count += 1
            if observed is not None and not receipt and item.type == "file":
                observed.append((fid, str(path), item.size))
            if item.type == "dir":
                # MP promotes a BDMV stream to the entire disc directory.
                # Leave full-disc handling to native monitoring only.
                if path.name.upper() == "BDMV" or len(pending) + len(visited) >= 128:
                    return "scope"
                pending.append((item, path, depth + 1))
            elif item.type == "file" and path.suffix.lower() in settings.RMT_MEDIAEXT:
                if not host.dispatcher.is_transfer_candidate_path(path):
                    if receipt and not movie:
                        continue
                    return "scope"
                if (not item.size or movie and (type(item.size) is not int or item.size < 0) or len(files) + len(candidates) >= 512
                        or "BDMV" in (part.upper() for part in path.parts)):
                    return "scope"
                if admission:
                    candidates.append(item)
                else:
                    files.append([str(path), fid])
    moved = {}
    prior = {}
    missing = selected - found - {fid for _, fid in known}
    if receipt:
        prior = earlier(db, host, root, selected, directories, since, upgrade, wash, known, movie=movie)
        if prior is None:
            return "history_mismatch"
        visible = {(item.path, str(item.fileid)) for item in candidates}
        for fid, path in prior.items():
            if renamed == (path, fid) and any(current == fid for _, current in visible):
                continue
            if (path, fid) in visible or [path, fid] in files or [path, fid] in known:
                continue
            if result := host.result(path, fid):
                parent = (result.src_fileitem or {}).get("parent_fileid")
                if (movie and parent and Path(path).parent.parent == root
                        and directories.get(str(parent)) != str(Path(path).parent)):
                    return "history_mismatch"
                moved[fid] = result
                files.append([path, fid])
            elif movie:
                return "history_mismatch"
        missing -= directories.keys()
    if missing and (not known or receipt):
        direct = _moved(host, root, missing, directories if receipt else None, movie=movie)
        if direct is None:
            return "history_mismatch"
        if movie:
            for fid, row in direct.items():
                latest = host.result(row.src, fid)
                if not latest or not latest.status or getattr(latest, "src", None) != row.src:
                    return "history_mismatch"
                direct[fid] = latest
        if receipt:
            if any(Path(row.src).is_relative_to(wash) != upgrade for row in direct.values()):
                return "scope"
            missing -= directories.keys()
        moved.update(direct)
        files.extend([row.src, fid] for fid, row in direct.items())
        if observed is not None:
            observed.extend((fid, row.src, (row.src_fileitem or {}).get("size")) for fid, row in direct.items())
        if missing - moved.keys():
            return "missing"
    if admission:
        from .admission import select
        # A moved video must pass the same exclusions and uniqueness check as
        # its visible siblings. A discarded receipt never authorizes a retry.
        if movie and moved:
            for path, fid in files:
                source = Path(path)
                history = moved[fid]
                if (not _same_source(history, path, fid) or history.status and not identity.matches(history, movie)
                        or fid in identifiers or len(candidates) >= 512 or identity.lane(source.relative_to(root))
                        or "BDMV" in (part.upper() for part in source.parts)
                        or not host.dispatcher.is_transfer_candidate_path(source)):
                    return "history_mismatch"
                size = history.src_fileitem.get("size")
                candidates.append(SimpleNamespace(path=path, fileid=fid, size=size))
                if listing is not None:
                    listing[fid] = [history.src_fileitem.get("parent_fileid"), path, size, "file"]
            count += len(files)
            files.clear()
        if stats is not None:
            stats.update(candidates=count, excluded=count, selected=0)
        files.extend(select(*admission, candidates, known, stats=stats, review=review))
        if movie:
            accepted = {fid for _, fid in files}
            if not prior.keys() <= accepted or (moved and accepted != moved.keys()):
                return "history_mismatch"
    if receipt and any(not any(Path(path).is_relative_to(base) for path, _ in [*files, *known])
                       for base in directories.values()):
        return "missing"
    if not files and not known:
        return "missing"
    # The native mover may already have emptied or removed a directory.
    # Keep its earlier manifest and require individual MP success evidence.
    if len(set(map(tuple, files))) != len(files):
        return "scope"
    pairs = list(dict.fromkeys(tuple(x) for x in [*known, *files]))
    if (len(pairs) > 512 or len({x[0] for x in pairs}) != len(pairs)
            or len({x[1] for x in pairs}) != len(pairs)):
        return "scope"
    return pairs, moved


def _span(row, dest):
    """Only unambiguous single-season episode or contiguous range evidence."""
    label = str(getattr(row, "seasons", None) or "") + str(getattr(row, "episodes", None) or "")
    pattern = r"(?i)(?<![A-Z0-9])S(\d{1,5})[ ._-]*E(\d{1,5})(?:\s*-\s*E?(\d{1,5}))?(?![A-Z0-9]|\s*-\s*E?\d)"
    evidence = set()
    for text in (label, Path(dest).stem):
        for season, first, last in re.findall(pattern, text):
            evidence.add((int(season), int(first), int(last or first)))
    if len(evidence) == 1:
        season, first, last = evidence.pop()
        if 0 < first <= last:
            return [season, first, last]
    return None


def _tables(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, request TEXT, files TEXT, created INTEGER);
        CREATE TABLE IF NOT EXISTS media_sizes (id TEXT PRIMARY KEY, peak INTEGER);
        CREATE TABLE IF NOT EXISTS sent (id TEXT, fid TEXT, PRIMARY KEY(id,fid));
        CREATE INDEX IF NOT EXISTS sent_fid ON sent(fid);
        CREATE TABLE IF NOT EXISTS row_admissions (id TEXT, fid TEXT, task TEXT PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS dispatch_facts (
            id TEXT, fid TEXT, attempts INTEGER, started INTEGER, outcome TEXT, retry INTEGER,
            PRIMARY KEY(id,fid));
        CREATE TABLE IF NOT EXISTS progress (
            id TEXT PRIMARY KEY, position INTEGER, evidence TEXT);
        CREATE TABLE IF NOT EXISTS deferred (
            id TEXT, fid TEXT, until INTEGER, PRIMARY KEY(id,fid));
        CREATE TABLE IF NOT EXISTS failures (id TEXT, fid TEXT, PRIMARY KEY(id,fid));
        CREATE TABLE IF NOT EXISTS rejected (id TEXT PRIMARY KEY, digest TEXT NOT NULL, reason TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS manual_attempts (
            id TEXT, grant TEXT PRIMARY KEY, baseline TEXT, size INTEGER, outcome TEXT, task TEXT, reason TEXT, original TEXT, previous_reason TEXT);
        CREATE INDEX IF NOT EXISTS manual_ticket ON manual_attempts(id);
        CREATE TABLE IF NOT EXISTS retired (id TEXT PRIMARY KEY);
    """)


def _save_plan(db, key, request, files, now):
    # Retain only opaque ticket IDs after the retention period. Late clients
    # cannot recreate a forgotten job when both queue and history are empty.
    with db:
        db.execute("INSERT OR IGNORE INTO retired SELECT id FROM jobs WHERE created<?", (now - 30*86400,))
        for table in ("jobs", "media_sizes", "sent", "progress", "deferred", "failures", "dispatch_facts", "manual_attempts", "row_admissions"):
            db.execute(f"DELETE FROM {table} WHERE id IN (SELECT id FROM retired)")
        db.execute("INSERT INTO jobs VALUES(?,?,?,?)", (key, request, json.dumps(files), now))


def _retry_block(db, key, fid, history, pending, *, series=False):
    """A missing plan is meaningful only alongside an intact ledger and MP reads."""
    if db.execute("""SELECT 1 FROM sent WHERE id=? OR fid=?
                     UNION ALL SELECT 1 FROM deferred WHERE id=? OR fid=?
                     UNION ALL SELECT 1 FROM dispatch_facts WHERE id=? OR fid=?
                     UNION ALL SELECT 1 FROM progress WHERE id=?
                     UNION ALL SELECT 1 FROM failures WHERE id=? OR fid=?
                     UNION ALL SELECT 1 FROM media_sizes WHERE id=?
                     UNION ALL SELECT 1 FROM receipt_scope WHERE id=?
                     UNION ALL SELECT 1 FROM source_moves WHERE fid=? LIMIT 1""",
                  (key, fid, key, fid, key, fid, key, key, fid, None if series else key, key, fid)).fetchone():
        return "prior_claim"
    if history:
        return "prior_history"
    if pending:
        return "in_queue"
    return None


def _season_digest(payload, *, review=False):
    fields = ("key", "folder", "ids", "upgrade", "parent", "media", "submitted", "expires", "batch", "season", "episodes")
    if review:
        fields += ("mode",)
    return sha256(json.dumps([payload.get(k) for k in fields], sort_keys=True).encode()).hexdigest()


def _closed_release(db, host, payload, listing, files):
    """A partial listing or an excluded video cannot certify an entire release."""
    from .cms_sync import _complete
    from .series import _labels
    batch, ids = payload["batch"], payload["ids"]
    inventory = {fid: (p, size) for fid, (_, p, size, kind) in listing.items() if kind == "file"}
    videos = {fid for fid, (p, _) in inventory.items() if Path(p).suffix.lower() in settings.RMT_MEDIAEXT}
    seasons = [_labels(Path(p).name) for p, _ in files]
    conflicts = {s for s, _ in payload["media"].get("layout", {}).get("conflicts", [])}
    if (not isinstance(batch, dict) or type(batch.get("count")) is not int or batch["count"] != 1
            or batch.get("digest") != sha256(payload["key"].encode()).hexdigest()
            or not set(ids) <= listing.keys() or videos != {fid for _, fid in files}
            or batch.get("bytes") is not None and (type(batch["bytes"]) is not int or batch["bytes"] <= 0)
            or batch.get("manifest") is not None and not batch["manifest"]
            or not _complete(batch, inventory, files, ids)
            or any(batch.get(field) is not None and not _complete({field: batch[field]}, inventory, files, ids)
                   for field in ("manifest", "bytes"))
            or any(type(size) is not int or size <= 0 for _, size in inventory.values())
            or any(len(labels) != 1 or 0 in labels or labels & conflicts for labels in seasons)
            or len(set().union(*seasons)) != 1):
        return False
    if db.execute("""SELECT 1 FROM jobs, json_each(jobs.files) AS file
                     WHERE json_extract(file.value, '$[1]') IN (SELECT value FROM json_each(?)) LIMIT 1""",
                  (json.dumps(sorted(videos)),)).fetchone():
        return False
    directories = [p for _, p, _, kind in listing.values() if kind == "dir"]
    if (host.active_under(directories)
            or any(host.history.list_success_by_src(p, storage="u115", recursive=True) for p in directories)):
        return False
    for path, fid in files:
        current = host.lookup(Path(path))
        if (not current or current.storage != "u115" or current.type != "file" or current.path != path
                or str(current.fileid) != fid or current.size != inventory[fid][1]
                or _retry_block(db, payload["key"], fid, host.history.get_by_src(path, storage="u115"),
                                host.pending(path), series=True)):
            return False
    return True


def _series_closed(db, key, known):
    """A directory can grow while waiting for coverage, not after settlement."""
    from .receipts import covered
    selection = None
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='cms_parts'").fetchone():
        batch = db.execute("""SELECT p.ready,d.batch,s.selection FROM cms_parts p
                              LEFT JOIN cms_delivery d ON d.batch=p.batch
                              LEFT JOIN receipt_scope s ON s.id=p.id WHERE p.id=?""", (key,)).fetchone()
        if batch:
            if batch[0] < 0 or batch[1]:
                return True
            selection = batch[2]
    row = db.execute("SELECT evidence FROM progress WHERE id=?", (key,)).fetchone()
    evidence = json.loads(row[0]) if row else {}
    failed = {r[0] for r in db.execute("SELECT fid FROM failures WHERE id=?", (key,))}
    if any(fid not in evidence and fid not in failed for _, fid in known):
        return False
    return not selection or not evidence or covered(selection, evidence.values())


def _mismatch():
    return {"state": "uncertain", "dispatch": "unknown", "reason": "history_mismatch"}


def _movie_details(path, name, size, extension):
    # The 115 listing's extension is an icon. Only compare the refreshed file or saved source.
    source = Path(path)
    return (name in (None, source.name) and (size is None or type(size) is int and size > 0)
            and (not extension or str(extension).casefold() == source.suffix[1:].casefold()))


def _same_source(row, path, fid):
    # Older MP histories only retain the ID. Reject contradicting source details when present.
    item = getattr(row, "src_fileitem", None) or {}
    return (str(item.get("fileid")) == fid and getattr(row, "src", path) == path
            and item.get("storage") in (None, "u115") and item.get("type") in (None, "file")
            and item.get("path") in (None, path)
            and _movie_details(path, item.get("name"), item.get("size"), item.get("extension")))


def _dispatch(db, host, plugin, wash, key, path, fid, expires, media, retry, journal, listing):
    later = db.execute("SELECT until FROM deferred WHERE id=? AND fid=?", (key, fid)).fetchone()
    if later and time.time() < later[0]:
        return
    current = host.lookup(Path(path))
    if (not current or current.type != "file" or current.storage != "u115"
            or str(current.fileid) != fid or current.path != path):
        return
    if media and media["kind"] == "tv" and listing is not None:
        parent, source, size, kind = listing.get(fid, (None,) * 4)
        if (source != path or kind != "file" or current.name != Path(path).name or current.size != size
                or getattr(current, "parent_fileid", None) and str(current.parent_fileid) != parent):
            return
    if media and media["kind"] == "movie":
        from .admission import _FEATURE_BYTES
        if (not _movie_details(path, current.name, current.size, current.extension)
                or current.size is None or current.size < _FEATURE_BYTES
                or listing is not None and current.size != listing[fid][2]):
            return
    with plugin._lock:
        if not plugin._bridge or plugin._root != wash or time.time() >= expires:
            return
    # Unknown outcomes (crash/exception) retain the claim. An explicit False
    # from the dispatcher did not admit this call. Recheck identity, queue and
    # history after MP's path-only 10 second TTL before trying again.
    with db:
        inserted = db.execute("""INSERT OR IGNORE INTO sent SELECT ?,?
                                WHERE NOT EXISTS (SELECT 1 FROM sent WHERE fid=?)""",
                              (key, fid, fid)).rowcount
        if inserted and media:
            db.execute("""INSERT INTO dispatch_facts VALUES(?,?,1,?,'reserved',?)
                          ON CONFLICT(id,fid) DO UPDATE SET attempts=attempts+1,
                          started=excluded.started, outcome='reserved'""", (key, fid, int(time.time()), int(retry)))
    if not inserted:
        return
    outcome = "unknown"
    try:
        journal.called += 1
        journal.started = int(time.time())
        if media:
            from .origin import delegation
            with delegation(db, key, current):
                ok = identity.dispatch(current, media)
        else:
            ok = host.dispatch(current)
        # MP can also return True after skipping a duplicate. Only the
        # admission repository can confirm that this source entered the queue.
        if ok is False:
            outcome = "declined"
        elif ok is True and media and media["kind"] == "movie" and host.admitted(db, key, fid, host.pending(path)):
            outcome = "accepted"
    finally:
        with db:
            if media:
                db.execute("UPDATE dispatch_facts SET outcome=? WHERE id=? AND fid=?", (outcome, key, fid))
            if outcome == "declined" and not retry:
                db.execute("DELETE FROM sent WHERE id=? AND fid=?", (key, fid))
                db.execute("INSERT OR REPLACE INTO deferred VALUES(?,?,?)", (key, fid, int(time.time()) + 12))


def _advance(db, host, plugin, wash, key, files, moved, upgrade, version, expires, *, journal, observed_status, cms=False, readonly=False, media=None, retry=False, listing=None):
    row = db.execute("SELECT position,evidence FROM progress WHERE id=?", (key,)).fetchone()
    start, evidence = (row[0], json.loads(row[1])) if row else (0, {})
    if evidence and media and media.get("layout", {}).get("positions"):
        from .series import mapped_span
        for path, fid in files:
            if fid in evidence and (expected := mapped_span(path, media)) and evidence[fid] != expected:
                return _mismatch()
    claimed = {r[0] for r in db.execute("SELECT fid FROM sent WHERE id=?", (key,))}
    deadline = time.monotonic() + 5
    previous = {r[0] for r in db.execute("SELECT fid FROM failures WHERE id=?", (key,))}
    failed = previous.copy()
    pending = False
    for offset in range(len(files)):
        i = (start + offset) % len(files)
        path, fid = files[i]
        if fid in evidence:
            continue
        failed.discard(fid)
        if fid in observed_status:
            result = observed_status[fid][0]
        elif fid in moved:
            result = moved[fid]
        elif media and media["kind"] == "movie":
            result = host.history.get_by_src(path, storage="u115")
        else:
            result = host.result(path, fid)
        if media and result and not host.owns(db, key, fid, result):
            return _mismatch()
        if media and media["kind"] == "movie" and result and not _same_source(result, path, fid):
            return _mismatch()
        if result and result.status:
            dest = (result.dest_fileitem or {}).get("path") or getattr(result, "dest", None)
            if dest and (not media or identity.matches(result, media, source=path)) and (not upgrade or Path(dest).stem.endswith(version(fid))):
                evidence[fid] = _span(result, dest)
                if media:
                    journal.matched(result)
            elif media:
                return _mismatch()
            else:
                failed.add(fid)
        elif cms and result and host.finished_failure(path, result):
            failed.add(fid)
        elif (observed_status[fid][1] if fid in observed_status else host.pending(path)):
            pending = True
        else:
            if media and result and result.status is not False:
                return _mismatch()
            if result:
                failed.add(fid)
            elif not readonly and fid not in claimed:
                # Finish the record we started. Checking the budget between
                # lookup and admission can skip the same boundary file forever.
                _dispatch(db, host, plugin, wash, key, path, fid, expires, media, retry, journal, listing)
        if time.monotonic() >= deadline:
            break
    with db:
        db.executemany("INSERT OR IGNORE INTO failures VALUES(?,?)", [(key, f) for f in failed - previous])
        db.executemany("DELETE FROM failures WHERE id=? AND fid=?", [(key, f) for f in previous - failed])
        db.execute("INSERT OR REPLACE INTO progress VALUES(?,?,?)",
                   (key, (i + 1) % len(files), json.dumps(evidence)))
    markers = {version(fid)[6:-1]: span for fid, span in evidence.items()} if upgrade else {}
    segments = {mark: span for mark, span in markers.items() if span}
    complete, total = len(evidence), len(files)
    state = "done" if complete == total else "failed" if failed and len(failed) + complete == total else "processing"
    dispatch = {}
    if media and media["kind"] == "movie" and state == "processing" and not complete:
        outcomes = {row[0] for row in db.execute("SELECT outcome FROM dispatch_facts WHERE id=?", (key,))}
        status = ("accepted" if "accepted" in outcomes else "pending" if pending else
                  "unknown" if outcomes & {"reserved", "unknown"} else "declined" if "declined" in outcomes else
                  "unknown" if claimed else "not_sent")
        dispatch["dispatch"] = status
        if status not in ("pending", "accepted"):
            state = "missing" if status == "not_sent" else "unavailable"
    return {"state": state, "markers": list(markers), "total": total, "completed": complete, **dispatch,
            **({"segments": segments} if segments else {})}


def _check(host, payload, wash):
    folders = payload.get("folders", {})
    if (not isinstance(folders, dict)
            or not set(folders).issubset({"movie", "series", "upgrade"})):
        return {"state": "scope"}
    if not host.roots or any(
        not isinstance(fid, str) or not _NUMBER.fullmatch(fid)
        or not _folder(host, fid, kind == "upgrade", wash)
        for kind, fid in folders.items()
    ):
        return {"state": "directory"}
    return {"state": "ready"}


def handoff(plugin, payload, version):
    if not compatible(payload):
        return {"state": "incompatible", "protocol": PROTOCOL}
    media = payload.get("media")
    if (isinstance(media, dict) and media.get("kind") == "movie" and payload.get("mode") != "prepare"
            and not isinstance(payload.get("movie_files"), list)):
        return {"state": "incompatible", "protocol": PROTOCOL}
    return {**_run(plugin, payload, version), "protocol": PROTOCOL}


def _run(plugin, payload, version):
    with plugin._lock:
        wash = plugin._root
        cms = getattr(plugin, "_cms", None) if "batch" in payload else None
        if not wash or not plugin._bridge:
            return {"state": "disabled"}
    if not _GUARD.acquire(timeout=5 if payload.get("mode") == "prepare" else 0):
        return {"state": "busy"}
    try:
        journal = Journal()
        reply = _handoff(plugin, payload, version, wash, cms, journal)
        try:
            journal.finish(payload, reply)
        except (OSError, sqlite3.Error, ValueError, TypeError):
            pass  # Diagnostic failures cannot alter MP's actual outcome.
        return reply
    finally:
        _GUARD.release()


def _handoff(plugin, payload, version, wash, cms, journal):
    try:
        host = Host()
        if payload.get("check") is True:
            result = _check(host, payload, wash)
            if payload.get("manual_movie") == 1 and result["state"] == "ready":
                result["manual_movie"] = 1
            return result
        media = payload.get("media")
        if "media" in payload and not identity.valid(media):
            return {"state": "scope"}
        if payload.get("mode") == "prepare":
            if (not media or type(payload.get("upgrade")) is not bool
                    or not isinstance(payload.get("folder"), str) or not _NUMBER.fullmatch(payload["folder"])):
                return {"state": "scope"}
            parent = _folder(host, payload["folder"], payload["upgrade"], wash)
            return identity.prepare(host, parent, media) if parent else {"state": "directory"}
        key, folder, ids, upgrade = (payload.get(k) for k in ("key", "folder", "ids", "upgrade"))
        if (not isinstance(key, str) or not re.fullmatch("[0-9a-f]{64}", key)
                or not isinstance(folder, str) or not _NUMBER.fullmatch(folder)
                or type(upgrade) is not bool or not isinstance(ids, list) or not 1 <= len(ids) <= 256
                or not all(isinstance(x, str) and _NUMBER.fullmatch(x) for x in ids)
                or len(set(ids)) != len(ids)):
            return {"state": "scope"}
        now = int(time.time())
        mode = payload.get("mode")
        expires = payload.get("expires")
        from .receipts import FOLLOW, previous
        submitted = payload.get("submitted")
        if submitted is not None and (type(submitted) is not int or not 0 < submitted <= now + 60):
            return {"state": "scope"}
        if mode in ("manual_check", "manual_submit", "manual_result"):
            from .manual import review
            return review(plugin, host, wash, payload, version, journal)
        review = mode == "series_check"
        certify = payload.get("season_review") is True and media and media["kind"] == "tv" and "batch" in payload
        if review and not certify:
            return {"state": "scope"}
        modern = bool((cms or review) and submitted is not None)
        if modern and "episodes" in payload:
            episodes = payload["episodes"]
            if (not isinstance(episodes, list) or len(episodes) > 10000 or type(payload.get("season")) is not int
                    or not all(type(n) is int and n > 0 for n in episodes)
                    or media and "numbering" in media and not set(episodes).issubset(media["numbering"]["episodes"])):
                return {"state": "scope"}
        confirmation = media and media["kind"] == "movie" and payload.get("movie_files")
        readonly = mode == "observe" and (modern or bool(confirmation))
        retry = mode == "retry"
        checking = retry or (readonly and "retry_since" in payload)
        if checking:
            since = payload.get("retry_since")
            batch = payload.get("batch")
            if (not modern or not media or media["kind"] != "movie" or len(ids) != 1
                    or type(since) is not int or type(expires) is not int
                    or not submitted <= expires - 3600 <= since <= now - 120 or now >= expires
                    or not isinstance(batch, dict) or batch.get("count") != 1
                    or batch.get("digest") != sha256(key.encode()).hexdigest()
                    or not isinstance(payload.get("movie_files"), list)
                    or len(payload["movie_files"]) != int(retry)):
                return {"state": "uncertain"}
        if (mode not in ("submit", "advance", "retry") and not readonly and not review
                or type(expires) is not int or not review and not now < expires + (FOLLOW-3600 if readonly and modern else 0)
                or review and (not modern or not submitted <= expires - 3600 <= now)
                or expires > now + 3660):
            return {"state": "uncertain"}
        binding = [folder, sorted(ids), upgrade, str(wash)]
        if media:
            if (not isinstance(payload.get("parent"), str)
                    or not _NUMBER.fullmatch(payload["parent"]) or payload.get("season", media["season"]) != media["season"]):
                return {"state": "scope"}
            binding.extend([media, payload["parent"]])
        request = json.dumps(binding, sort_keys=True)
        database = plugin.get_data_path() / "organize.sqlite3"
        if (checking or review) and not database.is_file():
            return {"state": "uncertain"}
        with closing(sqlite3.connect(database, timeout=2)) as db:
            # The native move observer can write while the source is being listed.
            ledger_version = db.execute("PRAGMA data_version").fetchone() if certify else None
            # A lost reply retries as submit. A sealed ticket can never dispatch again,
            # but its historical refusal is not permission to release today's reservation.
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            denial = (db.execute("SELECT digest,reason FROM rejected WHERE id=?", (key,)).fetchone()
                      if "rejected" in tables else None)
            sealed = bool(denial and denial[1] == "season_mismatch")
            if sealed and (not certify or mode not in ("submit", "series_check")
                           or submitted is None or denial[0] != _season_digest(payload)):
                return {"state": "scope"}
            recheck = review or sealed
            if checking or recheck:
                required = {"jobs", "sent", "retired", "rejected", "progress", "failures", "deferred", "media_sizes"}
                if (not required <= tables or not {"receipt_scope", "source_moves"} <= tables
                        or recheck and not {"trace_tasks", "trace_events", "dispatch_facts"} <= tables):
                    return {"state": "uncertain"}
            if recheck:
                original = season_origin(db, key, media["tmdb_id"], expires, expires + FOLLOW - 3600, now)
                if not original:
                    return {"state": "scope"}
            else:
                _tables(db)
            if media and not recheck:
                try:
                    journal.start(db, database, payload, mode, expires)
                except (sqlite3.Error, OSError):
                    pass
            if denial and not sealed:
                if denial[0] != sha256(request.encode()).hexdigest():
                    return {"state": "scope"}
                if payload.get("explain") is True:
                    return dict(state="rejected", reason=denial[1], key=key, media=media)
                return {"state": "missing"}
            row = db.execute("SELECT request,files,created FROM jobs WHERE id=?", (key,)).fetchone()
            if recheck and row:
                return {"state": "scope"}
            if checking and row:
                journal.blocked = "previous_plan"
                readonly = True
            legacy = False
            if row and row[0] != request:
                # A pre-layout plan may be reconciled, never expanded or replayed.
                if not media or "layout" not in media:
                    return {"state": "scope"}
                original = {k: v for k, v in media.items() if k != "layout"}
                if json.loads(row[0]) != [*binding[:4], original, payload["parent"]]:
                    return {"state": "scope"}
                legacy = readonly = True
            retired = db.execute("SELECT 1 FROM retired WHERE id=?", (key,)).fetchone()
            if ((not row and mode == "advance") or (row and now >= row[2] + (FOLLOW if readonly else 3600))
                    or bool(retired) != sealed):
                return {"state": "uncertain"}
            root = _folder(host, payload["parent"] if media else folder, upgrade, wash)
            detached = False
            if media and root:
                path = Path(root.path) / media["lane"]
                root = host.lookup(path)
                if root and (root.type != "dir" or root.storage != "u115" or Path(root.path) != path):
                    return {"state": "scope"}
                # MP may have cleaned the empty lane, or a later transfer
                # recreated it. Only reconcile the frozen sources in that case.
                detached = bool(row and (not root or str(root.fileid) != folder))
                if detached:
                    readonly = True
                elif root and str(root.fileid) != folder:
                    return {"state": "scope"}
            if root is None and not detached:
                return {"state": "directory"}
            known = json.loads(row[1]) if row else []
            base = path if detached else root.path
            if any(not Path(path).is_relative_to(base) or ".." in Path(path).parts
                   or Path(path).is_relative_to(wash) != upgrade for path, _ in known):
                return {"state": "scope"}
            moved = {}
            observed = [] if cms else None
            receipt = (db, previous(db, key), submitted) if modern or recheck else None
            files = known
            movie = media and media["kind"] == "movie"
            if movie and row:
                from .cms_sync import needs_confirmation
                # A pre-upgrade batch may have frozen unconfirmed leaves. Never replay it.
                review = cms and needs_confirmation(db, key, cms, wash)
                if review or payload["movie_files"]:
                    sources = sorted([fid, str(Path(source).relative_to(base))] for source, fid in known)
                    if not payload["movie_files"]:
                        return dict(state="sources", key=key, media=media, movie_files=sources, history_only=True)
                    if payload["movie_files"] != sources:
                        return _mismatch()
                    if review:
                        readonly = True
            closed = row and media and not movie and _series_closed(db, key, known)
            if closed:
                readonly = True
            # Frozen plans only follow their original source IDs.
            refresh = not closed and not legacy and not detached and (not row or not movie and set(ids) != {fid for _, fid in known})
            listing = {} if media and refresh else None
            if refresh:
                plan = _plan(host, root, set(ids), upgrade, wash, known, observed, receipt,
                             (db, key, media) if media else None, journal.selection, listing=listing, review=recheck)
                if isinstance(plan, str):
                    if plan == "history_mismatch" or (readonly and confirmation and plan == "missing"):
                        return _mismatch()
                    return {"state": plan}
                files, moved = plan
                if movie:
                    from .cms_sync import _complete
                    from .movie_labels import previously_excluded
                    batch = payload.get("batch")
                    if isinstance(batch, dict):
                        inventory = {i: (p, size) for i, (_, p, size, kind) in listing.items() if kind == "file"}
                        for field in ("manifest", "bytes"):
                            if batch.get(field) is not None and not _complete({field: batch[field]}, inventory, files, ids):
                                return _mismatch() if moved else {"state": "missing"}
                    # An unplanned old ticket has no durable selection record. For newly
                    # eligible labels require ROW's original arrival after this ruleset loaded.
                    if (not moved and not _MOVIE_RULES_LOADED < expires - 3600 <= now
                            and (journal.selection.get("small_rival")
                                 or any(previously_excluded(Path(p)) for p, _ in files))):
                        readonly = True
                        journal.blocked = "filtered"
            if media and not movie:
                from .series import clearly_wrong_season, select
                eligible = select(files, media)
                if journal.selection and len(eligible) != len(files):
                    journal.selection.update(selected=len(eligible),
                                             excluded=max(0, journal.selection["candidates"] - len(eligible)))
                # Never shrink a frozen manifest, or turn an old refusal into a dispatch.
                if (not eligible and not row and not moved and mode in ("submit", "series_check")
                        and clearly_wrong_season(files, media)
                        and not any(host.pending(p) or host.history.get_by_src(p, storage="u115") for p, _ in files)):
                    result = dict(state="scope", reason="season_mismatch", dispatch="not_sent", key=key, media=media)
                    batch = payload.get("batch")
                    if not isinstance(batch, dict) or batch.get("count") != 1:
                        return {"state": "scope"}
                    previous(db, key)  # Initialize receipt tables for a new ticket without CMS sync.
                    if (submitted is None or not submitted <= expires - 3600 <= now
                            or not _closed_release(db, host, payload, listing, files)):
                        return {"state": "scope"} if certify else result
                    digest = _season_digest(payload)
                    origin = sha256(json.dumps([digest, str(wash), listing], sort_keys=True).encode()).hexdigest()
                    if recheck and origin != original:
                        return {"state": "scope"}
                    journal.season_origin = origin
                    if certify:
                        with db:
                            db.execute("BEGIN IMMEDIATE")
                            if db.execute("PRAGMA data_version").fetchone() != ledger_version:
                                return {"state": "scope"}
                            if not sealed:
                                db.execute("INSERT INTO rejected VALUES(?,?,?)", (key, digest, "season_mismatch"))
                                db.execute("INSERT INTO retired VALUES(?)", (key,))
                        result["season_proof"] = _season_digest(payload, review=review)
                    return result
                if recheck:
                    return {"state": "scope"}
                if not eligible or not set(map(tuple, known)) <= set(map(tuple, eligible)):
                    return {"state": "scope"}
                # 1.8.1 could extend open directories, but would never admit
                # additions from a now mixed listing. Preserve that boundary.
                if (not _MOVIE_RULES_LOADED < expires - 3600 <= now
                        and (not row or "layout" not in media)
                        and any(identity.source_conflict(p, media) for p, _ in files)):
                    if not row:
                        return {"state": "scope"}
                    eligible, readonly = known, True
                files = eligible
            # Reuse MP reads only within this single observation. A later retry
            # checks again, as do native admission and the post-call proof.
            observed_status = {}
            if movie and not row and not moved and (readonly or checking):
                for source, fid in files:
                    history = host.history.get_by_src(source, storage="u115")
                    if history and (not _same_source(history, source, fid)
                                    or history.status and not identity.matches(history, media)):
                        journal.blocked = "prior_history"
                        return _mismatch()
                    queued = None if history and history.status else host.pending(source)
                    observed_status[fid] = (history, queued)
            has_evidence = any(history or queued for history, queued in observed_status.values())
            if movie and not row:
                # A top-level 115 ID may be a folder. Bind ROW's confirmation
                # to the exact leaves found again under this lane, never a path supplied by ROW.
                sources = sorted([fid, str(Path(path).relative_to(base))] for path, fid in files)
                if checking and not moved and not journal.blocked:
                    fid = files[0][1]
                    journal.blocked = _retry_block(db, key, fid, *observed_status[fid]) if len(files) == 1 else "no_clearance"
                    if journal.blocked:
                        readonly = True
                    elif readonly:
                        return dict(state="sources", key=key, media=media,
                                    movie_files=sources, retryable=True)
                # History and queue entries prove MP activity, not ROW's approval
                # of a visible leaf. Confirm it just like an already moved file.
                if moved or (readonly and has_evidence):
                    if moved:
                        journal.blocked = "prior_history"
                    if payload["movie_files"] == []:
                        return dict(state="sources", key=key, media=media,
                                    movie_files=sources, history_only=True)
                    if payload["movie_files"] != sources:
                        return _mismatch()
                    readonly = True
                elif payload["movie_files"] == [] and not readonly:
                    return dict(state="sources", key=key, media=media, movie_files=sources)
                elif (retry or not readonly or payload["movie_files"]) and payload["movie_files"] != sources:
                    return {"state": "scope"}
            if readonly and observed_status and not has_evidence:
                # A read-only poll cannot create a dispatchable plan.
                if journal.blocked == "filtered":
                    return {"state": "missing", "dispatch": "not_sent"}
                if confirmation:
                    return _mismatch()
                return {"state": "missing", "dispatch": "unknown" if checking else "not_sent"}
            if refresh:
                if not row:
                    if movie and not readonly:
                        for source, fid in files:
                            current = host.lookup(Path(source))
                            if (not current or current.storage != "u115" or current.type != "file"
                                    or current.path != source or str(current.fileid) != fid
                                    or current.size != listing[fid][2]
                                    or not _movie_details(source, current.name, current.size, current.extension)
                                    or getattr(current, "parent_fileid", None)
                                    and str(current.parent_fileid) != listing[fid][0]):
                                return {"state": "scope"}
                    _save_plan(db, key, request, files, now)
                elif len(files) > len(known):
                    with db:
                        db.execute("UPDATE jobs SET files=? WHERE id=?", (json.dumps(files), key))
            if any((m := identity.lane(path)) and (not media or m[0] != media["lane"]) for path, _ in files):
                return {"state": "scope"}
            if cms:
                from .cms_sync import register, settle
                if modern:
                    observed = [(fid, path, None) for path, fid in files]
                    if row and len(files) > len(known) and isinstance(payload["batch"], dict):
                        from .receipts import cancel
                        cancel(plugin, str(payload["batch"].get("digest")))
                sync = register(db, payload, cms, wash, files, observed, not row, expires,
                                directories=receipt[1] if modern else None)
            result = _advance(db, host, plugin, wash, key, files, moved, upgrade, version, expires,
                              journal=journal, observed_status=observed_status if readonly else {},
                              cms=bool(cms), readonly=readonly, media=media, retry=retry, listing=listing)
            if cms:
                if sync == "waiting" and result["state"] in ("done", "failed"):
                    sync = settle(db, payload["batch"]["digest"], host, plugin, version)
                if sync == "incomplete" and result["state"] in ("done", "failed"):
                    if payload["batch"].get("manifest") or payload["batch"].get("bytes"):
                        result["state"] = "processing"
                    else:
                        sync = "blocked"
                result["cms"] = sync
                if modern:
                    result["receipts"] = True
            if (result["state"] == "done" and len(files) > len(known)
                    and set(ids) != {fid for _, fid in files} and (not cms or sync == "blocked")):
                result["state"] = "processing"
            if media:
                result.update(media=media)
            return result
    except Exception:
        return {"state": "unavailable"}
