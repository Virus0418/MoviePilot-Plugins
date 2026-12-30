"""Real MP monitor entry point, isolated 115 data and MP submission boundary."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace as NS
from unittest import TestCase
from unittest.mock import patch

import test_organize as fixture
from test_plugin import item
from app.plugins.rowupgraderename import identity, _version
from app.schemas.types import MediaSource, MediaType


class IdentityTests(TestCase):
    def setUp(self):
        h = self.h = fixture.HandoffTests()
        self.addCleanup(h.doCleanups)
        h.setUp()
        self.addCleanup(h.plugin.stop_service)
        self.media = dict(kind="tv", tmdb_id="34307", season=4, lane="ROW-TMDB-tv-34307-S4-"+"e"*16)
        self.folder = item(h.root.path+"/"+self.media["lane"], "222", kind="dir")
        self.video = item(self.folder.path+"/Shameless.U.S.S04E06.Iron.City.mkv")
        self.video.size = h.src.size
        self.entries = {x.path:x for x in (h.root,self.folder,self.video,h.src)}
        h.storage.get_file_item.side_effect=lambda storage,path:self.entries.get(str(path))
        h.storage.list_files.return_value=[self.video]
        self.pre = dict(mode="prepare",protocol=4,media=self.media,folder="123",upgrade=True)
        h.payload.update(parent="123",folder="222",media=self.media,protocol=4)
        mock = patch("app.chain.transfer.facade.TransferChain")
        self.call = mock.start().return_value.do_transfer
        self.addCleanup(mock.stop)
        self.call.return_value = (True, "ok")

    def bind_alternate(self, name="Example.Earth.S03E02.2023.mkv"):
        self.media.update(season=1, lane="ROW-TMDB-tv-34307-S1-"+"e"*16, numbering={
            "source": 3, "episodes": [1, 2], "year": "2023", "imdb_id": "tt1234567",
            "titles": ["Example Earth III", "蓝色天地 3"], "bases": ["Example Earth", "蓝色天地"]})
        self.folder = item(self.h.root.path+"/"+self.media["lane"], "222", kind="dir")
        self.video = item(self.folder.path+"/"+name)
        self.video.size = self.h.src.size
        self.entries.update({self.folder.path:self.folder, self.video.path:self.video})
        self.h.storage.list_files.return_value=[self.video]

    def test_alternate_source_but_only_canonical_target(self):
        self.bind_alternate()
        self.assertEqual(self.h.plugin.organize(self.pre)["media"], self.media)
        self.assertFalse(self.h.host.dispatch(self.video))
        self.assertEqual(self.h.send()["state"], "processing")
        self.assertEqual(self.call.call_args.kwargs["season"], 1)
        self.assertEqual(self.call.call_args.kwargs["media_id"], "34307")
        self.h.send()
        self.call.assert_called_once()
        self.h.transfer.assert_not_called()
        row = NS(type=MediaType.TV, media_source=MediaSource.TMDB, media_id="34307", seasons="S03")
        self.assertFalse(identity.matches(row, self.media))
        row.seasons="S01"
        row.dest_fileitem={"path":"/lib/Season 3/Example.Earth.III.S01E02.mkv"}
        self.assertFalse(identity.matches(row, self.media))
        row.dest_fileitem={"path":"/lib/Season 1/Example.Earth.III.S01E02.mkv"}
        self.assertTrue(identity.matches(row, self.media))

    def test_mapping_rejects_scope_drift_before_saving_a_plan(self):
        self.bind_alternate("Example.Earth.S02E01.2023.mkv")
        self.assertEqual(self.h.send()["state"], "scope")
        self.call.assert_not_called()
        self.bind_alternate("Example.Earth.III.S01E02.mkv")
        self.assertEqual(self.h.send()["state"], "processing")
        changed={**self.media, "numbering":{**self.media["numbering"], "source":4}}
        self.assertEqual(self.h.send(media=changed)["state"], "scope")
        self.call.assert_called_once()

    def test_alternate_evidence_comes_from_row_only(self):
        self.bind_alternate()
        def rejects(name, target=self.media):
            return identity.source_conflict(self.folder.path+"/"+name+".mkv", target)
        ordinary = {k:v for k,v in self.media.items() if k != "numbering"}
        self.assertTrue(rejects("Example.Earth.S03E02", ordinary))
        for title in ("Example.Earth.S03E01-E02", "Example.Earth.S03E01.[tmdbid=34307]", "Example.Earth.III.S01E01", "蓝色天地 第三季 第2集",
                      "Example Earth III/Season 1/S01E02", "Example.Earth.S03.2023/Example.Earth.S03E01.Oceans"):
            with self.subTest(title=title):
                self.assertFalse(rejects(title))
        for title in ("Example.Earth.S01E02", "Example.Earth.III.S00E02", "Example.Earth.S03E01-E04",
                      "Example.Earth.III.S02E02", "Example.Earth.S03E02.2006", "Example.Earth.S03E02.tt0000001",
                      "Example.Earth.S03E04", "Example.Earth.S03E01.[tmdbid=98765]", "Example.Earth.III/Other.Show.S01E01",
                      "Season 2/Example.Earth.S03E01", "Example.Earth.III.S01E01.S03E02"):
            with self.subTest(title=title):
                self.assertTrue(rejects(title))
        for change in (dict(source=1), dict(source=False), dict(year=2023), dict(episodes=[1,True]),
                       dict(episodes=[]), dict(episodes=[4,1]), dict(titles=[]), dict(bases=[""]), dict(imdb_id="X")):
            media={**self.media, "numbering":{**self.media["numbering"], **change}}
            self.assertEqual(self.h.plugin.organize({**self.pre, "media": media})["state"], "scope")

    def verify(self):
        self.h.transfer.assert_not_called()
        self.call.assert_called_once_with(fileitem=self.video, media_source=MediaSource.TMDB,
            media_id="34307", mtype=MediaType.TV, season=4, force=False, background=True)
        self.assertEqual(self.h.send()["state"],"processing")
        self.call.assert_called_once()

    def test_monitor_first_and_restart(self):
        self.assertEqual(self.h.plugin.organize(self.pre)["folder"],"222")
        self.assertFalse(self.h.host.dispatch(self.video))
        self.h.plugin.stop_service()
        self.h.start_plugin()
        self.addCleanup(self.h.plugin.stop_service)
        self.assertFalse(self.h.host.dispatch(self.video))
        self.assertEqual(self.h.send()["state"],"processing")
        self.verify()

    def test_row_first_then_monitor_and_unrelated(self):
        self.h.send()
        self.h.host.dispatch(self.video)
        self.verify()
        self.h.host.dispatch(self.h.src)
        self.h.transfer.assert_called_once()

    def test_parallel_monitor_and_row(self):
        gate = Barrier(3)
        def run(fn):
            gate.wait(timeout=4)
            return fn()
        with ThreadPoolExecutor(3) as pool:
            list(pool.map(run, [self.h.send, self.h.send, lambda:self.h.host.dispatch(self.video)]))
        self.verify()

    def test_wrong_history_cannot_complete(self):
        self.h.records.get_by_src.return_value=NS(src_fileitem={"fileid": self.video.fileid}, status=True,
            type="电视剧", media_source="themoviedb",media_id="233593",
            dest_fileitem={"path":"/库/D S04E06"+_version(self.video.fileid)+".mkv"})
        self.assertEqual(self.h.send()["reason"], "history_mismatch")
        self.call.assert_not_called()

    def test_new_lane_and_mismatched_identity(self):
        self.entries.pop(self.folder.path)
        self.h.storage.create_folder.return_value = self.folder
        self.assertEqual(self.h.plugin.organize(self.pre)["folder"], "222")
        self.h.storage.create_folder.assert_called_once_with(fileitem=self.h.root, name=self.media["lane"])
        for change in (dict(tmdb_id="233593"),dict(kind="movie"),dict(season=5),dict(lane="../x")):
            self.assertEqual(self.h.send(media={**self.media,**change})["state"],"scope")
        self.call.assert_not_called()

    def test_no_name_fallback_when_tmdb_unavailable(self):
        self.call.return_value=(False,"unknown")
        self.h.send()
        self.h.host.dispatch(self.video)
        self.verify()

    def test_native_identity_resolution(self):
        from app.chain.transfer.workflow import _normalize_transfer_identity
        with patch("app.chain.transfer.workflow.MediaChain") as chain:
            info=chain.return_value.recognize_media
            info.return_value=None
            self.assertTrue(_normalize_transfer_identity(None,MediaType.TV,MediaSource.TMDB,"34307",None)[3])
            info.assert_called_once_with(mtype=MediaType.TV,media_source=MediaSource.TMDB,media_id="34307",music_type=None)

            info.return_value=NS(media_source=MediaSource.TMDB,media_id="34307",type=MediaType.TV)
            result=_normalize_transfer_identity(None,MediaType.TV,MediaSource.TMDB,"34307",None)
            self.assertEqual(result,(info.return_value, MediaSource.TMDB, "34307", None))

    def test_wrong_history_season_and_conflicting_subfolders(self):
        row=NS(type=MediaType.TV,media_source=MediaSource.TMDB,media_id="34307",seasons="S03")
        self.assertFalse(identity.matches(row,self.media))
        row.seasons="S04"
        row.dest_fileitem={"path":"/lib/Show.S05E01.mkv"}
        self.assertFalse(identity.matches(row,self.media))
        for name in ("Season 03", "第5季", "Show.S02"):
            self.assertTrue(identity.conflict(self.folder.path+"/"+name+"/01.mkv", self.media))

    def test_movie_without_season(self):
        identity.dispatch(self.video, dict(kind="movie",tmdb_id="42",season=0))
        self.assertIsNone(self.call.call_args.kwargs["season"])
        self.assertEqual(self.call.call_args.kwargs["mtype"],MediaType.MOVIE)

    def test_intercept_rejects_historical_identity_and_wrong_season(self):
        from pathlib import Path
        info=NS(type=MediaType.TV, media_source=MediaSource.TMDB, media_id="34307")
        data=NS(cancel=False, fileitem=self.video, mediainfo=info, meta=NS(begin_season=4),
                target_path=Path("/library/Show"+_version(self.video.fileid)+".mkv"),options={})
        self.h.plugin.verify_target(NS(event_data=data))
        self.assertFalse(data.cancel)
        info.media_id="233593"
        self.h.plugin.verify_target(NS(event_data=data))
        self.assertTrue(data.cancel)
        data.cancel=False
        info.media_id="34307"
        data.meta.begin_season=3
        self.h.plugin.verify_target(NS(event_data=data))
        self.assertTrue(data.cancel)

    def test_cleaned_lane_only_allows_frozen_history(self):
        self.h.send()
        self.entries.pop(self.folder.path)
        self.h.records.get_by_src.return_value=NS(src_fileitem={"fileid": self.video.fileid}, status=True,
            type="电视剧", media_source="themoviedb",media_id="34307",
            dest_fileitem={"path":"/库/Shameless S04E06"+_version(self.video.fileid)+".mkv"})
        self.assertEqual(self.h.send()["reason"], "history_mismatch")
        with patch("app.plugins.rowupgraderename.organize.Host.owns", return_value=True):
            self.assertEqual(self.h.send()["state"],"done")
        self.call.assert_called_once()

    def test_wrong_season_in_pack(self):
        f=item(self.folder.path+"/Shameless.S03E01.mkv")
        f.size=self.video.size
        self.h.storage.list_files.return_value=[f]
        self.assertEqual(self.h.send()["state"],"scope")
        self.call.assert_not_called()
