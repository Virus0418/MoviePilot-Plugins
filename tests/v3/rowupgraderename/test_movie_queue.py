"""Exercise the host's real transfer admission and memory queue, with no workers or remote I/O."""
from contextlib import ExitStack
from unittest import TestCase
from unittest.mock import MagicMock, patch

import test_admission as fixture
from movie_label_cases import cases
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.sdk.config import settings
from app.chain.transfer.facade import TransferChain
from app.modules.themoviedb import TheMovieDbModule
from app.db.adapters.transfer.admission import TransactionalTransferAdmissionRepository
from app.db.models.transferexecutionstep import TransferExecutionStep
from app.db.models.transferhistory import TransferHistory
from app.db.models.transferpending import TransferPending


class MovieQueueTests(TestCase):
    def test_disc_image_year_and_case(self):
        original = "【4KDIY中字】悲惨世界.Les.Miserables.2012.2160p.UHD.Blu-ray.HDR10.HEVC.Atmos.TrueHD.7.1.iso"
        for year in ("2012", "2026"):
            for suffix in ("iso", "ISO", "mkv", "MKV"):
                name = original.replace("2012", year)[:-3] + suffix
                self.check_queue(name, "rejected" if year == "2012" else "processing",
                                 "movie_year" if year == "2012" else None)

    def test_raw_labels_cannot_borrow_parsed_identity(self):
        for marker in ("[tmdb.555]", "[tmdb555]", "[TMDB:movie:555]", "[TMDB ID：555]",
                       "{tmdb-1241803}.{tmdb-555}", "[tmdb=555]", "[tmdbid:555]"):
            self.check_queue("悲惨世界.2026." + marker + ".2160p.ISO", "rejected", "movie_tmdb")
        for suffix in ("2026.2012BluRay", "2026.2012Remux", "2026.2012BDRip", "2026.2012WEBRip",
                       "2026.2012HDR10", "2026.2012HD", "2026.2012BD", "2026.2012DVD", "2026.2012WEB-DL",
                       "2026.2012RemasteredEdition", "2026.２０１２", "2012.2026"):
            self.check_queue("悲惨世界." + suffix + ".ISO", "rejected", "movie_year")
        for suffix in ("Les.Miserables.II.2026", "Part.II.2026", "The.Return.2026", "2026.番外",
                       "2026.2012Unknown", "2026.续集", "2026.2", "2026.The.Return", "2026.Unrelated.Movie",
                       "2026.Disc.2",
                       "2026.Sample01", "2026.样片01", "2026.预告片", "2026.Extras", "2026.[tmdb-?]",
                       "2026.S01E01", "2160p", "x2026", "2026MB", "2026fps", "2026p", "2026 MB", "2026.II"):
            self.check_queue("悲惨世界." + suffix + ".2160p.UHD.HDR10.ISO", "missing")
        for parent in ("悲惨世界.2012BluRay", "悲惨世界.2012BDRip", "悲惨世界.2026.续集",
                       "悲惨世界.2026.2012Remux", "悲惨世界.2026.The.Return", "悲惨世界.S01E01", "悲惨世界.样片01", "悲惨世界2.2026",
                       "悲惨世界.[tmdb555]", "{tmdb-1241803}.{tmdb-555}", "tt2222222"):
            self.check_queue("悲惨世界.2026.2160p.UHD.HDR10.ISO", "missing", parent=parent)

    def test_spec_order_never_hides_a_segment_or_a_conflict(self):
        template = "【4KDIY中字】悲惨世界.Les.Miserables.{}.UHD.Blu-ray.HDR10.HEVC.Atmos.TrueHD.7.1"
        for spec, issue in cases():
            label = template.format(spec)
            reason = issue if issue and issue != "identity" else None
            self.check_queue(label + ".iso", "rejected" if reason else "missing" if issue else "processing", reason)
            self.check_queue(template.format("2026.2160p") + ".ISO", "missing" if issue else "processing", parent=label)

    def check_queue(self, name, state, reason=None, parent=None):
        with self.subTest(name=name, parent=parent), ExitStack() as scope:
            t = fixture.AdmissionTests()
            t.setUp()
            scope.callback(t.doCleanups)
            t.package()
            h = t.h
            h.dispatcher.all_exts = None
            t.media.update(tmdb_id="1241803", lane="ROW-TMDB-movie-1241803-S0-" + "d"*16)
            lane = fixture.item(t.c.root.path + "/" + t.media["lane"], "333", kind="dir")
            folder = fixture.item(lane.path + "/" + parent, "444", kind="dir") if parent else lane
            video = fixture.item(folder.path + "/" + name, "456")
            video.size = 66000000000
            t.c.lookup.update({i.path: i for i in (lane, folder, video)})
            h.storage.list_files.side_effect = lambda fileitem, recursion: [folder] if parent and fileitem == lane else [video]
            h.storage.get_item.return_value = video
            h.payload.update(media=t.media, ids=[folder.fileid if parent else video.fileid], mode="submit", explain=True)
            t.chain.recognize_media.return_value = TheMovieDbModule._build_media_info_base(
                None, dict(id=1241803, title="悲惨世界", original_title="Les Misérables",
                           media_type="movie", release_date="2026-01-01", genre_ids=[],
                           original_language="fr"), None, 1241803)
            download = h.folders.get_download_dirs.return_value[0]
            download.media_type = None
            download.download_type_folder = download.download_category_folder = False

            engine = create_engine("sqlite:///:memory:")
            scope.callback(engine.dispose)
            for model in (TransferHistory, TransferPending, TransferExecutionStep):
                model.__table__.create(engine)
            factory = sessionmaker(bind=engine)
            ctx = MagicMock(configuration_provider=None,
                            transfer_admission_repository=TransactionalTransferAdmissionRepository(factory))
            ctx.configuration.video_extensions = tuple(settings.RMT_MEDIAEXT)
            ctx.configuration.subtitle_extensions = tuple(settings.RMT_SUBEXT)
            ctx.configuration.audio_extensions = tuple(settings.RMT_AUDIOEXT)
            ctx.configuration.lyrics_extensions = ()
            ctx.transfer_history_repository.get_by_src.return_value = None
            ctx.download_history_repository.get_file_by_fullpath.return_value = None
            ctx.download_history_repository.get_files_by_savepath.return_value = []
            ctx.download_history_repository.get_by_path.return_value = None
            ctx.stop_state.is_stopped.return_value = False
            real = object.__new__(TransferChain)
            for component, double in (("workflow.DirectoryHelper", h.folders), ("request.StorageChain", h.storage),
                                      ("workflow.MediaChain", t.chain), ("workflow.StorageChain", h.storage)):
                scope.enter_context(patch("app.chain.transfer." + component, return_value=double))
            scope.enter_context(patch.object(TransferChain, "_TransferChain__init"))
            scope.enter_context(patch.object(TransferChain, "_TransferChain__ensure_lease_heartbeat_owner"))
            config = scope.enter_context(patch("app.chain.transfer.workflow.get_configured_system_config"))
            config.return_value.get.return_value = []
            TransferChain.__init__(real, runtime_context=ctx)
            t.dispatch.side_effect = real.do_transfer
            result = h.send()
            self.assertEqual((result["state"], result.get("reason")), (state, reason))
            self.assertEqual(h.send()["state"], state)
            with factory() as db:
                self.assertEqual((t.dispatch.call_count, db.query(TransferPending).count(),
                                  real._queue.qsize(), len(real.get_queue_tasks())), (int(state == "processing"),)*4)
