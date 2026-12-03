from contextlib import closing
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
import json
import sqlite3
import zipfile

from favorite_transfer import FORMAT, ZIP_SIGNATURE, export_transfer, merge_transfer, preview_transfer, snapshot_parts
from favorites import FavoriteStore


class FavoriteTransferArchiveTests(TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.catalog = root / "catalog.sqlite3"
        with closing(sqlite3.connect(self.catalog)) as db:
            db.execute("CREATE TABLE gallery(gid INTEGER PRIMARY KEY)")
            db.executemany("INSERT INTO gallery VALUES(?)", ((gid,) for gid in range(1, 13)))
            db.commit()
        self.source = FavoriteStore(root / "source.sqlite3")
        self.receiver = FavoriteStore(root / "receiver.sqlite3")

    def test_archive_checks_every_part_before_applying_the_combined_rules(self):
        with self.source.connection() as db:
            db.executemany("INSERT INTO favorites(gid,favorite_count,checked_at,source) VALUES(?,10,100,'e-hentai.org')",
                           ((gid,) for gid in range(1, 13)))
            db.executemany("INSERT INTO collection_failures VALUES(?,'abcdef1234','e-hentai.org',?,'Network timeout',3,0)",
                           [(1, 90), (12, 200), (20, 210)])
        with patch("favorite_transfer.MAX_JSON_EXPORT_BYTES", 512), patch("favorite_transfer.MAX_PART_BYTES", 512):
            raw, count, info = export_transfer(self.source.path)
            self.assertTrue(raw.startswith(ZIP_SIGNATURE))
            self.assertEqual(count, 12)
            self.assertEqual(info["failure_count"], 3)
            self.assertEqual(info["newest_failed_at"], 210)
            with zipfile.ZipFile(BytesIO(raw)) as archive:
                self.assertGreater(len(archive.infolist()), 2)
                self.assertTrue(all(part.file_size <= 512 for part in archive.infolist()))
            summary, exported_at = preview_transfer(self.receiver.path, self.catalog, raw)
            self.assertEqual(exported_at, info["exported_at"])
            self.assertEqual(summary["added"], 12)
            self.assertEqual(summary["failures"]["added"], 2)
            self.assertEqual(summary["failures"]["kept_newer_success"], 1)
            self.assertEqual(summary["missing_catalog"], 1)
            merged = merge_transfer(self.receiver.path, raw)
        self.assertEqual(merged["failures"], summary["failures"])
        with self.receiver.connection() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM favorites").fetchone()[0], 12)
            self.assertEqual([row[0] for row in db.execute("SELECT gid FROM collection_failures ORDER BY gid")], [12, 20])

    @staticmethod
    def part(gid):
        return json.dumps({"format": FORMAT, "version": 3, "exported_at": "2026-12-03T00:00:00Z",
                           "records": [{"gid": gid, "favorite_count": 10, "checked_at": 100, "source": "e-hentai.org",
                                        "collector_id": "", "collector_name": ""}], "failures": []}).encode("utf-8")

    @staticmethod
    def archive(*members):
        with BytesIO() as output:
            with zipfile.ZipFile(output, "w") as archive:
                for name, part in members:
                    archive.writestr(name, part)
            return output.getvalue()

    def test_malformed_archive_is_rejected_without_partial_merge(self):
        first = ("part-0001.ehfavorites.json", self.part(2))
        valid = self.archive(first, ("part-0002.ehfavorites.json", self.part(3)))
        invalid = {
            "duplicate gid": self.archive(first, ("part-0002.ehfavorites.json", self.part(2))),
            "unordered gid": self.archive(first, ("part-0002.ehfavorites.json", self.part(1))),
            "unexpected member": self.archive(first, ("../unexpected.json", self.part(3))),
            "malformed JSON": self.archive(first, ("part-0002.ehfavorites.json", b"{}")),
            "truncated": valid[:-1],
            "trailing data": valid + b"extra",
            "bad CRC": valid.replace(b'"gid": 3', b'"gid": 4'),
        }
        for reason, raw in invalid.items():
            with self.subTest(reason=reason), self.assertRaises(ValueError):
                merge_transfer(self.receiver.path, raw)
        with self.receiver.connection() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM favorites").fetchone()[0], 0)

    def test_part_size_and_count_limits_are_enforced_before_decompression(self):
        raw = self.archive(("part-0001.ehfavorites.json", self.part(1)), ("part-0002.ehfavorites.json", self.part(2)))
        for limit in ({"MAX_PART_BYTES": 64}, {"MAX_ZIP_PARTS": 1}):
            with self.subTest(limit=limit), patch.multiple("favorite_transfer", **limit), self.assertRaises(ValueError):
                list(snapshot_parts(raw))
