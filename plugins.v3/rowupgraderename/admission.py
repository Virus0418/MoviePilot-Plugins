"""Select main videos before binding an MP transfer to ROW's identity."""
from functools import cached_property
from pathlib import Path
import re

from app.domain.metainfo import MetaInfo, MetaInfoPath
from app.schemas.types import MediaSource, MediaType, SystemConfigKey
from . import movie_identity, movie_labels
from .movie_identity import name as _name


def exclusions():
    from app.application.configuration import get_configured_system_config
    return get_configured_system_config().get(SystemConfigKey.TransferExcludeWords) or []


def _names(meta):
    return {_name(getattr(meta, field, '')) for field in ('name', 'cn_name', 'en_name')} - {''}


def accepts_source(parts, media, seasons):
    """The MP parser supplies the actual file evidence, ROW supplies the only permitted alternate."""
    numbering = media["numbering"]
    path = Path("/", *parts)
    leaf = MetaInfo(title=path.stem)
    full = MetaInfoPath(path, force_video=True)
    for meta in (leaf, full):
        if (getattr(meta, "media_source", None) == MediaSource.TMDB and getattr(meta, "media_id", None)
                and str(meta.media_id) != media["tmdb_id"]):
            return False
        seasons.update(n for n in (meta.begin_season, meta.end_season) if n is not None)
        if meta.year and numbering["year"] and str(meta.year) != numbering["year"]:
            return False
    if len(seasons) > 1 or seasons - {1, numbering["source"]}:
        return False
    ids = re.findall(r'(?i)(?<![a-z0-9])tt[0-9]{7,12}(?![0-9])', str(path))
    if any(i.lower() != numbering["imdb_id"] for i in ids):
        return False
    first, last = full.begin_episode, full.end_episode or full.begin_episode
    episodes = numbering["episodes"]
    if not first or not first <= last <= episodes[-1] or not set(range(first, last + 1)).issubset(episodes):
        return False
    # A local S01 without the independent work's name could be the original series.
    titles = {_name(t) for t in numbering["titles"]}
    names = _names(leaf) or _names(full)
    if names & titles:
        return True
    return seasons == {numbering["source"]} and bool(names & {_name(t) for t in numbering["bases"]})


class Selection:
    """Only episode admission may recognize a work."""

    def __init__(self, media):
        self.media = media
        self.kind = MediaType.TV if media['kind'] == 'tv' else MediaType.MOVIE

    @cached_property
    def words(self):
        return exclusions()

    @cached_property
    def chain(self):
        from app.chain.media import MediaChain
        return MediaChain()

    @cached_property
    def target(self):
        target = self.chain.recognize_media(mtype=self.kind, media_source=MediaSource.TMDB,
                                            media_id=self.media['tmdb_id'])
        if not target or not self.same_work(target):
            # A temporarily unavailable provider must never be a negative decision.
            raise RuntimeError('identity unavailable')
        return target

    @cached_property
    def titles(self):
        return movie_identity.titles(self.target)

    def same_work(self, info):
        return (info and info.type == self.kind and
                str(getattr(info, 'tmdb_id', '') or
                    (info.media_id if info.media_source == MediaSource.TMDB else '')) == self.media['tmdb_id'])

    def permitted(self, item):
        # The MP helper prints the complete source path on a match. Apply its
        # case-insensitive exclusion expressions quietly at this boundary.
        return not (any(m in item.path for m in ('/@Recycle/', '/#recycle/', '/.', '/@eaDir')) or
                    any(word and re.search(word, item.path, re.I) for word in self.words))

    def allows(self, item, peak):
        if not self.permitted(item):
            return False
        path = Path(item.path)
        # A path parser can inherit the movie's title from its parent even for a
        # tiny unrelated clip. Keep the file's own evidence separate.
        leaf = MetaInfo(title=path.stem)
        full = MetaInfoPath(path, force_video=True)
        small = item.size * 20 < peak
        # Check extras before the episode shortcut. A sample can contain
        # exactly the same title and episode as its main feature.
        clip = re.search(r'(?i)(?:^|[ ._\-])(sample|trailer|ad|ads|advertisement|广告|宣传片|花絮|预告片|预告)(?:$|[ ._\-])', path.stem)
        if clip and not any(_name(clip[1]) in title for title in self.titles):
            return False
        # MP's video planner requires an episode. Preserve bare episode
        # names and MP's own multi-episode parser, including short shows.
        if full.begin_episode is None:
            return False
        if leaf.begin_episode is not None and (not small or not _names(leaf)):
            return True
        # Only a positive native match can promote an outlier. A tiny video
        # cannot borrow its parent's name, even if the folder is a perfect hit.
        probe = leaf if small else full
        if not _names(probe):
            return False
        recognized = self.chain.recognize_by_meta(probe, mtype=self.kind)
        return self.same_work(recognized)


