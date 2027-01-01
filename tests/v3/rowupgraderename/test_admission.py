"""Mixed 115 releases, with MP's real parser, handoff, receipts and CMS settlement."""
from contextlib import closing
from pathlib import Path
import sqlite3
from types import SimpleNamespace as NS
from unittest import TestCase, mock
import test_receipts as fixture
from test_cms_sync import group, item
from app.schemas.types import MediaSource, MediaType


GANTZ = "[www.sdy4.net]杀戮都市：O.Gantz.O.2016.BluRay.1080p.x264.DTS-HD.MA.5.1-NowYS"


class AdmissionTests(TestCase):
    def setUp(self, *, synthetic_receipts=True):
        self.f = fixture.ReceiptTests()
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()
        # Normal fixtures represent a running plugin, not the ambiguous second of an upgrade.
        self.enterContext(mock.patch("app.plugins.rowupgraderename.organize._MOVIE_RULES_LOADED", self.f.now - 1))
        self.c, self.h = self.f.c, self.f.h
        self.dispatch = self.patch("app.chain.transfer.facade.TransferChain").return_value.do_transfer
        self.dispatch.return_value = (True, "ok")
        self.queued = set()
        self.delegated = set()
        def admit(**kwargs):
            if self.dispatch.return_value[0]:
                self.queued.add(kwargs["fileitem"].path)
                self.delegated.add((self.h.payload["key"], kwargs["fileitem"].fileid))
            return self.dispatch.return_value
        if synthetic_receipts:
            # Only calls admitted by this fake MP can supply matching receipts.
            self.enterContext(mock.patch("app.plugins.rowupgraderename.organize.Host.owns",
                                         side_effect=lambda db, key, fid, row: (key, fid) in self.delegated))
            self.enterContext(mock.patch("app.plugins.rowupgraderename.organize.Host.admitted",
                                         side_effect=lambda db, key, fid, task: bool(task and (key, fid) in self.delegated)))
        self.dispatch.side_effect = admit
        self.h.in_queue.side_effect = lambda storage, src_path: (
            "queued" if src_path in self.queued and not self.c.history(src_path, storage) else None)
        self.chain = self.patch("app.chain.media.MediaChain").return_value
        self.chain.recognize_by_meta.return_value = None
        self.real = []
        self.visible = []

    def patch(self, name):
        patch = mock.patch(name)
        self.addCleanup(patch.stop)
        return patch.start()

    def package(self, series=False, upgrade=False, count=1, release="Films", season=4):
        h,c = self.h,self.c
        if not upgrade:
            c.cfg.update(source_dir="/wash")
            h.plugin.init_plugin(c.cfg)
        kind = "tv" if series else "movie"
        season = season if series else 0
        self.kind = MediaType.TV if series else MediaType.MOVIE
        self.media = dict(kind=kind, tmdb_id="34307", season=season,
                          lane=f"ROW-TMDB-{kind}-34307-S{season}-"+"e"*16)
        self.target = NS(type=self.kind,media_id="34307",media_source=MediaSource.TMDB,
                         title="无耻之徒" if series else "英伦对决",
                         original_title="Shameless" if series else "The Foreigner",names=[], year=None if series else "2017")
        self.chain.recognize_media.return_value = self.target
        lane=item(c.root.path+"/"+self.media["lane"],"333",kind="dir")
        self.pack=item(lane.path+("/Shameless.U.S.S04" if series and release=="Films" else "/" + release),"444",kind="dir")
        c.lookup.update({p.path:p for p in (lane,self.pack)})
        h.storage.list_files.side_effect=lambda fileitem,recursion: [self.pack] if fileitem==lane else self.visible
        h.payload.update(parent=c.root.fileid,folder="333",ids=["444"],media=self.media,protocol=4,
                         upgrade=upgrade,batch=group([c.key]))
        if series:
            h.payload.update(episodes=list(range(1,count+1)),season=season)

        def history(path,storage):
            row = c.history(path,storage)
            if row:
                row.media_source="themoviedb"
                row.media_id="34307"
                row.type=self.kind.value
                if series and row.dest_fileitem["path"].startswith("/library/E"):
                    row.dest_fileitem["path"]=row.dest_fileitem["path"].replace("/library/E",f"/library/Show.S{season:02}E")
            return row
        h.records.get_by_src.side_effect=history

    def add(self, name, size, real=True):
        video=item(self.pack.path+"/"+name+".mkv",str(len(self.c.lookup)+500))
        video.size=size
        self.c.lookup[video.path]=video
        self.visible.append(video)
        if real:
            self.real.append(video)
        return video

    def finish(self):
        self.c.succeed(self.real)
        r=self.h.send()
        self.assertEqual((r["state"],r["completed"],r["total"]),("done",len(self.real),len(self.real)))
        self.assertEqual(len(r["markers"]),len(self.real) if self.h.payload["upgrade"] else 0)
        self.f.expire()
        self.assertEqual(self.h.send()["cms"],"accepted")
        self.c.notify.assert_called_once()
        self.assertCountEqual([c.kwargs["fileitem"].fileid for c in self.dispatch.call_args_list],
                              [f.fileid for f in self.real])
        for c in self.dispatch.call_args_list:
            self.assertEqual((c.kwargs["media_id"],c.kwargs["mtype"],c.kwargs["season"]),
                             ("34307",self.kind,self.media["season"] or None))
        self.h.transfer.assert_not_called()

    def test_purpose_tags_survive_trailing_metadata_and_do_not_claim_history(self):
        self.package()
        for label in ("Film.2016.Sample.x264", "Film.Official.Trailer.English.1080p", "Movie.Promo.H264",
                      "电影.广告.请勿删除", "Film.Trailer.HD", "Film.Sample.HEVC", "Release.Teaser.H.265",
                      "Film.2023.Featurette.Behind.The.Scenes", "Film.Preview.French", "片名.廣告.更多好片",
                      "Movie.Sample视频", "Film.Teaser.Blu-Ray", "Film.Trailer.zh-CN", "Film.Promo.VP9"):
            with self.subTest(label=label):
                self.visible.clear()
                clip = self.add(label, 300_000_000, False)
                self.assertEqual(self.h.send(movie_files=[])["state"], "missing")
                self.visible.clear()
                row = NS(src=clip.path, status=True, type=self.kind.value, media_id="34307", media_source="themoviedb",
                         src_fileitem=dict(fileid=clip.fileid, parent_fileid=self.pack.fileid, size=clip.size),
                         dest_fileitem={"path": "/library/" + clip.name})
                self.h.records.list_success_by_src.return_value = [row]
                self.h.records.get_by_src.return_value = row
                self.h.records.get_by_src.side_effect = None
                result = self.h.send(mode="observe", movie_files=[])
                self.assertEqual(result.get("reason"), "history_mismatch")
                self.assertNotIn("movie_files", result)
                self.assertFalse(self.h.plugin._quiet)
                self.h.records.list_success_by_src.return_value = []
                self.h.records.get_by_src.return_value = None
        self.c.notify.assert_not_called()
        self.dispatch.assert_not_called()

    def test_small_encoded_sample_cannot_block_a_feature(self):
        self.package()
        film = self.add("Film.2016", 4_000_000_000)
        self.add("Film.2016.Sample.x264", 30_000_000, False)
        self.assertEqual(self.h.send()["dispatch"], "accepted")
        self.assertEqual(self.dispatch.call_args.kwargs["fileitem"].path, film.path)
        self.finish()

    def test_leaf_evidence_never_borrows_the_release_title(self):
        self.package(release="Film.2016.1080p")
        for name in ("扫码领福利.2016.1080p", "www.unknown.invalid", "offers.example.invalid",
                     "Film.2016.Sample", "Film.CD1"):
            with self.subTest(name=name):
                self.visible.clear()
                self.add(name, 9_160_000_000)
                self.assertEqual(self.h.send(movie_files=[])["state"], "missing")
        self.dispatch.assert_not_called()

    def test_publisher_position_and_competition_are_order_independent(self):
        self.package()
        clean = GANTZ.split("]", 1)[1]

        def reset_package():
            for video in self.visible:
                self.c.lookup.pop(video.path)
            self.visible.clear()

        for name in (GANTZ, clean, "[www.unknown.invalid]" + clean, clean + "[www.unknown.invalid]",
                     clean.replace("2016", "2016[www.unknown.invalid]"), "【关注公众号获取更多资源】" + clean,
                     "Now.Playing.Here", "The.Sample.Movie.2016", "www.new-label.invalid.Film.2016.1080p"):
            with self.subTest(name=name):
                reset_package()
                film = self.add(name, 9_160_000_000)
                self.add("Other", 1, False)
                self.add("Film.Sample", 40_000_000, False)
                self.add("广告", 3_000_000, False)
                for _ in range(2):
                    self.visible.reverse()
                    self.assertEqual(self.h.send(movie_files=[])["movie_files"], [[film.fileid, "Films/"+film.name]])
        for rival, size in (("Film.2160p", 8_000_000_000), ("Film.1080p", 700_000_000),
                            ("Film.Sample", 8_000_000_000), ("广告", 10_000_000_000),
                            ("001", 7_000_000_000), ("Film.CD1", 6_000_000_000), ("Other", 150_000_000),
                            ("Other", None), ("Other", 0)):
            with self.subTest(rival=rival, size=size):
                reset_package()
                self.add(GANTZ, 9_160_000_000)
                self.add(rival, size, False)
                for _ in range(2):
                    self.visible.reverse()
                    self.assertNotIn("movie_files", self.h.send(movie_files=[]))
        self.dispatch.assert_not_called()
        self.c.notify.assert_not_called()

    def test_size_gap_allows_an_unmarked_companion_but_not_a_second_version(self):
        self.package()
        film = self.add("Movie", 18_000_000_000)
        companion = self.add("Other", 20_000_000, False)
        for size, other, expected in ((18_000, 20, True), (9_000, 1, True), (400, 20, False),
                                      (401, 20, True), (18_000, 150, False), (149, 1, False)):
            with self.subTest(size=size, other=other):
                film.size, companion.size = size * 1_000_000, other * 1_000_000
                for _ in range(2):
                    self.visible.reverse()
                    result = self.h.send(movie_files=[])
                    self.assertEqual(result.get("movie_files"), [[film.fileid, "Films/Movie.mkv"]] if expected else None)
        self.dispatch.assert_not_called()

    def test_feature_sized_rival_needs_explicit_purpose_and_a_size_gap(self):
        self.package()
        film = self.add(GANTZ, 9_160_000_000)
        clip = self.add("Movie.Sample", 400_000_000, False)
        self.assertEqual(self.h.send(movie_files=[])["movie_files"], [[film.fileid, "Films/" + film.name]])
        film.size = 700_000_000
        self.assertEqual(self.h.send(movie_files=[])["state"], "missing")
        film.size = 9_160_000_000
        self.visible.remove(clip)
        self.add("Movie", clip.size, False)
        self.assertEqual(self.h.send(movie_files=[])["state"], "missing")
        self.dispatch.assert_not_called()

    def test_excluded_main_cannot_promote_a_leftover(self):
        self.package()
        self.patch("app.plugins.rowupgraderename.admission.exclusions").return_value = [r"www\."]
        film = self.add(GANTZ, 9_160_000_000)
        for size in (1, 40_000_000, 700_000_000):
            self.visible[:] = [film]
            self.add("Unmarked", size, False)
            self.assertEqual(self.h.send()["state"], "missing")
        self.dispatch.assert_not_called()

    def test_movie_ad_first_then_main_then_only_ad_after_restart(self):
        self.package()
        self.add("扫码领福利",6,False)
        self.assertEqual(self.h.send()["state"],"missing")
        self.dispatch.assert_not_called()
        self.assertFalse(self.h.plugin._quiet)
        film=self.add("The.Foreigner.2017.2160p",14_000_000_000)
        self.add("The.Foreigner.2017.sample",80,False)
        self.add("1080p",3,False)
        self.assertEqual(self.h.send()["total"],1)
        self.visible.remove(film)
        self.c.restart()
        self.finish()

    def test_movie_never_calls_title_recognition_or_parent_parser(self):
        self.package()
        self.chain.recognize_media.side_effect = AssertionError
        self.chain.recognize_by_meta.side_effect = AssertionError
        self.patch("app.plugins.rowupgraderename.admission.MetaInfoPath").side_effect = AssertionError
        self.patch("app.plugins.rowupgraderename.movie_labels.MetaInfo").side_effect = AssertionError
        self.add("I.Other.Name.KOREAN.1080p", 20_000_000_000)
        for extra in ("广告", "扫码领福利", "推广视频", "领券", "宣传片", "赞助商", "www.spam.xyz",
                      "Sample01", "Trailer", "预告片", "花絮", "Bonus", "Featurette", "1080p"):
            self.add(extra, 30_000 if extra != "1080p" else 1, False)
        self.assertEqual(self.h.send()["total"], 1)
        self.finish()

    def test_numbered_title_still_requires_complete_unambiguous_contents(self):
        self.package(release="【发布 www.example.invalid】远航第二部：归途")
        for i, size in enumerate((1_340_000, 1_220_000, 1_370_000)):
            image = item(self.pack.path + f"/推广{i}.png", str(901+i))
            image.size = size
            self.visible.append(image)
        film = self.add("Voyage.2026", 19_870_000_000)
        total = sum(v.size for v in self.visible)
        batch = dict(self.h.payload["batch"], bytes=total)
        self.assertEqual(self.h.send(movie_files=[], batch=batch)["movie_files"],
                         [[film.fileid, self.pack.name + "/" + film.name]])
        self.assertEqual(self.h.send(movie_files=[], batch=dict(batch, bytes=total+1))["state"], "missing")
        with mock.patch("app.plugins.rowupgraderename.admission.exclusions", return_value=[r"www\.example"]):
            self.assertEqual(self.h.send(movie_files=[])["state"], "missing")
        film.size = 149_999_999
        self.assertEqual(self.h.send(movie_files=[])["state"], "missing")
        film.size = 19_870_000_000
        for rival, size in (("Voyage.1080p", 300_000_000), ("Other", 20_000_000), ("Voyage.第二部", 20_000_000),
                            ("Voyage.Part.2", 20_000_000), ("Voyage.CD2", 8_000_000_000)):
            self.add(rival, size, False)
            self.assertEqual(self.h.send(movie_files=[])["state"], "missing")
            self.visible.pop()
        self.dispatch.assert_not_called()

    def test_numbered_title_does_not_clear_a_segment_subdirectory(self):
        self.package(release="远航第二部：归途")
        folder = item(self.pack.path + "/第一部", "888", kind="dir")
        video = item(folder.path + "/Voyage.2026.mkv", "889")
        video.size = 19_870_000_000
        lane = self.c.lookup[str(Path(self.pack.path).parent)]
        children = {lane.path: [self.pack], self.pack.path: [folder], folder.path: [video]}
        self.h.storage.list_files.side_effect = lambda fileitem, recursion: children[fileitem.path]
        self.assertEqual(self.h.send(movie_files=[])["state"], "missing")
        self.dispatch.assert_not_called()

    def test_numbered_release_before_load_cannot_be_replayed(self):
        self.package(release="远航第二部：归途")
        video = self.add("Voyage.2026", 19_870_000_000)
        now = self.f.now
        self.h.payload.update(submitted=now-300, expires=now+3400, retry_since=now-180)
        files = [[video.fileid, self.pack.name + "/" + video.name]]
        for mode, confirmed in (("submit", []), ("submit", files), ("retry", files), ("observe", [])):
            reply = self.h.send(mode=mode, movie_files=confirmed)
            self.assertEqual(reply.get("dispatch"), "not_sent")
            self.assertNotIn("retryable", reply)
            self.assertNotIn("movie_files", reply)
        self.dispatch.assert_not_called()

    def test_same_release_with_different_contents(self):
        self.package(upgrade=True, release="【发布 www.new-site.invalid】Film[含花絮]")
        for i in range(3):
            image = item(self.pack.path + f"/poster{i}.jpg", str(901+i))
            image.size = 1300000
            image.extension = "mkv"  # A listing icon cannot promote an image.
            self.visible.append(image)
        self.assertEqual(self.h.send()["state"], "missing")
        for label in ("广告片", "广告视频", "扫码领福利", "www.spam.invalid", "Film.Sample", "Film.Trailer", "Ad.1080p"):
            self.add(label, 30000000000, False)
        self.assertEqual(self.h.send()["state"], "missing")
        film = self.add("Film.2160p", 18980000000)
        self.assertEqual(self.h.send(ids=["999"])["state"], "missing")
        self.dispatch.assert_not_called()
        self.assertEqual(self.h.send()["state"], "missing")
        self.visible[:] = [film]
        self.add("Film.1080p", 1, False)
        for _ in range(2):
            self.assertEqual(self.h.send()["state"], "processing")
        self.dispatch.assert_called_once()
        self.assertEqual(self.dispatch.call_args.kwargs["fileitem"].fileid, film.fileid)
        self.finish()

    def test_expired_release_selects_but_never_submits(self):
        self.package(release="【发布 www.new-site.invalid】Film[含花絮]")
        self.add("Film.2160p", 1_000_000_000)
        self.h.payload.update(mode="observe", expires=self.f.now-1, submitted=self.f.now-4000)
        for _ in range(2):
            reply = self.h.send(diagnostics=True)
            self.assertEqual((reply["state"], reply["dispatch"]), ("missing", "not_sent"))
            row = reply["diagnostics"][0]
            self.assertEqual((row["selected"], row["attempts"]), (1, 0))
            self.assertIn("expired", [event["reason"] for event in reply["diagnostics"]])
        self.dispatch.assert_not_called()
        self.c.notify.assert_not_called()

    def test_movie_rechecks_available_metadata_before_dispatch(self):
        self.package()
        film = self.add("Film", -1)
        self.assertEqual(self.h.send()["state"], "scope")
        film.size = 1_000_000_000
        for conflict in (dict(name="广告.mkv"), dict(extension="jpg"), dict(size=0), dict(size=1), dict(size=film.size+1)):
            self.c.lookup[film.path] = film.model_copy(update=conflict)
            self.h.send()
            self.dispatch.assert_not_called()
        self.c.lookup[film.path] = film
        self.assertEqual(self.h.send()["state"], "processing")
        self.dispatch.assert_called_once()
        self.c.notify.assert_not_called()

    def test_multiple_movies_or_encodes_are_not_ranked_by_size(self):
        self.package(upgrade=True)
        self.add("The.Foreigner.2017.2160p", 22_000_000_000, False)
        second = self.add("The.Foreigner.2017.1080p", 8_000_000_000, False)
        self.assertEqual(self.h.send()["state"], "missing")
        second.size = 700_000_000
        self.assertEqual(self.h.send()["state"], "missing")
        self.add("Other.Movie.2018", 14_000_000_000, False)
        self.assertEqual(self.h.send()["state"], "missing")
        self.dispatch.assert_not_called()
        self.c.notify.assert_not_called()

    def test_source_review_requires_same_leaf_and_ignores_later_siblings(self):
        self.package()
        video = self.add("Anonymous", 10_000_000_000)
        proposal = self.h.send(movie_files=[])
        files = [[video.fileid, "Films/Anonymous.mkv"]]
        self.assertEqual(proposal, dict(state="sources", protocol=4, key=self.c.key,
                                       media=self.media, movie_files=files))
        self.assertEqual(self.h.send(movie_files=[["999", files[0][1]]])["state"], "scope")
        self.assertEqual(self.h.send(movie_files=[[video.fileid, "Films/Other.mkv"]])["state"], "scope")
        other = self.add("Different", 8_000_000_000, False)
        self.assertEqual(self.h.send(movie_files=files)["state"], "missing")
        self.dispatch.assert_not_called()
        self.visible.remove(other)
        self.assertEqual(self.h.send(movie_files=files)["state"], "processing")
        self.visible[:] = [other]
        self.c.restart()
        self.finish()

    def test_moved_history_does_not_promote_remaining_sibling(self):
        self.package(release="【发布 www.new-site.invalid】Film[含花絮]")
        sibling = self.add("Another.File", 9_000_000_000, False)
        path = self.pack.path + "/Already.Moved.mkv"
        history = NS(src=path, src_fileitem=dict(fileid="789", parent_fileid=self.pack.fileid),
                     status=True, type=self.kind.value, media_id="34307", media_source="themoviedb",
                     dest_fileitem={"path": "/library/Already.Moved.mkv"})
        self.h.records.list_success_by_src.return_value = [history]
        self.h.records.get_by_src.side_effect = lambda src, storage: history if src == path else None
        self.assertEqual(self.h.send()["reason"], "history_mismatch")
        self.visible.remove(sibling)
        history.src_fileitem["size"] = 1
        self.assertEqual(self.h.send()["reason"], "history_mismatch")
        history.src_fileitem.pop("size")  # Older histories can be observed but never dispatched.
        self.add("Sample", 9_000_000, False)
        offer = self.h.send(mode="observe", movie_files=[])
        self.assertTrue(offer["history_only"])
        self.assertNotIn("retryable", offer)
        self.assertEqual(offer["movie_files"], [["789", self.pack.name + "/Already.Moved.mkv"]])
        self.assertEqual(self.h.send(mode="observe", movie_files=offer["movie_files"])["reason"], "history_mismatch")
        self.assertFalse(self.h.plugin._quiet)
        self.c.notify.assert_not_called()
        self.dispatch.assert_not_called()

    def test_unnamed_moved_feature_requires_size_and_original_confirmation(self):
        self.package()
        path = self.pack.path + "/001.mkv"
        row = NS(src=path, src_fileitem=dict(fileid="789", parent_fileid=self.pack.fileid),
                 status=True, type=self.kind.value, media_id="34307", media_source="themoviedb",
                 dest_fileitem={"path": "/library/Movie.mkv"})
        self.h.records.list_success_by_src.return_value = [row]
        self.h.records.get_by_src.side_effect = lambda src, storage: row if src == path else None
        self.assertEqual(self.h.send(mode="observe", movie_files=[])["reason"], "history_mismatch")
        row.src_fileitem["size"] = 15_000_000_000
        self.add("Other", 20_000_000, False)
        offer = self.h.send(mode="observe", movie_files=[])
        self.assertTrue(offer["history_only"])
        self.assertEqual(offer["movie_files"], [["789", "Films/001.mkv"]])
        self.assertFalse(self.h.plugin._quiet)
        self.assertEqual(self.h.send(mode="observe", movie_files=offer["movie_files"])["reason"], "history_mismatch")
        self.assertFalse(self.h.plugin._quiet)
        self.c.notify.assert_not_called()
        self.dispatch.assert_not_called()

    def test_moved_extras_never_claim_success_or_enable_sibling_retry(self):
        from app.plugins.rowupgraderename import receipts
        self.retry_fixture()
        for via_hook, name in ((False, "广告"), (False, "Sample"), (True, "Trailer"), (True, "广告"),
                               (False, "www.spam.invalid"), (True, "扫码领福利")):
            with self.subTest(via_hook=via_hook, name=name):
                extra = self.add(name, 900, False)
                extra.parent_fileid = self.pack.fileid
                self.visible.remove(extra)
                self.c.succeed([extra])
                row = self.h.records.get_by_src(extra.path, storage="u115")
                row.src_fileitem["parent_fileid"] = self.pack.fileid
                if via_hook:
                    receipts.remember(self.h.plugin, extra)
                self.h.records.list_success_by_src.return_value = [] if via_hook else [row]
                for _ in range(2):
                    reply = self.h.send(diagnostics=True)
                    self.assertEqual((reply["state"], reply["reason"]), ("uncertain", "history_mismatch"))
                    self.assertNotIn("retryable", reply)
                    self.assertFalse(self.h.plugin._quiet)
                with closing(sqlite3.connect(self.database)) as db:
                    self.assertFalse(db.execute("SELECT files FROM jobs").fetchall())
                    with db:
                        db.execute("DELETE FROM source_moves WHERE fid=?", (extra.fileid,))
        self.dispatch.assert_not_called()
        self.c.notify.assert_not_called()

    def test_nested_extra_is_excluded_before_and_after_mp_moves_it(self):
        from app.plugins.rowupgraderename import receipts
        self.package(release="【发布 www.new-site.invalid】Film[含花絮]")
        folder = item(self.pack.path + "/Extras", "888", kind="dir")
        clip = item(folder.path + "/Film.mkv", "889")
        clip.size = 50000000000
        clip.parent_fileid = folder.fileid
        self.c.lookup.update({folder.path: folder, clip.path: clip})
        self.visible.append(clip)
        lane = self.c.lookup[str(Path(self.pack.path).parent)]
        children = {lane.path: [self.pack], self.pack.path: [folder], folder.path: self.visible}
        self.h.storage.list_files.side_effect = lambda fileitem, recursion: children[fileitem.path]
        self.assertEqual(self.h.send()["state"], "missing")
        receipts.remember(self.h.plugin, clip)
        self.visible.clear()
        self.c.succeed([clip])
        for _ in range(2):
            self.assertEqual(self.h.send(mode="observe", movie_files=[])["reason"], "history_mismatch")
        self.dispatch.assert_not_called()
        self.c.notify.assert_not_called()

    def test_moved_source_metadata_must_not_contradict_the_video(self):
        self.package()
        path = self.pack.path + "/Film.mkv"
        row = NS(src=path, status=True, type=self.kind.value, media_id="34307", media_source="themoviedb",
                 dest_fileitem={"path": "/library/Film.mkv"})
        self.h.records.list_success_by_src.return_value = [row]
        self.h.records.get_by_src.side_effect = lambda src, storage: row
        for conflict in (dict(storage="local"), dict(type="dir"), dict(size=0), dict(name="广告.mkv"),
                         dict(path=self.pack.path + "/Sample.mkv"), dict(extension="jpg")):
            with self.subTest(conflict=conflict):
                row.src_fileitem = dict(fileid="789", parent_fileid=self.pack.fileid, **conflict)
                self.assertEqual(self.h.send(mode="observe", movie_files=[])["reason"], "history_mismatch")
        self.dispatch.assert_not_called()
        self.c.notify.assert_not_called()

    def test_intercept_and_confirmation_do_not_prove_admission(self):
        from app.plugins.rowupgraderename import receipts
        files = self.retry_fixture()
        video, = self.real
        video.parent_fileid = self.pack.fileid
        receipts.remember(self.h.plugin, video)
        self.visible.clear()
        self.c.succeed([video])
        offer = self.h.send()
        self.assertTrue(offer["history_only"])
        self.assertEqual(offer["movie_files"], files)
        self.h.payload.pop("retry_since")
        self.assertEqual(self.h.send(movie_files=[["999", files[0][1]]])["reason"], "history_mismatch")
        self.assertFalse(self.h.plugin._quiet)
        self.assertEqual(self.h.send(movie_files=files)["reason"], "history_mismatch")
        self.assertFalse(self.h.plugin._quiet)
        self.c.restart()
        self.assertEqual(self.h.send()["reason"], "history_mismatch")
        self.dispatch.assert_not_called()
        self.c.notify.assert_not_called()

    def test_visible_history_without_delegation_never_notifies(self):
        files = self.retry_fixture()
        self.c.succeed(self.real)
        for _ in range(2):
            offer = self.h.send()
            self.assertEqual((offer["state"], offer["movie_files"], offer["history_only"]),
                             ("sources", files, True))
            self.assertNotIn("retryable", offer)
            self.assertFalse(self.h.plugin._quiet)
            self.c.restart()
        self.h.payload.pop("retry_since")
        for stale in ([["999", files[0][1]]], [[files[0][0], "Films/Other.mkv"]]):
            self.assertEqual(self.h.send(movie_files=stale)["reason"], "history_mismatch")
        with closing(sqlite3.connect(self.database)) as db:
            self.assertFalse(db.execute("SELECT files FROM jobs").fetchall())
        self.c.notify.assert_not_called()
        self.assertEqual(self.h.send(movie_files=files)["reason"], "history_mismatch")
        self.assertFalse(self.h.plugin._quiet)
        self.c.restart()
        self.assertEqual(self.h.send()["reason"], "history_mismatch")
        self.c.notify.assert_not_called()
        self.dispatch.assert_not_called()
        self.chain.recognize_media.assert_not_called()
        self.chain.recognize_by_meta.assert_not_called()

    def test_queue_needs_the_same_confirmed_leaf_and_live_evidence(self):
        files = self.retry_fixture()
        video, = self.real
        self.queued.add(video.path)
        offer = self.h.send()
        self.assertTrue(offer["history_only"])
        self.assertNotIn("retryable", offer)
        self.h.payload.pop("retry_since")
        self.queued.clear()
        self.assertEqual(self.h.send(movie_files=files)["state"], "uncertain")
        self.assertEqual(self.h.send()["dispatch"], "not_sent")
        self.queued.add(video.path)
        self.assertTrue(self.h.send()["history_only"])
        extra = self.add("Other", 10_000_000_000, False)
        self.assertEqual(self.h.send(movie_files=files)["state"], "uncertain")
        self.visible.remove(extra)
        with closing(sqlite3.connect(self.database)) as db:
            self.assertFalse(db.execute("SELECT files FROM jobs").fetchall())
        self.assertEqual(self.h.send(movie_files=files)["dispatch"], "pending")
        self.assertFalse(self.h.plugin._quiet)
        self.c.succeed(self.real)
        self.assertEqual(self.h.send()["reason"], "history_mismatch")
        self.assertFalse(self.h.plugin._quiet)
        self.c.notify.assert_not_called()
        self.dispatch.assert_not_called()

    def test_protocol_guards_all_movie_commands_before_reading_sources(self):
        self.package()
        self.add("Film.2024", 9_000_000_000)
        for mode in ("submit", "observe", "advance", "retry", "prepare"):
            for protocol in (None, 1, 2, 3, 5, "4", 4.0, True):
                packet = dict(self.h.payload, mode=mode, protocol=protocol, movie_files=[])
                if protocol is None:
                    del packet["protocol"]
                self.assertEqual(self.h.plugin.organize(packet), {"state": "incompatible", "protocol": 4})
        for mode in ("submit", "observe", "advance", "retry"):
            self.assertEqual(self.h.plugin.organize(dict(self.h.payload, mode=mode))["state"], "incompatible")
        self.h.storage.list_files.assert_not_called()
        self.chain.recognize_media.assert_not_called()
        self.chain.recognize_by_meta.assert_not_called()
        self.dispatch.assert_not_called()
        self.c.notify.assert_not_called()

    def test_pre_upgrade_movie_waits_for_its_own_confirmed_roster(self):
        import json
        from app.plugins.rowupgraderename import cms_sync, _version
        self.package()
        self.add("Other.Title.2015", 9_000_000_000)
        self.assertEqual(self.h.send()["state"], "processing")
        self.dispatch.assert_called_once()
        db_path = self.h.plugin.get_data_path() / "organize.sqlite3"
        with closing(sqlite3.connect(db_path)) as db, db:
            binding, = db.execute("SELECT binding FROM cms_parts").fetchone()
            fields = json.loads(binding)
            fields[0] = cms_sync._binding(self.h.plugin._cms, self.h.plugin._root, previous=True)
            db.execute("UPDATE cms_parts SET binding=?", (json.dumps(fields, sort_keys=True),))
        self.c.restart()
        self.c.succeed(self.real)
        cms_sync.recover(self.h.plugin, _version)
        self.assertFalse(self.h.plugin._quiet)
        offer = self.h.send(mode="observe", movie_files=[])
        self.assertTrue(offer["history_only"])
        self.assertEqual(self.h.send(mode="observe", movie_files=[["999", "Fake.mkv"]])["state"], "uncertain")
        self.c.notify.assert_not_called()
        self.assertFalse(self.h.plugin._quiet)
        self.assertEqual(self.h.send(mode="observe", movie_files=offer["movie_files"])["state"], "done")
        self.f.expire()
        self.c.restart()
        self.assertEqual(self.h.send(mode="observe", movie_files=[])["cms"], "accepted")
        self.c.notify.assert_called_once()
        self.dispatch.assert_called_once()

    def test_observe_after_missing_does_not_claim_native_history(self):
        self.package()
        self.assertEqual(self.h.send()["state"], "missing")
        self.add("Different.Title.2017.2160p", 12_000_000_000)
        self.c.restart()
        self.h.payload.update(mode="observe")
        self.assertEqual(self.h.send(), {"state": "missing", "dispatch": "not_sent", "protocol": 4})
        self.c.succeed(self.real)
        self.assertEqual(self.h.send()["reason"], "history_mismatch")
        self.dispatch.assert_not_called()

    def retry_fixture(self):
        self.package()
        self.assertEqual(self.h.send()["state"], "missing")
        video = self.add("Anonymous", 12_000_000_000)
        now = self.f.now
        self.h.payload.update(mode="observe", submitted=now-300, expires=now+3400,
                              retry_since=now-180, movie_files=[])
        self.database = self.h.plugin.get_data_path() / "organize.sqlite3"
        return [[video.fileid, "Films/Anonymous.mkv"]]

    def test_newly_eligible_name_requires_arrival_after_load_even_without_diagnostics(self):
        self.package()
        now = self.f.now
        self.h.payload.update(submitted=now-300, expires=now+3400, movie_files=[])
        db_path = self.h.plugin.get_data_path() / "organize.sqlite3"
        for name, sibling in ((GANTZ, False), ("001", False), ("1080p", False), ("Movie", True)):
            self.visible.clear()
            video = self.add(name, 15_000_000_000)
            if sibling:
                self.add("Other", 20_000_000, False)
            files = [[video.fileid, "Films/" + video.name]]
            for loaded in (now-200, now-1):
                with self.subTest(name=name, loaded=loaded), mock.patch(
                        "app.plugins.rowupgraderename.organize._MOVIE_RULES_LOADED", loaded):
                    for mode, confirmed in (("submit", []), ("submit", files), ("retry", files), ("observe", [])):
                        reply = self.h.send(mode=mode, movie_files=confirmed, retry_since=now-180)
                        self.assertEqual(reply.get("dispatch"), "not_sent")
                        self.assertNotIn("retryable", reply)
                        self.assertNotIn("movie_files", reply)
                        with closing(sqlite3.connect(db_path)) as db, db:
                            self.assertFalse(db.execute("SELECT 1 FROM jobs").fetchone())
                            db.execute("DROP TABLE trace_events")
                            db.execute("DROP TABLE trace_tasks")
        self.dispatch.assert_not_called()
        self.c.notify.assert_not_called()

    def test_newly_eligible_name_can_arrive_late_under_current_rules(self):
        self.package()
        now = self.f.now
        with mock.patch("app.plugins.rowupgraderename.organize._MOVIE_RULES_LOADED", now-400):
            self.h.payload.update(submitted=now-300, expires=now+3400, movie_files=[])
            self.assertEqual(self.h.send()["state"], "missing")
            video = self.add(GANTZ, 9_160_000_000)
            offer = self.h.send(mode="observe", retry_since=now-180)
            self.assertTrue(offer["retryable"])
            self.assertEqual(offer["movie_files"], [[video.fileid, "Films/" + video.name]])
            self.dispatch.assert_not_called()
            reply = self.h.send(mode="retry", retry_since=now-180, movie_files=offer["movie_files"])
            self.assertEqual(reply["dispatch"], "accepted")
            self.dispatch.assert_called_once()

    def test_only_explicit_retry_admits_once_after_restart_and_restore(self):
        files = self.retry_fixture()
        for _ in range(2):
            offer = self.h.send()
            self.assertEqual((offer["movie_files"], offer["retryable"]), (files, True))
        self.dispatch.assert_not_called()
        self.h.payload.update(mode="retry", movie_files=files)
        self.assertEqual(self.h.send()["dispatch"], "accepted")
        self.c.restart()
        self.assertEqual(self.h.send()["dispatch"], "accepted")
        folder = self.database.parent / "restored"
        folder.mkdir()
        with closing(sqlite3.connect(self.database)) as original, closing(sqlite3.connect(folder / self.database.name)) as dest:
            original.backup(dest)
            self.assertEqual(dest.execute("SELECT attempts,outcome,retry FROM dispatch_facts").fetchall(),
                             [(1, "accepted", 1)])
        self.h.plugin.get_data_path = lambda: folder
        self.assertEqual(self.h.send()["dispatch"], "accepted")
        self.dispatch.assert_called_once()

    def test_retry_requires_live_single_source_and_complete_reads(self):
        files = self.retry_fixture()
        self.assertEqual(self.h.send(retry_since=self.f.now)["state"], "uncertain")
        self.assertEqual(self.h.send(expires=self.f.now)["state"], "uncertain")
        self.assertEqual(self.h.send(batch=group([self.c.key, "b"*64]))["state"], "uncertain")
        self.assertEqual(self.h.send(mode="retry", movie_files=[["789", files[0][1]]])["state"], "scope")
        self.h.records.get_by_src.side_effect = RuntimeError()
        self.assertEqual(self.h.send()["state"], "unavailable")
        self.h.records.get_by_src.side_effect = lambda *a, **kw: NS(src_fileitem={"fileid":"999"})
        self.assertEqual(self.h.send(mode="retry", movie_files=files)["reason"], "history_mismatch")
        self.h.records.get_by_src.side_effect = None
        self.h.records.get_by_src.return_value = None
        self.visible.clear()
        self.assertEqual(self.h.send(mode="retry", movie_files=files)["state"], "missing")
        self.h.plugin.get_data_path = lambda: self.database.parent / "absent"
        self.assertEqual(self.h.send()["state"], "uncertain")
        self.dispatch.assert_not_called()

    def test_late_queue_or_history_beats_retry(self):
        files = self.retry_fixture()
        self.assertTrue(self.h.send()["retryable"])
        self.h.in_queue.side_effect = lambda **kw: "queued"
        self.h.records.get_by_src.reset_mock()
        self.h.in_queue.reset_mock()
        self.assertEqual(self.h.send(mode="retry", movie_files=files)["dispatch"], "pending")
        self.h.records.get_by_src.assert_called_once()
        self.h.in_queue.assert_called_once()
        self.c.succeed(self.real)
        self.assertEqual(self.h.send()["reason"], "history_mismatch")
        self.dispatch.assert_not_called()

    def test_unknown_or_declined_retry_cannot_be_replayed(self):
        files = self.retry_fixture()
        self.h.payload.update(mode="retry", movie_files=files)
        self.dispatch.side_effect = TimeoutError()
        self.assertEqual(self.h.send()["state"], "unavailable")
        self.c.restart()
        self.assertEqual(self.h.send()["dispatch"], "unknown")
        self.assertEqual(self.h.send(mode="submit")["state"], "unavailable")
        self.dispatch.assert_called_once()

    def test_success_without_mp_queue_evidence_is_unknown(self):
        files = self.retry_fixture()
        self.dispatch.side_effect = None
        reply = self.h.send(mode="retry", movie_files=files)
        self.assertEqual((reply["state"], reply["dispatch"]), ("unavailable", "unknown"))
        self.dispatch.assert_called_once()

    def test_declined_retry_keeps_claim(self):
        files = self.retry_fixture()
        self.dispatch.return_value = (False, "declined")
        for _ in range(2):
            self.assertEqual(self.h.send(mode="retry", movie_files=files)["dispatch"], "declined")
        self.dispatch.assert_called_once()

    def test_interrupted_claim_or_partial_ledger_never_retries(self):
        files = self.retry_fixture()
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("INSERT INTO sent VALUES(?,?)", (self.c.key, files[0][0]))
        self.assertEqual(self.h.send()["dispatch"], "unknown")
        self.assertEqual(self.h.send(mode="retry", movie_files=files)["dispatch"], "unknown")
        with closing(sqlite3.connect(self.database)) as db:
            db.execute("DROP TABLE sent")
        self.assertEqual(self.h.send()["state"], "uncertain")
        self.dispatch.assert_not_called()

    def test_wash_preserves_two_discs_only_when_unambiguous(self):
        self.package(upgrade=True)
        self.add("The.Foreigner.2017.CD1",11_000_000_000)
        self.add("The.Foreigner.2017.CD2",6_000_000_000)
        other = self.add("Alternative.Title.2017",2_700_000_000,False)
        self.add("领券",12,False)
        self.assertEqual(self.h.send()["state"], "missing")
        self.dispatch.assert_not_called()
        self.visible.remove(other)
        self.assertEqual(self.h.send()["total"],2)
        self.finish()

    def test_unmatched_or_excluded_cd_cannot_ride_another_part(self):
        self.package(upgrade=True)
        self.patch("app.plugins.rowupgraderename.admission.exclusions").return_value = [r"\.CD1\."]
        self.add("The.Foreigner.2017.CD1", 11_000_000_000, False)
        self.add("The.Foreigner.2017.CD2", 6_000_000_000, False)
        self.add("The.Foreigner.2017.2160p.CD2", 6_000_000_000, False)
        self.add("The.Foreigner.2017.1080p.CD1", 6_000_000_000, False)
        self.assertEqual(self.h.send()["state"], "missing")
        self.dispatch.assert_not_called()

    def test_short_movie_and_configured_exclusion(self):
        self.package()
        self.patch("app.plugins.rowupgraderename.admission.exclusions").return_value=[r"\.banned\."]
        self.add("英伦对决.2017", 400_000_000)
        self.add("The.Foreigner.2017.banned", 8_000_000_000, False)
        self.assertEqual(self.h.send()["state"], "missing")
        self.dispatch.assert_not_called()

    def test_movie_rejects_conflicting_parent(self):
        self.package()
        video = self.add("Feature", 12_000_000_000, False)
        video.parent_fileid = "888"
        self.assertEqual(self.h.send()["state"], "scope")
        self.dispatch.assert_not_called()

    def test_full_season_in_parts_with_ads_and_short_episode(self):
        self.package(series=True,count=12)
        for i in range(1,13):
            self.add(f"Shameless.U.S.S04E{i:02}",1100 if i<12 else 32)
            if i in (3,9):
                self.add(f"宣传视频第{i}版",4,False)
                self.h.send()
                self.c.succeed(self.real)
                self.h.send()
                self.assertFalse(self.h.plugin._quiet)
        self.chain.recognize_by_meta.side_effect=lambda meta,**kw:self.target if meta.begin_episode==12 else None
        self.h.send()
        self.finish()

    def test_single_episode_in_wash_with_bonus_clip(self):
        self.package(series=True,upgrade=True)
        self.add("E01",11)
        self.add("赞助商",50,False)
        self.h.send()
        self.finish()

    def test_same_episode_sample_and_trailer_never_enter_wash(self):
        self.package(series=True,upgrade=True)
        self.add("Shameless.U.S.S04E01.Sample",90,False)
        self.add("Shameless.U.S.S04E01.Trailer",80,False)
        self.assertEqual(self.h.send()["state"],"missing")
        self.dispatch.assert_not_called()
        self.add("Shameless.U.S.S04E01",400)
        self.h.send()
        self.finish()

    def test_only_clips_and_adverts_wait_for_a_feature(self):
        self.package()
        for label in ("The.Foreigner.2017.Trailer", "Sample01", "Ad", "扫码领福利", "花絮", "宣传片"):
            self.add(label, 2000, False)
            self.assertEqual(self.h.send()["state"], "missing")
        self.dispatch.assert_not_called()
        self.c.notify.assert_not_called()

    def test_mp_episode_range_and_short_numbered_file(self):
        self.package(series=True,count=3)
        self.add("Shameless.U.S.S04E01-E02",3000)
        self.add("E03",13)
        self.add("推广视频",1,False)
        self.h.send()
        self.finish()

    def test_wrong_season_does_not_block_a_short_submission(self):
        self.package(series=True)
        self.add("Shameless.U.S.S04E01",3000)
        self.add("Shameless.U.S.S03E02",2100,False)
        self.assertEqual(self.h.send()["total"], 1)
        self.finish()

    def test_direct_ids_do_not_reintroduce_ignored_file(self):
        self.package(upgrade=True)
        self.add("The.Foreigner.2017",22_000_000_000)
        self.add("推广视频",3,False)
        self.h.payload.update(ids=[v.fileid for v in self.visible])
        for v in self.visible:
            v.path=self.pack.path.rsplit("/",1)[0]+"/"+v.name
            self.c.lookup[v.path]=v
        self.h.storage.list_files.side_effect=lambda fileitem,recursion:self.visible
        self.h.send()
        self.h.send()
        self.finish()

    def test_rejection_survives_rename_restart_and_empty_database_restore(self):
        from contextlib import closing
        import sqlite3
        from tempfile import TemporaryDirectory

        self.package()
        self.target.year = "2017"
        self.h.dispatcher.all_exts = None
        lane = self.c.lookup[str(Path(self.pack.path).parent)]
        self.h.payload.update(ids=["555"], mode="submit")

        def locate(year):
            video = item(lane.path + "/The.Foreigner." + year + ".ISO", "555")
            video.size = 66000000000
            self.c.lookup[video.path] = video
            self.h.storage.list_files.side_effect = lambda fileitem, recursion: [video]
            self.h.storage.get_item.return_value = video

        # Simulate a terminal refusal already stored by version 1.6.2.
        import json
        from hashlib import sha256
        from app.plugins.rowupgraderename.organize import _tables
        payload = self.h.payload
        binding = [payload["folder"], payload["ids"], payload["upgrade"], str(self.h.plugin._root),
                   self.media, payload["parent"]]
        digest = sha256(json.dumps(binding, sort_keys=True).encode()).hexdigest()
        with closing(sqlite3.connect(self.h.plugin.get_data_path() / "organize.sqlite3")) as db, db:
            _tables(db)
            db.execute("INSERT INTO rejected VALUES(?,?,?)", (payload["key"], digest, "movie_year"))
            db.execute("INSERT INTO retired VALUES(?)", (payload["key"],))
        denied = self.h.send(explain=True, movie_files=[])
        self.assertEqual(denied.get("reason"), "movie_year")
        locate("2017")
        self.c.restart()
        self.assertEqual(self.h.send(explain=True), denied)
        self.assertEqual(self.h.send()["state"], "missing")
        with TemporaryDirectory() as empty:
            target = Path(empty)
            with closing(sqlite3.connect(self.h.plugin.get_data_path() / "organize.sqlite3")) as source, \
                    closing(sqlite3.connect(target / "organize.sqlite3")) as restored:
                source.backup(restored)
                self.assertEqual(restored.execute("SELECT id FROM retired").fetchall(), [(denied["key"],)])
            self.c.restart()
            self.h.plugin.get_data_path = lambda: target
            self.assertEqual(self.h.send(explain=True), denied)
            self.assertEqual(self.h.send(explain=True, ids=["557"])["state"], "scope")
            self.dispatch.assert_not_called()

    def test_missing_file_does_not_retire_ticket(self):
        self.package()
        self.target.year = "2017"
        self.h.payload.update(mode="submit", explain=True)
        self.assertEqual(self.h.send()["state"], "missing")
        self.add("The.Foreigner.2017", 14_000_000_000)
        self.assertEqual(self.h.send()["state"], "processing")
        self.dispatch.assert_called_once()

    def test_duplicate_source_types_are_rejected_before_review(self):
        self.package()
        self.target.imdb_id = "tt1111111"
        self.h.dispatcher.all_exts = None
        lane = self.c.lookup[str(Path(self.pack.path).parent)]
        video = item(lane.path + "/The.Foreigner.2017.tt1111111.[IMDB:tt2222222].ISO", "555")
        video.size = 66000000000
        folder = item(lane.path + "/Extras", "555", kind="dir")
        self.c.lookup.update({video.path: video, folder.path: folder})
        self.h.storage.list_files.side_effect = lambda fileitem, recursion: [video, folder]
        self.h.payload.update(ids=["555"], mode="submit", explain=True)
        self.assertEqual(self.h.send()["state"], "scope")
        self.h.storage.list_files.side_effect = lambda fileitem, recursion: [video]
        self.assertEqual(self.h.send(movie_files=[])["state"], "sources")
        self.dispatch.assert_not_called()
