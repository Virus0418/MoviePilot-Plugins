"""Explicit administrator requests through the existing authenticated bridge."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import sqlite3
from time import time
from unittest import TestCase, mock
from types import SimpleNamespace as NS

import test_admission as fixture


class ManualMovie(TestCase):
    def setUp(self):
        self.t = fixture.AdmissionTests()
        self.addCleanup(self.t.doCleanups)
        self.t.setUp()
        self.files = self.t.retry_fixture()
        self.h = self.t.h
        self.video = self.t.real[0]
        self.source = {k: self.h.payload[k] for k in ("key", "ids", "folder", "parent", "media", "upgrade")}
        arrival = int(time()) - 90000
        self.source.update(protocol=4, manual_movie=1, movie_files=[], arrival=arrival,
                           submitted=arrival-60, expires=arrival+3600)

    def send(self, mode="manual_check", **kw):
        return self.h.plugin.organize({**self.source, "mode": mode, **kw})

    def offer(self):
        result = self.send()
        self.assertEqual(result["state"], "sources", result)
        self.assertEqual((result["movie_files"], result["size"]), (self.files, self.video.size))
        self.t.dispatch.assert_not_called()
        return dict(mode="manual_submit", size=result["size"], stamp=result["stamp"], movie_files=self.files,
                    until=int(time()) + 25, grant="a"*32)

    def test_numbered_release_requires_the_same_single_feature_on_click(self):
        self.t.package(release="远航第二部：归途")
        self.t.visible.clear()
        self.video = self.t.add("Voyage.2026", 19_870_000_000)
        self.files = [[self.video.fileid, self.t.pack.name + "/" + self.video.name]]
        click = self.offer()
        self.t.add("Voyage.Part.2", 300_000_000, False)
        self.assertEqual(self.send(**click)["state"], "missing")
        self.t.dispatch.assert_not_called()
        self.t.visible.pop()
        self.assertEqual(self.send(**click)["dispatch"], "accepted")
        self.assertNotIn("dispatch", self.send(**click))
        self.t.dispatch.assert_called_once()

    def test_supplements_are_not_offered_for_manual_submission(self):
        for label in ("Film.2016.Sample.x264", "Film.Official.Trailer.English.1080p", "Movie.Promo.H264",
                      "电影.广告.请勿删除", "Movie.Teaser.Japanese", "Film.2019.Preview.Exclusive"):
            with self.subTest(label=label):
                self.t.visible.clear()
                self.t.add(label, 300_000_000, False)
                self.assertEqual(self.send()["state"], "missing")
        self.t.dispatch.assert_not_called()
        self.t.c.notify.assert_not_called()

    def test_old_filtered_ticket_requires_one_new_click_without_renaming(self):
        from test_cms_sync import manifest
        self.t.visible.clear()
        self.video = self.t.add(fixture.GANTZ, 9_160_000_000)
        self.files = [[self.video.fileid, "Films/" + self.video.name]]
        # Only the 5/5/0 totals and the video name were reported. All four siblings are synthetic.
        for i, name in enumerate(("poster.jpg", "film.srt", "details.nfo", "Film.Sample.mkv")):
            other = fixture.item(self.t.pack.path + "/" + name, str(850 + i))
            other.size = 2_000_000
            self.t.visible.append(other)
        self.source.update(manifest=manifest(self.t.visible), download_bytes=sum(v.size for v in self.t.visible))
        # Reproduce the old pre-plan filter without shipping the old implementation.
        with mock.patch("app.plugins.rowupgraderename.admission.select", return_value=[]):
            result = self.h.send(diagnostics=True)
        event = result["diagnostics"][0]
        self.assertEqual((event["reason"], event["candidates"], event["excluded"], event["selected"],
                          event["attempts"], event["accepted"]), ("filtered", 5, 5, 0, 0, 0))
        self.t.c.restart()
        for mode, files in (("observe", []), ("retry", self.files), ("submit", [])):
            reply = self.h.send(mode=mode, movie_files=files)
            self.assertNotIn("retryable", reply)
            self.assertEqual(reply.get("dispatch"), "not_sent")
        offer = self.offer()
        self.assertEqual(self.send(**offer)["dispatch"], "accepted")
        self.assertNotIn("dispatch", self.send(**offer))
        self.t.dispatch.assert_called_once()
        self.assertEqual(self.t.dispatch.call_args.kwargs["fileitem"].path, self.video.path)
        self.t.c.notify.assert_not_called()

    def test_manual_unnamed_feature_with_unmarked_companion_is_bound_once(self):
        from test_cms_sync import manifest
        self.t.visible.clear()
        self.video = self.t.add("001", 15_000_000_000)
        self.files = [[self.video.fileid, "Films/001.mkv"]]
        small = self.t.add("Other", 20_000_000, False)
        self.source.update(manifest=manifest(self.t.visible), download_bytes=self.video.size + small.size)
        click = self.offer()
        small.size += 1
        self.assertEqual(self.send(**click)["state"], "changed")
        small.size -= 1
        self.assertEqual(self.send(**click)["dispatch"], "accepted")
        self.assertNotIn("dispatch", self.send(**click))
        self.t.dispatch.assert_called_once()
        self.assertEqual(self.t.dispatch.call_args.kwargs["fileitem"].path, self.video.path)

    def test_bundle_total_includes_attachments_and_is_still_exact(self):
        from test_cms_sync import manifest
        total = 9_600_000_000
        sidecar = fixture.item(self.t.pack.path + "/artwork.zip", "860")
        self.t.visible.append(sidecar)
        for size in (7_000_000_000, 8_000_000_000, 9_160_000_000):
            with self.subTest(size=size):
                self.video.size, sidecar.size = size, total - size
                digest = manifest(self.t.visible)
                batch = dict(self.h.payload["batch"], bytes=total, manifest=digest)
                self.assertEqual(self.h.send(batch=batch)["movie_files"], self.files)
                self.assertEqual(self.send(download_bytes=total, manifest=digest)["size"], size)
                sidecar.size -= 1
                self.assertNotIn("movie_files", self.h.send(batch=batch))
                self.assertEqual(self.send(download_bytes=total)["state"], "changed")
                sidecar.size += 1
                self.assertNotIn("movie_files", self.h.send(batch=dict(batch, manifest="0"*64)))
                self.assertNotIn("movie_files", self.h.send(batch=dict(batch, bytes=total+1)))
        self.t.dispatch.assert_not_called()

    def test_old_missing_no_plan_concurrent_and_restore(self):
        offer = self.offer()
        with ThreadPoolExecutor(2) as pool:
            replies = list(pool.map(lambda _: self.send(**offer), range(2)))
        self.assertEqual(sum(r.get("dispatch") == "accepted" for r in replies), 1)
        call = self.t.dispatch.call_args.kwargs
        self.assertEqual((call["fileitem"].fileid, call["media_id"], call["force"]),
                         (self.video.fileid, "34307", False))
        self.assertEqual(self.send("manual_result", grant="a"*32)["state"], "pending")
        self.t.c.restart()
        folder = self.t.database.parent / "restored"
        folder.mkdir()
        with closing(sqlite3.connect(self.t.database)) as src, closing(sqlite3.connect(folder/self.t.database.name)) as out:
            src.backup(out)
        self.h.plugin.get_data_path = lambda: folder
        self.t.queued.clear()
        self.assertEqual(self.send(**offer)["state"], "unknown")
        self.t.dispatch.assert_called_once()
        self.t.c.notify.assert_not_called()

    def test_old_and_mixed_protocols(self):
        p = self.h.plugin
        self.assertNotIn("manual_movie", p.organize(dict(check=True, protocol=4)))
        self.assertEqual(p.organize(dict(check=True, protocol=4, manual_movie=1))["manual_movie"], 1)
        self.assertEqual(self.send(protocol=3)["state"], "incompatible")
        self.assertEqual(self.send("observe")["state"], "uncertain")
        self.assertEqual(self.send("manual_result")["state"], "unknown")
        self.t.dispatch.assert_not_called()

    def test_expired_changed_and_multiple(self):
        offer = self.offer()
        self.assertEqual(self.send(**{**offer, "until": 1})["state"], "changed")
        self.video.size += 1
        self.assertEqual(self.send(**offer)["state"], "changed")
        other = self.t.add("Another", 20_000_000)
        self.assertEqual(self.send(**offer)["state"], "changed")
        other.size = 700_000_000
        self.assertEqual(self.send(**offer)["state"], "multiple")
        self.t.dispatch.assert_not_called()

    def test_original_inventory_is_binding(self):
        self.assertEqual(self.send(download_bytes=self.video.size + 1)["state"], "changed")
        self.assertEqual(self.send(manifest="0"*64)["state"], "changed")
        self.assertEqual(self.send(download_bytes=self.video.size)["state"], "sources")
        self.t.dispatch.assert_not_called()

    def test_late_queue_and_success(self):
        offer = self.offer()
        self.t.queued.add(self.video.path)
        self.assertEqual(self.send(**offer)["state"], "pending")
        self.t.queued.clear()
        self.t.c.succeed([self.video])
        self.assertEqual(self.send(**offer)["state"], "changed")
        self.t.dispatch.assert_not_called()
        self.t.c.notify.assert_not_called()

    def test_failure_and_query_exception_do_not_admit(self):
        offer = self.offer()
        self.h.records.get_by_src.side_effect = RuntimeError("private")
        self.assertEqual(self.send(**offer)["state"], "query_failed")
        row = NS(status=False, src=self.video.path, src_fileitem=dict(fileid=self.video.fileid),
                 errmsg="目标目录空间不足 /private/path")
        self.h.records.get_by_src.side_effect = lambda *a, **k: row
        reply = self.send(**offer)
        self.assertEqual(reply["state"], "changed")
        self.assertNotIn("private", str(reply))
        self.t.dispatch.assert_not_called()

    def test_unknown_or_refusal_never_retry(self):
        offer = self.offer()
        self.t.dispatch.side_effect = TimeoutError()
        self.assertEqual(self.send(**offer)["state"], "unknown")
        self.assertEqual(self.send(**offer)["state"], "unknown")
        self.t.dispatch.assert_called_once()

    def test_declined_grant_is_final_but_new_click_can_submit(self):
        offer = self.offer()
        self.t.dispatch.return_value = (False, "private")
        self.assertEqual(self.send(**offer)["dispatch"], "declined")
        self.assertNotIn("dispatch", self.send(**offer))
        self.t.dispatch.assert_called_once()
        self.assertEqual(self.send(**self.fresh("b"))["dispatch"], "declined")
        self.assertEqual(self.t.dispatch.call_count, 2)

    def fresh(self, digit):
        result = self.send()
        self.assertEqual(result["state"], "sources", result)
        self.assertTrue(result["retry"])
        return dict(mode="manual_submit", size=result["size"], stamp=result["stamp"],
                    movie_files=result["movie_files"], until=int(time()) + 25, grant=digit*32)

    def settle_failure(self):
        from app.db.adapters.transfer.execution import TransactionalTransferExecutionRepository
        from app.db.models.transferpending import TransferPending
        from app.chain.transfer.facade import TransferChain
        partial = self.t.f.f
        row = partial.fail(self.video)
        row.errmsg = "目标空间不足 /private"
        self.h.records.get_by_src.side_effect = lambda path, storage: partial.failed.get(path)
        self.h.in_queue.side_effect = lambda storage, src_path: (
            partial.failed[src_path].transfer_task_id if src_path in partial.failed
            else "queued" if src_path in self.t.queued else None)
        with partial.factory.begin() as db:
            db.query(TransferPending).update(dict(planning_input=dict(
                source_fileitem=dict(path=self.video.path, storage="u115", fileid=self.video.fileid, size=self.video.size),
                media_id="34307", media_source="themoviedb", media_type="电影")))
        TransferChain().transfer_execution_repository = TransactionalTransferExecutionRepository(partial.factory)
        return row

    def first(self):
        self.h.in_queue.side_effect = lambda storage, src_path: (
            "job"+self.video.fileid if src_path in self.t.queued else None)
        self.assertEqual(self.send(**self.offer())["dispatch"], "accepted")
        return self.settle_failure()

    def test_original_publisher_name_can_retry_a_settled_failure(self):
        self.t.visible.clear()
        self.video = self.t.add(fixture.GANTZ, 9_160_000_000)
        self.files = [[self.video.fileid, "Films/" + self.video.name]]
        self.first()
        self.assertEqual(self.send("manual_result", grant="a"*32)["reason"], "space")
        second = self.fresh("b")
        self.assertEqual(self.send(**second)["dispatch"], "accepted")
        self.assertEqual(self.send(**second)["state"], "pending")
        self.t.dispatch.assert_called_once()

    def test_same_task_two_revisions_then_success_without_erasing_history(self):
        from app.db.models.transferpending import TransferPending
        row = self.first()
        self.assertEqual(self.send("manual_result", grant="a"*32)["reason"], "space")
        second = self.fresh("b")
        self.assertEqual(self.send(**second)["dispatch"], "accepted")
        self.assertEqual(self.send(**second)["state"], "pending")
        self.t.c.restart()
        self.assertEqual(self.send("manual_result", grant="b"*32)["state"], "pending")
        partial = self.t.f.f
        with partial.factory.begin() as db:
            task = db.query(TransferPending).one()
            self.assertEqual((task.execution_state, task.retry_generation), ("retry_wait", 1))
            task.execution_state = "failed"
        # Seeing the previous settlement again cannot terminate this attempt.
        self.assertEqual(self.send("manual_result", grant="b"*32)["state"], "unknown")
        with partial.factory.begin() as db:
            db.query(TransferPending).update(dict(settlement_revision=2))
        row.transfer_settlement_revision = 2
        row.errmsg = "permission denied /private"
        self.assertEqual(self.send("manual_result", grant="a"*32)["state"], "unknown")
        self.assertEqual(self.send("manual_result", grant="b"*32)["reason"], "permission")
        self.assertNotIn("dispatch", self.send(**second))
        third = self.fresh("c")
        self.assertEqual(self.send(**third)["dispatch"], "accepted")
        with partial.factory.begin() as db:
            task = db.query(TransferPending).one()
            self.assertEqual(task.retry_generation, 2)
            db.delete(task)
        row.status = True
        row.transfer_settlement_revision = 3
        row.media_source, row.media_id, row.type = "themoviedb", "34307", self.t.kind.value
        row.dest_fileitem = {"path": "/library/Movie.mkv"}
        self.h.in_queue.side_effect = None
        self.assertEqual(self.send("manual_result", grant="c"*32)["state"], "done")
        self.assertEqual(self.send(**third)["state"], "done")
        self.t.dispatch.assert_called_once()
        with closing(sqlite3.connect(self.t.database)) as db:
            self.assertEqual(db.execute("SELECT reason FROM manual_attempts ORDER BY rowid").fetchall(),
                             [("space",), ("permission",), ("done",)])
        self.t.c.notify.assert_not_called()

    def test_rename_requires_same_id_and_fresh_unique_listing(self):
        row = self.first()
        new = fixture.item(self.t.pack.path+"/Corrected.mkv", self.video.fileid)
        new.size = self.video.size
        self.t.visible[:] = [new]
        self.t.c.lookup[new.path] = new
        self.t.queued.clear()
        new.fileid = "9876"
        self.assertEqual(self.send()["state"], "changed")
        new.fileid = self.video.fileid
        extra = self.t.add("Other", 700_000_000)
        self.assertEqual(self.send()["state"], "multiple")
        self.t.visible.remove(extra)
        retry = self.fresh("b")
        self.assertEqual(self.send(**retry)["dispatch"], "accepted")
        self.assertEqual(self.t.dispatch.call_args.kwargs["fileitem"].path, new.path)
        self.assertEqual(self.t.dispatch.call_count, 2)
        self.assertEqual(self.send("manual_result", grant="b"*32)["state"], "pending")
        self.assertEqual(row.src, self.video.path)

    def test_automatic_retry_and_manual_offer_cannot_both_dispatch(self):
        offer = self.offer()
        self.assertEqual(self.h.send(mode="retry", movie_files=self.files)["dispatch"], "accepted")
        self.assertEqual(self.send(**offer)["state"], "pending")
        self.t.dispatch.assert_called_once()

    def test_manual_wins_and_existing_cms_batch_settles_once(self):
        self.source.update(arrival=self.t.f.now, submitted=self.t.f.now-300, expires=self.t.f.now+3600,
                           batch=self.h.payload["batch"])
        offer = self.offer()
        self.assertEqual(self.send(**offer)["dispatch"], "accepted")
        self.h.send(mode="retry", movie_files=self.files)
        self.t.dispatch.assert_called_once()
        self.t.c.notify.assert_not_called()
        self.t.c.succeed([self.video])
        self.assertEqual(self.send("manual_result", grant="a"*32)["state"], "done")
        self.t.f.expire()
        self.assertEqual(self.send()["cms"], "accepted")
        self.t.c.restart()
        self.assertEqual(self.send()["cms"], "accepted")
        self.t.c.notify.assert_called_once()

    def test_foreign_claim_and_broken_ledger_fail_closed(self):
        with closing(sqlite3.connect(self.t.database)) as db, db:
            db.execute("INSERT INTO sent VALUES(?,?)", ("f"*64, self.video.fileid))
        self.assertEqual(self.send()["state"], "changed")
        self.t.database.write_bytes(b"not a sqlite database")
        self.assertEqual(self.send()["state"], "query_failed")
        self.t.dispatch.assert_not_called()

    def test_old_automatic_failure_upgrades_without_reopening_dispatch(self):
        # Build a pre-extension ledger from a regular admission and preserve its original claim.
        self.assertEqual(self.h.send(mode="retry", movie_files=self.files)["dispatch"], "accepted")
        row = self.settle_failure()
        with closing(sqlite3.connect(self.t.database)) as db, db:
            db.execute("DROP TABLE manual_attempts")
            db.execute("DELETE FROM trace_events")
            db.execute("DELETE FROM trace_tasks")
        self.t.c.restart()
        offer = self.fresh("b")
        row.transfer_settlement_revision += 1
        self.assertEqual(self.send(**offer)["state"], "pending")
        row.transfer_settlement_revision -= 1
        self.assertEqual(self.send(**offer)["dispatch"], "accepted")
        self.assertNotIn("dispatch", self.send(**offer))
        with closing(sqlite3.connect(self.t.database)) as db:
            self.assertEqual(db.execute("SELECT previous_reason FROM manual_attempts").fetchone(), ("space",))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM sent").fetchone(), (1,))
        self.t.dispatch.assert_called_once()

    def test_bad_durable_identity_and_newer_success_are_never_retried(self):
        from app.db.models.transferpending import TransferPending
        row = self.first()
        with self.t.f.f.factory.begin() as db:
            task = db.query(TransferPending).one()
            plan = task.planning_input
            task.planning_input = {**plan, "media_id": "999"}
        self.assertEqual(self.send()["state"], "changed")
        row.status = True
        row.media_source, row.media_id, row.type = "themoviedb", "34307", self.t.kind.value
        row.dest_fileitem = {"path": "/library/Final.mkv"}
        self.h.in_queue.side_effect = None
        self.h.in_queue.return_value = row.transfer_task_id
        row.transfer_task_id = "another"
        self.assertEqual(self.send()["state"], "pending")
        self.h.in_queue.return_value = None
        self.assertEqual(self.send()["state"], "changed")
        self.t.dispatch.assert_called_once()

    def test_pristine_receipt_needs_intact_ledger_and_no_previous_activity(self):
        with closing(sqlite3.connect(self.t.database)) as db, db:
            db.execute("DELETE FROM trace_events")
            db.execute("DELETE FROM trace_tasks")
        self.assertEqual(self.send()["state"], "source")
        self.source["pristine"] = True
        self.assertEqual(self.send(**self.offer())["dispatch"], "accepted")
        self.t.queued.clear()
        self.assertEqual(self.send()["state"], "unknown")
        self.t.dispatch.assert_called_once()

    def test_no_event_offer_requires_consistent_trace_and_all_claim_tables(self):
        self.source["pristine"] = True
        offer = self.offer()
        with closing(sqlite3.connect(self.t.database)) as db, db:
            db.execute("DELETE FROM trace_events")
        self.assertEqual(self.send()["state"], "source")
        with closing(sqlite3.connect(self.t.database)) as db, db:
            db.execute("DELETE FROM trace_tasks")
        self.assertEqual(self.send(**offer)["state"], "changed")
        self.assertEqual(self.send()["state"], "sources")
        with closing(sqlite3.connect(self.t.database)) as db, db:
            db.execute("DROP TABLE deferred")
        self.assertEqual(self.send()["state"], "source")
        self.t.dispatch.assert_not_called()
        self.t.c.notify.assert_not_called()

    def test_repeated_rename_with_original_manifest_and_intercept(self):
        from test_cms_sync import manifest
        self.source.update(manifest=manifest([self.video]))
        self.first()
        self.h.plugin.verify_target(NS(event_data=NS(fileitem=self.video, cancel=False)))
        self.t.queued.clear()
        self.t.dispatch.return_value = (False, "internal failure")
        for number, grant in enumerate(("b", "c")):
            renamed = fixture.item(self.t.pack.path+f"/Revised{number}.mkv", self.video.fileid)
            renamed.size = self.video.size
            self.t.visible[:] = [renamed]
            self.t.c.lookup[renamed.path] = renamed
            self.assertEqual(self.send(**self.fresh(grant))["dispatch"], "declined")
        self.assertEqual(self.t.dispatch.call_count, 3)
