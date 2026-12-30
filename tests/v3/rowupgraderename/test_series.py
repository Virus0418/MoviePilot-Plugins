"""Synthetic mixed releases through the MP planner, native queue and ROW settlement."""
from contextlib import ExitStack, closing
import sqlite3
from unittest import TestCase, mock

import test_admission as fixture
from test_movie_queue import native_queue, TransferPending
from test_plugin import item


class SeriesTests(TestCase):
    def setUp(self):
        t = self.t = fixture.AdmissionTests()
        self.addCleanup(t.doCleanups)
        t.setUp()
        t.package(series=True, season=2, count=8, release="黑暗荣耀")
        self.h = t.h
        t.media["layout"] = {"size": 8, "positions": []}

    def test_pack_restart_and_coverage(self):
        t = self.t
        for s in (1, 2):
            for n in range(1, 9):
                t.add(f"黑暗荣耀.S{s:02}E{n:02}", 500, s == 2)
        t.visible.append(item(t.pack.path + "/poster.jpg", "908"))
        self.h.payload.update(diagnostics=True)
        self.assertEqual(self.h.send()["total"], 8)
        events = self.h.plugin.records()["active"]
        self.assertEqual([(e["candidates"], e["excluded"], e["selected"]) for e in events], [(17, 9, 8)])
        t.c.succeed(t.real[:-1])
        self.assertEqual(self.h.send()["completed"], 7)
        self.assertFalse(self.h.plugin._quiet)
        t.c.restart()
        self.assertEqual(self.h.send()["completed"], 7)
        t.finish()

    def test_relative_folders_conflicting_file_and_wrong_work(self):
        t = self.t
        folders = [item(t.pack.path + "/" + label, str(990+i), kind="dir")
                   for i, label in enumerate(("Season 1", "第二季"))]
        pack = t.pack
        table = {pack.path: folders}
        for i, folder in enumerate(folders):
            t.pack = folder
            table[folder.path] = [t.add("E01", 500, i == 1)]
        table[folders[1].path].extend([t.add("Show.S01E02", 500, False),
                                      t.add("Show.S02E03.[tmdbid=99999]", 500, False)])
        self.h.storage.list_files.side_effect = lambda fileitem, recursion: table.get(fileitem.path, [pack])
        self.h.payload["episodes"] = [1]
        self.assertEqual(self.h.send()["total"], 1)
        t.finish()

    def test_wrong_only_and_pre_upgrade_ticket(self):
        t = self.t
        t.add("Show.S01E01", 500, False)
        self.assertEqual(self.h.send()["state"], "scope")
        t.add("Show.S02E02", 500)
        t.c.restart()
        with mock.patch("app.plugins.rowupgraderename.organize._MOVIE_RULES_LOADED", t.f.now):
            self.assertEqual(self.h.send()["state"], "scope")
        t.dispatch.assert_not_called()

    def test_no_quota_or_gap_filter(self):
        self.h.payload["episodes"] = [2]
        self.t.add("Show.S02E01.花絮", 500, False)
        for n in range(1, 11):
            self.t.add(f"Show.S02E{n:02}", 500)
        self.assertEqual(self.h.send()["total"], 10)
        self.t.finish()

    def test_normal_bare_season(self):
        self.h.payload["episodes"] = [1, 5]
        for n in range(1, 9):
            self.t.add(f"E{n:02}", 500)
        self.assertEqual(self.h.send()["total"], 8)
        self.t.finish()

    def test_source_replaced_before_dispatch(self):
        f = self.t.add("Show.S02E01", 500)
        replacement = item(f.path, f.fileid)
        replacement.size = 501
        self.t.c.lookup[f.path] = replacement
        self.h.send()
        self.t.dispatch.assert_not_called()

    def test_legacy_plan_is_only_reconciled(self):
        t = self.t
        layout = t.media.pop("layout")
        t.add("Show.S02E01", 500)
        self.assertEqual(self.h.send()["total"], 1)
        t.c.restart()
        t.media["layout"] = layout
        t.add("Show.S02E02", 500, False)
        t.c.succeed(t.real)
        result = self.h.send()
        self.assertIn("total", result)
        self.assertEqual((result["total"], result["completed"]), (1, 1))
        t.dispatch.assert_called_once()

    def test_multi_season_parent_does_not_supply_a_leaf_season(self):
        from app.plugins.rowupgraderename.series import select
        prefix = "/Season 1/" + self.t.media["lane"] + "/The.Glory.S01-S02/"
        files = [(prefix + name + ".mkv", str(i)) for i, name in enumerate(
            ("S01E01", "S02E01", "E02", "Season 02/E03", "Season 01/S02E04"))]
        self.assertEqual(select(files, self.t.media), [files[1], files[3]])

    def test_ambiguous_parent_or_malformed_map(self):
        t = self.t
        t.add("Show.S01E01.S02E02", 500, False)
        for positions in ([[0, 9]] * 8, [[1, True]], [[0, 1]]):
            layout = {"size": len(positions), "positions": positions}
            self.assertEqual(self.h.send(media={**t.media, "layout": layout})["state"], "scope")
        self.assertEqual(self.h.send()["state"], "scope")
        t.dispatch.assert_not_called()

    def test_unmapped_run(self):
        for n in range(1, 17):
            self.t.add(f"E{n:02}", 500, False)
        self.assertEqual(self.h.send()["state"], "scope")
        self.t.dispatch.assert_not_called()

    def test_absolute_queue_and_restore(self):
        t = self.t
        t.media["layout"]["positions"] = [[0, n] for n in range(9, 17)]
        for n in range(1, 17):
            t.add(f"E{n:02}", 500_000_000, n > 8)
        from app.modules.themoviedb import TheMovieDbModule
        t.chain.recognize_media.return_value = TheMovieDbModule._build_media_info_base(
            None, dict(id=34307, name="黑暗荣耀", original_name="The Glory", media_type="tv",
                       first_air_date="2022-12-30", genre_ids=[], original_language="ko"), None, 34307)
        self.h.storage.get_item.side_effect = lambda f: f
        self.h.storage.get_parent_item.return_value = t.pack
        with ExitStack() as scope:
            real, factory = native_queue(scope, t)
            result = self.h.send()
            self.assertEqual(result.get("total"), 8, result)
            with factory() as db:
                rows = db.query(TransferPending).all()
                self.assertCountEqual([r.src_path for r in rows], [v.path for v in t.real])
                self.assertEqual(real._queue.qsize(), 8)
                for row in rows:
                    plan = row.planning_input
                    self.assertEqual(str(plan["media_id"]), "34307")
                    self.assertEqual(plan["meta"]["begin_season"], 2)
                    self.assertEqual(plan["meta"]["begin_episode"], int(row.src_path[-6:-4])-8)
            path = self.h.plugin.get_data_path() / "organize.sqlite3"
            with closing(sqlite3.connect(path)) as src, closing(sqlite3.connect(str(path)+".bak")) as dst:
                src.backup(dst)
            self.h.plugin.stop_service()
            corrupt = path.with_suffix(".bad")
            corrupt.write_bytes(b"damaged backup" * 100)
            original = path.read_bytes()
            with closing(sqlite3.connect(corrupt)) as src, self.assertRaises(sqlite3.DatabaseError):
                src.execute("PRAGMA integrity_check").fetchone()
            self.assertEqual(path.read_bytes(), original)
            path.unlink()
            with closing(sqlite3.connect(str(path)+".bak")) as src, closing(sqlite3.connect(path)) as dst:
                src.backup(dst)
            t.c.restart()
            self.h.in_queue.side_effect = None
            self.h.in_queue.return_value = None
            self.assertEqual(self.h.send()["total"], 8)
            self.assertEqual(t.dispatch.call_count, 8)
            self.assertEqual(self.h.send(media={**t.media, "layout": {"size":8, "positions":[]}})["state"], "scope")

    def test_mapped_receipts_require_target_coverage(self):
        t = self.t
        t.media["layout"]["positions"] = [[0, n] for n in range(9, 17)]
        for n in range(1, 17):
            t.add(f"E{n:02}", 500, n > 8)
        self.assertEqual(self.h.send()["total"], 8)
        t.c.succeed(t.real)
        self.assertEqual(self.h.send().get("reason"), "history_mismatch")
        self.assertFalse(self.h.plugin._quiet)
        history = self.h.records.get_by_src.side_effect

        def mapped(path, storage):
            row = history(path, storage)
            if row:
                row.dest_fileitem["path"] = f"/library/Show.S02E{int(path[-6:-4])-8:02}.mkv"
            return row

        self.h.records.get_by_src.side_effect = mapped
        t.finish()

    def test_group_positions_and_source_conflict(self):
        t = self.t
        t.media["layout"]["positions"] = [[1, n] for n in range(9, 17)]
        t.add("Show.S01E01", 500, False)
        t.add("Show.S01E10", 500)
        self.assertEqual(self.h.send()["total"], 1)
        meta = t.dispatch.call_args.kwargs["meta"]
        self.assertEqual((meta.begin_season, meta.begin_episode), (2, 2))

    def test_verified_group_crosses_local_numbering_in_both_directions(self):
        from app.plugins.rowupgraderename.series import mapped_span, select
        for positions in ([[1, n] for n in range(9, 13)] + [[2, n] for n in range(1, 5)],
                          [[2, n] for n in range(5, 13)]):
            self.t.media["layout"]["positions"] = positions
            files = [(self.t.pack.path + f"/Show.S{s:02}E{n:02}.mkv", str(i))
                     for i, (s, n) in enumerate(positions, 1)]
            self.assertEqual(select(files, self.t.media), files)
            self.assertEqual([mapped_span(path, self.t.media) for path, _ in files],
                             [[2, n, n] for n in range(1, 9)])
            self.assertFalse(select([files[3 if positions[0][0] == 2 else 4]], self.t.media))

    def test_sibling_source_cannot_complete_a_clipped_or_sparse_request(self):
        t = self.t
        layout = t.media["layout"]
        layout["positions"] = [[2, i] for i in range(5, 13)]
        for n in range(1, 5):
            t.add(f"Show.S02E{n:02}", 500, False)
        for conflicts in (None, [[0, i] for i in range(1, 5)] + [[2, i] for i in range(1, 9)]):
            if conflicts:
                layout["conflicts"] = conflicts
            self.assertEqual(self.h.send(episodes=[1])["state"], "scope")
            self.assertEqual(self.h.send(episodes=[1, 2, 3, 4])["state"], "scope")
            self.assertNotIn("明确错季，不继续整理", str(self.h.plugin.get_page()))
            t.dispatch.assert_not_called()
        for n in range(9, 13):
            t.add(f"Show.S02E{n:02}", 500)
        self.assertEqual(self.h.send()["total"], 4)
        self.assertEqual([c.kwargs["meta"].begin_episode for c in t.dispatch.call_args_list], [5, 6, 7, 8])
        t.c.succeed(t.real)
        history = self.h.records.get_by_src.side_effect

        def mapped(path, storage):
            row = history(path, storage)
            if row:
                row.dest_fileitem["path"] = f"/library/Show.S02E{int(path[-6:-4])-4:02}.mkv"
            return row

        self.h.records.get_by_src.side_effect = mapped
        t.c.restart()
        reply = self.h.send()
        self.assertEqual((reply["completed"], reply["cms"]), (4, "waiting"))
        self.assertEqual(t.dispatch.call_count, 4)
        t.c.notify.assert_not_called()

    def test_cross_season_and_unlabelled_ambiguity_require_independent_evidence(self):
        from app.plugins.rowupgraderename.series import select, valid_layout
        t = self.t
        t.media["layout"].update(positions=[[2, n] for n in range(1, 5)] + [[3, n] for n in range(1, 5)],
                                 conflicts=[[3, 1], [0, 1]])
        for label in ("Show.S03E01", "E01"):
            self.assertFalse(select([(t.pack.path + "/" + label + ".mkv", "1")], t.media))
        for conflicts in ([], [[True, 1]], [[1, 0]], [[2, 1], [2, 1]], "bad"):
            self.assertFalse(valid_layout({**t.media["layout"], "conflicts": conflicts}))

    def test_direct_coordinates_with_group_require_exact_receipts(self):
        t = self.t
        t.media["layout"].update(positions=[[1, n] for n in range(9, 17)])
        t.add("Show.S02E01", 500)
        self.assertEqual(self.h.send()["total"], 1)
        t.c.succeed(t.real)
        history = self.h.records.get_by_src.side_effect

        def wrong(path, storage):
            row = history(path, storage)
            row.dest_fileitem["path"] = "/library/Show.S02E02.mkv"
            return row

        self.h.records.get_by_src.side_effect = wrong
        self.assertEqual(self.h.send().get("reason"), "history_mismatch")
        t.c.notify.assert_not_called()

    def test_duplicate_bare_episode_cannot_fall_back_to_local(self):
        self.t.media["layout"]["positions"] = [[s, n] for s in (1, 3) for n in range(9, 13)]
        for n in range(9, 13):
            self.t.add(f"E{n:02}", 500)
        self.assertEqual(self.h.send()["state"], "scope")
        self.assertNotIn("明确错季，不继续整理", str(self.h.plugin.get_page()))
        self.t.dispatch.assert_not_called()

    def test_mapped_and_local_target_collision_stops_before_first_call(self):
        self.t.media["layout"]["positions"] = [[1, n] for n in range(9, 17)]
        self.t.add("Show.S01E09-E10", 500)
        self.t.add("Show.S02E02", 500)
        self.assertEqual(self.h.send()["state"], "scope")
        self.t.dispatch.assert_not_called()

    def test_open_old_directory_accepts_legal_late_episode_but_not_newly_eligible_mix(self):
        t = self.t
        t.media.pop("layout")
        t.add("Show.S02E01", 500)
        self.assertEqual(self.h.send()["total"], 1)
        t.c.restart()
        with mock.patch("app.plugins.rowupgraderename.organize._MOVIE_RULES_LOADED", t.f.now):
            t.add("Show.S02E02", 500)
            self.assertEqual(self.h.send(mode="advance")["total"], 2)
            t.add("Show.S02E03", 500)
            t.add("Show.S01E04", 500)
            self.assertEqual(self.h.send(mode="advance")["total"], 2)
        self.assertEqual(t.dispatch.call_count, 2)

    def test_settled_ticket_does_not_expand_after_restart(self):
        t = self.t
        t.media.pop("layout")
        self.h.payload["episodes"] = [1]
        t.add("Show.S02E01", 500)
        self.h.send()
        t.finish()
        t.c.restart()
        t.add("Show.S02E02", 500)
        for mode in ("advance", "submit", "observe"):
            reply = self.h.send(mode=mode)
            self.assertEqual((reply["state"], reply["total"]), ("done", 1))
        t.dispatch.assert_called_once()
        t.c.notify.assert_called_once()

    def test_wrong_season_message_requires_all_files_and_no_submission(self):
        t = self.t
        t.package(series=True, season=1, count=3, release="绝望写手.S01")
        for n in range(1, 4):
            t.add(f"绝望写手.S04E{n:02}", 500, False)
        reply = self.h.send(diagnostics=True)
        self.assertEqual((reply["state"], reply["dispatch"], reply["reason"]),
                         ("scope", "not_sent", "season_mismatch"))
        self.assertEqual((reply["key"], reply["media"]), (self.h.payload["key"], t.media))
        self.assertEqual(reply["diagnostics"][-1]["reason"], "season_mismatch")
        self.assertIn("明确错季，不继续整理", str(self.h.plugin.get_page()))
        t.dispatch.assert_not_called()
        t.c.notify.assert_not_called()

    def test_terminal_season_proof_requires_complete_release_and_survives_restart(self):
        from test_cms_sync import manifest
        t = self.t
        t.package(series=True, season=1, count=3, release="绝望写手.S01")
        files = [t.add(f"绝望写手.S04E{n:02}", 500, False) for n in range(1, 4)]
        self.h.payload.update(season_review=True)
        batch = self.h.payload["batch"]
        for metadata in ({}, {"bytes": 2000}, {"bytes": 0}, {"manifest": manifest(files[:-1])},
                         {"bytes": 1500, "digest": "0"*64}, {"bytes": 1500, "manifest": ""}):
            reply = self.h.send(batch={**batch, **metadata})
            self.assertNotIn("season_proof", reply)
            self.assertNotIn("reason", reply)
        batch["bytes"] = 1500
        with mock.patch("app.plugins.rowupgraderename.organize.Host.active_under", return_value=True):
            self.assertNotIn("season_proof", self.h.send())
        with mock.patch("app.plugins.rowupgraderename.organize.Host.active_under", return_value=False):
            reply = self.h.send()
            self.assertEqual(len(reply["season_proof"]), 64, reply)
            t.c.restart()
            t.add("Show.S01E02", 500, False)
            self.assertNotIn("season_proof", self.h.send())
            self.assertNotIn("season_proof", self.h.send(batch={**batch, "bytes": 2000}))
            self.assertEqual(self.h.send(mode="advance")["state"], "scope")
        t.dispatch.assert_not_called()
        t.c.notify.assert_not_called()

    def test_lost_submit_reply_rechecks_the_sealed_source_without_readmission(self):
        t = self.t
        video = t.add("Show.S04E01", 500, False)
        self.h.payload.update(season_review=True)
        self.h.payload["batch"].update(bytes=500)
        with mock.patch("app.plugins.rowupgraderename.organize.Host.active_under", return_value=False):
            first = self.h.send()
            self.assertIn("season_proof", first)
            t.c.restart()
            self.assertEqual(self.h.send(), first)
            t.queued.add(video.path)
            self.assertNotIn("season_proof", self.h.send())
            t.queued.clear()
            fid = video.fileid
            video.fileid = "998"
            self.assertNotIn("season_proof", self.h.send())
            video.fileid = fid
            t.visible.clear()
            t.add("Show.S02E01", 500, False)
            self.assertNotIn("season_proof", self.h.send())
            t.visible[:] = [video]
            self.assertEqual(self.h.send(), first)
            t.c.succeed([video])
            self.assertNotIn("season_proof", self.h.send())
        with closing(sqlite3.connect(self.h.plugin.get_data_path() / "organize.sqlite3")) as db:
            for table, expected in (("retired", 1), ("rejected", 1), ("trace_events", 1),
                                    ("sent", 0), ("jobs", 0), ("dispatch_facts", 0)):
                self.assertEqual(db.execute("SELECT count(*) FROM " + table).fetchone()[0], expected, table)
        t.dispatch.assert_not_called()
        t.c.notify.assert_not_called()

    def test_lost_submit_reply_requires_original_evidence_before_table_creation(self):
        t = self.t
        video = t.add("Show.S04E01", 500, False)
        self.h.payload.update(season_review=True)
        self.h.payload["batch"].update(bytes=500)
        with mock.patch("app.plugins.rowupgraderename.organize.Host.active_under", return_value=False):
            first = self.h.send()
            self.assertIn("season_proof", first)
            path = self.h.plugin.get_data_path() / "organize.sqlite3"
            with closing(sqlite3.connect(path)) as db, closing(sqlite3.connect(":memory:")) as snapshot:
                db.backup(snapshot)
                for mutation in ("DROP TABLE receipt_scope", "DROP TABLE source_moves", "DROP TABLE dispatch_facts",
                                 "DELETE FROM retired", "DELETE FROM trace_events",
                                 "UPDATE trace_events SET body=json_remove(body,'$.season_origin')",
                                 "INSERT INTO trace_events(trace,at,stage,body) SELECT trace,at,'dispatch',body FROM trace_events"):
                    with self.subTest(mutation=mutation):
                        with db:
                            db.execute(mutation)
                        original = list(db.iterdump())
                        self.assertNotIn("season_proof", self.h.send())
                        self.assertEqual(list(db.iterdump()), original)
                        snapshot.backup(db)
                with db:
                    db.execute("INSERT INTO source_moves VALUES(?,?,?,?)", (t.pack.fileid, video.fileid, video.path, t.f.now))
                self.assertNotIn("season_proof", self.h.send())
        t.dispatch.assert_not_called()
        t.c.notify.assert_not_called()

    def test_no_terminal_proof_for_mixed_labels_or_a_claim_on_another_ticket(self):
        import json
        t = self.t
        file = t.add("Show.S04E01", 500, False)
        t.add("Show.S05E02", 500, False)
        self.h.payload.update(season_review=True)
        self.h.payload["batch"].update(bytes=1000)
        with mock.patch("app.plugins.rowupgraderename.organize.Host.active_under", return_value=False):
            self.assertNotIn("season_proof", self.h.send())
            t.visible.pop()
            self.h.payload["batch"].update(bytes=500)
            with closing(sqlite3.connect(self.h.plugin.get_data_path() / "organize.sqlite3")) as db:
                db.execute("INSERT INTO jobs VALUES(?,?,?,?)",
                           ("a"*64, "[]", json.dumps([[file.path, str(file.fileid)]]), t.f.now))
                db.commit()
            self.assertNotIn("season_proof", self.h.send())
        t.dispatch.assert_not_called()
        t.c.notify.assert_not_called()

    def test_original_ticket_review_is_never_a_submission(self):
        t = self.t
        t.add("Show.S04E01", 500, False)
        self.h.payload["batch"].update(bytes=500)
        review = dict(mode="series_check", season_review=True)
        self.assertNotIn("season_proof", self.h.send(**review))
        self.assertEqual(self.h.send()["state"], "scope")
        with mock.patch("app.plugins.rowupgraderename.organize.Host.active_under", return_value=False), \
                mock.patch("app.plugins.rowupgraderename.organize.time.time", return_value=t.f.now+90000):
            t.add("Show.S02E02", 500, False)
            self.assertNotIn("season_proof", self.h.send(**review))
            t.visible.pop()
            reply = self.h.send(**review)
            self.assertEqual(reply["reason"], "season_mismatch", reply)
            self.assertIn("season_proof", reply)
        t.dispatch.assert_not_called()
        t.c.notify.assert_not_called()

    def test_original_refusal_requires_intact_ledger_and_unchanged_tree(self):
        t = self.t
        video = t.add("Show.S04E01", 500, False)
        self.h.payload["batch"].update(bytes=500)
        review = dict(mode="series_check", season_review=True)
        with mock.patch("app.plugins.rowupgraderename.organize.Host.active_under", return_value=False):
            self.assertEqual(self.h.send()["reason"], "season_mismatch")
            path = self.h.plugin.get_data_path() / "organize.sqlite3"
            with closing(sqlite3.connect(path)) as db, closing(sqlite3.connect(":memory:")) as snapshot:
                db.backup(snapshot)
                for mutation in ("DROP TABLE source_moves", "DROP TABLE receipt_scope", "DROP TABLE dispatch_facts",
                                 "UPDATE trace_events SET body=json_set(body,'$.reason','scope')",
                                 "UPDATE trace_events SET body=json_remove(body,'$.season_origin')",
                                 "INSERT INTO trace_events(trace,at,stage,body) SELECT trace,at,'dispatch',body FROM trace_events"):
                    with self.subTest(mutation=mutation):
                        with db:
                            db.execute(mutation)
                        self.assertNotIn("season_proof", self.h.send(**review))
                        self.assertFalse(db.execute("SELECT 1 FROM rejected").fetchone())
                        snapshot.backup(db)
            with mock.patch("app.plugins.rowupgraderename.organize.time.time", return_value=t.f.now + 35 * 86400):
                self.assertNotIn("season_proof", self.h.send(**review))
            self.assertNotIn("season_proof", self.h.send(**review, submitted=self.h.payload["submitted"] - 1))
            original_id = video.fileid
            video.fileid = "998"
            self.assertNotIn("season_proof", self.h.send(**review))
            video.fileid = original_id
            proof = self.h.send(**review)["season_proof"]
            self.assertEqual(self.h.send(**review)["season_proof"], proof)
            video.fileid = "999"
            self.assertNotIn("season_proof", self.h.send(**review))
        t.dispatch.assert_not_called()
        t.c.notify.assert_not_called()

    def test_scope_conflicts_and_partial_selection_have_no_season_message(self):
        t = self.t
        a = t.add("Show.S04E01", 500, False)
        b = t.add("Show.S04E02", 500, False)
        for attribute in ("path", "fileid"):
            with mock.patch.object(b, attribute, getattr(a, attribute)):
                self.assertEqual(self.h.send()["state"], "scope")
                self.assertNotIn("明确错季，不继续整理", str(self.h.plugin.get_page()))
        t.add("Show.S04E03.[tmdbid=99999]", 500, False)
        self.assertEqual(self.h.send()["state"], "scope")
        t.dispatch.assert_not_called()
        self.assertIn("来源不符", str(self.h.plugin.get_page()))
        t.add("Show.S02E01", 500)
        self.assertEqual(self.h.send()["total"], 1)
        t.dispatch.assert_called_once()
        self.assertNotIn("明确错季，不继续整理", str(self.h.plugin.get_page()))


    def test_existing_queue_is_not_an_unsubmitted_season_refusal(self):
        video = self.t.add("Show.S04E01", 500, False)
        self.t.queued.add(video.path)
        self.assertEqual(self.h.send()["state"], "scope")
        self.assertNotIn("明确错季，不继续整理", str(self.h.plugin.get_page()))
        self.t.dispatch.assert_not_called()
