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
        self.pre = dict(mode="prepare",protocol=3,media=self.media,folder="123",upgrade=True)
        h.payload.update(parent="123",folder="222",media=self.media,protocol=3)
        mock = patch("app.chain.transfer.facade.TransferChain")
        self.call = mock.start().return_value.do_transfer
        self.addCleanup(mock.stop)
        self.call.return_value = (True, "ok")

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
        self.assertEqual(self.h.send()["state"],"failed")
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
        self.assertEqual(self.h.send()["state"],"done")
        self.call.assert_called_once()

    def test_wrong_season_in_pack(self):
        f=item(self.folder.path+"/Shameless.S03E01.mkv")
        f.size=self.video.size
        self.h.storage.list_files.return_value=[f]
        self.assertEqual(self.h.send()["state"],"scope")
        self.call.assert_not_called()
