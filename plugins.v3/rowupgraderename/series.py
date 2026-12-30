"""Classify only ROW-relative source paths, before MP overwrites the parsed season."""
import re
from pathlib import Path

from app.domain.metainfo import MetaInfo, MetaInfoPath
from app.schemas.types import MediaSource
from . import identity


def _pairs(rows):
    return (isinstance(rows, list)
            and all(isinstance(p, list) and len(p) == 2 and type(p[0]) is type(p[1]) is int
                    and 0 <= p[0] <= 99999 and 1 <= p[1] <= 99999 for p in rows)
            and len(set(map(tuple, rows))) == len(rows))


def valid_layout(layout):
    if not isinstance(layout, dict) or set(layout) - {"conflicts"} != {"size", "positions"}:
        return False
    size, positions = layout["size"], layout["positions"]
    if not (type(size) is int and 1 <= size <= 999 and _pairs(positions)
            and (not positions or len(positions) == size)):
        return False
    if "conflicts" in layout:
        conflicts = layout["conflicts"]
        return bool(positions and all(s > 0 for s, _ in positions)
                    and _pairs(conflicts) and 1 <= len(conflicts) <= 128)
    return not any(s == 0 for s, _ in positions) or all(s == 0 and e > size for s, e in positions)


def _labels(part):
    labels = set(identity._seasons([part]))
    for start, end in re.findall(r"(?i)(?<![a-z0-9])s(\d{1,3})[-~]s?(\d{1,3})(?![a-z0-9])", part):
        labels.update((int(start), int(end)))
    # The path parser can default an unmarked episode to season one.
    # Only ask for a Chinese ordinal when the component actually says 季.
    for text in re.findall(r"第[零〇一二两三四五六七八九十百]+季", part):
        season = MetaInfo(title=text).begin_season
        if season is not None:
            labels.add(season)
    return labels


def _supplement(parts):
    return any(re.fullmatch(r"(?i)extras?|samples?|trailers?|花絮|预告片?|广告", p) for p in parts[:-1])


def _source(path, media):
    parts = identity._parts(path)
    if not parts or identity.lane(Path(*parts)) or _supplement(parts):
        return None
    labels = [_labels(part) for part in parts]
    seasons = set().union(*(s for s in labels if len(s) == 1))
    packages = [s for s in labels[:-1] if len(s) > 1]
    if (len(labels[-1]) > 1 or len(seasons) > 1
            or any(seasons and not seasons <= group for group in packages)):
        return None
    leaf = MetaInfo(title=Path(path).stem)
    full = MetaInfoPath(Path("/", *parts), force_video=True)
    if any(m.media_source == MediaSource.TMDB and m.media_id and str(m.media_id) != media["tmdb_id"]
           for m in (leaf, full)):
        return None
    first = leaf.begin_episode or full.begin_episode
    last = leaf.end_episode or full.end_episode or first
    season = next(iter(seasons), None)
    if not first or last < first:
        return None
    layout = media.get("layout", {})
    positions = layout.get("positions", [])
    if positions and season != 0:
        # A numeric match is not a coordinate when multiple source seasons
        # contain that episode. A range must resolve in full and in order.
        local = [i for i, (s, n) in enumerate(positions, 1)
                 if (season is None or s == season) and first <= n <= last]
        conflicts = layout.get("conflicts", [])
        disputed = any(s == (season or 0) and first <= n <= last for s, n in conflicts)
        if "conflicts" not in layout and season and season != media["season"] and local:
            # In an old projection, two source seasons can share the same
            # labels. A foreign label alone cannot prove the release scheme.
            disputed = any(s != season and first <= n <= last for s, n in positions)
        if disputed and (season is None or not local):
            # Another season owns this source. Its display label is not proof
            # that this download has already been renumbered.
            return None
        if local:
            if (len(local) != last - first + 1 or local[-1] - local[0] != last - first
                    or len({positions[i - 1][0] for i in local}) != 1
                    or [positions[i - 1][1] for i in local] != list(range(first, last + 1))):
                return None
            if disputed or season in (None, media["season"]) and first <= layout["size"]:
                if not disputed and first == local[0]:
                    return ("local" if season else "bare"), first, last
                # Same label, different display episode. Only corroborating
                # source coordinates in this release can settle the numbering.
                return "overlap", local[0], local[-1]
            return "mapped", local[0], local[-1]
        # Older ROW supplied only the selected season. Missing source rows
        # in a shifted season cannot authorize a same-number fallback.
        if "conflicts" not in layout and any(s == media["season"] and n != i
                                             for i, (s, n) in enumerate(positions, 1)):
            return None
    if season == media["season"]:
        return "local", first, last
    if season is not None or packages:
        return None
    return "bare", first, last


def clearly_wrong_season(files, media):
    """Explain only an entirely wrong release. Never infer a reason from scope alone."""
    if not files or "numbering" in media:
        return False
    allowed = {media["season"], *(s for s, _ in media.get("layout", {}).get("positions", []))}
    for path, _ in files:
        parts = identity._parts(path)
        if not parts or identity.lane(Path(*parts)) or _supplement(parts):
            return False
        leaf = _labels(parts[-1])
        parents = set().union(*(_labels(part) for part in parts[:-1]))
        # A target-season folder cannot override an explicit filename. Two
        # different non-target seasons in the same path are inconclusive.
        labels = leaf or parents
        if (len(labels) != 1 or labels & allowed or parents - labels - {media["season"]}
                or len(parents) > 1):
            return False
        for meta in (MetaInfo(title=Path(path).stem), MetaInfoPath(Path("/", *parts), force_video=True)):
            if meta.media_source == MediaSource.TMDB and meta.media_id and str(meta.media_id) != media["tmdb_id"]:
                return False
    return True


def select(files, media):
    if "numbering" in media:
        return [pair for pair in files if not identity.source_conflict(pair[0], media)]
    sources = [(pair, _source(pair[0], media)) for pair in files]
    size = media.get("layout", {}).get("size")
    if media.get("layout", {}).get("positions"):
        spans = [span for _, span in sources if span]
        anchored = any(kind == "mapped" for kind, _, _ in spans)
        if not anchored and any(kind == "overlap" for kind, _, _ in spans):
            return []
        # Do this before saving or dispatching even the first file. An
        # original coordinate and a local copy may claim the same target.
        targets = set()
        for kind, first, last in spans:
            if kind in ("mapped", "overlap"):
                episodes = range(first, last + 1)
                if not targets.isdisjoint(episodes):
                    return []
                targets.update(episodes)
        if any(kind == "local" and any(first <= n <= last for n in targets)
               for kind, first, last in spans):
            return []
    bare = sorted(span[1:] for _, span in sources if span and span[0] == "bare")
    # A continuous unlabelled run crossing a known season boundary could be
    # absolute numbering. Neither ordering nor a quota identifies its files.
    mixed = any(not span or span[0] == "mapped" for _, span in sources)
    end = 0
    for first, last in bare:
        if first > end + 1:
            break
        end = max(end, last)
    ambiguous = mixed or (size and end > size)
    return [pair for pair, span in sources if span and not (ambiguous and span[0] == "bare")]


def mapped_span(path, media):
    if not media.get("layout", {}).get("positions"):
        return None
    # Direct labels in a grouped release must also prove their exact target.
    span = _source(path, media)
    return [media["season"], span[1], span[2]] if span else None


def mapped_meta(path, media):
    span = mapped_span(path, media)
    if not span:
        return None
    meta = MetaInfoPath(Path(path), force_video=True)
    meta.set_season(media["season"])
    meta.set_episode_list(list(range(span[1], span[2] + 1)))
    return meta
