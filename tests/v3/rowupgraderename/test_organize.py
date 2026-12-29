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
import time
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
        self.payload = dict(protocol=4, mode="submit", expires=int(time.time())+3600, key="a"*64, ids=["12345"], folder="123", upgrade=True)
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
        replace("app.plugins.rowupgraderename.admission.exclusions", return_value=[])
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
        packet = {**self.payload, **change}
        if (packet.get("media") or {}).get("kind") == "movie" and "movie_files" not in packet:
            # Simulate the caller confirming a known-good fixture. Explicit packets go through untouched.
            offer = self.plugin.organize({**packet, "movie_files": []})
            if offer["state"] != "sources":
                return offer
            packet["movie_files"] = offer["movie_files"]
            if offer.get("history_only"):
                packet["mode"] = "observe"
        return self.plugin.organize(packet)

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
        self.assertEqual(self.send(),dict(state="done",protocol=4,total=1,completed=1,markers=[tag[6:-1]]))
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
        self.assertEqual(self.plugin.organize({"check":True,"protocol":4})["state"],"ready")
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
            self.assertEqual(client.post(url,json={"check":True,"protocol":4}).json(),dict(state="ready",protocol=4))
            self.assertEqual(client.post(url,json=self.payload).json()["state"],"processing")
            self.transfer.assert_called_once()

    def test_disc_and_moved_source_are_not_broadly_dispatched(self):
        self.storage.list_files.return_value = [item("/下载/洗版/BDMV",kind="dir")]
        self.assertEqual(self.send()["state"],"scope")
        self.storage.list_files.return_value = []
        self.assertEqual(self.send()["state"],"missing")
        self.transfer.assert_not_called()

    def test_exact_directory_preflight(self):
        check = {"check": True, "protocol": 4, "folders":{"upgrade":"123"}}
        self.assertEqual(self.plugin.organize(check), {"state":"ready","protocol":4})
        self.folders.get_download_dirs.return_value[0].download_path="/下载"
        self.assertEqual(self.plugin.organize(check)["state"],"directory")
        self.transfer.assert_not_called()

    def test_motion_at_identical_path(self):
        self.host.dispatch(self.src)
        self.src = item("/下载/洗版/A.mkv", "202")
        self.src.size = 2048000000
        self.storage.list_files.return_value=[self.src]
        self.send(ids=["202"])
        self.transfer.assert_called_once()
        self.dispatcher._cache.clear()
        self.start_plugin()
        import time
        with patch.object(bridge, "time", SimpleNamespace(time=lambda: time.time()+15, monotonic=time.monotonic)):
            self.send(ids=["202"])
            self.send(ids=["202"])
        self.assertEqual([c.kwargs["fileitem"].fileid for c in self.transfer.call_args_list],["12345","202"])

    def test_missing_item_reconciles_exact_history(self):
        self.storage.list_files.return_value=[]
        row=SimpleNamespace(status=True,src=self.src.path,src_fileitem={"fileid":"12345"},
                            dest_fileitem={"path":"/库/X.S01E01-E02"+_version("12345")+".mkv"})
        self.records.list_success_by_src.return_value=[row]
        self.assertEqual(self.send()["segments"],{_version("12345")[6:-1]:[1,1,2]})
        row.src="/下载/洗版其他/A.mkv"
        self.assertEqual(self.send(key="c"*64)["state"],"missing")
        self.transfer.assert_not_called()

    def test_late_directory_does_not_truncate_plan(self):
        folder=item("/下载/洗版/子","222",kind="dir")
        extra=item("/下载/洗版/子/B.mkv","2222")
        extra.size=999999
        children=[]
        self.storage.list_files.side_effect=lambda fileitem,recursion: [self.src,folder] if fileitem==self.root else children
        self.storage.get_file_item.side_effect=lambda storage,path:{Path(f.path):f for f in (self.root,self.src,extra,folder)}[Path(path)]
        self.assertNotEqual(self.send(ids=["12345","222"])["state"],"done")
        children.append(extra)
        self.assertEqual(self.send(ids=["12345","222"])["total"],2)
        self.assertEqual(self.transfer.call_count,2)

    def test_long_queue_makes_progress(self):
        files=[item("/下载/洗版/%s.mkv"%n,str(1000+n)) for n in range(60)]
        for f in files:
            f.size=1000000
        lookup={f.path:f for f in files+[self.root]}
        self.storage.list_files.return_value=files
        self.storage.get_file_item.side_effect=lambda storage,path:lookup.get(str(path))
        clock=[0.]
        def advance(*args,**kwargs):
            clock[0]+=.125
        self.records.get_by_src.side_effect=advance
        import time
        with patch.object(bridge, "time", SimpleNamespace(time=time.time,monotonic=lambda:clock[0])):
            for _ in range(4):
                self.dispatcher._cache.clear()
                self.send(ids=list(f.fileid for f in files))
        self.assertEqual(self.transfer.call_count,60)

    def test_no_creation_on_poll_or_expiry(self):
        import time
        self.assertEqual(self.send(mode="advance",expires=int(time.time())+60)["state"],"uncertain")
        self.assertEqual(self.send(mode="submit",expires=int(time.time())-1)["state"],"uncertain")
        self.transfer.assert_not_called()
        self.send()
        self.dispatcher._cache.clear()
        with patch.object(bridge,'time',SimpleNamespace(monotonic=time.monotonic,time=lambda:time.time()+40*86400)):
            self.in_queue.return_value="other"
            self.send(key="b"*64)
            self.in_queue.return_value=None
            self.assertEqual(self.send()["state"],"uncertain")
        self.transfer.assert_called_once()

    def test_different_ticket_same_file_and_restarted_plugin(self):
        self.send()
        self.start_plugin()
        self.dispatcher._cache.clear()
        self.send(key='d'*64)
        self.transfer.assert_called_once()

    def test_directory_expansion_and_native_cleanup(self):
        folder=item('/下载/洗版/剧','222',kind='dir')
        first=item('/下载/洗版/剧/剧.S01E01.mkv','333')
        second=item('/下载/洗版/剧/剧.S01E02.mkv','444')
        first.size=second.size=888000000
        lookup={f.path:f for f in (self.root,folder,first,second)}
        self.storage.get_file_item.side_effect=lambda storage,path: lookup.get(str(path))
        entries={self.root.path:[folder], folder.path:[first]}
        self.storage.list_files.side_effect=lambda fileitem,recursion: entries[fileitem.path]
        self.assertEqual(self.send(ids=['222'])['total'],1)
        entries[folder.path].append(second)
        def row(f):
            return SimpleNamespace(status=True,src_fileitem={'fileid':f.fileid},
                                   dest_fileitem={'path':f.path[:-4]+_version(f.fileid)+'.mkv'})
        history={first.path:row(first)}
        self.records.get_by_src.side_effect=lambda path,storage: history.get(path)
        r=self.send(ids=['222'])
        self.assertEqual((r['state'],r['completed'],r['total']),('processing',1,2))
        history.clear()
        history[second.path]=row(second)
        entries[self.root.path]=[]
        self.start_plugin()
        r=self.send(ids=['222'])
        self.assertEqual((r['state'],r['completed'],r['total']),('done',2,2))
        self.assertEqual(sorted(r['segments'].values()),[[1,1,1],[1,2,2]])
        self.assertEqual(self.transfer.call_count,2)

    def test_budget_ends_exactly_at_last_file(self):
        import time
        clock = [0.]
        def slow_read(*args, **kwargs):
            clock[0] += 5
        self.records.get_by_src.side_effect = slow_read
        with patch.object(bridge, "time", SimpleNamespace(time=time.time, monotonic=lambda:clock[0])):
            self.send()
            self.send()
        self.transfer.assert_called_once()

    def test_v110_claim_migrates_without_dispatch(self):
        import json
        import sqlite3
        import time
        from contextlib import closing
        with closing(sqlite3.connect(self.plugin.get_data_path()/"organize.sqlite3")) as db:
            db.execute("CREATE TABLE jobs (id TEXT PRIMARY KEY, request TEXT, files TEXT, created INTEGER)")
            db.execute("CREATE TABLE sent (id TEXT, fid TEXT, PRIMARY KEY(id,fid))")
            with db:
                db.execute("INSERT INTO jobs VALUES(?,?,?,?)", (
                    self.payload["key"],json.dumps(["123",["12345"],True,"/下载/洗版"]),
                    json.dumps([[self.src.path,"12345"]]),int(time.time())))
                db.execute("INSERT INTO sent VALUES(?,?)", (self.payload["key"],"12345"))
        self.assertEqual(self.send()["state"], "processing")
        self.records.get_by_src.return_value = SimpleNamespace(
            src_fileitem={"fileid":"12345"}, status=True,
            dest_fileitem={"path":"/library/A"+_version("12345")+".mkv"})
        self.assertEqual(self.send()["state"], "done")
        self.transfer.assert_not_called()

    def test_evidence_is_stable_when_history_disappears(self):
        self.records.get_by_src.return_value = SimpleNamespace(
            src_fileitem={"fileid":self.src.fileid}, status=True,
            dest_fileitem={"path":"/lib/Show.S02E04"+_version(self.src.fileid)+".mkv"})
        done = self.send()
        self.assertEqual(done["state"], "done")
        self.records.get_by_src.return_value = None
        self.start_plugin()
        self.assertEqual(self.send(), done)
        self.transfer.assert_not_called()
