"""从真实示例 PDF 验证网页上传、结果统计和下载文件。"""

import csv
import io
import json
import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from zipfile import ZipFile

from web.app import app


DEMO = Path(__file__).resolve().parents[1] / "examples" / "demo_ai_textbook.pdf"


class WebExportTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.uploads = self.root / "uploads"
        config = patch.dict(app.config, TESTING=True, UPLOAD_FOLDER=self.uploads,
                            OUTPUT_FOLDER=self.root / "output")
        config.start()
        self.addCleanup(config.stop)
        self.client = app.test_client()

    def upload(self, content=None, **options):
        pdf = DEMO.read_bytes() if content is None else content
        data = {"file": (io.BytesIO(pdf), "示例.PDF"), "card_limit": "", **options}
        response = self.client.post("/upload", data=data)
        self.assertFalse(any(self.uploads.glob("*")))
        return response

    def download(self, result, name):
        with self.client.get(result["download_urls"][name]) as response:
            self.assertEqual(response.status_code, 200)
            self.assertIn("attachment", response.headers["Content-Disposition"])
            return response.get_data()

    def check_deck(self, result, deck_name):
        with ZipFile(io.BytesIO(self.download(result, "apkg"))) as archive:
            db = archive.extract("collection.anki2", self.root)
        with closing(sqlite3.connect(db)) as conn:
            decks = json.loads(conn.execute("SELECT decks FROM col").fetchone()[0])
            self.assertIn(deck_name, [deck["name"] for deck in decks.values()])
            for table in ("notes", "cards"):
                count = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                self.assertEqual(count, result["stats"][table + "_generated"])

    def test_blank_limit_exports_all_notes_without_reverse_cards(self):
        result = self.upload().get_json()
        self.assertGreater(result["stats"]["notes_generated"], 6)
        self.assertEqual(result["stats"]["notes_generated"], result["stats"]["cards_generated"])
        self.assertFalse(any(note["bidirectional"] for note in result["preview"]))
        self.check_deck(result, "学习卡片")

    def test_reverse_applies_only_to_anki_basic_notes_and_preserves_deck_name(self):
        result = self.upload(card_limit="6", format="all", bidirectional="true",
                             deck_name="课本/物理").get_json()
        self.assertEqual(result["stats"]["notes_generated"], 6)
        self.assertEqual(result["stats"]["cards_generated"], 10)
        for note in result["preview"]:
            self.assertEqual(note["bidirectional"], note["type"] != "cloze")
        self.check_deck(result, "课本/物理")
        records = json.loads(self.download(result, "flashcards"))
        csv_data = self.download(result, "quizlet").decode("utf-8-sig")
        self.assertEqual(len(records), 6)
        self.assertEqual(list(csv.reader(io.StringIO(csv_data)))[1:],
                         [[item["front"], item["back"]] for item in records])

    def test_cloze_and_csv_do_not_enable_reverse(self):
        for opts in ({"card_types": "cloze"}, {"format": "quizlet"}):
            with self.subTest(opts=opts):
                result = self.upload(card_limit="3", bidirectional="on", **opts).get_json()
                self.assertEqual(result["stats"]["cards_generated"], 3)
                self.assertFalse(any(note["bidirectional"] for note in result["preview"]))

    def test_numbered_clozes_are_single_notes_with_masked_previews(self):
        marked = "元素包括{{c2::甲}}、{{c2::乙}}和{{c3::丙::提示}}"
        long_answer = "不可提前显示" * 25
        text = "\n".join(["行星的优点是适合反复观测", marked, marked,
                          "{{c1::春}}与{{c3::秋}}", "起点{{c1::" + long_answer + "}}终点"])
        with patch("pdfplumber.page.Page.extract_text", return_value=text):
            result = self.upload(card_types="qa,cloze", format="all", bidirectional="on").get_json()
            limited = self.upload(card_types="qa,cloze", card_limit="3", bidirectional="on").get_json()
        self.assertEqual((result["stats"]["notes_generated"], result["stats"]["cards_generated"]), (5, 8))
        self.assertEqual((limited["stats"]["notes_generated"], limited["stats"]["cards_generated"]), (3, 5))
        self.check_deck(result, "学习卡片")
        self.check_deck(limited, "学习卡片")
        preview = result["preview"]
        self.assertEqual([item["card_count"] for item in preview], [2, 1, 2, 2, 1])
        self.assertEqual(preview[2]["front"], "元素包括［…］、［…］和［…］")
        self.assertEqual(preview[-1]["front"], "起点［…］终点")
        for secret in ("{{c", "甲", "乙", "丙", "提示", "不可提前显示"):
            self.assertNotIn(secret, str(preview))
        records = json.loads(self.download(result, "flashcards"))
        self.assertEqual(len(records), 5)
        self.assertEqual(records[2]["front"], preview[2]["front"])
        self.assertEqual(records[2]["back"], "元素包括甲、乙和丙")
        csv_data = self.download(result, "quizlet").decode("utf-8-sig")
        self.assertEqual(list(csv.reader(io.StringIO(csv_data)))[1:],
                         [[item["front"], item["back"]] for item in records])

    def test_bad_uploads_return_actionable_errors_without_leaving_files(self):
        for opts in ({"card_types": ""}, {"card_limit": "-1"}, {"card_limit": "x"},
                     {"format": "unknown"}):
            with self.subTest(opts=opts):
                self.assertEqual(self.upload(**opts).status_code, 400)
        self.assertEqual(self.upload(content=b"not a PDF").status_code, 422)
        self.assertFalse((self.root / "output").exists())
