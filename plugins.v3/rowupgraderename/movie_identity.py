"""Resolve ambiguous movie names using MP metadata and the verified ROW target."""
import re
import unicodedata

from app.schemas.types import MediaSource, MediaType


def name(value):
    return re.sub(r'[\W_]', '', unicodedata.normalize('NFKC', value or '').casefold())


def labels(info):
    labels = [getattr(info, field, '') for field in ('title', 'original_title', 'en_title')]
    return labels + list(getattr(info, 'names', None) or [])


def titles(info):
    return {name(t) for t in labels(info)} - {''}


def _year(info):
    year = str(getattr(info, 'year', '') or '')
    return year if re.fullmatch(r'[0-9]{4}', year) else None


_ROMAN = ('I', 'II', 'III', 'IV', 'V', 'VI', 'VII', 'VIII', 'IX', 'X')


def _series(labels):
    # Keep the separator for Roman numerals so a word ending in I or X stays intact.
    for label in labels:
        if not label:
            continue
        text = unicodedata.normalize('NFKC', label).strip()
        match = re.fullmatch(r'(.+?)(?:第)?([1-9][0-9]?)(?:部|集)?', text)
        if match and not match[1][-1].isdigit() and name(match[1]):
            yield name(match[1]), int(match[2])
        elif roman := re.fullmatch(r'(.+?)[ ._-]+([IVX]+)', text, re.I):
            if roman[2].upper() in _ROMAN:
                yield name(roman[1]), _ROMAN.index(roman[2].upper()) + 1


class MovieIdentity:
    """Use the same verified target for all videos in a single package."""

    def __init__(self, target):
        self.year = _year(target)
        self.tmdb_id = str(getattr(target, 'tmdb_id', None) or target.media_id)
        self.collection = getattr(target, 'collection_id', None)
        self.titles = titles(target)
        self.parts = set(_series(labels(target)))
        self.bases = {base for base, _ in self.parts}

    def explicit_conflict(self, leaf):
        """Only objective leaf evidence may end a receipt observation."""
        if leaf.year and self.year and str(leaf.year) != self.year:
            return "movie_year"
        if (leaf.media_source == MediaSource.TMDB and leaf.media_id
                and str(leaf.media_id) != self.tmdb_id):
            return "movie_tmdb"
        return None

    def conflicts(self, leaf, names):
        if self.explicit_conflict(leaf):
            return True
        if names & self.bases and not (self.year and str(leaf.year) == self.year):
            return True
        if names & self.titles:
            return False
        return any((base in self.bases or base in self.titles) and (base, part) not in self.parts
                   for base, part in _series([leaf.name]))

    def resolves_omitted_number(self, leaf, names, recognized):
        """The filename must independently identify the series and the target's release year."""
        if not recognized or recognized.type != MediaType.MOVIE or not names & self.bases:
            return False
        other_year = _year(recognized)
        if not self.year or str(leaf.year) != self.year or not other_year or other_year == self.year:
            return False
        other_collection = getattr(recognized, 'collection_id', None)
        if self.collection and other_collection and self.collection != other_collection:
            return False
        return bool(names & self.bases & titles(recognized))
