"""命令行单份 PDF 与多份合并导出的回归测试。"""

import io
import json
import sqlite3
import sys
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from zipfile import ZipFile

from anki_gen import main


DEMO = Path(__file__).resolve().parents[1] / "examples" / "demo_ai_textbook.pdf"


class CliBatchTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.output = self.root / "output"

    def run_cli(self, *args):
        argv = ["anki_gen.py", *map(str, args), "--output-dir", str(self.output)]
        buf = io.StringIO()
        with patch.object(sys, "argv", argv), redirect_stdout(buf), redirect_stderr(buf):
            try:
                status = main()
            except SystemExit as exc:
                status = exc.code
        return status, buf.getvalue()

    def test_single_pdf_defaults_to_its_stem_and_counts_reverse_cards(self):
        status, output = self.run_cli(DEMO, "--limit", 6, "--bidirectional")
        self.assertEqual(status, 0, output)
        self.assertIn("生成笔记 6 条", output)
        self.assertIn("Anki 卡片 10 张", output)
        [package] = self.output.glob("*.apkg")
        with ZipFile(package) as archive:
            db = archive.extract("collection.anki2", self.root)
        with closing(sqlite3.connect(db)) as conn:
            decks = json.loads(conn.execute("SELECT decks FROM col").fetchone()[0])
            self.assertIn(DEMO.stem, [deck["name"] for deck in decks.values()])
            self.assertEqual(conn.execute("SELECT count(*) FROM cards").fetchone()[0], 10)

    def test_batch_deduplicates_before_global_limit_and_masks_preview(self):
        second = self.root / "第二 份.pdf"
        second.write_bytes(DEMO.read_bytes())
        marked = "首题{{c1::隐藏甲}}与{{c3::隐藏乙}}"

        def extract_text(page):
            if page.page_number != 1:
                return ""
            if Path(page.pdf.stream.name) == DEMO:
                return marked
            return marked + "\n第二题{{c1::隐藏丙}}\n第三题{{c1::隐藏丁}}"

        with patch("pdfplumber.page.Page.extract_text", extract_text):
            status, output = self.run_cli(DEMO, second, "--limit", 2, "--format", "all")
        self.assertEqual(status, 0, output)
        self.assertIn("收录 1 条，跳过重复 1 条，超出上限 1 条", output)
        self.assertIn("Anki 卡片 3 张", output)
        self.assertIn("首题［…］与［…］", output)
        self.assertNotIn("隐藏", output)
        [path] = self.output.glob("*.json")
        notes = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual([item["back"] for item in notes], ["首题隐藏甲与隐藏乙", "第二题隐藏丙"])

    def test_previous_pdfs_reuse_only_unchanged_notes_after_repagination(self):
        first, second, latest = [self.root / name for name in ("旧版上.pdf", "旧版下.pdf", "新版.pdf")]
        cloze = "四季包括{{c1::春}}和{{c2::夏}}"
        pages = {
            first: {1: "问：首题？答：甲\n问：已删除？答：旧版独有"},
            second: {2: cloze + "\n问：修订题？答：旧答案"},
            latest: {5: "问：修订题？答：新答案\n" + cloze + "\n问：首题？答：甲"},
        }
        for path in pages:
            path.write_bytes(DEMO.read_bytes())

        def extract_text(page):
            return pages[Path(page.pdf.stream.name)].get(page.page_number, "")

        def export_notes(folder, *args):
            self.output = self.root / folder
            status, output = self.run_cli(*args)
            self.assertEqual(status, 0, output)
            [package] = self.output.glob("*.apkg")
            with ZipFile(package) as archive:
                db = archive.extract("collection.anki2", self.output)
            with closing(sqlite3.connect(db)) as conn:
                rows = conn.execute("SELECT guid, flds FROM notes").fetchall()
            notes = {}
            for guid, fields in rows:
                front, back, _, source = fields.split("\x1f")
                self.assertNotIn(front, notes)
                notes[front] = guid, back, source
            return notes

        with patch("pdfplumber.page.Page.extract_text", extract_text):
            old = export_notes("before", first, second)
            new = export_notes("after", latest, "--previous-pdf", first, "--previous-pdf", second)
        self.assertEqual(set(old), {"首题？", "已删除？", "修订题？", cloze})
        self.assertEqual(set(new), {"首题？", "修订题？", cloze})
        for front in ("首题？", cloze):
            self.assertEqual(new[front][0], old[front][0])
        self.assertNotEqual(new["修订题？"][0], old["修订题？"][0])
        self.assertEqual(new["修订题？"][1], "新答案")
        self.assertEqual({source for _, _, source in new.values()}, {"第5页"})

    def test_previous_pdf_requires_anki_output(self):
        old = self.root / "旧版.pdf"
        old.write_bytes(DEMO.read_bytes())
        for kind in ("quizlet", "flashcards"):
            with self.subTest(kind=kind):
                status, _ = self.run_cli(DEMO, "--previous-pdf", old, "--format", kind)
                self.assertNotEqual(status, 0)
                self.assertFalse(list(self.output.glob("*")))

    def test_invalid_or_empty_batch_never_exports_partial_files(self):
        invalid = self.root / "损坏.pdf"
        invalid.write_bytes(b"not a PDF")
        for args, expected in [((DEMO, invalid), invalid.name), ((DEMO, "--limit", -1), "--limit"),
                               ((DEMO, "--types", "bad"), "--types")]:
            with self.subTest(args=args):
                status, message = self.run_cli(*args)
                self.assertNotEqual(status, 0)
                self.assertIn(expected, message)
        with patch("pdfplumber.page.Page.extract_text", return_value=""):
            status, output = self.run_cli(DEMO, "--limit", 0)
        self.assertNotEqual(status, 0)
        self.assertIn("没有生成笔记", output)
        self.assertFalse(self.output.exists())
