"""用本机已有的 Playwright Chromium 做可选的离线界面回归。"""

import csv
import json
import os
import re
import threading
import unittest
from contextlib import ExitStack, closing
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from werkzeug.serving import make_server

from web.app import app


def fulfill_page_json(route, data):
    body = data if isinstance(data, bytes) else json.dumps(data, ensure_ascii=False).encode()
    fulfill_page_bytes(route, body, "application/json")


def fulfill_page_bytes(route, body, mime_type):
    """模拟已核对来源和字节的响应，继续检验页码、正文和检查结果自身是否有效。"""
    import hashlib

    route.fulfill(body=body, content_type=mime_type,
                  headers={"X-Anki-Batch": route.request.headers["x-anki-batch"],
                           "X-Anki-Result-SHA256": hashlib.sha256(body).hexdigest()})


def page_record(key, item):
    """构造字节正确的逐页响应，以便独立测试页内结构和解码。"""
    import hashlib

    data = json.dumps(item, ensure_ascii=False)
    digest = hashlib.sha256(data.encode()).hexdigest()
    return (json.dumps(dict(batch=key, sha256=digest, data=data), ensure_ascii=False) + "\n").encode()


def fulfill_pages(route, rows):
    key = route.request.headers["x-anki-page-batch"]
    route.fulfill(content_type="application/x-ndjson", body=b"".join(page_record(key, item) for item in rows))


def open_local_app(page):
    from playwright.sync_api import Error

    # Windows 可能分配 Chromium 保留端口。按实际拒绝原因释放并重选，不重试应用错误。
    for attempt in range(10):
        with ExitStack() as cleanup:
            # 与双击启动时相同，长请求期间仍可查询进度或停止该批次。
            server = make_server("127.0.0.1", 0, app, threaded=True)
            cleanup.callback(server.server_close)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            cleanup.callback(thread.join)
            cleanup.callback(server.shutdown)
            base = f"http://127.0.0.1:{server.server_port}/"
            page.route("**/*", lambda r: r.continue_() if r.request.url.startswith(base) else r.abort())
            cleanup.callback(page.unroute, "**/*")
            try:
                page.goto(base)
            except Error as exc:
                if "net::ERR_UNSAFE_PORT" not in str(exc) or attempt == 9:
                    raise
            else:
                return cleanup.pop_all()


@unittest.skipUnless(os.environ.get("ANKI_BROWSER_TESTS") == "1", "设置 ANKI_BROWSER_TESTS=1 启用浏览器测试")
class BrowserTests(unittest.TestCase):
    def setUp(self):
        from playwright.sync_api import sync_playwright

        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        config = patch.dict(app.config, TESTING=True, UPLOAD_FOLDER=self.root / "uploads",
                            OUTPUT_FOLDER=self.root / "output")
        config.start()
        self.addCleanup(config.stop)
        pw = sync_playwright().start()
        self.addCleanup(pw.stop)
        browser = pw.chromium.launch(headless=True)
        self.addCleanup(browser.close)
        self.page = browser.new_page(viewport={"width": 390, "height": 844})
        self.page.set_default_timeout(6000)
        self.addCleanup(open_local_app(self.page).close)

    def test_startup_requires_all_local_scripts_before_accepting_materials_and_can_retry(self):
        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 568})
        self.assertTrue(loc("#startupPanel").is_hidden())
        scripts = loc("script[src]").evaluate_all("items => items.map(s => new URL(s.src).pathname)")
        self.assertIn("/static/batch-progress.js", scripts)
        errors, posted = [], []
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.on("request", lambda r: posted.append(r.url) if r.method == "POST" else None)

        def unavailable():
            page.reload()
            self.assertIn("没有完整载入", loc("#startupStatus").inner_text())
            self.assertTrue(loc("#startupPanel").is_visible())
            self.assertTrue(loc("#uploadArea").is_hidden())
            self.assertTrue(loc("#pasteSummary").is_hidden())
            self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)
            retry = loc("#startupPanel a").bounding_box()
            hint = loc("#startupPanel > p").bounding_box()
            self.assertGreaterEqual(retry["y"], hint["y"] + hint["height"])
            self.assertGreaterEqual(retry["height"], 44)

        for path in scripts:
            with self.subTest(path=path):
                page.route("**" + path, lambda route: route.abort(), times=1)
                unavailable()
        # 网络返回成功，但实际脚本被替换为一段可运行的旧内容。
        page.route("**/static/batch-progress.js", lambda route: route.fulfill(
            content_type="application/javascript", body="window.wrongVersion = true;"), times=1)
        unavailable()
        self.assertFalse(page.evaluate("window.wrongVersion"))
        self.assertFalse(posted)
        loc("#startupPanel a").click()
        loc("#uploadArea").wait_for()
        self.assertTrue(loc("#startupPanel").is_hidden())
        loc("#pasteSummary").click()
        loc("#sourceText").fill("问：重新载入？答：成功")
        with page.expect_response("**/check") as result:
            loc("#checkBtn").click()
        self.assertEqual(result.value.json()["stats"]["notes_generated"], 1)
        self.assertEqual(len(posted), 1)
        self.assertFalse(errors)

    def test_disabled_javascript_shows_instructions_before_any_material_is_selected(self):
        with closing(self.page.context.browser.new_context(java_script_enabled=False)) as context:
            page = context.new_page()
            with open_local_app(page):
                self.assertTrue(page.locator("#startupPanel").is_visible())
                self.assertIn("JavaScript", page.locator("#startupPanel").inner_text())
                self.assertTrue(page.locator("#uploadArea").is_hidden())
                self.assertTrue(page.locator("#pasteSummary").is_hidden())

    def can_leave(self):
        return self.page.evaluate("() => dispatchEvent(new Event('beforeunload', {cancelable:true}))")

    @unittest.skipUnless(find_spec("anki"), "需要可选的 Anki Python 后端")
    def test_imported_review_templates_keep_indentation_and_fit_narrow_screens(self):
        from anki.collection import Collection, ImportAnkiPackageRequest, ImportAnkiPackageOptions
        from core import AnkiCard, export_cards

        code = "if ready:\n    one()\n    if valid:\n        two()"
        long_word = "id_" + "x" * 96
        cards = [AnkiCard("缩进", code, "qa", [], "程序.tsv"),
                 AnkiCard("a   b", long_word, "qa", [], "词汇.tsv"),
                 AnkiCard("cloze    {{c1::hidden}}   test", "row   2", "cloze", [], "练习.txt")]
        paths = export_cards(cards, output_dir=str(self.root), bidirectional=True, output_format="apkg")
        page = self.page
        page.set_viewport_size({"width": 320, "height": 520})
        with closing(Collection(str(self.root / "review.anki2"))) as col:
            col.import_anki_package(ImportAnkiPackageRequest(
                package_path=str(paths["apkg"]), options=ImportAnkiPackageOptions()))
            self.assertEqual((col.note_count(), col.card_count()), (3, 5))
            for cid in col.db.list("select id from cards"):
                card = col.get_card(cid)
                note = card.note()
                for front, html in [(True, card.question()), (False, card.answer())]:
                    page.set_content('<!doctype html><body class="card"><div id="qa">' + html + '</div></body>')
                    text = page.locator("#qa").inner_text()
                    self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)
                    if "Text" in note:
                        self.assertIn("cloze    ", text)
                        self.assertIn("   test", text)
                        self.assertEqual("hidden" in text, not front)
                        if not front:
                            self.assertIn("row   2", text)
                    else:
                        prompt, answer = ("缩进", code) if note["Front"] == "缩进" else ("a   b", long_word)
                        self.assertIn(answer if card.ord else prompt, text)
                        if not front:
                            self.assertIn(prompt if card.ord else answer, text)

    def test_check_batch_can_repair_before_export_and_recheck_while_retaining_edits(self):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 520})
        loc = page.locator
        pdf = Path(__file__).resolve().parents[1] / "examples" / "demo_ai_textbook.pdf"
        loc("#fileInput").set_input_files(pdf)
        loc("#pageRange").fill("1-2")
        loc("#bidirectional").check()
        with patch("pdfplumber.page.Page.extract_text", lambda p: "问：已有？答：隐答" if p.page_number == 1 else ""):
            loc("#checkBtn").click()
            loc("#checkResult").filter(has_text="1 条笔记，Anki 卡片 2 张").wait_for()
            self.assertNotIn("隐答", loc("#checkResult").inner_text())
            self.assertTrue(loc("#result").is_hidden())
            loc("#checkResult .pdf-issue-link").click()
            loc("#pageTextValue").fill("新增{{c1::秘密}}和{{c3::隐藏}}")
            loc("#applyPageText").click()
            self.assertTrue(loc("#checkResult").is_hidden())
            loc("#checkBtn").click()
            loc("#checkResult").filter(has_text="2 条笔记，Anki 卡片 4 张").wait_for()
            self.assertFalse(any((self.root / "output").glob("*")))
            loc("#generateBtn").click()
            loc("#openEditor").click()
            loc("#editor").wait_for()
            self.assertTrue(loc("#includeNote").is_checked())
            loc("#includeNote").uncheck()
            loc("#saveNotes").click()
            loc("#editor").wait_for(state="hidden")
            self.assertEqual(loc("#statNotes").inner_text(), "1")
            url = loc("#downloadButtons a").get_attribute("href")
            before = list((self.root / "output").iterdir())
            loc("#checkBtn").click()
            loc("#checkResult").filter(has_text="1 条笔记，Anki 卡片 2 张").wait_for()
            self.assertIn("已计入", loc("#checkResult").inner_text())
            self.assertEqual(loc("#downloadButtons a").get_attribute("href"), url)
            self.assertEqual(list((self.root / "output").iterdir()), before)
            self.assertTrue(loc("#result").is_visible())
            self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)
            loc("#cardLimit").fill("1")
            self.assertTrue(loc("#checkResult").is_hidden())
            loc("#checkBtn").click()
            loc("#checkResult").filter(has_text="未套用上次编辑").wait_for()
            self.assertEqual(loc("#downloadButtons a").get_attribute("href"), url)

    def test_table_progress_recovers_from_transport_failure_without_reposting_the_batch(self):
        from core import pasted_table

        page, loc = self.page, self.page.locator
        checks, polls = [], []
        resume = threading.Event()
        original = pasted_table._track_answers

        def hold(questions, row, literal, group):
            if row[0] == "private510":
                resume.wait(12)
            return original(questions, row, literal, group)

        def interrupt(route):
            polls.append(route.request.headers["x-anki-batch"])
            if len(polls) == 1:
                route.abort()
            elif len(polls) == 2:
                route.fulfill(body="private failure", content_type="application/json")
            else:
                route.continue_()

        raw = "Front\tBack\n" + "".join(f"private{i}\t" + "x" * 110 + "\n" for i in range(1200))
        loc("#fileInput").set_input_files({"name": "练习.tsv", "mimeType": "text/plain", "buffer": raw.encode()})
        page.on("request", lambda req: checks.append(req) if req.url.endswith("/check") else None)
        page.route("**/batch/progress", interrupt)
        with patch.object(pasted_table, "_track_answers", hold):
            loc("#checkBtn").click()
            try:
                progress = loc("#progress .progress-text")
                progress.filter(has_text="重新查询").wait_for()
                progress.filter(has_text="读至第 501 行").wait_for()
                self.assertNotIn("private", progress.inner_text())
                self.assertEqual(len(checks), 1)
                self.assertGreaterEqual(len(polls), 3)
                self.assertEqual(set(polls), {checks[0].headers["x-anki-batch"]})
                loc("#stopWaiting").click()
                loc("#stopStatus").filter(has_text="后台已收到停止请求").wait_for()
            finally:
                resume.set()
        loc("#checkBtn").click()
        loc("#tableBatches select").select_option("0")
        self.assertEqual(len(checks), 2)
        self.assertFalse((self.root / "output").exists())

    def test_stop_waiting_interrupts_real_pdf_extraction_and_retries_from_the_same_page_range(self):
        from pdfplumber.page import Page

        page = self.page
        page.set_viewport_size({"width": 320, "height": 520})
        loc = page.locator
        pdf = Path(__file__).resolve().parents[1] / "examples" / "demo_ai_textbook.pdf"
        resume = threading.Event()
        reads = []

        def slow_read(current):
            reads.append(current.page_number)
            if current.page_number == 2:
                resume.wait(10)
            return f"问：第{current.page_number}题？答：保密"

        loc("#fileInput").set_input_files(pdf)
        loc("#pageRange").fill("2-4")
        with patch.object(Page, "extract_text", slow_read):
            loc("#generateBtn").click()
            try:
                loc("#progress .progress-text").filter(has_text="第 2 页，本次读至第 4 页").wait_for()
                self.assertNotIn("保密", loc("#progress").inner_text())
                self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)
                loc("#stopWaiting").click()
                loc("#stopStatus").filter(has_text="后台已收到停止请求").wait_for()
            finally:
                resume.set()
            self.assertEqual(loc("#pageRange").input_value(), "2-4")
            loc("#generateBtn").click()
            loc("#result").wait_for()
        self.assertEqual(reads, [1, 2, 1, 2, 3, 4])
        self.assertEqual(loc("#stopStatus").inner_text(), "")
        self.assertEqual(loc("#statNotes").inner_text(), "3")
        self.assertEqual(len(list((self.root / "output").glob("*.apkg"))), 1)
        self.assertFalse(any((self.root / "uploads").iterdir()))

    def test_stop_during_question_extraction_shows_original_page_and_keeps_input_for_retry(self):
        from core import pdf_parser
        from test_pdf_recovery import QA, synthetic_pdf

        page = self.page
        page.set_viewport_size({"width": 320, "height": 520})
        loc = page.locator
        loc("#fileInput").set_input_files({"name": "练习.pdf", "mimeType": "application/pdf",
                                           "buffer": synthetic_pdf([QA] * 5)})
        loc("#pageRange").fill("2,4-5")
        resume = threading.Event()
        visits = []
        original = pdf_parser.numbered_entries

        def hold(text, *args, **kwargs):
            visits.append(text)
            if len(visits) == 2:
                resume.wait(10)
            yield from original(text, *args, **kwargs)

        with patch.object(pdf_parser, "numbered_entries", hold):
            loc("#generateBtn").click()
            try:
                loc("#progress .progress-text").filter(has_text="正在提取 PDF 第 4 页的题目").wait_for()
                self.assertNotIn("Rome", loc("#progress").inner_text())
                loc("#stopWaiting").click()
                loc("#stopStatus").filter(has_text="后台已收到停止请求").wait_for()
            finally:
                resume.set()
            self.assertEqual(loc("#pageRange").input_value(), "2,4-5")
            loc("#generateBtn").click()
            loc("#result").wait_for()
        # 第一批在第 4 页后停止。重试会完整提取三页，再执行三页的补充检查。
        self.assertEqual(len(visits), 2 + 3 + 3)
        self.assertEqual(loc("#statNotes").inner_text(), "1")
        self.assertEqual(len(list((self.root / "output").glob("*.apkg"))), 1)
        self.assertFalse(any((self.root / "uploads").iterdir()))

    def test_check_drops_late_results_when_options_change_or_wait_is_cancelled(self):
        page = self.page
        page.locator("#pasteSummary").click()
        page.locator("#sourceText").fill("问：首题？答：不显示")
        waiting = []
        page.route("**/check", lambda r: waiting.append(r))
        for selector in ("#bidirectional", "#stopWaiting"):
            with page.expect_request("**/check"):
                page.locator("#checkBtn").click()
            page.locator(selector).click()
            waiting.pop().fulfill(status=422, json={"error": "延迟错误"})
            self.assertTrue(page.locator("#checkResult").is_hidden())
            self.assertTrue(page.locator("#checkBtn").is_enabled())
            self.assertTrue(page.locator("#generateBtn").is_enabled())
            self.assertTrue(page.locator("#error").is_hidden())
        self.assertFalse(any((self.root / "output").glob("*")))

    def test_restore_edits_and_exclusions_before_the_first_export_after_reload(self):
        from zipfile import ZipFile
        from core.package_index import INDEX_FILE

        page = self.page
        page.set_viewport_size({"width": 320, "height": 480})
        loc = page.locator
        outputs = self.root / "output"
        package, backup = self.root / "首版.apkg", self.root / "个人.json"
        original = "问：原题？答：初答\n问：私下练习？答：个人答案\n地名{{c2::北京}}{{c4::南京}}"

        def open_checked(previous=False):
            loc("#pasteSummary").click()
            loc("#sourceText").fill(original)
            if previous:
                loc("#previousLabel").click()
                loc("#previousFiles").set_input_files(package)
            before = set(outputs.glob("*"))
            loc("#checkBtn").click()
            loc("#checkResult").filter(has_text="预计导出 3 条").wait_for()
            self.assertNotIn("个人答案", loc("#checkResult").inner_text())
            loc("#editBeforeExport").click()
            loc("#editor").wait_for()
            self.assertTrue(loc("#draftTools").evaluate(
                "e => e.getBoundingClientRect().bottom <= e.parentElement.getBoundingClientRect().bottom"))
            loc("#draftTools summary").click()
            self.assertTrue(loc("#importDraft").is_visible())
            self.assertTrue(loc("#result").is_hidden())
            self.assertEqual(set(outputs.glob("*")), before)

        def export(path):
            with page.expect_response("**/upload") as response:
                loc("#saveNotes").click()
            data = response.value.json()
            loc("#result").wait_for()
            self.assertEqual((data["stats"]["notes_generated"], data["stats"]["cards_generated"]), (2, 3))
            self.assertNotIn("个人答案", str(data))
            self.assertNotIn("私下练习", loc("#result").inner_text())
            with page.expect_download() as event:
                loc("#downloadButtons a").click()
            event.value.save_as(path)
            with ZipFile(path) as archive:
                self.assertNotIn("个人答案".encode(), archive.read("collection.anki2"))
                return [item[0] for item in json.loads(archive.read(INDEX_FILE))["notes"]]

        open_checked()
        loc("#noteFront").fill("重新命名？")
        loc("#noteBack").fill("手改")
        loc("#nextNote").click()
        loc("#includeNote").uncheck()
        self.assertFalse(self.can_leave())
        self.assertFalse(any(outputs.glob("*")))
        ids = export(package)
        self.assertEqual(len(ids), 2)
        self.assertIn("含答案和排除项", loc("#appliedDraft").inner_text())
        with page.expect_download() as event:
            loc("#backupApplied").click()
        event.value.save_as(backup)
        entries = json.loads(backup.read_bytes())["entries"]
        self.assertEqual([(e["index"], e["include"]) for e in entries], [(0, True), (1, False)])
        self.assertEqual(entries[1]["original"]["back"], "个人答案")
        before = set(outputs.glob("*"))
        page.reload()
        open_checked(previous=True)
        loc("#draftFile").set_input_files(backup)
        loc("#draftStatus").filter(has_text="已恢复 2 条").wait_for()
        self.assertEqual(loc("#noteBack").input_value(), "手改")
        loc("#noteBack").fill("再修订")
        self.assertIn("排除 1 条", loc("#editorCount").inner_text())
        self.assertEqual(set(outputs.glob("*")), before)
        self.assertEqual(export(self.root / "修订.apkg"), ids)
        self.assertEqual(len(list(outputs.glob("*.apkg"))), 2)
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_cancel_before_export_or_change_materials_while_reading_does_not_create_files(self):
        loc = self.page.locator
        loc("#pasteSummary").click()
        loc("#sourceText").fill("问：原题？答：初答")
        loc("#checkBtn").click()
        loc("#editBeforeExport").click()
        loc("#noteBack").fill("未应用")
        loc("#cancelEdit").click()
        self.assertTrue(loc("#result").is_hidden())
        self.assertTrue(self.can_leave())
        waiting = []
        self.page.route("**/editor", lambda r: waiting.append(r))
        for selector in ("#bidirectional", "#sourceText"):
            loc("#checkBtn").click()
            with self.page.expect_request("**/editor"):
                loc("#editBeforeExport").click()
            if selector == "#sourceText":
                loc(selector).fill("问：已更换？答：新材料")
            else:
                loc(selector).click()
            waiting.pop().fulfill(status=422, json={"error": "过期请求"})
            self.assertTrue(loc("#checkBtn").is_enabled())
            self.assertTrue(loc("#editor").is_hidden())
            self.assertTrue(loc("#error").is_hidden())
        self.assertFalse(any((self.root / "output").glob("*")))

    def test_fill_retry_pages_separately_without_exporting_or_replacing_changed_ranges(self):
        from pdfplumber.utils.exceptions import PdfminerException

        def extract(page):
            if page.page_number == 2:
                raise PdfminerException(ValueError("提取失败"))
            return f"问：页码{page.page_number}？答：保密"

        page = self.page
        page.set_viewport_size({"width": 320, "height": 550})
        pdf = Path(__file__).resolve().parents[1] / "examples" / "demo_ai_textbook.pdf"
        page.locator("#fileInput").set_input_files([pdf, pdf])
        page.locator("#pageRange").fill("1|1-3")
        page.locator("#previousLabel").click()
        page.locator("#previousFiles").set_input_files(pdf)
        page.locator("#previousPages").fill("2-3")
        with patch("pdfplumber.page.Page.extract_text", extract):
            retry = page.get_by_role("button", name="填入排除失败页后的页码", exact=True)
            page.locator("#generateBtn").click()
            retry.wait_for()
            page.locator("#pageRange").fill("3|1-3")
            retry.click()
            self.assertIn("已经改变", page.locator("#error").inner_text())
            self.assertEqual(page.locator("#pageRange").input_value(), "3|1-3")
            page.locator("#generateBtn").click()
            retry.click()
            self.assertEqual(page.locator("#pdfPageOptions .range-groups input").evaluate_all(
                "inputs => inputs.map(input => input.value)"), ["3", "1,3"])
            self.assertEqual(page.locator("#previousPages").input_value(), "2-3")
            page.locator("#generateBtn").click()
            page.get_by_role("button", name="填入排除失败页后的旧版页码").click()
            self.assertEqual(page.locator("#previousPages").input_value(), "3")
            self.assertFalse((self.root / "output").exists())
            page.locator("#generateBtn").click()
            page.locator("#result").wait_for()
        self.assertEqual(page.locator("#statNotes").inner_text(), "2")
        self.assertIn("匹配 1 条", page.locator("#previousSummary").inner_text())
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_unsubmitted_paste_survives_cancelled_refresh_and_can_be_saved_privately(self):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 540})
        loc = page.locator
        loc("#pasteSummary").click()
        field, save = loc("#sourceText"), loc("#pasteBackup button")
        self.assertTrue(self.can_leave())
        self.assertTrue(save.is_hidden())
        loc("#pasteFormat").select_option("csv")
        text = '题目,答案\n"首题𠀀","保密\n第二行"\n末题,末答\n'
        field.fill(text)
        with page.expect_event("dialog") as dialog:
            page.evaluate("() => setTimeout(() => location.reload(), 0)")
        self.assertEqual(dialog.value.type, "beforeunload")
        dialog.value.dismiss()
        self.assertEqual(field.input_value(), text)
        self.assertIn("排除", loc("#backupHint").inner_text())
        posts = []
        page.on("request", lambda req: posts.append(req.url) if req.method == "POST" else None)
        with page.expect_download() as saved:
            save.click()
        self.assertRegex(saved.value.suggested_filename, r"^粘贴原文-CSV-\d+\.txt$")
        self.assertEqual(saved.value.path().read_bytes(), text.encode())
        self.assertFalse(posts)
        self.assertTrue(self.can_leave())
        field.fill(text + "修订,新答案")
        self.assertFalse(self.can_leave())
        loc("#clearText").click()
        self.assertTrue(self.can_leave())
        self.assertTrue(save.is_hidden())
        loc("#undoPaste").click()
        self.assertFalse(self.can_leave())
        loc("#checkBtn").click()
        loc("#checkResult").wait_for()
        self.assertTrue(self.can_leave())
        field.fill(text)
        self.assertTrue(self.can_leave())
        field.fill('问题,答案\n"半行')
        loc("#generateBtn").click()
        loc("#error").wait_for()
        self.assertFalse(self.can_leave())
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_restore_downloaded_paste_in_place_without_resending_the_backup_or_losing_prior_text(self):
        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 540})
        posts = []
        page.on("request", lambda r: posts.append(r.url) if r.method == "POST" else None)
        field, mode = loc("#sourceText"), loc("#pasteFormat")
        loc("#pasteSummary").click()
        mode.select_option("csv")
        text = 'planet,"first\n𠀀' + 'a' * 55000 + '"\nriver,private' + 'b' * 51000 + '\n'
        field.fill(text)
        with page.expect_download() as saved:
            loc("#pasteBackup button").click()
        name = saved.value.suggested_filename
        backup = {"name": name, "mimeType": "text/plain", "buffer": saved.value.path().read_bytes()}
        page.reload()
        other = dict(backup, name="其他.txt", buffer=b"Q: Capital? A: Rome")
        loc("#fileInput").set_input_files([backup, other])
        restore = loc("#fileList button").filter(has_text="恢复到粘贴区")
        self.assertEqual(restore.count(), 1)
        self.assertIn("CSV", restore.inner_text())
        loc("#pasteSummary").click()
        mode.select_option("tsv")
        field.fill("old\tanswer")

        def restore_backup(accept):
            # 文件读取可能在 click 返回前就完成。先注册应答，避免确认框和浏览器相互等待。
            page.once("dialog", lambda prompt: prompt.accept() if accept else prompt.dismiss())
            with page.expect_event("dialog") as event:
                restore.click()
            self.assertEqual(event.value.type, "confirm")
            self.assertIn("替换粘贴区已有的文字", event.value.message)

        restore_backup(False)
        self.assertEqual((field.input_value(), mode.input_value()), ("old\tanswer", "tsv"))
        self.assertEqual(loc("#fileList .file-row").count(), 2)
        restore_backup(True)
        restore.wait_for(state="detached")
        self.assertEqual((field.input_value(), mode.input_value()), (text, "csv"))
        self.assertEqual(loc("#fileList .file-row").count(), 1)
        self.assertIn("其他.txt", loc("#fileList").inner_text())
        self.assertTrue(self.can_leave())
        loc("#undoPaste").click()
        self.assertEqual((field.input_value(), mode.input_value()), ("old\tanswer", "tsv"))
        self.assertFalse(self.can_leave())
        loc("#clearText").click()
        loc("#addFiles").set_input_files(dict(backup, name=name[:-4] + " (1).txt"))
        restore.click()
        restore.wait_for(state="detached")
        self.assertFalse(posts)
        self.assertEqual(field.input_value(), text)
        loc("#checkBtn").click()
        loc("#tableBatches select").select_option("0")
        with page.expect_response("**/check") as checked:
            loc("#checkBtn").click()
        self.assertEqual(checked.value.json()["stats"]["notes_generated"], 2)
        self.assertNotIn(b"private", checked.value.request.post_data_buffer)
        self.assertEqual(field.input_value(), text)
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_paste_backup_checks_encoding_and_does_not_overwrite_edits_during_read(self):
        page, loc = self.page, self.page.locator
        f = {"name": "粘贴原文-正文-1798389581427.txt", "mimeType": "text/plain", "buffer": b"\xff"}
        field = loc("#sourceText")
        restore = loc("#fileList button").filter(has_text="恢复到粘贴区")
        for raw, message in ((b"\xff", "UTF-8"), (b" \n", "备份为空"), (b"abc\0", "无效字符")):
            loc("#fileInput").set_input_files(dict(f, buffer=raw))
            restore.click()
            loc("#error").filter(has_text=message).wait_for()
            self.assertEqual(field.input_value(), "")
        loc("#fileInput").set_input_files(dict(f, buffer=b"Q: First? A: old"))
        page.evaluate("""() => {
            const content = new TextEncoder().encode("backup").buffer;
            File.prototype.arrayBuffer = function () {
                return new Promise(resolve => window.finishRead = () => resolve(content));
            };
        }""")
        restore.click()
        loc("#pasteSummary").click()
        field.fill("手工输入")
        page.evaluate("finishRead()")
        loc("#error").filter(has_text="未恢复原文").wait_for()
        self.assertEqual(field.input_value(), "手工输入")
        self.assertTrue(restore.is_enabled())
        restore.click()
        loc("#fileList .file-remove").click()
        page.evaluate("finishRead()")
        self.assertEqual(field.input_value(), "手工输入")
        self.assertTrue(loc("#fileInfo").is_hidden())

    def test_paste_counter_and_web_check_use_one_character_per_line_break_and_unicode_code_point(self):
        page = self.page
        loc = page.locator
        line = "问：测试𠀀？答：" + "甲" * 75 + "\n"
        value = (line * (99990 // len(line))).ljust(99990) + "问：末题？答：末行乙"
        self.assertEqual(len(value), 100000)
        loc("#pasteSummary").click()
        loc("#sourceText").fill(value)
        self.assertIn("100000 字符", loc("#pasteSummary").inner_text())
        with page.expect_response("**/check") as result:
            loc("#checkBtn").click()
        self.assertEqual(result.value.status, 200)
        self.assertEqual(result.value.json()["stats"]["notes_generated"], 2)
        loc("#sourceText").fill(value + "多")
        self.assertIn("100001 字符", loc("#pasteSummary").inner_text())
        loc("#checkBtn").click()
        loc("#error").filter(has_text="10 万").wait_for()

    def test_multipart_limit_preserves_editor_and_backup_before_resending_materials(self):
        from test_pdf_recovery import QA, synthetic_pdf

        page = self.page
        loc = page.locator
        page.set_viewport_size({"width": 320, "height": 550})
        uploads = []
        page.on("request", lambda r: uploads.append(r.url) if r.url.endswith("/upload") else None)
        with patch.dict(app.config, MAX_CONTENT_LENGTH=16384):
            page.reload()
            loc("#fileInput").set_input_files({"name": "测验.pdf", "mimeType": "application/pdf",
                                               "buffer": synthetic_pdf([QA])})
            loc("#checkBtn").click()
            loc("#editBeforeExport").click()
            revised = "逐题校对" * 1400
            loc("#noteBack").fill(revised)
            loc("#saveNotes").click()
            loc("#editorError").filter(has_text="本次未发送").wait_for()
            self.assertIn("完整 PDF", loc("#editorError").inner_text())
            self.assertEqual(uploads, [])
            self.assertEqual(loc("#noteBack").input_value(), revised)
            self.assertTrue(loc("#draftTools").evaluate("el => el.open"))
            with page.expect_download() as event:
                loc("#exportDraft").click()
            self.assertEqual(json.loads(event.value.path().read_bytes())["entries"][0]["back"], revised)
            self.assertFalse(list((self.root / "output").glob("*")))
            # 上限估算偏大时仍按实际字节放行。服务器中途下调上限也能返回草稿。
            loc("#noteBack").fill("A" * 6000)
            loc("#draftTools summary").click()
            with patch.dict(app.config, MAX_CONTENT_LENGTH=4000):
                with page.expect_response("**/upload") as response:
                    loc("#saveNotes").click()
                self.assertEqual(response.value.status, 413)
                loc("#editorError").filter(has_text="请先下载草稿").wait_for()
                self.assertTrue(loc("#draftTools").evaluate("el => el.open"))
            loc("#saveNotes").click()
            loc("#editor").wait_for(state="hidden")
            self.assertEqual(len(uploads), 2)
            self.assertEqual(loc("#statNotes").inner_text(), "1")
            self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_oversized_package_can_be_replaced_by_confirmed_history_before_retry(self):
        page = self.page
        loc = page.locator
        source = "问：旧题？答：已核对"
        loc("#pasteSummary").click()
        loc("#sourceText").fill(source)
        loc("#generateBtn").click()
        old = self.root / "原始.apkg"
        with page.expect_download() as event:
            loc("#downloadButtons a").click()
        event.value.save_as(old)
        requests = []
        page.on("request", lambda r: requests.append(r.url.split("/")[-1]) if r.method == "POST" else None)
        with patch.dict(app.config, MAX_CONTENT_LENGTH=old.stat().st_size + 4096):
            page.reload()
            loc("#pasteSummary").click()
            loc("#sourceText").fill(source + "\n问：补充题？答：" + "追加" * 1000)
            loc("#previousLabel").click()
            loc("#previousFiles").set_input_files(old)
            loc("#generateBtn").click()
            loc("#error").filter(has_text="本次未发送").wait_for()
            self.assertTrue(loc("#historyRecovery").evaluate("d => d.open"))
            self.assertEqual(requests, [])
            loc("#recoverHistory").click()
            loc("#historyResult").filter(has_text="已使用恢复的 1 条").wait_for()
            self.assertEqual(requests, ["recover"])
            loc("#generateBtn").click()
            loc("#previousSummary").filter(has_text="匹配 1 条").wait_for()
            self.assertEqual(loc("#statNotes").inner_text(), "2")
            self.assertEqual(requests.count("upload"), 1)

    def test_oversized_plain_reference_can_shrink_once_without_resending_material(self):
        import bz2
        from core.package_index import write_reference
        from test_reference_recovery import entry

        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 560})
        original = self.root / "大表.ankiref"
        rows = [entry(str(i), f"题目{i}？", "参考") for i in range(650)]
        rows[0] = entry("0", "问 · 题目0？", "参考")
        write_reference(original, None, rows, False, 102, {})
        requests = []
        page.on("request", lambda r: requests.append(r.url.split("/")[-1]) if r.method == "POST" else None)
        with patch.dict(app.config, MAX_CONTENT_LENGTH=original.stat().st_size + 4096):
            page.reload()
            loc("#pasteSummary").click()
            body = "问：题目0？答：参考\n问：补充题？答：" + "示例" * 2500
            loc("#sourceText").fill(body)
            loc("#previousLabel").click()
            loc("#previousFiles").set_input_files(original)
            loc("#repairOcrPrompts").check()
            loc("#generateBtn").click()
            loc("#error").filter(has_text="本次未发送").wait_for()
            confirm = loc("#recoverHistory")
            self.assertIn("压缩累计对照", confirm.inner_text())
            self.assertEqual(requests, [])
            confirm.click()
            loc("#historyResult").filter(has_text="已节省").wait_for()
            self.assertEqual(requests, ["recover"])
            self.assertEqual(loc("#sourceText").input_value(), body)
            with page.expect_download() as event:
                loc("#historyResult a").click()
            packed = event.value.path().read_bytes()
            self.assertEqual(bz2.decompress(packed), original.read_bytes())
            self.assertLess(len(packed), original.stat().st_size)
            self.assertTrue(loc("#repairOcrPrompts").is_checked())
            loc("#generateBtn").click()
            loc("#previousSummary").filter(has_text="匹配 1 条").wait_for()
            self.assertEqual(loc("#statNotes").inner_text(), "2")
            self.assertEqual(requests.count("upload"), 1)
            self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

            # 仍超限时，不要反复建议压缩已经压缩的同一份文件。
            loc("#pasteSummary").click()
            loc("#sourceText").fill(body + "增加" * 9500)
            loc("#generateBtn").click()
            loc("#error").filter(has_text="本次未发送").wait_for()
            self.assertFalse(loc("#historyRecovery").evaluate("d => d.open"))
            self.assertNotIn("压缩", confirm.inner_text())
            self.assertEqual(requests.count("upload"), 1)
            loc("#clearPrevious").click()
            loc("#previousFiles").set_input_files(original)
            self.assertFalse(loc("#repairOcrPrompts").is_checked())

    def test_paste_questions_repair_and_restore_single_line_batches(self):
        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 560})
        loc("#pasteSummary").click()
        field = loc("#sourceText")
        original = "Q: secret A: bank" + "a" * 55000 + "\n问：第二题 答：河流" + "b" * 54000 + "\n"
        field.fill(original + "Q: unfinished?")
        loc("#checkBtn").click()
        loc("#error .paste-locations button").first.click()
        self.assertEqual(field.evaluate("e => e.value.slice(e.selectionStart, e.selectionEnd)"), "Q: unfinished?")
        text = original + "Q: repaired? A: correct"
        field.fill(text)
        loc("#pasteFormat").select_option("text")
        loc("#checkBtn").click()
        sel = loc("#tableBatches select")
        sel.select_option("1")
        with page.expect_response("**/check") as checked:
            loc("#checkBtn").click()
        self.assertNotIn(b"secret", checked.value.request.post_data_buffer)
        source = checked.value.json()["stats"]["files"][0]
        self.assertEqual(source["name"], "粘贴文本")
        self.assertEqual(source["qa_lines"], [2, 3])
        loc("#checkResult").filter(has_text="原文第 2–3 行").wait_for()
        self.assertFalse(self.can_leave())
        loc("#editBeforeExport").click()
        loc("#editor").wait_for()
        self.assertEqual(loc("#noteFront").input_value(), "第二题")
        loc("#noteBack").fill("corrected")
        with page.expect_response("**/upload") as saved:
            loc("#saveNotes").click()
        self.assertEqual(saved.value.json()["package_scope"], ["lines"])
        loc("#editor").wait_for(state="hidden")
        sel.select_option("0")
        loc("#restoreMaterials").click()
        self.assertEqual(sel.input_value(), "1")
        self.assertEqual(field.input_value(), text)
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_paste_batch_keeps_the_original_text_but_submits_only_the_selected_rows(self):
        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 560})
        loc("#pasteSummary").click()
        field = loc("#sourceText")
        text = ('Term,Definition\nplanet,"secret\n' + "x" * 56000 + '"\nriver,"water\n' + "y" * 55000
                + '"\nbad,,row\n')
        field.fill(text)
        loc("#checkBtn").click()
        loc("#error").filter(has_text="CSV").wait_for()
        loc("#pasteFormat").select_option("csv")
        loc("#checkBtn").click()
        loc("#error button").filter(has_text="2 批记录").click()
        sel = loc("#tableBatches select")
        sel.select_option("1")
        with page.expect_request("**/check") as event:
            loc("#checkBtn").click()
        self.assertNotIn(b"secret", event.value.post_data_buffer)
        loc("#checkResult .paste-locations button").first.click()
        self.assertEqual(field.evaluate("e => e.value.slice(e.selectionStart, e.selectionEnd)"), "bad,,row")
        self.assertFalse(self.can_leave())
        loc("#editBeforeExport").click()
        loc("#editor").wait_for()
        self.assertEqual(loc("#noteFront").input_value(), "river")
        loc("#noteBack").fill("corrected")
        with page.expect_response("**/upload") as saved:
            loc("#saveNotes").click()
        self.assertEqual(saved.value.json()["package_scope"], ["rows"])
        loc("#editor").wait_for(state="hidden")
        sel.select_option("0")
        loc("#restoreMaterials").click()
        self.assertEqual(sel.input_value(), "1")
        self.assertEqual(field.input_value(), text)
        loc("#openEditor").click()
        loc("#editor").wait_for()
        self.assertEqual(loc("#noteBack").input_value(), "corrected")
        loc("#cancelEdit").click()
        loc("#pasteSummary").click()
        with page.expect_download() as saved:
            loc("#pasteBackup button").click()
        self.assertEqual(saved.value.path().read_bytes(), text.encode())
        field.fill("word,meaning")
        self.assertTrue(loc("#tableBatches").is_hidden())
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_pasted_table_keeps_cross_batch_answers_separate_when_revisions_are_enabled(self):
        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 540})
        text = "bank\t银行\none\t" + "x" * 55000 + "\ntwo\t" + "y" * 55000 + "\nbank\t河岸"
        loc("#pasteSummary").click()
        loc("#pasteFormat").select_option("tsv")
        loc("#sourceText").fill(text)
        loc("#checkBtn").click()
        batch = loc("#tableBatches select")
        batch.select_option("0")
        self.assertIn("1 个题面", loc("#tableBatches").inner_text())
        loc("#generateBtn").click()
        loc("#batchReference").filter(has_text="表格分批").wait_for()
        batch.select_option("1")
        loc("#previousLabel").click()
        loc("#useLastPackage").click()
        loc("#previousNames").filter(has_text=".ankiref").wait_for()
        loc("#updateAnswers").check()
        with page.expect_response("**/upload") as finished:
            loc("#generateBtn").click()
        self.assertNotIn("银行".encode(), finished.value.request.post_data_buffer)
        data = finished.value.json()
        self.assertEqual(data["stats"]["answers_revised"], 0)
        self.assertEqual(data["stats"]["answers_ambiguous"], 1)
        self.assertEqual(data["reference"]["count"], 4)
        self.assertIn("同题多答未合并", loc("#result").inner_text())
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_batch_edit_distinguishes_a_repeated_answer_from_a_unique_correction(self):
        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 568})
        raw = b"repeat,first\ncity,new\none," + b"x" * 53000 + b"\ntwo," + b"y" * 51000 + b"\nrepeat,first"
        loc("#fileInput").set_input_files({"name": "词表.csv", "mimeType": "text/csv", "buffer": raw})
        loc("#checkBtn").click()
        loc("#tableBatches select").select_option("0")
        loc("#previousLabel").click()
        loc("#previousFiles").set_input_files({"name": "旧.csv", "mimeType": "text/csv",
                                               "buffer": b"repeat,old\ncity,old"})
        loc("#updateAnswers").check()
        loc("#checkBtn").click()
        loc("#checkResult").filter(has_text="修订答案 2 条").wait_for()
        loc("#editBeforeExport").click()
        loc("#noteBack").fill("changed")
        loc("#nextNote").click()
        loc("#noteBack").fill("revised")
        with page.expect_response("**/upload") as result:
            loc("#saveNotes").click()
        stats = result.value.json()["stats"]
        self.assertEqual((stats["unverified_edits"], stats["answers_revised"]), (1, 1))
        loc("#previousSummary").filter(has_text="1 条分批改题").wait_for()
        self.assertIn("分批改题未合并", loc("#result").inner_text())
        loc("#revisionOnly").check()
        self.assertEqual(loc(".preview-card-front").all_inner_texts(), ["repeat", "city"])
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_split_table_cannot_reassign_a_future_answer_to_an_attachment_on_an_earlier_batch(self):
        page, loc = self.page, self.page.locator
        raw = b"first," + b"x" * 51000 + b"\nsecond," + b"y" * 52000 + b"\nbank,finance"
        loc("#fileInput").set_input_files({"name": "词表.csv", "mimeType": "text/csv", "buffer": raw})
        loc("#pasteSummary").click()
        field = loc("#sourceText")
        text = "Q: bank A: river\nQ: city A: new"
        field.fill(text)
        loc("#checkBtn").click()
        batch = loc("#tableBatches select")
        batch.select_option("0")
        self.assertIn("其他材料有 1 个题面", loc("#tableBatches").inner_text())
        loc("#previousLabel").click()
        loc("#previousFiles").set_input_files({"name": "旧.tsv", "mimeType": "text/plain",
                                               "buffer": b"bank\tfinance\ncity\told"})
        loc("#updateAnswers").check()
        field.fill(text + " edition")
        loc("#checkBtn").click()
        loc("#error").filter(has_text="重新检查分批").wait_for()
        field.fill(text)
        with page.expect_response("**/check") as result:
            loc("#checkBtn").click()
        stats = result.value.json()["stats"]
        self.assertEqual((stats["answers_revised"], stats["answers_ambiguous"]), (1, 1))
        self.assertEqual(batch.input_value(), "0")
        self.assertFalse((self.root / "output").exists())

    def test_table_suggestion_tracks_the_file_after_reordering_and_keeps_pasted_questions(self):
        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 580})
        small = {"name": "表.csv", "mimeType": "text/csv", "buffer": b"first,yes"}
        big = dict(small, buffer=b"planet," + b"x" * 54000 + b"\nriver," + b"y" * 54000)
        loc("#fileInput").set_input_files([small, big])
        loc("#pasteSummary").click()
        loc("#sourceText").fill("Q: Another? A: Fruit")
        loc("#checkBtn").click()
        loc("#error button").filter(has_text="2 批记录").click()
        self.assertIn("第 2 份", loc("#tableBatches").inner_text())
        loc("#fileList button").filter(has_text="上移").last.click()
        self.assertIn("第 1 份", loc("#tableBatches").inner_text())
        loc("#tableBatches select").select_option("1")
        with page.expect_response("**/upload") as event:
            loc("#generateBtn").click()
        result = event.value.json()
        self.assertEqual([card["front"] for card in result["preview"]], ["river", "first", "Another?"])
        self.assertEqual(result["stats"]["files"][0]["table_lines"], [2, 2])
        self.assertEqual(result["package_scope"], ["rows"])
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_single_line_txt_batches_keep_later_meanings_out_of_an_earlier_answer_update(self):
        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 560})
        raw = b"Q: bank A: finance\nQ: first? A: " + b"x" * 52000 + b"\nQ: second? A: " + b"y" * 52000 + b"\nQ: bank A: river"
        loc("#fileInput").set_input_files({"name": "词义.txt", "mimeType": "text/plain", "buffer": raw})
        loc("#previousLabel").click()
        loc("#previousFiles").set_input_files({"name": "上次.tsv", "mimeType": "text/plain", "buffer": b"bank\tfinance"})
        loc("#updateAnswers").check()
        loc("#checkBtn").click()
        picker = loc("#tableBatches select")
        picker.select_option("1")
        self.assertIn("按问答行分批", loc("#tableBatches").inner_text())
        with page.expect_response("**/upload") as selected:
            loc("#generateBtn").click()
        result = selected.value.json()
        self.assertEqual(result["package_scope"], ["lines"])
        stats = result["stats"]
        self.assertEqual((stats["answers_ambiguous"], stats["answers_revised"]), (1, 0))
        self.assertNotIn(b"Q: first?", selected.value.request.post_data_buffer)
        loc("#batchSummary").click()
        self.assertIn("原文第 3–4 行", loc("#result").inner_text())
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)
        picker.select_option("0")
        loc("#checkBtn").click()
        loc("#checkResult").filter(has_text="原文第 1–2 行").wait_for()

    def test_split_txt_backup_restores_all_lines_from_active_or_inactive_table(self):
        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 560})
        text = 'Term,Definition\nplanet,' + 'a' * 51000 + '\nriver,' + 'b' * 51000
        backup = {"name": "粘贴原文-CSV-1800000000000.txt", "mimeType": "text/plain", "buffer": text.encode()}
        other = {"name": "表.txt", "mimeType": "text/plain", "buffer": b"Front\tBack\n" + (b"x\t" + b"y" * 51000 + b"\n") * 2}
        for files, index in [([backup], "1"), ([backup, other], "2")]:
            page.reload()
            loc("#fileInput").set_input_files(files)
            loc("#checkBtn").click()
            loc("#tableBatches select").select_option(index)
            restore = loc("#fileList button").filter(has_text="恢复到粘贴区")
            restore.click()
            restore.wait_for(state="detached")
            self.assertEqual(loc("#sourceText").input_value(), text)
            self.assertEqual(loc("#pasteFormat").input_value(), "csv")
            self.assertEqual(loc("#fileList .file-row").count(), len(files) - 1)
            self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_joint_txt_and_tsv_preserve_question_lines_and_skip_inactive_files(self):
        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 560})
        a = b"bank\tfinance\nprivate\t" + b"x" * 51000 + b"\nother\t" + b"y" * 52000
        b = b"Q: one A: " + b"x" * 51000 + b"\nQ: two A: " + b"y" * 52000 + b"\nQ: bank A: river"
        loc("#fileInput").set_input_files([
            {"name": "同名.tsv", "mimeType": "text/plain", "buffer": a},
            {"name": "同名.txt", "mimeType": "text/plain", "buffer": b}])
        loc("#previousLabel").click()
        loc("#previousFiles").set_input_files({"name": "上次.tsv", "mimeType": "text/plain", "buffer": b"bank\tfinance"})
        loc("#updateAnswers").check()
        loc("#subdecks").check()
        loc("#checkBtn").click()
        picker = loc("#tableBatches select")
        picker.select_option("3")
        self.assertIn("第 2 份「同名.txt」第 2–3 行", loc("#tableBatches small").first.inner_text())
        with page.expect_response("**/upload") as result:
            loc("#generateBtn").click()
        data = result.value.json()
        self.assertEqual(data["package_scope"], ["lines"])
        self.assertNotIn(b"private", result.value.request.post_data_buffer)
        stats = data["stats"]
        self.assertEqual((stats["answers_revised"], stats["answers_ambiguous"]), (0, 1))
        inactive, active = stats["files"]
        self.assertTrue(inactive["other_batch"])
        self.assertEqual(active["qa_lines"], [2, 3])
        self.assertTrue(active["subdeck"].endswith("同名 (2)"))
        picker.select_option("0")
        with page.expect_response("**/check") as first:
            loc("#checkBtn").click()
        self.assertNotIn(b"river", first.value.request.post_data_buffer)
        self.assertEqual(first.value.json()["stats"]["files"][0]["table_lines"], [1, 2])
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_joint_tables_send_only_active_records_and_restore_remaining_files_after_reorder(self):
        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 560})
        a = b'Term,Definition\nbank,finance\none,"private\n' + b"x" * 55000 + b'"\ntwo,' + b"y" * 52000
        b = b"bank\triver\nthree\t" + b"x" * 53000 + b"\nfour\t" + b"y" * 53000
        loc("#fileInput").set_input_files([
            {"name": "同名.csv", "mimeType": "text/csv", "buffer": a},
            {"name": "同名.tsv", "mimeType": "text/plain", "buffer": b}])
        loc("#previousLabel").click()
        loc("#previousFiles").set_input_files({"name": "旧.tsv", "mimeType": "text/plain", "buffer": b"bank\tfinance"})
        loc("#updateAnswers").check()
        loc("#subdecks").check()
        loc("#checkBtn").click()
        picker = loc("#tableBatches select")
        picker.select_option("2")
        self.assertIn("第 2 份", loc("#tableBatches small").first.inner_text())
        with page.expect_response("**/upload") as result:
            loc("#generateBtn").click()
        data = result.value.json()
        self.assertEqual(data["package_scope"], ["rows"])
        self.assertNotIn(b"private", result.value.request.post_data_buffer)
        stats = data["stats"]
        self.assertEqual((stats["answers_revised"], stats["answers_ambiguous"]), (0, 1))
        inactive, active = stats["files"]
        self.assertTrue(inactive["other_batch"])
        self.assertEqual(inactive["warnings"], [])
        self.assertTrue(active["subdeck"].endswith("同名 (2)"))
        self.assertEqual(active["table_lines"], [1, 2])
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)
        picker.select_option("0")
        with page.expect_response("**/check") as first:
            loc("#checkBtn").click()
        self.assertNotIn(b"river", first.value.request.post_data_buffer)
        self.assertEqual(first.value.json()["stats"]["files"][0]["table_lines"], [2, 4])
        loc("#fileList .file-row").first.get_by_role("button", name=re.compile("下移")).click()
        self.assertEqual(picker.count(), 0)
        loc("#checkBtn").click()
        picker.select_option("0")
        loc("#fileList .file-remove").first.click()
        self.assertEqual(picker.count(), 0)
        with page.expect_response("**/check") as remaining:
            loc("#checkBtn").click()
        self.assertNotIn(b"river", remaining.value.request.post_data_buffer)
        self.assertIn(b"private", remaining.value.request.post_data_buffer)
        self.assertEqual(len(remaining.value.json()["table_plan"]["groups"]), 2)

    def test_large_table_review_reuses_only_the_selected_records_and_restores_the_edited_batch(self):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 560})
        loc = page.locator
        path = self.root / "讲义.csv"
        first = 'planet,"private\n' + "x" * 53000 + '"\r\n'
        second = 'river,"water\n' + "y" * 53000 + '"\r\n'
        path.write_bytes(("Term,Definition\r\n" + first + second).encode())
        loc("#fileInput").set_input_files(path)
        loc("#checkBtn").click()
        loc("#error button").filter(has_text="2 批记录").click()
        batch = loc("#tableBatches select")
        self.assertEqual(batch.input_value(), "-1")
        batch.select_option("0")
        loc("#checkBtn").click()
        loc("#checkResult").filter(has_text="原表第 2–3 行").wait_for()
        loc("#editBeforeExport").click()
        loc("#noteBack").fill("reviewed")
        loc("#saveNotes").click()
        loc("#batchReference").filter(has_text="表格分批").wait_for()
        batch.select_option("1")
        with page.expect_request("**/check") as check:
            loc("#checkBtn").click()
        self.assertNotIn(b"private", check.value.post_data_buffer)
        loc("#checkResult").filter(has_text="原表第 4–5 行").wait_for()
        loc("#restoreMaterials").click()
        self.assertEqual(batch.input_value(), "0")
        loc("#openEditor").click()
        loc("#editor").wait_for()
        self.assertEqual(loc("#noteBack").input_value(), "reviewed")
        loc("#saveNotes").click()
        loc("#editor").wait_for(state="hidden")
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)
        loc("#fileInput").set_input_files({"name": path.name, "mimeType": "text/csv", "buffer": b"new,entry"})
        self.assertTrue(loc("#tableBatches").is_hidden())

    def test_direct_page_repair_opens_the_first_selected_page_of_each_current_or_previous_pdf(self):
        from test_pdf_recovery import SCAN, synthetic_pdf

        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 560})
        pdf = {"name": "同名.pdf", "mimeType": "application/pdf", "buffer": synthetic_pdf([SCAN] * 5)}
        txt = {"name": "正文.txt", "mimeType": "text/plain", "buffer": b"Q: term A: meaning"}
        loc("#fileInput").set_input_files([pdf, txt, pdf])
        loc("#pageRange").fill("５｜４，２－３")
        loc("#previousLabel").click()
        loc("#previousFiles").set_input_files(pdf)
        loc("#previousPages").fill("3-4")
        buttons = loc("#fileList .page-text-open")
        for button, n in [(buttons.first, 5), (buttons.last, 2), (loc("#previousNames .page-text-open"), 3)]:
            button.click()
            self.assertEqual(loc("#pageTextNumber").input_value(), str(n))
            self.assertTrue(loc("#pageTextTargets").is_hidden())
            loc("#pageTextValue").fill(f"问：哪一页？答：第{n}页")
            loc("#applyPageText").click()
        loc("#pageRange").fill("4")
        buttons.last.click()
        self.assertEqual(loc("#pageTextNumber").input_value(), "4")
        self.assertEqual(loc("#pageTextValue").input_value(), "")
        loc("#pageTextList").select_option("2")
        self.assertIn("第2页", loc("#pageTextValue").input_value())
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)
        loc("#cancelPageText").click()
        loc("#pageRange").fill("*|4")
        buttons.first.click()
        self.assertEqual(loc("#pageTextNumber").input_value(), "5")
        self.assertIn("第5页", loc("#pageTextValue").input_value())

    def test_oversized_transcripts_offer_page_batches_until_material_or_manual_range_changes(self):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 540})
        loc = page.locator
        pdf = Path(__file__).resolve().parents[1] / "examples" / "demo_ai_textbook.pdf"
        loc("#fileInput").set_input_files(pdf)
        loc("#fileList .page-text-open").click()
        for number in (1, 3, 4):
            loc("#pageTextNumber").fill(str(number))
            loc("#pageTextValue").fill(f"问：第{number}题？答：原稿".ljust(34000))
        loc("#applyPageText").click()
        loc("#pageRange").fill("1,3-4")
        loc("#checkBtn").click()
        loc("#showPageBatches").click()
        picker = loc("#pageBatch")
        self.assertTrue(picker.evaluate("s => document.activeElement === s"))
        self.assertEqual(picker.locator("option").count(), 3)
        self.assertEqual(loc("#pageRange").input_value(), "1,3-4")
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)
        for spec, count in [("1,3", 2), ("4", 1)]:
            picker.select_option(spec)
            self.assertEqual(loc("#pageRange").input_value(), spec)
            loc("#checkBtn").click()
            loc("#checkResult").filter(has_text=f"预计导出 {count} 条笔记").wait_for()
        self.assertFalse(any((self.root / "output").glob("*")))
        picker.select_option("1,3-4")
        loc("#pageRange").fill("1")
        self.assertTrue(picker.is_hidden())
        loc("#pageRange").fill("1,3-4")
        loc("#generateBtn").click()
        picker.wait_for()
        loc("#fileList .page-text-open").click()
        loc("#pageTextNumber").fill("3")
        self.assertTrue(loc("#pageTextValue").input_value().startswith("问：第3题？"))
        loc("#pageTextValue").fill("问：修改？答：确认")
        loc("#applyPageText").click()
        self.assertTrue(picker.is_hidden())

    def test_delayed_or_failed_editor_image_does_not_replace_a_new_page_or_an_unsaved_edit(self):
        from test_pdf_recovery import QA, synthetic_pdf

        page, loc = self.page, self.page.locator
        pdf = synthetic_pdf([QA, QA.replace(b"Italy", b"France").replace(b"Rome", b"Paris")])
        loc("#fileInput").set_input_files(dict(name="首都.pdf", mimeType="application/pdf", buffer=pdf))
        loc("#checkBtn").click()
        loc("#editBeforeExport").click()
        loc("#noteBack").fill("Roma")
        pending = []
        page.route("**/pdf/page-image", lambda route: pending.append(route))
        toggle, image = loc("#note-showPageImage"), loc("#note-pageImage")
        with page.expect_request("**/pdf/page-image"):
            toggle.click()
        self.assertEqual(toggle.inner_text(), "取消读图")
        loc("#nextNote").click()
        self.assertEqual(loc("#noteBack").input_value(), "Paris")
        self.assertEqual(toggle.inner_text(), "查看原页")
        page.unroute("**/pdf/page-image")
        toggle.click()
        image.wait_for()
        current = image.get_attribute("src")
        self.assertEqual(image.get_attribute("alt"), "PDF 第 2 页原图")
        pending.pop().fulfill(status=422, json={"error": "上一页已失效"})
        self.assertEqual(image.get_attribute("src"), current)
        self.assertEqual(loc("#note-pageImageStatus").inner_text(), "")
        loc("#previousNote").click()
        self.assertEqual(loc("#noteBack").input_value(), "Roma")
        page.route("**/pdf/page-image", lambda r: fulfill_page_bytes(r, b"broken", "image/png"))
        toggle.click()
        loc("#note-pageImageStatus").filter(has_text="无法显示原页").wait_for()
        self.assertIsNone(image.get_attribute("src"))
        self.assertEqual(loc("#noteBack").input_value(), "Roma")
        page.unroute("**/pdf/page-image")
        toggle.click()
        image.wait_for()
        self.assertEqual(image.get_attribute("alt"), "PDF 第 1 页原图")
        self.assertFalse(any((self.root / "output").glob("*")))
        loc("#saveNotes").click()
        loc("#editor").wait_for(state="hidden")
        loc("#openEditor").click()
        self.assertEqual(loc("#noteBack").input_value(), "Roma")
        self.assertTrue(image.is_hidden())

    def test_review_repeated_reading_can_compare_transcript_with_first_source_and_keep_draft_private(self):
        from test_pdf_recovery import SCAN, synthetic_pdf

        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 560})
        layer = b"BT /F 14 Tf 20 500 Td (Q: Voltage? A: -128V) Tj 0 -40 Td (Q: Name? A: Probe) Tj ET"
        pdf = self.root / "重复.pdf"
        pdf.write_bytes(synthetic_pdf([layer, SCAN]))
        loc("#fileInput").set_input_files(pdf)
        loc(".page-text-open").click()
        loc("#pageTextNumber").fill("2")
        loc("#pageTextValue").fill("Q: Voltage? A: -128V")
        loc("#applyPageText").click()
        loc("#previousLabel").click()
        loc("#previousFiles").set_input_files(dict(name="旧.txt", mimeType="text/plain", buffer=b"Q: Voltage? A: -1.28 V"))
        loc("#updateAnswers").check()
        loc("#checkBtn").click()
        loc("#editBeforeExport").click()
        loc("#oldAnswerSource").filter(has_text="同题的补录页").wait_for()
        choice, image = loc("#notePageChoice"), loc("#note-pageImage")
        self.assertEqual(choice.locator("option").all_text_contents(), ["补录页 · 第 2 页", "来源页 · 第 1 页"])
        self.assertIsNone(image.get_attribute("src"))
        loc("#note-showPageImage").click()
        page.get_by_alt_text("PDF 第 2 页原图").wait_for()
        choice.select_option("1")
        page.get_by_alt_text("PDF 第 1 页原图").wait_for()
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)
        loc("#noteBack").fill("-1.28 V")
        loc("#nextNote").click()
        self.assertTrue(choice.is_hidden())
        loc("#draftTools summary").click()
        with page.expect_download() as item:
            loc("#exportDraft").click()
        self.assertNotIn("transcript", item.value.path().read_text("utf8"))
        with page.expect_response("**/upload") as export:
            loc("#saveNotes").click()
        self.assertNotIn("review_revisions", export.value.json()["stats"])

    def test_repeated_scan_opens_the_transcribed_page_before_and_after_saving_without_an_old_deck(self):
        from test_pdf_recovery import SCAN, synthetic_pdf

        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 568})
        layer = b"BT /F 14 Tf 20 500 Td (Q: Charge? A: 1.6 x C) Tj 0 -40 Td (Q: Name? A: Probe) Tj ET"
        loc("#fileInput").set_input_files(dict(name="混合.pdf", mimeType="application/pdf",
                                              buffer=synthetic_pdf([layer, SCAN])))
        loc(".page-text-open").click()
        loc("#pageTextNumber").fill("2")
        loc("#pageTextValue").fill("Q: Charge? A: 1.6 x C")
        loc("#applyPageText").click()
        loc("#checkBtn").click()
        loc("#editBeforeExport").click()
        choice = loc("#notePageChoice")
        choice.wait_for()
        self.assertEqual(choice.locator("option").all_text_contents(), ["补录页 · 第 2 页", "来源页 · 第 1 页"])
        loc("#note-showPageImage").click()
        page.get_by_alt_text("PDF 第 2 页原图").wait_for()
        choice.select_option("1")
        page.get_by_alt_text("PDF 第 1 页原图").wait_for()
        loc("#noteBack").fill("1.6 × 10⁻¹⁹ C")
        loc("#draftTools summary").click()
        with page.expect_download() as saved:
            loc("#exportDraft").click()
        self.assertNotIn("transcript", saved.value.path().read_text("utf8"))
        loc("#nextNote").click()
        self.assertTrue(choice.is_hidden())
        with page.expect_response("**/upload") as sent:
            loc("#saveNotes").click()
        self.assertEqual(sent.value.json()["preview"][0]["source"], "第1页")
        loc("#editor").wait_for(state="hidden")
        loc("#openEditor").click()
        self.assertEqual(loc("#noteFront").input_value(), "Name?")
        self.assertTrue(choice.is_hidden())
        loc("#previousNote").click()
        self.assertEqual(loc("#noteFront").input_value(), "Charge?")
        loc("#note-showPageImage").click()
        page.get_by_alt_text("PDF 第 2 页原图").wait_for()
        self.assertEqual(loc("#noteBack").input_value(), "1.6 × 10⁻¹⁹ C")
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_applied_page_turns_follow_only_the_same_scan_and_keep_the_next_note_in_view(self):
        from test_pdf_recovery import QA, SCAN, synthetic_pdf

        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 650})
        files = [dict(name="同名.pdf", mimeType="application/pdf", buffer=synthetic_pdf(parts))
                 for parts in ([SCAN, SCAN], [SCAN, QA])]
        loc("#fileInput").set_input_files(files)
        loc("#pageRange").fill("1-2|1")
        buttons = loc("#fileList .page-text-open")
        rotation = loc("#pageRotation")
        buttons.first.click()
        rotation.select_option("90")
        loc("#pageTextValue").fill("问：读数？答：47 kQ\n城市 {{c2::台北}}")
        loc("#pageTextNumber").fill("2")
        loc("#pageTextValue").fill("问：另一页？答：不转")
        loc("#applyPageText").click()
        buttons.first.click()
        loc("#pageTextNumber").fill("1")
        self.assertEqual(rotation.input_value(), "90")
        rotation.select_option("180")
        loc("#cancelPageText").click()
        buttons.last.click()
        self.assertEqual(rotation.input_value(), "0")
        loc("#pageTextValue").fill("问：第二份？答：4.7 kΩ")
        loc("#applyPageText").click()
        requests = []
        page.on("request", lambda r: requests.append(r.url) if r.url.endswith("/pdf/page-image") else None)
        loc("#checkBtn").click()
        loc("#editBeforeExport").click()
        loc("#noteTotal").filter(has_text="4").wait_for()
        self.assertEqual(requests, [])
        loc("#note-showPageImage").click()
        image = loc("#note-pageImage")
        image.wait_for()
        self.assertEqual(loc("#noteRotation").input_value(), "90")
        self.assertTrue(image.evaluate("img => img.naturalWidth > img.naturalHeight"))
        loc("#note-zoomPageImage").click()
        viewport = loc("#note-pageImageViewport")
        visible = """e => {
            const r = e.getBoundingClientRect(), box = document.getElementById('editorBody').getBoundingClientRect();
            return r.top >= box.top - 1 && r.bottom <= box.bottom + 1;
        }"""
        self.assertTrue(viewport.evaluate(visible))
        viewport.evaluate("e => e.scrollTo(80, 32)")
        position = viewport.evaluate("e => [e.scrollLeft, e.scrollTop]")
        self.assertGreater(position[0], 0)
        loc("#nextNote").click()
        self.assertTrue(viewport.evaluate(visible))
        self.assertTrue(loc("#noteFront").evaluate(visible))
        self.assertEqual(viewport.evaluate("e => [e.scrollLeft, e.scrollTop]"), position)
        self.assertEqual(len(requests), 1)
        for expected in ("另一页", "第二份"):
            loc("#nextNote").click()
            self.assertIn(expected, loc("#noteFront").input_value())
            self.assertEqual(loc("#noteRotation").input_value(), "0")
            self.assertIsNone(image.get_attribute("src"))
        self.assertEqual(len(requests), 1)
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_editor_shows_only_the_selected_original_pdf_page_and_never_saves_the_image(self):
        from core import ocr
        from test_pdf_recovery import QA, SCAN, synthetic_pdf

        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 560})
        pdfs = [synthetic_pdf([SCAN, SCAN]), synthetic_pdf([SCAN, SCAN, QA])]
        files = [dict(name="同名.pdf", mimeType="application/pdf", buffer=pdf) for pdf in pdfs]
        files.append(dict(name="补充.txt", mimeType="text/plain", buffer=b"Q: Extra? A: Text"))
        loc("#fileInput").set_input_files(files)
        loc("#pageRange").fill("2|2-3")
        buttons = loc("#fileList .page-text-open")
        for i, text in enumerate(("问：读数？答：47 kQ\n城市 {{c2::台北}}", "问：第二份？答：4.7 kΩ")):
            buttons.nth(i).click()
            self.assertEqual(loc("#pageTextNumber").input_value(), "2")
            loc("#pageTextValue").fill(text)
            loc("#applyPageText").click()
        toggle, image = loc("#note-showPageImage"), loc("#note-pageImage")
        preview = ocr.page_preview
        seen = []

        def read(path, number, rotation):
            seen.append((pdfs.index(Path(path).read_bytes()), number, rotation))
            return preview(path, number, rotation)

        with patch("web.app.ocr.page_preview", read):
            loc("#generateBtn").click()
            loc("#openEditor").click()
            loc("#noteTotal").filter(has_text="5").wait_for()
            self.assertEqual(seen, [])
            self.assertIn("第 1 份", loc("#notePageLabel").inner_text())
            loc("#noteBack").fill("4.7 kΩ")
            toggle.click()
            image.wait_for()
            self.assertEqual(seen, [(0, 2, 0)])
            self.assertLess(image.bounding_box()["y"], loc("#noteFront").bounding_box()["y"])
            page.set_viewport_size({"width": 1050, "height": 780})
            self.assertLess(image.bounding_box()["x"], loc("#noteFront").bounding_box()["x"])
            self.assertLessEqual(loc("#editorBody").evaluate("el => el.scrollWidth - el.clientWidth"), 0)
            page.set_viewport_size({"width": 320, "height": 560})
            loc("#noteRotation").select_option("90")
            page.wait_for_function("() => document.getElementById('note-pageImage').naturalWidth > "
                                   "document.getElementById('note-pageImage').naturalHeight")
            self.assertEqual(seen[-1], (0, 2, 90))
            loc("#note-zoomPageImage").click()
            viewport = loc("#note-pageImageViewport")
            viewport.evaluate("el => el.scrollTo(80, 30)")
            before = image.get_attribute("src")
            loc("#nextNote").click()
            self.assertIn("台北", loc("#noteFront").input_value())
            self.assertEqual(image.get_attribute("src"), before)
            self.assertEqual(viewport.evaluate("el => [el.scrollLeft, el.scrollTop]"), [80, 30])
            self.assertEqual(len(seen), 2)
            loc("#nextNote").click()
            self.assertIn("第 2 份", loc("#notePageLabel").inner_text())
            self.assertIsNone(image.get_attribute("src"))
            self.assertEqual(loc("#noteRotation").input_value(), "0")
            toggle.click()
            image.wait_for()
            self.assertEqual(seen[-1], (1, 2, 0))
            self.assertLessEqual(loc("#editorBody").evaluate("el => el.scrollWidth - el.clientWidth"), 0)
            loc("#nextNote").click()
            self.assertIsNone(image.get_attribute("src"))
            toggle.click()
            image.wait_for()
            self.assertEqual(seen[-1], (1, 3, 0))
            loc("#nextNote").click()
            self.assertTrue(toggle.is_hidden())
            self.assertIsNone(image.get_attribute("src"))
            self.assertEqual(loc("#noteBack").input_value(), "Text")
            loc("#noteIndex").fill("1")
            loc("#noteIndex").press("Enter")
            self.assertEqual(loc("#noteBack").input_value(), "4.7 kΩ")
            loc("#draftTools summary").click()
            with page.expect_download() as event:
                loc("#exportDraft").click()
            saved = event.value.path().read_text(encoding="utf-8-sig")
            self.assertNotIn("source_page", saved)
            self.assertNotIn("blob:", saved)
            self.assertEqual(json.loads(saved)["entries"][0]["back"], "4.7 kΩ")
            toggle.click()
            image.wait_for()
            loc("#saveNotes").click()
            loc("#editor").wait_for(state="hidden")
            page.wait_for_function("() => !document.getElementById('note-pageImage').hasAttribute('src')")
            self.assertEqual(seen, [(0, 2, 0), (0, 2, 90), (1, 2, 0), (1, 3, 0), (0, 2, 0)])

    def test_manual_transcript_revision_warns_on_both_downloads_with_prompt_updates_off(self):
        from test_pdf_recovery import SCAN, synthetic_pdf

        page, loc = self.page, self.page.locator
        original = "Q: Meter? A: -1.28 V\nQ: Other? A: Stable"
        loc("#fileInput").set_input_files(dict(name="讲义.pdf", mimeType="application/pdf", buffer=synthetic_pdf([SCAN])))
        loc(".page-text-open").click()
        loc("#pageTextValue").fill(original)
        loc("#applyPageText").click()
        loc("#previousLabel").click()
        loc("#previousFiles").set_input_files(dict(name="旧.txt", mimeType="text/plain", buffer=original.encode()))
        self.assertFalse(loc("#updateAnswers").is_checked())
        loc("#checkBtn").click()
        loc("#editBeforeExport").click()
        loc("#noteBack").fill("-128V")
        loc("#saveNotes").click()
        loc("#previousSummary").filter(has_text="核对小数点位置").wait_for()
        loc("#previousMatchFilter").select_option("review")
        self.assertEqual(loc(".preview-card-front").all_text_contents(), ["Meter?"])
        self.assertNotIn("128V", loc("#result").inner_text())
        self.assertNotIn("1.28 V", loc("#result").inner_text())
        loc("#saveSelection").click()
        loc("#selectionStatus").filter(has_text="核对小数点位置").wait_for()
        cancelled, downloads = [], []

        def reject(dialog):
            cancelled.append(dialog.message)
            dialog.dismiss()

        page.on("download", lambda item: downloads.append(item))
        for link in ("#downloadButtons a", "#selectionDownloads a"):
            page.once("dialog", reject)
            loc(link).click()
        self.assertEqual(len(cancelled), 2)
        self.assertTrue(all("小数点" in message for message in cancelled))
        self.assertFalse(downloads)
        loc("#batchEdit").click()
        loc("#noteInfo").filter(has_text="上次应用的读数有疑点").wait_for()
        loc("#noteBack").fill("-1.28 V")
        loc("#saveNotes").click()
        loc("#editor").wait_for(state="hidden")
        self.assertNotIn("核对小数点位置", loc("#previousSummary").inner_text())
        # 纠正读数后，不再提示答案疑点。旧 TXT 仍不足以证明 PDF 的原页码。
        remaining = []
        page.once("dialog", lambda d: (remaining.append(d.message), d.accept()))
        with page.expect_download():
            loc("#downloadButtons a").click()
        self.assertEqual(len(remaining), 1)
        self.assertIn("重复新增", remaining[0])
        self.assertNotIn("小数点", remaining[0])
        self.assertNotIn("128V", remaining[0])

    def test_missing_tolerance_is_visible_in_preflight_preview_and_filtered_export(self):
        self._check_reading_comparison("10 μF ±5%", "10 pF", "1 条比旧读数少了 ±，请核对容差和单位", "核对容差和单位")

    def test_shifted_tolerance_names_the_repeated_occurrence_only_after_comparing_the_old_note(self):
        from test_pdf_recovery import SCAN, synthetic_pdf

        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 568})
        old = "电路甲 {{c2::12 V::读数}}，乙 {{c2::3.3 V ±10%::读数}}"
        new = "电路甲 {{c2::12 V ±10%::读数}}，乙 {{c2::3.3 V::读数}}"
        package = app.test_client().post("/upload", data=dict(text=old)).get_json()["files"]["apkg"]
        loc("#fileInput").set_input_files(dict(name="复核.pdf", mimeType="application/pdf",
                                              buffer=synthetic_pdf([SCAN])))
        loc("#fileList .page-text-open").click()
        loc("#pageTextValue").fill(new)
        loc("#applyPageText").click()
        loc("#previousLabel").click()
        loc("#previousFiles").set_input_files(self.root / "output" / package)
        loc("#updateClozeAnswers").check()
        loc("#previousOriginal").set_input_files(dict(name="旧.txt", mimeType="text/plain", buffer=old.encode()))
        loc("#checkBtn").click()
        loc("#checkResult").filter(has_text="核对容差位置和单位").wait_for()
        loc("#generateBtn").click()
        loc("#previousSummary").filter(has_text="核对容差位置和单位").wait_for()
        loc("#previousMatchFilter").select_option(label="待核对的修订（1 条）")
        self.assertIn("c2 第 2 处", loc(".preview-card-type").inner_text())
        for secret in ("3.3 V", "12 V", "±10%"):
            self.assertNotIn(secret, loc("#result").inner_text())
        loc("#openEditor").click()
        loc("#oldAnswerSource").filter(has_text="c2 第 2 处").wait_for()
        scopes = loc("#materialScope option").all_text_contents()
        self.assertIn("原稿缺少旧题页码（1 条）", scopes)
        self.assertIn("原稿补录有疑点（1 条）", scopes)
        self.assertNotIn("原稿未核实旧答（1 条）", scopes)
        loc("#clozeDiff summary").click()
        loc("#clozeDiff select").last.select_option("1")
        self.assertEqual(loc("#clozeDiff dd").all_text_contents(), ["3.3 V ±10%", "3.3 V"])
        loc("#noteFront").fill(old)
        loc("#saveNotes").click()
        loc("#editor").wait_for(state="hidden")
        self.assertNotIn("核对容差位置", loc("#result").inner_text())
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_verified_reading_hint_locates_the_repeated_blank_and_clears_after_correction(self):
        from test_pdf_recovery import SCAN, synthetic_pdf

        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 568})
        old = "通道甲 {{c2::正常}}，乙 {{c2::12.5 mV}}，丙 {{c7::4 V ±1%}}"
        new = "通道甲 {{c2::良好}}，乙 {{c2::125 mV}}，丙 {{c7::4 V}}"
        files = app.test_client().post("/upload", data=dict(text=old, save_original="true")).get_json()["files"]
        loc("#fileInput").set_input_files(dict(name="仪表.pdf", mimeType="application/pdf",
                                              buffer=synthetic_pdf([SCAN])))
        loc("#fileList .page-text-open").click()
        loc("#pageTextValue").fill(new)
        loc("#applyPageText").click()
        loc("#previousLabel").click()
        loc("#previousFiles").set_input_files(self.root / "output" / files["apkg"])
        loc("#updateClozeAnswers").check()
        loc("#previousOriginal").set_input_files(self.root / "output" / files["original"])
        loc("#checkBtn").click()
        loc("#checkResult").filter(has_text="核对小数点位置").wait_for()
        loc("#generateBtn").click()
        clue = "c2 第 2 处（小数点）"
        loc(".preview-card-type").filter(has_text=clue).wait_for()
        self.assertIn("c7 第 1 处", loc(".preview-card-type").inner_text())
        for hidden in ("12.5 mV", "125 mV", "良好", "正常"):
            self.assertNotIn(hidden, loc("#result").inner_text())
        loc("#openEditor").click()
        loc("#oldAnswerSource").filter(has_text=clue).wait_for()
        loc("#noteFront").fill(old.replace("正常", "良好"))
        loc("#saveNotes").click()
        loc("#editor").wait_for(state="hidden")
        self.assertNotIn("小数点", loc("#result").inner_text())
        self.assertNotIn("核对容差", loc("#result").inner_text())
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_capacitance_change_with_tolerance_requires_review_without_disclosing_the_reading(self):
        self._check_reading_comparison("47 μF ±5%", "47 pF ±5%", "1 条与旧题只差正负号、指数符号或单位前缀",
                                       "核对正负号、指数或单位")

    def test_decimal_update_is_reviewable_before_download_without_exposing_numbers(self):
        self._check_reading_comparison("-1.28 V", "-128 V", "1 条需对照旧题核对小数点位置", "核对小数点位置")

    def test_missing_unit_can_be_checked_before_download_without_showing_the_reading(self):
        self._check_reading_comparison("4.7 kΩ", "47 kQ", "1 条需对照旧题核对读数和单位", "核对读数和单位")

    def test_old_scan_model_code_correction_can_be_reviewed_without_showing_the_code(self):
        self._check_reading_comparison("10A", "1 OA", "1 条需核对型号", "核对型号", question="Model?")

    def _check_reading_comparison(self, old, new, warning, badge, *, question="Sample?"):
        from test_pdf_recovery import SCAN, synthetic_pdf

        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 560})
        loc("#fileInput").set_input_files({"name": "练习.pdf", "mimeType": "application/pdf",
                                          "buffer": synthetic_pdf([SCAN])})
        loc("#fileList .page-text-open").click()
        loc("#pageTextValue").fill(f"Q: {question} A: {new}\nQ: Other? A: 77 V")
        loc("#applyPageText").click()
        loc("#previousLabel").click()
        loc("#previousFiles").set_input_files({"name": "old.txt", "mimeType": "text/plain",
                                               "buffer": f"Q: {question} A: {old}\nQ: Other? A: 78 V".encode()})
        loc("#updateAnswers").check()
        loc("#checkBtn").click()
        loc("#checkResult").filter(has_text=warning).wait_for()
        loc("#generateBtn").click()
        loc("#previousSummary").filter(has_text=warning).wait_for()
        loc("#previousMatchFilter").select_option(label="待核对的修订（1 条）")
        self.assertEqual(loc(".preview-card-front").all_text_contents(), [question])
        self.assertIn(badge, loc(".preview-card-type").inner_text())
        self.assertNotIn(new.lstrip("-"), loc("#result").inner_text())
        self.assertNotIn(old.lstrip("-"), loc("#result").inner_text())
        loc("#saveSelection").click()
        loc("#selectionStatus").filter(has_text=warning).wait_for()
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_lost_temperature_unit_is_reviewable_without_disclosing_the_reading(self):
        from test_pdf_recovery import SCAN, synthetic_pdf

        loc = self.page.locator
        loc("#fileInput").set_input_files({"name": "读数.pdf", "mimeType": "application/pdf",
                                          "buffer": synthetic_pdf([SCAN])})
        loc("#fileList .page-text-open").click()
        loc("#pageTextValue").fill("Q: Evening? A: 300C\nQ: Charge? A: 300C")
        loc("#applyPageText").click()
        loc("#previousLabel").click()
        loc("#previousFiles").set_input_files({"name": "old.txt", "mimeType": "text/plain",
                                               "buffer": "Q: Evening? A: 30°C\nQ: Charge? A: 300 C".encode()})
        loc("#updateAnswers").check()
        warning = "1 条需对照旧题核对温度单位和度数符号"
        loc("#checkBtn").click()
        loc("#checkResult").filter(has_text=warning).wait_for()
        loc("#generateBtn").click()
        loc("#previousSummary").filter(has_text=warning).wait_for()
        loc("#previousMatchFilter").select_option(label="待核对的修订（1 条）")
        self.assertEqual(loc(".preview-card-front").all_text_contents(), ["Evening?"])
        self.assertIn("核对温度单位", loc(".preview-card-type").inner_text())
        self.assertNotIn("300C", loc("#result").inner_text())
        self.assertNotIn("30°C", loc("#result").inner_text())
        loc("#saveSelection").click()
        loc("#selectionStatus").filter(has_text=warning).wait_for()

    def test_suspicious_answer_updates_can_be_reviewed_before_downloading_either_package(self):
        from test_pdf_recovery import SCAN, synthetic_pdf

        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 560})
        loc("#fileInput").set_input_files({"name": "口算.pdf", "mimeType": "application/pdf",
                                          "buffer": synthetic_pdf([SCAN])})
        loc("#fileList .page-text-open").click()
        loc("#pageTextValue").fill("Q: Value? A: 56+7=8\nQ: Name? A: New")
        loc("#applyPageText").click()
        loc("#previousLabel").click()
        loc("#previousFiles").set_input_files({"name": "old.txt", "mimeType": "text/plain",
                                               "buffer": "Q: Value? A: 56÷7=8\nQ: Name? A: Old".encode()})
        loc("#updateAnswers").check()
        warning = "1 条来自补录页的答案修订仍有字符疑点"
        loc("#checkBtn").click()
        loc("#checkResult").filter(has_text=warning).wait_for()
        loc("#generateBtn").click()
        loc("#previousSummary").filter(has_text=warning).wait_for()
        loc("#previousMatchFilter").select_option(label="待核对的修订（1 条）")
        self.assertEqual(loc(".preview-card-front").all_text_contents(), ["Value?"])
        self.assertNotIn("56+7=8", loc("#result").inner_text())
        loc("#saveSelection").click()
        loc("#selectionStatus").filter(has_text=warning).wait_for()
        cancelled, downloads = [], []

        def reject(dialog):
            cancelled.append(dialog.message)
            dialog.dismiss()

        page.on("download", lambda item: downloads.append(item))
        for link in ("#downloadButtons a", "#selectionDownloads a"):
            page.once("dialog", reject)
            loc(link).click()
        self.assertEqual(len(cancelled), 2)
        self.assertTrue(all(warning in msg and "56+7=8" not in msg for msg in cancelled))
        self.assertFalse(downloads)
        page.once("dialog", lambda dialog: dialog.accept())
        with page.expect_download():
            loc("#selectionDownloads a").click()
        loc("#batchEdit").click()
        loc("#editor").wait_for()
        self.assertEqual(loc("#noteFront").input_value(), "Value?")
        loc("#noteBack").fill("56/7=8")
        loc("#saveNotes").click()
        loc("#editor").wait_for(state="hidden")
        self.assertNotIn(warning, loc("#previousSummary").inner_text())
        remaining = []
        page.once("dialog", lambda d: (remaining.append(d.message), d.accept()))
        with page.expect_download():
            loc("#downloadButtons a").click()
        self.assertEqual(len(remaining), 1)
        self.assertIn("重复新增", remaining[0])
        self.assertNotIn("字符疑点", remaining[0])
        self.assertNotIn("56/7=8", remaining[0])
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_quickstart_distinguishes_snapshot_reference_and_review_card_counts(self):
        from test_web_export import DEMO

        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 568})
        loc("#fileInput").set_input_files(DEMO)
        loc("#cardLimit").fill("6")
        loc("#outputFormat").select_option("all")
        loc("#bidirectional").check()
        loc("#saveOriginal").check()
        loc("#checkBtn").click()
        loc("#checkResult").filter(has_text="核对稿预计含本批 4 条").wait_for()
        self.assertIn("Anki 卡片 10 张", loc("#checkResult").inner_text())
        with page.expect_response("**/upload") as generated:
            loc("#generateBtn").click()
        loc("#batchReference").filter(has_text="保存累计对照（6 条").wait_for()
        self.assertIn("核对稿 JSON（4 条", loc("#downloadButtons").inner_text())
        self.assertIn("未写入 2 条概念卡", loc("#downloadButtons").inner_text())
        valid = page.evaluate("""data => {
            const body = new FormData();
            body.set('format', 'all');
            body.set('save_original', 'true');
            body.set('full_preview', '1');
            return [4, 3, 5, 0, null].map(count => {
                data.stats.original_notes = count;
                return completeBatch('/upload', data, body);
            });
        }""", generated.value.json())
        self.assertEqual(valid, [True, False, False, False, False])
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_private_original_download_uses_current_consent_and_can_be_reused_after_reloading(self):
        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 568})
        page.locator("#pasteSummary").click()
        text = "行程 A {{c2::Paris}} 到 {{c7::Oslo}}\n行程 B {{c2::Vienna}} 到 {{c7::Berlin}}"
        loc("#sourceText").fill(text)
        opt = loc("#saveOriginal")
        self.assertFalse(opt.is_checked())
        opt.check()
        loc("#outputFormat").select_option("quizlet")
        self.assertTrue(opt.is_disabled())
        self.assertFalse(opt.is_checked())
        loc("#outputFormat").select_option("all")
        opt.check()

        def download(selector, caption):
            with page.expect_download() as saved:
                loc(selector + " a").filter(has_text=caption).click()
            destination = self.root / saved.value.suggested_filename
            saved.value.save_as(destination)
            return destination

        loc("#generateBtn").click()
        original = download("#downloadButtons", "核对稿")
        package = download("#downloadButtons", "Anki")
        self.assertTrue(original.name.endswith("_original.json"))
        self.assertNotRegex(original.name, r"^[a-f0-9]{32}-")
        self.assertEqual([row["front"] for row in json.loads(original.read_bytes())["notes"]], text.splitlines())
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)
        loc("#questionSearch").fill("行程 A")
        loc("#saveSelection").click()
        subset = download("#selectionDownloads", "核对稿")
        self.assertIn("核对稿 JSON（1 条", loc("#selectionDownloads").inner_text())
        self.assertEqual([row["front"] for row in json.loads(subset.read_bytes())["notes"]], text.splitlines()[:1])
        opt.uncheck()
        loc("#openEditor").click()
        loc("#noteFront").fill(text.splitlines()[0].replace("Oslo", "Lisbon"))
        with page.expect_response("**/upload") as applied:
            loc("#saveNotes").click()
        loc("#editor").wait_for(state="hidden")
        self.assertNotIn("original", applied.value.json()["files"])
        self.assertEqual(loc("#downloadButtons a").filter(has_text="核对稿").count(), 0)
        self.assertEqual(len(list((self.root / "output").glob("*_original.json"))), 2)

        page.reload()
        loc("#pasteSummary").click()
        loc("#sourceText").fill(text.replace("Oslo", "Lisbon"))
        opt.check()
        loc("#sourceText").fill("")
        self.assertFalse(opt.is_checked())
        loc("#sourceText").fill(text.replace("Oslo", "Lisbon"))
        loc("#previousLabel").click()
        loc("#previousFiles").set_input_files(package)
        loc("#updateClozeAnswers").check()
        loc("#previousOriginal").set_input_files(original)
        with page.expect_response("**/check") as checked:
            loc("#checkBtn").click()
        self.assertEqual(checked.value.json()["stats"]["verified_originals"], 1)
        loc("#editBeforeExport").click()
        loc("#oldAnswer").filter(has_text="Oslo").wait_for()

    def test_multiple_saved_batches_follow_the_current_reference_and_clear_on_change(self):
        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 568})
        client = app.test_client()
        original = "问：站名？答：北站\n问：季节？答：初春"
        first = client.post("/upload", data=dict(text=original, save_original="true")).get_json()
        output = self.root / "output"
        with (output / first["files"]["apkg"]).open("rb") as earlier:
            part = client.post("/upload", data=dict(
                text=original.replace("初春", "盛夏"), previous_pdf=(earlier, "第一批.apkg"),
                update_answers="true", export_indices="[1]", save_original="true")).get_json()
        previous = self.root / "第二批.ankiref"
        with client.get(part["reference"]["url"]) as response:
            previous.write_bytes(response.get_data())
        loc("#pasteSummary").click()
        loc("#sourceText").fill("问：站名？答：南站\n问：季节？答：深秋")
        loc("#previousLabel").click()
        loc("#previousFiles").set_input_files(previous)
        loc("#updateAnswers").check()
        files = [output / batch["files"]["original"] for batch in (part, first)]
        loc("#previousOriginal").set_input_files(files)
        self.assertIn("补充旧稿 2 份", loc("#originalName").inner_text())
        loc("#checkBtn").click()
        loc("#checkResult").filter(has_text="2 条修订的旧题答与补充原稿完全一致").wait_for()
        loc("#editBeforeExport").click()
        loc("#oldAnswer").filter(has_text="北站").wait_for()
        loc("#nextNote").click()
        self.assertEqual(loc("#oldAnswer").inner_text(), "盛夏")
        self.assertNotIn("初春", loc("#editor").inner_text())
        loc("#saveNotes").click()
        loc("#previousSummary").filter(has_text="2 条修订的旧题答与补充原稿完全一致").wait_for()
        self.assertTrue(loc("#comparisonNotice").is_hidden())
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)
        loc("#previousOriginal").set_input_files(files[0])
        self.assertTrue(loc("#comparisonNotice").is_visible())
        loc("#generateBtn").click()
        loc("#previousSummary").filter(has_text="1 条修订的旧题答未能用补充原稿核实").wait_for()
        self.assertTrue(loc("#comparisonNotice").is_hidden())
        loc("#openEditor").click()
        loc("#materialScope").select_option("missing-original")
        self.assertEqual(loc("#noteBack").input_value(), "南站")
        self.assertEqual(loc("#oldAnswer").inner_text(), "")
        loc("#cancelEdit").click()
        loc("#clearOriginal").click()
        self.assertEqual(loc("#originalName").inner_text(), "")
        self.assertTrue(loc("#comparisonNotice").is_visible())

    def test_partial_original_can_be_checked_and_excluded_before_export_without_leaking_old_answers(self):
        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 568})
        old = ["问：太阳？答：恒星", "问：季节？答：秋季", "问：花朵？答：月季", "问：色彩？答：黄色"]
        package = app.test_client().post("/upload", data=dict(text="\n".join(old))).get_json()["files"]["apkg"]
        loc("#pasteSummary").click()
        loc("#sourceText").fill("问：太阳？答：日\n问：季节？答：春季\n" + old[2] + "\n问：色彩？答：绿色\n问：月份？答：四月")
        loc("#previousLabel").click()
        loc("#previousFiles").set_input_files(self.root / "output" / package)
        loc("#updateAnswers").check()
        excerpt = old[0] + "\n问：色彩？答：过期原稿"
        loc("#previousOriginal").set_input_files(dict(name="节选.txt", mimeType="text/plain", buffer=excerpt.encode()))
        loc("#checkBtn").click()
        loc("#checkResult").filter(has_text="2 条修订的旧题答未能用补充原稿核实").wait_for()
        self.assertIn("原稿未核实旧答", loc("#checkResult").inner_text())
        loc("#editBeforeExport").click()
        loc("#oldAnswer").filter(has_text="恒星").wait_for()
        scope = loc("#materialScope")
        self.assertIn("原稿未核实旧答（2 条）", scope.locator("option").all_text_contents())
        scope.select_option(label="原稿未核实旧答（2 条）")
        for i, answer in enumerate(("春季", "绿色")):
            if i:
                loc("#nextNote").click()
            self.assertEqual(loc("#noteBack").input_value(), answer)
            self.assertEqual(loc("#oldAnswer").text_content(), "")
            self.assertNotIn("过期原稿", loc("#editor").inner_text())
            self.assertIn("补充原稿未能核实", loc("#oldAnswerSource").inner_text())
        self.assertTrue(loc("#nextNote").is_disabled())
        loc("#excludeMatches").click()
        with page.expect_response("**/upload") as result:
            loc("#saveNotes").click()
        loc("#editor").wait_for(state="hidden")
        stats = result.value.json()["stats"]
        self.assertEqual((stats["notes_generated"], stats["answers_revised"], stats["verified_originals"]), (3, 1, 1))
        self.assertNotIn("missing_originals", stats)
        self.assertNotIn("review_required", stats)
        for secret in ("恒星", "春季", "绿色", "过期原稿"):
            self.assertNotIn(secret, loc("#result").inner_text())
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_verified_original_allows_correction_and_cannot_follow_a_different_package(self):
        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 560})
        old = "地点 {{c2::台北}} 与 {{c5::上海}} 还有 {{c9::巴黎}}"
        new = old.replace("巴黎", "柏林")
        swapped = new.replace("台北", "上海").replace("c5::上海", "c5::台北")
        loc("#pasteSummary").click()
        loc("#sourceText").fill(old + "\n问：站名？答：旧站")
        loc("#generateBtn").click()
        previous = self.root / "旧版.apkg"
        with page.expect_download() as download:
            loc("#downloadButtons a").first.click()
        download.value.save_as(previous)

        def select(text):
            loc("#previousOriginal").set_input_files({
                "name": "摘录.txt", "mimeType": "text/plain", "buffer": text.encode()})

        page.reload()
        loc("#pasteSummary").click()
        loc("#sourceText").fill(swapped + "\n问：站名？答：新站")
        loc("#previousLabel").click()
        loc("#previousFiles").set_input_files(previous)
        self.assertTrue(loc("#originalTools").is_hidden())
        loc("#updateClozeAnswers").check()
        loc("#updateAnswers").check()
        select(old + "\n问：站名？答：过期\n问：别题？答：保密")
        loc("#checkBtn").click()
        loc("#editBeforeExport").click()
        loc("#editorError").filter(has_text="换了编号").wait_for()
        self.assertEqual(loc("#oldAnswer").inner_text(), old)
        self.assertTrue(loc("#clozeDiff").evaluate("e => e.open"))
        self.assertEqual(loc("#clozeDiff dd").all_text_contents(), ["台北", "上海"])
        self.assertNotIn("过期", loc("#editor").inner_text())
        loc("#noteFront").fill(new)
        self.assertIn("1 / 3", loc("#clozeDiff summary").inner_text())
        self.assertEqual(loc("#clozeDiff option").first.get_attribute("value"), "9")
        loc("#tryNote").click()
        loc("#reviewQuestion").filter(has_text="上海").wait_for()
        self.assertNotIn("台北", loc("#reviewQuestion").inner_text())
        loc("#closeReview").click()
        loc("#saveNotes").click()
        loc("#editor").wait_for(state="hidden")
        loc("#previousSummary").filter(has_text="1 条修订的旧题答与补充原稿完全一致").wait_for()
        self.assertNotIn("巴黎", loc("#result").inner_text())
        self.assertNotIn("保密", loc("#result").inner_text())
        loc("#openEditor").click()
        loc("#tryNote").click()
        loc("#reviewQuestion").filter(has_text="柏林").wait_for()
        loc("#closeReview").click()
        loc("#cancelEdit").click()
        loc("#previousMatchFilter").select_option(label="待核对的修订（1 条）")
        self.assertIn("原稿未核实旧答", loc(".preview-card").inner_text())
        loc("#saveSelection").click()
        loc("#selectionStatus").filter(has_text="未能用补充原稿核实").wait_for()
        loc("#batchEdit").click()
        loc("#oldAnswerSource").filter(has_text="原稿未能核实").wait_for()
        self.assertEqual(loc("#oldAnswer").inner_text(), "")
        self.assertTrue(loc("#clozeDiff").is_hidden())
        self.assertNotIn("巴黎", loc("#clozeDiff").text_content())
        loc("#cancelEdit").click()
        select(old + "\n问：站名？答：旧站")
        self.assertTrue(loc("#comparisonNotice").is_visible())
        self.assertTrue(loc("#selectionDownloads a").first.is_hidden())
        loc("#generateBtn").click()
        loc("#previousSummary").filter(has_text="2 条修订的旧题答与补充原稿完全一致").wait_for()
        self.assertNotIn("未能用补充原稿", loc("#previousSummary").inner_text())
        loc("#clearPrevious").click()
        loc("#previousFiles").set_input_files(previous)
        loc("#updateAnswers").check()
        self.assertTrue(loc("#clearOriginal").is_hidden())
        self.assertEqual(loc("#originalName").inner_text(), "")
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_cloze_diff_groups_repetitions_locates_edits_and_clears_on_close(self):
        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 568})
        old = "🧭 {{c2::北::方向}} 与 {{c5::南}}，再往 {{c2::东北::方向}}"
        new = old.replace("东北", "西北")
        loc("#pasteSummary").click()
        loc("#sourceText").fill(new + "\n问：另题？答：保留")
        loc("#previousLabel").click()
        loc("#previousFiles").set_input_files({
            "name": "上次.txt", "mimeType": "text/plain", "buffer": old.encode()})
        loc("#updateClozeAnswers").check()
        loc("#generateBtn").click()
        loc("#openEditor").click()
        panel = loc("#clozeDiff")
        panel.locator("summary").click()
        self.assertIn("1 / 2", panel.locator("summary").inner_text())
        number, occurrence = panel.locator("select").all()
        self.assertEqual((number.input_value(), occurrence.input_value()), ("2", "1"))
        self.assertEqual(panel.locator("dd").all_text_contents(), ["东北", "西北"])
        occurrence.select_option("0")
        self.assertEqual(panel.locator("dd").all_text_contents(), ["北", "北"])
        number.select_option("5")
        self.assertTrue(occurrence.is_hidden())
        number.select_option("2")
        panel.locator("button").click()
        field = loc("#noteFront")
        self.assertEqual(field.evaluate("e => e.value.slice(e.selectionStart, e.selectionEnd)"), "西北")
        page.keyboard.insert_text("东南")
        self.assertEqual(field.input_value(), new.replace("西北", "东南"))
        self.assertEqual(panel.locator("dd").all_text_contents(), ["东北", "东南"])
        loc("#includeNote").uncheck()
        self.assertTrue(panel.locator("button").is_disabled())
        loc("#includeNote").check()
        self.assertTrue(panel.locator("button").is_enabled())
        field.fill(new.replace("{{c2::西北::方向}}", "西北"))
        self.assertEqual(panel.locator("dd").all_text_contents(), ["东北", "（无此空）"])
        self.assertTrue(panel.locator("button").is_disabled())
        loc("#resetNote").click()
        loc("#nextNote").click()
        self.assertTrue(panel.is_hidden())
        self.assertNotIn("东北", panel.text_content())
        loc("#previousNote").click()
        self.assertIn("东北", panel.text_content())
        self.assertTrue(loc("#editorBody").evaluate("e => e.scrollWidth <= e.clientWidth"))
        loc("#cancelEdit").click()
        page.wait_for_function("!document.querySelector('#clozeDiff dd').textContent")
        self.assertNotIn("东北", loc("#result").inner_text())

    def test_uncertain_cloze_numbering_can_be_reviewed_and_excluded_before_download(self):
        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 560})
        old = "地点 {{c2::旧地}} 与 {{c5::旧站}}\n问：保留？答：不变"
        loc("#pasteSummary").click()
        loc("#sourceText").fill(old)
        loc("#generateBtn").click()
        previous = self.root / "旧版.apkg"
        with page.expect_download() as download:
            loc("#downloadButtons a").first.click()
        download.value.save_as(previous)
        page.reload()
        loc("#pasteSummary").click()
        loc("#sourceText").fill(old.replace("旧地", "新站").replace("旧站", "旧地"))
        loc("#previousLabel").click()
        loc("#previousFiles").set_input_files(previous)
        loc("#updateClozeAnswers").check()
        warning = "1 条填空修订无法核实全部编号"
        loc("#checkBtn").click()
        loc("#checkResult").filter(has_text=warning).wait_for()
        loc("#generateBtn").click()
        loc("#previousSummary").filter(has_text=warning).wait_for()
        loc("#previousMatchFilter").select_option(label="待核对的修订（1 条）")
        self.assertEqual(loc(".preview-card").count(), 1)
        self.assertIn("需核对旧编号", loc(".preview-card").inner_text())
        self.assertNotIn("旧地", loc("#result").inner_text())
        loc("#saveSelection").click()
        loc("#selectionStatus").filter(has_text=warning).wait_for()
        messages, downloads = [], []

        def cancel(dialog):
            messages.append(dialog.message)
            dialog.dismiss()

        page.on("download", lambda d: downloads.append(d))
        for link in ("#downloadButtons a", "#selectionDownloads a"):
            page.once("dialog", cancel)
            loc(link).first.click()
        self.assertEqual(len(messages), 2)
        self.assertTrue(all(warning in m and "旧地" not in m for m in messages))
        self.assertFalse(downloads)
        loc("#batchEdit").click()
        loc("#oldAnswerSource").filter(has_text="保留旧卡").wait_for()
        self.assertIn("原稿编号未核实（1 条）", loc("#materialScope").inner_text())
        self.assertTrue(loc("#clozeDiff").is_hidden())
        self.assertIn("{{c5::旧地}}", loc("#noteFront").input_value())
        loc("#includeNote").uncheck()
        loc("#saveNotes").click()
        loc("#editor").wait_for(state="hidden")
        self.assertNotIn(warning, loc("#previousSummary").inner_text())
        with page.expect_download():
            loc("#downloadButtons a").first.click()
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_page_batches_confirm_before_carrying_answer_updates_to_a_subset(self):
        from test_pdf_recovery import SCAN, synthetic_pdf

        page, loc = self.page, self.page.locator
        loc("#fileInput").set_input_files({"name": "词义.pdf", "mimeType": "application/pdf",
                                          "buffer": synthetic_pdf([SCAN, SCAN])})
        loc("#fileList .page-text-open").click()
        for number, meaning in enumerate(("河岸", "银行"), 1):
            loc("#pageTextNumber").fill(str(number))
            loc("#pageTextValue").fill(f"Q: bank A: {meaning}".ljust(51000))
        loc("#applyPageText").click()
        loc("#previousLabel").click()
        loc("#previousFiles").set_input_files({"name": "旧.tsv", "mimeType": "text/plain",
                                               "buffer": "bank\t银行".encode()})
        revise = loc("#updateAnswers")
        revise.check()
        loc("#previousLabel").click()
        loc("#checkBtn").click()
        picker = loc("#pageBatch")
        prompts = []

        def cancel(dialog):
            prompts.append(dialog.message)
            dialog.dismiss()

        page.once("dialog", cancel)
        picker.select_option("1")
        self.assertIn("同一张旧卡", prompts[0])
        self.assertEqual((picker.input_value(), loc("#pageRange").input_value()), ("", ""))
        self.assertTrue(revise.evaluate("s => s.checked && s === document.activeElement"))
        revise.uncheck()
        picker.select_option("1")
        with page.expect_response("**/check") as result:
            loc("#checkBtn").click()
        self.assertEqual(result.value.json()["stats"].get("answers_revised", 0), 0)
        self.assertNotIn("A: 银行".encode(), result.value.request.post_data_buffer)
        revise.check()
        page.once("dialog", cancel)
        picker.select_option("2")
        self.assertEqual((picker.input_value(), loc("#pageRange").input_value()), ("1", "1"))
        page.once("dialog", lambda dialog: dialog.accept())
        picker.select_option("2")
        self.assertEqual(loc("#pageRange").input_value(), "2")
        self.assertTrue(revise.is_checked())
        page.once("dialog", lambda dialog: dialog.accept())
        picker.select_option("1")
        with page.expect_response("**/check") as result:
            loc("#checkBtn").click()
        self.assertEqual(result.value.json()["stats"]["answers_revised"], 1)
        picker.select_option("")
        self.assertEqual(loc("#pageRange").input_value(), "")

    def test_joint_page_batches_send_only_matching_pages_of_each_pdf(self):
        from test_pdf_recovery import SCAN, synthetic_pdf

        page = self.page
        page.set_viewport_size({"width": 320, "height": 520})
        loc = page.locator
        pdf = {"name": "同名.pdf", "mimeType": "application/pdf", "buffer": synthetic_pdf([SCAN] * 5)}
        txt = {"name": "附件.txt", "mimeType": "text/plain", "buffer": b"Q: Extra? A: yes".ljust(20000)}
        loc("#fileInput").set_input_files([pdf, txt, pdf])
        for i, button in enumerate(loc("#fileList .page-text-open").all()):
            button.click()
            for n in range(1, 6):
                loc("#pageTextNumber").fill(str(n))
                loc("#pageTextValue").fill(f"问：第{i}份第{n}页？答：保密{i}-{n}".ljust(40000, "\u3000"))
            loc("#applyPageText").click()
        original = "1-2,4|2,4-5"
        loc("#pageRange").fill(original)
        with page.expect_response("**/check") as result:
            loc("#checkBtn").click()
        self.assertEqual(result.value.status, 422)
        self.assertNotIn("保密".encode(), result.value.request.post_data_buffer)
        loc("#showPageBatches").click()
        picker = loc("#pageBatch")
        self.assertIn("各 PDF 页码", picker.inner_text())
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)
        for choice in ("1|2", "2|4", "4|5"):
            picker.select_option(choice)
            with page.expect_response("**/check") as result:
                loc("#checkBtn").click()
            self.assertEqual(result.value.status, 200)
            self.assertEqual(result.value.json()["stats"]["notes_generated"], 3)
            body = result.value.request.post_data_buffer
            self.assertEqual(body.count("保密".encode()), 2)
            for i, n in enumerate(choice.split("|")):
                self.assertIn(f"保密{i}-{n}".encode(), body)
        picker.select_option(original)
        fields = loc("#pdfPageOptions .range-groups input")
        self.assertEqual([field.input_value() for field in fields.all()], original.split("|"))

    def test_split_one_transcript_across_multiple_pdfs_without_sending_oversized_text(self):
        from test_pdf_recovery import QA, SCAN, synthetic_pdf

        page = self.page
        page.set_viewport_size({"width": 320, "height": 520})
        loc = page.locator
        pdf = {"name": "讲义.pdf", "mimeType": "application/pdf", "buffer": synthetic_pdf([SCAN, QA, SCAN])}
        txt = {"name": "附件.txt", "mimeType": "text/plain", "buffer": b"Q: Third? A: yes".ljust(15000)}
        loc("#fileInput").set_input_files([txt, pdf, pdf])
        for i, numbers in enumerate(((1, 2, 3), (1, 3))):
            loc("#fileList .page-text-open").nth(i).click()
            for n in numbers:
                loc("#pageTextNumber").fill(str(n))
                text = f"问：第{i}份第{n}页？答：保密{i}-{n}".ljust(10000 if i else 45000, "\u3000")
                loc("#pageTextValue").fill(text)
            loc("#applyPageText").click()
        loc("#pageRange").fill("*|1-2")
        with patch.dict(app.config, MAX_CONTENT_LENGTH=250000):
            with page.expect_response("**/check") as result:
                loc("#checkBtn").click()
            self.assertEqual(result.value.status, 422)
            self.assertNotIn("保密".encode(), result.value.request.post_data_buffer)
            loc("#showPageBatches").click()
            picker = loc("#pageBatch")
            self.assertIn("第 2 份材料", picker.inner_text())
            self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)
            for n in (1, 2, 3):
                picker.select_option(f"{n}|1-2")
                self.assertTrue(loc("#perFilePages").is_checked())
                fields = loc("#pdfPageOptions .range-groups input")
                self.assertEqual([field.input_value() for field in fields.all()], [str(n), "1-2"])
                with page.expect_response("**/check") as response:
                    loc("#checkBtn").click()
                body = response.value.request.post_data_buffer
                self.assertEqual(response.value.status, 200)
                self.assertEqual(body.count("保密".encode()), 2)
                self.assertIn(f"保密0-{n}".encode(), body)
                self.assertIn("保密1-1".encode(), body)
                self.assertEqual(response.value.json()["stats"]["notes_generated"], 4)
            picker.select_option("*|1-2")
            self.assertEqual([field.input_value() for field in fields.all()], ["", "1-2"])
            fields.first.fill("2")
            self.assertTrue(picker.is_hidden())
        self.assertFalse(any((self.root / "output").glob("*")))

    def test_request_only_sizes_on_overflow_and_send_complete_unicode_at_exact_limit(self):
        from test_pdf_recovery import SCAN, synthetic_pdf

        page = self.page
        loc = page.locator
        loc("#fileInput").set_input_files({"name": "讲义.pdf", "mimeType": "application/pdf",
                                            "buffer": synthetic_pdf([SCAN] * 3)})
        loc("#fileList .page-text-open").click()
        for n in (1, 2, 3):
            loc("#pageTextNumber").fill(str(n))
            text = f"问：题目{n}？答：保密📖é".ljust(50000, "\u3000")
            loc("#pageTextValue").fill("\ufeff" + text.replace("é", "e\u0301"))
        loc("#applyPageText").click()
        with patch.dict(app.config, MAX_CONTENT_LENGTH=350000):
            for action, url in (("#checkBtn", "**/check"), ("#generateBtn", "**/upload")):
                with page.expect_response(url) as result:
                    loc(action).click()
                response = result.value
                self.assertEqual(response.status, 422)
                self.assertNotIn("保密".encode(), response.request.post_data_buffer)
                self.assertLess(len(response.request.post_data_buffer), 10000)
                self.assertEqual(response.json()["page_batches"], [
                    {"pages": "1-2", "chars": 100000}, {"pages": "3", "chars": 50000}])
            self.assertFalse(any((self.root / "output").glob("*")))
            loc("#pageBatch").select_option("1-2")
            with page.expect_response("**/upload") as result:
                loc("#generateBtn").click()
            response = result.value
            self.assertEqual(response.status, 200)
            self.assertEqual(response.request.post_data_buffer.count("保密📖e\u0301".encode()), 2)
            self.assertEqual(response.json()["stats"]["notes_generated"], 2)
            self.assertNotIn("保密", loc("#result").inner_text())

    def test_unselected_transcript_words_stay_local_until_selected_in_current_and_previous_pdfs(self):
        page = self.page
        loc = page.locator
        pdf = Path(__file__).resolve().parents[1] / "examples" / "demo_ai_textbook.pdf"
        text = self.root / "附录.txt"
        text.write_text("问：独立？答：附件", encoding="utf8")
        loc("#fileInput").set_input_files([pdf, text, pdf])
        loc("#pageRange").fill("１｜2")
        loc("#previousLabel").click()
        loc("#previousFiles").set_input_files(pdf)
        loc("#previousPages").fill("２—２，２")
        for i, button in enumerate([loc("#fileList .page-text-open").first,
                                    loc("#fileList .page-text-open").last,
                                    loc("#previousNames .page-text-open")]):
            button.click()
            for n in (1, 2):
                loc("#pageTextNumber").fill(str(n))
                loc("#pageTextValue").fill(f"问：原题{i}{n}？答：private{i}{n}")
            loc("#applyPageText").click()

        for selector, url in [("#checkBtn", "/check"), ("#generateBtn", "/upload"), ("#openEditor", "/editor")]:
            with page.expect_response("**" + url) as pending:
                loc(selector).click()
            self.assertTrue(pending.value.ok)
            body = pending.value.request.post_data_buffer
            for key in (b"private11", b"private02", b"private21"):
                self.assertNotIn(key, body)
            for key in (b"private01", b"private12", b"private22"):
                self.assertIn(key, body)
        loc("#editor").wait_for()
        page.keyboard.press("Escape")
        loc("#pageRange").fill("2|1")
        loc("#previousPages").fill("1")
        with page.expect_response("**/check") as pending:
            loc("#checkBtn").click()
        self.assertTrue(pending.value.ok)
        body = pending.value.request.post_data_buffer
        for key in (b"private11", b"private02", b"private21"):
            self.assertIn(key, body)
        for key in (b"private01", b"private12", b"private22"):
            self.assertNotIn(key, body)

    def test_option_typing_reuses_transcripts_but_applying_a_revision_changes_the_request(self):
        from test_pdf_recovery import SCAN, synthetic_pdf

        page = self.page
        loc = page.locator
        pdf = {"name": "讲义.pdf", "mimeType": "application/pdf", "buffer": synthetic_pdf([SCAN])}
        loc("#fileInput").set_input_files(pdf)
        loc("#previousLabel").click()
        loc("#previousFiles").set_input_files(pdf)

        def transcript(group, answer):
            loc(group + " .page-text-open").click()
            loc("#pageTextValue").fill(f"问：首题？答：{answer}".ljust(42000))
            loc("#applyPageText").click()

        transcript("#fileList", "原答")
        transcript("#previousNames", "原答")
        loc("#generateBtn").click()
        loc("#previousSummary").filter(has_text="匹配 1 条").wait_for()
        # 检查重复序列化次数，不依赖浏览器速度或计时精度。
        count = page.evaluate("""() => {
            const deck = document.querySelector('#deckName');
            const stringify = JSON.stringify;
            let pages = 0;
            try {
                JSON.stringify = function(value, ...args) {
                    if (Array.isArray(value) && value[0]?.page && value[0].text) pages++;
                    return stringify(value, ...args);
                };
                for (const char of '新的牌组名') {
                    deck.value += char;
                    deck.dispatchEvent(new Event('input', {bubbles: true}));
                }
            } finally {
                JSON.stringify = stringify;
            }
            return pages;
        }""")
        self.assertEqual(count, 0)
        self.assertIn("新选项尚未应用", loc(".result-title").inner_text())
        transcript("#previousNames", "另一答")
        with page.expect_response("**/check") as check:
            loc("#checkBtn").click()
        self.assertEqual(check.value.json()["stats"]["previous_matches"], 0)
        transcript("#fileList", "另一答")
        with page.expect_response("**/upload") as result:
            loc("#generateBtn").click()
        self.assertEqual(result.value.json()["stats"]["previous_matches"], 1)
        self.assertNotIn("原答".encode(), result.value.request.post_data_buffer)
        self.assertEqual(result.value.request.post_data_buffer.count("另一答".encode()), 2)

    def test_reviewed_page_text_follows_same_named_files_and_survives_material_restore(self):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 480})
        pdf = Path(__file__).resolve().parents[1] / "examples" / "demo_ai_textbook.pdf"
        page.locator("#fileInput").set_input_files([pdf, pdf])
        page.locator("#pageRange").fill("1-2")
        page.locator("#outputFormat").select_option("all")
        page.locator("#bidirectional").check()
        openers = page.locator("#fileList .page-text-open")
        number = page.locator("#pageTextNumber")
        text = page.locator("#pageTextValue")
        openers.first.click()
        text.fill("问：原题？答：保密答案")
        number.fill("2")
        text.fill("次序{{c2::春}}和{{c500::秋}}")
        page.keyboard.press("Escape")
        self.assertIn("未保存", page.locator("#pageTextStatus").inner_text())
        self.assertLessEqual(page.locator("#pageTextStatus").evaluate("s => s.getBoundingClientRect().bottom"), 480)
        page.locator("#pageTextList").select_option("1")
        self.assertEqual(text.input_value(), "问：原题？答：保密答案")
        page.locator("#applyPageText").click()
        openers.last.click()
        text.fill("问：另一题？答：另一个答案")
        page.locator("#applyPageText").click()
        page.get_by_label("上移第 2 份 demo_ai_textbook.pdf").click()
        self.assertEqual(openers.all_inner_texts(), ["已补录 1 页", "已补录 2 页"])
        with patch("pdfplumber.page.Page.extract_text", return_value=""):
            page.locator("#generateBtn").click()
            page.locator("#result").wait_for()
            self.assertEqual(page.locator("#statCards").inner_text(), "6")
            self.assertNotIn("保密答案", page.locator("#result").inner_text())
            self.assertEqual(page.locator(".preview-card-front").all_text_contents(),
                             ["另一题？", "原题？", "次序［…］和［…］"])
            page.get_by_label("查看与编辑第 2 条笔记").click()
            page.locator("#noteBack").fill("校正答案")
            page.locator("#saveNotes").click()
            page.locator("#editor").wait_for(state="hidden")
            openers.last.click()
            text.fill("问：换题？答：替换答案")
            page.locator("#applyPageText").click()
            self.assertIn("重置编辑", page.locator("#generateBtn").inner_text())
            page.locator("#restoreMaterials").click()
            self.assertIn("有 1 页补录", page.locator("#pageLossImpact").inner_text())
            page.locator("#discardPageTexts").click()
            page.locator("#pageLoss").wait_for(state="hidden")
            openers.last.click()
            self.assertEqual(text.input_value(), "问：原题？答：保密答案")
            page.locator("#cancelPageText").click()
            with page.expect_response(lambda r: r.url.endswith("/upload")):
                page.locator("#generateBtn").click()
            with page.expect_download() as download:
                page.locator("#downloadButtons a[download$='.json']").click()
            records = json.loads(download.value.path().read_text("utf8"))
            self.assertEqual([r["back"] for r in records], ["另一个答案", "校正答案", "次序春和秋"])
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_refresh_guard_tracks_unbacked_pages_including_manual_edits_and_old_materials(self):
        page = self.page
        loc = page.locator
        pdf = Path(__file__).resolve().parents[1] / "examples" / "demo_ai_textbook.pdf"

        can_leave = self.can_leave

        loc("#fileInput").set_input_files(pdf)
        loc("#fileList .page-text-open").click()
        self.assertTrue(can_leave())
        loc("#pageTextValue").fill("问：手工订正？答：保密")
        self.assertFalse(can_leave())
        self.assertIn("1 页补录尚未备份", loc("#pageBackupHint").inner_text())
        loc("#applyPageText").click()
        with page.expect_event("dialog") as dialog:
            page.evaluate("() => setTimeout(() => location.reload(), 0)")
        self.assertEqual(dialog.value.type, "beforeunload")
        dialog.value.dismiss()
        loc("#fileList .page-text-open").click()
        with page.expect_download() as download:
            loc("#exportPageText").click()
        draft = self.root / "补录.json"
        download.value.save_as(str(draft))
        self.assertTrue(can_leave())
        page.reload()
        loc("#previousLabel").click()
        loc("#previousFiles").set_input_files(pdf)
        loc("#previousNames .page-text-open").click()
        loc("#pageTextFile").set_input_files(draft)
        loc("#pageTextStatus").filter(has_text="已读取 1 页").wait_for()
        self.assertTrue(can_leave())
        loc("#pageTextValue").fill("问：手工订正？答：另一份手改稿")
        self.assertFalse(can_leave())
        loc("#applyPageText").click()
        self.assertFalse(can_leave())
        loc("#clearPrevious").click()
        loc("#discardPageTexts").click()
        loc("#clearPrevious").wait_for(state="hidden")
        self.assertTrue(can_leave())
        self.assertEqual(page.evaluate("localStorage.length + sessionStorage.length"), 0)

    def test_applied_unsaved_page_is_still_guarded_when_editing_a_backed_version(self):
        from core.page_draft import FORMAT, pdf_digest, read_draft
        from test_pdf_recovery import SCAN, synthetic_pdf

        page, loc = self.page, self.page.locator
        pdf = self.root / "应用.pdf"
        pdf.write_bytes(synthetic_pdf([SCAN] * 3))
        starter, private = "问：一？答：海", "问：一？答：西湖，尚未备份"
        data = dict(format=FORMAT, pdf_sha256=pdf_digest(pdf), page_rotations=[[1, 90]],
                    pages=[dict(page=n, text=t) for n, t in enumerate((starter, "山", "水"), 1)])
        old = dict(name="核对.json", mimeType="application/json", buffer=json.dumps(data).encode())
        loc("#fileInput").set_input_files(pdf)
        opener, text = loc("#fileList .page-text-open"), loc("#pageTextValue")
        hint = loc("#pageBackupHint")
        opener.click()
        loc("#pageTextFile").set_input_files(old)
        loc("#pageTextStatus").filter(has_text="已读取 3 页").wait_for()
        self.assertTrue(self.can_leave())
        text.fill(private)
        loc("#applyPageText").click()
        for mode in ("clear", "retype", "new", "use"):
            opener.click()
            self.assertEqual(text.input_value(), private)
            if mode == "use":
                loc("#pageTextFile").set_input_files(old)
                loc("#draftDifferences").select_option("1")
                loc("#useOcr").click()
                self.assertEqual(text.input_value(), starter)
            else:
                text.fill({"clear": "", "retype": starter, "new": "手录"}[mode])
            self.assertIn("上次应用的补录另有 1 页尚未备份", hint.inner_text())
            self.assertNotIn(private, hint.inner_text())
            self.assertFalse(self.can_leave(), mode)
            if mode == "use":
                with page.expect_download() as download:
                    loc("#exportPageText").click()
                self.assertEqual(read_draft(pdf, download.value.path()), data["pages"])
                self.assertFalse(self.can_leave())
                with page.expect_event("dialog") as dialog:
                    page.evaluate("() => setTimeout(() => location.reload(), 0)")
                self.assertEqual(dialog.value.type, "beforeunload")
                dialog.value.dismiss()
            loc("#cancelPageText").click()
            self.assertFalse(self.can_leave())
        opener.click()
        self.assertEqual(text.input_value(), private)
        with page.expect_download() as download:
            loc("#exportPageText").click()
        self.assertEqual(read_draft(pdf, download.value.path())[0]["text"], private)
        self.assertTrue(self.can_leave())
        # 已下载的手改稿和备选旧稿都可恢复。采用另一份再放弃，不能遗忘第一份备份。
        loc("#pageTextFile").set_input_files(old)
        loc("#draftDifferences").select_option("1")
        loc("#useOcr").click()
        self.assertTrue(self.can_leave())
        loc("#pageRotation").select_option("180")
        self.assertFalse(self.can_leave())
        loc("#cancelPageText").click()
        self.assertTrue(self.can_leave())
        opener.click()
        self.assertEqual(text.input_value(), private)
        self.assertEqual(loc("#pageRotation").input_value(), "90")
        self.assertNotIn("尚未备份", hint.inner_text())

    def test_previous_pdf_backup_does_not_cover_the_applied_rotation_or_a_different_draft(self):
        from test_pdf_recovery import SCAN, synthetic_pdf

        loc = self.page.locator
        pdf = self.root / "两版.pdf"
        pdf.write_bytes(synthetic_pdf([SCAN]))
        loc("#previousLabel").click()
        loc("#previousFiles").set_input_files(pdf)
        opener = loc("#previousNames .page-text-open")
        opener.click()
        loc("#pageTextValue").fill("手改版本")
        with self.page.expect_download():
            loc("#exportPageText").click()
        loc("#pageRotation").select_option("90")
        loc("#applyPageText").click()
        opener.click()
        loc("#pageRotation").select_option("0")
        self.assertFalse(self.can_leave())
        self.assertIn("上次应用", loc("#pageBackupHint").inner_text())
        loc("#pageTextValue").fill("新修改")
        with self.page.expect_download():
            loc("#exportPageText").click()
        self.assertFalse(self.can_leave())
        loc("#applyPageText").click()
        self.assertTrue(self.can_leave())

    def test_protect_applied_transcripts_before_replacing_or_removing_same_named_files(self):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 500})
        loc = page.locator
        pdf = Path(__file__).resolve().parents[1] / "examples" / "demo_ai_textbook.pdf"
        loc("#fileInput").set_input_files([pdf, pdf])
        loc("#pageRange").fill("1|2")
        for i in range(2):
            loc("#fileList .page-text-open").nth(i).click()
            loc("#pageTextNumber").fill(str(i + 1))
            loc("#pageTextValue").fill(f"问：第{i}题？答：仅手稿{i}")
            loc("#applyPageText").click()
        loc("#fileList .file-remove").last.click()
        self.assertIn("第 2 份", loc("#pageLossImpact").inner_text())
        self.assertNotIn("仅手稿", loc("#pageLoss").inner_text())
        self.assertTrue(loc("#pageLoss [value=cancel]").evaluate("b => b === document.activeElement"))
        page.keyboard.press("Escape")
        loc("#pageLoss").wait_for(state="hidden")
        self.assertEqual(loc("#fileList .page-text-open").all_inner_texts(), ["已补录 1 页"] * 2)
        loc("#fileInput").set_input_files(pdf)
        self.assertIn("2 份 PDF 中有 2 页", loc("#pageLossImpact").inner_text())
        # 同一轮事件内取消替换、立即要求移除全部。等旧 close 派发后仍能回去查看。
        loc("#pageLoss").evaluate("""dialog => new Promise(resolve => {
            dialog.addEventListener('close', () => resolve(true), {once:true});
            dialog.querySelector('[value=cancel]').click();
            document.getElementById('fileRemove').click();
        })""")
        self.assertEqual(loc("#discardPageTexts").inner_text(), "仍然移除")
        loc("#reviewAtRisk").click()
        for i in range(2):
            loc("#pageTextSource").filter(has_text=f"第 {i + 1} 份").wait_for()
            self.assertIn(f"仅手稿{i}", loc("#pageTextValue").input_value())
            with page.expect_download() as event:
                loc("#exportPageText").click()
            rows = json.loads(event.value.path().read_text("utf8"))["pages"]
            self.assertEqual(rows, [{"page": i + 1, "text": f"问：第{i}题？答：仅手稿{i}"}])
            loc("#nextPageText" if i == 0 else "#applyPageText").click()
        self.assertEqual(loc("#pageRange").input_value(), "1|2")
        loc("#addFiles").set_input_files(pdf)
        self.assertEqual(loc("#fileList .page-text-open").count(), 3)
        loc("#fileList .file-remove").last.click()
        self.assertTrue(loc("#pageLoss").is_hidden())
        loc("#fileRemove").click()
        loc("#discardPageTexts").click()
        loc("#fileInfo").wait_for(state="hidden")
        loc("#fileInput").set_input_files(pdf)
        self.assertEqual(loc("#fileList .page-text-open").inner_text(), "按页补录")

    def test_partial_previous_pdf_opens_old_missing_page_and_rechecks_after_repair(self):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 520})
        pdf = Path(__file__).resolve().parents[1] / "examples" / "demo_ai_textbook.pdf"
        page.locator("#fileInput").set_input_files(pdf)
        page.locator("#pageRange").fill("1")
        page.locator("#previousLabel").click()
        page.locator("#previousFiles").set_input_files([pdf, pdf])
        page.locator("#previousPages").fill("1|1-2")
        with patch("pdfplumber.page.Page.extract_text", lambda p: "问：首题？答：旧答案" if p.page_number == 1 else ""):
            page.locator("#generateBtn").click()
            page.locator("#issuesSummary").click()
            self.assertIn("1 份旧版材料需核对", page.locator("#issuesSummary").inner_text())
            self.assertIn("可能不完整", page.locator("#previousSummary").inner_text())
            link = page.locator("#issuesDetails .pdf-issue-link")
            self.assertIn("旧版第 2 份", link.inner_text())
            link.click()
            self.assertEqual(page.locator("#pageTextNumber").input_value(), "2")
            page.locator("#pageTextValue").fill("问：次题？答：本页隐答")
            page.locator("#applyPageText").click()
            self.assertEqual(page.locator("#previousNames .page-text-open").all_inner_texts(), ["按页补录", "已补录 1 页"])
            self.assertNotIn("已补录", page.locator("#fileList").inner_text())
            link.click()
            self.assertTrue(link.is_disabled())
            page.locator("#generateBtn").click()
            page.locator("#result").wait_for()
            self.assertTrue(page.locator("#inputIssues").is_hidden())
            self.assertNotIn("可能不完整", page.locator("#previousSummary").inner_text())
            self.assertNotIn("本页隐答", page.locator("#result").inner_text())

    def test_previous_page_text_is_used_only_for_comparison_and_can_be_cleared(self):
        page = self.page
        pdf = Path(__file__).resolve().parents[1] / "examples" / "demo_ai_textbook.pdf"
        page.locator("#fileInput").set_input_files(pdf)
        page.locator("#pageRange").fill("1")
        page.locator("#previousLabel").click()
        page.locator("#previousFiles").set_input_files(pdf)
        page.locator("#previousPages").fill("1")
        page.locator("#updateAnswers").check()
        for selector, value in [("#fileList", "已订正"), ("#previousNames", "旧值")]:
            page.locator(selector + " .page-text-open").click()
            page.locator("#pageTextValue").fill("问：原题？答：" + value)
            page.locator("#applyPageText").click()
        page.locator("#generateBtn").click()
        page.locator("#result").wait_for()
        self.assertIn("修订答案 1 条", page.locator("#previousSummary").inner_text())
        self.assertNotIn("旧值", page.locator("#result").inner_text())
        page.locator("#previousNames .page-text-open").click()
        page.locator("#pageTextValue").clear()
        page.locator("#applyPageText").click()
        self.assertIn("尚未应用", page.locator(".result-title").inner_text())
        self.assertIn("已补录 1 页", page.locator("#fileList").inner_text())
        self.assertNotIn("已补录", page.locator("#previousNames").inner_text())

    def test_raw_page_text_repairs_skipped_questions_and_protects_manual_work(self):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 520})
        pdf = Path(__file__).resolve().parents[1] / "examples" / "demo_ai_textbook.pdf"
        page.locator("#fileInput").set_input_files(pdf)
        page.locator("#pageRange").fill("1-2")
        source = "问：首题？答：完整隐答\n问：缺答案？"
        reads = []
        page.on("request", lambda req: reads.append(req.url) if req.url.endswith("/pdf/page-text") else None)
        with patch("pdfplumber.page.Page.extract_text", lambda p: source if p.page_number == 1 else ""), \
                patch("web.app.ocr.languages", return_value=["zh-Hans-CN"]):
            page.locator("#generateBtn").click()
            page.locator("#issuesSummary").click()
            self.assertNotIn("完整隐答", page.locator("#result").inner_text())
            page.locator("#issuesDetails .pdf-issue-link").click()
            page.locator("#loadOcr").click()
            page.locator("#batchOcr").filter(has_text="批量识别 1 页").wait_for()
            self.assertFalse(reads)
            page.locator("#loadPageText").click()
            page.locator("#gotoPageLine").click()
            field = page.locator("#pageTextValue")
            self.assertEqual(field.input_value(), source)
            self.assertEqual(field.evaluate("s=>s.value.slice(s.selectionStart,s.selectionEnd)"), "问：缺答案？")
            field.fill(source + "答：人工修订")
            page.locator("#loadPageText").click()
            page.locator("#keepPageText").click()
            self.assertIn("人工修订", field.input_value())
            page.locator("#pageTextTargets").select_option("2")
            page.locator("#loadPageText").click()
            page.locator("#pageTextStatus").filter(has_text="没有可提取").wait_for()
            field.fill("问：补录？答：第二页")
            page.locator("#applyPageText").click()
            page.locator("#generateBtn").click()
            page.locator("#result").wait_for()
            self.assertEqual(page.locator("#statNotes").inner_text(), "3")
            self.assertTrue(page.locator("#inputIssues").is_hidden())
            self.assertNotIn("人工修订", page.locator("#result").inner_text())

    def test_read_native_columns_from_error_without_loading_ocr_or_overwriting_a_draft(self):
        from test_pdf_recovery import TWO_COLUMNS, synthetic_pdf

        page = self.page
        page.set_viewport_size({"width": 320, "height": 480})
        loc = page.locator
        loc("#fileInput").set_input_files({"name": "双栏.pdf", "mimeType": "application/pdf",
                                            "buffer": synthetic_pdf([TWO_COLUMNS])})
        with patch("web.app.ocr.languages") as languages, patch("web.app.ocr.recognize_page") as engine:
            loc("#checkBtn").click()
            loc("#error .pdf-issue-link").click()
            loc("#loadPageText").click()
            loc("#pageCheckSummary").filter(has_text="0 条笔记").wait_for()
            field = loc("#pageTextValue")
            original = field.input_value()
            self.assertIn("Italy? Q: Capital of Japan?", original)
            loc("#ocrColumns").select_option("2")
            loc("#loadPageText").click()
            loc("#candidateCheck").filter(has_text="2 条笔记").wait_for()
            self.assertEqual(field.input_value(), original)
            loc("#useOcr").click()
            loc("#undoAnswerMark").click()
            self.assertEqual(field.input_value(), original)
            self.assertIn("0 条笔记", loc("#pageCheckSummary").inner_text())
            loc("#loadPageText").click()
            loc("#useOcr").click()
            loc("#applyPageText").click()
            loc("#generateBtn").click()
            loc("#result").wait_for()
            self.assertEqual(loc(".preview-card-front").all_text_contents(), ["Capital of Italy?", "Capital of Japan?"])
            self.assertNotIn("Tokyo", loc("#result").inner_text())
            languages.assert_not_called()
            engine.assert_not_called()

    def test_batch_native_columns_leave_mixed_scans_and_manual_pages_for_separate_review(self):
        from test_pdf_recovery import TWO_COLUMNS, SCAN, FOOTER, synthetic_pdf

        page = self.page
        page.set_viewport_size({"width": 320, "height": 480})
        loc = page.locator
        second = TWO_COLUMNS.replace(b"Italy", b"China").replace(b"Rome", b"Beijing")
        pdf = synthetic_pdf([TWO_COLUMNS, SCAN + FOOTER, second, TWO_COLUMNS])
        loc("#fileInput").set_input_files({"name": "混合.pdf", "mimeType": "application/pdf", "buffer": pdf})
        with patch("web.app.ocr.languages", return_value=["en-US"]) as languages, \
                patch("web.app.ocr.recognize_page", return_value="Q: New? A: Yes") as engine:
            loc("#checkBtn").click()
            loc("#error .pdf-issue-link").click()
            loc("#pageTextTargets").select_option("4")
            loc("#pageTextValue").fill("问：手动？答：已有")
            loc("#ocrColumns").select_option("2")
            loc("#batchPageText").filter(has_text="2 页").click()
            loc("#pageTextStatus").filter(has_text="已填入 2 页").wait_for()
            self.assertTrue(loc("#batchPageText").is_hidden())
            self.assertEqual(loc("#pageTextValue").input_value(), "问：手动？答：已有")
            languages.assert_not_called()
            engine.assert_not_called()
            loc("#pageTextTargets").select_option("2")
            self.assertEqual(loc("#pageTextValue").input_value(), "")
            loc("#ocrColumns").select_option("1")
            loc("#loadOcr").click()
            loc("#batchOcr").filter(has_text="1 页").click()
            loc("#pageTextStatus").filter(has_text="已填入 1 页").wait_for()
            self.assertEqual([c.args[1] for c in engine.call_args_list], [2])
            loc("#applyPageText").click()
            loc("#generateBtn").click()
            loc("#result").wait_for()
            self.assertEqual(loc("#statNotes").inner_text(), "5")
            self.assertNotIn("已有", loc("#result").inner_text())

    def test_mixed_page_ocr_preserves_matched_questions_until_explicit_replacement(self):
        from test_pdf_recovery import QA, SCAN, FOOTER, synthetic_pdf

        self.page.set_viewport_size({"width": 320, "height": 520})
        loc = self.page.locator
        pdf = synthetic_pdf([SCAN + QA, SCAN + FOOTER])
        loc("#fileInput").set_input_files({"name": "混排.pdf", "mimeType": "application/pdf", "buffer": pdf})
        with patch("web.app.ocr.languages", return_value=["en-US"]), \
                patch("web.app.ocr.recognize_page", return_value="Q: New? A: Yes") as engine:
            loc("#checkBtn").click()
            loc("#checkResult .pdf-issue-link").click()
            self.assertIn("单页核对", loc("#pageTextTargets").inner_text())
            self.assertTrue(loc("#mixedPageHint").is_visible())
            loc("#loadOcr").click()
            loc("#batchOcr").filter(has_text="1 页").click()
            loc("#pageTextStatus").filter(has_text="已填入 1 页").wait_for()
            self.assertEqual([call.args[1] for call in engine.call_args_list], [2])
            loc("#readOcr").click()
            loc("#useOcr").wait_for()
            self.assertIn("New", loc("#ocrPreview").input_value())
            self.assertTrue(loc("#appendOcr").is_hidden())
            self.assertEqual(loc("#pageTextValue").input_value(), "")
            loc("#keepPageText").click()
            self.assertNotIn("Rome", loc("#pageTextFields").inner_text())
            loc("#reviewPages summary").click()
            loc("#reviewRange").fill("1-2")
            loc("#setReviewRange").click()
            loc("#batchOcr").filter(has_text="1 页").wait_for()
            loc("#applyPageText").click()
            loc("#generateBtn").click()
            loc("#result").wait_for()
            self.assertEqual(loc(".preview-card-front").all_text_contents(), ["Capital of Italy?", "New?"])
            self.assertNotIn("Rome", loc("#result").inner_text())

    def test_single_pdf_reads_reject_changed_digits_and_other_pages_even_with_valid_json(self):
        from test_pdf_recovery import QA, synthetic_pdf

        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 568})
        pdf = synthetic_pdf([QA.replace(b"Capital of Italy? A: Rome", b"Current? A: " + value)
                             for value in (b"4.7 mA", b"2.5 mA")])
        loc("#fileInput").set_input_files(dict(name="电流.pdf", mimeType="application/pdf", buffer=pdf))
        loc("#fileList .page-text-open").click()
        field, status = loc("#pageTextValue"), loc("#pageTextStatus")
        seen = []

        def intercept(route):
            response = route.fetch()
            headers, body = response.headers, response.body()
            self.assertEqual(headers["x-anki-batch"], route.request.headers["x-anki-batch"])
            self.assertNotIn(headers["x-anki-batch"], [h["x-anki-batch"] for h, _ in seen])
            seen.append((headers, body))
            if len(seen) == 1:
                self.assertIn(b"4.7 mA", body)
                body = body.replace(b"4.7 mA", b"1.7 mA")
            elif len(seen) == 2:
                headers = {k: v for k, v in headers.items() if k != "x-anki-result-sha256"}
            else:
                headers, body = seen[0]
            route.fulfill(headers=headers, body=body)

        page.route("**/pdf/page-text", intercept, times=3)
        for n in (1, 1, 2):
            loc("#pageTextNumber").fill(str(n))
            loc("#loadPageText").click()
            status.filter(has_text="未收到可核对的结果").wait_for()
            self.assertEqual(field.input_value(), "")
            self.assertTrue(loc("#ocrCandidate").is_hidden())
        loc("#loadPageText").click()
        status.filter(has_text="已填入原页文字").wait_for()
        self.assertEqual(field.input_value(), "Q: Current? A: 2.5 mA")
        self.assertEqual(len(seen), 3)
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_single_ocr_and_checks_reject_damaged_results_without_removing_the_manual_entry(self):
        from test_pdf_recovery import SCAN, synthetic_pdf

        page, loc = self.page, self.page.locator
        loc("#fileInput").set_input_files(dict(name="扫描.pdf", mimeType="application/pdf", buffer=synthetic_pdf([SCAN])))
        loc("#fileList .page-text-open").click()
        field, status = loc("#pageTextValue"), loc("#pageTextStatus")
        original = "Q: Voltage? A: 3.2 V"
        field.fill(original)

        def damage(route):
            response = route.fetch()
            body = response.body()
            if route.request.url.endswith("/ocr/page"):
                self.assertIn(b"3.8 V", body)
                body = body.replace(b"3.8 V", b"8.8 V")
            else:
                body = json.dumps(dict(response.json(), notes=0, cards=0)).encode()
            route.fulfill(response=response, body=body)

        page.route("**/pdf/check-text", damage, times=1)
        loc("#checkPageText").click()
        status.filter(has_text="本页检查失败").wait_for()
        self.assertEqual(field.input_value(), original)
        loc("#checkPageText").click()
        status.filter(has_text="检查完成").wait_for()
        with patch("web.app.ocr.languages", return_value=["en-US"]), \
                patch("web.app.ocr.recognize_page", return_value="Q: Voltage? A: 3.8 V"):
            loc("#loadOcr").click()
            page.route("**/ocr/page", damage, times=1)
            loc("#readOcr").click()
            status.filter(has_text="未收到可核对的结果").wait_for()
            self.assertTrue(loc("#ocrCandidate").is_hidden())
            self.assertEqual(field.input_value(), original)
            loc("#readOcr").click()
            loc("#useOcr").wait_for()
            self.assertEqual(loc("#ocrPreview").input_value(), "Q: Voltage? A: 3.8 V")
            self.assertEqual(field.input_value(), original)
            loc("#keepPageText").click()
            self.assertEqual(field.input_value(), original)

    def test_ocr_never_overwrites_manual_text_without_a_choice_or_after_switching_pages(self):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 480})
        pdf = Path(__file__).resolve().parents[1] / "examples" / "demo_ai_textbook.pdf"
        page.locator("#fileInput").set_input_files(pdf)
        page.locator("#fileList .page-text-open").click()
        text = page.locator("#pageTextValue")
        text.fill("问：一？答：手录")
        page.route("**/ocr/languages", lambda r: r.fulfill(json={"languages": ["en-US", "zh-Hans-CN"]}))
        page.locator("#loadOcr").click()
        read = page.locator("#readOcr")
        read.wait_for()
        self.assertEqual(page.locator("#ocrLanguage").input_value(), "zh-Hans-CN")
        delayed = []
        page.route("**/ocr/page", lambda r: delayed.append(r))
        for action in ("type", "switch", "escape", "stop"):
            with page.expect_request("**/ocr/page"):
                read.click()
            page.locator("#stopOcr").wait_for()
            self.assertTrue(page.locator("#applyPageText").is_disabled())
            if action == "type":
                text.fill("刚刚修改")
            elif action == "switch":
                page.locator("#pageTextNumber").fill("2")
            elif action == "escape":
                page.keyboard.press("Escape")
            else:
                page.locator("#stopOcr").click()
            delayed.pop(0).fulfill(json={"text": "过期识别稿"})
            read.wait_for()
            self.assertEqual(text.input_value(), "刚刚修改" if action == "type" else "")
            self.assertTrue(page.locator("#ocrCandidate").is_hidden())
        page.unroute("**/ocr/page")
        page.route("**/ocr/page", lambda r: fulfill_page_json(r, {"text": "问：第几页？答：新识别稿"}))
        read.click()
        page.locator("#pageTextStatus").filter(has_text="请核对").wait_for()
        self.assertEqual(text.input_value(), "问：第几页？答：新识别稿")
        page.locator("#pageTextNumber").fill("1")
        read.click()
        page.locator("#useOcr").wait_for()
        self.assertEqual(text.input_value(), "刚刚修改")
        self.assertTrue(page.locator("#applyPageText").is_disabled())
        page.locator("#keepPageText").click()
        self.assertEqual(text.input_value(), "刚刚修改")
        read.click()
        page.locator("#useOcr").click()
        self.assertEqual(text.input_value(), "问：第几页？答：新识别稿")
        page.locator("#applyPageText").click()
        self.assertIn("已补录 2 页", page.locator("#fileList").inner_text())
        self.assertNotIn("新识别稿", page.locator("body").inner_text())

    def test_ocr_unavailable_preserves_manual_page_text(self):
        page = self.page
        pdf = Path(__file__).resolve().parents[1] / "examples" / "demo_ai_textbook.pdf"
        page.locator("#fileInput").set_input_files(pdf)
        page.locator("#fileList .page-text-open").click()
        page.locator("#pageTextValue").fill("问：保留？答：手动答案")
        page.route("**/ocr/languages", lambda r: r.fulfill(status=422, json={"error": "请手动补录"}))
        page.locator("#loadOcr").click()
        page.locator("#pageTextStatus").filter(has_text="请手动补录").wait_for()
        page.locator("#applyPageText").click()
        page.locator("#fileList .page-text-open").click()
        self.assertEqual(page.locator("#pageTextValue").input_value(), "问：保留？答：手动答案")

    def test_move_misnumbered_transcripts_without_overwriting_or_losing_text(self):
        from test_pdf_recovery import SCAN, synthetic_pdf

        page = self.page
        page.set_viewport_size({"width": 320, "height": 520})
        loc = page.locator
        loc("#fileInput").set_input_files({"name": "校对.pdf", "mimeType": "application/pdf",
                                            "buffer": synthetic_pdf([SCAN] * 3)})
        loc(".page-text-open").click()
        for n in (1, 9, 8):
            loc("#pageTextNumber").fill(str(n))
            loc("#pageTextValue").fill(f"问：题目{n}？答：隐答")
        loc("#applyPageText").click()
        loc("#checkBtn").click()
        loc("#error .pdf-issue-link").filter(has_text="2 页").click()
        self.assertTrue(loc("#moveToPage").is_visible())
        for target, warning in [(1, "已有补录"), (4, "PDF 页码"), (3, "原补录已保留")]:
            if target == 3:
                page.route("**/pdf/selected-pages", lambda r: r.abort(), times=1)
            loc("#moveToPage").fill(str(target))
            loc("#movePage").click()
            loc("#pageTextStatus").filter(has_text=warning).wait_for()
            self.assertEqual(loc("#pageTextValue").input_value(), "问：题目8？答：隐答")
        for n, dest in [(8, 3), (9, 2)]:
            self.assertEqual(loc("#pageTextNumber").input_value(), str(n))
            loc("#moveToPage").fill(str(dest))
            loc("#movePage").click()
            loc("#pageTextStatus").filter(has_text=f"已将第 {n} 页").wait_for()
        self.assertEqual(loc("#pageTextNumber").input_value(), "2")
        self.assertEqual(loc("#pageTextValue").input_value(), "问：题目9？答：隐答")
        loc("#applyPageText").click()
        loc("#generateBtn").click()
        loc("#result").wait_for()
        self.assertEqual(loc(".preview-card-front").all_text_contents(), ["题目1？", "题目9？", "题目8？"])
        self.assertNotIn("隐答", loc("#result").inner_text())

    def test_inconsistent_selected_pages_cannot_change_the_list_move_text_or_merge_a_backup(self):
        import hashlib
        from test_pdf_recovery import SCAN, synthetic_pdf

        page = self.page
        page.set_viewport_size({"width": 320, "height": 568})
        loc = page.locator
        pdf = synthetic_pdf([SCAN] * 5)
        loc("#fileInput").set_input_files({"name": "校对.pdf", "mimeType": "application/pdf", "buffer": pdf})
        loc(".page-text-open").click()
        loc("#pageTextNumber").fill("9")
        original = "问：手改题？答：保留"
        loc("#pageTextValue").fill(original)
        loc("#applyPageText").click()
        loc("#checkBtn").click()
        loc("#error .pdf-issue-link").click()
        status = loc("#pageTextStatus")
        targets = loc("#pageTextTargets option")
        old = targets.all_text_contents()
        loc("#moveToPage").fill("3")
        page.route("**/pdf/selected-pages", lambda r: fulfill_page_json(r, {"total": 5, "pages": [2]}), times=1)
        loc("#movePage").click()
        status.filter(has_text="原补录已保留").wait_for()
        self.assertEqual(loc("#pageTextNumber").input_value(), "9")
        self.assertEqual(loc("#pageTextValue").input_value(), original)
        loc("#reviewPages summary").click()
        for spec, pages in (("3-5", [3, 3, 5]), ("5，3—4", [3, 5]), ("1,2", [2, 1]), ("1", ["1"]),
                            ("1-2", [1, 3]), ("1-3", [1, 2, 3, 4]), ("6", [6]), ("1-999999999", [1])):
            total = 999999999 if spec == "1-999999999" else 5
            page.route("**/pdf/selected-pages", lambda r: fulfill_page_json(r, {"total": total, "pages": pages}), times=1)
            loc("#reviewRange").fill(spec)
            loc("#setReviewRange").click()
            status.filter(has_text="原列表已保留").wait_for()
            self.assertEqual(targets.all_text_contents(), old)
            self.assertEqual(loc("#pageTextValue").input_value(), original)
        page.route("**/pdf/selected-pages", lambda r: fulfill_page_json(
            r, b'{"total":5,"pages":[3],"extra":"\xff"}'), times=1)
        loc("#reviewRange").fill("3")
        loc("#setReviewRange").click()
        status.filter(has_text="原列表已保留").wait_for()
        self.assertEqual(targets.all_text_contents(), old)
        loc("#movePage").click()
        status.filter(has_text="已将第 9 页").wait_for()
        self.assertEqual(loc("#pageTextNumber").input_value(), "3")
        draft = dict(format="anki-card-generator/pdf-text-v1", pdf_sha256=hashlib.sha256(pdf).hexdigest(),
                     pages=[dict(page=2, text="问：第二题？答：新稿")])
        file = {"name": "稿.json", "mimeType": "application/json", "buffer": json.dumps(draft).encode()}
        for result in ({"total": 5, "pages": [1, 2]}, {"total": 3, "pages": [1]}):
            page.route("**/pdf/selected-pages", lambda r: fulfill_page_json(r, result), times=1)
            with page.expect_response("**/pdf/selected-pages"):
                loc("#pageTextFile").set_input_files(file)
            status.filter(has_text="未合并").wait_for()
            self.assertEqual(loc("#pageTextList option").count(), 2)
            self.assertEqual(loc("#pageTextValue").input_value(), original)
        loc("#pageTextFile").set_input_files(file)
        status.filter(has_text="已读取 1 页").wait_for()
        loc("#reviewRange").fill("５，١—۳,2-4")
        loc("#setReviewRange").click()
        status.filter(has_text="已列出 5 页，其中 3 页尚未补录").wait_for()
        self.assertEqual(targets.count(), 6)
        self.assertEqual(loc("#pageTextNumber").input_value(), "1")
        self.assertLessEqual(loc("#pageTextDialog").evaluate("d=>d.scrollWidth-d.clientWidth"), 0)

    def test_manual_review_range_is_independent_of_export_and_keeps_original_issues_and_drafts(self):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 520})
        loc = page.locator
        pdf = Path(__file__).resolve().parents[1] / "examples" / "demo_ai_textbook.pdf"
        loc("#fileInput").set_input_files(pdf)
        loc("#pageRange").fill("1-3")
        with patch("pdfplumber.page.Page.extract_text", lambda p: "" if p.page_number == 1 else "问：已有？答：甲"), \
                patch("web.app.ocr.languages", return_value=["en-US"]) as languages, \
                patch("web.app.ocr.recognize_page", return_value="Q: OCR? A: Yes") as recognize:
            loc("#checkBtn").click()
            loc("#checkResult .pdf-issue-link").click()
            loc("#pageTextValue").fill("问：手录？答：保留")
            loc("#reviewPages summary").click()
            loc("#reviewRange").fill("３，１—２,3")
            loc("#reviewRange").press("Enter")
            loc("#pageTextStatus").filter(has_text="已列出 3 页，其中 2 页尚未补录").wait_for()
            self.assertEqual(loc("#pageTextNumber").input_value(), "2")
            languages.assert_not_called()
            recognize.assert_not_called()
            loc("#loadOcr").click()
            loc("#batchOcr").filter(has_text="2 页").wait_for()
            loc("#reviewRange").fill("2-999999")
            self.assertTrue(loc("#batchOcr").is_disabled())
            loc("#setReviewRange").click()
            loc("#pageTextStatus").filter(has_text="PDF 页码").wait_for()
            self.assertTrue(loc("#batchOcr").is_disabled())
            loc("#reviewRange").fill("３，１—２,3")
            loc("#batchOcr").click()
            loc("#pageTextStatus").filter(has_text="已填入 2 页").wait_for()
            self.assertEqual([call.args[1] for call in recognize.call_args_list], [2, 3])
            loc("#resetReviewRange").click()
            self.assertEqual(loc("#pageTextTargets option").count(), 2)
            self.assertEqual(loc("#pageTextValue").input_value(), "问：手录？答：保留")
            self.assertEqual(loc("#pageTextList option").count(), 4)
            self.assertLessEqual(loc("#pageTextDialog").evaluate("d=>d.scrollWidth-d.clientWidth"), 0)
            loc("#applyPageText").click()
            self.assertEqual(loc("#pageRange").input_value(), "1-3")
            self.assertFalse(any((self.root / "output").glob("*")))

    def test_page_lists_keep_unchanged_options_while_typing_and_remap_after_deleting_a_middle_page(self):
        page = self.page
        loc = page.locator
        pdf = Path(__file__).resolve().parents[1] / "examples" / "demo_ai_textbook.pdf"
        loc("#fileInput").set_input_files(pdf)
        loc("#fileList .page-text-open").click()
        loc("#reviewPages summary").click()
        loc("#reviewRange").fill("1-10")
        loc("#setReviewRange").click()
        loc("#pageTextStatus").filter(has_text="已列出 10 页").wait_for()
        for number in (10, 1, 5):
            loc("#pageTextTargets").select_option(str(number))
            loc("#pageTextValue").fill(f"问：第{number}页？答：甲")
        options = loc("#pageTextList option")
        self.assertEqual(options.all_text_contents(), ["已补录 3 页", "第 1 页", "第 5 页", "第 10 页"])
        self.assertEqual(loc("#pageTextList").input_value(), "5")
        changed = loc("#pageTextValue").evaluate("""field => {
            const lists = document.querySelectorAll('#pageTextList, #pageTextTargets, #pageProblems');
            const observer = new MutationObserver(() => {});
            for (const list of lists) observer.observe(list, {subtree: true, childList: true});
            field.value += '乙';
            field.dispatchEvent(new Event('input'));
            return observer.takeRecords().length;
        }""")
        self.assertEqual(changed, 0)
        loc("#pageTextValue").fill("")
        self.assertEqual(loc("#pageTextList").input_value(), "")
        self.assertEqual(options.all_text_contents(), ["已补录 2 页", "第 1 页", "第 10 页"])
        loc("#pageTextList").select_option("10")
        self.assertEqual(loc("#pageTextValue").input_value(), "问：第10页？答：甲")
        self.assertEqual(loc("#pageTextTargets").input_value(), "10")

    def test_rotating_one_scan_updates_preview_and_ocr_without_turning_other_pages(self):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 520})
        loc = page.locator
        pdf = Path(__file__).resolve().parents[1] / "examples" / "demo_ai_textbook.pdf"
        loc("#fileInput").set_input_files(pdf)
        loc("#pageRange").fill("1-2")
        with patch("pdfplumber.page.Page.extract_text", return_value=""), \
                patch("web.app.ocr.languages", return_value=["en-US"]), \
                patch("web.app.ocr.recognize_page", return_value="Q: Test? A: Yes") as engine:
            loc("#checkBtn").click()
            loc("#error .pdf-issue-link").click()
            rotation = loc("#pageRotation")
            loc("#pageTextTargets").select_option("2")
            rotation.select_option("270")
            self.assertTrue(loc("#pageImagePanel").is_hidden())
            loc("#showPageImage").click()
            loc("#pageImagePanel").wait_for()
            image = loc("#pageImage")
            width, height = image.evaluate("i => [i.naturalWidth, i.naturalHeight]")
            rotation.select_option("180")
            loc("#pageImagePanel").wait_for()
            self.assertEqual(image.evaluate("i => [i.naturalWidth, i.naturalHeight]"), [height, width])
            loc("#pageTextTargets").select_option("1")
            self.assertEqual(rotation.input_value(), "0")
            loc("#loadOcr").click()
            loc("#batchOcr").click()
            loc("#pageTextStatus").filter(has_text="已填入 2 页").wait_for()
            loc("#pageTextTargets").select_option("2")
            self.assertEqual(rotation.input_value(), "180")
            loc("#readOcr").click()
            loc("#ocrCandidate").wait_for()
            self.assertTrue(rotation.is_disabled())
            loc("#keepPageText").click()
            self.assertEqual([call.args[1:] for call in engine.call_args_list],
                             [(1, "en-US", 0), (2, "en-US", 180), (2, "en-US", 180)])
            loc("#pageTextValue").fill("")
            loc("#readOcr").click()
            loc("#pageCheckSummary").filter(has_text="1 条笔记").wait_for()
            self.assertTrue(loc("#checkPendingPages").is_hidden())
            loc("#pageTextValue").fill("Q: New? A: Yes")
            loc("#checkPendingPages").filter(has_text="剩余补录 1 页").wait_for()
            loc("#readOcr").click()
            loc("#useOcr").click()
            self.assertTrue(loc("#checkPendingPages").is_hidden())
            loc("#cancelPageText").click()
            loc("#fileList .page-text-open").click()
            loc("#pageTextNumber").fill("2")
            self.assertEqual(rotation.input_value(), "0")

    def test_previous_png_with_old_or_current_headers_is_hidden_until_the_correct_page_is_retried(self):
        from test_pdf_recovery import QA, synthetic_pdf

        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 568})
        pdf = synthetic_pdf([QA, QA.replace(b"Italy", b"France").replace(b"Rome", b"Paris")])
        loc("#fileInput").set_input_files(dict(name="首都.pdf", mimeType="application/pdf", buffer=pdf))
        loc("#fileList .page-text-open").click()
        toggle, image = loc("#showPageImage"), loc("#pageImage")
        replies = []

        def intercept(route):
            response = route.fetch()
            replies.append(response)
            if len(replies) == 2:
                # 上次的 PNG 和摘要都完好，但请求号不对。
                route.fulfill(response=replies[0])
            elif len(replies) == 3:
                # 本次请求的响应头配上另一张仍可解码的图。
                route.fulfill(response=response, body=replies[0].body())
            else:
                route.fulfill(response=response)

        page.route("**/pdf/page-image", intercept)
        toggle.click()
        image.wait_for()
        loc("#pageTextNumber").fill("2")
        loc("#pageTextValue").fill("答：巴黎")
        for _ in range(2):
            toggle.click()
            loc("#pageImageStatus").filter(has_text="无法显示原页").wait_for()
            self.assertTrue(image.is_hidden())
            self.assertIsNone(image.get_attribute("src"))
            self.assertEqual(loc("#pageTextValue").input_value(), "答：巴黎")
        toggle.click()
        image.wait_for()
        self.assertEqual(image.get_attribute("alt"), "PDF 第 2 页原图")
        self.assertEqual(len(replies), 4)
        self.assertNotEqual(replies[0].body(), replies[1].body())
        self.assertEqual(replies[1].body(), replies[-1].body())

    def test_page_image_is_opt_in_zoomable_and_discarded_on_navigation(self):
        page = self.page
        pdf = Path(__file__).resolve().parents[1] / "examples" / "demo_ai_textbook.pdf"
        page.locator("#fileInput").set_input_files(pdf)
        seen = []
        page.on("request", lambda req: seen.append(req.url) if req.url.endswith("/pdf/page-image") else None)
        page.locator("#fileList .page-text-open").click()
        page.locator("#pageTextValue").fill("问：手录？答：保密")
        self.assertEqual(seen, [])
        toggle, image = page.locator("#showPageImage"), page.locator("#pageImage")
        page.set_viewport_size({"width": 1100, "height": 760})
        toggle.click()
        image.wait_for()
        self.assertEqual(len(seen), 1)
        self.assertLess(image.bounding_box()["x"], page.locator("#pageTextValue").bounding_box()["x"])
        self.assertTrue(page.locator("#toPageText").is_hidden())
        page.set_viewport_size({"width": 320, "height": 480})
        viewport = page.locator("#pageImageViewport")
        viewport.evaluate("v => v.scrollTo(0, 80)")
        center = "v => (v.scrollTop + v.clientHeight / 2) / v.scrollHeight"
        initial = viewport.evaluate(center)
        page.locator("#zoomPageImage").click()
        self.assertAlmostEqual(viewport.evaluate(center), initial, delta=0.005)
        self.assertAlmostEqual(viewport.evaluate("v => v.scrollWidth / v.clientWidth"), 2, delta=0.01)
        scale = page.locator("#pageScale")
        scale.press("ArrowRight")
        self.assertEqual(scale.get_attribute("aria-valuetext"), "225%")
        scale.fill("400")
        self.assertEqual(page.locator("#pageScalePercent").inner_text(), "400%")
        self.assertAlmostEqual(viewport.evaluate(center), initial, delta=0.005)
        self.assertTrue(page.locator("#pageImageViewport").evaluate("el => el.scrollWidth > el.clientWidth"))
        self.assertTrue(page.locator("#pageTextDialog").evaluate("el => el.scrollWidth <= el.clientWidth"))
        viewport.evaluate("v => v.scrollTo(75, 160)")
        field = page.locator("#pageTextValue")
        field.evaluate("el => el.setSelectionRange(2, 4)")
        page.locator("#toPageText").click()
        self.assertEqual(page.evaluate("document.activeElement.id"), "pageTextValue")
        self.assertEqual(field.evaluate("el => el.value.slice(el.selectionStart, el.selectionEnd)"), "手录")
        self.assertGreater(field.bounding_box()["y"], 0)
        self.assertLess(field.bounding_box()["y"], page.locator("#applyPageText").bounding_box()["y"])
        page.locator("#toPageImage").click()
        self.assertEqual(page.evaluate("document.activeElement.id"), "pageImageViewport")
        self.assertEqual(viewport.evaluate("v => [v.scrollLeft, v.scrollTop]"), [75, 160])
        self.assertEqual(page.locator("#zoomPageImage").get_attribute("aria-pressed"), "true")
        self.assertEqual(len(seen), 1)
        page.locator("#pageTextNumber").fill("2")
        self.assertTrue(image.is_hidden())
        self.assertTrue(page.locator("#toPageImage").is_hidden())
        self.assertTrue(scale.is_hidden())
        self.assertEqual(scale.input_value(), "200")
        self.assertIsNone(image.get_attribute("src"))
        toggle.click()
        image.wait_for()
        self.assertEqual(viewport.evaluate("v => [v.scrollLeft, v.scrollTop]"), [0, 0])
        self.assertTrue(scale.is_hidden())
        toggle.click()
        delayed = []
        page.route("**/pdf/page-image", lambda r: delayed.append(r))
        with page.expect_request("**/pdf/page-image"):
            toggle.click()
        page.locator("#pageTextNumber").fill("1")
        delayed.pop().fulfill(status=422, json={"error": "过期错误"})
        self.assertEqual(page.locator("#pageTextValue").input_value(), "问：手录？答：保密")
        self.assertEqual(page.locator("#pageImageStatus").text_content(), "")
        self.assertTrue(image.is_hidden())
        page.unroute("**/pdf/page-image")
        toggle.click()
        image.wait_for()
        page.locator("#applyPageText").click()
        self.assertIsNone(image.get_attribute("src"))

    def test_ocr_check_locates_missing_answer_and_rechecks_manual_changes(self):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 520})
        pdf = Path(__file__).resolve().parents[1] / "examples" / "demo_ai_textbook.pdf"
        page.locator("#fileInput").set_input_files(pdf)
        page.locator("#bidirectional").check()
        page.locator("#fileList .page-text-open").click()
        original = "问：已识别？\n答：正常\n问：第二题？\n答 · 保密"
        with patch("web.app.ocr.languages", return_value=["zh-Hans-CN"]), \
                patch("web.app.ocr.recognize_page", return_value=original):
            page.locator("#loadOcr").click()
            page.locator("#readOcr").click()
            page.locator("#pageCheckSummary").filter(has_text="1 条笔记 · 2 张 Anki 卡片 · 1 行待核对").wait_for()
        page.locator("#gotoPageLine").click()
        field = page.locator("#pageTextValue")
        self.assertEqual(field.evaluate("el=>el.value.slice(el.selectionStart,el.selectionEnd)"), "问：第二题？")
        field.fill(original.replace("答 · ", "答："))
        self.assertTrue(page.locator("#pageCheckResult").is_hidden())
        page.locator("#checkPageText").click()
        page.locator("#pageCheckSummary").filter(has_text="2 条笔记 · 4 张 Anki 卡片").wait_for()
        self.assertTrue(page.locator("#gotoPageLine").is_hidden())
        self.assertFalse((self.root / "output").exists())
        page.locator("#pageTextNumber").fill("2")
        self.assertTrue(page.locator("#pageCheckResult").is_hidden())
        self.assertTrue(page.locator("#checkPageText").is_disabled())

    def test_check_symbol_lines_after_format_issues_without_replacing_the_answer(self):
        from test_pdf_recovery import SCAN, synthetic_pdf

        page = self.page
        page.set_viewport_size({"width": 320, "height": 500})
        loc = page.locator
        loc("#fileInput").set_input_files({"name": "试卷.pdf", "mimeType": "application/pdf",
                                            "buffer": synthetic_pdf([SCAN])})
        loc("#fileList .page-text-open").click()
        field, summary = loc("#pageTextValue"), loc("#pageCheckSummary")
        raw = "问：水的化学式？\n答： H20\n问：地点？\n答，北京\n问：小数？答：2 · 54"
        with patch("web.app.ocr.languages", return_value=["zh-Hans-CN"]), \
                patch("web.app.ocr.recognize_page", return_value=raw):
            loc("#loadOcr").click()
            loc("#readOcr").click()
            summary.filter(has_text="1 行待核对 · 2 行需核对字符").wait_for()
        self.assertEqual(field.input_value(), raw)
        self.assertEqual(loc("#pageCheckLine").input_value(), "3")
        loc("#fixAnswerMark").click()
        summary.filter(has_text="3 条笔记 · 3 张 Anki 卡片 · 2 行需核对字符").wait_for()
        self.assertTrue(loc("#fixAnswerMark").is_hidden())
        self.assertIn("字母 O", loc("#pageCheckMessage").inner_text())
        self.assertNotIn("H20", loc("#pageCheckResult").inner_text())
        loc("#gotoPageLine").click()
        self.assertEqual(field.evaluate("e=>e.value.slice(e.selectionStart, e.selectionEnd)"), "答： H20")
        loc("#pageCheckLine").select_option("5")
        self.assertIn("小数点", loc("#pageCheckMessage").inner_text())
        self.assertEqual(field.input_value(), raw.replace("答，", "答："))
        field.fill(field.input_value().replace("H20", "H2O").replace("2 · 54", "2.54"))
        loc("#checkPageText").click()
        summary.filter(has_text="3 条笔记").wait_for()
        self.assertTrue(loc("#pageCheckLine").is_hidden())
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_batch_check_finds_misread_character_after_json_restore_and_returns_to_the_right_page(self):
        from core.page_draft import write_draft
        from test_pdf_recovery import QA, SCAN, synthetic_pdf
        page = self.page
        page.set_viewport_size({"width": 320, "height": 520})
        loc = page.locator
        pdf, draft = self.root / "试卷.pdf", self.root / "校对.json"
        pdf.write_bytes(synthetic_pdf([QA, SCAN]))
        raw = "问：水的化学式？\n答：H20"
        write_draft(pdf, draft, [dict(page=2, text=raw)])
        loc("#fileInput").set_input_files(pdf)
        loc(".page-text-open").click()
        loc("#pageTextFile").set_input_files(draft)
        loc("#pageTextStatus").filter(has_text="已读取 1 页").wait_for()
        loc("#applyPageText").click()
        loc("#checkBtn").click()
        loc("#checkResult").filter(has_text="第 2 页补录第 2 行需核对字符").wait_for()
        self.assertNotIn("H20", loc("#checkResult").inner_text())
        loc("#checkResult .pdf-issue-link").click()
        self.assertEqual(loc("#pageTextNumber").input_value(), "2")
        self.assertIn("核对补录字符", loc("#pageTextTargets").inner_text())
        loc("#checkPageText").click()
        loc("#gotoPageLine").click()
        field = loc("#pageTextValue")
        self.assertEqual(field.evaluate("e=>e.value.slice(e.selectionStart,e.selectionEnd)"), "答：H20")
        field.fill(raw.replace("H20", "H2O"))
        self.assertIn("待复查", loc("#pageTextTargets").inner_text())
        loc("#checkPageText").click()
        loc("#pageTextTargets option").filter(has_text="已填").wait_for(state="attached")
        loc("#applyPageText").click()
        loc("#checkBtn").click()
        loc("#checkResult").filter(has_text="预计导出 2 条笔记").wait_for()
        self.assertNotIn("需核对字符", loc("#checkResult").inner_text())
        self.assertEqual(loc("#checkResult .pdf-issue-link").count(), 0)

    def test_review_choice_key_on_its_own_or_inline_without_changing_other_marks(self):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 520})
        loc = page.locator
        pdf = Path(__file__).resolve().parents[1] / "examples" / "demo_ai_textbook.pdf"
        loc("#fileInput").set_input_files(pdf)
        loc(".page-text-open").click()
        field = loc("#pageTextValue")
        check = loc("#pageCheckSummary")
        repair = loc("#fixAnswerMark")
        original = ("笔记 📖\n下列质数 〖 答案 · B)\nA. 4 B. 5 C. 6\n  答案 · B\n"
                    "哪些是质数？ A. 3 B. 4 C. 7 参考答案，Ａ、Ｃ\n解析：补充\n"
                    "下列正确的是【A】\nA. 4 B. 5\n答案 · B")
        field.fill(original)
        loc("#checkPageText").click()
        check.filter(has_text="3 行待核对").wait_for()
        self.assertIn("第 4 行", repair.inner_text())
        loc("#pageCheckLine").select_option("5")
        self.assertIn("参考答案，", repair.inner_text())
        self.assertNotIn("Ａ、Ｃ", repair.inner_text())
        repair.click()
        check.filter(has_text="1 条笔记").wait_for()
        self.assertEqual(field.input_value(), original.replace("参考答案，", "参考答案："))
        loc("#undoAnswerMark").click()
        check.filter(has_text="3 行待核对").wait_for()
        self.assertEqual(field.input_value(), original)
        repair.click()
        check.filter(has_text="2 行待核对").wait_for()
        self.assertEqual(field.input_value(), original.replace("  答案 · B", "  答案：B"))
        repair.click()
        check.filter(has_text="2 条笔记").wait_for()
        self.assertIn("1 行待核对", check.inner_text())
        self.assertTrue(repair.is_hidden())
        self.assertTrue(field.input_value().endswith("答案 · B"))
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_missing_choice_colon_requires_confirmation_and_preserves_the_letter_and_score(self):
        from test_pdf_recovery import SCAN, synthetic_pdf
        page = self.page
        page.set_viewport_size({"width": 320, "height": 520})
        loc = page.locator
        loc("#fileInput").set_input_files({"name": "扫描页.pdf", "mimeType": "application/pdf",
                                            "buffer": synthetic_pdf([SCAN])})
        loc(".page-text-open").click()
        field = loc("#pageTextValue")
        original = ("问：哪个较大？ (B) 2 分\nA. 12\nB. 31\n答案 B\n"
                    "问：下列哪些为正？【A、C】（共3分）\nA. 3 B. -2 C. 4 参考答案Ａ、Ｃ\n"
                    "问：哪个较小？【A】（2分）\nA. 1 B. 5 答案 B")
        field.fill(original)
        loc("#checkPageText").click()
        check, repair = loc("#pageCheckSummary"), loc("#fixAnswerMark")
        check.filter(has_text="3 行待核对").wait_for()
        self.assertIn("第 4 行", repair.inner_text())
        self.assertNotIn("答案 B", repair.inner_text())
        self.assertEqual(field.input_value(), original)
        repair.click()
        check.filter(has_text="1 条笔记").wait_for()
        self.assertEqual(field.input_value(), original.replace("答案 B", "答案：B", 1))
        loc("#undoAnswerMark").click()
        check.filter(has_text="3 行待核对").wait_for()
        self.assertEqual(field.input_value(), original)
        loc("#pageCheckLine").select_option("6")
        self.assertNotIn("Ａ、Ｃ", repair.inner_text())
        repair.click()
        check.filter(has_text="1 条笔记").wait_for()
        self.assertEqual(field.input_value(), original.replace("参考答案", "参考答案："))
        repair.click()
        check.filter(has_text="2 条笔记").wait_for()
        self.assertTrue(repair.is_hidden())
        self.assertTrue(field.input_value().endswith("A. 1 B. 5 答案 B"))
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_split_choice_score_needs_location_then_confirmation_and_preserves_raw_spaces_on_undo(self):
        from test_pdf_recovery import SCAN, synthetic_pdf

        page = self.page
        page.set_viewport_size({"width": 320, "height": 520})
        loc = page.locator
        loc("#fileInput").set_input_files({"name": "分栏.pdf", "mimeType": "application/pdf",
                                            "buffer": synthetic_pdf([SCAN])})
        loc("#fileList .page-text-open").click()
        field, fix, locate = loc("#pageTextValue"), loc("#fixAnswerMark"), loc("#gotoPageLine")
        summary, line = loc("#pageCheckSummary"), loc("#pageCheckLine")
        body = "问：哪个数更大？ B\n　\n （共 1.5 分）\n  \nA. 1 4\nB. 33\n答案：B"
        original = "问：𠀀首题？答：保留\n\n" + body + "\n问：后题？答：保留"
        field.fill(original)
        loc("#checkPageText").click()
        summary.filter(has_text="2 条笔记").wait_for()
        self.assertEqual(line.input_value(), "3")
        self.assertIn("分值", loc("#pageCheckMessage").inner_text())
        self.assertTrue(fix.is_hidden())
        locate.click()
        self.assertEqual(field.evaluate("e => e.value.slice(e.selectionStart, e.selectionEnd)"), body)
        self.assertIn("第 3 至 9 行", fix.inner_text())
        self.assertNotIn("答案：B", loc("#pageCheckResult").inner_text())
        self.assertEqual(field.input_value(), original)
        fix.click()
        summary.filter(has_text="3 条笔记").wait_for()
        self.assertEqual(field.input_value(), original.replace("\n　\n", " ").replace("\n  \n", "\n"))
        self.assertEqual(line.input_value(), "4")  # 数字仍须核对，合并未改动选项。
        loc("#undoAnswerMark").click()
        summary.filter(has_text="2 条笔记").wait_for()
        self.assertEqual(field.input_value(), original)
        self.assertTrue(fix.is_hidden())
        locate.click()
        field.fill(original.replace("答案：B", "答案：A"))
        self.assertTrue(fix.is_hidden())
        loc("#checkPageText").click()
        summary.filter(has_text="2 条笔记").wait_for()
        locate.click()
        self.assertTrue(fix.is_hidden())
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_confirm_spaces_after_measurement_blanks_preserves_keys_and_undo(self):
        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 568})
        pdf = Path(__file__).resolve().parents[1] / "examples" / "demo_ai_textbook.pdf"
        loc("#fileInput").set_input_files(pdf)
        loc(".page-text-open").click()
        field, summary = loc("#pageTextValue"), loc("#pageCheckSummary")
        fix, undo = loc("#fixAnswerMark"), loc("#undoAnswerMark")
        line = "  📐 电压是___V，电流是＿＿＿mA。答：3.3、10  "
        raw = "记录 📖\u2028" + line + "\nQ: Charge ___C. Answer: 18"
        spaced = raw.replace("___V", "___ V").replace("＿＿＿mA", "＿＿＿ mA")
        field.fill(raw)
        loc("#checkPageText").click()
        summary.filter(has_text="1 行待核对").wait_for()
        self.assertTrue(fix.is_hidden())
        loc("#gotoPageLine").click()
        self.assertEqual(field.evaluate("el => el.value.slice(el.selectionStart, el.selectionEnd)"), line)
        self.assertIn("2 处", fix.inner_text())
        self.assertNotIn("3.3", fix.inner_text())
        fix.click()
        summary.filter(has_text="2 条笔记").wait_for()
        self.assertEqual(field.input_value(), spaced)
        undo.click()
        summary.filter(has_text="1 行待核对").wait_for()
        self.assertEqual(field.input_value(), raw)
        loc("#pageCheckLine").select_option("3")
        self.assertIn("问答", loc("#pageCheckMessage").inner_text())
        self.assertTrue(fix.is_hidden())
        loc("#gotoPageLine").click()
        fix.click()
        summary.filter(has_text="1 条笔记").wait_for()
        self.assertEqual(field.input_value(), raw.replace("___C", "___ C"))
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_confirm_blank_key_only_leaves_scanned_numbers_and_units_for_review(self):
        self.page.set_viewport_size({"width": 320, "height": 568})
        loc = self.page.locator
        pdf = Path(__file__).resolve().parents[1] / "examples" / "demo_ai_textbook.pdf"
        loc("#fileInput").set_input_files(pdf)
        loc(".page-text-open").click()
        field, summary = loc("#pageTextValue"), loc("#pageCheckSummary")
        fix, undo = loc("#fixAnswerMark"), loc("#undoAnswerMark")
        raw = "笔记 📖\u2028问：长度 ___ 厘米。答 · 20\n问题：路程 ＿＿＿ （看刻度）参考答案 · 1 1 干米"
        field.fill(raw)
        loc("#checkPageText").click()
        summary.filter(has_text="2 行待核对").wait_for()
        loc("#pageCheckLine").select_option("3")
        self.assertIn("第 3 行", fix.inner_text())
        self.assertNotIn("干米", fix.inner_text())
        fix.click()
        summary.filter(has_text="1 条笔记").wait_for()
        self.assertEqual(field.input_value(), raw.replace("参考答案 · ", "参考答案："))
        undo.click()
        summary.filter(has_text="2 行待核对").wait_for()
        self.assertEqual(field.input_value(), raw)
        fix.click()
        summary.filter(has_text="1 条笔记").wait_for()
        fix.click()
        summary.filter(has_text="2 条笔记").wait_for()
        self.assertEqual(field.input_value(), raw.replace(" · ", "："))
        self.assertTrue(fix.is_hidden())
        self.assertIn("干", loc("#pageCheckMessage").inner_text())
        field.fill("问：长度 ___ 厘米。答 · 20\n答：另一个值")
        loc("#checkPageText").click()
        summary.filter(has_text="0 条笔记").wait_for()
        self.assertTrue(fix.is_hidden())

    def test_fix_only_selected_ocr_answer_marker_and_undo_without_rewriting_other_lines(self):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 500})
        loc = page.locator
        pdf = Path(__file__).resolve().parents[1] / "examples" / "demo_ai_textbook.pdf"
        loc("#fileInput").set_input_files(pdf)
        loc("#fileList .page-text-open").click()
        field, summary = loc("#pageTextValue"), loc("#pageCheckSummary")
        fix, undo = loc("#fixAnswerMark"), loc("#undoAnswerMark")
        raw = "笔记 📖\u2028问：甲？\n  答 · 北京\n问题：乙？\n答案 ． Paris  ·  原文  "
        field.fill(raw)
        loc("#checkPageText").click()
        summary.filter(has_text="2 行待核对").wait_for()
        loc("#pageCheckLine").select_option("4")
        self.assertIn("第 5 行", fix.inner_text())
        self.assertNotIn("Paris", fix.inner_text())
        self.assertEqual(field.input_value(), raw)
        fix.click()
        summary.filter(has_text="1 条笔记").wait_for()
        self.assertEqual(field.input_value(), raw.replace("答案 ． ", "答案："))
        undo.click()
        summary.filter(has_text="2 行待核对").wait_for()
        self.assertEqual(field.input_value(), raw)
        fix.click()
        summary.filter(has_text="1 行待核对").wait_for()
        self.assertEqual(field.input_value(), raw.replace("答 · ", "答："))
        fix.click()
        summary.filter(has_text="2 条笔记").wait_for()
        self.assertTrue(fix.is_hidden())
        self.assertTrue(undo.is_visible())
        field.fill("问：单位？\n答．5 cm\n问：已有？答：是\n答 · 保留")
        self.assertTrue(undo.is_hidden())
        loc("#checkPageText").click()
        loc("#pageCheckLine").wait_for()
        self.assertTrue(fix.is_hidden())
        field.fill(raw)
        loc("#checkPageText").click()
        fix.click()
        undo.wait_for()
        loc("#pageTextNumber").fill("2")
        self.assertTrue(undo.is_hidden())
        self.assertEqual(field.input_value(), "")

    def test_confirm_ocr_vocabulary_separator_locate_broken_letters_and_restore_page_backup(self):
        from test_pdf_recovery import SCAN, synthetic_pdf

        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 568})
        pdf = dict(name="外语.pdf", mimeType="application/pdf", buffer=synthetic_pdf([SCAN]))
        loc("#fileInput").set_input_files(pdf)
        loc("#fileList .page-text-open").click()
        field, fix = loc("#pageTextValue"), loc("#fixAnswerMark")
        summary, line = loc("#pageCheckSummary"), loc("#pageCheckLine")
        for wrong in ("答、5 cm", "答、A. 北京 B. 上海", "答、参考解析", "答、城市\nA. 北京"):
            field.fill("问：city? " + wrong)
            with page.expect_response("**/pdf/check-text"):
                loc("#checkPageText").click()
            summary.filter(has_text="待核对").wait_for()
            self.assertTrue(fix.is_hidden())

        raw = "问： class? 答、班级\n问：city?\n答 、 城市\n问：（ 0 《 or ？\n答：颜色"
        field.fill(raw)
        loc("#checkPageText").click()
        summary.filter(has_text="2 行待核对").wait_for()
        self.assertIn("答、", fix.inner_text())
        fix.click()
        summary.filter(has_text="2 条笔记").wait_for()
        self.assertEqual(field.input_value(), raw.replace("答、", "答："))
        loc("#undoAnswerMark").click()
        summary.filter(has_text="2 行待核对").wait_for()
        self.assertEqual(field.input_value(), raw)
        fix.click()
        summary.filter(has_text="2 条笔记").wait_for()
        self.assertIn("第 3 行", fix.inner_text())
        fix.click()
        summary.filter(has_text="3 条笔记 · 3 张 Anki 卡片 · 1 行需核对字符").wait_for()
        expected = raw.replace("答、", "答：").replace("答 、", "答：")
        self.assertEqual(field.input_value(), expected)
        self.assertEqual(line.input_value(), "4")
        self.assertTrue(fix.is_hidden())
        self.assertIn("书名号", loc("#pageCheckMessage").inner_text())
        self.assertNotIn("颜色", loc("#pageCheckResult").inner_text())
        loc("#gotoPageLine").click()
        self.assertEqual(field.evaluate("e=>e.value.slice(e.selectionStart,e.selectionEnd)"), "问：（ 0 《 or ？")
        with page.expect_download() as download:
            loc("#exportPageText").click()
        draft = self.root / "词汇.json"
        download.value.save_as(draft)
        page.reload()
        loc("#fileInput").set_input_files(pdf)
        loc("#fileList .page-text-open").click()
        loc("#pageTextFile").set_input_files(draft)
        loc("#pageTextStatus").filter(has_text="已读取 1 页").wait_for()
        self.assertEqual(field.input_value(), expected)
        field.fill(expected.replace("（ 0 《 or ？", "color？"))
        loc("#applyPageText").click()
        loc("#generateBtn").click()
        loc("#result.show").wait_for()
        self.assertEqual(loc(".preview-card-front").all_text_contents(), ["class?", "city?", "color？"])
        self.assertNotIn("班级", loc("#result").inner_text())
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_fix_inline_ocr_answer_only_at_the_selected_question(self):
        from test_pdf_recovery import SCAN, synthetic_pdf

        page = self.page
        page.set_viewport_size({"width": 320, "height": 520})
        loc = page.locator
        loc("#fileInput").set_input_files({"name": "原页.pdf", "mimeType": "application/pdf",
                                            "buffer": synthetic_pdf([SCAN])})
        loc("#fileList .page-text-open").click()
        field, fix = loc("#pageTextValue"), loc("#fixAnswerMark")
        summary, line = loc("#pageCheckSummary"), loc("#pageCheckLine")
        raw = ("问：📖型号？答 · 华夏一号\n编号？  答 · 京 AI 2345\n问：时长？答．5 秒\n"
               "问：水果？平果\n问：甲？答 · 乙？答 · 丙")
        field.fill(raw)
        loc("#checkPageText").click()
        summary.filter(has_text="5 行待核对").wait_for()
        for n in ("3", "4", "5"):
            line.select_option(n)
            self.assertTrue(fix.is_hidden())
        line.select_option("2")
        self.assertIn("第 2 行", fix.inner_text())
        self.assertNotIn("2345", fix.inner_text())
        self.assertEqual(field.input_value(), raw)
        fix.click()
        summary.filter(has_text="1 条笔记").wait_for()
        self.assertEqual(field.input_value(), raw.replace("答 · 京", "答：京"))
        loc("#undoAnswerMark").click()
        summary.filter(has_text="5 行待核对").wait_for()
        self.assertEqual(field.input_value(), raw)
        fix.click()
        summary.filter(has_text="1 条笔记").wait_for()
        self.assertEqual(field.input_value(), raw.replace("答 · 华", "答：华"))
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_confirm_english_prompt_marker_on_its_own_without_changing_the_question_or_answer(self):
        from test_pdf_recovery import SCAN, synthetic_pdf

        self.page.set_viewport_size({"width": 320, "height": 520})
        loc = self.page.locator
        loc("#fileInput").set_input_files({"name": "练习.pdf", "mimeType": "application/pdf",
                                          "buffer": synthetic_pdf([SCAN])})
        loc("#fileList .page-text-open").click()
        field, fix, undo = loc("#pageTextValue"), loc("#fixAnswerMark"), loc("#undoAnswerMark")
        summary = loc("#pageCheckSummary")
        raw = "Q: Capital of Italy? A: Rome\n  Q'. Capital Of Japan? A: Tokyo\nQ · Capital of Peru?\nAnswer: Lima"
        field.fill(raw)
        loc("#checkPageText").click()
        summary.filter(has_text="2 行需核对字符").wait_for()
        self.assertEqual(field.input_value(), raw)
        self.assertIn("第 2 行「Q'.」改为「Q:」", fix.inner_text())
        self.assertNotIn("Tokyo", fix.inner_text())
        fix.click()
        summary.filter(has_text="1 行需核对字符").wait_for()
        self.assertEqual(field.input_value(), raw.replace("Q'.", "Q:"))
        undo.click()
        summary.filter(has_text="2 行需核对字符").wait_for()
        self.assertEqual(field.input_value(), raw)
        loc("#pageCheckLine").select_option("3")
        fix.click()
        summary.filter(has_text="1 行需核对字符").wait_for()
        self.assertEqual(field.input_value(), raw.replace("Q ·", "Q:"))
        for start in ("Q", "0", "Q.Capital", "Q,", "Q. A."):
            field.fill(f"Q: Capital of Italy? A: Rome\n{start} Capital of Japan? A: Tokyo")
            with self.page.expect_response("**/pdf/check-text"):
                loc("#checkPageText").click()
            summary.wait_for()
            self.assertTrue(fix.is_hidden(), start)
        self.assertLessEqual(self.page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_ocr_double_mark_repair_follows_only_the_selected_unfinished_question(self):
        from test_pdf_recovery import SCAN, synthetic_pdf

        loc = self.page.locator
        loc("#fileInput").set_input_files({"name": "练习.pdf", "mimeType": "application/pdf",
                                          "buffer": synthetic_pdf([SCAN])})
        loc("#fileList .page-text-open").click()
        field, line = loc("#pageTextValue"), loc("#pageCheckLine")
        fix, summary = loc("#fixAnswerMark"), loc("#pageCheckSummary")
        raw = "问 · 城市？答 · 上海\n\n问 · 一干加一干等于几？答 · 二干\n问题 ． 水果？ · 苹果"
        field.fill(raw)
        loc("#checkPageText").click()
        summary.filter(has_text="2 行待核对").wait_for()
        line.select_option("3")
        fix.click()
        fix.filter(has_text="第 3 行「答 ·」").wait_for()
        self.assertEqual(line.input_value(), "3")
        first = raw.replace("问 · 一", "问：一")
        self.assertEqual(field.input_value(), first)
        fix.click()
        summary.filter(has_text="1 条笔记").wait_for()
        self.assertEqual(field.input_value(), first.replace("答 · 二", "答：二"))
        self.assertEqual(line.input_value(), "1")
        loc("#undoAnswerMark").click()
        summary.filter(has_text="2 行待核对").wait_for()
        self.assertEqual(field.input_value(), first)
        self.assertEqual(line.input_value(), "1")
        line.select_option("4")
        fix.click()
        summary.filter(has_text="3 行待核对").wait_for()
        self.assertEqual(line.input_value(), "4")
        self.assertTrue(fix.is_hidden())
        loc("#gotoPageLine").click()
        self.assertIn("第 4 行", fix.inner_text())
        self.assertNotIn("苹果", fix.inner_text())

    def test_confirm_a_damaged_prompt_and_locate_residual_answer_mark_before_replacing_it(self):
        from test_pdf_recovery import SCAN, synthetic_pdf

        page = self.page
        page.set_viewport_size({"width": 320, "height": 520})
        loc = page.locator
        loc("#fileInput").set_input_files({"name": "双栏.pdf", "mimeType": "application/pdf",
                                           "buffer": synthetic_pdf([SCAN])})
        loc("#fileList .page-text-open").click()
        field, fix, undo = loc("#pageTextValue"), loc("#fixAnswerMark"), loc("#undoAnswerMark")
        summary, line = loc("#pageCheckSummary"), loc("#pageCheckLine")
        raw = "问 · 📖城市？答：上海\n  问题 ． 水果？ · 苹果\n问 · 颜色？答红色"
        field.fill(raw)
        loc("#checkPageText").click()
        summary.filter(has_text="3 行需核对字符").wait_for()
        self.assertEqual(field.input_value(), raw)
        self.assertIn("改为「问：」", fix.inner_text())
        self.assertNotIn("上海", fix.inner_text())
        line.select_option("2")
        self.assertIn("改为「问题：」", fix.inner_text())
        fix.click()
        summary.filter(has_text="2 行需核对字符").wait_for()
        changed = raw.replace("问题 ． ", "问题：")
        self.assertEqual(field.input_value(), changed)
        self.assertTrue(fix.is_hidden())
        self.assertIn("问标", undo.inner_text())
        undo.click()
        summary.filter(has_text="3 行需核对字符").wait_for()
        self.assertEqual(field.input_value(), raw)
        line.select_option("2")
        fix.click()
        summary.filter(has_text="2 行需核对字符").wait_for()
        loc("#gotoPageLine").click()
        self.assertIn("将「·」改为「答：」", fix.inner_text())
        self.assertNotIn("苹果", fix.inner_text())
        fix.click()
        summary.filter(has_text="2 条笔记").wait_for()
        self.assertEqual(field.input_value(), changed.replace(" · 苹果", " 答：苹果"))
        undo.click()
        summary.filter(has_text="1 行待核对").wait_for()
        self.assertEqual(field.input_value(), changed)
        line.select_option("3")
        fix.click()
        summary.filter(has_text="2 行待核对").wait_for()
        line.select_option("3")
        loc("#gotoPageLine").click()
        self.assertTrue(fix.is_hidden())
        self.assertTrue(field.input_value().endswith("问：颜色？答红色"))
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_ocr_question_and_short_answer_above_verified_footer_can_be_located_from_either_line(self):
        import hashlib
        from test_pdf_recovery import SCAN, synthetic_pdf

        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 520})
        pdf = synthetic_pdf([SCAN])
        loc("#fileInput").set_input_files(dict(name="记录.pdf", mimeType="application/pdf", buffer=pdf))
        loc("#fileList .page-text-open").click()
        pair = "Q: Model?\n\nA: IOA"
        raw = "Q: Length ___ cm.\nA: 12\n\n05\n\n" + pair + "\n1/1"
        draft = dict(format="anki-card-generator/pdf-text-v1", pdf_sha256=hashlib.sha256(pdf).hexdigest(),
                     pages=[dict(page=1, text=raw)])
        loc("#pageTextFile").set_input_files(dict(name="识别.json", mimeType="application/json",
                                                  buffer=json.dumps(draft).encode()))
        loc("#pageTextStatus").filter(has_text="已读取 1 页").wait_for()
        field, fix, line = loc("#pageTextValue"), loc("#fixAnswerMark"), loc("#pageCheckLine")
        summary = loc("#pageCheckSummary")
        loc("#checkPageText").click()
        summary.filter(has_text="1 条笔记").wait_for()
        for number in ("6", "8"):
            line.select_option(number)
            self.assertTrue(fix.is_hidden())
            self.assertIn("页码", loc("#pageCheckMessage").inner_text())
            loc("#gotoPageLine").click()
            self.assertEqual(field.evaluate("el=>el.value.slice(el.selectionStart,el.selectionEnd)"), pair)
            self.assertIn("确认第 6、8 行", fix.inner_text())
            self.assertEqual(field.input_value(), raw)
        fix.click()
        summary.filter(has_text="2 条笔记").wait_for()
        self.assertEqual(field.input_value(), raw.replace("?\n\nA:", "?\nA:"))
        loc("#undoAnswerMark").click()
        summary.filter(has_text="1 条笔记").wait_for()
        self.assertEqual(field.input_value(), raw)
        for footer in ("１ ／ １", "Page 1 of 1", "第 1 页 共 1 页"):
            value = "问：体积？\n \n答：28 rn3\n" + footer
            field.fill(value)
            loc("#checkPageText").click()
            summary.filter(has_text="0 条笔记").wait_for()
            line.select_option("3")
            self.assertIn("上标", loc("#pageCheckMessage").inner_text())
            loc("#gotoPageLine").click()
            fix.click()
            summary.filter(has_text="1 条笔记").wait_for()
            self.assertEqual(field.input_value(), value.replace("\n \n", "\n"))
        for other in ("1/2", "2/1", "1/1\nB. 其他", "1/1 + 1", "第 1 页 共 2 页", "备注", "B. 选项"):
            source = pair + "\n" + other
            field.fill(source)
            loc("#checkPageText").click()
            summary.filter(has_text="0 条笔记").wait_for()
            for number in ("1", "3"):
                line.select_option(number)
                loc("#gotoPageLine").click()
                self.assertTrue(fix.is_hidden(), other)
            self.assertEqual(field.input_value(), source)
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_locate_detached_exponent_without_filling_an_unreadable_charge(self):
        from test_pdf_recovery import SCAN, synthetic_pdf

        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 520})
        loc("#fileInput").set_input_files(dict(name="测量.pdf", mimeType="application/pdf",
                                              buffer=synthetic_pdf([SCAN])))
        loc("#fileList .page-text-open").click()
        field = loc("#pageTextValue")
        raw = "测量 📖\n03\n-19\n1.7 x IO\n\n04\nQ: Length ___ cm.\nA: 12"
        field.fill(raw)
        loc("#checkPageText").click()
        loc("#pageCheckSummary").filter(has_text="1 条笔记").wait_for()
        loc("#pageCheckMessage").filter(has_text="第 3 至 4 行").wait_for()
        loc("#gotoPageLine").click()
        self.assertEqual(field.evaluate("e => e.value.slice(e.selectionStart, e.selectionEnd)"), "-19\n1.7 x IO")
        self.assertTrue(loc("#fixAnswerMark").is_hidden())
        self.assertEqual(field.input_value(), raw)
        loc("#showPageImage").click()
        loc("#pageImage").wait_for()
        loc("#gotoPageLine").click()
        page.keyboard.insert_text("电荷量为 ___ C。答：1.7 × 10⁻¹⁹")
        loc("#checkPageText").click()
        loc("#pageCheckSummary").filter(has_text="2 条笔记").wait_for()
        self.assertNotIn("需核对字符", loc("#pageCheckSummary").inner_text())
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_locate_scan_fragments_with_a_damaged_marker_before_retyping_the_answer(self):
        from test_pdf_recovery import SCAN, synthetic_pdf

        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 520})
        loc("#fileInput").set_input_files(dict(name="记录.pdf", mimeType="application/pdf",
                                              buffer=synthetic_pdf([SCAN])))
        loc("#fileList .page-text-open").click()
        loc("#showPageImage").click()
        loc("#pageImage").wait_for()
        first = "Q: Charge? A. 1.6 x C"
        second = "Q: Volume?\nA. 28 rn3"
        third = "Q: ModeI?\u2028\nA. 1 OA"
        raw = "原页 📖\n" + first + "\n\n" + second + "\n\n" + third + "\n\n核对要点"
        field, fix = loc("#pageTextValue"), loc("#fixAnswerMark")
        field.fill(raw)
        loc("#checkPageText").click()
        msg = loc("#pageCheckMessage")
        loc("#pageCheckSummary").filter(has_text="3 行需核对字符").wait_for()
        for n, part, hint in ((2, first, "乘号"), (4, second, "上标"), (7, third, "型号")):
            loc("#pageCheckLine").select_option(str(n))
            self.assertIn(hint, msg.inner_text())
            self.assertIn("选项", msg.inner_text())
            self.assertNotIn(part.split("A. ")[1], msg.inner_text())
            loc("#gotoPageLine").click()
            self.assertEqual(field.evaluate("el=>el.value.slice(el.selectionStart,el.selectionEnd)"), part)
            self.assertTrue(fix.is_hidden())
            self.assertEqual(field.input_value(), raw)
        page.keyboard.insert_text("Q: Model? A: 10A")
        loc("#checkPageText").click()
        loc("#pageCheckSummary").filter(has_text="1 条笔记").wait_for()
        self.assertEqual(field.input_value(), raw.replace(third, "Q: Model? A: 10A"))
        # 明确冒号后仍允许确认去掉空行，原来的读数警告要继续显示。
        field.fill("Q: Charge?\n\nA: 1.6 x C")
        loc("#checkPageText").click()
        loc("#pageCheckSummary").filter(has_text="0 条笔记").wait_for()
        loc("#pageCheckLine").select_option("3")
        self.assertIn("乘号", msg.inner_text())
        loc("#gotoPageLine").click()
        self.assertEqual(field.evaluate("el=>el.value.slice(el.selectionStart,el.selectionEnd)"), field.input_value())
        loc("#pageCheckLine").select_option("1")
        loc("#gotoPageLine").click()
        fix.click()
        loc("#pageCheckSummary").filter(has_text="1 条笔记").wait_for()
        self.assertIn("指数", msg.inner_text())
        self.assertEqual(field.input_value(), "Q: Charge?\nA: 1.6 x C")
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_locate_split_measurements_without_changing_damaged_units(self):
        from test_pdf_recovery import SCAN, synthetic_pdf

        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 520})
        loc("#fileInput").set_input_files(dict(name="测量.pdf", mimeType="application/pdf",
                                              buffer=synthetic_pdf([SCAN])))
        loc("#fileList .page-text-open").click()
        first = "电流\n\nmA 与\n\nmA0\n\n答： 10 、 20"
        second = "电荷量为\n \nCO\u2028\n答： 1 ． 7 × 10 一"
        raw = "读数 📖\n\n01\n\n" + first + "\n\n02\n\n" + second + "\n\n03\n\nQ: Length\n\ncm.\n\nA. 12"
        field, fix = loc("#pageTextValue"), loc("#fixAnswerMark")
        field.fill(raw)
        # 越界或自相矛盾的范围不能交给确认按钮，也不能标成检查完成。
        for damaged in ("measurement_gaps", "split_blanks"):
            def incomplete(route):
                data = route.fetch().json()
                if damaged == "measurement_gaps":
                    data[damaged]["23"] = 28
                else:
                    data[damaged]["11"]["fillable"] = True
                fulfill_page_json(route, data)

            page.route("**/pdf/check-text", incomplete, times=1)
            with page.expect_response("**/pdf/check-text"):
                loc("#checkPageText").click()
            loc("#pageTextStatus").filter(has_text="本页检查失败").wait_for()
            self.assertTrue(fix.is_hidden())
            self.assertEqual(field.input_value(), raw)
        loc("#checkPageText").click()
        msg, locate = loc("#pageCheckMessage"), loc("#gotoPageLine")
        msg.filter(has_text="第 5 至 11 行").wait_for()
        # 先打开下一道题的确认按钮，切回含可疑读数的题时必须收起。
        loc("#pageCheckLine").select_option("23")
        locate.click()
        self.assertTrue(fix.is_visible())
        for n, part in (("11", first), ("19", second)):
            loc("#pageCheckLine").select_option(n)
            self.assertIn("单位末尾", msg.inner_text())
            self.assertNotIn(part.splitlines()[-1], msg.inner_text())
            self.assertTrue(fix.is_hidden())
            locate.click()
            self.assertEqual(field.evaluate("el=>el.value.slice(el.selectionStart,el.selectionEnd)"), part)
            self.assertTrue(fix.is_hidden())
            self.assertEqual(field.input_value(), raw)
        self.assertIn("上标", msg.inner_text())
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_confirm_two_split_readings_only_after_correcting_units_and_decimal_by_hand(self):
        from test_pdf_recovery import SCAN, synthetic_pdf

        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 568})
        loc("#fileInput").set_input_files(dict(name="双读数.pdf", mimeType="application/pdf",
                                              buffer=synthetic_pdf([SCAN])))
        loc("#fileList .page-text-open").click()
        raw = "读数 📖\n\n01\n\n电压为\n \nV, 功率为\u2028\nWO\n\n答： 3 ， 3 、 8\n\n02"
        field, fix = loc("#pageTextValue"), loc("#fixAnswerMark")
        locate, summary = loc("#gotoPageLine"), loc("#pageCheckSummary")
        for damaged in (raw, raw.replace("WO", "W。"), raw.replace("3 ， 3", "3.3")):
            field.fill(damaged)
            loc("#checkPageText").click()
            loc("#pageCheckMessage").filter(has_text="第 5 至 11 行").wait_for()
            locate.click()
            self.assertTrue(fix.is_hidden())
            self.assertEqual(field.input_value(), damaged)
        clean = raw.replace("WO", "W。").replace("3 ， 3", "3.3")
        field.fill(clean)
        loc("#checkPageText").click()
        loc("#pageCheckMessage").filter(has_text="两处横线").wait_for()
        self.assertTrue(fix.is_hidden())
        self.assertNotIn("3.3", loc("#pageCheckMessage").inner_text())
        locate.click()
        self.assertIn("两处横线", fix.inner_text())
        self.assertEqual(field.evaluate("el=>el.value.slice(el.selectionStart,el.selectionEnd)"),
                         clean[clean.index("电压为"):clean.index("\n\n02")])
        changed = "读数 📖\n\n01\n\n电压为 ___ V, 功率为 ___ W。\n答： 3.3 、 8\n\n02"
        fix.click()
        summary.filter(has_text="1 条笔记").wait_for()
        self.assertEqual(field.input_value(), changed)
        loc("#undoAnswerMark").click()
        summary.filter(has_text="0 条笔记").wait_for()
        self.assertEqual(field.input_value(), clean)
        locate.click()
        fix.click()
        summary.filter(has_text="1 条笔记").wait_for()
        loc("#applyPageText").click()
        with page.expect_response("**/upload") as exported:
            loc("#generateBtn").click()
        data = exported.value.json()
        self.assertEqual((data["stats"]["notes_generated"], data["stats"]["cards_generated"]), (1, 2))
        self.assertNotIn("3.3", data["preview"][0]["front"])
        loc("#openEditor").click()
        loc("#editor").wait_for()
        self.assertEqual(loc("#noteFront").input_value(), "电压为 {{c1::3.3}} V, 功率为 {{c2::8}} W。")
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_confirm_separate_measurement_key_and_blank_after_locating_the_whole_question(self):
        from test_pdf_recovery import SCAN, synthetic_pdf

        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 520})
        loc("#fileInput").set_input_files(dict(name="测量.pdf", mimeType="application/pdf",
                                              buffer=synthetic_pdf([SCAN])))
        loc("#fileList .page-text-open").click()
        part = "Q: Length\n  \ncm.\u2028\nA. 12"
        raw = "记录 📖\n04\n\n" + part + "\n\n05\n\nQ: Voltage\n\nmV\n\nA: −12.5"
        field, fix = loc("#pageTextValue"), loc("#fixAnswerMark")
        summary, locate = loc("#pageCheckSummary"), loc("#gotoPageLine")
        field.fill(raw)
        loc("#checkPageText").click()
        loc("#pageCheckMessage").filter(has_text="第 4 至 8 行").wait_for()
        self.assertTrue(fix.is_hidden())
        self.assertEqual(field.input_value(), raw)
        self.assertIn("选项", loc("#pageCheckMessage").inner_text())
        locate.click()
        self.assertEqual(field.evaluate("el=>el.value.slice(el.selectionStart,el.selectionEnd)"), part)
        self.assertIn("答标", fix.inner_text())
        self.assertNotIn("12", fix.inner_text())
        fix.click()
        summary.filter(has_text="1 条笔记").wait_for()
        changed = raw.replace(part, "Q: Length ___ cm.\nA: 12")
        self.assertEqual(field.input_value(), changed)
        loc("#undoAnswerMark").click()
        summary.filter(has_text="0 条笔记").wait_for()
        self.assertEqual(field.input_value(), raw)
        loc("#pageCheckLine").select_option("12")
        self.assertTrue(fix.is_hidden())
        locate.click()
        self.assertIn("补回横线", fix.inner_text())
        fix.click()
        summary.filter(has_text="1 条笔记").wait_for()
        self.assertEqual(field.input_value(), raw.replace("Voltage\n\nmV\n\n", "Voltage ___ mV\n"))
        locate.click()
        field.fill(raw + "\nB. 15")
        self.assertTrue(fix.is_hidden())
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_separated_scanned_blanks_select_full_range_before_fill_and_undo(self):
        from test_pdf_recovery import SCAN, synthetic_pdf

        self.page.set_viewport_size({"width": 320, "height": 520})
        loc = self.page.locator
        loc("#fileInput").set_input_files({"name": "测量.pdf", "mimeType": "application/pdf",
                                           "buffer": synthetic_pdf([SCAN])})
        loc("#fileList .page-text-open").click()
        first = "Probe A:\n  \nand\n\n. A: 12; 14"
        second = "Probe E:\n\nand\n\n. A: 7"
        original = "问：𠀀首题？答：原答\n" + first + "\n\n" + second
        field, fix, locate = loc("#pageTextValue"), loc("#fixAnswerMark"), loc("#gotoPageLine")
        summary = loc("#pageCheckSummary")
        field.fill(original)
        loc("#checkPageText").click()
        summary.filter(has_text="2 行待核对").wait_for()
        self.assertTrue(fix.is_hidden())
        self.assertIn("第 2 至 6 行", loc("#pageCheckMessage").inner_text())
        locate.click()
        self.assertEqual(field.evaluate("el => el.value.slice(el.selectionStart, el.selectionEnd)"), first)
        self.assertEqual(field.input_value(), original)
        self.assertIn("补入 2 处下划线", fix.inner_text())
        self.assertNotIn("12; 14", fix.inner_text())
        fix.click()
        summary.filter(has_text="2 条笔记 · 3 张 Anki 卡片").wait_for()
        self.assertEqual(field.input_value(), original.replace(first, "Probe A: ___ and ___. A: 12; 14"))
        self.assertTrue(fix.is_hidden())
        loc("#undoAnswerMark").click()
        summary.filter(has_text="2 行待核对").wait_for()
        self.assertEqual(field.input_value(), original)
        loc("#pageCheckLine").select_option("12")
        locate.click()
        self.assertEqual(field.evaluate("el => el.value.slice(el.selectionStart, el.selectionEnd)"), second)
        self.assertIn("手动核对", loc("#pageCheckMessage").inner_text())
        self.assertTrue(fix.is_hidden())
        self.assertEqual(field.input_value(), original)
        loc("#pageCheckLine").select_option("6")
        locate.click()
        field.fill(original + "\n新题")
        self.assertTrue(fix.is_hidden())

    def test_unmarked_word_gloss_requires_locating_both_lines_before_fix_and_undo(self):
        from test_pdf_recovery import SCAN, synthetic_pdf

        self.page.set_viewport_size({"width": 320, "height": 520})
        loc = self.page.locator
        loc("#fileInput").set_input_files({"name": "词表.pdf", "mimeType": "application/pdf",
                                           "buffer": synthetic_pdf([SCAN])})
        loc("#fileList .page-text-open").click()
        field, fix, locate = loc("#pageTextValue"), loc("#fixAnswerMark"), loc("#gotoPageLine")
        summary = loc("#pageCheckSummary")
        original = "问：𠀀首题？答：原答\n bank?  \n  河岸\nNew York？\n纽约\n02 / 02"
        field.fill(original)
        loc("#checkPageText").click()
        summary.filter(has_text="2 行待核对").wait_for()
        self.assertTrue(fix.is_hidden())
        self.assertIn("定位原文", loc("#pageCheckMessage").inner_text())
        locate.click()
        selected = field.evaluate("el => el.value.slice(el.selectionStart, el.selectionEnd)")
        self.assertEqual(selected, " bank?  \n  河岸")
        self.assertIn("确认第 2、3 行", fix.inner_text())
        self.assertNotIn("河岸", fix.inner_text())
        self.assertEqual(field.input_value(), original)
        fix.click()
        summary.filter(has_text="2 条笔记").wait_for()
        self.assertTrue(fix.is_hidden())
        self.assertEqual(field.input_value(), original.replace("  河岸", "  答：河岸"))
        self.assertIn("第 3 行", loc("#undoAnswerMark").inner_text())
        loc("#undoAnswerMark").click()
        summary.filter(has_text="2 行待核对").wait_for()
        self.assertEqual(field.input_value(), original)
        self.assertTrue(fix.is_hidden())
        field.fill("CO 《 or ？\n颜色\n01 / 02")
        loc("#checkPageText").click()
        loc("#pageCheckMessage").filter(has_text="核对单词").wait_for()
        locate.click()
        self.assertTrue(fix.is_hidden())
        self.assertLessEqual(self.page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_unmarked_inline_answer_requires_location_and_confirmation_before_insertion(self):
        from test_pdf_recovery import SCAN, synthetic_pdf

        page = self.page
        page.set_viewport_size({"width": 320, "height": 520})
        loc = page.locator
        loc("#fileInput").set_input_files({"name": "识别.pdf", "mimeType": "application/pdf",
                                           "buffer": synthetic_pdf([SCAN])})
        loc("#fileList .page-text-open").click()
        field, fix, locate = loc("#pageTextValue"), loc("#fixAnswerMark"), loc("#gotoPageLine")
        summary, line = loc("#pageCheckSummary"), loc("#pageCheckLine")
        original = "问：首题？答：原答\n问：哪种水果？苹果\n问题：𠀀地名？  北京"
        field.fill(original)
        loc("#checkPageText").click()
        summary.filter(has_text="2 行待核对").wait_for()
        self.assertTrue(fix.is_hidden())
        self.assertIn("定位原文", loc("#pageCheckMessage").inner_text())
        locate.click()
        self.assertIn("确认第 2 行", fix.inner_text())
        self.assertNotIn("苹果", fix.inner_text())
        line.select_option("3")
        self.assertTrue(fix.is_hidden())
        locate.click()
        self.assertIn("确认第 3 行", fix.inner_text())
        self.assertEqual(field.input_value(), original)
        fix.click()
        summary.filter(has_text="2 条笔记").wait_for()
        self.assertEqual(field.input_value(), original.replace("  北京", "  答：北京"))
        loc("#undoAnswerMark").click()
        summary.filter(has_text="2 行待核对").wait_for()
        self.assertEqual(field.input_value(), original)
        self.assertTrue(fix.is_hidden())
        for tail in ("5秒", "A. 苹果", "答", "答案错误", "苹果？香蕉", "苹果\n下一行文字",
                     "· 5秒", "： A. 苹果", "· 苹果\n· 香蕉", "· 苹果\n答：香蕉"):
            field.fill("问：哪种水果？" + tail)
            loc("#checkPageText").click()
            locate.click()
            self.assertTrue(fix.is_hidden(), tail)
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_confirm_unspaced_chinese_answer_prefix_and_keep_indentation_and_undo(self):
        from test_pdf_recovery import SCAN, synthetic_pdf

        self.page.set_viewport_size({"width": 320, "height": 520})
        loc = self.page.locator
        loc("#fileInput").set_input_files({"name": "练习.pdf", "mimeType": "application/pdf",
                                          "buffer": synthetic_pdf([SCAN])})
        loc(".page-text-open").click()
        field, fix, undo = loc("#pageTextValue"), loc("#fixAnswerMark"), loc("#undoAnswerMark")
        summary = loc("#pageCheckSummary")
        raw = "问：📖首都在哪里？\n  ：北京\n问：一周几天？\n·七天\n问 · 地名？答：京都"
        field.fill(raw)
        loc("#checkPageText").click()
        summary.filter(has_text="2 行待核对").wait_for()
        self.assertIn("1 条笔记", summary.inner_text())  # 末题已有完整答标，仅需核对问标
        self.assertEqual(field.input_value(), raw)
        for i, marker in enumerate(("：北京", "·七天"), 1):
            self.assertIn(f"确认是答案后，将第 {i * 2} 行", fix.inner_text())
            self.assertNotIn(marker[1:], fix.inner_text())
            fix.click()
            summary.filter(has_text=f"{i + 1} 条笔记").wait_for()
            self.assertIn("1 行需核对字符", summary.inner_text())
            raw = raw.replace(marker, "答：" + marker[1:])
            self.assertEqual(field.input_value(), raw)
        undo.click()
        summary.filter(has_text="1 行待核对").wait_for()
        self.assertEqual(field.input_value(), raw.replace("答：七天", "·七天"))
        field.fill("问：📖地名？：北京")
        loc("#checkPageText").click()
        loc("#gotoPageLine").click()
        self.assertNotIn("北京", fix.inner_text())
        fix.click()
        summary.filter(has_text="1 条笔记").wait_for()
        self.assertEqual(field.input_value(), "问：📖地名？答：北京")
        for tail in ("·5厘米", "：A.甲", ":Paris", "：答案", "：说明", "：甲\n：乙", "·甲\n普通文字", "::原文"):
            field.fill("问：内容？\n" + tail)
            loc("#checkPageText").click()
            loc("#pageCheckLine").wait_for()
            self.assertTrue(fix.is_hidden(), tail)
        self.assertLessEqual(self.page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_missing_ocr_answer_prefix_is_optional_and_excludes_numbers_and_lists(self):
        from test_pdf_recovery import SCAN, synthetic_pdf

        page = self.page
        page.set_viewport_size({"width": 320, "height": 520})
        loc = page.locator
        loc("#fileInput").set_input_files({"name": "原页.pdf", "mimeType": "application/pdf",
                                            "buffer": synthetic_pdf([SCAN])})
        loc("#fileList .page-text-open").click()
        field, fix = loc("#pageTextValue"), loc("#fixAnswerMark")
        summary = loc("#pageCheckSummary")
        raw = "问：氧化铁？\n  · Fe203\n问：地名？\n： Paris\n问题：城市？\n答 ' 北京"
        field.fill(raw)
        loc("#checkPageText").click()
        summary.filter(has_text="0 条笔记").wait_for()
        self.assertEqual(field.input_value(), raw)
        for count, before in enumerate(("· ", "： ", "答 ' "), 1):
            self.assertIn("确认是答案", fix.inner_text())
            self.assertIn(f"第 {count * 2} 行", fix.inner_text())
            self.assertFalse(any(value in fix.inner_text() for value in ("Fe203", "Paris", "北京")))
            fix.click()
            summary.filter(has_text=f"{count} 条笔记").wait_for()
            raw = raw.replace(before, "答：")
            self.assertEqual(field.input_value(), raw)
        self.assertEqual(loc("#pageCheckLine").input_value(), "2")
        self.assertIn("字母 O", loc("#pageCheckMessage").inner_text())
        self.assertTrue(fix.is_hidden())
        loc("#undoAnswerMark").click()
        summary.filter(has_text="2 条笔记").wait_for()
        self.assertEqual(field.input_value(), raw.replace("答：北京", "答 ' 北京"))
        for tail in ("· 5 cm", "· A. 首项", "· 北京\n· 上海", "： 下一题？", "· {{c1::填空}}", "\n· 分段"):
            field.fill("问：哪一项？\n" + tail)
            loc("#checkPageText").click()
            loc("#pageCheckLine").wait_for()
            self.assertTrue(fix.is_hidden(), tail)
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_lost_question_letter_and_inline_number_repairs_preserve_text_and_undo(self):
        from test_pdf_recovery import SCAN, synthetic_pdf

        page = self.page
        page.set_viewport_size({"width": 320, "height": 550})
        loc = page.locator
        loc("#fileInput").set_input_files({"name": "问答.pdf", "mimeType": "application/pdf",
                                            "buffer": synthetic_pdf([SCAN])})
        loc(".page-text-open").click()
        field, check = loc("#pageTextValue"), loc("#checkPageText")
        summary, fix, line = loc("#pageCheckSummary"), loc("#fixAnswerMark"), loc("#pageCheckLine")
        raw = ("01 ：低温？ AI: 一 18 ℃\n  ０２：水的化学式？\n A2: H20\n"
               "06 ：哪个？ A6: 06 倍\nQ1: 字𠀀？  Al: 另一个 Al: 值\n08: 无法配对？\nA9: 原文")
        field.fill(raw)
        check.click()
        summary.filter(has_text="5 行待核对").wait_for()
        self.assertEqual(field.input_value(), raw)
        for n in ("1", "6"):
            line.select_option(n)
            self.assertTrue(fix.is_hidden())
        for n, old, new, notes in (("2", "０２", "Q２", 1), ("4", "06", "Q6", 2), ("5", "Al", "A1", 3)):
            line.select_option(n)
            self.assertIn("「" + old + "」", fix.inner_text())
            fix.click()
            summary.filter(has_text=str(notes) + " 条笔记").wait_for()
            raw = raw.replace(old, new, 1)
            self.assertEqual(field.input_value(), raw)
        loc("#undoAnswerMark").click()
        summary.filter(has_text="3 行待核对").wait_for()
        self.assertEqual(field.input_value(), raw.replace("A1:", "Al:", 1))
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_bullet_after_an_answer_letter_only_repairs_a_confirmed_reading(self):
        from test_pdf_recovery import SCAN, synthetic_pdf

        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 540})
        loc("#fileInput").set_input_files({"name": "记录.pdf", "mimeType": "application/pdf",
                                          "buffer": synthetic_pdf([SCAN])})
        loc(".page-text-open").click()
        field, summary = loc("#pageTextValue"), loc("#pageCheckSummary")
        fix, check = loc("#fixAnswerMark"), loc("#checkPageText")
        original = ("Q: 📖 Sample 1? A: Other\nQ: Sample 2? A• 0.25 A\n"
                    "Q: Sample 3?\n   A•   −1.28  mV\nQ: Keep? A: A•B")
        field.fill(original)
        check.click()
        summary.filter(has_text="2 条笔记").wait_for()
        self.assertIn("答标", loc("#pageCheckMessage").inner_text())
        self.assertIn("第 2 行「A•」改为「A:」", fix.inner_text())
        self.assertEqual(field.input_value(), original)
        fix.click()
        summary.filter(has_text="3 条笔记").wait_for()
        self.assertIn("第 4 行", fix.inner_text())
        self.assertEqual(field.input_value(), original.replace("A•", "A:", 1))
        loc("#undoAnswerMark").click()
        summary.filter(has_text="2 条笔记").wait_for()
        self.assertEqual(field.input_value(), original)
        fix.click()
        summary.filter(has_text="3 条笔记").wait_for()
        fix.click()
        summary.filter(has_text="4 条笔记").wait_for()
        self.assertEqual(field.input_value(), original.replace("A•", "A:", 2))
        self.assertTrue(fix.is_hidden())
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

        field.fill("Q: Choices? A• 0.25 A\nB. 0.36 A\nQ: Missing? A• .25 A\n"
                   "Q: Two? A• 0.25 A A: second\nQ: Unknown? A• 0.25\nQ: Integer? A• 25 A")
        with page.expect_response("**/pdf/check-text"):
            check.click()
        summary.filter(has_text="0 条笔记").wait_for()
        issues = loc("#pageCheckLine")
        numbers = issues.locator("option").evaluate_all("os => os.map(o => o.value)")
        self.assertTrue({"3", "4", "5", "6"} <= set(numbers), numbers)
        for item in numbers:
            issues.select_option(item)
            self.assertTrue(fix.is_hidden(), item)

    def test_confirm_english_answer_marks_without_rewriting_ocr_answers_or_choices(self):
        from test_pdf_recovery import SCAN, synthetic_pdf

        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 500})
        loc("#fileInput").set_input_files({"name": "扫描.pdf", "mimeType": "application/pdf",
                                          "buffer": synthetic_pdf([SCAN])})
        loc(".page-text-open").click()
        field, summary = loc("#pageTextValue"), loc("#pageCheckSummary")
        fix, check = loc("#fixAnswerMark"), loc("#checkPageText")
        raw = ("Q: 📖 Canada?\n  : Ottawa\nQuestion: Finland?\u2028Answer. Helsinki\n"
               "Q: City?  Ans ·  New York\nQ: Final? A: Original")
        field.fill(raw)
        check.click()
        summary.filter(has_text="1 条笔记").wait_for()
        self.assertEqual(field.input_value(), raw)
        for n, before, after, notes in [(2, ": Ottawa", "A: Ottawa", 2),
                                         (4, "Answer.", "Answer:", 3), (5, "Ans ·", "Ans:", 4)]:
            self.assertIn("确认是答案", fix.inner_text())
            self.assertIn("第 " + str(n) + " 行", fix.inner_text())
            self.assertNotIn("Ottawa", fix.inner_text())
            fix.click()
            summary.filter(has_text=f"{notes} 条笔记").wait_for()
            raw = raw.replace(before, after)
            self.assertEqual(field.input_value(), raw)
        self.assertTrue(fix.is_hidden())
        loc("#undoAnswerMark").click()
        summary.filter(has_text="3 条笔记").wait_for()
        self.assertEqual(field.input_value(), raw.replace("Ans:", "Ans ·"))
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

        field.fill("Q: Choice?\nA. Red\nB. Blue\nQ: Unit?\n: 5 kg\nQ: Who? Answer. Paris A: London\n"
                   "Q: Variable x?: value\nQ: Two?\n: one\nA: two\nQ: Stacked?\nQ: Other?\n: city")
        with page.expect_response("**/pdf/check-text"):
            check.click()
        summary.filter(has_text="0 条笔记").wait_for()
        issues = loc("#pageCheckLine")
        numbers = issues.locator("option").evaluate_all("os => os.map(o => o.value)")
        self.assertTrue({"4", "6", "7", "8", "11", "12"} <= set(numbers), numbers)
        for value in numbers:
            issues.select_option(value)
            self.assertTrue(fix.is_hidden(), value)

    def test_confirm_missing_colons_only_for_explicit_short_answer_labels(self):
        from test_pdf_recovery import SCAN, synthetic_pdf

        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 540})
        loc("#fileInput").set_input_files({"name": "扫描.pdf", "mimeType": "application/pdf",
                                          "buffer": synthetic_pdf([SCAN])})
        loc(".page-text-open").click()
        field, summary = loc("#pageTextValue"), loc("#pageCheckSummary")
        fix, check = loc("#fixAnswerMark"), loc("#checkPageText")
        raw = "问：🧊水的化学式？答 H20\n  问题：甲烷的化学式？\u2028  参考答案　ＣＨ４\n问：氧气的化学式？答 02"
        field.fill(raw)
        check.click()
        summary.filter(has_text="0 条笔记").wait_for()
        self.assertEqual(field.input_value(), raw)
        for n, label, answer, notes in [(1, "答", "H20", 1), (3, "参考答案", "ＣＨ４", 2), (4, "答", "02", 3)]:
            self.assertIn("确认是答案", fix.inner_text())
            self.assertIn("第 " + str(n) + " 行", fix.inner_text())
            self.assertNotIn(answer, fix.inner_text())
            previous = raw
            suffix = ("　" if n == 3 else " ") + answer
            raw = raw.replace(label + suffix, label + "：" + suffix)
            fix.click()
            summary.filter(has_text=f"{notes} 条笔记").wait_for()
            self.assertEqual(field.input_value(), raw)
        self.assertTrue(fix.is_hidden())
        self.assertIn("2 行需核对字符", summary.inner_text())
        loc("#undoAnswerMark").click()
        summary.filter(has_text="2 条笔记").wait_for()
        self.assertEqual(field.input_value(), previous)
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

        field.fill("问：多选？答 AB\n问：几？答 · 5\n问：多长？答 1 2\n问：值？答 2.5\n"
                   "问：单选？答 A\n问：接续？答 02\n后文\n问：双答？答 03\n答：另一个值\n"
                   "问：第一题？\n问：第二题？\n答 H20\n答 C02")
        check.click()
        summary.filter(has_text="0 条笔记").wait_for()
        line = loc("#pageCheckLine")
        numbers = line.locator("option").evaluate_all("os => os.map(o => o.value)")
        self.assertTrue({"1", "2", "3", "4", "5", "6", "8", "10", "11"} <= set(numbers), numbers)
        for n in numbers:
            line.select_option(n)
            self.assertTrue(fix.is_hidden(), n)

    def test_confirming_damaged_model_labels_keeps_typed_text_and_points_out_an_isolated_digit(self):
        from test_pdf_recovery import SCAN, synthetic_pdf

        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 600})
        loc("#fileInput").set_input_files(dict(name="型号.pdf", mimeType="application/pdf", buffer=synthetic_pdf([SCAN])))
        loc("#fileList .page-text-open").click()
        field, summary = loc("#pageTextValue"), loc("#pageCheckSummary")
        fix = loc("#fixAnswerMark")
        for value, marker in (("Z 型 300", "："), ("M.2 2280", "·"), ("DX-OI 5", "：")):
            with self.subTest(value=value):
                raw = f"问：型号是什么？\n\n{marker} {value}"
                field.fill(raw)
                loc("#checkPageText").click()
                summary.filter(has_text="0 条笔记").wait_for()
                self.assertTrue(fix.is_hidden())
                loc("#gotoPageLine").click()
                self.assertEqual(field.evaluate("e => e.value.slice(e.selectionStart,e.selectionEnd)"), raw)
                self.assertNotIn(value, loc("#pageCheckResult").inner_text())
                fix.filter(has_text="补「答：」").click()
                summary.filter(has_text="1 条笔记").wait_for()
                self.assertEqual(field.input_value(), "问：型号是什么？\n答： " + value)
                self.assertEqual("需核对字符" in summary.inner_text(), value == "DX-OI 5")
                loc("#undoAnswerMark").click()
                summary.filter(has_text="0 条笔记").wait_for()
                self.assertEqual(field.input_value(), raw)

    def test_missing_whole_model_label_selects_the_unmodified_pair_without_offering_a_repair(self):
        from test_pdf_recovery import SCAN, synthetic_pdf

        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 560})
        loc("#fileInput").set_input_files(dict(name="型号.pdf", mimeType="application/pdf",
                                              buffer=synthetic_pdf([SCAN])))
        loc(".page-text-open").click()
        text = loc("#pageTextValue")
        first = "问：型号是什么？\u2028　\u2028K × 一 200"
        second = "Q: Model?\n\nHXT-210"
        body = "📖 样例\n\n" + first + "\n\n" + second
        text.fill(body)
        loc("#checkPageText").click()
        loc("#pageCheckSummary").filter(has_text="0 条笔记").wait_for()
        for n, item in (("3", first), ("7", second)):
            loc("#pageCheckLine").select_option(n)
            self.assertIn("没有答标", loc("#pageCheckMessage").inner_text())
            self.assertNotIn(item.splitlines()[-1], loc("#pageCheckMessage").inner_text())
            loc("#gotoPageLine").click()
            self.assertEqual(text.evaluate("e => e.value.slice(e.selectionStart,e.selectionEnd)"), item)
            self.assertTrue(loc("#fixAnswerMark").is_hidden())
            self.assertEqual(text.input_value(), body)
        text.fill(body.replace(first, "问：型号是什么？\n答：KX-200"))
        loc("#checkPageText").click()
        loc("#pageCheckSummary").filter(has_text="1 条笔记").wait_for()
        self.assertTrue(loc("#fixAnswerMark").is_hidden())
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_only_restore_a_model_answer_marker_after_locating_the_pair_and_allow_undo(self):
        from test_pdf_recovery import SCAN, synthetic_pdf

        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 560})
        loc("#fileInput").set_input_files(dict(name="型号.pdf", mimeType="application/pdf",
                                              buffer=synthetic_pdf([SCAN])))
        loc(".page-text-open").click()
        value, summary = loc("#pageTextValue"), loc("#pageCheckSummary")
        fix, locate = loc("#fixAnswerMark"), loc("#gotoPageLine")
        one = "问：型号是什么？\u2028　\u2028  ．  H × ． 300 "
        two = "Q: Model?\n\n· HX-30O"
        text = "📖 样例\n\n" + one + "\n\n" + two
        value.fill(text)
        loc("#checkPageText").click()
        summary.filter(has_text="0 条笔记").wait_for()
        self.assertTrue(fix.is_hidden())
        self.assertIn("分栏", loc("#pageCheckMessage").inner_text())
        self.assertEqual(value.input_value(), text)
        locate.click()
        self.assertEqual(value.evaluate("e => e.value.slice(e.selectionStart,e.selectionEnd)"), one)
        self.assertIn("第 3、5 行", fix.inner_text())
        self.assertNotIn("300", fix.inner_text())
        loc("#pageCheckLine").select_option("7")
        self.assertTrue(fix.is_hidden())
        locate.click()
        self.assertIn("补「A:」", fix.inner_text())
        fix.click()
        summary.filter(has_text="1 条笔记").wait_for()
        self.assertEqual(value.input_value(), text.replace("\n\n·", "\nA:"))
        loc("#undoAnswerMark").click()
        summary.filter(has_text="0 条笔记").wait_for()
        self.assertEqual(value.input_value(), text)
        self.assertTrue(fix.is_hidden())
        locate.click()
        fix.filter(has_text="补「答：」").click()
        summary.filter(has_text="1 条笔记").wait_for()
        self.assertEqual(value.input_value(), text.replace("　\u2028  ．", "  答："))
        self.assertIn("1 行需核对字符", summary.inner_text())
        locate.click()
        fix.filter(has_text="补「A:」").click()
        summary.filter(has_text="2 条笔记").wait_for()
        self.assertEqual(value.input_value(), text.replace("　\u2028  ．", "  答：").replace("\n\n·", "\nA:"))
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)
        loc("#applyPageText").click()
        loc("#checkBtn").click()
        loc("#editBeforeExport").click()
        loc("#editor").wait_for()
        self.assertEqual(loc("#noteBack").input_value(), "H × ． 300")
        self.assertIn("型号", loc("#noteInfo").inner_text())
        loc("#nextNote").click()
        self.assertEqual(loc("#noteBack").input_value(), "HX-30O")

    def test_confirm_only_one_blank_ocr_row_between_explicit_question_and_answer(self):
        from test_pdf_recovery import SCAN, synthetic_pdf

        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 540})
        loc("#fileInput").set_input_files({"name": "间距.pdf", "mimeType": "application/pdf",
                                          "buffer": synthetic_pdf([SCAN])})
        loc(".page-text-open").click()
        field, summary = loc("#pageTextValue"), loc("#pageCheckSummary")
        fix, locate = loc("#fixAnswerMark"), loc("#gotoPageLine")
        first = "  问：🧊二氧化碳的化学式？\u2028　\u2028  答 ． C02"
        raw = first + "\n\nQ: Name?\n\nA: Ada"
        field.fill(raw)
        loc("#checkPageText").click()
        summary.filter(has_text="0 条笔记").wait_for()
        self.assertTrue(fix.is_hidden())
        self.assertEqual(field.input_value(), raw)
        locate.click()
        self.assertEqual(field.evaluate("e => e.value.slice(e.selectionStart, e.selectionEnd)"), first)
        self.assertIn("第 1、3 行", fix.inner_text())
        self.assertNotIn("C02", fix.inner_text())
        fix.click()
        fix.filter(has_text="第 2 行").wait_for()
        self.assertEqual(field.input_value(), raw.replace("　\u2028", ""))
        loc("#undoAnswerMark").click()
        locate.wait_for()
        self.assertEqual(field.input_value(), raw)
        self.assertTrue(fix.is_hidden())
        locate.click()
        fix.click()
        fix.filter(has_text="第 2 行").click()
        summary.filter(has_text="1 条笔记").wait_for()
        self.assertTrue(fix.is_hidden())
        locate.click()
        fix.filter(has_text="第 4、6 行").click()
        summary.filter(has_text="2 条笔记").wait_for()
        self.assertIn("1 行需核对字符", summary.inner_text())
        self.assertEqual(field.input_value(), "  问：🧊二氧化碳的化学式？\u2028  答：C02\n\nQ: Name?\nA: Ada")
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

        field.fill("问：左？\n问：右？\n\n答：甲\n答：乙\n问：选项？\n\n答：AB\n"
                   "问：双栏？\n\n\n答：另一栏\nQ: Two?\n\nA: First\nA: Second\n"
                   "问：换页？\f\n答：第二页\nQ: Numbered?\n\nA1: Alice")
        loc("#checkPageText").click()
        summary.filter(has_text="0 条笔记").wait_for()
        line = loc("#pageCheckLine")
        numbers = line.locator("option").evaluate_all("os => os.map(o => o.value)")
        self.assertTrue({"1", "2", "6", "9", "13", "17", "20"} <= set(numbers), numbers)
        for n in numbers:
            line.select_option(n)
            self.assertNotIn("点「定位原文」", loc("#pageCheckMessage").inner_text(), n)
            self.assertTrue(fix.is_hidden(), n)

    def test_ocr_suspect_markers_need_confirmation_and_leave_answer_content_alone(self):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 500})
        loc = page.locator
        pdf = Path(__file__).resolve().parents[1] / "examples" / "demo_ai_textbook.pdf"
        loc("#fileInput").set_input_files(pdf)
        loc("#fileList .page-text-open").click()
        field, summary = loc("#pageTextValue"), loc("#pageCheckSummary")
        fix = loc("#fixAnswerMark")
        raw = ("1 ，水的化学式是什么？\n参考答案， H20\n  QI: First?\nA1 : Seven\n"
               "Q1: Second?\n Al: April\nQ2: Color?\nA2: Green")
        field.fill(raw)
        loc("#checkPageText").click()
        summary.filter(has_text="3 行待核对").wait_for()
        self.assertEqual(field.input_value(), raw)
        for n, old, new, count in [(2, "参考答案， ", "参考答案：", 2), (3, "QI", "Q1", 3), (6, "Al", "A1", 4)]:
            self.assertIn("第 " + str(n) + " 行", fix.inner_text())
            self.assertIn("「" + old.strip() + "」", fix.inner_text())
            fix.click()
            summary.filter(has_text=str(count) + " 条笔记").wait_for()
            raw = raw.replace(old, new)
            self.assertEqual(field.input_value(), raw)
        self.assertTrue(fix.is_hidden())
        loc("#undoAnswerMark").click()
        summary.filter(has_text="1 行待核对").wait_for()
        self.assertEqual(field.input_value(), raw.replace("A1: April", "Al: April"))

    def test_ocr_retry_reviews_new_issues_before_replacing_text_and_flags_lost_notes(self):
        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 540})
        pdf = Path(__file__).resolve().parents[1] / "examples" / "demo_ai_textbook.pdf"
        loc("#fileInput").set_input_files(pdf)
        loc("#fileList .page-text-open").click()
        original = "问：缺答？"
        new = "问：<img src=x>长度？答：一干米\u2028问：耗时？答：20亳秒\f问：漏答？"
        fixed = "问：长度？答：一千米\n问：耗时？答：20毫秒\n问：漏答？答：补全"
        field, details = loc("#pageTextValue"), loc("#candidateDifference")
        with patch("web.app.ocr.languages", return_value=["zh-Hans-CN"]), \
                patch("web.app.ocr.recognize_page", side_effect=[original, new, new, new]):
            loc("#loadOcr").click()
            loc("#readOcr").click()
            loc("#pageTextStatus").filter(has_text="识别尺寸").wait_for()
            loc("#ocrSize").select_option("1600")
            loc("#readOcr").click()
            stats = loc("#candidateCheck")
            stats.filter(has_text="2 条笔记").wait_for()
            self.assertIn("1 行待核对", stats.inner_text())
            self.assertIn("2 行需核对字符", stats.inner_text())
            self.assertNotIn("亳秒", stats.inner_text())
            select = loc("#candidateLines")
            self.assertEqual(select.locator("optgroup option").first.get_attribute("value"), "issue-3")
            select.select_option("issue-1")
            self.assertIn("<img src=x>", details.inner_text())
            self.assertEqual(details.locator("img").count(), 0)
            select.select_option("issue-2")
            self.assertIn("「毫」", details.inner_text())
            self.assertEqual(details.locator("div").inner_text(), "问：耗时？答：20亳秒")
            select.select_option("0")
            self.assertEqual(details.locator("img").count(), 0)
            self.assertEqual(field.input_value(), original)
            self.assertEqual(loc("#ocrPreview").input_value(), new)
            self.assertTrue(loc("#pageTextDialog").evaluate("d => d.scrollWidth <= d.clientWidth"))
            loc("#keepPageText").click()
            self.assertEqual(select.locator("option").count(), 0)
            field.fill(fixed)
            loc("#checkPageText").click()
            loc("#pageCheckSummary").filter(has_text="3 条笔记").wait_for()
            loc("#readOcr").click()
            stats.filter(has_text="比本页少 1 条笔记").wait_for()
            loc("#keepPageText").click()
            field.fill("问：手录？答：保留")
            loc("#readOcr").click()
            stats.filter(has_text="2 条笔记").wait_for()
            self.assertNotIn("比本页少", stats.inner_text())
            loc("#keepPageText").click()
            self.assertEqual(field.input_value(), "问：手录？答：保留")

    def test_line_comparison_uses_both_ranges_without_changing_or_executing_page_text(self):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 510})
        loc = page.locator
        pdf = Path(__file__).resolve().parents[1] / "examples" / "demo_ai_textbook.pdf"
        loc("#fileInput").set_input_files(pdf)
        loc("#fileList .page-text-open").click()
        old = "问：批号？答：A1101B20\n相同\n问：书号？\n答：123\n锚点\n相同\n字𠀀形\n末行"
        new = "问：批号？答：AI101B20\n相同\n问：书号？答：123\n锚点\n相同\n字𠀁形\n末行\n<img src=x>"
        loc("#pageTextValue").fill(old)
        with patch("web.app.ocr.languages", return_value=["zh-Hans-CN"]), \
                patch("web.app.ocr.recognize_page", return_value=new):
            loc("#loadOcr").click()
            loc("#readOcr").click()
            lines, detail = loc("#candidateLines"), loc("#candidateDifference")
            lines.wait_for()
            self.assertEqual(detail.text_content(), "")
            lines.select_option(label="本页第 1 行 · 新稿第 1 行")
            self.assertEqual(detail.locator("mark").all_text_contents(), ["1", "I"])
            lines.select_option(label="本页第 3–4 行 · 新稿第 3 行")
            self.assertEqual(detail.locator("div").all_text_contents(), ["问：书号？\n答：123", "问：书号？答：123"])
            lines.select_option(label="本页第 7 行 · 新稿第 6 行")
            self.assertEqual(detail.locator("mark").all_text_contents(), ["𠀀", "𠀁"])
            lines.select_option(label="本页无对应行 · 新稿第 8 行")
            self.assertIn("<img src=x>", detail.inner_text())
            self.assertEqual(detail.locator("img").count(), 0)
            self.assertEqual(loc("#pageTextValue").input_value(), old)
            self.assertTrue(loc("#pageTextDialog").evaluate("d => d.scrollWidth <= d.clientWidth"))
            loc("#keepPageText").click()
            self.assertEqual(loc("#pageTextValue").input_value(), old)
            self.assertEqual(detail.text_content(), "")
            self.assertEqual(lines.locator("option").count(), 0)
            loc("#readOcr").click()
            lines.select_option(index=1)
            loc("#pageTextNumber").fill("2")
            self.assertTrue(loc("#ocrCandidate").is_hidden())
            self.assertEqual(detail.text_content(), "")

    def test_append_only_the_selected_ocr_text_and_undo_without_stale_counts(self):
        from test_pdf_recovery import SCAN, QA, synthetic_pdf

        self.page.set_viewport_size({"width": 320, "height": 520})
        loc = self.page.locator
        pdf = synthetic_pdf([SCAN + QA])
        loc("#fileInput").set_input_files({"name": "混排.pdf", "mimeType": "application/pdf", "buffer": pdf})
        loc(".page-text-open").click()
        field, preview = loc("#pageTextValue"), loc("#ocrPreview")
        summary, append = loc("#pageCheckSummary"), loc("#appendOcr")
        part = "问：生僻字？\n答：𠀀"
        with patch("web.app.ocr.languages", return_value=["zh-Hans-CN"]), \
                patch("web.app.ocr.recognize_page", return_value="私密" + part + "略去"):
            loc("#loadPageText").click()
            summary.filter(has_text="1 条笔记").wait_for()
            before = field.input_value()
            loc("#loadOcr").click()
            loc("#readOcr").click()
            append.click()
            self.assertIn("选中", loc("#pageTextStatus").inner_text())
            self.assertEqual(field.input_value(), before)
            for attempt in range(2):
                if attempt:
                    loc("#readOcr").click()
                preview.wait_for()
                preview.evaluate("el => el.setSelectionRange(2, el.value.length - 2)")
                append.click()
                self.assertEqual(field.input_value(), before + "\n" + part)
                self.assertTrue(summary.is_hidden())
                self.assertEqual(preview.input_value(), "")
                self.assertTrue(loc("#pageTextDialog").evaluate("d => d.scrollWidth <= d.clientWidth"))
                if not attempt:
                    loc("#undoAnswerMark").click()
                    self.assertEqual(field.input_value(), before)
                    self.assertIn("1 条笔记", summary.inner_text())
            loc("#checkPageText").click()
            summary.filter(has_text="2 条笔记").wait_for()
            loc("#loadPageText").click()
            loc("#useOcr").wait_for()
            self.assertTrue(append.is_hidden())
            loc("#keepPageText").click()
            loc("#applyPageText").click()
            loc("#generateBtn").click()
            loc("#result").wait_for()
            self.assertEqual(loc(".preview-card-front").all_text_contents(), ["Capital of Italy?", "生僻字？"])
            self.assertNotIn("𠀀", loc("#result").inner_text())

    def test_continue_ocr_excerpts_without_resending_pdf_or_saving_unselected_text(self):
        from core.page_draft import read_draft
        from test_pdf_recovery import SCAN, synthetic_pdf

        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 520})
        pdf = self.root / "多段.pdf"
        pdf.write_bytes(synthetic_pdf([SCAN] * 2))
        loc("#fileInput").set_input_files(pdf)
        loc(".page-text-open").click()
        field, read = loc("#pageTextValue"), loc("#readOcr")
        preview, append = loc("#ocrPreview"), loc("#appendOcr")
        original, first, last = "问：原题？答：保留", "问：第二题？答：𠀀", "问：第三题？答：后段"
        candidate = "\n".join([first, "私密文字", last])
        field.fill(original)

        def add(part):
            preview.wait_for()
            preview.evaluate("""(el, s) => {
                const start = el.value.indexOf(s);
                el.setSelectionRange(start, start + s.length);
            }""", part)
            append.click()

        with patch("web.app.ocr.languages", return_value=["zh-Hans-CN"]), \
                patch("web.app.ocr.recognize_page", return_value=candidate) as recognize:
            loc("#loadOcr").click()
            read.click()
            add(first)
            loc("#checkPageText").click()
            loc("#pageCheckSummary").filter(has_text="2 条笔记").wait_for()
            read.filter(has_text="继续").click()
            self.assertTrue(loc("#useOcr").is_hidden())
            self.assertTrue(preview.evaluate("el => el.selectionStart === el.selectionEnd"))
            add(last)
            self.assertEqual(recognize.call_count, 1)
            self.assertEqual(field.input_value(), "\n".join([original, first, last]))
            self.assertTrue(loc("#pageTextDialog").evaluate("d => d.scrollWidth <= d.clientWidth"))
            with page.expect_download() as saved:
                loc("#exportPageText").click()
            self.assertEqual(read_draft(pdf, saved.value.path()), [{"page": 1, "text": field.input_value()}])
            self.assertNotIn("私密", saved.value.path().read_text(encoding="utf-8"))
            loc("#undoAnswerMark").click()
            self.assertEqual(field.input_value(), original + "\n" + first)
            self.assertEqual(read.inner_text(), "识别此页")
            read.click()
            loc("#useOcr").wait_for()
            add(last)
            loc("#ocrJoinLines").check()
            self.assertEqual(read.inner_text(), "识别此页")
            read.click()
            add(first)
            self.assertTrue(recognize.call_args.kwargs["join_lines"])
            self.assertEqual(recognize.call_count, 3)
            loc("#pageTextNumber").fill("2")
            self.assertEqual(read.inner_text(), "识别此页")
            self.assertEqual(field.input_value(), "")
            self.assertEqual(preview.input_value(), "")

    def test_continue_batch_excerpts_and_undo_keep_completed_pages_out_of_next_pass(self):
        from test_pdf_recovery import SCAN, synthetic_pdf

        loc = self.page.locator
        pdf = synthetic_pdf([SCAN] * 2)
        loc("#fileInput").set_input_files({"name": "两页.pdf", "mimeType": "application/pdf", "buffer": pdf})
        loc(".page-text-open").click()
        loc("#pageTextValue").fill("原文")
        loc("#reviewPages summary").click()
        loc("#reviewRange").fill("1-2")
        loc("#setReviewRange").click()
        compare = loc("#compareOcr")
        with patch("web.app.ocr.languages", return_value=["zh-Hans-CN"]), \
                patch("web.app.ocr.recognize_pages", return_value=[dict(page=1, text="甲\n乙")]), \
                patch("web.app.ocr.recognize_page") as single:
            loc("#loadOcr").click()
            compare.click()
            loc("#draftDifferences").select_option("1")
            for offset in (0, 2):
                if offset:
                    loc("#readOcr").filter(has_text="继续").click()
                loc("#ocrPreview").evaluate("(el, n) => el.setSelectionRange(n, n + 1)", offset)
                loc("#appendOcr").click()
                self.assertTrue(compare.is_hidden())
            single.assert_not_called()
            self.assertEqual(loc("#pageTextValue").input_value(), "原文\n甲\n乙")
            loc("#undoAnswerMark").click()
            self.assertEqual(loc("#pageTextValue").input_value(), "原文\n甲")
            self.assertTrue(loc("#draftDifferences").is_hidden())
            self.assertTrue(compare.is_hidden())
            loc("#pageRotation").select_option("90")
            self.assertIn("1 页", compare.inner_text())

    def test_join_ocr_fragments_is_opt_in_and_applies_only_to_the_current_recognition(self):
        from test_pdf_recovery import SCAN, synthetic_pdf

        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 530})
        pdf = self.root / "碎行.pdf"
        pdf.write_bytes(synthetic_pdf([SCAN] * 3))
        loc("#fileInput").set_input_files(pdf)
        loc(".page-text-open").click()
        join = loc("#ocrJoinLines")
        self.assertTrue(join.is_hidden())
        with patch("web.app.ocr.languages", return_value=["zh-Hans-CN"]), \
                patch("web.app.ocr.recognize_page", return_value="问：面积？答：9 m2") as read, \
                patch("web.app.ocr.recognize_pages", return_value=[
                    dict(page=n, text=f"问：第{n}题？答：列内") for n in (2, 3)]) as batch:
            loc("#loadOcr").click()
            join.wait_for()
            self.assertFalse(join.is_checked())
            loc("#ocrColumns").select_option("2")
            join.check()
            loc("#pageTextValue").fill("人工订正")
            loc("#readOcr").click()
            loc("#useOcr").wait_for()
            self.assertTrue(join.is_disabled())
            self.assertEqual(loc("#pageTextValue").input_value(), "人工订正")
            loc("#useOcr").click()
            loc("#reviewPages summary").click()
            loc("#reviewRange").fill("1-3")
            loc("#setReviewRange").click()
            loc("#batchOcr").filter(has_text="2 页").click()
            loc("#pageTextStatus").filter(has_text="已填入 2 页").wait_for()
            for engine in (read, batch):
                self.assertEqual(engine.call_count, 1)
                self.assertTrue(engine.call_args.kwargs["join_lines"])
                self.assertEqual(engine.call_args.kwargs["columns"], 2)
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)
        loc("#applyPageText").click()
        loc(".page-text-open").click()
        self.assertFalse(join.is_checked())
        loc("#pageTextNumber").fill("3")
        self.assertEqual(loc("#pageTextValue").input_value(), "问：第3题？答：列内")

    def test_resized_ocr_can_be_compared_before_replacing_and_resets_at_next_file(self):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 500})
        loc = page.locator
        pdf = Path(__file__).resolve().parents[1] / "examples" / "demo_ai_textbook.pdf"
        loc("#fileInput").set_input_files([pdf, pdf])
        loc("#fileList .page-text-open").first.click()
        self.assertTrue(loc("#ocrSize").is_hidden())
        self.assertTrue(loc("#ocrColumns").is_visible())
        self.assertEqual(loc("#ocrColumns").input_value(), "1")
        loc("#pageTextValue").fill("人工核对稿")
        with patch("web.app.ocr.languages", return_value=["zh-Hans-CN"]), \
                patch("web.app.ocr.recognize_page", return_value="问：已有？答：是\n新题{{c1::春}}与{{c2::秋}}") as engine:
            loc("#loadOcr").click()
            loc("#ocrSize").select_option("900")
            loc("#ocrColumns").select_option("2")
            for choice in ("keepPageText", "useOcr"):
                loc("#readOcr").click()
                loc("#candidateCheck").filter(has_text="2 条笔记 · 3 张 Anki 卡片").wait_for()
                self.assertEqual(loc("#pageTextValue").input_value(), "人工核对稿")
                self.assertTrue(loc("#ocrSize").is_disabled())
                self.assertTrue(loc("#ocrColumns").is_disabled())
                self.assertTrue(loc("#pageTextDialog").evaluate("d => d.scrollWidth <= d.clientWidth"))
                loc("#" + choice).click()
            self.assertEqual([call.kwargs["max_edge"] for call in engine.call_args_list], [900, 900])
            self.assertEqual([call.kwargs["columns"] for call in engine.call_args_list], [2, 2])
        self.assertIn("新题", loc("#pageTextValue").input_value())
        self.assertIn("3 张", loc("#pageCheckSummary").inner_text())
        self.assertIn("第 1 页整页替换", loc("#undoAnswerMark").inner_text())
        loc("#applyPageText").click()
        loc("#fileList .page-text-open").last.click()
        self.assertTrue(loc("#undoAnswerMark").is_hidden())
        self.assertEqual(loc("#ocrSize").input_value(), "3000")
        self.assertEqual(loc("#ocrColumns").input_value(), "1")
        self.assertTrue(loc("#ocrCandidate").is_hidden())
        self.assertEqual(loc("#pageTextValue").input_value(), "")

    def test_undo_page_replacement_restores_manual_notes_and_does_not_cross_edits_or_pages(self):
        from test_pdf_recovery import SCAN, synthetic_pdf

        page = self.page
        page.set_viewport_size({"width": 320, "height": 520})
        loc = page.locator
        loc("#fileInput").set_input_files({"name": "备份.pdf", "mimeType": "application/pdf",
                                            "buffer": synthetic_pdf([SCAN, SCAN])})
        loc("#fileList .page-text-open").click()
        field, undo = loc("#pageTextValue"), loc("#undoAnswerMark")
        before = "问：手工补题？答：私有答案\n城市{{c2::巴黎}}{{c4::北京}}"
        field.fill(before)
        loc("#checkPageText").click()
        loc("#pageCheckSummary").filter(has_text="3 张").wait_for()
        with page.expect_download():
            loc("#exportPageText").click()
        with patch("web.app.ocr.languages", return_value=["zh-Hans-CN"]), \
                patch("web.app.ocr.recognize_page", return_value="问：新稿？答：重识别"):
            loc("#loadOcr").click()
            loc("#ocrLanguage").select_option("zh-Hans-CN")

            def replace():
                loc("#readOcr").click()
                loc("#useOcr").click()
                self.assertTrue(undo.is_visible())
                self.assertNotIn("私有答案", undo.inner_text())
                self.assertFalse(self.can_leave())

            replace()
            undo.click()
            self.assertEqual(field.input_value(), before)
            self.assertIn("3 张", loc("#pageCheckSummary").inner_text())
            self.assertTrue(self.can_leave())
            self.assertTrue(undo.is_hidden())
            replace()
            field.fill("继续修订")
            self.assertTrue(undo.is_hidden())
            replace()
            loc("#pageTextNumber").fill("2")
            self.assertEqual(field.input_value(), "")
            self.assertTrue(undo.is_hidden())
        self.assertTrue(loc("#pageTextDialog").evaluate("d => d.scrollWidth <= d.clientWidth"))

    def test_page_backup_locates_unreadable_characters_before_saving_or_applying_any_page(self):
        from core.page_draft import read_draft
        from test_pdf_recovery import SCAN, synthetic_pdf

        pdf = self.root / "扫描.pdf"
        pdf.write_bytes(synthetic_pdf([SCAN, SCAN]))
        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 560})
        loc("#fileInput").set_input_files(pdf)
        loc("#fileList .page-text-open").click()
        number, field = loc("#pageTextNumber"), loc("#pageTextValue")
        initial = "问：保留？答：原文 🪐"
        field.fill(initial)
        number.fill("2")
        downloads = []
        page.on("download", lambda file: downloads.append(file))
        for action, char in (("#exportPageText", 0), ("#applyPageText", 0xd800)):
            field.evaluate(r"""(el,code) => {
                el.value = '问：读数？\n答：4' + String.fromCharCode(code) + '.7 µF';
                el.dispatchEvent(new Event('input', {bubbles:true}));
            }""", char)
            number.fill("1")
            self.assertEqual(field.input_value(), initial)
            loc(action).click()
            loc("#pageTextStatus").filter(has_text="第 2 页第 2 行").wait_for()
            self.assertEqual(number.input_value(), "2")
            self.assertEqual(field.evaluate("el=>[el.value.charCodeAt(el.selectionStart), el.selectionEnd-el.selectionStart]"),
                             [char, 1])
            self.assertIn("2 页补录尚未备份", loc("#pageBackupHint").inner_text())
            self.assertEqual(downloads, [])
            self.assertFalse(self.can_leave())
        field.fill("问：读数？\n答：🪐 ３\x07\x02７ kΩ")
        for action in ("#checkPageText", "#exportPageText", "#applyPageText"):
            loc(action).click()
            loc("#pageTextStatus").filter(has_text="第 2 页第 2 行").wait_for()
            self.assertEqual(field.evaluate("e=>e.value.slice(e.selectionStart, e.selectionEnd)"), "\x07\x02")
        self.assertFalse(downloads)
        page.keyboard.insert_text(".")
        self.assertEqual(field.input_value(), "问：读数？\n答：🪐 ３.７ kΩ")
        field.fill("\x07")
        loc("#checkPageText").click()
        loc("#pageTextStatus").filter(has_text="第 2 页没有有效正文").wait_for()
        loc("#exportPageText").click()
        loc("#pageTextStatus").filter(has_text="第 2 页没有有效正文").wait_for()
        self.assertEqual(downloads, [])
        final = "问：读数？\n答：4.7 µF"
        field.fill(final)
        with page.expect_download() as backup:
            loc("#exportPageText").click()
        path = self.root / "恢复.json"
        backup.value.save_as(path)
        self.assertEqual(read_draft(pdf, path), [dict(page=1, text=initial), dict(page=2, text=final)])
        broken = self.root / "旧稿.json"
        broken.write_bytes(path.read_bytes().replace(b"4.7", b"4\\u00077"))
        loc("#pageTextFile").set_input_files(broken)
        loc("#pageTextStatus").filter(has_text="第 2 页的数字间含有控制字符").wait_for()
        self.assertEqual(field.input_value(), final)
        broken.write_bytes(path.read_bytes().replace(b"4.7", b"4\\u0000.7"))
        loc("#pageTextFile").set_input_files(broken)
        loc("#pageTextStatus").filter(has_text="第 2 页没有有效的 UTF-8 正文").wait_for()
        self.assertEqual(field.input_value(), final)
        loc("#applyPageText").click()
        loc("#generateBtn").click()
        loc("#result").wait_for()
        self.assertEqual(loc(".preview-card-front").all_text_contents(), ["保留？", "读数？"])
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_page_text_backup_matches_pdf_bytes_and_merges_only_empty_pages(self):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 500})
        original = (Path(__file__).resolve().parents[1] / "examples" / "demo_ai_textbook.pdf").read_bytes()
        text = page.locator("#pageTextValue")
        status = page.locator("#pageTextStatus")

        def open_file(data, name="同名.pdf"):
            page.locator("#fileInput").set_input_files(
                {"name": name, "mimeType": "application/pdf", "buffer": data})
            page.locator("#fileList .page-text-open").click()

        open_file(original)
        text.fill("问：原题？答：原答案")
        page.locator("#pageTextNumber").fill("3")
        text.fill("手录{{c1::北京}}")
        with page.expect_download() as download:
            page.locator("#exportPageText").click()
        draft = self.root / "校对稿.json"
        download.value.save_as(str(draft))
        backup = json.loads(draft.read_text("utf8"))
        self.assertEqual(set(backup), {"format", "pdf_sha256", "pages"})
        self.assertEqual([row["page"] for row in backup["pages"]], [1, 3])
        self.assertEqual(page.evaluate("localStorage.length + sessionStorage.length"), 0)
        page.reload()
        open_file(original + b"\n")
        page.locator("#pageTextFile").set_input_files(draft)
        status.filter(has_text="不匹配").wait_for()
        self.assertEqual(text.input_value(), "")
        page.locator("#cancelPageText").click()
        open_file(original, "同一文件新名称.pdf")
        text.fill("手工校正")
        malformed = {**backup, "pages": backup["pages"] + [backup["pages"][0]]}
        page.locator("#pageTextFile").set_input_files({
            "name": "坏稿.json", "mimeType": "application/json", "buffer": json.dumps(malformed).encode()})
        status.filter(has_text="无法读取").wait_for()
        self.assertEqual(page.locator("#pageTextList option").count(), 2)
        page.locator("#pageTextFile").set_input_files(draft)
        status.filter(has_text="已读取 1 页，跳过已有补录 1 页").wait_for()
        self.assertEqual(text.input_value(), "手录{{c1::北京}}")
        page.locator("#pageTextList").select_option("1")
        self.assertEqual(text.input_value(), "手工校正")
        page.locator("#applyPageText").click()
        self.assertIn("已补录 2 页", page.locator("#fileList").inner_text())

    def test_restore_multiple_draft_parts_checks_all_before_merging_and_keeps_each_difference(self):
        from core.page_draft import write_draft
        from test_pdf_recovery import SCAN, synthetic_pdf

        page = self.page
        page.set_viewport_size({"width": 320, "height": 530})
        loc = page.locator
        pdf = self.root / "校对.pdf"
        pdf.write_bytes(synthetic_pdf([SCAN] * 4))
        first, second = self.root / "前半.json", self.root / "后半.json"
        for path, numbers in ((first, (1, 2)), (second, (3, 4))):
            write_draft(pdf, path, [{"page": i, "text": f"问：题目{i}？答：复核{i}"} for i in numbers])
        broken, other = self.root / "损坏.json", self.root / "不符.json"
        incomplete = self.root / "坏字符.json"
        incomplete.write_bytes(second.read_bytes().replace("复核".encode(), b"\\ud800"))
        broken.write_bytes(second.read_bytes().replace("复核".encode(), b"\xff"))
        other.write_text(json.dumps(dict(json.loads(second.read_bytes()), pdf_sha256="0" * 64)), encoding="utf8")
        requests = []
        page.on("request", lambda req: requests.append(req.post_data_buffer)
                if req.url.endswith("/pdf/selected-pages") else None)
        loc("#fileInput").set_input_files(pdf)
        loc(".page-text-open").click()
        field = loc("#pageTextValue")
        for n in (1, 3):
            loc("#pageTextNumber").fill(str(n))
            field.fill(f"问：题目{n}？答：手工{n}")
        drafts, status = loc("#pageTextFile"), loc("#pageTextStatus")
        for bad, reason in ((broken, "UTF-8"), (incomplete, "UTF-8"), (other, "不匹配"), (first, "第 1 页重复")):
            drafts.set_input_files([first, bad])
            status.filter(has_text=reason).wait_for()
            self.assertIn("第 2/2 份", status.inner_text())
            self.assertIn("未合并", status.inner_text())
            self.assertEqual(loc("#pageTextList option").count(), 3)
            self.assertEqual(field.input_value(), "问：题目3？答：手工3")
            self.assertEqual(requests, [])
        drafts.set_input_files([second, first])
        status.filter(has_text="共 2 份，已读取 2 页，跳过已有补录 2 页").wait_for()
        self.assertEqual(len(requests), 1)
        for word in ("复核", "手工"):
            self.assertNotIn(word.encode(), requests[0])
        self.assertEqual(loc("#pageTextNumber").input_value(), "2")
        self.assertEqual(loc("#draftDifferences option").evaluate_all("os=>os.map(o=>o.value)"), ["", "1", "3"])
        drafts.set_input_files([first, broken])
        status.filter(has_text="UTF-8").wait_for()
        loc("#draftDifferences").select_option("3")
        loc("#keepPageText").click()
        loc("#draftDifferences").select_option("1")
        loc("#useOcr").click()
        self.assertEqual(field.input_value(), "问：题目1？答：复核1")
        loc("#pageTextNumber").fill("3")
        self.assertEqual(field.input_value(), "问：题目3？答：手工3")
        loc("#applyPageText").click()
        self.assertIn("已补录 4 页", loc("#fileList").inner_text())
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_cli_progress_restores_only_missing_pages_after_checking_pdf_bounds(self):
        from core.page_draft import pdf_digest, save_progress
        from test_pdf_recovery import SCAN, synthetic_pdf

        loc = self.page.locator
        pdf, target = self.root / "校对.pdf", self.root / "中断.json"
        pdf.write_bytes(synthetic_pdf([SCAN] * 6))
        prior = {1: dict(page=1, text="人工页")}
        with self.assertRaises(KeyboardInterrupt):
            with save_progress(target, pdf_digest(pdf), prior, pdf, pdf.stat(),
                               review_ranges=[[1, 3], [6, 6]]) as save:
                save(dict(page=2, text="识别完成"))
                raise KeyboardInterrupt
        progress = target.with_suffix(".ocr-progress")
        with progress.open("ab") as f:
            f.write(b'{"page":3')
        loc("#fileInput").set_input_files(pdf)
        loc("#pageRange").fill("1-4")
        loc(".page-text-open").click()
        loc("#pageTextFile").set_input_files(progress)
        status = loc("#pageTextStatus")
        status.filter(has_text="还有 2 页待补").wait_for()
        self.assertIn("已忽略末尾未写完", status.inner_text())
        self.assertEqual(loc("#reviewRange").input_value(), "1-3,6")
        self.assertEqual(loc("#pageTextNumber").input_value(), "3")
        with self.page.expect_download() as backup:
            loc("#exportPageText").click()
        data = json.loads(backup.value.path().read_bytes())
        self.assertEqual(data["review_pages"], [1, 2, 3, 6])
        self.assertEqual(data["pages"], [prior[1], dict(page=2, text="识别完成")])
        self.assertEqual(loc("#pageRange").input_value(), "1-4")

        self.page.reload()
        loc("#fileInput").set_input_files(pdf)
        loc(".page-text-open").click()
        bad = self.root / "越界.ocr-progress"
        bad.write_bytes(progress.read_bytes().replace(b"[6,6]", b"[6,999999999]"))
        loc("#pageTextFile").set_input_files(bad)
        status.filter(has_text="核对页码无效").wait_for()
        self.assertIn("已读取 2 页", status.inner_text())
        self.assertEqual(loc("#reviewRange").input_value(), "")

    def test_cli_progress_keeps_only_rotations_of_pages_still_unfilled(self):
        from core.page_draft import pdf_digest, save_progress
        from test_pdf_recovery import SCAN, synthetic_pdf

        loc = self.page.locator
        pdf, target = self.root / "讲义.pdf", self.root / "部分.json"
        pdf.write_bytes(synthetic_pdf([SCAN] * 5))
        with self.assertRaises(KeyboardInterrupt):
            with save_progress(target, pdf_digest(pdf), {}, pdf, pdf.stat(),
                               review_ranges=[[1, 4]], review_rotations=[[1, 180], [2, 90], [4, 270]]) as record:
                record({"page": 1, "text": "已完成"})
                raise KeyboardInterrupt
        loc("#fileInput").set_input_files(pdf)
        loc(".page-text-open").click()
        loc("#pageTextFile").set_input_files(target.with_suffix(".ocr-progress"))
        loc("#pageTextStatus").filter(has_text="已恢复 2 页的旋转方向").wait_for()
        for n, angle in [(1, 0), (2, 90), (3, 0), (4, 270)]:
            loc("#pageTextNumber").fill(str(n))
            self.assertEqual(loc("#pageRotation").input_value(), str(angle))
        with self.page.expect_download() as backup:
            loc("#exportPageText").click()
        data = json.loads(backup.value.path().read_bytes())
        self.assertEqual(data["review_rotations"], [[2, 90], [4, 270]])
        self.assertEqual(data["review_pages"], [1, 2, 3, 4])

    def test_cli_progress_can_resume_rotated_columns_and_reject_invalid_hints_without_losing_text(self):
        from core.page_draft import PROGRESS_FORMAT, pdf_digest
        from test_pdf_recovery import SCAN, synthetic_pdf

        loc = self.page.locator
        pdf, progress = self.root / "双栏.pdf", self.root / "意外退出.ocr-progress"
        pdf.write_bytes(synthetic_pdf([SCAN] * 3))
        options = dict(language="en-US", max_edge=900, columns=2, join_lines=True)
        header = dict(format=PROGRESS_FORMAT, pdf_sha256=pdf_digest(pdf), prior=0, review_ranges=[[1, 3]],
                      review_rotation=90, review_settings=options)

        def restore(values):
            rows = [values, dict(page=1, text="人工页")]
            progress.write_bytes(b"".join(json.dumps(r).encode() + b"\n" for r in rows))
            loc("#fileInput").set_input_files(pdf)
            loc(".page-text-open").click()
            loc("#pageTextFile").set_input_files(progress)
            loc("#pageTextStatus").filter(has_text="还有 2 页待补").wait_for()

        pages = [dict(page=2, text="补二"), dict(page=3, text="补三")]
        with patch("web.app.ocr.languages", return_value=["zh-Hans-CN", "en-US"]) as langs, \
                patch("web.app.ocr.recognize_pages", return_value=pages) as recognize:
            restore(header)
            self.assertEqual((langs.call_count, recognize.call_count), (0, 0))
            self.assertEqual(loc("#pageRotation").input_value(), "90")
            loc("#loadOcr").click()
            loc("#pageTextStatus").filter(has_text="已恢复上批语言 en-US").wait_for()
            loc("#batchOcr").click()
            loc("#pageTextStatus").filter(has_text="已填入 2 页").wait_for()
            self.assertEqual(recognize.call_args.args[1:], ("2,3", "en-US"))
            self.assertEqual(recognize.call_args.kwargs, dict(max_edge=900, columns=2, join_lines=True,
                                                              page_rotations={2: 90, 3: 90}))
            with self.page.expect_download() as backup:
                loc("#exportPageText").click()
            data = json.loads(backup.value.path().read_bytes())
            self.assertEqual(data["pages"], [dict(page=1, text="人工页"), *pages])
            self.assertFalse(any(k.startswith("review_") for k in data))

            self.page.reload()
            restore(dict(header, review_rotations=[[2, 90]], review_settings=dict(options, columns=True)))
            status = loc("#pageTextStatus").inner_text()
            self.assertIn("旋转方向无效", status)
            self.assertIn("稿内设置无效", status)
            self.assertEqual(loc("#pageRotation").input_value(), "0")
            self.assertEqual(loc("#ocrColumns").input_value(), "1")
            self.assertEqual(recognize.call_count, 1)

    def test_missing_or_inconsistent_rotations_cannot_be_resaved_as_upright_ocr_settings(self):
        from core.page_draft import FORMAT, PROGRESS_FORMAT, PendingReview, pdf_digest, read_draft
        from test_pdf_recovery import SCAN, synthetic_pdf

        pdf = self.root / "混向.pdf"
        pdf.write_bytes(synthetic_pdf([SCAN] * 4))
        settings = dict(language="en-US", max_edge=900, columns=2, join_lines=True)
        header = dict(format=PROGRESS_FORMAT, pdf_sha256=pdf_digest(pdf), prior=0,
                      review_ranges=[[1, 4]], review_settings=settings)
        row = dict(page=1, text="校对完成")
        progress = self.root / "中断.ocr-progress"
        first, other = self.root / "第一份.json", self.root / "第二份.json"
        for file, n, angle in [(first, 1, 180), (other, 2, 90)]:
            data = dict(format=FORMAT, pdf_sha256=pdf_digest(pdf), pages=[dict(row, page=n)],
                        review_pages=[1, 2, 3, 4], review_rotations=[[4, angle]], review_settings=settings)
            file.write_bytes(json.dumps(data).encode())
        loc = self.page.locator
        self.page.set_viewport_size({"width": 320, "height": 568})
        for flags in ({}, {"review_rotations": [[4, 45]]}, None, {"review_rotations": []}):
            with self.subTest(flags=flags), patch("web.app.ocr.languages", return_value=["en-US"]):
                if flags is not None:
                    progress.write_bytes(b"".join(json.dumps(r).encode() + b"\n" for r in (dict(header, **flags), row)))
                self.page.reload()
                loc("#fileInput").set_input_files(pdf)
                loc(".page-text-open").click()
                loc("#pageTextFile").set_input_files([first, other] if flags is None else progress)
                status = loc("#pageTextStatus")
                status.filter(has_text="页待补").wait_for()
                upright = flags == {"review_rotations": []}
                if upright:
                    self.assertIn("已恢复上批尺寸", status.inner_text())
                else:
                    self.assertIn("旋转方向", status.inner_text())
                    self.assertNotIn("已恢复上批尺寸", status.inner_text())
                loc("#loadOcr").click()
                loc("#batchOcr").wait_for()
                self.assertEqual(loc("#ocrSize").input_value(), "900" if upright else "3000")
                self.assertEqual(loc("#ocrColumns").input_value(), "2" if upright else "1")
                self.assertEqual(loc("#ocrJoinLines").is_checked(), upright)
                self.assertEqual(loc("#rotationWarning").is_visible(), not upright)
                self.assertLessEqual(self.page.evaluate("document.documentElement.scrollWidth"), 320)
                with self.page.expect_download() as backup:
                    loc("#exportPageText").click()
                saved = self.root / "网页另存.json"
                backup.value.save_as(saved)
                data = json.loads(saved.read_bytes())
                self.assertEqual(data["review_pages"], [1, 2, 3, 4])
                self.assertEqual(data["pages"], [row, dict(row, page=2)] if flags is None else [row])
                plan = PendingReview()
                read_draft(pdf, saved, review=plan)
                if upright:
                    self.assertEqual(data["review_settings"], settings)
                    self.assertEqual(plan.merge(4, [4], {1}, use_saved=True)[1], [])
                else:
                    self.assertNotIn("review_settings", data)
                    with self.assertRaisesRegex(ValueError, "设置"):
                        plan.merge(4, [4], {1, 2}, use_saved=True)

    def test_interrupted_cli_progress_can_be_compared_and_backed_up_without_ocr(self):
        from core.page_draft import pdf_digest, read_draft, save_progress
        from test_pdf_recovery import SCAN, synthetic_pdf

        page = self.page
        page.set_viewport_size({"width": 320, "height": 560})
        loc = page.locator
        pdf, target = self.root / "校对.pdf", self.root / "中断.json"
        pdf.write_bytes(synthetic_pdf([SCAN] * 4))
        prior = {1: dict(page=1, text="手工页"), 2: dict(page=2, text="待重做")}
        revised = dict(page=2, text="重识别")
        third = dict(page=3, text="本次新增")
        digest = pdf_digest(pdf)
        with self.assertRaises(InterruptedError):
            with save_progress(target, digest, prior, pdf, pdf.stat()) as save:
                save(revised)
                save(third)
                raise InterruptedError()
        progress = target.with_suffix(".ocr-progress")
        raw = progress.read_bytes()
        lines = raw.splitlines(keepends=True)
        progress.write_bytes(raw + '{"page":4,"text":"残'.encode()[:-1])
        requests = []
        page.on("request", lambda r: requests.append((r.url, r.post_data_buffer)) if r.method == "POST" else None)
        loc("#fileInput").set_input_files(pdf)
        loc(".page-text-open").click()
        field, drafts, status = loc("#pageTextValue"), loc("#pageTextFile"), loc("#pageTextStatus")
        self.assertIn(".ocr-progress", drafts.get_attribute("accept"))
        loc("#pageTextNumber").fill("2")
        field.fill("网页校对")
        bad = self.root / "错误.ocr-progress"
        for data, reason in (
            (raw.replace(digest.encode(), b"0" * 64), "不匹配"),
            (b"".join(lines[:3]), "没有完整的新增页"),
            (raw.replace("本次新增".encode(), b"3\\u00077 kV"), "第 3 页的数字间含有控制字符"),
            (raw + lines[-1], "无法读取"),
            (raw.replace(lines[2], lines[1]), "无法读取"),
            (raw + b'\xff\n', "无法读取"),
        ):
            bad.write_bytes(data)
            drafts.set_input_files(bad)
            status.filter(has_text=reason).wait_for()
            self.assertIn("未合并", status.inner_text())
            self.assertEqual(field.input_value(), "网页校对")
        drafts.set_input_files([progress, bad])
        status.filter(has_text="单独选择").wait_for()
        self.assertEqual(requests, [])
        drafts.set_input_files(progress)
        status.filter(has_text="已忽略末尾未写完").wait_for()
        self.assertIn("已读取 2 页，跳过已有补录 1 页", status.inner_text())
        self.assertEqual(len(requests), 1)
        self.assertTrue(requests[0][0].endswith("/pdf/selected-pages"))
        self.assertNotIn("本次新增".encode(), requests[0][1])
        loc("#draftDifferences").select_option("2")
        self.assertEqual(field.input_value(), "网页校对")
        self.assertEqual(loc("#ocrPreview").input_value(), revised["text"])
        loc("#useOcr").click()
        loc("#undoAnswerMark").click()
        self.assertEqual(field.input_value(), "网页校对")
        loc("#draftDifferences").select_option("2")
        loc("#useOcr").click()
        self.assertIn("3 页补录尚未备份", loc("#pageBackupHint").inner_text())
        self.assertFalse(self.can_leave())
        with page.expect_download() as event:
            loc("#exportPageText").click()
        self.assertEqual(read_draft(pdf, event.value.path()), [prior[1], revised, third])
        self.assertTrue(self.can_leave())
        self.assertEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_missing_draft_pages_survive_apply_reopen_and_download_until_restored(self):
        from core.page_draft import FORMAT, pdf_digest
        from test_pdf_recovery import QA, synthetic_pdf

        page, loc = self.page, self.page.locator
        pdf = self.root / "练习.pdf"
        pdf.write_bytes(synthetic_pdf([QA, QA.replace(b"Rome", b"wrong")]))
        loc("#fileInput").set_input_files(pdf)
        loc("#pageRange").fill("2")
        loc(".page-text-open").click()
        status = loc("#pageTextStatus")

        def restore(n, numbers):
            data = dict(format=FORMAT, pdf_sha256=pdf_digest(pdf), backup_pages=numbers,
                        pages=[dict(page=n, text=f"问：校对？答：修订{n}")])
            loc("#pageTextFile").set_input_files({
                "name": f"{n}.json", "mimeType": "application/json", "buffer": json.dumps(data).encode()})

        restore(1, [1, 2])
        status.filter(has_text="分份稿还缺第 2 页").wait_for()
        loc("#applyPageText").click()
        self.assertIn("分份缺 1 页", loc(".page-text-open").inner_text())
        with page.expect_response("**/upload") as blocked:
            loc("#generateBtn").click()
        self.assertEqual(blocked.value.status, 422)
        self.assertIn("缺少补录文字", blocked.value.json()["error"])
        loc(".page-text-open").click()
        self.assertIn("分份稿还缺第 2 页", loc("#pageBackupHint").inner_text())
        with page.expect_download() as backup:
            loc("#exportPageText").click()
        self.assertEqual(json.loads(backup.value.path().read_bytes())["backup_pages"], [1, 2])
        restore(2, [2, 3])
        status.filter(has_text="整组页码超过").wait_for()
        self.assertIn("分份稿还缺第 2 页", loc("#pageBackupHint").inner_text())
        restore(2, [1, 2])
        status.filter(has_text="已读取 1 页").wait_for()
        self.assertNotIn("分份稿还缺", loc("#pageBackupHint").inner_text())
        loc("#applyPageText").click()
        with page.expect_response("**/upload") as accepted:
            loc("#generateBtn").click()
        self.assertEqual(accepted.value.status, 200)
        self.assertEqual(accepted.value.json()["stats"]["files"][0]["replaced_pages"], [2])

    def test_mixed_backup_versions_never_replace_manual_work_or_fill_gaps_silently(self):
        from core.page_draft import FORMAT, pdf_digest
        from test_pdf_recovery import QA, synthetic_pdf

        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 580})
        pdf = self.root / "校对.pdf"
        pdf.write_bytes(synthetic_pdf([QA, QA, QA]))
        loc("#fileInput").set_input_files(pdf)
        loc("#pageRange").fill("1")
        loc(".page-text-open").click()
        status, field = loc("#pageTextStatus"), loc("#pageTextValue")

        def part(n, version):
            data = dict(format=FORMAT, pdf_sha256=pdf_digest(pdf), backup_pages=[1, 2],
                        backup_id=version, pages=[dict(page=n, text=f"问：第{n}题？答：私密{version}")])
            return {"name": f"{n}.json", "mimeType": "application/json", "buffer": json.dumps(data).encode()}

        loc("#pageTextNumber").fill("3")
        field.fill("手动修改")
        upload = loc("#pageTextFile")
        upload.set_input_files([part(2, "a" * 32), part(1, "b" * 32)])
        status.filter(has_text="不同备份批次").wait_for()
        self.assertNotIn("私密", status.inner_text())
        self.assertEqual(field.input_value(), "手动修改")
        upload.set_input_files(part(1, "不合法"))
        status.filter(has_text="本次未合并").wait_for()
        self.assertEqual(field.input_value(), "手动修改")
        upload.set_input_files(part(1, "a" * 32))
        status.filter(has_text="分份稿还缺第 2 页").wait_for()
        loc("#applyPageText").click()
        with page.expect_response("**/upload") as response:
            loc("#generateBtn").click()
        self.assertEqual(response.value.status, 200)
        self.assertNotIn(b"backup_id", response.value.request.post_data_buffer)
        loc(".page-text-open").click()
        legacy = part(2, "b" * 32)
        data = json.loads(legacy["buffer"])
        del data["backup_id"]
        legacy["buffer"] = json.dumps(data).encode()
        upload.set_input_files(legacy)
        status.filter(has_text="不能混用").wait_for()
        upload.set_input_files(part(2, "b" * 32))
        status.filter(has_text="不同备份批次").wait_for()
        self.assertIn("分份稿还缺第 2 页", loc("#pageBackupHint").inner_text())
        with page.expect_download() as copy:
            loc("#exportPageText").click()
        data = json.loads(copy.value.path().read_bytes())
        self.assertEqual(data["backup_id"], "a" * 32)
        self.assertEqual([row["page"] for row in data["pages"]], [1, 3])
        upload.set_input_files(part(2, "a" * 32))
        status.filter(has_text="已读取 1 页").wait_for()
        self.assertNotIn("分份稿还缺", loc("#pageBackupHint").inner_text())
        self.assertEqual(field.input_value(), "问：第2题？答：私密" + "a" * 32)
        loc("#pageTextNumber").fill("3")
        self.assertEqual(field.input_value(), "手动修改")
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_save_two_incomplete_chapters_and_reopen_with_their_remaining_parts(self):
        from core.page_draft import FORMAT, pdf_digest, read_draft
        from test_pdf_recovery import QA, synthetic_pdf

        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 530})
        pdf = self.root / "分章.pdf"
        pdf.write_bytes(synthetic_pdf([QA] * 4))

        def part(n, version):
            path = self.root / f"{n}-{version}.json"
            data = dict(format=FORMAT, pdf_sha256=pdf_digest(pdf), backup_id=version * 32,
                        backup_pages=[1, 2] if n < 3 else [3, 4],
                        pages=[dict(page=n, text=f"问：第{n}题？答：原稿{n}")])
            path.write_text(json.dumps(data), encoding="utf8")
            return path

        first, second, third, fourth = [part(n, "a" if n < 3 else "b") for n in range(1, 5)]
        loc("#fileInput").set_input_files(pdf)
        loc("#pageRange").fill("1,3")
        loc(".page-text-open").click()
        status, upload = loc("#pageTextStatus"), loc("#pageTextFile")
        upload.set_input_files([third, first])
        status.filter(has_text="分份稿还缺第 2、4 页").wait_for()
        loc("#pageTextValue").fill("问：第1题？答：人工修正")
        loc("#applyPageText").click()
        with page.expect_response("**/upload") as submission:
            loc("#generateBtn").click()
        self.assertEqual(submission.value.status, 200)
        self.assertNotIn(b"backup_id", submission.value.request.post_data_buffer)
        loc(".page-text-open").click()
        with page.expect_download() as backup:
            loc("#exportPageText").click()
        copy = self.root / "合并.json"
        backup.value.save_as(copy)
        versions = {}
        pages = [row for path in (fourth, copy, second) for row in read_draft(pdf, path, backup_ids=versions)]
        self.assertEqual(sorted(r["page"] for r in pages), [1, 2, 3, 4])
        self.assertIn("人工修正", next(r["text"] for r in pages if r["page"] == 1))

        page.reload()
        loc("#fileInput").set_input_files(pdf)
        loc(".page-text-open").click()
        upload.set_input_files([copy, second, part(4, "c")])
        status.filter(has_text="不同备份批次").wait_for()
        self.assertFalse(loc("#pageTextValue").input_value())
        upload.set_input_files([second, copy, fourth])
        status.filter(has_text="已读取 4 页").wait_for()
        self.assertEqual(loc("#pageTextValue").input_value(), "问：第1题？答：人工修正")
        self.assertNotIn("分份稿还缺", loc("#pageBackupHint").inner_text())
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_near_limit_split_keeps_batch_identity_before_optional_review_hints(self):
        from core.page_draft import FORMAT, MAX_BYTES, pdf_digest, read_draft
        from test_pdf_recovery import SCAN, synthetic_pdf

        loc = self.page.locator
        pdf = self.root / "原稿.pdf"
        pdf.write_bytes(synthetic_pdf([SCAN] * 3))
        base = dict(format=FORMAT, pdf_sha256=pdf_digest(pdf))

        def encode(**data):
            return json.dumps(dict(base, **data), ensure_ascii=False, separators=(",", ":")).encode()

        first = dict(page=1, text="正文")
        space = MAX_BYTES - len(encode(pages=[first], backup_pages=[1, 2], backup_id="a" * 32))
        first["text"] += "字" * (space // 3) + "x" * (space % 3)
        rows = [first, dict(page=2, text="下一页" * 100)]
        inputs = []
        for row in rows:
            path = self.root / f"page{row['page']}.json"
            path.write_bytes(encode(pages=[row], review_pages=[1, 2, 3], review_settings={"columns": 2}))
            inputs.append(path)
        loc("#fileInput").set_input_files(pdf)
        loc(".page-text-open").click()
        loc("#pageTextFile").set_input_files(inputs)
        loc("#pageTextStatus").filter(has_text="还有 1 页待补").wait_for()
        self.assertEqual(loc("#ocrColumns").input_value(), "2")
        loc("#pageRotation").select_option("180")
        loc("#exportPageText").click()
        loc("#pageTextStatus").filter(has_text="分为 2 份").wait_for()
        versions = {}
        for i, row in enumerate(rows):
            with self.page.expect_download() as download:
                loc("#pageDraftParts button").nth(i).click()
            file = download.value.path()
            data = json.loads(file.read_bytes())
            self.assertEqual(data["backup_pages"], [1, 2])
            self.assertRegex(data["backup_id"], "^[a-f0-9]{32}$")
            self.assertNotIn("review_pages", data)
            self.assertNotIn("review_settings", data)
            self.assertEqual(read_draft(pdf, file, backup_ids=versions), [row])
        self.assertIn("不足以附带上批核对页码", loc("#pageTextStatus").inner_text())
        self.assertIn("不足以记录旋转方向", loc("#pageTextStatus").inner_text())
        self.assertIn("不足以记录上批设置", loc("#pageTextStatus").inner_text())

    def test_large_page_backup_splits_by_utf8_bytes_and_tracks_unsaved_pages_per_part(self):
        from core.page_draft import MAX_BYTES, read_draft
        from test_pdf_recovery import SCAN, synthetic_pdf

        page = self.page
        page.set_viewport_size({"width": 320, "height": 520})
        loc = page.locator
        pdf = self.root / "教材.pdf"
        pdf.write_bytes(synthetic_pdf([SCAN] * 32))
        loc("#fileInput").set_input_files(pdf)
        loc(".page-text-open").click()
        page.evaluate("""() => {
            const number = document.getElementById('pageTextNumber');
            const field = document.getElementById('pageTextValue');
            for (let i = 1; i <= 32; ++i) {
                number.value = i;
                number.dispatchEvent(new Event('input'));
                field.value = '第"' + i + '"页\\n' + '字'.repeat(90000);
                field.dispatchEvent(new Event('input'));
            }
        }""")
        for number, angle in (("1", "90"), ("32", "270")):
            loc("#pageTextNumber").fill(number)
            loc("#pageRotation").select_option(angle)
        loc("#exportPageText").click()
        loc("#pageTextStatus").filter(has_text="分为 2 份").wait_for()
        self.assertFalse(self.can_leave())
        buttons = loc("#pageDraftParts button")
        self.assertEqual(buttons.count(), 2)
        self.assertTrue(loc("#pageTextDialog").evaluate("d => d.scrollWidth <= d.clientWidth"))
        all_rows, backup_ids = [], set()
        for i in range(2):
            with page.expect_download() as download:
                buttons.nth(i).click()
            self.assertIn(f"part{i + 1}-of-2", download.value.suggested_filename)
            path = download.value.path()
            self.assertLessEqual(path.stat().st_size, MAX_BYTES)
            self.assertEqual(json.loads(path.read_bytes())["backup_pages"], list(range(1, 33)))
            self.assertEqual(json.loads(path.read_bytes())["page_rotations"], [[1, 90]] if i == 0 else [[32, 270]])
            backup_ids.add(json.loads(path.read_bytes())["backup_id"])
            all_rows.extend(read_draft(pdf, path))
            self.assertEqual(self.can_leave(), i == 1)
        self.assertEqual(len(backup_ids), 1)
        self.assertRegex(backup_ids.pop(), r"^[0-9a-f]{32}$")
        self.assertEqual([row["page"] for row in all_rows], list(range(1, 33)))
        for row in all_rows:
            self.assertEqual(row["text"], '第"{}"页\n'.format(row["page"]) + "字" * 90000)
        loc("#pageTextValue").fill("手动修改")
        self.assertFalse(self.can_leave())
        self.assertEqual(buttons.count(), 0)
        self.assertIn("1 页补录尚未备份", loc("#pageBackupHint").inner_text())

    def test_partial_downloads_from_different_backups_do_not_clear_the_refresh_warning(self):
        from core.page_draft import read_draft
        from test_pdf_recovery import SCAN, synthetic_pdf

        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 568})
        pdf = self.root / "长讲义.pdf"
        pdf.write_bytes(synthetic_pdf([SCAN] * 32))
        status, hint = loc("#pageTextStatus"), loc("#pageBackupHint")
        buttons, backup = loc("#pageDraftParts button"), loc("#exportPageText")

        def open_pdf():
            loc("#fileInput").set_input_files(pdf)
            loc(".page-text-open").click()

        def save(part, name):
            with page.expect_download() as result:
                buttons.nth(part - 1).click()
            path = self.root / name
            result.value.save_as(path)
            return path

        open_pdf()
        page.evaluate("""() => {
            const number = document.getElementById('pageTextNumber');
            const field = document.getElementById('pageTextValue');
            for (let i = 1; i <= 32; ++i) {
                number.value = i;
                number.dispatchEvent(new Event('input'));
                field.value = i + '甲'.repeat(90000);
                field.dispatchEvent(new Event('input'));
            }
        }""")
        backup.click()
        first = save(1, "旧一.json")
        self.assertFalse(self.can_leave())
        loc("#pageTextFile").set_input_files(dict(name="损坏.json", mimeType="application/json", buffer=b"{"))
        status.filter(has_text="本次未合并").wait_for()
        loc("#pageTextNumber").fill("1")
        loc("#pageTextNumber").fill("32")
        self.assertIn("已请求", buttons.first.inner_text())
        backup.click()
        self.assertTrue(buttons.last.evaluate("b => b === document.activeElement"))
        revised = "已改" + "乙" * 90000
        loc("#pageTextValue").fill(revised)
        self.assertEqual(buttons.count(), 0)
        backup.click()
        second = save(2, "新二.json")
        self.assertFalse(self.can_leave())
        self.assertEqual(save(2, "新二副本.json").read_bytes(), second.read_bytes())
        self.assertFalse(self.can_leave())
        self.assertIn("31 页补录尚未备份", hint.inner_text())
        self.assertIn("同一批次", hint.inner_text())
        complete = save(1, "新一.json")
        self.assertTrue(self.can_leave())
        versions = {}
        rows = [row for path in (second, complete) for row in read_draft(pdf, path, backup_ids=versions)]
        self.assertEqual(sorted(row["page"] for row in rows), list(range(1, 33)))
        self.assertEqual(next(row["text"] for row in rows if row["page"] == 32), revised)
        page.reload()
        open_pdf()
        loc("#pageTextFile").set_input_files([first, second])
        status.filter(has_text="不同备份批次").wait_for()
        self.assertEqual(loc("#pageTextValue").input_value(), "")
        loc("#pageTextFile").set_input_files([second, complete])
        status.filter(has_text="已读取 32 页").wait_for()
        loc("#pageTextNumber").fill("32")
        self.assertEqual(loc("#pageTextValue").input_value(), revised)
        self.assertTrue(self.can_leave())

    def test_imported_alternatives_are_opt_in_per_page_and_scoped_to_one_transcript(self):
        import hashlib
        from test_pdf_recovery import SCAN, synthetic_pdf

        page = self.page
        page.set_viewport_size({"width": 320, "height": 520})
        loc = page.locator
        pdf = synthetic_pdf([SCAN] * 4)
        file = {"name": "重试.pdf", "mimeType": "application/pdf", "buffer": pdf}
        loc("#fileInput").set_input_files([file, file])
        loc("#fileList .page-text-open").first.click()
        for n in (1, 2, 3):
            loc("#pageTextNumber").fill(str(n))
            loc("#pageTextValue").fill(f"问：问题{n}？答：手录")
        contents = ["问：问题1？答：手录", "问：问题2？答：修订", "问：问题3？答：保密", "问：问题4？答：新增"]
        data = {"format": "anki-card-generator/pdf-text-v1", "pdf_sha256": hashlib.sha256(pdf).hexdigest(),
                "pages": [{"page": i + 1, "text": t} for i, t in enumerate(contents)]}
        loc("#pageTextFile").set_input_files({
            "name": "校订.json", "mimeType": "application/json", "buffer": json.dumps(data).encode()})
        loc("#pageTextStatus").filter(has_text="其中 2 页不同").wait_for()
        self.assertEqual(loc("#pageTextValue").input_value(), contents[3])
        compare = loc("#draftDifferences")
        self.assertEqual(compare.locator("option").evaluate_all("os => os.map(o => o.value)"), ["", "2", "3"])
        self.assertEqual(loc("#ocrPreview").input_value(), "")
        compare.select_option("2")
        self.assertEqual(loc("#ocrPreview").input_value(), contents[1])
        self.assertIn("手录", loc("#pageTextValue").input_value())
        self.assertTrue(loc("#applyPageText").is_disabled())
        loc("#pageTextNumber").fill("1")
        self.assertTrue(loc("#ocrCandidate").is_hidden())
        compare.select_option("2")
        loc("#useOcr").click()
        self.assertEqual(loc("#pageTextValue").input_value(), contents[1])
        self.assertIn("1 页补录尚未备份", loc("#pageBackupHint").inner_text())
        loc("#undoAnswerMark").click()
        self.assertEqual(loc("#pageTextValue").input_value(), "问：问题2？答：手录")
        self.assertIn("2 页补录尚未备份", loc("#pageBackupHint").inner_text())
        compare.select_option("2")
        self.assertEqual(loc("#ocrPreview").input_value(), contents[1])
        loc("#useOcr").click()
        compare.select_option("3")
        loc("#keepPageText").click()
        self.assertTrue(compare.is_hidden())
        self.assertEqual(loc("#pageTextValue").input_value(), "问：问题3？答：手录")
        loc("#applyPageText").click()
        loc("#fileList .page-text-open").last.click()
        self.assertTrue(compare.is_hidden())
        self.assertEqual(loc("#ocrPreview").input_value(), "")
        self.assertEqual(loc("#pageTextList option").count(), 1)

    def test_pending_page_alternatives_merge_across_imports_but_not_files_or_backups(self):
        from core.page_draft import read_draft, write_draft
        from test_pdf_recovery import SCAN, synthetic_pdf

        self.page.set_viewport_size({"width": 320, "height": 540})
        loc = self.page.locator
        pdf = self.root / "校对.pdf"
        pdf.write_bytes(synthetic_pdf([SCAN] * 5))
        copy = {"name": pdf.name, "mimeType": "application/pdf", "buffer": pdf.read_bytes()}
        loc("#fileInput").set_input_files([copy, copy])
        buttons = loc("#fileList .page-text-open")
        buttons.first.click()
        picker = loc("#draftDifferences")

        drafts = iter(range(6))

        def receive(rows, message):
            file = self.root / f"选稿{next(drafts)}.json"
            write_draft(pdf, file, [dict(page=n, text=v) for n, v in rows])
            loc("#pageTextFile").set_input_files(file)
            loc("#pageTextStatus").filter(has_text=message).wait_for()

        receive([(1, "甲"), (2, "乙")], "已读取 2 页")
        receive([(1, "新甲"), (3, "丙")], "其中 1 页不同")
        receive([(2, "新乙"), (4, "丁")], "目前共 2 页不同")
        receive([(1, "新甲"), (2, "乙")], "跳过已有补录 2 页")
        receive([(5, "戊"), (1, "另一个版本")], "本次未合并")
        loc("#pageTextNumber").fill("5")
        self.assertEqual(loc("#pageTextValue").input_value(), "")
        self.assertIn("2 页待选稿", loc("#pageBackupHint").inner_text())
        with self.page.expect_download() as dl:
            loc("#exportPageText").click()
        exported = self.root / "已填稿.json"
        dl.value.save_as(exported)
        self.assertEqual([r["text"] for r in read_draft(pdf, exported)], list("甲乙丙丁"))
        loc("#applyPageText").click()
        self.assertIn("待选稿 2 页", buttons.first.inner_text())
        buttons.last.click()
        self.assertTrue(picker.is_hidden())
        loc("#cancelPageText").click()
        buttons.first.click()
        self.assertEqual(picker.locator("option").evaluate_all("os => os.map(o => o.value)"), ["", "1", "2"])
        picker.select_option("2")
        self.assertEqual(loc("#ocrPreview").input_value(), "新乙")
        loc("#useOcr").click()
        loc("#cancelPageText").click()
        buttons.first.click()
        picker.select_option("2")
        self.assertEqual(loc("#pageTextValue").input_value(), "乙")
        loc("#keepPageText").click()
        picker.select_option("1")
        self.assertEqual(loc("#ocrPreview").input_value(), "新甲")
        loc("#useOcr").click()
        self.assertTrue(picker.is_hidden())
        receive([(1, "另一个版本"), (5, "戊")], "其中 1 页不同")
        picker.select_option("1")
        self.assertEqual(loc("#pageTextValue").input_value(), "新甲")
        self.assertEqual(loc("#ocrPreview").input_value(), "另一个版本")

    def test_reloading_pdf_backup_keeps_only_comparison_page_numbers_until_choices_are_read_again(self):
        from core.page_draft import read_draft, write_draft
        from test_pdf_recovery import SCAN, synthetic_pdf

        page = self.page
        page.set_viewport_size({"width": 320, "height": 540})
        loc = page.locator
        pdf, other = self.root / "同页.pdf", self.root / "待选私稿.json"
        pdf.write_bytes(synthetic_pdf([SCAN] * 3))
        write_draft(pdf, other, [dict(page=1, text="私稿甲"), dict(page=2, text="私稿乙")])
        value, number = loc("#pageTextValue"), loc("#pageTextNumber")
        status, finish = loc("#pageTextStatus"), loc("#finishPageReminder")
        opener, choices = loc("#fileList .page-text-open"), loc("#draftDifferences")
        reminders = loc("#pageProblems")

        def start():
            loc("#fileInput").set_input_files(pdf)
            opener.click()

        def save(name):
            target = self.root / name
            with page.expect_download() as dl:
                loc("#exportPageText").click()
            dl.value.save_as(target)
            return target

        start()
        value.fill("误录到本页")
        number.fill("2")
        value.fill("保留的第二页")
        loc("#pageRotation").select_option("90")
        loc("#pageTextFile").set_input_files(other)
        status.filter(has_text="其中 2 页不同").wait_for()
        number.fill("1")
        value.fill("")
        first = save("进度.json")
        data = json.loads(first.read_bytes())
        self.assertEqual(data["compare_pages"], [1, 2])
        self.assertEqual(data["page_rotations"], [[2, 90]])
        self.assertEqual(read_draft(pdf, first), [dict(page=2, text="保留的第二页")])
        for private in ("私稿", "误录", other.name):
            self.assertNotIn(private, str(data))
        self.assertTrue(self.can_leave())

        page.reload()
        start()
        loc("#pageTextFile").set_input_files(first)
        status.filter(has_text="2 页待核对").wait_for()
        self.assertEqual(reminders.locator("option").filter(has_text="仅存页码").count(), 2)
        self.assertTrue(choices.is_hidden())
        reminders.select_option("1")
        self.assertEqual(value.input_value(), "")
        self.assertTrue(finish.is_visible())
        self.assertIn("重新读取", status.inner_text())
        self.assertTrue(loc("#pageTextDialog").evaluate("d => d.scrollWidth <= d.clientWidth"))
        loc("#applyPageText").click()
        self.assertIn("待核对 2 页", opener.inner_text())
        opener.click()
        reminders.select_option("2")
        self.assertEqual(loc("#pageRotation").input_value(), "90")
        finish.click()
        self.assertEqual(value.input_value(), "保留的第二页")
        self.assertEqual(json.loads(save("只剩一页.json").read_bytes())["compare_pages"], [1])
        loc("#cancelPageText").click()
        opener.click()
        self.assertEqual(reminders.locator("option").filter(has_text="仅存页码").count(), 2)

        loc("#pageTextFile").set_input_files(other)
        status.filter(has_text="未自动填入").wait_for()
        self.assertTrue(reminders.is_hidden())
        choices.select_option("1")
        self.assertTrue(finish.is_hidden())
        self.assertEqual(value.input_value(), "")
        self.assertEqual(loc("#ocrPreview").input_value(), "私稿甲")
        loc("#useOcr").click()
        choices.select_option("2")
        loc("#keepPageText").click()
        last = save("完成.json")
        self.assertNotIn("compare_pages", json.loads(last.read_bytes()))
        self.assertEqual([r["text"] for r in read_draft(pdf, last)], ["私稿甲", "保留的第二页"])
        self.assertTrue(choices.is_hidden())

    def test_comparison_reminders_follow_their_own_part_and_bad_metadata_keeps_the_text(self):
        from core.page_draft import FORMAT, pdf_digest
        from test_pdf_recovery import SCAN, synthetic_pdf

        pdf = self.root / "两份.pdf"
        pdf.write_bytes(synthetic_pdf([SCAN] * 4))
        loc = self.page.locator
        loc("#fileInput").set_input_files(pdf)
        loc("#fileList .page-text-open").click()

        def part(n, choices):
            data = dict(format=FORMAT, pdf_sha256=pdf_digest(pdf), pages=[dict(page=n, text=f"保留{n}")],
                        backup_pages=[1, 2, 3], backup_id="a" * 32, compare_pages=choices)
            return dict(name=f"分份{n}.json", mimeType="application/json", buffer=json.dumps(data).encode())

        picker = loc("#pageProblems")
        for n, expected in ((2, "还有 2 页待核对"), (1, "还有 3 页待核对"), (3, "待核对页码无效")):
            loc("#pageTextFile").set_input_files(part(n, [1, 2, 4] if n != 3 else [0, "不合法"]))
            loc("#pageTextStatus").filter(has_text=expected).wait_for()
            loc("#pageTextNumber").fill(str(n))
            self.assertEqual(loc("#pageTextValue").input_value(), f"保留{n}")
            self.assertEqual(picker.locator("option").count(), 3 if n == 2 else 4)
        self.assertEqual(picker.locator("option").evaluate_all("os => os.map(o => o.value)"), ["", "1", "2", "4"])
        self.assertNotIn("分份稿还缺", loc("#pageBackupHint").inner_text())

    def test_pending_page_choice_stays_on_original_page_when_current_text_moves(self):
        from core.page_draft import read_draft, write_draft
        from test_pdf_recovery import SCAN, synthetic_pdf

        self.page.set_viewport_size({"width": 320, "height": 540})
        loc = self.page.locator
        pdf, draft = self.root / "移页.pdf", self.root / "备选.json"
        pdf.write_bytes(synthetic_pdf([SCAN, SCAN]))
        write_draft(pdf, draft, [dict(page=1, text="第 1 页原稿")])
        loc("#fileInput").set_input_files(pdf)
        opener, picker = loc("#fileList .page-text-open"), loc("#draftDifferences")
        opener.click()
        loc("#pageTextValue").fill("第 2 页的文字")
        loc("#pageTextFile").set_input_files(draft)
        picker.wait_for()
        loc("#movePageText summary").click()
        loc("#moveToPage").fill("2")
        loc("#movePage").click()
        loc("#pageTextStatus").filter(has_text="待选稿仍在原页").wait_for()
        loc("#applyPageText").click()
        self.assertIn("待选稿 1 页", opener.inner_text())
        opener.click()
        loc("#pageTextFile").set_input_files(draft)
        loc("#pageTextStatus").filter(has_text="未自动填入").wait_for()
        picker.select_option("1")
        self.assertEqual(loc("#pageTextValue").input_value(), "")
        self.assertEqual(loc("#ocrPreview").input_value(), "第 1 页原稿")
        self.assertEqual(loc("#keepPageText").inner_text(), "保留空白")
        loc("#useOcr").click()
        self.assertEqual(loc("#pageTextValue").input_value(), "第 1 页原稿")
        loc("#undoAnswerMark").click()
        self.assertEqual(loc("#pageTextValue").input_value(), "")
        with self.page.expect_download() as export:
            loc("#exportPageText").click()
        self.assertEqual(read_draft(pdf, export.value.path()), [dict(page=2, text="第 2 页的文字")])
        loc("#applyPageText").click()
        opener.click()
        picker.select_option("1")
        loc("#useOcr").click()
        self.assertTrue(picker.is_hidden())
        loc("#pageTextNumber").fill("2")
        self.assertEqual(loc("#pageTextValue").input_value(), "第 2 页的文字")

    def test_pending_page_choice_survives_clearing_the_only_unapplied_text(self):
        from core.page_draft import write_draft
        from test_pdf_recovery import SCAN, synthetic_pdf

        loc = self.page.locator
        pdf, draft = self.root / "单页.pdf", self.root / "待选.json"
        pdf.write_bytes(synthetic_pdf([SCAN]))
        write_draft(pdf, draft, [dict(page=1, text="待核对")])
        loc("#fileInput").set_input_files(pdf)
        opener, picker = loc("#fileList .page-text-open"), loc("#draftDifferences")
        opener.click()
        loc("#pageTextValue").fill("文字误贴")
        loc("#pageTextFile").set_input_files(draft)
        picker.wait_for()
        loc("#pageTextValue").clear()
        loc("#applyPageText").click()
        self.assertIn("待选稿 1 页", opener.inner_text())
        self.assertNotIn("已补录", opener.inner_text())
        opener.click()
        picker.select_option("1")
        self.assertEqual(loc("#ocrPreview").input_value(), "待核对")
        loc("#keepPageText").click()
        self.assertEqual(loc("#pageTextValue").input_value(), "")
        loc("#applyPageText").click()
        self.assertNotIn("待选稿", opener.inner_text())

    def test_pending_page_draft_can_coexist_with_ocr_comparison(self):
        from core.page_draft import write_draft
        from test_pdf_recovery import SCAN, synthetic_pdf

        loc = self.page.locator
        pdf, file = self.root / "核对.pdf", self.root / "校订.json"
        pdf.write_bytes(synthetic_pdf([SCAN, SCAN]))
        write_draft(pdf, file, [dict(page=2, text="手工修订")])
        loc("#fileInput").set_input_files(pdf)
        opener = loc("#fileList .page-text-open")
        opener.click()
        for n in (1, 2):
            loc("#pageTextNumber").fill(str(n))
            loc("#pageTextValue").fill("手录" + str(n))
        loc("#reviewPages summary").click()
        loc("#reviewRange").fill("1-2")
        loc("#setReviewRange").click()
        rows = [dict(page=1, text="识别修订"), dict(page=2, text="手录2")]
        with patch("web.app.ocr.languages", return_value=["en-US"]), \
                patch("web.app.ocr.recognize_pages", return_value=iter(rows)):
            loc("#loadOcr").click()
            loc("#compareOcr").click()
            loc("#pageTextStatus").filter(has_text="对照识别稿").wait_for()
            loc("#pageTextFile").set_input_files(file)
            loc("#pageTextStatus").filter(has_text="对照待选稿").wait_for()
            loc("#applyPageText").click()
            opener.click()
            picker = loc("#draftDifferences")
            self.assertIn("第 1 页 · 识别稿", picker.inner_text())
            self.assertIn("第 2 页 · 补录稿", picker.inner_text())
            picker.select_option("2")
            self.assertEqual(loc("#ocrPreview").input_value(), "手工修订")
            loc("#keepPageText").click()
            self.assertEqual(picker.get_attribute("aria-label"), "对照识别稿")
            picker.select_option("1")
            loc("#useOcr").click()
            self.assertEqual(loc("#pageTextValue").input_value(), "识别修订")
            self.assertTrue(picker.is_hidden())

    def test_restore_checks_real_pdf_bounds_without_sending_the_transcript_or_losing_edits(self):
        import hashlib
        from test_pdf_recovery import QA, SCAN, synthetic_pdf

        page = self.page
        loc = page.locator
        pdf = synthetic_pdf([SCAN, QA])
        loc("#fileInput").set_input_files({"name": "双页.pdf", "mimeType": "application/pdf", "buffer": pdf})
        loc("#fileList .page-text-open").click()
        loc("#pageTextNumber").fill("2")
        loc("#pageTextValue").fill("问：手改题？答：手改答案")
        draft = {"format": "anki-card-generator/pdf-text-v1", "pdf_sha256": hashlib.sha256(pdf).hexdigest(),
                 "pages": [{"page": n, "text": f"Q: added{n}? A: privateAnswer"} for n in (9, 2, 1, 3)]}
        file = {"name": "稿.json", "mimeType": "application/json", "buffer": json.dumps(draft).encode()}
        page.route("**/pdf/selected-pages", lambda r: r.abort())
        loc("#pageTextFile").set_input_files(file)
        loc("#pageTextStatus").filter(has_text="未合并").wait_for()
        self.assertEqual(loc("#pageTextList option").count(), 2)
        self.assertIn("手改答案", loc("#pageTextValue").input_value())
        page.unroute("**/pdf/selected-pages")
        with page.expect_request("**/pdf/selected-pages") as check:
            loc("#pageTextFile").set_input_files(file)
        self.assertNotIn(b"privateAnswer", check.value.post_data_buffer)
        loc("#pageTextStatus").filter(has_text="第 3、9 页").wait_for()
        self.assertIn("已读取 1 页，跳过已有补录 1 页", loc("#pageTextStatus").inner_text())
        self.assertEqual(loc("#pageTextList option").count(), 3)
        self.assertIn("added1", loc("#pageTextValue").input_value())
        loc("#pageTextList").select_option("2")
        self.assertIn("手改答案", loc("#pageTextValue").input_value())
        loc("#applyPageText").click()
        loc("#generateBtn").click()
        loc("#result").wait_for()
        self.assertEqual(loc(".preview-card-front").all_text_contents(), ["added1?", "手改题？"])

    def test_continue_repair_wraps_within_current_batch_and_cancel_only_discards_active_file(self):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 520})
        pdf = Path(__file__).resolve().parents[1] / "examples" / "demo_ai_textbook.pdf"
        page.locator("#fileInput").set_input_files([pdf, pdf, pdf])
        page.locator("#pageRange").fill("1-2|3|4")
        page.locator("#previousLabel").click()
        page.locator("#previousFiles").set_input_files(pdf)
        page.locator("#previousPages").fill("1-2")
        uploads = []
        page.on("request", lambda r: uploads.append(r.url) if r.url.endswith("/upload") else None)
        with patch("pdfplumber.page.Page.extract_text", lambda p: "问：已有？答：隐答" if p.page_number == 1 else ""):
            page.locator("#generateBtn").click()
            page.locator("#issuesSummary").click()
            links = page.locator("#issuesDetails .pdf-issue-link")
            self.assertEqual(links.count(), 4)
            links.nth(3).click()
            self.assertTrue(page.locator("#nextPageText").is_hidden())
            page.locator("#cancelPageText").click()
            links.nth(1).click()
            for index, n in [(2, 3), (3, 4), (1, 2)]:
                self.assertTrue(page.locator("#pageTextSource").inner_text().startswith(f"第 {index} 份"))
                self.assertEqual(page.locator("#pageTextNumber").input_value(), str(n))
                self.assertEqual(page.locator("#pageTextValue").input_value(), "")
                page.locator("#pageTextValue").fill(f"问：题目{n}？答：人工{n}")
                if index != 1:
                    tops = page.locator("#pageTextDialog .editor-actions button").evaluate_all(
                        "buttons=>buttons.map(b=>b.getBoundingClientRect().top)")
                    self.assertEqual(len(set(tops)), 1)
                    page.locator("#nextPageText").click()
            self.assertTrue(page.locator("#nextPageText").is_hidden())
            page.locator("#cancelPageText").click()
            self.assertEqual(len(uploads), 1)
            self.assertEqual(page.locator("#fileList .page-text-open").all_inner_texts(),
                             ["按页补录", "已补录 1 页", "已补录 1 页"])
            self.assertNotIn("已补录", page.locator("#previousNames").inner_text())
            page.locator("#generateBtn").click()
            page.locator("#result").wait_for()
            self.assertEqual(page.locator("#statNotes").inner_text(), "3")
            self.assertEqual(links.count(), 2)
            self.assertNotIn("人工", page.locator("#result").inner_text())

    def test_repair_links_open_the_right_same_named_pdf_and_only_selected_problem_pages(self):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 520})
        pdf = Path(__file__).resolve().parents[1] / "examples" / "demo_ai_textbook.pdf"
        page.locator("#fileInput").set_input_files([pdf, pdf])
        page.locator("#pageRange").fill("1|2,4")
        with patch("pdfplumber.page.Page.extract_text", lambda p: "问：已有？答：保密" if p.page_number == 1 else ""):
            page.locator("#generateBtn").click()
            page.locator("#issuesSummary").click()
            page.locator("#issuesDetails .pdf-issue-link").filter(has_text="第 2 份").click()
            self.assertEqual(page.locator("#pageTextNumber").input_value(), "2")
            self.assertEqual(page.locator("#pageTextTargets option").evaluate_all("o=>o.map(i=>i.value)"), ["", "2", "4"])
            page.locator("#pageTextValue").fill("问：手录？答：保密")
            page.locator("#pageTextTargets").select_option("4")
            page.locator("#pageTextValue").fill("补录{{c1::隐答}}")
            page.locator("#applyPageText").click()
            self.assertEqual(page.locator("#fileList .page-text-open").all_inner_texts(), ["按页补录", "已补录 2 页"])
            page.locator("#generateBtn").click()
            page.locator("#result").wait_for()
            self.assertEqual(page.locator("#statNotes").inner_text(), "3")
            self.assertNotIn("隐答", page.locator("#result").inner_text())
            self.assertTrue(page.locator("#inputIssues").is_hidden())

    def test_missing_reference_text_has_repair_link_even_when_comparison_fails(self):
        page = self.page
        pdf = Path(__file__).resolve().parents[1] / "examples" / "demo_ai_textbook.pdf"
        page.locator("#pasteSummary").click()
        page.locator("#sourceText").fill("问：恢复？答：完整")
        page.locator("#previousLabel").click()
        page.locator("#previousFiles").set_input_files(pdf)
        page.locator("#previousPages").fill("3")
        with patch("pdfplumber.page.Page.extract_text", return_value=""):
            page.locator("#generateBtn").click()
            page.locator("#error .pdf-issue-link").filter(has_text="旧版第 1 份").click()
            self.assertEqual(page.locator("#pageTextNumber").input_value(), "3")
            page.locator("#pageTextValue").fill("问：恢复？答：完整")
            page.locator("#applyPageText").click()
            page.locator("#generateBtn").click()
            page.locator("#previousSummary").filter(has_text="匹配 1 条").wait_for()

    def test_check_pending_transcripts_resumes_after_interruption_and_respects_the_review_range(self):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 520})
        loc = page.locator
        pdf = Path(__file__).resolve().parents[1] / "examples" / "demo_ai_textbook.pdf"
        loc("#fileInput").set_input_files(pdf)
        loc("#fileList .page-text-open").click()
        for n in (4, 2, 1, 3):
            loc("#pageTextNumber").fill(str(n))
            loc("#pageTextValue").fill(f"问：第{n}题？\n" + ("答 · 西安" if n == 3 else "答：完成"))
        bodies = []

        def interrupt(route):
            bodies.append(route.request.post_data_buffer)
            if len(bodies) == 2:
                route.abort()
            else:
                route.continue_()

        page.route("**/pdf/check-text", interrupt)
        loc("#reviewPages summary").click()
        loc("#reviewRange").fill("2-4")
        check = loc("#checkPendingPages")
        self.assertTrue(check.is_disabled())
        loc("#setReviewRange").click()
        check.filter(has_text="列表内剩余补录 3 页").click()
        loc("#pageTextStatus").filter(has_text="第 3 页检查失败").wait_for()
        check.filter(has_text="剩余补录 2 页").click()
        loc("#pageTextStatus").filter(has_text="本次检查 2 页，其中 1 页待校对").wait_for()
        self.assertEqual(len(bodies), 4)
        for body, n in zip(bodies, (2, 3, 3, 4)):
            self.assertIn(f"第{n}题".encode(), body)
            self.assertNotIn(b"%PDF", body)
        self.assertTrue(check.is_hidden())
        loc("#resetReviewRange").click()
        loc("#pageProblems").select_option("3")
        self.assertIn("答 · 西安", loc("#pageTextValue").input_value())
        loc("#fixAnswerMark").click()
        loc("#pageCheckSummary").filter(has_text="1 条笔记").wait_for()
        self.assertTrue(loc("#pageProblems").is_hidden())
        check.filter(has_text="剩余补录 1 页").click()
        loc("#pageTextStatus").filter(has_text="本次检查 1 页，其中 0 页待校对").wait_for()
        self.assertIn("第1题".encode(), bodies[-1])
        self.assertTrue(check.is_hidden())
        self.assertFalse((self.root / "output").exists())

    def test_incomplete_page_counts_never_clear_a_missing_question_or_commit_a_partial_group(self):
        from core.page_draft import write_draft
        from test_pdf_recovery import SCAN, synthetic_pdf

        page, loc = self.page, self.page.locator
        pdf, draft = self.root / "补录.pdf", self.root / "补录.json"
        pdf.write_bytes(synthetic_pdf([SCAN] * 40))
        write_draft(pdf, draft, [{"page": i, "text": f"问：题号{i:03}？" + ("" if i == 39 else "答：已填")}
                                 for i in range(1, 41)])
        loc("#fileInput").set_input_files(pdf)
        loc("#fileList .page-text-open").click()
        loc("#pageTextFile").set_input_files(draft)
        status = loc("#pageTextStatus")
        status.filter(has_text="已读取").wait_for()
        sizes = []

        def incomplete(route):
            data = route.fetch().json()
            reports = data["checks"]
            sizes.append(len(reports))
            if len(sizes) == 2:
                reports[6] = {"warnings": [], "issues": {}}
            elif len(sizes) == 3:
                reports[6]["issues"] = {"不可信的行号": [2]}
            fulfill_page_json(route, data)

        page.route("**/pdf/check-texts", incomplete)
        run = loc("#checkPendingPages")
        for remaining in (40, 8):
            run.filter(has_text=f"剩余补录 {remaining} 页").click()
            status.filter(has_text="第 39 页检查失败").wait_for()
        run.filter(has_text="剩余补录 8 页").click()
        status.filter(has_text="本次检查 8 页，其中 1 页待校对").wait_for()
        self.assertEqual(sizes, [32, 8, 8, 8])
        loc("#pageProblems").select_option("39")
        self.assertEqual(loc("#pageTextValue").input_value(), "问：题号039？")
        self.assertFalse((self.root / "output").exists())

    def test_incomplete_check_data_from_the_text_layer_does_not_replace_or_poison_page_state(self):
        from test_pdf_recovery import QA, synthetic_pdf

        page, loc = self.page, self.page.locator
        loc("#fileInput").set_input_files({"name": "原文.pdf", "mimeType": "application/pdf",
                                          "buffer": synthetic_pdf([QA] * 3)})
        loc("#fileList .page-text-open").click()
        field, status = loc("#pageTextValue"), loc("#pageTextStatus")
        field.fill("问：手写？答：保留")
        bad = dict(notes=1, cards=0, warnings=[], issues={})
        page.route("**/pdf/page-text", lambda r: fulfill_page_json(r, {"text": "新稿", "check": bad}), times=1)
        loc("#loadPageText").click()
        status.filter(has_text="检查结果不完整").wait_for()
        self.assertEqual(field.input_value(), "问：手写？答：保留")
        loc("#reviewPages summary").click()
        loc("#reviewRange").fill("1-3")
        loc("#setReviewRange").click()
        run = loc("#batchPageText")
        rows = [{"page": 2, "text": "Q: B? A: Two", "check": dict(notes=1, cards=1, warnings=[], issues={})},
                {"page": 3, "text": "损坏", "check": {"notes": 1, "cards": 1, "issues": {}}}, {"done": True}]
        page.route("**/pdf/page-texts", lambda r: fulfill_pages(r, rows), times=1)
        run.filter(has_text="2 页").click()
        status.filter(has_text="载入中断").wait_for()
        run.filter(has_text="1 页").click()
        status.filter(has_text="已填入 1 页").wait_for()
        for number, value in (("1", "问：手写？答：保留"), ("2", "Q: B? A: Two"), ("3", "Rome")):
            loc("#pageTextList").select_option(number)
            self.assertIn(value, field.input_value())

    def test_grouped_checks_and_export_count_the_normalized_text_without_rewriting_the_draft(self):
        from core.page_draft import write_draft
        from test_pdf_recovery import SCAN, synthetic_pdf

        page = self.page
        loc = page.locator
        pdf, draft = self.root / "练习.pdf", self.root / "补录.json"
        pdf.write_bytes(synthetic_pdf([SCAN] * 8))
        rows = [{"page": n, "text": "\ufeff" + f"问：第{n}题𠀀？答：café".ljust(12500, "　").replace("é", "e\x02\u0301")}
                for n in range(1, 9)]
        write_draft(pdf, draft, rows)
        loc("#fileInput").set_input_files(pdf)
        loc("#fileList .page-text-open").click()
        loc("#pageTextFile").set_input_files(draft)
        loc("#pageTextStatus").filter(has_text="已读取").wait_for()
        self.assertIn("12500 字符", loc("#checkPageText").inner_text())
        with page.expect_response("**/pdf/check-texts") as result:
            loc("#checkPendingPages").click()
        self.assertEqual(len(result.value.json()["checks"]), 8)
        loc("#pageTextStatus").filter(has_text="本次检查 8 页").wait_for()
        self.assertEqual(loc("#pageTextValue").input_value(), rows[0]["text"])
        loc("#applyPageText").click()
        with page.expect_response("**/upload") as result:
            loc("#generateBtn").click()
        self.assertEqual(result.value.json()["stats"]["notes_generated"], 8)

    def test_other_page_ranges_and_valid_but_changed_check_totals_are_not_applied(self):
        from test_pdf_recovery import SCAN, synthetic_pdf

        page, loc = self.page, self.page.locator
        loc("#fileInput").set_input_files(dict(name="校对.pdf", mimeType="application/pdf",
                                               buffer=synthetic_pdf([SCAN] * 8)))
        loc("#fileList .page-text-open").click()
        for i in range(1, 9):
            loc("#pageTextNumber").fill(str(i))
            loc("#pageTextValue").fill(f"问：第{i}题？答：保留")
        loc("#reviewPages summary").click()
        status = loc("#pageTextStatus")
        targets = loc("#pageTextTargets option")
        before = targets.all_text_contents()

        def damage(route):
            response = route.fetch()
            data = response.json()
            if "checks" in data:
                data["checks"][1].update(notes=0, cards=0)
            else:
                data["total"] += 1
            route.fulfill(response=response, body=json.dumps(data).encode())

        loc("#reviewRange").fill("1-8")
        page.route("**/pdf/selected-pages", damage, times=1)
        loc("#setReviewRange").click()
        status.filter(has_text="原列表已保留").wait_for()
        self.assertEqual(targets.all_text_contents(), before)
        loc("#setReviewRange").click()
        page.route("**/pdf/check-texts", damage, times=1)
        check = loc("#checkPendingPages").filter(has_text="剩余补录 8 页")
        check.click()
        status.filter(has_text="第 1 页检查失败").wait_for()
        check.click()
        status.filter(has_text="本次检查 8 页，其中 0 页待校对").wait_for()
        self.assertEqual(loc("#pageTextValue").input_value(), "问：第1题？答：保留")

    def test_grouped_transcript_check_recovers_from_a_short_response_and_keeps_unselected_text_local(self):
        from core.page_draft import write_draft
        from test_pdf_recovery import SCAN, synthetic_pdf

        page = self.page
        loc = page.locator
        pdf, draft = self.root / "讲义.pdf", self.root / "补录.json"
        pdf.write_bytes(synthetic_pdf([SCAN] * 74))
        write_draft(pdf, draft, [{"page": i, "text": f"问：题号{i:03}？" + ("" if i == 70 else "答：完整")}
                                 for i in range(1, 75)])
        loc("#fileInput").set_input_files(pdf)
        loc("#fileList .page-text-open").click()
        loc("#pageTextFile").set_input_files(draft)
        loc("#pageTextStatus").filter(has_text="已读取").wait_for()
        loc("#reviewPages summary").click()
        loc("#reviewRange").fill("2-73")
        loc("#setReviewRange").click()
        submitted = []

        def interrupt(route):
            submitted.append(route.request.post_data_buffer)
            if len(submitted) == 2:
                fulfill_page_json(route, {"checks": [{"issues": {}, "warnings": []}]})
            else:
                route.continue_()

        page.route("**/pdf/check-texts", interrupt)
        run = loc("#checkPendingPages")
        run.filter(has_text="剩余补录 72 页").click()
        loc("#pageTextStatus").filter(has_text="第 34 页检查失败").wait_for()
        run.filter(has_text="剩余补录 40 页").click()
        loc("#pageTextStatus").filter(has_text="本次检查 40 页，其中 1 页待校对").wait_for()
        self.assertEqual(len(submitted), 4)
        for body, (first, last) in zip(submitted, [(2, 33), (34, 65), (34, 65), (66, 73)]):
            self.assertNotIn(b"%PDF", body)
            self.assertEqual(re.findall(r"题号(\d{3})", body.decode()), [f"{i:03}" for i in range(first, last + 1)])
        loc("#pageProblems").select_option("70")
        self.assertEqual(loc("#pageTextValue").input_value(), "问：题号070？")
        loc("#resetReviewRange").click()
        run.filter(has_text="剩余补录 2 页").wait_for()
        self.assertFalse((self.root / "output").exists())

    def test_batch_problem_list_keeps_failed_and_edited_pages_until_they_pass_recheck(self):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 520})
        loc = page.locator
        pdf = Path(__file__).resolve().parents[1] / "examples" / "demo_ai_textbook.pdf"
        loc("#fileInput").set_input_files(pdf)
        loc("#fileList .page-text-open").click()
        loc("#reviewPages summary").click()
        loc("#reviewRange").fill("2-5")
        loc("#setReviewRange").click()
        loc("#pageTextStatus").filter(has_text="已列出 4 页").wait_for()
        problems = loc("#pageProblems")
        rows = [{"page": 2, "text": "问：已完成？答：正确"}, {"page": 3, "text": "问：缺答？\n答 · 北京"},
                {"page": 4, "error": "无法读取"}, {"page": 5, "text": "Page 5"}]
        with patch("web.app.ocr.languages", return_value=["zh-Hans-CN"]), \
                patch("web.app.ocr.recognize_pages", return_value=rows):
            loc("#loadOcr").click()
            loc("#batchOcr").click()
            loc("#pageTextStatus").filter(has_text="已填入 3 页，其中 2 页待校对").wait_for()
        self.assertEqual(problems.locator("option").all_text_contents(),
                         ["待处理 3 页", "第 3 页 · 待校对", "第 4 页 · 待重试", "第 5 页 · 待校对"])
        problems.select_option("3")
        loc("#fixAnswerMark").click()
        loc("#pageCheckSummary").filter(has_text="1 条笔记").wait_for()
        self.assertNotIn("第 3 页", problems.inner_text())
        for number in ("4", "5"):
            problems.select_option(number)
            loc("#pageTextValue").fill(f"问：手录{number}？答：已确认")
            self.assertIn("第 " + number + " 页 · 待复查", problems.inner_text())
            loc("#checkPageText").click()
            loc("#pageCheckSummary").filter(has_text="1 条笔记").wait_for()
        self.assertTrue(problems.is_hidden())
        self.assertTrue(loc("#batchOcr").is_hidden())
        self.assertEqual(loc("#pageTextList option").count(), 5)

    def test_other_batch_or_changed_digit_in_one_streamed_page_retries_only_unverified_pages(self):
        from test_pdf_recovery import QA, synthetic_pdf

        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 568})
        values = ["4.7 mA", "2.5 mA", "7.8 mA"]
        pdf = synthetic_pdf([QA.replace(b"Capital of Italy? A: Rome", b"Current? A: " + s.encode()) for s in values])
        loc("#fileInput").set_input_files(dict(name="读数.pdf", mimeType="application/pdf", buffer=pdf))
        loc("#fileList .page-text-open").click()
        loc("#reviewPages summary").click()
        loc("#reviewRange").fill("1-3")
        loc("#setReviewRange").click()
        run, status = loc("#batchPageText"), loc("#pageTextStatus")
        requests, saved = [], []

        def intercept(route):
            requests.append(route.request.post_data_buffer)
            response = route.fetch()
            rows = response.body().splitlines(keepends=True)
            if len(requests) == 1:
                self.assertIn(b"2.5 mA", rows[1])
                saved.append(rows[1])
                rows[1] = rows[1].replace(b"2.5 mA", b"9.5 mA")
            elif len(requests) == 2:
                # 同页码、同正文、摘要正确，仍不属于此次重试。
                self.assertNotEqual(rows[0], saved[0])
                rows[0] = saved[0]
            route.fulfill(response=response, body=b"".join(rows))

        page.route("**/pdf/page-texts", intercept)
        for n in (3, 2):
            run.filter(has_text=f"{n} 页").click()
            status.filter(has_text="载入中断").wait_for()
            self.assertEqual(loc("#pageTextList option").count(), 2)
            self.assertEqual(loc("#pageTextValue").input_value(), "Q: Current? A: 4.7 mA")
        run.filter(has_text="2 页").click()
        status.filter(has_text="已填入 2 页").wait_for()
        self.assertEqual(len(requests), 3)
        for body in requests[1:]:
            self.assertRegex(body, rb'name="pages"\r\n\r\n2[-,]3\r\n')
        for i, value in enumerate(values, 1):
            loc("#pageTextList").select_option(str(i))
            self.assertEqual(loc("#pageTextValue").input_value(), "Q: Current? A: " + value)
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_invalid_utf8_retries_from_the_corrupt_page_even_in_a_shared_network_chunk(self):
        from test_pdf_recovery import QA, synthetic_pdf

        page, loc = self.page, self.page.locator
        loc("#fileInput").set_input_files({"name": "跨块.pdf", "mimeType": "application/pdf",
                                          "buffer": synthetic_pdf([QA] * 3)})
        loc("#fileList .page-text-open").click()
        run, status, field = loc("#batchPageText"), loc("#pageTextStatus"), loc("#pageTextValue")
        broken = b'{"text":"Q: Test? A: A\xffB"}'
        page.route("**/pdf/page-text", lambda r: fulfill_page_json(r, broken), times=1)
        loc("#loadPageText").click()
        status.filter(has_text="无法读取原页文字").wait_for()
        self.assertEqual(field.input_value(), "")
        loc("#reviewPages summary").click()
        loc("#reviewRange").fill("1-3")
        loc("#setReviewRange").click()
        first = "问：完整？答：跨块𠀀"
        def broken_stream(route):
            key = route.request.headers["x-anki-page-batch"]
            complete = page_record(key, {"page": 1, "text": first})
            # 若误用宽松解码，替换字符仍能通过摘要核对。必须在第 2 页解码时停止。
            damaged = page_record(key, {"page": 2, "text": "Q: Test? A: A�B"}).replace("�".encode(), b"\xff")
            rest = page_record(key, {"page": 3, "text": "Later"}) + page_record(key, {"done": True})
            route.fulfill(content_type="application/x-ndjson", body=complete + damaged + rest)

        page.route("**/pdf/page-texts", broken_stream, times=1)
        offset = page_record("0" * 32, {"page": 1, "text": first}).index("𠀀".encode()) + 2
        page.evaluate("""offset => {
            const fetch = window.fetch;
            window.fetch = async (path, options) => {
                if (path !== '/pdf/page-texts') return fetch(path, options);
                window.fetch = fetch;
                const bytes = new Uint8Array(await (await fetch(path, options)).arrayBuffer());
                return new Response(new ReadableStream({start(controller) {
                    controller.enqueue(bytes.slice(0, offset));
                    controller.enqueue(bytes.slice(offset));
                    controller.close();
                }}));
            };
        }""", offset)
        run.filter(has_text="3 页").click()
        status.filter(has_text="载入中断").wait_for()
        self.assertEqual(field.input_value(), first)
        run.filter(has_text="2 页").click()
        status.filter(has_text="已填入 2 页").wait_for()
        for n, value in (("1", first), ("2", "Rome"), ("3", "Rome")):
            loc("#pageTextList").select_option(n)
            self.assertIn(value, field.input_value())

    def test_fast_page_stream_groups_list_repaints_and_flushes_on_stop_and_completion(self):
        from test_pdf_recovery import QA, synthetic_pdf

        page = self.page
        loc = page.locator
        pdf = synthetic_pdf([QA] * 40)
        loc("#fileInput").set_input_files({"name": "连续页.pdf", "mimeType": "application/pdf", "buffer": pdf})
        loc("#fileList .page-text-open").click()
        loc("#reviewPages summary").click()
        loc("#reviewRange").fill("1-40")
        loc("#setReviewRange").click()
        run, status = loc("#batchPageText"), loc("#pageTextStatus")
        run.filter(has_text="40 页").wait_for()
        # 一次返回多行，在第 20 行入队后立即停止。无需等待下次定时刷新。
        page.evaluate("""() => {
            window.listChanges = 0;
            new MutationObserver(records => window.listChanges += records.length)
                .observe(document.querySelector('#pageTextList option'), {childList: true});
            const status = document.querySelector('#pageTextStatus');
            const stop = new MutationObserver(() => {
                if (!status.textContent.includes('已处理 20 / 40')) return;
                stop.disconnect();
                document.querySelector('#stopOcr').click();
            });
            stop.observe(status, {childList: true});
        }""")
        rows = [dict(page=i, text=f"Q: {i}? A: Answer") for i in range(1, 41)]
        page.route("**/pdf/page-texts", lambda r: fulfill_pages(r, rows + [{"done": True}]), times=1)
        run.click()
        status.filter(has_text="已保留 20 页补录").wait_for()
        self.assertEqual(loc("#pageTextList option").count(), 21)
        self.assertLess(page.evaluate("window.listChanges"), 20)
        self.assertIn("20 页", run.inner_text())
        run.click()
        status.filter(has_text="已填入 20 页").wait_for()
        self.assertEqual(loc("#pageTextList option").count(), 41)
        loc("#pageTextList").select_option("20")
        self.assertEqual(loc("#pageTextValue").input_value(), "Q: 20? A: Answer")
        loc("#pageTextList").select_option("40")
        self.assertIn("Italy", loc("#pageTextValue").input_value())

    def test_restore_materials_preserves_unfinished_review_only_for_the_same_pdf_and_transcript(self):
        import hashlib
        from test_pdf_recovery import SCAN, synthetic_pdf

        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 568})
        pdf = synthetic_pdf([SCAN] * 5)
        draft = dict(format="anki-card-generator/pdf-text-v1", pdf_sha256=hashlib.sha256(pdf).hexdigest(),
                     pages=[dict(page=1, text="问：第一页？答：原稿")], review_pages=[1, 3, 5],
                     review_rotations=[[3, 90], [5, 270]])
        loc("#fileInput").set_input_files({"name": "中断.pdf", "mimeType": "application/pdf", "buffer": pdf})
        loc("#pageRange").fill("1")
        button = loc("#fileList .page-text-open")
        button.click()
        loc("#pageTextFile").set_input_files({"name": "中断.json", "mimeType": "application/json",
                                              "buffer": json.dumps(draft).encode()})
        loc("#pageTextStatus").filter(has_text="还有 2 页待补").wait_for()
        loc("#applyPageText").click()
        loc("#generateBtn").click()
        loc("#openEditor").click()
        loc("#noteBack").fill("已改")
        loc("#saveNotes").click()
        loc("#editor").wait_for(state="hidden")
        loc("#pageRange").fill("1-3")
        loc("#restoreMaterials").click()
        self.assertEqual(loc("#pageRange").input_value(), "1")
        self.assertIn("上批待补 2 页", button.inner_text())
        button.click()
        self.assertEqual(loc("#pageTextNumber").input_value(), "3")
        self.assertEqual(loc("#pageRotation").input_value(), "90")
        with page.expect_download() as backup:
            loc("#exportPageText").click()
        saved = json.loads(backup.value.path().read_bytes())
        for field in ("pages", "review_pages", "review_rotations"):
            self.assertEqual(saved[field], draft[field])
        loc("#pageTextTargets").select_option("5")
        self.assertEqual(loc("#pageRotation").input_value(), "270")
        loc("#pageTextValue").fill("问：第五页？答：新稿")
        loc("#applyPageText").click()
        self.assertIn("上批待补 1 页", button.inner_text())
        loc("#restoreMaterials").click()
        loc("#pageLossImpact").filter(has_text="第 5 页").wait_for()
        loc("#discardPageTexts").click()
        self.assertNotIn("上批待补", button.inner_text())
        button.click()
        self.assertEqual(loc("#reviewRange").input_value(), "")
        self.assertEqual(loc("#pageTextValue").input_value(), draft["pages"][0]["text"])

    def test_transcript_backup_restores_unfinished_range_after_reload_without_changing_export_pages(self):
        from core.page_draft import read_draft
        from test_pdf_recovery import QA, SCAN, synthetic_pdf

        page = self.page
        loc = page.locator
        pdf = self.root / "讲义.pdf"
        pdf.write_bytes(synthetic_pdf([QA, QA, SCAN, QA, QA, QA]))
        loc("#fileInput").set_input_files(pdf)
        loc(".page-text-open").click()
        loc("#reviewPages summary").click()
        loc("#reviewRange").fill("6,2-4")
        loc("#setReviewRange").click()
        for number, angle in (("3", "90"), ("4", "270")):
            loc("#pageTextTargets").select_option(number)
            loc("#pageRotation").select_option(angle)
        loc("#batchPageText").click()
        loc("#pageTextStatus").filter(has_text="未载入第 3 页").wait_for()
        draft = self.root / "中断.json"
        with page.expect_download() as backup:
            loc("#exportPageText").click()
        backup.value.save_as(draft)
        self.assertEqual(json.loads(draft.read_bytes())["review_pages"], [2, 3, 4, 6])
        self.assertEqual(json.loads(draft.read_bytes())["review_rotations"], [[3, 90]])
        self.assertEqual(json.loads(draft.read_bytes())["page_rotations"], [[4, 270]])
        self.assertEqual(json.loads(draft.read_bytes())["review_settings"], {"columns": 1})
        self.assertEqual([row["page"] for row in read_draft(pdf, draft)], [2, 4, 6])
        page.reload()
        loc("#fileInput").set_input_files(pdf)
        loc("#pageRange").fill("1-4")
        loc(".page-text-open").click()
        loc("#pageTextFile").set_input_files(draft)
        loc("#pageTextStatus").filter(has_text="还有 1 页待补").wait_for()
        self.assertEqual(loc("#reviewRange").input_value(), "2-4,6")
        self.assertEqual(loc("#pageTextNumber").input_value(), "3")
        self.assertIn("批量载入原文 1 页", loc("#batchPageText").inner_text())
        self.assertEqual(loc("#pageRotation").input_value(), "90")
        loc("#pageTextTargets").select_option("4")
        self.assertEqual(loc("#pageRotation").input_value(), "270")
        loc("#pageTextTargets").select_option("3")
        loc("#pageTextValue").fill("问：手动补题？答：补充")
        with page.expect_download() as complete:
            loc("#exportPageText").click()
        self.assertNotIn("review_pages", json.loads(complete.value.path().read_bytes()))
        self.assertNotIn("review_rotations", json.loads(complete.value.path().read_bytes()))
        self.assertEqual(json.loads(complete.value.path().read_bytes())["page_rotations"], [[3, 90], [4, 270]])
        self.assertNotIn("review_settings", json.loads(complete.value.path().read_bytes()))
        loc("#applyPageText").click()
        self.assertEqual(loc("#pageRange").input_value(), "1-4")
        self.assertEqual(loc(".page-text-open").inner_text(), "已补录 4 页")

    def test_interrupted_ocr_draft_restores_language_size_columns_and_join_for_unfilled_pages_only(self):
        from core.page_draft import read_draft
        from test_pdf_recovery import SCAN, synthetic_pdf

        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 550})
        pdf, draft = self.root / "词表.pdf", self.root / "待补.json"
        pdf.write_bytes(synthetic_pdf([SCAN] * 3))
        calls = []

        def recognize(path, spec, language, **options):
            calls.append((spec, language, options))
            if len(calls) == 1:
                yield {"page": 1, "text": "Q: word? A: letter"}
                yield {"page": 2, "error": "第 2 页失败原因"}
                yield {"page": 3, "error": "第 3 页失败原因"}
            else:
                yield {"page": 2, "text": "Q: room? A: place"}
                yield {"page": 3, "text": "Q: bird? A: animal"}

        with patch("web.app.ocr.languages", return_value=["zh-Hans-CN", "en-US"]) as langs, \
                patch("web.app.ocr.recognize_pages", recognize):
            loc("#fileInput").set_input_files(pdf)
            loc(".page-text-open").click()
            loc("#reviewPages summary").click()
            loc("#reviewRange").fill("1-3")
            loc("#setReviewRange").click()
            loc("#pageTextTargets").select_option("2")
            loc("#pageRotation").select_option("90")
            loc("#loadOcr").click()
            loc("#ocrLanguage").select_option("en-US")
            loc("#ocrSize").select_option("900")
            loc("#ocrColumns").select_option("2")
            loc("#ocrJoinLines").check()
            loc("#batchOcr").click()
            loc("#pageTextStatus").filter(has_text="未识别第 2、3 页").wait_for()
            with page.expect_download() as backup:
                loc("#exportPageText").click()
            backup.value.save_as(draft)
            data = json.loads(draft.read_bytes())
            self.assertEqual(data["review_settings"], dict(language="en-US", max_edge=900, columns=2, join_lines=True))
            self.assertNotIn("失败原因", str(data))
            self.assertEqual([r["page"] for r in read_draft(pdf, draft)], [1])
            page.reload()
            loc("#fileInput").set_input_files(pdf)
            loc(".page-text-open").click()
            loc("#pageTextFile").set_input_files(draft)
            loc("#pageTextStatus").filter(has_text="还有 2 页待补").wait_for()
            self.assertEqual((langs.call_count, len(calls)), (1, 1))
            self.assertEqual(loc("#pageRotation").input_value(), "90")
            loc("#loadOcr").click()
            loc("#pageTextStatus").filter(has_text="已恢复上批语言 en-US").wait_for()
            self.assertEqual(loc("#ocrLanguage").input_value(), "en-US")
            self.assertEqual(loc("#ocrSize").input_value(), "900")
            self.assertEqual(loc("#ocrColumns").input_value(), "2")
            self.assertTrue(loc("#ocrJoinLines").is_checked())
            loc("#batchOcr").click()
            loc("#pageTextStatus").filter(has_text="已填入 2 页").wait_for()
            settings = dict(page_rotations={2: 90}, max_edge=900, columns=2, join_lines=True)
            self.assertEqual(calls, [("1,2,3", "en-US", settings), ("2,3", "en-US", settings)])
            with page.expect_download() as complete:
                loc("#exportPageText").click()
            data = json.loads(complete.value.path().read_bytes())
            self.assertNotIn("review_settings", data)
            self.assertEqual(len(data["pages"]), 3)
            self.assertEqual(data["pages"][0]["text"], "Q: word? A: letter")
            self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_draft_settings_require_valid_consistent_parts_and_never_run_with_a_missing_language(self):
        from core.page_draft import FORMAT, pdf_digest
        from test_pdf_recovery import SCAN, synthetic_pdf

        pdf = self.root / "校对.pdf"
        pdf.write_bytes(synthetic_pdf([SCAN] * 3))
        loc = self.page.locator
        loc("#fileInput").set_input_files(pdf)
        valid = dict(language="en-US", max_edge=900, columns=2, join_lines=True)

        def part(n, settings):
            data = dict(format=FORMAT, pdf_sha256=pdf_digest(pdf), review_pages=[1, 2, 3],
                        pages=[dict(page=n, text=f"原文{n}")])
            if settings is not None:
                data["review_settings"] = settings
            return dict(name=f"{n}.json", mimeType="application/json", buffer=json.dumps(data).encode())

        invalid = (dict(valid, columns=3), dict(valid, join_lines="true"),
                   dict(valid, language="en-US|900|1|false"), dict(valid, max_edge=0))
        for a, b in [(valid, None), (valid, dict(valid, max_edge=3000))] + [(bad, bad) for bad in invalid]:
            with self.subTest(first=a, second=b):
                loc(".page-text-open").click()
                loc("#pageTextFile").set_input_files([part(1, a), part(2, b)])
                loc("#pageTextStatus").filter(has_text="稿内设置无效或各份不一致").wait_for()
                self.assertEqual(loc("#ocrColumns").input_value(), "1")
                self.assertEqual(loc("#pageTextNumber").input_value(), "3")
                loc("#pageTextTargets").select_option("2")
                self.assertEqual(loc("#pageTextValue").input_value(), "原文2")
                loc("#cancelPageText").click()
        with patch("web.app.ocr.languages", return_value=["zh-Hans-CN"]):
            loc(".page-text-open").click()
            loc("#pageTextFile").set_input_files([part(1, valid), part(2, valid)])
            loc("#pageTextStatus").filter(has_text="还有 1 页待补").wait_for()
            loc("#loadOcr").click()
            loc("#pageTextStatus").filter(has_text="本机没有上批语言 en-US").wait_for()
            self.assertEqual(loc("#ocrLanguage").input_value(), "")
            self.assertTrue(loc("#readOcr").is_disabled())
            self.assertTrue(loc("#batchOcr").is_disabled())
            self.assertTrue(loc("#batchPageText").is_enabled())
            loc("#ocrLanguage").select_option("zh-Hans-CN")
            self.assertTrue(loc("#batchOcr").is_enabled())
            loc("#cancelPageText").click()
        loc(".page-text-open").click()
        loc("#ocrSize").select_option("1600")
        loc("#pageTextFile").set_input_files(part(1, valid))
        loc("#pageTextStatus").filter(has_text="已保留手动选择的设置").wait_for()
        self.assertEqual(loc("#ocrSize").input_value(), "1600")
        self.assertEqual(loc("#ocrColumns").input_value(), "1")
        self.assertFalse(loc("#ocrJoinLines").is_checked())

    def test_applied_turns_stay_separate_from_directions_of_unfinished_pages(self):
        from core.page_draft import FORMAT, pdf_digest
        from test_pdf_recovery import SCAN, synthetic_pdf

        pdf = self.root / "横排.pdf"
        pdf.write_bytes(synthetic_pdf([SCAN] * 3))
        loc = self.page.locator
        loc("#fileInput").set_input_files(pdf)
        loc(".page-text-open").click()
        data = dict(format=FORMAT, pdf_sha256=pdf_digest(pdf), review_pages=[1, 2, 3],
                    review_rotations=[[1, 90], [3, 270]], pages=[dict(page=2, text="Q: Two? A: Second")])
        loc("#pageTextFile").set_input_files(
            dict(name="未完成.json", mimeType="application/json", buffer=json.dumps(data).encode()))
        loc("#pageTextStatus").filter(has_text="已恢复 2 页的旋转方向").wait_for()
        loc("#pageTextNumber").fill("1")
        loc("#pageTextValue").fill("Q: One? A: First")
        for after_apply in (False, True):
            if after_apply:
                loc("#applyPageText").click()
                loc(".page-text-open").click()
            for n, angle in enumerate(("90", "0", "270"), 1):
                loc("#pageTextNumber").fill(str(n))
                self.assertEqual(loc("#pageRotation").input_value(), angle)
        # 已填的第一页可单独调整，不能改变第三页待识别的方向。
        loc("#pageTextNumber").fill("1")
        loc("#pageRotation").select_option("0")
        loc("#applyPageText").click()
        loc(".page-text-open").click()
        loc("#pageTextNumber").fill("1")
        self.assertEqual(loc("#pageRotation").input_value(), "0")
        loc("#pageTextNumber").fill("3")
        self.assertEqual(loc("#pageRotation").input_value(), "270")
        loc("#pageTextFile").set_input_files(
            dict(name="未完成.json", mimeType="application/json", buffer=json.dumps(data).encode()))
        loc("#pageTextStatus").filter(has_text="已保留当前核对范围").wait_for()
        loc("#pageTextNumber").fill("1")
        self.assertEqual(loc("#pageRotation").input_value(), "0")

    def test_filled_page_angles_are_backed_up_without_overwriting_existing_or_manual_directions(self):
        from core.page_draft import FORMAT, pdf_digest, read_draft
        from test_pdf_recovery import SCAN, synthetic_pdf

        loc = self.page.locator
        pdf = self.root / "方向.pdf"
        pdf.write_bytes(synthetic_pdf([SCAN] * 3))
        loc("#fileInput").set_input_files(pdf)
        rows = [dict(page=n, text=f"问：第{n}页？答：原文") for n in (1, 2, 3)]
        value = dict(format=FORMAT, pdf_sha256=pdf_digest(pdf), pages=rows,
                     page_rotations=[[1, 90], [2, 180], [3, 270]])

        def load(data):
            payload = dict(name="方向.json", mimeType="application/json", buffer=json.dumps(data).encode())
            loc("#pageTextFile").set_input_files(payload)
            loc("#pageTextStatus").filter(has_text="已读取").wait_for()

        def check(n, angle):
            loc("#pageTextNumber").fill(str(n))
            self.assertEqual(loc("#pageTextValue").input_value(), rows[n - 1]["text"])
            self.assertEqual(loc("#pageRotation").input_value(), str(angle))

        for bad in ([[1, 45]], [[1, 90], [1, 180]], [[2, 90], [1, 90]], [[1, 90], [4, 270]], None):
            loc(".page-text-open").click()
            load(dict(value, page_rotations=bad))
            self.assertIn("已填页方向无效", loc("#pageTextStatus").inner_text())
            check(1, 0)
            loc("#cancelPageText").click()
        loc(".page-text-open").click()
        load(value)
        self.assertTrue(self.can_leave())
        check(1, 90)
        check(2, 180)
        loc("#pageRotation").select_option("270")
        self.assertFalse(self.can_leave())
        self.assertIn("1 页补录尚未备份", loc("#pageBackupHint").inner_text())
        loc("#applyPageText").click()
        self.assertFalse(self.can_leave())
        loc(".page-text-open").click()
        check(2, 270)
        with self.page.expect_download() as saved:
            loc("#exportPageText").click()
        backup = saved.value.path()
        self.assertEqual(read_draft(pdf, backup), rows)
        self.assertEqual(json.loads(backup.read_bytes())["page_rotations"], [[1, 90], [2, 270], [3, 270]])
        self.assertTrue(self.can_leave())

        self.page.reload()
        loc("#fileInput").set_input_files(pdf)
        loc(".page-text-open").click()
        loc("#pageTextValue").fill(rows[0]["text"])
        loc("#pageTextNumber").fill("2")
        loc("#pageRotation").select_option("90")
        loc("#pageRotation").select_option("0")
        load(value)
        check(1, 0)
        check(2, 0)
        check(3, 270)
        self.assertFalse(self.can_leave())

    def test_only_consistent_pending_rotations_resume_without_changing_manual_choices(self):
        from core.page_draft import FORMAT, pdf_digest
        from test_pdf_recovery import SCAN, synthetic_pdf

        pdf = self.root / "横排.pdf"
        pdf.write_bytes(synthetic_pdf([SCAN] * 5))
        loc = self.page.locator
        loc("#fileInput").set_input_files(pdf)

        def part(n, pairs):
            data = dict(format=FORMAT, pdf_sha256=pdf_digest(pdf), review_pages=[1, 2, 3, 4],
                        review_rotations=pairs, pages=[dict(page=n, text=f"第{n}页")])
            return dict(name=f"补录{n}.json", mimeType="application/json", buffer=json.dumps(data).encode())

        valid = [[2, 180], [4, 270]]
        for first, second in [(valid, valid), (valid, []), (valid, [[2, 90], [4, 270]])] + [
                (bad, bad) for bad in ([[2, 45]], [[1, 90]], [[5, 90]], [[2, 90], [2, 180]], ["2"], None)]:
            with self.subTest(first=first, second=second):
                loc(".page-text-open").click()
                loc("#pageTextFile").set_input_files([part(3, first), part(1, second)])
                loc("#pageTextStatus").filter(has_text="还有 2 页待补").wait_for()
                ok = first == second == valid
                self.assertIn("已恢复 2 页的旋转方向" if ok else "旋转方向无效", loc("#pageTextStatus").inner_text())
                for n, angle in valid:
                    loc("#pageTextTargets").select_option(str(n))
                    self.assertEqual(loc("#pageRotation").input_value(), str(angle) if ok else "0")
                loc("#cancelPageText").click()

        loc(".page-text-open").click()
        loc("#pageTextNumber").fill("2")
        loc("#pageRotation").select_option("90")
        loc("#pageTextFile").set_input_files(part(1, valid))
        loc("#pageTextStatus").filter(has_text="已保留手动设置的旋转方向").wait_for()
        self.assertEqual(loc("#pageRotation").input_value(), "90")

    def test_only_consistent_in_bounds_backup_ranges_resume_in_a_fresh_window(self):
        from core.page_draft import FORMAT, pdf_digest
        from test_pdf_recovery import SCAN, synthetic_pdf

        loc = self.page.locator
        pdf = self.root / "练习.pdf"
        pdf.write_bytes(synthetic_pdf([SCAN] * 4))
        loc("#fileInput").set_input_files(pdf)

        def part(n, numbers):
            data = dict(format=FORMAT, pdf_sha256=pdf_digest(pdf), review_pages=numbers,
                        pages=[dict(page=n, text=f"问：第{n}题？答：甲")])
            return dict(name=f"补录{n}.json", mimeType="application/json", buffer=json.dumps(data).encode())

        pages = [1, 2, 3, 4]
        for other in (pages, [1, 3], [1, 2, 5], [1, 2, 2], ["3"], {"1": 2}):
            loc(".page-text-open").click()
            loc("#pageTextFile").set_input_files([part(3, other), part(1, pages)])
            loc("#pageTextStatus").filter(has_text="已读取 2 页").wait_for()
            self.assertEqual(loc("#pageTextList option").count(), 3)
            self.assertEqual(loc("#reviewRange").input_value(), "1-4" if other == pages else "")
            if other != pages:
                self.assertIn("页码无效或各份不一致", loc("#pageTextStatus").inner_text())
            loc("#cancelPageText").click()
        loc(".page-text-open").click()
        loc("#reviewPages summary").click()
        loc("#reviewRange").fill("3-4")
        loc("#setReviewRange").click()
        loc("#pageTextStatus").filter(has_text="已列出").wait_for()
        loc("#pageTextFile").set_input_files(part(1, pages))
        loc("#pageTextStatus").filter(has_text="已保留当前核对范围").wait_for()
        self.assertEqual(loc("#reviewRange").input_value(), "3-4")
        self.assertEqual(loc("#pageTextTargets option").count(), 3)

    def test_applied_unfinished_native_range_follows_the_pdf_and_can_be_cleared_without_losing_pages(self):
        from test_pdf_recovery import QA, SCAN, synthetic_pdf

        page = self.page
        page.set_viewport_size({"width": 320, "height": 510})
        loc = page.locator
        loc("#fileInput").set_input_files([{"name": "讲义.pdf", "mimeType": "application/pdf",
                                             "buffer": synthetic_pdf(pages)} for pages in ([QA, QA, SCAN], [QA])])
        openers = loc("#fileList .page-text-open")
        openers.first.click()
        loc("#reviewPages summary").click()
        loc("#reviewRange").fill("2-3")
        loc("#setReviewRange").click()
        loc("#batchPageText").click()
        loc("#pageTextStatus").filter(has_text="未载入第 3 页").wait_for()
        loc("#applyPageText").click()
        page.get_by_label("上移第 2 份 讲义.pdf").click()
        self.assertEqual(openers.all_inner_texts(), ["按页补录", "已补录 1 页 · 上批待补 1 页"])
        openers.first.click()
        self.assertEqual(loc("#reviewRange").input_value(), "")
        loc("#cancelPageText").click()
        openers.last.click()
        self.assertEqual(loc("#reviewRange").input_value(), "2-3")
        self.assertEqual(loc("#pageTextNumber").input_value(), "3")
        self.assertIn("没有可提取的文字", loc("#pageTextStatus").inner_text())
        self.assertIn("待重试", loc("#pageProblems").inner_text())
        self.assertLessEqual(loc("#pageTextDialog").evaluate("d=>d.scrollWidth-d.clientWidth"), 0)
        loc("#resetReviewRange").click()
        loc("#applyPageText").click()
        self.assertEqual(openers.last.inner_text(), "已补录 1 页")
        openers.last.click()
        self.assertEqual(loc("#reviewRange").input_value(), "")
        self.assertIn("Rome", loc("#pageTextValue").input_value())

    def test_return_to_unfinished_fill_after_a_manual_detour_without_comparison(self):
        from test_pdf_recovery import QA, SCAN, synthetic_pdf

        page = self.page
        page.set_viewport_size({"width": 320, "height": 568})
        loc = page.locator
        loc("#fileInput").set_input_files({"name": "讲义.pdf", "mimeType": "application/pdf",
                                           "buffer": synthetic_pdf([QA, QA, SCAN, SCAN, QA])})
        loc("#pageRange").fill("2-4")
        loc(".page-text-open").click()
        loc("#reviewPages summary").click()

        def review(spec):
            loc("#reviewRange").fill(spec)
            loc("#setReviewRange").click()
            loc("#pageTextStatus").filter(has_text="已列出").wait_for()

        review("2-4")
        loc("#batchPageText").click()
        loc("#pageTextStatus").filter(has_text="未载入第 3、4 页").wait_for()
        text = loc("#pageTextValue")
        self.assertIn("Rome", text.input_value())
        text.fill("问：已改？答：罗马")
        review("1,5")
        text.fill("问：临时校对？答：保留")
        resume = loc("#resumeReview")
        resume.filter(has_text="回到上批补录 · 剩 2 页").click()
        self.assertEqual(loc("#reviewRange").input_value(), "2-4")
        self.assertEqual(loc("#pageTextNumber").input_value(), "3")
        self.assertTrue(resume.is_hidden())
        text.fill("问：补图？答：第三页")
        loc("#pageTextTargets").select_option("4")
        text.fill("问：续图？答：第四页")
        review("1,5")
        self.assertTrue(resume.is_hidden())
        loc("#pageTextTargets").select_option("1")
        self.assertIn("临时校对", text.input_value())
        loc("#applyPageText").click()
        self.assertEqual(loc("#pageRange").input_value(), "2-4")
        loc("#generateBtn").click()
        loc("#statNotes").filter(has_text="3").wait_for()
        self.assertIn("已改", loc("#previewCards").inner_text())
        self.assertNotIn("临时校对", loc("#previewCards").inner_text())

    def test_resume_only_unfilled_scans_after_applying_a_partial_ocr_batch(self):
        from test_pdf_recovery import SCAN, synthetic_pdf

        loc = self.page.locator
        loc("#fileInput").set_input_files({"name": "扫描.pdf", "mimeType": "application/pdf",
                                            "buffer": synthetic_pdf([SCAN] * 3)})
        requested = []

        def recognize(path, spec, language, **settings):
            requested.append((spec, settings["page_rotations"]))
            if len(requested) == 1:
                yield {"page": 1, "text": "问：第一题？答：甲"}
                yield {"page": 2, "error": "识别未完成，请核对方向"}
                return  # 后续页尚未返回即中断。
            yield {"page": 2, "text": "问：第二题？答：乙"}
            yield {"page": 3, "text": "问：第三题？答：丙"}

        with patch("web.app.ocr.languages", return_value=["zh-Hans-CN"]), \
                patch("web.app.ocr.recognize_pages", recognize):
            loc("#checkBtn").click()
            loc("#error .pdf-issue-link").click()
            loc("#pageTextTargets").select_option("2")
            loc("#pageRotation").select_option("180")
            loc("#loadOcr").click()
            loc("#batchOcr").click()
            loc("#pageTextStatus").filter(has_text="识别中断").wait_for()
            loc("#applyPageText").click()
            open_pdf = loc("#fileList .page-text-open")
            open_pdf.filter(has_text="上批待补 2 页").click()
            self.assertEqual(loc("#pageTextNumber").input_value(), "2")
            self.assertEqual(loc("#pageRotation").input_value(), "180")
            self.assertIn("核对方向", loc("#pageTextStatus").inner_text())
            self.assertEqual(requested, [("1,2,3", {2: 180})])
            loc("#batchOcr").click()
            loc("#pageTextStatus").filter(has_text="已填入 2 页").wait_for()
            self.assertEqual(requested[-1], ("2,3", {2: 180}))
            loc("#applyPageText").click()
            self.assertEqual(open_pdf.inner_text(), "已补录 3 页")
            loc("#generateBtn").click()
            loc("#statNotes").filter(has_text="3").wait_for()

    def test_apply_preserves_unresolved_ocr_comparisons_only_with_the_same_pdf_and_text(self):
        self._check_unresolved_ocr_comparisons(restore=False)

    def test_restore_preserves_ocr_comparisons_across_reordering_same_named_pdfs(self):
        self._check_unresolved_ocr_comparisons(restore=True)

    def _check_unresolved_ocr_comparisons(self, *, restore):
        from core.page_draft import read_draft, write_draft
        from test_pdf_recovery import SCAN, synthetic_pdf

        self.page.set_viewport_size({"width": 320, "height": 540})
        loc = self.page.locator
        pdf, draft = self.root / "练习.pdf", self.root / "原稿.json"
        pdf.write_bytes(synthetic_pdf([SCAN] * 3))
        rows = [dict(page=n, text=f"问：题{n}？答：手录{n}") for n in (1, 2, 3)]
        write_draft(pdf, draft, rows)
        loc("#fileInput").set_input_files([{"name": pdf.name, "mimeType": "application/pdf",
                                            "buffer": pdf.read_bytes()} for _ in range(2)])
        loc("#pageRange").fill("1|2")
        buttons = loc("#fileList .page-text-open")
        buttons.first.click()
        loc("#pageTextFile").set_input_files(draft)
        status = loc("#pageTextStatus")
        status.filter(has_text="已读取 3 页").wait_for()
        loc("#reviewPages summary").click()
        loc("#reviewRange").fill("1-3")
        loc("#setReviewRange").click()
        loc("#pageTextTargets").select_option("3")
        loc("#pageRotation").select_option("180")
        seen = []

        def recognize(path, spec, language, **settings):
            seen.append((spec, language, settings["max_edge"], settings["join_lines"], settings["page_rotations"]))
            if len(seen) == 1:
                yield dict(page=1, text="问：题1？答：暂不采用")
                yield rows[1].copy()
                yield dict(page=3, error="需要重试")
            else:
                yield dict(page=3, text="问：题3？答：新稿")

        with patch("web.app.ocr.languages", return_value=["zh-Hans-CN", "en-US"]), \
                patch("web.app.ocr.recognize_pages", recognize):
            loc("#loadOcr").click()
            loc("#ocrLanguage").select_option("en-US")
            loc("#ocrSize").select_option("1600")
            loc("#ocrJoinLines").check()
            compare, picker = loc("#compareOcr"), loc("#draftDifferences")
            compare.click()
            status.filter(has_text="未对照第 3 页").wait_for()
            loc("#applyPageText").click()
            self.assertIn("待选稿 1 页", buttons.first.inner_text())
            self.assertIn("待对照 1 页", buttons.first.inner_text())
            if restore:
                loc("#generateBtn").click()
                loc("#openEditor").click()
                loc("#noteBack").fill("卡片修订")
                loc("#saveNotes").click()
                loc("#editor").wait_for(state="hidden")
                self.page.get_by_label("上移第 2 份 练习.pdf").click()
                self.assertIn("待选稿 1 页", buttons.last.inner_text())
                loc("#restoreMaterials").click()
                self.assertIn("待选稿 1 页", buttons.first.inner_text())
                self.assertIn("待对照 1 页", buttons.first.inner_text())
            buttons.last.click()
            self.assertTrue(picker.is_hidden())
            self.assertEqual(loc("#ocrSize").input_value(), "3000")
            loc("#cancelPageText").click()
            loc("#bidirectional").check()
            buttons.first.click()
            self.assertEqual(loc("#reviewRange").input_value(), "1-3")
            picker.select_option("1")
            self.assertNotIn("1 张", loc("#candidateCheck").inner_text())
            self.page.keyboard.press("Escape")
            self.assertTrue(loc("#ocrPreview").is_hidden())
            picker.select_option("1")
            loc("#useOcr").click()
            loc("#cancelPageText").click()
            buttons.first.click()
            self.assertEqual(loc("#pageTextValue").input_value(), rows[0]["text"])
            picker.select_option("1")
            self.assertIn("暂不采用", loc("#ocrPreview").input_value())
            loc("#keepPageText").click()
            compare.filter(has_text="对照 1 页").click()
            status.filter(has_text="已对照 1 页").wait_for()
            self.assertEqual(seen, [(spec, "en-US", 1600, True, {3: 180}) for spec in ("1,2,3", "3")])
            with self.page.expect_download() as event:
                loc("#exportPageText").click()
            self.assertEqual(read_draft(pdf, event.value.path()), rows)
            picker.select_option("3")
            loc("#useOcr").click()
            loc("#applyPageText").click()
        self.assertNotIn("待选稿", buttons.first.inner_text())
        self.assertNotIn("待对照", buttons.first.inner_text())
        if restore:
            self.assertTrue(loc("#perFilePages").is_checked())
            fields = loc("#pdfPageOptions .range-groups input")
            self.assertEqual([field.input_value() for field in fields.all()], ["1", "2"])
        else:
            self.assertEqual(loc("#pageRange").input_value(), "1|2")
        self.assertLessEqual(self.page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_unfinished_page_fill_and_comparison_resume_their_own_ranges_and_settings(self):
        from core.page_draft import write_draft
        from test_pdf_recovery import SCAN, synthetic_pdf

        self.page.set_viewport_size({"width": 320, "height": 560})
        loc = self.page.locator
        pdf, draft = self.root / "扫描.pdf", self.root / "稿.json"
        pdf.write_bytes(synthetic_pdf([SCAN] * 7))
        write_draft(pdf, draft, [dict(page=n, text=f"原稿{n}") for n in (5, 6, 7)])
        loc("#fileInput").set_input_files(pdf)
        loc("#pageRange").fill("1-2")
        open_pdf = loc("#fileList .page-text-open")
        open_pdf.click()
        loc("#pageTextFile").set_input_files(draft)
        status = loc("#pageTextStatus")
        status.filter(has_text="已读取 3 页").wait_for()
        loc("#reviewPages summary").click()
        calls = []

        def recognize(path, spec, language, **options):
            calls.append((spec, language, options["max_edge"]))
            for n in map(int, spec.split(",")):
                if len(calls) < 3 and n in (3, 4, 7):
                    yield dict(page=n, error="请重试")
                else:
                    yield dict(page=n, text=f"新稿{n}")

        def show(spec):
            loc("#reviewRange").fill(spec)
            loc("#setReviewRange").click()
            status.filter(has_text="已列出").wait_for()

        with patch("web.app.ocr.languages", return_value=["zh-Hans-CN", "en-US"]), \
                patch("web.app.ocr.recognize_pages", recognize):
            show("1-4")
            loc("#loadOcr").click()
            loc("#ocrSize").select_option("1600")
            loc("#batchOcr").click()
            status.filter(has_text="未识别第 3、4 页").wait_for()
            show("5-7")
            loc("#ocrLanguage").select_option("en-US")
            loc("#ocrSize").select_option("900")
            loc("#compareOcr").click()
            status.filter(has_text="未对照第 7 页").wait_for()
            loc("#applyPageText").click()
            open_pdf.click()
            switch = loc("#resumeReview")
            self.assertEqual(loc("#reviewRange").input_value(), "1-4")
            self.assertTrue(loc("#compareOcr").is_hidden())
            switch.filter(has_text="回到上次对照 · 剩 1 页").click()
            self.assertEqual(loc("#reviewRange").input_value(), "5-7")
            with self.page.expect_download() as backup:
                loc("#exportPageText").click()
            data = json.loads(backup.value.path().read_bytes())
            self.assertEqual(data["review_pages"], [1, 2, 3, 4])
            self.assertEqual([item["text"] for item in data["pages"]], ["新稿1", "新稿2", "原稿5", "原稿6", "原稿7"])
            switch.filter(has_text="回到上批补录 · 剩 2 页").click()
            self.assertEqual(len(calls), 2)
            loc("#batchOcr").click()
            status.filter(has_text="已填入 2 页").wait_for()
            switch.click()
            loc("#compareOcr").filter(has_text="对照 1 页").click()
            status.filter(has_text="已对照 1 页").wait_for()
        self.assertEqual(calls[2:], [("3,4", "zh-Hans-CN", 1600), ("7", "en-US", 900)])
        self.assertTrue(switch.is_hidden())
        self.assertEqual(loc("#pageRange").input_value(), "1-2")
        self.assertEqual(loc("#draftDifferences option").count(), 4)

    def test_batch_ocr_comparison_keeps_text_and_retries_only_unfinished_pages(self):
        from core.page_draft import read_draft, write_draft
        from test_pdf_recovery import SCAN, synthetic_pdf

        page = self.page
        page.set_viewport_size({"width": 320, "height": 520})
        loc = page.locator
        pdf, draft = self.root / "讲义.pdf", self.root / "校对稿.json"
        pdf.write_bytes(synthetic_pdf([SCAN] * 5))
        rows = [dict(page=n, text=f"问：第{n}题？答：手录{n}") for n in (1, 3, 4, 5)]
        write_draft(pdf, draft, rows)
        loc("#fileInput").set_input_files(pdf)
        loc("#pageRange").fill("1-2")
        loc(".page-text-open").click()
        loc("#pageTextFile").set_input_files(draft)
        loc("#pageTextStatus").filter(has_text="已读取 4 页").wait_for()
        loc("#reviewPages summary").click()
        loc("#reviewRange").fill("1-4")
        loc("#setReviewRange").click()
        loc("#pageTextTargets").select_option("3")
        loc("#pageRotation").select_option("180")
        resume = threading.Event()
        calls = []

        def recognize(path, spec, language, **settings):
            calls.append((spec, language, settings["max_edge"], settings["page_rotations"]))
            if len(calls) == 1:
                yield dict(page=1, text="问：第一题？答：识别")
                resume.wait(8)
                yield dict(page=3, text="迟到的旧稿")
            elif len(calls) == 2:
                yield dict(page=3, error="没有文字")
                yield rows[2].copy()
            else:
                yield dict(page=3, text="问：第三题？答：新稿")

        with patch("web.app.ocr.languages", return_value=["zh-Hans-CN"]), \
                patch("web.app.ocr.recognize_pages", recognize):
            loc("#loadOcr").click()
            loc("#ocrSize").select_option("1600")
            compare, status = loc("#compareOcr"), loc("#pageTextStatus")
            picker = loc("#draftDifferences")
            compare.filter(has_text="对照 3 页").wait_for()
            self.assertIn("识别 1 页", loc("#batchOcr").inner_text())
            try:
                with page.expect_request("**/ocr/pages") as event:
                    compare.click()
                status.filter(has_text="已处理 1 / 3").wait_for()
                self.assertNotIn("手录".encode(), event.value.post_data_buffer)
                loc("#stopOcr").click()
            finally:
                resume.set()
            self.assertIn("对照识别稿 · 1 页不同", picker.inner_text())
            compare.filter(has_text="对照 2 页").click()
            status.filter(has_text="未对照第 3 页").wait_for()
            compare.filter(has_text="对照 1 页").click()
            status.filter(has_text="已对照 1 页").wait_for()
            self.assertEqual(calls, [(spec, "zh-Hans-CN", 1600, {3: 180}) for spec in ("1,3,4", "3,4", "3")])
            self.assertTrue(compare.is_hidden())
            self.assertEqual(picker.locator("option").evaluate_all("os=>os.map(o=>o.value)"), ["", "1", "3"])
            with page.expect_download() as saved:
                loc("#exportPageText").click()
            self.assertEqual(read_draft(pdf, saved.value.path()), rows)

            picker.select_option("1")
            loc("#keepPageText").click()
            self.assertEqual(loc("#pageTextValue").input_value(), rows[0]["text"])
            picker.select_option("3")
            self.assertIn("新稿", loc("#ocrPreview").input_value())
            self.assertIn("1 条笔记", loc("#candidateCheck").inner_text())
            loc("#useOcr").click()
            self.assertIn("新稿", loc("#pageTextValue").input_value())
            self.assertIn("尚未备份", loc("#pageBackupHint").inner_text())
            loc("#undoAnswerMark").click()
            self.assertEqual(loc("#pageTextValue").input_value(), rows[1]["text"])
            picker.select_option("3")
            loc("#keepPageText").click()
            self.assertTrue(compare.is_hidden())
            loc("#pageTextValue").fill("问：新手改？答：保留")
            self.assertIn("对照 1 页", compare.inner_text())
            loc("#ocrSize").select_option("3000")
            self.assertIn("对照 3 页", compare.inner_text())
            loc("#reviewRange").fill("1-3")
            self.assertTrue(compare.is_disabled())
            loc("#applyPageText").click()
            self.assertEqual(loc("#pageRange").input_value(), "1-2")

    def test_batch_ocr_preserves_page_results_on_cancel_and_retries_only_missing_pages(self):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 520})
        pdf = Path(__file__).resolve().parents[1] / "examples" / "demo_ai_textbook.pdf"
        page.locator("#fileInput").set_input_files(pdf)
        page.locator("#pageRange").fill("1-4")
        page.locator("#bidirectional").check()
        resume = threading.Event()
        requested = []

        def recognize(path, spec, language, *, page_rotations, max_edge, columns):
            self.assertEqual(columns, 2 if requested else 1)
            self.assertEqual(page_rotations, {})
            self.assertEqual(max_edge, 1600 if requested else 3000)
            requested.append((spec, language))
            if len(requested) == 1:
                yield {"page": 1, "text": "问：第一题？\n答：校订"}
                resume.wait(8)
                yield {"page": 3, "text": "旧的识别稿"}
            else:
                yield {"page": 3, "error": "本页没有文字"}
                yield {"page": 4, "text": "第四题{{c1::秋}}与{{c3::冬}}"}

        with patch("pdfplumber.page.Page.extract_text", return_value=""), \
                patch("web.app.ocr.languages", return_value=["zh-Hans-CN"]), \
                patch("web.app.ocr.recognize_pages", recognize):
            page.locator("#generateBtn").click()
            page.locator("#error .pdf-issue-link").click()
            field = page.locator("#pageTextValue")
            jump = page.locator("#pageTextTargets")
            status = page.locator("#pageTextStatus")
            jump.select_option("2")
            field.fill("问：手录？答：保留")
            jump.select_option("1")
            page.locator("#loadOcr").click()
            run = page.locator("#batchOcr")
            try:
                run.click()
                status.filter(has_text="已处理 1 / 3").wait_for()
                self.assertTrue(page.locator("#applyPageText").is_disabled())
                field.evaluate("e => e.scrollIntoView({block: 'center', behavior: 'instant'})")
                stop = page.locator("#stopOcr")
                self.assertIn("保留", stop.inner_text())
                bounds = stop.bounding_box()
                self.assertGreaterEqual(bounds["y"], 0)
                self.assertLessEqual(bounds["y"] + bounds["height"], 520)
                self.assertTrue(page.locator("#cancelPageText").is_hidden())
                stop.click()
                self.assertTrue(page.locator("#cancelPageText").is_enabled())
                self.assertTrue(page.locator("#applyPageText").is_visible())
            finally:
                resume.set()
            self.assertEqual(field.input_value(), "问：第一题？\n答：校订")
            page.locator("#ocrSize").select_option("1600")
            page.locator("#ocrColumns").select_option("2")
            self.assertIn("2 页", run.inner_text())
            run.click()
            status.filter(has_text="未识别第 3 页").wait_for()
            self.assertEqual(requested, [("1,3,4", "zh-Hans-CN"), ("3,4", "zh-Hans-CN")])
            jump.select_option("2")
            self.assertEqual(field.input_value(), "问：手录？答：保留")
            jump.select_option("3")
            self.assertEqual(field.input_value(), "")
            self.assertIn("本页没有文字", status.inner_text())
            field.fill("问：第三题？答：手工补录")
            self.assertTrue(run.is_hidden())
            page.locator("#applyPageText").click()
            page.locator("#generateBtn").click()
            page.locator("#result").wait_for()
            self.assertEqual(page.locator("#statCards").inner_text(), "8")
            self.assertNotIn("旧的识别稿", page.locator("#preview").inner_text())

    def test_reorder_pdfs_before_deduplication_and_limit_with_keyboard(self):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 480})
        pdf = (Path(__file__).resolve().parents[1] / "examples" / "demo_ai_textbook.pdf").read_bytes()
        page.locator("#fileInput").set_input_files([
            {"name": name, "mimeType": "application/pdf", "buffer": pdf}
            for name in ("较长的文件名用来检查手机端是否出现横向溢出.pdf", "第二份.pdf", "优先.pdf")
        ])
        self.assertTrue(page.locator("#fileList").evaluate("el => el.scrollWidth === el.clientWidth"))
        page.get_by_label("上移第 3 份 优先.pdf").press("Enter")
        self.assertEqual(page.evaluate("document.activeElement.getAttribute('aria-label')"), "上移第 2 份 优先.pdf")
        page.keyboard.press("Enter")
        self.assertTrue(page.get_by_label("上移第 1 份 优先.pdf").is_disabled())
        page.locator("#cardLimit").fill("1")
        page.locator("#outputFormat").select_option("flashcards")
        with patch("pdfplumber.page.Page.extract_text", return_value="问：同一题？答：甲\n问：第二题？答：乙"):
            page.locator("#generateBtn").click()
            page.locator("#result").wait_for()
        self.assertEqual(page.locator("#statNotes").inner_text(), "1")
        self.assertIn("优先.pdf", page.locator("#preview").inner_text())
        with page.expect_download() as download:
            page.get_by_text("下载 Flashcards JSON").click()
        path = self.root / "ordered.json"
        download.value.save_as(str(path))
        [note] = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(note["source"], "优先.pdf · 第1页")

    def test_page_groups_follow_same_named_pdfs_through_reorder_and_restore_for_both_lists(self):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 620})
        pdf = (Path(__file__).resolve().parents[1] / "examples" / "demo_ai_textbook.pdf").read_bytes()
        book = {"name": "课本.pdf", "mimeType": "application/pdf", "buffer": pdf}
        glossary = {"name": "术语.tsv", "mimeType": "text/plain", "buffer": "术语甲\t释义乙".encode()}
        page.locator("#fileInput").set_input_files([book, glossary, book])
        page.locator("#pageRange").fill("9")
        page.locator("#perFilePages").check()
        first = page.get_by_label("第 1 份 课本.pdf 页码", exact=True)
        second = page.get_by_label("第 2 份 课本.pdf 页码", exact=True)
        self.assertEqual(first.input_value(), "9")
        page.get_by_label("第 3 份 课本.pdf 页码", exact=True).fill("4")
        page.get_by_label("上移第 3 份 课本.pdf").press("Enter")
        page.keyboard.press("Enter")
        self.assertEqual([first.input_value(), second.input_value()], ["4", "9"])
        page.locator("#previousLabel").click()
        page.locator("#previousFiles").set_input_files([book, book])
        page.locator("#perPreviousPages").check()
        page.get_by_label("旧版第 1 份 课本.pdf 页码", exact=True).fill("6")
        page.get_by_label("旧版第 2 份 课本.pdf 页码", exact=True).fill("7")
        page.get_by_label("上移旧版第 2 份 课本.pdf").click()
        page.locator("#outputFormat").select_option("quizlet")
        page.locator("#outputFormat").select_option("all")

        def extract(source):
            name = Path(source.pdf.stream.name).stem.removeprefix("previous-")
            return "问：书" + name + "？答：固定值"

        with patch("pdfplumber.page.Page.extract_text", extract):
            page.locator("#generateBtn").click()
            page.locator("#result").wait_for()
            self.assertIn("与旧版匹配 2 条", page.locator("#previousSummary").inner_text())
            self.assertIn("7|6", page.locator("#previousSummary").inner_text())
            self.assertEqual(page.locator("#statPages").inner_text(), "2")
            self.assertIn("第4页", page.locator(".preview-card").nth(0).inner_text())
            self.assertIn("第9页", page.locator(".preview-card").nth(1).inner_text())
            page.locator("#openEditor").click()
            page.locator("#noteBack").fill("修改第一页组")
            page.locator("#saveNotes").click()
            page.locator("#editor").wait_for(state="hidden")
        first.fill("")
        self.assertTrue(page.locator("#matchEdits").is_visible())
        page.locator("#restoreMaterials").click()
        self.assertEqual([first.input_value(), second.input_value()], ["4", "9"])
        page.locator("#perFilePages").uncheck()
        page.locator("#pageRange").fill("3,5-7|*")
        page.locator("#addFiles").set_input_files(book)
        self.assertTrue(page.locator("#perFilePages").is_checked())
        self.assertEqual([first.input_value(), second.input_value()], ["3,5-7", ""])
        self.assertEqual(page.get_by_label("第 4 份 课本.pdf 页码", exact=True).input_value(), "")
        page.locator("#restoreMaterials").click()
        self.assertEqual([first.input_value(), second.input_value()], ["4", "9"])
        self.assertTrue(page.locator("#matchEdits").is_hidden())
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)
        page.get_by_label("移除 课本.pdf", exact=True).first.click()
        self.assertTrue(page.locator("#perFilePages").is_hidden())
        self.assertEqual(page.locator("#pageRange").input_value(), "9")
        page.locator("#restoreMaterials").click()
        self.assertEqual([first.input_value(), second.input_value()], ["4", "9"])

    def test_pasting_grouped_ranges_does_not_move_the_generate_button_on_blur(self):
        page = self.page
        pdf = Path(__file__).resolve().parents[1] / "examples" / "demo_ai_textbook.pdf"
        page.locator("#fileInput").set_input_files([pdf, pdf])
        page.locator("#pageRange").fill("9|4")
        with patch("pdfplumber.page.Page.extract_text", return_value="问：测试？答：固定值"):
            page.locator("#generateBtn").click()
            page.locator("#result").wait_for()
        self.assertEqual(page.locator("#statPages").inner_text(), "2")

    def test_changing_pdf_pages_never_replays_edits_at_shifted_indices(self):
        page = self.page
        pdf = Path(__file__).resolve().parents[1] / "examples" / "demo_ai_textbook.pdf"
        pages = page.get_by_label("PDF 页码范围", exact=True)
        self.assertTrue(pages.is_hidden())
        page.locator("#fileInput").set_input_files(str(pdf))
        pages.fill("9")
        page.locator("#cardLimit").fill("2")
        page.locator("#outputFormat").select_option("flashcards")
        page.locator("#generateBtn").click()
        page.locator("#result").wait_for()
        initial = page.locator("a.download-btn").get_attribute("href")
        pages.fill("11")
        page.locator("#restoreMaterials").click()
        self.assertEqual(pages.input_value(), "9")
        self.assertTrue(page.locator("#result").is_visible())
        self.assertEqual(page.locator("a.download-btn").get_attribute("href"), initial)
        page.locator("#openEditor").click()
        page.locator("#noteBack").fill("只属于第九页")
        page.locator("#saveNotes").click()
        page.locator("#editor").wait_for(state="hidden")
        self.assertEqual(page.locator("#statPages").inner_text(), "1")
        self.assertIn("11", page.locator("#pageLabel").inner_text())
        previous = page.locator("a.download-btn").get_attribute("href")
        pages.fill("99")
        page.locator("#generateBtn").click()
        page.locator("#error").wait_for()
        self.assertIn("PDF 页码", page.locator("#error").inner_text())
        self.assertEqual(page.locator("a.download-btn").get_attribute("href"), previous)
        page.locator("#restoreMaterials").click()
        self.assertEqual(pages.input_value(), "9")
        pages.fill("3,9")
        self.assertTrue(page.locator("#matchEdits").is_visible())
        page.locator("#cardLimit").fill("")
        page.locator("#matchEdits").click()
        page.locator("#editor").wait_for()
        self.assertEqual(page.locator("#noteBack").input_value(), "只属于第九页")
        self.assertGreater(int(page.locator("#noteIndex").input_value()), 2)
        page.locator("#cancelEdit").click()
        pages.fill("3")
        page.locator("#cardLimit").fill("2")
        page.locator("#generateBtn").click()
        page.locator("#result").get_by_text("第 1 条 · 第3页").wait_for()
        page.locator("#openEditor").click()
        page.locator("#editor").wait_for()
        self.assertNotIn("只属于第九页", page.locator("#noteBack").input_value())
        page.locator("#cancelEdit").click()
        page.locator("#fileRemove").click()
        self.assertTrue(pages.is_hidden())
        self.assertEqual(pages.input_value(), "")

    def test_search_exclude_then_edit_another_note_and_download(self):
        page = self.page
        lines = [f"问：第{i}题？答：第{i}个答案" for i in range(1, 8)]
        cloze = "双空{{c1::隐藏甲}}与{{c3::隐藏乙}}"
        lines.extend([cloze, "{{c0::不可见}}"])
        page.locator("#pasteSummary").click()
        page.locator("#sourceText").fill("\n".join(lines))
        page.locator("#outputFormat").select_option("all")
        page.locator("#generateBtn").click()
        page.locator("#nextPage").click()
        page.locator("#issuesSummary").click()
        self.assertIn("第 9 行", page.locator("#issuesDetails").inner_text())
        self.assertNotIn("不可见", page.locator("#result").inner_text())
        self.assertEqual(page.locator(".preview-card").count(), 3)
        self.assertNotIn("隐藏甲", page.locator("#preview").inner_text())
        page.locator("#questionSearch").fill("隐藏甲")
        self.assertEqual(page.locator(".preview-card").count(), 0)
        page.locator("#questionSearch").clear()

        page.get_by_label("查看与编辑第 1 条笔记").click()
        page.locator("#editor").wait_for()
        page.locator("#includeNote").uncheck()
        page.locator("#saveNotes").click()
        page.locator("#editor").wait_for(state="hidden")
        self.assertEqual(page.locator("#statNotes").inner_text(), "7")
        page.locator("#questionType").select_option("cloze")
        page.get_by_label("查看与编辑第 8 条笔记").click()
        page.locator("#editor").wait_for()
        self.assertEqual(page.locator("#noteFront").input_value(), cloze)
        page.locator("#noteFront").fill("双空{{c1::修改甲}}与{{c3::修改乙}}")
        page.locator("#saveNotes").click()
        page.locator("#editor").wait_for(state="hidden")
        self.assertEqual(page.locator(".preview-card").count(), 1)
        self.assertNotIn("修改甲", page.locator("#preview").inner_text())
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 390)
        with page.expect_download() as download:
            page.get_by_text("下载 Flashcards JSON").click()
        path = self.root / "edited.json"
        download.value.save_as(str(path))
        records = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(records[0]["front"], "第2题？")
        self.assertEqual(records[-1]["back"], "双空修改甲与修改乙")

    def test_repair_a_swapped_source_from_draft_then_review_and_revise_the_confirmed_note(self):
        page, loc = self.page, self.page.locator
        old = "地区 {{c2::亚洲}} 和 {{c5::台北}}"
        new = "地区 {{c2::台北}} 和 {{c5::亚洲}}"
        backup = self.root / "纠正.json"

        def open_conflict():
            loc("#pasteSummary").click()
            loc("#sourceText").fill(new)
            loc("#previousLabel").click()
            loc("#previousFiles").set_input_files({
                "name": "旧.txt", "mimeType": "text/plain", "buffer": old.encode()})
            loc("#updateClozeAnswers").check()
            loc("#checkBtn").click()
            loc("#editBeforeExport").click()
            loc("#editorError").filter(has_text="复习记录").wait_for()

        open_conflict()
        loc("#noteFront").fill(old)
        loc("#tryNote").click()
        loc("#editorError").filter(has_text="应用后再试看").wait_for()
        loc("#draftTools summary").click()
        with page.expect_download() as item:
            loc("#exportDraft").click()
        item.value.save_as(backup)
        page.reload()
        open_conflict()
        loc("#draftTools summary").click()
        loc("#draftFile").set_input_files(backup)
        loc("#draftStatus").filter(has_text="已恢复 1 条修改").wait_for()
        self.assertEqual(loc("#noteFront").input_value(), old)
        with page.expect_response("**/upload") as response:
            loc("#saveNotes").click()
        result = response.value.json()["stats"]
        self.assertEqual((result["previous_matches"], result["matched_changes"]), (1, 0))
        loc("#openEditor").click()
        loc("#tryNote").click()
        loc("#reviewQuestion").filter(has_text="地区 [...] 和 台北").wait_for()
        loc("#closeReview").click()
        loc("#noteFront").fill(new)
        loc("#saveNotes").click()
        loc("#editorError").filter(has_text="复习记录").wait_for()
        loc("#noteFront").fill(old.replace("台北", "台中"))
        with page.expect_response("**/upload") as response:
            loc("#saveNotes").click()
        result = response.value.json()["stats"]
        self.assertEqual((result["previous_matches"], result["matched_changes"]), (1, 1))

    def test_correct_swapped_input_and_update_against_explicit_old_text_after_draft_restore(self):
        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 568})
        source = "电荷 {{c2::20nC}} 和 {{c7::10nC}}"
        prior = "电荷 {{c2::10 nC}} 和 {{c7::20 nC}}"
        fixed = "电荷 {{c2::10nC}} 和 {{c7::21nC}}"
        backup = self.root / "仅保存修改.json"

        def open_conflict():
            loc("#pasteSummary").click()
            loc("#sourceText").fill(source)
            loc("#previousLabel").click()
            loc("#previousFiles").set_input_files(dict(name="旧稿.txt", mimeType="text/plain", buffer=prior.encode()))
            loc("#updateClozeAnswers").check()
            loc("#checkBtn").click()
            loc("#editBeforeExport").click()
            loc("#editorError").filter(has_text="复习记录").wait_for()
            self.assertIn("可同时订正", loc("#oldAnswerSource").inner_text())
            self.assertIn(prior, loc("#oldAnswer").inner_text())

        open_conflict()
        loc("#noteFront").fill(fixed)
        loc("#tryNote").click()
        loc("#editorError").filter(has_text="应用后再试看").wait_for()
        self.assertNotIn("完整改回旧版", loc("#editorError").inner_text())
        loc("#draftTools summary").click()
        with page.expect_download() as item:
            loc("#exportDraft").click()
        item.value.save_as(backup)
        for secret in ("10 nC", "20 nC", "explicit_cloze"):
            self.assertNotIn(secret, backup.read_text(encoding="utf8"))
        page.reload()
        open_conflict()
        loc("#draftTools summary").click()
        loc("#draftFile").set_input_files(backup)
        loc("#draftStatus").filter(has_text="已恢复 1 条修改").wait_for()
        self.assertEqual(loc("#noteFront").input_value(), fixed)
        with page.expect_response("**/upload") as applied:
            loc("#saveNotes").click()
        result = applied.value.json()
        self.assertEqual(result["stats"]["answers_revised"], 1)
        self.assertEqual(result["stats"]["cards_generated"], 2)
        self.assertNotIn("21nC", str(result))
        loc("#openEditor").click()
        loc("#tryNote").click()
        loc("#reviewQuestion").filter(has_text="21nC").wait_for()
        self.assertNotIn("10nC", loc("#reviewQuestion").inner_text())
        loc("#closeReview").click()
        loc("#noteFront").fill("电荷 {{c2::21nC}} 和 {{c7::10nC}}")
        loc("#saveNotes").click()
        loc("#editorError").filter(has_text="复习记录").wait_for()
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_reopen_swapped_source_against_a_package_after_one_more_answer_revision(self):
        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 568})
        source = "两地 {{c2::台北}} 和 {{c5::亚洲}}"
        latest = "两地 {{c2::亚洲}} 和 {{c5::台中}}"
        loc("#pasteSummary").click()
        loc("#sourceText").fill(latest)
        loc("#generateBtn").click()
        package = self.root / "最新.apkg"
        with page.expect_download() as item:
            loc("#downloadButtons a").first.click()
        item.value.save_as(package)
        page.reload()
        loc("#pasteSummary").click()
        loc("#sourceText").fill(source)
        loc("#previousLabel").click()
        loc("#previousFiles").set_input_files(package)
        loc("#updateClozeAnswers").check()
        loc("#checkBtn").click()
        loc("#editBeforeExport").click()
        loc("#noteFront").fill(latest)
        loc("#tryNote").click()
        loc("#editorError").filter(has_text="应用后再试看").wait_for()
        loc("#noteBack").fill("未经核实")
        loc("#saveNotes").click()
        loc("#editorError").filter(has_text="复习记录").wait_for()
        loc("#noteBack").clear()
        with page.expect_response("**/upload") as response:
            loc("#saveNotes").click()
        result = response.value.json()["stats"]
        self.assertEqual((result["previous_matches"], result["matched_changes"]), (1, 0))
        loc("#openEditor").click()
        loc("#tryNote").click()
        loc("#reviewQuestion").filter(has_text="两地 [...] 和 台中").wait_for()
        loc("#closeReview").click()
        loc("#noteFront").fill(source)
        loc("#saveNotes").click()
        loc("#editorError").filter(has_text="复习记录").wait_for()
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_swapped_cloze_input_opens_on_the_conflict_before_first_export(self):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 568})
        loc = page.locator
        old = "地区 {{c2::亚洲}} 和 {{c5::台北}}"
        new = "地区 {{c2::台北}} 和 {{c5::亚洲}}"
        loc("#pasteSummary").click()
        loc("#sourceText").fill("问：保留？答：是\n" + new)
        loc("#previousLabel").click()
        loc("#previousFiles").set_input_files({
            "name": "旧.txt", "mimeType": "text/plain", "buffer": old.encode()})
        loc("#updateClozeAnswers").check()
        for action in ("#checkBtn", "#generateBtn"):
            loc(action).click()
            loc("#error.show").filter(has_text="复习记录").wait_for()
            self.assertNotIn("台北", loc("#error").inner_text())
            self.assertTrue(loc("#result").is_hidden())
            self.assertTrue(loc("#editBeforeExport").is_visible())
            if action == "#checkBtn":
                loc("#updateClozeAnswers").uncheck()
                self.assertTrue(loc("#editBeforeExport").is_hidden())
                loc("#updateClozeAnswers").check()
        loc("#editBeforeExport").click()
        loc("#editorError").filter(has_text="复习记录").wait_for()
        self.assertEqual(loc("#noteIndex").input_value(), "2")
        self.assertEqual(loc("#noteFront").input_value(), new)
        loc("#materialScope").select_option(label="原稿填空换号（1 条）")
        self.assertEqual(loc("#noteIndex").input_value(), "2")
        self.assertEqual(loc("#clozeDiff dd").all_text_contents(), ["亚洲", "台北"])
        self.assertTrue(loc("#includeNote").is_checked())
        loc("#includeNote").uncheck()
        loc("#saveNotes").click()
        loc("#result.show").wait_for()
        self.assertEqual(loc(".preview-card-front").count(), 1)
        self.assertIn("保留", loc(".preview-card-front").inner_text())
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_cloze_layout_conflict_points_to_hidden_spacing_without_revealing_answers(self):
        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 568})
        old = "甲 {{c2::台\u200b北}} 乙 {{c3::新北}} 丙 {{c5::新竹}}"
        package = app.test_client().post("/upload", data=dict(text=old)).get_json()["files"]["apkg"]
        loc("#pasteSummary").click()
        loc("#sourceText").fill("问：保留？答：是\n" + old.replace("新北", "台北"))
        loc("#previousLabel").click()
        loc("#previousFiles").set_input_files(self.root / "output" / package)
        loc("#updateClozeAnswers").check()
        loc("#checkBtn").click()
        loc("#error.show").filter(has_text="c2 有不可见字符").wait_for()
        self.assertIn("c2 与 c3", loc("#error").inner_text())
        self.assertNotIn("台北", loc("#error").inner_text())
        loc("#editBeforeExport").click()
        loc("#editorError").filter(has_text="旧对照冲突").wait_for()
        self.assertEqual(loc("#noteIndex").input_value(), "2")
        self.assertIn("不可见字符", loc("#oldAnswerSource").inner_text())
        loc("#includeNote").uncheck()
        loc("#saveNotes").click()
        loc("#result.show").wait_for()
        self.assertEqual(loc(".preview-card-front").count(), 1)
        self.assertNotIn("不可见字符", loc("#result").inner_text())
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_cloze_revision_is_independent_rechecked_after_edits_and_only_revealed_on_request(self):
        page = self.page
        page.locator("#pasteSummary").click()
        page.locator("#sourceText").fill("车站{{c2::新站::地点}}\n问：同题？答：新答")
        page.locator("#previousLabel").click()
        page.locator("#previousFiles").set_input_files({
            "name": "旧.txt", "mimeType": "text/plain", "buffer": "车站{{c2::旧站::地点}}\n问：同题？答：原答".encode()})
        option = page.locator("#updateClozeAnswers")
        self.assertFalse(option.is_checked())
        option.check()
        self.assertFalse(page.locator("#updateAnswers").is_checked())
        page.locator("#generateBtn").click()
        summary = page.locator("#previousSummary")
        summary.filter(has_text="修订答案 1 条").wait_for()
        page.locator("#revisionOnly").check()
        self.assertEqual(page.locator(".preview-card-front").inner_text(), "车站［…］")
        for value in ("旧站", "新站", "新答", "原答"):
            self.assertNotIn(value, page.locator("#result").inner_text())
        page.locator("#openEditor").click()
        page.locator("#oldAnswer").filter(has_text="旧站").wait_for()
        page.locator("#noteFront").fill("车站{{c2::新站::新提示}}")
        self.assertTrue(page.locator("#rematchHint").is_visible())
        page.locator("#saveNotes").click()
        summary.filter(has_text="修订答案 0 条").wait_for()
        self.assertIn("与旧版匹配 0 条，另有 2 条按当前材料生成标识", summary.inner_text())
        page.locator("#clearPrevious").click()
        self.assertTrue(option.is_hidden())
        self.assertFalse(option.is_checked())

    def test_non_pdf_revision_shows_old_page_and_can_be_saved_as_a_separate_meaning(self):
        from test_pdf_recovery import synthetic_pdf

        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 580})
        pdf = synthetic_pdf([b"BT /F 16 Tf 20 420 Td (Q: bank? A: money) Tj ET"])
        old = self.root / "old.apkg"
        loc("#fileInput").set_input_files({"name": "词典.pdf", "mimeType": "application/pdf", "buffer": pdf})
        loc("#generateBtn").click()
        with page.expect_download() as item:
            loc("#downloadButtons a").first.click()
        item.value.save_as(old)
        page.reload()
        loc("#pasteSummary").click()
        loc("#sourceText").fill("Q: bank? A: river\nQ: sky? A: blue")
        loc("#previousLabel").click()
        loc("#previousFiles").set_input_files(old)
        loc("#updateAnswers").check()
        loc("#checkBtn").click()
        loc("#checkResult").filter(has_text="1 条将用文本或表格修订旧 PDF 卡片").wait_for()
        loc("#editBeforeExport").click()
        loc("#oldAnswerSource").filter(has_text="修订旧 PDF 第 1 页").wait_for()
        loc("#materialScope").select_option(label="原稿涉及旧 PDF 页（1 条）")
        self.assertTrue(loc("#nextNote").is_disabled())
        self.assertNotIn("money", loc("#editor").inner_text())
        loc("#cancelEdit").click()
        loc("#generateBtn").click()
        loc("#previousMatchFilter").select_option("review")
        self.assertIn("修订旧 PDF 第 1 页", loc("#previewCards").inner_text())
        for word in ("river", "money", "sky"):
            self.assertNotIn(word, loc("#previewCards").inner_text())
        prompts = []
        page.once("dialog", lambda dialog: (prompts.append(dialog.message), dialog.dismiss()))
        loc("#downloadButtons a").first.click()
        self.assertIn("1 条将用文本或表格修订旧 PDF 卡片", prompts[0])
        loc("#openEditor").click()
        loc("#separateAnswer").check()
        with page.expect_response("**/upload") as response:
            loc("#saveNotes").click()
        stats = response.value.json()["stats"]
        self.assertEqual((stats["previous_matches"], stats["separate_answers"]), (0, 1))
        self.assertNotIn("review_required", stats)
        self.assertNotIn("from_pdf_revisions", stats)
        with page.expect_download():
            loc("#downloadButtons a").first.click()
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_cross_page_review_from_indexed_pdf_keeps_old_meaning_on_mobile(self):
        from core.package_index import recover_reference
        from test_pdf_recovery import QA, synthetic_pdf

        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 568})
        bank = b"BT /F 14 Tf 20 540 Td (Q: Bank? A: Money) Tj ET"
        source = self.root / "词表.pdf"
        source.write_bytes(synthetic_pdf([bank, QA]))
        loc("#fileInput").set_input_files(source)
        loc("#generateBtn").click()
        package = self.root / "旧.apkg"
        with page.expect_download() as download:
            loc("#downloadButtons a").first.click()
        download.value.save_as(package)
        reference = self.root / "历史.ankiref"
        reference.write_bytes(recover_reference([package], compact=True)[0])
        new = dict(name=source.name, mimeType="application/pdf",
                   buffer=synthetic_pdf([QA, bank.replace(b"Money", b"Shore")]))
        for old, label in [(package, "旧卡包"), (reference, "累计对照")]:
            page.reload()
            loc("#fileInput").set_input_files(new)
            loc("#previousLabel").click()
            loc("#previousFiles").set_input_files(old)
            loc("#updateAnswers").check()
            loc("#checkBtn").click()
            warning = f"1 条按{label}跨页改答"
            loc("#checkResult").filter(has_text=warning).wait_for()
            loc("#generateBtn").click()
            loc("#previousMatchFilter").select_option("review")
            loc("#previewCards").filter(has_text="修订旧 PDF 第 1 页").wait_for()
            for answer in ("Money", "Shore"):
                self.assertNotIn(answer, loc("#result").inner_text())
            messages = []
            page.once("dialog", lambda dialog: (messages.append(dialog.message), dialog.dismiss()))
            loc("#downloadButtons a").first.click()
            self.assertIn(warning, messages[0])
            page.get_by_label("查看与编辑第 2 条笔记").click()
            loc("#oldAnswerSource").filter(has_text="修订旧 PDF 第 1 页").wait_for()
            self.assertIn("第2页", loc("#noteInfo").inner_text())
            loc("#separateAnswer").check()
            with page.expect_response("**/upload") as response:
                loc("#saveNotes").click()
            stats = response.value.json()["stats"]
            self.assertEqual((stats["previous_matches"], stats["separate_answers"]), (1, 1))
            self.assertNotIn("review_required", stats)
            self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)
            with page.expect_download():
                loc("#downloadButtons a").first.click()

    def test_editing_an_exact_match_on_another_pdf_page_keeps_review_until_separated(self):
        from test_pdf_recovery import QA, synthetic_pdf

        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 568})
        bank = b"BT /F 14 Tf 20 540 Td (Q: Bank? A: Money) Tj ET"
        old = self.root / "上次.pdf"
        old.write_bytes(synthetic_pdf([bank, QA]))
        source = self.root / "本次.pdf"
        source.write_bytes(synthetic_pdf([QA, bank]))
        loc("#fileInput").set_input_files(source)
        loc("#previousLabel").click()
        loc("#previousFiles").set_input_files(old)
        self.assertFalse(loc("#updateAnswers").is_checked())
        with page.expect_response("**/upload") as first:
            loc("#generateBtn").click()
        self.assertNotIn("review_required", first.value.json()["stats"])
        open_bank = page.get_by_label("查看与编辑第 2 条笔记")
        open_bank.click()
        loc("#noteBack").fill("Shore")
        with page.expect_response("**/upload") as applied:
            loc("#saveNotes").click()
        stats = applied.value.json()["stats"]
        self.assertEqual((stats["matched_changes"], stats["review_required"]), (1, 1))
        self.assertNotIn("answers_revised", stats)
        loc("#previousMatchFilter").select_option("review")
        loc("#previewCards").filter(has_text="修订旧 PDF 第 1 页").wait_for()
        prompts = []
        page.once("dialog", lambda dialog: (prompts.append(dialog.message), dialog.dismiss()))
        loc("#downloadButtons a").first.click()
        self.assertIn("按原材料跨页改答", prompts[0])
        open_bank.click()
        loc("#noteInfo").filter(has_text="修订旧 PDF 第 1 页").wait_for()
        self.assertEqual(loc("#noteBack").input_value(), "Shore")
        loc("#separateAnswer").check()
        with page.expect_response("**/upload") as saved:
            loc("#saveNotes").click()
        result = saved.value.json()["stats"]
        self.assertEqual((result["separate_answers"], result["previous_matches"]), (1, 1))
        self.assertNotIn("review_required", result)
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)
        with page.expect_download():
            loc("#downloadButtons a").first.click()

    def test_raw_pdf_cross_page_review_supports_cancel_then_separate_on_mobile(self):
        from test_pdf_recovery import synthetic_pdf

        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 568})
        pdf = dict(name="词表.pdf", mimeType="application/pdf", buffer=synthetic_pdf([
            b"BT /F 14 Tf 20 540 Td (Q: Bank? A: Money) Tj ET",
            b"BT /F 14 Tf 20 540 Td (Q: Bank? A: Riverside) Tj ET"]))
        loc("#fileInput").set_input_files(pdf)
        loc("#pageRange").fill("2")
        loc("#previousLabel").click()
        loc("#previousFiles").set_input_files(pdf)
        loc("#previousPages").fill("1")
        loc("#updateAnswers").check()
        loc("#checkBtn").click()
        loc("#checkResult").filter(has_text="1 条按原材料跨页改答").wait_for()
        loc("#generateBtn").click()
        loc("#previousSummary").filter(has_text="保留旧卡").wait_for()
        loc("#previousMatchFilter").select_option("review")
        loc("#previewCards").filter(has_text="修订旧 PDF 第 1 页").wait_for()
        for word in ("Money", "Riverside"):
            self.assertNotIn(word, loc("#result").inner_text())
        messages, downloads = [], []
        page.on("download", lambda item: downloads.append(item))
        page.once("dialog", lambda dialog: (messages.append(dialog.message), dialog.dismiss()))
        loc("#downloadButtons a").first.click()
        self.assertIn("按原材料跨页改答", messages[0])
        self.assertFalse(downloads)
        loc("#openEditor").click()
        loc("#oldAnswerSource").filter(has_text="修订旧 PDF 第 1 页").wait_for()
        loc("#separateAnswer").check()
        with page.expect_response("**/upload") as response:
            loc("#saveNotes").click()
        stats = response.value.json()["stats"]
        self.assertEqual((stats["previous_matches"], stats["separate_answers"]), (0, 1))
        self.assertNotIn("review_required", stats)
        self.assertNotIn("cross_page_revisions", stats)
        with page.expect_download():
            loc("#downloadButtons a").first.click()
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_long_old_answers_can_be_compared_without_linking_and_fit_the_mobile_editor(self):
        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 568})
        prefix = "同一观察点的地貌术语" * 8
        answers = [prefix + suffix for suffix in ("河岸", "沙洲", "护岸")]
        old = "\n".join("问：bank？答：" + text for text in answers)
        files = app.test_client().post("/upload", data=dict(text=old, save_original="true")).get_json()["files"]
        loc("#pasteSummary").click()
        loc("#sourceText").fill("问：bank？答：浅滩\n问：bank？答：河堤\n问：新题？答：新答")
        loc("#previousLabel").click()
        loc("#previousFiles").set_input_files(self.root / "output" / files["apkg"])
        loc("#updateAnswers").check()
        loc("#previousOriginal").set_input_files(self.root / "output" / files["original"])
        loc("#checkBtn").click()
        loc("#editBeforeExport").click()
        choices = loc("#answerLink")
        choices.wait_for()
        self.assertTrue(loc("#editorBody").evaluate("e => e.scrollWidth <= e.clientWidth"))
        options = choices.locator("option").all_text_contents()[1:]
        self.assertEqual(len(set(options)), 3)
        self.assertTrue(all("缺少旧页码" in label and f"旧答 {i}" in label for i, label in enumerate(options, 1)))
        details = loc("#answerComparison")
        self.assertNotIn("沙洲", details.text_content())
        details.locator("summary").click()
        details.locator("dd").last.filter(has_text="护岸").wait_for()
        self.assertEqual(details.locator("dd").all_text_contents(), answers)
        self.assertEqual(choices.input_value(), "")
        self.assertEqual(loc("#noteBack").input_value(), "浅滩")
        self.assertTrue(loc("#editorBody").evaluate("e => e.scrollWidth <= e.clientWidth"))
        choices.select_option(index=2)
        self.assertEqual(loc("#linkedAnswer").inner_text(), answers[1])
        self.assertEqual(loc("#noteBack").input_value(), "浅滩")
        loc("#nextNote").click()
        self.assertEqual(choices.input_value(), "")
        self.assertFalse(details.evaluate("e => e.open"))
        self.assertEqual(details.locator("dd").count(), 0)
        details.locator("summary").click()
        details.locator("dd").first.wait_for()
        loc("#nextNote").click()
        self.assertTrue(details.is_hidden())
        self.assertNotIn(prefix, loc("#editor").text_content())
        with page.expect_response("**/upload") as applied:
            loc("#saveNotes").click()
        loc("#editor").wait_for(state="hidden")
        self.assertEqual(applied.value.json()["stats"]["answer_links"], 1)
        self.assertNotIn(prefix, loc("#result").text_content())

    def test_manual_answer_links_follow_the_original_after_reload_and_check_the_current_package(self):
        from core.package_index import PackageIndex

        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 560})
        previous = self.root / "上次.apkg"
        raw = "问：bank？答：银行\n问：bank？答：河岸\n问：旧题？答：保密"
        current = ["问：bank？答：河堤", "问：bank？答：储蓄所"]
        loc("#pasteSummary").click()
        loc("#sourceText").fill(raw)
        loc("#bidirectional").check()
        loc("#generateBtn").click()
        with page.expect_download() as dl:
            loc("#downloadButtons a").first.click()
        dl.value.save_as(previous)

        def edit(lines, proof):
            page.reload()
            loc("#pasteSummary").click()
            loc("#sourceText").fill("\n".join(lines))
            loc("#bidirectional").check()
            loc("#previousLabel").click()
            loc("#previousFiles").set_input_files(previous)
            loc("#updateAnswers").check()
            loc("#previousOriginal").set_input_files({
                "name": "旧稿.txt", "mimeType": "text/plain", "buffer": proof.encode()})
            loc("#checkBtn").click()
            loc("#editBeforeExport").click()
            loc("#editor").wait_for()

        edit(current, raw)
        self.assertEqual(loc("#answerLink").input_value(), "")
        self.assertNotIn("保密", loc("#editor").inner_text())
        loc("#answerLink").select_option(label="缺少旧页码 · 河岸")
        self.assertEqual(loc("#noteBack").input_value(), "河堤")
        loc("#nextNote").click()
        loc("#answerLink").select_option(label="缺少旧页码 · 河岸")
        loc("#saveNotes").click()
        loc("#editorError").filter(has_text="同一张旧卡").wait_for()
        self.assertEqual(loc("#noteIndex").input_value(), "2")
        loc("#answerLink").select_option(label="缺少旧页码 · 银行")
        loc("#draftTools summary").click()
        with page.expect_download() as saved:
            loc("#exportDraft").click()
        backup = self.root / "草稿.json"
        saved.value.save_as(backup)
        draft = json.loads(backup.read_bytes())
        self.assertEqual(draft["format"], "anki-card-generator/edits-v4")
        for term in ("银行", "河岸", "保密"):
            self.assertNotIn(term, str(draft))
        loc("#cancelEdit").click()
        self.assertFalse(loc("#result").is_visible())

        edit(current, raw)
        loc("#noteBack").fill("河滩")
        loc("#draftFile").set_input_files(backup)
        loc("#restoreImpact").filter(has_text="1 条旧卡选择").wait_for()
        self.assertNotIn("河岸", loc("#restoreReview").inner_text())
        loc("#restoreSafe").click()
        loc("#draftStatus").filter(has_text="未恢复的排除项或旧卡选择").wait_for()
        loc("#saveNotes").click()
        loc("#exclusionImpact").filter(has_text="覆盖旧答案").wait_for()
        loc('#exclusionReview [value="review"]').click()
        loc('#materialScope option[value="review-exclusions"]:checked').wait_for(state="attached")
        self.assertEqual(loc("#noteBack").input_value(), "河滩")
        self.assertEqual(loc("#answerLink").input_value(), "")
        loc("#answerLink").select_option(label="缺少旧页码 · 河岸")
        with page.expect_response("**/upload") as applied:
            loc("#saveNotes").click()
        self.assertEqual(applied.value.json()["stats"]["answer_links"], 2)

        edit([current[0].replace("河堤", "河滩"), current[1]], raw)
        loc("#draftTools summary").click()
        loc("#matchDraft").check()
        loc("#draftFile").set_input_files(backup)
        loc("#draftStatus").filter(has_text="未恢复的排除项或旧卡选择").wait_for()
        loc("#saveNotes").click()
        loc("#exclusionImpact").filter(has_text="未匹配的旧卡选择不会套用").wait_for()
        loc('#exclusionReview [value="review"]').click()
        loc('#materialScope option[value="review-exclusions"]:checked').wait_for(state="attached")
        self.assertEqual(loc("#noteBack").input_value(), "河滩")
        self.assertEqual(loc("#answerLink").input_value(), "")
        loc("#cancelEdit").click()

        for stale in (True, False):
            proof = "\n".join(reversed(raw.splitlines()))
            edit(reversed(current), proof.replace("银行", "旧银行") if stale else proof)
            loc("#draftTools summary").click()
            loc("#matchDraft").check()
            loc("#draftFile").set_input_files(backup)
            loc("#draftStatus").filter(has_text="2 条已指定旧卡").wait_for()
            loc("#materialScope").select_option("answer-links")
            self.assertEqual(loc("#noteBack").input_value(), "储蓄所")
            if stale:
                loc("#answerLinkHint").filter(has_text="未核实的选择无法导出").wait_for()
                loc("#saveNotes").click()
                loc("#editorError").filter(has_text="无法核对所选旧答案").wait_for()
                loc("#cancelEdit").click()
            else:
                self.assertEqual(loc("#linkedAnswer").inner_text(), "银行")
                loc("#nextNote").click()
                self.assertEqual(loc("#linkedAnswer").inner_text(), "河岸")
                loc("#saveNotes").click()
                loc("#previousSummary").filter(has_text="2 条将更新手选的旧卡").wait_for()
        result = loc("#result").inner_text()
        self.assertNotIn("河岸", result)
        self.assertNotIn("银行", result)
        with page.expect_download() as dl:
            loc("#downloadButtons a").first.click()
        updated = self.root / "新版.apkg"
        dl.value.save_as(updated)
        for before, after in [("银行", "储蓄所"), ("河岸", "河堤")]:
            self.assertEqual(PackageIndex(previous).find_note("qa", ("bank？", before)),
                             PackageIndex(updated).find_note("qa", ("bank？", after)))
        with page.expect_download() as reference:
            loc("#batchReference a").first.click()
        cumulative = self.root / "累计.ankiref"
        reference.value.save_as(cumulative)
        loc("#clearPrevious").click()
        loc("#previousFiles").set_input_files(updated)
        with page.expect_response("**/check") as resp:
            loc("#checkBtn").click()
        self.assertIn("未覆盖全部旧笔记", resp.value.json()["error"])
        loc("#clearPrevious").click()
        loc("#previousFiles").set_input_files(cumulative)
        with page.expect_response("**/check") as resp:
            loc("#checkBtn").click()
        self.assertTrue(resp.value.ok, resp.value.json())
        stats = resp.value.json()["stats"]
        self.assertEqual((stats["previous_matches"], stats["matched_changes"]), (2, 0))
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_repeated_generation_keeps_a_manually_matched_answer_in_the_applied_backup(self):
        page, loc = self.page, self.page.locator
        old = "问：bank？答：银行\n问：bank？答：河岸"
        loc("#pasteSummary").click()
        loc("#sourceText").fill(old)
        loc("#generateBtn").click()
        previous = self.root / "旧版.apkg"
        with page.expect_download() as dl:
            loc("#downloadButtons a").first.click()
        dl.value.save_as(previous)

        def open_editor():
            page.reload()
            loc("#pasteSummary").click()
            loc("#sourceText").fill("问：bank？答：河堤")
            loc("#previousLabel").click()
            loc("#previousFiles").set_input_files(previous)
            loc("#updateAnswers").check()
            loc("#previousOriginal").set_input_files({
                "name": "旧稿.txt", "mimeType": "text/plain", "buffer": old.encode()})
            loc("#checkBtn").click()
            loc("#editBeforeExport").click()
            loc("#editor").wait_for()

        open_editor()
        loc("#noteBack").fill("河岸")
        loc("#saveNotes").click()
        loc("#openEditor").click()
        loc("#oldAnswerSource").filter(has_text="完整匹配旧卡").wait_for()
        loc("#noteBack").fill("河边的斜坡")
        loc("#saveNotes").click()
        loc("#editor").wait_for(state="hidden")
        with page.expect_response("**/upload") as again:
            loc("#generateBtn").click()
        self.assertEqual(again.value.json()["stats"]["answer_links"], 1)
        with page.expect_download() as saved:
            loc("#backupApplied").click()
        backup = self.root / "继续修订.json"
        saved.value.save_as(backup)
        data = json.loads(backup.read_bytes())
        self.assertTrue(data["entries"][0]["answer_link"])
        self.assertNotIn("河岸", str(data))
        open_editor()
        loc("#draftTools summary").click()
        loc("#draftFile").set_input_files(backup)
        loc("#draftStatus").filter(has_text="1 条已指定旧卡").wait_for()
        self.assertEqual(loc("#linkedAnswer").inner_text(), "河岸")
        self.assertEqual(loc("#noteBack").input_value(), "河边的斜坡")
        with page.expect_response("**/upload") as result:
            loc("#saveNotes").click()
        self.assertEqual(result.value.json()["stats"]["previous_matches"], 1)

    def test_manual_answer_draft_requires_evidence_after_reopening_without_a_supplement(self):
        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 568})
        old = "问：bank？答：银行\n问：bank？答：河岸"
        previous = app.test_client().post("/upload", data=dict(text=old, bidirectional="true")).get_json()
        backup = self.root / "备份.json"

        def start(proof=""):
            page.reload()
            loc("#pasteSummary").click()
            loc("#sourceText").fill("问：bank？答：堤岸")
            loc("#bidirectional").check()
            loc("#previousLabel").click()
            loc("#previousFiles").set_input_files(self.root / "output" / previous["files"]["apkg"])
            loc("#updateAnswers").check()
            loc("#changesOnly").check()
            if proof:
                loc("#previousOriginal").set_input_files({
                    "name": "校对.txt", "mimeType": "text/plain", "buffer": proof.encode()})
            loc("#checkBtn").click()
            loc("#editBeforeExport").click()
            loc("#editor").wait_for()

        start()
        loc("#noteBack").fill("河岸")
        with page.expect_response("**/upload") as first:
            loc("#saveNotes").click()
        self.assertTrue(first.value.json()["no_changes"])
        loc("#openEditor").click()
        loc("#noteBack").fill("河畔")
        loc("#draftTools summary").click()
        with page.expect_download() as dl:
            loc("#exportDraft").click()
        before = json.loads(dl.value.path().read_bytes())
        self.assertEqual(before["format"], "anki-card-generator/edits-v4")
        self.assertIn("补充原稿", loc("#draftStatus").inner_text())
        with page.expect_response("**/upload") as same_tab:
            loc("#saveNotes").click()
        self.assertTrue(same_tab.value.json()["preview"][0]["matched_edit"])
        with page.expect_download() as saved:
            loc("#backupApplied").click()
        saved.value.save_as(backup)
        self.assertEqual(json.loads(backup.read_bytes()), before)
        self.assertIn("河畔", str(before))
        for private in ("银行", "河岸"):
            self.assertNotIn(private, str(before))
        for proof in ("", "问：bank？答：银行", "问：bank？答：河岸"):
            start(proof)
            loc("#draftFile").set_input_files(backup)
            loc("#draftStatus").filter(has_text="1 条已指定旧卡").wait_for()
            self.assertEqual(loc("#noteBack").input_value(), "河畔")
            with page.expect_response("**/upload") as result:
                loc("#saveNotes").click()
            if "河岸" not in proof:
                self.assertEqual(result.value.status, 400)
                self.assertEqual(result.value.json()["field"], "answer_link")
                loc("#editorError").filter(has_text="请重选对应的旧包").wait_for()
                self.assertTrue(loc("#editor").is_visible())
            else:
                data = result.value.json()
                self.assertEqual(data["stats"]["answer_links"], 1)
                self.assertEqual(data["stats"]["cards_generated"], 2)
                self.assertTrue(data["preview"][0]["previous_match"])
                self.assertEqual(data["reference"]["count"], 2)
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_second_draft_after_restoring_a_verified_answer_keeps_the_old_target_private(self):
        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 568})
        old = "问：bank？答：银行\n问：bank？答：河岸"
        first = app.test_client().post("/upload", data=dict(text=old)).get_json()

        def open_draft(data=None, proof=False, package=first):
            page.reload()
            loc("#pasteSummary").click()
            loc("#sourceText").fill("问：bank？答：堤岸")
            loc("#previousLabel").click()
            loc("#previousFiles").set_input_files(self.root / "output" / package["files"]["apkg"])
            loc("#updateAnswers").check()
            loc("#changesOnly").check()
            if proof:
                loc("#previousOriginal").set_input_files({
                    "name": "旧.txt", "mimeType": "text/plain", "buffer": old.encode()})
            loc("#checkBtn").click()
            loc("#editBeforeExport").click()
            loc("#editor").wait_for()
            loc("#draftTools summary").click()
            if data:
                loc("#draftFile").set_input_files({
                    "name": "备份.json", "mimeType": "application/json", "buffer": json.dumps(data).encode()})

        def backup(selector="#exportDraft"):
            with page.expect_download() as download:
                loc(selector).click()
            return json.loads(download.value.path().read_bytes())

        open_draft()
        loc("#noteBack").fill("河岸")
        loc("#saveNotes").click()
        exact = backup("#backupApplied")
        self.assertEqual(exact["format"], "anki-card-generator/edits-v6")
        key = exact["entries"][0]["answer_check"]
        self.assertNotIn("answer_link", exact["entries"][0])
        open_draft(exact)
        loc("#draftStatus").filter(has_text="已恢复 1 条").wait_for()
        self.assertTrue(loc("#answerLinkBlock").is_hidden())
        self.assertEqual(backup(), exact)
        loc("#noteBack").fill("河畔")
        second = backup()
        self.assertEqual(second["entries"][0]["answer_link"], key)
        self.assertNotIn("answer_check", second["entries"][0])
        self.assertNotIn("河岸", str(second))
        self.assertNotIn("银行", str(second))
        # 下载草稿不会改变正在编辑的匹配路径。上一版的完整题答仍由服务端核对。
        with page.expect_response("**/upload") as current:
            loc("#saveNotes").click()
        self.assertTrue(current.value.json()["preview"][0]["matched_edit"])
        self.assertNotIn(b"answer_links", current.value.request.post_data_buffer)
        open_draft(second)
        loc("#answerLinkHint").filter(has_text="未核实的选择无法导出").wait_for()
        with page.expect_response("**/upload") as denied:
            loc("#saveNotes").click()
        self.assertEqual(denied.value.status, 400)
        open_draft(second, proof=True)
        loc("#linkedAnswer").filter(has_text="河岸").wait_for()
        with page.expect_response("**/upload") as verified:
            loc("#saveNotes").click()
        self.assertEqual(verified.value.json()["stats"]["answer_links"], 1)

        # 另一份同题旧包中只有「银行」。不能按唯一原题把它改成「河岸」或「河畔」。
        wrong = app.test_client().post("/upload", data=dict(text="问：bank？答：银行")).get_json()
        open_draft(exact, package=wrong)
        loc("#draftStatus").filter(has_text="已恢复 1 条").wait_for()
        for value in ("河岸", "河畔"):
            loc("#noteBack").fill(value)
            with page.expect_response("**/upload") as mismatch:
                loc("#saveNotes").click()
            self.assertEqual(mismatch.value.status, 400)
            loc("#editorError").filter(has_text="旧答").wait_for()
            self.assertEqual(loc("#noteBack").input_value(), value)
            self.assertTrue(loc("#noteBack").evaluate("el => el === document.activeElement"))
        loc("#separateAnswer").check()
        with page.expect_response("**/upload") as independent:
            loc("#saveNotes").click()
        self.assertEqual(independent.value.json()["stats"]["previous_matches"], 0)
        self.assertNotIn(b"answer_checks", independent.value.request.post_data_buffer)

        open_draft(exact)
        loc("#draftStatus").filter(has_text="已恢复 1 条").wait_for()
        loc("#includeNote").uncheck()
        held = backup()
        self.assertFalse(held["entries"][0]["include"])
        self.assertEqual(held["entries"][0]["answer_link"], key)
        open_draft(held, package=wrong)
        loc("#draftStatus").filter(has_text="已恢复 1 条").wait_for()
        self.assertFalse(loc("#includeNote").is_checked())
        loc("#includeNote").check()
        with page.expect_response("**/upload") as recheck:
            loc("#saveNotes").click()
        self.assertEqual(recheck.value.status, 400)
        self.assertEqual(recheck.value.json()["field"], "answer_link")

        exact["entries"][0]["answer_check"] = "broken"
        open_draft(exact)
        loc("#editorError").filter(has_text="草稿格式无效").wait_for()
        self.assertEqual(loc("#noteBack").input_value(), "堤岸")
        del exact["entries"][0]["answer_check"]
        open_draft(exact)
        loc("#editorError").filter(has_text="草稿格式无效").wait_for()
        exact["format"] = "anki-card-generator/edits-v2"
        del exact["entries"][0]["separate"]
        open_draft(exact)
        loc("#draftStatus").filter(has_text="已恢复 1 条").wait_for()
        loc("#noteBack").fill("河畔")
        unverified = backup()
        self.assertEqual(unverified["review"]["indices"], [0])
        self.assertTrue(unverified["review"]["links"])
        self.assertNotIn("河岸", str(unverified))
        self.assertNotIn("answer_link", unverified["entries"][0])
        open_draft(unverified)
        loc("#draftStatus").filter(has_text="已恢复 1 条").wait_for()
        loc("#saveNotes").click()
        loc("#exclusionImpact").filter(has_text="未匹配的旧卡选择不会套用").wait_for()
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_draft_from_an_original_answer_does_not_overwrite_another_old_meaning(self):
        page, loc = self.page, self.page.locator
        source = "问：bank？答：河岸"

        def restore(old, draft=None):
            if isinstance(old, str):
                package = app.test_client().post("/upload", data=dict(text=old)).get_json()
                old = self.root / "output" / package["files"]["apkg"]
            page.reload()
            loc("#pasteSummary").click()
            loc("#sourceText").fill(source)
            loc("#previousLabel").click()
            loc("#previousFiles").set_input_files(old)
            loc("#updateAnswers").check()
            loc("#checkBtn").click()
            loc("#editBeforeExport").click()
            loc("#draftTools summary").click()
            if draft:
                loc("#draftFile").set_input_files(draft)
                loc("#draftStatus").filter(has_text="已恢复 1 条").wait_for()
                self.assertEqual(loc("#noteBack").input_value(), "河畔")

        restore("问：bank？答：银行\n" + source)
        loc("#noteBack").fill("河畔")
        with page.expect_download() as download:
            loc("#exportDraft").click()
        file = self.root / "旧稿.json"
        download.value.save_as(file)
        restore("问：bank？答：银行", file)
        with page.expect_response("**/upload") as blocked:
            loc("#saveNotes").click()
        self.assertEqual(blocked.value.status, 400)
        self.assertNotIn("files", blocked.value.json())
        self.assertEqual(loc("#noteBack").input_value(), "河畔")
        restore(source, file)
        with page.expect_response("**/upload") as valid:
            loc("#saveNotes").click()
        self.assertEqual(valid.value.json()["stats"]["matched_changes"], 1)
        # 单题全包本身即可作对照。保留另一个词义时需用累计对照。
        restore("问：bank？答：银行\n" + source, file)
        with page.expect_response("**/upload") as partial:
            loc("#saveNotes").click()
        self.assertEqual(partial.value.json()["reference"]["count"], 2)
        with page.expect_download() as download:
            loc("#batchReference a").first.click()
        latest = self.root / "新对照.ankiref"
        download.value.save_as(latest)
        restore(latest, file)
        with page.expect_response("**/upload") as same:
            loc("#saveNotes").click()
        self.assertEqual(same.value.json()["stats"]["matched_changes"], 0)
        loc("#openEditor").click()
        loc("#noteBack").fill("河边")
        with page.expect_response("**/upload") as again:
            loc("#saveNotes").click()
        self.assertEqual(again.value.json()["stats"]["matched_changes"], 1)
        self.assertNotIn(b"answer_checks", again.value.request.post_data_buffer)
        self.assertIn(b"matched_edits", again.value.request.post_data_buffer)

    def test_single_manual_match_needs_the_same_answer_when_resuming_a_later_draft(self):
        page, loc = self.page, self.page.locator
        shore = "问：bank？答：河岸"
        client = app.test_client()

        def start(old, draft=None, proof=False):
            package = client.post("/upload", data=dict(text=old)).get_json()
            page.reload()
            loc("#pasteSummary").click()
            loc("#sourceText").fill("问：bank？答：堤岸")
            loc("#previousLabel").click()
            loc("#previousFiles").set_input_files(self.root / "output" / package["files"]["apkg"])
            loc("#updateAnswers").check()
            loc("#changesOnly").check()
            if proof:
                loc("#previousOriginal").set_input_files({
                    "name": "旧.txt", "mimeType": "text/plain", "buffer": old.encode()})
            loc("#checkBtn").click()
            loc("#editBeforeExport").click()
            loc("#draftTools summary").click()
            if draft:
                loc("#draftFile").set_input_files(draft)
                loc("#draftStatus").filter(has_text="已恢复 1 条").wait_for()

        start(shore)
        loc("#noteBack").fill("河岸")
        loc("#saveNotes").click()
        with page.expect_download() as down:
            loc("#backupApplied").click()
        exact = down.value.path()
        key = json.loads(exact.read_bytes())["entries"][0]["answer_check"]
        start(shore, exact)
        loc("#noteBack").fill("河畔")
        with page.expect_download() as down:
            loc("#exportDraft").click()
        revised = down.value.path()
        self.assertEqual(json.loads(revised.read_bytes())["entries"][0]["answer_link"], key)
        self.assertNotIn("河岸", revised.read_text(encoding="utf-8"))

        for old, proof in (("问：bank？答：银行", True), (shore, False)):
            start(old, revised, proof)
            self.assertIn("未核实", loc("#answerLinkHint").inner_text())
            with page.expect_response("**/upload") as blocked:
                loc("#saveNotes").click()
            self.assertEqual(blocked.value.status, 400)
            self.assertEqual(blocked.value.json()["field"], "answer_link")
            self.assertNotIn("files", blocked.value.json())
        start(shore, revised, proof=True)
        self.assertEqual(loc("#linkedAnswer").inner_text(), "河岸")
        with page.expect_response("**/upload") as accepted:
            loc("#saveNotes").click()
        result = accepted.value.json()
        self.assertEqual(result["stats"]["answer_links"], 1)
        self.assertEqual(result["stats"]["matched_changes"], 1)
        self.assertNotIn("河岸", str(result))

    def test_legacy_cloze_draft_compares_each_occurrence_before_revising_or_saving_separately(self):
        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 650})
        source = "bank 表示 {{c2::河岸::名词}}，又作 {{c2::堤岸}}\n问：apple？答：苹果"
        old = "bank 表示 {{c2::银行::名词}}，又作 {{c2::金融机构}}\nlight 表示 {{c2::光线::名词}}，又作 {{c2::光源}}"
        revised = source.splitlines()[0].replace("河岸", "河畔")
        other = old.splitlines()[1].replace("光线", "亮光")
        client = app.test_client()
        before = client.post("/editor", data=dict(text=source)).get_json()
        previous = client.post("/upload", data=dict(text=old)).get_json()
        entry = dict(index=0, original=dict(before["notes"][0], include=True), front=revised, back="", include=True)
        draft = dict(format="anki-card-generator/edits-v2", batch_key=before["batch_key"], count=2, entries=[entry])
        loc("#pasteSummary").click()
        loc("#sourceText").fill(source)
        loc("#previousLabel").click()
        loc("#previousFiles").set_input_files(self.root / "output" / previous["files"]["apkg"])
        loc("#updateClozeAnswers").check()
        loc("#changesOnly").check()
        loc("#previousOriginal").set_input_files(dict(name="原稿.txt", mimeType="text/plain", buffer=old.encode()))
        loc("#checkBtn").click()
        loc("#editBeforeExport").click()
        loc("#draftTools summary").click()
        loc("#draftFile").set_input_files(dict(name="旧.json", mimeType="application/json",
                                              buffer=json.dumps(draft).encode()))
        loc("#draftStatus").filter(has_text="已恢复 1 条").wait_for()
        lookups = []
        page.on("request", lambda r: lookups.append(r.url) if r.url.endswith("/editor/draft-answers") else None)
        loc("#saveNotes").click()
        loc("#confirmDraftAnswer").wait_for()
        self.assertFalse(loc("#confirmDraftAnswer").is_checked())
        self.assertEqual(lookups, [])
        self.assertEqual(loc("#oldAnswer").inner_text(), old.splitlines()[0])
        loc("#clozeDiff summary").click()
        self.assertEqual(loc("#clozeDiff dd").all_text_contents(), ["银行", "河畔"])
        loc("#clozeDiff select").last.select_option("1")
        self.assertEqual(loc("#clozeDiff dd").all_text_contents(), ["金融机构", "堤岸"])
        loc("#confirmDraftAnswer").check()
        loc("#noteFront").fill(other)
        self.assertFalse(loc("#confirmDraftAnswer").is_visible())
        self.assertEqual(loc("#oldAnswer").inner_text(), "")
        self.assertNotIn("金融机构", loc("#clozeDiff").text_content())
        loc("#saveNotes").click()
        loc("#confirmDraftAnswer").wait_for()
        self.assertFalse(loc("#confirmDraftAnswer").is_checked())
        self.assertEqual(len(lookups), 1)
        self.assertEqual(loc("#oldAnswer").inner_text(), old.splitlines()[1])
        self.assertNotIn("银行", loc("#editor").inner_text())
        loc("#separateAnswer").check()
        with page.expect_response("**/upload") as applied:
            loc("#saveNotes").click()
        self.assertEqual(applied.value.json()["preview"][0]["answer_status"], "separate")
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_typing_a_different_prompt_requires_review_of_the_actual_qa_and_cloze_targets(self):
        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 650})
        source = "问：bank？答：河岸\nbank 是 {{c2::河岸}}，如 {{c7::湖边}}\n问：apple？答：苹果"
        old = "问：bank？答：银行\n问：light？答：光\nbank 是 {{c2::银行}}，如 {{c7::柜台}}\nlight 是 {{c2::光}}，如 {{c7::太阳}}"
        loc("#pasteSummary").click()
        loc("#sourceText").fill(source)
        loc("#previousLabel").click()
        loc("#previousFiles").set_input_files(dict(name="旧.txt", mimeType="text/plain", buffer=old.encode()))
        loc("#updateAnswers").check()
        loc("#updateClozeAnswers").check()
        loc("#checkBtn").click()
        loc("#editBeforeExport").click()
        loc("#noteFront").fill("light？")
        loc("#noteBack").fill("明亮")
        self.assertIn("原题", loc("#rematchHint").inner_text())
        loc("#nextNote").click()
        loc("#noteFront").fill("light 是 {{c2::轻}}，如 {{c7::羽毛}}")
        with page.expect_response("**/upload") as blocked:
            loc("#saveNotes").click()
        self.assertEqual(blocked.value.status, 400)
        self.assertEqual(set(blocked.value.json()["draft_reviews"]), {"0", "1"})
        self.assertNotIn("太阳", blocked.value.text())
        loc("#confirmDraftAnswer").wait_for()
        self.assertEqual(loc("#materialScope").input_value(), "draft-answers")
        self.assertEqual(loc("#oldAnswer").inner_text(), "光")
        self.assertNotIn("银行", loc("#editor").inner_text())
        loc("#confirmDraftAnswer").check()
        loc("#noteBack").fill("光线")
        self.assertFalse(loc("#confirmDraftAnswer").is_visible())
        self.assertEqual(loc("#oldAnswer").inner_text(), "")
        loc("#saveNotes").click()
        loc("#confirmDraftAnswer").wait_for()
        self.assertFalse(loc("#confirmDraftAnswer").is_checked())
        self.assertEqual(loc("#oldAnswer").inner_text(), "光")
        loc("#confirmDraftAnswer").check()
        loc("#nextNote").click()
        self.assertEqual(loc("#oldAnswer").inner_text(), old.splitlines()[-1])
        self.assertNotIn("柜台", loc("#editor").inner_text())
        loc("#separateAnswer").check()
        with page.expect_response("**/upload") as applied:
            loc("#saveNotes").click()
        result = applied.value.json()
        self.assertEqual(result["stats"]["matched_changes"], 1)
        self.assertEqual(result["preview"][1]["answer_status"], "separate")
        self.assertNotIn("太阳", str(result))
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_edits_applied_before_choosing_a_reference_are_reviewed_like_a_restored_draft(self):
        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 610})
        source = "问：bank？答：河岸\nbank 是 {{c2::河岸}}\n问：apple？答：苹果"
        old = "问：bank？答：银行\nbank 是 {{c2::银行}}"
        data = app.test_client().post("/upload", data=dict(text=old, bidirectional="true")).get_json()
        loc("#pasteSummary").click()
        loc("#sourceText").fill(source)
        loc("#bidirectional").check()
        loc("#checkBtn").click()
        loc("#editBeforeExport").click()
        loc("#noteBack").fill("河畔")
        loc("#nextNote").click()
        loc("#noteFront").fill("bank 是 {{c2::水边}}")
        loc("#saveNotes").click()
        loc("#editor").wait_for(state="hidden")
        old_download = loc("#downloadButtons a").first.get_attribute("href")
        loc("#previousLabel").click()
        loc("#previousFiles").set_input_files(self.root / "output" / data["files"]["apkg"])
        loc("#previousOriginal").set_input_files(dict(name="原稿.txt", mimeType="text/plain", buffer=old.encode()))
        loc("#updateAnswers").check()
        loc("#updateClozeAnswers").check()
        loc("#changesOnly").check()
        for action, path in (("#checkBtn", "/check"), ("#generateBtn", "/upload")):
            with page.expect_response("**" + path) as blocked:
                loc(action).click()
            self.assertEqual(blocked.value.status, 400)
            self.assertEqual(set(blocked.value.json()["draft_reviews"]), {"0", "1"})
            self.assertNotIn("银行", blocked.value.text())
            self.assertTrue(loc("#matchEdits").is_visible())
            self.assertEqual(loc("#downloadButtons a").first.get_attribute("href"), old_download)
        loc("#matchEdits").click()
        loc("#editor").wait_for()
        self.assertEqual(loc("#noteBack").input_value(), "河畔")
        loc("#saveNotes").click()
        loc("#confirmDraftAnswer").wait_for()
        self.assertEqual(loc("#oldAnswer").inner_text(), "银行")
        loc("#separateAnswer").check()
        loc("#nextNote").click()
        self.assertEqual(loc("#oldAnswer").inner_text(), old.splitlines()[1])
        loc("#includeNote").uncheck()
        with page.expect_response("**/upload") as saved:
            loc("#saveNotes").click()
        self.assertTrue(saved.value.ok)
        result = saved.value.json()
        self.assertEqual(result["stats"]["matched_changes"], 0)
        self.assertEqual([r["index"] for r in result["preview"]], [0, 2])
        self.assertEqual(result["stats"]["cards_generated"], 4)
        self.assertEqual(result["preview"][0]["answer_status"], "separate")
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_manual_revisions_do_not_follow_another_old_meaning_after_replacing_a_reference(self):
        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 590})
        loc("#pasteSummary").click()
        loc("#sourceText").fill("问：bank？答：河岸\n问：apple？答：苹果")
        loc("#previousLabel").click()

        def use_text(answer):
            loc("#previousFiles").set_input_files(dict(
                name="同名.txt", mimeType="text/plain", buffer=f"问：bank？答：{answer}".encode()))
            loc("#updateAnswers").check()

        use_text("岸边")
        loc("#checkBtn").click()
        loc("#editBeforeExport").click()
        loc("#oldAnswer").filter(has_text="岸边").wait_for()
        loc("#noteBack").fill("河畔")
        loc("#saveNotes").click()
        loc("#editor").wait_for(state="hidden")
        old = loc("#downloadButtons a").first.get_attribute("href")
        loc("#clearPrevious").click()
        use_text("银行")
        for button, path in (("#checkBtn", "/check"), ("#generateBtn", "/upload")):
            with page.expect_response("**" + path) as blocked:
                loc(button).click()
            self.assertEqual(blocked.value.status, 400)
            self.assertEqual(set(blocked.value.json()["draft_reviews"]), {"0"})
            self.assertNotIn("银行", blocked.value.text())
            self.assertEqual(loc("#downloadButtons a").first.get_attribute("href"), old)
        loc("#openEditor").filter(has_text="按当前对照核对改答").click()
        loc("#oldAnswer").filter(has_text="银行").wait_for()
        self.assertEqual(loc("#noteBack").input_value(), "河畔")
        loc("#cancelEdit").click()
        self.assertEqual(loc("#downloadButtons a").first.get_attribute("href"), old)
        loc("#matchEdits").click()
        loc("#saveNotes").click()
        loc("#confirmDraftAnswer").wait_for()
        self.assertFalse(loc("#confirmDraftAnswer").is_checked())
        loc("#separateAnswer").check()
        with page.expect_response("**/upload") as saved:
            loc("#saveNotes").click()
        self.assertTrue(saved.value.ok)
        self.assertEqual(saved.value.json()["stats"]["matched_changes"], 0)
        self.assertEqual(saved.value.json()["preview"][0]["answer_status"], "separate")
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_switched_package_requires_review_even_after_reopening_limited_mixed_edits(self):
        page, loc = self.page, self.page.locator

        def corpus(answer):
            return "问：bank？答：" + answer + "\nbank 是 {{c2::" + answer + "}}，地点 {{c7::台北}}"

        def use_package(answer):
            text = corpus(answer)
            data = app.test_client().post("/upload", data=dict(text=text, bidirectional="true")).get_json()
            loc("#previousFiles").set_input_files(self.root / "output" / data["files"]["apkg"])
            loc("#previousOriginal").set_input_files(dict(name="旧稿.txt", mimeType="text/plain", buffer=text.encode()))
            for item in ("#updateAnswers", "#updateClozeAnswers", "#changesOnly"):
                loc(item).check()

        loc("#pasteSummary").click()
        loc("#sourceText").fill("问：apple？答：苹果\n" + corpus("河岸"))
        loc("#bidirectional").check()
        loc("#previousLabel").click()
        use_package("岸边")
        loc("#checkBtn").click()
        loc("#editBeforeExport").click()
        loc("#nextNote").click()
        loc("#noteBack").fill("河畔")
        loc("#nextNote").click()
        loc("#noteFront").fill(corpus("河畔").splitlines()[1])
        with page.expect_response("**/upload") as first:
            loc("#saveNotes").click()
        self.assertEqual(first.value.json()["stats"]["matched_changes"], 2)
        loc("#editor").wait_for(state="hidden")
        loc("#clearPrevious").click()
        use_package("银行")
        loc("#cardLimit").fill("1")
        with page.expect_response("**/upload") as limited:
            loc("#generateBtn").click()
        self.assertEqual([r["index"] for r in limited.value.json()["preview"]], [0])
        loc("#openEditor").click()
        loc("#cancelEdit").click()
        loc("#cardLimit").fill("")
        with page.expect_response("**/upload") as blocked:
            loc("#generateBtn").click()
        self.assertEqual(blocked.value.status, 400)
        self.assertEqual(set(blocked.value.json()["draft_reviews"]), {"1", "2"})
        loc("#editBeforeExport").click()
        loc("#saveNotes").click()
        loc("#confirmDraftAnswer").wait_for()
        self.assertEqual(loc("#oldAnswer").inner_text(), "银行")
        loc("#separateAnswer").check()
        loc("#nextNote").click()
        self.assertIn("银行", loc("#oldAnswer").inner_text())
        loc("#includeNote").uncheck()
        with page.expect_response("**/upload") as result:
            loc("#saveNotes").click()
        self.assertEqual([r["index"] for r in result.value.json()["preview"]], [0, 1])
        self.assertEqual(result.value.json()["stats"]["matched_changes"], 0)

    def test_enabling_revisions_later_or_expanding_a_limit_does_not_silently_approve_edits(self):
        page, loc = self.page, self.page.locator
        source = "问：新增？答：正确\n问：bank？答：河岸"
        old = "问：bank？答：银行"
        data = app.test_client().post("/upload", data=dict(text=old)).get_json()
        loc("#pasteSummary").click()
        loc("#sourceText").fill(source)
        loc("#previousLabel").click()
        loc("#previousFiles").set_input_files(self.root / "output" / data["files"]["apkg"])
        loc("#changesOnly").check()
        loc("#cardLimit").fill("1")
        loc("#checkBtn").click()
        loc("#editBeforeExport").click()
        loc("#nextNote").click()
        loc("#noteBack").fill("河畔")
        loc("#saveNotes").click()
        loc("#editor").wait_for(state="hidden")
        loc("#updateAnswers").check()
        with page.expect_response("**/upload") as limited:
            loc("#generateBtn").click()
        self.assertEqual([p["index"] for p in limited.value.json()["preview"]], [0])
        loc("#cardLimit").fill("")
        with page.expect_response("**/upload") as blocked:
            loc("#generateBtn").click()
        self.assertEqual(blocked.value.status, 400)
        self.assertEqual(set(blocked.value.json()["draft_reviews"]), {"1"})
        loc("#editBeforeExport").filter(has_text="按当前对照和数量").click()
        loc("#editor").wait_for()
        self.assertNotIn("最多 1 条", loc("#editorCount").inner_text())
        loc("#saveNotes").click()
        loc("#confirmDraftAnswer").wait_for()
        self.assertEqual(loc("#noteBack").input_value(), "河畔")
        self.assertFalse(loc("#confirmDraftAnswer").is_checked())
        self.assertEqual(loc("#oldAnswer").inner_text(), "")
        self.assertIn("索引不含旧答案", loc("#oldAnswerSource").inner_text())
        loc("#separateAnswer").check()
        with page.expect_response("**/upload") as saved:
            loc("#saveNotes").click()
        self.assertTrue(saved.value.ok)
        self.assertEqual([r["index"] for r in saved.value.json()["preview"]], [0, 1])
        self.assertEqual(saved.value.json()["stats"]["matched_changes"], 0)

    def test_manual_prompt_review_ignores_exact_new_and_unchanged_cloze_prompts(self):
        page, loc = self.page, self.page.locator
        loc("#pasteSummary").click()
        loc("#sourceText").fill("问：真空？答：光\n问：bank？答：河岸\n色彩是 {{c2::红色::颜色}}")
        loc("#previousLabel").click()
        old = "问：light？答：光\n问：bank？答：银行\n色彩是 {{c2::蓝色::颜色}}"
        loc("#previousFiles").set_input_files(dict(name="旧.txt", mimeType="text/plain", buffer=old.encode()))
        loc("#updateAnswers").check()
        loc("#updateClozeAnswers").check()
        loc("#checkBtn").click()
        loc("#editBeforeExport").click()
        loc("#noteFront").fill("light？")
        loc("#nextNote").click()
        loc("#noteFront").fill("river bank？")
        loc("#nextNote").click()
        loc("#noteFront").fill("色彩是 {{c2::紫色::颜色}}")
        with page.expect_response("**/upload") as reply:
            loc("#saveNotes").click()
        self.assertTrue(reply.value.ok)
        result = reply.value.json()
        self.assertEqual(result["stats"]["matched_changes"], 1)
        self.assertEqual(result["stats"]["previous_matches"], 2)
        self.assertNotIn("蓝色", str(result))
        self.assertNotIn("紫色", str(result))

    def test_unbound_draft_targets_the_edited_question_and_never_shows_a_stale_answer(self):
        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 650})
        source = "问：bank？答：河岸\n问：apple？答：苹果"
        old = "问：bank？答：银行\n问：light？答：光线"
        client = app.test_client()
        previous = client.post("/upload", data=dict(text=old)).get_json()
        before = client.post("/editor", data=dict(text=source)).get_json()
        entry = dict(index=0, original=dict(before["notes"][0], include=True),
                     front="light？", back="浅色", include=True)
        draft = dict(format="anki-card-generator/edits-v2", batch_key=before["batch_key"], count=2, entries=[entry])
        loc("#pasteSummary").click()
        loc("#sourceText").fill(source)
        loc("#previousLabel").click()
        loc("#previousFiles").set_input_files(self.root / "output" / previous["files"]["apkg"])
        loc("#updateAnswers").check()
        loc("#changesOnly").check()
        loc("#previousOriginal").set_input_files(dict(name="原稿.txt", mimeType="text/plain", buffer=old.encode()))
        loc("#checkBtn").click()
        loc("#editBeforeExport").click()
        loc("#draftTools summary").click()
        loc("#draftFile").set_input_files(dict(name="旧.json", mimeType="application/json",
                                              buffer=json.dumps(draft).encode()))
        loc("#draftStatus").filter(has_text="已恢复 1 条").wait_for()
        self.assertEqual(loc("#oldAnswer").inner_text(), "")
        page.route("**/editor/draft-answers", lambda r: r.abort(), times=1)
        loc("#saveNotes").click()
        loc("#confirmDraftAnswer").wait_for()
        self.assertFalse(loc("#confirmDraftAnswer").is_checked())
        self.assertIn("未能读取", loc("#oldAnswerSource").inner_text())
        self.assertNotIn("银行", loc("#editor").inner_text())
        self.assertEqual(loc("#noteBack").input_value(), "浅色")
        loc("#saveNotes").click()
        loc("#oldAnswer").filter(has_text="光线").wait_for()
        self.assertIn("改题后", loc("#oldAnswerSource").inner_text())
        self.assertNotIn("银行", loc("#editor").inner_text())
        with page.expect_download() as backup:
            loc("#exportDraft").click()
        exported = json.loads(backup.value.path().read_bytes())
        self.assertNotIn("光线", str(exported))
        self.assertNotIn("银行", str(exported))
        loc("#confirmDraftAnswer").check()
        with page.expect_response("**/upload") as reply:
            loc("#saveNotes").click()
        self.assertEqual(reply.value.json()["stats"]["answers_revised"], 1)
        loc("#editor").wait_for(state="hidden")
        self.assertEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_text_comparison_keeps_legacy_draft_approval_and_separate_choice_distinct(self):
        page, loc = self.page, self.page.locator
        source = "问：bank？答：河岸\n问：apple？答：苹果"
        before = app.test_client().post("/editor", data=dict(text=source)).get_json()
        entry = dict(index=0, original=dict(before["notes"][0], include=True),
                     front="bank？", back="河畔", include=True)
        draft = dict(format="anki-card-generator/edits-v2", batch_key=before["batch_key"], count=2, entries=[entry])
        loc("#pasteSummary").click()
        loc("#sourceText").fill(source)
        loc("#previousLabel").click()
        loc("#previousFiles").set_input_files(dict(name="旧.txt", mimeType="text/plain", buffer="问：bank？答：银行".encode()))
        loc("#updateAnswers").check()
        loc("#checkBtn").click()
        loc("#editBeforeExport").click()
        loc("#draftTools summary").click()
        loc("#draftFile").set_input_files(dict(name="改答.json", mimeType="application/json",
                                              buffer=json.dumps(draft).encode()))
        loc("#draftStatus").filter(has_text="已恢复 1 条").wait_for()
        with page.expect_response("**/upload") as blocked:
            loc("#saveNotes").click()
        self.assertEqual(blocked.value.status, 400)
        loc("#confirmDraftAnswer").wait_for()
        self.assertEqual(loc("#oldAnswer").inner_text(), "银行")
        self.assertIn("推算", loc("#draftAnswerHint").inner_text())
        self.assertFalse(loc("#confirmDraftAnswer").is_checked())
        loc("#separateAnswer").check()
        self.assertFalse(loc("#confirmDraftAnswer").is_visible())
        with page.expect_response("**/upload") as applied:
            loc("#saveNotes").click()
        self.assertEqual(applied.value.json()["preview"][0]["answer_status"], "separate")

    def test_unbound_legacy_draft_reviews_only_inferred_overwrites_and_forgets_approval(self):
        from core.package_index import recover_reference

        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 615})
        source = "问：bank？答：河岸\n问：apple？答：苹果\n城市 {{c2::台北}}，洲名 {{c5::亚洲}}。"
        other = "问：bank？答：银行"
        client = app.test_client()

        def package(answer):
            data = client.post("/upload", data=dict(text=answer, bidirectional="true")).get_json()
            return self.root / "output" / data["files"]["apkg"]

        wrong, right = package(other), package("问：bank？答：河岸")
        compact = self.root / "其他.ankiref"
        compact.write_bytes(recover_reference([wrong], compact=True)[0])

        def start(prior, file, *, proof=False):
            page.reload()
            loc("#pasteSummary").click()
            loc("#sourceText").fill(source)
            loc("#bidirectional").check()
            loc("#previousLabel").click()
            loc("#previousFiles").set_input_files(prior)
            loc("#updateAnswers").check()
            loc("#changesOnly").check()
            if proof:
                loc("#previousOriginal").set_input_files({
                    "name": "旧.txt", "mimeType": "text/plain", "buffer": other.encode()})
            loc("#checkBtn").click()
            loc("#editBeforeExport").click()
            loc("#draftTools summary").click()
            loc("#draftFile").set_input_files(file)
            loc("#draftStatus").filter(has_text="已恢复 1 条").wait_for()

        def save(status):
            with page.expect_response("**/upload") as reply:
                loc("#saveNotes").click()
            self.assertEqual(reply.value.status, status)
            return reply.value.json()

        def blocked():
            result = save(400)
            self.assertEqual((result["field"], result["note_index"]), ("draft_answer", 0))
            self.assertNotIn("files", result)
            self.assertTrue(loc("#confirmDraftAnswer").evaluate("el => el === document.activeElement"))
            self.assertFalse(loc("#confirmDraftAnswer").is_checked())
            self.assertEqual(loc("#materialScope").input_value(), "draft-answers")

        # 旧版仅保存原题和编辑后的答案，无法知道是否选过另一个词义。
        editor = client.post("/editor", data=dict(text=source, bidirectional="true")).get_json()
        entry = dict(index=0, original=dict(editor["notes"][0], include=True),
                     front="bank？", back="河畔", include=True)
        file = self.root / "v2.json"
        file.write_text(json.dumps(dict(format="anki-card-generator/edits-v2", batch_key=editor["batch_key"],
                                       count=3, entries=[entry])), encoding="utf-8")
        start(wrong, file)
        blocked()
        self.assertIn("索引不含旧答案", loc("#oldAnswerSource").inner_text())
        loc("#includeNote").uncheck()
        self.assertEqual([n["index"] for n in save(200)["preview"]], [1, 2])
        start(compact, file, proof=True)
        blocked()
        self.assertEqual(loc("#oldAnswer").inner_text(), "银行")
        loc("#confirmDraftAnswer").check()
        loc("#noteBack").fill("堤岸")
        blocked()
        loc("#confirmDraftAnswer").check()
        with page.expect_download() as saved:
            loc("#exportDraft").click()
        later = saved.value.path()
        self.assertIn("堤岸", later.read_text(encoding="utf-8"))
        self.assertNotIn("银行", str(json.loads(later.read_bytes())))
        self.assertEqual(save(200)["stats"]["matched_changes"], 1)
        start(compact, later, proof=True)
        blocked()
        loc("#separateAnswer").check()
        self.assertEqual(save(200)["stats"]["previous_matches"], 0)
        # 原文完整吻合，或草稿已导入过，都无需多确认一次。
        start(right, file)
        self.assertEqual(save(200)["stats"]["matched_changes"], 1)
        start(package("问：bank？答：河畔"), file)
        self.assertEqual(save(200)["stats"]["unchanged_notes"], 1)
        self.assertEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_unique_old_answer_in_an_edit_draft_cannot_silently_switch_meanings(self):
        from core.package_index import recover_reference

        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 650})
        shore = "问：bank？答：河岸"
        apple = "问：apple？答：苹果"
        mixed = "城市 {{c2::台北}}，洲名 {{c5::亚洲}}。"

        def package(text):
            data = app.test_client().post("/upload", data=dict(text=text, bidirectional="true")).get_json()
            return self.root / "output" / data["files"]["apkg"]

        right, wrong = package(shore), package("问：bank？答：银行")
        other = self.root / "其他.ankiref"
        other.write_bytes(recover_reference([wrong], compact=True)[0])

        def start(prior, backup=None):
            page.reload()
            loc("#pasteSummary").click()
            rows = [apple, shore, mixed] if backup else [shore, apple, mixed]
            loc("#sourceText").fill("\n".join(rows))
            loc("#bidirectional").check()
            loc("#previousLabel").click()
            loc("#previousFiles").set_input_files(prior)
            loc("#updateAnswers").check()
            loc("#changesOnly").check()
            loc("#checkBtn").click()
            loc("#editBeforeExport").click()
            loc("#draftTools summary").click()
            if backup:
                loc("#matchDraft").check()
                loc("#draftFile").set_input_files(backup)
                loc("#draftStatus").filter(has_text="已恢复 1 条").wait_for()
                self.assertEqual(loc("#noteBack").input_value(), "河畔")

        start(right)
        loc("#noteBack").fill("河畔")
        with page.expect_download() as down:
            loc("#exportDraft").click()
        draft = self.root / "河畔.json"
        down.value.save_as(draft)
        for prior in (wrong, other):
            start(prior, draft)
            with page.expect_response("**/upload") as blocked:
                loc("#saveNotes").click()
            self.assertEqual(blocked.value.status, 400)
            self.assertEqual(blocked.value.json()["note_index"], 1)
            self.assertNotIn("files", blocked.value.json())
            self.assertIn("旧答", loc("#editorError").inner_text())
            self.assertEqual(loc("#noteBack").input_value(), "河畔")
            loc("#includeNote").uncheck()
            with page.expect_response("**/upload") as kept:
                loc("#saveNotes").click()
            self.assertEqual([v["index"] for v in kept.value.json()["preview"]], [0, 2])
            self.assertNotIn(b"answer_checks", kept.value.request.post_data_buffer)
        start(right, draft)
        with page.expect_response("**/upload") as applied:
            loc("#saveNotes").click()
        self.assertEqual(applied.value.status, 200)
        self.assertEqual(applied.value.json()["stats"]["matched_changes"], 1)
        self.assertNotIn("河岸", str(applied.value.json()))
        self.assertEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_reincluding_unedited_original_from_draft_still_checks_old_meaning(self):
        from core.package_index import recover_reference

        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 568})
        bank, shore = "问：bank？答：银行", "问：bank？答：河岸"

        def package(text):
            first = app.test_client().post("/upload", data=dict(text=text, bidirectional="true")).get_json()
            return self.root / "output" / first["files"]["apkg"]

        both, wrong = package(bank + "\n" + shore), package(bank)
        compact = self.root / "仅银行.ankiref"
        compact.write_bytes(recover_reference([wrong], compact=True)[0])

        def open_batch(prior, draft=None):
            page.reload()
            loc("#pasteSummary").click()
            loc("#sourceText").fill(shore + "\n问：apple？答：苹果")
            loc("#bidirectional").check()
            loc("#previousLabel").click()
            loc("#previousFiles").set_input_files(prior)
            loc("#updateAnswers").check()
            loc("#changesOnly").check()
            loc("#checkBtn").click()
            loc("#editBeforeExport").click()
            loc("#draftTools summary").click()
            if draft:
                loc("#draftFile").set_input_files(draft)
                loc("#draftStatus").filter(has_text="已恢复 1 条").wait_for()

        def save(name):
            with page.expect_download() as result:
                loc("#exportDraft").click()
            result.value.save_as(self.root / name)
            return self.root / name

        def blocked():
            with page.expect_response("**/upload") as result:
                loc("#saveNotes").click()
            self.assertEqual(result.value.status, 400)
            self.assertIn(b"answer_checks", result.value.request.post_data_buffer)
            self.assertNotIn("files", result.value.json())
            self.assertEqual(loc("#noteBack").input_value(), "河岸")
            self.assertEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

        open_batch(both)
        loc("#includeNote").uncheck()
        first = save("排除.json")
        old_key = json.loads(first.read_bytes())["entries"][0]["original_check"]
        open_batch(wrong, first)
        self.assertFalse(loc("#includeNote").is_checked())
        loc("#includeNote").check()
        blocked()
        second = save("重新勾选.json")
        self.assertEqual(json.loads(second.read_bytes())["entries"][0]["original_check"], old_key)
        self.assertNotIn("银行", second.read_text("utf-8"))
        open_batch(compact, second)
        blocked()
        loc("#includeNote").uncheck()
        with page.expect_response("**/upload") as remaining:
            loc("#saveNotes").click()
        self.assertEqual([n["index"] for n in remaining.value.json()["preview"]], [1])
        self.assertNotIn(b"answer_checks", remaining.value.request.post_data_buffer)
        loc("#openEditor").click()
        loc("#includeAll").click()
        blocked()
        open_batch(both, second)
        with page.expect_response("**/upload") as valid:
            loc("#saveNotes").click()
        self.assertEqual(valid.value.status, 200)
        self.assertEqual(valid.value.json()["stats"]["unchanged_notes"], 1)
        self.assertEqual([n["index"] for n in valid.value.json()["preview"]], [1])

    def test_refreshing_mixed_clozes_keeps_excluded_qa_target_on_reference_change(self):
        page, loc = self.page, self.page.locator

        def package(text):
            result = app.test_client().post("/upload", data=dict(text=text)).get_json()
            return self.root / "output" / result["files"]["apkg"]

        old = package("问：bank？答：银行\n问：bank？答：河岸")
        wrong = package("问：bank？答：银行")
        loc("#pasteSummary").click()
        loc("#sourceText").fill("问：bank？答：河岸\n城市 {{c2::台北}}，洲名 {{c5::亚洲}}。")
        loc("#previousLabel").click()
        loc("#previousFiles").set_input_files(old)
        loc("#updateAnswers").check()
        loc("#changesOnly").check()
        loc("#checkBtn").click()
        loc("#editBeforeExport").click()
        loc("#editor").wait_for()
        self.assertEqual(loc("#noteBack").input_value(), "河岸")
        self.assertTrue(loc("#includeNote").is_checked())
        loc("#includeNote").uncheck()
        with page.expect_response("**/upload") as first:
            loc("#saveNotes").click()
        self.assertEqual([n["index"] for n in first.value.json()["preview"]], [1])
        loc("#backupApplied").wait_for()
        loc("#clearPrevious").click()
        loc("#previousFiles").set_input_files(wrong)
        loc("#updateAnswers").check()
        loc("#changesOnly").check()
        with page.expect_response("**/upload") as result:
            loc("#generateBtn").click()
        self.assertEqual([n["index"] for n in result.value.json()["preview"]], [1])
        self.assertNotIn(b"answer_checks", result.value.request.post_data_buffer)
        loc("#openEditor").click()
        loc("#oldAnswerSource").filter(has_text="草稿曾匹配同题旧答").wait_for()
        self.assertFalse(loc("#includeNote").is_checked())
        loc("#includeAll").click()
        loc("#resetNote").click()
        with page.expect_response("**/upload") as blocked:
            loc("#saveNotes").click()
        self.assertEqual(blocked.value.status, 400)
        self.assertIn(b"answer_checks", blocked.value.request.post_data_buffer)
        self.assertNotIn("files", blocked.value.json())
        loc("#separateAnswer").check()
        with page.expect_response("**/upload") as added:
            loc("#saveNotes").click()
        self.assertEqual(added.value.status, 200)
        self.assertNotIn(b"answer_checks", added.value.request.post_data_buffer)
        self.assertEqual(added.value.json()["stats"]["matched_changes"], 0)

    def test_replacing_the_reference_cannot_redirect_an_unchanged_verified_answer(self):
        page, loc = self.page, self.page.locator

        def package(text):
            first = app.test_client().post("/upload", data=dict(text=text)).get_json()
            return self.root / "output" / first["files"]["apkg"]

        full = package("问：bank？答：银行\n问：bank？答：河岸")
        wrong = package("问：bank？答：银行")
        loc("#pasteSummary").click()
        loc("#sourceText").fill("问：bank？答：堤岸\n问：apple？答：苹果")
        loc("#previousLabel").click()
        loc("#previousFiles").set_input_files(full)
        loc("#updateAnswers").check()
        loc("#changesOnly").check()
        loc("#checkBtn").click()
        loc("#editBeforeExport").click()
        loc("#noteBack").fill("河岸")
        loc("#saveNotes").click()
        loc("#backupApplied").wait_for()
        loc("#clearPrevious").click()
        loc("#previousFiles").set_input_files(wrong)
        loc("#updateAnswers").check()
        loc("#changesOnly").check()
        for button, path in (("#checkBtn", "/check"), ("#generateBtn", "/upload")):
            with page.expect_response("**" + path) as result:
                loc(button).click()
            self.assertEqual(result.value.status, 400)
            self.assertIn(b"answer_checks", result.value.request.post_data_buffer)
            self.assertNotIn(b"restored_edits", result.value.request.post_data_buffer)
        loc("#matchEdits").click()
        loc("#oldAnswerSource").filter(has_text="草稿曾匹配同题旧答").wait_for()
        self.assertEqual(loc("#noteBack").input_value(), "河岸")
        loc("#includeNote").uncheck()
        with page.expect_response("**/upload") as remaining:
            loc("#saveNotes").click()
        self.assertEqual([n["index"] for n in remaining.value.json()["preview"]], [1])
        self.assertNotIn(b"answer_checks", remaining.value.request.post_data_buffer)
        self.assertNotIn("河岸".encode(), remaining.value.request.post_data_buffer)
        loc("#openEditor").click()
        loc("#includeNote").check()
        with page.expect_response("**/upload") as mismatch:
            loc("#saveNotes").click()
        self.assertEqual(mismatch.value.status, 400)
        self.assertEqual(mismatch.value.json()["field"], "answer_link")

    def test_switching_reference_after_reset_keeps_the_target_of_an_exact_manual_match(self):
        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 568})
        old = "问：bank？答：银行\n问：bank？答：河岸"
        first = app.test_client().post("/upload", data=dict(text=old, bidirectional="true")).get_json()
        package = self.root / "output" / first["files"]["apkg"]
        loc("#pasteSummary").click()
        loc("#sourceText").fill("问：bank？答：堤岸")
        loc("#bidirectional").check()
        loc("#previousLabel").click()
        loc("#previousFiles").set_input_files(package)
        loc("#updateAnswers").check()
        loc("#changesOnly").check()
        loc("#checkBtn").click()
        loc("#editBeforeExport").click()
        loc("#noteBack").fill("河岸")
        loc("#saveNotes").click()
        loc("#openEditor").click()
        loc("#resetNote").click()
        self.assertEqual(loc("#noteBack").input_value(), "堤岸")
        with page.expect_response("**/upload") as applied:
            loc("#saveNotes").click()
        self.assertTrue(applied.value.json()["preview"][0]["matched_edit"])
        loc("#editor").wait_for(state="hidden")
        self.assertTrue(loc("#backupApplied").is_visible())
        with page.expect_download() as dl:
            loc("#backupApplied").click()
        saved = json.loads(dl.value.path().read_bytes())
        self.assertTrue(saved["entries"][0]["answer_link"])
        self.assertNotIn("河岸", str(saved))

        loc("#clearPrevious").click()
        loc("#previousFiles").set_input_files(package)
        loc("#updateAnswers").check()
        loc("#changesOnly").check()
        self.assertTrue(loc("#matchEdits").is_visible())
        for action, path in (("#checkBtn", "/check"), ("#generateBtn", "/upload")):
            with page.expect_response("**" + path) as failed:
                loc(action).click()
            self.assertEqual(failed.value.status, 400)
            self.assertEqual(failed.value.json()["field"], "answer_link")
            self.assertNotIn("河岸".encode(), failed.value.request.post_data_buffer)
            self.assertTrue(loc("#comparisonNotice").is_visible())
        loc("#matchEdits").click()
        loc("#answerLinkHint").filter(has_text="未核实的选择无法导出").wait_for()
        loc("#cancelEdit").click()
        loc("#previousOriginal").set_input_files({
            "name": "旧答.txt", "mimeType": "text/plain", "buffer": "问：bank？答：河岸".encode()})
        for action, path in (("#checkBtn", "/check"), ("#generateBtn", "/upload"), ("#generateBtn", "/upload")):
            with page.expect_response("**" + path) as result:
                loc(action).click()
            self.assertTrue(result.value.ok, result.value.json().get("error"))
            stats = result.value.json()["stats"]
            self.assertEqual((stats["answer_links"], stats["matched_changes"], stats["cards_generated"]), (1, 1, 2))
        with page.expect_download() as again:
            loc("#backupApplied").click()
        self.assertEqual(json.loads(again.value.path().read_bytes()), saved)
        with page.expect_download() as updated:
            loc("#batchReference a").first.click()
        cumulative = self.root / "新对照.ankiref"
        updated.value.save_as(cumulative)
        loc("#clearPrevious").click()
        loc("#previousFiles").set_input_files(cumulative)
        loc("#updateAnswers").check()
        loc("#changesOnly").check()
        with page.expect_response("**/upload") as exact:
            loc("#generateBtn").click()
        self.assertTrue(exact.value.json()["no_changes"])
        loc("#openEditor").click()
        loc("#editor").wait_for()
        self.assertTrue(loc("#answerLinkBlock").is_hidden())
        loc("#noteBack").fill("河边")
        with page.expect_response("**/upload") as latest:
            loc("#saveNotes").click()
        self.assertTrue(latest.value.ok, latest.value.json().get("error"))
        self.assertEqual(latest.value.json()["stats"]["matched_changes"], 1)
        self.assertNotIn(b"answer_links", latest.value.request.post_data_buffer)
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_review_unmerged_answers_before_export_without_revealing_old_choices_or_saving_status(self):
        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 580})
        old = "问：color？答：颜包\n问：bank？答：银行\n问：bank？答：河岸"
        loc("#pasteSummary").click()
        loc("#sourceText").fill("问：color？答：颜色\n问：bank？答：储蓄所\n问：bank？答：河堤")
        loc("#previousLabel").click()
        loc("#previousFiles").set_input_files({"name": "旧.txt", "mimeType": "text/plain", "buffer": old.encode()})
        loc("#updateAnswers").check()
        loc("#checkBtn").click()
        loc("#checkResult").filter(has_text="同题多答未合并 2 条").wait_for()
        with page.expect_response("**/editor") as result:
            loc("#editBeforeExport").click()
        data = result.value.json()
        self.assertEqual(data["unmerged_answers"], {str(i): {"answer_status": "ambiguous"} for i in [1, 2]})
        self.assertNotIn("银行", str(data))
        self.assertNotIn("河岸", str(data))
        self.assertEqual(loc("#oldAnswer").inner_text(), "颜包")
        loc("#materialScope").select_option(label="原稿未合并（2 条）")
        self.assertIn("同题多答未合并", loc("#oldAnswerSource").inner_text())
        self.assertIn("复习记录留在旧卡", loc("#oldAnswerSource").inner_text())
        self.assertEqual(loc("#oldAnswer").text_content(), "")
        self.assertTrue(loc("#separateAnswerBlock").is_hidden())
        self.assertEqual(loc("#noteBack").input_value(), "储蓄所")
        loc("#includeNote").uncheck()
        loc("#nextNote").click()
        self.assertEqual(loc("#noteBack").input_value(), "河堤")
        self.assertTrue(loc("#nextNote").is_disabled())
        loc("#draftTools summary").click()
        with page.expect_download() as dl:
            loc("#exportDraft").click()
        saved = json.loads(dl.value.path().read_bytes())
        for private in ("银行", "河岸", "颜包", "unmerged", "ambiguous"):
            self.assertNotIn(private, str(saved))
        with page.expect_response("**/upload") as export:
            loc("#saveNotes").click()
        info = export.value.json()
        self.assertEqual([row.get("answer_status") for row in info["preview"]], ["revised", "ambiguous"])
        self.assertEqual(info["stats"]["answer_conflicts"], 1)
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_manual_concept_copy_survives_draft_restore_with_original_reference(self):
        page, loc = self.page, self.page.locator
        text = "光合作用是植物制造有机物的过程。"
        backup = self.root / "概念卡草稿.json"

        def edit():
            loc("#pasteSummary").click()
            loc("#sourceText").fill(text)
            loc('input[value="qa"]').uncheck()
            loc('input[value="cloze"]').uncheck()
            loc("#previousLabel").click()
            loc("#previousFiles").set_input_files({"name": "旧.txt", "mimeType": "text/plain", "buffer": text.encode()})
            loc("#checkBtn").click()
            loc("#editBeforeExport").click()
            loc("#noteInfo").filter(has_text="原稿已匹配旧卡").wait_for()
            loc("#draftTools summary").click()

        edit()
        self.assertIn("概念", loc("#noteInfo").inner_text())
        loc("#noteBack").fill("植物利用光能合成糖类。")
        loc("#separateAnswer").check()
        with page.expect_download() as item:
            loc("#exportDraft").click()
        item.value.save_as(backup)
        page.reload()
        edit()
        loc("#draftFile").set_input_files(backup)
        loc("#draftStatus").filter(has_text="已恢复 1 条修改").wait_for()
        self.assertTrue(loc("#separateAnswer").is_checked())
        with page.expect_response("**/upload") as response:
            loc("#saveNotes").click()
        result = response.value.json()
        self.assertEqual((result["preview"][0]["type"], result["preview"][0]["answer_status"]), ("concept", "separate"))
        self.assertEqual(result["stats"]["previous_matches"], 0)

    def test_original_match_can_be_kept_before_or_after_export_without_enabling_prompt_updates(self):
        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 580})
        text = "问：bank？答：银行\n地名 {{c2::Paris}} 和 {{c5::London}}"
        loc("#pasteSummary").click()
        loc("#sourceText").fill(text)
        loc("#previousLabel").click()

        def previous(body):
            loc("#previousFiles").set_input_files({"name": "旧.txt", "mimeType": "text/plain", "buffer": body.encode()})

        previous(text)
        loc("#checkBtn").click()
        loc("#editBeforeExport").click()
        loc("#noteInfo").filter(has_text="原稿已匹配旧卡").wait_for()
        self.assertTrue(loc("#oldAnswerBlock").is_hidden())
        self.assertFalse(loc("#separateAnswer").is_checked())
        loc("#noteBack").fill("河岸")
        loc("#nextNote").click()
        self.assertIn("原稿已匹配旧卡", loc("#noteInfo").inner_text())
        loc("#noteFront").fill("地名 {{c2::Oslo}} 和 {{c5::Kyoto}}")
        loc("#separateAnswer").check()
        loc("#saveNotes").click()
        loc(".preview-footer").filter(has_text="手工修改将更新旧卡").wait_for()
        loc("#openEditor").click()
        loc("#previousNote").click()
        loc("#separateAnswer").check()
        with page.expect_response("**/upload") as response:
            loc("#saveNotes").click()
        self.assertEqual(response.value.json()["stats"]["separate_answers"], 2)
        self.assertNotIn("银行", loc("#result").inner_text())
        loc("#clearPrevious").click()
        previous("问：其他？答：旧答")
        with page.expect_response("**/upload"):
            loc("#generateBtn").click()
        loc("#openEditor").click()
        loc("#noteBack").wait_for()
        self.assertNotIn("原稿已匹配旧卡", loc("#noteInfo").inner_text())
        self.assertTrue(loc("#separateAnswer").is_checked())
        loc("#resetNote").click()
        self.assertTrue(loc("#separateAnswerBlock").is_hidden())

    def test_reinclude_two_manual_matches_and_choose_which_one_keeps_the_old_scores(self):
        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 568})
        loc("#pasteSummary").click()
        loc("#sourceText").fill("问：术语甲？答：原甲\n问：术语乙？答：原乙")
        loc("#previousLabel").click()
        loc("#previousFiles").set_input_files({"name": "旧题.txt", "mimeType": "text/plain",
                                               "buffer": "问：bank？答：河岸".encode()})
        loc("#generateBtn").click()

        def match():
            loc("#noteFront").fill("bank？")
            loc("#noteBack").fill("河岸")
            loc("#saveNotes").click()
            loc("#editor").wait_for(state="hidden")

        loc("#openEditor").click()
        match()
        loc("#openEditor").click()
        loc("#includeNote").uncheck()
        loc("#nextNote").click()
        match()
        loc("#openEditor").click()
        loc("#previousNote").click()
        loc("#includeNote").check()
        loc("#noteBack").fill("岸边")
        loc("#nextNote").click()
        loc("#noteBack").fill("河堤")
        loc("#saveNotes").click()
        loc("#separateAnswer:focus[aria-invalid=true]").wait_for()
        self.assertIn("曾匹配同一张旧卡", loc("#editorError").inner_text())
        loc("#duplicateNote").filter(has_text="第 1 条").click()
        self.assertEqual(loc("#noteBack").input_value(), "岸边")
        loc("#separateAnswer").check()
        self.assertTrue(loc("#duplicateNote").is_hidden())
        with page.expect_response("**/upload") as response:
            loc("#saveNotes").click()
        first, second = response.value.json()["preview"]
        self.assertEqual(first["answer_status"], "separate")
        self.assertTrue(second["matched_edit"])
        self.assertNotIn("河岸", str(response.value.json()))

    def test_verified_manual_match_overrides_original_ambiguity_and_allows_separate_answer(self):
        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 580})
        old = "问：bank？答：银行\n问：bank？答：河岸\n问：color？答：颜色"
        loc("#pasteSummary").click()
        loc("#sourceText").fill("问：bank？答：堤岸\n问：color？答：颜色")
        loc("#previousLabel").click()
        loc("#previousFiles").set_input_files({"name": "旧.txt", "mimeType": "text/plain", "buffer": old.encode()})
        loc("#updateAnswers").check()
        loc("#checkBtn").click()
        loc("#editBeforeExport").click()
        loc("#oldAnswerSource").filter(has_text="同题多答未合并").wait_for()

        def apply():
            with page.expect_response("**/upload") as request:
                loc("#saveNotes").click()
            loc("#editor").wait_for(state="hidden")
            data = request.value.json()
            self.assertNotIn("河岸", str(data))
            return data["preview"][0]

        loc("#noteBack").fill("河岸")
        self.assertTrue(apply()["previous_match"])
        loc("#openEditor").click()
        loc("#materialScope").select_option(label="上次编辑已匹配旧卡（1 条）")
        self.assertNotIn("原稿未合并", loc("#materialScope").inner_text())
        loc("#resetNote").click()
        self.assertIn("完整匹配旧卡", loc("#oldAnswerSource").inner_text())
        self.assertNotIn("单独保留", loc("#oldAnswerSource").inner_text())
        self.assertTrue(loc("#separateAnswerBlock").is_visible())
        self.assertEqual(loc("#noteBack").input_value(), "堤岸")
        update = apply()
        self.assertTrue(update["matched_edit"])
        self.assertNotIn("manual_edit", update)
        loc(".preview-footer").filter(has_text="将更新上次编辑匹配的旧卡").wait_for()
        loc("#openEditor").click()
        loc("#separateAnswer").check()
        loc("#draftTools summary").click()
        with page.expect_download() as event:
            loc("#exportDraft").click()
        entry, = json.loads(event.value.path().read_bytes())["entries"]
        self.assertTrue(entry["separate"])
        self.assertNotIn("河岸", str(entry))
        independent = apply()
        self.assertFalse(independent["previous_match"])
        self.assertEqual(independent["answer_status"], "separate")
        self.assertNotIn("matched_edit", independent)
        loc("#openEditor").click()
        loc("#oldAnswerSource").filter(has_text="同题多答未合并").wait_for()
        self.assertTrue(loc("#separateAnswer").is_checked())
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_inferred_pdf_and_blank_matches_can_be_excluded_or_rechecked_with_the_real_package(self):
        import io
        from test_pdf_recovery import SCAN, synthetic_pdf

        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 568})
        text = "问：词义？答：银行\n仪表 ___ 和 ___ 答案：12 mV ±5%、12mV±5%"
        pdf = synthetic_pdf([SCAN])
        result = app.test_client().post("/upload", data=dict(
            file=(io.BytesIO(pdf), "测试.pdf"),
            page_texts=json.dumps([dict(file=1, page=1, text=text)]))).get_json()
        loc("#fileInput").set_input_files(dict(name="测试.pdf", mimeType="application/pdf", buffer=pdf))
        loc(".page-text-open").click()
        loc("#pageTextValue").fill(text.replace("银行", "河岸") + "\n问：新题？答：月份")
        loc("#applyPageText").click()
        loc("#previousLabel").click()
        loc("#previousFiles").set_input_files(dict(name="摘录.txt", mimeType="text/plain", buffer=text.encode()))
        loc("#updateAnswers").check()
        loc("#checkBtn").click()
        loc("#editBeforeExport").click()
        info, scope = loc("#noteInfo"), loc("#materialScope")
        info.filter(has_text="缺少原页码").wait_for()
        self.assertEqual(loc("#oldAnswer").inner_text(), "银行")
        scope.select_option(label="需核对旧版来源（2 条）")
        loc("#nextNote").click()
        self.assertIn("原页码", info.inner_text())
        self.assertIn("无法确认上次的填空分组", info.inner_text())
        self.assertNotIn("原稿已匹配旧卡", info.inner_text())
        self.assertNotIn("mV", info.inner_text())
        loc("#excludeMatches").click()
        self.assertFalse(loc("#includeNote").is_checked())
        with page.expect_response("**/upload") as selected:
            loc("#saveNotes").click()
        loc("#editor").wait_for(state="hidden")
        self.assertEqual(selected.value.json()["stats"]["notes_generated"], 1)
        self.assertNotIn("material_checks", selected.value.json()["stats"])
        self.assertNotIn("银行", loc("#result").inner_text())
        loc("#openEditor").click()
        info.filter(has_text="缺少原页码").wait_for()
        self.assertFalse(loc("#includeNote").is_checked())
        loc("#cancelEdit").click()
        loc("#clearPrevious").click()
        loc("#previousFiles").set_input_files(self.root / "output" / result["files"]["apkg"])
        loc("#updateAnswers").check()
        loc("#checkBtn").click()
        loc("#checkResult").filter(has_text="已计入应用过的编辑和排除项").wait_for()
        with page.expect_response("**/upload") as regenerated:
            loc("#generateBtn").click()
        self.assertEqual(regenerated.value.json()["stats"]["notes_generated"], 1)
        loc("#openEditor").click()
        scope.select_option(label="已排除（2 条）")
        loc("#oldAnswerSource").filter(has_text="旧版卡包").wait_for()
        self.assertFalse(loc("#includeNote").is_checked())
        self.assertNotIn("需核对旧版来源", scope.inner_text())
        self.assertNotIn("缺少原页码", info.inner_text())
        loc("#nextNote").click()
        self.assertIn("原稿已匹配旧卡", info.inner_text())
        self.assertNotIn("无法确认上次的填空分组", info.inner_text())
        self.assertFalse(loc("#includeNote").is_checked())
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_review_inferred_blank_groups_without_revealing_answers_or_warning_for_the_unaffected_row(self):
        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 568})
        raw = "普通 ___ 和 ___ 答案：35 V、12 mV\n仪表 ___ 和 ___ 答案：12 mV ±5%、12mV±5%"
        loc("#pasteSummary").click()
        loc("#sourceText").fill(raw)
        loc("#previousLabel").click()
        loc("#previousFiles").set_input_files(dict(name="旧.txt", mimeType="text/plain", buffer=raw.encode()))
        loc("#checkBtn").click()
        loc("#checkResult").filter(has_text="旧编号").wait_for()
        loc("#generateBtn").click()
        loc("#sourceConflicts").filter(has_text="1 条下划线题").wait_for()
        loc("#previousMatchFilter").select_option("material")
        self.assertEqual(loc(".preview-card-front").all_text_contents(), ["仪表 ［…］ 和 ［…］"])
        self.assertIn("核对旧填空分组", loc(".preview-card-type").inner_text())
        self.assertNotIn("mV", loc("#result").inner_text())
        cancelled = []
        page.once("dialog", lambda d: (cancelled.append(d.message), d.dismiss()))
        loc("#downloadButtons a").first.click()
        self.assertIn("旧编号", cancelled[0])
        self.assertNotIn("mV", cancelled[0])
        loc("#previousMatchFilter").select_option("")
        loc("#questionSearch").fill("普通")
        loc("#saveSelection").click()
        with page.expect_download():
            loc("#selectionDownloads a").first.click()
        self.assertNotIn("旧编号", loc("#selectionStatus").inner_text())
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_verified_unit_spacing_review_never_overwrites_edits_and_can_be_undone(self):
        import io

        from test_pdf_recovery import SCAN, synthetic_pdf

        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 568})
        pdf = synthetic_pdf([SCAN])
        old = ("𠀀路 {{c2::5.74::值}} V / m、{{c3::6}}V /m、{{c4::7}} V/ m、"
               "{{c2::5.74::值}}V/m、{{c6::9}} V / m")
        new = ("𠀀路 {{c2::5.74::值}}V/m、{{c3::6}} V/m、{{c4::7}}V/m、"
               "{{c2::5.74::值}} V / m、{{c6::9}}V/m")
        files = app.test_client().post("/upload", data=dict(
            file=(io.BytesIO(pdf), "练习.pdf"), save_original="true",
            page_texts=json.dumps([dict(file=1, page=1, text=old + "\n长度 ___ cm。答：12")]))).get_json()["files"]
        loc("#fileInput").set_input_files(dict(name="练习.pdf", mimeType="application/pdf", buffer=pdf))
        loc("#fileList .page-text-open").click()
        loc("#pageTextValue").fill(new + "\n长度 {{c1::12}}cm。")
        loc("#applyPageText").click()
        loc("#previousLabel").click()
        loc("#previousFiles").set_input_files(self.root / "output" / files["apkg"])
        loc("#updateClozeAnswers").check()
        loc("#previousOriginal").set_input_files(self.root / "output" / files["original"])
        loc("#checkBtn").click()
        loc("#checkResult").filter(has_text="单位间距").wait_for()
        loc("#editBeforeExport").click()
        panel, action = loc("#spacingReview"), loc("#applyOldSpacing")
        front, back = loc("#noteFront"), loc("#noteBack")
        panel.locator("summary").filter(has_text="其余 2 处").click()
        self.assertIn("c2 第 2 处", panel.inner_text())
        self.assertIn("c6 第 1 处", panel.inner_text())
        self.assertNotIn("5.74", panel.inner_text())
        self.assertIn("5 处", action.inner_text())
        self.assertEqual(front.input_value(), new)
        for field in (front, back):
            original = field.input_value()
            field.fill(original + "手改")
            self.assertTrue(action.is_disabled())
            self.assertEqual(field.input_value(), original + "手改")
            field.fill(original)
        loc("#includeNote").uncheck()
        self.assertTrue(action.is_disabled())
        loc("#includeNote").check()
        action.click()
        self.assertTrue(action.is_disabled())
        self.assertEqual(front.input_value(), old)
        loc("#resetNote").click()
        self.assertEqual(front.input_value(), new)
        panel.locator("summary").click()
        action.click()
        loc("#nextNote").click()
        self.assertFalse(panel.evaluate("el => el.open"))
        panel.locator("summary").click()
        self.assertIn("补回句末", action.inner_text())
        self.assertNotIn("c2 第", panel.inner_text())
        action.click()
        self.assertEqual(front.input_value(), "长度 {{c1::12}} cm。")
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)
        loc("#draftTools summary").click()
        with page.expect_download() as item:
            loc("#exportDraft").click()
        saved = item.value.path().read_text("utf8")
        for hidden in ("spacing_review", "spacing_hint", "斜线两侧"):
            self.assertNotIn(hidden, saved)
        with page.expect_response("**/upload") as applied:
            loc("#saveNotes").click()
        stats = applied.value.json()["stats"]
        self.assertEqual((stats["previous_matches"], stats["cards_generated"]), (2, 5))
        self.assertNotIn("material_checks", stats)
        self.assertNotIn("5.74", loc("#result").inner_text())

    def test_review_two_readings_and_correct_the_comma_or_exclude_without_showing_answers(self):
        from test_pdf_recovery import SCAN, synthetic_pdf

        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 568})
        old = "电流 {{c1::10}}mA 与 {{c2::20}}mA\n电压为 {{c1::3.3}}V，功率为 {{c2::8}}W"
        package = app.test_client().post("/upload", data=dict(text=old)).get_json()["files"]["apkg"]
        loc("#fileInput").set_input_files(dict(name="读数.pdf", mimeType="application/pdf",
                                              buffer=synthetic_pdf([SCAN])))
        loc("#fileList .page-text-open").click()
        loc("#pageTextValue").fill("电流 ___ mA 与 ___ mA。\n答：10、20\n电压为 ___ V, 功率为 ___ W。\n答：3.3、8")
        loc("#applyPageText").click()
        loc("#previousLabel").click()
        loc("#previousFiles").set_input_files(self.root / "output" / package)
        loc("#checkBtn").click()
        loc("#checkResult").filter(has_text="逗号").wait_for()
        self.assertNotIn("3.3", loc("#checkResult").inner_text())
        loc("#editBeforeExport").click()
        loc("#materialScope").select_option(label="补录题首或读数不同（2 条）")
        source = loc("#oldAnswerSource")
        self.assertIn("句末不带", source.inner_text())
        loc("#includeNote").uncheck()
        loc("#nextNote").click()
        self.assertIn("c1 第 1 处", source.inner_text())
        self.assertIn("全角逗号", source.inner_text())
        self.assertIn("逗号后不留空格", source.inner_text())
        self.assertNotIn("3.3", source.inner_text())
        self.assertTrue(loc("#spacingReview").is_hidden())
        self.assertEqual(loc("#noteFront").input_value(), "电压为 {{c1::3.3}} V, 功率为 {{c2::8}} W。")
        loc("#note-showPageImage").click()
        loc("#note-pageImage").wait_for()
        loc("#noteFront").fill(old.splitlines()[1])
        with page.expect_response("**/upload") as applied:
            loc("#saveNotes").click()
        data = applied.value.json()
        self.assertEqual(data["stats"]["previous_matches"], 1)
        self.assertEqual(data["stats"]["cards_generated"], 2)
        self.assertNotIn("material_checks", data["stats"])
        self.assertEqual([note["index"] for note in data["preview"]], [1])
        self.assertNotIn("3.3", str(data["preview"]))
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_ambiguous_unit_spacing_keeps_both_review_candidates_private(self):
        from test_pdf_recovery import SCAN, synthetic_pdf

        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 568})
        old = ("电流 {{c2::10}} mA、{{c2::10}} mA 和 {{c7::20}}mA\n"
               "场强 {{c5::3.61}} V/m\n场强 {{c5::3.61}} V / m")
        package = app.test_client().post("/upload", data=dict(text=old)).get_json()["files"]["apkg"]
        loc("#fileInput").set_input_files(dict(name="练习.pdf", mimeType="application/pdf",
                                              buffer=synthetic_pdf([SCAN])))
        loc("#fileList .page-text-open").click()
        loc("#pageTextValue").fill("电流 {{c2::10}} mA、{{c2::10}}mA 和 {{c7::20}}mA\n场强 {{c5::3.61}}V/m")
        loc("#applyPageText").click()
        loc("#previousLabel").click()
        loc("#previousFiles").set_input_files(self.root / "output" / package)
        loc("#checkBtn").click()
        loc("#checkResult").filter(has_text="多种旧写法").wait_for()
        self.assertNotIn("3.61", loc("#checkResult").inner_text())
        loc("#editBeforeExport").click()
        loc("#materialScope").select_option(label="补录题首或读数不同（2 条）")
        source = loc("#oldAnswerSource")
        self.assertIn("c2 第 2 处", source.inner_text())
        self.assertIn("单位前留一格", source.inner_text())
        loc("#noteFront").fill(old.splitlines()[0])
        loc("#nextNote").click()
        self.assertIn("多种旧写法", source.inner_text())
        self.assertTrue(loc("#spacingReview").is_hidden())
        self.assertNotIn("单位前留一格", source.inner_text())
        self.assertNotIn("3.61", source.inner_text())
        self.assertEqual(loc("#oldAnswer").inner_text(), "")
        loc("#includeNote").uncheck()
        with page.expect_response("**/upload") as applied:
            loc("#saveNotes").click()
        stats = applied.value.json()["stats"]
        self.assertEqual((stats["previous_matches"], stats["cards_generated"]), (1, 2))
        self.assertNotIn("material_checks", stats)
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_exclude_repaired_unit_blanks_that_would_duplicate_old_cards(self):
        from test_pdf_recovery import SCAN, synthetic_pdf

        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 568})
        old = "电流 {{c1::7.4、20}} mA 与 ___mA\nQ: Length ___cm. A: 12\nQ: Model? A: 10A"
        package = app.test_client().post("/upload", data=dict(text=old)).get_json()["files"]["apkg"]
        loc("#fileInput").set_input_files(dict(name="练习.pdf", mimeType="application/pdf",
                                              buffer=synthetic_pdf([SCAN])))
        loc("#fileList .page-text-open").click()
        loc("#pageTextValue").fill("电流 ___ mA 与 ___ mA 答：7.4、20\nQ: Length ___ cm. A: 12\nQ: Model? A: 10A")
        loc("#applyPageText").click()
        loc("#previousLabel").click()
        loc("#previousFiles").set_input_files(self.root / "output" / package)
        loc("#updateClozeAnswers").check()
        loc("#checkBtn").click()
        loc("#checkResult").filter(has_text="同一空").wait_for()
        self.assertIn("普通问答", loc("#checkResult").inner_text())
        loc("#generateBtn").click()
        loc("#sourceConflicts").filter(has_text="同一空").wait_for()
        loc("#previousMatchFilter").select_option(label="需核对旧材料（2 条）")
        self.assertIn("同一空", loc(".preview-card").first.inner_text())
        self.assertNotIn("7.4", loc("#result").inner_text())
        messages = []
        page.once("dialog", lambda d: (messages.append(d.message), d.dismiss()))
        loc("#downloadButtons a").first.click()
        self.assertIn("评分", messages[0])
        self.assertNotIn("7.4", messages[0])
        loc("#batchEdit").click()
        source = loc("#oldAnswerSource")
        source.filter(has_text="同一空").wait_for()
        self.assertEqual(loc("#oldAnswer").inner_text(), "")
        loc("#note-showPageImage").click()
        loc("#note-pageImage").wait_for()
        loc("#includeNote").uncheck()
        loc("#nextNote").click()
        self.assertIn("普通问答", source.inner_text())
        loc("#includeNote").uncheck()
        with page.expect_response("**/upload") as resp:
            loc("#saveNotes").click()
        stats = resp.value.json()["stats"]
        self.assertNotIn("material_checks", stats)
        self.assertEqual((stats["previous_matches"], stats["notes_generated"]), (1, 1))
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_review_unit_spacing_outside_the_blank_without_exposing_the_value(self):
        from test_pdf_recovery import SCAN, synthetic_pdf

        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 568})
        original = "场强 {{c2::5.74::读数}} V / m"
        old = original + "\nQ: Model? A: 10A"
        package = app.test_client().post("/upload", data=dict(text=old)).get_json()["files"]["apkg"]
        loc("#fileInput").set_input_files(dict(name="练习.pdf", mimeType="application/pdf",
                                              buffer=synthetic_pdf([SCAN])))
        loc("#fileList .page-text-open").click()
        loc("#pageTextValue").fill(old.replace(" V / m", "V/m"))
        loc("#applyPageText").click()
        loc("#previousLabel").click()
        loc("#previousFiles").set_input_files(self.root / "output" / package)
        loc("#updateClozeAnswers").check()
        loc("#checkBtn").click()
        loc("#checkResult").filter(has_text="单位间距").wait_for()
        self.assertNotIn("5.74", loc("#checkResult").inner_text())
        loc("#generateBtn").click()
        loc("#sourceConflicts").filter(has_text="单位间距").wait_for()
        loc("#previousMatchFilter").select_option(label="需核对旧材料（1 条）")
        self.assertIn("单位间距", loc(".preview-card").inner_text())
        self.assertNotIn("5.74", loc("#result").inner_text())
        messages = []
        page.once("dialog", lambda d: (messages.append(d.message), d.dismiss()))
        loc("#downloadButtons a").first.click()
        self.assertIn("单位间距", messages[0])
        self.assertNotIn("5.74", messages[0])
        loc("#batchEdit").click()
        loc("#oldAnswerSource").filter(has_text="单位间距").wait_for()
        self.assertEqual(loc("#oldAnswer").inner_text(), "")
        loc("#note-showPageImage").click()
        loc("#note-pageImage").wait_for()
        loc("#noteFront").fill(original)
        loc("#saveNotes").click()
        loc("#editor").wait_for(state="hidden")
        loc("#previousSummary").filter(has_text="与旧版匹配 2 条").wait_for()
        self.assertNotIn("单位间距", loc("#result").inner_text())
        with page.expect_download():
            loc("#downloadButtons a").first.click()
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_old_scan_prompt_warning_locates_the_source_without_restoring_a_guessed_answer(self):
        from test_pdf_recovery import SCAN, synthetic_pdf

        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 600})
        old = "问：温度是多少？答：20 °C\n问：入射角是多少？答：28.5°"
        package = app.test_client().post("/upload", data=dict(text=old)).get_json()["files"]["apkg"]
        loc("#fileInput").set_input_files(dict(name="测量.pdf", mimeType="application/pdf",
                                              buffer=synthetic_pdf([SCAN])))
        loc("#fileList .page-text-open").click()
        loc("#pageTextValue").fill("问：氵昷度是多少？答：20 OC\n问：新题？答：保留\n问 ． 入射角是多少？答：2 & 5 。")
        loc("#applyPageText").click()
        loc("#previousLabel").click()
        loc("#previousFiles").set_input_files(self.root / "output" / package)
        loc("#updateAnswers").check()
        loc("#changesOnly").check()
        loc("#checkBtn").click()
        loc("#editBeforeExport").wait_for()
        self.assertIn("偏旁", loc("#checkResult").inner_text())
        self.assertIn("问标", loc("#checkResult").inner_text())
        loc("#editBeforeExport").click()
        loc("#editor").wait_for()
        loc("#materialScope").select_option("transcript-check")
        self.assertIn("2 条", loc("#materialScope option:checked").inner_text())
        self.assertIn("偏旁", loc("#oldAnswerSource").inner_text())
        self.assertIn("新增", loc("#oldAnswerSource").inner_text())
        self.assertEqual(loc("#oldAnswer").inner_text(), "")
        self.assertEqual(loc("#noteFront").input_value(), "氵昷度是多少？")
        self.assertEqual(loc("#noteBack").input_value(), "20 OC")
        loc("#note-showPageImage").click()
        loc("#note-pageImage").wait_for()
        self.assertGreater(loc("#note-pageImage").evaluate("e => e.naturalWidth"), 0)
        loc("#noteFront").fill("温度是多少？")
        loc("#noteBack").fill("20 °C")
        loc("#nextNote").click()
        self.assertIn("问标", loc("#oldAnswerSource").inner_text())
        self.assertNotIn("28.5°", loc("#editor").inner_text())
        loc("#includeNote").uncheck()
        with page.expect_response("**/upload") as saved:
            loc("#saveNotes").click()
        result = saved.value.json()
        self.assertEqual([row["index"] for row in result["preview"]], [1])
        self.assertEqual(result["stats"]["unchanged_notes"], 1)
        self.assertNotIn("material_checks", result["stats"])
        self.assertEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_find_duplicate_scan_risks_before_export_and_keep_applied_corrections(self):
        from test_pdf_recovery import SCAN, synthetic_pdf

        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 568})
        old = "Q: Supply voltage? A: 15 mV\n问：电阻是多少？答：4.7 kΩ ±5%\n问：电容是多少？答：47 μF"
        package = app.test_client().post("/upload", data=dict(text=old)).get_json()["files"]["apkg"]
        loc("#fileInput").set_input_files(dict(name="练习.pdf", mimeType="application/pdf",
                                              buffer=synthetic_pdf([SCAN])))
        loc("#fileList .page-text-open").click()
        loc("#pageTextValue").fill("Q: supply voltage? A: 15 mV\n问：新题？答：保留\n"
                                   "问：电阻是多少？答：4.7 kΩ\n问：电容是多少？答：47μF")
        loc("#applyPageText").click()
        loc("#previousLabel").click()
        loc("#previousFiles").set_input_files(self.root / "output" / package)
        loc("#checkBtn").click()
        loc("#checkResult").filter(has_text="首字母大小写").wait_for()
        self.assertIn("补录题首或读数不同", loc("#checkResult").inner_text())
        self.assertNotIn("±5%", loc("#checkResult").inner_text())
        loc("#editBeforeExport").click()
        loc("#materialScope").select_option(label="补录题首或读数不同（3 条）")
        hint = loc("#oldAnswerSource")
        self.assertIn("首字母大小写", hint.inner_text())
        self.assertEqual(loc("#oldAnswer").inner_text(), "")
        loc("#noteFront").fill("Supply voltage?")
        loc("#nextNote").click()
        self.assertIn("容差", hint.inner_text())
        self.assertNotIn("±5%", loc("#editor").inner_text())
        loc("#includeNote").uncheck()
        loc("#nextNote").click()
        self.assertIn("读数写法", hint.inner_text())
        self.assertTrue(loc("#nextNote").is_disabled())
        loc("#noteBack").fill("47 μF")
        with page.expect_response("**/upload") as applied:
            loc("#saveNotes").click()
        loc("#editor").wait_for(state="hidden")
        stats = applied.value.json()["stats"]
        self.assertEqual((stats["notes_generated"], stats["previous_matches"]), (3, 2))
        self.assertNotIn("material_checks", stats)
        self.assertNotIn("47 μF", loc("#result").inner_text())
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_first_import_power_and_degree_fragments_survive_draft_review_without_exposing_answers(self):
        from test_pdf_recovery import SCAN, synthetic_pdf

        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 568})
        text = ("Q: Mass? A: 1 x IOA-3 kg\nQ: Model? A: 10A\nQ: Rise? A: -1.5 oc\n"
                "质量 {{c2::1 × IOA-3}} kg，温差 {{c2::−1.5}} oc。")

        def opened():
            loc("#fileInput").set_input_files(dict(name="测量.pdf", mimeType="application/pdf",
                                                  buffer=synthetic_pdf([SCAN])))
            loc("#fileList .page-text-open").click()
            loc("#pageTextValue").fill(text)
            loc("#applyPageText").click()
            loc("#checkBtn").click()
            loc("#checkResult").filter(has_text="3 条新增笔记").wait_for()
            self.assertNotIn("IOA", loc("#checkResult").inner_text())
            loc("#editBeforeExport").click()
            loc("#materialScope").select_option("scan-fragment")
            self.assertIn("指数的正负号", loc("#noteInfo").inner_text())

        opened()
        loc("#keepMatches").click()
        loc("#noteBack").fill("1 × 10^-3 kg")
        loc("#draftTools summary").click()
        with page.expect_download() as draft:
            loc("#exportDraft").click()
        path = self.root / "校对草稿.json"
        draft.value.save_as(path)
        page.reload()
        opened()
        loc("#draftFile").set_input_files(path)
        loc("#restoreImpact").filter(has_text="1 条在当前筛选范围外").wait_for()
        loc("#restoreAll").click()
        loc("#draftStatus").filter(has_text="已恢复 2 条").wait_for()
        loc("#materialScope").select_option("scan-fragment")
        self.assertEqual(loc("#noteBack").input_value(), "1 × 10^-3 kg")
        loc("#nextNote").click()
        self.assertIn("度数符号", loc("#noteInfo").inner_text())
        loc("#note-showPageImage").click()
        loc("#note-pageImage").wait_for()
        loc("#noteBack").fill("−1.5 °C")
        loc("#nextNote").click()
        self.assertIn("c2 第 2 处", loc("#noteInfo").inner_text())
        loc("#saveNotes").click()
        loc("#sourceConflicts").filter(has_text="1 条新增笔记").wait_for()
        loc("#scanFragmentOnly").check()
        self.assertEqual(loc(".preview-card").count(), 1)
        for secret in ("IOA", "1.5 oc", "10^-3"):
            self.assertNotIn(secret, loc("#result").inner_text())
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_ohm_and_tolerance_scan_flags_follow_readings_through_edit_and_exclusion(self):
        from test_pdf_recovery import SCAN, synthetic_pdf

        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 600})
        loc("#fileInput").set_input_files(dict(name="电路.pdf", mimeType="application/pdf",
                                              buffer=synthetic_pdf([SCAN])))
        loc("#fileList .page-text-open").click()
        text = "问：型号？答：HX-30O\nQ: Resistance? A: 4.7 kQ ±50/0\n问：电压？答：12 mV ±0.50/0"
        loc("#pageTextValue").fill(text)
        loc("#applyPageText").click()
        loc("#checkBtn").click()
        loc("#editBeforeExport").click()
        loc("#editor").wait_for()
        loc("#materialScope").select_option("scan-fragment")
        self.assertIn("2 条", loc("#materialScope option:checked").inner_text())
        self.assertIn("Ω", loc("#noteInfo").inner_text())
        self.assertIn("百分号", loc("#noteInfo").inner_text())
        self.assertEqual(loc("#noteBack").input_value(), "4.7 kQ ±50/0")
        loc("#note-showPageImage").click()
        loc("#note-pageImage").wait_for()
        self.assertGreater(loc("#note-pageImage").evaluate("image => image.naturalWidth"), 0)
        loc("#noteBack").fill("4.7 kΩ ±5%")
        loc("#nextNote").click()
        self.assertIn("容差", loc("#noteInfo").inner_text())
        self.assertEqual(loc("#noteBack").input_value(), "12 mV ±0.50/0")
        loc("#includeNote").uncheck()
        with page.expect_response("**/upload") as saved:
            loc("#saveNotes").click()
        result = saved.value.json()
        self.assertNotIn("scan_fragments", result["stats"])
        self.assertEqual([row["index"] for row in result["preview"]], [0, 1])
        self.assertNotIn("50/0", str(result["preview"]))
        self.assertEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_angle_transcript_checks_open_the_scan_and_do_not_guess_missing_degree_marks(self):
        from test_pdf_recovery import SCAN, synthetic_pdf

        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 600})
        loc("#fileInput").set_input_files(dict(name="角度.pdf", mimeType="application/pdf",
                                              buffer=synthetic_pdf([SCAN])))
        loc("#fileList .page-text-open").click()
        text = "Q: Right angle? A: 900\nQ: Inclination? A: 15 0\nQ: Model? A: HX-300\n问：温度？答：20 °C"
        loc("#pageTextValue").fill(text)
        loc("#checkPageText").click()
        loc("#pageCheckSummary").filter(has_text="2 行需核对字符").wait_for()
        self.assertIn("角度", loc("#pageCheckMessage").inner_text())
        loc("#gotoPageLine").click()
        field = loc("#pageTextValue")
        self.assertEqual(field.input_value(), text)
        self.assertEqual(field.evaluate("el => el.value.slice(el.selectionStart, el.selectionEnd)"), text.splitlines()[0])
        loc("#applyPageText").click()
        loc("#generateBtn").click()
        loc("#scanFragmentOnly").check()
        self.assertEqual(loc(".preview-card-front").all_text_contents(), ["Right angle?", "Inclination?"])
        self.assertNotIn("900", loc("#preview").inner_text())
        loc("#batchEdit").click()
        loc("#editor").wait_for()
        self.assertIn("角度", loc("#noteInfo").inner_text())
        self.assertEqual(loc("#noteBack").input_value(), "900")
        loc("#note-showPageImage").click()
        loc("#note-pageImage").wait_for()
        self.assertGreater(loc("#note-pageImage").evaluate("img => img.naturalWidth"), 0)
        loc("#noteBack").fill("90°")
        loc("#nextNote").click()
        self.assertEqual(loc("#noteBack").input_value(), "15 0")
        loc("#includeNote").uncheck()
        with page.expect_response("**/upload") as saved:
            loc("#saveNotes").click()
        result = saved.value.json()
        self.assertNotIn("scan_fragments", result["stats"])
        self.assertEqual([row["index"] for row in result["preview"]], [0, 2, 3])
        self.assertEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_detached_answer_dot_selects_the_entire_scan_range_without_merging(self):
        from test_pdf_recovery import SCAN, synthetic_pdf

        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 600})
        loc("#fileInput").set_input_files(dict(name="原图.pdf", mimeType="application/pdf",
                                              buffer=synthetic_pdf([SCAN])))
        loc("#fileList .page-text-open").click()
        field = loc("#pageTextValue")
        angle = "问：直角是多少？答 ．\n\n． 90 。"
        volume = "问：体积是多少？答 ．\n· 28 m3"
        text = angle + "\n\n" + volume + "\n问：型号是什么？答：HX-300"
        field.fill(text)
        loc("#checkPageText").click()
        loc("#pageCheckLine").wait_for()
        for line, clue, expected in (("1", "角度", angle), ("5", "上标", volume)):
            loc("#pageCheckLine").select_option(line)
            self.assertIn(clue, loc("#pageCheckMessage").inner_text())
            loc("#gotoPageLine").click()
            self.assertEqual(field.evaluate("el => el.value.slice(el.selectionStart, el.selectionEnd)"), expected)
            self.assertEqual(field.input_value(), text)
            self.assertFalse(loc("#fixAnswerMark").is_visible())
        self.assertEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_scan_download_names_only_the_checks_in_the_selected_notes(self):
        from test_pdf_recovery import SCAN, synthetic_pdf

        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 640})
        loc("#fileInput").set_input_files(dict(name="补录.pdf", mimeType="application/pdf",
                                              buffer=synthetic_pdf([SCAN])))
        loc("#fileList .page-text-open").click()
        raw = ("Q: Model? A: DX-OI 5\nQ: Model number? A: HX . 300\nQ: Right angle? A: 900\n"
               "Q: Charge? A: 1.6 x C\nVolume {{c7::28 rn3}}.")
        loc("#pageTextValue").fill(raw)
        loc("#applyPageText").click()
        loc("#checkBtn").click()
        check = loc("#checkResult").filter(has_text="5 条新增笔记")
        check.wait_for()
        self.assertIn("型号中的字母", check.inner_text())
        self.assertIn("另有 1 类", check.inner_text())
        loc("#generateBtn").click()
        loc("#sourceConflicts").filter(has_text="另有 1 类").wait_for()
        notices, downloads = [], []
        page.on("download", lambda item: downloads.append(item.suggested_filename))
        for query, count, hint, absent in (
            ("Model", 2, "型号中的字母", "乘号"),
            ("Right angle", 1, "角度的正负号", "型号"),
            ("Charge", 1, "乘号与单位之间", "角度"),
            ("Volume", 1, "c7 第 1 处（单位字母和上标）", "乘号"),
        ):
            loc("#questionSearch").fill(query)
            with page.expect_response("**/upload") as saved:
                loc("#saveSelection").click()
            self.assertEqual(saved.value.json()["stats"]["notes_generated"], count)
            status = loc("#selectionStatus").filter(has_text=hint)
            status.wait_for()
            page.once("dialog", lambda d: (notices.append(d.message), d.dismiss()))
            loc("#selectionDownloads a").first.click()
            self.assertEqual(notices[-1].count(hint), 1)
            self.assertIn(f"{count} 条新增笔记", notices[-1])
            self.assertNotIn(absent, notices[-1] + status.inner_text())
            self.assertNotIn("另有", notices[-1])
            self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)
        self.assertEqual(len(notices), 4)
        self.assertFalse(downloads)
        for answer in ("DX-OI 5", "HX . 300", "900", "1.6 x C", "28 rn3"):
            self.assertNotIn(answer, "".join(notices) + loc("#result").inner_text())

    def test_first_import_scan_fragments_can_be_filtered_and_corrected_before_download(self):
        from test_pdf_recovery import SCAN, synthetic_pdf

        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 568})
        loc("#fileInput").set_input_files(dict(name="测量.pdf", mimeType="application/pdf",
                                              buffer=synthetic_pdf([SCAN])))
        loc("#fileList .page-text-open").click()
        loc("#pageTextValue").fill("Q: Charge? A: 1.6 x C\nQ: Volume? A: 28 rn3\nQ: Model? A: RN3")
        loc("#applyPageText").click()
        loc("#checkBtn").click()
        loc("#checkResult").filter(has_text="原稿读数可能残缺").wait_for()
        loc("#editBeforeExport").click()
        loc("#materialScope").select_option(label="原稿读数可能残缺（2 条）")
        self.assertIn("乘号与单位之间", loc("#noteInfo").inner_text())
        self.assertTrue(loc("#oldAnswerBlock").is_hidden())
        self.assertEqual(loc("#noteBack").input_value(), "1.6 x C")
        loc("#nextNote").click()
        self.assertIn("单位字母和上标", loc("#noteInfo").inner_text())
        loc("#cancelEdit").click()
        loc("#generateBtn").click()
        loc("#sourceConflicts").filter(has_text="2 条新增笔记").wait_for()
        notices, files = [], []
        page.on("download", lambda d: files.append(d.suggested_filename))
        page.once("dialog", lambda d: (notices.append(d.message), d.dismiss()))
        loc("#downloadButtons a").first.click()
        self.assertIn("核对原页", notices[0])
        self.assertFalse(files)
        for answer in ("1.6 x C", "28 rn3"):
            self.assertNotIn(answer, notices[0] + loc("#result").inner_text())
        loc("#questionSearch").fill("Model")
        loc("#saveSelection").click()
        with page.expect_download():
            loc("#selectionDownloads a").first.click()
        self.assertNotIn("可能残缺", loc("#selectionStatus").inner_text())
        loc("#questionSearch").fill("Volume")
        loc("#saveSelection").click()
        loc("#selectionStatus").filter(has_text="1 条新增笔记").wait_for()
        page.once("dialog", lambda d: (notices.append(d.message), d.dismiss()))
        loc("#selectionDownloads a").first.click()
        self.assertIn("1 条新增笔记", notices[1])
        self.assertEqual(len(files), 1)
        loc("#questionSearch").fill("")
        loc("#scanFragmentOnly").check()
        self.assertEqual(loc(".preview-card-front").all_text_contents(), ["Charge?", "Volume?"])
        loc("#batchEdit").click()
        loc("#noteBack").fill("1.6 × 10⁻¹⁹ C")
        loc("#nextNote").click()
        loc("#includeNote").uncheck()
        with page.expect_response("**/upload") as sent:
            loc("#saveNotes").click()
        self.assertNotIn("scan_fragments", sent.value.json()["stats"])
        loc("#editor").wait_for(state="hidden")
        self.assertTrue(loc("#sourceConflicts").is_hidden())
        self.assertTrue(loc("#scanFragmentFilter").is_hidden())
        self.assertEqual(loc(".preview-card-front").all_text_contents(), ["Charge?", "Model?"])
        with page.expect_download():
            loc("#downloadButtons a").first.click()
        self.assertEqual(len(files), 2)
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_scan_fragment_cloze_preview_locates_repeated_blank_and_masks_every_answer(self):
        from test_pdf_recovery import SCAN, synthetic_pdf

        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 568})
        raw = "型号 {{c2::RN3}}，电荷量为 {{c2::1.6 x}} C，体积为 {{c7::28 rn3}}"
        loc("#fileInput").set_input_files(dict(name="读数.pdf", mimeType="application/pdf",
                                              buffer=synthetic_pdf([SCAN])))
        loc("#fileList .page-text-open").click()
        loc("#pageTextValue").fill(raw + "。\n样品编号 {{c3::28 rn3}}。")
        loc("#applyPageText").click()
        loc("#generateBtn").click()
        loc("#scanFragmentOnly").check()
        self.assertEqual(loc(".preview-card-front").all_text_contents(), ["型号 ［…］，电荷量为 ［…］ C，体积为 ［…］"])
        summary = loc("#result").inner_text()
        self.assertIn("c2 第 2 处", summary)
        self.assertIn("c7 第 1 处", summary)
        for hidden in ("RN3", "1.6 x", "28 rn3", "c2 第 1 处"):
            self.assertNotIn(hidden, summary)
        loc("#batchEdit").click()
        loc("#noteFront").wait_for()
        self.assertEqual(loc("#noteFront").input_value(), raw)
        self.assertIn("c2 第 2 处", loc("#noteInfo").inner_text())
        loc("#note-showPageImage").click()
        loc("#note-pageImage").wait_for()
        loc("#noteFront").fill(raw.replace("1.6 x", "1.6 × 10⁻¹⁹").replace("28 rn3", "28 m³"))
        with page.expect_response("**/upload") as changed:
            loc("#saveNotes").click()
        loc("#editor").wait_for(state="hidden")
        self.assertNotIn("scan_fragments", changed.value.json()["stats"])
        self.assertEqual(changed.value.json()["stats"]["cards_generated"], 3)
        self.assertTrue(loc("#scanFragmentFilter").is_hidden())
        self.assertNotIn("10⁻¹⁹", loc("#result").inner_text())
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_scan_fragment_filter_shows_source_without_guessing_and_drops_resolved_items(self):
        from test_pdf_recovery import SCAN, synthetic_pdf

        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 568})
        raw = "Q: Charge? A: 1.6 × 10⁻¹⁹ C\nQ: Volume? A: 28 m³"
        old = app.test_client().post("/upload", data=dict(text=raw)).get_json()["files"]["apkg"]
        loc("#fileInput").set_input_files(dict(name="扫描.pdf", mimeType="application/pdf",
                                              buffer=synthetic_pdf([SCAN])))
        loc("#fileList .page-text-open").click()
        loc("#pageTextValue").fill("Q: Charge? A: 1.6 x C\nQ: Volume? A: 28 rn3\nQ: Model? A: RN3")
        loc("#applyPageText").click()
        loc("#previousLabel").click()
        loc("#previousFiles").set_input_files(self.root / "output" / old)
        loc("#checkBtn").click()
        loc("#checkResult").filter(has_text="乘号与单位之间").wait_for()
        self.assertNotIn("10⁻¹⁹", loc("#checkResult").inner_text())
        loc("#editBeforeExport").click()
        loc("#materialScope").select_option(label="补录题首或读数不同（2 条）")
        self.assertEqual(loc("#noteBack").input_value(), "1.6 x C")
        self.assertIn("乘号与单位之间", loc("#oldAnswerSource").inner_text())
        self.assertEqual(loc("#oldAnswer").inner_text(), "")
        loc("#note-showPageImage").click()
        loc("#note-pageImage").wait_for()
        self.assertEqual(loc("#note-pageImage").get_attribute("alt"), "PDF 第 1 页原图")
        loc("#noteBack").fill("1.6 × 10⁻¹⁹ C")
        loc("#nextNote").click()
        self.assertIn("单位字母和上标", loc("#oldAnswerSource").inner_text())
        self.assertEqual(loc("#noteBack").input_value(), "28 rn3")
        self.assertTrue(loc("#nextNote").is_disabled())
        loc("#includeNote").uncheck()
        with page.expect_response("**/upload") as applied:
            loc("#saveNotes").click()
        loc("#editor").wait_for(state="hidden")
        stats = applied.value.json()["stats"]
        self.assertEqual((stats["notes_generated"], stats["previous_matches"]), (2, 1))
        self.assertNotIn("material_checks", stats)
        self.assertNotIn("10⁻¹⁹", loc("#result").inner_text())
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_different_transcribed_question_mark_warns_without_matching_or_revealing_answers(self):
        from test_pdf_recovery import SCAN, synthetic_pdf

        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 568})
        old = "问：bank？答：银行\n问：bank？答：河岸\n问：color？答：颜色"
        package = app.test_client().post("/upload", data=dict(text=old)).get_json()["files"]["apkg"]
        loc("#fileInput").set_input_files(dict(name="词义.pdf", mimeType="application/pdf",
                                              buffer=synthetic_pdf([SCAN])))
        loc("#fileList .page-text-open").click()
        loc("#pageTextValue").fill("问：bank? 答：河岸\n问：color？答：颜色")
        loc("#applyPageText").click()
        loc("#previousLabel").click()
        loc("#previousFiles").set_input_files(self.root / "output" / package)
        loc("#updateAnswers").check()
        loc("#checkBtn").click()
        loc("#checkResult").filter(has_text="末尾问号").wait_for()
        loc("#generateBtn").click()
        loc("#sourceConflicts").filter(has_text="末尾问号").wait_for()
        loc("#previousMatchFilter").select_option(label="需核对旧材料（1 条）")
        self.assertEqual(loc(".preview-card-front").all_text_contents(), ["bank?"])
        self.assertIn("末尾问号", loc(".preview-card").inner_text())
        self.assertNotIn("河岸", loc("#result").inner_text())
        self.assertNotIn("银行", loc("#result").inner_text())
        messages = []
        page.once("dialog", lambda d: (messages.append(d.message), d.dismiss()))
        loc("#downloadButtons a").first.click()
        self.assertIn("末尾问号", messages[0])
        loc("#batchEdit").click()
        loc("#oldAnswerSource").filter(has_text="末尾问号").wait_for()
        self.assertIn("补录问号不同（1 条）", loc("#materialScope").inner_text())
        self.assertEqual(loc("#noteFront").input_value(), "bank?")
        self.assertEqual(loc("#oldAnswer").inner_text(), "")
        loc("#noteFront").fill("bank？")
        loc("#saveNotes").click()
        loc("#editor").wait_for(state="hidden")
        loc("#previousSummary").filter(has_text="与旧版匹配 2 条").wait_for()
        self.assertNotIn("末尾问号", loc("#result").inner_text())
        with page.expect_download():
            loc("#downloadButtons a").first.click()
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_pdf_text_reference_warning_follows_the_selected_cards_and_clears_on_real_source(self):
        from test_pdf_recovery import QA, synthetic_pdf

        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 568})
        pdf = dict(name="课本.pdf", mimeType="application/pdf", buffer=synthetic_pdf([QA]))
        loc("#fileInput").set_input_files(pdf)
        loc("#pasteSummary").click()
        loc("#sourceText").fill("Q: Second? A: Two")
        loc("#previousLabel").click()
        loc("#previousFiles").set_input_files(dict(name="原文.txt", mimeType="text/plain",
                                                   buffer=b"Q: Capital of Italy? A: Rome\nQ: Second? A: Two"))
        loc("#checkBtn").click()
        loc("#checkResult").filter(has_text="重复新增").wait_for()
        loc("#generateBtn").click()
        warning = loc("#sourceConflicts")
        warning.filter(has_text="1 条 PDF").wait_for()
        self.assertIn("页码", warning.inner_text())
        self.assertNotIn("Rome", loc("#result").inner_text())
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)
        cancelled, downloads = [], []
        page.on("download", lambda item: downloads.append(item))

        def cancel_download(button):
            count = len(cancelled)
            page.once("dialog", lambda d: (cancelled.append(d.message), d.dismiss()))
            button.click()
            self.assertEqual(len(cancelled), count + 1)
            self.assertFalse(downloads)
            self.assertIn("首次制卡", cancelled[-1])
            self.assertIn("重复新增", cancelled[-1])
            self.assertNotIn("Rome", cancelled[-1])
            self.assertNotIn("原文.txt", cancelled[-1])

        cancel_download(loc("#downloadButtons a").first)
        loc("#previousMatchFilter").select_option(label="需核对旧材料（1 条）")
        self.assertEqual(loc(".preview-card-front").all_text_contents(), ["Capital of Italy?"])
        self.assertIn("核对原 PDF 页码", loc(".preview-card-type").inner_text())
        loc("#previousMatchFilter").select_option("")
        for question, expected in (("Italy", True), ("Second", False)):
            loc("#questionSearch").fill(question)
            loc("#saveSelection").click()
            loc("#selectionDownloads a").first.wait_for()
            self.assertEqual("重复新增" in loc("#selectionStatus").inner_text(), expected)
            selected = loc("#selectionDownloads a").first
            if expected:
                cancel_download(selected)
                page.once("dialog", lambda dialog: dialog.accept())
            with page.expect_download():
                selected.click()
        self.assertEqual(len(cancelled), 2)
        self.assertEqual(len(downloads), 2)
        loc("#clearPrevious").click()
        loc("#previousFiles").set_input_files(pdf)
        loc("#generateBtn").click()
        loc("#previousSummary").filter(has_text="匹配 1 条").wait_for()
        self.assertTrue(warning.is_hidden())
        self.assertEqual(warning.text_content(), "")
        self.assertTrue(loc('#previousMatchFilter option[value="material"]').evaluate("o => o.hidden"))
        with page.expect_download():
            loc("#downloadButtons a").first.click()

    def test_answer_revision_is_opt_in_filterable_and_cleared_when_reference_is_removed(self):
        page = self.page
        page.locator("#pasteSummary").click()
        page.locator("#sourceText").fill("问：修改？答：新答案\n问：保留？答：原答\n问：多义？答：新义")
        page.locator("#previousLabel").click()
        old = {"name": "首次.txt", "mimeType": "text/plain",
               "buffer": "问：修改？答：旧答案\n问：保留？答：原答\n问：多义？答：甲\n问：多义？答：乙".encode()}
        page.locator("#previousFiles").set_input_files(old)
        revise = page.locator("#updateAnswers")
        self.assertFalse(revise.is_checked())
        page.locator("#generateBtn").click()
        page.locator("#previousSummary").filter(has_text="匹配 1 条").wait_for()
        self.assertTrue(page.locator("#revisionFilter").is_hidden())
        match = page.get_by_label("筛选旧版匹配状态")
        match.select_option(label="已匹配旧版（1 条）")
        self.assertEqual(page.locator(".preview-card-front").inner_text(), "保留？")
        self.assertIn("已匹配旧版", page.locator(".preview-footer").inner_text())
        revise.check()
        self.assertIn("新选项尚未应用", page.locator(".result-title").inner_text())
        page.locator("#generateBtn").click()
        page.locator("#previousSummary").filter(has_text="修订答案 1 条").wait_for()
        self.assertIn("1 条同题多答未合并", page.locator("#previousSummary").inner_text())
        page.locator("#revisionOnly").check()
        self.assertEqual(page.locator("#previewCards article").count(), 2)
        self.assertNotIn("保留？", page.locator("#previewCards").inner_text())
        self.assertNotIn("新答案", page.locator("#result").inner_text())
        match.select_option(label="已匹配旧版（2 条）")
        self.assertEqual(page.locator(".preview-card-front").inner_text(), "修改？")
        match.select_option(label="未匹配旧版（1 条）")
        self.assertEqual(page.locator(".preview-card-front").inner_text(), "多义？")
        page.locator("#clearFilter").click()
        self.assertEqual(page.locator("#previewCards article").count(), 3)
        page.locator("#clearPrevious").click()
        self.assertTrue(revise.is_hidden())
        self.assertFalse(revise.is_checked())
        page.locator("#generateBtn").click()
        page.locator("#result").wait_for()
        self.assertTrue(match.is_hidden())
        self.assertNotIn("匹配旧版", page.locator("#previewCards").inner_text())

    def test_changes_filter_includes_revisions_and_manual_edits_and_drops_reverted_notes(self):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 540})
        old = "问：保留？答：原答\n问：修订？答：旧答\n季节{{c1::春}}与{{c3::秋}}"
        page.locator("#pasteSummary").click()
        page.locator("#sourceText").fill(old.replace("旧答", "新答") + "\n问：补充？答：新增")
        page.locator("#previousLabel").click()
        page.locator("#previousFiles").set_input_files(
            {"name": "旧.txt", "mimeType": "text/plain", "buffer": old.encode()})
        page.locator("#updateAnswers").check()
        page.locator("#outputFormat").select_option("all")
        page.locator("#generateBtn").click()
        page.locator("#previousMatchFilter").select_option(label="未匹配或已改动（2 条）")
        self.assertTrue(page.locator("#editedFilter").is_hidden())
        self.assertEqual(page.locator(".preview-card-front").all_text_contents(), ["修订？", "补充？"])
        page.locator("#openEditor").click()
        page.locator("#noteIndex").fill("3")
        page.locator("#noteIndex").press("Tab")
        page.locator("#noteFront").fill("季节{{c1::夏}}与{{c3::秋}}")
        page.locator("#saveNotes").click()
        page.locator("#editor").wait_for(state="hidden")
        self.assertIn("3 条", page.locator("#previewTitle").inner_text())
        self.assertIn("内容已改动", page.locator("#previewCards").inner_text())
        self.assertIn("1 条", page.locator("#editedCount").inner_text())
        self.assertNotIn("夏", page.locator("#preview").inner_text())
        page.locator("#saveSelection").click()
        with page.expect_download() as download:
            page.locator("#selectionDownloads a[download$='.json']").click()
        rows = json.loads(download.value.path().read_text("utf-8"))
        self.assertEqual([r["back"] for r in rows], ["新答", "季节夏与秋", "新增"])
        page.get_by_label("查看与编辑第 3 条笔记").click()
        page.locator("#resetNote").click()
        page.locator("#saveNotes").click()
        page.locator("#editor").wait_for(state="hidden")
        self.assertEqual(page.locator(".preview-card-front").all_text_contents(), ["修订？", "补充？"])
        self.assertEqual(page.locator("#selectionDownloads a").count(), 0)

    def test_downloaded_batch_keeps_the_way_back_to_the_latest_package_after_pdf_reorder(self):
        from test_pdf_recovery import QA, synthetic_pdf

        page = self.page
        page.set_viewport_size({"width": 320, "height": 568})
        loc = page.locator
        uploads, dialogs = [], []
        page.on("request", lambda r: uploads.append(r.url) if r.url.endswith("/upload") else None)
        page.on("dialog", lambda d: (dialogs.append(d.message), d.dismiss()))
        pages = [QA, QA.replace(b"Italy", b"France").replace(b"Rome", b"Paris"),
                 QA.replace(b"Italy", b"Spain").replace(b"Rome", b"Madrid")]

        def load(items):
            loc("#fileInput").set_input_files(dict(name="次序.pdf", mimeType="application/pdf",
                                                    buffer=synthetic_pdf(items)))

        def generate():
            with page.expect_response("**/upload") as result:
                loc("#generateBtn").click()
            loc("#downloadButtons a").wait_for()
            return result.value.json()["stats"]

        load(pages[:1])
        self.assertEqual(generate()["notes_generated"], 1)
        loc("#previousLabel").click()
        use = loc("#useLastPackage")
        use.click()
        loc("#packageHint").wait_for()
        load(pages)
        self.assertEqual(generate()["previous_matches"], 1)
        first = loc("#previousNames").inner_text()
        link = loc("#downloadButtons a")
        previous = link.get_attribute("href")
        with page.expect_download():
            link.click()
        loc("#previousLabel").click()
        load(pages[::-1])
        with page.expect_response("**/check"):
            loc("#checkBtn").click()
        self.assertEqual(dialogs, [])
        loc("#generateBtn").click()
        self.assertEqual(len(uploads), 2)
        self.assertEqual(len(dialogs), 1)
        self.assertIn("较早的对照", dialogs[0])
        self.assertNotIn("Madrid", dialogs[0])
        self.assertEqual(link.get_attribute("href"), previous)
        self.assertEqual(loc("#previousNames").inner_text(), first)
        self.assertTrue(use.evaluate("e => e === document.activeElement"))
        self.assertIn("已暂停", loc("#lastPackageStatus").inner_text())
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)
        use.click()
        use.wait_for(state="hidden")
        self.assertEqual(generate()["previous_matches"], 3)
        self.assertEqual(len(dialogs), 1)

    def test_reordered_pdf_warning_needs_an_uncancelled_download_and_relevant_material(self):
        from test_pdf_recovery import QA, synthetic_pdf

        page = self.page
        loc = page.locator
        dialogs = []
        page.on("dialog", lambda d: (dialogs.append(d.message), d.accept()))

        def generate(filename=None):
            if filename:
                loc("#fileInput").set_input_files(dict(name=filename, mimeType="application/pdf", buffer=synthetic_pdf([QA])))
            with page.expect_response("**/upload") as response:
                loc("#generateBtn").click()
            self.assertTrue(response.value.ok)
            loc("#downloadButtons a").wait_for()

        generate("复习.pdf")
        link = loc("#downloadButtons a")
        link.evaluate("a => a.addEventListener('click', e => e.preventDefault(), {once: true})")
        link.click()
        generate("复习.pdf")
        with page.expect_download():
            link.click()
        generate()  # 同一材料原样重试
        with page.expect_download():
            link.click()
        generate("另一份.pdf")
        self.assertEqual(dialogs, [])
        with page.expect_download():
            link.click()
        generate("另一份.pdf")
        self.assertEqual(len(dialogs), 1)
        self.assertIn("还没有选旧版对照", dialogs[0])
        self.assertEqual(loc("#previousNames").inner_text(), "")

    def test_downloaded_selection_warns_before_replacing_its_cumulative_reference(self):
        page, loc = self.page, self.page.locator
        loc("#pasteSummary").click()
        loc("#sourceText").fill("问：原题？答：旧值")
        loc("#generateBtn").click()
        loc("#result").wait_for()
        loc("#previousLabel").click()
        use = loc("#useLastPackage")
        use.click()
        loc("#packageHint").wait_for()
        loc("#pasteSummary").click()
        loc("#sourceText").fill("问：原题？答：旧值\n问：新题？答：新值\n问：其他？答：未导入")
        loc("#generateBtn").click()
        loc("#questionSearch").fill("新题")
        loc("#saveSelection").click()
        with page.expect_download():
            loc("#selectionDownloads a").click()
        loc("#pasteSummary").click()
        loc("#sourceText").fill("问：新题？答：新值\n问：其他？答：未导入")
        dialogs = []
        page.on("dialog", lambda d: (dialogs.append(d.message), d.dismiss()))
        loc("#generateBtn").click()
        self.assertEqual(len(dialogs), 1)
        choice = loc("#lastPackageChoice")
        self.assertTrue(choice.evaluate("e => e === document.activeElement"))
        self.assertEqual(choice.input_value(), "")
        self.assertTrue(use.is_disabled())
        choice.select_option("filtered")
        use.click()
        use.wait_for(state="hidden")
        with page.expect_response("**/upload") as result:
            loc("#generateBtn").click()
        stats = result.value.json()["stats"]
        self.assertEqual((stats["previous_reference_count"], stats["previous_matches"]), (2, 1))
        self.assertEqual(len(dialogs), 1)

    def test_last_package_can_follow_a_repaired_pdf_without_reuploading_a_saved_file(self):
        self._check_repaired_pdf_reference("1-11", ".apkg")

    def test_partial_pdf_uses_only_the_cumulative_reference_after_repair(self):
        self._check_repaired_pdf_reference("1-2", ".ankiref")

    def _check_repaired_pdf_reference(self, pages, suffix):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 520})
        pdf = Path(__file__).resolve().parents[1] / "examples" / "demo_ai_textbook.pdf"
        layer = lambda p: "" if p.page_number == 1 else "问：已有题？答：隐答"
        downloads = []
        page.on("request", lambda r: downloads.append(r.url) if r.url.endswith((".apkg", ".ankiref")) else None)
        with patch("pdfplumber.page.Page.extract_text", layer):
            page.locator("#fileInput").set_input_files(pdf)
            page.locator("#pageRange").fill(pages)
            page.locator("#generateBtn").click()
            page.locator("#issuesSummary").click()
            if suffix == ".ankiref":
                self.assertIn("选页卡包", page.locator("#batchReference").inner_text())
                self.assertIn("仅含本批", page.locator("#batchReference").inner_text())
            page.locator("#issuesDetails .pdf-issue-link").click()
            page.locator("#pageTextValue").fill("第一章 补回标题\n问：补录？答：新答案")
            page.locator("#applyPageText").click()
            page.locator("#previousLabel").click()
            self.assertIn("1 条笔记", page.locator("#lastPackageInfo").inner_text())
            self.assertEqual(downloads, [])
            page.locator("#useLastPackage").click()
            page.locator("#packageHint").wait_for()
            self.assertEqual(len(downloads), 1)
            self.assertTrue(downloads[0].endswith(suffix))
            self.assertFalse(page.locator("#updateAnswers").is_checked())
            self.assertTrue(page.locator("#useLastPackage").is_hidden())
            page.locator("#generateBtn").click()
            page.locator("#previousSummary").filter(has_text="与旧版匹配 1 条").wait_for()
            self.assertEqual(page.locator("#statNotes").inner_text(), "2")
            self.assertNotIn("隐答", page.locator("#result").inner_text())
            page.locator("#clearPrevious").click()
            self.assertIn("2 条笔记", page.locator("#lastPackageInfo").inner_text())
            self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)
            page.reload()
            page.locator("#previousLabel").click()
            self.assertTrue(page.locator("#useLastPackage").is_hidden())

    def test_explicitly_advance_the_same_reference_without_resetting_answer_updates(self):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 540})
        loc = page.locator
        text = "问：保留？答：旧内容\n问：新增？答：隐藏答案\n问：下次？答：稍后处理"
        loc("#pasteSummary").click()
        loc("#sourceText").fill(text)
        loc("#cardLimit").fill("1")
        loc("#generateBtn").click()
        ref = loc("#batchReference a")
        ref.filter(has_text="1 条").wait_for()
        first = ref.get_attribute("download")
        with page.expect_download() as initial:
            ref.click()
        earlier = initial.value.path().read_bytes()
        loc("#previousLabel").click()
        use = loc("#useLastPackage")
        use.click()
        loc("#previousNames").filter(has_text=first).wait_for()
        loc("#updateAnswers").check()
        loc("#cardLimit").fill("2")
        loc("#generateBtn").click()
        ref.filter(has_text="2 条").wait_for()
        second = ref.get_attribute("download")
        self.assertNotEqual(first, second)
        self.assertIn(first, loc("#previousNames").inner_text())
        self.assertIn("已导入整批", use.inner_text())
        self.assertIn("筛选包", loc("#lastPackageInfo").inner_text())
        # 同样是有效的对照，但只覆盖上一批的 1 条。不能把旧内容冠以本次文件名。
        page.route("**/*.ankiref", lambda route: route.fulfill(status=200, body=earlier), times=1)
        use.click()
        loc("#lastPackageStatus").filter(has_text="原对照未变").wait_for()
        self.assertIn(first, loc("#previousNames").inner_text())
        self.assertNotIn(second, loc("#previousNames").inner_text())
        self.assertTrue(loc("#updateAnswers").is_checked())
        use.click()
        loc("#previousNames").filter(has_text=second).wait_for()
        self.assertTrue(use.is_hidden())
        self.assertTrue(loc("#updateAnswers").is_checked())
        loc("#pasteSummary").click()
        loc("#sourceText").fill(text.replace("隐藏答案", "修正答案"))
        loc("#cardLimit").fill("")
        loc("#generateBtn").click()
        ref.filter(has_text="3 条").wait_for()
        self.assertIn("修订答案 1 条", loc("#previousSummary").inner_text())
        self.assertNotIn("修正答案", loc("#result").inner_text())
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

        delayed = []
        page.route("**/*.ankiref", lambda route: delayed.append(route))
        with page.expect_request("**/*.ankiref"):
            use.click()
        loc("#clearPrevious").click()
        delayed.pop().fulfill(body=b"late")
        self.assertFalse(loc("#updateAnswers").is_checked())
        self.assertTrue(loc("#packageHint").is_hidden())
        self.assertTrue(use.is_visible())
        loc("#previousFiles").set_input_files({"name": second, "mimeType": "application/octet-stream", "buffer": b"other"})
        self.assertTrue(use.is_hidden())
        self.assertIn(second, loc("#previousNames").inner_text())

    def test_last_package_rejects_same_size_damage_before_switching_the_reference(self):
        page, loc = self.page, self.page.locator
        loc("#pasteSummary").click()
        loc("#sourceText").fill("问：保留？答：已确认")
        loc("#generateBtn").click()
        with page.expect_download() as event:
            loc("#downloadButtons a").click()
        raw = event.value.path().read_bytes()
        changed = raw[:64] + bytes([raw[64] ^ 1]) + raw[65:]
        page.route("**/*.apkg", lambda route: route.fulfill(status=200, body=changed), times=1)
        loc("#previousLabel").click()
        loc("#useLastPackage").click()
        loc("#lastPackageStatus").filter(has_text="原对照未变").wait_for()
        self.assertEqual(loc("#previousNames .file-name").count(), 0)
        loc("#useLastPackage").click()
        loc("#previousNames").filter(has_text=".apkg").wait_for()
        loc("#checkBtn").click()
        loc("#checkResult").filter(has_text="匹配旧版 1 条，未匹配 0 条").wait_for()

    def test_cancelled_or_failed_last_package_does_not_override_manual_reference(self):
        page = self.page
        page.locator("#pasteSummary").click()
        page.locator("#sourceText").fill("问：保留题？答：隐答")
        page.locator("#generateBtn").click()
        page.locator("#result").wait_for()
        page.locator("#previousLabel").click()
        use = page.locator("#useLastPackage")
        delayed = []
        page.route("**/*.apkg", lambda r: delayed.append(r))
        for action in ("error", "cancel", "manual"):
            with page.expect_request("**/*.apkg"):
                use.click()
            page.locator("#cancelLastPackage").wait_for()
            if action == "error":
                delayed.pop().fulfill(status=404)
                page.locator("#lastPackageStatus").filter(has_text="添加旧版文件").wait_for()
            else:
                if action == "manual":
                    page.locator("#previousFiles").set_input_files(
                        {"name": "已选.txt", "mimeType": "text/plain", "buffer": b"Q: Test? A: Yes"})
                else:
                    page.locator("#generateBtn").click()
                    page.locator("#error").filter(has_text="正在读取上次卡包").wait_for()
                    page.locator("#cancelLastPackage").click()
                delayed.pop().fulfill(body=b"late")
            page.locator("#cancelLastPackage").wait_for(state="hidden")
            self.assertTrue(page.locator("#packageHint").is_hidden())
            self.assertNotIn(".apkg", page.locator("#previousNames").inner_text())
        self.assertIn("已选.txt", page.locator("#previousNames").inner_text())

    def test_omitted_old_material_never_offers_the_partial_package_as_next_reference(self):
        loc = self.page.locator
        loc("#pasteSummary").click()
        loc("#sourceText").fill("问：第二题？答：更新")
        loc("#previousLabel").click()
        old = "问：第一题？答：未导出\n问：第二题？答：原答"
        loc("#previousFiles").set_input_files(
            {"name": "原文.txt", "mimeType": "text/plain", "buffer": old.encode()})
        loc("#updateAnswers").check()
        loc("#generateBtn").click()
        loc("#batchReference").filter(has_text="未生成累计对照").wait_for()
        self.assertIn("从历史卡包恢复对照", loc("#batchReference").inner_text())
        self.assertEqual(loc("#batchReference a").count(), 0)
        loc("#clearPrevious").click()
        self.assertTrue(loc("#useLastPackage").is_hidden())

    def test_rebuild_missing_first_partial_reference_only_after_confirming_empty_history(self):
        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 560})
        loc("#pasteSummary").click()
        loc("#sourceText").fill("Q: planet A: world\nQ: river A: private")
        loc("#cardLimit").fill("1")
        loc("#generateBtn").click()
        with page.expect_download() as package:
            loc("#downloadButtons a").click()
        partial = self.root / "首批.apkg"
        package.value.save_as(partial)
        with page.expect_download() as expected:
            loc("#batchReference a").click()
        original = expected.value.path().read_bytes()
        page.reload()
        loc("#previousLabel").click()
        loc("#previousFiles").set_input_files(partial)
        loc("#historyRecovery summary").click()
        option, confirm = loc("#fromEmpty"), loc("#recoverHistory")
        self.assertFalse(option.is_checked())
        confirm.click()
        loc("#historyResult").filter(has_text="部分卡包").wait_for()
        option.check()
        self.assertIn("从首批", confirm.inner_text())
        loc("#previousFiles").set_input_files(partial)
        self.assertFalse(option.is_checked())
        self.assertIn("首份完整", confirm.inner_text())
        loc("#previousNames .file-remove").last.click()
        loc("#historyRecovery summary").click()
        option.check()
        recover = app.view_functions["restore_reference"]

        def incomplete():
            response = recover()
            response.set_data(response.get_data()[:-1])
            return response

        with patch.dict(app.view_functions, restore_reference=incomplete):
            confirm.click()
            loc("#historyResult").filter(has_text="未能核对恢复结果").wait_for()
        self.assertIn("首批.apkg", loc("#previousNames").inner_text())
        self.assertTrue(option.is_checked())
        self.assertEqual(loc("#historyResult a").count(), 0)
        confirm.click()
        loc("#historyResult").filter(has_text="恢复的 1 条").wait_for()
        with page.expect_download() as recovered:
            loc("#historyResult a").click()
        self.assertEqual(recovered.value.path().read_bytes(), original)
        self.assertTrue(option.is_hidden())
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_history_validates_cumulative_references_before_sending_and_preserves_the_list(self):
        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 540})
        sent = []
        page.on("request", lambda r: sent.append(r.url) if r.method == "POST" else None)
        loc("#pasteSummary").click()
        loc("#sourceText").fill("Q: planet A: earth")
        loc("#previousLabel").click()
        old, new, package = [{"name": name, "buffer": b"placeholder", "mimeType": "application/octet-stream"}
                             for name in ("旧.ankiref", "累计.ANKIREF", "下一批.apkg")]
        loc("#previousFiles").set_input_files(old)
        loc("#previousFiles").set_input_files(new)
        status, recover = loc("#historyResult"), loc("#recoverHistory")
        self.assertIn("多份累计对照不能直接合并", status.inner_text())
        self.assertTrue(recover.is_disabled())
        loc("#checkBtn").click()
        self.assertEqual(page.evaluate("document.activeElement.id"), "historyResult")
        self.assertIn("筛选包", status.inner_text())
        self.assertEqual(loc("#previousNames .file-name").count(), 2)
        page.get_by_role("button", name="移除旧版 旧.ankiref").click()
        self.assertEqual(status.inner_text(), "")
        self.assertIn("累计.ANKIREF", loc("#previousNames").inner_text())
        loc("#previousFiles").set_input_files(package)
        self.assertTrue(recover.is_enabled())
        page.get_by_role("button", name="上移旧版第 2 份 下一批.apkg").click()
        self.assertTrue(loc("#fromEmpty").is_disabled())
        self.assertTrue(recover.is_disabled())
        loc("#generateBtn").click()
        self.assertIn("第 2 份是累计对照", status.inner_text())
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)
        page.get_by_role("button", name="上移旧版第 2 份 累计.ANKIREF").click()
        self.assertEqual(status.inner_text(), "")
        self.assertTrue(recover.is_enabled())
        self.assertEqual(sent, [])

    def test_history_recovery_checks_first_package_and_uses_the_reordered_files_on_mobile(self):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 540})
        loc = page.locator
        raw = "问：旧题？答：保密"
        loc("#pasteSummary").click()
        loc("#sourceText").fill(raw)
        loc("#generateBtn").click()
        with page.expect_download() as event:
            loc("#downloadButtons a").click()
        old = self.root / "首份.apkg"
        event.value.save_as(old)
        page.reload()
        loc("#pasteSummary").click()
        loc("#sourceText").fill(raw + "\n问：第二题？答：另一个答案\n问：第三题？答：未导入")
        loc("#previousLabel").click()
        loc("#previousFiles").set_input_files(old)
        loc("#generateBtn").click()
        loc("#questionSearch").fill("第二题")
        loc("#saveSelection").click()
        with page.expect_download() as event:
            loc("#selectionDownloads a").click()
        small = self.root / "筛选.apkg"
        event.value.save_as(small)
        loc("#clearPrevious").click()
        loc("#previousFiles").set_input_files([small, old])
        loc("#generateBtn").click()
        loc("#historyResult").filter(has_text="文件顺序").wait_for()
        loc("#recoverHistory").click()
        loc("#historyResult").filter(has_text="部分卡包").wait_for()
        self.assertEqual(loc("#previousNames .file-name").count(), 2)
        page.get_by_role("button", name="上移旧版第 2 份 首份.apkg").click()
        loc("#recoverHistory").click()
        loc("#historyResult").filter(has_text="恢复的 2 条").wait_for()
        self.assertIn(".ankiref", loc("#previousNames").inner_text())
        with page.expect_download() as download:
            loc("#historyResult a").click()
        self.assertEqual(len(json.loads(download.value.path().read_bytes())["notes"]), 2)
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)
        loc("#generateBtn").click()
        loc("#previousSummary").filter(has_text="与旧版匹配 2 条").wait_for()
        loc("#questionSearch").fill("")
        loc("#previousMatchFilter").select_option("unmatched")
        self.assertEqual(loc(".preview-card-front").all_text_contents(), ["第三题？"])
        loc("#clearPrevious").click()
        self.assertEqual(loc("#historyResult a").count(), 0)

    def test_selection_reference_keeps_only_downloaded_new_notes_after_reloading(self):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 550})
        loc = page.locator
        original = "问：保留？答：旧内容"
        more = original + "\n问：新增？答：隐藏答案\n问：下次？答：稍后处理"
        loc("#pasteSummary").click()
        loc("#sourceText").fill(more)
        loc("#cardLimit").fill("1")
        loc("#generateBtn").click()
        loc("#batchReference a").filter(has_text="1 条").wait_for()
        loc("#previousLabel").click()
        self.assertIn("累计对照", loc("#useLastPackage").inner_text())
        loc("#useLastPackage").click()
        loc("#packageHint").filter(has_text="历次").wait_for()
        loc("#cardLimit").fill("")
        loc("#generateBtn").click()
        loc("#previousSummary").filter(has_text="累计对照共 1 条").wait_for()
        loc("#questionSearch").fill("新增")
        loc("#saveSelection").click()
        loc("#selectionReference a").filter(has_text="2 条").wait_for()
        self.assertIn("3 条", loc("#batchReference").inner_text())
        self.assertNotIn("隐藏答案", loc("#result").inner_text())
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)
        with page.expect_download() as package:
            loc("#selectionDownloads a").click()
        with page.expect_download() as reference:
            loc("#selectionReference a").click()
        self.assertEqual(Path(package.value.suggested_filename).with_suffix(".ankiref").name,
                         reference.value.suggested_filename)
        saved = self.root / reference.value.suggested_filename
        reference.value.save_as(saved)
        loc("#questionSearch").fill("保留")
        self.assertEqual(loc("#selectionReference a").count(), 0)
        page.reload()
        loc("#pasteSummary").click()
        loc("#sourceText").fill(more)
        loc("#previousLabel").click()
        loc("#previousFiles").set_input_files(saved)
        loc("#generateBtn").click()
        loc("#previousSummary").filter(has_text="与旧版匹配 2 条").wait_for()
        loc("#previousMatchFilter").select_option("unmatched")
        self.assertEqual(loc(".preview-card-front").all_text_contents(), ["下次？"])

    def test_changing_reference_stops_stale_filtered_export_until_the_next_match(self):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 540})
        loc = page.locator
        loc("#pasteSummary").click()
        loc("#sourceText").fill("问：planet？答：旧答\n问：river？答：保密\n问：apple？答：未导入")
        loc("#generateBtn").click()
        search, save = loc("#questionSearch"), loc("#saveSelection")
        search.fill("planet")
        save.click()
        with page.expect_download() as download:
            loc("#selectionReference a").click()
        first = self.root / "上次.ankiref"
        download.value.save_as(first)
        before = json.loads(first.read_bytes())["notes"]
        self.assertEqual(len(before), 1)
        loc("#previousLabel").click()
        search.fill("river")
        delayed = []
        page.route("**/upload", lambda route: delayed.append(route), times=1)
        with page.expect_request("**/upload"):
            save.click()
        with page.expect_event("requestfailed", predicate=lambda req: req.url.endswith("/upload")):
            loc("#previousFiles").set_input_files(first)
            delayed.pop().fulfill(json={"success": True})
        self.assertEqual(loc("#selectionDownloads a").count(), 0)
        self.assertTrue(loc("#selectionOutdated").is_visible())
        self.assertTrue(save.is_disabled())
        search.fill("riv")
        self.assertTrue(save.is_disabled())
        loc("#generateBtn").click()
        loc("#previousSummary").filter(has_text="与旧版匹配 1 条").wait_for()
        self.assertEqual(loc(".preview-card-front").all_text_contents(), ["river？"])
        self.assertTrue(save.is_enabled())
        loc("#updateAnswers").check()
        self.assertTrue(save.is_disabled())
        loc("#updateAnswers").uncheck()
        self.assertTrue(loc("#selectionOutdated").is_hidden())
        save.click()
        with page.expect_download() as download:
            loc("#selectionReference a").click()
        after = json.loads(download.value.path().read_bytes())["notes"]
        self.assertEqual(len(after), 2)
        self.assertIn(before[0], after)
        self.assertNotIn("保密", loc("#result").inner_text())
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_resume_filtered_import_chooses_the_exact_package_and_never_assumes_a_download_was_imported(self):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 535})
        loc = page.locator
        loc("#pasteSummary").click()
        loc("#sourceText").fill("问：第一题？答：旧答\n问：第二题？答：保密\n问：第三题？答：未导入")
        loc("#generateBtn").click()
        loc("#result").wait_for()
        loc("#previousLabel").click()
        choice, use = loc("#lastPackageChoice"), loc("#useLastPackage")
        self.assertTrue(choice.is_hidden())
        full = loc("#downloadButtons a").get_attribute("download")
        requests = []
        page.on("request", lambda r: requests.append(r.url) if r.url.endswith((".apkg", ".ankiref")) else None)

        def subset(term, count):
            loc("#questionSearch").fill(term)
            loc("#saveSelection").click()
            link = loc("#selectionReference a")
            link.filter(has_text=f"{count} 条").wait_for()
            self.assertTrue(choice.is_visible())
            self.assertEqual(choice.input_value(), "")
            self.assertTrue(use.is_disabled())
            choice.select_option("filtered")
            self.assertIn(loc("#selectionDownloads a").get_attribute("download"), loc("#lastPackageInfo").inner_text())
            self.assertIn("已导入筛选包", use.inner_text())
            self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)
            return link.get_attribute("download"), link.get_attribute("href")

        first, _ = subset("第一题", 1)
        second, url = subset("第二题", 1)
        self.assertNotEqual(first, second)
        self.assertEqual(requests, [])
        delayed = []
        page.route("**/*.ankiref", lambda r: delayed.append(r), times=1)
        with page.expect_request("**/*.ankiref"):
            use.click()
        choice.select_option("batch")
        delayed.pop().fulfill(body=b"late")
        self.assertIn(full, loc("#lastPackageInfo").inner_text())
        self.assertIn("已导入整批", use.inner_text())
        self.assertTrue(loc("#packageHint").is_hidden())
        choice.select_option("filtered")
        use.click()
        loc("#previousNames").filter(has_text=second).wait_for()
        self.assertTrue(all(path.endswith(url) for path in requests))
        self.assertEqual(len(requests), 2)
        loc("#updateAnswers").check()
        loc("#generateBtn").click()
        loc("#previousSummary").filter(has_text="与旧版匹配 1 条").wait_for()
        self.assertTrue(choice.is_hidden())
        third, _ = subset("第一题", 2)
        use.click()
        loc("#previousNames").filter(has_text=third).wait_for()
        self.assertTrue(loc("#updateAnswers").is_checked())
        loc("#generateBtn").click()
        loc("#previousSummary").filter(has_text="与旧版匹配 2 条").wait_for()
        loc("#questionSearch").fill("")
        loc("#previousMatchFilter").select_option("unmatched")
        self.assertEqual(loc(".preview-card-front").all_text_contents(), ["第三题？"])
        self.assertNotIn("未导入", loc("#result").inner_text())

    def test_history_recovery_counts_form_overhead_before_uploading_files(self):
        page = self.page
        loc = page.locator
        loc("#pasteSummary").click()
        loc("#sourceText").fill("问：练习？答：保留")
        loc("#generateBtn").click()
        old = self.root / "已导入.apkg"
        with page.expect_download() as event:
            loc("#downloadButtons a").click()
        event.value.save_as(old)
        sent = []
        page.on("request", lambda r: sent.append(r.url) if r.method == "POST" else None)
        with patch.dict(app.config, MAX_CONTENT_LENGTH=old.stat().st_size + 128):
            page.reload()
            loc("#previousLabel").click()
            loc("#previousFiles").set_input_files(old)
            loc("#historyRecovery summary").click()
            loc("#recoverHistory").click()
            loc("#historyResult").filter(has_text="合计超限，本次未发送").wait_for()
            self.assertEqual(sent, [])
            self.assertIn(old.name, loc("#previousNames").inner_text())
            self.assertTrue(loc("#recoverHistory").is_enabled())

    def test_recover_checked_filters_only_after_confirming_and_keep_original_on_cancel(self):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 530})
        loc = page.locator
        loc("#pasteSummary").click()
        text = "问：原题？答：原答"
        loc("#sourceText").fill(text)
        loc("#generateBtn").click()
        loc("#result").wait_for()
        loc("#previousLabel").click()
        use = loc("#useLastPackage")
        use.click()
        loc("#packageHint").wait_for()
        original = loc("#previousNames").inner_text()
        loc("#updateAnswers").check()
        loc("#pasteSummary").click()
        text += "\n问：第一题？答：旧答\n问：第二题？答：保密\n问：第三题？答：保留"
        loc("#sourceText").fill(text)
        loc("#generateBtn").click()
        loc("#previousSummary").filter(has_text="与旧版匹配 1 条").wait_for()
        saved = []
        for term in ("第一题", "第二题", "第三题"):
            loc("#questionSearch").fill(term)
            with page.expect_response("**/upload") as result:
                loc("#saveSelection").click()
            saved.append(result.value.json())
            self.assertEqual(saved[-1]["reference"]["count"], 2)

        requests = []
        page.on("request", lambda r: requests.append(r.url) if r.url.endswith((".apkg", ".ankiref")) else None)
        choice = loc("#lastPackageChoice")
        choice.select_option("filtered")
        self.assertIn("各自独立", loc("#lastPackageInfo").inner_text())
        choice.select_option("history")
        checks = loc("#filteredHistory input")
        self.assertEqual(checks.count(), 3)
        self.assertTrue(use.is_disabled())
        self.assertNotIn("保密", loc("#filteredHistory").inner_text())
        checks.nth(0).check()
        checks.nth(2).check()
        self.assertIn("读取 2 份", use.inner_text())
        self.assertEqual(requests, [])
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

        delayed = []
        page.route("**/*.apkg", lambda r: delayed.append(r), times=1)
        with page.expect_request("**/*.apkg"):
            use.click()
        checks.nth(2).uncheck()
        delayed.pop().fulfill(body=b"late")
        loc("#cancelLastPackage").wait_for(state="hidden")
        self.assertEqual(loc("#previousNames").inner_text(), original)
        checks.nth(2).check()
        use.click()
        loc("#previousNames").filter(has_text=saved[2]["files"]["apkg"]).wait_for()
        self.assertIn(saved[0]["reference"]["filename"], loc("#previousNames").inner_text())
        self.assertEqual(len(requests), 4)
        for request, suffix in zip(requests, [saved[0]["reference"]["url"], saved[2]["download_urls"]["apkg"]] * 2):
            self.assertTrue(request.endswith(suffix))
        loc("#generateBtn").click()
        loc("#historyResult").filter(has_text="请先核对").wait_for()
        loc("#recoverHistory").click()
        loc("#historyResult").filter(has_text="恢复的 3 条").wait_for()
        self.assertTrue(loc("#updateAnswers").is_checked())
        loc("#pasteSummary").click()
        loc("#sourceText").fill(text.replace("旧答", "新答"))
        with page.expect_response("**/upload") as response:
            loc("#generateBtn").click()
        stats = response.value.json()["stats"]
        self.assertEqual((stats["previous_matches"], stats["answers_revised"]), (3, 1))
        loc("#lastPackageChoice").wait_for(state="hidden")
        self.assertEqual(checks.count(), 0)

    def test_ocr_prompt_repair_is_explicit_and_current_only_for_the_selected_package(self):
        from core import AnkiCard, AnkiExporter
        from core.package_index import PackageIndex

        old = AnkiExporter()
        old.add_cards([AnkiCard("问 · 地名？", "京都", "qa", [], ""), AnkiCard("保留？", "原文", "qa", [], "")])
        path = self.root / "初版.apkg"
        with patch("core.anki_exporter.time", return_value=1750000000):
            old.export(str(path))
        page = self.page
        page.set_viewport_size({"width": 320, "height": 520})
        loc = page.locator
        loc("#pasteSummary").click()
        loc("#sourceText").fill("问：地名？答：京都\n问：保留？答：原文")
        loc("#previousLabel").click()
        repair = loc("#repairOcrPrompts")
        self.assertTrue(repair.is_hidden())
        loc("#previousFiles").set_input_files(path)
        repair.wait_for()
        self.assertFalse(repair.is_checked())
        loc("#updateAnswers").check()
        loc("#checkBtn").click()
        loc("#checkResult").filter(has_text="匹配旧版 1 条").wait_for()
        repair.check()
        loc("#checkBtn").click()
        loc("#checkResult").filter(has_text="1 条问答已修正问标").wait_for()
        self.assertNotIn("京都", loc("#checkResult").inner_text())
        loc("#generateBtn").click()
        loc("#result").filter(has_text="1 条问答已修正问标").wait_for()
        loc("#previousMatchFilter").select_option("changes")
        with page.expect_response("**/upload") as response:
            loc("#saveSelection").click()
        data = response.value.json()
        self.assertEqual(data["stats"]["matched_changes"], 1)
        self.assertEqual(data["stats"]["notes_generated"], 1)
        index = PackageIndex(self.root / "output" / data["files"]["apkg"])
        self.assertEqual(index.guids, {old.deck.notes[0].guid})
        loc("#clearPrevious").click()
        self.assertTrue(repair.is_hidden())
        loc("#previousFiles").set_input_files(path)
        repair.wait_for()
        self.assertFalse(repair.is_checked())
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_previous_package_filter_can_export_just_unmatched_notes_across_pages(self):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 550})
        page.locator("#pasteSummary").click()
        original = "问：原题？答：旧答\n春{{c1::去}}秋{{c3::来}}"
        page.locator("#sourceText").fill(original)
        page.locator("#generateBtn").click()
        with page.expect_download() as event:
            page.locator("a.download-btn").first.click()
        old = self.root / "original.apkg"
        event.value.save_as(str(old))
        page.locator("#pasteSummary").click()
        additions = [f"问：新题{i}？答：新答{i}" for i in range(6)]
        page.locator("#sourceText").fill("\n".join([additions[0], original, *additions[1:]]))
        page.locator("#outputFormat").select_option("all")
        page.locator("#previousLabel").click()
        page.locator("#previousFiles").set_input_files(old)
        page.locator("#generateBtn").click()
        match = page.get_by_label("筛选旧版匹配状态")
        match.select_option(label="未匹配旧版（6 条）")
        self.assertEqual(page.locator("#statCards").inner_text(), "9")
        page.locator("#nextPage").click()
        self.assertEqual(page.locator(".preview-card-front").inner_text(), "新题5？")
        page.locator("#batchEdit").click()
        page.locator("#keepMatches").click()
        page.locator("#saveNotes").click()
        page.locator("#editor").wait_for(state="hidden")
        self.assertEqual(match.input_value(), "unmatched")
        self.assertEqual(page.locator("#statCards").inner_text(), "6")
        self.assertIn("匹配 0 条", page.locator("#previousSummary").inner_text())
        self.assertIn("未覆盖全部旧笔记", page.locator("#batchReference").inner_text())
        self.assertIn("8 条", page.locator("#batchReference a").inner_text())
        self.assertNotIn("新答", page.locator("#result").inner_text())
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)
        with page.expect_download() as download:
            page.get_by_text("下载 Flashcards JSON").click()
        path = self.root / "unmatched.json"
        download.value.save_as(str(path))
        records = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual([r["front"] for r in records], [f"新题{i}？" for i in range(6)])
        page.locator("#clearPrevious").click()
        page.locator("#useLastPackage").click()
        page.locator("#packageHint").filter(has_text="累计对照").wait_for()
        page.locator("#generateBtn").click()
        # 同一批材料保留之前的两条排除决定，恢复勾选后才会全部导出。
        page.locator("#previousSummary").filter(has_text="与旧版匹配 6 条").wait_for()
        self.assertIn("累计对照共 8 条", page.locator("#previousSummary").inner_text())
        page.locator("#openEditor").click()
        page.locator("#includeAll").click()
        page.locator("#saveNotes").click()
        page.locator("#editor").wait_for(state="hidden")
        page.locator("#previousSummary").filter(has_text="与旧版匹配 8 条").wait_for()

    def test_previous_package_is_exclusive_and_explains_what_the_index_can_compare(self):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 600})
        page.locator("#pasteSummary").click()
        page.locator("#sourceText").fill("问：修订？答：保密旧答\n问：不变？答：同答")
        page.locator("#generateBtn").click()
        with page.expect_download() as event:
            page.locator("a.download-btn").first.click()
        old = self.root / "旧版.apkg"
        event.value.save_as(str(old))
        page.reload()
        page.locator("#pasteSummary").click()
        page.locator("#sourceText").fill("第一章 更新\n问：修订？答：新值\n问：不变？答：同答")
        page.locator("#previousLabel").click()
        previous = page.locator("#previousFiles")
        previous.set_input_files(old)
        self.assertTrue(page.locator("#packageHint").is_visible())
        self.assertTrue(page.locator("#previousPages").is_hidden())
        previous.set_input_files({"name": "另一个.txt", "mimeType": "text/plain", "buffer": b"more"})
        page.locator("#error").filter(has_text="单独选择").wait_for()
        self.assertNotIn("另一个", page.locator("#previousNames").inner_text())
        page.locator("#outputFormat").select_option("quizlet")
        self.assertTrue(page.locator("#previousTools").is_hidden())
        page.locator("#outputFormat").select_option("apkg")
        page.locator("#updateAnswers").check()
        page.locator("#generateBtn").click()
        summary = page.locator("#previousSummary")
        summary.filter(has_text="与旧版匹配 2 条").wait_for()
        self.assertIn("修订答案 1 条", summary.inner_text())
        self.assertNotIn("保密旧答", page.locator("#result").inner_text())
        page.locator("#openEditor").click()
        page.locator("#oldAnswerBlock").filter(has_text="索引不含旧答案").wait_for()
        self.assertEqual(page.locator("#noteBack").input_value(), "新值")
        self.assertEqual(page.locator("#oldAnswer").text_content(), "")
        page.locator("#nextNote").click()
        self.assertTrue(page.locator("#oldAnswerBlock").is_hidden())
        page.locator("#cancelEdit").click()
        page.locator("#clearPrevious").click()
        self.assertTrue(page.locator("#packageHint").is_hidden())
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_original_sides_restore_independently_of_reference_answers_and_cloze_extras(self):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 540})
        page.locator("#pasteSummary").click()
        page.locator("#sourceText").fill("问：甲？答：<em>本次</em>\n四季{{c1::春}}和{{c5::秋}}")
        page.locator("#previousLabel").click()
        page.locator("#previousFiles").set_input_files(
            {"name": "旧.txt", "mimeType": "text/plain", "buffer": "问：甲？答：旧答案".encode()})
        page.locator("#updateAnswers").check()
        page.locator("#generateBtn").click()
        page.locator("#openEditor").click()
        page.locator("#editor").wait_for()
        panel = page.locator("#originalNote")
        self.assertTrue(panel.is_hidden())
        front, back = page.locator("#noteFront"), page.locator("#noteBack")
        front.fill("新题面")
        back.fill("手动修改")
        panel.locator("summary").click()
        panel.get_by_text("只还原答案").wait_for()
        self.assertEqual(page.locator("#oldAnswer").inner_text(), "旧答案")
        self.assertIn("原始题面", page.locator("#oldAnswerSource").inner_text())
        self.assertTrue(page.locator("#rematchHint").is_visible())
        self.assertIn("<em>本次</em>", panel.inner_text())
        self.assertEqual(panel.locator("em").count(), 0)
        panel.get_by_text("只还原答案").click()
        self.assertEqual((front.input_value(), back.input_value()), ("新题面", "<em>本次</em>"))
        page.locator("#nextNote").click()
        self.assertTrue(panel.is_hidden())
        self.assertTrue(page.locator("#rematchHint").is_hidden())
        front.fill("四季{{c1::夏}}和{{c5::冬}}")
        back.fill("补充")
        panel.locator("summary").click()
        panel.get_by_text("只还原题面").click()
        self.assertEqual((front.input_value(), back.input_value()), ("四季{{c1::春}}和{{c5::秋}}", "补充"))
        self.assertIn("原来为空", panel.inner_text())
        page.locator("#includeNote").uncheck()
        self.assertTrue(panel.get_by_text("只还原补充说明").is_disabled())
        page.locator("#includeNote").check()
        panel.get_by_text("只还原补充说明").click()
        self.assertEqual(back.input_value(), "")
        self.assertTrue(panel.is_hidden())
        page.locator("#saveNotes").click()
        page.locator("#editor").wait_for(state="hidden")
        self.assertNotIn("春", page.locator("#result").inner_text())
        page.locator("#originalSides:empty").wait_for(state="attached")
        page.get_by_label("查看与编辑第 1 条笔记").click()
        panel.locator("summary").click()
        panel.get_by_text("只还原题面").click()
        self.assertEqual(front.input_value(), "甲？")
        self.assertTrue(page.locator("#rematchHint").is_hidden())

    def test_editor_compares_answers_without_saving_references_or_losing_applied_edits(self):
        page = self.page
        page.locator("#pasteSummary").click()
        page.locator("#sourceText").fill("问：修订？答：新值\n问：保留？答：原值")
        page.locator("#previousLabel").click()

        def use_reference(answer):
            file = {"name": "对照.txt", "mimeType": "text/plain",
                    "buffer": f"问：修订？答：{answer}\n问：保留？答：原值".encode()}
            page.locator("#previousFiles").set_input_files(file)
            page.locator("#updateAnswers").check()
            page.locator("#generateBtn").click()
            page.locator("#previousSummary").filter(has_text="修订答案 1 条").wait_for()
            self.assertNotIn(answer, page.locator("#result").inner_text())
            page.locator("#openEditor").click()
            page.locator("#oldAnswerBlock").wait_for()
            self.assertEqual(page.locator("#oldAnswer").inner_text(), answer)
            self.assertIn("对照.txt", page.locator("#oldAnswerSource").inner_text())

        use_reference("<b>初始旧值</b>")
        self.assertEqual(page.locator("#noteBack").input_value(), "新值")
        page.locator("#noteBack").fill("手工修订")
        page.locator("#draftTools summary").click()
        with page.expect_download() as event:
            page.locator("#exportDraft").click()
        draft = self.root / "revision.json"
        event.value.save_as(str(draft))
        self.assertNotIn("初始旧值", draft.read_text(encoding="utf-8"))
        page.locator("#saveNotes").click()
        page.locator("#editor").wait_for(state="hidden")
        page.locator("#clearPrevious").click()
        use_reference("另一份旧值")
        self.assertEqual(page.locator("#noteBack").input_value(), "手工修订")
        page.locator("#nextNote").click()
        self.assertTrue(page.locator("#oldAnswerBlock").is_hidden())
        self.assertEqual(page.locator("#oldAnswer").text_content(), "")

    def test_previous_pdf_can_be_used_for_anki_only_and_removed(self):
        page = self.page
        page.locator("#pasteSummary").click()
        page.locator("#sourceText").fill("问：相同题？答：相同答案\n问：新题？答：新答案")
        page.locator("#previousLabel").click()
        demo = Path(__file__).resolve().parents[1] / "examples" / "demo_ai_textbook.pdf"
        page.locator("#previousFiles").set_input_files(demo)
        previous_pages = page.get_by_label("旧版 PDF 页码范围", exact=True)
        previous_pages.fill("2-3")
        with patch("pdfplumber.page.Page.extract_text", return_value="问：相同题？答：相同答案\n问：旧题？答：不带入"):
            page.locator("#generateBtn").click()
            page.locator("#previousSummary").wait_for()
        self.assertIn("匹配 1 条", page.locator("#previousSummary").inner_text())
        self.assertIn("2-3", page.locator("#previousSummary").inner_text())
        self.assertNotIn("旧题", page.locator("#result").inner_text())
        page.locator("#outputFormat").select_option("quizlet")
        self.assertTrue(page.locator("#previousTools").is_hidden())
        page.locator("#generateBtn").click()
        page.get_by_text("下载 Quizlet CSV").wait_for()
        self.assertTrue(page.locator("#previousSummary").is_hidden())
        page.locator("#outputFormat").select_option("apkg")
        self.assertIn(demo.name, page.locator("#previousNames").inner_text())
        self.assertEqual(previous_pages.input_value(), "2-3")
        page.locator("#clearPrevious").click()
        self.assertFalse(page.locator("#previousNames").inner_text())
        self.assertTrue(previous_pages.is_hidden())
        self.assertEqual(previous_pages.input_value(), "")

    def test_reference_files_can_be_appended_and_reordered_independently(self):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 640})
        pdf = (Path(__file__).resolve().parents[1] / "examples" / "demo_ai_textbook.pdf").read_bytes()
        book = {"name": "课本.pdf", "buffer": pdf, "mimeType": "application/pdf"}
        table = {"name": "词表.tsv", "buffer": "原题？\t甲\n旧版专属\t乙".encode(), "mimeType": "text/plain"}
        page.locator("#fileInput").set_input_files(book)
        page.locator("#previousLabel").click()
        page.locator("#previousFiles").set_input_files(book)
        page.locator("#previousFiles").set_input_files(table)
        page.get_by_label("上移旧版第 2 份 词表.tsv").press("Enter")
        self.assertIn("1. 词表.tsv", page.locator("#previousNames .file-name").first.inner_text())
        self.assertTrue(page.locator("#previousNames").evaluate("el => el.scrollWidth === el.clientWidth"))
        with patch("pdfplumber.page.Page.extract_text", return_value="问：原题？答：甲"):
            page.locator("#generateBtn").click()
            page.locator("#previousSummary").wait_for()
        self.assertIn("匹配 1 条", page.locator("#previousSummary").inner_text())
        self.assertNotIn("旧版专属", page.locator("#result").inner_text())
        page.get_by_label("移除旧版 课本.pdf").click()
        self.assertIn("新选项尚未应用", page.locator(".result-title").inner_text())
        self.assertEqual(page.locator("#fileList .file-name").inner_text(), "1. 课本.pdf")
        self.assertNotIn("课本.pdf", page.locator("#previousNames").inner_text())

    def test_same_front_review_preserves_distinct_answers_and_rechecks_after_edits(self):
        page = self.page
        page.locator("#pasteSummary").click()
        page.locator("#sourceText").fill("问：同题？答：秘密甲\n问：不同题？答：秘密乙\n"
                                         "问：同题？答：秘密丙\n问：同题？答：秘密甲")
        page.locator("#generateBtn").click()
        page.locator("#sameFrontOnly").check()
        self.assertIn("跳过 1 条重复笔记", page.locator("#batchSummary").inner_text())
        self.assertEqual(page.locator(".preview-card").count(), 2)
        self.assertNotIn("秘密", page.locator("#preview").inner_text())
        page.get_by_label("查看与编辑第 3 条笔记").click()
        page.locator("#editor").wait_for()
        self.assertEqual(page.locator("#noteBack").input_value(), "秘密丙")
        page.locator("#noteFront").fill("已区分的题面？")
        page.locator("#saveNotes").click()
        page.locator("#editor").wait_for(state="hidden")
        self.assertTrue(page.locator("#reviewFilter").is_hidden())
        self.assertEqual(page.locator(".preview-card").count(), 3)

    def test_same_front_groups_concept_and_qa_but_keeps_masked_clozes_separate(self):
        page = self.page
        page.locator("#fileInput").set_input_files([
            {"name": "教材.txt", "mimeType": "text/plain",
             "buffer": "光合作用是植物制造有机物的过程。\n城市{{c1::巴黎}}".encode()},
            {"name": "摘录.tsv", "mimeType": "text/tab-separated-values",
             "buffer": "📖 光合作用\t另一解释\n城市［…］\t普通答案".encode()},
        ])
        page.locator("#bidirectional").check()
        page.locator("#generateBtn").click()
        page.locator("#sameFrontOnly").check()
        self.assertEqual(page.locator(".preview-card-front").all_text_contents(), ["📖 光合作用"] * 2)
        self.assertIn("2 条笔记 · 4 张 Anki 卡片", page.locator("#previewTitle").inner_text())
        self.assertNotIn("另一解释", page.locator("#previewCards").inner_text())
        for kind, label in [("qa", "问答"), ("concept", "概念")]:
            page.locator("#questionType").select_option(kind)
            self.assertIn(label, page.locator(".preview-card-type").inner_text())
        page.locator("#questionType").select_option("")
        page.locator("#batchEdit").click()
        page.locator("#editor").wait_for()
        self.assertIn("植物制造", page.locator("#noteBack").input_value())
        page.locator("#nextNote").click()
        self.assertEqual(page.locator("#noteBack").input_value(), "另一解释")
        self.assertTrue(page.locator("#nextNote").is_disabled())

    def test_same_front_order_applies_even_when_every_note_has_a_match(self):
        page = self.page
        page.locator("#pasteSummary").click()
        page.locator("#sourceText").fill("问：题A？答：甲\n问：题B？答：甲\n问：题A？答：乙\n问：题B？答：乙")
        page.locator("#generateBtn").click()
        page.locator("#sameFrontOnly").check()
        self.assertEqual(page.locator(".preview-card-front").all_text_contents(), ["题A？", "题A？", "题B？", "题B？"])
        page.get_by_label("查看与编辑第 1 条笔记").click()
        page.locator("#nextNote").click()
        self.assertEqual(page.locator("#noteIndex").input_value(), "3")
        self.assertEqual(page.locator("#noteBack").input_value(), "乙")
        page.locator("#nextNote").click()
        self.assertEqual(page.locator("#noteIndex").input_value(), "2")
        page.locator("#matchesOnly").uncheck()
        page.locator("#previousNote").click()
        self.assertEqual(page.locator("#noteIndex").input_value(), "1")

    def test_choose_one_section_within_the_filter_without_mixing_same_named_files(self):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 540})
        page.locator("#fileInput").set_input_files([
            {"name": "课本.txt", "mimeType": "text/plain", "buffer": text.encode()}
            for text in (
                "第一章 词汇\n第一节 城市\n问：城市甲？答：巴黎\n第二节 人物\n问：人物？答：作者",
                "第一章 词汇\n第一节 城市\n问：城市乙？答：伦敦\n地点{{c1::隐藏}}\n问：城市丙？答：东京",
            )
        ])
        page.locator("#outputFormat").select_option("all")
        page.locator("#bidirectional").check()
        page.locator("#generateBtn").click()
        page.locator("#result").wait_for()
        self.assertNotIn("第一章", page.locator("#preview").inner_text())
        page.locator("#questionType").select_option("qa")
        page.locator("#batchEdit").click()
        scope = page.get_by_label("按材料或章节核对")
        scope.wait_for()
        labels = scope.locator("option").all_text_contents()
        self.assertIn("1. 课本.txt · 第一章 词汇 · 第一节 城市（1 条）", labels)
        scope.select_option(label="1. 课本.txt · 第一章 词汇 · 第一节 城市（1 条）")
        self.assertTrue(page.locator("#nextNote").is_disabled())
        self.assertTrue(page.locator("#previousNote").is_disabled())
        scope.select_option(label="2. 课本.txt · 第一章 词汇 · 第一节 城市（2 条）")
        self.assertEqual(page.locator("#noteIndex").input_value(), "3")
        self.assertIn("第一节 城市", page.locator("#noteInfo").inner_text())
        page.locator("#noteBack").fill("已修改")
        page.locator("#nextNote").click()
        self.assertEqual(page.locator("#noteIndex").input_value(), "5")
        self.assertIn("导出 5 条笔记", page.locator("#editorCount").inner_text())
        page.locator("#keepMatches").click()
        self.assertIn("导出 2 条笔记，预计 4 张 Anki 卡", page.locator("#editorCount").inner_text())
        self.assertTrue(page.locator("#editor").evaluate("e => e.scrollWidth <= e.clientWidth"))
        page.locator("#saveNotes").click()
        page.locator("#editor").wait_for(state="hidden")
        self.assertEqual(page.locator("#statCards").inner_text(), "4")
        with page.expect_download() as event:
            page.get_by_text("下载 Flashcards JSON").click()
        path = self.root / "chapter.json"
        event.value.save_as(str(path))
        records = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual([(r["front"], r["back"]) for r in records], [("城市乙？", "已修改"), ("城市丙？", "东京")])
        self.assertEqual(records[0]["tags"], ["第一章 词汇", "第一节 城市"])

    def test_all_visible_filter_skips_exclusions_and_editor_can_restore_one_section(self):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 580})
        page.locator("#pasteSummary").click()
        page.locator("#sourceText").fill(
            "第一章 甲\n问：练习一？答：甲\n第二章 乙\n问：练习二？答：乙\n问：练习三？答：丙\n"
            "第三章 丁\n问：练习四？答：丁\n问：练习五？答：戊"
        )
        page.locator("#outputFormat").select_option("all")
        page.locator("#generateBtn").click()
        page.locator("#openEditor").click()
        scope = page.locator("#materialScope")
        scope.select_option(label="第二章 乙（2 条）")
        page.locator("#noteBack").fill("校订过的乙")
        page.locator("#excludeMatches").click()
        scope.select_option(label="第三章 丁（2 条）")
        page.locator("#nextNote").click()
        page.locator("#includeNote").uncheck()
        page.locator("#saveNotes").click()
        page.locator("#editor").wait_for(state="hidden")
        page.locator("#questionType").select_option("qa")
        page.get_by_label("查看与编辑第 1 条笔记").click()
        page.locator("#nextNote").click()
        self.assertEqual(page.locator("#noteIndex").input_value(), "4")
        self.assertTrue(page.locator("#nextNote").is_disabled())
        self.assertNotIn("已排除", scope.text_content())
        page.locator("#cancelEdit").click()

        page.locator("#openEditor").click()
        scope.select_option(label="已修改内容（1 条）")
        self.assertEqual(page.locator("#noteBack").input_value(), "校订过的乙")
        self.assertFalse(page.locator("#includeNote").is_checked())
        scope.select_option(label="已排除（3 条）")
        page.locator("#includeNote").check()
        page.locator("#nextNote").click()
        self.assertEqual(page.locator("#noteIndex").input_value(), "3")
        scope.select_option(label="已排除 · 第二章 乙（2 条）")
        page.locator("#includeMatches").click()
        self.assertIn("导出 4 条笔记", page.locator("#editorCount").inner_text())
        self.assertTrue(page.locator("#editor").evaluate("e => e.scrollWidth <= e.clientWidth"))
        page.locator("#saveNotes").click()
        page.locator("#editor").wait_for(state="hidden")
        self.assertNotIn("校订过的乙", page.locator("#preview").inner_text())
        with page.expect_download() as download:
            page.get_by_text("下载 Flashcards JSON").click()
        path = self.root / "restored-chapter.json"
        download.value.save_as(str(path))
        records = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual([r["back"] for r in records], ["甲", "校订过的乙", "丙", "丁"])

    def test_bulk_counts_follow_included_notes_per_scope_and_whole_batch(self):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 540})
        page.locator("#pasteSummary").click()
        page.locator("#sourceText").fill("第一章 甲\n问：首题？答：一\n{{c1::春}}和{{c2::夏}}、{{c2::秋}}与{{c4::冬}}\n"
                                         "第二章 乙\n问：尾题？答：二")
        page.locator("#bidirectional").check()
        page.locator("#generateBtn").click()
        page.locator("#openEditor").click()
        scope = page.locator("#materialScope")
        scope.select_option(label="第一章 甲（2 条）")
        count = page.locator("#bulkCount")
        self.assertEqual(count.inner_text(), "范围内已选 2 / 2 条，预计 5 / 5 张卡")
        page.locator("#includeNote").uncheck()
        self.assertIn("1 / 2 条，预计 3 / 5 张卡", count.inner_text())
        self.assertIn("预计 5 张 Anki 卡", page.locator("#editorCount").inner_text())
        page.locator("#keepMatches").click()
        self.assertIn("2 / 2 条，预计 5 / 5 张卡", count.inner_text())
        scope.select_option(label="第二章 乙（1 条）")
        self.assertIn("0 / 1 条，预计 0 / 2 张卡", count.inner_text())
        page.locator("#undoSelection").click()
        self.assertIn("1 / 1 条，预计 2 / 2 张卡", count.inner_text())
        self.assertTrue(page.locator("#editor").evaluate("e => e.scrollWidth <= e.clientWidth"))
        page.locator("#cancelEdit").click()
        page.locator("#outputFormat").select_option("quizlet")
        page.locator("#generateBtn").click()
        page.get_by_text("下载 Quizlet CSV").wait_for()
        page.locator("#openEditor").click()
        scope.select_option(label="第一章 甲（2 条）")
        self.assertEqual(count.inner_text(), "范围内已选 2 / 2 条")

    def test_chapter_inclusion_and_exclusion_accumulate_until_apply(self):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 600})
        page.locator("#pasteSummary").click()
        page.locator("#sourceText").fill("第一章 甲\n问：甲题？答：一\n第二章 乙\n问：乙题？答：二\n"
                                         "第三章 丙\n问：丙题？答：三\n问：丁题？答：四")
        page.locator("#outputFormat").select_option("all")
        page.locator("#generateBtn").click()
        page.locator("#openEditor").click()
        scope = page.locator("#materialScope")
        scope.wait_for()
        count = page.locator("#editorCount")
        scope.select_option(label="第一章 甲（1 条）")
        page.locator("#noteBack").fill("修订后")
        page.locator("#excludeMatches").click()
        scope.select_option(label="第二章 乙（1 条）")
        page.locator("#excludeMatches").click()
        self.assertIn("导出 2 条笔记", count.inner_text())
        scope.select_option(label="第三章 丙（2 条）")
        page.locator("#includeNote").uncheck()
        scope.select_option(label="第一章 甲（1 条）")
        page.locator("#includeMatches").click()
        self.assertIn("导出 2 条笔记", count.inner_text())
        self.assertEqual(page.locator("#noteBack").input_value(), "修订后")
        page.locator("#keepMatches").click()
        self.assertIn("导出 1 条笔记", count.inner_text())
        scope.select_option(label="第二章 乙（1 条）")
        page.locator("#includeMatches").click()
        self.assertIn("导出 2 条笔记", count.inner_text())
        self.assertTrue(page.locator("#editor").evaluate("e => e.scrollWidth <= e.clientWidth"))
        page.locator("#saveNotes").click()
        page.locator("#editor").wait_for(state="hidden")
        with page.expect_download() as event:
            page.get_by_text("下载 Flashcards JSON").click()
        path = self.root / "chapters.json"
        event.value.save_as(str(path))
        records = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual([(r["front"], r["back"]) for r in records], [("甲题？", "修订后"), ("乙题？", "二")])

    def test_editor_steps_through_filtered_results_across_pages_and_keeps_original_indices(self):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 540})
        page.locator("#pasteSummary").click()
        text = "\n".join(f"问：其他{i}？答：原答{i}\n问：目标{i}？答：核对{i}" for i in range(1, 7))
        page.locator("#sourceText").fill(text)
        page.locator("#outputFormat").select_option("flashcards")
        page.locator("#generateBtn").click()
        page.locator("#questionSearch").fill("目标")
        page.locator("#batchEdit").click()
        page.locator("#noteBack").fill("修改一")
        page.locator("#nextNote").click()
        number = page.locator("#noteIndex")
        self.assertEqual(number.input_value(), "4")
        page.locator("#noteFront").fill("改过的题面？")
        page.locator("#previousNote").click()
        self.assertEqual(page.locator("#noteBack").input_value(), "修改一")
        self.assertTrue(page.locator("#previousNote").is_disabled())
        page.locator("#nextNote").click()
        self.assertEqual(page.locator("#noteFront").input_value(), "改过的题面？")
        number.fill("3")
        number.press("Enter")
        scope = page.get_by_label("仅在匹配项间切换")
        self.assertFalse(scope.is_checked())
        self.assertEqual(page.locator("#noteBack").input_value(), "原答2")
        scope.check()
        self.assertEqual(number.input_value(), "2")
        page.locator("#cancelEdit").click()
        page.locator("#nextPage").click()
        page.get_by_label("查看与编辑第 12 条笔记").click()
        page.locator("#editor").wait_for()
        self.assertTrue(page.locator("#nextNote").is_disabled())
        page.locator("#previousNote").click()
        self.assertEqual(number.input_value(), "10")
        self.assertIn("5 / 6", page.locator("#bulkInfo").inner_text())
        self.assertTrue(page.locator("#editor").evaluate("e => e.scrollWidth <= e.clientWidth"))
        page.locator("#noteBack").fill("修改五")
        page.locator("#saveNotes").click()
        page.locator("#editor").wait_for(state="hidden")
        with page.expect_download() as download:
            page.get_by_text("下载 Flashcards JSON").click()
        path = self.root / "filtered.json"
        download.value.save_as(str(path))
        records = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(len(records), 12)
        self.assertEqual([r["back"] for r in records[8:10]], ["原答5", "修改五"])

    def test_batch_filter_uses_all_pages_and_preserves_previous_exclusions_until_restored(self):
        page = self.page
        page.locator("#pasteSummary").click()
        questions = [f"问：练习{i}？答：答案{i}" for i in range(6)]
        questions.extend(["问：其他？答：待排除", "测试{{c1::甲}}{{c1::乙}}{{c3::丙}}"])
        page.locator("#sourceText").fill("\n".join(questions))
        page.locator("#bidirectional").check()
        page.locator("#generateBtn").click()
        page.locator("#questionSearch").fill("其他")
        page.get_by_label("查看与编辑第 7 条笔记").click()
        page.locator("#editor").wait_for()
        self.assertEqual(page.locator("#noteIndex").input_value(), "7")
        page.locator("#includeNote").uncheck()
        page.locator("#saveNotes").click()
        page.locator("#editor").wait_for(state="hidden")
        page.locator("#questionSearch").fill("练习")
        page.locator("#nextPage").click()
        self.assertEqual(page.locator(".preview-card").count(), 1)
        page.locator("#batchEdit").click()
        page.locator("#keepMatches").click()
        self.assertIn("预计 12 张 Anki 卡", page.locator("#editorCount").inner_text())
        page.locator("#cancelEdit").click()
        self.assertEqual(page.locator("#statNotes").inner_text(), "7")
        page.locator("#batchEdit").click()
        page.locator("#excludeMatches").click()
        self.assertEqual(page.locator("#editorCount").inner_text(), "导出 1 条笔记，预计 2 张 Anki 卡，排除 7 条。")
        page.locator("#saveNotes").click()
        page.locator("#editor").wait_for(state="hidden")
        page.locator("#clearFilter").click()
        self.assertEqual(page.locator("#statCards").inner_text(), "2")
        self.assertEqual(page.locator(".preview-card-front").inner_text(), "测试［…］［…］［…］")
        page.locator("#openEditor").click()
        page.locator("#includeAll").click()
        page.locator("#saveNotes").click()
        page.locator("#editor").wait_for(state="hidden")
        self.assertEqual(page.locator("#statNotes").inner_text(), "8")
        self.assertEqual(page.locator("#statCards").inner_text(), "16")

    def test_undo_bulk_selection_keeps_prior_exclusions_text_edits_and_later_individual_choices(self):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 560})
        page.locator("#pasteSummary").click()
        page.locator("#sourceText").fill("问：先前？答：不选\n问：目标？答：甲\n问：乙题？答：乙\n问：丙题？答：丙")
        page.locator("#outputFormat").select_option("all")
        page.locator("#generateBtn").click()
        page.locator("#openEditor").click()
        page.locator("#editor").wait_for()
        page.locator("#includeNote").uncheck()
        page.locator("#saveNotes").click()
        page.locator("#editor").wait_for(state="hidden")
        page.locator("#questionSearch").fill("目标")
        page.locator("#batchEdit").click()
        page.locator("#noteBack").fill("本轮修订")
        page.locator("#keepMatches").click()
        undo = page.locator("#undoSelection")
        count = page.locator("#editorCount")
        self.assertIn("导出 1 条", count.inner_text())
        self.assertTrue(undo.is_visible())
        self.assertIn("2 条", undo.inner_text())
        page.locator("#keepMatches").click()
        undo.press("Enter")
        self.assertTrue(undo.is_hidden())
        self.assertIn("导出 3 条", count.inner_text())
        self.assertEqual(page.locator("#noteBack").input_value(), "本轮修订")
        page.locator("#includeAll").click()
        self.assertIn("导出 4 条", count.inner_text())
        undo.click()
        self.assertIn("导出 3 条", count.inner_text())
        page.locator("#keepMatches").click()
        page.locator("#matchesOnly").uncheck()
        page.locator("#nextNote").click()
        page.locator("#includeNote").check()
        page.locator("#includeNote").uncheck()
        self.assertIn("1 条", undo.inner_text())
        undo.click()
        self.assertIn("导出 2 条", count.inner_text())
        self.assertTrue(page.locator("#editor").evaluate("el => el.scrollWidth <= el.clientWidth"))
        page.locator("#saveNotes").click()
        page.locator("#editor").wait_for(state="hidden")
        with page.expect_download() as event:
            page.get_by_text("下载 Flashcards JSON").click()
        path = self.root / "selection.json"
        event.value.save_as(str(path))
        self.assertEqual([row["back"] for row in json.loads(path.read_text("utf-8"))], ["本轮修订", "丙"])
        page.locator("#openEditor").click()
        page.locator("#includeAll").click()
        page.locator("#cancelEdit").click()
        page.locator("#openEditor").click()
        page.locator("#editor").wait_for()
        self.assertTrue(undo.is_hidden())
        self.assertIn("导出 2 条", count.inner_text())

    def test_source_filter_distinguishes_same_names_and_stays_empty_after_exclusion(self):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 640})
        page.locator("#fileInput").set_input_files([
            {"name": "词汇.tsv", "mimeType": "text/plain", "buffer": rows.encode()}
            for rows in ("天气\t晴\n物候\t{{c1::春}}", "天气\t雨\n物候\t{{c2::秋}}")])
        page.locator("#pasteSummary").click()
        page.locator("#sourceText").fill("问：天气？答：雪")
        page.locator("#generateBtn").click()
        source = page.get_by_label("筛选材料")
        source.select_option(label="1. 词汇.tsv（2 条）")
        self.assertEqual(page.locator(".preview-card").count(), 2)
        self.assertIn("1. 词汇.tsv", page.locator(".preview-footer").first.inner_text())
        source.select_option(label="2. 词汇.tsv（2 条）")
        page.locator("#questionType").select_option("cloze")
        self.assertEqual(page.locator(".preview-card").count(), 1)
        self.assertNotIn("秋", page.locator("#preview").inner_text())
        page.get_by_label("从第 4 条笔记开始自测").click()
        page.locator("#reviewTitle").filter(has_text="c2").wait_for()
        self.assertIn("1 / 1", page.locator("#reviewProgress").inner_text())
        page.locator("#closeReview").click()
        page.locator("#questionType").select_option("")
        page.locator("#questionSearch").fill("天气")
        self.assertEqual(page.locator(".preview-card").count(), 1)
        page.locator("#questionSearch").fill("")
        page.locator("#batchEdit").click()
        page.locator("#editor").wait_for()
        self.assertEqual(page.locator("#noteBack").input_value(), "雨")
        page.locator("#excludeMatches").click()
        page.locator("#saveNotes").click()
        page.locator("#editor").wait_for(state="hidden")
        self.assertEqual(source.locator("option:checked").inner_text(), "2. 词汇.tsv（0 条）")
        self.assertEqual(page.locator(".preview-card").count(), 0)
        self.assertTrue(page.locator("#batchEdit").is_hidden())
        page.locator("#clearFilter").click()
        self.assertEqual(source.input_value(), "")
        self.assertEqual(page.locator(".preview-card").count(), 3)
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_per_source_subdecks_follow_edits_and_survive_format_changes(self):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 640})
        page.locator("#fileInput").set_input_files([
            {"name": "词汇.tsv", "mimeType": "text/plain", "buffer": row.encode()}
            for row in ("太阳\tSun", "月亮\tMoon")])
        page.locator("#pasteSummary").click()
        page.locator("#sourceText").fill("季节有{{c1::春}}、{{c3::秋}}")
        toggle = page.locator("#subdecks")
        self.assertFalse(toggle.is_checked())
        toggle.check()
        self.assertEqual(page.locator("#deckLabel").inner_text(), "父牌组名称")
        page.locator("#deckName").fill("期末")
        page.locator("#generateBtn").click()
        page.locator("#batchSummary").filter(has_text="3 个子牌组").wait_for()
        page.locator("#openEditor").click()
        page.locator("#editor").wait_for()
        page.locator("#includeNote").uncheck()
        page.locator("#nextNote").click()
        page.locator("#noteBack").fill("The Moon")
        page.locator("#saveNotes").click()
        page.locator("#editor").wait_for(state="hidden")
        page.locator("#batchSummary").filter(has_text="2 个子牌组").click()
        details = page.locator("#batchDetails").inner_text()
        self.assertIn("期末::词汇 (2)", details)
        self.assertIn("期末::粘贴文本", details)
        self.assertEqual(details.count("期末::"), 2)
        self.assertNotIn("The Moon", details)
        page.locator("#outputFormat").select_option("quizlet")
        self.assertTrue(toggle.is_disabled())
        self.assertFalse(toggle.is_checked())
        page.locator("#outputFormat").select_option("all")
        self.assertTrue(toggle.is_checked())
        toggle.uncheck()
        self.assertIn("保留编辑", page.locator("#generateBtn").inner_text())
        page.locator("#generateBtn").click()
        page.locator("#ankiCount").wait_for()
        self.assertNotIn("子牌组", page.locator("#batchSummary").inner_text())
        self.assertEqual(page.locator("#statCards").inner_text(), "3")
        self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth"))

    def test_preview_counts_filtered_cards_across_pages_without_searching_cloze_answers(self):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 570})
        rows = [f"问：Café 第{i}题？答：答案{i}" for i in range(6)]
        rows += ["Café {{c1::甲}}、{{c2::乙}}、{{c2::丙}}和{{c5::丁}}", "另一题{{c1::隐藏词}}"]
        page.locator("#pasteSummary").click()
        page.locator("#sourceText").fill("\n".join(rows))
        page.locator("#bidirectional").check()
        page.locator("#generateBtn").click()
        title = page.locator("#previewTitle")
        title.filter(has_text="8 条笔记 · 16 张 Anki 卡片").wait_for()
        search = page.locator("#questionSearch")
        search.fill("隐藏词")
        self.assertIn("0 条笔记 · 0 张", title.inner_text())
        search.fill("CAFE\u0301")
        self.assertIn("7 条笔记 · 15 张", title.inner_text())
        page.locator("#nextPage").click()
        self.assertIn("7 条笔记 · 15 张", title.inner_text())
        self.assertEqual(page.locator("#statCards").inner_text(), "16")
        page.locator("#saveSelection").click()
        page.locator("#selectionStatus").filter(has_text="7 条笔记 · 15 张").wait_for()
        self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
        page.locator("#outputFormat").select_option("quizlet")
        page.locator("#generateBtn").click()
        page.get_by_text("下载 Quizlet CSV", exact=True).wait_for()
        self.assertIn("7 条笔记", title.inner_text())
        self.assertNotIn("张", title.inner_text())

    def test_format_switch_keeps_filtered_page_and_subset_before_opening_editor(self):
        page = self.page
        page.locator("#pasteSummary").click()
        rows = [f"问：目标{i}？答：答案{i}" for i in range(1, 8)]
        page.locator("#sourceText").fill("\n".join(["目标{{c1::甲::甲}}", *rows, "问：其他？答：另答"]))
        page.locator("#generateBtn").click()
        page.locator("#questionSearch").fill("目标")
        page.locator("#questionType").select_option("qa")
        page.locator("#nextPage").click()
        page.locator("#outputFormat").select_option("quizlet")
        page.locator("#generateBtn").click()
        page.get_by_text("下载 Quizlet CSV", exact=True).wait_for()
        self.assertEqual(page.locator(".preview-card-front").all_text_contents(), ["目标6？", "目标7？"])
        with page.expect_response("**/upload") as response:
            page.locator("#saveSelection").click()
        result = response.value.json()
        self.assertEqual(result["stats"]["notes_generated"], 7)
        self.assertEqual(list(result["files"]), ["quizlet"])
        with page.expect_download() as download:
            page.locator("#selectionDownloads a").click()
        with download.value.path().open(encoding="utf-8-sig", newline="") as stream:
            self.assertEqual(list(csv.reader(stream))[1:], [[f"目标{i}？", f"答案{i}"] for i in range(1, 8)])
        page.locator("#outputFormat").select_option("all")
        page.locator("#generateBtn").click()
        page.locator("#ankiCount").wait_for()
        self.assertEqual(page.locator(".preview-card-front").all_text_contents(), ["目标6？", "目标7？"])
        page.locator("#clearFilter").click()
        page.locator("#clozeWarningOnly").check()
        page.locator("#outputFormat").select_option("flashcards")
        page.locator("#generateBtn").click()
        page.locator("#result").wait_for()
        self.assertTrue(page.locator("#clozeWarningOnly").is_checked())
        self.assertEqual(page.locator(".preview-card-front").all_text_contents(), ["目标［…］"])
        page.locator("#cardLimit").fill("2")
        page.locator("#generateBtn").click()
        page.locator("#statNotes").filter(has_text="2").wait_for()
        self.assertTrue(page.locator("#clozeFilter").is_hidden())
        self.assertEqual(page.locator(".preview-card").count(), 2)

    def test_format_switch_preserves_corrections_and_excluded_notes(self):
        page = self.page
        page.locator("#pasteSummary").click()
        page.locator("#sourceText").fill("问：第一题？答：原始答案\n问：第二题？答：另一个答案")
        page.locator("#generateBtn").click()
        page.locator("#openEditor").click()
        page.locator("#editor").wait_for()
        page.locator("#noteBack").fill("修正的答案")
        page.locator("#nextNote").click()
        page.locator("#includeNote").uncheck()
        page.locator("#saveNotes").click()
        page.locator("#editor").wait_for(state="hidden")
        page.locator("#outputFormat").select_option("flashcards")
        self.assertIn("保留编辑", page.locator("#generateBtn").inner_text())
        page.locator("#generateBtn").click()
        with page.expect_download() as download:
            page.get_by_text("下载 Flashcards JSON").click()
        path = self.root / "corrected.json"
        download.value.save_as(str(path))
        [record] = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(record["back"], "修正的答案")
        page.locator("#outputFormat").select_option("all")
        page.locator("#deckName").fill("新名称")
        page.locator("#bidirectional").check()
        page.locator("#generateBtn").click()
        page.locator("#ankiCount").wait_for()
        self.assertEqual(page.locator("#statNotes").inner_text(), "1")
        self.assertEqual(page.locator("#statCards").inner_text(), "2")
        page.get_by_label("查看与编辑第 1 条笔记").click()
        page.locator("#editor").wait_for()
        self.assertEqual(page.locator("#noteBack").input_value(), "修正的答案")
        page.locator("#cancelEdit").click()
        page.locator("#cardLimit").fill("1")
        self.assertIn("重置编辑", page.locator("#generateBtn").inner_text())

    def test_returning_from_plain_text_formats_restores_the_selected_anki_direction(self):
        page = self.page
        page.locator("#pasteSummary").click()
        page.locator("#sourceText").fill("问：三加四？答：七\n{{c1::春}}和{{c2::秋}}")
        reverse = page.locator("#bidirectional")
        reverse.check()
        page.locator("#generateBtn").click()
        page.locator("#result").wait_for()
        self.assertEqual(page.locator("#statCards").inner_text(), "4")
        for format_name in ("quizlet", "flashcards"):
            page.locator("#outputFormat").select_option(format_name)
            self.assertIn("尚未应用", page.locator(".result-title").inner_text())
            self.assertTrue(reverse.is_disabled())
            self.assertFalse(reverse.is_checked())
            page.locator("#generateBtn").click()
            page.locator("#result").wait_for()
            self.assertTrue(page.locator("#ankiCount").is_hidden())
            self.assertNotIn("尚未应用", page.locator(".result-title").inner_text())
        page.locator("#outputFormat").select_option("all")
        self.assertTrue(reverse.is_checked())
        page.locator('input[value="qa"]').uncheck()
        page.locator('input[value="concept"]').uncheck()
        self.assertTrue(reverse.is_disabled())
        page.locator('input[value="qa"]').check()
        self.assertTrue(reverse.is_checked())
        page.locator("#generateBtn").click()
        page.locator("#ankiCount").wait_for()
        self.assertEqual(page.locator("#statCards").inner_text(), "4")
        reverse.uncheck()
        page.locator("#outputFormat").select_option("quizlet")
        page.locator("#outputFormat").select_option("apkg")
        self.assertFalse(reverse.is_checked())

    def test_duplicate_links_cross_filters_and_return_without_changing_the_group_or_draft(self):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 480})
        rows = ["问：目标甲？答：一", "问：目标乙？答：二"] + [f"问：其他{i}？答：保留" for i in range(5)]
        rows.append("问：同题？答：核对")
        page.locator("#pasteSummary").click()
        page.locator("#sourceText").fill("\n".join(rows))
        page.locator("#generateBtn").click()
        page.locator("#questionSearch").fill("目标")
        page.locator("#batchEdit").click()
        page.locator("#noteFront").fill("同题？")
        page.locator("#noteBack").fill("核对")
        page.locator("#nextNote").click()
        page.locator("#noteBack").fill("保留修改")
        page.locator("#saveNotes").click()
        page.locator("#noteFront:focus[aria-invalid=true]").wait_for()
        jump = page.locator("#duplicateNote")
        self.assertIn("第 8 条（筛选外）", jump.inner_text())
        self.assertTrue(page.locator("#editor").evaluate("e => e.scrollWidth <= e.clientWidth"))
        for number in ("8", "1"):
            jump.press("Enter")
            self.assertEqual(page.locator("#noteIndex").input_value(), number)
            self.assertEqual(page.locator("#matchesOnly").is_checked(), number == "1")
            self.assertEqual(page.locator("#noteBack").input_value(), "核对")
            self.assertEqual(page.evaluate("document.activeElement.id"), "duplicateNote")
        page.locator("#includeNote").uncheck()
        self.assertTrue(jump.is_hidden())
        page.locator("#nextNote").click()
        self.assertEqual(page.locator("#noteBack").input_value(), "保留修改")
        page.locator("#saveNotes").click()
        page.locator("#editor").wait_for(state="hidden")
        self.assertEqual(page.locator("#statNotes").inner_text(), "7")
        self.assertEqual(page.locator(".preview-card-front").all_text_contents(), ["目标乙？"])

    def test_invalid_changes_focus_the_original_field_and_keep_other_drafts(self):
        page = self.page
        page.locator("#pasteSummary").click()
        page.locator("#sourceText").fill("问：首题？答：首答\n问：次题？答：次答\n元素{{c2::乙}}\n问：尾题？答：尾答")
        page.locator("#outputFormat").select_option("all")
        page.locator("#generateBtn").click()
        page.locator("#openEditor").click()
        page.locator("#noteBack").clear()
        page.locator("#nextNote").click()
        page.locator("#includeNote").uncheck()
        page.locator("#nextNote").click()
        page.locator("#noteFront").fill("元素{{c1::甲}}")
        page.locator("#nextNote").click()
        page.locator("#noteBack").fill("尾答已修改")

        for position, field, message, correction in [
                ("1", "noteBack", "答案不能为空", "已补全"),
                ("3", "noteFront", "保留原填空编号", "元素{{c2::甲}}")]:
            page.locator("#saveNotes").click()
            page.locator("#editorError").filter(has_text=message).wait_for()
            page.locator(f"#{field}:focus[aria-invalid=true]").wait_for()
            self.assertEqual(page.locator("#noteIndex").input_value(), position)
            page.locator("#" + field).fill(correction)
            self.assertTrue(page.locator("#editorError").is_hidden())
            self.assertEqual(len(list((self.root / "output").iterdir())), 3)

        page.locator("#saveNotes").click()
        page.locator("#editor").wait_for(state="hidden")
        self.assertEqual(page.locator("#statNotes").inner_text(), "3")
        with page.expect_download() as download:
            page.get_by_text("下载 Flashcards JSON").click()
        path = self.root / "fixed.json"
        download.value.save_as(str(path))
        records = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual([record["back"] for record in records], ["已补全", "元素甲", "尾答已修改"])

    def test_damaged_answer_bytes_or_unpaired_escapes_cannot_replace_unsaved_edits(self):
        page = self.page
        loc = page.locator
        loc("#pasteSummary").click()
        loc("#sourceText").fill("问：这是哪里？答：原文")
        loc("#generateBtn").click()
        loc("#openEditor").click()
        loc("#noteBack").fill("已保存🪐")
        loc("#draftTools summary").click()
        with page.expect_download() as event:
            loc("#exportDraft").click()
        content = event.value.path().read_bytes()
        loc("#noteBack").fill("正在校对")
        for invalid, message in ((b"\xff", "UTF-8"), (b"\\ud800", "字符不完整"),
                                 (b"3\\u00007", "字符不完整"), (b"3\\u00077", "字符不完整")):
            damaged = content.replace("已保存".encode(), invalid)
            loc("#draftFile").set_input_files({"name": "坏稿.json", "mimeType": "application/json", "buffer": damaged})
            loc("#editorError").filter(has_text=message).wait_for()
            self.assertTrue(loc("#restoreReview").is_hidden())
            self.assertFalse(self.can_leave())
            self.assertEqual(loc("#noteBack").input_value(), "正在校对")
        escaped = json.dumps(json.loads(content)).encode("utf-8-sig")
        loc("#draftFile").set_input_files({"name": "好稿.json", "mimeType": "application/json", "buffer": escaped})
        loc("#restoreAll").click()
        loc("#draftStatus").filter(has_text="已恢复 1 条").wait_for()
        self.assertEqual(loc("#noteBack").input_value(), "已保存🪐")
        self.assertTrue(self.can_leave())

    def test_invalid_edit_cannot_join_digits_in_review_backup_or_export_and_can_be_fixed(self):
        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 568})
        loc("#pasteSummary").click()
        loc("#sourceText").fill("Q: Meter? A: 4.7 kΩ\n城市 {{c2::台北}} 在台北。")
        loc("#generateBtn").click()
        loc("#openEditor").click()
        posted, saved = [], []
        page.on("request", lambda r: posted.append(r.url) if r.method == "POST" else None)
        page.on("download", lambda d: saved.append(d.suggested_filename))
        back, front = loc("#noteBack"), loc("#noteFront")
        # evaluate 能操作隐藏的文本框。等 /editor 载入原稿再模拟粘入受损内容。
        back.wait_for()
        self.assertEqual(back.input_value(), "4.7 kΩ")
        back.evaluate(r"el => { el.value = '3\u00007 kΩ'; el.dispatchEvent(new Event('input')); }")
        loc("#draftTools summary").click()
        loc("#nextNote").click()
        for control in ("#exportDraft", "#tryNote", "#saveNotes"):
            loc(control).click()
            loc("#editorError").filter(has_text="无效字符").wait_for()
            self.assertEqual(loc("#noteIndex").input_value(), "1")
            self.assertEqual(back.input_value(), "3\x007 kΩ")
            self.assertEqual(back.evaluate("e => [document.activeElement === e, e.selectionStart, e.selectionEnd]"),
                             [True, 1, 2])
        back.fill("3.7 kΩ")
        loc("#nextNote").click()
        original_front = front.input_value()
        front.evaluate(r"el => { el.value += '\ud800'; el.dispatchEvent(new Event('input')); }")
        loc("#noteCloze [data-fill]").click()
        loc("#editorError").filter(has_text="无效字符").wait_for()
        self.assertTrue(front.evaluate("e => document.activeElement === e"))
        self.assertFalse(posted)
        self.assertFalse(saved)
        self.assertFalse(self.can_leave())
        front.fill(original_front)
        with page.expect_download() as event:
            loc("#exportDraft").click()
        data = json.loads(event.value.path().read_bytes())
        self.assertEqual([entry["back"] for entry in data["entries"]], ["3.7 kΩ"])
        self.assertTrue(self.can_leave())
        with page.expect_response("**/upload") as result:
            loc("#saveNotes").click()
        self.assertEqual(result.value.json()["stats"]["cards_generated"], 2)
        self.assertEqual(len(posted), 1)

    def test_damaged_excluded_note_can_be_omitted_but_not_backed_up_as_restorable(self):
        page, loc = self.page, self.page.locator
        loc("#pasteSummary").click()
        loc("#sourceText").fill("问：读数？答：原稿\n问：保留？答：是")
        loc("#generateBtn").click()
        loc("#openEditor").click()
        loc("#noteBack").wait_for()
        self.assertEqual(loc("#noteBack").input_value(), "原稿")
        loc("#noteBack").evaluate(r"e => {e.value = '4\u00007'; e.dispatchEvent(new Event('input'));}")
        loc("#includeNote").uncheck()
        loc("#draftTools summary").click()
        loc("#exportDraft").click()
        loc("#editorError").filter(has_text="草稿也包含排除项").wait_for()
        self.assertFalse(loc("#includeNote").is_checked())
        with page.expect_response("**/upload") as response:
            loc("#saveNotes").click()
        self.assertEqual(response.value.json()["stats"]["notes_generated"], 1)
        loc("#backupApplied").click()
        loc("#backupAppliedStatus").filter(has_text="第 1 条含有无效字符").wait_for()
        self.assertNotIn("读数", loc(".preview-card-front").inner_text())

    def test_large_edit_backup_requires_a_complete_set_and_keeps_exclusions(self):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 540})
        loc = page.locator

        def enter():
            loc("#pasteSummary").click()
            loc("#sourceText").fill("问：甲？答：旧\n问：乙？答：原答\n问：丙？答：初版\n问：排除？答：不导出")
            loc("#outputFormat").select_option("flashcards")
            loc("#checkBtn").click()
            loc("#editBeforeExport").click()
            loc("#draftTools summary").click()

        def download(button, name):
            with page.expect_download() as event:
                button.click()
            path = self.root / (name + ".json")
            event.value.save_as(path)
            self.assertLessEqual(path.stat().st_size, 8 * 1024 * 1024)
            return path

        enter()
        for i in range(3):
            loc("#noteBack").evaluate("""(e, n) => {
                e.value = n + '𠀀' + '字'.repeat(950000);
                e.dispatchEvent(new Event('input', {bubbles: true}));
            }""", str(i))
            loc("#nextNote").click()
        loc("#exportDraft").click()
        buttons = loc("#editParts button")
        self.assertEqual(buttons.count(), 2)
        stale = download(buttons.first, "旧分份")
        self.assertFalse(self.can_leave())
        loc("#includeNote").uncheck()
        self.assertEqual(buttons.count(), 0)
        loc("#exportDraft").click()
        first = download(buttons.first, "第一份")
        self.assertFalse(self.can_leave())
        last = download(buttons.last, "第二份")
        self.assertTrue(self.can_leave())
        self.assertTrue(loc("#editor").evaluate("d => d.scrollWidth <= d.clientWidth"))
        page.reload()
        enter()
        for bad in ([first], [first, first], [stale, last]):
            loc("#draftFile").set_input_files(bad)
            loc("#editorError").filter(has_text="选齐").wait_for()
            self.assertEqual(loc("#noteBack").input_value(), "旧")
            self.assertIn("排除 0 条", loc("#editorCount").inner_text())
        loc("#draftFile").set_input_files([last, first])
        loc("#draftStatus").filter(has_text="已恢复 4 条").wait_for()
        self.assertIn("排除 1 条", loc("#editorCount").inner_text())
        loc("#saveNotes").click()
        loc("#editor").wait_for(state="hidden")
        [saved] = (self.root / "output").glob("*.json")
        notes = json.loads(saved.read_bytes())
        self.assertEqual(len(notes), 3)
        for i, note in enumerate(notes):
            self.assertTrue(note["back"] == str(i) + "𠀀" + "字" * 950000)
        loc("#backupApplied").click()
        self.assertEqual(loc("#backupAppliedStatus button").count(), 2)

    def test_draft_requires_original_batch_even_when_edited_question_and_page_match(self):
        page = self.page

        def open_material(name, subject, answer):
            page.locator("#fileInput").set_input_files({
                "name": name, "mimeType": "text/plain",
                "buffer": f"第一章 {subject}\n问：你好怎么说？答：待补充\n问：谢谢怎么说？答：{answer}".encode(),
            })
            page.locator("#generateBtn").click()
            page.locator("#openEditor").click()
            page.locator("#draftTools summary").click()

        open_material("法语.txt", "法语", "Merci")
        page.locator("#noteBack").fill("Bonjour")
        with page.expect_download() as download:
            page.locator("#exportDraft").click()
        draft = self.root / "lesson.json"
        download.value.save_as(str(draft))
        self.assertNotIn("Merci", draft.read_text(encoding="utf-8"))
        for material in [("法语.txt", "法语", "Gracias"), ("法语.txt", "西语", "Merci"),
                         ("西语.txt", "西语", "Gracias")]:
            page.reload()
            open_material(*material)
            page.locator("#draftFile").set_input_files(draft)
            page.locator("#editorError").filter(has_text="不匹配").wait_for()
            self.assertEqual(page.locator("#noteBack").input_value(), "待补充")
        page.reload()
        open_material("法语新版.txt", "法语", "Merci")
        page.locator("#matchDraft").check()
        page.locator("#draftFile").set_input_files(draft)
        page.locator("#draftStatus").filter(has_text="已恢复 1 条").wait_for()
        self.assertEqual(page.locator("#noteBack").input_value(), "Bonjour")

    def test_local_draft_round_trip_checks_all_originals_before_restore(self):
        page = self.page
        source = "问：第一题？答：原始答案\n问：第二题？答：待排除\n问：第三题？答：保持不变"

        def open_editor(text):
            page.locator("#pasteSummary").click()
            page.locator("#sourceText").fill(text)
            page.locator("#generateBtn").click()
            page.locator("#openEditor").click()
            page.locator("#editor").wait_for()
            page.locator("#draftTools summary").click()

        open_editor(source)
        page.locator("#noteBack").fill("本地修订")
        page.locator("#nextNote").click()
        page.locator("#includeNote").uncheck()
        with page.expect_download() as download:
            page.locator("#exportDraft").click()
        draft = self.root / "edits.json"
        download.value.save_as(str(draft))
        self.assertNotIn("保持不变", draft.read_text(encoding="utf-8"))

        page.reload()
        open_editor(source.replace("待排除", "其他材料"))
        page.locator("#draftFile").set_input_files(draft)
        page.locator("#editorError").filter(has_text="不匹配").wait_for()
        page.locator("#nextNote").click()
        page.locator("#previousNote").click()
        self.assertEqual(page.locator("#noteBack").input_value(), "原始答案")

        page.reload()
        open_editor(source)
        page.locator("#draftFile").set_input_files(draft)
        page.locator("#draftStatus").filter(has_text="已恢复 2 条").wait_for()
        self.assertEqual(page.locator("#noteBack").input_value(), "本地修订")
        page.locator("#materialScope").select_option(label="已排除（1 条）")
        self.assertEqual(page.locator("#noteIndex").input_value(), "2")
        page.locator("#materialScope").select_option(label="已修改内容（1 条）")
        self.assertEqual(page.locator("#noteBack").input_value(), "本地修订")
        page.locator("#saveNotes").click()
        page.locator("#editor").wait_for(state="hidden")
        self.assertEqual(page.locator("#statNotes").inner_text(), "2")
        self.assertNotIn("本地修订", page.locator("#preview").inner_text())

    def test_draft_restores_reincluded_and_reset_notes_over_applied_changes_with_consent(self):
        page = self.page
        page.locator("#pasteSummary").click()
        page.locator("#sourceText").fill("问：甲？答：重选\n问：乙？答：原答\n问：丙？答：待改\n问：丁？答：不应写入草稿")
        page.locator("#outputFormat").select_option("flashcards")
        page.locator("#generateBtn").click()
        page.locator("#openEditor").click()
        page.locator("#editor").wait_for()
        page.locator("#includeNote").uncheck()
        page.locator("#nextNote").click()
        page.locator("#noteBack").fill("已应用的旧答")
        page.locator("#saveNotes").click()
        page.locator("#editor").wait_for(state="hidden")
        self.assertEqual(page.locator("#statNotes").inner_text(), "3")

        page.get_by_label("查看与编辑第 2 条笔记").click()
        page.locator("#resetNote").click()
        page.locator("#previousNote").click()
        page.locator("#includeNote").check()
        page.locator("#nextNote").click()
        page.locator("#nextNote").click()
        page.locator("#noteBack").fill("新修改")
        page.locator("#draftTools summary").click()
        with page.expect_download() as download:
            page.locator("#exportDraft").click()
        path = download.value.path()
        raw = path.read_text("utf-8")
        self.assertEqual([e["index"] for e in json.loads(raw)["entries"]], [0, 1, 2])
        self.assertNotIn("不应写入草稿", raw)
        self.assertNotIn("已应用的旧答", raw)
        page.locator("#cancelEdit").click()
        page.locator("#openEditor").click()
        page.locator("#draftTools summary").click()
        page.locator("#draftFile").set_input_files(path)
        page.locator("#restoreReview").wait_for()
        self.assertIn("覆盖 2 条", page.locator("#restoreImpact").inner_text())
        self.assertIn("1 条", page.locator("#restoreSafe").inner_text())
        page.locator("#restoreAll").click()
        page.locator("#draftStatus").filter(has_text="已恢复 3 条").wait_for()
        self.assertTrue(page.locator("#includeNote").is_checked())
        page.locator("#saveNotes").click()
        page.locator("#editor").wait_for(state="hidden")
        self.assertEqual(page.locator("#statNotes").inner_text(), "4")
        with page.expect_download() as download:
            page.get_by_text("下载 Flashcards JSON").click()
        notes = json.loads(download.value.path().read_text("utf-8"))
        self.assertEqual([n["back"] for n in notes], ["重选", "原答", "新修改", "不应写入草稿"])

    def test_restore_warns_before_overwriting_or_leaving_the_filter_and_can_limit_to_safe_notes(self):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 480})
        page.locator("#pasteSummary").click()
        page.locator("#sourceText").fill("问：练习甲？答：一\n问：旁题？答：二\n问：练习乙？答：三\n问：练习丙？答：四")
        page.locator("#outputFormat").select_option("flashcards")
        page.locator("#generateBtn").click()
        page.locator("#openEditor").click()
        for i in range(4):
            if i:
                page.locator("#nextNote").click()
            page.locator("#noteBack").fill(f"旧稿{i}")
        page.locator("#draftTools summary").click()
        with page.expect_download() as download:
            page.locator("#exportDraft").click()
        draft = download.value.path()
        page.locator("#cancelEdit").click()
        page.get_by_label("查看与编辑第 2 条笔记").click()
        page.locator("#noteBack").fill("已应用")
        page.locator("#saveNotes").click()
        page.locator("#editor").wait_for(state="hidden")
        page.locator("#questionSearch").fill("练习")
        page.locator("#batchEdit").click()
        page.locator("#noteBack").fill("未应用")
        page.locator("#nextNote").click()
        page.locator("#includeNote").uncheck()
        page.locator("#draftTools summary").click()
        file = page.locator("#draftFile")
        file.set_input_files(draft)
        page.locator("#restoreReview").wait_for()
        self.assertIn("1 条在当前筛选范围外", page.locator("#restoreImpact").inner_text())
        self.assertIn("覆盖 3 条", page.locator("#restoreImpact").inner_text())
        self.assertIn("1 条", page.locator("#restoreSafe").inner_text())
        page.keyboard.press("Escape")
        page.locator("#restoreReview").wait_for(state="hidden")
        self.assertFalse(page.locator("#includeNote").is_checked())
        file.set_input_files(draft)
        page.locator("#restoreSafe").click()
        page.locator("#draftStatus").filter(has_text="已恢复 1 条").wait_for()
        self.assertFalse(self.can_leave())  # 范围内仍有未应用、未备份的修改。
        self.assertEqual(page.locator("#noteBack").input_value(), "旧稿3")
        self.assertTrue(page.locator("#nextNote").is_disabled())
        page.locator("#saveNotes").click()
        page.locator("#editor").wait_for(state="hidden")
        with page.expect_download() as download:
            page.get_by_text("下载 Flashcards JSON").click()
        notes = json.loads(download.value.path().read_text("utf-8"))
        self.assertEqual([n["back"] for n in notes], ["未应用", "已应用", "旧稿3"])
        page.locator("#batchEdit").click()
        page.locator("#resetNote").click()
        page.locator("#draftTools summary").click()
        file.set_input_files(draft)
        page.locator("#restoreReview").wait_for()
        self.assertIn("覆盖 3 条", page.locator("#restoreImpact").inner_text())
        page.locator("#restoreAll").click()
        page.locator("#draftStatus").filter(has_text="已恢复 4 条").wait_for()
        self.assertTrue(self.can_leave())
        self.assertEqual(page.locator("#materialScope").input_value(), "restored")
        page.locator("#nextNote").click()
        self.assertEqual(page.locator("#noteBack").input_value(), "旧稿1")
        page.locator("#nextNote").click()
        self.assertTrue(page.locator("#includeNote").is_checked())

    def test_filtered_draft_exclusions_require_review_before_export_and_can_be_restored_in_full(self):
        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 520})
        loc("#pasteSummary").click()
        loc("#sourceText").fill("问：练习甲？答：一\n问：旁题？答：私人内容\n问：练习乙？答：三\n问：另题？答：四")
        loc("#outputFormat").select_option("flashcards")
        loc("#generateBtn").click()
        loc("#openEditor").click()
        loc("#noteBack").fill("一号")
        loc("#nextNote").click()
        loc("#includeNote").uncheck()
        loc("#nextNote").click()
        loc("#nextNote").click()
        loc("#includeNote").uncheck()
        loc("#draftTools summary").click()
        with page.expect_download() as download:
            loc("#exportDraft").click()
        draft = download.value.path()
        loc("#cancelEdit").click()
        loc("#questionSearch").fill("练习")
        loc("#batchEdit").click()
        loc("#draftFile").set_input_files(draft)
        loc("#restoreReview").wait_for()
        self.assertIn("2 条排除", loc("#restoreImpact").inner_text())
        self.assertNotIn("私人内容", loc("#restoreReview").inner_text())
        loc("#restoreSafe").click()
        loc("#draftStatus").filter(has_text="需核对旧排除项").wait_for()
        self.assertIn("排除 0 条", loc("#editorCount").inner_text())
        sent = []
        page.on("request", lambda r: sent.append(r.url) if r.url.endswith("/upload") else None)
        loc("#saveNotes").click()
        loc("#exclusionImpact").filter(has_text="仍勾选 2 条").wait_for()
        self.assertNotIn("私人内容", loc("#exclusionReview").inner_text())
        self.assertEqual(sent, [])
        page.keyboard.press("Escape")
        loc("#exclusionReview").wait_for(state="hidden")
        loc("#saveNotes").click()
        loc('#exclusionReview [value="review"]').click()
        loc('#materialScope option[value="review-exclusions"]:checked').wait_for(state="attached")
        self.assertEqual(loc("#noteIndex").input_value(), "2")
        self.assertEqual(loc("#noteBack").input_value(), "私人内容")
        loc("#nextNote").click()
        self.assertEqual(loc("#noteIndex").input_value(), "4")
        self.assertTrue(loc("#nextNote").is_disabled())
        self.assertEqual(page.evaluate("document.documentElement.scrollWidth"), 320)
        loc("#draftFile").set_input_files(draft)
        loc("#restoreAll").click()
        loc("#draftStatus").filter(has_text="已恢复 3 条").wait_for()
        self.assertIn("排除 2 条", loc("#editorCount").inner_text())
        loc("#saveNotes").click()
        loc("#editor").wait_for(state="hidden")
        self.assertEqual(len(sent), 1)
        with page.expect_download() as download:
            page.get_by_text("下载 Flashcards JSON").click()
        cards = json.loads(download.value.path().read_text("utf-8"))
        self.assertEqual([c["back"] for c in cards], ["一号", "三"])

    def test_second_backup_keeps_unreviewed_exclusions_local_after_reload_and_reorder(self):
        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 520})
        rows = ["问：旁题？答：私人内容", "问：公开题？答：旧文", "私密编号 {{c2::内部答案}}"]

        def start(lines):
            page.reload()
            loc("#pasteSummary").click()
            loc("#sourceText").fill("\n".join(lines))
            loc("#checkBtn").click()
            loc("#editBeforeExport").click()
            loc("#editor").wait_for()
            loc("#draftTools summary").click()

        def download(name):
            with page.expect_download() as item:
                loc("#exportDraft").click()
            path = self.root / name
            item.value.save_as(path)
            return path

        start(rows)
        loc("#includeNote").uncheck()
        loc("#nextNote").click()
        loc("#noteBack").fill("修订")
        loc("#nextNote").click()
        loc("#includeNote").uncheck()
        first = download("先前.json")
        start([rows[0].replace("私人内容", "变更"), rows[1], rows[2].replace("内部答案", "新值")])
        loc("#matchDraft").check()
        loc("#draftFile").set_input_files(first)
        loc("#draftStatus").filter(has_text="有 2 条与未恢复的排除项同题面").wait_for()
        second = download("再备份.json")
        loc("#draftStatus").filter(has_text="2 条待核对").wait_for()
        data = json.loads(second.read_bytes())
        self.assertEqual(data["format"], "anki-card-generator/edits-v5")
        self.assertEqual([item["index"] for item in data["entries"]], [1])
        self.assertEqual(data["review"]["indices"], [0, 2])
        for hidden in ("旁题", "私人内容", "私密编号", "内部答案", "变更", "新值"):
            self.assertNotIn(hidden, str(data))

        start([rows[0].replace("私人内容", "变更"), rows[1], rows[2].replace("内部答案", "新值")])
        invalid = self.root / "缺损.json"
        data["review"]["indices"][0] = 99
        invalid.write_text(json.dumps(data), encoding="utf-8")
        loc("#draftFile").set_input_files(invalid)
        loc("#editorError").filter(has_text="待核对").wait_for()
        data["review"]["indices"][0] = 1
        invalid.write_text(json.dumps(data), encoding="utf-8")
        loc("#draftFile").set_input_files(invalid)
        loc("#editorError").filter(has_text="待核对").wait_for()
        loc("#nextNote").click()
        self.assertEqual(loc("#noteBack").input_value(), "旧文")
        loc("#draftFile").set_input_files(second)
        loc("#draftStatus").filter(has_text="需核对旧排除项").wait_for()
        self.assertEqual(loc("#noteBack").input_value(), "修订")
        loc("#saveNotes").click()
        loc("#exclusionImpact").filter(has_text="仍勾选 2 条").wait_for()
        loc('#exclusionReview [value="review"]').click()
        loc('#materialScope option[value="review-exclusions"]:checked').wait_for(state="attached")
        self.assertEqual(loc("#noteIndex").input_value(), "1")
        self.assertTrue(loc("#includeNote").is_checked())

        start([rows[2].replace("c2::内部答案", "c5::重排后"), rows[0], "问：无关？答：无关", rows[1]])
        loc("#matchDraft").check()
        loc("#draftFile").set_input_files(second)
        loc("#draftStatus").filter(has_text="需核对旧排除项").wait_for()
        self.assertIn("重排后按题面定位到 2 条", loc("#draftStatus").inner_text())
        loc("#saveNotes").click()
        loc("#exclusionImpact").filter(has_text="仍勾选 2 条").wait_for()
        loc('#exclusionReview [value="review"]').click()
        loc('#materialScope option[value="review-exclusions"]:checked').wait_for(state="attached")
        self.assertIn("重排后", loc("#noteFront").input_value())
        loc("#nextNote").click()
        self.assertEqual(loc("#noteBack").input_value(), "私人内容")
        loc("#excludeMatches").click()
        last = json.loads(download("已核对.json").read_bytes())
        self.assertNotIn("review", last)
        with page.expect_response("**/upload") as res:
            loc("#saveNotes").click()
        self.assertEqual([n["index"] for n in res.value.json()["preview"]], [2, 3])

        # 只剩提醒、没有改答也能中途保存。缺少题面摘要时，重排后不能按旧序号划范围。
        data = json.loads(second.read_bytes())
        data["review"]["prompts"] = None
        data["entries"] = []
        fallback = self.root / "无摘要.json"
        fallback.write_text(json.dumps(data), encoding="utf-8")
        start(rows[::-1])
        loc("#matchDraft").check()
        loc("#draftFile").set_input_files(fallback)
        loc("#draftStatus").filter(has_text="重排后请核对整批").wait_for()
        self.assertIn("排除 0 条", loc("#editorCount").inner_text())
        only_review = json.loads(download("仅提醒.json").read_bytes())
        self.assertEqual(only_review["entries"], [])
        self.assertEqual(only_review["review"]["indices"], [0, 1, 2])
        loc("#saveNotes").click()
        loc("#exclusionImpact").filter(has_text="仍勾选 3 条").wait_for()

    def test_fresh_manual_copy_protects_again_after_edit_replacement_or_saving_a_confirmation(self):
        page, loc = self.page, self.page.locator
        loc("#pasteSummary").click()
        loc("#sourceText").fill("问：bank？答：河岸\n问：apple？答：苹果")
        loc("#previousLabel").click()

        def choose(answer):
            loc("#previousFiles").set_input_files(dict(
                name="同名.txt", mimeType="text/plain", buffer=("问：bank？答：" + answer).encode()))
            loc("#updateAnswers").check()

        def restore(path=None):
            loc("#checkBtn").click()
            loc("#editBeforeExport").click()
            loc("#draftTools summary").click()
            if path:
                loc("#draftFile").set_input_files(path)
                loc("#draftStatus").filter(has_text="已恢复 1 条").wait_for()

        def backup():
            with page.expect_download() as download:
                loc("#exportDraft").click()
            return download.value.path()

        choose("岸边")
        restore()
        loc("#noteBack").fill("河畔")
        copy = backup()
        self.assertNotIn("岸边", copy.read_text(encoding="utf8"))
        loc("#cancelEdit").click()
        restore(copy)
        loc("#noteBack").fill("水滨")
        loc("#saveNotes").click()
        loc("#confirmDraftAnswer").wait_for()
        self.assertEqual(loc("#oldAnswer").inner_text(), "岸边")
        loc("#cancelEdit").click()
        loc("#clearPrevious").click()
        choose("银行")
        restore(copy)
        loc("#saveNotes").click()
        loc("#confirmDraftAnswer").wait_for()
        self.assertEqual(loc("#oldAnswer").inner_text(), "银行")
        loc("#confirmDraftAnswer").check()
        saved = backup()
        self.assertNotIn("银行", saved.read_text(encoding="utf8"))
        loc("#cancelEdit").click()
        restore(saved)
        loc("#saveNotes").click()
        loc("#confirmDraftAnswer").wait_for()
        self.assertFalse(loc("#confirmDraftAnswer").is_checked())

    def test_partial_draft_conflict_cannot_silently_discard_keep_old_answer_choice(self):
        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 540})
        loc("#pasteSummary").click()
        loc("#sourceText").fill("问：bank？答：河岸\n问：color？答：颜色")
        loc("#previousLabel").click()
        prior = "问：bank？答：银行\n问：color？答：原错字"
        loc("#previousFiles").set_input_files(dict(name="旧.txt", mimeType="text/plain", buffer=prior.encode()))
        loc("#updateAnswers").check()
        loc("#checkBtn").click()
        loc("#editBeforeExport").click()
        loc("#separateAnswer").check()
        loc("#nextNote").click()
        loc("#noteBack").fill("色彩")
        loc("#draftTools summary").click()
        with page.expect_download() as download:
            loc("#exportDraft").click()
        loc("#cancelEdit").click()
        loc("#checkBtn").click()
        loc("#editBeforeExport").click()
        loc("#noteBack").fill("堤岸")
        loc("#draftFile").set_input_files(download.value.path())
        loc("#restoreImpact").filter(has_text="1 条另存").wait_for()
        loc("#restoreSafe").click()
        loc("#draftStatus").filter(has_text="未恢复的排除项或另存决定").wait_for()
        loc("#saveNotes").click()
        loc("#exclusionImpact").filter(has_text="覆盖旧答案").wait_for()
        self.assertNotIn("堤岸", loc("#exclusionReview").inner_text())
        loc('#exclusionReview [value="review"]').click()
        loc('#materialScope option[value="review-exclusions"]:checked').wait_for(state="attached")
        self.assertEqual(loc("#noteBack").input_value(), "堤岸")
        self.assertFalse(loc("#separateAnswer").is_checked())
        loc("#draftFile").set_input_files(download.value.path())
        loc("#restoreAll").click()
        loc("#draftStatus").filter(has_text="已恢复 2 条").wait_for()
        self.assertTrue(loc("#separateAnswer").is_checked())
        with page.expect_response("**/upload") as applied:
            loc("#saveNotes").click()
        self.assertEqual([n["answer_status"] for n in applied.value.json()["preview"]], ["separate", "revised"])

    def test_editor_load_cancels_when_scope_changes_or_another_note_is_requested(self):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 520})
        page.locator("#pasteSummary").click()
        page.locator("#sourceText").fill("\n".join(f"问：练习{i}？答：答案{i}" for i in range(1, 8)))
        page.locator("#generateBtn").click()
        search = page.locator("#questionSearch")
        search.fill("练习1")
        pending = []

        def delay(trigger):
            page.route("**/editor", lambda route: pending.append(route), times=1)
            with page.expect_request("**/editor"):
                trigger.click()
            page.locator("#openEditor:disabled").wait_for()

        def cancel(action):
            with page.expect_event("requestfailed", predicate=lambda req: req.url.endswith("/editor")):
                action()
                pending[-1].fulfill(status=422, json={"error": "旧题读取失败"})
            self.assertTrue(page.locator("#error").is_hidden())

        delay(page.locator("#batchEdit"))
        cancel(lambda: search.clear())
        self.assertTrue(page.locator("#editor").is_hidden())
        delay(page.get_by_label("查看与编辑第 1 条笔记"))
        cancel(page.locator("#nextPage").click)
        self.assertTrue(page.locator("#editor").is_hidden())
        sixth = page.get_by_label("查看与编辑第 6 条笔记")
        delay(sixth)
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)
        cancel(page.locator("#stopReading").click)
        self.assertTrue(sixth.evaluate("e => e === document.activeElement"))
        delay(sixth)
        cancel(page.get_by_label("查看与编辑第 7 条笔记").click)
        page.locator("#editor").wait_for()
        self.assertEqual(page.locator("#noteIndex").input_value(), "7")
        self.assertEqual(page.locator("#noteBack").input_value(), "答案7")
        self.assertTrue(page.locator("#stopReading").is_hidden())

    def test_restore_over_a_plain_exclusion_does_not_hide_unbacked_text_in_an_edited_exclusion(self):
        page, loc = self.page, self.page.locator
        loc("#pasteSummary").click()
        loc("#sourceText").fill("问：公开？答：一\n问：备注？答：原答")
        loc("#generateBtn").click()
        loc("#openEditor").click()
        loc("#nextNote").click()
        loc("#noteBack").fill("旧备份")
        loc("#draftTools summary").click()
        with page.expect_download() as old:
            loc("#exportDraft").click()
        loc("#cancelEdit").click()

        for changed in (False, True):
            loc("#openEditor").click()
            loc("#noteBack").wait_for()
            if changed:
                loc("#includeNote").check()
                loc("#noteBack").fill("未备份的手改")
            loc("#includeNote").uncheck()
            loc("#saveNotes").click()
            loc("#editor").wait_for(state="hidden")
            self.assertFalse(self.can_leave())
            loc("#openEditor").click()
            loc("#draftTools summary").click()
            loc("#draftFile").set_input_files(old.value.path())
            loc("#restoreAll").click()
            loc("#draftStatus").filter(has_text="已恢复 1 条").wait_for()
            self.assertEqual(loc("#noteBack").input_value(), "旧备份")
            self.assertEqual(self.can_leave(), not changed)
            loc("#cancelEdit").click()
            self.assertFalse(self.can_leave())
        with page.expect_download() as saved:
            loc("#backupApplied").click()
        item, = json.loads(saved.value.path().read_bytes())["entries"]
        self.assertEqual((item["include"], item["back"]), (False, "未备份的手改"))
        self.assertTrue(self.can_leave())

    def test_filtered_download_protects_the_remaining_edits_across_pages_until_actually_included(self):
        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 610})
        loc("#pasteSummary").click()
        rows = [f"问：练习{i}？答：答案{i}" for i in range(7)]
        loc("#sourceText").fill("\n".join(rows + ["问：旁题？答：其余"]))
        loc("#outputFormat").select_option("all")
        loc("#saveOriginal").check()
        loc("#generateBtn").click()
        loc("#openEditor").click()
        loc("#noteIndex").fill("7")
        loc("#noteIndex").press("Tab")
        loc("#noteBack").fill("第二页的修改")
        loc("#nextNote").click()
        loc("#noteBack").fill("未公开的修改")
        loc("#saveNotes").click()
        loc("#editor").wait_for(state="hidden")
        self.assertTrue(self.can_leave())

        def select(query):
            loc("#questionSearch").fill(query)
            with page.expect_response("**/upload") as reply:
                loc("#saveSelection").click()
            self.assertTrue(reply.value.ok)
            loc("#selectionDownloads a").first.wait_for()
            return reply.value.json()

        first = select("练习")
        self.assertEqual((len(first["preview"]), first["stats"]["notes_generated"]), (5, 7))
        self.assertIn("1 条修改或排除项", loc("#pendingApplied").inner_text())
        self.assertNotIn("未公开的修改", loc("#result").inner_text())
        self.assertFalse(self.can_leave())
        with page.expect_download() as saved:
            loc("#selectionDownloads a").filter(has_text="Flashcards").click()
        notes = json.loads(saved.value.path().read_bytes())
        self.assertEqual(notes[-1]["back"], "第二页的修改")
        self.assertNotIn("未公开的修改", str(notes))
        self.assertFalse(self.can_leave())
        loc("#clearFilter").click()
        self.assertFalse(self.can_leave())
        with page.expect_download():
            loc("#downloadButtons a").filter(has_text="核对稿").click()
        self.assertFalse(self.can_leave())
        select("旁题")
        self.assertFalse(self.can_leave())
        with page.expect_download():
            loc("#selectionDownloads a").filter(has_text="Anki").click()
        self.assertTrue(self.can_leave())
        self.assertEqual(loc("#pendingApplied").inner_text(), "")
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_already_downloaded_edit_is_not_lost_when_the_limit_shrinks_and_newer_text_stays_protected(self):
        page, loc = self.page, self.page.locator
        original = "问：型号？答：DX-015"
        prior = app.test_client().post("/upload", data=dict(text=original)).get_json()
        loc("#pasteSummary").click()
        loc("#sourceText").fill("问：新增？答：一\n" + original)
        loc("#previousLabel").click()
        loc("#previousFiles").set_input_files(self.root / "output" / prior["files"]["apkg"])
        loc("#updateAnswers").check()
        loc("#changesOnly").check()
        loc("#checkBtn").click()
        loc("#editBeforeExport").click()
        loc("#nextNote").click()
        loc("#noteBack").fill("DX-016")
        loc("#saveNotes").click()
        with page.expect_download():
            loc("#downloadButtons a").first.click()
        loc("#cardLimit").fill("1")
        with page.expect_response("**/upload") as reply:
            loc("#generateBtn").click()
        self.assertEqual([r["index"] for r in reply.value.json()["preview"]], [0])
        loc("#statNotes").filter(has_text="1").wait_for()
        self.assertTrue(self.can_leave())
        self.assertEqual(loc("#pendingApplied").inner_text(), "")
        loc("#openEditor").click()
        loc("#noteIndex").fill("2")
        loc("#noteIndex").press("Tab")
        self.assertEqual(loc("#noteBack").input_value(), "DX-016")
        loc("#noteBack").fill("DX-017")
        loc("#saveNotes").click()
        loc("#pendingApplied").filter(has_text="1 条修改").wait_for()
        self.assertFalse(self.can_leave())
        with page.expect_download():
            loc("#downloadButtons a").first.click()
        self.assertFalse(self.can_leave())
        with page.expect_download() as saved:
            loc("#backupApplied").click()
        self.assertEqual(json.loads(saved.value.path().read_bytes())["entries"][0]["back"], "DX-017")
        self.assertTrue(self.can_leave())

    def test_download_of_other_notes_does_not_discard_an_unbacked_excluded_edit(self):
        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 576})
        loc("#pasteSummary").click()
        loc("#sourceText").fill("问：同行？答：可分享\n问：备注？答：原答")
        loc("#checkBtn").click()
        loc("#editBeforeExport").click()
        loc("#nextNote").click()
        loc("#noteBack").fill("私人修改")
        loc("#includeNote").uncheck()
        with page.expect_response("**/upload") as sent:
            loc("#saveNotes").click()
        self.assertEqual([item["index"] for item in sent.value.json()["preview"]], [0])
        self.assertNotIn("私人修改", str(sent.value.json()))
        hint = loc("#pendingApplied")
        hint.filter(has_text="1 条修改或排除项").wait_for()
        self.assertNotIn("私人修改", loc("#result").inner_text())
        self.assertFalse(self.can_leave())
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

        # 备份另一个临时版本再取消，不能把先前应用的排除项也标为已备份。
        loc("#openEditor").click()
        loc("#noteBack").wait_for()
        self.assertEqual(loc("#noteBack").input_value(), "私人修改")
        loc("#includeNote").check()
        loc("#noteBack").fill("临时版本")
        loc("#draftTools summary").click()
        with page.expect_download() as temp:
            loc("#exportDraft").click()
        self.assertEqual(json.loads(temp.value.path().read_bytes())["entries"][0]["back"], "临时版本")
        self.assertFalse(self.can_leave())
        loc("#cancelEdit").click()
        self.assertFalse(self.can_leave())
        with page.expect_download() as backup:
            loc("#backupApplied").click()
        item, = json.loads(backup.value.path().read_bytes())["entries"]
        self.assertEqual((item["index"], item["include"], item["back"]), (1, False, "私人修改"))
        self.assertTrue(self.can_leave())
        self.assertEqual(hint.inner_text(), "")
        with page.expect_response("**/upload"):
            loc("#generateBtn").click()
        loc("#backupApplied").wait_for()
        self.assertTrue(self.can_leave())

    def test_partial_delta_guards_skipped_and_limited_edits_until_backed_up_or_included(self):
        page, loc = self.page, self.page.locator
        text = "问：体积？答：28 m³\n问：型号？答：原型号"
        prior = app.test_client().post("/upload", data=dict(text=text)).get_json()
        loc("#pasteSummary").click()
        loc("#sourceText").fill("问：新增？答：新增\n问：体积？答：28 rn3\n问：型号？答：原型号")
        loc("#previousLabel").click()
        loc("#previousFiles").set_input_files(self.root / "output" / prior["files"]["apkg"])
        loc("#updateAnswers").check()
        loc("#changesOnly").check()
        loc("#cardLimit").fill("1")
        loc("#checkBtn").click()
        loc("#editBeforeExport").click()
        loc("#nextNote").click()
        loc("#noteBack").fill("28 m³")
        loc("#nextNote").click()
        loc("#noteBack").fill("新型号")
        with page.expect_response("**/upload") as sent:
            loc("#saveNotes").click()
        self.assertEqual([item["index"] for item in sent.value.json()["preview"]], [0])
        hint = loc("#pendingApplied")
        hint.filter(has_text="2 条修改或排除项").wait_for()
        self.assertFalse(self.can_leave())
        self.assertNotIn("新型号", loc("#result").inner_text())
        loc("#cardLimit").fill("")
        with page.expect_response("**/upload") as expanded:
            loc("#generateBtn").click()
        self.assertEqual([item["index"] for item in expanded.value.json()["preview"]], [0, 2])
        hint.filter(has_text="1 条修改或排除项").wait_for()
        self.assertFalse(self.can_leave())
        loc("#openEditor").click()
        loc("#draftTools summary").click()
        with page.expect_download() as saved:
            loc("#exportDraft").click()
        self.assertEqual([e["index"] for e in json.loads(saved.value.path().read_bytes())["entries"]], [1, 2])
        self.assertTrue(self.can_leave())
        loc("#cancelEdit").click()
        loc("#cardLimit").fill("1")
        with page.expect_response("**/upload") as limited:
            loc("#generateBtn").click()
        self.assertEqual(limited.value.json()["stats"]["notes_generated"], 1)
        loc("#backupApplied").wait_for()
        self.assertTrue(self.can_leave())
        self.assertEqual(hint.inner_text(), "")

    def test_editor_refresh_warning_follows_unsaved_changes_through_preview_and_download(self):
        page = self.page
        loc = page.locator
        loc("#pasteSummary").click()
        loc("#sourceText").fill("问：题面？答：原答\n第二道{{c1::填空}}")
        loc("#generateBtn").click()
        page.get_by_label("从第 1 条笔记开始自测").click()
        loc("#editReview").click()
        loc("#editor").wait_for()
        self.assertTrue(self.can_leave())
        loc("#noteBack").fill("未应用")
        loc("#tryNote").click()
        loc("#reviewQuestion").wait_for()
        self.assertFalse(self.can_leave())
        loc("#closeReview").click()
        loc("#draftTools summary").click()
        with page.expect_download() as saved:
            loc("#exportDraft").click()
        self.assertTrue(self.can_leave())
        loc("#nextNote").click()
        loc("#includeNote").uncheck()
        self.assertFalse(self.can_leave())
        loc("#includeNote").check()
        self.assertTrue(self.can_leave())
        loc("#cancelEdit").click()
        loc("#openEditor").click()
        loc("#draftFile").set_input_files(saved.value.path())
        loc("#draftStatus").filter(has_text="已恢复 1 条").wait_for()
        self.assertTrue(self.can_leave())
        loc("#noteBack").fill("二次修改")
        self.assertFalse(self.can_leave())
        loc("#saveNotes").click()
        loc("#editor").wait_for(state="hidden")
        self.assertTrue(self.can_leave())

    def test_wrong_batch_and_corrupt_editor_bytes_do_not_change_the_previous_download(self):
        import hashlib

        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 568})
        loc("#pasteSummary").click()
        loc("#sourceText").fill("Q: River? A: Nile\nQ: City? A: Paris")
        loc("#outputFormat").select_option("flashcards")
        loc("#generateBtn").click()
        link = loc("#downloadButtons a")
        previous = link.get_attribute("href")
        seen = []

        def damage(route):
            response = route.fetch()
            headers = response.headers
            data = response.body()
            self.assertIn(b"Nile", data)
            seen.append(headers["x-anki-batch"])
            if case == "earlier":
                headers["x-anki-batch"] = seen[0]
            elif case == "missing":
                del headers["x-anki-result-sha256"]
            else:
                data = data.replace(b"Nile", b"Nyle" if case == "changed" else b"N\xffle")
                if case == "encoding":
                    headers["x-anki-result-sha256"] = hashlib.sha256(data).hexdigest()
            route.fulfill(response=response, headers=headers, body=data)

        for i, case in enumerate(("changed", "earlier", "encoding", "missing"), 1):
            page.route("**/editor", damage, times=1)
            with page.expect_response("**/editor"):
                loc("#openEditor").click()
            loc("#error").filter(has_text="未收到完整结果").wait_for()
            self.assertTrue(loc("#editor").is_hidden())
            self.assertEqual(link.get_attribute("href"), previous)
            self.assertEqual((len(seen), len(set(seen))), (i, i))
        loc("#openEditor").click()
        loc("#noteBack").wait_for()
        self.assertEqual(loc("#noteBack").input_value(), "Nile")
        loc("#noteFront").fill("Major river?")
        loc("#saveNotes").click()
        loc("#editor").wait_for(state="hidden")
        with page.expect_download() as event:
            link.click()
        self.assertEqual([(n["front"], n["back"]) for n in json.loads(event.value.path().read_bytes())],
                         [("Major river?", "Nile"), ("City?", "Paris")])

    def test_tampered_cloze_repair_cannot_replace_the_open_draft(self):
        page, loc = self.page, self.page.locator
        original = "Water {{c2::Nile}} and Nile"
        loc("#pasteSummary").click()
        loc("#sourceText").fill(original)
        loc("#generateBtn").click()
        loc("#openEditor").click()

        def damage(route):
            response = route.fetch()
            route.fulfill(response=response, body=response.body().replace(b"Water", b"Wrong"))

        page.route("**/editor/fill-repeats", damage, times=1)
        loc("#noteCloze [data-fill]").click()
        loc("#noteCloze").filter(has_text="未收到完整结果").wait_for()
        self.assertEqual(loc("#noteFront").input_value(), original)
        loc("#noteCloze [data-fill]").click()
        loc("#noteCloze").filter(has_text="补挖 1 处").wait_for()
        self.assertEqual(loc("#noteFront").input_value(), "Water {{c2::Nile}} and {{c2::Nile}}")

    def test_interrupted_save_offers_offline_backup_and_keeps_previous_download_until_retry(self):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 568})
        loc = page.locator
        loc("#pasteSummary").click()
        loc("#sourceText").fill("问：校对？答：初稿\n问：略过？答：私下核对")
        loc("#outputFormat").select_option("flashcards")
        loc("#generateBtn").click()
        link = loc("#downloadButtons a")
        previous = link.get_attribute("href")
        loc("#openEditor").click()
        loc("#noteBack").fill("已改")
        loc("#nextNote").click()
        loc("#includeNote").uncheck()
        sent = []
        page.on("request", lambda r: sent.append(r.url) if r.url.endswith("/upload") else None)
        for count, handler in enumerate((
                lambda r: r.abort("connectionfailed"),
                lambda r: r.fulfill(status=200, content_type="application/json", body='{"success":true,'),
                lambda r: r.fulfill(json={"success": True})), 1):
            page.route("**/upload", handler, times=1)
            loc("#saveNotes").click()
            loc("#savingNotes").wait_for(state="hidden")
            loc("#editorError").filter(has_text="下载草稿").wait_for()
            self.assertIn("后台可能已写出文件", loc("#editorError").inner_text())
            self.assertTrue(loc("#exportDraft").is_visible())
            self.assertFalse(loc("#includeNote").is_checked())
            self.assertEqual(link.get_attribute("href"), previous)
            self.assertEqual(len(sent), count)
            if count < 3:
                loc("#draftTools summary").click()
        with page.expect_download() as event:
            loc("#exportDraft").click()
        entries = json.loads(event.value.path().read_bytes())["entries"]
        self.assertEqual([(entry["back"], entry["include"]) for entry in entries],
                         [("已改", True), ("私下核对", False)])
        loc("#saveNotes").click()
        loc("#editor").wait_for(state="hidden")
        self.assertNotEqual(link.get_attribute("href"), previous)
        self.assertEqual(len(sent), 4)
        with page.expect_download() as event:
            link.click()
        self.assertEqual([n["back"] for n in json.loads(event.value.path().read_bytes())], ["已改"])
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_changes_only_keeps_the_full_editor_and_continues_one_change_at_a_time(self):
        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 568})
        old = "Q: Private? A: PRIVATE_ONLY\nQ: Planet? A: old\nQ: River? A: water"
        initial = app.test_client().post("/upload", data=dict(text=old, bidirectional="true")).get_json()
        loc("#pasteSummary").click()
        loc("#sourceText").fill(old.replace("A: old", "A: new") + "\nQ: Apple? A: fruit")
        loc("#bidirectional").check()
        loc("#cardLimit").fill("1")
        loc("#previousLabel").click()
        self.assertTrue(loc("#changesOnly").is_hidden())
        loc("#previousFiles").set_input_files(self.root / "output" / initial["files"]["apkg"])
        loc("#updateAnswers").check()
        loc("#changesOnly").check()
        self.assertIn("只生成", loc("#generateBtn").inner_text())
        for n in range(3):
            self.assertTrue(loc("#changesOnly").is_checked())
            with page.expect_response("**/check") as check:
                loc("#checkBtn").click()
            stats = check.value.json()["stats"]
            self.assertEqual(stats["unchanged_notes"], 2 + n)
            self.assertEqual(stats["notes_generated"], int(n < 2))
            loc("#checkResult").filter(has_text="已跳过").wait_for()
            if n == 2:
                self.assertIn("无需导入", loc("#checkResult").inner_text())
                break
            if not n:
                loc("#editBeforeExport").click()
                loc("#noteTotal").filter(has_text="4").wait_for()
                self.assertIn("最多 1 条", loc("#editorCount").inner_text())
                loc("#nextNote").click()
                self.assertEqual(loc("#noteBack").input_value(), "new")
                loc("#noteBack").fill("corrected")
            with page.expect_response("**/upload") as exported:
                loc("#generateBtn" if n else "#saveNotes").click()
            result = exported.value.json()
            self.assertEqual(result["package_scope"], ["changes"] if n else ["changes", "limited"])
            self.assertEqual(result["reference"]["count"], 3 + n)
            self.assertEqual([row["index"] for row in result["preview"]], [3 if n else 1])
            loc("#batchReference").filter(has_text="增量").wait_for()
            self.assertIn("已导入增量包", loc("#useLastPackage").inner_text())
            self.assertNotIn("PRIVATE_ONLY", loc("#result").inner_text())
            with page.expect_response("**/download/*.ankiref"):
                loc("#useLastPackage").click()
            loc("#lastPackageArea").wait_for(state="hidden")
            loc("#previousNames").filter(has_text=".ankiref").wait_for()
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_finish_unchanged_editor_keeps_corrections_for_backup_and_removes_stale_downloads(self):
        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 568})
        old = "问：bank？答：银行\n问：bank？答：河岸\n问：color？答：颜色"
        first = app.test_client().post("/upload", data=dict(text=old, bidirectional="true")).get_json()
        loc("#pasteSummary").click()
        loc("#sourceText").fill("问：bank？答：堤岸\n问：color？答：颜色\n问：私题？答：私人")
        loc("#bidirectional").check()
        loc("#previousLabel").click()
        loc("#previousFiles").set_input_files(self.root / "output" / first["files"]["apkg"])
        loc("#updateAnswers").check()
        loc("#changesOnly").check()
        loc("#generateBtn").click()
        link = loc("#downloadButtons a[download$='.apkg']")
        link.wait_for()
        previous = link.get_attribute("href")
        before = set((self.root / "output").iterdir())
        loc("#openEditor").click()
        loc("#noteBack").fill("河岸")
        loc("#nextNote").click()
        loc("#nextNote").click()
        loc("#includeNote").uncheck()
        with page.expect_response("**/upload") as res:
            loc("#saveNotes").click()
        self.assertEqual(res.value.status, 200)
        loc("#editor").wait_for(state="hidden")
        loc(".result-title").filter(has_text="无需导入").wait_for()
        self.assertIn("2 条", loc("#previousSummary").inner_text())
        self.assertIn("上次对照", loc("#previousSummary").inner_text())
        self.assertEqual(loc("#statNotes").inner_text(), "0")
        self.assertEqual(loc("#result a[download]").count(), 0)
        self.assertFalse(loc("#preview").is_visible())
        self.assertFalse(loc("#lastPackageArea").is_visible())
        self.assertNotIn("私人", loc("#result").inner_text())
        self.assertFalse(self.can_leave())
        with page.expect_download() as event:
            loc("#backupApplied").click()
        entries = json.loads(event.value.path().read_bytes())["entries"]
        self.assertEqual([(row["index"], row["include"]) for row in entries], [(0, True), (2, False)])
        self.assertTrue(self.can_leave())
        loc("#checkBtn").click()
        loc("#checkResult").filter(has_text="无需导入").wait_for()
        self.assertIn("已计入应用过的编辑", loc("#checkResult").inner_text())
        self.assertEqual(before, set((self.root / "output").iterdir()))
        loc("#openEditor").click()
        loc("#materialScope").select_option(label="上次编辑已匹配旧卡（1 条）")
        self.assertEqual(loc("#noteBack").input_value(), "河岸")
        loc("#noteBack").fill("河堤")
        with page.expect_response("**/upload") as res:
            loc("#saveNotes").click()
        self.assertTrue(res.value.json()["preview"][0]["matched_edit"])
        link.wait_for()
        self.assertNotEqual(link.get_attribute("href"), previous)
        self.assertTrue(loc("#preview").is_visible())
        self.assertEqual(loc("#statNotes").inner_text(), "1")
        self.assertEqual(loc("#statCards").inner_text(), "2")
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_finish_corrected_delta_before_first_export_validates_empty_result_and_keeps_no_original_file(self):
        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 568})
        old = "问：体积？答：28 m³"
        first = app.test_client().post("/upload", data=dict(text=old)).get_json()
        loc("#pasteSummary").click()
        loc("#sourceText").fill("问：体积？答：28 rn3")
        loc("#outputFormat").select_option("all")
        loc("#saveOriginal").check()
        loc("#previousLabel").click()
        loc("#previousFiles").set_input_files(self.root / "output" / first["files"]["apkg"])
        loc("#changesOnly").check()
        loc("#checkBtn").click()
        loc("#editBeforeExport").click()
        loc("#noteBack").fill("28 m³")
        before = set((self.root / "output").iterdir())
        upload = app.view_functions["upload"]

        def damaged(**kwargs):
            res = upload(**kwargs)
            data = res.get_json()
            change(data)
            res.set_data(json.dumps(data))
            return res

        for change in (lambda d: d.pop("no_changes"), lambda d: d["stats"].update(unchanged_notes=2),
                       lambda d: d["files"].update(apkg="stale.apkg"), lambda d: d.update(reference={"count": 1})):
            with patch.dict(app.view_functions, upload=damaged), page.expect_response("**/upload"):
                loc("#saveNotes").click()
            loc("#editorError").filter(has_text="未收到完整结果").wait_for()
            self.assertEqual(loc("#noteBack").input_value(), "28 m³")
            self.assertTrue(loc("#result").is_hidden())
        loc("#saveNotes").click()
        loc(".result-title").filter(has_text="无需导入").wait_for()
        self.assertEqual(before, set((self.root / "output").iterdir()))
        self.assertEqual(loc("#result a[download]").count(), 0)
        self.assertTrue(loc("#checkResult").is_hidden())
        with page.expect_download() as item:
            loc("#backupApplied").click()
        self.assertEqual(json.loads(item.value.path().read_bytes())["entries"][0]["back"], "28 m³")
        with page.expect_response("**/upload") as again:
            loc("#generateBtn").click()
        self.assertTrue(again.value.json()["no_changes"])
        self.assertEqual(before, set((self.root / "output").iterdir()))
        self.assertTrue(self.can_leave())
        loc("#changesOnly").uncheck()
        loc("#generateBtn").click()
        loc("#downloadButtons a[download$='.apkg']").wait_for()
        self.assertEqual(loc("#downloadButtons a").count(), 4)
        self.assertEqual(loc("#statNotes").inner_text(), "1")
        self.assertTrue(loc("#preview").is_visible())

    def test_changes_only_keeps_exact_manual_answer_through_skipping_limiting_and_reediting(self):
        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 568})
        old = "问：bank？答：银行\n问：bank？答：河岸\n问：color？答：颜色"
        first = app.test_client().post("/upload", data=dict(text=old, bidirectional="true")).get_json()
        loc("#pasteSummary").click()
        loc("#sourceText").fill("问：apple？答：苹果\n问：bank？答：堤岸\n问：color？答：颜色")
        loc("#bidirectional").check()
        loc("#cardLimit").fill("1")
        loc("#previousLabel").click()
        loc("#previousFiles").set_input_files(self.root / "output" / first["files"]["apkg"])
        loc("#updateAnswers").check()
        loc("#changesOnly").check()
        loc("#checkBtn").click()
        loc("#editBeforeExport").click()
        loc("#nextNote").click()
        loc("#oldAnswerSource").filter(has_text="同题多答未合并").wait_for()

        def apply(answer, index):
            loc("#noteBack").fill(answer)
            with page.expect_response("**/upload") as res:
                loc("#saveNotes").click()
            loc("#editor").wait_for(state="hidden")
            result = res.value.json()
            self.assertEqual([n["index"] for n in result["preview"]], [index])
            self.assertNotIn("河岸", str(result))
            self.assertNotIn("银行", str(result))
            return result

        skipped = apply("河岸", 0)
        self.assertEqual(skipped["stats"]["unchanged_notes"], 2)
        loc("#openEditor").click()
        loc("#materialScope").select_option(label="上次编辑已匹配旧卡（1 条）")
        self.assertEqual(loc("#noteBack").input_value(), "河岸")
        limited = apply("河堤", 0)
        self.assertEqual(limited["stats"]["files"][0]["limited_notes"], 1)
        loc("#openEditor").click()
        loc("#materialScope").select_option(label="上次编辑已匹配旧卡（1 条）")
        self.assertEqual(loc("#noteBack").input_value(), "河堤")
        loc("#materialScope").select_option("")
        loc("#previousNote").click()
        self.assertEqual(loc("#noteFront").input_value(), "apple？")
        loc("#includeNote").uncheck()
        loc("#nextNote").click()
        self.assertEqual(loc("#noteBack").input_value(), "河堤")
        result = apply("河畔", 1)
        self.assertTrue(result["preview"][0]["matched_edit"])
        self.assertEqual(result["stats"]["matched_changes"], 1)
        self.assertEqual(result["reference"]["count"], 3)
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_changes_only_rejects_an_unmarked_or_unfiltered_response_and_keeps_the_last_result(self):
        page, loc = self.page, self.page.locator
        old = "Q: Private? A: hidden"
        first = app.test_client().post("/upload", data=dict(text=old)).get_json()
        loc("#pasteSummary").click()
        loc("#sourceText").fill(old + "\nQ: Planet? A: new")
        loc("#previousLabel").click()
        loc("#previousFiles").set_input_files(self.root / "output" / first["files"]["apkg"])
        loc("#generateBtn").click()
        link = loc("#downloadButtons a[download$='.apkg']")
        full = link.get_attribute("href")
        loc("#changesOnly").check()
        loc("#checkBtn").click()
        loc("#checkResult").filter(has_text="预计导出 1 条").wait_for()
        self.assertTrue(link.is_hidden())
        self.assertTrue(loc("#deltaOutdated").is_visible())
        loc("#changesOnly").uncheck()
        self.assertTrue(link.is_visible())
        self.assertEqual(link.get_attribute("href"), full)
        loc("#changesOnly").check()
        loc("#generateBtn").click()
        loc("#batchReference").filter(has_text="增量").wait_for()
        previous = link.get_attribute("href")
        self.assertNotEqual(previous, full)
        loc("#openEditor").click()
        loc("#noteTotal").filter(has_text="2").wait_for()
        self.assertIn("仅导出新增", loc("#editorCount").inner_text())
        page.keyboard.press("Escape")
        upload = app.view_functions["upload"]

        def damaged(**kwargs):
            response = upload(**kwargs)
            data = response.get_json()
            change(data)
            response.set_data(json.dumps(data))
            return response

        for change in (lambda d: d.pop("package_scope"), lambda d: d["package_scope"].clear(),
                       lambda d: d["stats"].update(unchanged_edits=[1]),
                       lambda d: d["stats"].update(unchanged_edits=[0, 0]),
                       lambda d: d["stats"].update(limited_bases=[0]),
                       lambda d: d["stats"].pop("unchanged_notes"), lambda d: d["preview"][0].update(previous_match=True)):
            with patch.dict(app.view_functions, upload=damaged), page.expect_response("**/upload"):
                loc("#generateBtn").click()
            loc("#error").filter(has_text="未收到完整结果").wait_for()
            self.assertEqual(link.get_attribute("href"), previous)
        loc("#changesOnly").uncheck()
        loc("#comparisonNotice").wait_for()
        loc("#checkBtn").click()
        loc("#checkResult").filter(has_text="预计导出 2 条").wait_for()

    def test_incomplete_download_sets_references_and_counts_keep_the_previous_batch_until_retry(self):
        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 568})
        loc("#pasteSummary").click()
        loc("#sourceText").fill("问：保留哪题？答：旧答案")
        loc("#generateBtn").click()
        link = loc("#downloadButtons a[download$='.apkg']")
        previous = link.get_attribute("href")
        loc("#pasteSummary").click()
        material = "问：颜色？答：蓝色\n词义 {{c2::alpha}} 和 {{c5::beta}}\n问：第三题？答：原文"
        loc("#sourceText").fill(material)
        loc("#cardLimit").fill("2")
        loc("#outputFormat").select_option("all")
        upload = app.view_functions["upload"]
        requests = []

        def incomplete(damage):
            def send(**kwargs):
                response = upload(**kwargs)
                data = response.get_json()
                damage(data)
                response.set_data(json.dumps(data))
                requests.append(kwargs)
                return response

            return patch.dict(app.view_functions, upload=send)

        for change in (lambda d: d.pop("reference"), lambda d: d["reference"].pop("url"),
                       lambda d: d["files"].pop("quizlet"), lambda d: d["preview"][1].update(card_count=1),
                       lambda d: d["preview"][1].update(index=0), lambda d: d["stats"]["files"].clear()):
            with incomplete(change), page.expect_response("**/upload"):
                loc("#generateBtn").click()
            loc("#error").filter(has_text="未收到完整结果").wait_for()
            self.assertEqual(link.get_attribute("href"), previous)
            self.assertEqual(loc("#sourceText").input_value(), material)
            self.assertNotIn("alpha", loc("#result").inner_text())
        self.assertEqual(len(requests), 6)
        loc("#checkBtn").click()
        edit = loc("#checkResult button").filter(has_text="查看答案")
        edit.wait_for()
        with incomplete(lambda d: d["notes"].pop()), page.expect_response("**/editor"):
            edit.click()
        loc("#error").filter(has_text="未收到完整结果").wait_for()
        self.assertTrue(loc("#editor").is_hidden())
        self.assertEqual(link.get_attribute("href"), previous)
        loc("#generateBtn").click()
        loc("#batchReference").filter(has_text="保存累计对照（2 条").wait_for()
        self.assertNotEqual(link.get_attribute("href"), previous)
        self.assertEqual(loc("#downloadButtons a").count(), 3)
        self.assertIn("2 张卡", loc(".preview-card-type").last.inner_text())
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

        # 累计对照续做完整包时，即使没有限量或筛选，仍需返回新的对照。
        limited = link.get_attribute("href")
        with page.expect_download() as event:
            loc("#batchReference a").click()
        previous_file = self.root / "累计.ankiref"
        event.value.save_as(previous_file)
        loc("#previousLabel").click()
        loc("#previousFiles").set_input_files(previous_file)
        loc("#cardLimit").fill("")
        with incomplete(lambda d: d.update(reference=None)), page.expect_response("**/upload") as event:
            loc("#generateBtn").click()
        self.assertEqual(event.value.json()["stats"]["reference_count"], 3)
        self.assertEqual(event.value.json()["package_scope"], [])
        loc("#error").filter(has_text="未收到完整结果").wait_for()
        self.assertEqual(link.get_attribute("href"), limited)
        loc("#generateBtn").click()
        loc("#batchReference").filter(has_text="保存累计对照（3 条").wait_for()
        self.assertNotEqual(link.get_attribute("href"), limited)

    def test_incomplete_batch_result_cannot_replace_materials_or_applied_edits(self):
        page = self.page
        loc = page.locator
        loc("#pasteSummary").click()
        original = "问：已编辑？答：初稿"
        loc("#sourceText").fill(original)
        loc("#generateBtn").click()
        loc("#openEditor").click()
        loc("#noteBack").fill("已保存")
        loc("#saveNotes").click()
        loc("#editor").wait_for(state="hidden")
        previous = loc("#downloadButtons a").get_attribute("href")
        loc("#pasteSummary").click()
        loc("#sourceText").fill("问：新材料？答：另一个私密答案")
        page.route("**/check", lambda r: r.abort("connectionrefused"), times=1)
        loc("#checkBtn").click()
        loc("#error").filter(has_text="未收到完整结果").wait_for()
        self.assertNotIn("写出文件", loc("#error").inner_text())
        page.route("**/upload", lambda r: r.fulfill(json={
            "success": True, "stats": {"notes_generated": 1, "files": []},
            "files": {"apkg": "bad.apkg"}, "download_urls": {"apkg": "/download/bad.apkg"}, "preview": []
        }), times=1)
        loc("#generateBtn").click()
        loc("#error").filter(has_text="后台可能已写出文件").wait_for()
        self.assertNotIn("私密答案", loc("#error").inner_text())
        self.assertEqual(loc("#downloadButtons a").get_attribute("href"), previous)
        self.assertIn("新材料", loc("#sourceText").input_value())
        loc("#sourceText").fill(original)
        loc("#openEditor").click()
        self.assertEqual(loc("#noteBack").input_value(), "已保存")

    def test_cancel_pending_save_keeps_draft_and_old_download_until_successful_retry(self):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 480})
        page.locator("#pasteSummary").click()
        page.locator("#sourceText").fill("问：首题？答：原答\n问：尾题？答：排除")
        page.locator("#outputFormat").select_option("flashcards")
        page.locator("#generateBtn").click()
        link = page.locator("#downloadButtons a")
        old = link.get_attribute("href")
        page.locator("#openEditor").click()
        page.locator("#noteBack").fill("草稿")
        page.locator("#nextNote").click()
        page.locator("#includeNote").uncheck()
        page.locator("#previousNote").click()
        pending = []
        for escape in (True, False):
            page.route("**/upload", lambda route: pending.append(route), times=1)
            with page.expect_request("**/upload"):
                page.locator("#saveNotes").click()
            modal = page.locator("#savingNotes")
            modal.wait_for()
            self.assertTrue(modal.evaluate("d => d.scrollWidth <= d.clientWidth"))
            with page.expect_event("requestfailed", predicate=lambda req: req.url.endswith("/upload")):
                if escape:
                    page.keyboard.press("Escape")
                else:
                    page.locator("#stopSaving").click()
                pending[-1].fulfill(status=422, json={"error": "迟到的错误"})
            modal.wait_for(state="hidden")
            self.assertEqual(page.evaluate("document.activeElement.id"), "saveNotes")
            self.assertEqual(page.locator("#noteBack").input_value(), "草稿")
            self.assertEqual(page.locator("#editorError").text_content(), "")
            self.assertEqual(link.get_attribute("href"), old)
            self.assertTrue(page.locator("#discardReview").is_hidden())
        page.locator("#noteBack").fill("重试后")
        page.locator("#saveNotes").click()
        page.locator("#editor").wait_for(state="hidden")
        self.assertNotEqual(link.get_attribute("href"), old)
        with page.expect_download() as download:
            link.click()
        notes = json.loads(download.value.path().read_text("utf-8"))
        self.assertEqual([n["back"] for n in notes], ["重试后"])

    def test_slow_editor_and_cancelled_generation_cannot_replace_active_work(self):
        page = self.page
        page.locator("#pasteSummary").click()
        page.locator("#sourceText").fill("问：首题？答：原答")
        page.locator("#outputFormat").select_option("flashcards")
        page.locator("#generateBtn").click()
        page.locator("#result").wait_for()
        download = page.locator("a.download-btn")
        previous = download.get_attribute("href")

        pending = {}
        page.route("**/editor", lambda r: pending.update(editor=r), times=1)
        page.route("**/upload", lambda r: pending.update(upload=r), times=1)
        page.locator("#openEditor").click()
        page.locator("#openEditor:disabled").wait_for()
        with page.expect_event("requestfailed", predicate=lambda r: r.url.endswith("/editor")):
            page.locator("#generateBtn").click()
            pending["editor"].fulfill(json={"success": True, "notes": [
                {"type": "qa", "front": "首题？", "back": "原答", "source": "粘贴文本"}]})
        page.locator("#stopWaiting").click()
        pending["upload"].abort()
        self.assertTrue(page.locator("#editor").is_hidden())
        self.assertEqual(download.get_attribute("href"), previous)
        self.assertTrue(page.locator("#generateBtn:focus").is_visible())
        page.locator("#openEditor").click()
        page.locator("#noteBack").fill("修订答案")
        page.locator("#saveNotes").click()
        page.locator("#editor").wait_for(state="hidden")
        revised = download.get_attribute("href")
        self.assertNotEqual(revised, previous)

        page.route("**/upload", lambda r: pending.update(upload=r), times=1)
        page.locator("#generateBtn").click()
        page.locator("#stopWaiting").click()
        pending["upload"].fulfill(status=422, json={"error": "旧请求失败"})
        page.locator("#openEditor").click()
        self.assertEqual(page.locator("#noteBack").input_value(), "修订答案")
        self.assertEqual(download.get_attribute("href"), revised)
        self.assertTrue(page.locator("#error").is_hidden())

    def test_previous_changes_survive_source_undo_or_failure_but_never_transfer_to_new_text(self):
        page = self.page
        source = "问：最初题目？答：最初答案"
        page.locator("#pasteSummary").click()
        page.locator("#sourceText").fill(source)
        page.locator("#outputFormat").select_option("flashcards")
        page.locator("#generateBtn").click()
        page.locator("#openEditor").click()
        page.locator("#noteBack").fill("上一版修订")
        page.locator("#saveNotes").click()
        page.locator("#editor").wait_for(state="hidden")
        previous = page.locator("a.download-btn").get_attribute("href")
        page.locator("#pasteSummary").click()
        page.locator("#sourceText").fill(source + "。")
        self.assertTrue(page.locator("#materialChange").is_visible())
        page.locator("#sourceText").fill(source)
        self.assertTrue(page.locator("#materialChange").is_hidden())
        self.assertIn("保留编辑", page.locator("#generateBtn").inner_text())
        page.locator("#sourceText").fill("问：缺少答案")
        page.locator("#generateBtn").click()
        page.locator("#error").wait_for()
        self.assertIn("更改前", page.locator(".result-title").inner_text())
        self.assertEqual(page.locator("a.download-btn").get_attribute("href"), previous)
        page.locator("#restoreMaterials").click()
        self.assertEqual(page.locator("#sourceText").input_value(), source)
        page.locator("#openEditor").click()
        page.locator("#editor").wait_for()
        self.assertEqual(page.locator("#noteBack").input_value(), "上一版修订")
        page.locator("#cancelEdit").click()
        page.locator("#pasteSummary").click()
        page.locator("#sourceText").fill("问：新题目？答：新答案")
        self.assertIn("重置编辑", page.locator("#generateBtn").inner_text())
        page.locator("#generateBtn").click()
        page.locator(".preview-card-front").filter(has_text="新题目").wait_for()
        self.assertTrue(page.locator("#materialChange").is_hidden())
        with page.expect_download() as download:
            page.get_by_text("下载 Flashcards JSON").click()
        path = self.root / "new.json"
        download.value.save_as(str(path))
        [record] = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(record["back"], "新答案")

    def test_match_applied_edits_after_adding_files_then_cancel_or_apply(self):
        page = self.page
        page.locator("#pasteSummary").click()
        page.locator("#sourceText").fill("问：首题？答：甲\n{{c1::春}}与{{c3::秋}}\n问：排除题？答：乙")
        page.locator("#outputFormat").select_option("flashcards")
        page.locator("#generateBtn").click()
        page.locator("#openEditor").click()
        page.locator("#noteBack").fill("修订甲")
        page.locator("#nextNote").click()
        page.locator("#noteFront").fill("{{c1::夏}}与{{c3::冬}}")
        page.locator("#nextNote").click()
        page.locator("#includeNote").uncheck()
        page.locator("#saveNotes").click()
        page.locator("#editor").wait_for(state="hidden")
        download = page.locator("a.download-btn").first
        previous = download.get_attribute("href")
        page.locator("#fileInput").set_input_files(
            {"name": "新.csv", "mimeType": "text/csv", "buffer": "追加题？,丙\n".encode()})
        page.locator("#outputFormat").select_option("all")
        page.locator("#bidirectional").check()
        page.locator("#matchEdits").click()
        page.locator("#editor").wait_for()
        self.assertIn("已恢复 3 条", page.locator("#draftStatus").inner_text())
        self.assertEqual(page.locator("#noteIndex").input_value(), "2")
        self.assertEqual(page.locator("#noteBack").input_value(), "修订甲")
        self.assertIn("预计 6 张 Anki 卡", page.locator("#editorCount").inner_text())
        page.locator("#noteBack").fill("不要保存")
        page.keyboard.press("Escape")
        page.locator("#discardReview").wait_for()
        self.assertIn("1 条", page.locator("#discardImpact").inner_text())
        page.locator("#discardEdits").click()
        page.locator("#editor").wait_for(state="hidden")
        self.assertEqual(download.get_attribute("href"), previous)
        self.assertEqual(len(list((self.root / "output").iterdir())), 2)
        page.locator("#matchEdits").click()
        page.locator("#nextNote").click()
        self.assertEqual(page.locator("#noteFront").input_value(), "{{c1::夏}}与{{c3::冬}}")
        page.locator("#noteFront").fill("{{c1::夏}}")
        page.locator("#saveNotes").click()
        page.locator("#noteFront:focus[aria-invalid=true]").wait_for()
        self.assertEqual(download.get_attribute("href"), previous)
        page.locator("#noteFront").fill("{{c1::夏}}与{{c3::冬}}")
        page.locator("#saveNotes").click()
        page.locator("#editor").wait_for(state="hidden")
        self.assertTrue(page.locator("#matchEdits").is_hidden())
        self.assertEqual(page.locator("#statCards").inner_text(), "6")
        self.assertNotIn("冬", page.locator("#preview").inner_text())
        with page.expect_download() as event:
            page.get_by_text("下载 Flashcards JSON").click()
        path = self.root / "combined.json"
        event.value.save_as(str(path))
        self.assertEqual([n["back"] for n in json.loads(path.read_text("utf-8"))], ["丙", "修订甲", "夏与冬"])
        page.locator("#cardLimit").fill("2")
        page.locator("#matchEdits").click()
        page.locator("#editor").wait_for()
        self.assertIn("跳过 2 条", page.locator("#draftStatus").inner_text())
        self.assertEqual(page.locator("#noteBack").input_value(), "修订甲")

    def test_escape_protects_new_edits_and_exclusions_after_batch_matching_without_changing_originals(self):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 480})
        text = "问：甲？答：一\n问：乙？答：二"
        page.locator("#pasteSummary").click()
        page.locator("#sourceText").fill(text)
        page.locator("#outputFormat").select_option("all")
        page.locator("#generateBtn").click()
        page.locator("#openEditor").click()
        answer = page.locator("#noteBack")
        answer.fill("原批修订")
        page.locator("#saveNotes").click()
        page.locator("#editor").wait_for(state="hidden")
        page.locator("#pasteSummary").click()
        page.locator("#sourceText").fill(text + "\n问：丙？答：三")
        page.locator("#matchEdits").click()
        page.locator("#nextNote").click()
        answer.fill("新批修订")
        page.locator("#resetNote").click()
        self.assertEqual(answer.input_value(), "二")
        answer.fill("新批修订")
        page.locator("#nextNote").click()
        page.locator("#includeNote").uncheck()
        page.keyboard.press("Escape")
        confirm = page.locator("#discardReview")
        confirm.wait_for()
        self.assertIn("2 条", page.locator("#discardImpact").inner_text())
        self.assertEqual(page.evaluate("document.activeElement.textContent"), "继续编辑")
        page.keyboard.press("Escape")
        confirm.wait_for(state="hidden")
        self.assertFalse(page.locator("#includeNote").is_checked())
        page.locator("#previousNote").click()
        self.assertEqual(answer.input_value(), "新批修订")
        page.locator("#saveNotes").click()
        page.locator("#editor").wait_for(state="hidden")
        with page.expect_download() as download:
            page.get_by_text("下载 Flashcards JSON").click()
        notes = json.loads(download.value.path().read_text("utf-8"))
        self.assertEqual([n["back"] for n in notes], ["原批修订", "新批修订"])
        page.locator("#openEditor").click()
        page.locator("#editor").wait_for()
        answer.fill("临时修改")
        page.keyboard.press("Escape")
        confirm.get_by_text("继续编辑").click()
        self.assertEqual(answer.input_value(), "临时修改")
        answer.fill("新批修订")
        page.keyboard.press("Escape")
        page.locator("#editor").wait_for(state="hidden")
        self.assertTrue(confirm.is_hidden())

    def test_matched_batch_uses_new_chapters_and_respects_restored_exclusions(self):
        page = self.page
        page.locator("#pasteSummary").click()
        text = "第一章 甲\n问：甲题？答：甲\n第二章 乙\n问：乙题？答：乙\n问：尾题？答：尾"
        page.locator("#sourceText").fill(text)
        page.locator("#outputFormat").select_option("flashcards")
        page.locator("#generateBtn").click()
        page.locator("#openEditor").click()
        page.locator("#noteBack").fill("改过的甲")
        page.locator("#nextNote").click()
        page.locator("#includeNote").uncheck()
        page.locator("#saveNotes").click()
        page.locator("#editor").wait_for(state="hidden")
        page.locator("#pasteSummary").click()
        updated = "问：新增题？答：新\n" + text.replace("第二章 乙", "第三章 丙")
        page.locator("#sourceText").fill(updated)
        page.locator("#matchEdits").click()
        page.locator("#editor").wait_for()
        scope = page.locator("#materialScope")
        self.assertTrue(scope.is_visible())
        self.assertEqual(page.locator("#noteIndex").input_value(), "2")
        self.assertIn("第三章 丙（1 条）", scope.locator("option").all_text_contents())
        scope.select_option(label="第三章 丙（1 条）")
        self.assertEqual(page.locator("#noteIndex").input_value(), "4")
        page.locator("#excludeMatches").click()
        scope.select_option(label="第一章 甲（1 条）")
        self.assertEqual(page.locator("#noteBack").input_value(), "改过的甲")
        page.locator("#draftTools summary").click()
        with page.expect_download() as draft:
            page.locator("#exportDraft").click()
        saved = self.root / "new-batch.json"
        draft.value.save_as(str(saved))
        page.locator("#saveNotes").click()
        page.locator("#editor").wait_for(state="hidden")
        with page.expect_download() as event:
            page.get_by_text("下载 Flashcards JSON").click()
        path = self.root / "updated-chapters.json"
        event.value.save_as(str(path))
        self.assertEqual([n["back"] for n in json.loads(path.read_text("utf-8"))], ["新", "改过的甲"])
        page.reload()
        page.locator("#pasteSummary").click()
        page.locator("#sourceText").fill(updated)
        page.locator("#generateBtn").click()
        page.locator("#openEditor").click()
        page.locator("#draftTools summary").click()
        page.locator("#draftFile").set_input_files(saved)
        page.locator("#draftStatus").filter(has_text="已恢复 3 条").wait_for()
        self.assertIn("导出 2 条笔记", page.locator("#editorCount").inner_text())

    def test_no_matching_original_keeps_the_previous_edits_available(self):
        page = self.page
        page.locator("#pasteSummary").click()
        page.locator("#sourceText").fill("问：原题？答：原答")
        page.locator("#outputFormat").select_option("flashcards")
        page.locator("#generateBtn").click()
        page.locator("#openEditor").click()
        page.locator("#noteBack").fill("修订答案")
        page.locator("#saveNotes").click()
        page.locator("#editor").wait_for(state="hidden")
        page.locator("#pasteSummary").click()
        page.locator("#sourceText").fill("问：原题？答：不同的答案")
        page.locator("#matchEdits").click()
        page.locator("#error").filter(has_text="没有可恢复的原题").wait_for()
        self.assertTrue(page.locator("#editor").is_hidden())
        page.locator("#openEditor").click()
        self.assertEqual(page.locator("#noteBack").input_value(), "修订答案")

    def test_keep_one_old_meaning_while_revising_others_and_restore_the_choice_by_exact_note(self):
        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 570})
        bank, color = "问：bank？答：河岸", "问：color？答：颜色"
        prior = "问：bank？答：银行\n问：color？答：原错字"
        backup = self.root / "保留旧卡.json"

        def enter(lines):
            loc("#pasteSummary").click()
            loc("#sourceText").fill("\n".join(lines))
            loc("#previousLabel").click()
            loc("#previousFiles").set_input_files(dict(name="旧.txt", mimeType="text/plain", buffer=prior.encode()))
            loc("#updateAnswers").check()
            loc("#checkBtn").click()
            loc("#editBeforeExport").click()
            loc("#editor").wait_for()

        def restore(lines):
            page.reload()
            enter(lines)
            loc("#draftTools summary").click()
            loc("#matchDraft").check()
            loc("#draftFile").set_input_files(backup)

        enter([bank, color])
        self.assertEqual(loc("#oldAnswer").inner_text(), "银行")
        loc("#separateAnswer").check()
        loc("#nextNote").click()
        self.assertFalse(loc("#separateAnswer").is_checked())
        loc("#draftTools summary").click()
        with page.expect_download() as item:
            loc("#exportDraft").click()
        item.value.save_as(backup)
        saved = json.loads(backup.read_bytes())
        self.assertEqual(saved["format"], "anki-card-generator/edits-v3")
        self.assertEqual([e["separate"] for e in saved["entries"]], [True])
        self.assertNotIn("银行", str(saved))
        loc("#saveNotes").click()
        loc("#previousSummary").filter(has_text="1 条按选择保留旧卡").wait_for()
        self.assertEqual(loc(".preview-card-type").filter(has_text="修订答案").count(), 1)
        self.assertEqual(loc(".preview-card-type").filter(has_text="另存新答案").count(), 1)
        self.assertNotIn("河岸", loc("#result").inner_text())
        loc("#previousMatchFilter").select_option("unmatched")
        self.assertEqual(loc(".preview-card-front").all_text_contents(), ["bank？"])
        with page.expect_response("**/upload") as part:
            loc("#saveSelection").click()
        self.assertEqual(part.value.json()["stats"]["separate_answers"], 1)
        restore([color, bank])
        loc("#draftStatus").filter(has_text="1 条选择保留旧卡").wait_for()
        self.assertEqual(loc("#noteFront").input_value(), "bank？")
        self.assertTrue(loc("#separateAnswer").is_checked())
        with page.expect_response("**/upload") as applied:
            loc("#saveNotes").click()
        self.assertEqual([n["answer_status"] for n in applied.value.json()["preview"]], ["revised", "separate"])
        restore([color, bank.replace("河岸", "堤岸")])
        loc("#draftStatus").filter(has_text="未恢复的排除项或另存决定").wait_for()
        self.assertFalse(loc("#separateAnswer").is_checked())
        loc("#saveNotes").click()
        loc("#exclusionImpact").filter(has_text="覆盖旧答案").wait_for()
        loc('#exclusionReview [value="review"]').click()
        self.assertEqual(loc("#noteBack").input_value(), "堤岸")
        loc("#separateAnswer").check()
        loc("#resetNote").click()
        self.assertFalse(loc("#separateAnswer").is_checked())
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_skipped_exclusions_after_reorder_require_review_before_export(self):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 520})
        loc = page.locator
        draft = self.root / "排除.json"
        old = "问：公开题？答：公开\n问：同题？答：旧内容"
        updated = "问：同题？答：改动甲\n问：公开题？答：公开\n问：同题？答：改动乙"

        def enter(text):
            loc("#pasteSummary").click()
            loc("#sourceText").fill(text)
            loc("#outputFormat").select_option("flashcards")
            loc("#checkBtn").click()
            loc("#editBeforeExport").click()
            loc("#editor").wait_for()

        def download():
            with page.expect_download() as event:
                loc("#downloadButtons a").click()
            return [n["back"] for n in json.loads(event.value.path().read_bytes())]

        enter(old)
        loc("#nextNote").click()
        loc("#includeNote").uncheck()
        loc("#draftTools summary").click()
        with page.expect_download() as event:
            loc("#exportDraft").click()
        event.value.save_as(draft)
        loc("#previousNote").click()
        loc("#noteBack").fill("已修订")
        loc("#saveNotes").click()
        self.assertEqual(download(), ["已修订"])
        before = set((self.root / "output").iterdir())
        loc("#pasteSummary").click()
        loc("#sourceText").fill(updated)
        loc("#matchEdits").click()
        loc("#draftStatus").filter(has_text="已恢复 1 条修改。跳过 1 条").wait_for()
        self.assertIn("需核对旧排除项", loc("#draftStatus").inner_text())
        loc("#saveNotes").click()
        loc("#exclusionReview").wait_for()
        self.assertIn("仍勾选 2 条", loc("#exclusionImpact").inner_text())
        self.assertNotIn("改动甲", loc("#exclusionReview").inner_text())
        self.assertEqual(before, set((self.root / "output").iterdir()))
        loc('#exclusionReview [value="review"]').click()
        loc('#materialScope option[value="review-exclusions"]:checked').wait_for(state="attached")
        self.assertEqual(loc("#materialScope").input_value(), "review-exclusions")
        self.assertEqual(loc("#noteIndex").input_value(), "1")
        loc("#nextNote").click()
        self.assertEqual(loc("#noteIndex").input_value(), "3")
        loc("#excludeMatches").click()
        loc("#saveNotes").click()
        loc("#editor").wait_for(state="hidden")
        self.assertEqual(download(), ["已修订"])

        # 草稿里只有排除项，没有其他修改可恢复。先退出提示，再明确确认保留其中一条。
        page.reload()
        enter(updated)
        loc("#draftTools summary").click()
        loc("#matchDraft").check()
        loc("#draftFile").set_input_files(draft)
        loc("#draftStatus").filter(has_text="需核对旧排除项").wait_for()
        self.assertEqual(loc("#noteIndex").input_value(), "1")
        loc("#includeNote").uncheck()
        loc("#saveNotes").click()
        loc("#exclusionReview").wait_for()
        self.assertIn("仍勾选 1 条", loc("#exclusionImpact").inner_text())
        page.keyboard.press("Escape")
        loc("#exclusionReview").wait_for(state="hidden")
        self.assertTrue(loc("#editor").is_visible())
        loc("#saveNotes").click()
        loc('#exclusionReview [value="include"]').click()
        loc("#editor").wait_for(state="hidden")
        self.assertEqual(download(), ["公开", "改动乙"])

    def test_skipped_cloze_exclusion_checks_the_original_and_revised_prompts_without_auto_matching(self):
        page = self.page
        loc = page.locator
        old = "旧编号{{c1::旧答案::旧提示}}和{{c2::另一项}}？"
        updated = "旧编号{{c4::新答案::新提示}}和{{c4::更新}}？"
        renamed = "改名编号{{c2::保密}}和{{c8::修改}}？"
        public = "问：旧编号［…］和［…］？答：公开同文"
        loc("#pasteSummary").click()
        loc("#sourceText").fill(old + "\n" + public)
        loc("#outputFormat").select_option("flashcards")
        loc("#checkBtn").click()
        loc("#editBeforeExport").click()
        loc("#noteFront").fill(old.replace("旧编号", "改名编号"))
        loc("#includeNote").uncheck()
        loc("#saveNotes").click()
        loc("#editor").wait_for(state="hidden")
        before = set((self.root / "output").iterdir())
        loc("#pasteSummary").click()
        loc("#sourceText").fill("\n".join((updated, public, renamed, "其他{{c1::公开}}")))
        loc("#matchEdits").click()
        loc("#draftStatus").filter(has_text="有 2 条与未恢复的排除项同题面").wait_for()
        self.assertIn("排除 0 条", loc("#editorCount").inner_text())
        loc("#saveNotes").click()
        loc("#exclusionReview").wait_for()
        self.assertNotIn("新答案", loc("#exclusionReview").inner_text())
        self.assertEqual(before, set((self.root / "output").iterdir()))
        loc('#exclusionReview [value="review"]').click()
        self.assertEqual(loc("#noteFront").input_value(), updated)
        loc("#nextNote").click()
        self.assertEqual(loc("#noteFront").input_value(), renamed)
        loc("#excludeMatches").click()
        loc("#saveNotes").click()
        loc("#editor").wait_for(state="hidden")
        with page.expect_download() as event:
            loc("#downloadButtons a").click()
        notes = json.loads(event.value.path().read_bytes())
        self.assertEqual([n["back"] for n in notes], ["公开同文", "其他公开"])

    def test_restore_chosen_blank_group_after_reordering_when_only_that_group_remains(self):
        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 568})
        source = "单位 ___ 和 ___ 及 ___ 与 ___ 答案：MW、mW、MWh、mWh"
        first = "单位 {{c1::MW}} 和 {{c1::mW}} 及 {{c2::MWh}} 与 {{c2::mWh}}"
        second = "单位 {{c1::MW}} 和 {{c2::mW}} 及 {{c3::MWh}} 与 {{c3::mWh}}"
        original = "问：留在本机？答：仅校对"
        prior, sole = self.root / "两组.txt", self.root / "一组.txt"
        prior.write_text(first + "\n" + second, encoding="utf8")
        sole.write_text(first, encoding="utf8")

        def start(text, path):
            loc("#pasteSummary").click()
            loc("#sourceText").fill(text)
            loc("#previousLabel").click()
            loc("#previousFiles").set_input_files(path)
            loc("#updateClozeAnswers").check()
            loc("#checkBtn").click()
            loc("#editBeforeExport").click()
            loc("#editor").wait_for()
            loc("#draftTools summary").click()

        start(source + "\n" + original, prior)
        loc("#blankChoice").select_option("0")
        self.assertEqual(loc("#noteFront").input_value(), first)
        loc("#noteBack").fill("所选说明")
        loc("#nextNote").click()
        loc("#includeNote").uncheck()
        with page.expect_download() as saved:
            loc("#exportDraft").click()
        draft = self.root / "手选.json"
        saved.value.save_as(draft)
        loc("#cancelEdit").click()
        page.reload()
        start(original + "\n" + source, sole)
        loc("#matchDraft").check()
        loc("#draftFile").set_input_files(draft)
        loc("#draftStatus").filter(has_text="已恢复 2 条修改").wait_for()
        self.assertEqual(loc("#noteIndex").input_value(), "2")
        self.assertEqual(loc("#noteFront").input_value(), first)
        self.assertEqual(loc("#noteBack").input_value(), "所选说明")
        self.assertTrue(loc("#includeNote").is_checked())
        loc("#nextNote").click()
        self.assertEqual(loc("#noteIndex").input_value(), "1")
        self.assertEqual(loc("#noteFront").input_value(), "留在本机？")
        self.assertFalse(loc("#includeNote").is_checked())
        with page.expect_download() as updated:
            loc("#exportDraft").click()
        raw = updated.value.path().read_text(encoding="utf8")
        for field in ("blank_base", "blank_origin", "blank_fronts"):
            self.assertNotIn(field, raw)
        with page.expect_response("**/upload") as response:
            loc("#saveNotes").click()
        data = response.value.json()
        self.assertTrue(response.value.ok, data)
        stats = data["stats"]
        self.assertEqual((stats["previous_matches"], stats["matched_changes"], stats["cards_generated"]), (1, 1, 2))
        self.assertNotIn("仅校对", str(data))

    def test_explain_when_an_early_blank_package_needs_the_whole_original_instead_of_one_candidate(self):
        from zipfile import ZipFile
        from core.package_index import INDEX_FILE

        loc = self.page.locator
        self.page.set_viewport_size({"width": 320, "height": 650})
        first = "长题" + "、".join(["___"] * 33) + " 答案：" + "、".join(str(i) for i in range(33))
        other = "短题甲___，乙___ 答案：旧甲、旧乙"
        raw = first + "\n" + other
        new = first.replace("、32", "、新值")
        data = app.test_client().post("/upload", data=dict(text=raw)).get_json()
        with ZipFile(self.root / "output" / data["files"]["apkg"]) as built:
            index = json.loads(built.read(INDEX_FILE))
        index.pop("blank_layouts")
        prior = self.root / "旧版.apkg"
        with ZipFile(prior, "w") as package:
            package.writestr(INDEX_FILE, json.dumps(index))
            package.writestr("collection.anki2", b"unused")
        loc("#pasteSummary").click()
        loc("#sourceText").fill(new)
        loc("#previousLabel").click()
        loc("#previousFiles").set_input_files(prior)
        loc("#updateClozeAnswers").check()
        for proof in (first, raw):
            loc("#previousOriginal").set_input_files(dict(name="原稿.txt", mimeType="text/plain", buffer=proof.encode()))
            with self.page.expect_response("**/check") as checked:
                loc("#checkBtn").click()
            stats = checked.value.json()["stats"]
            loc("#editBeforeExport").click()
            loc("#editor").wait_for()
            self.assertTrue(loc("#editorBody").evaluate("e => e.clientWidth >= e.scrollWidth"))
            info = loc("#noteInfo").inner_text()
            if proof == first:
                self.assertEqual(stats["material_checks"], {"0": "conflict"})
                self.assertIn("完整核对稿", stats["material_warning"])
                self.assertIn("其他填空的分组依据", info)
                self.assertIn("直接导出会新增", info)
                self.assertTrue(loc("#oldAnswerBlock").is_hidden())
            else:
                self.assertEqual(stats["answers_revised"], 1)
                self.assertNotIn("material_checks", stats)
                self.assertNotIn("完整核对稿", info)
                self.assertTrue(loc("#oldAnswerBlock").is_visible())
            loc("#cancelEdit").click()

    def test_compare_group_change_by_position_without_exporting_the_private_old_answer(self):
        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 620})
        old = "电感甲{{c1::12 mH}}，乙{{c2::12mH}}，批次{{c3::<b>第一批</b>}}"
        proof = "电感甲___，乙___，批次___ 答案：12 mH、12mH、<b>第一批</b>"
        raw = proof.replace("<b>第一批</b>", "第二批") + "\n问：新题？答：保留"
        data = app.test_client().post("/upload", data=dict(text=old)).get_json()
        loc("#pasteSummary").click()
        loc("#sourceText").fill(raw)
        loc("#previousLabel").click()
        loc("#previousFiles").set_input_files(self.root / "output" / data["files"]["apkg"])
        loc("#previousOriginal").set_input_files(dict(name="旧稿.txt", mimeType="text/plain", buffer=proof.encode()))
        loc("#updateClozeAnswers").check()
        loc("#changesOnly").check()
        loc("#checkBtn").click()
        loc("#editBeforeExport").click()
        panel = loc("#blankComparison")
        panel.locator("summary").filter(has_text="第 3 处答案不同").wait_for()
        self.assertNotIn("第一批", loc("#editor").inner_text())
        panel.locator("summary").click()
        self.assertEqual(panel.locator("dd").all_text_contents(), ["<b>第一批</b>", "第二批"])
        self.assertEqual(panel.locator("b").count(), 0)
        self.assertIn("旧稿 c3 · 共 3 张", panel.inner_text())
        self.assertIn("本次 c2 · 共 2 张", panel.inner_text())
        self.assertIn("未选择旧卡", panel.inner_text())
        self.assertTrue(loc("#blankChoice").is_hidden())
        self.assertTrue(loc("#oldAnswerBlock").is_hidden())
        self.assertTrue(loc("#editorBody").evaluate("e => e.scrollWidth <= e.clientWidth"))
        loc("#includeNote").uncheck()
        loc("#nextNote").click()
        self.assertTrue(panel.is_hidden())
        self.assertNotIn("第一批", panel.text_content())
        loc("#previousNote").click()
        self.assertFalse(panel.evaluate("el => el.open"))
        loc("#draftTools summary").click()
        with page.expect_download() as draft:
            loc("#exportDraft").click()
        self.assertNotIn("第一批", draft.value.path().read_text(encoding="utf8"))
        with page.expect_response("**/upload") as saved:
            loc("#saveNotes").click()
        self.assertTrue(saved.value.ok)
        self.assertEqual([row["index"] for row in saved.value.json()["preview"]], [1])
        self.assertNotIn("第一批", saved.value.text())
        loc("#editor").wait_for(state="hidden")
        self.assertNotIn("第一批", panel.text_content())

    def test_check_locates_changed_legacy_groups_for_bulk_exclusion_before_first_download(self):
        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 600})
        previous = ("电感甲{{c1::12 mH}}，乙{{c2::12mH}}，批次{{c3::第一批}}\n"
                    "电荷甲{{c1::10 pC}}，乙{{c2::10pC}}，批次{{c3::第一批}}")
        raw = ("问：新增？答：保留\n电感甲___，乙___，批次___ 答案：12 mH、12mH、第二批\n"
               "电荷甲___，乙___，批次___ 答案：10 pC、10pC、第二批")
        result = app.test_client().post("/upload", data=dict(text=previous)).get_json()
        loc("#pasteSummary").click()
        loc("#sourceText").fill(raw)
        loc("#previousLabel").click()
        loc("#previousFiles").set_input_files(self.root / "output" / result["files"]["apkg"])
        loc("#updateClozeAnswers").check()
        loc("#changesOnly").check()
        loc("#checkBtn").click()
        loc("#checkResult").filter(has_text="核对旧填空分组").wait_for()
        self.assertNotIn("第一批", loc("#checkResult").inner_text())
        loc("#editBeforeExport").click()
        loc("#materialScope").select_option("blank-groups")
        self.assertIn("核对旧填空分组（2 条）", loc("#materialScope").inner_text())
        self.assertIn("直接导出会新增", loc("#noteInfo").inner_text())
        self.assertTrue(loc("#blankChoice").is_hidden())
        self.assertIn("第二批", loc("#noteFront").input_value())
        loc("#excludeMatches").click()
        self.assertFalse(loc("#includeNote").is_checked())
        loc("#undoSelection").click()
        self.assertTrue(loc("#includeNote").is_checked())
        loc("#excludeMatches").click()
        with page.expect_response("**/upload") as remaining:
            loc("#saveNotes").click()
        self.assertTrue(remaining.value.ok)
        self.assertEqual([n["index"] for n in remaining.value.json()["preview"]], [0])
        self.assertNotIn("material_checks", remaining.value.json()["stats"])
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_choose_old_blank_numbers_then_restore_a_draft_and_refresh_without_losing_the_match(self):
        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 568})
        source = "读数 ___、___、___、___ 答案：3 000 mV、3000 mV、2 / 3kg、2/3kg"
        first = "读数 {{c1::3 000 mV}}、{{c2::3000 mV}}、{{c3::2 / 3kg}}、{{c4::2/3kg}}"
        second = first.replace("c4::", "c3::")
        other = "读数 {{c1::5 000 mV}}、{{c1::5000 mV}}、{{c2::1 / 3kg}}、{{c2::1/3kg}}"
        prior = self.root / "原题.txt"
        prior.write_text("\n".join((first, second, other)), encoding="utf8")
        loc("#pasteSummary").click()
        loc("#sourceText").fill(source)
        loc("#previousLabel").click()
        loc("#previousFiles").set_input_files(prior)
        loc("#updateClozeAnswers").check()
        loc("#generateBtn").click()
        loc("#sourceConflicts").filter(has_text="旧填空分组").wait_for()
        self.assertNotIn("5000 mV", loc("#result").inner_text())
        loc("#previousMatchFilter").select_option("material")
        loc("#openEditor").click()
        select = loc("#blankChoice")
        select.wait_for()
        self.assertEqual(select.locator("option").count(), 3)
        for choice, front, count in (("0", first, 4), ("1", second, 3)):
            select.select_option(choice)
            self.assertEqual(loc("#noteFront").input_value(), front)
            self.assertIn(f"{count} 张", loc("#editorCount").inner_text())
        self.assertTrue(loc("#editor").evaluate("el => el.scrollWidth <= el.clientWidth"))
        self.assertTrue(loc("#editorBody").evaluate("el => el.scrollWidth <= el.clientWidth"))
        loc("#noteBack").fill("核对后修改")
        self.assertTrue(select.is_disabled())
        loc("#separateAnswer").check()
        self.assertIn("另存", loc("#blankChoiceHint").inner_text())
        loc("#separateAnswer").uncheck()
        loc("#draftTools summary").click()
        with page.expect_download() as saved:
            loc("#exportDraft").click()
        backup = self.root / "修改.json"
        saved.value.save_as(backup)
        raw = backup.read_text(encoding="utf8")
        self.assertEqual(json.loads(raw)["entries"][0]["blank_base"], second)
        for private in ("5000 mV", "blank_fronts", "blank_choices", first):
            self.assertNotIn(private, raw)
        loc("#resetNote").click()
        self.assertEqual(select.input_value(), "")
        self.assertIn("2 张", loc("#editorCount").inner_text())
        loc("#matchDraft").check()
        loc("#draftFile").set_input_files(backup)
        loc("#draftStatus").filter(has_text="已恢复 1 条修改").wait_for()
        self.assertEqual(select.input_value(), "1")
        self.assertEqual(loc("#noteBack").input_value(), "核对后修改")
        for button in ("#saveNotes", "#generateBtn", "#generateBtn"):
            with page.expect_response("**/upload") as response:
                loc(button).click()
            data = response.value.json()
            self.assertTrue(response.value.ok, data)
            stats = data["stats"]
            self.assertEqual((stats["previous_matches"], stats["matched_changes"], stats["cards_generated"]), (1, 1, 3))
            self.assertNotIn("material_warning", stats)
            self.assertNotIn("blank_choices", data)
            loc("#editor").wait_for(state="hidden")
        loc("#openEditor").click()
        select.wait_for()
        self.assertEqual(select.input_value(), "1")
        self.assertEqual(loc("#noteFront").input_value(), second)
        self.assertEqual(loc("#noteBack").input_value(), "核对后修改")

    def test_recover_failed_blank_after_changing_reference_keeps_other_edits_exclusions_and_the_old_download(self):
        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 568})
        source = ("单位 ___ 和 ___ 及 ___ 与 ___ 答案：MW、mW、MWh、mWh\n"
                  "复查 ___ 和 ___ 及 ___ 与 ___ 答案：MW、mW、MWh、mWh\n"
                  "沿用 ___ 和 ___ 及 ___ 与 ___ 答案：MW、mW、MWh、mWh\n"
                  "问：保留内容？答：原答案\n问：排除内容？答：保密答案")
        first = "单位 {{c1::MW}} 和 {{c1::mW}} 及 {{c2::MWh}} 与 {{c2::mWh}}"
        second = "单位 {{c1::MW}} 和 {{c2::mW}} 及 {{c3::MWh}} 与 {{c3::mWh}}"
        prior, changed = self.root / "原题.txt", self.root / "新对照.txt"

        def both(text):
            return text + "\n" + text.replace("单位", "复查")

        prior.write_text(both(first + "\n" + second) + "\n" + (first + "\n" + second).replace("单位", "沿用"),
                         encoding="utf8")
        changed.write_text(both(second.replace("c3::mWh", "c4::mWh")) + "\n" + first.replace("单位", "沿用"),
                           encoding="utf8")
        loc("#pasteSummary").click()
        loc("#sourceText").fill(source)
        loc("#previousLabel").click()
        loc("#previousFiles").set_input_files(prior)
        loc("#generateBtn").click()
        loc("#openEditor").click()
        loc("#blankChoice").select_option("0")
        loc("#noteBack").fill("旧分组说明")
        loc("#nextNote").click()
        loc("#blankChoice").select_option("0")
        loc("#noteBack").fill("分组复查")
        loc("#nextNote").click()
        loc("#blankChoice").select_option("0")
        loc("#noteBack").fill("仍可核实")
        loc("#nextNote").click()
        loc("#noteBack").fill("其他修改")
        loc("#nextNote").click()
        loc("#includeNote").uncheck()
        loc("#saveNotes").click()
        loc("#editor").wait_for(state="hidden")
        old = loc("#downloadButtons a").first.get_attribute("href")
        loc("#clearPrevious").click()
        loc("#previousFiles").set_input_files(changed)
        for trigger in ("#generateBtn", "#checkBtn"):
            loc(trigger).click()
            loc("#editBeforeExport").filter(has_text="先排除第 1、2 条").click()
            loc("#editorError").filter(has_text="暂时排除第 1、2 条").wait_for()
            self.assertFalse(loc("#includeNote").is_checked())
            loc("#nextNote").click()
            self.assertFalse(loc("#includeNote").is_checked())
            loc("#nextNote").click()
            self.assertTrue(loc("#includeNote").is_checked())
            self.assertEqual(loc("#noteBack").input_value(), "仍可核实")
            self.assertEqual(loc("#noteFront").input_value(), first.replace("单位", "沿用"))
            loc("#nextNote").click()
            self.assertEqual(loc("#noteBack").input_value(), "其他修改")
            loc("#nextNote").click()
            self.assertFalse(loc("#includeNote").is_checked())
            if trigger == "#generateBtn":
                loc("#cancelEdit").click()
                self.assertEqual(loc("#downloadButtons a").first.get_attribute("href"), old)
                with page.expect_download() as backup:
                    loc("#backupApplied").click()
                entries = json.loads(backup.value.path().read_bytes())["entries"]
                self.assertEqual(entries[0]["back"], "旧分组说明")
                self.assertEqual(entries[1]["back"], "分组复查")
                self.assertFalse(entries[4]["include"])
        with page.expect_response("**/upload") as response:
            loc("#saveNotes").click()
        data = response.value.json()
        self.assertEqual([n["index"] for n in data["preview"]], [2, 3])
        self.assertNotIn("旧分组说明", str(data))
        self.assertNotIn("分组复查", str(data))
        self.assertNotIn("保密答案", str(data))

    def test_old_automatic_blank_draft_recovers_edited_notes_and_exclusions_without_dropping_numbers(self):
        page = self.page
        loc = page.locator
        source = "面积 ___ 与 ___ 答案：12 m²、12㎡\n质量 ___ 与 ___ 答案：1/3 kg、1 ／ 3㎏"
        entries = []
        for i, front in enumerate(("面积 {{c1::12 m²}} 与 {{c2::12㎡}}", "质量 {{c1::1/3 kg}} 与 {{c2::1 ／ 3㎏}}")):
            original = dict(type="cloze", front=front, back="", source="粘贴文本")
            entries.append(dict(index=i, original=original, front=front, back="旧说明" if not i else "", include=not i))
        draft = self.root / "旧修改.json"
        draft.write_text(json.dumps(dict(format="anki-card-generator/edits-v1", count=2, entries=entries)), encoding="utf8")
        loc("#pasteSummary").click()
        loc("#sourceText").fill(source)
        loc("#checkBtn").click()
        loc("#editBeforeExport").click()
        loc("#editor").wait_for()
        loc("#draftTools summary").click()
        loc("#matchDraft").check()
        loc("#draftFile").set_input_files(draft)
        loc("#draftStatus").filter(has_text="已恢复 2 条修改").wait_for()
        self.assertIn("2 条沿用草稿中的旧填空编号", loc("#draftStatus").inner_text())
        self.assertEqual(loc("#noteBack").input_value(), "旧说明")
        self.assertIn("预计 2 张 Anki 卡，排除 1 条", loc("#editorCount").inner_text())
        self.assertEqual(loc("#noteCloze select option").count(), 2)
        loc("#tryNote").click()
        loc("#reviewQuestion").wait_for()
        self.assertIn("12㎡", loc("#reviewQuestion").inner_text())
        loc("#showAnswer").click()
        loc("#nextReview").click()
        loc("#reviewTitle").filter(has_text="c2").wait_for()
        self.assertNotIn("12㎡", loc("#reviewQuestion").inner_text())
        loc("#closeReview").click()
        with page.expect_download() as backup:
            loc("#exportDraft").click()
        self.assertNotIn("blank_fronts", backup.value.path().read_text(encoding="utf8"))
        with page.expect_response("**/upload") as response:
            loc("#saveNotes").click()
        data = response.value.json()
        self.assertEqual((data["stats"]["notes_generated"], data["stats"]["cards_generated"]), (1, 2))
        self.assertNotIn("质量", str(data["preview"]))

    def test_manual_cloze_period_keeps_package_identity_and_drafts_after_reload_or_reorder(self):
        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 568})
        line = "城市 {{c2::台北}}，洲名 {{c5::亚洲}}。"
        other = "问：river？答：河流"
        source = line + "\n" + other
        old, draft = self.root / "之前.apkg", self.root / "校对.json"
        loc("#pasteSummary").click()
        loc("#sourceText").fill(source)
        loc("#generateBtn").click()
        loc("#openEditor").click()
        loc("#noteFront").wait_for()
        self.assertEqual(loc("#noteFront").input_value(), line[:-1])
        loc("#noteFront").fill(line)
        loc("#noteBack").fill("留到下次补录")
        loc("#draftTools summary").click()
        with page.expect_download() as saved:
            loc("#exportDraft").click()
        saved.value.save_as(draft)
        loc("#noteBack").fill("")
        with page.expect_response("**/upload") as applied:
            loc("#saveNotes").click()
        self.assertEqual(applied.value.json()["stats"]["cards_generated"], 3)
        with page.expect_download() as download:
            loc("#downloadButtons a").first.click()
        download.value.save_as(old)
        for reorder in (False, True):
            page.reload()
            loc("#pasteSummary").click()
            loc("#sourceText").fill(other + "\n" + line if reorder else source)
            loc("#previousLabel").click()
            loc("#previousFiles").set_input_files(old)
            with page.expect_response("**/upload") as result:
                loc("#generateBtn").click()
            stats = result.value.json()["stats"]
            self.assertEqual((stats["previous_matches"], stats["matched_changes"]), (2, 0))
            page.get_by_label(f"查看与编辑第 {2 if reorder else 1} 条笔记").click()
            loc("#noteFront").wait_for()
            self.assertEqual(loc("#noteFront").input_value(), line)
            loc("#draftTools summary").click()
            if reorder:
                loc("#matchDraft").check()
            loc("#draftFile").set_input_files(draft)
            loc("#draftStatus").filter(has_text="已恢复 1 条修改").wait_for()
            self.assertEqual(loc("#noteBack").input_value(), "留到下次补录")
            with page.expect_download() as copy:
                loc("#exportDraft").click()
            entry, = json.loads(copy.value.path().read_bytes())["entries"]
            self.assertEqual((entry["original"]["front"], entry["front"]), (line[:-1], line))
            self.assertNotIn("restored_period", entry["original"])
            with page.expect_response("**/upload") as updated:
                loc("#saveNotes").click()
            data = updated.value.json()
            self.assertEqual((data["stats"]["previous_matches"], data["stats"]["matched_changes"]), (2, 1))
            self.assertNotIn("台北", str(data))
            self.assertNotIn("亚洲", str(data))
            self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_changing_the_package_refreshes_old_blank_counts_without_losing_other_edits(self):
        page = self.page
        loc = page.locator
        pkg = self.root / "之前.apkg"
        prior = "面积 {{c1::12 m²}} 与 {{c2::12㎡}}"
        other = "\n问：河？答：river"
        loc("#pasteSummary").click()
        loc("#sourceText").fill(prior + other)
        loc("#generateBtn").click()
        with page.expect_download() as download:
            loc("#downloadButtons a").click()
        download.value.save_as(pkg)
        page.reload()
        loc("#pasteSummary").click()
        loc("#sourceText").fill("面积 ___ 与 ___ 答案：12 m²、12㎡" + other)
        loc("#generateBtn").click()
        loc("#openEditor").click()
        loc("#nextNote").click()
        loc("#noteBack").fill("stream")
        loc("#saveNotes").click()
        loc("#editor").wait_for(state="hidden")
        loc("#previousLabel").click()
        loc("#previousFiles").set_input_files(pkg)
        with page.expect_response("**/upload"):
            loc("#generateBtn").click()
        loc("#openEditor").click()
        loc("#editor").wait_for()
        self.assertIn("预计 3 张", loc("#editorCount").inner_text())
        self.assertEqual(loc("#noteBack").input_value(), "stream")
        loc("#previousNote").click()
        self.assertEqual(loc("#noteFront").input_value(), prior)

    def test_optional_draft_matching_skips_changed_answers_and_current_edits(self):
        page = self.page
        page.locator("#pasteSummary").click()
        page.locator("#sourceText").fill("问：同题？答：新答案\n问：已有？答：原答\n{{c2::甲}}\n{{c1::甲}}\n问：排除？答：乙")
        page.locator("#outputFormat").select_option("flashcards")
        page.locator("#generateBtn").click()
        page.locator("#openEditor").click()
        page.locator("#nextNote").click()
        page.locator("#noteBack").fill("本次修订")
        page.locator("#draftTools summary").click()

        def entry(i, front, back, replacement, include=True):
            original = {"front": front, "back": back, "type": "qa" if back else "cloze", "source": "第7页"}
            return {"index": i, "original": original, "front": front, "back": replacement, "include": include}

        entries = [entry(0, "{{c1::甲}}", "", "旧卷补充"), entry(1, "排除？", "乙", "乙", False),
                   entry(2, "同题？", "旧答案", "不覆盖新答案"), entry(3, "已有？", "原答", "不覆盖本次修订")]
        file = self.root / "old-draft.json"
        file.write_text(json.dumps({"format": "anki-card-generator/edits-v1", "count": 4, "entries": entries}))
        page.locator("#draftFile").set_input_files(file)
        page.locator("#editorError").filter(has_text="旧版草稿").wait_for()
        self.assertEqual(page.locator("#noteBack").input_value(), "本次修订")
        page.locator("#matchDraft").check()
        page.locator("#draftFile").set_input_files(file)
        page.locator("#draftStatus").filter(has_text="已恢复 2 条修改。跳过 2 条").wait_for()
        self.assertEqual(page.locator("#noteIndex").input_value(), "4")
        self.assertEqual(page.locator("#noteBack").input_value(), "旧卷补充")
        page.locator("#saveNotes").click()
        page.locator("#editor").wait_for(state="hidden")
        with page.expect_download() as download:
            page.get_by_text("下载 Flashcards JSON").click()
        path = self.root / "restored.json"
        download.value.save_as(str(path))
        records = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual([record["back"] for record in records], ["新答案", "本次修订", "甲", "甲\n旧卷补充"])

    def test_short_touch_screen_can_fix_a_duplicate_and_save_after_rotation(self):
        with self.page.context.browser.new_context(
            has_touch=True, is_mobile=True, viewport={"width": 360, "height": 640}
        ) as context:
            page = context.new_page()
            page.set_default_timeout(6000)
            loc = page.locator
            with open_local_app(page):
                loc("#pasteSummary").tap()
                loc("#sourceText").fill("问：甲？答：一\n问：乙？答：二")
                loc("#generateBtn").tap()
                loc("#openEditor").tap()
                loc("#noteFront").fill("乙？")
                loc("#noteBack").fill("二")
                loc("#saveNotes").tap()
                loc("#duplicateNote").wait_for()
                for width, height in [(320, 320), (568, 225)]:
                    page.set_viewport_size({"width": width, "height": height})
                    self.assertGreaterEqual(loc("#editorBody").evaluate("e => e.clientHeight"), 90)
                    self.assertIn(loc("#editor").evaluate("e => getComputedStyle(e).overflowY"),
                                  ("auto", "scroll"))
                for target in ("2", "1"):
                    loc("#duplicateNote").tap()
                    self.assertEqual(loc("#noteIndex").input_value(), target)
                loc("#noteFront").tap()
                loc("#noteFront").fill("更正题？")
                loc("#saveNotes").tap()
                loc("#editor").wait_for(state="hidden")
                self.assertEqual(loc(".preview-card-front").all_text_contents(), ["更正题？", "乙？"])

    def test_short_screen_keeps_navigation_and_save_visible_while_scrolling(self):
        page = self.page
        with page.expect_file_chooser() as chooser:
            page.keyboard.press("Tab")
            self.assertEqual(page.evaluate("document.activeElement.id"), "uploadArea")
            page.keyboard.press("Enter")
        chooser.value.set_files([])
        page.locator("#pasteSummary").click()
        page.locator("#sourceText").fill("{{c1::第一道}}题\n{{c1::第二道}}题")
        page.locator("#generateBtn").click()
        page.locator("#openEditor").click()
        page.locator("#editor").wait_for()
        page.locator("#draftTools summary").click()
        for width, height in [(320, 480), (375, 812), (700, 320), (1280, 720)]:
            with self.subTest(width=width, height=height):
                page.set_viewport_size({"width": width, "height": height})
                page.locator("#editorBody").evaluate("el => el.scrollTop = el.scrollHeight")
                self.assertTrue(page.locator("#editor").evaluate(
                    "el => el.scrollHeight <= el.clientHeight && el.scrollWidth <= el.clientWidth"))
                prev = page.locator("#previousNote").bounding_box()
                nxt = page.locator("#nextNote").bounding_box()
                save = page.locator("#saveNotes").bounding_box()
                self.assertEqual(prev["y"], nxt["y"])
                self.assertGreater(prev["y"], 0)
                self.assertLess(save["y"] + save["height"], height)
        page.locator("#nextNote").press("Enter")
        self.assertEqual(page.locator("#noteIndex").input_value(), "2")
        self.assertEqual(page.locator("#editorBody").evaluate("el => el.scrollTop"), 0)

    def test_selection_clozes_can_share_numbers_undo_and_keep_original_ordinals(self):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 480})
        page.locator("#pasteSummary").click()
        source = page.locator("#sourceText")
        source.fill("🍁 四季包括春、夏、秋和冬\n问：一加二？答：三")
        tools = page.locator("#pasteCloze")

        def select(field, word):
            field.wait_for()
            field.evaluate("""(el, word) => {
                el.focus();
                const start = el.value.indexOf(word);
                el.setSelectionRange(start, start + word.length);
            }""", word)

        select(source, "春")
        tools.locator("[data-mark]").press("Enter")
        select(source, "夏")
        tools.locator("[data-same]").click()
        select(source, "秋")
        tools.locator("[data-mark]").click()
        self.assertIn("🍁 四季包括{{c1::春}}、{{c1::夏}}、{{c2::秋}}和冬", source.input_value())
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)
        page.locator("#generateBtn").click()
        page.locator("#openEditor").click()
        front = page.locator("#noteFront")
        tools = page.locator("#noteCloze")
        select(front, "冬")
        tools.locator("select").select_option("2")
        tools.locator("[data-mark]").click()
        self.assertTrue(front.input_value().endswith("和{{c2::冬}}"))
        tools.locator("[data-undo]").click()
        self.assertTrue(front.input_value().endswith("和冬"))
        tools.locator("[data-mark]").click()
        page.locator("#tryNote").click()
        page.locator("#nextReview").click()
        page.locator("#reviewTitle").filter(has_text="c2").wait_for()
        self.assertEqual(page.locator("#reviewQuestion").inner_text(), "🍁 四季包括春、夏、[...]和[...]")
        page.locator("#closeReview").click()
        page.locator("#nextNote").click()
        self.assertTrue(tools.is_hidden())
        page.locator("#previousNote").click()
        self.assertTrue(tools.locator("[data-undo]").is_hidden())
        page.locator("#saveNotes").click()
        page.locator("#editor").wait_for(state="hidden")
        self.assertEqual(page.locator("#statCards").inner_text(), "3")
        self.assertEqual(page.locator("#preview").inner_text().count("［…］"), 4)

    def test_txt_glossary_keeps_other_inputs_and_undo_restores_original_positions(self):
        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 568})
        posts = []
        page.on("request", lambda r: posts.append(r.url) if r.method == "POST" else None)
        raw = ('planet：行星\r\nQ: Time? A: 09:30\r\nriver: 河\u2028Question: City? Answer: Rome\n'
               '问题：国家？参考答案：中国\n"cow": a "farm" animal')
        source = {"name": "词表.TXT", "mimeType": "text/plain", "buffer": raw.encode("utf-8-sig")}
        other = dict(source, name="另一份.txt", buffer=b"Q: Color? A: Blue")
        loc("#fileInput").set_input_files([source, other])
        loc("#pasteSummary").click()
        field = loc("#sourceText")
        field.fill("Q: Season? A: Spring")
        files = loc("#fileList")
        split = files.get_by_text("按首个冒号分列", exact=True)
        undo = files.get_by_text("撤销词表分列", exact=True)
        split.click()
        undo.wait_for()
        self.assertEqual(files.locator(".file-name").all_inner_texts(), ["1. 词表.tsv", "2. 另一份.txt"])
        self.assertEqual(field.input_value(), "Q: Season? A: Spring")
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)
        undo.click()
        split.wait_for()
        self.assertEqual(files.locator(".file-name").first.inner_text(), "1. 词表.TXT")
        files.get_by_text("下移", exact=True).first.click()
        split.click()
        undo.wait_for()
        self.assertEqual(files.locator(".file-name").last.inner_text(), "2. 词表.tsv")
        self.assertFalse(posts)
        loc("#outputFormat").select_option("flashcards")
        loc("#generateBtn").click()
        loc("#statNotes").filter(has_text="8").wait_for()
        with page.expect_download() as event:
            loc("#downloadButtons a").click()
        rows = json.loads(event.value.path().read_bytes())
        self.assertEqual([(row["front"], row["back"]) for row in rows], [
            ("Color?", "Blue"), ("planet", "行星"), ("Time?", "09:30"), ("river", "河"),
            ("City?", "Rome"), ("国家？", "中国"), ('"cow"', 'a "farm" animal'), ("Season?", "Spring")])

    def test_txt_glossary_validates_all_chunks_before_replacing_a_file(self):
        page, loc = self.page, self.page.locator
        files = loc("#fileList")
        split = files.get_by_text("按首个冒号分列", exact=True)
        # 把 CR 放在第一个读取块末尾，再让一个汉字跨过第二个块。
        size = 256 * 1024
        line = b"term: meaning\r\n"
        block = (b"term: ".ljust(size // 4 - 2, b"x") + b"\r\n") * 3
        start = (line * 2 + block + b"one: ").ljust(size - 1, b"x") + b"\r\n"
        start = (start + block + b"two: ").ljust(2 * size - 1, b"y") + "词\r\n".encode()
        for tail, message in [(b"missing", "第 11 行"), (b"bad: \xff", "UTF-8"),
                              (b"too long: " + b"x" * 100000, "第 11 行超过 10 万字符")]:
            loc("#fileInput").set_input_files({"name": "误读.txt", "mimeType": "text/plain", "buffer": start + tail})
            split.click()
            loc("#error").filter(has_text=message).wait_for()
            self.assertIn("误读.txt", files.inner_text())
            self.assertNotIn("撤销词表分列", files.inner_text())
        loc("#fileInput").set_input_files({"name": "原件.txt", "mimeType": "text/plain", "buffer": line * 2000})
        page.evaluate("""() => {
            const read = Blob.prototype.arrayBuffer;
            Blob.prototype.arrayBuffer = async function() {
                if (this.size > 16384) await new Promise(resolve => window.finishRead = resolve);
                return read.call(this);
            };
        }""")
        split.click()
        page.wait_for_function("!!window.finishRead")
        loc("#fileInput").set_input_files({"name": "替换.txt", "mimeType": "text/plain", "buffer": b"Q: One? A: Two"})
        page.evaluate("window.finishRead()")
        loc("#checkBtn").click()
        loc("#checkResult").filter(has_text="预计导出 1 条").wait_for()
        self.assertIn("替换.txt", files.inner_text())
        self.assertNotIn("原件", files.inner_text())
        self.assertTrue(loc("#error").is_hidden())

    def test_convert_pasted_glossary_on_request_with_single_line_questions_and_undo(self):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 568})
        loc = page.locator
        loc("#pasteSummary").click()
        field, mode = loc("#sourceText"), loc("#pasteFormat")
        commands = loc("#glossaryTools button")
        text = ('问：车次？答：一号\nQ: Time? A: 09:30\n\n网址：https://example.test/a:b\n'
                '"apple" : a "fruit", maybe\u2028词条：读法：示例')
        mode.select_option("text")
        field.fill(text)
        field.evaluate("el => el.setSelectionRange(2, 4)")
        self.assertEqual(field.input_value(), text)
        commands.click()
        self.assertEqual(mode.input_value(), "tsv")
        self.assertTrue(commands.is_hidden())
        self.assertIn('"""apple"""\t"a ""fruit"", maybe"', field.input_value())
        field.press("Control+z")
        self.assertEqual(field.input_value(), text)
        self.assertEqual(mode.input_value(), "text")
        self.assertEqual(field.evaluate("el => el.value.slice(el.selectionStart, el.selectionEnd)"), "车次")
        commands.click()
        loc("#checkBtn").click()
        loc("#checkResult").filter(has_text="预计导出 5 条").wait_for()
        loc("#outputFormat").select_option("flashcards")
        loc("#generateBtn").click()
        loc("#statNotes").filter(has_text="5").wait_for()
        self.assertNotIn("09:30", loc("#previewCards").inner_text())
        with page.expect_download() as event:
            loc("#downloadButtons a").click()
        rows = json.loads(event.value.path().read_bytes())
        self.assertEqual([(row["front"], row["back"]) for row in rows], [
            ("车次？", "一号"), ("Time?", "09:30"), ("网址", "https://example.test/a:b"),
            ('"apple"', 'a "fruit", maybe'), ("词条", "读法：示例")])
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_glossary_conversion_stops_at_uncertain_lines_and_preserves_original(self):
        page = self.page
        loc = page.locator
        loc("#pasteSummary").click()
        field, mode = loc("#sourceText"), loc("#pasteFormat")
        button = loc("#glossaryTools button")
        for bad in ("river:", "空白", "地名{{c2::台北}}", "填空 ___：保留", "https://example.test",
                    "09:30", "问：遗漏答标？", "Q: Where? A: Here. Q: When? A: Now", "term\texplanation"):
            with self.subTest(line=bad):
                text = "星球：行星\n\n" + bad + "\napple: 苹果"
                field.fill(text)
                button.click()
                self.assertIn("第 3 行", loc("#glossaryHint").inner_text())
                self.assertEqual(field.input_value(), text)
                self.assertEqual(mode.input_value(), "auto")
                self.assertEqual(field.evaluate("el => el.value.slice(el.selectionStart, el.selectionEnd)"), bad)
        mode.select_option("csv")
        self.assertTrue(button.is_hidden())
        mode.select_option("auto")
        field.fill("Q: When? A: 10:30\n问：首都？答：巴黎")
        self.assertTrue(button.is_hidden())

    def test_explicit_paste_format_tracks_cloze_cells_edits_and_restoring_materials(self):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 560})
        page.locator("#pasteSummary").click()
        fmt = page.get_by_label("粘贴格式")
        self.assertEqual(fmt.input_value(), "auto")
        fmt.select_option("csv")
        field = page.locator("#sourceText")
        field.fill('月亮,"Moon, satellite"\n"{{c1::Paris}} and {{c3::Berlin}}\nBerlin again",cities')
        field.evaluate("e => {const i = e.value.lastIndexOf('Berlin'); e.setSelectionRange(i, i + 6);}")
        page.locator("#pasteCloze [data-mark]").click()
        self.assertIn("\n{{c3::Berlin}} again", field.input_value())
        self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
        page.locator("#generateBtn").click()
        page.locator("#openEditor").click()
        page.locator("#editor").wait_for()
        self.assertEqual(page.locator("#noteBack").input_value(), "Moon, satellite")
        page.locator("#noteBack").fill("Luna")
        page.locator("#saveNotes").click()
        page.locator("#editor").wait_for(state="hidden")
        self.assertEqual(page.locator("#statCards").inner_text(), "3")
        page.locator("#pasteSummary").click()
        fmt.select_option("text")
        page.locator("#restoreMaterials").click()
        self.assertEqual(fmt.input_value(), "csv")
        page.locator("#openEditor").click()
        page.locator("#editor").wait_for()
        self.assertEqual(page.locator("#noteBack").input_value(), "Luna")
        page.locator("#cancelEdit").click()
        page.locator("#pasteSummary").click()
        fmt.select_option("text")
        with page.expect_response("**/upload") as response:
            page.locator("#generateBtn").click()
        self.assertEqual([row["type"] for row in response.value.json()["preview"]], ["cloze", "cloze"])
        page.locator("#openEditor").click()
        page.locator("#editor").wait_for()
        self.assertNotEqual(page.locator("#noteBack").input_value(), "Luna")

    def test_selection_cloze_numbers_follow_quoted_table_cells_across_lines(self):
        page = self.page
        page.locator("#pasteSummary").click()
        field = page.locator("#sourceText")
        tools = page.locator("#pasteCloze")

        def mark(word, button="mark"):
            field.evaluate("""(el, w) => {
                const i = el.value.lastIndexOf(w);
                el.setSelectionRange(i, i + w.length);
            }""", word)
            tools.locator("[data-" + button + "]").click()

        front = '"{{c1::France}} has capital {{c2::Paris::city}}.\nParis is on the ""Seine""."'
        csv = 'Front,Back\n' + front + ',Extra'
        field.fill(csv)
        for selection in ['"Seine', '.",Extra', '."']:
            mark(selection)
            self.assertEqual(field.input_value(), csv)
            self.assertIn("单元格", tools.inner_text())
        for header, sep in [("", "\t"), ("Front\tBack\n", "\t"), ("问：导入？答：可以\n", "\t"),
                            ("1. 首都？\n答案：北京\n题目\t答案\n", "\t"),
                            (',\nFront,Back\n', ","), ('"\n",""\n"题面","答案"\n', ","),
                            ('"题面","答案"\n', ",")]:
            with self.subTest(header=header):
                text = header + front + sep + "Extra\nBerlin" + sep + "Details"
                field.fill(text)
                mark("Paris")
                self.assertIn("\n{{c2::Paris}} is", field.input_value())
                mark("Seine", "same")
                self.assertIn('""{{c2::Seine}}""', field.input_value())
                tools.locator("[data-undo]").click()
                mark("Seine")
                self.assertIn('""{{c3::Seine}}""', field.input_value())
                mark("Berlin")
                self.assertIn("\n{{c1::Berlin}}", field.input_value())
        page.locator("#generateBtn").click()
        page.locator("#openEditor").click()
        page.locator("#tryNote").click()
        page.locator("#nextReview").click()
        page.locator("#reviewTitle").filter(has_text="c2").wait_for()
        self.assertEqual(page.locator("#reviewQuestion").inner_text(),
                         'France has capital [city].\n[...] is on the "Seine".')

    def test_paste_cloze_selection_guards_invalid_ranges_and_reuses_repeated_answers(self):
        page = self.page
        page.locator("#pasteSummary").click()
        field = page.locator("#sourceText")
        tools = page.locator("#pasteCloze")
        text = "前{{c5::甲::提示}}后\n乙和乙"
        field.fill(text)
        for word, button, message in [("", "mark", "选中"), ("提示", "mark", "嵌套"),
                                      ("后\n乙", "mark", "同一行"), ("乙", "same", "本行")]:
            field.evaluate("""(el, w) => {
                const i = el.value.indexOf(w);
                el.setSelectionRange(i, i + w.length);
            }""", word)
            tools.locator("[data-" + button + "]").click()
            self.assertIn(message, tools.inner_text())
            self.assertEqual(field.input_value(), text)
        tools.locator("[data-mark]").click()
        field.evaluate("el => el.setSelectionRange(el.value.length - 1, el.value.length)")
        tools.locator("[data-mark]").click()
        self.assertEqual(field.input_value(), "前{{c5::甲::提示}}后\n{{c1::乙}}和{{c1::乙}}")
        page.locator("#clearText").click()
        self.assertTrue(tools.locator("[data-undo]").is_hidden())
        self.assertTrue(page.locator("#generateBtn").is_disabled())

    def test_selected_cloze_reuses_normalized_words_and_refuses_ambiguous_numbers(self):
        page = self.page
        page.locator("#pasteSummary").click()
        field = page.locator("#sourceText")
        tools = page.locator("#pasteCloze")
        for prefix, word, number in [
                ("{{c3::Paris::city}} or ", "PARIS", 3),
                ("{{c7::P\u200baRis}} or ", "ＰＡＲ\u2060ＩＳ", 7),
                ("{{c2::New York}} or ", "New\u00ad York", 2),
                ("{{c4::Par\u200fis}} or ", "ＰＡ\u200eＲＩＳ", 4),
                ("{{c6::New York}} or ", "New \u2066Yo\u061crk\u2069", 6),
                ("{{c2::👩‍💻}} and ", "👩💻", 1),
                ("{{c2::Café}} or ", "CAFE\u0301", 2),
                ("{{c2::Café}} or ", "CAFE\u200b\u0301", 2),
                ("{{c1::A}} versus ", "a", 2),
                ("{{c7::15km}} or ", "１５\u00a0km", 7),
                ("{{c6::−35}} or ", "－３５", 6),
                ("{{c4::－5 ℃}} or ", "−5°C", 4),
                ("{{c4::－5 ℃}} or ", "5°C", 1),
                ("{{c4::－5 ℃}} or ", "−5 ° C", 4),
                ("{{c6::13µm}} or ", "13 μm", 6),
                ("{{c6::13μm}} or ", "13 mm", 1),
                ("{{c1::−5℉}} {{c4::-5 °F}} or ", "−5 °F", None),
                ("{{c4::150 MW}} or ", "150mW", 1),
                ("{{c3::36 km/h}} or ", "36km/h", 3),
                ("{{c3::36 km/h}} or ", "36km ／ h", 3),
                ("{{c5::12 m/ s²}} or ", "12m /s ²", 5),
                ("{{c5::12 m/ s}} or ", "12m /s ²", 1),
                ("{{c1::20kg}} {{c4::20 kg}} and ", "20kg", None),
                ("{{c1::Paris}} {{c4::PARIS}} and ", "paris", None)]:
            field.fill(prefix + word)
            field.evaluate("(t,w) => t.setSelectionRange(t.value.length-w.length, t.value.length)", word)
            tools.locator("[data-mark]").click()
            if not number:
                self.assertEqual(field.input_value(), prefix + word)
                self.assertIn("多个编号", tools.inner_text())
                tools.locator("[data-same]").click()
                number = 4
            self.assertEqual(field.input_value(), prefix + "{{c" + str(number) + "::" + word + "}}")
            tools.locator("[data-undo]").click()
            self.assertEqual(field.input_value(), prefix + word)

        field.fill("不要挖空\u200b\u2060")
        field.evaluate("t => t.setSelectionRange(t.value.length - 2, t.value.length)")
        tools.locator("[data-mark]").click()
        self.assertIn("请先", tools.inner_text())
        self.assertEqual(field.input_value(), "不要挖空\u200b\u2060")
        field.fill("不要挖空\u061c")
        field.evaluate("t => t.setSelectionRange(t.value.length - 1, t.value.length)")
        tools.locator("[data-mark]").click()
        self.assertIn("请先", tools.inner_text())
        self.assertEqual(field.input_value(), "不要挖空\u061c")

    def test_clear_and_restore_pasted_materials_keep_one_local_text_undo(self):
        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 525})
        field, undo, mode = loc("#sourceText"), loc("#undoPaste"), loc("#pasteFormat")
        loc("#pasteSummary").click()
        original = "问：行星？答：蓝色"
        field.fill(original)
        field.evaluate("e => e.setSelectionRange(2, 4, 'backward')")
        loc("#clearText").click()
        self.assertTrue(loc("#generateBtn").is_disabled())
        self.assertEqual(undo.inner_text(), "撤销清空")
        field.press("Control+z")
        self.assertEqual(field.input_value(), original)
        selection = "e => [e.selectionStart, e.selectionEnd, e.selectionDirection]"
        self.assertEqual(field.evaluate(selection), [2, 4, "backward"])
        self.assertTrue(undo.is_hidden())

        loc("#generateBtn").click()
        loc("#openEditor").click()
        loc("#noteBack").fill("蓝绿")
        loc("#saveNotes").click()
        loc("#editor").wait_for(state="hidden")
        loc("#pasteSummary").click()
        replacement = 'question,answer\n"apple,red",fruit\nplanet,blue'
        mode.select_option("csv")
        field.fill(replacement)
        loc("#restoreMaterials").click()
        self.assertIn("找回替换前文本", loc("#pasteSummary").inner_text())
        self.assertNotIn("fruit", loc("#pasteSummary").inner_text())
        self.assertEqual((field.input_value(), mode.input_value()), (original, "auto"))
        loc("#pasteSummary").click()
        undo.click()
        self.assertEqual((field.input_value(), mode.input_value()), (replacement, "csv"))
        self.assertTrue(loc("#restoreMaterials").is_visible())
        self.assertTrue(undo.is_hidden())
        self.assertEqual(page.evaluate("localStorage.length + sessionStorage.length"), 0)
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)
        loc("#clearText").click()
        field.fill("新输入")
        self.assertTrue(undo.is_hidden())
        loc("#clearText").click()
        mode.select_option("text")
        self.assertTrue(undo.is_hidden())

    def test_large_multiline_input_replaces_only_selection_and_can_be_undone_once(self):
        page = self.page
        page.locator("#pasteSummary").click()
        field = page.locator("#sourceText")
        undo = page.locator("#undoPaste")
        field.fill("🍁前中后")
        field.evaluate("el => el.setSelectionRange(3, 4)")
        rows = "问：重复？答：合并\n" * 500
        page.keyboard.insert_text(rows)
        self.assertEqual(field.input_value(), "🍁前" + rows + "后")
        self.assertTrue(undo.is_visible())
        field.press("Control+z")
        self.assertEqual(field.input_value(), "🍁前中后")
        self.assertEqual(field.evaluate("el => [el.selectionStart, el.selectionEnd]"), [3, 4])
        self.assertTrue(undo.is_hidden())
        page.keyboard.insert_text("短内容\n")
        self.assertTrue(undo.is_hidden())
        page.locator("#clearText").click()

        # 模拟浏览器粘贴事件，不访问本机剪贴板。换行统一后再计算撤销范围。
        def paste(separator="\r\n"):
            return field.evaluate("""(el, data) => {
                const event = new InputEvent('beforeinput', {
                    data, inputType: 'insertFromPaste', bubbles: true, cancelable: true
                });
                return !el.dispatchEvent(event);
            }""", rows.replace("\n", separator))

        self.assertTrue(paste("\u2028"))
        self.assertEqual(field.input_value(), rows.replace("\n", "\u2028"))
        undo.click()
        self.assertTrue(paste())
        self.assertEqual(field.input_value(), rows)
        undo.click()
        self.assertEqual(field.input_value(), "")
        self.assertTrue(page.locator("#generateBtn").is_disabled())
        self.assertTrue(paste())
        page.locator("#generateBtn").click()
        page.locator("#result").wait_for()
        self.assertEqual(page.locator("#statNotes").inner_text(), "1")
        self.assertIn("499", page.locator("#batchSummary").inner_text())

    def test_unusual_line_breaks_keep_paste_locations_and_cloze_numbers_in_sync(self):
        page = self.page
        page.locator("#pasteSummary").click()
        field = page.locator("#sourceText")
        tools = page.locator("#pasteCloze")
        field.fill("{{c1::春}}末\u2028夏初")
        field.evaluate("t => t.setSelectionRange(t.value.indexOf('末'), t.value.length)")
        tools.locator("[data-mark]").click()
        self.assertIn("同一行", tools.inner_text())
        field.evaluate("t => t.setSelectionRange(t.value.indexOf('夏'), t.value.length)")
        tools.locator("[data-mark]").click()
        self.assertEqual(field.input_value(), "{{c1::春}}末\u2028{{c1::夏初}}")
        selection = "t => t.value.slice(t.selectionStart, t.selectionEnd)"
        for text, line, expected, success in [
                ("问：🌏？答：甲\f{{c0::隐}}\n问：末？答：乙", 2, "{{c0::隐}}", True),
                ("问：🌏？答：甲\u2028{{c0::隐}}", 2, "{{c0::隐}}", True),
                ("题面\t答案\n首题\t第一项\u2028第二项\n错误行", 3, "错误行", True),
                ('题面,答案\n首题,一\f二\n坏行,"未闭合', 3, '坏行,"未闭合', False)]:
            field.fill(text)
            with page.expect_response("**/upload"):
                page.locator("#generateBtn").press("Enter")
            if success:
                page.locator("#result").wait_for()
                if not page.locator("#inputIssues").evaluate("e => e.open"):
                    page.locator("#issuesSummary").click()
            area = page.locator("#issuesDetails" if success else "#error")
            area.get_by_role("button", name=f"查看粘贴原文第 {line} 行").click()
            self.assertEqual(field.evaluate(selection), expected)
            self.assertEqual(field.input_value(), text)

    def test_broken_number_in_paste_can_be_located_and_corrected_without_losing_the_other_rows(self):
        page, loc = self.page, self.page.locator
        loc("#pasteSummary").click()
        field = loc("#sourceText")
        broken = "问：读数？答：3\x077 kΩ"
        field.fill("问：城市？答：台北\n" + broken)
        loc("#generateBtn").click()
        loc("#error").get_by_role("button", name="查看粘贴原文第 2 行").click()
        self.assertEqual(field.evaluate("e => e.value.slice(e.selectionStart,e.selectionEnd)"), broken)
        page.keyboard.insert_text(broken.replace("\x07", "."))
        with page.expect_response("**/upload") as result:
            loc("#generateBtn").click()
        self.assertEqual(result.value.json()["stats"]["notes_generated"], 2)
        loc("#openEditor").click()
        loc("#editor").wait_for()
        self.assertEqual(loc("#noteBack").input_value(), "台北")
        loc("#nextNote").click()
        self.assertEqual(loc("#noteBack").input_value(), "3.7 kΩ")

    def test_paste_issue_locations_select_the_original_line_and_expire_after_changes(self):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 540})
        page.locator("#pasteSummary").click()
        field = page.locator("#sourceText")
        bad = "{{c0::隐藏答案}}"
        field.fill("\n" + bad)
        page.locator("#generateBtn").click()
        page.locator("#error").get_by_role("button", name="查看粘贴原文第 2 行").click()
        selection = "t => t.value.slice(t.selectionStart, t.selectionEnd)"
        self.assertEqual(field.evaluate(selection), bad)
        self.assertTrue(field.evaluate("t => document.activeElement === t"))

        # 额外的文件也有问题行，不应给它生成粘贴区的定位按钮。
        page.locator("#fileInput").set_input_files({
            "name": "附加.txt", "mimeType": "text/plain", "buffer": bad.encode()})
        text = "问：🌍所在的星系？答：银河系\n" * 55 + bad + "\n问：末题？答：末答"
        field.fill(text)
        field.evaluate("t => t.scrollTop = 0")
        page.locator("#outputFormat").select_option("flashcards")
        page.locator("#generateBtn").click()
        page.locator("#openEditor").click()
        page.locator("#noteBack").fill("已修改")
        page.locator("#saveNotes").click()
        page.locator("#editor").wait_for(state="hidden")
        page.locator("#issuesSummary").click()
        issues = page.locator("#issuesDetails")
        self.assertNotIn("隐藏答案", issues.inner_text())
        self.assertFalse(page.locator("#pasteArea").evaluate("e => e.open"))
        jump = issues.get_by_role("button", name="查看粘贴原文第 56 行")
        self.assertEqual(issues.get_by_role("button", name=re.compile("查看粘贴原文")).count(), 1)
        jump.click()
        self.assertEqual(field.evaluate(selection), bad)
        self.assertLess(field.evaluate("t => t.scrollHeight - t.clientHeight - t.scrollTop"), 70)
        self.assertEqual(field.input_value(), text)
        page.keyboard.insert_text("{{c1::已更正}}")
        self.assertTrue(jump.is_hidden())
        self.assertTrue(page.locator("#materialChange").is_visible())
        page.locator("#restoreMaterials").click()
        self.assertTrue(jump.is_visible())
        self.assertEqual(field.input_value(), text)
        self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth"))

    def test_review_all_problem_lines_and_keep_navigating_after_single_line_fixes(self):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 540})
        page.locator("#pasteSummary").click()
        field = page.locator("#sourceText")
        panel = page.locator("#pasteReview")
        selection = "t => t.value.slice(t.selectionStart, t.selectionEnd)"
        bad = ["{{c0::秘密" + str(i) + "}}" for i in range(8)]
        field.fill("\n".join(bad))
        page.locator("#generateBtn").click()
        page.get_by_role("button", name="查看粘贴原文其余 3 行").click()
        self.assertEqual(field.evaluate(selection), bad[5])
        self.assertIn("第 6 行", panel.inner_text())
        self.assertIn("500", panel.inner_text())
        self.assertNotIn("秘密", panel.inner_text())
        page.keyboard.insert_text("问：新题目？答：更长的答案")
        self.assertIn("已修改", panel.inner_text())
        page.locator("#nextIssue").click()
        self.assertEqual(field.evaluate(selection), bad[6])
        page.locator("#prevIssue").click()
        self.assertIn("更长的答案", field.evaluate(selection))
        page.locator("#issueIndex").fill("8")
        page.locator("#issueIndex").press("Enter")
        self.assertEqual(field.evaluate(selection), bad[7])
        self.assertTrue(page.locator("#nextIssue").is_disabled())
        page.keyboard.press("Enter")
        self.assertTrue(panel.is_hidden())
        field.fill('题面\t答案\n"首题\n补充"\t尾答\n' + "\n".join("坏行" + str(i) for i in range(7)))
        page.locator("#generateBtn").click()
        page.locator("#issuesSummary").click()
        page.get_by_role("button", name="查看粘贴原文其余 2 行").click()
        self.assertEqual(field.evaluate(selection), "坏行5")
        self.assertIn("第 9 行", panel.inner_text())
        self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
        page.locator("#issueIndex").fill("1")
        page.locator("#goIssue").click()
        self.assertEqual(field.evaluate(selection), "坏行0")
        self.assertTrue(page.locator("#prevIssue").is_disabled())
        page.locator("#closeIssues").click()
        self.assertTrue(panel.is_hidden())

    def test_issue_download_includes_skipped_rows_with_or_without_valid_notes(self):
        page = self.page
        page.locator("#pasteSummary").click()
        invalid = "{{c0::保密答案}}\n" * 7
        for selector, suffix in [("#error", ""), ("#inputIssues", "问：完整？答：原始答案")]:
            page.locator("#sourceText").fill(invalid + suffix)
            page.locator("#generateBtn").click()
            if suffix:
                page.locator("#issuesSummary").click()
            box = page.locator(selector)
            with page.expect_download() as event:
                box.get_by_role("button", name="下载完整问题清单 (.txt)").click()
            self.assertNotIn("第 7 行", box.inner_text())
            file = self.root / "issues.txt"
            event.value.save_as(str(file))
            report = file.read_text(encoding="utf-8-sig")
            self.assertEqual(report.count("第 7 行"), 1)
            self.assertNotIn("答案}}", report)
            self.assertNotIn("保密", report)
            self.assertNotIn("原始答案", report)
        self.assertEqual(len(list((self.root / "output").iterdir())), 1)

    def test_pending_cloze_correction_cannot_race_with_draft_preview_or_export(self):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 520})
        original = "Paris in {{c1::Paris::Paris city}}"
        page.locator("#pasteSummary").click()
        page.locator("#sourceText").fill(original)
        page.locator("#generateBtn").click()
        page.locator("#openEditor").click()
        tools = page.locator("#noteCloze")
        pending = []
        for action, url in [("fill", "fill-repeats"), ("hints", "remove-hints")]:
            page.route("**/editor/" + url, lambda route: pending.append(route), times=1)
            with page.expect_request("**/editor/" + url):
                tools.locator(f"[data-{action}]").click()
            controls = ["#saveNotes", "#tryNote", "#exportDraft", "#importDraft"]
            self.assertTrue(all(page.locator(c).is_disabled() for c in controls))
            with page.expect_event("requestfailed", predicate=lambda req: req.url.endswith(url)):
                if action == "fill":
                    page.keyboard.press("Escape")
                else:
                    tools.locator("[data-stop]").click()
                pending[-1].fulfill(json={"success": True, "front": "迟到内容", "count": 1})
            self.assertTrue(page.locator("#editor").is_visible())
            self.assertEqual(page.locator("#noteFront").input_value(), original)
            self.assertTrue(all(page.locator(c).is_enabled() for c in controls))
        tools.locator("[data-fill]").click()
        tools.locator("[data-hints]").click()
        page.locator("#saveNotes").click()
        page.locator("#editor").wait_for(state="hidden")
        self.assertTrue(page.locator("#clozeFilter").is_hidden())
        page.get_by_label("从第 1 条笔记开始自测").click()
        page.locator("#reviewQuestion").filter(has_text="[...] in [...]").wait_for()
        page.locator("#closeReview").click()
        page.locator("#openEditor").click()
        self.assertEqual(page.locator("#noteFront").input_value(), "{{c1::Paris}} in {{c1::Paris}}")

    def test_phrase_spacing_reuses_one_ordinal_and_masks_repeats_in_both_plain_downloads(self):
        page = self.page
        loc = page.locator
        loc("#pasteSummary").click()
        source = loc("#sourceText")
        raw = "城市{{c4::New York::NEW\u00a0YORK}}又称 New  York，另写 NEW\u3000YORK"
        source.fill(raw)
        start = raw.index("New  York")
        source.evaluate("(el,n)=>el.setSelectionRange(n,n+9)", start)
        loc("#pasteCloze [data-mark]").click()
        marked = raw.replace("New  York", "{{c4::New  York}}")
        self.assertEqual(source.input_value(), marked)
        loc("#outputFormat").select_option("all")
        loc("#generateBtn").click()
        loc("#result").wait_for()
        self.assertEqual(loc("#statCards").inner_text(), "1")
        self.assertNotIn("york", loc("#result").inner_text().lower())
        for suffix in ("csv", "json"):
            with page.expect_download() as event:
                loc(f"#downloadButtons a[download$='.{suffix}']").click()
            path = event.value.path()
            if suffix == "csv":
                with path.open(encoding="utf-8-sig") as stream:
                    front = list(csv.reader(stream))[1][0]
            else:
                front = json.loads(path.read_text("utf8"))[0]["front"]
            self.assertEqual(front, "城市［…］又称 ［…］，另写 ［…］")
        loc("#openEditor").click()
        loc("#noteFront").wait_for()
        self.assertEqual(loc("#noteFront").input_value(), marked)
        loc("#noteCloze [data-hints]").click()
        loc("#noteCloze [data-hints]").wait_for(state="hidden")
        loc("#noteCloze [data-fill]").click()
        loc("#noteCloze").filter(has_text="补挖 1 处").wait_for()
        loc("#saveNotes").click()
        loc("#editor").wait_for(state="hidden")
        self.assertTrue(loc("#clozeFilter").is_hidden())
        self.assertEqual(loc("#statCards").inner_text(), "1")

    def test_spaced_signs_and_both_micro_prefixes_reuse_the_original_cloze_number(self):
        loc = self.page.locator
        loc("#pasteSummary").click()
        field = loc("#sourceText")
        raw = "读数{{c4::−15 μg/μL}}和－ １５µg / µL，记录{{c2::＋　３}}另记+3，重复- 15μg/µL"
        field.fill(raw)
        for word, number in (("－ １５µg / µL", 4), ("+3", 2)):
            start = raw.index(word)
            field.evaluate("(el,range) => el.setSelectionRange(...range)", [start, start + len(word)])
            loc("#pasteCloze [data-mark]").click()
            raw = raw.replace(word, "{{c" + str(number) + "::" + word + "}}")
            self.assertEqual(field.input_value(), raw)
        loc("#generateBtn").click()
        loc("#statCards").filter(has_text="2").wait_for()
        self.assertNotIn("15μg", loc("#previewCards").inner_text())
        loc("#openEditor").click()
        loc("#noteCloze [data-fill]").click()
        loc("#noteCloze").filter(has_text="补挖 1 处").wait_for()
        self.assertEqual(loc("#noteFront").input_value(), raw.replace("- 15μg/µL", "{{c4::- 15μg/µL}}"))

    def test_selecting_and_filling_tolerances_keeps_scale_sign_and_margin_in_the_editor(self):
        loc = self.page.locator
        loc("#pasteSummary").click()
        field = loc("#sourceText")
        raw = ("甲 {{c4::12 mV ±5%}}，乙 １２㎷±５％，丙 12 MV ±5%，"
               "重复 12mV± 5 %，对照 − 12mV±5%、12mV±15%")
        field.fill(raw)
        for word, number in (("１２㎷±５％", 4), ("12 MV ±5%", 1)):
            start = raw.index(word)
            field.evaluate("(el,range) => el.setSelectionRange(...range)", [start, start + len(word)])
            loc("#pasteCloze [data-mark]").click()
            raw = raw.replace(word, "{{c" + str(number) + "::" + word + "}}")
            self.assertEqual(field.input_value(), raw)
        loc("#generateBtn").click()
        loc("#result").wait_for()
        self.assertEqual(loc("#statCards").inner_text(), "2")
        preview = loc("#previewCards").inner_text()
        self.assertNotIn("12mV± 5 %", preview)
        self.assertIn("− 12mV±5%、12mV±15%", preview)
        loc("#openEditor").click()
        loc("#noteCloze [data-fill]").click()
        loc("#noteCloze").filter(has_text="补挖 1 处").wait_for()
        self.assertEqual(loc("#noteFront").input_value(), raw.replace("12mV± 5 %", "{{c4::12mV± 5 %}}"))
        loc("#saveNotes").click()
        loc("#editor").wait_for(state="hidden")
        self.assertEqual(loc("#statCards").inner_text(), "2")

    def test_model_code_selection_and_repeat_repair_preserve_case_digits_and_long_codes(self):
        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 590})
        loc("#pasteSummary").click()
        field = loc("#sourceText")
        raw = ("铭牌 {{c4::HX-30O}}，核对 HX‑30O、hx-30O、HX-300，"
               "复测 ＨＸ－３０Ｏ、HX–300，保留 HX-300/1、HX−300、HX-30o。")
        field.fill(raw)
        for word, number in (("HX‑30O", 4), ("hx-30O", 1), ("HX-300", 2)):
            start = raw.index(word)
            field.evaluate("(el, range) => el.setSelectionRange(...range)", [start, start + len(word)])
            loc("#pasteCloze [data-mark]").click()
            raw = raw[:start] + "{{c" + str(number) + "::" + word + "}}" + raw[start + len(word):]
            self.assertEqual(field.input_value(), raw)
        loc("#generateBtn").click()
        loc("#result").wait_for()
        self.assertEqual(loc("#statCards").inner_text(), "3")
        self.assertIn("复测 ［…］、［…］，保留 HX-300/1、HX−300、HX-30o", loc("#previewCards").inner_text())
        loc("#openEditor").click()
        loc("#noteCloze [data-fill]").click()
        loc("#noteCloze").filter(has_text="补挖 2 处").wait_for()
        original = raw.rstrip("。")
        expected = original.replace("复测 ＨＸ－３０Ｏ、HX–300", "复测 {{c4::ＨＸ－３０Ｏ}}、{{c2::HX–300}}")
        self.assertEqual(loc("#noteFront").input_value(), expected)
        loc("#noteCloze [data-undo]").click()
        self.assertEqual(loc("#noteFront").input_value(), original)
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_angle_and_compound_unit_selection_keeps_temperature_and_unit_case_separate(self):
        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 590})
        loc("#pasteSummary").click()
        field = loc("#sourceText")
        raw = ("倾角 {{c3::−30 °}}，读数 {{c7::12 N·m}}，磁通 {{c9::55 mWb}}，"
               "核对 -30°、12N ⋅ m、55 MWb、-30°C，复测 −30°、12 N∙m、55mWb，保留 −30° F。")
        field.fill(raw)
        for word, number in (("-30°", 3), ("12N ⋅ m", 7), ("55 MWb", 1), ("-30°C", 2)):
            start = raw.index(word)
            field.evaluate("(el, range) => el.setSelectionRange(...range)", [start, start + len(word)])
            loc("#pasteCloze [data-mark]").click()
            raw = raw[:start] + "{{c" + str(number) + "::" + word + "}}" + raw[start + len(word):]
            self.assertEqual(field.input_value(), raw)
        loc("#generateBtn").click()
        loc("#result").wait_for()
        self.assertEqual(loc("#statCards").inner_text(), "5")
        self.assertIn("复测 ［…］、［…］、［…］，保留 −30° F", loc("#previewCards").inner_text())
        loc("#openEditor").click()
        loc("#noteCloze [data-fill]").click()
        loc("#noteCloze").filter(has_text="补挖 3 处").wait_for()
        original = raw.rstrip("。")
        expected = original.replace("复测 −30°、12 N∙m、55mWb", "复测 {{c3::−30°}}、{{c7::12 N∙m}}、{{c9::55mWb}}")
        self.assertEqual(loc("#noteFront").input_value(), expected)
        loc("#noteCloze [data-undo]").click()
        self.assertEqual(loc("#noteFront").input_value(), original)
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_concentration_selection_and_editor_keep_case_sensitive_unit_prefixes(self):
        loc = self.page.locator
        loc("#pasteSummary").click()
        field = loc("#sourceText")
        raw = "样本{{c4::15 mg/L}}和15mg / L，另一组15 Mg/L，重复15mg／L"
        field.fill(raw)
        for word, number in (("15mg / L", 4), ("15 Mg/L", 1)):
            start = raw.index(word)
            field.evaluate("(el,range) => el.setSelectionRange(...range)", [start, start + len(word)])
            loc("#pasteCloze [data-mark]").click()
            raw = raw.replace(word, "{{c" + str(number) + "::" + word + "}}")
            self.assertEqual(field.input_value(), raw)
        loc("#generateBtn").click()
        loc("#statCards").filter(has_text="2").wait_for()
        self.assertNotIn("15mg", loc("#previewCards").inner_text())
        loc("#openEditor").click()
        loc("#noteCloze [data-fill]").click()
        loc("#noteCloze").filter(has_text="补挖 1 处").wait_for()
        self.assertEqual(loc("#noteFront").input_value(), raw.replace("15mg／L", "{{c4::15mg／L}}"))

    def test_unit_only_selections_reuse_the_matching_scale_and_editor_leaves_other_units(self):
        loc = self.page.locator
        loc("#pasteSummary").click()
        field = loc("#sourceText")
        raw = "功率 3 {{c3::MW}}，比较 4 mW、5 ＭＷ，另有 6MW,7mW,8MW·h 和 9 W"
        field.fill(raw)
        for word, number in (("mW", 1), ("ＭＷ", 3)):
            start = raw.index(word)
            field.evaluate("(el, range) => el.setSelectionRange(...range)", [start, start + len(word)])
            loc("#pasteCloze [data-mark]").click()
            raw = raw.replace(word, "{{c" + str(number) + "::" + word + "}}", 1)
            self.assertEqual(field.input_value(), raw)
        loc("#generateBtn").click()
        loc("#result").wait_for()
        self.assertEqual(loc("#statCards").inner_text(), "2")
        loc("#openEditor").click()
        loc("#noteCloze [data-fill]").click()
        loc("#noteCloze").filter(has_text="补挖 2 处").wait_for()
        self.assertEqual(loc("#noteFront").input_value(), raw.replace("6MW,7mW", "6{{c3::MW}},7{{c1::mW}}"))

    def test_field_strength_keeps_scale_and_sign_in_selection_preview_and_fill(self):
        loc = self.page.locator
        loc("#pasteSummary").click()
        field = loc("#sourceText")
        raw = "场强 {{c4::12mV/m}}，参照 １２ ㎷ ／ m、12MV/m，重复 12 mV/ m，另有 −12mV/m、12mV/m²、12mV/m/s"
        field.fill(raw)
        for word, number in (("１２ ㎷ ／ m", 4), ("12MV/m", 1)):
            start = raw.index(word)
            field.evaluate("(el, range) => el.setSelectionRange(...range)", [start, start + len(word)])
            loc("#pasteCloze [data-mark]").click()
            raw = raw[:start] + "{{c" + str(number) + "::" + word + "}}" + raw[start + len(word):]
            self.assertEqual(field.input_value(), raw)
        loc("#generateBtn").click()
        loc("#result").wait_for()
        self.assertEqual(loc("#statCards").inner_text(), "2")
        self.assertNotIn("12 mV/ m", loc("#previewCards").inner_text())
        self.assertIn("−12mV/m、12mV/m²、12mV/m/s", loc("#previewCards").inner_text())
        loc("#openEditor").click()
        loc("#noteCloze [data-fill]").click()
        loc("#noteCloze").filter(has_text="补挖 1 处").wait_for()
        self.assertEqual(loc("#noteFront").input_value(), raw.replace("12 mV/ m", "{{c4::12 mV/ m}}"))
        loc("#noteCloze [data-undo]").click()
        self.assertEqual(loc("#noteFront").input_value(), raw)

    def test_charge_selection_masks_equivalent_values_without_changing_temperature_or_models(self):
        loc = self.page.locator
        loc("#pasteSummary").click()
        field = loc("#sourceText")
        tail = "10PC、10 C++、10°C、10nC/s、10 NC"
        raw = "电荷 {{c4::10 nC}}，复测 10nC，另测 10 pC，再次 １０ｎＣ，型号 " + tail
        field.fill(raw)
        for word, number in (("10nC", 4), ("10 pC", 1)):
            start = raw.index(word)
            field.evaluate("(el, range) => el.setSelectionRange(...range)", [start, start + len(word)])
            loc("#pasteCloze [data-mark]").click()
            raw = raw[:start] + "{{c" + str(number) + "::" + word + "}}" + raw[start + len(word):]
            self.assertEqual(field.input_value(), raw)
        loc("#generateBtn").click()
        loc("#result").wait_for()
        self.assertEqual(loc("#statCards").inner_text(), "2")
        self.assertNotIn("１０ｎＣ", loc("#previewCards").inner_text())
        self.assertIn(tail, loc("#previewCards").inner_text())
        loc("#openEditor").click()
        loc("#noteCloze [data-fill]").click()
        loc("#noteCloze").filter(has_text="补挖 1 处").wait_for()
        self.assertEqual(loc("#noteFront").input_value(), raw.replace("１０ｎＣ", "{{c4::１０ｎＣ}}"))
        loc("#noteCloze [data-undo]").click()
        self.assertEqual(loc("#noteFront").input_value(), raw)

    def test_compound_reading_selection_reuses_an_ordinal_only_for_the_full_tolerance(self):
        loc = self.page.locator
        loc("#pasteSummary").click()
        field = loc("#sourceText")
        compact = "-5.0x10^-3V/s±0.1V/s"
        other = "参照 -5.0x10^-3V/s±0.1V、-5.0x10^3V/s±0.1V/s"
        raw = "甲 {{c4::−5.0 × 10⁻³ V / s ±0.1 V/s}}，记录 " + compact + "，复测 " + compact + "，" + other
        field.fill(raw)
        start = raw.index(compact)
        field.evaluate("(el, range) => el.setSelectionRange(...range)", [start, start + len(compact)])
        loc("#pasteCloze [data-mark]").click()
        marked = "{{c4::" + compact + "}}"
        self.assertEqual(field.input_value(), raw.replace(compact, marked, 1))
        loc("#generateBtn").click()
        loc("#result").wait_for()
        self.assertEqual(loc("#statCards").inner_text(), "1")
        preview = loc("#previewCards").inner_text()
        self.assertNotIn(compact, preview)
        self.assertIn(other, preview)
        loc("#openEditor").click()
        loc("#noteCloze [data-fill]").click()
        loc("#noteCloze").filter(has_text="补挖 1 处").wait_for()
        self.assertEqual(loc("#noteFront").input_value(), raw.replace(compact, marked))
        loc("#noteCloze [data-undo]").click()
        self.assertEqual(loc("#noteFront").input_value(), raw.replace(compact, marked, 1))

    def test_scientific_selection_and_fill_keep_signed_values_and_unit_prefixes(self):
        loc = self.page.locator
        loc("#pasteSummary").click()
        field = loc("#sourceText")
        other = "−5.0 × 10⁻³ mV、5.0 × 10⁻³ mV/s、5.0 x 1003 mV"
        raw = "电压 {{c4::5.0 × 10⁻³ mV}}，参照 ５．０ x １０^-３㎷、5.0 × 10⁻³ MV，重复 5.0×10⁻³mV，另有 " + other
        field.fill(raw)
        for word, number in (("５．０ x １０^-３㎷", 4), ("5.0 × 10⁻³ MV", 1)):
            start = raw.index(word)
            field.evaluate("(el, range) => el.setSelectionRange(...range)", [start, start + len(word)])
            loc("#pasteCloze [data-mark]").click()
            raw = raw[:start] + "{{c" + str(number) + "::" + word + "}}" + raw[start + len(word):]
            self.assertEqual(field.input_value(), raw)
        loc("#generateBtn").click()
        loc("#result").wait_for()
        self.assertEqual(loc("#statCards").inner_text(), "2")
        self.assertNotIn("5.0×10⁻³mV", loc("#previewCards").inner_text())
        self.assertIn(other, loc("#previewCards").inner_text())
        loc("#openEditor").click()
        loc("#noteCloze [data-fill]").click()
        loc("#noteCloze").filter(has_text="补挖 1 处").wait_for()
        self.assertEqual(loc("#noteFront").input_value(), raw.replace("5.0×10⁻³mV", "{{c4::5.0×10⁻³mV}}"))
        loc("#noteCloze [data-undo]").click()
        self.assertEqual(loc("#noteFront").input_value(), raw)

    def test_grouped_readings_share_numbers_without_matching_shorter_values_or_different_units(self):
        loc = self.page.locator
        loc("#pasteSummary").click()
        field = loc("#sourceText")
        raw = "读数 {{c4::3000m}} 和 ３\u202f０００ m、3 000 M，计数 {{c2::12000}} 和 12 000，另有 3 000m、3 000 m/s"
        field.fill(raw)
        for word, number in (("３\u202f０００ m", 4), ("3 000 M", 1), ("12 000", 2)):
            start = raw.index(word)
            field.evaluate("(el, range) => el.setSelectionRange(...range)", [start, start + len(word)])
            loc("#pasteCloze [data-mark]").click()
            raw = raw[:start] + "{{c" + str(number) + "::" + word + "}}" + raw[start + len(word):]
            self.assertEqual(field.input_value(), raw)
        loc("#generateBtn").click()
        loc("#result").wait_for()
        self.assertEqual(loc("#statCards").inner_text(), "3")
        self.assertNotIn("3 000m", loc("#previewCards").inner_text())
        self.assertIn("3 000 m/s", loc("#previewCards").inner_text())
        loc("#openEditor").click()
        loc("#noteCloze [data-fill]").click()
        loc("#noteCloze").filter(has_text="补挖 1 处").wait_for()
        self.assertEqual(loc("#noteFront").input_value(), raw.replace("3 000m", "{{c4::3 000m}}"))
        loc("#noteCloze [data-undo]").click()
        self.assertEqual(loc("#noteFront").input_value(), raw)

    def test_fraction_selection_and_repair_do_not_turn_denominators_into_answers(self):
        loc = self.page.locator
        loc("#pasteSummary").click()
        field = loc("#sourceText")
        raw = "读数 {{c2::1/3 kg}} 和 １ ／ ３㎏，另有 3 kg、1⁄3kg、1/3 kg m⁻²、2 / 3 kg"
        field.fill(raw)
        for word, number in (("１ ／ ３㎏", 2), ("3 kg", 1)):
            start = raw.index(word, raw.index("和"))
            field.evaluate("(el, range) => el.setSelectionRange(...range)", [start, start + len(word)])
            loc("#pasteCloze [data-mark]").click()
            raw = raw[:start] + "{{c" + str(number) + "::" + word + "}}" + raw[start + len(word):]
            self.assertEqual(field.input_value(), raw)
        loc("#generateBtn").click()
        loc("#result").wait_for()
        self.assertEqual(loc("#statCards").inner_text(), "2")
        loc("#openEditor").click()
        loc("#noteCloze [data-fill]").click()
        loc("#noteCloze").filter(has_text="补挖 1 处").wait_for()
        self.assertEqual(loc("#noteFront").input_value(), raw.replace("1⁄3kg", "{{c2::1⁄3kg}}"))

    def test_printed_area_selection_shares_its_number_and_keeps_volume_separate_when_filling(self):
        loc = self.page.locator
        loc("#pasteSummary").click()
        field = loc("#sourceText")
        raw = "面积 {{c4::12 m²}}，对照 12㎡ 与 12㎥，另记 12ｍ²、12 m³、12㎧"
        field.fill(raw)
        for word, number in (("12㎡", 4), ("12㎥", 1)):
            start = raw.index(word)
            field.evaluate("(el, range) => el.setSelectionRange(...range)", [start, start + len(word)])
            loc("#pasteCloze [data-mark]").click()
            raw = raw.replace(word, "{{c" + str(number) + "::" + word + "}}", 1)
            self.assertEqual(field.input_value(), raw)
        loc("#generateBtn").click()
        loc("#result").wait_for()
        self.assertEqual(loc("#statCards").inner_text(), "2")
        loc("#openEditor").click()
        loc("#noteCloze [data-fill]").click()
        loc("#noteCloze").filter(has_text="补挖 2 处").wait_for()
        self.assertEqual(loc("#noteFront").input_value(), raw.replace("12ｍ²、12 m³", "{{c4::12ｍ²}}、{{c1::12 m³}}"))
        loc("#noteCloze [data-undo]").click()
        self.assertEqual(loc("#noteFront").input_value(), raw)

    def test_energy_unit_selection_and_repair_distinguish_case_and_keep_printed_dots(self):
        loc = self.page.locator
        loc("#pasteSummary").click()
        field = loc("#sourceText")
        raw = "电能 {{c3::MWh}}，另有 mWh 和 ＭＷ · ｈ，读数 3MW h、4mW⋅h、5MW。"
        field.fill(raw)
        for word, number in (("mWh", 1), ("ＭＷ · ｈ", 3)):
            start = raw.index(word)
            field.evaluate("(el, range) => el.setSelectionRange(...range)", [start, start + len(word)])
            loc("#pasteCloze [data-mark]").click()
            raw = raw.replace(word, "{{c" + str(number) + "::" + word + "}}", 1)
            self.assertEqual(field.input_value(), raw)
        loc("#generateBtn").click()
        loc("#result").wait_for()
        self.assertEqual(loc("#statCards").inner_text(), "2")
        loc("#openEditor").click()
        # 中文句号在提取时已作为分句边界，补挖只改动生成后的两处单位。
        loc("#noteFront").wait_for()
        extracted = raw.removesuffix("。")
        self.assertEqual(loc("#noteFront").input_value(), extracted)
        loc("#noteCloze [data-fill]").click()
        loc("#noteCloze").filter(has_text="补挖 2 处").wait_for()
        self.assertEqual(loc("#noteFront").input_value(), extracted.replace("3MW h、4mW⋅h", "3{{c3::MW h}}、4{{c1::mW⋅h}}"))

    def test_pasted_ligatures_and_word_punctuation_use_the_existing_cloze_number(self):
        loc = self.page.locator
        loc("#pasteSummary").click()
        field = loc("#sourceText")
        raw = "词语{{c3::office}} 同 oﬃce，{{c5::ﬁrst-class}} 同 FIRST‑CLASS，{{c8::don't}} 同 don’t。"
        field.fill(raw)
        for word, number in (("oﬃce", 3), ("FIRST‑CLASS", 5), ("don’t", 8)):
            start = raw.index(word)
            field.evaluate("(el, range) => el.setSelectionRange(...range)", [start, start + len(word)])
            loc("#pasteCloze [data-mark]").click()
            raw = raw.replace(word, "{{c" + str(number) + "::" + word + "}}")
            self.assertEqual(field.input_value(), raw)
        loc("#generateBtn").click()
        loc("#result").wait_for()
        self.assertEqual(loc("#statCards").inner_text(), "3")
        self.assertTrue(loc("#clozeFilter").is_hidden())

    def test_pasted_fullwidth_phrase_reuses_the_number_and_preserves_the_selected_spelling(self):
        page = self.page
        loc = page.locator
        loc("#pasteSummary").click()
        field = loc("#sourceText")
        raw = "首字母{{c5::A}}和ａ，城市{{c3::New York}}及ＮＥＷ　Ｙｏｒｋ，另写Ｎｅｗ York"
        field.fill(raw)
        for word, number in (("ＮＥＷ　Ｙｏｒｋ", 3), ("ａ", 1)):
            start = raw.index(word)
            field.evaluate("(el,range) => el.setSelectionRange(...range)", [start, start + len(word)])
            loc("#pasteCloze [data-mark]").click()
            raw = raw.replace(word, "{{c" + str(number) + "::" + word + "}}")
            self.assertEqual(field.input_value(), raw)
        loc("#generateBtn").click()
        loc("#result").wait_for()
        self.assertNotIn("Ｎｅｗ", loc("#result").inner_text())
        self.assertEqual(loc("#statCards").inner_text(), "3")
        loc("#openEditor").click()
        loc("#noteCloze [data-fill]").click()
        loc("#noteCloze").filter(has_text="补挖 1 处").wait_for()
        self.assertEqual(loc("#noteFront").input_value(), raw.replace("Ｎｅｗ York", "{{c3::Ｎｅｗ York}}"))

    def test_fill_cloze_repeats_is_undoable_and_late_results_cannot_edit_another_note(self):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 480})
        first = "巴黎又称{{c3::巴黎::城市}}，巴黎在法国"
        other = "柏林又称{{c2::柏林}}"
        page.locator("#pasteSummary").click()
        page.locator("#sourceText").fill(first + "\n" + other)
        page.locator("#generateBtn").click()
        page.locator("#openEditor").click()
        tools = page.locator("#noteCloze")
        fill = tools.locator("[data-fill]")
        front = page.locator("#noteFront")
        fill.click()
        tools.filter(has_text="补挖 2 处").wait_for()
        self.assertEqual(front.input_value(), "{{c3::巴黎}}又称{{c3::巴黎::城市}}，{{c3::巴黎}}在法国")
        self.assertTrue(page.locator("#editor").evaluate("e => e.scrollWidth <= e.clientWidth"))
        tools.locator("[data-undo]").click()
        self.assertEqual(front.input_value(), first)
        delayed = []
        page.route("**/editor/fill-repeats", lambda route: delayed.append(route), times=1)
        with page.expect_request("**/editor/fill-repeats"):
            fill.click()
        with page.expect_event("requestfailed", predicate=lambda req: req.url.endswith("/fill-repeats")):
            page.locator("#nextNote").click()
            delayed[0].fulfill(json={"success": True, "front": "迟到的题面", "count": 1})
        self.assertEqual(front.input_value(), other)
        self.assertTrue(tools.locator("[data-undo]").is_hidden())
        page.locator("#previousNote").click()
        fill.click()
        tools.filter(has_text="补挖 2 处").wait_for()
        page.locator("#tryNote").click()
        page.locator("#reviewQuestion").filter(has_text="[...]又称[城市]，[...]在法国").wait_for()
        page.locator("#closeReview").click()
        page.locator("#saveNotes").click()
        page.locator("#editor").wait_for(state="hidden")
        self.assertIn("1 条", page.locator("#clozeWarningCount").inner_text())
        self.assertEqual(page.locator("#statCards").inner_text(), "2")

    def test_remove_revealing_hints_is_undoable_and_keeps_other_clues_in_study(self):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 480})
        original = "France {{c2::Paris::city PARIS}} and {{c2::Claire::Paris, France}} / {{c4::Berlin::capital}}"
        page.locator("#pasteSummary").click()
        page.locator("#sourceText").fill(original)
        page.locator("#generateBtn").click()
        page.locator("#clozeWarningOnly").check()
        self.assertNotIn("Paris", page.locator("#result").inner_text())
        page.get_by_label("查看与编辑第 1 条笔记").click()
        tools = page.locator("#noteCloze")
        for undo in (True, False):
            tools.locator("[data-hints]").click()
            tools.filter(has_text="已移除泄题提示 2 处").wait_for()
            self.assertEqual(page.locator("#noteFront").input_value(),
                             "France {{c2::Paris}} and {{c2::Claire}} / {{c4::Berlin::capital}}")
            self.assertTrue(page.locator("#editor").evaluate("e => e.scrollWidth <= e.clientWidth"))
            if undo:
                tools.get_by_text("撤销移除提示").click()
                self.assertEqual(page.locator("#noteFront").input_value(), original)
        page.locator("#tryNote").click()
        page.locator("#reviewQuestion").filter(has_text="France [...] and [...] / Berlin").wait_for()
        page.locator("#closeReview").click()
        page.locator("#saveNotes").click()
        page.locator("#editor").wait_for(state="hidden")
        self.assertTrue(page.locator("#clozeFilter").is_hidden())
        self.assertEqual(page.locator("#statCards").inner_text(), "2")
        page.get_by_label("从第 1 条笔记开始自测").click()
        page.locator("#reviewQuestion").filter(has_text="France [...] and [...] / Berlin").wait_for()
        page.keyboard.press("ArrowRight")
        page.locator("#reviewQuestion").filter(has_text="France Paris and Claire / [capital]").wait_for()

    def test_cloze_warnings_filter_all_pages_and_clear_after_corrections(self):
        page = self.page
        page.locator("#pasteSummary").click()
        rows = ["问：前题？答：甲", "城市{{c1::巴黎}}和{{c3::巴黎}}", "保留{{c2::柏林}}和{{c2::柏林}}",
                "问：中间？答：乙", "问：后题？答：丙", "城市{{c2::东京::东京}}"]
        page.locator("#sourceText").fill("\n".join(rows))
        page.locator("#generateBtn").click()
        page.locator("#clozeWarningOnly").check()
        self.assertIn("2 条", page.locator("#clozeWarningCount").inner_text())
        self.assertEqual(page.locator(".preview-card").count(), 2)
        self.assertNotIn("巴黎", page.locator("#result").inner_text())
        self.assertNotIn("东京", page.locator("#result").inner_text())
        self.assertEqual(page.locator("#statCards").inner_text(), "7")
        page.get_by_label("查看与编辑第 2 条笔记").click()
        page.locator("#noteFront").fill("城市{{c1::巴黎}}和{{c3::伦敦}}")
        page.locator("#nextNote").click()
        self.assertEqual(page.locator("#noteIndex").input_value(), "6")
        page.locator("#noteFront").fill("城市{{c2::东京::日本首都}}")
        page.locator("#saveNotes").click()
        page.locator("#editor").wait_for(state="hidden")
        self.assertTrue(page.locator("#clozeFilter").is_hidden())
        self.assertEqual(page.locator(".preview-card").count(), 5)
        self.assertEqual(page.locator("#statCards").inner_text(), "7")

    def test_study_from_preview_steps_through_filtered_cards_without_opening_answers(self):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 480})
        page.locator("#pasteSummary").click()
        text = "问：首题？答：隐藏甲\n问：跳过？答：隐藏乙\n题目{{c1::春}}和{{c3::秋::提示}}"
        page.locator("#sourceText").fill(text)
        page.locator("#bidirectional").check()
        page.locator("#generateBtn").click()
        page.locator("#questionSearch").fill("题")
        requests = []
        page.on("request", lambda req: requests.append(req.url))
        start = page.get_by_label("从第 1 条笔记开始自测")
        start.press("Enter")
        question = page.locator("#reviewQuestion")
        answer = page.locator("#reviewAnswer")
        question.filter(has_text="首题？").wait_for()
        self.assertNotIn("隐藏", page.locator("#review").text_content())
        self.assertTrue(page.locator("#prevReview").is_disabled())
        page.locator("#showAnswer").click()
        answer.filter(has_text="隐藏甲").wait_for()
        self.assertEqual(page.evaluate("document.activeElement.id"), "showAnswer")
        page.keyboard.press("ArrowRight")
        question.filter(has_text="隐藏甲").wait_for()
        self.assertEqual(answer.text_content(), "")
        page.locator("#nextReview").click()
        page.locator("#reviewTitle").filter(has_text="填空 c1").wait_for()
        self.assertEqual(question.inner_text(), "题目[...]和秋")
        self.assertIn("第 3 条笔记 · 当前列表 2 / 2", page.locator("#reviewProgress").inner_text())
        page.locator("#nextReview").click()
        page.locator("#reviewTitle").filter(has_text="填空 c3").wait_for()
        self.assertEqual(question.inner_text(), "题目春和[提示]")
        self.assertTrue(page.locator("#nextReview").is_disabled())
        self.assertTrue(page.locator("#review").evaluate("e => e.scrollWidth <= e.clientWidth"))
        page.keyboard.press("ArrowLeft")
        page.locator("#prevReview").click()
        page.locator("#reviewTitle").filter(has_text="反向").wait_for()
        page.keyboard.press("Escape")
        page.locator("#review").wait_for(state="hidden")
        self.assertEqual(question.inner_text(), "")
        self.assertEqual(page.locator("#questionSearch").input_value(), "题")
        self.assertFalse(any(url.endswith("/editor") for url in requests))
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)
        self.assertEqual(len(list((self.root / "output").iterdir())), 1)

    def test_save_filtered_copy_respects_applied_edits_across_pages_without_replacing_the_full_batch(self):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 600})
        page.locator("#pasteSummary").click()
        text = "\n".join(f"问：练习{i}？答：答案{i}" for i in range(8))
        page.locator("#sourceText").fill(text + "\n问：旁题？答：其他")
        page.locator("#outputFormat").select_option("all")
        page.locator("#generateBtn").click()
        page.locator("#openEditor").click()
        page.locator("#editor").wait_for()
        page.locator("#includeNote").uncheck()
        page.locator("#nextNote").click()
        page.locator("#noteBack").fill("修订过的答案")
        page.locator("#saveNotes").click()
        page.locator("#editor").wait_for(state="hidden")
        original = page.locator("#downloadButtons a").evaluate_all("links => links.map(a => a.href)")
        search = page.locator("#questionSearch")
        save = page.locator("#saveSelection")
        search.fill("？")
        self.assertTrue(save.is_hidden())
        search.fill("练习")
        page.locator("#nextPage").click()
        save.click()
        with page.expect_download() as download:
            page.locator("#selectionDownloads a[download$='.json']").click()
        notes = json.loads(download.value.path().read_text(encoding="utf-8"))
        self.assertEqual([note["front"] for note in notes], [f"练习{i}？" for i in range(1, 8)])
        self.assertEqual(notes[0]["back"], "修订过的答案")
        self.assertNotIn("修订过的答案", page.locator("#preview").text_content())
        self.assertIn("7 条笔记", page.locator("#selectionStatus").inner_text())
        self.assertEqual(page.locator("#pageInfo").inner_text(), "第 2 / 2 页")
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)
        self.assertEqual(page.locator("#statNotes").inner_text(), "8")
        self.assertEqual(page.locator("#downloadButtons a").evaluate_all("links => links.map(a => a.href)"), original)
        page.locator("#clearFilter").click()
        self.assertEqual(page.locator("#selectionDownloads a").count(), 0)
        page.get_by_label("查看与编辑第 2 条笔记").click()
        self.assertEqual(page.locator("#noteBack").input_value(), "修订过的答案")

    def test_changing_the_filter_cancels_an_outdated_selection_export(self):
        page = self.page
        page.locator("#pasteSummary").click()
        page.locator("#sourceText").fill("问：甲？答：一\n问：乙？答：二")
        page.locator("#generateBtn").click()
        page.locator("#questionSearch").fill("甲")
        pending = []
        page.route("**/upload", lambda route: pending.append(route), times=1)
        with page.expect_request("**/upload"):
            page.locator("#saveSelection").click()
        with page.expect_event("requestfailed", predicate=lambda req: req.url.endswith("/upload")):
            page.locator("#questionSearch").fill("乙")
            pending[0].fulfill(json={"success": True})
        self.assertEqual(page.locator("#selectionStatus").text_content(), "")
        self.assertEqual(page.locator("#saveSelection").inner_text(), "另存筛选结果")

    def test_replacing_reference_cancels_old_editor_and_keeps_applied_draft_on_failure(self):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 530})
        loc = page.locator
        loc("#pasteSummary").click()
        loc("#sourceText").fill("问：第一题？答：原答\n问：第二题？答：另外")
        loc("#generateBtn").click()
        loc("#result").wait_for()
        loc("#previousLabel").click()
        delayed = []
        page.route("**/editor", lambda route: delayed.append(route), times=1)
        with page.expect_request("**/editor"):
            loc("#openEditor").click()
        ref = {"name": "上次.txt", "mimeType": "text/plain", "buffer": "问：第一题？答：原答".encode()}
        with page.expect_event("requestfailed", predicate=lambda req: req.url.endswith("/editor")):
            loc("#previousFiles").set_input_files(ref)
            delayed.pop().fulfill(json={"success": True})
        self.assertTrue(loc("#editor").is_hidden())
        self.assertTrue(loc("#backupApplied").is_hidden())
        page.get_by_label("查看与编辑第 1 条笔记").click()
        self.assertEqual(page.evaluate("document.activeElement.id"), "generateBtn")
        loc("#generateBtn").click()
        loc("#previousSummary").filter(has_text="与旧版匹配 1 条").wait_for()
        loc("#openEditor").click()
        loc("#noteBack").fill("手工校正")
        loc("#nextNote").click()
        loc("#includeNote").uncheck()
        loc("#saveNotes").click()
        loc("#editor").wait_for(state="hidden")
        old = loc("#downloadButtons a").get_attribute("href")
        loc("#clearPrevious").click()
        loc("#previousFiles").set_input_files(dict(ref, name="坏包.apkg", buffer=b"not a package"))
        loc("#generateBtn").click()
        loc("#error").wait_for()
        loc("#openEditor").click()
        self.assertTrue(loc("#editor").is_hidden())
        self.assertTrue(loc("#comparisonNotice").is_visible())
        self.assertEqual(loc("#downloadButtons a").get_attribute("href"), old)
        with page.expect_download() as event:
            loc("#backupApplied").click()
        entries = json.loads(event.value.path().read_bytes())["entries"]
        self.assertEqual([(row["index"], row["include"]) for row in entries], [(0, True), (1, False)])
        self.assertEqual(entries[0]["back"], "手工校正")
        self.assertNotIn("手工校正", loc("#comparisonNotice").inner_text())
        loc("#clearPrevious").click()
        loc("#previousFiles").set_input_files(ref)
        loc("#generateBtn").click()
        loc("#comparisonNotice").wait_for(state="hidden")
        self.assertEqual(loc("#statNotes").inner_text(), "1")
        page.get_by_label("查看与编辑第 1 条笔记").click()
        loc("#noteBack").wait_for()
        self.assertEqual(loc("#noteBack").input_value(), "手工校正")
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_undo_against_same_package_renews_only_reverted_note_and_survives_filtered_export(self):
        from core.package_index import PackageIndex

        page = self.page
        loc = page.locator
        loc("#pasteSummary").click()
        loc("#sourceText").fill("问：第一题？答：原答\n问：另一题？答：保留")

        def export(button):
            with page.expect_response("**/upload") as response:
                loc(button).click()
            self.assertTrue(response.value.ok)
            loc("#editor").wait_for(state="hidden")
            data = response.value.json()
            return PackageIndex(self.root / "output" / data["files"]["apkg"])

        original = export("#generateBtn")
        loc("#previousLabel").click()
        loc("#useLastPackage").click()
        loc("#previousNames").filter(has_text=".apkg").wait_for()
        self.assertEqual(export("#generateBtn").note_versions, original.note_versions)
        first, other = [row[0] for row in original.entries]
        loc("#openEditor").click()
        loc("#noteBack").fill("中间版")
        update = export("#saveNotes")
        self.assertNotEqual(update.note_versions[first], original.note_versions[first])
        loc("#openEditor").click()
        loc("#resetNote").click()
        restored = export("#saveNotes")
        self.assertEqual(restored.note_versions[first], [original.note_versions[first][0], restored.modified])
        self.assertGreater(restored.modified, update.modified)
        self.assertEqual(restored.note_versions[other], original.note_versions[other])
        loc("#questionSearch").fill("第一题")
        selected = export("#saveSelection")
        self.assertEqual(selected.note_versions, {first: restored.note_versions[first]})
        self.assertEqual(export("#generateBtn").note_versions, restored.note_versions)

    def test_edit_again_after_matching_a_manually_renamed_package_in_the_same_tab(self):
        from zipfile import ZipFile
        from core.package_index import INDEX_FILE
        page = self.page
        loc = page.locator
        loc("#pasteSummary").click()
        loc("#sourceText").fill("问：原题？答：原始\n问：不要打包？答：私有")
        loc("#generateBtn").click()
        loc("#result").wait_for()

        def save(selector):
            with page.expect_response("**/upload") as response:
                loc(selector).click()
            self.assertTrue(response.value.ok)
            loc("#editor").wait_for(state="hidden")
            return response.value.json()

        def edit(answer):
            loc("#openEditor").click()
            loc("#noteFront").fill("改名后？")
            loc("#noteBack").fill(answer)
            return save("#saveNotes")

        def ids(selector):
            with page.expect_download() as event:
                loc(selector).click()
            with ZipFile(event.value.path()) as archive:
                return [row[0] for row in json.loads(archive.read(INDEX_FILE))["notes"]]

        edit("第一次")
        first = ids("#downloadButtons a")
        loc("#previousLabel").click()
        loc("#useLastPackage").click()
        loc("#previousNames").filter(has_text=".apkg").wait_for()
        self.assertEqual(save("#generateBtn")["stats"]["previous_matches"], 2)
        for answer in ("第二次", "第三次"):
            data = edit(answer)
            self.assertEqual(data["stats"]["matched_changes"], 1)
            self.assertTrue(data["preview"][0]["previous_changed"])
            self.assertNotIn(answer, str(data))
            self.assertEqual(ids("#downloadButtons a"), first)
            loc("#checkBtn").click()
            loc("#checkResult").filter(has_text="匹配旧版 2 条").wait_for()
            self.assertEqual(save("#generateBtn")["stats"]["matched_changes"], 1)
        loc("#questionSearch").fill("改名")
        filtered = save("#saveSelection")
        self.assertEqual(filtered["stats"]["matched_changes"], 1)
        self.assertEqual(ids("#selectionDownloads a"), first[:1])
        loc("#openEditor").click()
        loc("#includeNote").uncheck()
        with page.expect_request("**/upload") as request:
            excluded = save("#saveNotes")
        self.assertNotIn(b"matched_edits", request.value.post_data_buffer)
        self.assertEqual(excluded["stats"]["notes_generated"], 1)
        self.assertEqual(ids("#downloadButtons a"), first[1:])
        loc("#openEditor").click()
        loc("#includeNote").check()
        self.assertEqual(save("#saveNotes")["stats"]["matched_changes"], 1)
        self.assertEqual(ids("#downloadButtons a"), first)
        loc("#clearPrevious").click()
        with page.expect_request("**/upload") as request:
            result = save("#generateBtn")
        self.assertNotIn(b"matched_edits", request.value.post_data_buffer)
        self.assertNotIn("previous_matches", result["stats"])

    def test_renamed_source_can_be_reviewed_and_left_out_of_changes_only_downloads(self):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 560})
        loc = page.locator
        old, current, package = (self.root / name for name in ("旧.tsv", "新.tsv", "旧.apkg"))
        old.write_text("planet\tsecret\nriver\twater", encoding="utf8")
        current.write_text("planet\tsecret\nriver\tflow\napple\tfruit", encoding="utf8")
        loc("#fileInput").set_input_files(old)
        loc("#generateBtn").click()
        with page.expect_download() as event:
            loc("#downloadButtons a").click()
        event.value.save_as(package)
        page.reload()
        loc("#fileInput").set_input_files(current)
        loc("#previousLabel").click()
        loc("#previousFiles").set_input_files(package)
        loc("#updateAnswers").check()
        loc("#checkBtn").click()
        warning = "1 条旧笔记题答相同，但来源或标签有变化"
        loc("#checkResult").filter(has_text=warning).wait_for()
        loc("#generateBtn").click()
        loc("#previousSummary").filter(has_text=warning).wait_for()
        match = loc("#previousMatchFilter")
        match.select_option(label="仅来源或标签变化（1 条）")
        self.assertEqual(loc(".preview-card-front").all_text_contents(), ["planet"])
        self.assertNotIn("secret", loc("#result").inner_text())
        loc("#saveSelection").click()
        loc("#selectionStatus").filter(has_text=warning).wait_for()
        match.select_option("changes")
        self.assertEqual(loc(".preview-card-front").all_text_contents(), ["river", "apple"])
        loc("#saveSelection").click()
        loc("#selectionStatus").filter(has_text="已另存 2 条").wait_for()
        self.assertNotIn(warning, loc("#selectionStatus").inner_text())
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_source_conflicts_are_filterable_before_import_and_clear_after_draft_restore(self):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 520})
        loc = page.locator
        draft, package = self.root / "手改.json", self.root / "上次.apkg"

        def paste():
            loc("#pasteSummary").click()
            loc("#sourceText").fill("问：第一题？答：原答\n问：普通题？答：不变")

        paste()
        loc("#checkBtn").click()
        loc("#editBeforeExport").click()
        loc("#noteBack").fill("手改答案")
        loc("#saveNotes").click()
        for link, path in (("#backupApplied", draft), ("#downloadButtons a", package)):
            with page.expect_download() as event:
                loc(link).click()
            event.value.save_as(path)
        page.reload()
        paste()
        loc("#previousLabel").click()
        loc("#previousFiles").set_input_files(package)
        loc("#checkBtn").click()
        loc("#checkResult").filter(has_text="1 条可能重复新增").wait_for()
        loc("#editBeforeExport").click()
        loc("#materialScope").select_option(label="原稿需核对旧改动（1 条）")
        self.assertIn("可能重复新增", loc("#oldAnswerSource").inner_text())
        self.assertTrue(loc("#separateAnswerBlock").is_hidden())
        loc("#cancelEdit").click()
        loc("#updateAnswers").check()
        loc("#generateBtn").click()
        loc("#sourceConflicts").filter(has_text="1 条可能覆盖旧答案").wait_for()
        self.assertNotIn("手改答案", loc("#result").inner_text())
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)
        loc("#previousMatchFilter").select_option(label="需核对旧改动（1 条）")
        self.assertIn("第一题", loc("#previewCards").inner_text())
        self.assertNotIn("普通题", loc("#previewCards").inner_text())
        loc("#saveSelection").click()
        loc("#selectionStatus").filter(has_text="1 条可能覆盖旧答案").wait_for()
        dialogs, downloads = [], []
        page.on("download", lambda d: downloads.append(d.suggested_filename))
        for link in ("#downloadButtons a", "#selectionDownloads a"):
            page.once("dialog", lambda d: (dialogs.append(d.message), d.dismiss()))
            loc(link).click()
        self.assertEqual(len(dialogs), 2)
        self.assertTrue(all("1 条可能覆盖旧答案" in s and "手改答案" not in s for s in dialogs))
        self.assertEqual(downloads, [])
        loc("#openEditor").click()
        loc("#materialScope").select_option(label="原稿需核对旧改动（1 条）")
        self.assertIn("可能覆盖旧答案", loc("#oldAnswerSource").inner_text())
        self.assertNotIn("手改答案", loc("#oldAnswerBlock").inner_text())
        self.assertTrue(loc("#separateAnswerBlock").is_visible())
        loc("#draftTools summary").click()
        loc("#draftFile").set_input_files(draft)
        loc("#draftStatus").filter(has_text="已恢复 1 条").wait_for()
        loc("#saveNotes").click()
        loc("#editor").wait_for(state="hidden")
        self.assertTrue(loc("#sourceConflicts").is_hidden())
        self.assertEqual(loc("#previousMatchFilter").input_value(), "conflicts")
        self.assertEqual(loc("#previewCards article").count(), 0)
        self.assertTrue(loc("#saveSelection").is_hidden())
        with page.expect_download():
            loc("#downloadButtons a").click()
        self.assertEqual(len(downloads), 1)

    def test_revise_restored_draft_before_saving_and_keep_the_verified_identity(self):
        from zipfile import ZipFile
        from core.package_index import INDEX_FILE
        page = self.page
        loc = page.locator
        draft, package = self.root / "草稿.json", self.root / "第一次.apkg"

        def start(previous=False):
            loc("#pasteSummary").click()
            loc("#sourceText").fill("问：原题？答：原始")
            if previous:
                loc("#previousLabel").click()
                loc("#previousFiles").set_input_files(package)
            loc("#generateBtn").click()
            loc("#openEditor").click()
            loc("#draftTools summary").click()

        def save(path=None):
            with page.expect_response("**/upload") as response:
                loc("#saveNotes").click()
            loc("#editor").wait_for(state="hidden")
            with page.expect_download() as event:
                loc("#downloadButtons a").click()
            if path:
                event.value.save_as(path)
            with ZipFile(event.value.path()) as archive:
                return response.value.json()["stats"], json.loads(archive.read(INDEX_FILE))["notes"][0][0]

        start()
        loc("#noteFront").fill("改名后？")
        loc("#noteBack").fill("第一次")
        with page.expect_download() as event:
            loc("#exportDraft").click()
        event.value.save_as(draft)
        _, guid = save(package)
        page.reload()
        start(previous=True)
        loc("#draftFile").set_input_files(draft)
        loc("#draftStatus").filter(has_text="已恢复").wait_for()
        self.assertEqual(loc("#noteBack").input_value(), "第一次")
        self.assertIn("尚待核对", loc("#oldAnswerSource").inner_text())
        self.assertTrue(loc("#separateAnswerBlock").is_visible())
        loc("#noteBack").fill("第二次")
        stats, updated = save()
        self.assertEqual((stats["restored_matches"], stats["matched_changes"], updated), ([0], 1, guid))
        loc("#openEditor").click()
        loc("#oldAnswerSource").filter(has_text="完整匹配旧卡").wait_for()
        loc("#noteBack").fill("第三次")
        stats, updated = save()
        self.assertEqual((stats["matched_changes"], updated), (1, guid))
        self.assertNotIn("restored_matches", stats)

    def test_manual_edits_can_be_studied_and_saved_without_a_reference_then_reverted(self):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 480})
        page.locator("#pasteSummary").click()
        text = "\n".join([f"问：第{i}题？答：原答{i}" for i in range(1, 7)] + ["{{c2::甲}}和{{c5::乙}}与{{c8::丙}}"])
        page.locator("#sourceText").fill(text)
        page.locator("#bidirectional").check()
        page.locator("#generateBtn").click()
        page.locator("#openEditor").click()
        page.locator("#editor").wait_for()
        page.locator("#noteBack").fill("不再导出")
        page.locator("#includeNote").uncheck()
        page.locator("#nextNote").click()
        page.locator("#noteBack").fill("手改答案")
        page.locator("#noteIndex").fill("7")
        page.locator("#noteIndex").press("Tab")
        page.locator("#noteFront").fill("比较{{c2::甲}}和{{c5::乙}}与{{c8::丙}}")
        page.locator("#saveNotes").click()
        page.locator("#editor").wait_for(state="hidden")
        page.get_by_label("只看手动修改（2 条）").check()
        self.assertIn("2 条笔记 · 5 张 Anki 卡片", page.locator("#previewTitle").inner_text())
        self.assertEqual(page.locator(".preview-card-front").all_text_contents(), ["第2题？", "比较［…］和［…］与［…］"])
        self.assertNotIn("手改答案", page.locator("#preview").text_content())
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)
        with page.expect_response("**/upload") as result:
            page.locator("#saveSelection").click()
        self.assertEqual([row["index"] for row in result.value.json()["preview"]], [1, 6])
        page.get_by_label("从第 2 条笔记开始自测").click()
        page.locator("#reviewQuestion").filter(has_text="第2题").wait_for()
        page.locator("#nextReview").click()
        page.locator("#reviewQuestion").filter(has_text="手改答案").wait_for()
        page.locator("#nextReview").click()
        page.locator("#reviewTitle").filter(has_text="c2").wait_for()
        page.locator("#editReview").click()
        page.locator("#resetNote").click()
        page.locator("#saveNotes").click()
        page.locator("#editor").wait_for(state="hidden")
        self.assertTrue(page.get_by_label("只看手动修改（1 条）").is_checked())
        self.assertEqual(page.locator(".preview-card-front").all_text_contents(), ["第2题？"])
        self.assertEqual(page.locator("#selectionDownloads a").count(), 0)

    def test_marked_notes_follow_original_indices_across_study_edits_and_subset_downloads(self):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 480})
        page.locator("#pasteSummary").click()
        text = "\n".join([f"问：第{i}题？答：原答{i}" for i in range(1, 6)] + ["四季{{c2::春}}和{{c5::秋}}"])
        page.locator("#sourceText").fill(text)
        page.locator("#bidirectional").check()
        page.locator("#generateBtn").click()
        page.get_by_label("第 2 条笔记待复习", exact=True).check()
        page.get_by_label("从第 5 条笔记开始自测").click()
        for prompt in ["第5题", "原答5"]:
            page.locator("#reviewQuestion").filter(has_text=prompt).wait_for()
            page.locator("#nextReview").click()
        page.locator("#reviewTitle").filter(has_text="c2").wait_for()
        page.locator("#markReview").check()
        self.assertNotIn("春", page.locator("#review").inner_text())
        page.locator("#nextReview").click()
        page.locator("#reviewTitle").filter(has_text="c5").wait_for()
        self.assertTrue(page.locator("#markReview").is_checked())
        self.assertTrue(page.locator("#review").evaluate("d => d.scrollWidth <= d.clientWidth"))
        page.keyboard.press("Escape")
        self.assertIn("2 条", page.locator("#markedCount").inner_text())
        page.locator("#markedOnly").check()
        self.assertEqual(page.locator("#previewCards article").count(), 2)
        page.get_by_label("查看与编辑第 2 条笔记").click()
        page.locator("#noteBack").fill("修正版")
        page.locator("#noteIndex").fill("1")
        page.locator("#noteIndex").press("Tab")
        page.locator("#includeNote").uncheck()
        page.locator("#saveNotes").click()
        page.locator("#editor").wait_for(state="hidden")
        self.assertEqual(page.locator("#statNotes").inner_text(), "5")
        self.assertTrue(page.locator("#markedOnly").is_checked())
        with page.expect_response("**/upload") as response:
            page.locator("#saveSelection").click()
        result = response.value.json()
        self.assertEqual([row["index"] for row in result["preview"]], [1, 5])
        self.assertEqual(result["stats"]["cards_generated"], 4)
        page.locator("#selectionDownloads a").wait_for()
        page.get_by_label("从第 2 条笔记开始自测").click()
        page.locator("#reviewQuestion").filter(has_text="第2题").wait_for()
        self.assertTrue(page.locator("#markReview").is_checked())
        page.locator("#markReview").uncheck()
        page.locator("#nextReview").click()
        page.locator("#reviewQuestion").filter(has_text="修正版").wait_for()
        page.locator("#closeReview").click()
        self.assertEqual(page.locator("#previewCards article").count(), 1)
        self.assertEqual(page.locator("#selectionDownloads a").count(), 0)
        page.get_by_label("第 6 条笔记待复习", exact=True).uncheck()
        self.assertTrue(page.locator("#markedFilter").is_hidden())
        self.assertEqual(page.locator("#previewCards article").count(), 5)

    def test_combined_filters_never_offer_other_notes_after_last_match_disappears(self):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 570})
        for toggle, first, second in [
            ("markedOnly", "问：目标甲？答：一", "问：目标乙？答：二"),
            ("sameFrontOnly", "问：目标甲？答：一", "问：目标甲？答：二"),
            ("clozeWarningOnly", "目标{{c2::甲::甲}}", "问：目标乙？答：二"),
            ("revisionOnly", "问：目标甲？答：一", "问：目标乙？答：二"),
        ]:
            with self.subTest(toggle=toggle):
                page.reload()
                page.locator("#pasteSummary").click()
                page.locator("#sourceText").fill(first + "\n" + second + "\n问：目标丙？答：三\n问：其他？答：四")
                if toggle == "revisionOnly":
                    page.locator("#previousLabel").click()
                    page.locator("#previousFiles").set_input_files(
                        {"name": "旧.txt", "mimeType": "text/plain", "buffer": "问：目标甲？答：旧".encode()})
                    page.locator("#updateAnswers").check()
                page.locator("#generateBtn").click()
                page.locator("#questionSearch").fill("目标")
                if toggle == "markedOnly":
                    page.get_by_label("第 1 条笔记待复习", exact=True).check()
                condition = page.locator("#" + toggle)
                condition.check()
                page.locator("#batchEdit").click()
                page.locator("#editor").wait_for()
                page.locator("#includeNote").uncheck()
                page.locator("#saveNotes").click()
                page.locator("#editor").wait_for(state="hidden")
                self.assertTrue(condition.is_checked())
                self.assertEqual(page.locator(".preview-card").count(), 0)
                self.assertTrue(page.locator("#batchEdit").is_hidden())
                self.assertTrue(page.locator("#saveSelection").is_hidden())
                self.assertTrue(page.locator("#clearFilter").is_visible())
                page.locator("#questionSearch").clear()
                page.locator("#questionSearch").fill("目标")
                self.assertTrue(condition.is_checked())
                self.assertTrue(page.locator("#saveSelection").is_hidden())
                condition.uncheck()
                self.assertTrue(condition.is_hidden())
                with page.expect_response("**/upload") as response:
                    page.locator("#saveSelection").click()
                self.assertEqual([row["index"] for row in response.value.json()["preview"]], [1, 2])

    def test_preview_marks_survive_format_changes_but_never_follow_new_material(self):
        page = self.page
        page.locator("#pasteSummary").click()
        page.locator("#sourceText").fill("问：旧题？答：保密\n问：另一题？答：乙")
        page.locator("#outputFormat").select_option("quizlet")
        page.locator("#generateBtn").click()
        mark = page.get_by_label("第 1 条笔记待复习", exact=True)
        mark.check()
        page.locator("#outputFormat").select_option("all")
        page.locator("#generateBtn").click()
        page.get_by_label("从第 1 条笔记开始自测").wait_for()
        self.assertTrue(mark.is_checked())
        page.locator("#pasteSummary").click()
        page.locator("#sourceText").fill("问：新题？答：甲")
        page.locator("#generateBtn").click()
        page.locator("#previewCards").filter(has_text="新题").wait_for()
        self.assertFalse(mark.is_checked())
        self.assertTrue(page.locator("#markedFilter").is_hidden())

    def test_study_returns_to_visible_page_and_edits_original_filtered_note_after_exclusion(self):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 460})
        page.locator("#pasteSummary").click()
        text = "\n".join(f"问：旁题{i}？答：旁答{i}\n问：练习{i}？答：原答{i}" for i in range(1, 9))
        page.locator("#sourceText").fill(text)
        page.locator("#generateBtn").click()
        page.get_by_label("查看与编辑第 2 条笔记").click()
        page.locator("#editor").wait_for()
        page.locator("#includeNote").uncheck()
        page.locator("#saveNotes").click()
        page.locator("#editor").wait_for(state="hidden")
        self.assertEqual(page.locator("#statNotes").inner_text(), "15")
        page.locator("#questionSearch").fill("练习")
        page.get_by_label("从第 12 条笔记开始自测").click()
        question = page.locator("#reviewQuestion")
        question.filter(has_text="练习6？").wait_for()
        page.locator("#nextReview").click()
        question.filter(has_text="练习7？").wait_for()
        self.assertNotIn("原答7", page.locator("#review").text_content())
        page.keyboard.press("Escape")
        self.assertEqual(page.locator("#pageInfo").inner_text(), "第 2 / 2 页")
        self.assertEqual(page.evaluate("document.activeElement.getAttribute('aria-label')"), "从第 14 条笔记开始自测")
        page.keyboard.press("Enter")
        question.filter(has_text="练习7？").wait_for()
        page.locator("#editReview").click()
        page.locator("#editor").wait_for()
        self.assertEqual(page.locator("#reviewQuestion").text_content(), "")
        self.assertEqual(page.locator("#noteIndex").input_value(), "14")
        self.assertEqual(page.locator("#noteBack").input_value(), "原答7")
        page.locator("#previousNote").click()
        self.assertEqual(page.locator("#noteIndex").input_value(), "12")
        page.locator("#nextNote").click()
        page.locator("#noteBack").fill("修订后")
        page.locator("#saveNotes").click()
        page.locator("#editor").wait_for(state="hidden")
        page.get_by_label("从第 14 条笔记开始自测").click()
        question.filter(has_text="练习7？").wait_for()
        page.locator("#showAnswer").click()
        page.locator("#reviewAnswer").filter(has_text="修订后").wait_for()

    def test_study_tracks_replaced_downloads_and_is_only_offered_for_anki(self):
        page = self.page
        page.locator("#pasteSummary").click()
        page.locator("#sourceText").fill("问：排除？答：甲\n问：保留？答：乙")
        page.locator("#generateBtn").click()
        page.locator("#openEditor").click()
        page.locator("#editor").wait_for()
        page.locator("#includeNote").uncheck()
        page.locator("#nextNote").click()
        page.locator("#noteBack").fill("新答案")
        page.locator("#saveNotes").click()
        page.locator("#editor").wait_for(state="hidden")
        start = page.get_by_label("从第 2 条笔记开始自测")
        start.click()
        page.locator("#reviewQuestion").filter(has_text="保留？").wait_for()
        self.assertTrue(page.locator("#nextReview").is_disabled())
        page.locator("#showAnswer").click()
        page.locator("#reviewAnswer").filter(has_text="新答案").wait_for()
        page.locator("#closeReview").click()
        self.assertEqual(page.locator("#reviewAnswer").text_content(), "")
        page.locator("#outputFormat").select_option("flashcards")
        page.locator("#generateBtn").click()
        page.get_by_text("下载 Flashcards JSON").wait_for()
        self.assertTrue(start.is_hidden())

    def test_failed_study_retries_exact_side_and_hides_locally_without_reading_again(self):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 480})
        page.locator("#pasteSummary").click()
        page.locator("#sourceText").fill("问：首题？答：首答\n季节{{c2::春}}和{{c5::秋}} 答案：额外信息")
        page.locator("#generateBtn").click()
        requests = []
        page.on("request", lambda req: requests.append(req.post_data_json) if req.url.endswith("/study") else None)

        def fail_once():
            page.route("**/study", lambda route: route.fulfill(status=503, json={"error": "暂时无法读取"}), times=1)

        fail_once()
        page.get_by_label("从第 1 条笔记开始自测").click()
        retry = page.get_by_role("button", name="重试读题")
        retry.click()
        question = page.locator("#reviewQuestion")
        question.filter(has_text="首题？").wait_for()
        page.locator("#markReview").check()
        fail_once()
        page.locator("#nextReview").click()
        retry.wait_for()
        self.assertEqual(page.locator("#reviewProgress").text_content(), "")
        self.assertTrue(page.locator("#editReview").is_hidden())
        self.assertTrue(page.locator("#nextReview").is_disabled())
        retry.click()
        question.filter(has_text="季节[...]和秋").wait_for()
        self.assertNotIn("春", page.locator("#review").text_content())
        self.assertFalse(page.locator("#markReview").is_checked())
        self.assertEqual(requests[-1], requests[-2])
        self.assertFalse(requests[-1]["reveal"])
        page.locator("#nextReview").click()
        page.locator("#reviewTitle").filter(has_text="c5").wait_for()
        fail_once()
        page.locator("#showAnswer").click()
        page.get_by_role("button", name="重试翻面").wait_for()
        self.assertTrue(page.locator("#review").evaluate("d => d.scrollWidth <= d.clientWidth"))
        self.assertNotIn("额外信息", page.locator("#review").text_content())
        page.keyboard.press("Enter")
        answer = page.locator("#reviewAnswer")
        answer.filter(has_text="额外信息").wait_for()
        self.assertEqual(requests[-1], requests[-2])
        self.assertTrue(requests[-1]["reveal"])
        self.assertEqual(requests[-1]["position"], 1)
        total = len(requests)
        page.get_by_role("button", name="隐藏答案").click()
        self.assertEqual(answer.text_content(), "")
        self.assertEqual(question.inner_text(), "季节春和[...]")
        self.assertEqual(len(requests), total)
        fail_once()
        page.locator("#prevReview").click()
        retry.wait_for()
        page.keyboard.press("Escape")
        self.assertEqual(page.evaluate("document.activeElement.getAttribute('aria-label')"), "从第 2 条笔记开始自测")
        self.assertTrue(page.get_by_label("第 1 条笔记待复习", exact=True).is_checked())

    def test_cancel_study_aborts_delayed_answer_before_reopening(self):
        page = self.page
        page.locator("#pasteSummary").click()
        page.locator("#sourceText").fill("问：首题？答：首答\n问：尾题？答：尾答")
        page.locator("#generateBtn").click()
        page.get_by_label("从第 1 条笔记开始自测").click()
        page.locator("#reviewQuestion").filter(has_text="首题？").wait_for()
        pending = []
        page.route("**/study", lambda route: pending.append(route), times=1)
        page.locator("#showAnswer").click()
        page.locator("#showAnswer:disabled").wait_for()
        with page.expect_event("requestfailed", predicate=lambda req: req.url.endswith("/study")):
            page.keyboard.press("Escape")
            pending[0].fulfill(json={"success": True, "question": "首题？", "answer": "首答"})
        page.get_by_label("从第 2 条笔记开始自测").click()
        page.locator("#reviewQuestion").filter(has_text="尾题？").wait_for()
        self.assertNotIn("首答", page.locator("#review").text_content())
        self.assertTrue(page.locator("#reviewAnswer").is_hidden())
        page.route("**/study", lambda route: pending.append(route), times=1)
        page.locator("#prevReview").click()
        page.locator("#editReview:disabled").wait_for()
        with page.expect_event("requestfailed", predicate=lambda req: req.url.endswith("/study")):
            page.locator("#closeReview").click()
            pending[-1].fulfill(json={"success": True, "question": "首题？"})
        self.assertEqual(page.evaluate("document.activeElement.getAttribute('aria-label')"), "从第 2 条笔记开始自测")

    def test_cancel_initial_draft_review_keeps_edits_and_ignores_late_results(self):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 480})
        page.locator("#pasteSummary").click()
        page.locator("#sourceText").fill("问：原题？答：原答案")
        page.locator("#generateBtn").click()
        page.locator("#openEditor").click()
        page.locator("#noteBack").fill("手动修改")
        pending = []
        for escape in (True, False):
            page.route("**/review", lambda route: pending.append(route), times=1)
            with page.expect_request("**/review"):
                page.locator("#tryNote").click()
            self.assertTrue(page.locator("#review").is_visible())
            self.assertTrue(page.locator("#showAnswer").is_disabled())
            self.assertNotIn("手动修改", page.locator("#review").text_content())
            with page.expect_event("requestfailed", predicate=lambda req: req.url.endswith("/review")):
                if escape:
                    page.keyboard.press("Escape")
                else:
                    page.locator("#closeReview").click()
                pending[-1].fulfill(json={"success": True, "question": "迟到题面"})
            self.assertEqual(page.evaluate("document.activeElement.id"), "tryNote")
            self.assertTrue(page.locator("#noteBack").is_editable())
            self.assertEqual(page.locator("#noteBack").input_value(), "手动修改")
        page.locator("#noteFront").clear()
        page.locator("#tryNote").click()
        page.locator("#noteFront:focus[aria-invalid=true]").wait_for()
        page.locator("#noteFront").fill("新题？")
        page.locator("#tryNote").click()
        page.locator("#reviewQuestion").filter(has_text="新题？").wait_for()
        page.locator("#showAnswer").click()
        page.locator("#reviewAnswer").filter(has_text="手动修改").wait_for()
        self.assertNotIn("迟到题面", page.locator("#review").text_content())

    def test_second_edit_keeps_applied_cloze_numbers_without_a_previous_file(self):
        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 568})
        loc("#pasteSummary").click()
        loc("#sourceText").fill("原题 {{c2::甲}} 与 {{c5::乙}}")
        loc("#generateBtn").click()
        loc("#openEditor").click()
        loc("#noteFront").fill("大陆 {{c2::亚洲}} 和城市 {{c5::台北}}")
        loc("#saveNotes").click()
        loc("#editor").wait_for(state="hidden")
        link = loc("#downloadButtons a")
        previous = link.get_attribute("href")
        loc("#openEditor").click()
        requests = []
        page.on("request", lambda r: requests.append(r.url) if r.url.endswith(("/upload", "/review")) else None)
        for swapped in ("大陆 {{c5::亚洲}} 和城市 {{c2::台北}}", "城市 {{c2::台北::城市}}，洲名 {{c5::亚洲::洲名}}"):
            loc("#noteFront").fill(swapped)
            for button in ("#tryNote", "#saveNotes"):
                loc(button).click()
                loc("#editorError").filter(has_text="复习记录").wait_for()
                loc("#noteFront:focus[aria-invalid=true]").wait_for()
                self.assertEqual(loc("#noteFront").input_value(), swapped)
                self.assertEqual(link.get_attribute("href"), previous)
        self.assertEqual(requests, [])
        loc("#noteFront").fill("城市 {{c5::台北}}，位于 {{c2::亚洲::洲名}}")
        loc("#tryNote").click()
        loc("#reviewQuestion").filter(has_text="城市 台北，位于 [洲名]").wait_for()
        loc("#nextReview").click()
        loc("#reviewQuestion").filter(has_text="城市 [...]，位于 亚洲").wait_for()
        loc("#closeReview").click()
        loc("#saveNotes").click()
        loc("#editor").wait_for(state="hidden")
        self.assertNotEqual(link.get_attribute("href"), previous)
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_cloze_spacing_can_survive_an_edit_to_the_other_spelling_but_not_a_swap(self):
        page, loc = self.page, self.page.locator
        source = "甲 {{c2::台北}}，乙 {{c3::台\u200b北}}，丙 {{c5::New York}}，丁 {{c8::Long Beach}}"
        corrected = source.replace("台北", "新北")
        loc("#pasteSummary").click()
        loc("#sourceText").fill(source)
        loc("#generateBtn").click()
        loc("#openEditor").click()
        loc("#noteFront").wait_for()
        self.assertEqual(loc("#noteFront").input_value(), source)
        sent = []
        page.on("request", lambda req: sent.append(req) if req.url.endswith("/upload") else None)
        loc("#noteFront").fill(corrected.replace("New York", "Long  Beach").replace("Long Beach", "New\xa0York"))
        loc("#saveNotes").click()
        loc("#editorError").filter(has_text="复习记录").wait_for()
        self.assertFalse(sent)
        loc("#noteFront").fill(corrected)
        with page.expect_response("**/upload") as saved:
            loc("#saveNotes").click()
        self.assertTrue(saved.value.ok, saved.value.json())
        self.assertEqual(len(sent), 1)
        loc("#editor").wait_for(state="hidden")
        loc("#openEditor").click()
        loc("#noteFront").wait_for()
        self.assertEqual(loc("#noteFront").input_value(), corrected)

    def test_pasted_spacing_cannot_bypass_cloze_assignment_check_or_change_saved_notation(self):
        page, loc = self.page, self.page.locator
        loc("#pasteSummary").click()
        loc("#sourceText").fill("电阻 {{c2::4.7 kΩ}}，电阻 {{c5::47 kΩ}}")
        loc("#generateBtn").click()
        # 打开编辑器本身要 POST /editor。确认已读到原题，再监控互换答案后的全部请求。
        with page.expect_response("**/editor") as opened:
            loc("#openEditor").click()
        self.assertTrue(opened.value.ok)
        loc("#noteFront").wait_for()
        self.assertEqual(loc("#noteFront").input_value(), "电阻 {{c2::4.7 kΩ}}，电阻 {{c5::47 kΩ}}")
        posted = []
        polls = []

        def record(request):
            if request.method == "POST":
                (polls if request.url.endswith("/batch/progress") else posted).append(request)

        page.on("request", record)
        loc("#noteFront").fill("电阻 {{c2::47\u202fkΩ}}，电阻 {{c5::4.7\xa0kΩ}}")
        for action in ("#tryNote", "#saveNotes"):
            loc(action).click()
            loc("#editorError").filter(has_text="复习记录").wait_for()
        self.assertFalse(posted)
        self.assertFalse(polls)
        corrected = "电阻 {{c5::47\u202fkΩ}}，电阻 {{c2::4.7\xa0kΩ}}"
        loc("#noteFront").fill(corrected)
        # 慢保存会查询本批进度。挂起一次上传，核实查询不携带题目，也不会重发材料。
        pending = []
        page.route("**/upload", lambda route: route.continue_() if polls else pending.append(route))
        with page.expect_request("**/batch/progress"):
            loc("#saveNotes").click()
        for route in pending:
            route.continue_()
        loc("#editor").wait_for(state="hidden")
        self.assertEqual(len(posted), 1)
        self.assertTrue(posted[0].url.endswith("/upload"))
        self.assertTrue(polls)
        for request in polls:
            self.assertFalse(request.post_data_buffer)
            self.assertEqual(request.headers["x-anki-batch"], posted[0].headers["x-anki-batch"])
        loc("#openEditor").click()
        self.assertEqual(loc("#noteFront").input_value(), corrected)

    def test_cloze_swapped_readings_are_blocked_before_post_even_when_units_are_reformatted(self):
        page, loc = self.page, self.page.locator
        loc("#pasteSummary").click()
        loc("#sourceText").fill("甲 {{c2::5.0 × 10⁻³ mV}}，乙 {{c5::−18 ℃}}，丙 {{c9::3 000 m}}")
        loc("#generateBtn").click()
        loc("#openEditor").click()
        posted = []
        page.on("request", lambda r: posted.append(r.url) if r.url.endswith("/upload") else None)
        for front in ("甲 {{c2::-18°C}}，乙 {{c5::5.0x10^-3㎷}}，丙 {{c9::3000m}}",
                      "甲 {{c2::3000m}}，乙 {{c5::5.0x10^-3㎷}}，丙 {{c9::-18°C}}"):
            loc("#noteFront").fill(front)
            loc("#saveNotes").click()
            loc("#editorError").filter(has_text="复习记录").wait_for()
            self.assertEqual(posted, [])
        loc("#noteFront").fill("乙 {{c5::-18°C}}，甲 {{c2::5.0x10^-3㎷}}，丙 {{c9::3100m}}")
        loc("#saveNotes").click()
        loc("#editor").wait_for(state="hidden")
        self.assertEqual(len(posted), 1)
        self.assertIn("3 张卡", loc(".preview-card-type").inner_text())

    def test_charge_swaps_are_blocked_before_saving_even_with_rewritten_exponents(self):
        self.check_independent_clozes(
            "甲 {{c2::1.6 × 10⁻¹⁹ C}}，乙 {{c5::3.2 × 10⁻¹⁹ C}}，丙 {{c8::10 μC}}，丁 {{c9::6 mV}}。",
            "甲 {{c2::3.2x10^-19C}}，乙 {{c5::1.6x10^-19C}}，丙 {{c8::10µC}}，丁 {{c9::6mV}}。",
            "甲 {{c2::1.6x10^-19C}}，乙 {{c5::3.2x10^-19C}}，丙 {{c8::10µC}}，丁 {{c9::7mV}}。")

    def test_inductance_and_signal_swaps_are_blocked_before_saving_even_with_tight_units(self):
        self.check_independent_clozes("甲 {{c2::12 μH}}，乙 {{c5::24 μH}}，丙 {{c8::−3.5 dBm}}，丁 {{c9::6 mV}}。",
                                       "甲 {{c2::24μH}}，乙 {{c5::12µH}}，丙 {{c8::-3.5dBm}}，丁 {{c9::6mV}}。",
                                       "甲 {{c2::12µH}}，乙 {{c5::24μH}}，丙 {{c8::-3.5dBm}}，丁 {{c9::6mV}}。")

    def test_ambiguous_reading_spelling_preserves_independent_cloze_checks(self):
        repeated = "甲 {{c2::12 mV}}，乙 {{c3::12mV}}，"
        self.check_independent_clozes(repeated + "丙 {{c5::24 mV}}，丁 {{c8::36 mV}}。",
                                       repeated + "丙 {{c5::36mV}}，丁 {{c8::24mV}}。",
                                       repeated + "丙 {{c5::24mV}}，丁 {{c8::36mV}}。")

    def test_repeated_values_and_tolerance_spacing_do_not_hide_swapped_review_numbers(self):
        repeated = "甲 {{c2::12 mV ±5%}}，乙 {{c3::12mV±5%}}，"
        self.check_independent_clozes(repeated + "丙 {{c5::47 µF ±5 %}}，丁 {{c8::47 µF ±10%}}。",
                                       repeated + "丙 {{c5::47μF±10%}}，丁 {{c8::47μF±5%}}。",
                                       repeated + "丙 {{c5::47μF±5%}}，丁 {{c8::47μF±10%}}。")

    def test_ambiguous_layout_preserves_independent_cloze_checks(self):
        repeated = "甲 {{c2::北京}}，乙 {{c3::北\u200b京}}，"
        self.check_independent_clozes(repeated + "丙 {{c5::New York}}，丁 {{c8::São Paulo}}。",
                                       repeated + "丙 {{c5::São\u202fPaulo}}，丁 {{c8::New  York}}。",
                                       repeated + "丁 {{c8::São\u202fPaulo}}，丙 {{c5::New  York}}。")

    def check_independent_clozes(self, original, swapped, corrected):
        page, loc = self.page, self.page.locator
        loc("#pasteSummary").click()
        loc("#sourceText").fill(original)
        loc("#generateBtn").click()
        loc("#openEditor").click()
        loc("#noteFront").wait_for()
        self.assertEqual(loc("#noteFront").input_value(), original.removesuffix("。"))
        posted = []
        page.on("request", lambda r: posted.append(r.url) if r.url.endswith("/upload") else None)
        loc("#noteFront").fill(swapped)
        loc("#saveNotes").click()
        loc("#editorError").filter(has_text="复习记录").wait_for()
        self.assertEqual(posted, [])
        loc("#noteFront").fill(corrected)
        loc("#saveNotes").click()
        loc("#editor").wait_for(state="hidden")
        self.assertEqual(len(posted), 1)
        self.assertIn("4 张卡", loc(".preview-card-type").inner_text())

    def test_printed_model_code_swaps_stop_before_upload_and_allow_corrected_letters(self):
        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 568})
        loc("#pasteSummary").click()
        loc("#sourceText").fill("型号 {{c2::ＨＸ－３０Ｏ}} 与 {{c5::VX‑125}}、{{c6::DM–501}}")
        loc("#checkBtn").click()
        loc("#editBeforeExport").click()
        loc("#editor").wait_for()
        sent = []
        page.on("request", lambda r: sent.append(r.url) if r.url.endswith("/upload") else None)
        loc("#noteFront").fill("型号 {{c2::VX-125}} 与 {{c5::DM-501}}、{{c6::HX-30O}}")
        loc("#saveNotes").click()
        loc("#editorError").filter(has_text="复习记录").wait_for()
        self.assertEqual(sent, [])
        loc("#noteFront").fill("型号 {{c2::HX-300}} 与 {{c5::VX-125}}、{{c6::DM-501}}")
        loc("#saveNotes").click()
        loc("#editor").wait_for(state="hidden")
        self.assertEqual(len(sent), 1)
        self.assertNotIn("HX-300", loc("#result").inner_text())

    def test_compound_exponents_and_tolerances_stay_with_their_numbers_in_editor(self):
        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 590})
        before = "甲{{c2::−5.0 V/s ±0.1 V/s}}，乙{{c5::+3.1 × 10⁻³ N⋅m ±5%}}，丙{{c8::旧}}"
        after = "甲{{c2::+3.1x10^-3N·m±5%}}，乙{{c5::-5.0V/s±0.1V/s}}，丙{{c8::新}}"
        for changed in ("-5.0V/s±0.1V", "-5.0V/S±0.1V/S", "5.0V/s±0.1V/s", "-5.0V/s±0.1"):
            other = "甲{{c2::其他}}，乙{{c5::" + changed + "}}，丙{{c8::新}}"
            self.assertFalse(page.evaluate("([a,b]) => movedClozeAnswers(a,b)", [before, other]))
        loc("#pasteSummary").click()
        loc("#sourceText").fill(before)
        loc("#checkBtn").click()
        loc("#editBeforeExport").click()
        loc("#editor").wait_for()
        sent = []
        page.on("request", lambda r: sent.append(r.url) if r.url.endswith("/upload") else None)
        loc("#noteFront").fill(after)
        loc("#saveNotes").click()
        loc("#editorError").filter(has_text="复习记录").wait_for()
        self.assertEqual(sent, [])
        loc("#noteFront").fill("甲{{c2::-5.0V/s±0.1V/s}}，乙{{c5::+3.1x10^-3N·m±5%}}，丙{{c8::新}}")
        loc("#saveNotes").click()
        loc("#editor").wait_for(state="hidden")
        self.assertEqual(len(sent), 1)

    def test_negative_signs_and_printed_unit_symbols_do_not_hide_switched_clozes(self):
        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 590})
        before = "甲 {{c2::＋30 °}}，乙 {{c7::＋60 °}}，表 {{c8::Q3}}"
        after = "甲 {{c2::+60°}}，乙 {{c7::+30°}}，表 {{c8::Q4}}"
        self.assertTrue(page.evaluate("([a, b]) => movedClozeAnswers(a, b)", [before, after]))
        start = "甲 {{c2::−30 °}}，乙 {{c5::－60 °}}，丙 {{c6::24 N ⋅ m}}，丁 {{c9::5 mL／min}}"
        loc("#pasteSummary").click()
        loc("#sourceText").fill(start)
        loc("#checkBtn").click()
        loc("#editBeforeExport").click()
        loc("#editor").wait_for()
        saved = []
        page.on("request", lambda r: saved.append(r.url) if r.url.endswith("/upload") else None)
        for value in ("甲 {{c2::-60°}}，乙 {{c5::-30°}}，丙 {{c6::24N·m}}，丁 {{c9::5mL/min}}",
                      "甲 {{c2::-30°}}，乙 {{c5::5mL/min}}，丙 {{c6::-60°}}，丁 {{c9::24N·m}}"):
            loc("#noteFront").fill(value)
            loc("#saveNotes").click()
            loc("#editorError").filter(has_text="复习记录").wait_for()
            self.assertEqual(saved, [])
        loc("#noteFront").fill("甲 {{c2::-30°}}，乙 {{c5::-60°}}，丙 {{c6::24N·m}}，丁 {{c9::6mL/min}}")
        loc("#saveNotes").click()
        loc("#editor").wait_for(state="hidden")
        self.assertEqual(len(saved), 1)
        self.assertIn("4 张卡", loc(".preview-card-type").inner_text())
        self.assertNotIn("-60°", loc("#result").inner_text())

    def test_spacing_changes_do_not_hide_angle_and_compound_unit_swaps_in_the_editor(self):
        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 590})
        angles = "起点 {{c2::30 °}}，终点 {{c5::60 °}}"
        torque = "前 {{c7::24 N · m}}，后 {{c9::16 N·m}}"
        loc("#pasteSummary").click()
        loc("#sourceText").fill(angles + "，" + torque)
        loc("#checkBtn").click()
        loc("#editBeforeExport").click()
        loc("#editor").wait_for()
        posted = []
        page.on("request", lambda r: posted.append(r.url) if r.url.endswith("/upload") else None)
        for changed in ("起点 {{c2::60°}}，终点 {{c5::30°}}，" + torque,
                        angles + "，前 {{c7::16N·m}}，后 {{c9::24N·m}}"):
            loc("#noteFront").fill(changed)
            loc("#saveNotes").click()
            loc("#editorError").filter(has_text="复习记录").wait_for()
            self.assertEqual(loc("#noteFront").input_value(), changed)
            self.assertEqual(posted, [])
        loc("#noteFront").fill("终点 {{c5::60°}}，起点 {{c2::30°}}，前 {{c7::24N·m}}，后 {{c9::18N·m}}")
        loc("#saveNotes").click()
        loc("#editor").wait_for(state="hidden")
        self.assertEqual(len(posted), 1)
        self.assertIn("4 张卡", loc(".preview-card-type").inner_text())
        self.assertEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_printed_cloze_edits_do_not_transfer_grades_across_fullwidth_and_word_glyphs(self):
        page, loc = self.page, self.page.locator
        page.set_viewport_size({"width": 320, "height": 590})
        loc("#pasteSummary").click()
        loc("#sourceText").fill("甲 {{c2::Ｐａｒｉｓ}}，乙 {{c5::Ｂｅｒｌｉｎ}}，丙 {{c9::oﬃce}}，丁 {{c12::New‑York}}")
        loc("#generateBtn").click()
        loc("#openEditor").click()
        posted = []
        page.on("request", lambda r: posted.append(r.url) if r.url.endswith("/upload") else None)
        for change in ("甲 {{c2::Berlin}}，乙 {{c5::Paris}}，丙 {{c9::office}}，丁 {{c12::New-York}}",
                       "甲 {{c2::Paris}}，乙 {{c5::Berlin}}，丙 {{c9::New-York}}，丁 {{c12::office}}"):
            loc("#noteFront").fill(change)
            loc("#saveNotes").click()
            loc("#editorError").filter(has_text="复习记录").wait_for()
            self.assertEqual(loc("#noteFront").input_value(), change)
            self.assertEqual(posted, [])
        loc("#noteFront").fill("乙 {{c5::Berlin}}，甲 {{c2::Paris}}，丙 {{c9::office}}，丁 {{c12::New-York}}")
        loc("#saveNotes").click()
        loc("#editor").wait_for(state="hidden")
        self.assertEqual(len(posted), 1)
        self.assertIn("4 张卡", loc(".preview-card-type").inner_text())
        self.assertEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_cloze_rotation_checks_each_answer_before_first_save(self):
        page, loc = self.page, self.page.locator
        loc("#pasteSummary").click()
        loc("#sourceText").fill("甲 {{c2::一}}，乙 {{c5::二}}，丙 {{c9::三}}，仍是 {{c9::三}}")
        loc("#generateBtn").click()
        loc("#openEditor").click()
        loc("#noteFront").fill("乙 {{c2::二}}，丙 {{c5::三}}，甲 {{c9::一}}，仍是 {{c5::三}}")
        posted = []
        page.on("request", lambda r: posted.append(r.url) if r.url.endswith("/upload") else None)
        loc("#saveNotes").click()
        loc("#editorError").filter(has_text="复习记录").wait_for()
        self.assertEqual(posted, [])
        loc("#noteFront").fill("乙 {{c5::二}}，丙 {{c9::三}}，甲 {{c2::一}}，仍是 {{c9::三}}")
        loc("#saveNotes").click()
        loc("#editor").wait_for(state="hidden")
        self.assertEqual(len(posted), 1)
        self.assertIn("3 张卡", loc(".preview-card-type").inner_text())

    def test_try_note_shows_each_cloze_and_returns_to_the_unsaved_draft(self):
        page = self.page
        page.locator("#pasteSummary").click()
        page.locator("#sourceText").fill("{{c2::甲}}、{{c2::乙}}与{{c3::丙::提示}}")
        page.locator("#generateBtn").click()
        page.locator("#openEditor").click()
        page.locator("#noteBack").fill("新补充")
        page.locator("#tryNote").click()
        page.locator("#reviewQuestion").wait_for()
        self.assertTrue(page.locator("#editReview").is_hidden())
        self.assertEqual(page.locator("#reviewQuestion").inner_text(), "[...]、[...]与丙")
        self.assertNotIn("新补充", page.locator("#review").inner_text())
        page.locator("#showAnswer").click()
        page.locator("#reviewAnswer").wait_for()
        self.assertEqual(page.locator("#reviewAnswer").inner_text(), "甲、乙与丙\n新补充")
        page.locator("#nextReview").click()
        page.locator("#reviewTitle").filter(has_text="c3").wait_for()
        self.assertTrue(page.locator("#reviewAnswer").is_hidden())
        self.assertEqual(page.locator("#reviewQuestion").inner_text(), "甲、乙与[提示]")
        page.locator("#closeReview").click()
        self.assertEqual(page.locator("#noteBack").input_value(), "新补充")
        page.locator("#cancelEdit").click()
        self.assertEqual(len(list((self.root / "output").iterdir())), 1)
