"""Exclude supplemental video and incomplete disc sets without identifying the work."""
import re
from unicodedata import normalize

from app.domain.metainfo import MetaInfo

_CLIP = r"samples?|trailers?|teasers?|featurettes?|advertisements?|promos?|previews?"
_ROLE = r"样片|预告片?|花絮|片段|特辑|番外|宣传片|特别篇|特典|片花|樣片|預告片?|宣傳片|试看|試看"
_AD = r"广告片?|廣告片?|福利|推广|赞助商?"
_PROMOTION = r"扫码|掃碼|领券|公众号|加群|二维码|福利群|私服|免费领取|更多资源|关注微信|关注公众号|加微信|下載地址|下载地址"
# Dedicated labels can be decorated or numbered. A role embedded in release notes is different.
_EXTRA_DIR = re.compile(
    rf"(?:{_CLIP}|extras|bonus|ads)[\W_]"
    rf"|[\W_]*(?:{_CLIP}|extras?|bonus|ads?|(?:{_AD})(?:视频)?|(?:{_ROLE}|{_PROMOTION})[\u4e00-\u9fff]*)"
    r"(?:[ ._-]*\d+)?[\W_]*$")
# Retain the old signal only to keep previously filtered tickets observation-only.
_LEGACY_EXTRA = re.compile(
    rf"(?<![a-z0-9])(?:{_CLIP}|extras|bonus|ads)\d*(?![a-z])|(?<![a-z0-9])(?:extra|ad)(?=[\W_]*(?:\d|$))"
    rf"|(?:{_ROLE}|(?:^|[\W_])(?:{_AD}))(?:视频)?\d*(?=$|[\W_])"
    rf"|^(?:{_ROLE}|{_AD})[\u4e00-\u9fff]*$|(?:{_AD})(?:视频)?\d*$"
    rf"|{_PROMOTION}|https?://|www\.|^[a-z0-9-]+\.(?:com|xyz|net|top|vip)$")

# Scan the whole label, including text after a valid technical tag. Numbered
# discs are not capacity labels (BD50/BD100) or channel counts (TrueHD.7.1).
_ORDINAL = r"第[一二三四五六七八九十0-9]+"
_TITLE_VOLUME = re.compile(rf"(?<=[\u4e00-\u9fff]){_ORDINAL}部(?=\s*:\s*[\u4e00-\u9fff])")
_SEGMENT = re.compile(
    rf"续集|續集|续作|續作|{_ORDINAL}[季集话部]"
    r"|(?<![a-z0-9])(?:s(?:eason)?[ ._-]*\d{1,3}(?:[ ._-]*e\d+)?|ep?\d+)(?!\d)"
    rf"|(?<![a-z0-9])(?:{_CLIP})\d+(?![a-z0-9])"
    r"|(?<![a-z0-9])(?:(?:dis[ck]|cd|dvd|part|pt|chapter|vol(?:ume)?|segment|split|side)"
    r"[\W_]*(?:\d{1,3}(?:of\d{1,3})?|[ivx]+|[ab]|one|two|three|four)|bd[\W_]*0?[1-9]|\d{1,2}[\W_]*of[\W_]*\d{1,2}|sequel)(?![a-z0-9])"
    r"|(?:上|中|下|前|后|後)[ ._-]*(?:半[部篇集段]?|集|部|篇|段|碟|盘|盤)"
    r"|(?:第[ ._-]*)?[零一二三四五六七八九十百两兩0-9]+[ ._-]*(?:碟|盘|盤|部|集|段|篇)"
    r"|[续續]篇|分[碟盘盤段]|[碟盘盤][ ._-]*[一二三四五六七八九十0-9]+")


