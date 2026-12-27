"""Raw movie labels. Keep ROW and the independently deployed MP adapter in sync."""
import re
from unicodedata import combining, normalize

_TMDB = re.compile(r"tmdb[\W_]*(?:id[\W_]*)?(?:(movie|tv)[\W_]*)?([0-9]{1,16})(?![a-z0-9])")
_IMDB = re.compile(r"(?:imdb[\W_]*(?:id[\W_]*)?(?:tt)?|(?<![a-z0-9])tt)([0-9]{7,12})(?![a-z0-9])")
_YEAR = re.compile(r"(?<![a-z0-9])(?:19|20)[0-9]{2}(?![0-9]|\s*(?:[kmgt]i?b|fps|hz|p)(?![a-z0-9]))")
_CAPACITY = r"bd[ ._-]?(?:25|50|66|100|128)"
_DIMENSIONS = re.compile(r"(?<![a-z0-9])(?:(?:3840|4096)\s*[x×]\s*2160|1920\s*[x×]\s*1080"
                         r"|1280\s*[x×]\s*720|7680\s*[x×]\s*4320)(?![a-z0-9])", re.I)
_BEFORE_YEAR = re.compile(rf"(?<![a-z0-9])(?:(?:{_CAPACITY}|(?:720|1080|2160|4320)p)[\W_]+)+(?=(?:19|20)\d\d)", re.I)
_RELEASE = re.compile(rf"(?:{_CAPACITY}|blu[ ._-]?ray|u?hd(?:r(?:10)?|rip)?|web(?:[ ._-]?(?:dl|rip))?|bd(?:rip|remux)?|dvd(?:rip)?"
                      r"|remux|remastered(?:edition)?|hevc|[xh][ ._-]?26[45]|av1|dovi|dv|dolby|atmos|dts|aac"
                      r"|[248]k|[0-9]{3,4}(?:[pi]|\s*(?:[kmgt]i?b|fps|hz))|extended|proper|repack|imax|diy|中字|双语|国语|正片"
                      r"|iso|mkv|mp4|m2ts|mov|avi|ts|wmv|flv|rmvb)(?![a-z0-9])")
_EXTRA = re.compile(r"(?<![a-z0-9])(?:samples?|trailers?|extras?|bonus|featurettes?)\d*(?![a-z])"
                    r"|续集|續集|续作|續作|样片|预告|花絮|片段|特辑|番外|宣传片|特别篇|广告"
                    r"|(?<![a-z0-9])(?:s(?:eason)?[ ._-]*\d{1,3}(?:[ ._-]*e\d+)?|ep?\d+)(?!\d)"
                    r"|第[一二三四五六七八九十0-9]+[季集话部]")
# Scan the whole label, including text after a valid technical tag. Numbered
# discs are not capacity labels (BD50/BD100) or channel counts (TrueHD.7.1).
_SEGMENT = re.compile(
    r"(?<![a-z0-9])(?:(?:dis[ck]|cd|dvd|part|pt|chapter|vol(?:ume)?|segment|split|side)"
    r"[\W_]*(?:\d{1,3}(?:of\d{1,3})?|[ivx]+|[ab]|one|two|three|four)|bd[\W_]*0?[1-9]|\d{1,2}[\W_]*of[\W_]*\d{1,2}|sequel)(?![a-z0-9])"
    r"|(?:上|中|下|前|后|後)[ ._-]*(?:半[部篇集段]?|集|部|篇|段|碟|盘|盤)"
    r"|(?:第[ ._-]*)?[零一二三四五六七八九十百两兩0-9]+[ ._-]*(?:碟|盘|盤|部|集|段|篇)"
    r"|[续續]篇|分[碟盘盤段]|[碟盘盤][ ._-]*[一二三四五六七八九十0-9]+")
_BANNER = re.compile(r"^【(?:4k|8k|uhd)(?:diy)?(?:中字|双语|高清)?】\s*")


def _fold(text):
    return "".join(c for c in normalize("NFKD", text.casefold()) if not combining(c))


def _key(text):
    return re.sub(r"[\W_]", "", text)


def identity_text(label):
    """Only for title/year checks. Quality and transfer proof use the original filename."""
    # In particular, 1920 in 1920×1080 is not a release year.
    label = _DIMENSIONS.sub(lambda m: re.split(r"[x×]", m[0], flags=re.I)[1].strip() + "p", label)
    return _BEFORE_YEAR.sub("", label)


def movie_label(label, titles, year, tmdb, imdb, *, leaf):
    """Return an explicit conflict, uncertain evidence, or a usable release label."""
    text = _fold(label)
    unknown = False
    for kind, number in _TMDB.findall(text):
        if kind == "tv" or tmdb and number != str(tmdb):
            return "movie_tmdb"
        unknown |= not tmdb
    for number in _IMDB.findall(text):
        if imdb and "tt" + number != str(imdb).casefold():
            return "movie_imdb"
        unknown |= not imdb
    text = _TMDB.sub(" ", _IMDB.sub(" ", text))
    unknown |= bool(re.search(r"tmdb|imdb|(?<![a-z0-9])tt\d", text))
    names = {_key(_fold(t)) for t in titles if t} - {""}
    text = identity_text(_BANNER.sub("", text))
    years = []
    for match in _YEAR.finditer(text):
        # A joined release tag is a boundary. Other joined text is ambiguous,
        # never proof of a different year for a terminal MP refusal.
        tail = text[match.end():]
        if re.match("[a-z]", tail) and not _RELEASE.match(tail):
            unknown = True
        else:
            years.append(match)
    if year and any(m[0] != str(year) and m[0] not in names for m in years):
        return "movie_year"
    if unknown or leaf and (not year or str(year) not in {m[0] for m in years}):
        return "identity"
    if years:
        after = re.sub(r"^(?:年上映|年|版)?[\W_]*", "", text[years[-1].end():])
        if after and not _RELEASE.match(after) and _key(after) not in names:
            return "identity"
    prefix = text[:years[0].start()] if years else text
    key = _key(prefix)
    # An extra Latin title is only supported when both names are in the catalogue.
    trusted = key in names or any(key.startswith(title) and key[len(title):] in names for title in names)
    if not trusted:
        for title in names:
            if not key.startswith(title):
                continue
            tail = key[len(title):]
            if re.match(r"^(?:part|chapter|vol(?:ume)?)?(?:[ivx]+|\d{1,2})$", tail):
                return "identity"
            if re.match(r"[a-z]", tail):
                if not re.match(r"(?:uhd|hdr|web|bluray|hevc|remux|dv|dts|atmos|[hx]26[45])", tail):
                    return "identity"
        if re.search(r"(?:^|[\W_])(?:part[ ._-]*)?[ivx]+(?:$|[\W_])", prefix):
            return "identity"
    extra = text[len(prefix):] if trusted else text
    if (_EXTRA.search(extra) or _SEGMENT.search(extra)
            or re.search(r"(?:^|[\W_])(?:ii|iii|iv|vi|vii|viii|ix)(?:$|[\W_])", extra)):
        return "identity"
    return None
