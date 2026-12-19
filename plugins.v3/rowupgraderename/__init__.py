"""MoviePilot V3 在渲染后区分 115 洗版文件，在实际写入前复核目标。"""

import re
from hashlib import blake2s
from pathlib import PurePosixPath
from threading import RLock
from time import monotonic

from app.schemas.file import FileItem
from app.schemas.types import ChainEventType
from app.sdk.config import settings
from app.sdk.events import Event, eventmanager
from app.sdk.logging import logger
from app.sdk.plugin import _PluginBase

_DEFAULT_ROOT = "/下载/洗版"
_MARKER = re.compile(r"(?: \[ROW\.[A-P]{14}\])+$")
_LETTERS = str.maketrans("0123456789abcdef", "ABCDEFGHIJKLMNOP")
_SUB_TAGS = frozenset(
    "zh zh-cn zh-tw zh-hk zh-hans zh-hant chi chs cht zho cn sc tc eng en ja jpn "
    "kor ko 简中 繁中 简体 繁体 default forced sdh".split()
)


def _version(file_id: str | None) -> str | None:
    if not file_id or not re.fullmatch(r"[1-9][0-9]*", file_id):
        return None
    # 115 的文件 ID 在同一文件重试时保持不变。只用字母，避免 MP 误读为季集号。
    code = blake2s(file_id.encode("ascii"), digest_size=7).hexdigest().translate(_LETTERS)
    return f" [ROW.{code}]"


