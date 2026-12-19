"""Real MP directory monitor and plugin database, simulated 115, history and CMS."""
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import TestCase, mock

import test_organize as fixture
from test_plugin import item
from app.plugins.rowupgraderename import cms_sync, _version


def group(keys, **proof):
    return dict(digest=sha256("".join(sorted(keys)).encode()).hexdigest(), count=len(keys), **proof)


def manifest(files):
    leaves = [sha256(json.dumps([f.name, f.size]).encode()).hexdigest() for f in files]
    return sha256("".join(sorted(leaves)).encode()).hexdigest()


class BatchTests(TestCase):
    def setUp(self):
        h = self.h = fixture.HandoffTests()
        self.addCleanup(h.doCleanups)
        h.setUp()
        self.cfg = dict(enabled=True, bridge=True, cms_enabled=True, cms_url="http://cms.invalid:9527",
                        cms_token="synthetic")
        h.plugin.init_plugin(self.cfg)
        self.addCleanup(h.plugin.stop_service)
        self.root = h.root
        self.folder = item(self.root.path+"/Season","222",kind="dir")
        self.files = [item(self.folder.path+f"/Show.S01E{i:02}.mkv",str(i+100)) for i in range(1,17)]
        for i,f in enumerate(self.files):
            f.size = 2000000+i
        self.visible = self.files[:]
        self.ready = set()
        self.lookup = {f.path:f for f in [self.root,self.folder,*self.files]}
        h.storage.get_file_item.side_effect = lambda storage,path:self.lookup.get(str(path))
        h.storage.list_files.side_effect = lambda fileitem,recursion: [self.folder] if fileitem==self.root else self.visible
        h.records.get_by_src.side_effect = self.history
        self.key = h.payload["key"]
        h.payload.update(ids=["222"],batch=group([self.key],manifest=manifest(self.files)))
        self.notify = mock.Mock(return_value=True)
        m = mock.patch.object(cms_sync,"_notify",self.notify)
        m.start()
        self.addCleanup(m.stop)

    def history(self,path,storage):
        f = self.lookup[str(path)]
        if f.fileid not in self.ready:
            return None
        return NS(status=True,src=f.path,src_fileitem=dict(fileid=f.fileid,size=f.size),
                  dest_fileitem=dict(path="/library/"+Path(f.path).stem+_version(f.fileid)+".mkv"))

    def succeed(self,files):
        self.ready.update(f.fileid for f in files)

    def restart(self):
        self.h.plugin.stop_service()
        self.h.start_plugin()
        self.h.plugin.init_plugin(self.cfg)
        self.addCleanup(self.h.plugin.stop_service)

    def test_delayed_share_moves_and_restarts(self):
        self.visible=self.files[:3]
        self.succeed(self.visible)
        for _ in range(3):
            r=self.h.send()
            self.assertEqual((r['state'],r["cms"]),("processing","incomplete"))
        self.restart()
        self.visible=self.files[3:15]
        self.succeed(self.visible)
        self.h.send()
        self.h.send()
        self.notify.assert_not_called()
        self.visible=self.files[15:]
        self.succeed(self.visible)
        self.assertEqual(self.h.send()["cms"],"accepted")
        self.restart()
        self.assertEqual(self.h.send()["cms"],"accepted")
        self.notify.assert_called_once()
        self.h.transfer.assert_not_called()

    def test_download_bytes_nonmedia_and_subtitle(self):
        sub=item(self.folder.path+"/sub.srt","801")
        sub.size=600
        nfo=item(self.folder.path+"/show.nfo","802")
        nfo.size=300
        self.lookup.update({f.path:f for f in [sub,nfo]})
        self.h.payload["batch"]=group([self.key],bytes=sum(f.size for f in self.files)+900)
        self.succeed(self.files)
        self.h.send()
        self.h.send()
        self.visible.extend([sub,nfo])
        self.h.send()
        self.notify.assert_not_called()
        self.succeed([sub])
        self.assertEqual(self.h.send()["cms"],"accepted")
        self.notify.assert_called_once()

    def test_events_late_final_history_and_competing_workers(self):
        self.succeed(self.files[:-1])
        self.assertEqual(self.h.send()["state"],"processing")
        self.notify.assert_not_called()
        self.succeed(self.files[-1:])
        with ThreadPoolExecutor(8) as pool:
            list(pool.map(lambda _:cms_sync.wake(self.h.plugin,_version,[self.files[-1].path]),range(32)))
        self.notify.assert_called_once()
        self.assertEqual(self.h.send()["cms"],"accepted")
        self.h.transfer.assert_called_once()

    def test_three_links_out_of_order_and_no_mixed_batch(self):
        keys=[self.key,"b"*64,"c"*64]
        self.h.storage.list_files.side_effect=None
        direct=[item(self.root.path+f"/X{i}.mkv",str(i+801)) for i in range(4)]
        for f in direct:
            f.size=99999
            self.lookup[f.path]=f
        self.succeed(direct)
        self.h.storage.list_files.return_value=direct
        for i in (2,0,0):
            self.assertEqual(self.h.send(key=keys[i],ids=[direct[i].fileid],batch=group(keys))["cms"],"waiting")
        self.h.send(key="d"*64,ids=[direct[3].fileid],batch=group(["d"*64,"e"*64]))
        self.notify.assert_not_called()
        self.assertEqual(self.h.send(key=keys[1],ids=[direct[1].fileid],batch=group(keys))["cms"],"accepted")
        self.notify.assert_called_once()

    def test_wrong_marker_then_repaired(self):
        self.succeed(self.files)
        original=self.history
        def wrong(path,storage):
            row=original(path,storage)
            if path==self.files[-1].path:
                row.dest_fileitem["path"]="/library/old.mkv"
            return row
        self.h.records.get_by_src.side_effect=wrong
        self.assertEqual(self.h.send()["state"],"failed")
        self.notify.assert_not_called()
        self.h.records.get_by_src.side_effect=original
        self.assertEqual(self.h.send()["cms"],"accepted")
        self.notify.assert_called_once()

    def test_unknown_result_not_replayed(self):
        self.succeed(self.files)
        self.notify.side_effect=TimeoutError
        self.assertEqual(self.h.send()["cms"],"unknown")
        self.restart()
        self.assertEqual(self.h.send()["cms"],"unknown")
        self.notify.assert_called_once()

    def test_missing_proof_and_changed_scope_block(self):
        self.succeed(self.files)
        self.h.payload["batch"]=group([self.key])
        self.assertEqual(self.h.send()["cms"],"blocked")
        self.h.send(batch=group([self.key],manifest=manifest(self.files)))
        self.notify.assert_not_called()

    def test_disabled_legacy_and_changed_config(self):
        self.succeed(self.files)
        self.h.plugin.init_plugin({**self.cfg,"cms_enabled":False})
        self.assertNotIn("cms",self.h.send())
        self.h.plugin.init_plugin(self.cfg)
        self.assertEqual(self.h.send()["cms"],"blocked")
        del self.h.payload["batch"]
        self.assertNotIn("cms",self.h.send())
        self.notify.assert_not_called()

    def test_real_event_handler_wakes_once_after_admission_finishes(self):
        self.succeed(self.files)
        self.h.in_queue.return_value="still-settling"
        self.assertEqual(self.h.send()["cms"],"waiting")
        self.notify.assert_not_called()
        self.h.in_queue.return_value=None
        for f in self.files:
            self.h.plugin.completed(NS(event_data={"fileitem":f}))
        timer=self.h.plugin._timer
        timer.join(4)
        self.assertFalse(timer.is_alive())
        self.notify.assert_called_once()

    def test_configuration_change_cannot_redirect_pending_work(self):
        self.succeed(self.files[:-1])
        self.h.send()
        self.succeed(self.files[-1:])
        self.h.plugin.init_plugin({**self.cfg,"cms_url":"https://other.invalid"})
        self.assertEqual(self.h.send()["cms"],"blocked")
        cms_sync.wake(self.h.plugin,_version,[self.files[-1].path])
        self.notify.assert_not_called()

    def test_wrong_file_same_count_then_restored(self):
        self.succeed(self.files)
        self.files[-1].size+=1
        self.assertEqual(self.h.send()["cms"],"incomplete")
        self.files[-1].size-=1
        self.assertEqual(self.h.send()["cms"],"blocked")
        self.notify.assert_not_called()

    def test_late_event_after_expiration_never_submits(self):
        import time
        self.succeed(self.files[:-1])
        self.h.send()
        self.succeed(self.files[-1:])
        with mock.patch.object(cms_sync,"time",NS(time=lambda:time.time()+4000)):
            cms_sync.wake(self.h.plugin,_version,[self.files[-1].path])
        self.notify.assert_not_called()

    def test_crash_during_send_retains_claim(self):
        self.succeed(self.files)
        self.notify.side_effect=SystemExit
        with self.assertRaises(SystemExit):
            self.h.send()
        self.restart()
        self.assertEqual(self.h.send()["cms"],"unknown")
        self.notify.assert_called_once()

    def test_ordinary_folder_and_separate_batches(self):
        self.h.plugin.init_plugin({**self.cfg,"source_dir":"/下载/其他洗版"})
        self.h.payload["upgrade"]=False
        self.succeed(self.files)
        self.h.records.get_by_src.side_effect=lambda path,storage:NS(
            src_fileitem=dict(fileid=self.lookup[path].fileid),status=True,
            dest_fileitem=dict(path="/library/"+Path(path).name))
        self.visible=self.files[:8]
        self.h.payload["batch"]=group([self.key],manifest=manifest(self.visible))
        self.assertEqual(self.h.send()["cms"],"accepted")
        self.visible=self.files[8:]
        key="e"*64
        self.assertEqual(self.h.send(key=key,batch=group([key],manifest=manifest(self.visible)))["cms"],"accepted")
        self.assertEqual(self.notify.call_count,2)

    def test_rejected_config(self):
        for url in ["http://user@host", "https://host/path", "http://host?q=1", "file:///tmp",
                    "https://host:bad", ""]:
            self.assertIsNone(cms_sync.configuration({**self.cfg,"cms_url":url}))

    def test_http_contract(self):
        # Use the original function despite the outer transport mock.
        config=cms_sync.configuration(self.cfg)
        with mock.patch.object(cms_sync,"HTTPConnection") as conn:
            response=conn.return_value.getresponse.return_value.__enter__.return_value
            for response.status,body,expected in ((200,b'{"code":200}',True),(200,b'{"code":500}',False),
                                                   (302,b'{"code":200}',False)):
                response.read.return_value=body
                self.assertEqual(_notify(config),expected)
            self.assertEqual(conn.return_value.request.call_count,3)
            self.assertEqual(conn.return_value.request.call_args.args,("GET","/api/sync/lift_by_token?type=lift_sync&token=synthetic"))


_notify=cms_sync._notify
