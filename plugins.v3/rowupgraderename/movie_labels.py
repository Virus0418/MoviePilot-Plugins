"""Exclude supplemental video and incomplete disc sets without identifying the work."""
import re
from unicodedata import normalize

_EXTRA = re.compile(r"(?<![a-z0-9])(?:samples?|trailers?|teasers?|extras?|bonus|featurettes?|ads?|advertisements?|promos?|previews?)\d*(?![a-z])"
                    r"|(?:https?://|www\.|(?<![a-z0-9-])[a-z0-9-]+\.(?:com|xyz|net|top|vip)(?![a-z]))"
                    r"|续集|續集|续作|續作|样片|预告|花絮|片段|特辑|番外|宣传片|特别篇|广告|廣告|特典|片花|樣片|預告|宣傳片|试看|試看|扫码|掃碼|领券|福利|推广|赞助|公众号|加群|二维码|福利群|私服|免费领取|更多资源|关注微信|关注公众号|加微信|下載地址|下载地址"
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


def main_video(path, lane, paired_label=None):
    parts = path.parts
    if parts.count(lane) != 1:
        return False
    labels = (*parts[parts.index(lane) + 1:-1], paired_label or path.name)
    for label in labels:
        text = normalize("NFKC", label).casefold()
        if _EXTRA.search(text) or _SEGMENT.search(text):
            return False
    return not re.fullmatch(r"(?:\d{3,4}p|[48]k|hd|uhd)", path.stem, re.I)
