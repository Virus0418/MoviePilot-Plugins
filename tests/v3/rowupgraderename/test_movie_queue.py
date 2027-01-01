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
    def test_number_in_release_title_keeps_the_only_feature(self):
        title = "三国第一部：争洛阳"
        release = "【更多高清影视请访问 www.1BT9.com】 " + title + "[杜比视界版本][高码版][国语配音+中文字幕]"
        tags = ".2026.2160p.HQ.WEB-DL.H265.DV.DTS5.1-DreamHD"
        for parent in (release, release.replace(" www.1BT9.com", "")):
            for label in (parent, parent.replace("第一部", "")):
                self.check_queue("Three.Kingdoms.The.Beginning" + tags + ".mkv", "processing",
                                 parent=label + tags, mid="1671541", title=title, size=19_870_000_000)

    def test_release_title_does_not_hide_other_segment_evidence(self):
        title = "远航第二部:归途"
        name = "Voyage.2026.2160p.mkv"
        self.check_queue(name, "processing", parent=title)
        for parent in ("第二部", "第二部：归途", "远航第二部", "远航.第二部.2026", "远航.2026.正片第二部：归途",
                       title + ".Part.II", "Disc.1." + title, title + "下集", title + ".第一段"):
            self.check_queue(name, "missing", parent=parent)
        for leaf in ("Voyage.Part.1", "Voyage.CD1", "远航第二部", title, "Voyage.Sample", "广告", "花絮"):
            self.check_queue(leaf + ".mkv", "missing", parent=title)

    def test_original_releases_reach_the_native_queue_without_english_aliases(self):
        for mid, title, year, name in (
            ("346646", "老手", "2015", "Veteran.2015.KOREAN.1080p.BluRay.REMUX.AVC.DTS-HD.MA.5.1-RARBG.mkv"),
            ("995926", "老手2", "2024", "I.The.Executioner.2024.1080p.BluRay.Remux.AVC.DTS-HD.MA.5.1-ParkHD.mkv"),
            ("524434", "永恒族", "2021", "Eternals.2021.UHD.BluRay.2160p.x265.10bit.DoVi.-SSDSSE.mkv"),
        ):
            for parent in (None, name[:-4], "【发布 www.new-site.invalid】" + name[:-4],
                           "【高清影视之家发布 www.SSDSSE.com】" + title + "[HDR+杜比视界双版本][简繁英双语合成尾部]"):
                self.check_queue(name, "processing", parent=parent, mid=mid, title=title, year=year)

    def test_original_path_with_publisher_reaches_mp_unchanged(self):
        self.check_queue(fixture.GANTZ + ".mkv", "processing", mid="396263", title="杀戮都市：O", year="2016",
                         parent="杀戮都市：O[简繁中字].Gantz.O.2016.BluRay.1080p.x264.DTS-HD.MA.5.1-NowYS",
                         size=9_160_000_000)

    def test_release_notes_and_supplement_folders_have_different_roles(self):
        name = "Film.2026.2160p.mkv"
        for parent in ("【站点发布】电影[含预告和花絮]", "Film.2026 + Extras", "三块广告牌[无广告]",
                       "【关注公众号获取更多资源】Film.2026", "Film.2026.Bonus.Pack"):
            self.check_queue(name, "processing", parent=parent)
        for parent in ("Sample", "【花絮】", "Extras", "Trailers", "广告视频", "Disc 1", "Bonus.Features",
                       "扫码领福利", "Extras - Interviews", "花絮合集"):
            self.check_queue(name, "missing", parent=parent)
        for leaf in ("Film.Extras.Interviews", "预告片合集", "推广短片", "广告勿删", "赞助广告"):
            self.check_queue(leaf + ".mkv", "missing")
        for leaf in ("Ad.Astra.2026", "The.Extra.Man.2026", "三块广告牌.2026", "The.Net.2026.1080p",
                     "Film.2026[无广告]"):
            self.check_queue(leaf + ".mkv", "processing")

    def test_purpose_with_trailing_tags_never_reaches_the_queue(self):
        for leaf in ("Film.2016.Sample.x264", "Film.Official.Trailer.English.1080p", "Movie.Promo.H264",
                     "电影.广告.请勿删除", "Clip.Preview.Dubbed", "Film.Teaser.AV1", "Film.Ad.Do.Not.Delete"):
            self.check_queue(leaf + ".mkv", "missing", size=300_000_000)
        for leaf in ("The.Sample.Movie", "Ad.Astra", "Now.Playing.Here", "[www.unknown.test]Film.2016"):
            self.check_queue(leaf + ".mkv", "processing", size=4_000_000_000)

    def test_numbered_and_format_only_features_need_no_parsed_title(self):
        for label in ("001", "123456", "1080p", "2160p.HEVC", "[www.unknown.invalid]001",
                      "www.unknown.invalid.1080p", "1917.2019.1080p"):
            self.check_queue(label + ".mkv", "processing", parent="【www.example.test】Film", size=15_000_000_000)

    def test_disc_image_and_case(self):
        for suffix in ("iso", "ISO", "mkv", "MKV"):
            self.check_queue("【4KDIY中字】悲惨世界.Les.Miserables.2026.2160p.UHD.Blu-ray." + suffix, "processing")

    def test_spec_order_never_hides_a_segment_or_a_clip(self):
        template = "【4KDIY中字】悲惨世界.Les.Miserables.{}.UHD.Blu-ray.HDR10.HEVC.Atmos.TrueHD.7.1"
        for spec, issue in cases():
            if issue not in (None, "identity"):
                continue  # The ROW conflict checks own explicit years and IDs.
            label = template.format(spec)
            self.check_queue(label + ".iso", "missing" if issue else "processing")
            self.check_queue(template.format("2026.2160p") + ".ISO", "missing" if issue else "processing", parent=label)

    def check_queue(self, name, state, parent=None, mid="1241803", title="悲惨世界", year="2026", size=66_000_000_000):
        with self.subTest(name=name, parent=parent), ExitStack() as scope:
            t = fixture.AdmissionTests()
            t.setUp(synthetic_receipts=False)
            scope.callback(t.doCleanups)
            t.package()
            h = t.h
            h.dispatcher.all_exts = None
            t.media.update(tmdb_id=mid, lane=f"ROW-TMDB-movie-{mid}-S0-" + "d"*16)
            lane = fixture.item(t.c.root.path + "/" + t.media["lane"], "333", kind="dir")
            folder = fixture.item(lane.path + "/" + parent, "444", kind="dir") if parent else lane
            video = fixture.item(folder.path + "/" + name, "456")
            video.size = size
            t.c.lookup.update({i.path: i for i in (lane, folder, video)})
            files = [video]
            if parent:
                for i in range(3):
                    image = fixture.item(folder.path + f"/更多无水印 www.example.invalid {i}.jpg", str(501+i))
                    image.size = 1300000
                    files.append(image)
            h.storage.list_files.side_effect = lambda fileitem, recursion: [folder] if parent and fileitem == lane else files
            h.storage.get_item.return_value = video
            h.payload.update(media=t.media, ids=[folder.fileid if parent else video.fileid], mode="submit", explain=True)
            t.chain.recognize_media.return_value = TheMovieDbModule._build_media_info_base(
                None, dict(id=int(mid), title=title, original_title=title,
                           media_type="movie", release_date=year+"-01-01", genre_ids=[],
                           original_language="fr"), None, int(mid))
            real, factory = native_queue(scope, t)
            result = h.send(movie_files=[])
            if state == "processing":
                self.assertEqual(result["state"], "sources")
                self.assertEqual(result["movie_files"], [[video.fileid, parent + "/" + name if parent else name]])
                t.dispatch.assert_not_called()
                result = h.send(movie_files=result["movie_files"])
                call = t.dispatch.call_args.kwargs
                self.assertEqual((call["fileitem"].path, call["fileitem"].type, call["media_source"]),
                                 (video.path, "file", fixture.MediaSource.TMDB))
                self.assertEqual((call["fileitem"].fileid, call["media_id"], call["mtype"], call["season"],
                                  call["force"], call["background"]), (video.fileid, mid, fixture.MediaType.MOVIE, None, False, True))
            self.assertEqual(result["state"], state)
            self.assertEqual(h.send()["state"], state)
            t.chain.recognize_by_meta.assert_not_called()
            self.assertEqual(t.chain.recognize_media.call_count, int(state == "processing"))
            with factory() as db:
                self.assertEqual((t.dispatch.call_count, db.query(TransferPending).count(),
                                  real._queue.qsize(), len(real.get_queue_tasks())), (int(state == "processing"),)*4)


def native_queue(scope, t):
    h = t.h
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
    h.in_queue.side_effect = ctx.transfer_admission_repository.get_task_id_by_identity
    t.dispatch.side_effect = real.do_transfer
    return real, factory
