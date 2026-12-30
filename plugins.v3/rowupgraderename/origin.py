"""Carry the initiating command through MP 3.2.x admission and worker replay."""
from contextlib import closing, contextmanager
from dataclasses import replace
from functools import wraps
from pathlib import Path
import sqlite3
from threading import local
from uuid import uuid4

from app.sdk.logging import logger

from .identity import lane

_current = local()
_OPTION = "rowupgraderename_origin"


@contextmanager
def _scope(name, value):
    previous = getattr(_current, name, None)
    setattr(_current, name, value)
    try:
        yield
    finally:
        setattr(_current, name, previous)


def _source(item):
    return item.storage, item.path, item.fileid


def delegation(db, key, item):
    return _scope("delegation", (db, key, _source(item)))


def native(item):
    source = getattr(_current, "native", None)
    return bool(source and item and source == _source(item))


def delegated_event(plugin, event_key, fid):
    # Durable events can arrive after restart, outside the worker's execution context.
    parts = event_key.split(":") if isinstance(event_key, str) else []
    if len(parts) != 5 or parts[0] != "transfer.result" or not fid:
        return False
    path = plugin.get_data_path() / "organize.sqlite3"
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=.5)) as db:
            return bool(db.execute("SELECT 1 FROM row_admissions WHERE task=? AND fid=?", (parts[1], fid)).fetchone())
    except (OSError, sqlite3.Error):
        return False


def _manual(original):
    @wraps(original)
    def request(self, transfer_kwargs, selected_fileitems, *args, **kwargs):
        selected = selected_fileitems if selected_fileitems is not None else [transfer_kwargs["fileitem"]]
        with _scope("selected", tuple(selected)):
            return original(self, transfer_kwargs, selected_fileitems, *args, **kwargs)
    return request


def _selected(item):
    return any(src.storage == item.storage and src.path and (
        src.path == item.path and (not src.fileid or src.fileid == item.fileid)
        or src.type == "dir" and Path(src.path) in Path(item.path).parents)
        for src in getattr(_current, "selected", None) or ())


def _admission(original):
    @wraps(original)
    def admit(self, task):
        item, plan = task.fileitem, task.planning_input
        if not plan or not item or item.storage != "u115" or not item.path or not lane(item.path):
            return original(self, task)
        delegated = getattr(_current, "delegation", None)
        if delegated and not task.manual and _source(item) == delegated[2]:
            # A different ROW request must not acquire an old task via MP's input deduplication.
            source = "row:" + uuid4().hex
        elif not delegated and task.manual is True and _selected(item):
            source = "mp_manual"
        else:
            return original(self, task)
        # MP fingerprints these options before admission, including on concurrent submissions.
        task.bind_planning_input(replace(plan, options={**plan.options, _OPTION: source}))
        admission = original(self, task)
        if delegated:
            db, key, _ = delegated
            try:
                with db:
                    db.execute("INSERT INTO row_admissions VALUES(?,?,?)", (key, item.fileid, admission.task_id))
            except sqlite3.Error:
                # MP already owns the task. Keep the sent reservation, never report a refusal.
                logger.warning("ROW 未能保存 MP 受理编号，保留防重记录，等待人工核对。")
        return admission
    return admit


def _execution(original):
    @wraps(original)
    def execute(self, task, *args, **kwargs):
        plan = task.planning_input
        source = None
        if (task.preview and task.manual is True and task.fileitem.storage == "u115"
                and lane(task.fileitem.path or "") and _selected(task.fileitem)):
            source = _source(task.fileitem)
        elif (task.admission_task_id and task.manual is True and plan
                and plan.options.get(_OPTION) == "mp_manual" and plan.options.get("manual") is True):
            source = tuple(plan.source_fileitem.get(k) for k in ("storage", "path", "fileid"))
        with _scope("native", source):
            return original(self, task, *args, **kwargs)
    return execute


def hooks():
    from app.chain.transfer.execution import TransferExecutionOwner
    from app.chain.transfer.history import TransferHistoryOwner
    return ((TransferHistoryOwner, "_run_manual_transfer_request", _manual),
            (TransferExecutionOwner, "_TransferChain__admit_transfer", _admission),
            (TransferExecutionOwner, "_TransferChain__handle_transfer", _execution))