class RowUpgradeRename(_PluginBase):
    plugin_name = "ROW 整理助手"
    plugin_desc = "联动 ROW 整理已到达 115 的文件，复用 MP 目录监控去重，洗版时添加稳定版本尾缀。"
    plugin_icon = "Moviepilot_A.png"
    plugin_version = "1.2.0"
    plugin_author = "Virus0418"
    author_url = "https://github.com/Virus0418"
    plugin_config_prefix = "rowupgraderename_"
    plugin_order = 50
    auth_level = 1

    def __init__(self):
        super().__init__()
        self._lock = RLock()
        self._root: PurePosixPath | None = None
        self._bridge = False
        self._subtitles = False
        self._recent: dict[tuple[PurePosixPath, str, str], tuple[float, str | None]] = {}

    def init_plugin(self, config: dict | None = None) -> None:
        config = config or {}
        with self._lock:
            self.stop_service()
            if config.get("enabled") is not True:
                return
            raw = config.get("source_dir", _DEFAULT_ROOT)
            root = PurePosixPath(raw.strip()) if isinstance(raw, str) else None
            if not root or root.anchor != "/" or len(root.parts) < 2 or ".." in root.parts or "\\" in raw:
                logger.warning("ROW 整理助手未启用，请指定 115 内的非根绝对目录。")
                return
            self._root = root
            self._bridge = config.get("bridge") is True
            self._subtitles = config.get("subtitles", True) is True

    def get_state(self) -> bool:
        return self._root is not None

    def _source(self, item: FileItem | None) -> PurePosixPath | None:
        if not self._root or not item or item.storage != "u115" or item.type != "file":
            return None
        path = PurePosixPath(item.path or "")
        if ".." in path.parts or self._root not in path.parents:
            return None
        return path

    def _paired_marker(self, source: PurePosixPath, target: str, marker: str | None) -> str | None:
        """仅在同一源目录内关联近期规划过的唯一同名视频，遇到歧义不猜测。"""
        now = monotonic()
        while self._recent:
            oldest = next(iter(self._recent))
            if now - self._recent[oldest][0] < 900:
                break
            del self._recent[oldest]
        stem = source.stem
        if marker:
            key = (source.parent, stem, target)
            previous = self._recent.pop(key, None)
            if previous and previous[1] != marker:
                marker = None
            if len(self._recent) >= 2048:
                del self._recent[next(iter(self._recent))]
            self._recent[key] = (now, marker)
            return marker
        matches = []
        while stem:
            entry = self._recent.get((source.parent, stem, target))
            if entry:
                matches.append(entry[1])
            stem, _, tag = stem.rpartition(".")
            if tag.casefold() not in _SUB_TAGS:
                break
        return matches[0] if len(matches) == 1 else None

    @eventmanager.register(ChainEventType.TransferRename, priority=100)
    def rename(self, event: Event) -> None:
        data = event.event_data
        with self._lock:
            source = self._source(data.source_item)
            if not source or (data.source_path and PurePosixPath(data.source_path) != source):
                return
            rendered = data.updated_str if data.updated and data.updated_str else data.render_str
            name = rendered.rsplit("/", 1)[-1]
            stem, dot, ext = name.rpartition(".")
            suffix = source.suffix.lower()
            if not stem or not dot or "." + ext.lower() != suffix:
                return
            base = _MARKER.sub("", stem)
            if not base:
                return
            target = rendered[:-len(name)] + base
            if suffix in settings.RMT_MEDIAEXT:
                marker = _version(data.source_item.fileid)
                if marker and self._subtitles:
                    self._paired_marker(source, target, marker)
            elif self._subtitles and suffix in settings.RMT_SUBEXT:
                marker = self._paired_marker(source, target, None)
            else:
                return
            if not marker:
                return
            data.updated_str = target + marker + dot + ext
            data.updated = True
            data.source = self.plugin_name

    @eventmanager.register(ChainEventType.TransferIntercept, priority=100)
    def verify_target(self, event: Event) -> None:
        """防止缺少文件 ID、关闭重命名或后续改名时回落到旧路径。"""
        data = event.event_data
        with self._lock:
            source = self._source(data.fileitem)
            if data.cancel or not source or source.suffix.lower() not in settings.RMT_MEDIAEXT:
                return
            marker = _version(data.fileitem.fileid)
            target = data.target_path
            if not marker:
                reason = "缺少有效的 115 文件 ID，请重新读取源文件。"
            elif target.suffix.lower() != source.suffix.lower() or not target.stem.endswith(marker):
                reason = "目标缺少正确的版本尾缀，请检查整理重命名和模板。"
            elif (data.options or {}).get("over_flag"):
                reason = "同版本目标已存在，已跳过重复覆盖。"
            else:
                return
            data.cancel = True
            data.source = self.plugin_name
            data.reason = f"{self.plugin_name} · {reason}"

    @staticmethod
    def get_command() -> list[dict]:
        return []

    def get_api(self) -> list[dict]:
        return [{"path": "/organize", "endpoint": self.organize, "methods": ["POST"], "auth": "apikey"}]

    def organize(self, payload: dict) -> dict:
        from .organize import handoff
        return handoff(self, payload, _version)

    def get_form(self) -> tuple[list[dict], dict]:
        return [{"component": "VForm", "content": [
            {"component": "VSwitch", "props": {"model": "enabled", "label": "启用插件"}},
            {"component": "VTextField", "props": {
                "model": "source_dir", "label": "115 洗版源目录",
                "hint": "包含子目录。请填写网盘内的绝对路径，避免选择普通下载目录。",
                "persistent-hint": True,
            }},
            {"component": "VSwitch", "props": {"model": "subtitles", "label": "同名字幕跟随视频尾缀"}},
            {"component": "VSwitch", "props": {"model": "bridge", "label": "允许 ROW 触发 115 整理",
                "hint": "仅处理 ROW 指定且位于 MP 已配置下载目录中的文件。普通下载沿用原命名。", "persistent-hint": True}},
            {"component": "VAlert", "props": {
                "type": "info", "variant": "tonal",
                "text": "请开启 MP 整理重命名并保留文件扩展名。缺少版本标记时会拦截该视频。旧版清理由 MP 的覆盖策略决定。",
            }},
        ]}], {"enabled": False, "bridge": False, "source_dir": _DEFAULT_ROOT, "subtitles": True}

    def get_page(self) -> list[dict]:
        return []

    def stop_service(self) -> None:
        with self._lock:
            self._root = None
            self._bridge = False
            self._subtitles = False
            self._recent.clear()