# A conservative scale estimate for ordinary features (40 min at 0.5 Mbit/s).
# It cannot establish duration or distinguish two encodes.
_FEATURE_BYTES = 150_000_000


def _movie(selection, entries, stats):
    contenders = []
    blocked = False
    discs = {}
    largest_extra = largest_small = 0
    for item in entries:
        path = Path(item.path)
        allowed = selection.permitted(item)
        cd = re.fullmatch(r"(.+)[ ._-]cd(\d+)(\.[^./]+)", item.path, re.I)
        if cd:
            discs.setdefault((cd[1], cd[3]), []).append((cd[2], item, allowed))
            continue
        size = item.size
        if size is not None and 0 < size < 1024:
            continue  # A sub-KiB placeholder cannot carry a feature.
        role = movie_labels.role(path, selection.media["lane"], sized=size is not None, single=len(entries) == 1)
        if role == "extra" and size is not None:
            if size >= _FEATURE_BYTES:
                largest_extra = max(largest_extra, size)
        elif role != "feature":
            blocked = True
        elif size is not None and size < _FEATURE_BYTES:
            largest_small = max(largest_small, size)
        elif allowed:
            contenders.append([item])
        else:
            blocked = True

    for (stem, suffix), group in discs.items():
        group.sort(key=lambda part: part[0])
        complete = ([n for n, _, _ in group] == ["1", "2"]
                    and all(ok and (v.size is None or v.size >= _FEATURE_BYTES) for _, v, ok in group)
                    and movie_labels.role(Path(stem + suffix), selection.media["lane"],
                                          sized=all(v.size is not None for _, v, _ in group)) == "feature")
        if complete:
            contenders.append([v for _, v, _ in group])
        else:
            blocked = True

    selected = contenders[0] if len(contenders) == 1 and not blocked else []
    # Neither a small unmarked video nor a large marked extra is harmless
    # without a clear size gap. Two feature-sized versions always compete.
    rival = max(largest_small, largest_extra)
    if selected and rival and rival * 20 >= sum(v.size or 0 for v in selected):
        selected = []
    if stats is not None:
        stats.update(excluded=stats["candidates"] - sum(map(len, contenders)), selected=len(selected))
        if largest_small:
            stats["small_rival"] = True
        if contenders and not selected:
            stats["ambiguous"] = True
    return [[item.path, str(item.fileid)] for item in selected]


def select(db, key, media, entries, known, *, stats=None, review=False):
    """Retain the size reference even after MP has moved the largest part."""
    if not entries or (media["kind"] == "movie" and known):
        return []
    selection = Selection(media)
    if media["kind"] == "movie":
        return _movie(selection, entries, stats)
    row = db.execute('SELECT peak FROM media_sizes WHERE id=?', (key,)).fetchone()
    peak = max([row[0] if row else 0] + [item.size for item in entries])
    accepted = []
    for item in entries:
        pair = [item.path, str(item.fileid)]
        if pair in known or selection.allows(item, peak):
            accepted.append(pair)
    if stats is not None:
        stats.update(excluded=stats["candidates"] - len(accepted), selected=len(accepted))
    if not review and accepted and (not row or peak > row[0]):
        with db:
            db.execute('INSERT OR REPLACE INTO media_sizes VALUES (?,?)', (key, peak))
    return accepted
