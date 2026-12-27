"""不依赖本机语言包的 OCR 渲染、结果处理和失败恢复回归。"""

import io
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from PIL import Image

from core import ocr


class OCRTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / "扫描 练习.pdf"
        with Image.new("RGB", (200, 200), "white") as white, Image.new("RGB", (1400, 700), "black") as dark:
            white.save(self.path, save_all=True, append_images=[dark], resolution=72)

    def test_selected_page_dimension_limit_temporary_image_and_chinese_word_spaces(self):
        rendered = []

        def engine(*args):
            self.assertEqual(args[:-1], ("-Language", "zh-Hans-CN", "-ImagePath"))
            rendered.append(args[-1])
            with Image.open(args[-1]) as image:
                self.assertEqual(image.size, (3000, 1500))
                self.assertEqual(image.getpixel((120, 50)), (0, 0, 0))
            return "问 ： 中 国 的 首 都 是 哪 里 ？\r\n答 ： 北 京\r\nNew York 10 km\r\n"

        before = self.path.read_bytes()
        with patch.object(ocr, "_windows", engine):
            actual = ocr.recognize_page(self.path, 2, "zh-Hans-CN")
        self.assertEqual(actual, "问：中国的首都是哪里？\n答：北京\nNew York 10 km")
        self.assertEqual(self.path.read_bytes(), before)
        self.assertFalse(rendered[0].parent.exists())

    def test_bad_page_or_unreadable_pdf_never_calls_recognizer(self):
        bad = self.root / "秘密文件.pdf"
        bad.write_bytes(b"not a PDF")
        with patch.object(ocr, "_windows") as engine:
            for path, number, lang in [(self.path, 0, "zh"), (self.path, True, "en-US"),
                                       (self.path, 2, ""), (self.path, 3, "en-US"),
                                       (self.path, 2, "not a tag"), (bad, 1, "zh-Hans-CN")]:
                with self.assertRaises(ocr.OCRError) as caught:
                    ocr.recognize_page(path, number, lang)
                self.assertNotIn("秘密", str(caught.exception))
            engine.assert_not_called()

    def test_recognizer_error_and_empty_result_cleanup(self):
        for result in [" \r\n", ocr.OCRError("识别超时")]:
            with patch.object(ocr, "_windows", side_effect=[result]) as engine:
                with self.assertRaises(ocr.OCRError):
                    ocr.recognize_page(self.path, 1, "en-US")
                self.assertFalse(engine.call_args.args[-1].parent.exists())

    def test_languages_are_local_and_missing_components_are_actionable(self):
        with patch.object(ocr, "_windows", return_value="en-US\r\nzh-Hans-CN\r\n"):
            self.assertEqual(ocr.languages(), ["en-US", "zh-Hans-CN"])
        with patch.object(ocr, "_windows", return_value=""):
            with self.assertRaisesRegex(ocr.OCRError, "手动补录"):
                ocr.languages()

    def test_cli_never_overwrites_existing_file_or_prints_recognized_content(self):
        target = self.root / "校对稿.txt"
        argv = ["core.ocr", str(self.path), "1", "--language", "en-US", "-o", str(target)]
        log = io.StringIO()
        with patch.object(sys, "argv", argv), redirect_stdout(log), redirect_stderr(log), \
                patch.object(ocr, "_windows", return_value="Q: Hidden? A: Private") as engine:
            self.assertEqual(ocr.main(), 0)
            self.assertEqual(target.read_text(encoding="utf8"), "Q: Hidden? A: Private\n")
            target.write_text("手动订正", encoding="utf8")
            with self.assertRaises(SystemExit) as caught:
                ocr.main()
            self.assertNotEqual(caught.exception.code, 0)
            self.assertEqual(engine.call_count, 1)
        self.assertIn("已存在", log.getvalue())
        self.assertNotIn("Hidden", log.getvalue())
        self.assertNotIn("Private", log.getvalue())
        self.assertEqual(target.read_text(encoding="utf8"), "手动订正")
