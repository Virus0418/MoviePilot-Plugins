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


def _numbering(value):
    if not isinstance(value, dict) or set(value) != {"source", "episodes", "year", "imdb_id", "bases", "titles"}:
        return False
    episodes = value["episodes"]
    return bool(type(value["source"]) is int and 2 <= value["source"] <= 99
                and isinstance(episodes, list) and 1 <= len(episodes) <= 999
                and all(type(n) is int and 1 <= n <= 999 for n in episodes)
                and sorted(set(episodes)) == episodes
                and isinstance(value["year"], str) and re.fullmatch(r"(?:[0-9]{4})?", value["year"])
                and isinstance(value["imdb_id"], str) and re.fullmatch(r"tt[0-9]{7,12}", value["imdb_id"])
                and all(isinstance(value[k], list) and 1 <= len(value[k]) <= 2
                        and all(isinstance(t, str) and t.isprintable() and 2 <= len(t) <= 200 for t in value[k])
                        for k in ("bases", "titles")))


def valid(media):
    if not isinstance(media, dict) or set(media) - {"numbering"} != {"tmdb_id", "kind", "season", "lane"}:
        return False
    if "numbering" in media and (media["kind"] != "tv" or media["season"] != 1 or not _numbering(media["numbering"])):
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
    return kind == "tv" and any(getattr(meta, attr, None) not in (None, int(season))
                                for attr in ("begin_season", "end_season"))


def _seasons(parts):
    for part in parts:
        labels = re.findall(r"(?i)(?<![a-z0-9])(?:s|season[ ._-]*)([0-9]{1,5})(?=e[0-9]|[^a-z0-9]|$)", part)
        labels.extend(re.findall(r"第\s*([0-9]{1,5})\s*季", part))
        yield from map(int, labels)


def _parts(path):
    parts = Path(path).parts
    start = next((i + 1 for i, part in enumerate(parts) if _LANE.fullmatch(part)), 0)
    return parts[start:]


def conflict(path, media):
    # A destination and a receipt must always use the library numbering.
    return any(media["kind"] != "tv" or s != media["season"] for s in _seasons(_parts(path)))


def source_conflict(path, media):
    """Check newly visible source files against the frozen release, never infer a mapping here."""
    numbering = media.get("numbering")
    if not numbering:
        return conflict(path, media)
    from .admission import accepts_source
    parts = _parts(path)
    return not parts or not accepts_source(parts, media, set(_seasons(parts)))


def legacy_movie_target(media, files):
    """Old ROW cannot confirm leaves. Reuse MP's ID lookup for explicit tags only."""
    from unicodedata import normalize
    from .admission import Selection
    labels = "\n".join("/".join(_parts(path)) for path, _ in files)
    labels = normalize("NFKC", labels).casefold()
    tmdb = r"tmdb[\W_]*(?:id[\W_]*)?(?:(movie|tv)[\W_]*)?([0-9]{1,16})(?![a-z0-9])"
    if any(kind == "tv" or mid != media["tmdb_id"] for kind, mid in re.findall(tmdb, labels)):
        return False
    labels = re.sub(tmdb, " ", labels)
    imdb = re.findall(r"(?:imdb[\W_]*(?:id[\W_]*)?(?:tt)?|(?<![a-z0-9])tt)([0-9]{7,12})(?![a-z0-9])", labels)
    years = re.findall(r"(?<![a-z0-9])(?:19|20)[0-9]{2}(?![0-9]|\s*(?:[x×]1080|[kmgt]i?b|fps|hz|p))", labels)
    if not years and not imdb:
        return None
    target = Selection(media).target
    if (any(year != str(getattr(target, "year", "")) for year in years)
            or any("tt" + number != getattr(target, "imdb_id", None) for number in imdb)):
        return False
    return target


def dispatch(item, media, target=None):
    from app.chain.transfer.facade import TransferChain
    from app.schemas.types import MediaSource, MediaType
    # Use the native identity-aware entry point, never retry by title.
    ok, _ = TransferChain().do_transfer(
        fileitem=item, media_source=MediaSource.TMDB, media_id=media["tmdb_id"],
        mtype=MediaType.TV if media["kind"] == "tv" else MediaType.MOVIE,
        season=media["season"] if media["kind"] == "tv" else None, force=False, background=True,
        **({"mediainfo": target} if target is not None else {}))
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
