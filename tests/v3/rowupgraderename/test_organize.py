"""Run against MP V3's own monitor. Stub cloud, history and final transfer only."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from test_plugin import RowUpgradeRename, item
from app.plugins.rowupgraderename import organize as bridge, _version
import sys
from importlib.util import find_spec
from unittest.mock import MagicMock
# MP public source omits the packaged site matching extension. No sites used here.
if not find_spec("app.application.site.sites"):
    sys.modules["app.application.site.sites"] = SimpleNamespace(SitesHelper=MagicMock())
from app.monitor.dispatcher import TransferDispatcher
from app.monitor import Monitor


class HandoffTests(TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.start_plugin()
        self.payload = dict(key="a"*64, ids=["12345"], folder="123", upgrade=True)
        self.root = item("/下载/洗版","123",kind="dir")
        self.src = item("/下载/洗版/A.mkv")
        self.src.size = 2000000000
        self.dispatcher = TransferDispatcher(all_exts=[".mkv"], cache={})
        def replace(target, **kw):
            context = patch(target, **kw)
            self.addCleanup(context.stop)
            return context.start()
        replace("app.monitor.Monitor.get_existing_instance",
                return_value=SimpleNamespace(_dispatcher=self.dispatcher))
        folders = replace("app.application.directory.DirectoryHelper").return_value
        self.folders = folders
        folders.get_download_dirs.return_value = [
            SimpleNamespace(download_path=self.root.path, storage="u115", library_path="/库")]
        self.storage = replace("app.chain.storage.StorageChain").return_value
        self.in_queue = self.storage.transfer_admission_repository.get_task_id_by_identity
        self.in_queue.return_value = None
        self.storage.get_file_item.side_effect = lambda storage,path: self.root if str(path)==self.root.path else self.src
        self.storage.list_files.return_value = [self.src, item("/下载/洗版/B.mkv", "4444")]
        self.records = replace("app.application.history.get_transfer_history_repository").return_value
        self.records.get_by_src.return_value = None
        self.transfer = replace("app.monitor.dispatcher.TransferChain").return_value.do_transfer
        self.gate = replace("app.monitor.dispatcher.TransferDispatcher._should_skip_by_history", return_value=False)
        replace("app.monitor.dispatcher.TransferDispatcher._get_monitor_media_type", return_value=None)
        self.host = bridge.Host()
        self.assertIs(self.dispatcher,self.host.dispatcher)

    def start_plugin(self):
        with patch("app.sdk.plugin.base.PluginChain"):
            self.plugin = RowUpgradeRename()
        self.plugin.init_plugin({"enabled":True,"bridge":True})
        self.plugin.get_data_path = lambda: Path(self.tmp.name)

    def send(self, **change):
        return self.plugin.organize({**self.payload, **change})

    def check_once(self):
        self.assertEqual(self.send()["state"],"processing")
        self.transfer.assert_called_once()
        self.assertEqual(self.transfer.call_args.kwargs["fileitem"].fileid, self.src.fileid)
        self.start_plugin()
        self.dispatcher._cache.clear()
        self.assertEqual(self.send()["state"],"processing")
        self.transfer.assert_called_once()
        tag = _version(self.src.fileid)
        self.records.get_by_src.return_value = SimpleNamespace(
            src_fileitem={"fileid":self.src.fileid}, status=True, dest_fileitem={"path":"/库/A"+tag+".mkv"})
        self.assertEqual(self.send(),dict(state="done",total=1,completed=1,markers=[tag[6:-1]]))
        self.transfer.assert_called_once()

    def test_monitor_first(self):
        self.host.dispatch(self.src)
        self.check_once()

    def test_row_first(self):
        self.assertEqual(self.send()["state"],"processing")
        self.host.dispatch(self.src)
        self.check_once()

    def test_parallel(self):
        gate = Barrier(2)
        def run(f):
            gate.wait(timeout=5)
            f()
        with ThreadPoolExecutor(2) as pool:
            list(pool.map(run, (self.send,lambda:self.host.dispatch(self.src))))
        self.check_once()

    def test_directory_and_id_guard(self):
        self.assertEqual(self.plugin.organize({"check":True})["state"],"ready")
        self.assertEqual(self.send(folder="888")["state"],"directory")
        self.assertEqual(self.send(upgrade=False)["state"],"directory")
        self.assertEqual(self.send(ids=["888"])["state"],"missing")
        self.assertEqual(self.send(ids=["../A"])["state"],"scope")
        self.plugin.init_plugin({"enabled":True})
        self.assertEqual(self.send()["state"],"disabled")
        self.transfer.assert_not_called()

    def test_mismatched_history_is_not_success(self):
        row = SimpleNamespace(src_fileitem={"fileid":"222"},status=True,dest_fileitem={"path":"/库/A.mkv"})
        self.records.get_by_src.return_value = row
        self.assertEqual(self.send()["state"],"processing")
        row.src_fileitem["fileid"] = self.src.fileid
        self.assertEqual(self.send()["state"],"failed")
        self.assertEqual(self.send(ids=["4444"])["state"],"scope")
        self.transfer.assert_called_once()

    def test_host_history_gate(self):
        self.gate.return_value = True
        self.assertEqual(self.send()["state"],"processing")
        self.transfer.assert_not_called()

    def test_pending_after_monitor_cache_expires(self):
        self.host.dispatch(self.src)
        self.dispatcher._cache.clear()
        self.in_queue.return_value = "existing"
        self.assertEqual(self.send()["state"],"processing")
        self.transfer.assert_called_once()
        self.in_queue.assert_called_with(storage="u115", src_path=self.src.path)

    def test_ordinary_folder_recurses_only_inside_requested_folder(self):
        self.root.path = "/下载/电影"
        self.folders.get_download_dirs.return_value[0].download_path = self.root.path
        folder = item("/下载/电影/剧", "666", kind="dir")
        self.src.path = "/下载/电影/剧/A.mkv"
        self.storage.list_files.side_effect = lambda fileitem,recursion: [self.src] if fileitem==folder else [folder,item("/下载/电影/B.mkv","555")]
        self.assertEqual(self.send(ids=["666"],upgrade=False)["state"],"processing")
        self.transfer.assert_called_once()
        self.records.get_by_src.return_value = SimpleNamespace(
            src_fileitem={"fileid":self.src.fileid}, status=True, dest_fileitem={"path":"/库/A.mkv"})
        self.assertEqual(self.send(ids=["666"],upgrade=False)["state"],"done")

    def test_no_implicit_retry_of_failed_media(self):
        self.records.get_by_src.return_value = SimpleNamespace(src_fileitem={"fileid":self.src.fileid},status=False)
        self.assertEqual(self.send()["state"],"failed")
        self.transfer.assert_not_called()

    def test_authenticated_host_route(self):
        from app.adapters.web.plugin.routes import FastAPIDynamicRouteRegistry
        from app.runtime.extensions.plugin.projection import PluginProjection
        from fastapi import FastAPI, Header, HTTPException
        from fastapi.testclient import TestClient

        def auth(x_api_key: str = Header("")):
            if x_api_key != "fixture":
                raise HTTPException(401)
        server = FastAPI()
        projection = PluginProjection({"RowUpgradeRename":self.plugin})
        router = FastAPIDynamicRouteRegistry(server, lambda:["RowUpgradeRename"],
                  projection.apis, auth, auth, "/api/v1/plugin", MagicMock())
        router.update("RowUpgradeRename", "add")
        url = "/api/v1/plugin/RowUpgradeRename/organize"
        with TestClient(server) as client:
            self.assertEqual(client.post(url,json=self.payload).status_code,401)
            self.transfer.assert_not_called()
            client.headers["X-API-KEY"] = "fixture"
            self.assertEqual(client.post(url,json={"check":True}).json(),dict(state="ready",protocol=1))
            self.assertEqual(client.post(url,json=self.payload).json()["state"],"processing")
            self.transfer.assert_called_once()

    def test_disc_and_moved_source_are_not_broadly_dispatched(self):
        self.storage.list_files.return_value = [item("/下载/洗版/BDMV",kind="dir")]
        self.assertEqual(self.send()["state"],"scope")
        self.storage.list_files.return_value = []
        self.assertEqual(self.send()["state"],"missing")
        self.transfer.assert_not_called()