_PUBLISHER = re.compile(r"[\[【(]([^\]】)]*)[\]】)]")
_SITE = re.compile(r"(?<![a-z0-9])www\.[a-z0-9-]+\.[a-z]{2,}(?=$|[\W_])", re.I)
_ADDRESS = re.compile(r"(?:[a-z0-9-]+\.)+(?:com|net|org|xyz|top|vip|invalid|test|info|io|cn)")
_EXTRA = re.compile(
    rf"(?:^|[\W_])(?:{_AD})(?:视频)?\d*(?=$|[\W_])"
    rf"|(?:{_ROLE})(?:视频)?\d*(?=$|[\W_])|^(?:{_ROLE}|{_AD})[\u4e00-\u9fff]*$|(?:{_AD})(?:视频)?\d*$"
    rf"|{_PROMOTION}|^(?:立即|免费|点击)(?:注册|领取|下载|解锁)|(?:^|[\W_])extras[\W_]|https?://")

_PURPOSE = re.compile(rf"(?:^|[\W_])(?:{_CLIP}|extras?|bonus|ads?)(?:视频)?\d*(?=$|[\W_])")
_RELEASE = re.compile(
    r"(?:^|[\W_])(?:(?:19|20)\d\d|\d{3,4}[pi]|[48]k|u?hd|blu[ ._-]?ray|web[ ._-]?(?:dl|rip)|"
    r"[hx][ ._-]?26[45]|hevc|av[1c]|vp[89]|xvid|hdr\d*|dts|aac|official)(?=$|[\W_])")
_AFTER_ROLE = re.compile(
    r"(?:(?:en|zh|ja|ko|fr|de|es|ru|it)|eng(?:lish)?|french|german|spanish|italian|russian|japanese|korean|chinese|"
    r"mandarin|cantonese|dubbed|subbed|multi|双语|国语|中字|字幕|请?勿删(?:除)?|do[ ._-]+not[ ._-]+(?:delete|remove))(?=$|[\W_])")


def _supplement(text):
    # A role inside a title can be followed by another title word. A role
    # after release metadata, or followed by language/format tags, stands alone.
    for match in _PURPOSE.finditer(text):
        tail = text[match.end():].lstrip(" ._-[]【】()")
        if (not tail or _RELEASE.search(text, 0, match.start())
                or _RELEASE.match(tail) or _AFTER_ROLE.match(tail)):
            return True
    return False


def _publisher(match):
    note = match[1].casefold()
    return " " if re.search(rf"www\.|https?://|发布|{_PROMOTION}", note) or _ADDRESS.fullmatch(note) else match[0]


def _label(stem):
    return _SITE.sub(" ", _PUBLISHER.sub(_publisher, stem)).strip(" ._-")


def _has_subject(label):
    leaf = MetaInfo(title=label, force_video=True)
    return any(c.isalpha() for name in (leaf.cn_name, leaf.en_name) if name for c in name)


def previously_excluded(path):
    # Check the former rules only for tickets that might predate this plugin.
    stem = normalize("NFKC", re.sub(r"[ ._-]cd[12]$", "", path.stem, flags=re.I))
    return (_TITLE_VOLUME.search(normalize("NFKC", path.parent.name))
            or _LEGACY_EXTRA.search(stem.casefold()) or re.fullmatch(r"\d{3,4}p|[48]k|u?hd", stem, re.I)
            or not _has_subject(_label(stem)))


def role(path, lane, *, sized, single=False):
    parts = path.parts
    if parts.count(lane) != 1:
        return "unknown"
    parents = parts[parts.index(lane) + 1:-1]
    for label in parents:
        text = normalize("NFKC", label).casefold()
        segment = _SEGMENT.search(text)
        # A title ordinal can explain only one marker, before any release tags.
        if segment and not (single and sized and len(parents) == 1
                            and _TITLE_VOLUME.match(text, segment.start())
                            and not _RELEASE.search(text, 0, segment.start())
                            and not _SEGMENT.search(text, segment.end())):
            return "unknown"
        if _EXTRA_DIR.match(text):
            return "extra"
    stem = normalize("NFKC", path.stem)
    # Strip publisher notes only from the evidence, never the source or MP exclusion path.
    label = _label(stem)
    text = label.casefold()
    if not text or _ADDRESS.fullmatch(text) or _EXTRA.search(text) or _supplement(text):
        return "extra"
    if _SEGMENT.search(text):
        return "unknown"
    # Only old move histories can lack size. Keep their previous evidence requirement.
    return "feature" if sized or _has_subject(label) else "unknown"
