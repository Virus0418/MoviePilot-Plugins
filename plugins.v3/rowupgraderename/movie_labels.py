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
_SEGMENT = re.compile(
    r"续集|續集|续作|續作|第[一二三四五六七八九十0-9]+[季集话部]"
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
    rf"(?:^|[\W_])(?:{_CLIP}|extras?|bonus|ads?|{_AD})(?:视频)?\d*(?=[\W_]*(?:$|(?:19\d\d|20\d\d|\d{{3,4}}p|[48]k|bluray|web-dl)\b))"
    rf"|(?:{_ROLE})(?:视频)?\d*(?=$|[\W_])|^(?:{_ROLE}|{_AD})[\u4e00-\u9fff]*$|(?:{_AD})(?:视频)?\d*$"
    rf"|{_PROMOTION}|^(?:立即|免费|点击)(?:注册|领取|下载|解锁)|(?:^|[\W_])extras[\W_]|https?://")


def _publisher(match):
    note = match[1].casefold()
    return " " if re.search(rf"www\.|https?://|发布|{_PROMOTION}", note) or _ADDRESS.fullmatch(note) else match[0]


def previously_excluded(path):
    return _LEGACY_EXTRA.search(normalize("NFKC", path.stem).casefold())


def role(path, lane):
    parts = path.parts
    if parts.count(lane) != 1:
        return "unknown"
    for label in parts[parts.index(lane) + 1:-1]:
        text = normalize("NFKC", label).casefold()
        if _SEGMENT.search(text):
            return "unknown"
        if _EXTRA_DIR.match(text):
            return "extra"
    stem = normalize("NFKC", path.stem)
    # Strip publisher notes only from the evidence, never the source or MP exclusion path.
    label = _SITE.sub(" ", _PUBLISHER.sub(_publisher, stem)).strip(" ._-")
    text = label.casefold()
    if not text or _ADDRESS.fullmatch(text) or _EXTRA.search(text):
        return "extra"
    if _SEGMENT.search(text):
        return "unknown"
    # MP can borrow a subject from a parent. Parse only the leaf; never match it to a title.
    leaf = MetaInfo(title=label, force_video=True)
    if any(c.isalpha() for name in (leaf.cn_name, leaf.en_name) if name for c in name):
        return "feature"
    return "unknown"
