"""使用 MP V3 自带的市场、事件总线、模板与版本筛选，仅替换外部服务。"""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

import app.plugins
from app.adapters.external.plugin.client import PluginMarketTransport, PluginPackageSourceClient
from app.adapters.system.plugin.package import PluginPackageManager
from app.modules.filemanager.transhandler import TransHandler
from app.runtime.event.binding import EventHandlerBinding
from app.schemas.event import TransferRenameEventData
from app.schemas.file import FileItem
from app.sdk.events import eventmanager

ROOT = Path(__file__).resolve().parents[3]
with patch.object(app.plugins, "__path__", [str(ROOT / "plugins.v3"), *app.plugins.__path__]):
    from app.plugins.rowupgraderename import RowUpgradeRename


def item(path="/下载/洗版/剧/Show.S01E02.mkv", fid="12345", storage="u115", kind="file"):
    source = Path(path)
    return FileItem(storage=storage, path=path, type=kind, name=source.name,
                    extension=source.suffix[1:], fileid=fid)


def render(src, name="Season 1/Show - S01E02"):
    return TransHandler.get_rename_path(
        name + "{{fileExt}}", {"fileExt": "." + src.extension},
        Path("/library"), src.path, src,
    )


def allow(src, target, overwrite=False):
    ok, _ = TransHandler._TransHandler__intercept_transfer(
        fileitem=src, meta=None, mediainfo={}, target_storage="u115",
        target_path=target, transfer_type="move", over_flag=overwrite,
    )
    return ok


