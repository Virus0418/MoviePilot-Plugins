"""On-demand protocol-4 extension. No callbacks or independent scheduler."""
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3
import time

from . import identity, organize
from .receipts import previous


def failure(row):
    """Only return an enumerated reason. MP errors may contain private paths or URLs."""
    text = str(getattr(row, "errmsg", "") or "").casefold()
    for reason, terms in (
        ("space", ("空间不足", "no space left", "disk full")),
        ("permission", ("权限不足", "拒绝访问", "permission denied")),
        ("recognition", ("未识别", "无法识别", "识别失败")),
        ("destination", ("目标文件已存在", "目标已存在")),
        ("lost", ("源文件不存在", "找不到源文件")),
    ):
        if any(term in text for term in terms):
            return reason
    stage = getattr(row, "failure_stage", None)
    return stage if stage in ("recognition", "planning", "transfer", "source_access", "destination_access",
                              "overwrite", "downloader_cleanup", "execution") else "failed"


def review(plugin, host, wash, request, version, journal):
    key, media = request["key"], request.get("media") or {}
    reply = dict(key=key, media=media, manual_movie=1, grant=request.get("grant"))
    database = plugin.get_data_path() / "organize.sqlite3"
    try:
        with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=rw", uri=True, timeout=2)) as db:
            result = inspect(db, database, plugin, host, wash, request, version, journal)
        if request.get("mode") == "manual_submit" and not journal.called and result["state"] != "done":
            result["not_sent"] = True
        return {**reply, **result}
    except Exception:
        return dict(reply, state="unknown" if journal.called else "query_failed")


