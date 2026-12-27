"""Mixed 115 releases, with MP's real parser, handoff, receipts and CMS settlement."""
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import TestCase, mock
import test_receipts as fixture
from test_cms_sync import group, item
from app.schemas.types import MediaSource, MediaType


class AdmissionTests(TestCase):
    def setUp(self):
        self.f = fixture.ReceiptTests()
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()
        self.c, self.h = self.f.c, self.f.h
        self.dispatch = self.patch("app.chain.transfer.facade.TransferChain").return_value.do_transfer
        self.dispatch.return_value = (True, "ok")
        self.chain = self.patch("app.chain.media.MediaChain").return_value
        self.chain.recognize_by_meta.return_value = None
        self.real = []
        self.visible = []

    def patch(self, name):
        patch = mock.patch(name)
        self.addCleanup(patch.stop)
        return patch.start()

    def package(self, series=False, upgrade=False, count=1):
        h,c = self.h,self.c
        if not upgrade:
            c.cfg.update(source_dir="/wash")
            h.plugin.init_plugin(c.cfg)
        kind = "tv" if series else "movie"
        season = 4 if series else 0
        self.kind = MediaType.TV if series else MediaType.MOVIE
        self.media = dict(kind=kind, tmdb_id="34307", season=season,
                          lane=f"ROW-TMDB-{kind}-34307-S{season}-"+"e"*16)
        self.target = NS(type=self.kind,media_id="34307",media_source=MediaSource.TMDB,
                         title="无耻之徒" if series else "英伦对决",
                         original_title="Shameless" if series else "The Foreigner",names=[], year=None if series else "2017")
        self.chain.recognize_media.return_value = self.target
        lane=item(c.root.path+"/"+self.media["lane"],"333",kind="dir")
        self.pack=item(lane.path+("/Shameless.U.S.S04" if series else "/Films"),"444",kind="dir")
        c.lookup.update({p.path:p for p in (lane,self.pack)})
        h.storage.list_files.side_effect=lambda fileitem,recursion: [self.pack] if fileitem==lane else self.visible
        h.payload.update(parent=c.root.fileid,folder="333",ids=["444"],media=self.media,protocol=3,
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
                    row.dest_fileitem["path"]=row.dest_fileitem["path"].replace("/library/E","/library/Show.S04E")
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

    def test_movie_ad_first_then_main_then_only_ad_after_restart(self):
        self.package()
        self.add("扫码领福利",6,False)
        self.assertEqual(self.h.send()["state"],"missing")
        self.dispatch.assert_not_called()
        self.assertFalse(self.h.plugin._quiet)
        film=self.add("The.Foreigner.2017.2160p",14000)
        self.add("The.Foreigner.2017.sample",80,False)
        self.add("1080p",3,False)
        self.assertEqual(self.h.send()["total"],1)
        self.visible.remove(film)
        self.c.restart()
        self.finish()

    def sequel(self, title="Spider-Man 2", year="2004", base="Spider-Man", previous="2002"):
        self.target.title = self.target.original_title = title
        self.target.year = year
        self.chain.recognize_by_meta.return_value = NS(
            type=self.kind, media_id="1", media_source=MediaSource.TMDB,
            original_title=base, year=previous)

    def test_cached_prequel_and_ads_resume_on_active_retry(self):
        self.package()
        self.sequel()
        self.add("Spider.Man.2004.2160p.UHD.BluRay.x265.10bit.HDR10.Atmos.TrueHD.7.1-NukeHD", 20000)
        self.add("Spider.Man.2004.广告", 2000, False)
        self.add("Spider.Man.2004.1080p", 10, False)
        self.add("Spider.Man.2002", 14000, False)
        self.add("扫码领福利", 20, False)
        self.add("Spider.Man.3.2004", 12000, False)
        self.add("Spider.Man.2004.{tmdb-999}", 15000, False)
        self.c.restart()
        self.assertEqual(self.h.send()["total"], 1)
        self.assertEqual(self.h.send()["total"], 1)
        self.finish()
        self.assertEqual(self.h.send()["cms"], "accepted")
        self.c.notify.assert_called_once()

    def test_other_series_and_multiple_versions_in_wash(self):
        self.package(upgrade=True)
        self.sequel("The Equalizer 2", "2018", "The Equalizer", "2014")
        self.add("The.Equalizer.2018.2160p", 22000)
        self.add("The.Equalizer.2.2018.1080p", 8000)
        self.add("The.Equalizer.2014", 16000, False)
        self.add("The.Equalizer.3.2018", 20000, False)
        self.add("The.Equalizer.2018.Trailer", 1500, False)
        self.add("The.Equalizer.2018.sample", 10, False)
        self.h.send()
        self.finish()

    def test_only_explicit_direct_movie_conflicts_are_terminal_when_requested(self):
        self.package()
        self.target.year = "2017"
        self.h.dispatcher.all_exts = None
        lane = self.c.lookup[str(Path(self.pack.path).parent)]
        movie = item(lane.path + "/The.Foreigner.2012.ISO", "555")
        movie.size = 66000000000
        self.c.lookup[movie.path] = movie
        self.h.storage.list_files.side_effect = lambda fileitem, recursion: [movie]
        self.h.payload.update(ids=["555"], mode="submit")
        self.assertEqual(self.h.send()["state"], "missing")
        response = self.h.send(explain=True)
        self.assertEqual(response, dict(state="rejected", reason="movie_year", protocol=3,
                                        key=self.h.payload["key"], media=self.media))
        self.assertEqual(self.h.send(explain=True, ids=["556"])["state"], "scope")
        self.dispatch.assert_not_called()

    def test_direct_tmdb_conflict(self):
        self.package()
        self.target.year = "2017"
        lane = self.c.lookup[str(Path(self.pack.path).parent)]
        other = item(lane.path + "/The.Foreigner.2017.{tmdb-999}.mkv", "556")
        other.size = 66000000000
        self.c.lookup[other.path] = other
        self.h.payload.update(ids=["556"], mode="submit")
        self.h.storage.list_files.side_effect = lambda fileitem, recursion: [other]
        self.assertEqual(self.h.send(explain=True).get("reason"), "movie_tmdb")
        self.h.storage.list_files.side_effect = lambda fileitem, recursion: []
        self.assertEqual(self.h.send(explain=True)["state"], "rejected")
        self.dispatch.assert_not_called()

    def test_same_title_different_year_and_explicit_id_cannot_borrow_target(self):
        self.package()
        self.target.year = "2017"
        self.chain.recognize_by_meta.return_value = self.target
        self.add("The.Foreigner.2003.1080p", 9000, False)
        self.add("The.Foreigner.2017.{tmdb-999}", 12000, False)
        self.add("The.Foreigner.2017", 16000)
        self.h.send()
        self.finish()

    def test_ambiguous_series_cannot_override_native_id(self):
        self.package()
        self.sequel()
        self.add("Spider.Man.2004", 14000, False)
        self.add("Spider.Man.2160p", 14000, False)
        self.add("Spider.Man.2003", 14000, False)
        self.target.collection_id = 12
        other = self.chain.recognize_by_meta.return_value
        other.collection_id = 13
        self.assertEqual(self.h.send()["state"], "missing")
        other.collection_id = 12
        other.year = "2004"
        self.assertEqual(self.h.send()["state"], "missing")
        other.year = "2002"
        other.original_title = "Another Movie"
        self.assertEqual(self.h.send()["state"], "missing")
        self.dispatch.assert_not_called()
        self.c.notify.assert_not_called()

    def test_roman_sequel_and_missing_year_alias(self):
        self.package()
        self.sequel("Rocky II", "1979", "Rocky", "1976")
        self.add("Rocky.1979.1080p", 12000)
        self.add("Rocky.III.1979", 12000, False)
        self.add("Rocky.3.1979", 12000, False)
        self.add("Rocky.2160p", 12000, False)
        self.add("Rocky.1976", 12000, False)
        self.h.send()
        self.finish()

    def test_yearless_alias_and_explicit_edition_are_not_interchangeable(self):
        self.package()
        self.sequel()
        self.target.names = ["Spider-Man"]
        self.add("Spider.Man.2160p", 13000, False)
        self.add("Spider.Man.2.2160p", 12000, False)
        self.add("Spider.Man.2.2004.2160p", 12000)
        self.h.send()
        self.finish()

    def test_first_movie_never_inherits_an_explicit_sequel_from_cache(self):
        self.package()
        self.target.year = "2017"
        self.chain.recognize_by_meta.return_value = self.target
        self.add("The.Foreigner.2.2017.1080p", 14000, False)
        self.add("The.Foreigner.II.2017.1080p", 14000, False)
        self.assertEqual(self.h.send()["state"], "missing")
        self.dispatch.assert_not_called()
        self.c.notify.assert_not_called()

    def test_observe_after_missing_never_dispatches_a_newly_recognized_film(self):
        self.package()
        self.sequel()
        self.add("Spider.Man.2004.2160p", 12000)
        self.chain.recognize_by_meta.return_value.year = "2004"
        self.assertEqual(self.h.send()["state"], "missing")
        self.chain.recognize_by_meta.return_value.year = "2002"
        self.c.restart()
        self.h.payload.update(mode="observe")
        self.h.send()
        self.dispatch.assert_not_called()
        self.c.notify.assert_not_called()

    def test_wash_preserves_two_discs_and_native_alias(self):
        self.package(upgrade=True)
        self.add("The.Foreigner.2017.CD1",11000)
        self.add("The.Foreigner.2017.CD2",6000)
        self.add("Alternative.Title.2017",2700)
        self.add("领券",12,False)
        self.chain.recognize_by_meta.side_effect=lambda meta,**kw: self.target if "Alternative" in meta.name else None
        self.assertEqual(self.h.send()["total"],3)
        self.finish()

    def test_unmatched_or_excluded_cd_cannot_ride_another_part(self):
        self.package(upgrade=True)
        self.patch("app.plugins.rowupgraderename.admission.exclusions").return_value = [r"\.CD1\."]
        self.add("The.Foreigner.2017.CD1", 11000, False)
        self.add("The.Foreigner.2017.CD2", 6000, False)
        self.add("The.Foreigner.2017.2160p.CD2", 6000, False)
        self.add("The.Foreigner.2017.1080p.CD1", 6000, False)
        self.assertEqual(self.h.send()["state"], "missing")
        self.dispatch.assert_not_called()

    def test_short_movie_and_configured_exclusion(self):
        self.package()
        self.patch("app.plugins.rowupgraderename.admission.exclusions").return_value=[r"\.banned\."]
        self.add("英伦对决.2017",4)
        self.chain.recognize_by_meta.return_value=self.target
        self.add("The.Foreigner.2017.banned",800,False)
        self.h.send()
        self.finish()

    def test_unavailable_target_and_native_mismatch(self):
        self.package()
        self.add("Other.Movie",12000,False)
        self.chain.recognize_media.return_value=None
        self.assertEqual(self.h.send()["state"],"unavailable")
        self.chain.recognize_media.return_value=self.target
        self.chain.recognize_by_meta.return_value=NS(type=self.kind,media_source=MediaSource.TMDB,media_id="1")
        self.assertEqual(self.h.send()["state"],"missing")
        self.dispatch.assert_not_called()
        self.c.notify.assert_not_called()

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

    def test_movie_title_containing_trailer_is_not_an_extra(self):
        self.package()
        self.target.original_title="Trailer Park"
        self.add("Trailer.Park.2017",10)
        self.h.send()
        self.finish()

    def test_small_video_has_to_stand_on_its_own(self):
        self.package()
        self.add("The.Foreigner.2017.2160p",21000)
        self.add("The.Foreigner.2017.1080p",5000)
        self.add("The.Foreigner.2017.领券",7,False)
        self.add("不相干的影片",3000,False)
        self.h.send()
        self.finish()

    def test_unavailable_recognition_never_commits_half_a_plan(self):
        self.package()
        self.add("The.Foreigner.2017",14000)
        self.add("Short.Film.2017",30)
        self.chain.recognize_by_meta.side_effect=TimeoutError
        self.assertEqual(self.h.send()["state"],"unavailable")
        self.dispatch.assert_not_called()
        self.chain.recognize_by_meta.side_effect=None
        self.chain.recognize_by_meta.return_value=self.target
        self.h.send()
        self.finish()

    def test_mp_episode_range_and_short_numbered_file(self):
        self.package(series=True,count=3)
        self.add("Shameless.U.S.S04E01-E02",3000)
        self.add("E03",13)
        self.add("推广视频",1,False)
        self.h.send()
        self.finish()

    def test_wrong_season_still_blocks_the_entire_submission(self):
        self.package(series=True)
        self.add("Shameless.U.S.S04E01",3000)
        self.add("Shameless.U.S.S03E02",2100,False)
        self.assertEqual(self.h.send()["state"],"scope")
        self.dispatch.assert_not_called()
        self.c.notify.assert_not_called()

    def test_direct_ids_do_not_reintroduce_ignored_file(self):
        self.package(upgrade=True)
        self.add("The.Foreigner.2017",22000)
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

        locate("2012")
        self.assertEqual(self.h.send()["state"], "missing")
        denied = self.h.send(explain=True)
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
        self.add("The.Foreigner.2017", 14000)
        self.assertEqual(self.h.send()["state"], "processing")
        self.dispatch.assert_called_once()

    def test_all_imdb_ids_and_duplicate_source_types_are_checked(self):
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
        self.assertEqual(self.h.send().get("reason"), "movie_imdb")
        self.dispatch.assert_not_called()
