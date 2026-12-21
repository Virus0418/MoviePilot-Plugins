"""Select main videos before binding an MP transfer to ROW's identity."""
from functools import cached_property
from pathlib import Path
import re
import unicodedata

from app.domain.metainfo import MetaInfo, MetaInfoPath
from app.schemas.types import MediaSource, MediaType, SystemConfigKey


def exclusions():
    from app.application.configuration import get_configured_system_config
    return get_configured_system_config().get(SystemConfigKey.TransferExcludeWords) or []


def _name(value):
    return re.sub(r'[\W_]', '', unicodedata.normalize('NFKC', value or '').casefold())


def _names(meta):
    return {_name(getattr(meta, field, '')) for field in ('name', 'cn_name', 'en_name')} - {''}


class Selection:
    """Use MP's own metadata; a lane name or a large size alone proves nothing."""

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
    def titles(self):
        target = self.chain.recognize_media(mtype=self.kind, media_source=MediaSource.TMDB,
                                            media_id=self.media['tmdb_id'])
        if not target or not self.same_work(target):
            # A temporarily unavailable provider must never be a negative decision.
            raise RuntimeError('identity unavailable')
        names = [getattr(target, field, '') for field in ('title', 'original_title', 'en_title')]
        return {_name(n) for n in names + list(getattr(target, 'names', None) or [])} - {''}

    def same_work(self, info):
        return (info and info.type == self.kind and
                str(getattr(info, 'tmdb_id', '') or
                    (info.media_id if info.media_source == MediaSource.TMDB else '')) == self.media['tmdb_id'])

    def allows(self, item, peak):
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
        clip = re.search(r'(?i)(?:^|[ ._\-])(sample|trailer)(?:$|[ ._\-])', path.stem)
        if clip and not any(_name(clip[1]) in title for title in self.titles):
            return False
        if self.kind == MediaType.TV:
            # MP's video planner requires an episode. Preserve bare episode
            # names and MP's own multi-episode parser, including short shows.
            if full.begin_episode is None:
                return False
            if leaf.begin_episode is not None and (not small or not _names(leaf)):
                return True
        elif _names(leaf) & self.titles and not small:
            return True
        # Only a positive native match can promote an outlier. A tiny video
        # cannot borrow its parent's name, even if the folder is a perfect hit.
        probe = leaf if small else full
        if not _names(probe):
            return False
        return bool(self.same_work(self.chain.recognize_by_meta(probe, mtype=self.kind)))


def select(db, key, media, entries, known):
    """Retain the size reference even after MP has moved the largest part."""
    if not entries:
        return []
    row = db.execute('SELECT peak FROM media_sizes WHERE id=?', (key,)).fetchone()
    peak = max([row[0] if row else 0] + [item.size for item in entries])
    selection = Selection(media)
    accepted = []
    for item in entries:
        pair = [item.path, str(item.fileid)]
        if pair in known or selection.allows(item, peak):
            accepted.append(pair)
    if accepted and (not row or peak > row[0]):
        with db:
            db.execute('INSERT OR REPLACE INTO media_sizes VALUES (?,?)', (key, peak))
    return accepted
