"""Bounded, local organizer timeline. No source paths, tickets or MP responses."""
from contextlib import closing
from hashlib import sha256
import json
import re
import sqlite3
import time


_COUNTS = ("candidates", "excluded", "selected", "attempts", "accepted", "completed", "total")
_MAX_AGE = 30 * 86400


def _event(body, at):
    event = json.loads(body)
    event.pop("season_origin", None)
    return dict(event, time=at)


def season_origin(db, key, mid, expires, deadline, now):
    """Only the original, uncontradicted refusal can authorize an old ticket check."""
    trace = "row-" + sha256(("row:" + key).encode()).hexdigest()[:20]
    rows = db.execute("""SELECT e.at,e.stage,e.body FROM trace_tasks t JOIN trace_events e ON e.trace=t.trace
                         WHERE t.trace=? AND t.kind='tv' AND t.mid=? AND t.deadline=? LIMIT 2""",
                      (trace, mid, deadline)).fetchall()
    if len(rows) != 1:
        return None
    at, stage, body = rows[0]
    event = json.loads(body)
    if (type(at) is not int or not max(expires - 3600, now - _MAX_AGE) <= at <= now or at >= expires
            or stage != "selection" or event.get("stage") != stage or event.get("mode") != "submit"
            or event.get("trace_id") != trace or event.get("kind") != "tv" or event.get("tmdb_id") != mid
            or event.get("state") != "blocked" or event.get("reason") != "season_mismatch"
            or any(type(event.get(k)) is not int or event[k] != 0 for k in ("attempts", "accepted", "selected", "retries"))
            or event.get("total") or event.get("completed")):
        return None
    return event.get("season_origin")


def _display(title, year):
    if (not isinstance(title, str) or not 1 <= len(title) <= 160 or not title.strip()
            or not title.isprintable() or re.search(r"[<>/\\@]|www\.|magnet:|(?:token|password|apikey)\s*[:=]", title, re.I)):
        return {}
    fields = {"title": title.strip()}
    if isinstance(year, str) and re.fullmatch(r"(?:18[89]|19\d|20\d)\d", year, re.ASCII):
        fields["year"] = year
    return fields


def records(plugin, trace_id=None, *, include_events=False):
    """Internal detail-page reader only. Opening a missing ledger cannot create it."""
    result = {"active": [], "history": []} if trace_id is None else {"records": []}
    with plugin._lock:
        if not plugin._bridge or not plugin._root:
            return result
        path = plugin.get_data_path() / "organize.sqlite3"
    now = int(time.time())
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=.5)) as db:
            if trace_id is not None:
                if isinstance(trace_id, str) and re.fullmatch(r"row-[a-f0-9]{20}", trace_id):
                    result["records"] = [_event(body, at) for at, body in db.execute(
                        "SELECT at,body FROM trace_events WHERE trace=? AND at>=? ORDER BY seq",
                        (trace_id, now - _MAX_AGE))]
                return result
            db.execute("BEGIN")
            rows = db.execute("""SELECT e.at,e.body,t.title,t.year,t.deadline FROM trace_tasks t
                JOIN trace_events e ON e.seq=(SELECT MAX(seq) FROM trace_events WHERE trace=t.trace)
                WHERE e.at>=? ORDER BY e.seq DESC""", (now - _MAX_AGE,)).fetchall()
            for at, body, title, year, deadline in rows:
                row = _event(body, at)
                active = (deadline > now and row["state"] not in ("done", "failed")
                          and (row["state"] != "blocked" or row["stage"] == "retry"))
                if not active and len(result["history"]) >= 50:
                    continue
                fields = _display(title, year)
                result["active" if active else "history"].append({**row, **fields})
            if include_events:
                selected = {row["trace_id"]: row for group in result.values() for row in group}
                for trace, at, body in db.execute("""SELECT trace,at,body FROM trace_events
                        WHERE trace IN (SELECT value FROM json_each(?)) AND at>=? ORDER BY seq""",
                        (json.dumps(list(selected)), now - _MAX_AGE)):
                    selected[trace].setdefault("events", []).append(_event(body, at))
    except (OSError, sqlite3.Error, TypeError, ValueError, KeyError):
        pass
    return result


