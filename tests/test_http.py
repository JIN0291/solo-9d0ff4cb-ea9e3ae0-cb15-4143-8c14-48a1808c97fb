"""Flask 路由自测：页面、一次两批 multipart 提交、并发 POST、轮询、样张下载、错误码。"""

from __future__ import annotations

import io
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from app.server import create_app
from tests.fixtures import build_fixtures


class HttpTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.manifest = build_fixtures(root / "fixtures")
        self.app = create_app(data_dir=root / "data", stations=2)

    def tearDown(self) -> None:
        self.app.extensions["job_manager"].shutdown()
        self._tmp.cleanup()

    def _wait_job(self, job_id: str, timeout: float = 120) -> dict:
        client = self.app.test_client()
        deadline = time.time() + timeout
        while time.time() < deadline:
            resp = client.get(f"/api/jobs/{job_id}")
            self.assertEqual(resp.status_code, 200)
            job = resp.get_json()
            if job["status"] in ("done", "failed"):
                return job
            time.sleep(0.2)
        raise AssertionError(f"job {job_id} 超时未结束")

    def test_index_and_health(self) -> None:
        client = self.app.test_client()
        resp = client.get("/")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("扫描册页".encode("utf-8"), resp.data)
        self.assertIn(b"/static/app.js", resp.data)

        js = client.get("/static/app.js")
        self.assertEqual(js.status_code, 200)
        self.assertIn(b"/api/batches", js.data)
        js.close()

        css = client.get("/static/styles.css")
        self.assertEqual(css.status_code, 200)
        css.close()

        health = client.get("/api/health").get_json()
        self.assertTrue(health["ok"])
        self.assertEqual(health["stations"], 2)

    def test_submit_two_batches_in_one_request_poll_and_download(self) -> None:
        client = self.app.test_client()
        with open(self.manifest["batch_a"], "rb") as fa, \
                open(self.manifest["batch_b"], "rb") as fb:
            resp = client.post(
                "/api/batches",
                data={
                    "batch_a": (fa, "batch_a.zip"),
                    "batch_b": (fb, "batch_b.zip"),
                },
                content_type="multipart/form-data",
            )
        self.assertEqual(resp.status_code, 201, resp.data)
        slots = resp.get_json()["jobs"]
        self.assertIsNotNone(slots["a"])
        self.assertIsNotNone(slots["b"])
        self.assertEqual(slots["a"]["name"], "batch_a.zip")

        for slot in ("a", "b"):
            job = self._wait_job(slots[slot]["id"])
            self.assertEqual(job["status"], "done",
                             msg=f"{slot}: {job.get('error')} / {job['events']}")
            self.assertEqual(job["pages_failed"], 0)

            sheet = client.get(f"/api/jobs/{job['id']}/sheet?dl=1")
            self.assertEqual(sheet.status_code, 200)
            self.assertEqual(sheet.mimetype, "image/png")
            self.assertTrue(sheet.data.startswith(b"\x89PNG\r\n\x1a\n"))
            disposition = sheet.headers.get("Content-Disposition", "")
            self.assertIn("attachment", disposition)
            self.assertIn(".png", disposition)
            sheet.close()

            preview = client.get(f"/api/jobs/{job['id']}/sheet")
            self.assertEqual(preview.status_code, 200)
            self.assertEqual(preview.mimetype, "image/png")
            preview.close()

        listing = client.get("/api/jobs").get_json()["jobs"]
        self.assertGreaterEqual(len(listing), 2)

        missing = client.get("/api/jobs/nope/sheet")
        self.assertEqual(missing.status_code, 404)
        self.assertEqual(client.get("/api/jobs/nope").status_code, 404)

    def test_two_concurrent_posts_failure_isolation_over_http(self) -> None:
        outcomes: dict[str, dict] = {}
        errors: list[Exception] = []

        def post(slot_field: str, slot_key: str, fixture_key: str, tag: str) -> None:
            try:
                client = self.app.test_client()
                with open(self.manifest[fixture_key], "rb") as fh:
                    resp = client.post(
                        "/api/batches",
                        data={slot_field: (fh, Path(self.manifest[fixture_key]).name)},
                        content_type="multipart/form-data",
                    )
                outcomes[tag] = resp.get_json()["jobs"][slot_key]
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        t_bad = threading.Thread(
            target=post, args=("batch_a", "a", "batch_bad", "bad"))
        t_good = threading.Thread(
            target=post, args=("batch_b", "b", "batch_a", "good"))
        t_bad.start()
        t_good.start()
        t_bad.join(timeout=30)
        t_good.join(timeout=30)
        self.assertFalse(errors, errors)

        bad_job = self._wait_job(outcomes["bad"]["id"])
        good_job = self._wait_job(outcomes["good"]["id"])

        self.assertEqual(bad_job["status"], "failed")
        self.assertEqual(bad_job["failed_pages"][0]["volume"], "坏册")
        self.assertEqual(bad_job["failed_pages"][0]["page"], "broken.png")

        self.assertEqual(good_job["status"], "done", good_job.get("error"))

        client = self.app.test_client()
        bad_sheet = client.get(f"/api/jobs/{bad_job['id']}/sheet")
        self.assertEqual(bad_sheet.status_code, 409)
        bad_sheet.close()
        good_sheet = client.get(f"/api/jobs/{good_job['id']}/sheet")
        self.assertEqual(good_sheet.status_code, 200)
        good_sheet.close()

    def test_submission_validation(self) -> None:
        client = self.app.test_client()
        resp = client.post("/api/batches", data={}, content_type="multipart/form-data")
        self.assertEqual(resp.status_code, 400)
        self.assertIn("至少选择", resp.get_json()["error"])

        resp = client.post(
            "/api/batches",
            data={"batch_a": (io.BytesIO(b"hello"), "notes.txt")},
            content_type="multipart/form-data",
        )
        self.assertEqual(resp.status_code, 400)

    def test_invalid_zip_upload_is_reported_through_polling(self) -> None:
        client = self.app.test_client()
        with open(self.manifest["notazip"], "rb") as fh:
            resp = client.post(
                "/api/batches",
                data={"batch_a": (fh, "notazip.zip")},
                content_type="multipart/form-data",
            )
        self.assertEqual(resp.status_code, 201)
        job = self._wait_job(resp.get_json()["jobs"]["a"]["id"])
        self.assertEqual(job["status"], "failed")
        self.assertIn("ZIP", job["error"])

    # -- 原子受理：任一槽位不合格则整单不留痕 --------------------------------

    def test_bad_extension_in_slot_b_rejects_whole_submission(self) -> None:
        """B 槽选了 .txt：整单 400，A 槽不得登记、不得占工位、不得留目录。"""
        client = self.app.test_client()
        data_dir = Path(self.app.extensions["job_manager"].data_dir)
        with open(self.manifest["batch_a"], "rb") as fa:
            resp = client.post(
                "/api/batches",
                data={
                    "batch_a": (fa, "batch_a.zip"),
                    "batch_b": (io.BytesIO(b"plain text"), "notes.txt"),
                },
                content_type="multipart/form-data",
            )
        self.assertEqual(resp.status_code, 400, resp.data)
        payload = resp.get_json()
        self.assertEqual(payload["slot"], "b")
        self.assertIn("批次B", payload["error"])
        self.assertIn(".zip", payload["error"])

        # 批次列表里不应有任何这次提交的记录。
        listing = client.get("/api/jobs").get_json()["jobs"]
        self.assertEqual(listing, [])
        # 暂存目录也应被清理干净。
        self.assertEqual(list(data_dir.glob("*")), [])

        # 只交 A 槽仍可正常受理，证明拒绝没有污染后续提交。
        with open(self.manifest["batch_a"], "rb") as fa:
            resp2 = client.post(
                "/api/batches",
                data={"batch_a": (fa, "batch_a.zip")},
                content_type="multipart/form-data",
            )
        self.assertEqual(resp2.status_code, 201, resp2.data)
        job = self._wait_job(resp2.get_json()["jobs"]["a"]["id"])
        self.assertEqual(job["status"], "done", job.get("error"))

    def test_slot_b_write_failure_rolls_back_slot_a(self) -> None:
        """B 槽写盘失败：整单 500 并指出槽位/原因，A 槽暂存一并清理，无批次记录。"""
        client = self.app.test_client()
        manager = self.app.extensions["job_manager"]
        data_dir = Path(manager.data_dir)
        original_stream_upload = manager.stream_upload

        def failing_stream_upload(upload, job, chunk_size=1024 * 1024):
            if job.slot == "b":
                raise OSError("模拟磁盘写入失败 (no space left)")
            return original_stream_upload(upload, job, chunk_size)

        with patch.object(manager, "stream_upload", side_effect=failing_stream_upload):
            with open(self.manifest["batch_a"], "rb") as fa, \
                    open(self.manifest["batch_b"], "rb") as fb:
                resp = client.post(
                    "/api/batches",
                    data={
                        "batch_a": (fa, "batch_a.zip"),
                        "batch_b": (fb, "batch_b.zip"),
                    },
                    content_type="multipart/form-data",
                )

        self.assertEqual(resp.status_code, 500, resp.data)
        payload = resp.get_json()
        self.assertEqual(payload["slot"], "b")
        self.assertEqual(payload["reason"], "write_failed")
        self.assertIn("批次B", payload["error"])
        self.assertIn("写盘失败", payload["error"])

        self.assertEqual(client.get("/api/jobs").get_json()["jobs"], [])
        self.assertEqual(list(data_dir.glob("*")), [])
        # 没有任何编排线程被启动，工位保持空闲。
        self.assertEqual(manager.pool.active_count(), 0)

    def test_write_failure_keeps_already_accepted_batches_running(self) -> None:
        """新提交写盘失败不得影响此前已受理、正在工位上跑的批次。"""
        client = self.app.test_client()
        manager = self.app.extensions["job_manager"]

        # 先正常受理一个批次并让它跑起来。
        with open(self.manifest["batch_a"], "rb") as fa:
            resp = client.post(
                "/api/batches",
                data={"batch_a": (fa, "batch_a.zip")},
                content_type="multipart/form-data",
            )
        self.assertEqual(resp.status_code, 201)
        running_id = resp.get_json()["jobs"]["a"]["id"]

        original_stream_upload = manager.stream_upload

        def failing_stream_upload(upload, job, chunk_size=1024 * 1024):
            if job.slot == "b":
                raise OSError("模拟磁盘写入失败")
            return original_stream_upload(upload, job, chunk_size)

        with patch.object(manager, "stream_upload", side_effect=failing_stream_upload):
            with open(self.manifest["batch_b"], "rb") as fb:
                bad = client.post(
                    "/api/batches",
                    data={"batch_b": (fb, "batch_b.zip")},
                    content_type="multipart/form-data",
                )
        self.assertEqual(bad.status_code, 500)

        # 早先受理的批次照常跑完；失败的提交没有留下第二条记录。
        running = self._wait_job(running_id)
        self.assertEqual(running["status"], "done", running.get("error"))
        listing = client.get("/api/jobs").get_json()["jobs"]
        self.assertEqual(len(listing), 1)
        self.assertEqual(listing[0]["id"], running_id)

    def test_staging_does_not_block_other_requests(self) -> None:
        """大包暂存期间不持全局锁：别的请求能轮询、也能成功提交别的批次。"""
        client = self.app.test_client()
        manager = self.app.extensions["job_manager"]
        entered = threading.Event()
        release = threading.Event()

        original_stream_upload = manager.stream_upload

        def gated_stream_upload(upload, job, chunk_size=1024 * 1024):
            if job.slot == "a":
                entered.set()
                if not release.wait(timeout=10):
                    raise TimeoutError("gate 未释放")
            return original_stream_upload(upload, job, chunk_size)

        with patch.object(manager, "stream_upload", side_effect=gated_stream_upload):
            holder = threading.Thread(
                target=lambda: client.post(
                    "/api/batches",
                    data={"batch_a": (io.BytesIO(b"x" * 4096), "big.zip")},
                    content_type="multipart/form-data",
                ),
                daemon=True,
            )
            holder.start()
            self.assertTrue(entered.wait(timeout=5), "暂存线程应已进入写盘阶段")

            # 暂存挂起期间：轮询立即可用，且看不到未受理的暂存批次。
            listing = client.get("/api/jobs").get_json()["jobs"]
            self.assertEqual(listing, [])
            health = client.get("/api/health").get_json()
            self.assertTrue(health["ok"])

            # 另一请求并发提交 B 槽并成功受理、跑完。
            with open(self.manifest["batch_b"], "rb") as fb:
                other = client.post(
                    "/api/batches",
                    data={"batch_b": (fb, "batch_b.zip")},
                    content_type="multipart/form-data",
                )
            self.assertEqual(other.status_code, 201, other.data)
            other_job = self._wait_job(other.get_json()["jobs"]["b"]["id"])
            self.assertEqual(other_job["status"], "done", other_job.get("error"))

            release.set()
            holder.join(timeout=15)
            self.assertFalse(holder.is_alive())

        # 暂存放行后 A 槽也受理成功，两批最终都在列表里。
        deadline = time.time() + 30
        while time.time() < deadline:
            ids = {j["id"] for j in client.get("/api/jobs").get_json()["jobs"]}
            if len(ids) == 2:
                break
            time.sleep(0.2)
        ids = {j["id"] for j in client.get("/api/jobs").get_json()["jobs"]}
        self.assertEqual(len(ids), 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
