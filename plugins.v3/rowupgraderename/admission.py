"""Select main videos before binding an MP transfer to ROW's identity."""
from functools import cached_property
from pathlib import Path
import re

from app.domain.metainfo import MetaInfo, MetaInfoPath
from app.schemas.types import MediaSource, MediaType, SystemConfigKey
from . import movie_identity
from .movie_labels import movie_label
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
    """Use MP's own metadata; a lane name or a large size alone proves nothing."""

    def __init__(self, media):
        self.media = media
        self.rejection = None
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

    @cached_property
    def movie(self):
        return movie_identity.MovieIdentity(self.target)

    def same_work(self, info):
        return (info and info.type == self.kind and
                str(getattr(info, 'tmdb_id', '') or
                    (info.media_id if info.media_source == MediaSource.TMDB else '')) == self.media['tmdb_id'])

    def allows(self, item, peak, *, paired_label=None):
        from app.chain.transfer.history import TransferHistoryOwner
        path = Path(item.path)
        if (any(m in item.path for m in ('/@Recycle/', '/#recycle/', '/.', '/@eaDir')) or
                TransferHistoryOwner._is_blocked_by_exclude_words(item.path, self.words)):
            return False
        # A path parser can inherit the movie's title from its parent even for a
        # tiny unrelated clip. Keep the file's own evidence separate.
        leaf = MetaInfo(title=path.stem)
        full = MetaInfoPath(path, force_video=True)
        small = item.size * 20 < peak
        # Check extras before the episode shortcut. A sample can contain
        # exactly the same title and episode as its main feature.
        clip = re.search(r'(?i)(?:^|[ ._\-])(sample|trailer|ad|ads|advertisement|广告|宣传片)(?:$|[ ._\-])', path.stem)
        if clip and not any(_name(clip[1]) in title for title in self.titles):
            return False
        if self.kind == MediaType.TV:
            # MP's video planner requires an episode. Preserve bare episode
            # names and MP's own multi-episode parser, including short shows.
            if full.begin_episode is None:
                return False
            if leaf.begin_episode is not None and (not small or not _names(leaf)):
                return True
        else:
            # Parse every component below the dedicated lane. MP metadata may
            # retain just the first ID and borrow its title from an ancestor.
            parts = path.parts
            lane = self.media["lane"]
            if parts.count(lane) != 1:
                return False
            labels = (*parts[parts.index(lane) + 1:-1], paired_label or path.name)
            for i, label in enumerate(reversed(labels)):
                issue = movie_label(label, movie_identity.labels(self.target), self.movie.year,
                                    self.movie.tmdb_id, getattr(self.target, "imdb_id", None), leaf=i == 0)
                if issue:
                    if not i and issue != "identity":
                        self.rejection = issue
                    return False
            names = _names(leaf)
            if not names or self.movie.conflicts(leaf, names):
                if names:
                    self.rejection = self.movie.explicit_conflict(leaf)
                return False
            if names & self.movie.titles and not small:
                return True
        # Only a positive native match can promote an outlier. A tiny video
        # cannot borrow its parent's name, even if the folder is a perfect hit.
        probe = leaf if small else full
        if not _names(probe):
            return False
        recognized = self.chain.recognize_by_meta(probe, mtype=self.kind)
        if self.same_work(recognized):
            return True
        return (self.kind == MediaType.MOVIE and not small
                and self.movie.resolves_omitted_number(leaf, names, recognized))


def select(db, key, media, entries, known, *, reasons=None):
    """Retain the size reference even after MP has moved the largest part."""
    if not entries:
        return []
    row = db.execute('SELECT peak FROM media_sizes WHERE id=?', (key,)).fetchone()
    peak = max([row[0] if row else 0] + [item.size for item in entries])
    selection = Selection(media)
    accepted = []
    cds = {}
    for item in entries:
        pair = [item.path, str(item.fileid)]
        if pair in known:
            accepted.append(pair)
            continue
        # Keep the existing two-CD package only when both siblings pass all
        # native checks. A direct file or an unmatched part cannot opt in.
        if media["kind"] == "movie" and len(entries) > 1:
            cd = re.fullmatch(r"(.+)[ ._-]cd(\d+)(\.[^./]+)", item.path, re.I)
            if cd:
                cds.setdefault((cd[1], cd[3]), []).append((cd[2], item))
                continue
        if selection.allows(item, peak):
            accepted.append(pair)
    for (stem, suffix), group in cds.items():
        if sorted(number for number, _ in group) != ["1", "2"]:
            continue
        label = Path(stem).name + suffix
        if all(selection.allows(item, peak, paired_label=label) for _, item in group):
            accepted.extend([item.path, str(item.fileid)] for _, item in group)
    if not accepted and len(entries) == 1 and reasons is not None and selection.rejection:
        reasons.append(selection.rejection)
    if accepted and (not row or peak > row[0]):
        with db:
            db.execute('INSERT OR REPLACE INTO media_sizes VALUES (?,?)', (key, peak))
    return accepted
