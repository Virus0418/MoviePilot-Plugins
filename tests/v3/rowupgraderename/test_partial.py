"""Joint checks with MP's actual durable admission table and read adapter."""
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock
import sqlite3
import time
from contextlib import closing
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from app.db.models.transferpending import TransferPending
import test_cms_sync as base
from test_cms_sync import item, group, manifest, cms_sync, _version
from unittest import TestCase


class PartialTests(TestCase):
    def setUp(self):
        c = self.c = base.BatchTests()
        self.addCleanup(c.doCleanups)
        c.setUp()
        self.h = c.h
        engine = create_engine("sqlite:///" + str(Path(self.h.tmp.name) / "admissions.db"))
        self.addCleanup(engine.dispose)
        TransferPending.__table__.create(engine)
        self.factory = sessionmaker(engine)
        self.h.storage.transfer_admission_repository._session_factory = self.factory
        self.failed = {}

        def history(path, storage):
            return self.failed.get(path) or c.history(path, storage)
        self.h.records.get_by_src.side_effect = history
        self.h.in_queue.side_effect = lambda storage,src_path: getattr(self.failed.get(src_path),"transfer_task_id",None)

    def fail(self, f, state="failed"):
        row = NS(id=int(f.fileid), status=False, src=f.path, src_fileitem=dict(fileid=f.fileid,size=f.size),
                 transfer_task_id="job"+f.fileid, transfer_settlement_revision=1)
        self.failed[f.path] = row
        with self.factory.begin() as db:
            db.add(TransferPending(task_id=row.transfer_task_id, storage="u115", src_path=f.path,
                   planning_input={}, input_fingerprint="a"*64, execution_state=state,
                   terminal_history_id=row.id, settlement_revision=1))
        return row

    def test_mixed_sixteen_split_last_episode_not_visible(self):
        c = self.c
        self.fail(c.files[0])
        c.succeed(c.files[1:15])
        for n in (1,3,3,9,15):
            c.visible=c.files[:n]
            r=self.h.send()
            self.assertEqual(r["cms"],"incomplete")
            c.notify.assert_not_called()
        c.restart()
        c.visible=c.files
        self.h.send()
        cms_sync.recover(self.h.plugin,_version)
        c.notify.assert_not_called()
        c.succeed(c.files[15:])
        for _ in range(3):
            r=self.h.send()
            self.assertEqual((r["state"],r["completed"],r["cms"]),("failed",15,"accepted"))
        c.notify.assert_called_once()

    def test_retry_or_mismatched_revision_is_not_terminal(self):
        c=self.c
        c.succeed(c.files[:-1])
        row=self.fail(c.files[-1],"retry_wait")
        self.h.send()
        with self.factory.begin() as db:
            db.query(TransferPending).update(dict(execution_state="failed",settlement_revision=2))
        self.h.send()
        cms_sync.recover(self.h.plugin,_version)
        c.notify.assert_not_called()
        row.transfer_settlement_revision=2
        self.assertEqual(self.h.send()["cms"],"accepted")
        c.notify.assert_called_once()

    def test_all_failed_or_only_subtitle_succeeded(self):
        c=self.c
        for f in c.files:self.fail(f)
        sub=item(c.folder.path+"/side.srt","806")
        sub.size=800
        c.lookup[sub.path]=sub
        c.visible.append(sub)
        c.succeed([sub])
        self.h.payload["batch"]=group([c.key],manifest=manifest(c.visible))
        self.assertEqual(self.h.send()["state"],"failed")
        cms_sync.recover(self.h.plugin,_version)
        c.notify.assert_not_called()

    def test_only_the_verified_batch_can_resume_after_restart(self):
        import json
        c = self.c
        self.h.send()
        database = Path(self.h.tmp.name) / "organize.sqlite3"
        with closing(sqlite3.connect(database)) as db, db:
            current, = db.execute("SELECT binding FROM cms_parts").fetchone()
            binding = json.loads(current)
            binding[0] = cms_sync._binding(self.h.plugin._cms, self.h.plugin._root, previous=True)
            db.execute("UPDATE cms_parts SET binding=?", (json.dumps(binding, sort_keys=True),))
        c.succeed(c.files)
        restored = database.parent / "restored"
        restored.mkdir()
        with closing(sqlite3.connect(database)) as source, closing(sqlite3.connect(restored / database.name)) as dest:
            source.backup(dest)
        self.h.tmp = NS(name=str(restored))
        c.restart()
        self.assertEqual(self.h.plugin.organize({"check": True, "protocol": 5, "protocols": [4, 5]}),
                         {"state": "ready", "protocol": 4})
        self.assertEqual(self.h.send(protocol=3)["state"], "incompatible")
        other = item(c.folder.path + "/Unrelated.mkv", "888")
        other.size = 9000
        c.lookup[other.path] = other
        c.visible = [other]
        c.succeed(c.visible)
        key = "b" * 64
        self.assertEqual(self.h.send(key=key, batch=group([key], manifest=manifest(c.visible)))["cms"], "accepted")
        c.notify.assert_called_once()
        c.notify.reset_mock()
        c.visible = c.files
        cms_sync.recover(self.h.plugin, _version)
        cms_sync.wake(self.h.plugin, _version, [c.files[0].path])
        c.notify.assert_not_called()
        attempts = self.h.transfer.call_count
        self.assertEqual(self.h.send()["cms"], "accepted")
        self.assertEqual(self.h.transfer.call_count, attempts)
        c.restart()
        cms_sync.recover(self.h.plugin, _version)
        self.assertEqual(self.h.send()["cms"], "accepted")
        c.notify.assert_called_once()

    def test_approved_stuck_movie_restarts_without_row(self):
        c=self.c
        c.visible=[]
        self.h.dispatcher._all_exts_override=[".mkv",".mp4"]
        for i,(name,size) in enumerate([("A.MKV",636976),("B.MP4",296080),("Feature.mkv",69102497865),("other.DOC",100)]):
            f=item(c.folder.path+"/"+name,str(900+i))
            f.size=size
            c.visible.append(f)
            c.lookup[f.path]=f
        self.h.payload["batch"]=group([c.key],bytes=sum(f.size for f in c.visible))
        c.succeed(c.visible[2:3])
        for f in c.visible[:2]:self.fail(f,"settling")
        r=self.h.send()
        self.assertEqual((r["completed"],r["total"],r["cms"]),(1,3,"waiting"))
        with self.factory.begin() as db:
            db.query(TransferPending).update(dict(execution_state="failed"))
        with sqlite3.connect(Path(self.h.tmp.name)/"organize.sqlite3") as db:
            db.execute("UPDATE cms_parts SET expires=?",(int(time.time())-3600,))
        c.notify.assert_not_called()
        c.restart()
        timer=self.h.plugin._recovery
        timer.cancel()
        self.h.plugin._recover(timer,0)
        c.restart()
        cms_sync.recover(self.h.plugin,_version)
        c.notify.assert_called_once()
        self.h.transfer.assert_not_called()

    def test_gap_across_links_and_duplicate_failure_events(self):
        c=self.c
        direct=[item(c.root.path+f"/S01E{i:02}.mkv",str(i+801)) for i in range(16)]
        keys=[f"{i:064x}" for i in range(16)]
        for f in direct:
            f.size=99999
            c.lookup[f.path]=f
        self.h.storage.list_files.side_effect=None
        self.h.storage.list_files.return_value=direct
        c.succeed(direct[1:])
        self.fail(direct[0])
        for i in [0,0,*range(15,1,-1)]:
            self.h.send(key=keys[i],ids=[direct[i].fileid],batch=group(keys))
            cms_sync.wake(self.h.plugin,_version,[direct[0].path])
            c.notify.assert_not_called()
        self.h.send(key=keys[1],ids=[direct[1].fileid],batch=group(keys))
        cms_sync.recover(self.h.plugin,_version)
        c.notify.assert_called_once()