class Journal:
    def __init__(self):
        self.path = None
        self.selection = {}
        self.season_origin = None
        self.called = 0
        self.blocked = None
        self.history = {}
        self.started = None

    def start(self, db, path, payload, mode, expires):
        media = payload["media"]
        self.key = payload["key"]
        self.trace = "row-" + sha256(("row:" + self.key).encode()).hexdigest()[:20]
        self.base = dict(trace_id=self.trace, kind=media["kind"], tmdb_id=media["tmdb_id"], mode=mode)
        fields = _display(payload.get("title"), payload.get("year"))
        db.executescript("""
            CREATE TABLE IF NOT EXISTS trace_tasks (
                trace TEXT PRIMARY KEY, kind TEXT, mid TEXT, title TEXT, year TEXT, deadline INTEGER);
            CREATE TABLE IF NOT EXISTS trace_events (
                seq INTEGER PRIMARY KEY, trace TEXT, at INTEGER, stage TEXT, body TEXT);
            CREATE INDEX IF NOT EXISTS trace_seq ON trace_events(trace,seq);
        """)
        with db:
            db.execute("""INSERT INTO trace_tasks VALUES(?,?,?,?,?,?)
                ON CONFLICT(trace) DO UPDATE SET title=excluded.title,year=excluded.year
                WHERE excluded.title IS NOT NULL AND kind=excluded.kind AND mid=excluded.mid
                AND (title IS NOT excluded.title OR year IS NOT excluded.year)""",
                (self.trace, media["kind"], media["tmdb_id"], fields.get("title"), fields.get("year"),
                 expires + (86400 - 3600 if "batch" in payload else 0)))
        bound = db.execute("SELECT kind,mid FROM trace_tasks WHERE trace=?", (self.trace,)).fetchone()
        if bound == (media["kind"], media["tmdb_id"]):
            self.path = path

    def matched(self, result):
        # Reuse a source and work match already verified by the organizer.
        self.history = _display(getattr(result, "title", None), getattr(result, "year", None))

    def finish(self, payload, reply):
        if not self.path:
            return
        now = int(time.time())
        with closing(sqlite3.connect(self.path.resolve().as_uri() + "?mode=rw", uri=True, timeout=1)) as db, db:
            if self.history:
                db.execute("UPDATE trace_tasks SET title=?, year=? WHERE trace=? AND title IS NULL",
                           (self.history["title"], self.history.get("year"), self.trace))
            prior = db.execute("SELECT body FROM trace_events WHERE trace=? ORDER BY seq DESC LIMIT 1",
                               (self.trace,)).fetchone()
            previous = json.loads(prior[0]) if prior else {}
            counts = {k: previous.get(k) for k in _COUNTS}
            counts.update({k: self.selection[k] for k in _COUNTS if k in self.selection})
            counts.update({k: reply[k] for k in ("completed", "total") if k in reply})
            facts = db.execute("SELECT attempts,outcome,retry FROM dispatch_facts WHERE id=?", (self.key,)).fetchall()
            claims = db.execute("SELECT COUNT(*) FROM sent WHERE id=?", (self.key,)).fetchone()[0]
            if claims > len(facts) or any(status == "reserved" for _, status, _ in facts):
                counts.update(attempts=None, accepted=None, retries=None)
            else:
                counts.update(attempts=sum(n for n, _, _ in facts),
                              retries=sum(n - 1 + retry for n, _, retry in facts),
                              accepted=None if any(s == "unknown" for _, s, _ in facts)
                              else sum(s == "accepted" for _, s, _ in facts))
            mode = self.base["mode"]
            events = []
            def emit(stage, state, reason):
                event = dict(self.base, **counts, stage=stage, state=state, reason=reason, time=now)
                if stage == "selection" and state in ("ready", "missing", "ambiguous"):
                    event.update(completed=None, total=None)
                    if self.called:
                        event.update(attempts=previous.get("attempts", 0), accepted=previous.get("accepted", 0),
                                     retries=previous.get("retries", 0))
                events.append(event)

            state = reply["state"]
            wrong_season = state == "scope" and reply.get("reason") == "season_mismatch"
            if self.selection and not wrong_season:
                if self.selection.get("ambiguous"):
                    emit("selection", "ambiguous", "multiple_features")
                elif counts["selected"]:
                    emit("selection", "ready", "single_feature" if counts["selected"] == 1 else "matched_set")
                else:
                    emit("selection", "missing", "filtered" if counts["candidates"] else "no_source")
            if mode == "observe":
                reason = "expired" if now >= payload["expires"] else "read_only"
                emit("observe", "pending" if reply.get("dispatch") == "pending" else "unknown", reason)
            if reply.get("retryable"):
                emit("retry", "ready", "eligible")
            elif mode == "retry" or "retry_since" in payload:
                if self.called:
                    emit("retry", "attempted", "single_retry")
                else:
                    reason = self.blocked or ("source_changed" if state == "scope" else
                                              "multiple_features" if self.selection.get("ambiguous") else
                                              "filtered" if counts["candidates"] and not counts["selected"] else
                                              "no_source" if state == "missing" else "no_clearance")
                    emit("retry", "blocked", reason)
            if self.called:
                emit("dispatch", "attempted", "mp_call")
                events[-1].update(time=self.started, accepted=None)
            if reply.get("reason") == "history_mismatch":
                emit("history", "unknown", "history_mismatch")
            elif state in ("done", "failed"):
                emit("history", state, "history_match" if state == "done" else "history_failed")
            elif state in ("scope", "directory", "uncertain", "rejected"):
                emit("selection", "blocked", "season_mismatch" if wrong_season else state)
            elif state != "sources":
                status = reply.get("dispatch")
                if status in ("accepted", "pending", "unknown", "declined", "not_sent"):
                    emit("dispatch", status, {"accepted": "mp_admission", "pending": "in_queue",
                         "unknown": "no_proof", "declined": "mp_declined", "not_sent": "no_submission"}[status])
                elif state == "unavailable":
                    emit("dispatch", "unknown", "mp_unavailable")
                elif state == "processing":
                    emit("history", "pending" if counts["completed"] else "unknown", "await_history")
                elif not self.selection:
                    emit("selection", "missing", "no_source")
            if payload.get("diagnostics") is True:
                reply["diagnostics"] = events
            changed = False
            for event in events:
                saved = {k: v for k, v in event.items() if k != "time"}
                if self.season_origin and event["reason"] == "season_mismatch":
                    saved["season_origin"] = self.season_origin
                body = json.dumps(saved, sort_keys=True)
                last = db.execute("SELECT body FROM trace_events WHERE trace=? AND stage=? ORDER BY seq DESC LIMIT 1",
                                  (self.trace, event["stage"])).fetchone()
                if last and last[0] == body and not (changed and event is events[-1]):
                    continue
                db.execute("INSERT INTO trace_events(trace,at,stage,body) VALUES(?,?,?,?)",
                           (self.trace, event["time"], event["stage"], body))
                changed = True
            if changed:
                db.execute("""DELETE FROM trace_events WHERE trace=? AND seq NOT IN
                           (SELECT seq FROM trace_events WHERE trace=? ORDER BY seq DESC LIMIT 64)""",
                           (self.trace, self.trace))
                db.execute("DELETE FROM trace_events WHERE at<?", (now - _MAX_AGE,))
                db.execute("""DELETE FROM trace_tasks WHERE trace NOT IN
                    (SELECT e.trace FROM trace_events e JOIN trace_tasks t ON e.trace=t.trace
                     GROUP BY e.trace ORDER BY (t.deadline>? AND
                        (e.stage='retry' OR json_extract(e.body,'$.state') NOT IN ('done','failed','blocked')))
                        DESC, MAX(e.seq) DESC LIMIT 2048)""", (now,))
                db.execute("DELETE FROM trace_events WHERE trace NOT IN (SELECT trace FROM trace_tasks)")
