"""Offline records, replay boundaries and display-only metadata."""
from contextlib import closing
from hashlib import sha256
import json
import sqlite3
from unittest import TestCase

import test_admission as fixture
from test_cms_sync import group


class JournalTests(TestCase):
    def setUp(self):
        self.t = fixture.AdmissionTests()
        self.addCleanup(self.t.doCleanups)
        self.t.setUp()
        self.t.package()
        self.h, self.c = self.t.h, self.t.c
        self.trace = "row-" + sha256(("row:" + self.c.key).encode()).hexdigest()[:20]
        self.db = self.h.plugin.get_data_path() / "organize.sqlite3"
        self.h.payload.update(diagnostics=True, title="可信电影", year="2024")

    def events(self):
        return self.h.plugin.records(self.trace)["records"]

    def test_other_work_is_unknown_and_explicit_failure_is_terminal(self):
        from app.plugins.rowupgraderename.page import _summary
        video = self.t.add("Feature", 2000_000_000)
        self.c.succeed([video])
        row = self.h.records.get_by_src(video.path, storage="u115")
        row.media_id = "123"
        self.h.records.get_by_src.side_effect = None
        self.h.records.get_by_src.return_value = row
        for success, state, reason, summary in (
                (True, "uncertain", "history_mismatch", "结果未知"),
                (False, "failed", "history_failed", "MP 整理失败")):
            row.status = success
            if not success:
                row.media_id = self.t.media["tmdb_id"]
                self.t.delegated.add((self.c.key, video.fileid))
            reply = self.h.send(mode="observe")
            self.assertEqual(reply["state"], state)
            event = reply["diagnostics"][-1]
            self.assertEqual((event["stage"], event["reason"], event["attempts"]), ("history", reason, 0))
            self.assertEqual(_summary(self.events()[-1]), summary)
            self.assertIn(summary, str(self.h.plugin.get_page()))
            self.assertFalse(self.h.plugin._quiet)
        self.t.dispatch.assert_not_called()
        self.c.notify.assert_not_called()

    def test_title_before_admission_and_one_task_after_restart_and_backup(self):
        self.assertEqual(self.h.plugin.records(), {"active": [], "history": []})
        self.assertFalse(self.db.exists())
        self.t.add("Trailer", 1000, False)
        self.t.add("扫码领福利", 9000, False)
        self.t.visible.append(fixture.item(self.t.pack.path + "/cover.jpg", "998"))
        reply = self.h.send()
        self.assertEqual(reply["state"], "missing")
        row, = self.h.plugin.records()["active"]
        self.assertEqual((row["title"], row["year"], row["trace_id"]), ("可信电影", "2024", self.trace))
        self.assertEqual((row["candidates"], row["excluded"], row["selected"], row["attempts"]), (3, 3, 0, 0))
        self.assertEqual(row["reason"], "filtered")
        before = self.events()
        self.h.send()
        self.assertEqual(self.events(), before)
        self.t.add("Unfamiliar.KOREAN.1080p", 10000_000_000)
        proposal = self.h.send(movie_files=[])
        self.assertEqual(self.h.send(movie_files=proposal["movie_files"])["dispatch"], "accepted")
        scans = self.h.storage.list_files.call_count
        for _ in range(3):
            self.h.send(mode="advance")
        self.assertEqual(self.h.storage.list_files.call_count, scans)
        self.t.dispatch.assert_called_once()
        self.t.chain.recognize_media.assert_not_called()
        self.t.chain.recognize_by_meta.assert_not_called()
        self.c.restart()
        self.c.succeed(self.t.real)
        self.assertEqual(self.h.send(mode="observe")["state"], "done")
        records = self.h.plugin.records()
        self.assertEqual(records["active"], [])
        row, = records["history"]
        self.assertEqual((row["state"], row["attempts"], row["accepted"], row["completed"]), ("done", 1, 1, 1))
        self.assertEqual((row["selected"], row["excluded"], row["candidates"]), (1, 3, 4))
        events = self.events()
        self.assertEqual(sum(r["reason"] == "mp_call" for r in events), 1)
        self.assertEqual(events[-1]["reason"], "history_match")
        self.assertEqual([r["time"] for r in events], sorted(r["time"] for r in events))
        for secret in (self.c.key, self.t.pack.path, "Unfamiliar", "可信电影", "电影密钥", "http", "movie_files"):
            self.assertNotIn(secret, json.dumps(events, ensure_ascii=False))
        self.h.records.get_by_src.reset_mock()
        self.h.records.get_by_media_identity.reset_mock()
        folder = self.db.parent / "copy"
        folder.mkdir()
        with closing(sqlite3.connect(self.db)) as source, closing(sqlite3.connect(folder / self.db.name)) as dest:
            source.backup(dest)
        self.h.plugin.get_data_path = lambda: folder
        self.assertEqual(self.h.plugin.records(), records)
        self.assertEqual(self.events(), events)
        self.h.records.get_by_src.assert_not_called()
        self.h.records.get_by_media_identity.assert_not_called()
        self.assertEqual([api["path"] for api in self.h.plugin.get_api()], ["/organize"])
        self.assertEqual(self.h.plugin.records(self.c.key), {"records": []})
        self.h.plugin.stop_service()
        self.assertEqual(self.h.plugin.records(), {"active": [], "history": []})
        self.assertEqual(self.events(), [])

    def test_display_is_not_binding_and_invalid_values_never_enter_events(self):
        self.t.add("Anonymous", 2500_000_000)
        self.assertEqual(self.h.send(title="same", year=2024)["state"], "processing")
        self.assertEqual(self.h.send(title="same", year="wrong")["state"], "processing")
        row, = self.h.plugin.records()["active"]
        self.assertEqual(row["title"], "same")
        self.assertNotIn("year", row)
        for bad in ("", "x"*161, "https://invalid/secret", "token=secret", "<iframe>", "bad\x00title", None):
            self.assertEqual(self.h.send(title=bad, year="2015")["state"], "processing")
        self.t.dispatch.assert_called_once()
        row, = self.h.plugin.records()["active"]
        self.assertEqual(row["title"], "same")
        self.assertNotIn("year", row)
        self.assertNotIn("secret", str(self.events()))

    def test_old_row_reuses_only_history_already_matched(self):
        self.t.add("Unknown", 2500_000_000)
        self.h.payload.pop("title")
        self.h.payload.pop("year")
        self.h.payload.pop("diagnostics")
        self.assertNotIn("diagnostics", self.h.send())
        self.assertNotIn("title", self.h.plugin.records()["active"][0])
        self.c.succeed(self.t.real)
        history = self.h.records.get_by_src.side_effect
        def matched(path, storage):
            result = history(path, storage)
            result.title, result.year = "来自历史", "2015"
            return result
        self.h.records.get_by_src.side_effect = matched
        self.assertEqual(self.h.send()["state"], "done")
        row, = self.h.plugin.records()["history"]
        self.assertEqual((row["title"], row["year"]), ("来自历史", "2015"))
        self.h.records.get_by_media_identity.assert_not_called()

    def test_active_task_survives_history_limit_and_polling(self):
        self.assertEqual(self.h.send()["state"], "missing")
        for n in range(55):
            key = f"{n+1:064x}"
            self.h.send(key=key, batch=group([key]), title="同名", year=str(1940+n), parent="998")
        rows = self.h.plugin.records()
        self.assertEqual([r["trace_id"] for r in rows["active"]], [self.trace])
        self.assertEqual(len(rows["history"]), 50)
        self.assertEqual(len({r["year"] for r in rows["history"]}), 50)
        for i in range(68):
            self.h.send(mode="observe" if i % 2 else "submit")
        self.assertEqual(len(self.events()), 64)
        self.t.dispatch.assert_not_called()
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE trace_events SET at=1 WHERE trace=?", (self.trace,))
        self.assertFalse(self.events())
        self.assertFalse(self.h.plugin.records()["active"])

    def test_failed_call_and_uncertain_claim_are_distinct(self):
        self.t.add("Foreign", 2500_000_000)
        self.t.dispatch.side_effect = TimeoutError("secret")
        self.assertEqual(self.h.send()["state"], "unavailable")
        event = self.events()[-1]
        self.assertEqual((event["state"], event["attempts"], event["accepted"]), ("unknown", 1, None))
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE dispatch_facts SET outcome='reserved'")
        self.c.restart()
        self.h.send(mode="observe")
        self.assertIsNone(self.events()[-1]["attempts"])
        self.assertNotIn("secret", str(self.events()))
        self.t.dispatch.assert_called_once()