def inspect(db, database, plugin, host, wash, request, version, journal):
    key, media, ids, folder, parent, upgrade, mode = (
        request[k] for k in ("key", "media", "ids", "folder", "parent", "upgrade", "mode"))
    arrival, submitted = request["arrival"], request["submitted"]
    trace = "row-" + sha256(("row:" + key).encode()).hexdigest()[:20]
    if (not identity.valid(media) or media["kind"] != "movie" or not organize._NUMBER.fullmatch(parent)
            or type(arrival) is not int or type(submitted) is not int or not 0 < submitted <= arrival <= time.time() + 60
            or type(request.get("manual_movie")) is not int or request.get("manual_movie") != 1
            or request.get("expires") != arrival + 3600):
        return {"state": "source"}
    binding = json.dumps([folder, sorted(ids), upgrade, str(wash), media, parent], sort_keys=True)
    job = db.execute("SELECT request,files FROM jobs WHERE id=?", (key,)).fetchone()
    if job and job[0] != binding or db.execute("SELECT 1 FROM retired WHERE id=?", (key,)).fetchone():
        return {"state": "changed"}
    refusal = db.execute("SELECT reason FROM rejected WHERE id=?", (key,)).fetchone()
    if refusal:
        return {"state": "failed", "reason": "conflict"}
    root = organize._folder(host, parent, upgrade, wash)
    if not root:
        return {"state": "changed"}
    lane = Path(root.path) / media["lane"]
    known = json.loads(job[1]) if job else []
    if job and len(known) != 1:
        return {"state": "multiple"}
    trace_work = db.execute("SELECT kind,mid FROM trace_tasks WHERE trace=?", (trace,)).fetchone()
    if trace_work and trace_work != ("movie", media["tmdb_id"]):
        return {"state": "source"}
    if not job:
        events = [json.loads(body) for body, in db.execute(
            "SELECT body FROM trace_events WHERE trace=? ORDER BY seq", (trace,))]
        # An untouched ticket needs affirmative ROW evidence and an intact ledger.
        # An orphaned trace or missing events on a known ticket cannot prove no dispatch.
        if bool(trace_work) != bool(events) or (not events and request.get("pristine") is not True):
            return {"state": "source"}
        if any(e.get("attempts") != 0 or e.get("accepted") != 0 or e["state"] in
                ("accepted", "pending", "failed", "done", "attempted", "declined") or e["reason"] in
                ("history_mismatch", "mp_unavailable", "no_proof", "in_queue") for e in events):
            return {"state": "unknown"}
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {"source_moves", "receipt_scope", "dispatch_facts", "sent", "progress", "failures",
            "deferred", "media_sizes"} <= tables:
        return {"state": "source"}
    organize._tables(db)
    last = db.execute("""SELECT grant,baseline,size,outcome,task FROM manual_attempts
                         WHERE id=? ORDER BY rowid DESC LIMIT 1""", (key,)).fetchone()
    if mode == "manual_result" and (not last or request.get("grant") != last[0]):
        return {"state": "unknown"}
    if not job and last:
        return {"state": "unknown"}
    directories = previous(db, key)
    listing, stats = {}, {}
    prior = None
    if job:
        path, fid = known[0]
        if not valid_path(path, fid, lane) or occupied(db, key, fid):
            return {"state": "changed"}
        prior = host.history.get_by_src(path, storage="u115")
        if prior and not host.owns(db, key, fid, prior):
            return {"state": "changed"}
        result = status(host, path, fid, lane, media, prior, last, version, upgrade)
        if result:
            if result["state"] == "done":
                return complete(db, plugin, host, request, version, journal, database, result)
            return result
        facts = db.execute("SELECT outcome FROM dispatch_facts WHERE id=? AND fid=?", (key, fid)).fetchone()
        progress = db.execute("SELECT evidence FROM progress WHERE id=?", (key,)).fetchone()
        if progress and json.loads(progress[0]):
            return {"state": "changed"}
        if not prior and facts != ("declined",):
            return {"state": "unknown"}
        if prior and not getattr(prior, "id", None):
            return {"state": "unknown"}
        reason = failure(prior) if prior else "declined"
        if last and last[3] == "declined" and revision(prior) == last[1]:
            reason = "declined"
        if last:
            with db:
                db.execute("UPDATE manual_attempts SET reason=? WHERE grant=?", (reason, last[0]))
        if mode == "manual_result":
            journal.start(db, database, request, mode, request["expires"])
            return {"state": "failed", "reason": reason}
    directory = host.lookup(lane)
    if (not directory or directory.storage != "u115" or directory.type != "dir"
            or str(directory.fileid) != folder or Path(directory.path) != lane):
        return {"state": "changed"}
    plan = organize._plan(host, directory, set(ids), upgrade, wash, [], None,
                          (db, directories, submitted), (db, key, media), stats, listing=listing,
                          renamed=tuple(known[0]) if prior else None)
    if stats.get("ambiguous"):
        return {"state": "multiple"}
    if isinstance(plan, str):
        return {"state": "missing" if plan == "missing" else "changed"}
    files, moved = plan
    if len(files) != 1:
        return {"state": "multiple"}
    path, fid = files[0]
    if (not valid_path(path, fid, lane) or occupied(db, key, fid)
            or job and fid != known[0][1]):
        return {"state": "changed"}
    selected = [[fid, str(Path(path).relative_to(lane))]]
    history = host.history.get_by_src(path, storage="u115")
    if history and not host.owns(db, key, fid, history):
        return {"state": "changed"}
    result = status(host, path, fid, lane, media, history, last, version, upgrade)
    if result:
        return result
    if not job and (moved or organize._retry_block(db, key, fid, None, None)):
        return {"state": "unknown"}
    if history and (not job or path != known[0][0] or revision(history) != revision(prior)):
        # A failure from an unrelated task is never authority to retry it.
        return {"state": "changed"}
    if any(row.status and (row.src == path or str((row.src_fileitem or {}).get("fileid")) == fid)
           for row in host.history.list_success_by_src(str(lane), storage="u115", recursive=True)):
        return {"state": "changed"}
    current = host.lookup(Path(path))
    if (not current or current.type != "file" or current.storage != "u115" or current.path != path
            or str(current.fileid) != fid or current.name != Path(path).name or type(current.size) is not int
            or current.size <= 0 or fid not in listing or listing[fid][1:] != [path, current.size, "file"]
            or not organize._movie_details(path, current.name, current.size, current.extension)
            or getattr(current, "parent_fileid", None) and str(current.parent_fileid) != listing[fid][0]
            or last and last[2] != current.size
            or prior and (prior.src_fileitem or {}).get("size") not in (None, current.size)):
        return {"state": "changed"}
    original = db.execute("SELECT original FROM manual_attempts WHERE id=? ORDER BY rowid LIMIT 1", (key,)).fetchone()
    original = original[0] if original else Path(known[0][0] if job else path).name
    if request.get("manifest") is not None or request.get("download_bytes") is not None:
        from .cms_sync import _complete
        inventory = {i: (p, size) for i, (_, p, size, kind) in listing.items() if kind == "file"}
        for field, name in (("manifest", "manifest"), ("download_bytes", "bytes")):
            if request.get(field) is not None and not _complete({name: request[field]}, inventory, files, ids):
                # A frozen ID and old name can still prove the original manifest after a rename.
                if not job or not _complete({name: request[field]}, {**inventory, fid: (original, current.size)}, files, ids):
                    return {"state": "changed"}
    baseline = revision(prior)
    # A source offer backed by a trace cannot be reused after that trace disappears.
    stamp = sha256(json.dumps([binding, listing, baseline, last, bool(trace_work)], sort_keys=True).encode()).hexdigest()
    if mode == "manual_check":
        return dict(state="sources", movie_files=selected, size=current.size, stamp=stamp,
                    retry=bool(job), previous=last[0] if last else None)
    until, grant = request["until"], request["grant"]
    if (type(until) is not int or not time.time() < until <= time.time() + 30
            or not re.fullmatch("[0-9a-f]{32}", grant)
            or request["stamp"] != stamp or request["movie_files"] != selected or request["size"] != current.size):
        return {"state": "changed"}
    journal.start(db, database, request, mode, request["expires"])
    journal.selection = stats
    with plugin._lock:
        if not plugin._bridge or plugin._root != wash:
            return {"state": "changed"}
        config = plugin._cms
    check = host.history.get_by_src(path, storage="u115")
    if (revision(check) != revision(history) or check and not host.finished_failure(path, check)
            or not check and host.pending(path) or host.active_under([lane]) or time.time() >= until):
        return {"state": "unknown"}
    # Commit the exact grant and its baseline before any external effect. A crash can only be observed.
    with db:
        db.execute("BEGIN IMMEDIATE")
        if (db.execute("SELECT grant FROM manual_attempts WHERE id=? ORDER BY rowid DESC LIMIT 1", (key,)).fetchone()
                != (last[:1] if last else None) or occupied(db, key, fid)
                or db.execute("SELECT 1 FROM manual_attempts WHERE grant=?", (grant,)).fetchone()
                or db.execute("SELECT request,files FROM jobs WHERE id=?", (key,)).fetchone() != job):
            return {"state": "unknown"}
        db.execute("INSERT INTO manual_attempts VALUES(?,?,?,?,'reserved',NULL,NULL,?,?)",
                   (key, grant, baseline, current.size, original, reason if job else None))
        db.execute("""INSERT INTO jobs VALUES(?,?,?,?) ON CONFLICT(id) DO UPDATE SET files=excluded.files""",
                   (key, binding, json.dumps(files), int(time.time())))
        db.execute("INSERT OR IGNORE INTO sent VALUES(?,?)", (key, fid))
        db.execute("""INSERT INTO dispatch_facts VALUES(?,?,1,?,'reserved',0)
                      ON CONFLICT(id,fid) DO UPDATE SET attempts=attempts+1,
                      started=excluded.started, outcome='reserved'""", (key, fid, int(time.time())))
    if config and request.get("batch") and time.time() < arrival + 86400:
        from .cms_sync import register
        register(db, request, config, wash, files, [(fid, path, None)], not job, request["expires"],
                 directories=directories)
    task = getattr(history, "transfer_task_id", None)
    journal.called += 1
    journal.started = int(time.time())
    from .origin import delegation
    with delegation(db, key, current):
        ok = host.retry_failed(task) if task else identity.dispatch(current, media)
    admitted = host.pending(path)
    if not host.admitted(db, key, fid, admitted):
        admitted = None
    outcome = "declined" if ok is False else "accepted" if ok is True and admitted else "unknown"
    with db:
        db.execute("UPDATE manual_attempts SET outcome=?,task=? WHERE grant=?", (outcome, admitted, grant))
        db.execute("UPDATE dispatch_facts SET outcome=? WHERE id=? AND fid=?", (outcome, key, fid))
    return dict(state="processing", dispatch=outcome)