class PluginTests(TestCase):
    def setUp(self):
        with patch("app.sdk.plugin.base.PluginChain"):
            self.plugin = RowUpgradeRename()
        self.plugin.init_plugin({"enabled": True})
        eventmanager.register_handler_instance_resolver(
            "row-test", lambda cls: EventHandlerBinding(self.plugin, "row-test")
            if cls is RowUpgradeRename else None,
        )
        self.addCleanup(eventmanager.unregister_handler_instance_resolver, "row-test")
        self.addCleanup(self.plugin.stop_service)

    def test_market_install(self):
        with patch.object(PluginMarketTransport, "get_local_repo_paths", return_value=[ROOT]):
            plugins = PluginMarketTransport().get_local_plugin_candidates()
            self.assertEqual(list(plugins), ["RowUpgradeRename"])
            entry = plugins["RowUpgradeRename"]
            self.assertTrue(entry["system_version_compatible"] and entry["runtime_compatible"])
            self.assertEqual(entry["version"], self.plugin.plugin_version)
            self.assertEqual(entry["name"], self.plugin.plugin_name)
            self.assertEqual(entry["package_version"], "v3")
            with TemporaryDirectory() as directory:
                manager = PluginPackageManager(source=PluginPackageSourceClient(), plugin_root=Path(directory))
                ok, reason = manager.install_local_raw("RowUpgradeRename", entry["repo_url"])
                self.assertTrue(ok, reason)
                installed = Path(directory) / "rowupgraderename" / "__init__.py"
                for name in ("admission.py", "journal.py", "page.py", "movie_labels.py", "origin.py"):
                    self.assertEqual(installed.with_name(name).read_bytes(), (entry["path"] / name).read_bytes())
                self.assertEqual(installed.with_name("movie_identity.py").read_bytes(),
                                 (entry["path"] / "movie_identity.py").read_bytes())
                self.assertEqual(installed.with_name("identity.py").read_bytes(), (entry["path"] / "identity.py").read_bytes())
                self.assertEqual(installed.with_name("organize.py").read_bytes(),
                                 (entry["path"] / "organize.py").read_bytes())
                self.assertEqual(installed.with_name("cms_sync.py").read_bytes(),
                                 (entry["path"] / "cms_sync.py").read_bytes())
                self.assertEqual(installed.with_name("receipts.py").read_bytes(),
                                 (entry["path"] / "receipts.py").read_bytes())
                self.assertEqual(installed.read_bytes(), (entry["path"] / "__init__.py").read_bytes())

    def test_same_name_new_id_and_retry(self):
        old = render(item())
        new = render(item(fid="12346"))
        self.assertRegex(old.name, r"^Show - S01E02 \[ROW\.[A-P]{14}\]\.mkv$")
        self.assertEqual(old.parent, new.parent)
        self.assertNotEqual(old.with_suffix(".strm"), new.with_suffix(".strm"))
        self.assertEqual(new, render(item(fid="12346")))
        self.assertEqual(new, render(item(fid="12346"), str(old.with_suffix(""))))
        self.assertNotIn("12346", new.name)

    def test_movie_and_delayed_delete(self):
        src = item("/下载/洗版/Film.mp4")
        name = "Film (2026)/Film (2026)"
        old = render(item(fid="60000"), name).with_suffix(".strm")
        new = render(src, name).with_suffix(".strm")
        pointers = {old, new}
        pointers.remove(old)
        self.assertEqual(pointers, {new})

    def test_latest_only_selects_old_episode(self):
        keep = render(item())
        old = render(item(fid="67"))
        others = ["Show - S01E02.mp4", "Show - S01E03.mkv", "Show - S02E02.mkv", "Show - S01E02.srt"]
        storage = Mock()
        paths = [keep, old, *(keep.parent / name for name in others)]
        storage.list.return_value = [item(str(path), str(i)) for i, path in enumerate(paths, 1)]
        selected = TransHandler._TransHandler__find_version_files(storage, keep)
        self.assertEqual({Path(f.path) for f in selected}, {old, keep.parent / others[0]})

    def test_scope(self):
        for src in (item(storage="local"), item(kind="dir"), item("/下载/洗版2/A.mkv"),
                    item("/下载/普通/A.mkv"), item("/下载/洗版/../A.mkv"),
                    item("/下载/洗版/A.nfo"), item("/下载/洗版/A.jpg")):
            self.assertNotIn("[ROW.", str(render(src)))
            self.assertTrue(allow(src, render(src), True))

    def test_switch_and_reload(self):
        saved = render(item())
        self.plugin.stop_service()
        self.assertNotIn("[ROW.", str(render(item())))
        self.plugin.init_plugin(self.plugin.get_form()[1])
        self.assertFalse(self.plugin.get_state())
        self.plugin.init_plugin({"enabled": True, "source_dir": "/下载/洗版/"})
        self.assertEqual(render(item()), saved)

    def test_invalid_root(self):
        for root in ("", "  ", "/", "//", "洗版", "/下载/../洗版", None):
            self.plugin.init_plugin({"enabled": True, "source_dir": root})
            self.assertFalse(self.plugin.get_state())

    def test_write_guard(self):
        target = render(item())
        self.assertTrue(allow(item(), target))
        self.assertFalse(allow(item(), target, True))
        self.assertFalse(allow(item(), target.with_suffix(".mp4")))
        self.assertFalse(allow(item(), Path("/library/Show.mkv")))
        self.assertFalse(allow(item(fid="4444"), target))
        for fid in (None, "0", "", "unknown"):
            self.assertFalse(allow(item(fid=fid), target))

    def test_earlier_plugin_and_template_only_preview(self):
        data = TransferRenameEventData(template_string="", rename_dict={}, render_str="A.mkv",
                                       updated=True, updated_str="B/C.mkv")
        event = Mock(event_data=data)
        self.plugin.rename(event)
        self.assertEqual(data.updated_str, "B/C.mkv")
        data.source_item = item()
        self.plugin.rename(event)
        self.assertTrue(data.updated_str.startswith("B/C [ROW."))

    def test_subtitle_pairing(self):
        sub = item("/下载/洗版/剧/Show.S01E02.zh-cn.srt", "777")
        self.assertNotIn("[ROW.", str(render(sub)))
        video = render(item())
        target = TransHandler._TransHandler__rename_subtitles(sub, render(sub))
        self.assertTrue(target.name.startswith(video.stem + "."))
        self.assertTrue(target.name.endswith(".chi.zh-cn.srt"))
        self.assertNotIn("[ROW.", str(render(sub, "Season 1/Show - S01E03")))
        self.assertNotIn("[ROW.", str(render(item("/下载/洗版/其他/Show.S01E02.srt"))))
        render(item(fid="12346"))
        self.assertNotIn("[ROW.", str(render(sub)))

    def test_pairing_expiry_and_disabled(self):
        sub = item("/下载/洗版/剧/Show.S01E02.eng.srt")
        with patch("app.plugins.rowupgraderename.monotonic", return_value=0):
            render(item())
        with patch("app.plugins.rowupgraderename.monotonic", return_value=901):
            self.assertNotIn("[ROW.", str(render(sub)))
        self.plugin.init_plugin({"enabled": True, "subtitles": False})
        render(item())
        self.assertNotIn("[ROW.", str(render(sub)))
