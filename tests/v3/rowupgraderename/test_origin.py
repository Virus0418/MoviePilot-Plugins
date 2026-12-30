"""Actual MP manual entry, admission, worker scope, event bus and file mover, offline."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from dataclasses import replace
from pathlib import Path
import sqlite3
from threading import Barrier
from time import time
from types import SimpleNamespace
from unittest import TestCase, mock

import test_admission as fixture
from test_movie_queue import native_queue, TransferPending
from test_plugin import RowUpgradeRename, item, render
from app.application.transfer.models import TransferPlanCheckpoint, TransferPlanItem, TransferPlanningInput
from app.application.chain.events import TransferResultSettlement
from app.application.history import add_transfer_fail, add_transfer_success
from app.application.outbox import TRANSFER_COMPLETED_TOPIC, TRANSFER_FAILED_TOPIC
from app.application.transfer.execution import TransferExecutionCheckpoint
from app.db.adapters.chain import TransactionalChainDurableEventWriter
from app.db.adapters.history.transfer import TransactionalTransferHistoryRepository
from app.db.adapters.transfer.execution import TransactionalTransferExecutionRepository
from app.db.models.outbox import OutboxMessage
from app.db.models.transfersettlementreceipt import TransferSettlementReceipt
from app.modules.filemanager.transhandler import TransHandler
from app.modules.themoviedb import TheMovieDbModule
from app.monitor.poller import RemotePoller
from app.runtime.event.binding import EventHandlerBinding
from app.schemas.transfer import EpisodeFormat
from app.schemas.types import MediaSource, MediaType
from app.sdk.events import eventmanager


def show(mid):
    return TheMovieDbModule._build_media_info_base(
        None, dict(id=mid, name="黑暗荣耀", original_name="The Glory", media_type="tv",
                   first_air_date="2022-12-30", genre_ids=[], original_language="ko"), None, mid)


class OriginTests(TestCase):
    def setUp(self):
        t = self.t = fixture.AdmissionTests()
        self.addCleanup(t.doCleanups)
        t.setUp(synthetic_receipts=False)
        t.package(series=True, season=2, count=8, release="The.Glory.S01")
        h = self.h = t.h
        lane = t.media["lane"].replace("34307", "338091")
        t.media.update(tmdb_id="338091", lane=lane, layout={"size": 8, "positions": [[1, n] for n in range(9, 17)]})
        folder = item(t.c.root.path + "/" + lane, "333", kind="dir")
        t.pack = item(folder.path + "/The.Glory.S01", "444", kind="dir")
        t.c.lookup.update({f.path:f for f in (folder, t.pack)})
        h.storage.list_files.side_effect = lambda fileitem, recursion: [t.pack] if fileitem == folder else t.visible
        h.storage.get_item.side_effect = lambda f: f
        h.storage.get_parent_item.return_value = t.pack
        h.storage.contains_bluray_subdirectories.return_value = False
        self.files = [t.add(f"The.Glory.S01E{n:02}", 500_000_000) for n in range(9, 17)]
        scope = self.enterContext(ExitStack())
        self.chain, self.factory = native_queue(scope, t)
        h.storage.transfer_admission_repository._session_factory = self.factory
        for model in (TransferSettlementReceipt, OutboxMessage):
            model.__table__.create(self.factory.kw["bind"])
        self.history = TransactionalTransferHistoryRepository(sync_session=self.factory, async_session=None)
        h.records.get_by_src.side_effect = self.history.get_by_src
        self.chain.obtain_images = mock.Mock()
        self.chain._TransferChain__perform_transfer = self.perform
        self.chain._TransferChain__record_uncheckpointed_failure = mock.Mock()
        scope.enter_context(mock.patch("app.chain.transfer.history.MediaChain", return_value=t.chain))
        t.chain.recognize_media.return_value = show(136283)
        eventmanager.register_handler_instance_resolver(
            "row-origin", lambda cls: EventHandlerBinding(h.plugin, "row-origin") if cls is RowUpgradeRename else None)
        self.addCleanup(eventmanager.unregister_handler_instance_resolver, "row-origin")
        self.moves = []
        self.tasks = []
        self.disk = mock.Mock()
        self.disk.get_item_strict.return_value = None
        self.disk.get_folder.side_effect = lambda path: item(str(path), "990", kind="dir")
        self.disk.move_item.side_effect = self.move

    def move(self, src, parent, name):
        self.moves.append((src.path, str(parent / name)))
        return item(str(parent / name), src.fileid)

    def perform(self, task, callback=None):
        # Keep the MP parser's numbering. Substitute a fixed template and isolated storage.
        self.tasks.append(task)
        title = ("Movie" if task.mtype == MediaType.MOVIE else
                 f"黑暗荣耀.S{task.meta.begin_season:02}E{task.meta.begin_episode:02}")
        target = render(task.fileitem, title)
        plan = task.planning_input
        checkpoint = TransferPlanCheckpoint(
            planning_input=plan, target_storage="u115", root_target_path="/library",
            final_target_path=str(target), resolved_transfer_type="move", overwrite_mode="never",
            items=(TransferPlanItem(0, plan.source_fileitem, "u115", str(target)),), preview=bool(task.preview))
        result = TransHandler().execute_transfer_plan(
            checkpoint, meta=task.meta, mediainfo=task.mediainfo, source_oper=self.disk, target_oper=self.disk)
        self.result = result
        return result.success, result.message or ""

    def settle(self, task):
        # Supply a synthetic completed step, then let MP atomically write all three projections.
        info = self.result
        outcome = "succeeded" if info.success else "failed"
        record = add_transfer_success if info.success else add_transfer_fail
        point = TransferExecutionCheckpoint.create(
            payload={"outcome": outcome, "transferinfo": info.model_dump(mode="json")}, operation_ids=("move",))
        with self.factory.begin() as db:
            row = db.query(TransferPending).filter_by(task_id=task.admission_task_id).one()
            row.execution_state = "settling"
            row.execution_fingerprint = point.fingerprint
            row.execution_version = point.version
            row.execution_payload = point.to_payload()
        payload = self.chain._transfer_result_payload(task, info)
        TransactionalChainDurableEventWriter(self.factory).transfer_result(
            topic=TRANSFER_COMPLETED_TOPIC if info.success else TRANSFER_FAILED_TOPIC, event_payload=payload, publish=None,
            settlement=TransferResultSettlement(task.admission_task_id, task.lease_token, point.fingerprint, outcome,
                                               error=None if info.success else "test failure"),
            stage_history=lambda writer: record(task.fileitem, "move", task.meta, task.mediainfo, info,
                                                transfer_history_oper=writer))
        self.chain._finish_queue_item(task)
        self.chain.jobview.remove_task(task.fileitem)
        return payload

    def submit(self, src, background=False, *, preview=False):
        return self.chain.manual_transfer(fileitem=src, media_source=MediaSource.TMDB, media_id="136283",
            mtype=MediaType.TV, season=2, epformat=EpisodeFormat(offset="-8"), force=True,
            background=background, preview=preview, sync_extra_files=False, report_results=True)

    def check_eight(self, background):
        for src in self.files:
            result = self.submit(src, background)
            self.assertTrue(result[0], result)
        if background:
            self.assertFalse(self.moves)
            self.t.c.restart()
            for _ in self.files:
                task = self.chain._queue.get_nowait().task
                with self.factory() as db:
                    row = db.query(TransferPending).filter_by(task_id=task.admission_task_id).one()
                    task.bind_planning_input(TransferPlanningInput.from_payload(row.planning_input))
                result = self.chain._TransferChain__handle_transfer(task)
                self.assertTrue(result[0], result)
        self.assertEqual(self.moves, [(f.path, f"/library/黑暗荣耀.S02E{i:02}.mkv")
                                      for i, f in enumerate(self.files, 1)])
        self.t.c.notify.assert_not_called()

    def test_manual_direct(self):
        self.check_eight(False)

    def test_manual_queue(self):
        self.check_eight(True)

    def test_native_manual_with_mp_recognition(self):
        from app.schemas.system import TransferDirectoryConf
        src = self.files[0]
        # Exercise MP's own worker recognition branch when the user has not supplied a media ID.
        del self.chain._TransferChain__perform_transfer
        self.chain._TransferChain__select_storage_oper = mock.Mock(return_value=self.disk)
        self.t.chain.recognize_by_meta.return_value = show(136283)
        self.t.chain.supplement_tmdb_info.side_effect = lambda info, meta: info
        self.h.folders.get_dir.return_value = TransferDirectoryConf(
            storage="u115", library_storage="u115", library_path="/library", library_category_folder=False)
        def execute(task, **kwargs):
            self.perform(task)
            return self.result
        self.chain._plan_checkpoint_and_execute = execute
        with mock.patch("app.chain.transfer.execution.MediaChain", return_value=self.t.chain), \
                mock.patch("app.chain.transfer.execution.DirectoryHelper", return_value=self.h.folders), \
                mock.patch("app.chain.transfer.execution.TmdbChain") as tmdb:
            tmdb.return_value.tmdb_episodes.return_value = []
            result = self.chain.manual_transfer(fileitem=src, mtype=MediaType.TV, season=2,
                epformat=EpisodeFormat(offset="-8"), force=True, background=True,
                sync_extra_files=False, report_results=True)
            self.assertTrue(result[0], result)
            task = self.chain._queue.get_nowait().task
            self.assertTrue(self.chain._TransferChain__handle_transfer(task)[0])
        self.assertEqual(str(task.mediainfo.media_id), "136283")
        self.assertEqual(self.moves, [(src.path, "/library/黑暗荣耀.S02E01.mkv")])

    def test_selected_files_in_lane_inside_upgrade_root(self):
        self.t.c.cfg.update(source_dir=self.t.c.root.path)
        self.t.c.restart()
        result = self.chain.manual_transfer(
            fileitem=self.t.pack, selected_fileitems=self.files, media_source=MediaSource.TMDB, media_id="136283",
            mtype=MediaType.TV, season=2, epformat=EpisodeFormat(offset="-8"), force=True,
            background=False, sync_extra_files=False, report_results=True)
        self.assertTrue(result[0], result)
        self.assertEqual(self.moves, [(f.path, f"/library/黑暗荣耀.S02E{i:02}.mkv")
                                      for i, f in enumerate(self.files, 1)])
        self.assertFalse(self.h.plugin._recent)

    def test_upgrade_row_requires_the_version_marker(self):
        from app.plugins.rowupgraderename import _version
        self.t.c.cfg.update(source_dir=self.t.c.root.path)
        self.t.c.restart()
        self.t.visible[:] = self.files[:1]
        self.h.payload.update(episodes=[1], upgrade=True)
        self.t.chain.recognize_media.return_value = show(338091)
        self.assertEqual(self.h.send().get("total"), 1)
        task = self.chain._queue.get_nowait().task
        with mock.patch("test_origin.render", return_value=Path("/library/黑暗荣耀.S02E01.mkv")):
            self.assertFalse(self.chain._TransferChain__handle_transfer(task)[0])
        self.assertFalse(self.moves)
        self.assertTrue(self.chain._TransferChain__handle_transfer(task)[0])
        expected = "/library/黑暗荣耀.S02E01" + _version(task.fileitem.fileid) + ".mkv"
        self.assertEqual(self.moves, [(task.fileitem.path, expected)])

    def test_native_retries_restore_actual_admission(self):
        src = self.files[0]
        self.assertTrue(self.submit(src, True)[0])
        task = self.chain._queue.get_nowait().task
        self.chain._finish_queue_item(task)
        self.chain.jobview.remove_task(src)
        repo = self.chain._transfer_admissions
        self.assertTrue(repo.defer_planning(task_id=task.admission_task_id, lease_token=task.lease_token,
                                            error="offline", retry_after=1, max_retries=2))
        with self.factory.begin() as db:
            db.query(TransferPending).one().retry_due_at = "2000-01-01 00:00:00.000000"
        self.t.c.restart()
        admission = repo.claim_task(task_id=task.admission_task_id, owner_id=self.chain._worker_owner_id, lease_seconds=60)
        self.assertTrue(self.chain._TransferChain__queue_accepted_replay(src, admission))
        replay = self.chain._queue.get_nowait().task
        self.assertIsNot(task, replay)
        self.assertTrue(self.chain._TransferChain__handle_transfer(replay)[0])
        self.assertEqual(self.moves, [(src.path, "/library/黑暗荣耀.S02E01.mkv")])

    def test_failed_history_redo_keeps_native_origin(self):
        from app.chain.transfer.retry import _request_durable_transfer_retry
        src = self.files[0]
        self.assertTrue(self.submit(src, True)[0])
        task = self.chain._queue.get_nowait().task
        self.disk.move_item.side_effect = lambda *args, **kwargs: None
        self.assertFalse(self.chain._TransferChain__handle_transfer(task)[0])
        failed = self.settle(task)
        self.h.plugin.completed(SimpleNamespace(event_data=failed))
        self.assertFalse(self.h.plugin._events)
        history = self.history.get_by_src(src.path, storage="u115")
        self.assertEqual(history.transfer_task_id, task.admission_task_id)
        result = _request_durable_transfer_retry(
            history, requested_by="history_redo", repository=TransactionalTransferExecutionRepository(self.factory))
        self.assertTrue(result[0], result)
        self.t.c.restart()
        self.disk.move_item.side_effect = self.move
        admission = self.chain._transfer_admissions.claim_task(
            task_id=task.admission_task_id, owner_id=self.chain._worker_owner_id, lease_seconds=60)
        self.assertTrue(self.chain._TransferChain__queue_accepted_replay(src, admission))
        replay = self.chain._queue.get_nowait().task
        self.assertTrue(self.chain._TransferChain__handle_transfer(replay)[0])
        self.settle(replay)
        self.assertEqual(self.moves, [(src.path, "/library/黑暗荣耀.S02E01.mkv")])
        self.t.c.notify.assert_not_called()

    def test_same_history_id_cannot_transfer_ownership(self):
        self.t.visible[:] = self.files[:1]
        self.h.payload.update(episodes=[1])
        self.t.chain.recognize_media.return_value = show(338091)
        self.assertEqual(self.h.send().get("total"), 1)
        task = self.chain._queue.get_nowait().task
        self.assertTrue(self.chain._TransferChain__handle_transfer(task)[0])
        first = self.settle(task)
        src = task.fileitem
        with mock.patch("app.plugins.rowupgraderename.Timer"):
            self.h.plugin.completed(SimpleNamespace(event_data=first))
            self.assertEqual(self.h.plugin._events, {src.path})
        path = self.h.plugin.get_data_path() / "organize.sqlite3"
        with closing(sqlite3.connect(path)) as db:
            def owned():
                row = self.history.get_by_src(src.path, storage="u115")
                return self.h.host.owns(db, self.h.payload["key"], src.fileid, row)
            self.assertTrue(owned())
            self.t.c.restart()
            self.assertTrue(owned())
            # The same file, same ID, same target and same series, from MP this time.
            self.assertTrue(self.chain.manual_transfer(fileitem=src, media_source=MediaSource.TMDB, media_id="338091",
                            mtype=MediaType.TV, season=2, epformat=EpisodeFormat(offset="-8"), force=True,
                            background=True, sync_extra_files=False, report_results=True)[0])
            manual = self.chain._queue.get_nowait().task
            self.assertNotEqual(task.admission_task_id, manual.admission_task_id)
            self.assertTrue(self.chain._TransferChain__handle_transfer(manual)[0])
            second = self.settle(manual)
            self.assertEqual(first["transfer_history_id"], second["transfer_history_id"])
            self.assertFalse(owned())
        self.h.plugin.completed(SimpleNamespace(event_data=second))
        self.assertFalse(self.h.plugin._events)
        self.assertEqual(self.h.send().get("reason"), "history_mismatch")
        self.assertEqual(self.t.dispatch.call_count, 1)
        self.assertFalse(self.h.plugin._quiet)
        self.t.c.notify.assert_not_called()

    def test_native_pending_and_success_are_not_row_authority(self):
        src = self.files[0]
        self.t.visible[:] = [src]
        self.h.payload.update(episodes=[1])
        self.assertTrue(self.submit(src, True)[0])
        task = self.chain._queue.get_nowait().task
        self.assertEqual(self.h.send()["state"], "processing")
        self.t.dispatch.assert_not_called()
        self.assertTrue(self.chain._TransferChain__handle_transfer(task)[0])
        payload = self.settle(task)
        self.h.plugin.completed(SimpleNamespace(event_data=payload))
        self.assertFalse(self.h.plugin._events)
        self.t.c.restart()
        self.assertEqual(self.h.send().get("reason"), "history_mismatch")
        with closing(sqlite3.connect(self.h.plugin.get_data_path() / "organize.sqlite3")) as db:
            for table in ("row_admissions", "source_moves", "sent", "cms_delivery"):
                self.assertEqual(db.execute(f"SELECT count(*) FROM {table}").fetchone(), (0,))
        self.t.dispatch.assert_not_called()
        self.t.c.notify.assert_not_called()

    def test_restore_admission_and_missing_legacy_proof(self):
        self.t.visible[:] = self.files[:1]
        self.h.payload.update(episodes=[1])
        self.t.chain.recognize_media.return_value = show(338091)
        self.assertEqual(self.h.send().get("total"), 1)
        task = self.chain._queue.get_nowait().task
        path = self.h.plugin.get_data_path() / "organize.sqlite3"
        backup = path.with_suffix(".backup")
        with closing(sqlite3.connect(path)) as src, closing(sqlite3.connect(backup)) as dst:
            src.backup(dst)
            self.assertEqual(dst.execute("PRAGMA integrity_check").fetchone(), ("ok",))
            src.execute("DROP TABLE row_admissions")
        self.assertTrue(self.chain._TransferChain__handle_transfer(task)[0])
        self.settle(task)
        self.t.c.restart()
        self.assertEqual(self.h.send().get("reason"), "history_mismatch")
        self.t.c.notify.assert_not_called()
        self.h.plugin.stop_service()
        path.unlink()
        with closing(sqlite3.connect(backup)) as src, closing(sqlite3.connect(path)) as dst:
            src.backup(dst)
        self.t.c.restart()
        self.assertEqual(self.h.send()["state"], "done")
        self.t.f.expire()
        self.assertEqual(self.h.send()["cms"], "accepted")
        self.t.c.notify.assert_called_once()
        self.assertEqual(self.t.dispatch.call_count, 1)

    def test_concurrent_same_path_scopes_and_cleanup(self):
        src = self.files[0]
        self.assertTrue(self.submit(src, True)[0])
        native = self.chain._queue.get_nowait().task
        other = native.model_copy()
        other.bind_planning_input(replace(native.planning_input, options={"manual": True}))
        gate = Barrier(2)
        def together(task, callback=None):
            gate.wait(timeout=5)
            return self.perform(task, callback)
        self.chain._TransferChain__perform_transfer = together
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(self.chain._TransferChain__handle_transfer, [native, other]))
        self.assertEqual([r[0] for r in results], [True, False])
        self.assertEqual(len(self.moves), 1)
        self.chain._TransferChain__perform_transfer = mock.Mock(side_effect=ValueError("aborted"))
        with self.assertRaises(ValueError):
            self.chain._TransferChain__handle_transfer(native)
        from app.plugins.rowupgraderename import origin
        self.assertFalse(origin.native(src))

    def test_manual_flag_alone_and_unrelated_sources(self):
        src = self.files[0]
        self.assertTrue(self.chain.do_transfer(fileitem=src, media_source=MediaSource.TMDB, media_id="136283",
                        mtype=MediaType.TV, season=2, manual=True, force=True, background=True)[0])
        task = self.chain._queue.get_nowait().task
        self.assertFalse(self.chain._TransferChain__handle_transfer(task)[0])
        self.assertFalse(self.moves)
        ordinary = item(self.t.c.root.path + "/The.Glory.S01E10.mkv", "983")
        ordinary.size = src.size
        self.assertTrue(self.submit(ordinary)[0])
        self.assertEqual(self.moves, [(ordinary.path, "/library/黑暗荣耀.S02E02.mkv")])

    def test_native_overwrite_protection(self):
        self.disk.get_item_strict.return_value = item("/library/黑暗荣耀.S02E01.mkv", "850")
        self.assertFalse(self.submit(self.files[0])[0])
        self.assertFalse(self.moves)
        self.disk.delete.assert_not_called()

    def test_poll_rescan_retry_and_ordinary_monitor(self):
        dispatcher = self.h.dispatcher
        src = self.files[0]
        snapshot = {src.path: dict(size=src.size, fileid=src.fileid)}
        store = mock.Mock()
        store.load_checked.return_value = ({}, True)
        poller = RemotePoller(store, dispatcher)
        self.assertTrue(dispatcher.is_transfer_candidate_path(Path(src.path)))
        poller._handle_changes("u115", {}, snapshot)
        with mock.patch("app.monitor.poller.StorageChain") as storage:
            storage.return_value.snapshot_storage.return_value = snapshot
            self.assertTrue(poller.force_full_scan("u115", Path(self.t.c.root.path)))
        dispatcher._register_pending("u115", Path(src.path), file_size=src.size, fileid=src.fileid)
        dispatcher.retry_pending()
        self.h.gate.assert_not_called()
        self.h.transfer.assert_not_called()
        ordinary = self.h.src
        poller._handle_changes("u115", {}, {ordinary.path: dict(size=ordinary.size, fileid=ordinary.fileid)})
        self.h.transfer.assert_called_once()
        self.assertEqual(self.h.transfer.call_args.kwargs["fileitem"].path, ordinary.path)

    def test_manual_row_movie_is_still_delegated(self):
        t = self.t
        t.visible.clear()
        t.real.clear()
        for key in ("episodes", "season"):
            self.h.payload.pop(key, None)
        files = t.retry_fixture()
        self.h.storage.get_parent_item.return_value = t.pack
        self.h.records.get_by_src.side_effect = self.history.get_by_src
        t.chain.recognize_media.return_value = TheMovieDbModule._build_media_info_base(
            None, dict(id=34307, title="Movie", original_title="Movie", media_type="movie",
                       release_date="2017-01-01", genre_ids=[], original_language="en"), None, 34307)
        arrival = int(time()) - 90000
        request = {k: self.h.payload[k] for k in ("key", "ids", "folder", "parent", "media", "upgrade")}
        request.update(protocol=4, manual_movie=1, movie_files=[], arrival=arrival,
                       submitted=arrival-60, expires=arrival+3600)
        offer = self.h.plugin.organize(dict(request, mode="manual_check"))
        self.assertEqual(offer["state"], "sources", offer)
        grant = dict(request, mode="manual_submit", size=offer["size"], stamp=offer["stamp"],
                     movie_files=files, until=int(time())+25, grant="a"*32)
        self.assertEqual(self.h.plugin.organize(grant).get("dispatch"), "accepted")
        self.t.c.restart()
        task = self.chain._queue.get_nowait().task
        correct = task.mediainfo
        task.mediainfo = show(136283)
        self.assertFalse(self.chain._TransferChain__handle_transfer(task)[0])
        task.mediainfo = correct
        self.assertTrue(self.chain._TransferChain__handle_transfer(task)[0])
        self.settle(task)
        self.assertEqual(self.h.plugin.organize(dict(grant, mode="manual_result"))["state"], "done")
        self.assertEqual(self.moves, [(t.real[0].path, "/library/Movie.mkv")])
        t.dispatch.assert_called_once()

    def test_row_queue(self):
        self.t.chain.recognize_media.return_value = show(338091)
        for src in self.files:
            self.assertFalse(self.h.host.dispatch(src))
        result = self.h.send()
        self.assertEqual(result.get("total"), 8, result)
        self.t.c.restart()
        for _ in self.files:
            task = self.chain._queue.get_nowait().task
            task.mediainfo = show(136283)
            self.assertFalse(self.chain._TransferChain__handle_transfer(task)[0])
            task.mediainfo = show(338091)
            task.meta.begin_season = 3
            self.assertFalse(self.chain._TransferChain__handle_transfer(task)[0])
            task.meta.begin_season = 2
            self.assertTrue(self.chain._TransferChain__handle_transfer(task)[0])
        self.assertEqual(self.moves, [(f.path, f"/library/黑暗荣耀.S02E{i:02}.mkv")
                                      for i, f in enumerate(self.files, 1)])
        self.h.send()
        self.assertEqual(self.t.dispatch.call_count, 8)
        self.t.c.notify.assert_not_called()
