"""The official MP administrator page is the only detail entry point."""
from hashlib import sha256
import json
from types import SimpleNamespace as NS
from unittest import TestCase, mock

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

import test_admission as fixture
from app.api.endpoints import plugin as endpoint
from app.plugins.rowupgraderename.page import detail


def walk(rows):
    for row in rows:
        yield row
        yield from walk(row.get("content", ()))


class PageTests(TestCase):
    def setUp(self):
        self.t = fixture.AdmissionTests()
        self.addCleanup(self.t.doCleanups)
        self.t.setUp()
        self.h = self.t.h

    def test_admin_only_snapshot_no_actions_or_business_reads(self):
        files = self.t.retry_fixture()
        self.h.payload.update(title="长标题" * 40, year="2015")
        self.assertTrue(self.h.send()["retryable"])
        self.assertEqual(self.h.send(mode="retry", movie_files=files)["dispatch"], "accepted")
        path = self.h.plugin.get_data_path() / "organize.sqlite3"
        original = path.read_bytes()
        self.h.storage.list_files.reset_mock()
        self.h.records.reset_mock()
        expected = self.h.plugin.get_page()
        app = FastAPI()
        app.include_router(endpoint.router)
        def denied():
            raise HTTPException(403)
        app.dependency_overrides[endpoint.get_current_active_superuser] = denied
        manager = NS(running_plugins={"RowUpgradeRename": self.h.plugin})
        with mock.patch.object(endpoint, "get_plugin_manager", return_value=manager), TestClient(app) as client:
            url = "/page/RowUpgradeRename"
            self.assertEqual(client.get(url).status_code, 403)
            app.dependency_overrides[endpoint.get_current_active_superuser] = lambda: object()
            for _ in range(2):
                response = client.get(url)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), {"success": True, "message": "",
                                                   "data": {"render_mode": "vuetify", "page": expected}})
        flat = list(walk(expected))
        self.assertEqual([r["text"] for r in flat if r["component"] == "VTab"], ["任务队列", "整理历史"])
        self.assertEqual(sum(r["component"] == "VExpansionPanel" for r in flat), 1)
        self.assertFalse(any("events" in r or "html" in r for r in flat))
        text = [r.get("text", "") for r in flat]
        self.assertIn("长标题"*40 + "（2015）", text)
        self.assertIn("MP 已受理", text)
        self.assertIn("1 次", text)
        self.assertIn("已确认 · 1 项", text)
        self.assertIn("row-" + sha256(("row:" + self.t.c.key).encode()).hexdigest()[:20], text)
        for private in ("Anonymous", self.t.c.key, self.t.pack.path, "已入库", "http://"):
            self.assertNotIn(private, json.dumps(expected, ensure_ascii=False))
        self.assertEqual(original, path.read_bytes())
        self.h.storage.list_files.assert_not_called()
        self.h.records.get_by_src.assert_not_called()
        self.h.records.get_by_media_identity.assert_not_called()
        self.t.dispatch.assert_called_once()
        self.t.c.notify.assert_not_called()

    def test_missing_empty_and_old_counters_do_not_imply_success(self):
        self.t.package()
        empty = [r.get("text") for r in walk(self.h.plugin.get_page())]
        self.assertIn("暂无任务", empty)
        self.assertIn("暂无整理历史", empty)
        self.assertFalse((self.h.plugin.get_data_path() / "organize.sqlite3").exists())
        row = dict(kind="movie", tmdb_id="995926", mode="observe", state="unknown",
                   trace_id="row-"+"0"*20, reason="no_proof", attempts=None, accepted=None)
        labels = [r.get("text") for r in walk(detail({"active":[row],"history":[]}))]
        self.assertIn("电影 · TMDB 995926", labels)
        self.assertIn("结果未知", labels)
        self.assertIn("未记录", labels)
        self.assertNotIn("MP 整理中", labels)
        self.assertNotIn("MP 已受理", labels)
