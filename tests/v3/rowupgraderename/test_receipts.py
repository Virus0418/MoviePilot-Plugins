"""Batch-level MP history, using the real admission table and simulated cloud."""

import time
from types import SimpleNamespace as NS
from unittest import TestCase, mock

from app.db.models.transferpending import TransferPending
import test_partial as fixture
from test_cms_sync import cms_sync, group, item, _version


class ReceiptTests(TestCase):
    def setUp(self):
        self.f = fixture.PartialTests()
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()
        self.c, self.h = self.f.c, self.f.h
        self.now = int(time.time())
        self.h.payload.update(mode="submit", expires=self.now+3600, submitted=self.now-15)
        self.h.records.list_success_by_src.return_value = []

    def expire(self):
        [(timer, _)] = self.h.plugin._quiet.values()
        self.assertEqual(timer.interval, 5)
        timer.cancel()
        timer.function()

    def test_three_links_native_first_and_sidecars(self):
        c,h = self.c,self.h
        c.cfg.update(source_dir="/wash")
        h.plugin.init_plugin(c.cfg)
        h.payload["upgrade"] = False
        folders = [item(c.root.path+f"/pack{i}",str(201+i),kind="dir") for i in (1,3,4)]
        keys = ["a"*64, "b"*64, "c"*64]
        table = {c.root.path:folders[:]}
        h.storage.list_files.side_effect=lambda fileitem,recursion:table[fileitem.path]
        for i, (n,d) in enumerate(zip((1,3,4),folders)):
            c.lookup[d.path]=d
            video=item(d.path+f"/Test.S03E0{n}.mkv",str(301+i))
            video.size=177
            c.lookup[video.path]=video
            c.succeed([video])
            table[d.path]=[video, item(d.path+"/poster.png",str(501+i))]
            if n==3:
                # MP's dispatcher omits parent_fileid. Capture it at intercept.
                h.plugin.verify_target(NS(event_data=NS(fileitem=video,cancel=False)))
                table[c.root.path].remove(d)
            if n==1:
                other=item(d.path+"/Test.S03E01.mp4","888")
                other.parent_fileid=d.fileid
                other.size=888
                c.lookup[other.path]=other
                c.succeed([other])
                h.plugin.verify_target(NS(event_data=NS(fileitem=other,cancel=False)))
        c.restart()
        def send(i):
            return h.send(key=keys[i],batch=group(keys,bytes=9999),ids=[folders[i].fileid],
                          season=3,episodes=[(1,3,4)[i]])
        self.assertEqual(send(2)["cms"],"waiting")
        self.assertEqual(send(0)["completed"],2)
        self.assertFalse(h.plugin._quiet)
        self.assertEqual(send(1)["completed"],1)
        self.expire()
        for i in (0,1,2):
            self.assertEqual(send(i)["cms"],"accepted")
        c.notify.assert_called_once()
        h.transfer.assert_not_called()

    def test_incomplete_episode_coverage_and_quiet_reset(self):
        c = self.c
        self.h.payload.update(season=1,episodes=list(range(1,17)))
        for n in (1,3,15):
            c.visible=c.files[:n]
            c.succeed(c.visible)
            self.h.send()
            self.assertFalse(self.h.plugin._quiet)
        c.visible = c.files
        c.succeed(c.files)
        self.h.send()
        old = next(iter(self.h.plugin._quiet.values()))[0]
        self.h.plugin.completed(NS(event_data={"fileitem":c.files[-1]}))
        old.function()
        c.notify.assert_not_called()
        self.h.plugin._timer.join(2)
        self.expire()
        c.notify.assert_called_once()

    def test_retry_in_same_directory_blocks_even_when_absent_from_listing(self):
        c = self.c
        c.succeed(c.files)
        self.h.send()
        with self.f.factory.begin() as db:
            db.add(TransferPending(task_id="late",storage="u115",src_path=c.folder.path+"/late.mkv",
                                   planning_input={},input_fingerprint="a"*64,execution_state="retry_wait"))
        self.expire()
        c.notify.assert_not_called()
        with self.f.factory.begin() as db:
            db.query(TransferPending).update(dict(src_path=c.folder.path+"-other/late.mkv"))
        self.h.send()
        self.expire()
        c.notify.assert_called_once()

    def test_partial_failure_and_unrelated_sidecars(self):
        c=self.c
        self.f.fail(c.files[0])
        c.succeed(c.files[1:])
        c.visible.extend([item(c.folder.path+"/extra.srt","901"), item(c.folder.path+"/cover.png","902")])
        self.assertEqual(self.h.send()["state"],"failed")
        self.expire()
        c.notify.assert_called_once()

    def test_observe_only_after_long_gap(self):
        c=self.c
        self.h.payload.update(mode="observe",expires=self.now-300)
        c.succeed(c.files[:-1])
        self.h.send()
        self.h.transfer.assert_not_called()
        self.assertFalse(self.h.plugin._quiet)
        c.succeed(c.files[-1:])
        self.h.send()
        self.expire()
        c.notify.assert_called_once()
        self.h.transfer.assert_not_called()

    def test_moved_folder_requires_its_exact_id(self):
        c=self.c
        self.h.storage.list_files.side_effect=lambda **kwargs:[]
        c.succeed(c.files)
        row=c.history(c.files[0].path,"u115")
        row.src_fileitem["parent_fileid"]="999"
        self.h.records.list_success_by_src.return_value=[row]
        self.assertEqual(self.h.send()["state"],"missing")
        self.assertFalse(self.h.plugin._quiet)
        row.src_fileitem["parent_fileid"]=c.folder.fileid
        self.assertEqual(self.h.send()["state"],"done")
        self.expire()
        c.notify.assert_called_once()

    def test_restart_and_timeout_no_redelivery(self):
        c=self.c
        c.succeed(c.files)
        self.h.send()
        c.restart()
        cms_sync.recover(self.h.plugin,_version)
        c.notify.side_effect=TimeoutError
        self.expire()
        c.restart()
        cms_sync.recover(self.h.plugin,_version)
        self.assertEqual(self.h.send()["cms"],"unknown")
        c.notify.assert_called_once()

    def test_new_related_move_restarts_quiet_period(self):
        c = self.c
        c.visible = c.files[:1]
        c.succeed(c.visible)
        self.h.send()
        old = next(iter(self.h.plugin._quiet.values()))[0]
        later = c.files[1]
        later.parent_fileid = c.folder.fileid
        from app.plugins.rowupgraderename.receipts import remember
        remember(self.h.plugin, later)
        old.function()
        c.notify.assert_not_called()
        self.h.send()
        self.assertFalse(self.h.plugin._quiet)
        c.succeed([later])
        self.assertEqual(self.h.send()["completed"], 2)
        self.expire()
        c.notify.assert_called_once()

    def test_same_batch_more_than_an_hour_apart(self):
        c = self.c
        keys = [c.key,"b"*64]
        c.visible = c.files[:1]
        c.succeed(c.visible)
        self.h.send(batch=group(keys))
        self.assertFalse(self.h.plugin._quiet)
        other = item(c.root.path+"/other.mkv","600")
        other.size = 20000
        c.lookup[other.path] = other
        c.succeed([other])
        self.h.storage.list_files.side_effect=lambda fileitem,recursion:[other]
        clock = NS(time=lambda:self.now+3601,monotonic=time.monotonic)
        with mock.patch.object(cms_sync, "time", clock), mock.patch.object(fixture.base.fixture.bridge, "time", clock):
            self.assertEqual(self.h.send(key=keys[1], batch=group(keys), ids=["600"],
                                         expires=self.now+7201)["cms"], "waiting")
            self.expire()
        c.notify.assert_called_once()

    def test_all_failed_and_unknown_identifiers_stay_blocked(self):
        c = self.c
        c.visible = c.files[:2]
        for f in c.visible:
            self.f.fail(f)
        self.h.send()
        self.assertFalse(self.h.plugin._quiet)
        self.h.send(ids=["5555"])
        self.assertFalse(self.h.plugin._quiet)
        self.h.transfer.assert_not_called()

    def test_short_and_long_gaps_never_start_a_partial_timer(self):
        c = self.c
        c.visible = c.files[:1]
        c.succeed(c.visible)
        keys = [c.key, "b"*64]
        for seconds in (0, 5, 10, 30, 300):
            clock = NS(time=lambda:self.now+seconds, monotonic=time.monotonic)
            with mock.patch.object(cms_sync,"time",clock), mock.patch.object(fixture.base.fixture.bridge,"time",clock):
                self.h.send(batch=group(keys))
                cms_sync.recover(self.h.plugin, _version)
                self.assertFalse(self.h.plugin._quiet)
                c.notify.assert_not_called()

    def test_history_without_admission_or_episode_numbers(self):
        movie = item(self.c.folder.path+"/Movie.mkv", "711")
        movie.size = 20000
        self.c.lookup[movie.path] = movie
        self.c.visible = [movie]
        self.c.succeed([movie])
        self.assertEqual(self.h.send(batch=group([self.c.key]))["cms"], "waiting")
        self.expire()
        self.c.notify.assert_called_once()

    def test_new_protocol_ignores_manifest_drift_but_not_a_different_batch(self):
        c = self.c
        c.succeed(c.files)
        self.assertEqual(self.h.send(batch=group([c.key],bytes=1))["cms"],"waiting")
        self.assertEqual(self.h.send(batch=group([c.key],manifest="0"*64))["cms"],"waiting")
        self.assertEqual(self.h.send(batch=group([c.key,"d"*64]))["cms"],"blocked")
        self.expire()
        c.notify.assert_called_once()
