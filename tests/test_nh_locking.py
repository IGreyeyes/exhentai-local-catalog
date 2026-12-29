"""Exercise real SQLite contention on disposable N databases, with an offline source."""
from contextlib import closing
import errno
import json
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch

import nh_api
from nh_catalog import NHIndex, metadata
import nh_collector as collector
from test_nh_collector import page, row, tag_list


class LockTests(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.index = NHIndex(root, None)
        self.addCleanup(self.index.close)
        self.worker = collector.NHCollector(self.index)
        self.addCleanup(self.worker.close)
        self.worker.configure({"interval": 5, "batch": 50})
        self.reader = self.enterContext(closing(sqlite3.connect(self.index.path, check_same_thread=False)))
        self.enterContext(patch.object(collector, "DB_TIMEOUT", 0.04))
        self.enterContext(patch.object(collector, "DB_RETRY_INTERVAL", 0.12))
        self.api = self.enterContext(patch.object(nh_api, "fetch"))
        self.update_requests = []
        self.index.on_change = lambda: self.update_requests.append(self.worker.job["completed"])

    def block_commit(self):
        # A shared lock allows the INSERTs and blocks COMMIT, including an
        # implicit commit when the tag cache leaves its connection context.
        self.reader.execute("BEGIN")
        self.reader.execute("SELECT total FROM info").fetchall()

    def start_history(self, *, tags=False, exclusive=False):
        current = collector.new_job("history", 300, 0, False)
        current.update(completed=299, phase="paused", pages=301)
        self.worker._persist(job=current)

        def fetch(path, *_):
            self.worker.last_request = 0  # Skip network pacing only, keep real lock waits.
            if path.startswith("tags/"):
                self.block_commit()
                return tag_list(range(1, 33))
            number = 300 if "page=300&" in path else 301
            if number == 301 and not tags:
                if exclusive:
                    self.reader.execute("BEGIN EXCLUSIVE")
                else:
                    self.block_commit()
            ids = list(range(1, 33)) if tags and number == 301 else []
            return page(*(row(number*100+i, i, tag_ids=ids) for i in range(100)), pages=301)

        self.api.side_effect = fetch
        self.worker.start()
        return self.waiting("保存排队标签" if tags else "读取" if exclusive else "保存第 301 页")

    def waiting(self, stage):
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            state = self.worker.status()
            job = state["job"]
            if job.get("db_wait_seconds") is not None and stage in job["message"]:
                self.assertTrue(state["busy"])
                self.assertIn("自动重试", job["message"])
                self.assertNotIn("pending", job)
                return state
            if not state["busy"]:
                break
            time.sleep(0.01)
        self.fail((stage, state))

    def ended(self, phase):
        self.worker.thread.join(6)
        state = self.worker.status()
        self.assertFalse(state["busy"], state)
        self.assertEqual(state["job"]["phase"], phase, state)
        self.assertNotIn("db_wait_seconds", state["job"])
        return state["job"]

    def assert_complete(self, requests):
        self.reader.rollback()
        job = self.ended("completed")
        self.assertEqual((job["completed"], job["next_page"], job["scanned"], job["observed"]),
                         (301, 302, 200, 200))
        self.assertEqual(self.api.call_count, requests)
        self.assertEqual(job["requests"], requests)
        self.assertEqual(self.update_requests, [300, 301])
        self.assertIn("恢复", job["recovery"])
        self.assertEqual(job["recovery"], self.worker.status()["job"]["recovery"])
        self.assertEqual(self.reader.execute("SELECT count(*),count(DISTINCT id) FROM favorite_history")
                         .fetchone(), (200, 200))
        saved = collector.read_state(self.reader)["job"]
        self.assertEqual(len(saved["samples"]), 2)
        self.assertNotIn("pending", saved)
        self.assertNotIn("recovery", saved)
        self.assertEqual(metadata(self.index.path), self.index.info)
        self.assertEqual(self.index.info["total"], 200)

    def test_tag_commit_retries_without_fetching_another_list_or_tag_batch(self):
        state = self.start_history(tags=True)
        self.assertIn("标签", state["job"]["message"])
        self.assertEqual(collector.read_state(self.reader)["job"]["next_page"], 302)
        self.assertEqual(self.reader.execute("SELECT count(*) FROM nh_tag_queue").fetchone()[0], 32)
        self.assertEqual(self.reader.execute("SELECT total FROM info").fetchone()[0], 200)
        self.assertEqual(self.reader.execute("SELECT count(*) FROM nh_tags").fetchone()[0], 0)
        self.assert_complete(3)
        self.assertEqual(self.reader.execute("SELECT count(*) FROM nh_tags").fetchone()[0], 32)

    def test_page_commit_retries_the_same_observation_and_counts_once(self):
        state = self.start_history()
        stamp = self.worker.job["pending"]["at"]
        self.assertEqual(state["job"]["completed"], 300)
        self.assertEqual(self.reader.execute("SELECT total FROM info").fetchone()[0], 100)
        self.assertEqual(state["catalog"]["known"], 100)
        self.assert_complete(2)
        self.assertEqual(self.reader.execute("SELECT DISTINCT stamp FROM favorite_history WHERE id>=30100")
                         .fetchall(), [(stamp,)])

    def test_exclusive_lock_does_not_hide_task_or_repeat_received_page(self):
        state = self.start_history(exclusive=True)
        self.assertIn("正忙", state["recent_error"])
        self.assertEqual(state["job"]["next_page"], 301)
        self.assert_complete(2)
        self.assertFalse(self.worker.status()["recent_error"])

    def test_pause_during_lock_saves_pending_page_and_restart_reuses_it(self):
        self.start_history()
        self.assertEqual(self.worker.pause()["job"]["phase"], "pausing")
        self.assertEqual(self.waiting("保存暂停状态")["job"]["phase"], "pausing")
        self.assertRaises(ValueError, self.worker.start)
        self.reader.rollback()
        self.assertIn("已保存进度", self.ended("paused")["message"])
        saved = collector.read_state(self.reader)["job"]
        self.assertEqual((saved["phase"], saved["next_page"], saved["pending"]["page"]), ("paused", 301, 301))
        new_index = NHIndex(self.index.path.parent, None)
        self.addCleanup(new_index.close)
        other = collector.NHCollector(new_index)
        self.addCleanup(other.close)
        other.tick()
        self.assertFalse(other.status()["busy"])
        self.assertEqual(other.status()["job"]["phase"], "paused")
        other.start()
        other.thread.join(6)
        self.assertEqual(other.status()["job"]["phase"], "completed")
        self.assertEqual(other.status()["job"]["reused"], 1)
        self.assertEqual(self.api.call_count, 2)

    def test_timeout_preserves_last_durable_cursor_and_reports_unsaved_state(self):
        with patch.object(collector, "DB_WAIT_LIMIT", 0.6):
            self.start_history()
            job = self.ended("paused")
        self.assertIn("持续被占用", job["message"])
        self.assertIn("未能保存", job["message"])
        self.assertTrue(job["checkpoint_unsaved"])
        self.assertNotIn("已保存进度", job["message"])
        self.assertEqual(self.api.call_count, 2)
        self.reader.rollback()
        saved = collector.read_state(self.reader)["job"]
        self.assertEqual((saved["completed"], saved["next_page"]), (300, 301))
        self.assertEqual(self.reader.execute("SELECT count(*) FROM favorite_history").fetchone()[0], 100)
        self.assertEqual(collector.NHCollector(self.index).status()["job"]["phase"], "paused")
        self.worker.start()
        result = self.ended("completed")
        self.assertEqual(result["next_page"], 302)
        self.assertNotIn("checkpoint_unsaved", result)
        self.assertEqual(self.api.call_count, 2)

    def test_locked_start_never_contacts_source_until_durable(self):
        self.reader.execute("BEGIN IMMEDIATE")
        self.api.return_value = page(row(80, tag_ids=[]))
        self.worker.start("history")
        self.waiting("保存任务起点")
        self.api.assert_not_called()
        self.reader.rollback()
        self.ended("completed")
        self.api.assert_called_once()

    def test_transient_failure_while_opening_library_never_loses_existing_task(self):
        saved = collector.new_job("history", 301, 0, False)
        saved.update(phase="paused", completed=300)
        self.worker._persist(job=saved)
        error = sqlite3.OperationalError("private-path")
        error.sqlite_errorcode = sqlite3.SQLITE_BUSY
        with patch("nh_catalog.metadata", side_effect=error):
            self.index.refresh()
            self.assertIn("占用", self.index.status()["message"])
            self.assertRaisesRegex(ValueError, "占用", self.worker.start, "history")
        self.assertRaisesRegex(ValueError, "继续或结束", self.worker.start, "history")
        self.assertEqual(self.worker.status()["job"]["next_page"], 301)
        self.api.assert_not_called()

    def test_detail_and_cover_do_not_repeat_detail_request(self):
        self.api.return_value = page(row(80, 9, tag_ids=[]))
        self.worker.start("history")
        self.ended("completed")

        def detail(*_):
            self.block_commit()
            return {"id": 80, "upload_date": 1700000000, "num_favorites": 12,
                    "thumbnail": {"path": "/galleries/777/thumb.webp"}}

        self.worker.last_request = 0
        self.api.side_effect = detail
        self.worker.start("dates")
        self.waiting("保存封面地址")
        self.reader.rollback()
        self.ended("completed")
        self.assertEqual(self.api.call_count, 2)
        self.assertEqual(self.reader.execute("SELECT uploaded,favorites FROM nh_details WHERE id=80")
                         .fetchone(), (1700000000, 12))
        self.assertEqual(self.reader.execute("SELECT count(*) FROM nh_covers").fetchone()[0], 1)

    def test_permanent_errors_have_distinct_safe_messages_and_roll_back_immediately(self):
        save = collector.save
        self.api.return_value = page(row(80, tag_ids=[]))
        for code, expected in ((sqlite3.SQLITE_FULL, "空间不足"), (sqlite3.SQLITE_READONLY | 256, "权限"),
                               (sqlite3.SQLITE_CORRUPT, "损坏"), (sqlite3.SQLITE_CANTOPEN, "无法打开"),
                               (sqlite3.SQLITE_IOERR, "读写失败")):
            with self.subTest(code=code):
                attempts = []

                def deny(db, key, value):
                    if key == "job" and value["phase"] == "completed":
                        attempts.append(key)
                        error = sqlite3.OperationalError("private-database-path")
                        error.sqlite_errorcode = code
                        raise error
                    save(db, key, value)

                self.worker.last_request = 0
                with patch.object(collector, "save", side_effect=deny):
                    self.worker.start("history")
                    job = self.ended("failed")
                self.assertEqual(len(attempts), 1)
                self.assertIn(expected, job["message"])
                self.assertNotIn("private-database-path", json.dumps(self.worker.status()))
                self.assertEqual(self.reader.execute("SELECT count(*) FROM works").fetchone()[0], 0)
                self.assertEqual(collector.read_state(self.reader)["job"]["next_page"], 1)
                self.worker.end()
        self.assertIn("空间不足", collector.storage_message(OSError(errno.ENOSPC, "private")))
        self.assertIn("权限", collector.storage_message(PermissionError("private")))
