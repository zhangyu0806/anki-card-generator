"""离线混合 PDF，验证页码诊断和制卡结果。"""

import io
import sys
import unittest
import zlib
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from pdfplumber.page import Page
from pdfplumber.utils.exceptions import PdfminerException

from anki_gen import main
from web.app import app


def synthetic_pdf(pages, image=None):
    """用标准字体和一张灰度图构造可被实际解析的 PDF，不依赖额外制图工具。"""
    def stream(commands, extra=b""):
        return b"<< /Length %d %s >>\nstream\n" % (len(commands), extra) + commands + b"\nendstream"

    kids = b" ".join(b"%d 0 R" % (5 + 2 * i) for i in range(len(pages)))
    width, height, pixels = image or (1, 1, b"\x85")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Count %d /Kids [%s] >>" % (len(pages), kids),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        stream(zlib.compress(pixels), b"/Type /XObject /Subtype /Image /Width %d /Height %d "
               b"/ColorSpace /DeviceGray /BitsPerComponent 8 /Filter /FlateDecode" % (width, height)),
    ]
    for commands in pages:
        objects.append(b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 600 800] "
                       b"/Resources << /Font << /F 3 0 R >> /XObject << /Im 4 0 R >> >> /Contents %d 0 R >>"
                       % (len(objects) + 2))
        objects.append(stream(commands))
    doc = bytearray(b"%PDF-1.4\n")
    offsets = []
    for n, obj in enumerate(objects, 1):
        offsets.append(len(doc))
        doc.extend(b"%d 0 obj\n" % n + obj + b"\nendobj\n")
    start = len(doc)
    doc.extend(b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1))
    doc.extend(b"".join(b"%010d 00000 n \n" % offset for offset in offsets))
    doc.extend(b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, start))
    return bytes(doc)


QA = b"BT /F 16 Tf 20 500 Td (Q: Capital of Italy? A: Rome) Tj ET"
SCAN = b"q 600 0 0 800 0 0 cm /Im Do Q "
FOOTER = b"BT /F 12 Tf 310 8 Td (Page 2) Tj ET"

LOGO = b"q 40 0 0 40 0 0 cm /Im Do Q "
BROKEN = b"BT /F 12 Tf 20 200 Td (ERROR) Tj ET"


def fail_marked_pages():
    read = Page.extract_text

    def extract(page):
        text = read(page)
        if text == "ERROR":
            raise PdfminerException(ValueError("内部错误，不能显示"))
        return text

    return patch.object(Page, "extract_text", extract)


class MixedPDFTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        config = patch.dict(app.config, TESTING=True, UPLOAD_FOLDER=self.root / "uploads",
                            OUTPUT_FOLDER=self.root / "output")
        config.start()
        self.addCleanup(config.stop)
        self.client = app.test_client()

    def upload(self, commands, **form):
        data = {"file": (io.BytesIO(synthetic_pdf(commands)), "讲义.pdf"), "all_issues": "1", **form}
        response = self.client.post("/upload", data=data)
        self.assertFalse(list((self.root / "uploads").iterdir()))
        return response

    def test_scans_with_page_numbers_and_visible_questions_are_counted_separately(self):
        pages = [QA, SCAN + FOOTER, SCAN, b"", LOGO + FOOTER, SCAN + QA, b"20 50 10 10 re f"]
        data = self.upload(pages).get_json()
        row, = data["stats"]["files"]
        self.assertEqual(row["page_issues"], {"images": [3], "blank": [4], "sparse": [2, 6], "other": [7]})
        self.assertEqual((row["notes_generated"], row["duplicate_notes"]), (1, 1))
        self.assertEqual(data["preview"][0]["source"], "第1页")
        self.assertIn("第 2、6 页，大图", data["issue_report"])
        self.assertNotIn("Rome", str(data))
        selected = self.upload(pages, pages="5-6").get_json()
        self.assertEqual(selected["stats"]["files"][0]["page_issues"], {"sparse": [6]})
        self.assertEqual(selected["preview"][0]["source"], "第6页")
        self.assertNotIn("第 2", selected["issue_report"])

    def test_short_summary_and_complete_report_when_no_page_generated_cards(self):
        result = self.upload([SCAN + FOOTER] * 7 + [LOGO + FOOTER])
        self.assertEqual(result.status_code, 422)
        data = result.get_json()
        self.assertIn("第 1、2、3、4、5 页等 7 页", data["error"])
        self.assertIn("第 1、2、3、4、5、6、7 页，大图", data["issue_report"])
        self.assertNotIn("Page 2", str(data))
        self.assertFalse((self.root / "output").exists())

    def test_bad_pages_require_explicit_selection_and_do_not_shift_later_pages(self):
        pages = [BROKEN, BROKEN, QA, BROKEN, QA, QA]
        with fail_marked_pages():
            response = self.upload(pages)
            self.assertEqual(response.status_code, 422)
            data = response.get_json()
            self.assertIn("第 1-2,4 页提取文字失败", data["error"])
            self.assertNotIn("内部错误", str(data))
            self.assertEqual(data["page_retry"], {"pages": "3,5-6", "previous": False})
            failed = self.upload(pages, pages="1,4").get_json()
            self.assertIn("选中页全部无法读取", failed["error"])
            self.assertNotIn("page_retry", failed)
            self.assertFalse((self.root / "output").exists())
            retried = self.upload(pages, pages=data["page_retry"]["pages"]).get_json()
        self.assertEqual(retried["stats"]["selected_pages"], 3)
        self.assertEqual(retried["preview"][0]["source"], "第3页")
        self.assertEqual(retried["stats"]["files"][0]["duplicate_notes"], 2)

    def test_retry_preserves_other_ranges_and_separates_current_from_reference_files(self):
        for previous in (True, False):
            docs = [(io.BytesIO(synthetic_pdf([QA, QA])), "同名.pdf"),
                    (io.BytesIO(b"Q: Number? A: One"), "表.txt"),
                    (io.BytesIO(synthetic_pdf([BROKEN, QA, BROKEN, QA])), "同名.pdf")]
            options = {"previous_pdf": docs, "previous_pages": "2|2-4", "text": "问：新题？答：甲"} if previous else {
                "file": docs, "pages": "2|2-4"}
            with fail_marked_pages():
                result = self.client.post("/upload", data=options)
            self.assertEqual(result.status_code, 422)
            data = result.get_json()
            self.assertIn("第 3 份材料", data["error"])
            self.assertIn("第 3 页提取文字失败", data["error"])
            self.assertEqual(data["page_retry"], {"pages": "2|2,4", "previous": previous})
            self.assertFalse(list((self.root / "uploads").iterdir()))

    def test_cli_prints_matching_retry_argument_and_never_exports_incomplete_batch(self):
        pdf, text = self.root / "混合.pdf", self.root / "其他.txt"
        pdf.write_bytes(synthetic_pdf([QA, BROKEN, QA]))
        text.write_text("问：测试？答：甲", encoding="utf-8")
        for args, flag in [([pdf], "--pages"), ([text, "--previous-file", pdf], "--previous-pages")]:
            output = io.StringIO()
            cmd = ["anki_gen.py", *map(str, args), "--output-dir", str(self.root / "output")]
            with patch.object(sys, "argv", cmd), fail_marked_pages(), redirect_stdout(output):
                self.assertEqual(main(), 1)
            self.assertIn(f'{flag} "1,3"', output.getvalue())
            self.assertNotIn("内部错误", output.getvalue())
            self.assertFalse((self.root / "output").exists())
