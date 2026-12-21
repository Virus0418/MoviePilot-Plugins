"""TMDB-bound 115 lanes. Never infer a work from an untrusted file name."""
import re
from pathlib import Path
from threading import RLock
from weakref import WeakSet
from functools import wraps

_LANE = re.compile(r"ROW-TMDB-(movie|tv)-([1-9][0-9]{0,14})-S([0-9]{1,5})-[a-f0-9]{16}")
_LOCK = RLock()


def lane(path):
    for part in Path(path).parts:
        if match := _LANE.fullmatch(part):
            return match
    return None


def install(owner):
    # MP 3.2.x has no pre-recognition event carrying the source path. Its
    # poller, catch-up and retry all call this one dispatcher entry point.
    from app.monitor.dispatcher import TransferDispatcher
    with _LOCK:
        original = TransferDispatcher.handle_file
        if getattr(original, "_row_lanes", False) is True:
            original._row_owners.add(owner)
            return

        @wraps(original)
        def guarded(self, storage, event_path, *args, **kwargs):
            if storage == "u115" and lane(event_path):
                return False
            return original(self, storage, event_path, *args, **kwargs)

        guarded._row_lanes = True
        guarded._row_owners = WeakSet([owner])
        TransferDispatcher.handle_file = guarded


def uninstall(owner):
    from app.monitor.dispatcher import TransferDispatcher
    with _LOCK:
        fn = TransferDispatcher.handle_file
        if getattr(fn, "_row_lanes", False) is True:
            fn._row_owners.discard(owner)
            if not fn._row_owners:
                TransferDispatcher.handle_file = fn.__wrapped__


def valid(media):
    if not isinstance(media, dict) or set(media) != {"tmdb_id", "kind", "season", "lane"}:
        return False
    match = _LANE.fullmatch(media["lane"]) if isinstance(media["lane"], str) else None
    return bool(match and match[1] == media["kind"] and match[2] == media["tmdb_id"]
                and type(media["season"]) is int and match[3] == str(media["season"])
                and (match[1] == "tv" or media["season"] == 0))


def prepare(host, parent, media):
    # The caller supplies neither a free-form path nor a library destination.
    if getattr(host.dispatcher.handle_file, "_row_lanes", False) is not True:
        return {"state": "disabled"}
    path = Path(parent.path) / media["lane"]
    if path in host.roots:
        return {"state": "directory"}
    entry = host.lookup(path)
    if not entry:
        entry = host.storage.create_folder(fileitem=parent, name=media["lane"])
    if (not entry or entry.storage != "u115" or entry.type != "dir" or Path(entry.path) != path
            or not re.fullmatch("[1-9][0-9]{0,19}", str(entry.fileid)) or str(entry.fileid) == str(parent.fileid)):
        return {"state": "directory"}
    return {"state": "ready", "protocol": 3, "folder": str(entry.fileid), "media": media}


def incompatible(item, info, meta):
    if not item or item.storage != "u115" or not item.path:
        return False
    match = lane(item.path)
    if not match:
        return False
    kind, mid, season = match.groups()
    if not matches(info, {"kind": kind, "tmdb_id": mid, "season": int(season)}):
        return True
    observed = getattr(meta, "begin_season", None)
    return kind == "tv" and observed is not None and observed != int(season)


def conflict(path, media):
    # An explicit different season must never be rewritten as the requested one.
    parts = Path(path).parts
    start = next((i + 1 for i, part in enumerate(parts) if _LANE.fullmatch(part)), len(parts)-1)
    for part in parts[start:]:
        seasons = re.findall(r"(?i)(?<![a-z0-9])(?:s|season[ ._-]*)([0-9]{1,5})(?=e[0-9]|[^a-z0-9]|$)", part)
        seasons.extend(re.findall(r"第\s*([0-9]{1,5})\s*季", part))
        if any(media["kind"] != "tv" or int(s) != media["season"] for s in seasons):
            return True
    return False


def dispatch(item, media):
    from app.chain.transfer.facade import TransferChain
    from app.schemas.types import MediaSource, MediaType
    # Use the native identity-aware entry point, never retry by title.
    ok, _ = TransferChain().do_transfer(
        fileitem=item, media_source=MediaSource.TMDB, media_id=media["tmdb_id"],
        mtype=MediaType.TV if media["kind"] == "tv" else MediaType.MOVIE,
        season=media["season"] if media["kind"] == "tv" else None, force=False, background=True)
    return ok


def matches(row, media):
    from app.schemas.types import MediaSource, MediaType
    kind = MediaType.TV if media["kind"] == "tv" else MediaType.MOVIE
    if kind == MediaType.TV:
        seasons = str(getattr(row, "seasons", None) or "")
        dest = getattr(row, "dest_fileitem", None)
        if conflict(seasons, media) or (isinstance(dest, dict) and conflict(dest.get("path") or "", media)):
            return False
    return (getattr(row, "media_source", None) == MediaSource.TMDB.value
            and str(getattr(row, "media_id", None)) == media["tmdb_id"]
            and getattr(row, "type", None) in (kind, kind.value))
