"""不依赖本机语言包的 OCR 渲染、结果处理和失败恢复回归。"""

import io
import json
from contextlib import closing, contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from PIL import Image

from core import ocr, output_files
from core.page_draft import read_draft, write_draft


class OCRTests(unittest.TestCase):
    def test_windows_ocr_file_diagnostics_distinguish_missing_project_and_system_files(self):
        from types import SimpleNamespace
        from web.app import app

        script = self.root / "windows_ocr.ps1"
        shell = self.root / "System32/WindowsPowerShell/v1.0/powershell.exe"
        fake = SimpleNamespace(name="nt", environ={"SystemRoot": str(self.root)})
        with patch.object(ocr, "os", fake), patch.object(ocr, "_WINDOWS_SCRIPT", script), \
                patch.object(ocr.subprocess, "run") as run, app.test_client() as client:
            for content in (None, b"  \r\n", b"\xff", b"\x00invalid"):
                if content is not None:
                    script.write_bytes(content)
                response = client.get("/ocr/languages")
                self.assertEqual(response.status_code, 422)
                message = response.get_json()["error"]
                self.assertIn("core/windows_ocr.ps1", message)
                self.assertIn("手动补录", message)
                self.assertNotIn(str(self.root), message)
            script.write_text("# placeholder", encoding="utf8")
            with self.assertRaisesRegex(ocr.OCRError, "Windows PowerShell"):
                ocr.languages()
            shell.parent.mkdir(parents=True)
            shell.touch()
            self.assertEqual(ocr.check_windows_files(), (shell, script))
            run.assert_not_called()

    def test_chinese_ocr_language_reminder_omits_source_and_short_or_mixed_content(self):
        english = "Q: Capital 0f Germany? A: BerIin\nQ: Capital of Finland? A: Helsinki"
        mixed = english + "\n问：日本的首都是哪个城市？答：东京"
        for lang, text, needed in [("zh-Hans-CN", english, True), ("zh-Hant-TW", english, True),
                                   ("en-US", english, False), (None, english, False), ("zh-Hans-CN", mixed, False),
                                   ("zh-Hans-CN", "Q: Resistance? A: 15 kΩ", False)]:
            with self.subTest(lang=lang, text=text), redirect_stdout(io.StringIO()) as log:
                ocr._report_issues(5, text, lang)
                self.assertEqual("使用中文识别" in log.getvalue(), needed)
                if needed:
                    self.assertIn("第 5 页", log.getvalue())
                    self.assertIn("en-US", log.getvalue())
                self.assertNotIn("BerIin", log.getvalue())
                self.assertNotIn("Helsinki", log.getvalue())

    def test_review_digit_in_word_names_the_source_line_without_printing_the_answer(self):
        with redirect_stdout(io.StringIO()) as log:
            ocr._report_issues(8, "Q: Capital of Italy? A: Rome\nQ: Capital of Finland?\nA: He1sinki", "en-US")
        self.assertIn("第 8 页第 3 行", log.getvalue())
        self.assertIn("英文单词", log.getvalue())
        self.assertNotIn("He1sinki", log.getvalue())

    def test_review_reports_symbol_positions_even_when_every_question_has_an_answer(self):
        with redirect_stdout(io.StringIO()) as log:
            ocr._report_issues(7, "问：化学式？\n答：H20\n问：小数？答：2 ． 54")
        self.assertIn("第 7 页第 2 行", log.getvalue())
        self.assertIn("第 7 页第 3 行", log.getvalue())
        self.assertNotIn("H20", log.getvalue())
        self.assertNotIn("54", log.getvalue())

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

    @contextmanager
    def batch_workers(self, first="ok"):
        # 走真实的管道和退出路径，不要求测试机安装 PowerShell 或识别语言包。
        program = r"""
import base64, sys, time
from pathlib import Path
mode = sys.argv[1]
assert sys.argv[2:] == ["-Language", "zh-Hans-CN", "-Batch"]
for i, raw in enumerate(sys.stdin.buffer, 1):
    assert Path(raw.decode().rstrip()).is_file()
    if mode == "stall":
        time.sleep(15)
    if mode == "truncated":
        sys.stdout.buffer.write(base64.b64encode(b"private"))
        break
    if mode == "invalid":
        print("!private!")
        break
    print(base64.b64encode(f"问 ： 城 市 {i} ？\r\n答 ： 北 京".encode()).decode())
"""
        processes = []
        launch = subprocess.Popen

        def start(command, **options):
            process = launch(command, **options)
            processes.append(process)
            return process

        def command():
            return [sys.executable, "-I", "-u", "-c", program, "ok" if processes else first]

        with patch.object(ocr, "languages", return_value=["zh-Hans-CN"]), \
                patch.object(ocr, "_windows_command", side_effect=command), \
                patch.object(subprocess, "CREATE_NO_WINDOW", getattr(subprocess, "CREATE_NO_WINDOW", 0), create=True), \
                patch.object(subprocess, "Popen", side_effect=start):
            yield processes
        for process in processes:
            self.assertIsNotNone(process.poll())
            self.assertTrue(process.stdin.closed and process.stdout.closed)

    def test_batch_reuses_only_its_own_worker_and_closes_on_disconnect(self):
        def read():
            return ocr.recognize_pages(self.path, "1-2", "zh-Hans-CN", max_edge=900)

        with self.batch_workers() as workers:
            with closing(read()) as first, closing(read()) as second:
                self.assertEqual(next(first), {"page": 1, "text": "问：城市 1 ？\n答：北京"})
                self.assertEqual(next(second)["text"], "问：城市 1 ？\n答：北京")
                self.assertEqual(len(workers), 2)
                second.close()
                self.assertIsNotNone(workers[1].poll())
                self.assertIsNone(workers[0].poll())
                self.assertEqual(list(first), [{"page": 2, "text": "问：城市 2 ？\n答：北京"}])
            self.assertEqual(len(workers), 2)
            self.assertEqual(workers[0].returncode, 0)

    def test_batch_restarts_after_timeout_incomplete_reply_or_idle_exit(self):
        for mode in ("stall", "truncated", "invalid", "ok"):
            with self.subTest(mode=mode), self.batch_workers(mode) as workers:
                with closing(ocr.recognize_pages(self.path, "1-2", "zh-Hans-CN", max_edge=900)) as pages:
                    with patch.object(ocr, "_OCR_TIMEOUT", 0.1 if mode == "stall" else 5):
                        row = next(pages)
                    if mode == "ok":
                        self.assertIn("北京", row["text"])
                        workers[0].terminate()
                        workers[0].wait(timeout=5)
                    else:
                        self.assertIn("超时" if mode == "stall" else "中断", row["error"])
                        self.assertNotIn("private", str(row))
                        self.assertIsNotNone(workers[0].poll())
                    self.assertEqual(list(pages), [{"page": 2, "text": "问：城市 1 ？\n答：北京"}])
                self.assertEqual(len(workers), 2)

    def test_size_retry_limits_only_ocr_and_rejects_unsupported_dimensions(self):
        dimensions = []

        def engine(*args):
            with Image.open(args[-1]) as image:
                dimensions.append(image.size)
            return "Q: Retry? A: Yes"

        for size, batch in [(900, False), (1600, True)]:
            dest = self.root / ("retry.json" if batch else "retry.txt")
            argv = ["core.ocr", str(self.path)] + (["--pages"] if batch else []) + [
                "2", "--language", "en-US", "--rotate", "90", "--max-edge", str(size), "-o", str(dest)]
            with patch.object(sys, "argv", argv), patch.object(ocr, "languages", return_value=["en-US"]), \
                    patch.object(ocr, "_windows", engine), redirect_stdout(io.StringIO()):
                self.assertEqual(ocr.main(), 0)
            self.assertIn("Q: Retry? A: Yes", dest.read_text(encoding="utf8"))
        self.assertEqual(dimensions, [(450, 900), (800, 1600)])
        with Image.open(io.BytesIO(ocr.page_preview(self.path, 2, 90))) as preview:
            self.assertEqual(preview.size, (1000, 2000))
        with patch.object(ocr, "_windows") as engine:
            for invalid in (0, -1, 900.0, True, "1600", 100000):
                with self.assertRaisesRegex(ocr.OCRError, "识别尺寸"):
                    ocr.recognize_page(self.path, 2, "en-US", max_edge=invalid)
            with patch.object(sys, "argv", ["core.ocr", "--languages", "--max-edge", "900"]), \
                    redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                ocr.main()
            engine.assert_not_called()

    def test_join_lines_orders_adjacent_fragments_inside_each_region_only(self):
        raw = ("111,54,180,72\t一 8 = 一 3\r\n10,52,107,74\t问 ： 差 值 ？ 答 ： 5\r\n"
               "110,11,166,29\t9 m2\r\n10,10,100,30\t问 ： 面 积 ？ 答 ：\r\n")
        with patch.object(ocr, "_windows", return_value=raw) as engine:
            text = ocr.recognize_page(self.path, 2, "zh-Hans-CN", join_lines=True)
            self.assertEqual(text, "问：面积？答： 9 m2\n问：差值？答： 5 一 8 = 一 3")
            self.assertIn("-LineBounds", engine.call_args.args)
        # 同高却相距过远、文字框重叠、字号悬殊的内容都不能拼到同一行。
        for coords in ("300,0,360,30", "36,0,80,30", "98,10,168,20"):
            lines = "0,0,90,30\tQ: Test?\n" + coords + "\tA: Yes"
            self.assertEqual(ocr._join_fragments(lines), "Q: Test?\n\nA: Yes")
        with patch.object(ocr, "_render", return_value=[self.path] * 2), \
                patch.object(ocr, "_windows", side_effect=["0,10,80,35\tQ: Left?", "0,10,80,35\tA: Right"]):
            text = ocr.recognize_page(self.path, 2, "en-US", columns=2, join_lines=True)
            self.assertEqual(text, "Q: Left?\n\nA: Right")
            from core.batch import check_page_text
            self.assertEqual(check_page_text(text, ["qa"])["notes"], 0)
        for damaged in ("0,10,80,35 Private", "80,10,80,35\tPrivate"):
            with self.assertRaises(ocr.OCRError) as error:
                ocr._join_fragments(damaged)
            self.assertNotIn("Private", str(error.exception))

    def test_join_scored_choices_requires_a_question_pick_score_and_aligned_option(self):
        from core.batch import generate_batch

        # 同一行被引擎拆成三块，预填和分值可能排到页尾。
        raw = ("80,68,437,106\t问 ： 下 列 哪 个 数 更 大 ？\n"
               "79,146,168,175\tA. 1 2\n82,220,165,249\tB. 31\n79,292,214,329\t答 案 ： B\n"
               "481,71,532,107\t(B)\n581,69,668,107\t（ 2 分 ）")
        with patch.object(ocr, "_windows", return_value=raw):
            text = ocr.recognize_page(self.path, 2, "zh-Hans-CN", join_lines=True)
        self.assertEqual(text, "问：下列哪个数更大？ (B) （ 2 分）\nA. 1 2\nB. 31\n答案： B")
        cards, _ = generate_batch([], ["qa", "concept", "cloze"], text=text)
        self.assertEqual([card.note_key for card in cards], [("下列哪个数更大？ （ ） （ 2 分）\nA. 1 2\nB. 31", "B. 31")])
        for key in ("", "答案： A"):
            cards, _ = generate_batch([], ["qa", "concept", "cloze"], text=text.replace("答案： B", key))
            self.assertFalse(cards)

        for old, new in (("问 ：", "说明"), ("？", "。"), ("(B)", "(be)"), ("(B)", "B. 12"),
                         ("2 分", "2 米"), ("（ 2 分 ）", "（ 2 分"), ("A. 1 2", "A: 12"),
                         ("A. 1 2", "C. 12"), ("79,146,168", "460,146,568"), ("581,69,668", "606,69,695"),
                         ("481,71,532,107", "481,80,532,98"), ("481,71,532", "421,71,532")):
            with self.subTest(new=new):
                self.assertIn("\n\n", ocr._join_fragments(raw.replace(old, new)))
        self.assertIn("\n\n", ocr._join_fragments(raw + "\n710,69,860,107\tQuestion: Right?"))

    def test_join_split_numeric_options_only_for_an_aligned_and_verified_whole_choice(self):
        from core.batch import generate_batch

        # 选项和数字在两个窄列中，Windows 先给出所有字母，再给出题干和数字。
        raw = ("83,54,122,80\t问 ：\n78,113,101,134\tA.\n79,169,101,191\tB.\n"
               "79,226,101,247\tC.\n79,282,101,303\tD.\n147,53,558,81\t下 列 哪 个 数 更 大 ？ (A) （ 2 分 ）\n"
               "129,113,158,134\t41\n132,169,160,191\t17\n132,226,160,247\t12\n132,282,160,303\t15\n"
               "80,334,194,363\t答 案 ： A")
        with patch.object(ocr, "_windows", return_value=raw):
            text = ocr.recognize_page(self.path, 1, "zh-Hans-CN", join_lines=True)
        self.assertEqual(text, "问：下列哪个数更大？ (A) （ 2 分）\nA. 41\nB. 17\nC. 12\nD. 15\n答案： A")
        [card], _ = generate_batch([], ["qa", "concept", "cloze"], text=text)
        self.assertEqual(card.note_key, ("下列哪个数更大？ （ ） （ 2 分）\nA. 41\nB. 17\nC. 12\nD. 15", "A. 41"))

        for old, new in (("问 ：", "示 例"), ("(A)", "(B)"), ("(A)", ""), ("答 案 ： A", "答 案 ： C"),
                         ("答 案 ： A", "答 案 A"), ("B.", "C."), ("B.", "B、"), ("\t17", "\t7 cm"),
                         ("\t17", "\t1 7"), ("132,169,160,191", "141,169,160,191"),
                         ("132,169,160,191", "132,177,160,188"), ("80,334,194,363", "180,334,294,363"),
                         ("80,334,194,363", "80,434,194,463"), ("79,169,101,191\tB.\n", "")):
            with self.subTest(new=new):
                self.assertIn("A.\n\n41", ocr._join_fragments(raw.replace(old, new)))
        for extra in ("\n270,169,490,191\tQ: Right?", "\n81,390,190,419\t答 案 ： B"):
            self.assertIn("A.\n\n41", ocr._join_fragments(raw + extra))

    def test_join_lines_restores_verified_underline_between_fragments_or_inside_the_engine_line(self):
        from core.batch import TYPE_NAMES, check_page_text, generate_batch

        target = self.root / "line.png"
        with Image.new("RGB", (600, 150), "white") as page:
            page.paste("black", (120, 51, 184, 54))
            page.paste("black", (120, 110, 184, 113))
            page.save(target)
        raw = ("10,10,106,50\tQ: Length\n200,10,250,50\tcm.\n259,10,440,50\tA: 15\n"
               "10,70,510,110,106,200,4\t问 ： 路 程 干 米 。 答 ： 十 五")
        with patch.object(ocr, "_render", return_value=[target]), patch.object(ocr, "_windows", return_value=raw):
            text = ocr.recognize_page(self.path, 1, "zh-Hans-CN", join_lines=True)
        self.assertEqual(text, "Q: Length ___ cm. A: 15\n问：路程 ___ 干米。答：十五")
        self.assertNotIn("___", ocr._join_fragments(raw))
        with self.assertRaisesRegex(ocr.OCRError, "关闭按行合并"):
            ocr._join_fragments(raw, self.root / "missing.png")
        cards, _ = generate_batch([], list(TYPE_NAMES), text=text)
        self.assertEqual([c.card_type for c in cards], ["cloze", "cloze"])
        self.assertIn("{{c1::15}}", cards[0].front)
        self.assertIn("{{c1::十五}}", cards[1].front)
        report = check_page_text(text, list(TYPE_NAMES))
        self.assertEqual([lines for reason, lines in report["symbols"].items() if "「干」" in reason], [[2]])
        self.assertNotIn("symbols", check_page_text(text.replace("干米", "千米"), list(TYPE_NAMES)))

    def test_fullwidth_bracket_padding_and_a_damaged_key_preserve_the_row_for_review(self):
        from core.batch import TYPE_NAMES, check_page_text

        target = self.root / "bracket.png"
        with Image.new("L", (600, 90), 255) as page:
            page.paste(0, (119, 51, 173, 54))
            page.save(target)
        raw = "10,10,106,50\t问 ： 距 离\n211,10,510,50\t（ 看 刻 度 ） 答 · 1 1 干 米"
        with patch.object(ocr, "_render", return_value=[target]), patch.object(ocr, "_windows", return_value=raw):
            text = ocr.recognize_page(self.path, 1, "zh-Hans-CN", join_lines=True)
        self.assertEqual(text, "问：距离 ___ （看刻度）答 · 1 1 干米")
        report = check_page_text(text, list(TYPE_NAMES))
        self.assertEqual(report["notes"], 0)
        self.assertEqual(report["blank_marks"], [1])
        for other in ("（ 看 刻 度 ）", "（ 看 刻 度 ） 答 · 11 答 ： 12", "（ 看 刻 度 ） 答 · 11 答 · 12",
                      "看 刻 度 答 ： 11", "（ 看 刻 度 ） 答 . 11", "（ 看 刻 度 ） 回 答 · 11"):
            damaged = raw.split("\t（")[0] + "\t" + other
            self.assertNotIn("___", ocr._join_fragments(damaged, target))
        with Image.new("L", (600, 90), 255) as page:
            page.save(target)
        self.assertNotIn("___", ocr._join_fragments(raw, target))

    def test_verified_measurement_line_may_use_its_aligned_numeric_answer(self):
        from core.batch import generate_batch

        path = self.root / "aligned.png"
        with Image.new("L", (720, 240), 255) as page:
            page.paste(0, (278, 61, 362, 64))
            page.save(path)
        index = "30,32,57,52\t04\n"
        question = "110,20,255,60\tQ: Length\n388,28,447,52\tcm."
        key = "\n111,106,195,134\tA: 12"
        target = "Q: Length ___ cm.\nA: 12"
        for prefix in ("", index):
            raw = prefix + question + key
            text = ocr._join_fragments(raw, path)
            self.assertEqual(text, ("04\n\n" if prefix else "") + target)
            [note], _ = generate_batch([], ["qa", "cloze"], text=text)
            self.assertEqual(note.front, "Length {{c1::12}} cm.")
            self.assertNotIn("___", ocr._join_fragments(raw))
        raw = question.replace("Q: Length", "问 ： 电 流").replace("cm.", "mA。") + key.replace("A: 12", "答 ： −12.5")
        with patch.object(ocr, "_render", return_value=[path]), patch.object(ocr, "_windows", return_value=raw):
            self.assertEqual(ocr.recognize_page(self.path, 1, "zh-Hans-CN", join_lines=True),
                             "问：电流 ___ mA。\n答： −12.5")
        for bad in (key.replace("111,106,195", "390,106,474"), key.replace("106,195,134", "174,195,202"),
                    key.replace("134", "120"), key.replace("12", "1O"), key.replace("12", "10、20"),
                    key.replace("12", "12 cm"), key.replace("A: 12", "12"), key.replace("A: 12", "A. 12"),
                    key + "\n210,106,310,134\tB. 20", key + "\n110,155,250,185\tB. 20",
                    key + "\n110,155,250,185\tAnswer: 25"):
            self.assertNotIn("___", ocr._join_fragments(index + question + bad, path), bad)
        for left in (index.replace("04", "code") + question, question.replace("cm.", "cm0"),
                     question.replace("cm.", "A."), question.replace("Length", "Length model"),
                     question.replace("Length", "Another? Q: Length"), question.replace("Length", "Value? A: Length"),
                     question.replace("cm.", "cm. A: 12"), question.replace("28,447,52", "33,447,47")):
            self.assertNotIn("___", ocr._join_fragments(left + key, path), left)
        self.assertNotIn("___", ocr._join_fragments("Angle=7000\n" + question + key, path))
        with Image.new("L", (720, 240), 255) as page:
            page.paste(0, (278, 61, 308, 64))
            page.paste(0, (322, 61, 362, 64))
            page.save(path)
        self.assertNotIn("___", ocr._join_fragments(question + key, path))

    def test_multiple_underlines_need_one_stroke_per_answer_and_explicit_pairing(self):
        from core.batch import TYPE_NAMES, check_page_text

        target = self.root / "line-pair.png"
        raw = "10,10,106,50\tProbe A:\n200,10,250,50\tand\n344,10,590,50\t. A: 12; 14"
        separate = "Probe A:\n\nand\n\n. A: 12; 14"
        for strokes in ((), ((120, 51, 184, 54),), ((264, 51, 328, 54),),
                        ((120, 51, 184, 54), (264, 24, 328, 27)),
                        ((120, 51, 184, 54), (264, 51, 294, 54), (299, 51, 328, 54))):
            with Image.new("L", (600, 90), 255) as page:
                for bounds in strokes:
                    page.paste(0, bounds)
                page.save(target)
            self.assertEqual(ocr._join_fragments(raw, target), separate)
        report = check_page_text(separate + "\nQ: Enough? A: Yes", list(TYPE_NAMES))
        self.assertEqual((report["notes"], report["cards"]), (1, 1))
        self.assertEqual(list(report["issues"].values()), [[5]])
        self.assertNotIn("12; 14", str(report))
        missing = check_page_text("Probe B:\n\nand\n\n• —40 OF; —20 OF", list(TYPE_NAMES))
        self.assertEqual(list(missing["issues"].values()), [[5]])
        self.assertNotIn("40", str(missing))
        self.assertFalse(check_page_text("Summary\n\nand\n\n• 40; 20", list(TYPE_NAMES))["issues"])

        with Image.new("L", (600, 90), 255) as page:
            page.paste(0, (120, 51, 184, 54))
            page.paste(0, (264, 51, 328, 54))
            page.save(target)
        for header, connector, ending in (("Probe A:", "and", ". A: 12; 14"),
                                           ("Q: Length", "or", "cm. Answer: 12; 14"),
                                           ("问：两个值", "和", "。答：甲、乙")):
            sample = raw.replace("Probe A:", header).replace("and", connector).replace(". A: 12; 14", ending)
            text = ocr._join_fragments(sample, target)
            self.assertEqual(text.count("___"), 2)
            report = check_page_text(text, list(TYPE_NAMES))
            self.assertEqual((report["notes"], report["cards"]), (1, 2))
            self.assertFalse(report["issues"])
        self.assertEqual(ocr._join_fragments(raw, target), "Probe A: ___ and ___. A: 12; 14")
        for previous, different in (("Probe A:", "Unmarked"), ("Probe A:", "Q: Value? A: 12"),
                                    ("Probe A:", "Q: Already ___"), ("and", "Q: Other"),
                                    ("and", "B. option"), ("12; 14", "12"), ("12; 14", "12; 14; 16"),
                                    (". A: 12; 14", "Q: Next? A: 12; 14"), ("12; 14", "12; 14 A: 16"),
                                    ("250,50", "250,29")):
            with self.subTest(different=different):
                text = ocr._join_fragments(raw.replace(previous, different), target)
                self.assertEqual(text.count("___"), different.count("___"))

    def test_multi_blank_limit_is_applied_to_the_whole_row(self):
        from core.batch import TYPE_NAMES, check_page_text

        target = self.root / "row.png"
        for count in (3, 4, 5):
            fragments = ["10,10,106,50\tQ: Values"]
            with Image.new("L", (1100, 90), 255) as page:
                for i in range(count):
                    x = 106 + 144 * i
                    page.paste(0, (x + 14, 51, x + 78, 54))
                    text = "and" if i + 1 < count else ". A: " + "; ".join(str(n) for n in range(count))
                    fragments.append(f"{x+94},10,{x+144},50\t{text}")
                page.save(target)
            result = ocr._join_fragments("\n".join(fragments), target)
            expected = count if count <= 4 else 0
            self.assertEqual(result.count("___"), expected)
            self.assertEqual(check_page_text(result, list(TYPE_NAMES))["cards"], expected)

    def test_underline_check_maps_engine_boxes_back_to_the_scanned_page(self):
        target = self.root / "angle.png"
        separate = "10,1010,106,1050\tQ: Length\n200,1010,440,1050\tcm. A: 15"
        joined = "10,1010,440,1050,106,200,2\tQ: Length cm. A: 15"
        for angle, box in ((-2000, (132, 1070, 196, 1073)), (2000, (108, 1031, 172, 1034))):
            with Image.new("L", (1400, 1400), 255) as page:
                page.paste(0, box)
                page.save(target)
            for body in (separate, joined):
                text = ocr._join_fragments(f"Angle={angle}\r\n" + body, target)
                self.assertEqual(text, "Q: Length ___ cm. A: 15")
                for other in ("", "Angle=0\n", f"Angle={-angle}\n", "Angle=6000\n"):
                    self.assertNotIn("___", ocr._join_fragments(other + body, target))
        self.assertEqual(ocr._join_fragments("Angle=500"), "")
        for header in ("Angle=oops", "Angle=3.4", "Angle=1\nAngle=2", joined + "\nAngle=500"):
            with self.assertRaises(ocr.OCRError):
                ocr._join_fragments(header)

    def test_lightly_sloping_underline_still_requires_a_continuous_straight_stroke(self):
        target = self.root / "slope.png"
        raw = "10,10,440,50,106,200,2\tQ: Length cm. A: 15"
        for kind in ("up", "down", "center", "split", "curve", "thick", "steep", "two"):
            with Image.new("L", (500, 90), 255) as page:
                for i in range(64):
                    y = 50 + round((i - 32) / 25) * (-1 if kind == "up" else 1)
                    if kind == "center":
                        y -= 20
                    if kind == "curve":
                        y += round((i - 32) ** 2 / 200)
                    if kind == "steep":
                        y += round((i - 32) / 10)
                    if kind == "split" and i == 23:
                        continue
                    x = 120 + i
                    page.paste(0, (x, y, x + 1, y + (6 if kind == "thick" and i > 32 else 3)))
                    if kind == "two":
                        page.putpixel((x, y + 4), 0)
                page.save(target)
            with self.subTest(kind=kind):
                self.assertEqual("___" in ocr._join_fragments(raw, target), kind in ("up", "down"))

    def test_underlines_need_position_and_complete_labels_not_just_a_wide_gap(self):
        target = self.root / "line.png"
        separate = "10,10,106,50\tQ: Length\n200,10,440,50\tcm. A: 15"
        joined = "10,10,440,50,106,200,2\tQ: Length cm. A: 15"
        for boxes in ([], [(120, 29, 184, 32)], [(120, 51, 143, 54)], [(120, 45, 184, 57)],
                      [(40, 51, 350, 54)], [(120, 51, 150, 54), (155, 51, 184, 54)], [(120, 14, 184, 17)]):
            with Image.new("L", (500, 90), 255) as page:
                for bounds in boxes:
                    page.paste(0, bounds)
                page.save(target)
            self.assertEqual(ocr._join_fragments(separate, target), "Q: Length\n\ncm. A: 15")
            self.assertEqual(ocr._join_fragments(joined, target), "Q: Length cm. A: 15")
        with Image.new("L", (500, 90), 255) as page:
            page.paste(0, (120, 51, 184, 54))
            page.save(target)
        for left, right in (("Length", "cm. A: 15"), ("Q: Length", "cm. A:"), ("Q: Length", "cm."),
                            ("Q: Length", "Q: Another? A: 15"), ("Q: Value? A: 10", "cm. A: 15"),
                            ("Q: Length", "cm. Q: Another? A: 15"), ("问：长度", "米。问：另一题？答：16"),
                            ("Q: Length", "cm. A: 15 A: 16"), ("Q: Length", "Q1: Another? A: 15"),
                            ("Q: Value Q: Length", "cm. A: 15"), ("Q: Already ___", "cm. A: 15")):
            text = separate.replace("Q: Length", left).replace("cm. A: 15", right)
            self.assertEqual(ocr._join_fragments(text, target), left + "\n\n" + right)
        self.assertNotIn("___", ocr._join_fragments(joined.replace("200,2", "200,99"), target))

    def test_join_lines_cli_batch_requests_bounds_without_writing_them_to_drafts(self):
        target = self.root / "按行.json"
        argv = ["core.ocr", str(self.path), "--pages", "1-2", "--language", "en-US",
                "--join-lines", "-o", str(target)]
        program = r"""
import base64, sys
assert sys.argv[1:] == ["-Language", "en-US", "-Batch", "-LineBounds"]
for n, _ in enumerate(sys.stdin, 1):
    text = f"Angle=-1800\r\n90,0,140,20\tA: Secret\n0,0,80,20\tQ: Row {n}?"
    print(base64.b64encode(text.encode()).decode())
"""
        with patch.object(sys, "argv", argv), redirect_stdout(io.StringIO()) as log, \
                patch.object(ocr, "languages", return_value=["en-US"]), \
                patch.object(ocr, "_windows_command", return_value=[sys.executable, "-I", "-u", "-c", program]), \
                patch.object(subprocess, "CREATE_NO_WINDOW", getattr(subprocess, "CREATE_NO_WINDOW", 0), create=True):
            self.assertEqual(ocr.main(), 0)
        self.assertNotIn("Secret", log.getvalue())
        self.assertEqual(read_draft(self.path, target),
                         [dict(page=n, text=f"Q: Row {n}? A: Secret") for n in (1, 2)])

    def test_merged_rows_do_not_pair_right_questions_with_left_answers(self):
        from core.batch import check_page_text

        raw = ("10,10,120,40\tQ: First?\n10,60,80,90\tA: One\n"
               "310,10,420,40\tQ: Second?\n310,60,390,90\tA: Two\n"
               "10,110,160,140\tQ: Keep? A: Yes")
        result = ocr._join_fragments(raw)
        self.assertEqual(result, "Q: First?\n\nQ: Second?\n\nA: One\n\nA: Two\n\nQ: Keep? A: Yes")
        report = check_page_text(result, ["qa"])
        self.assertEqual(report["notes"], 1)
        self.assertIn("等宽双栏", str(report["warnings"]))
        self.assertNotIn("Second", str(report))
        with patch.object(ocr, "_render", return_value=[self.path] * 2), \
                patch.object(ocr, "_windows", side_effect=["问 ： 左 题 ？", "答 案 ： 右 侧"]):
            text = ocr.recognize_page(self.path, 1, "zh-Hans-CN", columns=2)
            self.assertEqual(text, "问：左题？\n\n答案：右侧")
            self.assertEqual(check_page_text(text, ["qa"])["notes"], 0)

    def test_uniform_light_paper_keeps_exact_column_boundaries(self):
        for paper in [(244, 244, 244), (255, 252, 236), (255, 255, 255)]:
            with self.subTest(paper=paper), Image.new("RGB", (320, 400), paper) as image:
                image.paste("black", (22, 110, 95, 180))
                image.paste("black", (222, 120, 285, 150))
                left, right = ocr._save_regions(image, self.root / "gray.png", 2)
                for path in [left, right]:
                    with Image.open(path) as page:
                        self.assertEqual(page.getpixel((0, 0)), paper)
                        self.assertEqual(page.size, (160, 400))
                image.putpixel((160, 175), (*paper[:2], paper[2] - 1))
                with self.assertRaisesRegex(ocr.OCRError, "连续留白"):
                    ocr._save_regions(image, self.root / "blocked.png", 2)
                image.putpixel((160, 175), paper)
                image.paste(paper, (0, 0, 160, 400))
                with self.assertRaisesRegex(ocr.OCRError, "一栏为空"):
                    ocr._save_regions(image, self.root / "empty.png", 2)

    def test_two_columns_preserve_header_and_footer_and_reject_crossing_text(self):
        with Image.new("RGB", (301, 1000), "white") as image:
            for x, y, value in [(150, 20, 32), (75, 200, 64), (220, 240, 96), (150, 950, 128)]:
                image.putpixel((x, y), (value,) * 3)
            files = ocr._save_regions(image, self.root / "page.png", 2)
            self.assertEqual(len(files), 4)
            for path, value in zip(files, (32, 64, 96, 128)):
                with Image.open(path) as part:
                    self.assertEqual(part.getextrema()[0], (value, 255))
            with patch.object(ocr, "_render", return_value=files), \
                    patch.object(ocr, "_windows", side_effect=["标题", "左栏", "右栏", "页脚"]):
                self.assertEqual(ocr.recognize_page(self.path, 1, "zh-Hans-CN", columns=2), "标题\n左栏\n右栏\n页脚")
            image.putpixel((150, 250), (254, 254, 254))
            with self.assertRaisesRegex(ocr.OCRError, "连续留白"):
                ocr._save_regions(image, self.root / "other.png", 2)

    def test_two_column_cli_keeps_only_complete_pages_and_never_saves_half_a_page(self):
        with Image.new("RGB", (300, 400), "white") as image:
            image.paste("black", (40, 150, 100, 200))
            image.paste("black", (180, 120, 245, 240))
            image.save(self.path, save_all=True, append_images=[image], resolution=72)
        target = self.root / "双栏.json"
        argv = ["core.ocr", str(self.path), "--language", "en-US", "--columns", "2"]
        log = io.StringIO()
        with patch.object(sys, "argv", [*argv, "--pages", "1-2", "-o", str(target)]), \
                patch.object(ocr, "languages", return_value=["en-US"]), redirect_stdout(log), \
                patch.object(ocr, "_windows", side_effect=["保密", " ", "Q: Left? A: L", "Q: Right? A: R"]):
            self.assertEqual(ocr.main(), 1)
        self.assertNotIn("保密", log.getvalue())
        self.assertIn("右栏没有识别出文字", log.getvalue())
        self.assertEqual(read_draft(self.path, target), [{"page": 2, "text": "Q: Left? A: L\nQ: Right? A: R"}])
        single = self.root / "单页.txt"
        with patch.object(sys, "argv", [*argv, "1", "-o", str(single)]), \
                patch.object(ocr, "_windows", return_value=""), redirect_stderr(log), self.assertRaises(SystemExit):
            ocr.main()
        self.assertIn("左栏没有识别出文字", log.getvalue())
        self.assertFalse(single.exists())

    def test_invalid_column_requests_and_unsuitable_pages_do_not_start_ocr(self):
        with patch.object(ocr, "_windows") as engine:
            for columns in (True, 0, 2.0, "2", 3):
                with self.assertRaisesRegex(ocr.OCRError, "整页或双栏"):
                    ocr.recognize_page(self.path, 1, "en-US", columns=columns)
            for page in (1, 2):
                with self.assertRaisesRegex(ocr.OCRError, "连续留白"):
                    ocr.recognize_page(self.path, page, "en-US", columns=2)
            with patch.object(sys, "argv", ["core.ocr", "--languages", "--columns", "2"]), \
                    redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                ocr.main()
            engine.assert_not_called()

    def test_clockwise_rotation_is_identical_in_preview_and_ocr_without_editing_the_pdf(self):
        with Image.new("RGB", (240, 160), "white") as page:
            page.paste("black", (0, 0, 40, 40))
            page.save(self.path, resolution=72)
        original = self.path.read_bytes()
        for angle, size, mark in [(0, (720, 480), (60, 60)), (90, (480, 720), (420, 60)),
                                  (180, (720, 480), (660, 420)), (270, (480, 720), (60, 660))]:
            with Image.open(io.BytesIO(ocr.page_preview(self.path, 1, angle))) as preview:
                self.assertEqual(preview.size, size)
                self.assertLess(max(preview.getpixel(mark)), 10)
                expected = preview.tobytes()

            def engine(*args):
                with Image.open(args[-1]) as image:
                    self.assertEqual(image.size, size)
                    self.assertEqual(image.tobytes(), expected)
                return "Q: Text? A: Yes"

            with patch.object(ocr, "_windows", engine):
                self.assertEqual(ocr.recognize_page(self.path, 1, "en-US", angle), "Q: Text? A: Yes")
        self.assertEqual(self.path.read_bytes(), original)
        for angle in (-90, 45, 360, True, "90"):
            with self.assertRaisesRegex(ocr.OCRError, "旋转角度"):
                ocr.page_preview(self.path, 1, angle)

    def test_cli_rotates_only_the_missing_pages_when_resuming(self):
        old, new = self.root / "原稿.json", self.root / "合并.json"
        write_draft(self.path, old, [{"page": 1, "text": "原稿"}])
        argv = ["core.ocr", str(self.path), "--pages", "1-2", "--resume-from", str(old), "--rotate", "270",
                "--language", "en-US", "-o", str(new)]
        with patch.object(sys, "argv", argv), redirect_stdout(io.StringIO()), patch.object(ocr, "languages", return_value=["en-US"]), \
                patch.object(ocr, "recognize_page", return_value="Q: Test? A: Yes") as engine:
            self.assertEqual(ocr.main(), 0)
            engine.assert_called_once_with(self.path, 2, "en-US", 270, max_edge=3000, columns=1)
        self.assertEqual(read_draft(self.path, new)[0]["text"], "原稿")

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

    def test_invalid_ocr_text_and_malformed_draft_rows_cannot_produce_an_unreadable_backup(self):
        for value in ("Q: Value? A: 4\0.7 µF", "\x07", "\ud800", "Q: Value? A: 3\x077 kΩ"):
            with patch.object(ocr, "_windows", return_value=value), self.assertRaises(ocr.OCRError):
                ocr.recognize_page(self.path, 1, "en-US")
        target = self.root / "校对.json"
        first = dict(page=1, text="Q: First? A: 🪐")
        for rows in ([first, dict(page=2, text="4\0.7 µF")], [first, first], [first, 2], {1: first["text"]}):
            with self.assertRaises(ValueError):
                write_draft(self.path, target, rows)
            self.assertFalse(target.exists())
        write_draft(self.path, target, [first])
        self.assertEqual(read_draft(self.path, target), [first])

    def test_damaged_digit_separator_in_one_page_does_not_overwrite_a_good_draft(self):
        target = self.root / "读数.json"
        rows = [dict(page=1, text="Caf" + "e\x02\u0301"), dict(page=2, text="问：读数？答：3.7 kΩ")]
        write_draft(self.path, target, rows)
        good = target.read_bytes()
        with self.assertRaisesRegex(ValueError, "第 2 页的数字间"):
            write_draft(self.path, target, [rows[0], dict(page=2, text="问：读数？答：3\x07\x027 kΩ")])
        self.assertEqual(target.read_bytes(), good)
        self.assertEqual(read_draft(self.path, target), rows)
        other = self.root / "其他.json"
        other.write_bytes(good.replace(b"3.7", b"3\\u00077"))
        with self.assertRaisesRegex(ValueError, "第 2 页的数字间"):
            read_draft(self.path, other)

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

    def test_footer_is_recognized_separately_without_discarding_faint_ink(self):
        with Image.new("RGB", (300, 420), "white") as image:
            image.putpixel((120, 90), (0, 0, 0))
            image.putpixel((220, 390), (248, 248, 248))
            files = ocr._save_regions(image, self.root / "render.png")
        self.assertEqual(len(files), 2)
        with Image.open(files[0]) as body, Image.open(files[1]) as footer:
            self.assertEqual(body.getextrema()[0], (0, 255))
            self.assertEqual(footer.getextrema()[0], (248, 255))
        with patch.object(ocr, "_render", return_value=files), \
                patch.object(ocr, "_windows", side_effect=["问 ： 城 市 ？\n答 ： 北 京\n", "Page 2\r\n"]):
            self.assertEqual(ocr.recognize_page(self.path, 1, "zh-Hans-CN"), "问：城市？\n答：北京\nPage 2")

    def test_header_and_footer_keep_reading_order_and_do_not_split_on_faint_content(self):
        with Image.new("RGB", (300, 1000), "white") as image:
            image.putpixel((0, 40), (235, 235, 235))
            image.putpixel((120, 72), (12, 12, 12))
            image.putpixel((299, 990), (222, 222, 222))
            files = ocr._save_regions(image, self.root / "body.png")
            self.assertEqual(len(files), 3)
            for path, value in zip(files, (235, 12, 222)):
                with Image.open(path) as part:
                    self.assertEqual(part.getextrema()[0], (value, 255))
            with patch.object(ocr, "_render", return_value=files), \
                    patch.object(ocr, "_windows", side_effect=["Unit 1", "Q: A? A: B", "Page 2"]):
                self.assertEqual(ocr.recognize_page(self.path, 1, "en-US"), "Unit 1\nQ: A? A: B\nPage 2")
            image.putpixel((120, 56), (254, 254, 254))
            self.assertEqual(len(ocr._save_regions(image, self.root / "kept.png")), 2)

    def test_single_gap_between_top_and_bottom_does_not_make_an_empty_body(self):
        with Image.new("RGB", (300, 400), "white") as image:
            image.putpixel((5, 5), (32, 32, 32))
            image.putpixel((220, 390), (12, 12, 12))
            files = ocr._save_regions(image, self.root / "render.png")
        self.assertEqual(len(files), 2)
        with Image.open(files[0]) as first, Image.open(files[1]) as last:
            self.assertEqual((first.getextrema()[0][0], last.getextrema()[0][0]), (32, 12))

    def test_cli_partial_batch_keeps_original_numbers_and_does_not_expose_content(self):
        target = self.root / "多页.json"
        argv = ["core.ocr", str(self.path), "--pages", "2,1-2", "--language", "en-US", "-o", str(target)]
        log = io.StringIO()
        with patch.object(sys, "argv", argv), redirect_stdout(log), patch.object(ocr, "languages", return_value=["en-US"]), \
                patch.object(ocr, "recognize_page", side_effect=[ocr.OCRError("无法识别"), "Private"]) as engine:
            self.assertEqual(ocr.main(), 1)
        self.assertEqual([call.args[1] for call in engine.call_args_list], [1, 2])
        self.assertIn("可单独重试的页码 1", log.getvalue())
        self.assertEqual(json.loads(target.read_bytes())["review_pages"], [1, 2])
        self.assertNotIn("Private", log.getvalue())
        self.assertEqual(read_draft(self.path, target), [{"page": 2, "text": "Private"}])
        self.assertFalse(target.with_suffix(".ocr-progress").exists())

    def test_progress_keeps_completed_rows_after_abrupt_failure_and_skips_a_torn_last_line(self):
        old, progress = self.root / "初稿.json", self.root / "初稿.ocr-progress"
        final = self.root / "新稿.json"
        argv = ["core.ocr", str(self.path), "--pages", "1-2", "--language", "en-US", "-o", str(old)]
        log = io.StringIO()
        with patch.object(sys, "argv", argv), redirect_stdout(log), redirect_stderr(log), \
                patch.object(ocr, "languages", return_value=["en-US"]), \
                patch.object(ocr, "recognize_page", side_effect=["Private", RuntimeError("stop"), "Next"]) as engine:
            with self.assertRaisesRegex(RuntimeError, "stop"):
                ocr.main()
            self.assertFalse(old.exists())
            with progress.open("ab") as stream:
                stream.write(b'{"page":2,"text":"\xe4')
            saved = progress.read_bytes()
            self.assertEqual(json.loads(saved.splitlines()[0])["review_ranges"], [[1, 2]])
            with self.assertRaises(SystemExit):
                ocr.main()  # 不复用或清空已有的恢复文件
            argv[-1:] = [str(final), "--resume-from", str(progress)]
            self.assertEqual(ocr.main(), 0)
            self.assertEqual([call.args[1] for call in engine.call_args_list], [1, 2, 2])
        self.assertNotIn("Private", log.getvalue())
        self.assertIn("未写完", log.getvalue())
        self.assertEqual(progress.read_bytes(), saved)
        self.assertFalse(final.with_suffix(".ocr-progress").exists())
        self.assertEqual(read_draft(self.path, final), [{"page": 1, "text": "Private"}, {"page": 2, "text": "Next"}])
        self.assertNotIn("review_pages", json.loads(final.read_bytes()))

    def test_cli_saves_settings_for_web_retry_but_cli_resume_obeys_its_own_flags(self):
        partial, final = self.root / "中断.json", self.root / "继续.json"
        args = ["core.ocr", str(self.path), "--pages", "1-2", "--language", "en-US"]
        opts = ["--columns", "2", "--join-lines", "--max-edge", "900", "--rotate", "90"]
        settings = dict(language="en-US", columns=2, max_edge=900, join_lines=True)
        with redirect_stdout(io.StringIO()), patch.object(ocr, "languages", return_value=["en-US"]), \
                patch.object(ocr, "recognize_page", side_effect=["一", KeyboardInterrupt, "二",
                                                                "一", RuntimeError("stop")]) as engine:
            with patch.object(sys, "argv", args + opts + ["-o", str(partial)]):
                self.assertEqual(ocr.main(), 130)
            data = json.loads(partial.read_bytes())
            self.assertEqual(data["review_settings"], settings)
            self.assertEqual(data["review_rotations"], [[2, 90]])
            with patch.object(sys, "argv", args + ["--resume-from", str(partial), "-o", str(final)]):
                self.assertEqual(ocr.main(), 0)
            self.assertEqual(engine.call_args.args[1:], (2, "en-US", 0))
            self.assertEqual(engine.call_args.kwargs, {"max_edge": 3000, "columns": 1})
            self.assertFalse(any(k.startswith("review_") for k in json.loads(final.read_bytes())))
            with patch.object(sys, "argv", args + opts + ["-o", str(self.root / "异常.json")]):
                with self.assertRaisesRegex(RuntimeError, "stop"):
                    ocr.main()
            header = json.loads((self.root / "异常.ocr-progress").read_bytes().splitlines()[0])
            self.assertEqual(header["review_settings"], settings)
            self.assertEqual(header["review_rotations"], [[1, 90], [2, 90]])

    def test_cli_can_resume_verified_settings_for_missing_pages_and_keep_remaining_directions(self):
        from test_pdf_recovery import SCAN, synthetic_pdf

        pdf = self.root / "分向.pdf"
        pdf.write_bytes(synthetic_pdf([SCAN] * 5))
        profile = dict(language="en-US", columns=2, join_lines=True, max_edge=900)
        old, part, final = [self.root / f"{name}.json" for name in ("原", "中", "终")]
        write_draft(pdf, old, [dict(page=1, text="已校对")], review_pages=[1, 2, 3, 5],
                    review_rotations=[[2, 90], [3, 270], [5, 180]], review_settings=profile)
        original = old.read_bytes()

        def resume(src, dst, pages):
            args = ["core.ocr", str(pdf), "--pages", pages, "--resume-from", str(src),
                    "--use-saved-settings", "-o", str(dst)]
            with patch.object(sys, "argv", args):
                return ocr.main()

        log = io.StringIO()
        with redirect_stdout(log), patch.object(ocr, "languages", return_value=["en-US"]), \
                patch.object(ocr, "recognize_page", side_effect=["二", KeyboardInterrupt, "三", "五"]) as engine:
            self.assertEqual(resume(old, part, "1-3"), 130)
            saved = json.loads(part.read_bytes())
            self.assertEqual(saved["review_settings"], profile)
            self.assertEqual(saved["review_rotations"], [[3, 270], [5, 180]])
            self.assertEqual(resume(part, final, "1-3,5"), 0)
        self.assertEqual(old.read_bytes(), original)
        self.assertEqual([x.args[1:] for x in engine.call_args_list],
                         [(2, "en-US", 90), (3, "en-US", 270), (3, "en-US", 270), (5, "en-US", 180)])
        for call in engine.call_args_list:
            self.assertEqual((call.kwargs["max_edge"], call.kwargs["columns"], call.kwargs["join_lines"]),
                             (900, 2, True))
        self.assertEqual([p["text"] for p in read_draft(pdf, final)], ["已校对", "二", "三", "五"])
        self.assertNotIn("已校对", log.getvalue())
        self.assertIn("en-US", log.getvalue())
        self.assertFalse(any(k.startswith("review_") for k in json.loads(final.read_bytes())))

    def test_cli_saved_settings_refuse_missing_ambiguous_or_inapplicable_instructions_before_ocr(self):
        from test_pdf_recovery import SCAN, synthetic_pdf

        pdf = self.root / "待补.pdf"
        pdf.write_bytes(synthetic_pdf([SCAN] * 4))
        settings = dict(language="en-US", columns=1, max_edge=900, join_lines=False)
        old, other, out = [self.root / f"{name}.json" for name in ("原", "其他", "续")]
        write_draft(pdf, old, [dict(page=1, text="手录")], review_pages=[1, 2, 3],
                    review_rotations=[[2, 90]], review_settings=settings)
        base = json.loads(old.read_bytes())
        args = ["core.ocr", str(pdf), "--pages", "2", "--use-saved-settings", "-o", str(out)]
        resume = ["--resume-from", str(old)]

        def reject(options):
            with patch.object(sys, "argv", options), redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()), \
                    patch.object(ocr, "languages") as languages, self.assertRaises(SystemExit):
                ocr.main()
            languages.assert_not_called()
            self.assertFalse(out.exists())
            self.assertFalse(out.with_suffix(".ocr-progress").exists())

        reject(args)
        reject(args[:3] + ["4"] + args[4:] + resume)
        for extra in (["--language", "en-US"], ["--join-lines"], ["--max-edge", "900"],
                      ["--rotate", "0"], ["--columns", "1"], ["--redo-selected"]):
            reject(args + resume + extra)
        for changes in (dict(review_rotations=[[2, 45]]), dict(review_pages=[1, 2, 7]),
                        dict(review_settings=None), dict(review_settings={"columns": 1}),
                        dict(review_settings={**settings, "columns": True})):
            old.write_text(json.dumps({**base, **changes}), encoding="utf8")
            reject(args + resume)
        old.write_text(json.dumps(base), encoding="utf8")
        for changes in (dict(review_rotations=[[2, 270]]), dict(review_pages=[1, 2, 3, 4]),
                        dict(review_settings={**settings, "language": "de-DE"})):
            other.write_text(json.dumps({**base, "pages": [dict(page=3, text="补录")], **changes}), encoding="utf8")
            reject(args + resume + ["--resume-from", str(other)])

    def test_subset_resume_keeps_pending_pages_and_rotations_even_after_interruption(self):
        from test_pdf_recovery import SCAN, synthetic_pdf

        pdf = self.root / "分批.pdf"
        pdf.write_bytes(synthetic_pdf([SCAN] * 6))
        old = self.root / "旧稿.json"
        settings = dict(language="zh-Hans-CN", columns=2, max_edge=1600, join_lines=True)
        write_draft(pdf, old, [dict(page=1, text="人工页")], review_pages=[1, 2, 3, 5],
                    review_rotations=[[2, 180], [3, 90], [5, 270]], review_settings=settings)
        before = old.read_bytes()
        output = self.root / "中断.json"

        def resume(pages, source, dest):
            argv = ["core.ocr", str(pdf), "--pages", pages, "--resume-from", str(source), "--language", "en-US",
                    "--rotate", "90", "-o", str(dest)]
            with patch.object(sys, "argv", argv):
                return ocr.main()

        with redirect_stdout(io.StringIO()) as log, patch.object(ocr, "languages", return_value=["en-US"]), \
                patch.object(ocr, "recognize_page", side_effect=["补录二", RuntimeError("stop"), "补录四",
                                                                "补录三", "补录五"]) as engine:
            with self.assertRaisesRegex(RuntimeError, "stop"):
                resume("2,4", old, output)
            progress = output.with_suffix(".ocr-progress")
            header = json.loads(progress.read_bytes().splitlines()[0])
            self.assertEqual(header["review_ranges"], [[1, 5]])
            self.assertEqual(header["review_rotations"], [[2, 90], [3, 90], [4, 90], [5, 270]])
            self.assertNotIn("review_settings", header)
            saved = progress.read_bytes()
            new = self.root / "补四.json"
            self.assertEqual(resume("4", progress, new), 0)
            draft = json.loads(new.read_bytes())
            self.assertEqual(draft["review_pages"], [1, 2, 3, 4, 5])
            self.assertEqual(draft["review_rotations"], [[3, 90], [5, 270]])
            self.assertNotIn("review_settings", draft)
            self.assertEqual([row["page"] for row in draft["pages"]], [1, 2, 4])
            self.assertIn("还有 2 页待补", log.getvalue())
            end = self.root / "完成.json"
            self.assertEqual(resume("3,5", new, end), 0)
            final = json.loads(end.read_bytes())
            self.assertNotIn("review_pages", final)
            self.assertNotIn("review_rotations", final)
            self.assertEqual([row["text"] for row in final["pages"]], ["人工页", "补录二", "补录三", "补录四", "补录五"])
            self.assertEqual([(c.args[1], c.args[3]) for c in engine.call_args_list],
                             [(2, 90), (4, 90), (4, 90), (3, 90), (5, 90)])
            self.assertEqual(old.read_bytes(), before)
            self.assertEqual(progress.read_bytes(), saved)
            self.assertNotIn("人工页", log.getvalue())

        with redirect_stdout(io.StringIO()), patch.object(ocr, "languages", return_value=["en-US"]), \
                patch.object(ocr, "recognize_page", return_value="补录二"):
            subset = self.root / "仅补二.json"
            self.assertEqual(resume("2", old, subset), 0)
            self.assertEqual(json.loads(subset.read_bytes())["review_settings"], settings)

    def test_unsafe_review_hints_cannot_increase_ocr_scope_or_suppress_user_pages(self):
        from core.page_draft import PendingReview

        for data in ({"review_ranges": [[1, 999999999]]}, {"review_ranges": [[1, 3], [3, 4]]},
                     {"review_pages": [True, 2]}, {"review_pages": [1, 3, 2]}, {"review_pages": 1}):
            plan = PendingReview()
            plan.include(data, progress="review_ranges" in data)
            with redirect_stdout(io.StringIO()) as log:
                self.assertEqual(plan.merge(6, [4], {}), ([4], []))
            self.assertIn("无效", log.getvalue())
        for bad in (None, [[3, 90], [3, 90]], [[2, 45]], [[True, 180]], [[5, 270]]):
            plan = PendingReview()
            plan.include({"review_pages": [1, 2, 3], "review_rotations": bad})
            with redirect_stdout(io.StringIO()) as log:
                self.assertEqual(plan.merge(6, [4], {1: {}}), ([1, 2, 3, 4], []))
            self.assertIn("旋转方向无效", log.getvalue())

        plan = PendingReview()
        plan.include({"review_pages": [1, 2, 3], "review_rotations": [[2, 90]]})
        plan.include({"review_ranges": [[1, 3]], "review_rotations": [[2, 180]]}, progress=True)
        with redirect_stdout(io.StringIO()) as log:
            self.assertEqual(plan.merge(6, [4], {}), ([1, 2, 3, 4], []))
            self.assertIn("旋转方向无效", log.getvalue())
            plan.include({"review_pages": [1, 2]})
            self.assertEqual(plan.merge(6, [4], {}), ([4], []))
            self.assertIn("核对列表无效", log.getvalue())

    def test_saved_settings_distinguish_upright_progress_from_missing_orientation(self):
        from core.page_draft import pdf_digest, save_progress

        settings = dict(language="en-US", max_edge=1600, columns=1, join_lines=False)
        interrupted, final = self.root / "中断.json", self.root / "恢复.json"
        with redirect_stdout(io.StringIO()), self.assertRaises(KeyboardInterrupt):
            with save_progress(interrupted, pdf_digest(self.path), {}, self.path, self.path.stat(),
                               review_ranges=[[1, 2]], review_settings=settings) as record:
                record({"page": 1, "text": "保留"})
                raise KeyboardInterrupt
        progress = interrupted.with_suffix(".ocr-progress")
        header, text = progress.read_bytes().splitlines()
        info = json.loads(header)
        self.assertEqual(info.pop("review_rotations"), [])
        incomplete = self.root / "方向未知.ocr-progress"
        incomplete.write_bytes(json.dumps(info).encode() + b"\n" + text + b"\n")
        args = ["core.ocr", str(self.path), "--pages", "1-2", "--use-saved-settings", "-o", str(final),
                "--resume-from"]
        with patch.object(ocr, "languages", return_value=["en-US"]), redirect_stdout(io.StringIO()), \
                patch.object(ocr, "recognize_page", return_value="续录") as engine:
            with patch.object(sys, "argv", args + [str(incomplete)]), redirect_stderr(io.StringIO()), \
                    self.assertRaises(SystemExit):
                ocr.main()
            engine.assert_not_called()
            self.assertFalse(final.exists())
            with patch.object(sys, "argv", args + [str(progress)]):
                self.assertEqual(ocr.main(), 0)
        engine.assert_called_once_with(self.path, 2, "en-US", 0, max_edge=1600, columns=1)
        self.assertEqual([row["text"] for row in read_draft(self.path, final)], ["保留", "续录"])
        self.assertTrue(progress.exists())

    def test_partial_manual_retry_cannot_make_unknown_progress_rotations_look_upright(self):
        from core.page_draft import PROGRESS_FORMAT, pdf_digest
        from test_pdf_recovery import SCAN, synthetic_pdf

        pdf = self.root / "混向.pdf"
        pdf.write_bytes(synthetic_pdf([SCAN] * 4))
        settings = dict(language="en-US", max_edge=900, columns=2, join_lines=True)
        prior = self.root / "中断.ocr-progress"
        base = dict(format=PROGRESS_FORMAT, pdf_sha256=pdf_digest(pdf), prior=0,
                    review_ranges=[[1, 4]], review_settings=settings)
        row = dict(page=1, text="人工页")
        for i, flags in enumerate(({}, {"review_rotations": [[4, 45]]}, {"review_rotations": []},
                                   {"review_rotations": [[4, 180]]})):
            prior.write_bytes(b"".join(json.dumps(r).encode() + b"\n" for r in (dict(base, **flags), row)))
            saved = prior.read_bytes()
            new = self.root / f"手工重试{i}.json"
            args = ["core.ocr", str(pdf), "--pages", "2", "--language", "en-US", "--rotate", "90",
                    "--resume-from", str(prior), "-o", str(new)]
            with patch.object(sys, "argv", args), redirect_stdout(io.StringIO()) as log, \
                    patch.object(ocr, "languages", return_value=["en-US"]), \
                    patch.object(ocr, "recognize_page", return_value="补二") as engine:
                self.assertEqual(ocr.main(), 0)
            self.assertEqual(engine.call_args.args[1:], (2, "en-US", 90))
            self.assertEqual(prior.read_bytes(), saved)
            data = json.loads(new.read_bytes())
            self.assertEqual(data["pages"], [row, dict(page=2, text="补二")])
            self.assertEqual(data["review_pages"], [1, 2, 3, 4])
            if i >= 2:
                self.assertEqual(data["review_settings"], settings)
                self.assertEqual(data.get("review_rotations", []), flags["review_rotations"])
                continue
            self.assertIn("方向", log.getvalue())
            self.assertNotIn("review_settings", data)
            args = ["core.ocr", str(pdf), "--pages", "4", "--use-saved-settings",
                    "--resume-from", str(new), "-o", str(self.root / "不能自动续录.json")]
            with patch.object(sys, "argv", args), redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()), \
                    patch.object(ocr, "languages") as languages, self.assertRaises(SystemExit):
                ocr.main()
            languages.assert_not_called()

    def test_large_progress_only_collapses_unanimous_angles_after_validating_the_pdf(self):
        from core.page_draft import PendingReview, pdf_digest, read_progress, save_progress

        settings = dict(language="en-US", max_edge=900, columns=2, join_lines=True)
        digest = pdf_digest(self.path)
        completed = {1: {"page": 1, "text": "人工页"}}
        for angle in (90, 180):
            output = self.root / f"部分{angle}.json"
            pairs = [[n, 90] for n in range(2, 200)] + [[200, angle]]
            with redirect_stdout(io.StringIO()), self.assertRaises(KeyboardInterrupt):
                with save_progress(output, digest, completed, self.path, self.path.stat(),
                                   review_ranges=[[1, 200]], review_rotations=pairs, review_settings=settings) as record:
                    record({"page": 2, "text": "补二"})
                    raise KeyboardInterrupt
            progress = output.with_suffix(".ocr-progress")
            first = progress.read_bytes().splitlines()[0]
            self.assertLessEqual(len(first) + 1, 1024)
            header = json.loads(first)
            self.assertEqual(header["review_settings"], settings)
            self.assertEqual(header.get("review_rotation"), 90 if angle == 90 else None)
            plan = PendingReview()
            rows = read_progress(progress, digest, review=plan)
            self.assertEqual([r["text"] for r in rows], ["人工页", "补二"])
            with redirect_stdout(io.StringIO()):
                self.assertEqual(plan.merge(200, [3], {1, 2})[1], pairs[1:] if angle == 90 else [])
                self.assertEqual(plan.merge(4, [3], {1, 2}), ([3], []))
                if angle == 90:
                    self.assertEqual(plan.merge(200, [3], {1, 2}, use_saved=True)[1], pairs[1:])
                else:
                    with self.assertRaisesRegex(ValueError, "方向"):
                        plan.merge(200, [3], {1, 2}, use_saved=True)

        for bad in ({"review_rotation": True}, {"review_rotation": "90"}, {"review_rotation": 360},
                    {"review_rotation": 90, "review_rotations": [[3, 90]]}):
            plan = PendingReview()
            plan.include(dict(review_ranges=[[1, 3]], review_settings={**settings, "columns": True}, **bad),
                         progress=True)
            with redirect_stdout(io.StringIO()) as log:
                self.assertEqual(plan.merge(3, [2], {1}), ([1, 2, 3], []))
            self.assertIsNone(plan.settings)
            self.assertIn("旋转方向无效", log.getvalue())

    def test_review_metadata_never_displaces_text_at_size_limits(self):
        from core.page_draft import pdf_digest, read_progress, save_progress

        row = {"page": 1, "text": "人工页"}
        normal, edge = self.root / "正常.json", self.root / "边界.json"
        write_draft(self.path, normal, [row])
        size = normal.stat().st_size
        with patch("core.page_draft.MAX_BYTES", size), redirect_stdout(io.StringIO()):
            write_draft(self.path, edge, iter([row]), split=True, review_pages=[1, 2])
            self.assertEqual(read_draft(self.path, edge), [row])
            self.assertNotIn("review_pages", json.loads(edge.read_bytes()))
        digest = pdf_digest(self.path)
        limit = self.root / "保留页码.json"
        write_draft(self.path, limit, [row], review_pages=[1, 2])
        prior = self.root / "无旋转.json"
        with patch("core.page_draft.MAX_BYTES", limit.stat().st_size), redirect_stdout(io.StringIO()):
            write_draft(self.path, prior, [row], review_pages=[1, 2], review_rotations=[[2, 180]])
        self.assertEqual(prior.read_bytes(), limit.read_bytes())
        settings = dict(language="en-US", max_edge=900, columns=2, join_lines=True)
        angled = self.root / "保留方向.json"
        no_settings = self.root / "无设置.json"
        write_draft(self.path, angled, [row], review_pages=[1, 2], review_rotations=[[2, 90]])
        with patch("core.page_draft.MAX_BYTES", angled.stat().st_size), redirect_stdout(io.StringIO()):
            write_draft(self.path, no_settings, [row], review_pages=[1, 2],
                        review_rotations=[[2, 90]], review_settings=settings)
        self.assertEqual(no_settings.read_bytes(), angled.read_bytes())
        with redirect_stdout(io.StringIO()), self.assertRaises(KeyboardInterrupt):
            with save_progress(prior, digest, {}, self.path, self.path.stat(), review_ranges=[[1, 200]],
                               review_rotations=[[p, 180] for p in range(2, 201)]) as record:
                record(row)
                raise KeyboardInterrupt
        header = json.loads(prior.with_suffix(".ocr-progress").read_bytes().splitlines()[0])
        self.assertEqual(header["review_ranges"], [[1, 200]])
        self.assertNotIn("review_rotations", header)
        self.assertNotIn("review_rotation", header)
        many = [[p, p] for p in range(1, 1000, 2)]
        with redirect_stdout(io.StringIO()), self.assertRaises(KeyboardInterrupt):
            with save_progress(normal, digest, {}, self.path, self.path.stat(), review_ranges=many) as record:
                record(row)
                raise KeyboardInterrupt
        progress = normal.with_suffix(".ocr-progress")
        self.assertNotIn("review_ranges", json.loads(progress.read_bytes().splitlines()[0]))
        self.assertEqual(read_progress(progress, digest), [row])

    def test_progress_recovers_redone_pages_and_keeps_other_manual_pages_after_save_failure(self):
        old = self.root / "手工.json"
        write_draft(self.path, old, [{"page": 1, "text": "earlier"}, {"page": 2, "text": "manual"}])
        output = self.root / "更新.json"
        progress = output.with_suffix(".ocr-progress")
        argv = ["core.ocr", str(self.path), "--pages", "1", "--language", "en-US", "-o", str(output)]
        log = io.StringIO()
        with redirect_stdout(log), redirect_stderr(log), patch.object(ocr, "languages", return_value=["en-US"]), \
                patch.object(ocr, "recognize_page", return_value="Private") as engine:
            with patch.object(sys, "argv", argv + ["--resume-from", str(old), "--redo-selected"]), \
                    patch.object(ocr, "write_draft", side_effect=OSError), self.assertRaises(SystemExit):
                ocr.main()
            recovered = self.root / "恢复.json"
            argv[-1:] = [str(recovered), "--resume-from", str(progress)]
            with patch.object(sys, "argv", argv):
                self.assertEqual(ocr.main(), 0)
            self.assertEqual(read_draft(self.path, recovered), [{"page": 1, "text": "Private"},
                                                              {"page": 2, "text": "manual"}])
            argv[7] = str(self.root / "错误.json")
            for invalid in (progress.read_bytes() + b'{"page":1,"text":"duplicate"}\n',
                            progress.read_bytes() + b'{"page":true,"text":"bad"}\n',
                            progress.read_bytes().split(b"\n", 1)[0] + b"\n"):
                bad = self.root / "错误进度.ocr-progress"
                bad.write_bytes(invalid)
                with patch.object(sys, "argv", argv[:-1] + [str(bad)]), self.assertRaises(SystemExit):
                    ocr.main()
            self.path.write_bytes(b"different")
            with patch.object(sys, "argv", argv), self.assertRaises(SystemExit):
                ocr.main()
            engine.assert_called_once()
        self.assertIn("PDF 不匹配", log.getvalue())
        self.assertNotIn("Private", log.getvalue())

    def test_batch_splits_at_page_boundaries_and_resumes_all_parts_in_any_order(self):
        output = self.root / "双页.json"
        second = self.root / "双页-part2-of-2.json"
        new = self.root / "续录.json"
        first_text, second_text = "私密甲" * 12 + '"\\\n', "私密乙" * 12 + "\t"
        argv = ["core.ocr", str(self.path), "--pages", "1-2", "--language", "en-US", "-o", str(output)]
        log = io.StringIO()
        with patch.object(sys, "argv", argv), redirect_stdout(log), redirect_stderr(log), \
                patch("core.page_draft.MAX_BYTES", 300), patch.object(ocr, "languages", return_value=["en-US"]), \
                patch.object(ocr, "recognize_page", side_effect=[first_text, second_text]) as recognize:
            self.assertEqual(ocr.main(), 0)
            self.assertIn("分为 2 份", log.getvalue())
            self.assertIn(second.name, log.getvalue())
            for i, (file, expected) in enumerate([(output, first_text), (second, second_text)], 1):
                self.assertLessEqual(file.stat().st_size, 300)
                self.assertEqual(json.loads(file.read_bytes())["backup_pages"], [1, 2])
                self.assertEqual(read_draft(self.path, file), [{"page": i, "text": expected}])
            argv[-1] = str(new)
            argv.extend(["--resume-from", str(second)])
            recognize.reset_mock()
            with self.assertRaises(SystemExit):
                ocr.main()
            self.assertIn("分份补录稿还缺第 1 页", log.getvalue())
            recognize.assert_not_called()
            self.assertFalse(new.exists())
            argv.extend(["--resume-from", str(output)])
            self.assertEqual(ocr.main(), 0)
            self.assertFalse(new.exists())
            recognize.assert_not_called()
            argv.extend(["--resume-from", str(second)])
            with self.assertRaises(SystemExit):
                ocr.main()
            self.assertIn("都包含第 2 页", log.getvalue())
            recognize.assert_not_called()
            self.assertFalse(new.exists())
        self.assertNotIn("私密", log.getvalue())

    def test_split_identity_takes_precedence_over_pending_review_at_limit(self):
        rows = [dict(page=i, text="正" * 300) for i in (1, 2)]
        with patch("core.page_draft.MAX_BYTES", 1200):
            sample = write_draft(self.path, self.root / "样本.json", rows, split=True)
        limit = sample[0].stat().st_size
        with patch("core.page_draft.MAX_BYTES", limit), redirect_stdout(io.StringIO()) as log:
            first, last = write_draft(self.path, self.root / "修订.json", rows, split=True,
                                      review_pages=[1, 2, 3], review_rotations=[[3, 180]])
        self.assertIn("未附核对列表", log.getvalue())
        versions = {}
        for item, row in zip((first, last), rows):
            self.assertEqual(item.stat().st_size, limit)
            data = json.loads(item.read_bytes())
            self.assertEqual(data["backup_pages"], [1, 2])
            self.assertNotIn("review_pages", data)
            self.assertNotIn("review_rotations", data)
            self.assertEqual(read_draft(self.path, item, backup_ids=versions), [row])
        with self.assertRaisesRegex(ValueError, "不同备份批次"):
            read_draft(self.path, sample[0], backup_ids=versions)

    def test_split_backups_cannot_resume_other_revisions_of_the_same_pages(self):
        def split(name):
            rows = [dict(page=i, text=f"私密{name}" * 100) for i in (1, 2)]
            return write_draft(self.path, self.root / (name + ".json"), rows, split=True)

        with patch("core.page_draft.MAX_BYTES", 1200):
            first, second = split("甲")
            newer, later = split("乙")
        versions = [json.loads(p.read_bytes())["backup_id"] for p in (first, second, newer, later)]
        self.assertRegex(versions[0], r"^[0-9a-f]{32}$")
        self.assertEqual(versions[0], versions[1])
        self.assertEqual(versions[2], versions[3])
        self.assertNotEqual(versions[0], versions[2])
        target = self.root / "恢复.json"
        argv = ["core.ocr", str(self.path), "--pages", "1-2", "--language", "en-US", "-o", str(target),
                "--resume-from", str(later), "--resume-from", str(first)]
        log = io.StringIO()
        with patch.object(sys, "argv", argv), redirect_stdout(log), redirect_stderr(log), \
                patch.object(ocr, "recognize_page") as engine:
            with self.assertRaises(SystemExit):
                ocr.main()
            self.assertIn("不同备份批次", log.getvalue())
            self.assertNotIn("私密", log.getvalue())
            engine.assert_not_called()
            self.assertFalse(target.exists())
            self.assertFalse(target.with_suffix(".ocr-progress").exists())
        data = json.loads(first.read_bytes())
        for malformed in (dict(data, backup_id=None), dict(data, backup_id=32),
                          dict(data, backup_id="a" * 31), {k: v for k, v in data.items() if k != "backup_pages"}):
            target.write_text(json.dumps(malformed), encoding="utf8")
            with self.assertRaises(ValueError):
                read_draft(self.path, target)

    def test_draft_split_checks_all_output_names_before_writing_and_never_replaces_a_part(self):
        output = self.root / "多页.json"
        second = self.root / "多页-part2-of-2.json"
        second.write_bytes(b"existing")
        rows = [{"page": i, "text": "校对稿" * 12} for i in (1, 2)]
        with patch("core.page_draft.MAX_BYTES", 300):
            with self.assertRaises(FileExistsError):
                write_draft(self.path, output, rows, split=True)
            with self.assertRaisesRegex(ValueError, "8 MB"):
                write_draft(self.path, output, rows)
            with self.assertRaisesRegex(ValueError, "第 1 页单独"):
                write_draft(self.path, output, [{"page": 1, "text": "字" * 300}], split=True)
        self.assertEqual(second.read_bytes(), b"existing")
        self.assertFalse(output.exists())

    def test_failure_writing_later_part_leaves_only_progress_and_can_resume_without_ocr(self):
        output = self.root / "双页.json"
        second = self.root / "双页-part2-of-2.json"
        progress, recovered = self.root / "双页.ocr-progress", self.root / "恢复.json"
        original = Path.open
        contents = ["私密第一页" * 8, "私密第二页" * 8]

        def fail(path, *args, **kwargs):
            if path.name == second.name and args[0] == "xb":
                self.assertFalse(output.exists())
                with original(path, "xb") as stream:
                    stream.write(b'{"partial":')
                raise OSError("disk full")
            return original(path, *args, **kwargs)

        argv = ["core.ocr", str(self.path), "--pages", "1-2", "--language", "en-US", "-o", str(output)]
        log = io.StringIO()
        with patch.object(sys, "argv", argv), redirect_stdout(log), redirect_stderr(log), \
                patch("core.page_draft.MAX_BYTES", 300), patch.object(ocr, "languages", return_value=["en-US"]), \
                patch.object(ocr, "recognize_page", side_effect=contents) as engine:
            with patch.object(Path, "open", fail), self.assertRaises(SystemExit):
                ocr.main()
            self.assertEqual(set(self.root.iterdir()), {self.path, progress})
            self.assertIn("--resume-from", log.getvalue())
            before = progress.read_bytes()
            argv[-1:] = [str(recovered), "--resume-from", str(progress)]
            self.assertEqual(ocr.main(), 0)
            self.assertEqual(engine.call_count, 2)
            self.assertEqual(progress.read_bytes(), before)
            saved = read_draft(self.path, recovered) + read_draft(self.path, self.root / "恢复-part2-of-2.json")
            self.assertEqual(saved, [{"page": i, "text": text} for i, text in enumerate(contents, 1)])
        self.assertNotIn("私密", log.getvalue())

    def test_stopped_or_conflicting_publication_preserves_only_external_changes(self):
        paths = [self.root / name for name in ("主稿.json", "第二份.json", "第三份.json")]
        main, second, third = paths
        publish = output_files.publish_files

        def interrupt(sources, output, *, place):
            def move(source, target):
                if target == main:
                    self.assertTrue(second.is_file() and third.is_file())
                    if conflict:
                        third.write_bytes(b"external update")
                        main.write_bytes(b"external file")
                    else:
                        raise KeyboardInterrupt
                place(source, target)
            publish(sources, output, place=move)

        for conflict in (False, True):
            with patch.object(output_files, "publish_files", interrupt), \
                    self.assertRaises(FileExistsError if conflict else KeyboardInterrupt):
                output_files.write_new_files(paths, [b"one", b"two", b"three"])
            self.assertFalse(second.exists())
            if not conflict:
                self.assertEqual(set(self.root.iterdir()), {self.path})
        self.assertEqual(main.read_bytes(), b"external file")
        self.assertEqual(third.read_bytes(), b"external update")

    def test_invalid_range_prevents_recognition_and_interrupt_keeps_completed_pages(self):
        target = self.root / "手动停止.json"
        with patch.object(ocr, "languages", return_value=["en-US"]), \
                patch.object(ocr, "recognize_page", side_effect=["First", KeyboardInterrupt]) as engine:
            with self.assertRaises(ocr.OCRError):
                list(ocr.recognize_pages(self.path, "1,3", "en-US"))
            engine.assert_not_called()
            argv = ["core.ocr", str(self.path), "--pages", "1-2", "--language", "en-US", "-o", str(target)]
            with patch.object(sys, "argv", argv), redirect_stdout(io.StringIO()):
                with patch.object(ocr, "selected_pages", side_effect=KeyboardInterrupt):
                    self.assertEqual(ocr.main(), 130)
                    self.assertFalse(target.exists())
                    engine.assert_not_called()
                self.assertEqual(ocr.main(), 130)
            self.assertEqual(read_draft(self.path, target), [{"page": 1, "text": "First"}])
            self.assertEqual(json.loads(target.read_bytes())["review_pages"], [1, 2])

    def test_resume_preserves_reviewed_pages_without_recognizing_or_overwriting_them(self):
        old, new = self.root / "人工校对.json", self.root / "续录.json"
        reviewed = {"page": 2, "text": "问：修正？答：保密  \n"}
        write_draft(self.path, old, [reviewed])
        saved = old.read_bytes()
        argv = ["core.ocr", str(self.path), "--pages", "1-2,1", "--resume-from", str(old),
                "--language", "en-US", "-o", str(new)]
        log = io.StringIO()
        with patch.object(sys, "argv", argv), redirect_stdout(log), patch.object(ocr, "languages", return_value=["en-US"]), \
                patch.object(ocr, "recognize_page", return_value="Q: New? A: Private") as engine:
            self.assertEqual(ocr.main(), 0)
            engine.assert_called_once_with(self.path, 1, "en-US", 0, max_edge=3000, columns=1)
        self.assertEqual(read_draft(self.path, new), [{"page": 1, "text": "Q: New? A: Private"}, reviewed])
        self.assertEqual(old.read_bytes(), saved)
        self.assertNotIn("保密", log.getvalue())
        self.assertNotIn("Private", log.getvalue())
        argv[5] = str(new)
        argv[-1] = str(self.root / "无变化.json")
        with patch.object(sys, "argv", argv), redirect_stdout(log), patch.object(ocr, "languages") as languages:
            self.assertEqual(ocr.main(), 0)
            languages.assert_not_called()
        self.assertFalse(Path(argv[-1]).exists())
        self.assertIn("没有新增", log.getvalue())

    def test_redo_selected_replaces_only_successful_pages_and_never_changes_original_draft(self):
        old = self.root / "原稿.json"
        original = [{"page": 1, "text": "已校正一"}, {"page": 2, "text": "已校正二"}]
        write_draft(self.path, old, original)
        saved = old.read_bytes()
        argv = ["core.ocr", str(self.path), "--pages", "1-2,1", "--resume-from", str(old), "--redo-selected",
                "--language", "en-US", "--max-edge", "900", "-o"]
        for status, failure in [(1, ocr.OCRError("无文字")), (130, KeyboardInterrupt)]:
            new = self.root / f"合并{status}.json"
            log = io.StringIO()
            with patch.object(sys, "argv", [*argv, str(new)]), redirect_stdout(log), \
                    patch.object(ocr, "languages", return_value=["en-US"]), \
                    patch.object(ocr, "recognize_page", side_effect=["Q: Question? A: Private", failure]) as engine:
                self.assertEqual(ocr.main(), status)
                self.assertEqual([call.args[1] for call in engine.call_args_list], [1, 2])
                self.assertEqual([call.kwargs["max_edge"] for call in engine.call_args_list], [900, 900])
            self.assertNotIn("Private", log.getvalue())
            self.assertIn("更新第 1 页", log.getvalue())
            self.assertEqual(old.read_bytes(), saved)
            self.assertEqual(read_draft(self.path, new), [{"page": 1, "text": "Q: Question? A: Private"}, original[1]])
        same = self.root / "未改动.json"
        with patch.object(sys, "argv", [*argv, str(same)]), redirect_stdout(io.StringIO()), \
                patch.object(ocr, "languages", return_value=["en-US"]), \
                patch.object(ocr, "recognize_page", side_effect=["已校正一", "已校正二"]):
            self.assertEqual(ocr.main(), 0)
        self.assertFalse(same.exists())

    def test_redo_requires_valid_original_and_explicit_selection_before_recognizing(self):
        old, new = self.root / "越界.json", self.root / "新.json"
        write_draft(self.path, old, [{"page": 3, "text": "超出范围"}])
        for extra in ([], ["--resume-from", str(old)], ["--pages", "1"],
                      ["--resume-from", str(old), "--pages", "1"]):
            argv = ["core.ocr", str(self.path), "--redo-selected", *extra, "--language", "en-US", "-o", str(new)]
            with patch.object(sys, "argv", argv), redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()), \
                    patch.object(ocr, "_windows") as engine, self.assertRaises(SystemExit):
                ocr.main()
            engine.assert_not_called()
            self.assertFalse(new.exists())

    def test_resume_validates_draft_and_source_before_ocr_and_keeps_original_on_failures(self):
        old, new = self.root / "原稿.json", self.root / "合并.json"
        argv = ["core.ocr", str(self.path), "--pages", "1", "--resume-from", str(old),
                "--language", "en-US", "-o", str(new)]
        row = {"page": 2, "text": "需保留"}
        different = self.root / "另一份.pdf"
        different.write_bytes(b"another")
        with patch.object(sys, "argv", argv), redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()), \
                patch.object(ocr, "languages", return_value=["en-US"]) as languages, \
                patch.object(ocr, "recognize_page", side_effect=[KeyboardInterrupt, ocr.OCRError("识别失败")]) as engine:
            for i, (pdf, rows) in enumerate([(different, [row]), (self.path, [row, row]),
                                             (self.path, [dict(row, page=3)]), (self.path, [dict(row, text=" ")]),
                                             (self.path, [dict(row, page=True)])]):
                bad = self.root / f"错误{i}.json"
                # 写入器会拒绝坏行。先生成带正确文件摘要的稿件，再模拟损坏或旧版写出的行。
                write_draft(pdf, bad, [row])
                data = json.loads(bad.read_bytes())
                data["pages"] = rows
                bad.write_text(json.dumps(data), encoding="utf-8")
                argv[5] = str(bad)
                with self.assertRaises(SystemExit):
                    ocr.main()
            languages.assert_not_called()
            engine.assert_not_called()
            write_draft(self.path, old, [row])
            argv[5] = str(old)
            self.assertEqual(ocr.main(), 130)
            self.assertEqual(ocr.main(), 1)
            self.assertFalse(new.exists())
            self.assertEqual(read_draft(self.path, old), [row])

    def test_draft_rejects_unpaired_unicode_before_recognition(self):
        path = self.root / "坏稿.json"
        write_draft(self.path, path, [dict(page=1, text="正常")])
        path.write_bytes(path.read_bytes().replace("正常".encode(), b"\\ud800"))
        with self.assertRaisesRegex(ValueError, "第 1 页"):
            read_draft(self.path, path)

    def test_batch_does_not_bind_results_to_a_changed_pdf(self):
        new = self.root / "续录.json"
        argv = ["core.ocr", str(self.path), "--pages", "1", "--language", "en-US", "-o", str(new)]

        def replace(*args, max_edge, columns):
            self.assertEqual(columns, 1)
            self.assertEqual(max_edge, 3000)
            self.path.write_bytes(b"changed")
            return "Q: Test? A: Hidden"

        log = io.StringIO()
        with patch.object(sys, "argv", argv), redirect_stdout(log), redirect_stderr(log), \
                patch.object(ocr, "languages", return_value=["en-US"]), \
                patch.object(ocr, "recognize_page", replace), self.assertRaises(SystemExit):
            ocr.main()
        self.assertIn("原 PDF 发生变更", log.getvalue())
        self.assertNotIn("Hidden", log.getvalue())
        self.assertFalse(new.exists())
        self.assertFalse(new.with_suffix(".ocr-progress").exists())

    def test_cli_no_success_does_not_create_a_draft(self):
        target = self.root / "全部失败.json"
        argv = ["core.ocr", str(self.path), "--pages", "1-2", "--language", "en-US", "-o", str(target)]
        with patch.object(sys, "argv", argv), redirect_stdout(io.StringIO()), \
                patch.object(ocr, "languages", return_value=["en-US"]), \
                patch.object(ocr, "recognize_page", side_effect=ocr.OCRError("无法读取")):
            self.assertEqual(ocr.main(), 1)
        self.assertFalse(target.exists())

    def test_cli_warns_about_missing_keys_without_rewriting_ocr_content(self):
        raw = "问：一题？\n答：原答\n问：二题？\n答 · 隐藏内容"
        log = io.StringIO()
        target = self.root / "保留原文.txt"
        argv = ["core.ocr", str(self.path), "1", "--language", "zh-Hans-CN", "-o", str(target)]
        with patch.object(sys, "argv", argv), redirect_stdout(log), patch.object(ocr, "_windows", return_value=raw):
            self.assertEqual(ocr.main(), 0)
        self.assertIn("第 1 页第 3 行", log.getvalue())
        self.assertNotIn("隐藏内容", log.getvalue())
        self.assertEqual(target.read_text(encoding="utf8").strip(), raw)