def valid_path(path, fid, lane):
    return Path(path).is_relative_to(lane) and ".." not in Path(path).parts and organize._NUMBER.fullmatch(fid)


def occupied(db, key, fid):
    return db.execute("""SELECT 1 FROM sent WHERE fid=? AND id<>?
                         UNION ALL SELECT 1 FROM dispatch_facts WHERE fid=? AND id<>?
                         UNION ALL SELECT 1 FROM jobs j, json_each(j.files) f
                         WHERE j.id<>? AND json_extract(f.value,'$[1]')=? LIMIT 1""",
                      (fid, key, fid, key, key, fid)).fetchone()


def revision(row):
    if row is not None:
        return json.dumps([getattr(row, "id", None), getattr(row, "transfer_task_id", None),
                           getattr(row, "transfer_settlement_revision", None), row.status])


def status(host, path, fid, lane, media, row, last, version, upgrade):
    if row:
        if not organize._same_source(row, path, fid):
            return {"state": "changed"}
        if last and last[4] and getattr(row, "transfer_task_id", None) and last[4] != row.transfer_task_id:
            return {"state": "pending" if host.pending(path) == last[4] else "changed"}
        if row.status is True:
            dest = (row.dest_fileitem or {}).get("path") or getattr(row, "dest", None)
            if (not identity.matches(row, media) or not dest or not Path(dest).is_absolute()
                    or ".." in Path(dest).parts or upgrade and not Path(dest).stem.endswith(version(fid))):
                return {"state": "changed"}
            return dict(state="done", movie_files=[[fid, str(Path(path).relative_to(lane))]],
                        markers=[version(fid)[6:-1]] if upgrade else [])
        if row.status is not False or getattr(row, "media_id", None) and not identity.matches(row, media):
            return {"state": "changed"}
        if not host.finished_failure(path, row):
            return {"state": "pending"}
        if last and last[1] and last[3] != "declined":
            old_id, old_task, old_revision, _ = json.loads(last[1])
            if (not getattr(row, "id", None) or row.id < old_id or row.id == old_id and
                    (not old_task or old_task != getattr(row, "transfer_task_id", None)
                     or not old_revision or (getattr(row, "transfer_settlement_revision", None) or 0) <= old_revision)):
                return {"state": "unknown"}
        if getattr(row, "transfer_task_id", None) and not host.bound_failure(row, media, fid):
            return {"state": "changed"}
    elif host.pending(path):
        return {"state": "pending"}
    if host.active_under([lane]):
        return {"state": "pending"}


def complete(db, plugin, host, request, version, journal, database, result):
    journal.start(db, database, request, request["mode"], request["expires"])
    with db:
        db.execute("""UPDATE manual_attempts SET reason='done' WHERE rowid=(
            SELECT MAX(rowid) FROM manual_attempts WHERE id=?) AND reason IS NULL""", (request["key"],))
    if request.get("batch") and db.execute("SELECT 1 FROM sqlite_master WHERE name='cms_parts'").fetchone():
        from .cms_sync import settle
        part = db.execute("SELECT batch FROM cms_parts WHERE id=?", (request["key"],)).fetchone()
        if part and part[0] == request["batch"]["digest"]:
            if request["mode"] == "manual_result":
                result["cms"] = settle(db, part[0], host, plugin, version)
            elif delivery := db.execute("SELECT outcome FROM cms_delivery WHERE batch=?", part).fetchone():
                result["cms"] = delivery[0]
    return result
