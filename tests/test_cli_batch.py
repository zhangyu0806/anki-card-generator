"""命令行单份 PDF 与多种材料合并导出的回归测试。"""

import io
import json
import runpy
import sqlite3
import sys
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from zipfile import ZipFile

from anki_gen import main
from core.package_index import INDEX_FILE, PackageIndex, fingerprint
from quick_demo import demo_complete_workflow, demo_web_usage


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

    def test_gbk_redirect_only_escapes_unprintable_log_characters(self):
        script = DEMO.parents[1] / "anki_gen.py"
        source = self.root / "题库𠀀.tsv"
        source.write_text("planet\t🪐𠀀 圆形\n", encoding="utf-8")
        argv = [str(script), str(source), "--format", "all", "--output-dir", str(self.output)]
        with io.TextIOWrapper(io.BytesIO(), encoding="gbk") as log, redirect_stdout(log), \
                patch.object(sys, "argv", argv), patch.object(sys, "path", sys.path.copy()):
            with self.assertRaises(SystemExit) as exit_status:
                runpy.run_path(str(script), run_name="__main__")
            self.assertEqual(exit_status.exception.code, 0)
            log.flush()
            self.assertIn(r"题库\U00020000.tsv", log.buffer.getvalue().decode("gbk"))
        [path] = self.output.glob("*.json")
        [note] = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(note["back"], "🪐𠀀 圆形")
        self.assertIn(source.name, note["source"])

    def test_english_prompt_repairs_require_clear_markers_and_one_unchanged_answer(self):
        path = self.root / "deck.tsv"
        items = [
            ("Q. Capital of Italy?", "Rome"), ("Q'. Capital of Japan?", "Tokyo"),
            ("Q · Capital of Peru?", "Lima"), ("Q. Capital of France?", "old"),
            ("Q. Which?", "yes"), ("问 · Which?", "yes"),
            ("Q Factor?", "quality"), ("0 Degrees?", "cold"), ("Q.method?", "value"),
            ("Q. A. Smith?", "name"), ("Q, R?", "variables"), ("Q. Stayed?", "original"),
        ]
        path.write_text("\n".join(q + "\t" + a for q, a in items), encoding="utf8")
        with patch("core.anki_exporter.time", return_value=1750000000):
            old = self.export_notes("old", path)
        [package] = self.output.glob("*.apkg")
        path.write_text("Capital of Italy?\tRome\nCapital of Japan?\tTokyo\nCapital of Peru?\tLima\n"
                        "Capital of France?\tParis\nWhich?\tyes\nFactor?\tquality\nDegrees?\tcold\n"
                        "method?\tvalue\nA. Smith?\tname\nR?\tvariables\nStayed?\toriginal\nQ. Stayed?\toriginal",
                        encoding="utf8")
        flags = ["--previous-file", package, "--changes-only"]
        fresh = self.export_notes("first", path, *flags)
        old_ids = {row[0] for row in old.values()}
        self.assertTrue(old_ids.isdisjoint(row[0] for row in fresh.values()))
        revised = self.export_notes("second", path, *flags, "--repair-ocr-prompts")
        self.assertEqual(set(fresh), set(revised))
        reused = {q: row[0] for q, row in revised.items() if row[0] in old_ids}
        self.assertEqual(reused, {q[q.index("Capital"):]: old[q][0] for q, _ in items[:3]})

    def test_prompt_repair_is_opt_in_keeps_review_ids_and_is_only_exported_once(self):
        text = self.root / "练习.txt"
        text.write_text("问 · 地名？答：京都\n问题．河名？答：长江\n问：保留？答：不变", encoding="utf8")
        with patch("core.anki_exporter.time", return_value=1750000000):
            old = self.export_notes("old", text, "--bidirectional")
        [package] = self.output.glob("*.apkg")
        text.write_text("问：保留？答：不变\n问：地名？答：京都\n问：河名？答：长江", encoding="utf8")
        changes = [text, "--bidirectional", "--changes-only", "--previous-file"]
        default = self.export_notes("default", *changes, package, "--update-answers")
        self.assertNotEqual(default["地名？"][0], old["问 · 地名？"][0])
        changes.insert(1, "--repair-ocr-prompts")
        first = self.export_notes("first", *changes, package, "--limit", "1")
        self.assertEqual(list(first), ["地名？"])
        self.assertEqual(first["地名？"][0], old["问 · 地名？"][0])
        [ref] = self.output.glob("*.ankiref")
        second = self.export_notes("second", *changes, ref)
        self.assertEqual(list(second), ["河名？"])
        self.assertEqual(second["河名？"][0], old["问题．河名？"][0])
        [ref] = self.output.glob("*.ankiref")
        self.output = self.root / "none"
        status, log = self.run_cli(*changes, ref)
        self.assertEqual(status, 0, log)
        self.assertIn("增量收录 0 条", log)
        self.assertFalse(self.output.exists())
        for bad in ([], ["--previous-file", text], ["--previous-file", package, "-t", "cloze"]):
            status, log = self.run_cli(text, "--repair-ocr-prompts", *bad)
            self.assertNotEqual(status, 0)
            self.assertIn("--repair-ocr-prompts", log)

    def test_hiding_prefilled_answers_updates_exact_old_choice_only_once(self):
        from core import AnkiCard, AnkiExporter

        old = AnkiExporter(bidirectional=True)
        old.add_cards([AnkiCard("下列正确的是【B】\nA. 4\nB. 5", "B. 5", "qa", [], ""),
                       AnkiCard("Which? [A] A. X B. Y", "A", "qa", [], ""),
                       AnkiCard("保留？", "普通答案", "qa", [], "")])
        package = self.root / "旧版.apkg"
        with patch("core.anki_exporter.time", return_value=1750000000):
            old.export(str(package))
        text = self.root / "题.txt"
        text.write_text("下列正确的是【B】 A. 4 B. 5 答案：B\n问：保留？答：普通答案", encoding="utf8")
        table = self.root / "题.tsv"
        table.write_text("Which? [A] A. X B. Y\tA", encoding="utf8")
        args = [text, table, "--bidirectional", "--changes-only", "--previous-file"]
        notes = self.export_notes("change", *args, package)
        self.assertEqual(list(notes), ["下列正确的是（ ）<br>A. 4<br>B. 5", "Which? （ ）<br>A. X<br>B. Y"])
        self.assertEqual([row[0] for row in notes.values()], [n.guid for n in old.deck.notes[:2]])
        [ref] = self.output.glob("*.ankiref")
        self.output = self.root / "unchanged"
        status, log = self.run_cli(*args, ref)
        self.assertEqual(status, 0, log)
        self.assertFalse(self.output.exists())

    def test_changes_only_moves_old_inline_cloze_extra_once_without_changing_guid(self):
        from core import AnkiCard, AnkiExporter
        from core.cloze import reveal_cloze

        raw = "欧洲城市{{c2::巴黎}}〔 解析 〕 说明文字"
        path = self.root / "扫描稿.txt"
        path.write_text(raw, encoding="utf-8")
        old = AnkiExporter()
        old.add_cards([AnkiCard(raw, reveal_cloze(raw), "cloze", [], "")])
        package = self.root / "旧版.apkg"
        with patch("core.anki_exporter.time", return_value=1750000000):
            old.export(str(package))
        with patch("core.anki_exporter.time", return_value=1750000001):
            status, log = self.run_cli(path, "--changes-only", "--previous-file", package)
        self.assertEqual(status, 0, log)
        self.assertIn("增量收录 1 条，其中修订答案 0 条", log)
        self.assertIn("1 条填空", log)
        self.assertNotIn("说明文字", log)
        [reference] = self.output.glob("*.ankiref")
        self.assertEqual(PackageIndex(reference).guids, PackageIndex(package).guids)
        self.output = self.root / "再次生成"
        status, log = self.run_cli(path, "--changes-only", "--previous-file", reference)
        self.assertEqual(status, 0, log)
        self.assertIn("没有需要导出", log)
        self.assertFalse(self.output.exists())

    def test_check_counts_before_any_export_and_never_prints_question_or_answer_text(self):
        path = self.root / "题库.txt"
        path.write_text("问：原题？答：隐答\n问：原题？答：隐答\n记住{{c1::甲}}与{{c1::乙}}和{{c4::丙}}\n问：缺答案？",
                        encoding="utf8")
        with patch("anki_gen.export_cards") as export:
            code, log = self.run_cli(path, "--check", "--bidirectional", "--format", "all", "--all-issues")
            self.assertEqual(code, 0, log)
            self.assertIn("预计导出 2 条笔记，Anki 卡片 4 张", log)
            self.assertIn("跳过重复 1 条", log)
            self.assertIn("第 4 行", log)
            for secret in ("题面预览", "原题", "隐答", "记住", "缺答案？"):
                self.assertNotIn(secret, log)
            code, log = self.run_cli(path, "--check", "--format", "flashcards", "--limit", 1)
            self.assertEqual(code, 0)
            self.assertIn("预计导出 1 条笔记。", log)
            self.assertNotIn("Anki 卡片", log)
            export.assert_not_called()
        self.assertFalse(self.output.exists())

    def test_check_applies_revision_and_incremental_limit_without_touching_existing_exports(self):
        path = self.root / "改版.txt"
        path.write_text("问：未改？答：一\n问：订正？答：原值", encoding="utf8")
        self.assertEqual(self.run_cli(path, "--bidirectional")[0], 0)
        package, = self.output.glob("*.apkg")
        before = package.read_bytes(), package.stat().st_mtime_ns
        args = [path, "--previous-file", package, "--bidirectional", "--changes-only", "--update-answers", "--check"]
        self.assertIn("没有需要导出", self.run_cli(*args)[1])
        path.write_text("问：未改？答：一\n问：订正？答：变化\n新增{{c1::甲}}和{{c2::乙}}", encoding="utf8")
        code, log = self.run_cli(*args, "--limit", 1)
        self.assertEqual(code, 0, log)
        self.assertIn("增量收录 1 条，其中修订答案 1 条", log)
        self.assertIn("预计导出 1 条笔记，Anki 卡片 2 张", log)
        self.assertEqual(before, (package.read_bytes(), package.stat().st_mtime_ns))
        self.assertEqual(list(self.output.iterdir()), [package])

    def test_suspicious_clozes_report_note_numbers_without_changing_the_deck(self):
        path = self.root / "复习.txt"
        rows = ["问：开头？答：甲"] + [str(i) + "次{{c1::隐答}}和{{c2::隐答}}" for i in range(6)]
        path.write_text("\n".join(rows), encoding="utf-8")
        for args, count in [((), 5), (("--all-issues",), 6)]:
            code, output = self.run_cli(path, *args)
            self.assertEqual(code, 0, output)
            self.assertIn("6 条填空可能直接提示答案", output)
            self.assertEqual(output.count("不同编号有相同答案"), count)
            self.assertIn("第 2 条笔记", output)
            self.assertNotIn("隐答", output)
            self.assertIn("Anki 卡片 13 张", output)

    def test_all_issues_prints_every_location_even_when_no_cards_are_valid(self):
        path = self.root / "错题.txt"
        path.write_text("{{c0::隐藏答案}}\n" * 8, encoding="utf-8")
        code, short = self.run_cli(path)
        self.assertEqual(code, 1)
        self.assertIn("第 5 行", short)
        self.assertNotIn("第 6 行", short)
        code, full = self.run_cli(path, "--all-issues")
        self.assertEqual(code, 1)
        self.assertIn("跳过 8 处", full)
        for line in range(1, 9):
            self.assertEqual(full.count(f"第 {line} 行"), 1)
        self.assertNotIn("隐藏答案", full)
        self.assertFalse(self.output.exists())

    def test_demo_masks_before_shortening_and_reports_real_anki_counts(self):
        text = "问：合计？答：隐藏甲\n开头{{c2::" + "隐藏乙" * 40 + "}}和{{c2::隐藏丙}}，末尾{{c5::隐藏丁::提示}}"
        output = io.StringIO()
        with patch("pdfplumber.page.Page.extract_text", return_value=text), redirect_stdout(output):
            self.assertTrue(demo_complete_workflow(self.output))
            demo_web_usage()
        log = output.getvalue()
        self.assertIn("笔记 2 条，Anki 卡片 3 张", log)
        self.assertIn("开头［…］和［…］，末尾［…］", log)
        self.assertNotIn("隐藏", log)
        self.assertNotIn("{{c", log)
        self.assertIn("python web/app.py", log)
        self.assertIn("http://127.0.0.1:5000", log)
        [package] = self.output.glob("*.apkg")
        with ZipFile(package) as archive:
            db = archive.extract("collection.anki2", self.root)
        with closing(sqlite3.connect(db)) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM cards").fetchone()[0], 3)

    def test_invalid_deck_name_fails_before_processing_materials_but_not_for_csv(self):
        path = self.root / "单元.txt"
        path.write_text("问：哪一天？答：星期一", encoding="utf-8")
        with patch("anki_gen.generate_batch", side_effect=AssertionError("不应开始读取")):
            status, output = self.run_cli(path, "--deck-name", "父:: ::子", "--format", "all")
            self.assertNotEqual(status, 0)
            self.assertIn("牌组名称", output)
            self.assertFalse(self.output.exists())
        status, output = self.run_cli(path, "--deck-name", "父:: ::子", "--format", "quizlet")
        self.assertEqual(status, 0, output)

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

    def test_source_subdecks_share_one_package_and_preserve_global_ids_and_limits(self):
        a, b, c = (self.root / name for name in ("A.txt", "a.tsv", "C.txt"))
        a.write_text("问：A__B 答：C\n问：共用？答：甲", encoding="utf-8")
        b.write_text("A\tB__C\n共用？\t甲\n季节\t{{c1::春}}和{{c3::秋}}", encoding="utf-8")
        c.write_text("问：超限？答：乙", encoding="utf-8")

        def export(name, *extra):
            self.output = self.root / name
            code, log = self.run_cli(a, b, c, "--deck-name", "课程::复习", "--format", "all",
                                     "--limit", "4", "--bidirectional", *extra)
            self.assertEqual(code, 0, log)
            self.assertIn("Anki 卡片 8 张", log)
            [package] = self.output.glob("*.apkg")
            with ZipFile(package) as archive:
                db = archive.extract("collection.anki2", self.output)
            with closing(sqlite3.connect(db)) as conn:
                decks = json.loads(conn.execute("SELECT decks FROM col").fetchone()[0])
                rows = conn.execute("SELECT guid, flds, did, ord FROM notes JOIN cards ON notes.id=cards.nid "
                                    "ORDER BY notes.id, ord").fetchall()
            return log, [(guid, fields, decks[str(did)]["name"], ordinal) for guid, fields, did, ordinal in rows]

        _, flat = export("flat")
        log, grouped = export("grouped", "--subdecks")
        self.assertIn("课程::复习::a (2)", log)
        self.assertEqual([r[2] for r in flat], ["课程::复习"] * 8)
        self.assertEqual([r[2] for r in grouped], ["课程::复习::A"] * 4 + ["课程::复习::a (2)"] * 4)
        self.assertEqual([(g, f, o) for g, f, _, o in grouped], [(g, f, o) for g, f, _, o in flat])
        self.assertEqual(len({r[0] for r in grouped}), 4)
        self.assertEqual([r[3] for r in grouped[-2:]], [0, 2])
        for ext in ("json", "csv"):
            self.assertEqual(next((self.root / "flat").glob("*." + ext)).read_bytes(),
                             next((self.root / "grouped").glob("*." + ext)).read_bytes())
        code, log = self.run_cli(a, b, "--subdecks", "--format", "quizlet")
        self.assertNotEqual(code, 0)
        self.assertIn("--subdecks", log)

    def test_reverting_to_source_after_a_revision_warns_only_for_exported_rows(self):
        path = self.root / "同名.tsv"
        raw = "水流\t河水\n星球\t旧回答"
        path.write_text(raw, encoding="utf-8")
        code, log = self.run_cli(path)
        self.assertEqual(code, 0, log)
        [first] = self.output.glob("*.apkg")
        self.output = self.root / "revised"
        path.write_text(raw.replace("旧回答", "修订内容"), encoding="utf-8")
        code, log = self.run_cli(path, "--previous-file", first, "--update-answers", "--changes-only")
        self.assertEqual(code, 0, log)
        self.assertNotIn("可能覆盖旧答案", log)
        [previous] = self.output.glob("*.ankiref")
        path.write_text(raw, encoding="utf-8")
        for options, expected in [
            ([], "可能重复新增 1 条，本次收录序号 2"),
            (["--update-answers", "--changes-only", "--limit", 1], "可能覆盖旧答案 1 条，本次收录序号 1"),
            (["--limit", 1], None),
        ]:
            code, log = self.run_cli(path, "--previous-file", previous, "--check", *options)
            self.assertEqual(code, 0, log)
            if expected:
                self.assertIn(expected, log)
            else:
                self.assertNotIn("原材料的标识", log)
            self.assertNotIn("旧回答", log)
            self.assertNotIn("修订内容", log)

    def test_cloze_reversion_uses_actual_positions_after_changes_only_and_limit(self):
        path = self.root / "班车.txt"
        raw = "问：首题？答：原答\n班车从{{c2::北站::起点}}开往{{c5::南站::终点}}"
        path.write_text(raw, encoding="utf-8")
        code, log = self.run_cli(path)
        self.assertEqual(code, 0, log)
        [first] = self.output.glob("*.apkg")
        self.output = self.root / "revised"
        path.write_text(raw.replace("北站", "东站"), encoding="utf-8")
        code, log = self.run_cli(path, "--previous-file", first, "--update-cloze-answers", "--changes-only")
        self.assertEqual(code, 0, log)
        self.assertNotIn("可能覆盖旧答案", log)
        [previous] = self.output.glob("*.ankiref")
        path.write_text(raw, encoding="utf-8")
        for args, position in [([], 2), (["--limit", 1], None), (["--changes-only", "--limit", 1], 1)]:
            code, log = self.run_cli(path, "--previous-file", previous, "--update-cloze-answers", "--check", *args)
            self.assertEqual(code, 0, log)
            if position:
                self.assertIn(f"可能覆盖旧答案 1 条，本次收录序号 {position}", log)
            else:
                self.assertNotIn("原材料的标识", log)
            for word in ("北站", "东站", "起点"):
                self.assertNotIn(word, log)

    def test_package_references_keep_inherited_and_new_ids_through_three_editions(self):
        def build(edition, text, *args):
            self.output = self.root / edition
            source = self.root / (edition + ".txt")
            source.write_text(text, encoding="utf-8")
            code, log = self.run_cli(source, "--bidirectional", *args)
            self.assertEqual(code, 0, log)
            [path] = self.output.glob("*.apkg")
            with ZipFile(path) as archive:
                db = archive.extract("collection.anki2", self.output)
            with closing(sqlite3.connect(db)) as conn:
                ids = {text.split("\x1f")[0]: guid for guid, text in conn.execute("SELECT guid,flds FROM notes")}
            return path, ids, log

        first, old, _ = build("A", "第一章 开始\n问：旧题？答：旧值")
        text = "第二章 增补\n问：旧题？答：订正\n问：新增题？答：新值\n四季{{c2::春}}与{{c5::秋}}"
        second, current, _ = build("B", text, "--previous-file", first, "--update-answers")
        self.assertEqual(old["旧题？"], current["旧题？"])
        self.assertEqual(len(current), 3)
        _, later, log = build("C", text.replace("第二章 增补", "第三章 复习"), "--previous-file", second)
        self.assertEqual(current, later)
        self.assertIn("旧版对照匹配 3 条", log)
        self.assertIn("Anki 卡片 6 张", log)
        self.assertNotIn("订正", log)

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

    def test_mixed_files_keep_argument_order_and_count_distinct_clozes(self):
        text, tsv, csv = (self.root / name for name in ("开头.txt", "填空.tsv", "结尾.csv"))
        text.write_text("问：首题？答：甲", encoding="utf-8-sig")
        tsv.write_text("四季{{c1::春}}、{{c1::夏}}、{{c2::秋}}和{{c4::冬}}\t补充\n", encoding="utf-8")
        csv.write_text('Front,Back\n首题？,甲\n末题？,"乙,丙"\n超限题？,丁\n', encoding="utf-8-sig")

        def extract_text(page):
            return "问：纸质题？答：来自 PDF" if page.page_number == 1 else ""

        with patch("pdfplumber.page.Page.extract_text", extract_text):
            status, output = self.run_cli(text, DEMO, tsv, csv, "--limit", 4, "--bidirectional",
                                          "--format", "all")
        self.assertEqual(status, 0, output)
        [path] = self.output.glob("*.json")
        notes = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual([item["front"] for item in notes],
                         ["首题？", "纸质题？", "四季［…］、［…］、［…］和［…］", "末题？"])
        self.assertIn(text.name, notes[0]["source"])
        self.assertEqual(notes[-1]["back"], "乙,丙")
        [package] = self.output.glob("*.apkg")
        with ZipFile(package) as archive:
            db = archive.extract("collection.anki2", self.root)
        with closing(sqlite3.connect(db)) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM notes").fetchone()[0], 4)
            self.assertEqual(conn.execute("SELECT count(*) FROM cards").fetchone()[0], 9)

    def test_blank_cells_before_table_headers_do_not_create_header_cards(self):
        csv, tsv = self.root / "问题.csv", self.root / "词汇.tsv"
        csv.write_text(',""\nTerm,Definition\nplanet,world\n,\nTerm,Definition\n', encoding="utf-8-sig")
        tsv.write_text('\t\n题面\t答案\nriver\tstream\n""\t""\n题面\t答案\n', encoding="utf-8")
        notes = self.export_notes("empty", csv, tsv)
        self.assertEqual({k: v[1] for k, v in notes.items()}, {"planet": "world", "river": "stream"})

    def test_headerless_csv_and_headered_tsv_preserve_first_data_row(self):
        csv, tsv = self.root / "问题.csv", self.root / "词汇.tsv"
        csv.write_text('第一题,"第一行\n第二行"\n', encoding="utf-8")
        tsv.write_text("题面\t答案\n第二题\t第二个答案\n", encoding="utf-8-sig")
        status, output = self.run_cli(csv, tsv, "--format", "flashcards")
        self.assertEqual(status, 0, output)
        [path] = self.output.glob("*.json")
        notes = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual([(n["front"], n["back"]) for n in notes],
                         [("第一题", "第一行\n第二行"), ("第二题", "第二个答案")])

    def test_full_temporary_database_aborts_all_formats_and_allows_retry(self):
        source = self.root / "原文.tsv"
        source.write_text("planet\tblue\nriver\twater\n", encoding="utf-8")
        connect = sqlite3.connect

        def limited(*args, **kwargs):
            db = connect(*args, **kwargs)
            db.execute("PRAGMA max_page_count=1")
            return db

        with patch("core.anki_exporter.sqlite3.connect", limited):
            status, message = self.run_cli(source, "--format", "all")
        self.assertEqual(status, 1)
        self.assertIn("系统临时目录", message)
        self.assertIn("请勿导入", message)
        self.assertFalse(list(self.output.iterdir()))
        self.assertEqual(self.run_cli(source, "--format", "all")[0], 0)
        self.assertEqual({p.suffix for p in self.output.iterdir()}, {".apkg", ".csv", ".json"})

    def test_damaged_numeric_text_input_stops_all_formats_before_any_file_is_written(self):
        first = self.root / "正常.txt"
        first.write_text("问：城市？答：台北", encoding="utf-8")
        for ext, text, line in (("txt", "问：读数？答：3\x077 kΩ", 1),
                                ("csv", 'Question,Answer\r\n"两行\r\n保密",３\x02７', 3),
                                ("tsv", "题面\t答案\n读数\t3\x1b\x077 kΩ", 2)):
            damaged = self.root / ("读数." + ext)
            damaged.write_bytes(text.encode())
            status, log = self.run_cli(first, damaged, "--format", "all")
            self.assertNotEqual(status, 0)
            self.assertIn(damaged.name, log)
            self.assertIn(f"第 {line} 行的数字间", log)
            self.assertNotIn("保密", log)
            self.assertFalse(list(self.output.glob("*")))

    def test_invalid_utf8_reports_filename_and_aborts_entire_batch(self):
        valid = self.root / "正常.txt"
        valid.write_text("问：首题？答：甲", encoding="utf-8")
        for suffix in ("txt", "tsv", "csv"):
            with self.subTest(suffix=suffix):
                invalid = self.root / f"无法解码.{suffix}"
                invalid.write_bytes(b"\x80\x81")
                status, output = self.run_cli(valid, invalid, "--format", "all")
                self.assertNotEqual(status, 0)
                self.assertIn(invalid.name, output)
                self.assertIn("UTF-8", output.upper())
                self.assertFalse(list(self.output.glob("*")))

    def export_notes(self, folder, *args):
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

    def test_cloze_answer_rotations_are_blocked_only_when_included(self):
        from core.package_index import recover_reference

        old = self.root / "旧版.txt"
        current = self.root / "修订.txt"
        triple = "词对 {{c2::亚洲::甲}} {{c5::台北::乙}} {{c9::东部}} 答：附注"
        old.write_text(triple, encoding="utf8")
        self.export_notes("before", old)
        package, = self.output.glob("*.apkg")
        reference = self.root / "旧版.ankiref"
        reference.write_bytes(recover_reference([package])[0])
        current.write_text("问：保留？答：是\n词对 {{c2::台北::甲}} {{c5::东部::乙}} {{c9::亚洲}} 答：附注",
                           encoding="utf8")
        self.output = self.root / "blocked"
        for previous in (old, package, reference):
            args = (current, "--previous-file", previous, "--update-cloze-answers")
            for options in (("--check",), (), ("--changes-only",)):
                status, log = self.run_cli(*args, *options)
                self.assertNotEqual(status, 0, log)
                self.assertIn("第 2 条笔记的填空答案", log)
                self.assertIn("复习记录", log)
                self.assertNotIn("亚洲", log)
                self.assertFalse(self.output.exists())
        for i, options in enumerate(((), ("--changes-only",))):
            notes = self.export_notes(f"limited{i}", *args, *options, "--limit", 1)
            self.assertEqual(len(notes), 1)
            self.assertIn("保留", next(iter(notes)))

    def test_cloze_layout_conflicts_show_only_the_affected_numbers_in_the_selected_notes(self):
        from core.package_index import recover_reference

        def line(a, b):
            return "甲 {{c2::%s}} 乙 {{c3::%s}} 丙 {{c5::新竹}}" % (a, b)

        old, new = self.root / "旧.txt", self.root / "新.txt"
        keep = "问：保留？答：是\n"
        old.write_text(keep + line("台\u200b北", "新北"), encoding="utf8")
        self.export_notes("base", old)
        package, = self.output.glob("*.apkg")
        ref = self.root / "恢复.ankiref"
        ref.write_bytes(recover_reference([package], compact=True)[0])
        self.output = self.root / "checked"
        for a, b, blocked in (("台\u200b北", "台北", True), ("台北", "台\u200b北", False)):
            new.write_text(keep + "问：新增？答：另题\n" + line(a, b), encoding="utf8")
            for previous in (package, ref):
                args = (new, "--previous-file", previous, "--update-cloze-answers", "--changes-only")
                status, log = self.run_cli(*args, "--check")
                self.assertEqual(status != 0, blocked, log)
                self.assertIn("不可见字符", log)
                self.assertIn("c2 与 c3" if blocked else "c3 与 c2", log)
                self.assertIn("旧对照冲突" if blocked else "第 2 条中，c3 与 c2", log)
                self.assertNotIn("台北", log)
                self.assertNotIn("新竹", log)
                status, log = self.run_cli(*args, "--check", "--limit", 1)
                self.assertEqual(status, 0, log)
                self.assertNotIn("不可见字符", log)

    def test_long_cloze_corrections_check_bounded_pairs_and_warn_for_unverified_history(self):
        from core.package_index import recover_reference

        def line(n, values):
            return f"地名表{n} " + "、".join("{{c%d::%s::地名}}" % (i, v) for i, v in enumerate(values, 1))

        size = (9, 12, 28, 29)
        names = ["Paris", "Berlin", "Seoul"] + [f"Town{i}" for i in range(26)]
        old = self.root / "原文.txt"
        current = self.root / "新版.txt"
        old.write_text("问：保留？答：原文\n" + "\n".join(line(n, names[:n]) for n in size), encoding="utf8")
        self.export_notes("base", old)
        package, = self.output.glob("*.apkg")
        ref = self.root / "累计.ankiref"
        ref.write_bytes(recover_reference([package])[0])
        self.assertEqual(sorted(map(len, PackageIndex(ref).cloze_pairs.values())), [9, 12, 28])
        legacy = json.loads(ref.read_bytes())
        del legacy["cloze_pairs"]
        previous = self.root / "较早.ankiref"
        previous.write_text(json.dumps(legacy), encoding="utf8")
        self.output = self.root / "check"
        for n in size:
            fixed = names[:n]
            fixed[2] = "Oslo"
            for swap in (False, True):
                if swap:
                    fixed[0], fixed[1] = fixed[1], fixed[0]
                current.write_text("问：保留？答：原文\n问：新增？答：另题\n" + line(n, fixed), encoding="utf8")
                for prior in (package, ref, previous):
                    args = (current, "--previous-file", prior, "--update-cloze-answers", "--changes-only")
                    status, log = self.run_cli(*args, "--check")
                    uncertain = prior == previous or n == 29
                    self.assertEqual(status != 0, swap and not uncertain, log)
                    self.assertEqual("无法核实全部编号，本次收录序号 2" in log, uncertain, log)
                    self.assertNotIn("Berlin", log)
        status, log = self.run_cli(*args, "--limit", "1", "--check")
        self.assertEqual(status, 0, log)
        self.assertNotIn("无法核实", log)
        self.assertFalse(self.output.exists())

    def test_quickstart_original_counts_only_the_exported_questions_and_clozes(self):
        args = (DEMO, "--save-original", "--limit", "6", "--bidirectional", "--format", "all")
        status, summary = self.run_cli(*args, "--check")
        self.assertEqual(status, 0, summary)
        self.assertIn("核对稿预计含本批 4 条问答和填空", summary)
        self.assertFalse(self.output.exists())
        status, log = self.run_cli(*args)
        self.assertEqual(status, 0, log)
        self.assertIn("含本批 4 条问答和填空，不含概念卡", log)
        original, = self.output.glob("*_original.json")
        ref, = self.output.glob("*.ankiref")
        from core.package_index import PackageIndex
        self.assertEqual(len(PackageIndex(ref).guids), 6)
        self.assertEqual(len(json.loads(original.read_bytes())["notes"]), 4)

    def test_explicit_original_recovers_exact_native_answers_and_excludes_unexported_material(self):
        from core.package_index import PackageIndex

        old = self.root / "旧版.txt"
        question = "路线 {{c2::Paris::甲}} 与 {{c7::Seoul::乙}} 答：已核对"
        old.write_text(question + "\n问：词义？答：旧答案\n问：保留？答：仅旧包", encoding="utf8")
        self.assertEqual(self.run_cli(old, "--save-original", "--check")[0], 0)
        self.assertFalse(self.output.exists())
        status, log = self.run_cli(old, "--save-original", "--bidirectional")
        self.assertEqual(status, 0, log)
        self.assertIn("明文答案", log)
        pkg, = self.output.glob("*.apkg")
        original, = self.output.glob("*_original.json")
        data = json.loads(original.read_text(encoding="utf8"))
        self.assertEqual(data["notes"][0], {"type": "cloze", "front": question.split(" 答：")[0], "back": "已核对"})
        self.assertTrue(all(set(row) == {"type", "front", "back"} for row in data["notes"]))
        self.assertNotIn(old.name, str(data))
        self.assertFalse(any(g in str(data) for g in PackageIndex(pkg).guids))

        current = self.root / "修订.txt"
        current.write_text(question.replace("Seoul", "Oslo") + "\n问：词义？答：新答案\n问：保留？答：仅旧包\n"
                           "问：超限？答：不应带出", encoding="utf8")
        self.output = self.root / "next"
        args = [current, "--previous-file", pkg, "--previous-original", original, "--update-answers",
                "--update-cloze-answers", "--bidirectional", "--changes-only", "--limit", "2", "--save-original"]
        status, log = self.run_cli(*args)
        self.assertEqual(status, 0, log)
        self.assertIn("2 条旧题答与补充原稿完全一致", log)
        revised, = self.output.glob("*_original.json")
        raw = revised.read_text("utf8")
        self.assertEqual(len(json.loads(raw)["notes"]), 2)
        self.assertIn("{{c7::Oslo::乙}}", raw)
        self.assertIn("新答案", raw)
        for secret in ("Seoul", "旧答案", "仅旧包", "不应带出", "超限"):
            self.assertNotIn(secret, raw)
        previous, = self.output.glob("*.ankiref")
        self.output = self.root / "later"
        current.write_text(question.replace("Seoul", "Rome"), encoding="utf8")
        status, log = self.run_cli(current, "--previous-file", previous, "--previous-original", revised,
                                   "--update-cloze-answers", "--bidirectional")
        self.assertEqual(status, 0, log)
        self.assertIn("1 条旧题答与补充原稿完全一致", log)
        self.assertFalse(list(self.output.glob("*.json")))

    def test_original_requires_consent_a_valid_definition_and_an_exact_package_match(self):
        source = self.root / "题目.txt"
        source.write_text("问：一？答：第一条\n问：二？答：第二条", encoding="utf8")
        self.assertEqual(self.run_cli(source, "--format", "all")[0], 0)
        package, = self.output.glob("*.apkg")
        self.assertFalse(list(self.output.glob("*_original.json")))
        normal, = self.output.glob("*_flashcards.json")
        self.output = self.root / "no-files"
        status, log = self.run_cli(source, "--format", "flashcards", "--save-original")
        self.assertNotEqual(status, 0)
        self.assertIn("Anki 卡包", log)
        bad = self.root / "旧稿.json"
        for raw in (normal.read_bytes(), b"!", b'\xff', b'{"notes":[]}', b'{"format":"other"}',
                    b'{"format":"anki-card-generator/original-v1","notes":[null]}',
                    b'{"format":"anki-card-generator/original-v1","notes":[{"type":"qa","front":"hello","back":"\\ud800"}]}',
                    b'{"format":"anki-card-generator/original-v1","notes":[{"type":"qa","front":"one","back":"secret"}]}'):
            bad.write_bytes(raw)
            status, log = self.run_cli(source, "--previous-file", package, "--previous-original", bad,
                                       "--update-answers")
            self.assertNotEqual(status, 0)
            self.assertNotIn("secret", log)
            self.assertNotIn("Traceback", log)
        with patch("core.original_notes.MAX_BYTES", 32):
            for flags in (["--check"], []):
                status, log = self.run_cli(source, "--save-original", *flags)
                self.assertNotEqual(status, 0)
                self.assertIn("核对稿超过", log)
        self.assertFalse(list(self.output.glob("*")))

    def test_old_original_supplements_only_exact_old_notes_and_never_supplies_new_ids(self):
        from core.package_index import recover_reference

        def line(n, a="Paris", b="Berlin", c="Seoul"):
            values = [a, b, c] + [f"Town{i}" for i in range(4, n + 1)]
            return f"地名表{n} " + "、".join("{{c%d::%s::地名}}" % (i, v) for i, v in enumerate(values, 1))

        source, proof, current = (self.root / name for name in ("旧.txt", "原稿.txt", "新版.txt"))
        source.write_text(line(9) + "\n" + line(12) + "\n问：问候？答：早安", encoding="utf8")
        old = self.export_notes("old", source)
        package, = self.output.glob("*.apkg")
        legacy = json.loads(recover_reference([package])[0])
        del legacy["cloze_pairs"]
        ref = self.root / "早期.ankiref"
        ref.write_text(json.dumps(legacy), encoding="utf8")
        self.output = self.root / "rejected"
        flags = [current, "--previous-file", ref, "--changes-only", "--update-cloze-answers",
                 "--update-answers", "--previous-original", proof]
        proof.write_text(line(9) + "\n" + line(12, c="过时旧答") + "\n问：问候？答：早安\n问：私题？答：保密", encoding="utf8")
        current.write_text("问：新增？答：新增\n" + line(9, "Berlin", "Paris", "Oslo"), encoding="utf8")
        for extra in ([], ["--check"]):
            status, log = self.run_cli(*flags, *extra)
            self.assertNotEqual(status, 0, log)
            self.assertIn("换了编号", log)
            self.assertNotIn("Berlin", log)
        status, log = self.run_cli(*flags, "--check", "--limit", "1")
        self.assertEqual(status, 0, log)
        self.assertNotIn("换了编号", log)
        self.assertFalse(self.output.exists())
        current.write_text("\n".join([line(9, c="Oslo"), line(12, c="Oslo"), "问：问候？答：午安",
                                      "问：私题？答：新答"]), encoding="utf8")
        status, log = self.run_cli(*flags, "--check")
        self.assertEqual(status, 0, log)
        self.assertIn("3 条修订中，2 条旧题答与补充原稿完全一致", log)
        self.assertIn("本次收录序号 2 的旧题答未能用补充原稿核实", log)
        self.assertIn("无法核实全部编号，本次收录序号 2", log)
        self.assertNotIn("过时旧答", log)
        self.assertNotIn("保密", log)
        revised = self.export_notes("delta", *flags)
        self.assertEqual(len(revised), 4)
        for front in (line(9), line(12), "问候？"):
            self.assertEqual(revised[front.replace("Seoul", "Oslo")][0], old[front][0])
        self.assertFalse(any("原稿" in row[-1] for row in revised.values()))
        delta, = self.output.glob("*.ankiref")
        self.assertIsNone(PackageIndex(delta).find_note("qa", ("私题？", "保密")))
        proof.write_text(line(12) + " 答：过时补充", encoding="utf8")
        for extra, error in ((flags, "没有与旧对照完全一致"), (flags[:-2] + ["--previous-original", ref], "TXT"),
                             ([current, "--previous-file", source, "--update-cloze-answers", "--previous-original", proof],
                              "APKG"),
                             ([current, "--previous-file", ref, "--previous-original", proof], "--update-answers")):
            status, log = self.run_cli(*extra, "--check")
            self.assertNotEqual(status, 0, log)
            self.assertIn(error, log)

    def test_multiple_original_snapshots_do_not_drop_an_earlier_swap_check(self):
        from core.package_index import recover_reference

        def route(n):
            values = ["Paris", "Berlin", "Seoul"] + [f"Town{i}" for i in range(4, n + 1)]
            return f"路线{n} " + "、".join("{{c%d::%s}}" % (i, v) for i, v in enumerate(values, 1))

        lines = [route(9), route(12)]
        source = self.root / "材料.txt"
        proofs = []
        for i, text in enumerate([*lines, "\n".join(lines)]):
            source.write_text(text, encoding="utf8")
            self.output = self.root / f"batch{i}"
            status, log = self.run_cli(source, "--save-original")
            self.assertEqual(status, 0, log)
            if i < 2:
                proofs.append(next(self.output.glob("*_original.json")))
        legacy = json.loads(recover_reference([next(self.output.glob("*.apkg"))])[0])
        del legacy["cloze_pairs"]
        ref = self.root / "旧.ankiref"
        ref.write_text(json.dumps(legacy), encoding="utf8")
        self.output = self.root / "out"
        flags = [source, "--previous-file", ref, "--changes-only", "--update-cloze-answers"]
        valid = "\n".join(lines).replace("Seoul", "Oslo")
        swapped = valid.replace("Paris", "Berlin", 1).replace("c2::Berlin", "c2::Paris", 1)
        for a, b in (proofs, proofs[::-1]):
            args = [*flags, "--previous-original", a, "--previous-original", b]
            source.write_text(swapped, encoding="utf8")
            for extra in (["--check"], []):
                status, log = self.run_cli(*args, *extra)
                self.assertNotEqual(status, 0, log)
                self.assertIn("换了编号", log)
                self.assertNotIn("Berlin", log)
            source.write_text(valid, encoding="utf8")
            status, log = self.run_cli(*args, "--check")
            self.assertEqual(status, 0, log)
            self.assertIn("2 条修订中，2 条旧题答与补充原稿完全一致", log)
            self.assertNotIn("无法核实全部编号", log)
        status, log = self.run_cli(*flags, "--previous-original", source, "--previous-original", proofs[1])
        self.assertNotEqual(status, 0, log)
        self.assertIn("JSON", log)
        self.assertFalse(self.output.exists())

    def test_cloze_revisions_keep_one_identity_through_limited_deltas_and_recovered_history(self):
        from core.package_index import recover_reference

        material = self.root / "测量.txt"
        old = "距离 ___ 千米。答：15\n温度{{c2::零}}度\n问：保留？答：原值"
        new = old.replace("15", "16").replace("零", "十")
        material.write_text(old, encoding="utf8")
        rows = self.export_notes("first", material)
        first, = self.output.glob("*.apkg")
        saved = {front[:2]: row[0] for front, row in rows.items()}
        self.assertEqual(len(PackageIndex(first).cloze_prompts), 2)
        material.write_text(new, encoding="utf8")
        option = "--update-cloze-answers"
        for invalid in ((), ("--previous-file", first, "--types", "qa")):
            status, log = self.run_cli(material, option, *invalid, "--check")
            self.assertNotEqual(status, 0)
            self.assertIn(option, log)
        status, log = self.run_cli(material, "--previous-file", first, option, "--check")
        self.assertEqual(status, 0, log)
        self.assertIn("修订答案 2 条", log)
        self.assertNotIn("千米", log)
        history = [first]
        previous = first
        for folder, label in (("second", "距离"), ("third", "温度")):
            delta = self.export_notes(folder, material, "--previous-file", previous, option,
                                      "--changes-only", "--limit", 1)
            self.assertEqual([row[0] for row in delta.values()], [saved[label]])
            package, = self.output.glob("*.apkg")
            history.append(package)
            self.assertEqual(set(PackageIndex(package).cloze_prompts), {saved[label]})
            previous = package.with_suffix(".ankiref")
            self.assertEqual(recover_reference(history), (previous.read_bytes(), 3))
        self.output = self.root / "unchanged"
        status, log = self.run_cli(material, "--previous-file", previous, option, "--changes-only")
        self.assertEqual(status, 0, log)
        self.assertFalse(self.output.exists())

    def test_table_cannot_revise_an_unselected_pdf_page_and_text_only_updates_report_the_old_page(self):
        from test_pdf_recovery import QA, synthetic_pdf

        pdf = self.root / "词典.pdf"
        pdf.write_bytes(synthetic_pdf([b"BT /F 16 Tf 20 420 Td (Q: bank? A: money) Tj ET", QA]))
        self.export_notes("old", pdf)
        [old] = self.output.glob("*.apkg")
        text = self.root / "新词义.tsv"
        text.write_text("bank?\twater\n", encoding="utf-8")
        args = ["--previous-file", old, "--changes-only", "--update-answers", "--limit", 1]
        for i, paths in enumerate(((text, pdf), (pdf, text))):
            self.output = self.root / f"mixed-{i}"
            status, log = self.run_cli(*paths, "--pages", "2", *args)
            self.assertEqual(status, 0, log)
            self.assertIn("1 条旧题所在页未选，已单独保留，本次收录序号 1", log)
            [delta] = self.output.glob("*.apkg")
            self.assertTrue(PackageIndex(old).guids.isdisjoint(PackageIndex(delta).guids))
        self.output = self.root / "text-only"
        status, log = self.run_cli(text, *args, "--check")
        self.assertEqual(status, 0, log)
        self.assertIn("1 条将用文本或表格修订旧 PDF 卡片，本次收录序号 1（旧第 1 页）", log)
        self.assertNotIn("money", log)
        self.assertNotIn("water", log)
        self.assertFalse(self.output.exists())

    def test_changes_only_keeps_new_meanings_when_pdf_files_share_a_page_number(self):
        from test_pdf_recovery import QA, synthetic_pdf

        a, b = self.root / "金融.pdf", self.root / "地理.pdf"
        bank = b"BT /F 16 Tf 20 420 Td (Q: bank? A: money) Tj ET"
        a.write_bytes(synthetic_pdf([bank]))
        b.write_bytes(synthetic_pdf([QA]))
        self.export_notes("first", a, b)
        [ref] = self.output.glob("*.apkg")
        a.write_bytes(synthetic_pdf([bank.replace(b"bank", b"loan")]))
        b.write_bytes(synthetic_pdf([QA + b"\n" + bank.replace(b"money", b"water")]))
        self.output = self.root / "second"
        status, log = self.run_cli(b, a, "--previous-file", ref, "--changes-only", "--update-answers", "--limit", 1)
        self.assertEqual(status, 0, log)
        self.assertIn("1 条与旧题的 PDF 文件名不同或有重名，已单独保留，本次收录序号 1", log)
        [delta] = self.output.glob("*.apkg")
        self.assertTrue(PackageIndex(delta).guids.isdisjoint(PackageIndex(ref).guids))
        self.assertEqual(len(PackageIndex(delta.with_suffix(".ankiref")).entries), 3)

    def test_changes_only_reports_missing_source_for_an_old_package_without_page_numbers(self):
        from test_pdf_recovery import QA, synthetic_pdf

        old = self.root / "old.tsv"
        old.write_text("bank?\tmoney\n", encoding="utf-8")
        self.export_notes("first", old)
        [first] = self.output.glob("*.apkg")
        path = self.root / "词义.pdf"
        path.write_bytes(synthetic_pdf([QA, b"BT /F 16 Tf 20 420 Td (Q: bank? A: water) Tj ET"]))
        self.output = self.root / "second"
        status, log = self.run_cli(path, "--pages", "2", "--previous-file", first,
                                   "--changes-only", "--update-answers", "--limit", 1)
        self.assertEqual(status, 0, log)
        self.assertIn("1 条旧题缺少可核对的 PDF 来源，已单独保留，本次收录序号 1", log)
        self.assertNotIn("条修订缺少旧题页码", log)
        self.assertNotIn("money", log)
        [delta] = self.output.glob("*.apkg")
        self.assertTrue(PackageIndex(first).guids.isdisjoint(PackageIndex(delta).guids))
        self.assertEqual(len(PackageIndex(delta.with_suffix(".ankiref")).entries), 2)
        for limited in (True, False):
            options = ["--limit", "1"] if limited else []
            status, log = self.run_cli(path, "--previous-file", first, "--changes-only", "--update-answers",
                                       "--check", *options)
            self.assertEqual(status, 0, log)
            self.assertEqual("1 条修订缺少旧题页码，本次收录序号 2" in log, not limited, log)
            self.assertNotIn("money", log)
            self.assertNotIn("water", log)

    def test_changes_only_keeps_different_answers_from_disjoint_page_selections(self):
        from test_pdf_recovery import QA, synthetic_pdf

        path = self.root / "词义.pdf"
        bank = b"BT /F 16 Tf 20 420 Td (Q: bank? A: money) Tj ET"
        path.write_bytes(synthetic_pdf([QA + b"\n" + bank, QA + b"\n" + bank.replace(b"money", b"water")]))
        self.export_notes("first", path, "--pages", "1")
        [ref] = self.output.glob("*.ankiref")
        self.output = self.root / "second"
        status, log = self.run_cli(path, "--pages", "2", "--previous-file", ref, "--changes-only",
                                   "--update-answers", "--limit", 1)
        self.assertEqual(status, 0, log)
        self.assertIn("1 条旧题所在页未选，已单独保留，本次收录序号 1", log)
        self.assertIn("0 条同题多答未合并", log)
        [delta] = self.output.glob("*.apkg")
        self.assertTrue(PackageIndex(delta).guids.isdisjoint(PackageIndex(ref).guids))
        self.assertEqual(len(PackageIndex(delta.with_suffix(".ankiref")).entries), 3)

    def test_changes_only_retains_the_old_card_when_its_page_was_selected_but_unreadable(self):
        from test_pdf_recovery import QA, SCAN, synthetic_pdf

        path = self.root / "词义.pdf"
        term = b"BT /F 16 Tf 20 420 Td (Q: bank? A: money) Tj ET"
        path.write_bytes(synthetic_pdf([term, QA]))
        self.export_notes("first", path)
        [first] = self.output.glob("*.apkg")
        path.write_bytes(synthetic_pdf([SCAN, QA + b"\n" + term.replace(b"money", b"water")]))
        self.output = self.root / "second"
        status, log = self.run_cli(path, "--previous-file", first, "--changes-only", "--update-answers")
        self.assertEqual(status, 0, log)
        self.assertIn("1 条跨页改答无法核实旧页，已单独保留，本次收录序号 1（旧第 1 页）", log)
        self.assertNotIn("money", log)
        [delta] = self.output.glob("*.apkg")
        self.assertTrue(PackageIndex(first).guids.isdisjoint(PackageIndex(delta).guids))
        self.assertEqual(len(PackageIndex(delta.with_suffix(".ankiref")).entries), 3)

    def test_limited_reference_only_remembers_actual_exports_and_rejects_the_small_package(self):
        from core.package_index import recover_reference

        path = self.root / "deck.tsv"
        path.write_text("planet\told answer\nriver\ta flow of water\n", encoding="utf8")
        self.export_notes("first", path, "--limit", 1)
        [first] = self.output.glob("*.apkg")
        ref = first.with_suffix(".ankiref")
        self.assertEqual(PackageIndex(first).scope, ("limited",))
        self.assertEqual(PackageIndex(ref).entries, PackageIndex(first).entries)
        self.assertNotIn(fingerprint("river"), ref.read_text())
        self.output = self.root / "bad"
        status, log = self.run_cli(path, "--previous-file", first)
        self.assertEqual(status, 1)
        self.assertIn("限量", log)
        self.assertIn(".ankiref", log)
        self.assertFalse(self.output.exists())
        delta = self.export_notes("second", path, "--previous-file", ref, "--changes-only", "--limit", 2)
        self.assertEqual(list(delta), ["river"])
        [second] = self.output.glob("*.apkg")
        with ZipFile(second) as package:
            self.assertEqual(set(package.namelist()), {"collection.anki2", "media", INDEX_FILE})
            self.assertNotIn(fingerprint("planet"), package.read(INDEX_FILE).decode())
        second_ref = second.with_suffix(".ankiref")
        self.assertEqual(PackageIndex(second).scope, ("changes",))
        self.assertEqual(len(PackageIndex(second_ref).entries), 2)
        self.assertTrue(PackageIndex(first).no_previous)
        self.assertFalse(PackageIndex(second).no_previous)
        self.assertEqual(recover_reference([first, second], from_empty=True), (second_ref.read_bytes(), 2))
        with self.assertRaisesRegex(ValueError, "多份累计对照不能直接合并"):
            recover_reference(iter([ref, second_ref]))
        with self.assertRaisesRegex(ValueError, "第 2 份是累计对照"):
            recover_reference([second, ref])
        self.assertEqual(recover_reference([ref, second]), (second_ref.read_bytes(), 2))
        for term in ("deck.tsv", "planet", "old answer", "a flow of water"):
            self.assertNotIn(term, second_ref.read_text())
        self.output = self.root / "unchanged"
        status, log = self.run_cli(path, "--previous-file", second_ref, "--changes-only")
        self.assertEqual(status, 0, log)
        self.assertIn("没有需要导出", log)
        self.assertFalse(self.output.exists())
        self.export_notes("full", path, "--limit", 2)
        self.assertFalse(list(self.output.glob("*.ankiref")))
        old = self.root / "source.tsv"
        old.write_text("river\ta flow of water", encoding="utf8")
        self.export_notes("raw", path, "--previous-file", old, "--changes-only")
        self.assertFalse(list(self.output.glob("*.ankiref")))
        self.export_notes("raw-limited", path, "--previous-file", old, "--limit", 1)
        [small] = self.output.glob("*.apkg")
        self.assertIn("limited", PackageIndex(small).scope)
        self.assertFalse(PackageIndex(small).no_previous)
        with self.assertRaisesRegex(ValueError, "未用旧版对照"):
            recover_reference([small], from_empty=True)

    @unittest.skipUnless(find_spec("anki"), "需要可选的 Anki Python 后端")
    def test_consecutive_deltas_preserve_review_history_after_revising_the_same_answer_twice(self):
        from anki.collection import Collection, ImportAnkiPackageRequest, ImportAnkiPackageOptions
        from anki.scheduler_pb2 import CardAnswer

        path = self.root / "deck.tsv"
        with closing(Collection(str(self.root / "test.anki2"))) as db:
            def build(folder, text, previous=None, *options):
                path.write_text(text, encoding="utf8")
                args = ["--previous-file", previous, "--update-answers"] if previous else []
                rows = self.export_notes(folder, path, *args, *options)
                [package] = self.output.glob("*.apkg")
                for _ in range(2):
                    db.import_anki_package(ImportAnkiPackageRequest(
                        package_path=str(package), options=ImportAnkiPackageOptions()))
                return package, rows

            initial = "planet\told answer\nriver\ta flow of water\n"
            one, rows = build("a", initial)
            guid = rows["planet"][0]
            cid, did = db.db.first("SELECT c.id,c.did FROM cards c JOIN notes n ON n.id=c.nid WHERE n.guid=?", guid)
            db.decks.select(did)
            item = db.sched.get_queued_cards().cards[0]
            self.assertEqual(item.card.id, cid)
            card = db.get_card(cid)
            card.start_timer()
            db.sched.answer_card(db.sched.build_answer(card=card, states=item.states, rating=CardAnswer.EASY))
            review = "SELECT id,nid,reps,ivl,due FROM cards WHERE id=?"
            state = db.db.first(review, cid)
            history = db.db.all("SELECT * FROM revlog")
            self.assertEqual(len(history), 1)

            revised = initial.replace("old answer", "new answer")
            two, rows = build("b", revised, one)
            self.assertEqual(rows["planet"][0], guid)
            added = revised + "apple\tfruit\n"
            three, rows = build("c", added, two, "--changes-only")
            self.assertEqual(list(rows), ["apple"])
            self.output = self.root / "no-change"
            self.assertEqual(self.run_cli(path, "--previous-file", three, "--changes-only")[0], 1)
            ref = three.with_suffix(".ankiref")
            status, log = self.run_cli(path, "--previous-file", ref, "--update-answers", "--changes-only")
            self.assertEqual(status, 0, log)
            self.assertFalse(self.output.exists())
            latest = added.replace("new answer", "last answer") + "melon\tanother fruit\n"
            four, rows = build("d", latest, ref, "--changes-only", "--limit", 1)
            self.assertEqual(list(rows), ["planet"])
            self.assertEqual(PackageIndex(four).scope, ("changes", "limited"))
            self.assertEqual(rows["planet"][0], guid)
            _, rows = build("e", latest, four.with_suffix(".ankiref"), "--changes-only")
            self.assertEqual(list(rows), ["melon"])
            self.assertEqual(db.note_count(), 4)
            self.assertEqual(db.card_count(), 4)
            self.assertIn("last answer", db.db.scalar("SELECT flds FROM notes WHERE guid=?", guid))
            self.assertEqual(db.db.first(review, cid), state)
            self.assertEqual(db.db.all("SELECT * FROM revlog"), history)

    @unittest.skipUnless(find_spec("anki"), "需要可选的 Anki Python 后端")
    def test_full_export_keeps_local_answer_and_tags_after_delta_and_history_recovery(self):
        from time import time
        from anki.collection import Collection, ImportAnkiPackageRequest, ImportAnkiPackageOptions
        from core.package_index import recover_reference

        path = self.root / "deck.tsv"
        initial = "planet\told answer\nriver\twater\n"
        with closing(Collection(str(self.root / "test.anki2"))) as db:
            def build(name, stamp, text, *args):
                path.write_text(text, encoding="utf8")
                with patch("core.anki_exporter.time", return_value=stamp):
                    self.export_notes(name, path, *args)
                [package] = self.output.glob("*.apkg")
                for _ in range(2):
                    db.import_anki_package(ImportAnkiPackageRequest(
                        package_path=str(package), options=ImportAnkiPackageOptions()))
                return package

            stamp = int(time()) - 60
            first = build("old", stamp, initial)
            nid = db.db.scalar("SELECT id FROM notes WHERE sfld='planet'")
            note = db.get_note(nid)
            note["Back"] = "my local answer"
            note.add_tag("private-study")
            db.update_note(note)
            second = build("delta", stamp + 1, initial + "apple\tfruit\n", "--previous-file", first,
                           "--changes-only")
            self.assertEqual(len(PackageIndex(second).note_versions), 1)
            reference = self.root / "history.ankiref"
            reference.write_bytes(recover_reference([first, second])[0])
            versions = PackageIndex(second.with_suffix(".ankiref")).note_versions
            self.assertEqual(PackageIndex(reference).note_versions, versions)
            latest = initial + "apple\tfruit\npear\tanother fruit\n"
            now = int(time()) + 1
            full = build("full", now, latest, "--previous-file", reference)
            self.assertEqual(db.note_count(), 4)
            self.assertTrue(versions.items() <= PackageIndex(full).note_versions.items())
            self.assertEqual(db.get_note(nid)["Back"], "my local answer")
            self.assertIn("private-study", db.get_note(nid).tags)
            with patch("core.batch.time", return_value=now + 1):
                build("revised", now + 1, latest.replace("old answer", "revised"), "--previous-file", full,
                      "--update-answers")
            self.assertEqual(db.note_count(), 4)
            self.assertEqual(db.get_note(nid)["Back"], "revised")

    def test_renaming_a_source_warns_before_reimport_only_for_included_exact_notes(self):
        old = self.root / "old.tsv"
        old.write_text("planet\tprivate answer\nriver\tstream", encoding="utf8")
        with patch("core.anki_exporter.time", return_value=1750000000):
            self.export_notes("first", old)
        [package] = self.output.glob("*.apkg")
        current = self.root / "today.tsv"
        current.write_text("river\tupdated\nplanet\tprivate answer\napple\tfruit", encoding="utf8")
        self.output = self.root / "next"
        args = [current, "--previous-file", package, "--update-answers"]
        for extra in (["--check"], []):
            code, log = self.run_cli(*args, *extra)
            self.assertEqual(code, 0, log)
            self.assertIn("1 条旧笔记题答相同，但来源或标签有变化，本次收录序号 2", log)
            self.assertIn("--changes-only", log)
            self.assertNotIn("private answer", log)
        for extra in (["--limit", 1], ["--changes-only"]):
            code, log = self.run_cli(*args, "--check", *extra)
            self.assertEqual(code, 0, log)
            self.assertNotIn("来源或标签有变化", log)

    def test_omitted_source_id_is_partial_without_guessing_what_was_imported(self):
        from core.package_index import recover_reference

        old = self.root / "deck.tsv"
        old.write_text("planet\told answer\nriver\ta flow of water", encoding="utf8")
        first = self.export_notes("one", old)
        [original] = self.output.glob("*.apkg")
        current = self.root / "revised.tsv"
        current.write_text("river\ta stream", encoding="utf8")
        self.output = self.root / "two"
        status, log = self.run_cli(current, "--previous-file", old, "--update-answers")
        self.assertEqual(status, 0, log)
        self.assertIn("未生成累计对照", log)
        [partial] = self.output.glob("*.apkg")
        self.assertEqual(PackageIndex(partial).scope, ("subset",))
        self.assertEqual(PackageIndex(partial).guids, {first["river"][0]})
        self.assertFalse(partial.with_suffix(".ankiref").exists())
        current.write_text("planet\tnew answer\nriver\ta stream", encoding="utf8")
        self.output = self.root / "blocked"
        args = ["--update-answers", "--changes-only"]
        status, log = self.run_cli(current, "--previous-file", partial, *args)
        self.assertEqual(status, 1)
        self.assertIn("恢复对照", log)
        self.assertFalse(self.output.exists())

        reference = self.root / "history.ankiref"
        reference.write_bytes(recover_reference([original, partial])[0])
        delta = self.export_notes("three", current, "--previous-file", reference, *args)
        self.assertEqual(list(delta), ["planet"])
        self.assertEqual(delta["planet"][0], first["planet"][0])
        self.export_notes("full", current, "--previous-file", old, "--update-answers")
        self.assertFalse(PackageIndex(next(self.output.glob("*.apkg"))).scope)

    def test_reduced_materials_cannot_erase_an_inherited_identity_from_the_next_comparison(self):
        path = self.root / "deck.tsv"
        path.write_text("planet\told answer\nriver\ta flow of water", encoding="utf8")
        first = self.export_notes("one", path)
        [old] = self.output.glob("*.apkg")
        path.write_text("planet\tchanged answer\nriver\ta flow of water", encoding="utf8")
        self.export_notes("two", path, "--previous-file", old, "--update-answers")
        [full] = self.output.glob("*.apkg")
        path.write_text("apple\tfruit", encoding="utf8")
        self.export_notes("three", path, "--previous-file", full)
        [small] = self.output.glob("*.apkg")
        self.assertEqual(PackageIndex(small).scope, ("subset",))
        self.assertEqual(len(PackageIndex(small).entries), 1)
        self.assertFalse(PackageIndex(small).guids & PackageIndex(full).guids)
        path.write_text("planet\tchanged answer\nriver\ta flow of water\napple\tfruit", encoding="utf8")
        ref = small.with_suffix(".ankiref")
        self.assertEqual(len(PackageIndex(ref).guids), 3)
        restored = self.export_notes("four", path, "--previous-file", ref)
        self.assertEqual(restored["planet"][0], first["planet"][0])
        self.assertFalse(PackageIndex(next(self.output.glob("*.apkg"))).scope)

    def test_unmarked_old_package_requires_an_explicit_full_baseline_before_export(self):
        path = self.root / "deck.tsv"
        path.write_text("planet\told answer", encoding="utf8")
        first = self.export_notes("old", path)
        [original] = self.output.glob("*.apkg")
        self.assertFalse(PackageIndex(original).unmarked)
        old = self.root / "legacy.apkg"
        with ZipFile(original) as package, ZipFile(old, "w") as legacy:
            for file in package.namelist():
                content = package.read(file)
                if file == INDEX_FILE:
                    data = json.loads(content)
                    self.assertEqual(data.pop("scope"), [])
                    content = json.dumps(data)
                legacy.writestr(file, content)
        path.write_text("planet\tnew answer\napple\tfruit", encoding="utf8")
        self.output = self.root / "blocked"
        args = [path, "--previous-file", old, "--update-answers", "--changes-only"]
        status, log = self.run_cli(*args)
        self.assertEqual(status, 1)
        self.assertIn("recover_reference.py", log)
        status, log = self.run_cli(*args, "--check")
        self.assertEqual(status, 0, log)
        self.assertIn("--confirm-legacy-full", log)
        self.assertFalse(self.output.exists())
        rows = self.export_notes("updated", *args, "--confirm-legacy-full")
        self.assertEqual(rows["planet"][0], first["planet"][0])
        [partial] = self.output.glob("*.apkg")
        status, log = self.run_cli(path, "--previous-file", partial, "--confirm-legacy-full")
        self.assertEqual(status, 1)
        self.assertIn("不能单独作为完整对照", log)

    def test_answer_check_validates_the_clock_without_waiting_for_export(self):
        path = self.root / "修订.txt"
        path.write_text("问：地名？答：台北", encoding="utf8")
        with patch("core.anki_exporter.time", return_value=1750000001):
            self.export_notes("old", path)
        package, = self.output.glob("*.apkg")
        self.output = self.root / "after"
        path.write_text("问：地名？答：新北", encoding="utf8")
        args = (path, "--previous-file", package, "--update-answers", "--changes-only")
        with patch("core.batch.sleep") as pause:
            with patch("core.batch.time", return_value=1750000000.25):
                status, log = self.run_cli(*args, "--check")
                self.assertNotEqual(status, 0, log)
                self.assertIn("上次导出时间晚于本机", log)
            with patch("core.batch.time", return_value=1750000001.25):
                status, log = self.run_cli(*args, "--check")
                self.assertEqual(status, 0, log)
                self.assertIn("修订答案 1 条", log)
                self.assertFalse(self.output.exists())
                pause.assert_not_called()
                with patch("core.anki_exporter.time", return_value=1750000002):
                    status, log = self.run_cli(*args)
                self.assertEqual(status, 0, log)
                pause.assert_called_once_with(0.75)
        self.assertEqual(PackageIndex(next(self.output.glob("*.apkg"))).modified, 1750000002)

    def test_future_package_time_only_blocks_exports_that_reuse_its_notes(self):
        path = self.root / "样本.txt"
        path.write_text("问：修改？答：原答", encoding="utf-8")
        with patch("core.anki_exporter.time", return_value=1750000001):
            self.export_notes("before", path)
        [package] = self.output.glob("*.apkg")
        self.output = self.root / "after"
        args = (path, "--previous-file", package, "--changes-only", "--update-answers")
        with patch("core.batch.time", return_value=1749999999.25), patch("core.batch.sleep") as pause:
            status, log = self.run_cli(*args)
            self.assertEqual(status, 0, log)
            self.assertIn("本次未写入文件", log)
            path.write_text("问：新增？答：甲\n问：修改？答：新答", encoding="utf-8")
            status, log = self.run_cli(*args)
            self.assertNotEqual(status, 0)
            self.assertIn("上次导出时间晚于本机", log)
            self.assertFalse(self.output.exists())
            selected = self.export_notes("new", *args, "--limit", 1)
            self.assertEqual(list(selected), ["新增？"])
            pause.assert_not_called()

    def test_changes_only_uses_limit_after_matching_and_exports_the_same_ids_as_a_full_batch(self):
        old, current, more = (self.root / name for name in ("原始.txt", "甲.txt", "乙.tsv"))
        old.write_text("问：首题？答：保持\n问：订正？答：旧答\n问：多义？答：原义", encoding="utf-8")
        current.write_text("问：首题？答：保持\n问：订正？答：新答\n四季{{c2::春}}和{{c5::秋}}", encoding="utf-8")
        more.write_text("首题？\t保持\n多义？\t新义\n新增？\t补充\n多义？\t另解", encoding="utf-8")
        before = self.export_notes("before", old, "--bidirectional")
        [package] = self.output.glob("*.apkg")
        args = (current, more, "--previous-file", package, "--bidirectional", "--subdecks",
                "--update-answers", "--format", "all")
        full = self.export_notes("full", *args, "--limit", 4)
        self.output = self.root / "delta"
        status, log = self.run_cli(*args, "--changes-only", "--limit", 3)
        self.assertEqual(status, 0, log)
        self.assertIn("增量收录 3 条，其中修订答案 1 条", log)
        self.assertIn("甲.txt  收录 2 条，跳过未变 1 条", log)
        self.assertIn("乙.tsv  收录 1 条，跳过未变 0 条，跳过重复 1 条，超出上限 2 条", log)
        self.assertIn("Anki 卡片 6 张", log)
        self.assertNotIn("新答", log)
        self.assertNotIn("春", log)
        [delta] = self.output.glob("*.apkg")
        with ZipFile(delta) as archive:
            db = archive.extract("collection.anki2", self.output)
        with closing(sqlite3.connect(db)) as conn:
            ids = {fields.split("\x1f")[0]: guid for guid, fields in conn.execute("SELECT guid, flds FROM notes")}
        self.assertEqual(ids, {front: values[0] for front, values in full.items() if front != "首题？"})
        self.assertEqual(ids["订正？"], before["订正？"][0])
        self.assertNotEqual(ids["多义？"], before["多义？"][0])
        [export] = self.output.glob("*.json")
        data = json.loads(export.read_text(encoding="utf-8"))
        self.assertEqual([row["front"] for row in data], ["订正？", "四季［…］和［…］", "多义？"])

    def test_changes_only_requires_a_reference_and_writes_nothing_when_every_note_is_unchanged(self):
        path = self.root / "材料.tsv"
        path.write_text("问候\tHello\n", encoding="utf-8")
        code, log = self.run_cli(path, "--changes-only")
        self.assertNotEqual(code, 0)
        self.assertIn("--previous-file", log)
        code, log = self.run_cli(path, "--changes-only", "--previous-file", path, "--format", "all")
        self.assertEqual(code, 0, log)
        self.assertIn("本次未写入文件", log)
        self.assertFalse(self.output.exists())
        empty = self.root / "空白.txt"
        empty.write_text("", encoding="utf-8")
        code, log = self.run_cli(empty, "--changes-only", "--previous-file", path)
        self.assertNotEqual(code, 0)
        self.assertNotIn("本次未写入文件", log)

    def test_reordering_a_concept_and_its_table_copy_creates_no_extra_notes_or_changes(self):
        book, table = self.root / "书.txt", self.root / "表.tsv"
        sentence = "光合作用是植物制造有机物的过程"
        book.write_text(sentence + "。", encoding="utf-8")
        table.write_text("📖 光合作用\t" + sentence, encoding="utf-8")
        for i, (a, b) in enumerate([(book, table), (table, book)]):
            with patch("core.anki_exporter.time", return_value=1750000000):
                before = self.export_notes(f"old{i}", a, b, "--bidirectional")
            [package] = self.output.glob("*.apkg")
            self.assertEqual(len(before), 3)
            for j, ref in enumerate([("--previous-file", a, "--previous-file", b), ("--previous-file", package)]):
                opts = (b, a, "--bidirectional", *ref)
                after = self.export_notes(f"new{i}{j}", *opts)
                self.assertEqual({q: v[:2] for q, v in before.items()}, {q: v[:2] for q, v in after.items()})
                self.assertIn(b.name, after["📖 光合作用"][2])
                self.output = self.root / f"delta{i}{j}"
                status, log = self.run_cli(*opts, "--changes-only")
                self.assertEqual(status, 0, log)
                self.assertIn("本次未写入文件", log)
                self.assertFalse(self.output.exists())

    def test_concept_copied_into_a_table_never_becomes_an_automatic_revision_by_file_order(self):
        book, table, changed = (self.root / name for name in ("书.txt", "表.tsv", "修订.tsv"))
        term, sentence = "📖 光合作用", "光合作用是植物制造有机物的过程"
        book.write_text(sentence + "。", encoding="utf-8")
        table.write_text(term + "\t" + sentence, encoding="utf-8")
        changed.write_text(term + "\t新解释", encoding="utf-8")
        opts = ("--changes-only", "--update-answers", "--bidirectional")
        for i, (first, second) in enumerate(((book, table), (table, book))):
            with patch("core.anki_exporter.time", return_value=1750000000):
                old = self.export_notes(f"mixed{i}", first, second, "--bidirectional")
            [package] = self.output.glob("*.apkg")
            for j, ref in enumerate((("--previous-file", first, "--previous-file", second),
                                     ("--previous-file", package))):
                delta = self.export_notes(f"changed{i}{j}", changed, *opts, *ref, "--limit", 1)
                self.assertNotEqual(delta[term][0], old[term][0])
                self.assertEqual(delta[term][1], "新解释")
            mixed = self.export_notes(f"reverse{i}", first, second, *opts, "--previous-file", changed)
            self.assertEqual(mixed[term], old[term])
            self.assertIn(first.name, mixed[term][2])

    def test_concept_in_a_later_table_stays_protected_across_full_and_incremental_revisions(self):
        book, table = self.root / "书.txt", self.root / "摘录.tsv"
        term, sentence = "📖 光合作用", "光合作用是植物制造有机物的过程"
        book.write_text(sentence + "。", encoding="utf8")
        old = self.export_notes("book", book, "--types", "concept")
        [package] = self.output.glob("*.apkg")
        original_id = old[term][0]
        self.assertEqual(PackageIndex(package).concept_prompts, {original_id: fingerprint(term)})
        table.write_text(term + "\t" + sentence, encoding="utf8")
        exact = self.export_notes("copy", table, "--previous-file", package)
        [copy] = self.output.glob("*.apkg")
        self.assertEqual(exact[term][0], original_id)
        self.assertEqual(PackageIndex(copy).concept_guids, {original_id})

        table.write_text(term + "\t另一种解释", encoding="utf8")
        opts = ["--update-answers", "--changes-only", "--previous-file"]
        other = self.export_notes("other", table, *opts, copy)
        [small] = self.output.glob("*.apkg")
        self.assertNotEqual(original_id, other[term][0])
        self.assertEqual(PackageIndex(small).concept_prompts, {})
        self.assertNotIn(original_id, PackageIndex(small).guids)
        ref = small.with_suffix(".ankiref")
        self.assertEqual(PackageIndex(ref).conflicts, {fingerprint(term)})
        table.write_text(term + "\t新解释", encoding="utf8")
        third = self.export_notes("third", table, *opts, ref)
        self.assertEqual(len({original_id, other[term][0], third[term][0]}), 3)
        table.write_text(term + "\t另一种解释", encoding="utf8")
        status, log = self.run_cli(table, *opts, ref)
        self.assertEqual(status, 0, log)
        self.assertIn("没有需要导出", log)

    def test_limit_and_changes_only_agree_when_two_questions_share_the_legacy_first_option(self):
        old, new = self.root / "old.txt", self.root / "new.txt"
        old.write_text("问：另一题？答：旧值", encoding="utf-8")
        new.write_text("问：哪些是质数？\nA: 4\nB: 7\n答案：B\n问：哪些是质数？\nA: 4\nB: 5\n答案：B", encoding="utf-8")
        args = (new, "--bidirectional")
        full = self.export_notes("full", *args)
        self.assertEqual(len(full), 2)
        first = next(front for front in full if "7" in front)
        for name, options in (("limit", ()), ("ref", ("--previous-file", old)),
                              ("delta", ("--previous-file", old, "--changes-only"))):
            limited = self.export_notes(name, *args, "--limit", 1, *options)
            self.assertEqual(limited, {first: full[first]})

    def test_reference_reserves_colliding_guids_even_if_the_old_question_was_removed(self):
        old, new = self.root / "old.tsv", self.root / "new.tsv"
        old.write_text("left\tmiddle__right\n不变\t原答\n", encoding="utf-8")
        new.write_text("left__middle\tright\n不变\t原答\n", encoding="utf-8")
        before = self.export_notes("before", old, "--bidirectional")
        args = (new, "--bidirectional", "--previous-file", old)
        after = self.export_notes("after", *args)
        limited = self.export_notes("limited", *args, "--limit", 1)
        self.assertNotEqual(before["left"][0], after["left__middle"][0])
        self.assertEqual(before["不变"][0], after["不变"][0])
        self.assertEqual(limited["left__middle"], after["left__middle"])

    def test_page_selection_precedes_dedup_and_limit_without_losing_original_page_ids(self):
        pages = {1: "第一章 练习\n问：重复？答：甲\n{{c0::范围之外}}", 2: "1.1 小节",
                 3: "问：重复？答：甲\n问：所选题？答：乙", 4: "问：第三题？答：丙", 6: "问：第六题？答：丁"}
        seen = []

        def extract(page):
            seen.append(page.page_number)
            return pages.get(page.page_number, "")

        with patch("pdfplumber.page.Page.extract_text", extract):
            selected = self.export_notes("selected", DEMO, "--pages", "6，3-4,4,3", "--limit", 3, "--format", "all")
            self.assertEqual(seen, list(range(1, 7)))
            [path] = self.output.glob("*.json")
            records = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual([r["source"] for r in records], ["第3页", "第3页", "第4页"])
            self.assertTrue(all(r["tags"] == ["第一章 练习", "1.1 小节"] for r in records))
            self.assertEqual(list(selected), ["重复？", "所选题？", "第三题？"])
            self.assertEqual(selected["重复？"][2], "第3页")
            whole = self.export_notes("whole", DEMO)
            self.assertEqual(whole["所选题？"][0], selected["所选题？"][0])
            matched = self.export_notes("matched", DEMO, "--pages", "3", "--previous-file", DEMO)
            self.assertEqual(matched["重复？"][0], whole["重复？"][0])
            self.assertEqual(matched["重复？"][2], "第3页")

    def test_only_partial_page_ranges_require_a_separate_reference(self):
        def extract(page):
            return f"问：第{page.page_number}题？答：内容"

        with patch("pdfplumber.page.Page.extract_text", extract):
            first = self.export_notes("first", DEMO, "--pages", "1")
            [package] = self.output.glob("*.apkg")
            ref = package.with_suffix(".ankiref")
            self.assertEqual(PackageIndex(package).scope, ("pages",))
            self.assertEqual(PackageIndex(ref).guids, {first["第1题？"][0]})
            self.assertNotIn(fingerprint("第2题？"), ref.read_text())
            self.output = self.root / "bad"
            status, log = self.run_cli(DEMO, "--previous-file", package)
            self.assertEqual(status, 1)
            self.assertIn("选页", log)
            self.assertFalse(self.output.exists())
            second = self.export_notes("second", DEMO, "--pages", "1-3", "--previous-file", ref,
                                       "--changes-only", "--limit", 1)
            [package] = self.output.glob("*.apkg")
            self.assertEqual(PackageIndex(package).scope, ("changes", "limited", "pages"))
            self.assertEqual(list(second), ["第2题？"])
            ref = package.with_suffix(".ankiref")
            self.assertEqual(len(PackageIndex(ref).guids), 2)
            full = self.export_notes("full", DEMO, "--pages", "1-11", "--previous-file", ref)
            self.assertEqual(len(full), 11)
            for front, note in {**first, **second}.items():
                self.assertEqual(full[front], note)
            self.assertFalse(PackageIndex(next(self.output.glob("*.apkg"))).scope)

    def test_independent_ranges_count_only_pdfs_and_match_their_original_selected_pages(self):
        first, second = self.root / "甲.pdf", self.root / "乙.PDF"
        for path in (first, second):
            path.write_bytes(DEMO.read_bytes())
        table = self.root / "词表.tsv"
        table.write_text("词条\t释义", encoding="utf-8")

        def extract(page):
            name = Path(page.pdf.stream.name).stem
            return f"问：{name}题？答：{name}" if page.page_number in (1, 2, 3, 4) else ""

        docs = (first, table, second)
        previous = ("--previous-file", first, "--previous-file", table, "--previous-file", second)
        with patch("pdfplumber.page.Page.extract_text", extract):
            old = self.export_notes("old", *docs, "--pages", "3|2-4", "--bidirectional")
            current = self.export_notes("new", *docs, "--pages", " * ｜ 4 ", "--bidirectional")
            updated = self.export_notes("again", *docs, "--pages", "*|4", "--bidirectional",
                                        *previous, "--previous-pages", "3|2-4")
        self.assertEqual([r[2] for r in old.values()], ["甲.pdf · 第3页", "词表.tsv", "乙.PDF · 第2页"])
        self.assertEqual([r[2] for r in current.values()], ["甲.pdf · 第1页", "词表.tsv", "乙.PDF · 第4页"])
        self.assertEqual([r[2] for r in updated.values()], [r[2] for r in current.values()])
        self.assertEqual([r[0] for r in updated.values()], [r[0] for r in old.values()])
        self.assertNotEqual(old["甲题？"][0], current["甲题？"][0])
        self.assertNotEqual(old["乙题？"][0], current["乙题？"][0])

    def test_mismatched_or_empty_pdf_groups_and_late_out_of_range_pages_abort_the_batch(self):
        second = self.root / "第二本.pdf"
        second.write_bytes(DEMO.read_bytes())
        for ranges, error in [("1|2|3", "2 份"), ("3|", "留空"), ("|2", "留空"), ("2|12", "第二本.pdf")]:
            with self.subTest(ranges=ranges):
                code, log = self.run_cli(DEMO, second, "--pages", ranges, "--limit", 1)
                self.assertNotEqual(code, 0)
                self.assertIn(error, log)
                self.assertFalse(self.output.exists())

    def test_reference_page_range_matches_only_original_selected_occurrences(self):
        pages = {1: "问：重复？答：甲\n季节{{c2::春}}和{{c3::秋}}\n问：改答？答：另一答",
                 3: "问：重复？答：甲\n季节{{c2::春}}和{{c3::秋}}\n问：改答？答：旧答",
                 5: "问：重复？答：甲\n季节{{c2::春}}和{{c3::秋}}\n问：改答？答：新答"}
        with patch("pdfplumber.page.Page.extract_text", lambda page: pages.get(page.page_number, "")):
            old = self.export_notes("selected", DEMO, "--pages", 3)
            args = (DEMO, "--pages", 5, "--previous-file", DEMO, "--update-answers")
            whole = self.export_notes("all", *args)
            new = self.export_notes("matched", *args, "--previous-pages", "3，3-4")
            self.assertEqual({key: row[0] for key, row in old.items()}, {key: row[0] for key, row in new.items()})
            self.assertTrue(all(new[k][0] != whole[k][0] for k in new))
            self.assertEqual(new["改答？"][1:], ("新答", "第5页"))
            self.assertEqual(len(new), 3)

    def test_previous_pages_require_a_valid_reference_pdf_before_export(self):
        text = self.root / "source.txt"
        text.write_text("问：一？答：二", encoding="utf-8")
        for old in ([], ["--previous-file", text], ["--previous-pdf", DEMO]):
            code, output = self.run_cli(text, *old, "--previous-pages", 12)
            self.assertNotEqual(code, 0)
            self.assertIn("旧版", output)
            self.assertFalse(self.output.exists())

    def test_page_range_rejects_invalid_and_out_of_bounds_values_before_export(self):
        text = self.root / "notes.txt"
        text.write_text("问：文本题？答：有效答案", encoding="utf-8")
        for docs, pages in [([text], "3"), ([text, DEMO], "0"), ([DEMO], "3-1"), ([DEMO], "1,,3"),
                            ([DEMO], "1..2"), ([DEMO], "1-999999999"), ([DEMO], "3,12")]:
            with self.subTest(pages=pages):
                status, output = self.run_cli(*docs, "--pages", pages)
                self.assertNotEqual(status, 0)
                self.assertIn("PDF 页码", output)
                self.assertFalse(self.output.exists())

    def test_mixed_previous_file_flags_preserve_first_source_identity(self):
        old_tsv, old_pdf = self.root / "旧版.tsv", self.root / "旧版.pdf"
        new_tsv, new_pdf = self.root / "新版.tsv", self.root / "新版.pdf"
        old_tsv.write_text("同题？\t甲\n已删除？\t旧版独有\n", encoding="utf-8")
        new_tsv.write_text("同题？\t甲\n", encoding="utf-8")
        for path in (old_pdf, new_pdf):
            path.write_bytes(DEMO.read_bytes())

        def extract_text(page):
            number = 2 if Path(page.pdf.stream.name) == old_pdf else 5
            return "问：同题？答：甲\n问：纸质题？答：乙" if page.page_number == number else ""

        with patch("pdfplumber.page.Page.extract_text", extract_text):
            old = self.export_notes("before", old_tsv, old_pdf)
            new = self.export_notes("after", new_pdf, new_tsv,
                                    "--previous-file", old_tsv, "--previous-pdf", old_pdf)
            swapped = self.export_notes("swapped", new_pdf, new_tsv,
                                        "--previous-pdf", old_pdf, "--previous-file", old_tsv)
        self.assertEqual(old["同题？"][2], old_tsv.name)
        self.assertIn("已删除？", old)
        self.assertEqual(set(new), {"同题？", "纸质题？"})
        self.assertNotEqual(swapped["同题？"][0], new["同题？"][0])
        for front in new:
            self.assertEqual(new[front][0], old[front][0])
            self.assertEqual(new[front][2], f"{new_pdf.name} · 第5页")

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

        with patch("pdfplumber.page.Page.extract_text", extract_text):
            old = self.export_notes("before", first, second)
            new = self.export_notes("after", latest, "--previous-pdf", first, "--previous-pdf", second)
        self.assertEqual(set(old), {"首题？", "已删除？", "修订题？", cloze})
        self.assertEqual(set(new), {"首题？", "修订题？", cloze})
        for front in ("首题？", cloze):
            self.assertEqual(new[front][0], old[front][0])
        self.assertNotEqual(new["修订题？"][0], old["修订题？"][0])
        self.assertEqual(new["修订题？"][1], "新答案")
        self.assertEqual({source for _, _, source in new.values()}, {"第5页"})

    def test_optional_answer_revision_requires_unique_prompts_before_applying_the_limit(self):
        old, new = self.root / "old.tsv", self.root / "new.tsv"
        old.write_text("可更正\t旧答\n多义\t原义\n", encoding="utf-8")
        new.write_text("可更正\t新答\n多义\t新义一\n多义\t新义二\n", encoding="utf-8")
        before = self.export_notes("before", old)
        after = self.export_notes("after", new, "--previous-file", old, "--update-answers", "--limit", 2)
        self.assertEqual(after["可更正"][:2], (before["可更正"][0], "新答"))
        self.assertNotEqual(after["多义"][0], before["多义"][0])
        for args in [(), ("--previous-file", old, "--types", "cloze")]:
            status, message = self.run_cli(new, "--update-answers", *args)
            self.assertNotEqual(status, 0)
            self.assertIn("--update-answers", message)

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
        self.assertIn("未提取到文字", output)
        self.assertFalse(self.output.exists())
