"""从真实示例 PDF 验证网页上传、结果统计和下载文件。"""

import csv
import io
import json
import re
import runpy
import sqlite3
import sys
import unittest
from contextlib import closing
from html import unescape
from importlib.util import find_spec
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

    def upload(self, content=None, endpoint="/upload", **options):
        pdf = DEMO.read_bytes() if content is None else content
        data = {"file": (io.BytesIO(pdf), "示例.PDF"), "card_limit": "", **options}
        response = self.client.post(endpoint, data=data)
        self.assertFalse(any(self.uploads.glob("*")))
        return response

    def download(self, result, name):
        with self.client.get(result["download_urls"][name]) as response:
            self.assertEqual(response.status_code, 200)
            self.assertIn("attachment", response.headers["Content-Disposition"])
            return response.get_data()

    def test_blocked_upload_folder_allows_paste_but_never_skips_attached_materials(self):
        self.uploads.write_bytes(b"unrelated")
        pasted = {"text": "问：手写？答：私有"}
        for endpoint in ("/check", "/editor", "/upload"):
            for name in ("file", "previous_pdf"):
                body = dict(pasted, **{name: (io.BytesIO(b"Q: X? A: Y"), "missing.txt")})
                failed = self.client.post(endpoint, data=body)
                self.assertEqual(failed.status_code, 500)
                self.assertIn("web/uploads", failed.get_json()["error"])
                self.assertIn("旧版对照", failed.get_json()["error"])
                self.assertNotIn(str(self.root), failed.get_json()["error"])
                self.assertNotIn("私有", failed.get_json()["error"])
            self.assertFalse(any((self.root / "output").glob("*")))
            self.assertTrue(self.client.post(endpoint, data=pasted).get_json()["success"])
        self.assertEqual(self.uploads.read_bytes(), b"unrelated")
        with patch.dict(app.config, UPLOAD_FOLDER=self.root / "retry"):
            body = dict(pasted, file=(io.BytesIO(b"Q: X? A: Y"), "extra.txt"))
            result = self.client.post("/upload", data=body).get_json()
            self.assertEqual(result["stats"]["notes_generated"], 2)

    def test_failed_publication_leaves_previous_downloads_and_can_retry_without_losing_the_reference(self):
        fields = {"text": "问：核对？答：保密\n问：下一题？答：下次", "format": "all", "card_limit": 1}
        before = self.client.post("/upload", data=fields).get_json()
        saved = self.download(before, "apkg")
        prior = set((self.root / "output").iterdir())
        rename = Path.rename

        def fail_at_package(source, target):
            if target.suffix == ".apkg":
                raise PermissionError("private path")
            return rename(source, target)

        with patch.object(Path, "rename", fail_at_package):
            failed = self.client.post("/upload", data=fields)
        self.assertEqual(failed.status_code, 500)
        message = failed.get_json()["error"]
        self.assertIn("请勿导入", message)
        self.assertNotIn("private path", message)
        self.assertEqual(set((self.root / "output").iterdir()), prior)
        self.assertEqual(self.download(before, "apkg"), saved)
        retried = self.client.post("/upload", data=fields).get_json()
        self.assertEqual(retried["reference"]["count"], 1)
        self.assertEqual(len(set((self.root / "output").iterdir()) - prior), 4)
        self.assertTrue(self.download(retried, "apkg"))

    def test_result_digest_is_of_the_exact_returned_bytes_for_the_active_batch_only(self):
        import hashlib

        item = dict(text="问：河流？答：尼罗河")
        headers = {"X-Anki-Batch": "ab" * 16}
        for path in ("/editor", "/check", "/upload", "/editor/fill-repeats"):
            args = {"json": {"front": "河流{{c1::尼罗河}}，尼罗河"}} if path.endswith("repeats") else {"data": item}
            result = self.client.post(path, headers=headers, **args)
            self.assertEqual(result.status_code, 200)
            self.assertEqual(result.headers["X-Anki-Batch"], headers["X-Anki-Batch"])
            self.assertEqual(result.headers["X-Anki-Result-SHA256"], hashlib.sha256(result.data).hexdigest())
            self.assertTrue(result.cache_control.no_store)
        for response in (self.client.post("/editor", data=item),
                         self.client.post("/batch/progress", headers=headers),
                         self.client.post("/upload", headers=headers)):
            self.assertNotIn("X-Anki-Batch", response.headers)
            self.assertNotIn("X-Anki-Result-SHA256", response.headers)

    def test_progress_stop_during_export_removes_staged_files_and_only_affects_that_request(self):
        from core import AnkiExporter

        headers = {"X-Anki-Batch": "a" * 32}
        other = {"X-Anki-Batch": "b" * 32}
        original = AnkiExporter.export
        before = self.client.post("/upload", data={"text": "问：保留？答：原值"}).get_json()
        old_file = self.root / "output" / before["files"]["apkg"]
        old = old_file.read_bytes()

        def stage(exporter, *args, **kwargs):
            path = original(exporter, *args, **kwargs)
            self.assertTrue(Path(path).is_file())
            peer = app.test_client()
            info = peer.post("/batch/progress", headers=headers)
            self.assertTrue(info.cache_control.no_store)
            self.assertEqual(info.get_json()["stage"], "export")
            self.assertNotIn("保密", str(info.get_json()))
            self.assertEqual(peer.post("/batch/progress", headers=other).get_json(), {})
            self.assertFalse(peer.post("/batch/stop", headers=other).get_json()["stopped"])
            self.assertEqual(peer.post("/upload", headers=headers).status_code, 409)
            check = peer.post("/check", headers=other, data={"text": "问：同时处理？答：其他值"})
            self.assertEqual(check.status_code, 200)
            self.assertTrue(peer.post("/batch/stop", headers=headers).get_json()["stopped"])
            return path

        with patch.object(AnkiExporter, "export", stage):
            response = self.client.post("/upload", headers=headers, data={
                "text": "问：保密？答：不应写出\n问：另一题？答：超限", "format": "all", "card_limit": "1"})
        self.assertEqual(response.status_code, 409)
        self.assertIn("停止", response.get_json()["error"])
        self.assertEqual(list(old_file.parent.iterdir()), [old_file])
        self.assertEqual(old_file.read_bytes(), old)
        self.assertEqual(self.client.post("/batch/progress", headers=headers).get_json(), {})
        self.assertFalse(self.client.post("/batch/stop", headers=headers).get_json()["stopped"])
        self.assertEqual(self.client.post("/check", headers=headers).status_code, 400)
        self.assertEqual(self.client.post("/batch/progress", headers=headers).get_json(), {})

    def test_stop_in_large_export_stops_the_current_loop_and_skips_later_formats(self):
        import genanki
        from core.card_generator import AnkiCard

        headers = {"X-Anki-Batch": "f" * 32}
        peer = app.test_client()
        text = "\n".join(f"问：题目{i}？答：本机答案" for i in range(320))
        for fmt, owner, name in [("all", genanki.Deck, "add_note"), ("all", genanki.Note, "write_to_db"),
                                 ("all", AnkiCard, "plain_sides"), ("flashcards", AnkiCard, "plain_sides")]:
            with self.subTest(fmt=fmt, name=name):
                calls = 0
                original = getattr(owner, name)

                def stop(*args, **kwargs):
                    nonlocal calls
                    calls += 1
                    if calls == 27:
                        state = peer.post("/batch/progress", headers=headers).get_json()
                        self.assertEqual(state["stage"], "export")
                        self.assertNotIn("本机答案", str(state))
                        self.assertTrue(peer.post("/batch/stop", headers=headers).get_json()["stopped"])
                    return original(*args, **kwargs)

                with patch.object(owner, name, stop), patch("core.anki_exporter.publish_files") as publish:
                    result = self.client.post("/upload", headers=headers, data={"text": text, "format": fmt})
                    self.assertEqual(result.status_code, 409)
                    self.assertGreaterEqual(calls, 27)
                    self.assertLessEqual(calls, 100)
                    publish.assert_not_called()
                self.assertFalse(list((self.root / "output").iterdir()))
                self.assertEqual(peer.post("/batch/progress", headers=headers).get_json(), {})
        retry = self.client.post("/upload", headers=headers, data={"text": text, "format": "all"}).get_json()
        self.assertEqual(retry["stats"]["notes_generated"], 320)
        self.assertEqual(set(retry["files"]), {"apkg", "quizlet", "flashcards"})

    def assert_stops_in_second_block(self, owner, method, stage, offset, data):
        headers = {"X-Anki-Batch": "1" * 32}
        peer = app.test_client()
        original = getattr(owner, method)
        count = 0

        def observe(*args, **kwargs):
            nonlocal count
            count += 1
            if count == offset + 127:
                state = peer.post("/batch/progress", headers=headers).get_json()
                self.assertEqual((state["stage"], state["item"], state["items"]), (stage, 101, 350))
                self.assertNotIn("保密答案", str(state))
                self.assertTrue(peer.post("/batch/stop", headers=headers).get_json()["stopped"])
            return original(*args, **kwargs)

        with patch.object(owner, method, observe):
            result = self.client.post("/upload", headers=headers, data=data)
        self.assertEqual(result.status_code, 409)
        self.assertLessEqual(count, offset + 200)
        self.assertEqual(peer.post("/batch/progress", headers=headers).get_json(), {})

    def test_stop_while_filtering_a_batch_with_no_matching_cards(self):
        from core.card_generator import AnkiCardGenerator

        text = "\n".join(f"问：第{i}道？答：保密答案" for i in range(350))
        data = {"text": text, "card_types": "cloze"}
        for stage, offset in (("cards", 0), ("types", 350)):
            self.assert_stops_in_second_block(AnkiCardGenerator, "generate_from_keypoints", stage, offset, data)
            self.assertFalse(list((self.root / "output").glob("*")))
        mismatch = self.client.post("/upload", data=data)
        self.assertIn("请勾选问答卡", mismatch.get_json()["error"])
        retry = self.client.post("/upload", data={"text": text, "card_types": "qa"})
        self.assertEqual(retry.get_json()["stats"]["notes_generated"], 350)

    def test_stop_during_prompt_matching_or_recheck_preserves_old_package(self):
        from core import batch

        text = "\n".join(f"题{i}？\t保密答案" for i in range(350))
        raw = "\n".join("问·" + line for line in text.splitlines())
        data = self.client.post("/upload", data={"text": raw, "paste_format": "tsv"}).get_json()
        package = self.root / "output" / data["files"]["apkg"]
        original = package.read_bytes()
        for stage, offset in (("match", 0), ("verify", 350)):
            self.assert_stops_in_second_block(batch, "_repaired_prompt_match", stage, offset, {
                "text": text, "paste_format": "tsv", "edits": "{}", "repair_ocr_prompts": "1",
                "previous_pdf": (io.BytesIO(original), "上次.apkg")})
            self.assertFalse(any(self.uploads.iterdir()))
            self.assertEqual(list(package.parent.iterdir()), [package])
            self.assertEqual(package.read_bytes(), original)

    def test_stop_between_pages_after_the_pdf_text_has_already_been_read(self):
        from core import pdf_parser
        from test_pdf_recovery import QA, synthetic_pdf

        peer = app.test_client()
        headers = {"X-Anki-Batch": "9" * 32}
        pdf = synthetic_pdf([QA] * 6)
        original = pdf_parser.numbered_entries
        for previous in (False, True):
            for stage in ("extract", "supplement"):
                visits = []

                def observe(text, *args, **kwargs):
                    state = peer.post("/batch/progress", headers=headers).get_json()
                    if state.get("stage") == stage:
                        visits.append(state["page"])
                        self.assertEqual(state["through"], 5)
                        self.assertEqual(state.get("previous", False), previous)
                        self.assertNotIn("Rome", str(state))
                        if state["page"] == 3:
                            self.assertTrue(peer.post("/batch/stop", headers=headers).get_json()["stopped"])
                    yield from original(text, *args, **kwargs)

                file = (io.BytesIO(pdf), "练习.pdf")
                body = ({"text": "问：新题？答：新答", "previous_pdf": file, "previous_pages": "2-3,5"}
                        if previous else {"file": file, "pages": "2-3,5"})
                with patch.object(pdf_parser, "numbered_entries", observe):
                    response = self.client.post("/upload", headers=headers, data=body)
                self.assertEqual(response.status_code, 409)
                self.assertEqual(visits, [2, 3])
                self.assertEqual(peer.post("/batch/progress", headers=headers).get_json(), {})
                self.assertFalse(any(self.uploads.iterdir()))
                self.assertFalse((self.root / "output").exists())

    def test_previous_pdf_reports_the_correct_page_and_can_stop_before_matching(self):
        from pdfplumber.page import Page

        headers = {"X-Anki-Batch": "c" * 32}
        reads = []
        def read(page):
            reads.append(page.page_number)
            if page.page_number == 2:
                peer = app.test_client()
                state = peer.post("/batch/progress", headers=headers).get_json()
                self.assertEqual(state, {"stage": "page", "file": 1, "files": 1, "page": 2,
                                         "through": 3, "previous": True})
                self.assertTrue(peer.post("/batch/stop", headers=headers).get_json()["stopped"])
            return "问：练习？答：原内容"

        with patch.object(Page, "extract_text", read):
            response = self.client.post("/check", headers=headers, data={
                "text": "问：练习？答：新内容", "previous_pdf": (io.BytesIO(DEMO.read_bytes()), "旧.pdf"),
                "previous_pages": "3"})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(reads, [1, 2])
        self.assertFalse(any(self.uploads.iterdir()))
        self.assertFalse((self.root / "output").exists())

    def test_direct_web_start_is_local_without_debugger_or_reloader(self):
        script = Path(__file__).resolve().parents[1] / "web" / "app.py"
        with patch.object(sys, "path", sys.path.copy()), patch("flask.Flask.run") as run, patch("builtins.print"):
            runpy.run_path(str(script), run_name="__main__")
        run.assert_called_once_with(host="127.0.0.1", port=5000, debug=False, use_reloader=False)

    def test_check_counts_after_matching_edits_and_exclusions_without_answers_or_outputs(self):
        def fields():
            return {"text": "问：保留？答：新答案\n问：剔除？答：不显示\n填空{{c2::保密}}{{c2::另一个}}与{{c7::第三个}}",
                    "format": "all", "bidirectional": "true", "full_preview": "1",
                    "previous_pdf": (io.BytesIO("问：保留？答：旧值".encode()), "旧版.txt"),
                    "update_answers": "true", "edits": json.dumps({"1": None})}

        with patch("web.app.export_cards") as export:
            result = self.client.post("/check", data=fields())
            self.assertTrue(result.cache_control.no_store)
            self.assertEqual(result.status_code, 200)
            data = result.get_json()
            self.assertEqual(set(data), {"success", "issue_report", "stats"})
            for word in ("保留？", "保密", "新答案", "旧值", "不显示"):
                self.assertNotIn(word, str(data))
            self.assertFalse(any((self.root / "output").glob("*")))
            self.assertFalse(any(self.uploads.glob("*")))
            export.assert_not_called()
        stats = data["stats"]
        self.assertEqual((stats["notes_generated"], stats["cards_generated"]), (2, 4))
        self.assertEqual((stats["answers_revised"], stats["previous_matches"]), (1, 1))
        self.assertEqual(stats["files"][0]["excluded_notes"], 1)
        exported = self.client.post("/upload", data=fields()).get_json()["stats"]
        self.assertEqual({k: stats[k] for k in exported}, exported)

    def test_check_for_plain_formats_or_invalid_edits_never_exports(self):
        body = {"text": "有{{c1::甲}}和{{c2::乙}}\n问：另题？答：保密", "format": "quizlet", "card_limit": "1"}
        data = self.client.post("/check", data=body).get_json()
        self.assertEqual(data["stats"]["notes_generated"], 1)
        self.assertNotIn("cards_generated", data["stats"])
        self.assertEqual(data["stats"]["files"][0]["limited_notes"], 1)
        error = self.client.post("/check", data=dict(body, edits='{"0":null}'))
        self.assertEqual(error.status_code, 400)
        self.assertFalse(any((self.root / "output").glob("*")))

    def test_study_uses_the_exported_package_order_and_only_discloses_one_side(self):
        result = self.client.post("/upload", data={
            "file": [(io.BytesIO(text.encode()), "同名.txt") for text in (
                "问：排除？答：不可见", "问：原题？答：原答")],
            "text": "{{c2::甲::提示}}与{{c2::乙}}、{{c5::丙}}",
            "subdecks": "true", "bidirectional": "true",
            "edits": json.dumps({"0": None, "1": {"front": "改题 <br> & [sound:test]", "back": "新答案\n换行"}}),
        }).get_json()
        self.assertEqual([note["index"] for note in result["preview"]], [1, 2])
        package = result["files"]["apkg"]

        def study(index, position, reveal=False):
            response = self.client.post("/study", json={"index": index, "filename": package,
                                                         "position": position, "reveal": reveal})
            self.assertEqual(response.status_code, 200)
            self.assertTrue(response.cache_control.no_store)
            return response.get_json()

        self.assertEqual(study(0, 0), {"success": True, "label": "正向", "count": 2,
                                       "question": "改题 <br> & [sound:test]"})
        self.assertEqual(study(0, 0, True)["answer"], "新答案\n换行")
        self.assertEqual(study(0, 1)["question"], "新答案\n换行")
        self.assertEqual(study(1, 0, "false"), {"success": True, "label": "填空 c2", "count": 2,
                                                "question": "[提示]与[...]、丙"})
        self.assertEqual(study(1, 1)["question"], "甲与乙、[...]")
        with patch("web.study.MEMORY_LIMIT", 0):
            self.assertEqual(study(1, 1, True)["answer"], "甲与乙、丙")
        self.assertEqual([p.name for p in (self.root / "output").iterdir()], [package])
        self.assertFalse(any(self.uploads.iterdir()))

    def test_study_rejects_invalid_package_names_indices_and_missing_output(self):
        result = self.client.post("/upload", data={"text": "问：原题？答：保密"}).get_json()
        filename = result["files"]["apkg"]
        for changes in [{"filename": "../" + filename}, {"filename": "个人.apkg"}, {"filename": None},
                        {"index": True}, {"index": 2 ** 80}, {"index": -1}, {"index": 1},
                        {"position": 1}, {"position": -1}, {"position": False}]:
            data = {"index": 0, "filename": filename, **changes}
            response = self.client.post("/study", json=data)
            self.assertEqual(response.status_code, 400)
            self.assertNotIn("保密", str(response.get_json()))
        with patch.dict(app.config, OUTPUT_FOLDER=self.root / "empty"):
            response = self.client.post("/study", json={"filename": filename, "index": 0})
        self.assertEqual(response.status_code, 400)
        self.assertIn("重新生成", response.get_json()["error"])

    def check_deck(self, result, deck_name):
        with ZipFile(io.BytesIO(self.download(result, "apkg"))) as archive:
            db = archive.extract("collection.anki2", self.root)
        with closing(sqlite3.connect(db)) as conn:
            decks = json.loads(conn.execute("SELECT decks FROM col").fetchone()[0])
            self.assertIn(deck_name, [deck["name"] for deck in decks.values()])
            for table in ("notes", "cards"):
                count = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                self.assertEqual(count, result["stats"][table + "_generated"])

    def test_subdecks_use_original_sources_after_excluding_a_file_and_keep_edited_guids(self):
        def submit(**extra):
            data = {"file": [(io.BytesIO(source.encode()), "同名.txt")
                             for source in ("问：甲？答：一", "问：乙？答：二\n问：甲？答：一")],
                    "text": "季节\t{{c1::春}}与{{c3::秋}}", "bidirectional": "true", **extra}
            return self.client.post("/upload", data=data).get_json()

        def rows(data):
            with ZipFile(io.BytesIO(self.download(data, "apkg"))) as archive:
                db = archive.extract("collection.anki2", self.root)
            with closing(sqlite3.connect(db)) as conn:
                decks = json.loads(conn.execute("SELECT decks FROM col").fetchone()[0])
                return [(guid, fields.split("\x1f")[1], decks[str(did)]["name"], ordinal)
                        for guid, fields, did, ordinal in conn.execute(
                            "SELECT guid, flds, did, ord FROM notes JOIN cards ON notes.id=cards.nid ORDER BY notes.id, ord")]

        flat = rows(submit())
        edits = json.dumps({"0": None, "1": {"front": "乙？", "back": "修订答案"}})
        data = submit(subdecks="on", format="all", deck_name="课程::测试", edits=edits)
        self.assertEqual([row.get("subdeck") for row in data["stats"]["files"]],
                         [None, "课程::测试::同名 (2)", "课程::测试::粘贴表格"])
        grouped = rows(data)
        self.assertEqual([r[0] for r in grouped], [r[0] for r in flat[2:]])
        self.assertEqual([r[2] for r in grouped], ["课程::测试::同名 (2)"] * 2 + ["课程::测试::粘贴表格"] * 2)
        self.assertEqual([r[3] for r in grouped], [0, 1, 0, 2])
        self.assertEqual(grouped[0][1], "修订答案")
        self.assertNotIn("修订答案", str(data))
        self.assertNotIn("春", str(data))
        self.assertFalse(any("subdeck" in row for row in submit(subdecks="on", format="quizlet")["stats"]["files"]))

    def test_selection_keeps_original_order_and_guids_even_when_the_other_collision_is_absent(self):
        from core.package_index import INDEX_FILE

        def export(**extra):
            data = {"text": "A__B\tC\nA\tB__C\n填空\t{{c1::隐藏甲}}和{{c7::隐藏乙}}", **extra}
            result = self.client.post("/upload", data=data).get_json()
            with ZipFile(io.BytesIO(self.download(result, "apkg"))) as archive:
                return result, json.loads(archive.read(INDEX_FILE))["notes"]

        _, full = export()
        result, filtered = export(export_indices="[2,0]")
        self.assertEqual(filtered, [full[0], full[2]])
        self.assertEqual([row["index"] for row in result["preview"]], [0, 2])
        self.assertNotIn("隐藏", str(result))
        stats = result["stats"]
        self.assertEqual((stats["notes_generated"], stats["cards_generated"], stats["files"][0]["excluded_notes"]),
                         (2, 3, 1))

    def test_pasted_table_batches_keep_source_and_original_lines_without_an_upload_folder(self):
        self.uploads.write_bytes(b"occupied")
        raw = ("Term\tDefinition\nplanet\t" + "x" * 63000 + '\nriver\t"water\n' + "y" * 43000
               + '"\ninvalid\t\n').encode()

        def send(data, **options):
            return self.client.post("/check", data={"paste_table": (io.BytesIO(data), "paste.tsv"),
                                                     "paste_format": "tsv", "all_issues": "1", **options})

        reply = send(raw)
        self.assertEqual(reply.status_code, 422)
        self.assertNotIn("water", str(reply.get_json()))
        plan = reply.get_json()["table_plan"]
        second = plan["groups"][1]
        part = raw[slice(*plan["header"])] + raw[second["start"]:second["end"]]
        meta = json.dumps([dict(file=1, line=second["line"], header=True)])
        stats = send(part, table_parts=meta).get_json()["stats"]
        self.assertEqual(stats["files"][0]["name"], "粘贴表格")
        self.assertEqual(stats["files"][0]["table_lines"], [3, 5])
        self.assertEqual(stats["paste_issue_lines"], [5])
        self.assertTrue(stats["paste_is_table"])
        self.assertEqual(send(raw + b'"open\n').get_json()["paste_issue_lines"], [6])
        for invalid in [{"text": "word\tmeaning"}, {"paste_format": "auto"}, {"paste_format": "text"}]:
            self.assertEqual(send(part, **invalid).status_code, 400)
        self.assertEqual(self.uploads.read_bytes(), b"occupied")
        self.assertFalse((self.root / "output").exists())

    def test_table_progress_identifies_the_table_even_if_another_file_was_measured_last(self):
        from core.batch import BatchReadError, generate_batch

        table, other = self.root / "大表.tsv", self.root / "小表.tsv"
        table.write_bytes(b"planet\tblue\n" * 530)
        other.write_bytes(b"apple\tfruit")
        state, seen = {}, []

        def progress(**fields):
            state.update(fields)
            if fields.get("stage") == "table":
                seen.append((state.get("file"), state["item"]))

        with self.assertRaises(BatchReadError) as caught:
            generate_batch([(table, table.name), (other, other.name)], ["qa"], plan_table=True,
                           max_text_chars=2000, progress=progress)
        self.assertEqual(caught.exception.table_plan["file"], 1)
        self.assertIn((1, 501), seen)
        self.assertEqual({i for i, _ in seen}, {1})

    def test_mixed_batch_skips_unsplittable_table_and_never_offers_unusable_groups(self):
        def check(*tables, text=""):
            return self.client.post("/check", data={
                "file": [(io.BytesIO(t), "同名.tsv") for t in tables], "text": text}).get_json()

        single = b"one\t" + b"s" * 65000
        smaller = b"two\t" + b"x" * 23000 + b"\nthree\t" + b"y" * 23000
        self.assertEqual(check(single, smaller)["table_plan"]["file"], 2)
        malformed = check(smaller * 3 + b'\n"unfinished', b'word\tmeaning')
        self.assertIn("第 5 行", malformed["error"])
        self.assertNotIn("table_plan", malformed)
        for result in [check(single, single), check(smaller * 4, smaller * 4),
                       check(b"a\tb\n" * 2001, text="Q: Full? A: No".ljust(99996, "x"))]:
            self.assertNotIn("table_plan", result)
            self.assertIn("其他材料", result["error"])

    def test_large_txt_splits_only_explicit_table_headers_and_checks_returned_slices(self):
        def send(raw, **options):
            return self.upload(file=(io.BytesIO(raw.encode()), "课堂.TXT"), **options).get_json()

        for header, sep in [('"Term","Definition"', ","), ("题面\t答案", "\t")]:
            prefix = "\ufeff\r\n" + header + "\r\n"
            large = prefix + "planet" + sep + "x" * 98000 + '\r\nriver' + sep + '"a\n' + 'b' * 3000 + '"'
            plan = send(large, endpoint="/check")["table_plan"]
            self.assertEqual([(g["line"], g["through"]) for g in plan["groups"]], [(3, 3), (4, 5)])
            meta = json.dumps([dict(file=1, header=True, line=4)])
            last = large[large.index("river"):]
            result = send(header + "\n" + last, table_parts=meta)
            self.assertEqual([p["front"] for p in result["preview"]], ["river"])
            self.assertEqual(result["package_scope"], ["rows"])
            self.assertIn("两列表头", send(last, table_parts=meta)["error"])
        for first in ("planet\tstar", "Question\ttext", "问：请选择？\nA. 甲\tB. 乙\n答：甲",
                      "正文\n题面\t答案", "Front,Back of card"):
            result = send(first + "\n" + "x" * 100001, endpoint="/check")
            self.assertIn("文本容量", result["error"])
            self.assertNotIn("table_plan", result)

    def test_paste_questions_require_explicit_format_and_complete_lines(self):
        def send(raw=b"Q: prompt A: reply", **options):
            data = {"paste_questions": "1", "paste_format": "auto", **options}
            if raw is not None:
                data["paste_table"] = (io.BytesIO(raw), "paste.txt")
            return self.client.post("/check", data=data)

        self.assertEqual(send(None).status_code, 400)
        for options in [{"text": "other"}, {"paste_format": "csv"}, {"paste_format": "tsv"}]:
            self.assertEqual(send(**options).status_code, 400)
        for raw, line in [(b"Q: missing\nQ: next A: " + b"x" * 100001, 1),
                          (b"Q: first A: answer\nQ: long A: " + b"y" * 100001, 2)]:
            response = send(raw)
            self.assertEqual(response.status_code, 422)
            self.assertEqual(response.get_json()["paste_issue_lines"], [line])
        part = dict(file=1, line=3, header=False)
        self.assertEqual(send(table_parts=json.dumps([part])).status_code, 200)
        self.assertEqual(send(b"Q: missing", table_parts=json.dumps([part])).status_code, 422)
        self.assertEqual(send(table_parts=json.dumps([dict(part, header=True)])).status_code, 422)

    def test_split_single_line_txt_keeps_question_boundaries_and_original_line_numbers(self):
        from core.package_index import fingerprint

        def run(raw, **options):
            return self.upload(file=(io.BytesIO(raw), "笔记.txt"), **options).get_json()

        raw = ("\ufeff\r\nQ: bank A: finance\r\n问：城市？答：" + "乙" * 52000 + "\r\n\r\n"
               + "Q: page? A: " + "z" * 51000 + "\nQ: bank A: river").encode()
        reply = run(raw, endpoint="/check")
        plan = reply["table_plan"]
        self.assertTrue(plan["questions"])
        self.assertEqual([(g["line"], g["through"]) for g in plan["groups"]], [(2, 3), (5, 6)])
        self.assertNotIn("finance", str(reply))
        for group in plan["groups"]:
            self.assertEqual(group["multiple_answers"], [fingerprint("bank")])
            body = raw[group["start"]:group["end"]]
            parts = json.dumps([dict(file=1, header=False, line=group["line"],
                                     multiple_answers=group["multiple_answers"])])
            data = run(body, table_parts=parts)
            self.assertEqual(data["package_scope"], ["lines"])
            self.assertEqual(data["stats"]["files"][0]["qa_lines"], [group["line"], group["through"]])
            self.assertEqual(data["stats"]["notes_generated"], 2)
            self.assertIn("不完整", run(body + b"\nextra", table_parts=parts)["error"])

        for tail in ("续行", "问：未完？", "Q: q A: a Q: next?", "Q: q A: a. Q: x A: y",
                     "Q: ___ A: 1", "Q: test? A: {{c1::word}}", "问：选择？ A. 一 B. 二 答：A"):
            bad = run(raw + b"\n" + tail.encode(), endpoint="/check")
            self.assertNotIn("table_plan", bad)
            self.assertIn("第 7 行", bad["error"])

    def test_joint_question_files_keep_companions_and_validate_every_line_across_files(self):
        from core.package_index import fingerprint

        first = b"Q: bank A: finance\nQ: private A: " + b"x" * 55000 + b"\nQ: two A: " + b"y" * 52000
        second = b"\xef\xbb\xbf\r\nQ: bank A: river\r\nQ: three A: " + b"a" * 54000 + b"\r\nQ: city A: Rome," + b"b" * 53000

        def request(*texts):
            files = [(io.BytesIO(raw), "同名.txt") for raw in texts]
            return self.upload(endpoint="/check", file=files).get_json()

        fixed = b"Q: bank A: old"
        plan = request(first, fixed, second)["table_plan"]
        self.assertTrue(plan["joint"])
        self.assertEqual(plan["companion_answers"], [fingerprint("bank")])
        groups = plan["groups"]
        self.assertEqual([(g["source"], g["line"], g["through"]) for g in groups],
                         [(1, 1, 2), (1, 3, 3), (3, 2, 3), (3, 4, 4)])
        self.assertEqual([g["multiple_answers"] for g in groups], [[fingerprint("bank")], []] * 2)
        self.assertTrue(second[groups[2]["start"]:groups[2]["end"]].startswith(b"Q: bank A: river\r\n"))
        self.assertNotIn("private", str(plan))
        for ending in (b"Q: missing", b"continuation", b"Q: gap A: {{c1::cloze}}"):
            bad = request(first, second + b"\r\n" + ending)
            self.assertNotIn("table_plan", bad)
            self.assertIn("第 2 份材料第 5 行", bad["error"])
        smaller = [f"Q: test{i} A: ".encode() + b"x" * 52000 for i in range(3)]
        self.assertEqual([g["source"] for g in request(*smaller)["table_plan"]["groups"]], [1, 2, 3])
        self.assertEqual([g["source"] for g in request(first, smaller[0])["table_plan"]["groups"]], [1, 1, 2])
        crowded = request(first, second, smaller[0])["table_plan"]
        self.assertEqual([g["source"] for g in crowded["groups"]], [1, 1, 2, 2, 3])

    def test_joint_table_plan_if_one_record_does_not_fit_beside_smaller_table(self):
        smaller = b"Term,Definition\none," + b"x" * 99000 + b"\nbank,river"
        large = b"bank\tfinance\nfirst\t" + b"z" * 2000 + b"\nsecond\t" + b"y" * 99000
        files = [(io.BytesIO(smaller), "词表.txt"), (io.BytesIO(large), "长表.tsv")]
        plan = self.upload(endpoint="/check", file=files).get_json()["table_plan"]
        self.assertTrue(plan["joint"])
        self.assertEqual([(g["source"], g["line"], g["through"]) for g in plan["groups"]],
                         [(1, 2, 3), (2, 1, 2), (2, 3, 3)])
        self.assertEqual([len(g["multiple_answers"]) for g in plan["groups"]], [1, 1, 0])

    def test_joint_table_plan_when_individual_tables_fit_but_no_two_fit_together(self):
        rows = [f"title{k},".encode() + b'x' * 51000 + b"\nbank," + answer
                for k, answer in enumerate((b"finance", b"river", b"finance"))]
        files = [(io.BytesIO(row), "表.csv") for row in rows]
        plan = self.upload(endpoint="/check", file=files).get_json()["table_plan"]
        groups = plan["groups"]
        self.assertEqual([g["source"] for g in groups], [1, 2, 3])
        for row, group in zip(rows, groups):
            self.assertEqual((group["start"], group["end"]), (0, len(row)))
            self.assertEqual(len(group["multiple_answers"]), 1)

    def test_joint_table_plan_counts_across_sources_and_rejects_incomplete_slices(self):
        from core.package_index import fingerprint

        a = b'Term,Definition\r\nfirst,"private\r\n' + b'a' * 52000 + b'"\r\nother,' + b'b' * 51000 + b'\r\nbank,finance'
        b = b"entry\t" + b"x" * 54000 + b"\nnext\t" + b"y" * 53000 + b"\nbank\triver\ncity\tRome"

        def request(first=a, second=b, **options):
            files = [(io.BytesIO(first), "表.csv"), (io.BytesIO(b"Q: city A: Paris"), "附件.txt"),
                     (io.BytesIO(second), "表.tsv")]
            return self.upload(endpoint="/check", file=files, **options).get_json()

        plan = request()["table_plan"]
        self.assertTrue(plan["joint"])
        self.assertEqual(plan["companion_answers"], [fingerprint("city")])
        groups = plan["groups"]
        self.assertEqual([(g["source"], g["line"], g["through"]) for g in groups],
                         [(1, 2, 3), (1, 4, 5), (3, 1, 1), (3, 2, 4)])
        self.assertEqual([g["multiple_answers"] for g in groups], [[], [fingerprint("bank")]] * 2)
        self.assertIsNone(groups[-1]["header"])
        self.assertNotIn("private", str(plan))
        self.assertNotIn("finance", str(plan))
        with patch("core.pasted_table._MAX_REVIEW_ROWS", 5):
            self.assertTrue(all(g["multiple_answers"] is None for g in request()["table_plan"]["groups"]))
        for tail, message in [(b'\n"unfinished', "第 5 行"), (b"\nvalue\t" + b"0" * 100000, "单条记录")]:
            invalid = request(second=b + tail)
            self.assertIn("第 3 份", invalid["error"])
            self.assertIn(message, invalid["error"])
            self.assertNotIn("table_plan", invalid)
        off = dict(file=1, inactive=True, header=False, line=1, multiple_answers=[])
        active = dict(file=3, line=1, header=False, multiple_answers=[])
        for parts in [[off], [off, dict(active, inactive=True)], [dict(off, inactive="false"), active]]:
            self.assertIn("分批信息无效", request(b"", b"new\tword", table_parts=json.dumps(parts))["error"])
        self.assertIn("仍含正文", request(b"secret,answer", b"new\tword",
                                        table_parts=json.dumps([off, active]))["error"])

    def test_blank_table_records_do_not_displace_headers_or_hide_missing_cells(self):
        for sep in ("\t", ","):
            with self.subTest(sep=sep):
                text = ('"\n"|""\nTerm|Definition\nplanet|world\n|\nTerm|Definition\n|one\nbad|\n'
                        'river|"water\n\nflow"\n').replace("|", sep)
                result = self.client.post("/upload", data={"text": text, "format": "all"}).get_json()
                [row] = result["stats"]["files"]
                self.assertEqual(row["issue_count"], 2)
                self.assertIn("第 7 行", row["issues"][0])
                self.assertIn("第 8 行", row["issues"][1])
                notes = json.loads(self.download(result, "flashcards"))
                self.assertEqual([(n["front"], n["back"]) for n in notes],
                                 [("planet", "world"), ("river", "water\n\nflow")])

    def test_large_table_starts_at_first_populated_row_after_blank_cells(self):
        raw = ('\ufeff\t\r\n""\t""\r\n题面\t答案\r\nplanet\t' + 'x' * 99980
               + '\r\n\t\r\n题面\t答案\r\nriver\tstream\r\n').encode()
        plan = self.upload(endpoint="/check", file=(io.BytesIO(raw), "表.tsv")).get_json()["table_plan"]
        self.assertEqual(raw[slice(*plan["header"])].decode(), "题面\t答案\r\n")
        self.assertEqual([(g["line"], g["through"]) for g in plan["groups"]], [(4, 4), (7, 7)])

    def test_large_table_slices_keep_complete_records_and_only_export_selected_notes(self):
        from core.package_index import PackageIndex

        rows = ['Term,Definition\r\n', *[f'地方{n},"{n}, ""place""\n{"字" * 2200}🙂"\r\n' for n in range(102)]]
        raw = ("\ufeff" + "".join(rows)).encode()
        name = "词表.csv"
        reply = self.upload(endpoint="/check", file=(io.BytesIO(raw), name))
        self.assertEqual(reply.status_code, 422)
        self.assertNotIn("place", str(reply.get_json()))
        plan = reply.get_json()["table_plan"]
        self.assertEqual(len(plan["groups"]), 3)
        header = raw[slice(*plan["header"])]
        self.assertEqual(header.decode("utf-8-sig"), rows[0])
        joined, history, prior = [], set(), {}
        for group in plan["groups"]:
            body = raw[group["start"]:group["end"]]
            joined.append(body)
            payload = header + body
            self.assertEqual(len(payload.decode("utf-8-sig").replace("\r\n", "\n")), group["chars"])
            self.assertLessEqual(group["chars"], 100000)
            parts = json.dumps([dict(file=1, header=True, line=group["line"])])
            data = self.upload(file=(io.BytesIO(payload), name), table_parts=parts, **prior).get_json()
            self.assertEqual(data["stats"]["files"][0]["table_lines"], [group["line"], group["through"]])
            self.assertEqual(data["package_scope"], ["rows"])
            package = self.root / "output" / data["files"]["apkg"]
            selected = PackageIndex(package)
            self.assertEqual(len(selected.guids), (group["through"] + 1 - group["line"]) // 2)
            self.assertTrue(history.isdisjoint(selected.guids))
            history.update(selected.guids)
            with self.client.get(data["reference"]["url"]) as response:
                reference = response.get_data()
            self.assertEqual({row[0] for row in json.loads(reference)["notes"]}, history)
            prior = {"previous_pdf": (io.BytesIO(reference), "累计.ankiref")}
        self.assertEqual(len(history), 102)
        self.assertEqual(header + b"".join(joined), raw)
        blocked = self.upload(file=(io.BytesIO(payload), name), previous_pdf=(io.BytesIO(package.read_bytes()), "部分.apkg"))
        self.assertEqual(blocked.status_code, 422)
        self.assertIn("表格分批", blocked.get_json()["error"])

    def test_multi_answer_prompts_are_protected_across_table_batches_including_after_edits(self):
        from core.package_index import fingerprint

        header = b"Front,Back\r\n"
        first = '问：bank,答：银行\r\ncity,新城\r\n旧词,"旧义\n两行"\r\none,' + "x" * 54000 + "\r\n"
        second = "two," + "y" * 52000 + "\nbank,河岸\ncity,新城\n"
        raw = header + (first + second).encode()
        prior = "bank,银行\ncity,旧城".encode()
        plan = self.upload(endpoint="/check", file=(io.BytesIO(raw), "词表.csv")).get_json()["table_plan"]
        a, b = plan["groups"]
        self.assertEqual([g["multiple_answers"] for g in (a, b)], [[fingerprint("bank")]] * 2)
        self.assertNotIn("银行", str(plan))

        def check(g, **options):
            selected = header + raw[g["start"]:g["end"]]
            meta = dict(file=1, line=g["line"], header=True, multiple_answers=g["multiple_answers"])
            return self.upload(file=(io.BytesIO(selected), "词表.csv"), update_answers="true",
                               previous_pdf=(io.BytesIO(prior), "旧.csv"), table_parts=json.dumps([meta]),
                               **options).get_json()

        initial = check(a)
        self.assertEqual(initial["stats"]["previous_matches"], 2)
        self.assertEqual(initial["stats"]["answers_ambiguous"], 0)  # 完全一致仍沿用。
        for options in ({}, {"edits": json.dumps({"0": None, "1": {"front": "bank", "back": "河边"}})}):
            data = check(b, **options)
            self.assertEqual(data["stats"]["answers_ambiguous"], 1)
            self.assertEqual(data["stats"]["answers_revised"], 1)
            self.assertEqual(data["stats"]["previous_matches"], 1)
            self.assertEqual([n.get("answer_status") for n in data["preview"][-2:]], ["ambiguous", "revised"])

    def test_batch_edits_cannot_claim_a_future_prompt_or_rewrite_an_unchanged_repeat(self):
        for cloze in (False, True):
            suffix = " ___ km" if cloze else ""
            option = "update_cloze_answers" if cloze else "update_answers"
            head = f"other{suffix}\t10\nrepeat{suffix}\t11\nsingle{suffix}\t13\none\t" + "x" * 53000
            tail = "\ntwo\t" + "y" * 51000 + f"\nplanet{suffix}\t12\nrepeat{suffix}\t11\n"
            raw = (head + tail).encode()
            old = f"planet{suffix}\t21\nrepeat{suffix}\t22\nsingle{suffix}\t23".encode()
            plan = self.upload(endpoint="/check", file=(io.BytesIO(raw), "词表.tsv")).get_json()["table_plan"]
            first, second = plan["groups"]
            self.assertEqual(first["multiple_answers"], [])
            shared = first["shared_prompts"]
            self.assertEqual(len(shared), 1)
            self.assertEqual(second["shared_prompts"], shared)
            self.assertNotIn("repeat", str(plan))

            def edit(word, value):
                if cloze:
                    return dict(front=word + " {{c1::" + value + "}} km", back="")
                return dict(front=word, back=value)

            def check(edits, prompts=shared):
                meta = dict(file=1, line=1, header=False, multiple_answers=[])
                if prompts is not None:
                    meta["shared_prompts"] = prompts
                return self.upload(file=(io.BytesIO(raw[:first["end"]]), "词表.tsv"), **{option: "true"},
                                   previous_pdf=(io.BytesIO(old), "旧.tsv"), table_parts=json.dumps([meta]),
                                   edits=json.dumps(edits))

            edits = {"0": edit("planet", "99"), "1": edit("repeat", "88"), "2": edit("single", "77")}
            self.assertEqual(check({}).get_json()["stats"]["answers_revised"], 2)
            result = check(edits).get_json()
            self.assertEqual([c.get("answer_status") for c in result["preview"]],
                             ["ambiguous", "ambiguous", "revised", None])
            self.assertEqual(result["stats"]["unverified_edits"], 2)
            self.assertEqual(check(edits, None).get_json()["stats"]["unverified_edits"], 3)
            self.assertEqual(check(edits, ["invalid"]).status_code, 422)
            exact = check({"0": edit("planet", "21"), "1": edit("repeat", "22")}).get_json()
            self.assertEqual(exact["stats"]["previous_matches"], 3)
            self.assertEqual(exact["stats"]["answers_ambiguous"], 0)

    def test_cloze_updates_guard_table_batches_and_repeated_companions(self):
        from core.package_index import cloze_prompt

        header = b"Front,Back\n"
        raw = header + ("距离 ___ 千米,15\none," + "x" * 54000 + "\n"
                        "two," + "y" * 52000 + "\n距离 ___ 千米,16\n温度 ___ 度,12\n").encode()
        old = "距离 ___ 千米,13\n温度 ___ 度,8".encode()
        plan = self.upload(endpoint="/check", file=(io.BytesIO(raw), "表.csv")).get_json()["table_plan"]
        first, second = plan["groups"]
        key = cloze_prompt("距离 {{c1::13}} 千米")
        self.assertEqual([g["multiple_answers"] for g in (first, second)], [[key], [key]])
        for group in (first, second):
            selected = header + raw[group["start"]:group["end"]]
            meta = dict(file=1, header=True, line=group["line"], multiple_answers=[key])
            info = self.upload(file=(io.BytesIO(selected), "表.csv"), table_parts=json.dumps([meta]),
                               endpoint="/check", update_cloze_answers="true",
                               previous_pdf=(io.BytesIO(old), "旧.csv")).get_json()
            self.assertEqual(info["stats"]["answers_ambiguous"], 1)
            self.assertEqual(info["stats"]["answers_revised"], int(group is second))

        def plan_with_attachment(answer):
            text = f"温度 ___ 度 答：{answer}"
            return self.upload(endpoint="/check", file=(io.BytesIO(raw), "表.csv"),
                               text=text).get_json()["table_plan"]

        same, different = plan_with_attachment("12"), plan_with_attachment("19")
        self.assertFalse(same.get("companion_answers"))
        self.assertEqual(different["companion_answers"], [cloze_prompt("温度 {{c1::12}} 度")])
        self.assertNotEqual(same["companion_key"], different["companion_key"])

    def test_cloze_swap_with_one_correction_is_blocked_even_after_a_selected_export(self):
        import zipfile
        from core.package_index import INDEX_FILE, PackageIndex, recover_reference

        first = "地理 {{c2::亚洲}}、{{c5::台北}}、{{c9::淡水河}}"
        other = "另题 {{c1::苹果}}、{{c2::香蕉}}、{{c3::梨}}"
        source = first + "\n" + other
        old = self.client.post("/upload", data={"text": source}).get_json()
        original = self.root / "首次.apkg"
        original.write_bytes(self.download(old, "apkg"))
        prior = PackageIndex(original)
        self.assertEqual(len(prior.cloze_subsets), 2)

        def post(path, text, package, **options):
            data = dict(text=text, previous_pdf=(io.BytesIO(package.read_bytes()), package.name),
                        update_cloze_answers="true", **options)
            return self.client.post(path, data=data)

        changed = source.replace("淡水河", "长江")
        result = post("/upload", changed, original, export_indices="[0]").get_json()
        self.assertEqual(result["stats"]["answers_revised"], 1)
        part = self.root / "修订.apkg"
        part.write_bytes(self.download(result, "apkg"))
        with zipfile.ZipFile(part) as package:
            info = json.loads(package.read(INDEX_FILE))
        main, hidden = [row[0] for row in prior.entries]
        self.assertEqual(set(info["cloze_subsets"]), {main})
        self.assertNotIn(hidden, str(info))
        self.assertNotIn("台北", str(info))
        ref = self.root / "累计.ankiref"
        with self.client.get(result["reference"]["url"]) as res:
            ref.write_bytes(res.get_data())
        self.assertEqual(recover_reference([original, part]), (ref.read_bytes(), 2))
        self.assertEqual(PackageIndex(ref).cloze_subsets, {**prior.cloze_subsets, **info["cloze_subsets"]})
        self.assertNotEqual(prior.cloze_subsets[main], info["cloze_subsets"][main])
        swapped = "地理 {{c2::台北}}、{{c5::亚洲}}、{{c9::黄河}} 答：新补充\n" + other
        for previous in (original, ref):
            for path in ("/check", "/upload"):
                error = post(path, swapped, previous)
                self.assertEqual(error.status_code, 400)
                self.assertIn("复习记录", error.get_json()["error"])
                self.assertNotIn("台北", error.get_json()["error"])
            safe = post("/upload", swapped, previous, export_indices="[1]").get_json()
            self.assertEqual(safe["stats"]["notes_generated"], 1)
            self.assertEqual(safe["stats"]["previous_matches"], 1)

    def test_pair_swap_with_other_answers_revised_checks_the_latest_exported_pairs_only(self):
        from core.package_index import PackageIndex, recover_reference

        other = "植物 {{c1::松}}、{{c2::柏}}、{{c3::柳}}、{{c4::樟}}"
        text = "地理 {{c2::亚洲}}、{{c5::台北}}、{{c9::淡水河}}、{{c12::玉山}}"
        old = self.client.post("/upload", data={"text": text + "\n" + other}).get_json()
        original = self.root / "旧版.apkg"
        original.write_bytes(self.download(old, "apkg"))
        index = PackageIndex(original)
        main, hidden = [row[0] for row in index.entries]
        self.assertEqual([len(v) for v in index.cloze_pairs.values()], [6, 6])

        def post(path, source, prior, **options):
            return self.client.post(path, data=dict(text=source + "\n" + other, update_cloze_answers="true",
                                                     previous_pdf=(io.BytesIO(prior.read_bytes()), prior.name), **options))

        changed = text.replace("淡水河", "黄河").replace("玉山", "华山")
        result = post("/upload", changed, original, export_indices="[0]").get_json()
        self.assertEqual(result["stats"]["answers_revised"], 1)
        part, ref = self.root / "修订.apkg", self.root / "累计.ankiref"
        part.write_bytes(self.download(result, "apkg"))
        current = PackageIndex(part)
        self.assertEqual(set(current.cloze_pairs), {main})
        self.assertNotIn(hidden, str(current.cloze_pairs))
        with self.client.get(result["reference"]["url"]) as res:
            ref.write_bytes(res.get_data())
        self.assertEqual(recover_reference([original, part]), (ref.read_bytes(), 2))
        self.assertEqual(PackageIndex(ref).cloze_pairs, {**index.cloze_pairs, **current.cloze_pairs})
        self.assertNotEqual(current.cloze_pairs[main], index.cloze_pairs[main])
        for prior, unsafe in ((original, "地理 {{c2::台北}}、{{c5::亚洲}}、{{c9::黄河}}、{{c12::华山}}"),
                              (ref, "地理 {{c2::欧洲}}、{{c5::巴黎}}、{{c9::华山}}、{{c12::黄河}}")):
            for path in ("/check", "/upload"):
                response = post(path, unsafe, prior)
                self.assertEqual(response.status_code, 400)
                self.assertIn("复习记录", response.get_json()["error"])
                self.assertNotIn("台北", str(response.get_json()))
                safe = post(path, unsafe, prior, export_indices="[1]").get_json()
                self.assertEqual(safe["stats"]["answers_revised"], 0)
                self.assertEqual(safe["stats"]["notes_generated"], 1)

    @unittest.skipUnless(find_spec("anki"), "需要可选的 Anki Python 后端")
    def test_keep_a_different_answer_without_reusing_its_old_scores_or_duplicating_exact_matches(self):
        from anki.collection import Collection, ImportAnkiPackageRequest, ImportAnkiPackageOptions
        from core.package_index import PackageIndex, recover_reference

        text = "问：bank？答：河岸\n问：color？答：颜色\n词义 {{c2::河边}} 和 {{c5::岸边}}"
        initial = {"0": dict(front="bank？", back="银行"), "1": dict(front="color？", back="颜包"),
                   "2": dict(front="词义 {{c2::银行}} 和 {{c5::金融机构}}", back="")}
        # 上次手工改过答案。新义自然生成的标识已被旧卡占用。
        def export(name, **options):
            data = self.client.post("/upload", data=dict(text=text, bidirectional="true", **options)).get_json()
            path = self.root / (name + ".apkg")
            path.write_bytes(self.download(data, "apkg"))
            return path, data

        with patch("core.anki_exporter.time", return_value=1750000000):
            old, _ = export("old", edits=json.dumps(initial))

        def params(previous, **extra):
            return dict(previous_pdf=(io.BytesIO(previous.read_bytes()), previous.name), edits="{}",
                        separate_answers="[0,2]", update_answers="true", update_cloze_answers="true", **extra)

        previous = json.dumps({i: initial[i] for i in ("0", "2")})
        separate, result = export("both", **params(old, matched_edits=previous))
        self.assertEqual([n["answer_status"] for n in result["preview"]], ["separate", "revised", "separate"])
        self.assertEqual((result["stats"]["separate_answers"], result["stats"]["answers_revised"]), (2, 1))
        self.assertNotIn("银行", str(result))
        self.assertNotIn("河边", str(result))
        ref = self.root / "both.ankiref"
        with self.client.get(result["reference"]["url"]) as data:
            ref.write_bytes(data.get_data())
        self.assertEqual(recover_reference([old, separate]), (ref.read_bytes(), 5))
        selected, part = export("only", **params(old, restored_edits=previous, export_indices="[2]"))
        self.assertEqual(part["stats"]["separate_answers"], 1)
        self.assertTrue(PackageIndex(selected).guids.isdisjoint(PackageIndex(old).guids))
        self.assertLess(PackageIndex(selected).guids, PackageIndex(separate).guids)
        exact, again = export("again", **params(ref))
        self.assertEqual(again["stats"]["previous_matches"], 3)
        self.assertNotIn("separate_answers", again["stats"])
        self.assertEqual(PackageIndex(exact).guids, PackageIndex(separate).guids)

        with closing(Collection(str(self.root / "different.anki2"))) as db:
            def load(path):
                db.import_anki_package(ImportAnkiPackageRequest(package_path=str(path), options=ImportAnkiPackageOptions()))

            def scores():
                return db.db.all("select c.id, c.nid, n.guid, c.ord, c.reps, c.ivl, c.due, r.id, r.ease "
                                 "from cards c join notes n on c.nid=n.id join revlog r on r.cid=c.id order by c.id")

            load(old)
            for i, cid in enumerate(db.find_cards("")):
                card = db.get_card(cid)
                card.start_timer()
                db.sched.answerCard(card, 1 + i % 4)
            before = scores()
            self.assertEqual(len(before), 6)
            for path in (separate, selected, old, exact, separate):
                load(path)
                self.assertEqual((db.note_count(), db.card_count(), scores()), (5, 10, before))
                fields = [s.split("\x1f") for s in db.db.list("select flds from notes")]
                self.assertCountEqual([r[1] for r in fields if r[0] == "bank？"], ["银行", "河岸"])
                self.assertEqual([r[1] for r in fields if r[0] == "color？"], ["颜色"])
                self.assertEqual(sum("金融机构" in r[0] for r in fields), 1)
                self.assertEqual(sum("岸边" in r[0] for r in fields), 1)

    def test_separating_one_shared_edit_leaves_the_other_verified_identity_available(self):
        import zipfile
        from core.package_index import INDEX_FILE

        def ids(data):
            with zipfile.ZipFile(io.BytesIO(self.download(data, "apkg"))) as archive:
                return [row[0] for row in json.loads(archive.read(INDEX_FILE))["notes"]]

        text = "问：甲？答：原甲\n问：乙？答：原乙"
        prior = dict(front="bank？", back="河岸")
        revised = {str(i): dict(front="bank？", back=value) for i, value in enumerate(("岸边", "河堤"))}
        with patch("core.anki_exporter.time", return_value=1750000000):
            old = self.client.post("/upload", data={"text": "问：bank？答：河岸"}).get_json()
        original, = ids(old)
        package = self.download(old, "apkg")

        def export(field, bases, edits=revised, **options):
            return self.client.post("/upload", data=dict(text=text, edits=json.dumps(edits),
                previous_pdf=(io.BytesIO(package), "旧.apkg"), **{field: json.dumps(bases)}, **options))

        for which in (0, 1):
            other = 1 - which
            bases = {str(which): prior, str(other): prior}
            blocked = export("matched_edits", bases)
            self.assertEqual(blocked.status_code, 400)
            error = blocked.get_json()
            self.assertEqual((error["note_index"], error["duplicate_index"], error["field"]), (other, which, "separate"))
            self.assertNotIn("河岸", str(error))
            for field in ("matched_edits", "restored_edits"):
                result = export(field, bases, separate_answers=json.dumps([which])).get_json()
                self.assertTrue(result["preview"][other]["matched_edit"])
                self.assertEqual(result["preview"][which]["answer_status"], "separate")
                identifiers = ids(result)
                self.assertEqual(identifiers[other], original)
                self.assertNotEqual(identifiers[which], original)
                exact = export(field, bases, edits={**revised, str(which): prior},
                               separate_answers=json.dumps([which])).get_json()
                self.assertEqual(ids(exact)[which], original)
                self.assertFalse(exact["preview"][other]["previous_match"])

    def test_separate_answers_rejects_invalid_or_unavailable_targets(self):
        params = dict(text="问：词义？答：新词\n问：另一题？答：保留", update_answers="true", edits='{"1":null}')
        for key in ("[true]", "[1]", "[2]", "[-1]", "[0,0]", "[]", "{}", "["):
            with self.subTest(key=key):
                prior = (io.BytesIO("问：词义？答：旧词".encode()), "旧.txt")
                response = self.client.post("/upload", data=dict(params, previous_pdf=prior, separate_answers=key))
                self.assertEqual(response.status_code, 400)
        missing = self.client.post("/upload", data=dict(params, separate_answers="[0]"))
        self.assertIn("旧版对照", missing.get_json()["error"])
        self.assertFalse((self.root / "output").exists())

    def test_selected_export_keeps_other_cloze_assignments_only_in_the_private_reference(self):
        import zipfile

        from core.package_index import INDEX_FILE, PackageIndex, recover_reference

        first = "地名 {{c2::台北}}、{{c5::台中}}"
        second = "天气 {{c1::晴}}、{{c3::阴}}"
        third = "季节 {{c5::秋}}、{{c7::冬}}"
        old = self.client.post("/upload", data={"text": first + "\n" + second}).get_json()
        original = self.root / "完整.apkg"
        original.write_bytes(self.download(old, "apkg"))
        prior = PackageIndex(original)
        self.assertEqual(len(prior.cloze_assignments), 2)
        result = self.client.post("/upload", data={
            "text": "\n".join([first.replace("台中", "高雄"), second, third]),
            "previous_pdf": (io.BytesIO(original.read_bytes()), original.name),
            "update_cloze_answers": "true", "export_indices": "[0]"}).get_json()
        part = self.root / "只含地名.apkg"
        part.write_bytes(self.download(result, "apkg"))
        with zipfile.ZipFile(part) as package:
            info = json.loads(package.read(INDEX_FILE))
        self.assertEqual(len(info["cloze_assignments"]), 1)
        guid, = info["cloze_assignments"]
        self.assertEqual(guid, info["notes"][0][0])
        self.assertNotEqual(info["cloze_assignments"][guid], prior.cloze_assignments[guid])
        ref = self.root / "累计.ankiref"
        with self.client.get(result["reference"]["url"]) as res:
            ref.write_bytes(res.get_data())
        expected = dict(prior.cloze_assignments)
        expected.update(info["cloze_assignments"])
        self.assertEqual(PackageIndex(ref).cloze_assignments, expected)
        self.assertEqual(recover_reference([original, part]), (ref.read_bytes(), 2))

    def test_conflicting_source_can_be_corrected_only_against_its_own_complete_prior_note(self):
        old = "两地 {{c2::亚洲}} 和 {{c5::台北}}"
        for city in ("台北", "高雄"):
            # 第二次改过城市后，包内整组答案摘要已不能判定旧原稿换号，仍能核对完整的修订稿。
            swapped = "两地 {{c2::" + city + "}} 和 {{c5::亚洲}}"
            with self.subTest(city=city):
                self.check_cloze_repair(old, swapped)

    def check_cloze_repair(self, old, swapped):
        from core.package_index import recover_reference

        other = old.replace("两地", "另一题")
        original = old + " 答：旧注\n" + other + " 答：旧注"
        first = self.client.post("/upload", data={"text": original}).get_json()
        package = self.root / "output" / first["files"]["apkg"]
        reference = recover_reference([package])[0]
        for name, raw in (("旧.txt", original.encode()), ("旧.apkg", package.read_bytes()), ("旧.ankiref", reference)):
            def send(front, back="旧注", **options):
                data = dict(text=swapped + " 答：旧注", previous_pdf=(io.BytesIO(raw), name),
                            update_cloze_answers="true", edits=json.dumps({"0": dict(front=front, back=back)}))
                return self.client.post("/check", data=dict(data, **options))

            for front, back in ((other, "旧注"), (old, "改注"), (old, ""), (old.replace("亚洲", "亚洲::洲名"), "旧注")):
                result = send(front, back)
                self.assertEqual(result.status_code, 400, (name, front))
                self.assertIn("复习记录", result.get_json()["error"])
            fixed = send(old).get_json()["stats"]
            self.assertEqual((fixed["previous_matches"], fixed["matched_changes"]), (1, 0))
            for key in (["matched_edits"] if name.endswith(".txt") else ["matched_edits", "restored_edits"]):
                base = {key: json.dumps({"0": dict(front=old, back="旧注")})}
                corrected = send(old.replace("台北", "台中"), **base).get_json()["stats"]
                self.assertEqual((corrected["previous_matches"], corrected["matched_changes"]), (1, 1))
                self.assertEqual(send(swapped, **base).status_code, 400)
                fake = {key: json.dumps({"0": dict(front=old, back="改注")})}
                self.assertEqual(send(old, "改注", **fake).status_code, 400)

    def test_reformatted_tolerances_do_not_transfer_reviews_on_reimport(self):
        from core.cloze import cloze_reading_front
        from core.package_index import recover_reference

        def line(a, b, c):
            return "甲 {{c2::" + a + "}}，乙 {{c5::" + b + "}}，仍是 {{c2::" + a + "}}，丙 {{c8::" + c + "}}"

        old = line("12 mV ±5%", "24 mV ±5%", "36 mV")
        swapped = line("24mV±5%", "12mV±5%", "38mV")
        revised = line("12mV±5%", "24mV±5%", "38mV")
        inputs = [("原稿.txt", old.encode())]
        for name, style in (("旧", ()), ("新", None)):
            # 旧版只统一了不含容差的读数，容差仍逐字记录。
            with patch("core.anki_exporter.cloze_reading_front",
                       side_effect=lambda front: cloze_reading_front(front, tolerance_style=style)):
                result = self.client.post("/upload", data=dict(text=old)).get_json()
            package = self.root / (name + ".apkg")
            package.write_bytes(self.download(result, "apkg"))
            inputs.extend([(package.name, package.read_bytes()),
                           (name + ".ankiref", recover_reference([package], compact=True)[0])])

        for name, content in inputs:
            def send(path, text=swapped, **extra):
                return self.client.post(path, data=dict(text=text, update_cloze_answers="true",
                                                        previous_pdf=(io.BytesIO(content), name), **extra))

            with self.subTest(previous=name):
                self.assertTrue(send("/editor").get_json()["previous_answers"]["0"]["cloze_conflict"])
                for path in ("/check", "/upload"):
                    rejected = send(path, export_indices="[0]")
                    self.assertEqual(rejected.status_code, 400)
                    self.assertIn("换了编号", rejected.get_json()["error"])
                    self.assertNotIn("mV", str(rejected.get_json()))
                result = send("/upload", revised, full_preview="1").get_json()
                self.assertEqual(result["stats"]["answers_revised"], 1)
                self.assertNotIn("mV", str(result))

    def test_selected_old_answer_is_rechecked_by_complete_note_even_after_reordering(self):
        from core.package_index import PackageIndex, recover_reference

        history = "问：bank？答：银行\n问：bank？答：河岸\n问：树？答：桦树"
        old = self.client.post("/upload", data=dict(text=history, bidirectional="true")).get_json()
        package = self.root / "旧.apkg"
        package.write_bytes(self.download(old, "apkg"))
        prior = PackageIndex(package)
        ref = recover_reference([package], compact=True)[0]
        current = "问：bank？答：堤岸\n问：bank？答：储蓄所\n问：树？答：松树"

        def send(route, text=current, *, original=history, links=None, **params):
            data = dict(text=text, full_preview="1", update_answers="true", bidirectional="true",
                        previous_pdf=(io.BytesIO(ref), "旧.ankiref"))
            if original is not None:
                data["previous_original"] = (io.BytesIO(original.encode()), "摘录.txt")
            if links is not None:
                data.update(answer_links=json.dumps(links), edits="{}")
            return self.client.post(route, data={**data, **params})

        self.assertNotIn("original_groups", send("/editor", original=None).get_json())
        editor = send("/editor").get_json()
        group, = editor["original_groups"]
        self.assertEqual([v["original_group"] for v in editor["unmerged_answers"].values()], [0, 0])
        self.assertEqual(group["count"], 2)
        choices = {v["back"]: v["key"] for v in group["choices"]}
        self.assertEqual(set(choices), {"银行", "河岸"})
        self.assertTrue(prior.guids.isdisjoint(choices.values()))
        subset, = send("/editor", original=history.replace("河岸", "过时")).get_json()["original_groups"]
        self.assertEqual((subset["count"], len(subset["choices"])), (2, 1))
        self.assertEqual(subset["choices"][0]["key"], choices["银行"])
        links = {0: choices["河岸"], 1: choices["银行"]}
        for route in ("/check", "/upload"):
            base = send(route).get_json()["stats"]
            self.assertEqual((base["answer_conflicts"], base["previous_matches"]), (2, 1))
            for bad, options in [
                    ({0: "0" * 64}, {}), ({2: choices["银行"]}, {}), ({5: choices["河岸"]}, {}),
                    ({0: [], 1: 1}, {}), ([], {}), (dict.fromkeys(links, choices["银行"]), {}),
                    (links, dict(edits='{"0": null}')), (links, dict(separate_answers="[0]")),
                    (links, dict(original=None)), (links, dict(update_answers="")),
                    (links, dict(original=history.replace("河岸", "过时"))),
                    (links, dict(edits=json.dumps({"0": dict(front="别题？", back="堤岸")}))),
                    ({0: choices["银行"]}, dict(text=current.replace("储蓄所", "银行")))]:
                rejected = send(route, links=bad, **options)
                self.assertEqual(rejected.status_code, 400, (bad, options))
                self.assertNotIn("银行", str(rejected.get_json()))
            res = send(route, links=links, original="\n".join(reversed(history.splitlines())))
            self.assertEqual(res.status_code, 200)
            stats = res.get_json()["stats"]
            self.assertEqual((stats["previous_matches"], stats["matched_changes"], stats["answer_links"]), (3, 3, 2))
            for private in ("银行", "河岸", "桦树", choices["银行"], "original_groups"):
                self.assertNotIn(private, str(res.get_json()))
        saved = self.root / "新.apkg"
        saved.write_bytes(self.download(res.get_json(), "apkg"))
        result = PackageIndex(saved)
        for before, after in (("银行", "储蓄所"), ("河岸", "堤岸")):
            self.assertEqual(prior.find_note("qa", ("bank？", before)), result.find_note("qa", ("bank？", after)))
        part = send("/upload", links=links, export_indices="[1]").get_json()
        self.assertEqual((part["stats"]["answer_links"], part["stats"]["cards_generated"]), (1, 2))

    def test_private_original_follows_final_selection_and_requires_an_exact_old_match(self):
        text = "问：银行？答：已纠正前的答案\n题 {{c2::3.3 V::电压}}、{{c2::12 V}} 和 {{c7::24 V}}\n问：隐藏？答：摘录保密"
        save = dict(text=text, save_original="true", format="all", export_indices="[0,1]",
                    edits=json.dumps({"0": dict(front="银行？", back="机构")}))
        self.assertEqual(self.client.post("/check", data=save).status_code, 200)
        self.assertFalse(list((self.root / "output").glob("*")))
        result = self.client.post("/upload", data=save).get_json()
        self.assertEqual(set(result["files"]), {"apkg", "original", "flashcards", "quizlet"})
        path = result["files"]["original"]
        token, _, name = path.partition("-")
        self.assertRegex(token, "^[a-f0-9]{32}$")
        self.assertTrue(name.endswith("_original.json"))
        self.assertNotIn(token, result["reference"]["url"])
        self.assertNotIn(token, result["download_urls"]["apkg"])
        with self.client.get(result["download_urls"]["original"]) as response:
            self.assertTrue(response.cache_control.no_store)
            self.assertNotIn(token, response.headers["Content-Disposition"])
            raw = response.get_data()
        saved = json.loads(raw)
        self.assertEqual(len(saved["notes"]), 2)
        self.assertEqual(saved["notes"][0], dict(front="银行？", back="机构", type="qa"))
        self.assertEqual(saved["notes"][1]["front"], text.splitlines()[1])
        for term in ("已纠正前的答案", "摘录保密", "隐藏"):
            self.assertNotIn(term, raw.decode())
        with self.client.get(result["reference"]["url"]) as ref:
            prior = ref.get_data()
        revised = "问：银行？答：机构新解\n" + text.splitlines()[1].replace("24 V", "28 V")

        def submit(proof):
            return self.client.post("/editor", data=dict(
                text=revised, update_answers="true", update_cloze_answers="true",
                previous_pdf=(io.BytesIO(prior), "旧.ankiref"), previous_original=(io.BytesIO(proof), "核对.JSON")))

        answers = submit(raw).get_json()["previous_answers"]
        self.assertEqual(answers["0"]["back"], "机构")
        self.assertIn("24 V", answers["1"]["back"])
        other = submit(raw.decode().replace("机构", "旧稿不对应").encode()).get_json()
        self.assertNotIn("旧稿不对应", str(other))
        self.assertFalse(other["previous_answers"]["0"]["verified_original"])
        self.assertIn("24 V", other["previous_answers"]["1"]["back"])
        wrong = submit(self.download(result, "flashcards"))
        self.assertEqual(wrong.status_code, 422)
        self.assertIn("无法读取核对稿", wrong.get_json()["error"])
        self.assertFalse(any(self.uploads.glob("*")))

    def test_original_is_opt_in_skips_concepts_and_fails_before_publishing_at_the_limit(self):
        text = "问：材料？答：隐私"
        for url in ("/check", "/upload"):
            self.assertEqual(self.client.post(url, data=dict(
                text=text, format="quizlet", save_original="true")).status_code, 400)
            with patch("core.original_notes.MAX_BYTES", 10):
                response = self.client.post(url, data=dict(text=text, save_original="true"))
                self.assertEqual(response.status_code, 422)
                self.assertIn("核对稿", response.get_json()["error"])
        self.assertFalse(list((self.root / "output").glob("*")))
        plain = self.client.post("/upload", data=dict(text=text)).get_json()
        self.assertEqual(set(plain["files"]), {"apkg"})
        self.assertNotIn("original_notes", plain["stats"])
        concept = self.client.post("/upload", data=dict(
            text="光合作用是植物制造有机物的过程。", card_types="concept", save_original="true")).get_json()
        self.assertEqual(set(concept["files"]), {"apkg"})
        self.assertTrue(concept["stats"]["no_original_notes"])
        self.assertEqual(concept["stats"]["original_notes"], 0)
        self.assertFalse(list((self.root / "output").glob("*original.json")))

    def test_supplementary_text_recovers_only_complete_historical_blank_groups_and_sentence_stops(self):
        from core.package_index import recover_reference

        front = "分压甲{{c1::3.3 V ±0.1 V}}，乙{{c2::3.3V±0.1V}}，批次{{c3::第一批}}。"
        source = "分压甲___，乙___，批次___。答案：3.3 V ±0.1 V、3.3V±0.1V、第一批"
        edited = front.replace("第一批", "第二批")
        swapped = edited.replace("c2::3.3V±0.1V", "c2::第一批").replace("c3::第二批", "c3::3.3V±0.1V")
        with patch("core.anki_exporter.time", return_value=1750000000):
            result = self.client.post("/upload", data=dict(
                text=front, edits=json.dumps({"0": dict(front=front, back="")}))).get_json()
        package = self.root / "旧.apkg"
        package.write_bytes(self.download(result, "apkg"))
        index = self.root / "旧.ankiref"
        index.write_bytes(recover_reference([package], compact=True)[0])

        def send(path, proof, filename="旧.txt", text=edited):
            return self.client.post(path, data=dict(
                previous_pdf=(io.BytesIO(previous.read_bytes()), previous.name),
                previous_original=(io.BytesIO(proof.encode()), filename), text=text, update_cloze_answers="true"))

        for previous in (package, index):
            for name, proof in (("旧.txt", source), ("旧.txt", front),
                                ("旧.csv", source.replace("答案：", ",")), ("旧.tsv", source.replace("答案：", "\t"))):
                with self.subTest(old=previous.name, proof=proof):
                    for path in ("/check", "/upload"):
                        response = send(path, proof, name)
                        self.assertEqual(response.status_code, 200, response.get_json())
                        stats = response.get_json()["stats"]
                        self.assertEqual((stats["verified_originals"], stats["matched_changes"],
                                          stats["cards_generated"]), (1, 1, 3))
                        self.assertNotIn("第一批", str(response.get_json()))
                        blocked = send(path, proof, name, swapped)
                        self.assertEqual(blocked.status_code, 400)
                        self.assertIn("换了编号", blocked.get_json()["error"])
                    answer = send("/editor", proof, name).get_json()["previous_answers"]["0"]
                    self.assertEqual(answer["back"], front)
                    self.assertTrue(answer["verified_original"])
            for wrong in (source.replace("3.3", "4.5"), source + "。解析：另有说明", front.rstrip("。"),
                          front.replace("c2::", "c1::"), front.replace("c2::", "c2::错字")):
                response = send("/check", wrong)
                self.assertEqual(response.status_code, 422, wrong)
                self.assertIn("没有与旧对照完全一致", response.get_json()["error"])

    def test_unmarked_supplementary_blanks_cannot_choose_between_two_historical_groups(self):
        source = "比较 ___、___、___、___ 答案：3 000 mV、3000 mV、2 / 3kg、2/3kg"
        first = "比较 {{c1::3 000 mV}}、{{c2::3000 mV}}、{{c3::2 / 3kg}}、{{c4::2/3kg}}"
        second = first.replace("c4::", "c3::")
        old = self.client.post("/upload", data=dict(text=first + "\n" + second)).get_json()
        package = self.download(old, "apkg")
        for proof, expected in ((source, 422), (first, 200), (source + "\n" + first, 200)):
            response = self.client.post("/check", data=dict(
                previous_pdf=(io.BytesIO(package), "旧.apkg"),
                previous_original=(io.BytesIO(proof.encode()), "旧.txt"),
                text=first.replace("3000 mV", "7000 mV"), update_cloze_answers="true"))
            self.assertEqual(response.status_code, expected, response.get_json())
            if expected == 200:
                self.assertEqual(response.get_json()["stats"]["verified_originals"], 1)

    def test_supplementary_snapshots_share_a_limit_and_never_supply_outdated_answers(self):
        old = "问：bank？答：银行\n问：站名？答：北站\n问：季节？答：初春"
        result = self.client.post("/upload", data=dict(text=old, save_original="true")).get_json()
        package = self.download(result, "apkg")
        original = json.loads(self.download(result, "original"))
        rows = original["notes"]

        def snapshot(*notes):
            return json.dumps({**original, "notes": notes}, ensure_ascii=False).encode()

        first = snapshot(rows[0], dict(rows[1], back="过期答案"))
        second = snapshot(rows[1], rows[0], dict(rows[2], back="私密"))
        new = old.replace("银行", "河岸").replace("北站", "南站").replace("初春", "夏天")

        def submit(route, *parts):
            return self.client.post(route, data=dict(
                text=new, update_answers="true", previous_pdf=(io.BytesIO(package), "旧.apkg"),
                previous_original=[(io.BytesIO(part), "核对稿.JSON") for part in parts]))

        for a, b in ((first, second), (second, first)):
            data = submit("/editor", a, b).get_json()
            answers = data["previous_answers"]
            self.assertEqual([answers[str(i)].get("back") for i in range(3)], ["银行", "北站", None])
            self.assertFalse(answers["2"]["verified_original"])
            self.assertNotIn("过期答案", str(data))
            self.assertNotIn("私密", str(data))
        limit = len(first) + len(second)
        with patch("core.original_notes.MAX_BYTES", limit):
            stats = submit("/check", first, second).get_json()["stats"]
            self.assertEqual((stats["verified_originals"], stats["missing_originals"]), (2, 1))
        for route in ("/check", "/editor", "/upload"):
            with patch("core.original_notes.MAX_BYTES", limit - 1):
                error = submit(route, first, second)
                self.assertEqual(error.status_code, 422)
                self.assertIn("8 MB", error.get_json()["error"])
            for number, pair in enumerate(((b"{", first), (first, b"{}")), 1):
                error = submit(route, *pair)
                self.assertEqual(error.status_code, 422)
                self.assertIn(f"第 {number} 份核对稿", error.get_json()["error"])
        self.assertFalse(any(self.uploads.glob("*")))
        data = submit("/upload", second, first).get_json()
        self.assertEqual(data["stats"]["verified_originals"], 2)
        self.assertEqual(set(data["files"]), {"apkg"})
        for word in ("过期答案", "私密", "银行", "北站"):
            self.assertNotIn(word, str(data))

    def test_supplementary_original_only_exposes_verified_answers_in_the_editor(self):
        from core.package_index import recover_reference

        cloze = "地名 " + "、".join("{{c%d::%s}}" % (i, v) for i, v in
                                  enumerate(["甲地", "乙地", "丙地"] + [str(i) for i in range(4, 13)], 1))
        old = cloze + " 答：旧注\n问：bank？答：银行\n问：站名？答：北站"
        result = self.client.post("/upload", data=dict(text=old)).get_json()
        package = self.root / "旧.apkg"
        package.write_bytes(self.download(result, "apkg"))
        prior = json.loads(recover_reference([package])[0])
        del prior["cloze_pairs"]
        data = json.dumps(prior).encode()
        revised = cloze.replace("丙地", "新地") + " 答：新注\n问：bank？答：河岸\n问：站名？答：南站"
        swapped = revised.replace("甲地", "乙地", 1).replace("c2::乙地", "c2::甲地")
        proof = old.replace("北站", "过期") + "\n问：排除？答：保密"

        def submit(url, text=revised, original=proof, **extra):
            fields = dict(text=text, full_preview="1", update_cloze_answers="true", update_answers="true",
                          previous_pdf=(io.BytesIO(data), "旧.ankiref"))
            if original:
                fields["previous_original"] = (io.BytesIO(original.encode()), "补充.txt")
            return self.client.post(url, data={**fields, **extra})

        for url in ("/check", "/upload"):
            baseline = submit(url, swapped, None).get_json()
            self.assertEqual(baseline["stats"]["unverified_clozes"], 1)
            self.assertNotIn("verified_originals", baseline["stats"])
            rejected = submit(url, swapped)
            self.assertEqual(rejected.status_code, 400)
            self.assertIn("换了编号", rejected.get_json()["error"])
            self.assertNotIn("甲地", str(rejected.get_json()))
            for options in (dict(export_indices="[1]"), dict(edits='{"0":null,"2":null}')):
                selected = submit(url, swapped, **options).get_json()["stats"]
                self.assertEqual(selected["verified_originals"], 1)
                self.assertNotIn("review_required", selected)
            checked = submit(url).get_json()
            stats = checked["stats"]
            self.assertEqual((stats["verified_originals"], stats["missing_originals"], stats["review_required"]),
                             (2, 1, 1))
            self.assertNotIn("unverified_clozes", stats)
            for private in ("甲地", "旧注", "银行", "过期", "保密", "补充.txt"):
                self.assertNotIn(private, str(checked))
        self.assertEqual([v["verified_original"] for v in checked["preview"]], [True, True, False])
        editor = submit("/editor", swapped)
        self.assertTrue(editor.cache_control.no_store)
        answers = editor.get_json()["previous_answers"]
        self.assertIn("丙地", answers["0"]["back"])
        self.assertIn("旧注", answers["0"]["back"])
        self.assertTrue(answers["0"]["cloze_conflict"])
        self.assertEqual(answers["1"]["back"], "银行")
        self.assertEqual(answers["2"], dict(package=True, verified_original=False))
        self.assertNotIn("过期", str(answers))
        self.assertNotIn("保密", str(answers))
        repair = dict(front=cloze.replace("丙地", "新地"), back="新注")
        good = submit("/check", swapped, edits=json.dumps({"0": repair})).get_json()["stats"]
        self.assertEqual(good["verified_originals"], 2)
        for front in (repair["front"].replace("地名", "另题"), repair["front"].replace("甲地", "甲地::提示"),
                      swapped.split(" 答：")[0].replace("新地", "别处")):
            bad = submit("/check", swapped, edits=json.dumps({"0": dict(front=front, back="新注")}))
            self.assertEqual(bad.status_code, 400)
            self.assertIn("复习记录", bad.get_json()["error"])
        self.assertEqual(submit("/check", original="问：站名？答：过期").status_code, 422)
        for overrides in (dict(previous_pdf=(io.BytesIO(old.encode()), "旧.txt")),
                          dict(update_cloze_answers="", update_answers=""),
                          dict(previous_original=(io.BytesIO(old.encode()), "原稿.pdf")),
                          dict(previous_original=[(io.BytesIO(old.encode()), "一.txt"),
                                                  (io.BytesIO(old.encode()), "二.txt")])):
            self.assertEqual(submit("/check", **overrides).status_code, 400)

    def test_cloze_layout_hint_keeps_answers_out_of_preview_and_ignores_excluded_notes(self):
        old = "甲 {{c2::New  York}} 乙 {{c3::Chicago}} 丙 {{c5::Paris}}"
        result = self.client.post("/upload", data=dict(text=old)).get_json()
        package = self.download(result, "apkg")

        def submit(first, second, route="/upload", **options):
            text = "问：保留？答：是\n甲 {{c2::%s}} 乙 {{c3::%s}} 丙 {{c5::Paris}}" % (first, second)
            return self.client.post(route, data=dict(text=text, full_preview="1", update_cloze_answers="true",
                                                     previous_pdf=(io.BytesIO(package), "旧.apkg"), **options))

        for raw in ("New  York", "New\xa0York"):
            uncertain = submit("New York", raw).get_json()
            self.assertEqual(uncertain["stats"]["unverified_clozes"], 1)
            first, second = uncertain["preview"]
            self.assertNotIn("cloze_layout_hint", first)
            self.assertIn("c3 有连续或特殊空白", second["cloze_layout_hint"])
            self.assertNotIn("York", str(uncertain))
            self.assertNotIn("Paris", str(uncertain))
            for route in ("/upload", "/check"):
                blocked = submit(raw, "New York", route)
                self.assertEqual(blocked.status_code, 400)
                self.assertIn("c2 与 c3", blocked.get_json()["error"])
                self.assertNotIn("York", str(blocked.get_json()))
            for a, b in ((raw, "New York"), ("New York", raw)):
                filtered = submit(a, b, export_indices="[0]").get_json()
                self.assertEqual(filtered["stats"]["notes_generated"], 1)
                self.assertNotIn("cloze_layout_hint", str(filtered))
                self.assertNotIn("York", str(filtered))
        actual_swap = submit("Chicago", "New York")
        self.assertEqual(actual_swap.status_code, 400)
        self.assertNotIn("只差排版", actual_swap.get_json()["error"])
        self.assertIn("换了编号", actual_swap.get_json()["error"])

    def test_mixed_inductance_and_voltage_keep_scores_with_old_and_new_reading_rules(self):
        from core.cloze import cloze_reading_front
        from core.package_index import recover_reference

        old = "电感 {{c2::12 μH}}，电压 {{c5::24 mV}}，复测 {{c2::12 μH}}，功率 {{c9::−3.5 dBm}}"
        swap = "电感 {{c2::24mV}}，电压 {{c5::12μH}}，复测 {{c2::24mV}}，功率 {{c9::-3.6dBm}}"
        safe = "电感 {{c2::12μH}}，电压 {{c5::24mV}}，复测 {{c2::12μH}}，功率 {{c9::-3.6dBm}}"
        inputs = [("原稿.txt", old.encode())]
        for label, style in (("旧", ()), ("新", None)):
            with patch("core.anki_exporter.cloze_reading_front",
                       side_effect=lambda front: cloze_reading_front(front, meter_style=style)), \
                    patch("core.anki_exporter.time", return_value=1759900000):
                base = self.client.post("/upload", data=dict(text=old)).get_json()
            pkg = self.root / (label + ".apkg")
            pkg.write_bytes(self.download(base, "apkg"))
            inputs.extend([(pkg.name, pkg.read_bytes()), (label + ".ankiref", recover_reference([pkg], compact=True)[0])])

        for name, raw in inputs:
            def upload(path, text):
                return self.client.post(path, data=dict(text=text, update_cloze_answers="true", changes_only="true",
                                                        previous_pdf=(io.BytesIO(raw), name)))

            with self.subTest(name=name):
                for path in ("/check", "/upload"):
                    refused = upload(path, swap)
                    self.assertEqual(refused.status_code, 400)
                    self.assertIn("换了编号", refused.get_json()["error"])
                    self.assertNotIn("μH", str(refused.get_json()))
                revised = upload("/upload", safe)
                self.assertEqual(revised.status_code, 200, revised.get_json())
                stats = revised.get_json()["stats"]
                self.assertEqual((stats["answers_revised"], stats["cards_generated"]), (1, 3))

    def test_explicit_old_cloze_numbers_can_repair_and_revise_without_granting_inferred_groups(self):
        front = "电荷 {{c1::10 nC}} 和 {{c2::20 nC}}"
        swapped = "电荷 {{c1::20nC}} 和 {{c2::10nC}}"
        corrected = "电荷 {{c1::10nC}} 和 {{c2::21nC}}"
        old = ("原稿.txt", front.encode())
        automatic = ("自动.txt", "电荷 ___ 和 ___ 答案：10 nC、20 nC".encode())
        package = ("旧.apkg", self.download(self.client.post("/upload", data=dict(text=front)).get_json(), "apkg"))

        def send(route, previous, change=None, back="修订说明", **opts):
            name, raw = previous
            if change is not None:
                opts["edits"] = json.dumps({"0": dict(front=change, back=back)})
            return self.client.post(route, data=dict(text=swapped, update_cloze_answers="true",
                                                     previous_pdf=(io.BytesIO(raw), name), **opts))

        annotated = ("带旧注.txt", (front + " 答：原有说明").encode())
        for route in ("/check", "/upload"):
            self.assertEqual(send(route, annotated, corrected, "原有说明").status_code, 200)
            for back in ("", "改注"):
                self.assertEqual(send(route, annotated, corrected, back).status_code, 400)

        for previous in (old, automatic, package):
            editor = send("/editor", previous).get_json()["previous_answers"]["0"]
            self.assertTrue(editor["cloze_conflict"])
            self.assertEqual(editor.get("explicit_cloze", False), previous == old)
            self.assertNotIn("cloze_base", editor)
            for route in ("/check", "/upload"):
                self.assertEqual(send(route, previous).status_code, 400)
                response = send(route, previous, corrected)
                if previous == old:
                    self.assertEqual(response.status_code, 200, response.get_json())
                    self.assertEqual(response.get_json()["stats"]["answers_revised"], 1)
                    self.assertNotIn("10 nC", str(response.get_json()))
                else:
                    self.assertEqual(response.status_code, 400)
                    self.assertIn("复习记录", response.get_json()["error"])
                    self.assertNotIn("files", response.get_json())
                for invalid in (swapped, corrected.replace("电荷", "另题"), corrected.replace("10nC", "10nC::提示")):
                    unsafe = send(route, previous, invalid)
                    self.assertEqual(unsafe.status_code, 400)
                    self.assertNotIn("files", unsafe.get_json())

    def test_cloze_swap_in_the_input_is_checked_again_after_selection_and_edits(self):
        old = "词对 {{c2::亚洲}} 和 {{c5::台北}}\n问：保留？答：是"
        new = old.replace("亚洲", "临时").replace("台北", "亚洲").replace("临时", "台北")
        package = self.download(self.client.post("/upload", data=dict(text=old)).get_json(), "apkg")

        def check(endpoint, text=new, **options):
            return self.client.post(endpoint, data=dict(text=text, update_cloze_answers="true",
                                                        previous_pdf=(io.BytesIO(package), "旧.apkg"), **options))

        self.assertEqual(check("/editor").status_code, 200)
        for endpoint in ("/check", "/upload"):
            for extra in ({}, {"edits": "{}"}, {"export_indices": "[0]"}):
                response = check(endpoint, **extra)
                self.assertEqual(response.status_code, 400)
                data = response.get_json()
                self.assertEqual((data["note_index"], data["field"]), (0, "front"))
                self.assertIn("复习记录", data["error"])
                self.assertNotIn("台北", str(data))
            for extra in ({"edits": '{"0":null}'}, {"export_indices": "[1]"}):
                safe = check(endpoint, **extra).get_json()
                self.assertEqual(safe["stats"]["notes_generated"], 1)
                self.assertEqual(safe["stats"]["answers_revised"], 0)
            repaired = check(endpoint, old.replace("亚洲", "东亚")).get_json()
            self.assertEqual(repaired["stats"]["answers_revised"], 1)
            edited = check(endpoint, edits=json.dumps({"0": {"front": "词对 {{c2::东亚}} 和 {{c5::华北}}", "back": ""}}))
            self.assertEqual(edited.status_code, 200, edited.get_json())

    def test_cloze_changes_require_fixed_text_and_a_unique_prior_and_keep_answers_in_the_editor(self):
        old = "站名{{c2::旧站::地点}} 答：旧注\n地区{{c1::甲城}}\n地区{{c1::乙城}}\n{{c1::旧词}}"
        new = "站名{{c2::新站::地点}} 答：新注\n地区{{c1::丙城}}\n{{c1::新词}}"
        for endpoint in ("/check", "/upload", "/editor"):
            data = {"text": new, "update_cloze_answers": "true", "previous_pdf": (io.BytesIO(old.encode()), "旧.txt")}
            response = self.client.post(endpoint, data=data)
            result = response.get_json()
            self.assertEqual(response.status_code, 200, result)
            if endpoint == "/editor":
                self.assertTrue(response.cache_control.no_store)
                self.assertEqual(result["previous_answers"],
                                 {"0": {"back": "站名{{c2::旧站::地点}}\n旧注", "source": "旧.txt"}})
                continue
            self.assertEqual(result["stats"]["previous_matches"], 1)
            self.assertEqual(result["stats"]["answers_revised"], 1)
            self.assertEqual(result["stats"]["answers_ambiguous"], 1)
            self.assertEqual(result["stats"]["notes_generated"], 3)
            for word in ("旧站", "新站", "旧注", "新注", "甲城", "乙城", "丙城", "旧词", "新词"):
                self.assertNotIn(word, str(result))
        for invalid in ({"previous_pdf": None}, {"card_types": "qa"}):
            params = dict(text=new, update_cloze_answers="true", previous_pdf=(io.BytesIO(old.encode()), "旧.txt"))
            params.update(invalid)
            self.assertEqual(self.client.post("/check", data=params).status_code, 400)

    def test_unverified_or_invalid_cross_batch_checks_cannot_authorize_answer_updates(self):
        from core.pasted_table import table_batches

        with patch("core.pasted_table._MAX_REVIEW_ROWS", 1):
            plan = table_batches(io.BytesIO(b"bank\tone\nbank\ttwo"), "\t", 10)
        self.assertEqual([g["multiple_answers"] for g in plan["groups"]], [None, None])

        def check(meta, enabled):
            return self.upload(endpoint="/check", file=(io.BytesIO(b"bank\ttwo"), "表.tsv"),
                               table_parts=json.dumps([dict(file=1, line=2, header=False, **meta)]),
                               previous_pdf=(io.BytesIO(b"bank\tone"), "旧.tsv"), update_answers=enabled)

        for meta in ({}, {"multiple_answers": None}):
            self.assertEqual(check(meta, "false").status_code, 200)
            self.assertIn("关闭答案修订", check(meta, "true").get_json()["error"])
        for malformed in (1, True, "", ["bank"], [None], ["g" * 64]):
            self.assertEqual(check({"multiple_answers": malformed}, "true").status_code, 422)

    def test_headerless_table_keeps_header_like_data_and_original_multiline_error_positions(self):
        raw = ("planet\t" + "x" * 99990 + "\nFront\tBack\nthin\t\"乙\n丙\"\n三列\t无效\tX\n").encode()
        info = self.upload(file=(io.BytesIO(raw), "表.tsv")).get_json()["table_plan"]
        self.assertIsNone(info["header"])
        group = info["groups"][1]
        part = raw[group["start"]:group["end"]]
        meta = dict(file=1, line=group["line"], header=False)
        result = self.upload(file=(io.BytesIO(part), "表.tsv"), table_parts=json.dumps([meta])).get_json()
        self.assertEqual([row["front"] for row in result["preview"]], ["Front", "thin"])
        self.assertIn("第 5 行", result["stats"]["files"][0]["issues"][0])
        for invalid in ([meta, meta], [dict(meta, header="false")], [dict(meta, file=2)], [dict(meta, line=-1)]):
            response = self.upload(file=(io.BytesIO(part), "表.tsv"), table_parts=json.dumps(invalid))
            self.assertEqual(response.status_code, 422)
        for tail, error in [(b'"unfinished', "第 6 行"), (b"\xff", "UTF-8"), (b"\0", "无效字符"),
                            (b'q\t"' + b'x\n' * 50001 + b'"', "单条记录")]:
            response = self.upload(file=(io.BytesIO(raw + tail), "表.tsv"))
            self.assertEqual(response.status_code, 422)
            self.assertIn(error, response.get_json()["error"])
            self.assertNotIn("table_plan", response.get_json())

    def test_damaged_numbers_block_paste_and_streaming_table_before_offering_any_batch(self):
        for mode, value in (("auto", "Q: Private? A: 3\x077 kΩ"), ("text", "Q: Private? A: ３\x02７"),
                            ("csv", 'Private,"3\x1b7 kΩ"'), ("tsv", "Private\t3\x7f7 kΩ")):
            for path in ("/check", "/editor", "/upload"):
                r = self.client.post(path, data={"text": "\r\n" + value, "paste_format": mode})
                self.assertEqual(r.status_code, 422, r.get_json())
                self.assertEqual(r.get_json()["paste_issue_lines"], [2])
                self.assertNotIn("Private", str(r.get_json()))
        header = b"Question,Answer\n"
        bad = b'Private,"3\x07\x027 kOhm"\n'
        body = b"abc," + b"x" * 55000 + b"\ndef," + b"y" * 55000 + b"\n"
        for prefix, line, form in ((body, 4, {}), (b"", 37, {"table_parts": '[{"file":1,"line":37,"header":true}]'})):
            r = self.upload(file=(io.BytesIO(header + prefix + bad), "table.csv"), **form)
            self.assertEqual(r.status_code, 422)
            self.assertIn(f"第 {line} 行的数字间", r.get_json()["error"])
            self.assertNotIn("table_plan", r.get_json())
            self.assertNotIn("Private", str(r.get_json()))
        self.assertFalse(list((self.root / "output").glob("*")))

    def test_metadata_only_warnings_follow_exact_visible_notes_and_do_not_count_answer_revisions(self):
        raw = "问：标签？答：<隐私> & [sound:hi]\n问：改答？答：第一版\n代号{{c1::内部}}和{{c2::保密}}\n"

        def request(endpoint, name, text, **options):
            data = {"file": (io.BytesIO(text.encode()), name), "bidirectional": "true", **options}
            response = self.client.post(endpoint, data=data)
            self.assertEqual(response.status_code, 200, response.get_json())
            return response.get_json()

        with patch("core.anki_exporter.time", return_value=1750000000):
            original = request("/upload", "原名.txt", raw)
        package = self.download(original, "apkg")

        def compare(endpoint="/upload", name="改名.txt", **options):
            current = raw.replace("第一版", "第二版") + "问：新增？答：第三版"
            return request(endpoint, name, current, previous_pdf=(io.BytesIO(package), "原版.apkg"),
                           update_answers="true", **options)

        for route in ("/check", "/upload"):
            self.assertNotIn("metadata_only", compare(route, "原名.txt")["stats"])
            result = compare(route)
            self.assertEqual(result["stats"]["metadata_only"], 2)
            self.assertEqual(result["stats"]["matched_changes"], 1)
            self.assertEqual(result["stats"]["answers_revised"], 1)
            for hidden in ("内部", "保密", "隐私", "第二版"):
                self.assertNotIn(hidden, str(result))
        self.assertEqual([card["index"] for card in result["preview"] if card.get("metadata_only")], [0, 2])
        self.assertEqual(compare(edits='{"0":null}')["stats"]["metadata_only"], 1)
        self.assertEqual(compare(card_limit="1")["stats"]["metadata_only"], 1)
        self.assertNotIn("metadata_only", compare(export_indices="[1,3]")["stats"])

    def test_unrestored_cloze_answers_and_extra_are_overwrite_risks_only_when_selected(self):
        text = "问：首题？答：保留\n班车从{{c2::北站::起点}}开往{{c5::南站::终点}}\n换乘{{c3::高铁}}到站"
        edits = {"1": dict(front="班车从{{c2::东站::起点}}开往{{c5::西站::终点}}", back=""),
                 "2": dict(front="换乘{{c3::高铁}}到站", back="专用备注")}
        with patch("core.anki_exporter.time", return_value=1750000000):
            first = self.client.post("/upload", data={"text": text, "edits": json.dumps(edits)}).get_json()
        previous = self.download(first, "apkg")

        def compare(route="/upload", **options):
            data = dict(text=text, previous_pdf=(io.BytesIO(previous), "上次.apkg"),
                        update_cloze_answers="true", full_preview="1")
            result = self.client.post(route, data={**data, **options})
            self.assertEqual(result.status_code, 200, result.get_json())
            for word in ("北站", "东站", "专用备注", "起点"):
                self.assertNotIn(word, str(result.get_json()))
            return result.get_json()["stats"].get("source_conflicts")

        for route in ("/check", "/upload"):
            self.assertEqual(compare(route), {"1": "overwrite", "2": "overwrite"})
            self.assertIsNone(compare(route, edits=json.dumps(edits)))
        self.assertEqual(compare(export_indices="[2]"), {"2": "overwrite"})
        self.assertEqual(compare(card_limit="2"), {"1": "overwrite"})
        self.assertEqual(compare(update_cloze_answers=""), {"1": "duplicate", "2": "duplicate"})
        self.assertIsNone(compare(edits=json.dumps({"1": None, "2": edits["2"]})))

    def test_check_and_selection_flag_unrestored_source_content_without_disclosing_answers(self):
        fields = {"text": "问：甲？答：旧回答\n问：乙？答：原答\n代号{{c2::保密}}\n问：常规？答：相同",
                  "bidirectional": "true"}
        edits = json.dumps({"0": dict(front="甲？", back="修订值"), "1": dict(front="更名？", back="手改"),
                            "2": dict(front="代号{{c2::新代号}}", back="")})
        with patch("core.anki_exporter.time", return_value=1750000000):
            first = self.client.post("/upload", data={**fields, "edits": edits}).get_json()
        previous = self.download(first, "apkg")

        def compare(route="/upload", **options):
            result = self.client.post(route, data={**fields, "previous_pdf": (io.BytesIO(previous), "上次.apkg"),
                                                   "update_answers": "true", **options})
            self.assertEqual(result.status_code, 200, result.get_json())
            for word in ("旧回答", "修订值", "手改", "新代号", "保密"):
                self.assertNotIn(word, str(result.get_json()))
            return result.get_json()["stats"].get("source_conflicts")

        for route in ("/check", "/upload"):
            self.assertEqual(compare(route), {"0": "overwrite", "1": "duplicate", "2": "duplicate"})
            self.assertIsNone(compare(route, edits=edits))
            # 若同一原稿的旧改动尚未恢复，即使选择另存也不能消除原有的风险提示。
            self.assertEqual(compare(route, edits="{}", separate_answers="[0,2]"),
                             {"0": "duplicate", "1": "duplicate", "2": "duplicate"})
        for flag, first_risk in (("true", "overwrite"), ("", "duplicate")):
            data = dict(**fields, previous_pdf=(io.BytesIO(previous), "上次.apkg"), update_answers=flag)
            editor = self.client.post("/editor", data=data).get_json()
            self.assertEqual(editor["source_conflicts"], {"0": first_risk, "1": "duplicate", "2": "duplicate"})
            self.assertNotIn("修订值", str(editor))
            self.assertNotIn("新代号", str(editor))
            self.assertNotIn("手改", str(editor))
            self.assertNotIn("source_conflict", str(editor["notes"]))
            plain = self.client.post("/editor", data=fields).get_json()
            self.assertEqual(editor["batch_key"], plain["batch_key"])
        self.assertEqual(compare(export_indices="[1,3]"), {"1": "duplicate"})
        self.assertEqual(compare(edits='{"0":null,"1":null}'), {"2": "duplicate"})
        self.assertEqual(compare(update_answers="", card_limit="1"), {"0": "duplicate"})
        self.assertIsNone(compare(export_indices="[3]"))

    def test_exact_originals_can_be_separated_without_confusing_them_with_missing_edits(self):
        from core.package_index import PackageIndex, recover_reference

        old_text = "问：bank？答：银行\n地名 {{c2::Paris}} 和 {{c5::London}}\n问：旧版独有？答：保密"
        text = old_text.rsplit("\n", 1)[0] + "\n问：新增？答：别的题"
        changes = json.dumps({"0": dict(front="bank？", back="河岸"),
                              "1": dict(front="地名 {{c2::Oslo}} 和 {{c5::Kyoto}}", back="")})
        with patch("core.anki_exporter.time", return_value=1750000000):
            prev = self.client.post("/upload", data={"text": old_text}).get_json()
        old = self.root / "old.apkg"
        old.write_bytes(self.download(prev, "apkg"))
        raw = self.root / "old.txt"
        raw.write_text(old_text, encoding="utf8")
        ref = self.root / "old.ankiref"
        ref.write_bytes(recover_reference([old], compact=True)[0])
        before = PackageIndex(old).guids
        for prior in (old, ref, raw):
            def compare(path, **opts):
                data = dict(text=text, previous_pdf=(io.BytesIO(prior.read_bytes()), prior.name), **opts)
                result = self.client.post(path, data=data).get_json()
                self.assertNotIn("保密", str(result))
                self.assertNotIn("旧版独有", str(result))
                return result

            editor = compare("/editor")
            self.assertEqual(editor["original_matches"], [0, 1])
            self.assertNotIn("original_match", str(editor["notes"]))
            self.assertNotIn("previous_answers", editor)
            self.assertEqual(compare("/editor", card_limit="1")["original_matches"], [0])
            result = compare("/upload", edits=changes, separate_answers="[0,1]", export_indices="[0,1]")
            self.assertNotIn("source_conflicts", result["stats"])
            self.assertEqual(result["stats"]["separate_answers"], 2)
            self.assertTrue(before.isdisjoint(PackageIndex(self.root / "output" / result["files"]["apkg"]).guids))
            for edits, separate in ((changes, {}), ("{}", {"separate_answers": "[0,1]"})):
                result = compare("/upload", edits=edits, export_indices="[0,1]", **separate)
                self.assertEqual(result["stats"]["previous_matches"], 2)
                self.assertNotIn("separate_answers", result["stats"])
                self.assertTrue(PackageIndex(self.root / "output" / result["files"]["apkg"]).guids <= before)

    def test_concept_copies_require_manual_edits_and_never_enable_prompt_updates(self):
        from core.package_index import PackageIndex, recover_reference

        source = "光合作用是植物制造有机物的过程。"
        opts = dict(text=source, card_types="concept", bidirectional="true")
        first = self.client.post("/upload", data=opts).get_json()
        old = self.root / "原解释.apkg"
        old.write_bytes(self.download(first, "apkg"))
        saved = PackageIndex(old)

        def export(prior, **flags):
            data = dict(opts, previous_pdf=(io.BytesIO(prior.read_bytes()), prior.name))
            data.update(flags)
            response = self.client.post("/upload", data=data)
            self.assertEqual(response.status_code, 200, response.get_json())
            info = response.get_json()
            return info["stats"], self.root / "output" / info["files"]["apkg"]

        edits = json.dumps({"0": dict(front="📖 光合作用", back="植物利用光能合成糖类。")})
        stats, updated = export(old, edits=edits)
        self.assertEqual(PackageIndex(updated).guids, saved.guids)
        self.assertEqual(stats["matched_changes"], 1)
        choice = dict(edits=edits, separate_answers="[0]")
        stats, copied = export(old, **choice)
        index = PackageIndex(copied)
        self.assertEqual(index.concept_guids, index.guids)
        self.assertEqual((stats["previous_matches"], stats["separate_answers"]), (0, 1))
        self.assertTrue(index.guids.isdisjoint(saved.guids))
        cumulative = self.root / "两种解释.ankiref"
        reference, count = recover_reference([old, copied])
        self.assertEqual(count, 2)
        cumulative.write_bytes(reference)
        stats, same = export(cumulative, **choice)
        self.assertEqual(PackageIndex(same).guids, index.guids)
        self.assertNotIn("separate_answers", stats)
        stats, changed = export(old, text="光合作用是植物将光能转为化学能的过程。",
                                card_types="qa,concept", update_answers="true")
        self.assertEqual(stats["previous_matches"], 0)
        self.assertTrue(PackageIndex(changed).concept_guids)
        self.assertTrue(PackageIndex(changed).guids.isdisjoint(saved.guids))

    def test_verified_manual_versions_survive_further_edits_but_cannot_claim_another_exact_note(self):
        from core.package_index import INDEX_FILE

        def identities(result):
            with ZipFile(io.BytesIO(self.download(result, "apkg"))) as archive:
                return [r[0] for r in json.loads(archive.read(INDEX_FILE))["notes"]]

        prior = {"0": dict(front="新题？", back="第一版"), "1": dict(front="地名{{c2::甲}}{{c5::乙}}", back="补充")}
        revised = {"0": dict(front="再改名？", back="第二版"), "1": dict(front="地名{{c2::丙}}{{c5::丁}}", back="")}
        source = "问：原题？答：原答\n城市{{c2::甲}}{{c5::乙}}\n问：待排除？答：私有"
        with patch("core.anki_exporter.time", return_value=1750000000):
            old = self.client.post("/upload", data={"text": source, "bidirectional": "true",
                                                    "edits": json.dumps({**prior, "2": None})}).get_json()
        original_ids = identities(old)
        previous = self.download(old, "apkg")

        def save(bases, changes, route="/upload", **options):
            return self.client.post(route, data={"previous_pdf": (io.BytesIO(previous), "上次.apkg"),
                                                 "text": source, "bidirectional": "true", "format": "all",
                                                 "edits": json.dumps(changes), "matched_edits": json.dumps(bases),
                                                 **options})

        edits = {**revised, "2": None}
        for route in ("/check", "/upload"):
            result = save(prior, edits, route).get_json()
            stats = result["stats"]
            self.assertEqual((stats["previous_matches"], stats["matched_changes"], stats["cards_generated"]), (2, 2, 4))
            self.assertFalse(any(word in str(result) for word in ("第一版", "第二版", "补充", "私有")))
        self.assertEqual(identities(result), original_ids)
        self.assertEqual([p.get("matched_edit") for p in result["preview"]], [True, True])
        selection = save(prior, edits, export_indices="[1]").get_json()
        self.assertTrue(selection["preview"][0]["matched_edit"])
        self.assertEqual(identities(selection), [original_ids[1]])
        self.assertEqual(selection["reference"]["count"], 2)
        self.assertEqual(selection["stats"]["matched_changes"], 1)
        exported = json.loads(self.download(selection, "flashcards"))
        self.assertEqual([row["back"] for row in exported], ["地名丙丁"])
        conflict = save(prior, {**revised, "2": prior["0"]}, update_answers="true").get_json()
        guids = identities(conflict)
        self.assertEqual(guids[1:], original_ids[::-1])
        self.assertNotIn(guids[0], original_ids)
        self.assertFalse(conflict["preview"][0]["previous_match"])
        self.assertEqual([p.get("matched_edit") for p in conflict["preview"]], [None, True, None])
        files = set((self.root / "output").iterdir())
        for invalid in ([], {"0": revised["0"]}, {"0": {"guid": original_ids[0]}}, {"2": prior["0"]},
                        {"1": dict(front="地名{{c2::甲}}{{c3::乙}}", back="")}):
            response = save(invalid, edits)
            self.assertEqual(response.status_code, 400)
            self.assertNotIn("第一版", str(response.get_json()))
        self.assertEqual(save({"0": prior["0"], "2": prior["0"]}, revised).status_code, 400)
        self.assertEqual(set((self.root / "output").iterdir()), files)

        # 草稿在恢复后、首次应用前又被修改。只接受与导入包相符的旧版本。
        restored = json.dumps(prior)
        result = save({}, edits, restored_edits=restored).get_json()
        self.assertEqual(result["stats"]["restored_matches"], [0, 1])
        self.assertTrue(all(p["matched_edit"] for p in result["preview"]))
        self.assertEqual(identities(result), original_ids)
        selection = save({}, edits, restored_edits=restored, export_indices="[1]").get_json()
        self.assertEqual(selection["stats"]["restored_matches"], [1])
        self.assertEqual(identities(selection), original_ids[1:])
        self.assertFalse(any(word in str(selection) for word in ("第一版", "补充", "私有")))
        # 另一个成品完整匹配、草稿无法核实或重复指向同一笔记时不抢占。
        conflict = save({}, {**revised, "2": prior["0"]}, restored_edits=restored).get_json()
        self.assertEqual(conflict["stats"]["restored_matches"], [1])
        self.assertEqual(identities(conflict), guids)
        for draft in ({"0": dict(front="新题？", back="未导入"), "1": dict(front="地名{{c2::乙}}", back="")},
                      {"0": prior["0"], "2": prior["0"]}):
            result = save({}, revised, restored_edits=json.dumps(draft)).get_json()
            self.assertEqual(result["stats"]["previous_matches"], 0)
            self.assertTrue(set(original_ids).isdisjoint(identities(result)))
        source = source.replace("原题？", "新题？")
        renamed = save({}, edits, restored_edits=restored, update_answers="true").get_json()
        self.assertEqual(renamed["stats"]["restored_matches"], [0, 1])
        self.assertEqual(identities(renamed), original_ids)
        source = source.replace("原答", "第一版")
        existing = save({}, edits, restored_edits=restored, update_answers="true").get_json()
        self.assertEqual(existing["stats"]["restored_matches"], [1])
        self.assertEqual(identities(existing), original_ids)

    def test_empty_answer_before_next_question_cannot_update_a_reviewed_prompt(self):
        from core.package_index import PackageIndex

        keep = "\n问：国家？答：法国"
        first = self.client.post("/upload", data=dict(text="问：河流？答：尼罗河" + keep)).get_json()
        old = self.root / "output" / first["files"]["apkg"]
        old_ids = PackageIndex(old).guids

        def compare(line):
            data = dict(text=line + keep, previous_pdf=(io.BytesIO(old.read_bytes()), old.name),
                        update_answers="true", full_preview="1")
            result = self.client.post("/upload", data=data).get_json()
            self.assertEqual(result["stats"]["matched_changes"], 0)
            self.assertEqual(result["stats"]["previous_matches"], 1)
            self.assertEqual(result["stats"]["paste_issue_lines"], [1])
            self.assertNotIn("Paris", str(result["preview"]))
            self.assertNotIn("Paris", str(result["stats"]))
            ids = PackageIndex(self.root / "output" / result["files"]["apkg"]).guids
            self.assertEqual(len(ids & old_ids), 1)
            return [note["front"] for note in result["preview"]]

        self.assertEqual(compare("问：河流？答：Q: City? A: Paris"), ["City?", "国家？"])
        self.assertEqual(compare("问：河流？答：城市？答：Paris"), ["国家？"])

    def test_separate_joined_numbered_cards_only_reuse_complete_old_cloze_fields(self):
        from core import AnkiCard, AnkiExporter
        from core.package_index import PackageIndex, recover_reference

        lines = ["问1：河流？\n答1：尼罗河问2：城市{{c5::巴黎}}？答2：欧洲 问3：诗人？答3：杜甫",
                 "问3：省份{{c2::江苏}}？答3：华东问4：省会？答4：南京",
                 "问1：甲？答1：乙问2：丙？答2：丁问3：诗名{{c7::春望}}？答3：唐代"]
        old = AnkiExporter()
        old.add_cards([AnkiCard("问：河流？ 答案：尼罗河问2：城市{{c5::巴黎}}？", "欧洲", "cloze", [], ""),
                       AnkiCard("省份{{c2::江苏}}？", "华东问4：省会？答4：南京", "cloze", [], ""),
                       AnkiCard("问：甲？ 答案：乙问2：丙？答2：丁问3：诗名{{c7::春望}}？", "唐代", "cloze", [], "")])
        pkg = self.root / "old.apkg"
        old.export(str(pkg))
        text = "\n".join(lines)
        for name, raw in (("原.apkg", pkg.read_bytes()), ("原.ankiref", recover_reference([pkg])[0])):
            def export(source):
                data = dict(text=source, previous_pdf=(io.BytesIO(raw), name), full_preview="1")
                return self.client.post("/upload", data=data).get_json()

            full = export(text)
            self.assertEqual((full["stats"]["notes_generated"], full["stats"]["previous_matches"]), (8, 3))
            for answer in ("尼罗河", "巴黎", "江苏", "南京", "春望"):
                self.assertNotIn(answer, str(full["preview"]))
            current = PackageIndex(self.root / "output" / full["files"]["apkg"])
            self.assertTrue(PackageIndex(pkg).guids <= current.guids)
            changed = text.replace("欧洲", "法国").replace("c2::", "c3::").replace("春望", "静夜思")
            self.assertEqual(export(changed)["stats"]["previous_matches"], 0)

    def test_standalone_cloze_before_a_question_reuses_only_complete_old_fields(self):
        from core import AnkiCard, AnkiExporter
        from core.cloze import reveal_cloze
        from core.package_index import PackageIndex, recover_reference

        front = "City {{c2::Paris}} and {{c5::Lyon}}. Q: River?"
        extra = "Animal {{c3::Mole}}! Question: Habitat?"
        tail = "Day {{c4::Monday}}. Q: Workdays? A:"
        old = AnkiExporter()
        old.add_cards([AnkiCard(front, "Nile.", "cloze", [], ""),
                       AnkiCard(extra, "Ground\nExplanation: Burrows", "cloze", [], ""),
                       AnkiCard(tail, reveal_cloze(tail), "cloze", [], "")])
        pkg = self.root / "joined.apkg"
        old.export(str(pkg))
        first = front + " A: Nile."
        second = extra + "\nAnswer: Ground\nExplanation: Burrows"
        text = first + " Q: Sea? A: Red\n" + second + "\n" + tail + "\nWeekdays"
        for name, content in ((pkg.name, pkg.read_bytes()), ("old.ankiref", recover_reference([pkg])[0])):
            def export(raw):
                data = dict(text=raw, previous_pdf=(io.BytesIO(content), name), full_preview="1")
                return self.client.post("/upload", data=data).get_json()

            result = export(text)
            stats = result["stats"]
            self.assertEqual((stats["notes_generated"], stats["cards_generated"]), (7, 8))
            self.assertEqual((stats["previous_matches"], stats["cloze_labels_moved"]), (3, 3))
            self.assertEqual([n["index"] for n in result["preview"] if n["previous_match"]], [0, 3, 5])
            for answer in ("Paris", "Lyon", "Mole", "Monday", "Nile", "Red", "Ground", "Burrows", "Weekdays"):
                self.assertNotIn(answer, str(result["preview"]))
            current = PackageIndex(self.root / "output" / result["files"]["apkg"])
            self.assertTrue(PackageIndex(pkg).guids <= current.guids)
            for wrong in (first.replace("c2", "c6"), first.replace("Lyon", "Nice"), first.replace("Nile.", "Nile"),
                          second.replace("Ground", "Soil"), second.replace("Burrows", "Trees"),
                          second.split("\nExplanation")[0], front.split(" Q:")[0]):
                self.assertEqual(export(wrong)["stats"]["previous_matches"], 0, wrong)

    def test_cloze_sentence_keeps_grouped_blanks_examples_and_inline_hints(self):
        from core.qa import inline_questions, single_cloze_prompt

        for text in ("City {{c2::Paris}}! Q: Place {{c5::London}}? A: UK",
                     "City {{c2::Paris}}. Q: Place {{c2::London}}? A: UK",
                     "City {{c2::Paris}} e.g. Q: River? A: Nile",
                     "City {{c2::Paris::Q: River? A: Nile}}.", "City {{c2::Paris}}. Q: Example A: Text"):
            self.assertEqual(inline_questions(text), [text])
            self.assertEqual(single_cloze_prompt(text), text)
        first = "城市 {{c2::巴黎}}！"
        second = "问：河流？答：尼罗河"
        with self.assertRaisesRegex(ValueError, "多道问答"):
            single_cloze_prompt(first + second)
        data = dict(text=first + second + "\nCity {{c2::Lima}}. Q: Country?\nA: Peru")
        notes = self.client.post("/editor", data=data).get_json()["notes"]
        self.assertEqual([(n["front"], n["back"]) for n in notes],
                         [(first, ""), ("河流？", "尼罗河"), ("City {{c2::Lima}}.", ""), ("Country?", "Peru")])

    def test_english_answer_before_an_unlabelled_cloze_keeps_the_exact_old_segment(self):
        from core import AnkiCard, AnkiExporter
        from core.cloze import reveal_cloze
        from core.package_index import PackageIndex, recover_reference

        merged = "Q: River? A: Nile. City {{c5::Paris}}, country {{c7::France}}."
        other = "Question: Lake? Answer: Como. Town {{c2::Pisa}}."
        old = AnkiExporter()
        old.add_cards([AnkiCard(merged, reveal_cloze(merged), "cloze", [], ""),
                       AnkiCard(other, "Italy", "cloze", [], "")])
        pkg = self.root / "old.apkg"
        old.export(str(pkg))
        text = "Q: First? A: One. " + merged + " Q: Last? A: Two.\n" + other + " Answer: Italy"

        for name, content in ((pkg.name, pkg.read_bytes()), ("old.ankiref", recover_reference([pkg])[0])):
            def export(raw):
                data = dict(text=raw, previous_pdf=(io.BytesIO(content), name), full_preview="1")
                return self.client.post("/upload", data=data).get_json()

            result = export(text)
            stats = result["stats"]
            self.assertEqual((stats["notes_generated"], stats["cards_generated"]), (6, 7))
            self.assertEqual((stats["previous_matches"], stats["cloze_labels_moved"]), (2, 2))
            self.assertEqual([n["index"] for n in result["preview"] if n["previous_match"]], [2, 5])
            for answer in ("Nile", "Paris", "France", "Como", "Pisa", "Italy"):
                self.assertNotIn(answer, str(result["preview"]))
            current = PackageIndex(self.root / "output" / result["files"]["apkg"])
            self.assertTrue(PackageIndex(pkg).guids <= current.guids)
            for wrong in (merged.replace("Nile", "Amazon"), merged.replace("c7", "c9"), merged.replace("Paris", "Rome"),
                          other + " Answer: Not Italy"):
                self.assertEqual(export(wrong)["stats"]["previous_matches"], 0)

    def test_time_era_and_district_abbreviations_end_answers_before_cloze_sentences(self):
        from core import AnkiCard, AnkiExporter
        from core.cloze import reveal_cloze
        from core.package_index import PackageIndex, recover_reference
        from core.qa import inline_questions, single_cloze_prompt

        rows = [
            ("Q: Start? Answer: 9 p.m.", "Meal {{c3::Supper}}."),
            ("Q: Date? Answer: 44 B.C.", "Person {{c2::Caesar}}."),
            ("问：首都？答：Washington, D.C.", "City {{c2::Syracuse}}."),
            ("Q: Morning? A: 8 a.m.", "{{c5::Sky}} is {{c6::blue}}."),
        ]
        lines = [" ".join(row) for row in rows]
        old = AnkiExporter()
        old.add_cards([AnkiCard(line, reveal_cloze(line), "cloze", [], "") for line in lines])
        pkg = self.root / "dates.apkg"
        old.export(str(pkg))
        for line, row in zip(lines, rows):
            self.assertEqual(inline_questions(line), list(row))
            with self.assertRaisesRegex(ValueError, "多道问答"):
                single_cloze_prompt(line)
        for name, content in ((pkg.name, pkg.read_bytes()), ("old.ankiref", recover_reference([pkg])[0])):
            data = dict(text="\n".join(lines), previous_pdf=(io.BytesIO(content), name), full_preview="1")
            result = self.client.post("/upload", data=data).get_json()
            stats = result["stats"]
            self.assertEqual((stats["notes_generated"], stats["cards_generated"]), (8, 9))
            self.assertEqual((stats["previous_matches"], stats["cloze_labels_moved"]), (4, 4))
            current = PackageIndex(self.root / "output" / result["files"]["apkg"])
            self.assertTrue(PackageIndex(pkg).guids <= current.guids)
            for answer in ("9 p.m.", "44 B.C.", "Washington", "8 a.m.", "Supper", "Caesar", "Syracuse", "Sky", "blue"):
                self.assertNotIn(answer, str(result["preview"]))

        for phrase in ("7 a.m. to {{c2::noon}}", "7 a.m. Pacific {{c2::Time}}", "7 a.m. UTC {{c2::offset}}",
                       "7 a.m. Taipei time {{c3::tomorrow}}", "9 p.m. {{c2::UTC}}.", "A.D. {{c3::year}}",
                       "D.C. {{c3::area}}", "e.g. 8 a.m. Drink {{c1::milk}}.", "U.S. History {{c5::course}}"):
            text = "Question: Example? Answer: " + phrase
            self.assertEqual(inline_questions(text), [text])

    def test_english_sentence_boundary_keeps_units_initials_versions_and_quoted_examples(self):
        from core.qa import inline_questions, single_cloze_prompt

        for answer in ("Dr. Jones", "St. Paul", "U.S. History", "e.g. London", "Acme Inc. Today",
                       "Jan. Schedule", "Tues. Morning", "Park Ave. South", "A. A. Milne",
                       "3.1415 meters", "Version 2.1.0", '"Nile. City', "Example: Nile. City"):
            with self.subTest(answer=answer):
                text = "Q: Text? A: " + answer + " {{c2::Word}}"
                self.assertEqual(inline_questions(text), [text])
                self.assertEqual(single_cloze_prompt(text), text)
        for answer, front in (("Nile.", "City {{c5::Paris}}."), ("15.2 m.", "Speed {{c2::15 m/s}}."),
                              ("Apple!", "{{c4::Pear}} is a fruit."), ("3.14.", "Area {{c9::A}}.")):
            with self.subTest(answer=answer):
                first = "Q: Sample? A: " + answer
                line = first + " " + front
                self.assertEqual(inline_questions(line), [first, front])
                with self.assertRaisesRegex(ValueError, "多道问答"):
                    single_cloze_prompt(line)
        for label in ("Q: River?\nA: Nile.", "Q1: River? A1: Nile.", "Q: River? A: Nile."):
            line = label + " City {{c5::Paris}}."
            notes = self.client.post("/editor", data={"text": line}).get_json()["notes"]
            self.assertEqual([(n["front"], n["back"]) for n in notes], [("River?", "Nile."), ("City {{c5::Paris}}.", "")])

    def test_cloze_after_a_sentence_uses_the_complete_prior_fields_including_any_extra(self):
        from core import AnkiCard, AnkiExporter
        from core.cloze import reveal_cloze
        from core.package_index import PackageIndex

        merged = "问：河流？答：尼罗河。城市是{{c5::巴黎}}。"
        older = "问：古诗？答：春望。诗人是{{c2::杜甫}}。"
        old = AnkiExporter()
        old.add_cards([AnkiCard(merged, reveal_cloze(merged), "cloze", [], ""),
                       AnkiCard(older, "唐代", "cloze", [], "")])
        pkg = self.root / "old.apkg"
        old.export(str(pkg))

        def export(note):
            text = merged + "问：国家？答：法国\n" + older + "答案：" + note
            fields = dict(text=text, previous_pdf=(io.BytesIO(pkg.read_bytes()), "历史.apkg"))
            return self.client.post("/upload", data=fields).get_json()

        full = export("唐代")
        self.assertEqual((full["stats"]["notes_generated"], full["stats"]["previous_matches"]), (5, 2))
        self.assertNotIn("尼罗河", str(full["preview"]))
        self.assertNotIn("春望", str(full["preview"]))
        current = PackageIndex(self.root / "output" / full["files"]["apkg"])
        self.assertTrue(PackageIndex(pkg).guids <= current.guids)
        self.assertEqual(export("修改说明")["stats"]["previous_matches"], 1)

    def test_split_off_an_attached_question_only_when_the_full_old_cloze_is_verified(self):
        from core import AnkiCard, AnkiExporter
        from core.cloze import reveal_cloze
        from core.package_index import PackageIndex, recover_reference

        line = "问：河流？答：尼罗河问：地区{{c2::东北非}}，国家{{c5::埃及}}"
        extra = "问：诗人？答：杜甫问：诗名？答：{{c7::春望}}"
        old = AnkiExporter()
        old.add_cards([AnkiCard(line, reveal_cloze(line), "cloze", [], ""),
                       AnkiCard(extra, "另有补充", "cloze", [], "")])
        pkg = self.root / "old.apkg"
        old.export(str(pkg))
        guid, other = (row[0] for row in PackageIndex(pkg).entries)
        for name, raw in (("原.apkg", pkg.read_bytes()), ("原.ankiref", recover_reference([pkg])[0])):
            def generate(text, **fields):
                data = dict(text=text, previous_pdf=(io.BytesIO(raw), name), full_preview="1", **fields)
                return self.client.post("/upload", data=data).get_json()

            result = generate(line + "\n" + extra)
            stats = result["stats"]
            self.assertEqual((stats["notes_generated"], stats["cards_generated"]), (4, 5))
            self.assertEqual((stats["previous_matches"], stats["cloze_labels_moved"]), (1, 1))
            self.assertEqual(result["reference"]["count"], 5)
            for answer in ("尼罗河", "东北非", "埃及", "杜甫", "春望"):
                self.assertNotIn(answer, str(result["preview"]))
            exported = PackageIndex(self.root / "output" / result["files"]["apkg"])
            self.assertEqual(exported.entries[1][0], guid)
            self.assertNotIn(other, exported.guids)
            self.assertEqual(generate(line, export_indices="[0]")["stats"]["previous_matches"], 0)
            for changed in (line.replace("c2", "c1"), line.replace("尼罗河", "长江"), line.replace("埃及", "南非")):
                self.assertEqual(generate(changed)["stats"]["previous_matches"], 0)

    def test_old_embedded_cloze_key_is_a_change_but_missing_or_changed_extras_are_not_matches(self):
        from core import AnkiCard, AnkiExporter
        from core.cloze import reveal_cloze
        from core.package_index import INDEX_FILE

        text = "旧题{{c1::甲}}和{{c3::乙}}〖 答案 〗 补充说明"
        bare = "单独{{c1::丙}}"
        old = AnkiExporter()
        old.add_cards([AnkiCard(line, reveal_cloze(line), "cloze", [], "") for line in (text, bare)])
        path = self.root / "old.apkg"
        with patch("core.anki_exporter.time", return_value=1750000000):
            old.export(str(path))
        with ZipFile(path) as archive:
            first, second = json.loads(archive.read(INDEX_FILE))["notes"]

        def generate(**fields):
            raw = "\n".join([text, bare, "〔答案〕新增内容", text.replace("补充说明", "修改说明")])
            data = {"text": raw, "previous_pdf": (io.BytesIO(path.read_bytes()), "旧版.apkg"), **fields}
            return self.client.post("/upload", data=data).get_json()

        current = generate()
        self.assertEqual(current["stats"]["previous_matches"], 1)
        self.assertEqual(current["stats"]["matched_changes"], 1)
        self.assertEqual(current["stats"]["cloze_labels_moved"], 1)
        self.assertTrue(current["preview"][0]["previous_changed"])
        self.assertNotIn("补充说明", str(current["preview"]))
        with ZipFile(io.BytesIO(self.download(current, "apkg"))) as archive:
            ids = [row[0] for row in json.loads(archive.read(INDEX_FILE))["notes"]]
        self.assertEqual(ids[0], first[0])
        self.assertNotIn(second[0], ids)
        selected = generate(export_indices="[0]", update_answers="true")
        self.assertEqual(selected["stats"]["matched_changes"], 1)
        self.assertEqual(selected["stats"]["answers_revised"], 0)
        self.assertEqual(selected["stats"]["cloze_labels_moved"], 1)
        self.assertEqual(generate(edits='{"0":null}')["stats"]["matched_changes"], 0)

    def test_dotted_cloze_migration_requires_complete_and_unambiguous_original_fields(self):
        from core import AnkiCard, AnkiExporter
        from core.cloze import reveal_cloze
        from core.package_index import INDEX_FILE

        def embedded(line):
            return line, reveal_cloze(line)

        def ids(blob):
            with ZipFile(io.BytesIO(blob)) as archive:
                return [row[0] for row in json.loads(archive.read(INDEX_FILE))["notes"]]

        lines = ["Q1. 化学式{{c1::水}} A1. H2O", "Q2. 化学式{{c1::盐}} A2: NaCl",
                 "Q3. 化学式{{c1::金}}？\nA3. Au", "Q4. 化学式{{c1::铁}} A4. Fe",
                 "Q5. 化学式{{c1::银}} A5. Ag", "Q6. 化学式{{c1::铜}} A6. Cu"]
        previous = [embedded(lines[0]), ("Q2. 化学式{{c1::盐}}", "NaCl"),
                    embedded(lines[2].splitlines()[0]), (lines[3], "另有说明"),
                    embedded(lines[4]), ("Q5. 化学式{{c1::银}}", "Ag"),
                    ("Q6. 化学式{{c1::铜}}", "旧值")]
        exporter = AnkiExporter()
        exporter.add_cards([AnkiCard(front, back, "cloze", [], "") for front, back in previous])
        path = self.root / "old.apkg"
        exporter.export(str(path))
        original = ids(path.read_bytes())

        def generate(text, prior, name="旧包.apkg"):
            data = {"text": text, "paste_format": "text", "update_answers": "true",
                    "previous_pdf": (io.BytesIO(prior), name)}
            response = self.client.post("/upload", data=data)
            self.assertEqual(response.status_code, 200)
            return response.get_json()

        text = "\n".join(lines)
        current = generate(text, path.read_bytes())
        stats = current["stats"]
        self.assertEqual((stats["previous_matches"], stats["matched_changes"], stats["cloze_labels_moved"]),
                         (2, 2, 2))
        self.assertNotIn("H2O", str(current["preview"]))
        complete = self.download(current, "apkg")
        migrated = ids(complete)
        self.assertEqual(migrated[:2], original[:2])
        self.assertTrue(set(migrated[2:]).isdisjoint(original))
        self.assertEqual(current["reference"]["count"], 11)
        with self.client.get(current["reference"]["url"]) as response:
            self.assertEqual(response.status_code, 200)
            next_round = generate(text.replace(". ", ": "), response.get_data(), "累计.ankiref")
        self.assertEqual(next_round["stats"]["previous_matches"], 6)
        self.assertEqual(next_round["stats"]["matched_changes"], 0)
        self.assertEqual(ids(self.download(next_round, "apkg")), migrated)

    def test_only_exported_batch_edits_are_protected_in_the_next_slice_and_private_reference(self):
        from core.package_index import INDEX_FILE, fingerprint, recover_reference

        def part(text, line, previous=None, **options):
            meta = dict(file=1, line=line, header=False, multiple_answers=[], shared_prompts=[])
            if previous:
                options.update(previous_pdf=(io.BytesIO(previous), "上一批.ankiref"),
                               update_answers="true", update_cloze_answers="true")
            data = self.upload(file=(io.BytesIO(text.encode()), "大表.tsv"), table_parts=json.dumps([meta]),
                               **options).get_json()
            raw = self.download(data, "apkg")
            path = self.root / f"{line}.apkg"
            path.write_bytes(raw)
            with self.client.get(data["reference"]["url"]) as reply:
                reference = reply.get_data()
            with ZipFile(io.BytesIO(raw)) as archive:
                index = json.loads(archive.read(INDEX_FILE))
                contents = b"".join(archive.read(name) for name in archive.namelist())
            return path, data["stats"], index, reference, contents

        source = "other\t11\n距离 ___ 米\t23\nhidden\tprivate\nskip\tsecret\ncity\told"
        edits = {"0": {"front": "planet", "back": "99"}, "1": {"front": "距离 {{c1::88}} 米", "back": ""},
                 "2": {"front": "hidden", "back": "withheld"}, "3": None}
        first, _, index, ref, contents = part(source, 1, edits=json.dumps(edits), export_indices="[0,1,4]")
        ids = [row[0] for row in index["notes"][:2]]
        self.assertEqual(index["batch_edits"], ids)
        self.assertEqual(json.loads(ref)["batch_edits"], ids)
        self.assertEqual(recover_reference([first], from_empty=True), (ref, 3))
        for term in ("hidden", "private", "withheld", "secret", fingerprint("hidden"), fingerprint(("skip", "secret"))):
            self.assertNotIn(term.encode(), contents + ref)

        text = "planet\t12\n距离 ___ 米\t13\ncity\tnew"
        second, stats, small, next_ref, contents = part(text, 6, ref)
        self.assertEqual((stats["answers_revised"], stats["unverified_edits"]), (1, 2))
        self.assertNotIn("batch_edits", small)
        for guid in ids:
            self.assertNotIn(guid.encode(), contents)
        self.assertEqual(json.loads(next_ref)["batch_edits"], ids)
        self.assertEqual(recover_reference([first, second], from_empty=True), (next_ref, 5))
        exact = "planet\t99\n距离 ___ 米\t88"
        _, stats, again, _, _ = part(exact, 9, next_ref)
        self.assertEqual(again["batch_edits"], ids)
        self.assertEqual(stats["previous_matches"], 2)
        self.assertEqual(stats["answers_ambiguous"], 0)

    def test_changes_only_filters_before_the_limit_and_keeps_the_private_reference_separate(self):
        from core.package_index import INDEX_FILE, fingerprint

        before = "问：留在本机？答：私人草稿\n问：行星？答：旧值\n电流 {{c2::10}} mA 与 {{c5::20}} mA"
        initial = self.client.post("/upload", data=dict(text=before, bidirectional="true")).get_json()
        first = self.download(initial, "apkg")
        current = before.replace("旧值", "新值").replace("::20", "::21") + "\n问：新增？答：新题"

        def send(route, prior=first, name="第一次.apkg", **options):
            data = dict(text=current, previous_pdf=(io.BytesIO(prior), name), changes_only="true",
                        format="all", full_preview="1", save_original="true", bidirectional="true",
                        update_answers="true", update_cloze_answers="true")
            data.update(options)
            return self.client.post(route, data=data)

        for route in ("/check", "/upload"):
            res = send(route, card_limit="2")
            self.assertEqual(res.status_code, 200, res.get_json())
            data = res.get_json()
            stats = data["stats"]
            self.assertEqual((stats["notes_generated"], stats["cards_generated"], stats["unchanged_notes"]), (2, 4, 1))
            self.assertEqual((stats["previous_matches"], stats["answers_revised"], stats["original_notes"]), (2, 2, 2))
            self.assertEqual(stats["files"][0]["limited_notes"], 1)
            self.assertEqual(stats["files"][0]["unchanged_notes"], 1)
            self.assertEqual(stats["files"][0]["excluded_notes"], 0)
            self.assertNotIn("私人草稿", str(data))
        self.assertEqual([row["index"] for row in data["preview"]], [1, 2])
        self.assertEqual(data["package_scope"], ["changes", "limited"])
        self.assertEqual(data["reference"]["count"], 3)
        small = self.download(data, "apkg")
        with ZipFile(io.BytesIO(small)) as archive:
            index = json.loads(archive.read(INDEX_FILE))
            self.assertEqual(index["scope"], data["package_scope"])
            self.assertEqual(len(index["notes"]), 2)
            self.assertNotIn(fingerprint("留在本机？"), str(index))
            contents = [archive.read(name) for name in archive.namelist()]
        contents.extend(self.download(data, kind) for kind in data["files"] if kind != "apkg")
        for content in contents:
            for private in ("私人草稿", "留在本机", "新增？", "新题"):
                self.assertNotIn(private.encode(), content)
        self.assertEqual(send("/check", small).status_code, 422)
        with self.client.get(data["reference"]["url"]) as ref:
            cumulative = ref.get_data()
        later = send("/upload", cumulative, "第二次.ankiref").get_json()
        self.assertEqual(later["package_scope"], ["changes"])
        self.assertEqual([row["index"] for row in later["preview"]], [3])
        self.assertEqual(later["reference"]["count"], 4)
        with self.client.get(later["reference"]["url"]) as ref:
            complete = ref.get_data()
        files = set((self.root / "output").iterdir())
        empty = send("/check", complete, "第三次.ankiref").get_json()["stats"]
        self.assertEqual((empty["notes_generated"], empty["cards_generated"], empty["unchanged_notes"]), (0, 0, 4))
        stopped = send("/upload", complete, "第三次.ankiref")
        self.assertEqual(stopped.status_code, 422)
        self.assertIn("未生成文件", stopped.get_json()["error"])
        self.assertEqual(set((self.root / "output").iterdir()), files)

    def test_finishing_checked_edits_without_changes_requires_an_exact_count_and_writes_no_files(self):
        old = "Q: Charge? A: 1.7 × 10⁻¹⁹ C\nQ: Model? A: 10A"
        pkg = self.download(self.client.post("/upload", data=dict(text=old)).get_json(), "apkg")
        edits = json.dumps({"0": dict(front="Charge?", back="1.7 × 10⁻¹⁹ C"), "2": None})

        def send(**options):
            data = dict(text="Q: Charge? A: 1.7 x C\nQ: Model? A: 10A\nQ: Private? A: hidden",
                        previous_pdf=(io.BytesIO(pkg), "旧.apkg"), changes_only="true", edits=edits,
                        full_preview="1", finish_unchanged="2", format="all", save_original="true")
            return self.client.post("/upload", data={**data, **options})

        before = set((self.root / "output").iterdir())
        for options in (dict(finish_unchanged=""), dict(finish_unchanged="1"), dict(finish_unchanged=["2", "1"]),
                        dict(full_preview="0"), dict(export_indices="[0,1]")):
            self.assertEqual(send(**options).status_code, 422)
        result = send()
        self.assertEqual(result.status_code, 200, result.get_json())
        data = result.get_json()
        self.assertTrue(data["no_changes"])
        self.assertTrue(result.cache_control.no_store)
        self.assertEqual(data["stats"]["unchanged_edits"], [0])
        self.assertEqual(data["stats"]["unchanged_notes"], 2)
        self.assertEqual(data["stats"]["files"][0]["excluded_notes"], 1)
        for field in ("notes_generated", "cards_generated", "original_notes"):
            self.assertEqual(data["stats"][field], 0)
        for field in ("files", "download_urls", "preview", "reference", "package_scope"):
            self.assertFalse(data[field])
        for hidden in ("1.7", "10A", "hidden"):
            self.assertNotIn(hidden, str(data))
        self.assertEqual(before, set((self.root / "output").iterdir()))
        actual = send(edits=json.dumps({"2": None})).get_json()
        self.assertNotIn("no_changes", actual)
        self.assertEqual(actual["stats"]["notes_generated"], 1)
        self.assertIn("apkg", actual["files"])

    def test_editor_can_read_only_the_rechecked_target_of_a_renamed_pending_draft(self):
        old = "问：bank？答：银行\n问：light？答：光线\n问：run？答：奔跑"
        before = "问：bank？答：河岸\n问：run？答：经营"
        package = self.download(self.client.post("/upload", data=dict(text=old)).get_json(), "apkg")
        reads = "/editor/draft-answers"
        edits = {"0": dict(front="light？", back="浅色"), "1": dict(front="run？", back="运行")}

        def send(path, use_package=False, proof=None, **opts):
            data = dict(text=before, update_answers="true", edits=json.dumps(edits),
                        draft_reviews=json.dumps({"0": None, "1": None}), full_preview="1")
            if use_package:
                data.update(previous_pdf=(io.BytesIO(package), "旧.apkg"), changes_only="true")
                if proof:
                    data["previous_original"] = (io.BytesIO(proof.encode()), "核对.txt")
            else:
                data["previous_pdf"] = (io.BytesIO(old.encode()), "原稿.txt")
            return self.client.post(path, data={**data, **opts})

        initial = set((self.root / "output").iterdir())
        for use_package, proof in ((False, None), (True, old), (True, None), (True, "问：bank？答：银行")):
            args = use_package, proof
            blocked = send("/upload", *args).get_json()
            self.assertEqual(blocked["field"], "draft_answer")
            for route in ("/upload", "/check"):
                result = send(route, *args)
                self.assertEqual(result.status_code, 400)
                self.assertNotIn("光线", str(result.get_json()))
                self.assertNotIn("银行", str(result.get_json()))
            reply = send(reads, *args)
            self.assertTrue(reply.cache_control.no_store)
            info = reply.get_json()
            self.assertNotIn("银行", str(info))
            self.assertNotIn("奔跑", str(info))
            self.assertNotIn("files", info)
            key = blocked["draft_reviews"]["0"]
            if not use_package or proof == old:
                self.assertEqual(set(info["targets"]), {key})
                self.assertEqual(info["targets"][key]["back"], "光线")
            else:
                self.assertEqual(info["targets"], {})
            cleared = send(reads, *args, draft_reviews=json.dumps(blocked["draft_reviews"])).get_json()
            self.assertEqual(cleared["targets"], {})
        self.assertEqual(self.client.post(reads, data=dict(text=old)).status_code, 400)
        self.assertEqual(set((self.root / "output").iterdir()), initial)

    def test_unbound_draft_overwrites_require_confirmation_against_original_files_too(self):
        from test_pdf_recovery import SCAN, synthetic_pdf

        source = "问：bank？答：河岸\n问：apple？答：苹果\n城市 {{c2::台北}}，洲名 {{c5::亚洲}}"
        for ext, value in (("txt", "问：bank？答：银行"), ("csv", "bank？,银行"),
                           ("tsv", "bank？\t银行"), ("pdf", "问：bank？答：银行")):
            def send(route="/upload", *, prior=value, back="河畔", review=None, **opts):
                data = dict(text=source, update_answers="true", full_preview="1",
                            edits=json.dumps({"0": dict(front="bank？", back=back)}),
                            draft_reviews=json.dumps({"0": review}))
                if ext == "pdf":
                    data["previous_page_texts"] = json.dumps([dict(file=1, page=1, text=prior)])
                    content = synthetic_pdf([SCAN])
                else:
                    content = prior.encode("utf-8")
                data["previous_pdf"] = (io.BytesIO(content), "旧." + ext)
                return self.client.post(route, data={**data, **opts})

            with self.subTest(ext=ext):
                result = send("/check")
                self.assertEqual(result.status_code, 400)
                blocked = result.get_json()
                self.assertEqual((blocked["field"], blocked["note_index"]), ("draft_answer", 0))
                key = blocked["draft_reviews"]["0"]
                self.assertNotIn("银行", str(blocked))
                self.assertNotIn("河畔", str(blocked))
                pending = send()
                self.assertEqual(pending.status_code, 400)
                self.assertEqual(pending.get_json()["draft_reviews"], {"0": key})
                self.assertNotIn("files", pending.get_json())
                self.assertEqual(send(review=key, back="堤岸").status_code, 400)
                self.assertEqual(send(review=key, prior=value.replace("银行", "钱庄")).status_code, 400)
                approved = send(review=key).get_json()
                self.assertEqual(approved["stats"]["answers_revised"], 1)
                self.assertNotIn("draft_reviews", approved)
                self.assertEqual(send(separate_answers="[0]").get_json()["preview"][0]["answer_status"], "separate")
                self.assertEqual(send(export_indices="[1,2]").get_json()["stats"]["notes_generated"], 2)
                for exact in ("河岸", "河畔"):
                    response = send(prior=value.replace("银行", exact))
                    self.assertEqual(response.status_code, 200)
                    self.assertNotIn("draft_reviews", response.get_json())
                self.assertEqual(send(update_answers="false").status_code, 400)

    def test_draft_number_repair_must_restore_a_displaced_answer_not_just_an_unrelated_blank(self):
        prior = "读数 {{c2::10 nC}}、{{c7::20 nC}}，定值 {{c8::50 nC}}"
        source = "读数 {{c2::20nC}}、{{c7::10nC}}，定值 {{c8::50nC}}"

        def revise(a, b):
            front = "读数 {{c2::" + a + "}}、{{c7::" + b + "}}，定值 {{c8::50nC}}"
            return self.client.post("/check", data=dict(
                text=source, previous_pdf=(io.BytesIO(prior.encode()), "旧稿.txt"),
                update_cloze_answers="true", draft_reviews='{"0":null}',
                edits=json.dumps({"0": dict(front=front, back="")})))

        self.assertEqual(revise("10nC", "21nC").status_code, 200)
        self.assertEqual(revise("30nC", "20nC").status_code, 200)
        unsure = revise("30nC", "40nC")
        self.assertEqual(unsure.status_code, 400)
        self.assertEqual(unsure.get_json()["field"], "draft_answer")
        self.assertIn("复习记录", revise("30nC", "10nC").get_json()["error"])

    def test_mixed_draft_checks_each_inferred_cloze_without_disclosing_its_answers(self):
        old = ("词义 bank {{c2::银行::名词}}，又作 {{c2::银行机构}}\n问：light？答：光线\n"
               "两地 {{c3::台北}} 与 {{c8::巴黎}}")
        source = old.replace("银行机构", "堤岸").replace("银行", "河岸").replace("光线", "明亮")
        package = self.download(self.client.post("/upload", data=dict(text=old)).get_json(), "apkg")
        edits = {"0": dict(front=source.splitlines()[0].replace("河岸", "河畔"), back=""),
                 "1": dict(front="light？", back="浅色"),
                 "2": dict(front="两地 {{c3::台中}} 与 {{c8::巴黎}}", back="")}

        def send(path="/upload", keys=None, **opts):
            data = dict(text=source, previous_pdf=(io.BytesIO(package), "旧.apkg"),
                        previous_original=(io.BytesIO(old.encode()), "核对.txt"), changes_only="true",
                        full_preview="1", update_answers="true", update_cloze_answers="true",
                        edits=json.dumps(edits), draft_reviews=json.dumps(keys or dict.fromkeys(edits)))
            return self.client.post(path, data={**data, **opts})

        first = send("/check")
        self.assertEqual(first.status_code, 400)
        keys = first.get_json()["draft_reviews"]
        self.assertEqual(set(keys), {"0", "1"})  # 第三条原稿完整命中，不是仅凭题干推断。
        self.assertEqual(send().get_json()["draft_reviews"], keys)
        self.assertEqual(send("/editor/draft-answers").get_json()["targets"], {})
        for private in ("银行", "光线", "河畔", "台北"):
            self.assertNotIn(private, str(first.get_json()))
        self.assertEqual(send(card_limit="1").get_json()["draft_reviews"], {"0": keys["0"]})
        self.assertEqual(send(export_indices="[1]").get_json()["draft_reviews"], {"1": keys["1"]})
        self.assertEqual(send(keys={"0": keys["1"], "1": keys["1"]}).get_json()["note_index"], 0)
        approved = send(keys=keys).get_json()
        self.assertEqual(approved["stats"]["matched_changes"], 3)
        self.assertNotIn("draft_reviews", approved)
        self.assertNotIn("河畔", str(approved))
        edits["0"]["back"] = "补充说明"
        self.assertEqual(set(send(keys=keys).get_json()["draft_reviews"]), {"0"})
        self.assertEqual(send(keys=keys, separate_answers="[0]").get_json()["stats"]["matched_changes"], 2)
        edits["0"]["front"] = old.splitlines()[0]
        edits["0"]["back"] = ""
        self.assertEqual(send(keys=keys).get_json()["stats"]["matched_changes"], 2)
        edits["2"]["front"] = "两地 {{c3::巴黎}} 与 {{c8::台北}}"
        self.assertIn("复习记录", send(keys=keys).get_json()["error"])

    def test_draft_review_only_checks_exported_inferred_revisions_and_is_bound_to_both_versions(self):
        old = "问：bank？答：银行\n问：light？答：光"
        source = "问：apple？答：苹果\n问：light？答：明亮\n问：bank？答：河岸\n城市 {{c2::台北}}，洲名 {{c5::亚洲}}。"
        previous = self.download(self.client.post("/upload", data=dict(text=old)).get_json(), "apkg")
        edits = {"1": dict(front="light？", back="浅色"), "2": dict(front="bank？", back="河畔")}

        def send(path="/upload", reviews=None, package=previous, **options):
            data = dict(text=source, update_answers="true", changes_only="true", full_preview="1",
                        previous_pdf=(io.BytesIO(package), "旧.apkg"), edits=json.dumps(edits),
                        draft_reviews=json.dumps(reviews if reviews is not None else {"1": None, "2": None}))
            return self.client.post(path, data={**data, **options})

        before = set((self.root / "output").iterdir())
        pending = send("/check").get_json()["draft_reviews"]
        self.assertEqual(set(pending), {"1", "2"})
        blocked = send()
        self.assertEqual(blocked.status_code, 400)
        self.assertEqual(blocked.get_json()["draft_reviews"], pending)
        self.assertEqual(blocked.get_json()["note_index"], 1)
        self.assertNotIn("银行", str(blocked.get_json()))
        self.assertNotIn("光", str(blocked.get_json()))
        for value in ("", "[]", "{}", '{"-1":null}', '{"2":true}', '{"1":"x"}'):
            self.assertEqual(send(draft_reviews=value).status_code, 400)
        self.assertEqual(set((self.root / "output").iterdir()), before)
        self.assertEqual(send(card_limit="1").get_json()["stats"]["notes_generated"], 1)
        self.assertEqual(send(card_limit="2").get_json()["draft_reviews"], {"1": pending["1"]})
        self.assertEqual(send(export_indices="[2]").get_json()["draft_reviews"], {"2": pending["2"]})
        self.assertEqual(send(reviews={"1": pending["1"], "2": pending["1"]}).get_json()["note_index"], 2)
        result = send(reviews=pending).get_json()
        self.assertEqual(result["stats"]["matched_changes"], 2)
        self.assertNotIn("draft_reviews", result)

        # 同一张旧卡若已被改过，之前的确认不能授权再覆盖。
        changed = self.client.post("/upload", data=dict(
            text=old.replace("银行", "金融机构"), previous_pdf=(io.BytesIO(previous), "旧.apkg"),
            update_answers="true")).get_json()
        self.assertEqual(changed["stats"]["matched_changes"], 1)
        stale = send(reviews=pending, package=self.download(changed, "apkg"))
        self.assertEqual(stale.status_code, 400)
        self.assertEqual(set(stale.get_json()["draft_reviews"]), {"2"})
        edits["1"]["back"] = "光"
        edits["2"]["back"] = "河堤"
        self.assertEqual(set(send(reviews=pending).get_json()["draft_reviews"]), {"2"})
        self.assertEqual(send(separate_answers="[2]").get_json()["stats"]["matched_changes"], 0)

    def test_changes_only_reports_verified_manual_positions_without_exporting_skipped_answers(self):
        old = "问：bank？答：银行\n问：bank？答：河岸\n问：color？答：颜色\n位置 {{c2::北方}}"
        current = "问：apple？答：苹果\n问：bank？答：堤岸\n问：color？答：颜色\n位置 {{c2::新值}}\n问：私题？答：机密"
        previous = self.download(self.client.post("/upload", data=dict(text=old)).get_json(), "apkg")
        exact = dict(front="bank？", back="河岸")
        edits = {"1": exact, "3": dict(front="位置 {{c2::北方}}", back=""), "4": None}

        def send(path="/upload", **opts):
            data = dict(text=current, previous_pdf=(io.BytesIO(previous), "旧.apkg"), changes_only="true",
                        full_preview="1", card_limit="1", update_answers="true", edits=json.dumps(edits))
            result = self.client.post(path, data={**data, **opts})
            self.assertEqual(result.status_code, 200, result.get_json())
            return result.get_json()

        first = send()
        self.assertEqual(first["stats"]["unchanged_edits"], [1, 3])
        key = first["stats"]["draft_answer_keys"]["1"]
        self.assertRegex(key, r"^[a-f0-9]{128}$")
        self.assertEqual(first["stats"]["draft_answer_keys"], {"1": key})
        self.assertEqual(first["stats"]["unchanged_notes"], 3)
        self.assertEqual([n["index"] for n in first["preview"]], [0])
        self.assertNotIn("limited_bases", first["stats"])
        for other in (send("/check"), send(full_preview="0"), send(export_indices="[0,1,3]")):
            self.assertNotIn("unchanged_edits", other["stats"])
            self.assertNotIn("draft_answer_keys", other["stats"])
        for other in (send(separate_answers="[1]"), send(update_answers="false")):
            self.assertNotIn("draft_answer_keys", other["stats"])
        edits["1"] = dict(front="bank？", back="河堤")
        limited = send(matched_edits=json.dumps({"1": exact}))
        self.assertEqual(limited["stats"]["unchanged_edits"], [3])
        self.assertEqual(limited["stats"]["limited_bases"], [1])
        self.assertEqual(limited["stats"]["draft_answer_keys"], {"1": key})
        restored = send(restored_edits=json.dumps({"1": exact}), card_limit="0")
        self.assertEqual(restored["stats"]["draft_answer_keys"], {"1": key})
        self.assertEqual(limited["stats"]["files"][0]["limited_notes"], 1)
        self.assertNotIn("limited_bases", send()["stats"])
        self.assertNotIn("limited_bases", send(separate_answers="[1]")["stats"])
        for batch in (first, limited):
            self.assertEqual(batch["reference"]["count"], 5)
            self.assertEqual(batch["stats"]["previous_matches"], 0)
            with ZipFile(io.BytesIO(self.download(batch, "apkg"))) as archive:
                raw = b"".join(archive.read(name) for name in archive.namelist())
            for value in ("银行", "河岸", "河堤", "北方", "机密"):
                self.assertNotIn(value, str(batch))
                self.assertNotIn(value.encode(), raw)
            self.assertNotIn(b"unchanged_edits", raw)
            self.assertNotIn(b"limited_bases", raw)
            self.assertNotIn(key.encode(), raw)

    def test_restored_old_meaning_cannot_overwrite_a_single_different_answer(self):
        from core.package_index import recover_reference

        def package(text):
            result = self.client.post("/upload", data=dict(text=text, bidirectional="true")).get_json()
            path = self.root / "output" / result["files"]["apkg"]
            return (path.name, path.read_bytes()), ("旧.ankiref", recover_reference([path], compact=True)[0])

        both = package("问：bank？答：银行\n问：bank？答：河岸")
        bank = package("问：bank？答：银行")
        shore = package("问：bank？答：河岸")
        exact = json.dumps({"1": dict(front="bank？", back="河岸")})
        edited = json.dumps({"1": dict(front="bank？", back="河畔")})

        def send(source, path="/upload", **opts):
            name, contents = source
            data = dict(text="问：apple？答：苹果\n问：bank？答：堤岸", bidirectional="true",
                        previous_pdf=(io.BytesIO(contents), name), update_answers="true",
                        edits=exact, full_preview="1", changes_only="true")
            return self.client.post(path, data={**data, **opts})

        key = send(both[0]).get_json()["stats"]["draft_answer_keys"]["1"]
        checks = dict(answer_checks=json.dumps({"1": key}))
        before = set((self.root / "output").iterdir())
        for path in ("/check", "/upload"):
            for wrong in bank:
                for change in ({}, dict(edits=edited, restored_edits=exact)):
                    response = send(wrong, path, **checks, **change, card_limit="1")
                    self.assertEqual(response.status_code, 400, response.get_json())
                    error = response.get_json()
                    self.assertEqual((error["note_index"], error["field"]), (1, "back"))
                    self.assertIn("旧答", error["error"])
                    self.assertNotIn("银行", str(error))
                    self.assertNotIn("files", error)
            # 即使标识吻合，只有核对键、没有原完整题答也不能授权改写。
            self.assertEqual(send(shore[0], path, **checks, edits=edited).status_code, 400)
            for invalid in (None, [], {}, {"2": key}, {"1": 1}, {"1": "0" * 128}, {"1": key[:-1]}):
                self.assertEqual(send(both[0], path, answer_checks=json.dumps(invalid)).status_code, 400)
        self.assertEqual(before, set((self.root / "output").iterdir()))
        for source in (*both, *shore):
            same = send(source, **checks).get_json()
            self.assertEqual(same["stats"]["unchanged_edits"], [1])
            changed = send(source, **checks, edits=edited, restored_edits=exact).get_json()
            self.assertEqual(changed["stats"]["restored_matches"], [1])
            self.assertEqual(changed["stats"]["matched_changes"], 1)
            self.assertNotIn(key, str(changed["preview"]))
            self.assertNotIn("河岸", str(changed))

    def test_changes_only_uses_final_edits_and_never_broadens_a_selection(self):
        text = "Q: Shared? A: old\nQ: Private? A: unchanged\nQ: Edit? A: first"
        first = self.download(self.client.post("/upload", data=dict(text=text)).get_json(), "apkg")

        def send(route, **extra):
            data = dict(text=text + "\nQ: Extra? A: new", previous_pdf=(io.BytesIO(first), "first.apkg"),
                        full_preview="1", changes_only="on", update_answers="true")
            data.update(extra)
            return self.client.post(route, data=data)

        for route in ("/check", "/upload"):
            for bad in ("maybe", ["true", "false"]):
                self.assertEqual(send(route, changes_only=bad).status_code, 400)
            self.assertEqual(self.client.post(route, data=dict(text=text, changes_only="1")).status_code, 400)
            res = send(route, export_indices="[0,1,2]", card_limit=1,
                       edits=json.dumps({"2": {"front": "Edit?", "back": "corrected"}, "3": None}))
            self.assertEqual(res.status_code, 200, res.get_json())
            stats = res.get_json()["stats"]
            self.assertEqual((stats["unchanged_notes"], stats["matched_changes"], stats["notes_generated"]), (2, 1, 1))
        self.assertEqual(res.get_json()["package_scope"], ["changes", "selection"])
        self.assertEqual([row["index"] for row in res.get_json()["preview"]], [2])
        self.assertEqual(send("/editor").status_code, 400)
        self.assertEqual(send("/upload", export_indices="[0,1]").status_code, 422)
        self.assertEqual(send("/check", changes_only="false", card_limit=1).get_json()["stats"]["previous_matches"], 1)

    def test_selection_reference_continues_only_importable_edits_without_disclosing_other_notes(self):
        from core.package_index import INDEX_FILE, fingerprint

        def export(text, previous=None, **options):
            data = {"text": text, **options}
            if previous:
                data["previous_pdf"] = (io.BytesIO(previous[0]), previous[1])
                data["update_answers"] = "true"
            response = self.client.post("/upload", data=data)
            self.assertEqual(response.status_code, 200, response.get_json())
            return response.get_json()

        before = "问：私有旧题？答：旧值\n问：保留？答：不变"
        current = before.replace("旧值", "新值") + "\n问：公开？答：初稿\n问：私有排除？答：机密\n问：超限？答：其它"
        old = self.download(export(before), "apkg")
        edits = {"2": {"front": "公开？", "back": "修正"}, "3": None}
        with patch("core.anki_exporter.time", return_value=1750000002):
            data = export(current, (old, "v1.apkg"), export_indices="[2]", card_limit=4, edits=json.dumps(edits))
        self.assertEqual(data["package_scope"], ["selection", "limited"])
        self.assertEqual(list(data["files"]), ["apkg"])
        self.assertEqual(data["stats"]["notes_generated"], 1)
        self.assertEqual(data["stats"]["answers_revised"], 0)
        small = self.download(data, "apkg")
        with ZipFile(io.BytesIO(small)) as archive:
            index = json.loads(archive.read(INDEX_FILE))
            self.assertEqual(index["scope"], data["package_scope"])
            self.assertEqual(len(index["notes"]), 1)
            for member in archive.namelist():
                for value in ("旧值", "新值", "机密", "私有", "超限", fingerprint("私有旧题？")):
                    self.assertNotIn(value.encode(), archive.read(member))
        ref = data["reference"]
        self.assertEqual(ref["count"], 3)
        self.assertEqual(data["files"]["apkg"][:-5] + ".ankiref", ref["filename"])
        guessed = data["download_urls"]["apkg"][:-5] + ".ankiref"
        self.assertEqual(self.client.get(guessed).status_code, 404)
        with self.client.get(ref["url"]) as response:
            self.assertTrue(response.cache_control.no_store)
            self.assertIn(ref["filename"], response.headers["Content-Disposition"])
            reference = response.get_data()
        self.assertEqual(len(json.loads(reference)["notes"]), 3)
        for term in ("初稿", "修正", "私有", "新值", fingerprint("私有排除？"), fingerprint("超限？")):
            self.assertNotIn(term.encode(), reference)
        for endpoint in ("/upload", "/check"):
            failure = self.client.post(endpoint, data={"text": current, "previous_pdf": (io.BytesIO(small), "v2.apkg")})
            self.assertEqual(failure.status_code, 422)
            self.assertIn(".ankiref", failure.get_json()["error"])
        later = export(current.replace("初稿", "修正"), (reference, "v2.ANKIREF"), full_preview="1")
        self.assertEqual(later["stats"]["previous_reference_count"], 3)
        self.assertEqual([r["previous_match"] for r in later["preview"]], [True, True, True, False, False])
        self.assertEqual(later["stats"]["answers_revised"], 1)
        self.assertEqual(later["reference"]["count"], 5)
        self.assertFalse(any(self.uploads.iterdir()))

    def test_limit_uses_full_batch_ids_but_never_shows_old_answers_or_matches_past_the_limit(self):
        from core.package_index import INDEX_FILE

        original = "问：超限？答：原答案"
        text = "A__B\tC\nA\tB__C\n超限？\t更新答案"

        def export(limit, reference=None, endpoint="/upload"):
            data = {"text": text, "card_limit": str(limit), "bidirectional": "true"}
            if reference:
                data.update(previous_pdf=(io.BytesIO(reference), "old.apkg"), update_answers="true")
            return self.client.post(endpoint, data=data).get_json()

        def entries(data):
            with ZipFile(io.BytesIO(self.download(data, "apkg"))) as archive:
                return json.loads(archive.read(INDEX_FILE))["notes"]

        old = self.client.post("/upload", data={"text": original, "bidirectional": "true"}).get_json()
        previous = self.download(old, "apkg")
        full = entries(export(0))
        self.assertEqual(len(full), 3)
        for reference in (None, previous):
            result = export(1, reference)
            self.assertEqual(entries(result), full[:1])
            self.assertEqual(result["stats"]["files"][0]["limited_notes"], 2)
        self.assertEqual((result["stats"]["previous_matches"], result["stats"]["answers_revised"]), (0, 0))
        editor = export(1, previous, "/editor")
        self.assertEqual(len(editor["notes"]), 1)
        self.assertEqual(editor["previous_answers"], {})

    def test_selection_rejects_empty_invalid_duplicate_or_excluded_indices(self):
        for indices in ("", "[]", "null", "{}", "[[0]]", "[0.0]", "[true]", "[-1]", "[0,0]", "[2]", "[0,1]"):
            with self.subTest(indices=indices):
                data = {"text": "问：甲？答：一\n问：乙？答：二", "export_indices": indices, "edits": '{"1":null}'}
                self.assertEqual(self.client.post("/upload", data=data).status_code, 400)
        data["export_indices"] = "[0]"
        self.assertEqual(self.client.post("/editor", data=data).status_code, 400)
        self.assertFalse(any((self.root / "output").glob("*")))

    def test_page_ranges_filter_only_current_pdfs_keep_sources_and_reject_partial_batches(self):
        def files():
            return [(io.BytesIO(DEMO.read_bytes()), "课本.pdf"), (io.BytesIO("问：文本？答：秘密".encode()), "追加.txt")]

        def extract(page):
            if "previous-" in Path(page.pdf.stream.name).name:
                return "问：保留？答：旧答" if page.page_number == 1 else ""
            return {1: "问：范围外？答：保密", 3: "问：保留？答：旧答", 5: "问：新增？答：乙"}.get(page.page_number, "")

        with patch("pdfplumber.page.Page.extract_text", extract):
            opts = {"file": files(), "pages": "5，3,5", "format": "all",
                    "previous_pdf": (io.BytesIO(DEMO.read_bytes()), "旧版.pdf")}
            result = self.client.post("/upload", data=opts).get_json()
            stats = result["stats"]
            self.assertEqual((stats["total_pages"], stats["selected_pages"], stats["previous_matches"]), (11, 2, 1))
            self.assertEqual([r["front"] for r in result["preview"]], ["保留？", "新增？", "文本？"])
            self.assertEqual([r["source"] for r in result["preview"]], ["课本.pdf · 第3页", "课本.pdf · 第5页", "追加.txt"])
            self.assertNotIn("范围外", str(result))
            bad = self.client.post("/upload", data={"file": files()[::-1], "pages": "12"})
            self.assertEqual(bad.status_code, 422)
            self.assertIn("课本.pdf", bad.get_json()["error"])
            self.assertFalse(list(self.uploads.iterdir()))
            self.assertEqual(len(list((self.root / "output").iterdir())), 3)

    def test_range_in_one_pdf_makes_a_mixed_batch_partial_and_keeps_omitted_notes_out(self):
        from core.package_index import fingerprint

        def generate(spec, previous=None):
            options = {"file": [(io.BytesIO(DEMO.read_bytes()), "甲.pdf"), (io.BytesIO(b"x\ty"), "词.tsv"),
                                (io.BytesIO(DEMO.read_bytes()), "乙.pdf")], "pages": spec}
            if previous:
                options["previous_pdf"] = (io.BytesIO(previous[0]), previous[1])
            return self.client.post("/upload", data=options)

        def extract(page):
            return f"问：第{page.page_number}题？答：内容"

        with patch("pdfplumber.page.Page.extract_text", extract):
            small = generate("1|2").get_json()
            self.assertEqual(small["package_scope"], ["pages"])
            self.assertEqual(small["reference"]["count"], 3)
            with self.client.get(small["reference"]["url"]) as response:
                ref = response.get_data()
            self.assertNotIn(fingerprint("第3题？").encode(), ref)
            failed = generate("*|3", (self.download(small, "apkg"), "small.apkg"))
            self.assertEqual(failed.status_code, 422)
            self.assertIn("选页", failed.get_json()["error"])
            larger = generate("*|3", (ref, "small.ankiref")).get_json()
            self.assertEqual(larger["package_scope"], ["pages"])
            self.assertEqual(larger["stats"]["previous_matches"], 3)
            self.assertEqual(larger["reference"]["count"], 12)
            full = generate("*|1-11").get_json()
            self.assertFalse(full["package_scope"])
            self.assertIsNone(full["reference"])

    def test_reference_pages_control_answer_matching_and_validation_independently(self):
        def data(spec):
            return {"text": "问：题目？答：新答案\n问：词汇？答：译文", "previous_pages": spec,
                    "previous_pdf": [(io.BytesIO(DEMO.read_bytes()), "旧版.pdf"),
                                     (io.BytesIO("词汇？\t译文".encode()), "词汇.tsv")], "update_answers": "true"}

        def extract(page):
            return {1: "问：题目？答：另一答", 3: "问：题目？答：原答案"}.get(page.page_number, "")

        with patch("pdfplumber.page.Page.extract_text", extract):
            result = self.client.post("/upload", data=data("3")).get_json()
            stats = result["stats"]
            self.assertEqual((stats["previous_pages"], stats["previous_matches"], stats["answers_revised"]), ("3", 2, 1))
            self.assertNotIn("原答案", str(result))
            self.assertNotIn("另一答", str(result))
            old = self.client.post("/editor", data=data("3")).get_json()["previous_answers"]
            self.assertEqual(old["0"]["back"], "原答案")
            self.assertEqual(self.client.post("/upload", data=data("")).get_json()["stats"]["answers_ambiguous"], 1)
            invalid = self.client.post("/upload", data=data("12"))
            self.assertEqual(invalid.status_code, 422)
            self.assertIn("旧版对照失败", invalid.get_json()["error"])
            self.assertEqual(len(list((self.root / "output").iterdir())), 2)
            missing = self.client.post("/upload", data={"text": "问：题目？答：答案", "previous_pages": "3"})
            self.assertEqual(missing.status_code, 400)
            self.assertIn("旧版 PDF", missing.get_json()["error"])

    def test_deck_hierarchy_is_checked_before_upload_and_normalized_for_anki(self):
        invalid = self.upload(content=b"bad", deck_name="语言::::法语", format="all")
        self.assertEqual(invalid.status_code, 400)
        self.assertEqual(invalid.get_json()["field"], "deck_name")
        self.assertIn("牌组名称", invalid.get_json()["error"])
        self.assertFalse((self.root / "output").exists())
        valid = self.client.post("/upload", data={"text": "问：城市？答：巴黎", "deck_name": "语言 :: 法语"})
        self.check_deck(valid.get_json(), "语言::法语")

    def test_blank_limit_exports_all_notes_without_reverse_cards(self):
        result = self.upload().get_json()
        self.assertGreater(result["stats"]["notes_generated"], 6)
        # 示例中决策树的优点与缺点是同一条笔记中的两个填空编号。
        self.assertEqual(result["stats"]["notes_generated"] + 1, result["stats"]["cards_generated"])
        self.assertFalse(any(note["bidirectional"] for note in result["preview"]))
        self.check_deck(result, "学习卡片")
        with closing(sqlite3.connect(self.root / "collection.anki2")) as conn:
            [(fields, ordinal)] = conn.execute(
                "SELECT flds, ord FROM cards JOIN notes ON notes.id = cards.nid WHERE ord > 0"
            ).fetchall()
            self.assertEqual(ordinal, 1)
            self.assertIn("决策树的优点是{{c1::易于理解和解释}}，缺点是{{c2::容易过拟合}}", fields)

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

    def test_batch_counts_sources_duplicates_exclusions_and_global_limit(self):
        common = "共有{{c1::甲}}与{{c3::乙}}"

        def extract_text(page):
            if Path(page.pdf.stream.name).stem == "0":
                return common
            return common + "\n其次{{c1::丙}}\n最后{{c2::丁}}"

        def batch(**options):
            files = [(io.BytesIO(DEMO.read_bytes()), name) for name in ("甲卷.pdf", "乙卷.pdf")]
            return self.upload(file=files, format="all", card_limit="2", **options).get_json()

        with patch("pdfplumber.page.Page.extract_text", extract_text):
            result = batch()
            edited = batch(edits='{"0":null}')
        rows = result["stats"]["files"]
        self.assertEqual([row["notes_generated"] for row in rows], [1, 1])
        # 一份 11 页的材料每页都返回相同的合成内容。第二份还有一条跨文件重复。
        self.assertEqual([row["duplicate_notes"] for row in rows], [10, 3 * 10 + 1])
        self.assertEqual([row["limited_notes"] for row in rows], [0, 1])
        self.assertEqual(result["stats"]["total_pages"], 22)
        self.assertEqual(result["stats"]["cards_generated"], 3)
        self.check_deck(result, "学习卡片")
        self.assertEqual(edited["stats"]["files"][0]["excluded_notes"], 1)
        self.assertEqual(edited["stats"]["notes_generated"], 1)
        self.assertEqual(edited["stats"]["cards_generated"], 1)
        [note] = json.loads(self.download(edited, "flashcards"))
        self.assertEqual(note["source"], "乙卷.pdf · 第1页")
        self.assertEqual(note["back"], "其次丙")

    def test_bad_file_in_batch_is_reported_without_exporting_a_partial_deck(self):
        for name, status in (("损坏.pdf", 422), ("错误.doc", 400)):
            files = [(io.BytesIO(DEMO.read_bytes()), "正常.pdf"), (io.BytesIO(b"broken"), name)]
            response = self.upload(file=files)
            self.assertEqual(response.status_code, status)
            if status == 422:
                self.assertIn(name, response.get_json()["error"])
        self.assertFalse((self.root / "output").exists())

    def test_invalid_text_materials_do_not_export_the_good_rows_of_a_batch(self):
        for name, data, message in [
                ("编码.TXT", b"\xff", "UTF-8"), ("二进制.tsv", b"q\0\ta\0", "UTF-8"),
                ("引号.csv", b'a,"b\n', "第 1 行"), ("过长.txt", b"x" * 99999, "10 万")]:
            files = [(io.BytesIO(b"q\ta"), "正常.tsv"), (io.BytesIO(data), name)]
            response = self.upload(file=files)
            self.assertEqual(response.status_code, 422)
            self.assertIn(name, response.get_json()["error"])
            self.assertIn(message, response.get_json()["error"])
            self.assertFalse(any(self.uploads.glob("*")))
        self.assertFalse((self.root / "output").exists())

    def test_mixed_text_uploads_keep_line_numbers_sources_and_edits(self):
        def batch(**fields):
            files = [(io.BytesIO(body.encode("utf-8-sig")), name) for name, body in [
                ("题库.TXT", "问：首题？答：甲"), ("词汇.csv", 'Front,Back\n首题？,甲\n"二,题","乙\n丙"'),
                ("多空.tsv", "{{c2::隐藏}}和{{c5::答案}}\t补充\n漏答\t")]]
            return self.upload(file=files, format="all", text="问：末题？答：丁", **fields).get_json()

        result = batch()
        rows = result["stats"]["files"]
        self.assertEqual([row["text_lines"] for row in rows], [1, 4, 2, 1])
        self.assertEqual(result["stats"]["text_lines"], 8)
        self.assertEqual(rows[1]["duplicate_notes"], 1)
        self.assertTrue(rows[2]["issues"][0].startswith("第 2 行"))
        self.assertNotIn("隐藏", str(result))
        self.assertEqual(result["stats"]["cards_generated"], 5)
        notes = batch(endpoint="/editor")["notes"]
        self.assertEqual(notes[1]["back"], "乙\n丙")
        edits = {"0": None, "1": {"front": "二题", "back": "修订"}}
        updated = batch(edits=json.dumps(edits))
        records = json.loads(self.download(updated, "flashcards"))
        self.assertEqual([row["source"] for row in records], ["词汇.csv", "多空.tsv", "粘贴文本"])
        self.assertEqual(records[0]["back"], "修订")
        self.assertFalse(any(self.uploads.glob("*")))

    def test_previous_text_is_validated_separately_and_does_not_disclose_the_old_answer(self):
        for content, message in [(b"\xff", "UTF-8"), (b"x" * 100001, "10 万"),
                                 ("问：缺答保密".encode(), "第 1 行")]:
            data = {"text": "问：当前题？答：保密", "previous_pdf": (io.BytesIO(content), "旧题.txt")}
            response = self.client.post("/upload", data=data)
            self.assertEqual(response.status_code, 422)
            error = response.get_json()["error"]
            self.assertIn("旧题.txt", error)
            self.assertIn(message, error)
            self.assertNotIn("保密", error)
            self.assertFalse(any(self.uploads.glob("*")))
        self.assertFalse((self.root / "output").exists())

    def test_previous_pdf_must_be_readable_and_never_serves_as_current_input(self):
        for data, code in [
                ({}, 400), ({"text": "Q: One? A: 1", "format": "flashcards"}, 400),
                ({"text": "Q: One? A: 1"}, 422)]:
            response = self.client.post("/upload", data=dict(data, previous_pdf=(io.BytesIO(b"bad"), "旧版.pdf")))
            self.assertEqual(response.status_code, code)
            if code == 422:
                self.assertIn("旧版.pdf", response.get_json()["error"])
            self.assertFalse(any(self.uploads.glob("*")))
        self.assertFalse((self.root / "output").exists())

    @unittest.skipUnless(find_spec("anki"), "需要可选的 Anki Python 后端")
    def test_newer_answer_does_not_replace_local_templates_on_default_import(self):
        from time import time
        from anki.collection import Collection, ImportAnkiPackageRequest, ImportAnkiPackageOptions

        def build(answer, previous=None):
            data = {"text": "问：练习？答：" + answer + "\n城市是{{c1::巴黎}}。", "bidirectional": "true"}
            if previous:
                data.update(previous_pdf=(io.BytesIO(previous.read_bytes()), "此前.apkg"), update_answers="true")
            # 修订版晚于库内手工定制的时间，不能因此把模板也当作新版。
            with patch("core.anki_exporter.time", return_value=int(time()) + (60 if previous else -60)):
                result = self.client.post("/upload", data=data)
            self.assertEqual(result.status_code, 200)
            return self.root / "output" / result.get_json()["files"]["apkg"]

        first = build("旧答案")
        with closing(Collection(str(self.root / "templates.anki2"))) as col:
            def apply(path):
                col.import_anki_package(ImportAnkiPackageRequest(
                    package_path=str(path), options=ImportAnkiPackageOptions()))
                self.assertEqual((col.note_count(), col.card_count()), (2, 3))
                return col.db.all("select id, guid, mid from notes order by id")

            identities = apply(first)
            for _, _, mid in identities:
                model = col.models.get(mid)
                model["css"] += "\n.my-layout { font-size: 27px; }"
                template = model["tmpls"][0]
                template["qfmt"] = '<div class="my-layout">' + template["qfmt"] + '</div>'
                col.models.update_dict(model)

            second = build("新答案", first)
            for _ in range(2):
                self.assertEqual(apply(second), identities)
                self.assertIn("新答案", col.get_note(identities[0][0]).fields)
                for _, _, mid in identities:
                    model = col.models.get(mid)
                    self.assertIn(".my-layout", model["css"])
                    self.assertIn('class="my-layout"', model["tmpls"][0]["qfmt"])

    @unittest.skipUnless(find_spec("anki"), "需要可选的 Anki Python 后端")
    def test_previous_package_reuses_actual_edited_notes_through_three_editions(self):
        from anki.collection import Collection, ImportAnkiPackageRequest, ImportAnkiPackageOptions

        def build(text, *, previous=None, updates=False, edits=None):
            data = {"text": text, "bidirectional": "true", "format": "all"}
            if previous:
                data["previous_pdf"] = (io.BytesIO(self.download(previous, "apkg")), "上次导出.APKG")
            if updates:
                data["update_answers"] = "true"
            if edits:
                data["edits"] = json.dumps(edits)
            result = self.client.post("/upload", data=data)
            self.assertEqual(result.status_code, 200, result.get_json())
            return result.get_json()

        revised = "问：首题？答：新答\n问：次题？答：原答\n四季{{c2::春}}和{{c5::秋}}\n问：排除？答：最后"
        change = {"front": "第二题？", "back": "手工修改"}
        with patch("core.anki_exporter.time", side_effect=[1750000001, 1750000002, 1750000003]):
            a = build("第一章 原始\n问：首题？答：旧答")
            b = build("第二章 改版\n" + revised, previous=a, updates=True, edits={"1": change, "3": None})
            c = build("第三章 新版\n问：另题？答：先排除\n" + revised, previous=b,
                      edits={"0": None, "2": change, "4": None})
        self.assertEqual(b["stats"]["answers_revised"], 1)
        self.assertTrue(c["stats"]["previous_package"])
        self.assertEqual(c["stats"]["previous_matches"], 3)
        self.assertEqual([item["previous_match"] for item in c["preview"]], [True, True, True])
        self.assertNotIn("手工修改", str(c))
        with closing(Collection(str(self.root / "three.anki2"))) as db:
            for data, expected in [(a, 1), (b, 3), (c, 3), (c, 3)]:
                package = self.root / "output" / data["files"]["apkg"]
                db.import_anki_package(ImportAnkiPackageRequest(package_path=str(package),
                                                               options=ImportAnkiPackageOptions()))
                self.assertEqual((db.note_count(), db.card_count()), (expected, expected * 2))
            fields = [db.get_note(n).fields for n in db.find_notes("")]
            self.assertTrue(all("第三章" in note[2] for note in fields))
            self.assertIn(["第二题？", "手工修改"], [note[:2] for note in fields])
        self.assertFalse(any(self.uploads.iterdir()))

    @unittest.skipUnless(find_spec("anki"), "需要可选的 Anki Python 后端")
    def test_restoring_chained_renames_in_reverse_order_keeps_both_imported_note_ids(self):
        from anki.collection import Collection, ImportAnkiPackageRequest, ImportAnkiPackageOptions

        originals = ["问：首都？答：巴黎", "问：法国首都？答：巴黎"]
        changes = [{"front": "法国首都？", "back": "巴黎"}, {"front": "法国最大城市？", "back": "巴黎"}]
        with closing(Collection(str(self.root / "rename.anki2"))) as db:
            old = None
            for order in [(0, 1), (1, 0), (0, 1)]:
                data = {"text": "\n".join(originals[i] for i in order), "bidirectional": "true",
                        "edits": json.dumps({str(pos): changes[i] for pos, i in enumerate(order)})}
                if old:
                    data["previous_pdf"] = (io.BytesIO(old), "原包.apkg")
                result = self.client.post("/upload", data=data).get_json()
                if old:
                    self.assertEqual(result["stats"]["previous_matches"], 2)
                package = self.root / "output" / result["files"]["apkg"]
                db.import_anki_package(ImportAnkiPackageRequest(package_path=str(package),
                                                               options=ImportAnkiPackageOptions()))
                self.assertEqual((db.note_count(), db.card_count()), (2, 4))
                current = {n: db.get_note(n).fields[:2] for n in db.find_notes("")}
                if old:
                    self.assertEqual(current, initial)
                else:
                    old = package.read_bytes()
                    initial = current

    def test_repaired_ocr_prompts_require_unchanged_answers_and_unique_unclaimed_old_qa(self):
        from core import AnkiCard, AnkiExporter
        from core.package_index import PackageIndex

        old = AnkiExporter()
        old.add_cards([AnkiCard(question, answer, kind, [], "") for question, answer, kind in [
            ("问 · 地名？", "京都", "qa"), ("问题，河名？", "旧答", "qa"),
            ("问· 多答？", "甲", "qa"), ("问· 多答？", "乙", "qa"),
            ("问. 版本？", "甲", "qa"), ("问题·版本？", "甲", "qa"),
            ("问·概念？", "释义", "concept"), ("问·保留？", "保留", "qa"),
            ("问·新版？", "旧", "qa"), ("问·冲突？", "同", "qa"), ("冲突？", "不同", "qa"),
        ]])
        path = self.root / "旧版.apkg"
        with patch("core.anki_exporter.time", return_value=1750000000):
            old.export(str(path))
        raw = ("问：地名？答：京都\n问：河名？答：新答\n问：多答？答：甲\n问：版本？答：甲\n"
               "问：概念？答：释义\n问：保留？答：保留\n问·保留？答：保留\n"
               "问：新版？答：旧\n问：新版？答：新\n问：冲突？答：同")

        def send(**options):
            body = dict(text=raw, previous_pdf=(io.BytesIO(path.read_bytes()), path.name),
                        repair_ocr_prompts="true")
            body.update(options)
            data = self.client.post("/upload", data=body)
            self.assertEqual(data.status_code, 200, data.get_json())
            return data.get_json()

        result = send()
        stats = result["stats"]
        # 旧问标仍在本批时，只有原样题可占用旧标识。
        self.assertEqual((stats["previous_matches"], stats["matched_changes"], stats["ocr_prompts_repaired"]),
                         (2, 1, 1))
        self.assertTrue(result["preview"][0]["previous_changed"])
        self.assertNotIn("source_conflicts", stats)
        one = send(export_indices="[0]")
        key = old.deck.notes[0].guid
        self.assertEqual(PackageIndex(self.root / "output" / one["files"]["apkg"]).guids, {key})
        for changed in ({"0": dict(front="地名？", back="新答")},
                        {"1": dict(front="地名？", back="另一个答案")}, {"0": None}):
            other = send(edits=json.dumps(changed))
            self.assertNotIn(key, PackageIndex(self.root / "output" / other["files"]["apkg"]).guids)
            self.assertEqual(other["stats"]["ocr_prompts_repaired"], 0)
        for invalid in ({"previous_pdf": None}, {"card_types": "cloze"}):
            data = self.client.post("/check", data=dict({"text": raw, "repair_ocr_prompts": "true",
                                                        "previous_pdf": (io.BytesIO(path.read_bytes()), path.name)},
                                                       **invalid))
            self.assertEqual(data.status_code, 400)
            self.assertIn("修正问标", data.get_json()["error"])

    def test_old_numbering_can_warn_about_a_missing_edit_but_never_identifies_the_note_alone(self):
        from core.package_index import PackageIndex

        old = "面积 {{c1::12 m²}} 与 {{c2::12㎡}}"
        raw = "面积 ___ 与 ___ 答案：12 m²、12㎡"
        edits = json.dumps({"0": dict(front=old, back="旧版手写说明")})
        with patch("core.anki_exporter.time", return_value=1750000000):
            initial = self.client.post("/upload", data=dict(text=old, edits=edits)).get_json()
        path = self.root / "output" / initial["files"]["apkg"]

        def compare(route, **extra):
            data = dict(text=raw, previous_pdf=(io.BytesIO(path.read_bytes()), "旧.apkg"), **extra)
            result = self.client.post(route, data=data)
            self.assertEqual(result.status_code, 200, result.get_json())
            return result.get_json()

        for route in ("/check", "/upload"):
            data = compare(route)
            self.assertEqual(data["stats"]["source_conflicts"], {"0": "duplicate"})
            self.assertEqual(data["stats"]["previous_matches"], 0)
            self.assertNotIn("旧版手写说明", str(data))
        other = PackageIndex(self.root / "output" / data["files"]["apkg"])
        self.assertTrue(other.guids.isdisjoint(PackageIndex(path).guids))
        restored = compare("/upload", edits=edits, blank_bases=json.dumps({"0": old}))
        self.assertNotIn("source_conflicts", restored["stats"])
        self.assertEqual(restored["stats"]["previous_matches"], 1)
        self.assertEqual(restored["stats"]["matched_changes"], 0)
        self.assertEqual(PackageIndex(self.root / "output" / restored["files"]["apkg"]).guids, PackageIndex(path).guids)

    def test_draft_origin_is_only_available_for_exact_automatic_blank_matches_in_the_editor(self):
        old = "单位 {{c1::MW}} 和 {{c1::mW}} 及 {{c2::MWh}} 与 {{c2::mWh}}"
        other = "单位 {{c1::MW}} 和 {{c2::mW}} 及 {{c3::MWh}} 与 {{c3::mWh}}"
        current = other.replace("c3::mWh", "c4::mWh")
        source = "单位 ___ 和 ___ 及 ___ 与 ___ 答案：MW、mW、MWh、mWh"
        data = self.client.post("/upload", data=dict(text=old)).get_json()
        package = self.download(data, "apkg")

        def compare(prior, text=source, route="/editor", **kwargs):
            response = self.client.post(route, data=dict(text=text, previous_pdf=prior, **kwargs))
            self.assertEqual(response.status_code, 200, response.get_json())
            return response.get_json()

        def explicit(text=old):
            return io.BytesIO(text.encode("utf8")), "旧题.txt"

        for prior in (explicit(), (io.BytesIO(package), "旧题.apkg")):
            editor = compare(prior)
            self.assertEqual(editor["blank_origins"], {"0": current})
            self.assertEqual(editor["notes"][0]["front"], old)
            self.assertNotIn("blank_origin", editor["notes"][0])
            self.assertNotIn("blank_choices", editor)
        for route in ("/check", "/upload"):
            self.assertNotIn("blank_origins", str(compare(explicit(), route=route)))
        for text in (old, source.replace("MW、", "GW、"), "问：练习？答：继续\n" + source):
            self.assertNotIn("blank_origins", compare(explicit(), text, card_limit="1"))
        self.assertNotIn("blank_origins", compare(explicit(old + "\n" + other)))
        self.assertNotIn("blank_origins", compare(explicit(current)))

    def test_editor_checks_the_package_numbering_even_without_answer_updates(self):
        prior = "面积 {{c1::12 m²}} 与 {{c2::12㎡}}"
        source = "面积 ___ 与 ___ 答案：12 m²、12㎡"
        with patch("core.anki_exporter.time", return_value=1750000000):
            old = self.client.post("/upload", data={"text": prior}).get_json()
        pkg = self.download(old, "apkg")

        def compare(route, **extra):
            form = dict(text=source, previous_pdf=(io.BytesIO(pkg), "旧.apkg"), **extra)
            return self.client.post(route, data=form).get_json()

        [note] = compare("/editor")["notes"]
        self.assertEqual((note["front"], note["cloze_count"]), (prior, 2))
        self.assertNotIn("blank_fronts", note)
        for route in ("/check", "/upload"):
            data = compare(route, edits=json.dumps({"0": dict(front=prior, back="核对后的说明")}))
            self.assertEqual(data["stats"]["cards_generated"], 2)
            self.assertEqual(data["stats"]["previous_matches"], 1)
            self.assertNotIn("blank_fronts", str(data))

    def test_draft_blank_bases_need_a_complete_historical_layout_of_an_unmatched_automatic_note(self):
        old = "面积 {{c1::12 m²}} 与 {{c2::12㎡}}"
        current = old.replace("c2", "c1")
        source = "面积 ___ 与 ___ 答案：12 m²、12㎡"
        [note] = self.client.post("/editor", data={"text": source}).get_json()["notes"]
        self.assertEqual(note["blank_fronts"], [old])
        edit = {"0": dict(front=old, back="手写说明")}

        def apply(raw, bases, edits=edit, **extra):
            return self.client.post("/upload", data=dict(text=raw, edits=json.dumps(edits),
                                                         blank_bases=json.dumps(bases), **extra))

        result = apply(source, {"0": old})
        self.assertEqual(result.status_code, 200, result.get_json())
        self.assertEqual(result.get_json()["stats"]["cards_generated"], 2)
        self.assertNotIn("blank_fronts", str(result.get_json()))
        for invalid in ([], {"1": old}, {"0": old.replace("12", "13")}, {"0": old.replace("c2", "c3")}, {"0": []}):
            self.assertEqual(apply(source, invalid).status_code, 400)
        self.assertEqual(apply(current, {"0": old}).status_code, 400)
        self.assertEqual(apply(source + "\n" + old, {"0": old}).status_code, 400)
        limited = source + "\n" + old
        [first] = self.client.post("/editor", data=dict(text=limited, card_limit="1")).get_json()["notes"]
        self.assertNotIn("blank_fronts", first)
        self.assertEqual(apply(limited, {"0": old}, card_limit="1").status_code, 400)
        self.assertEqual(apply(source, {"0": old}, {}).status_code, 400)
        self.assertEqual(apply(source, {"0": old}, {"0": dict(front=current, back="说明")}).status_code, 400)
        known = self.client.post("/upload", data={"text": source}).get_json()
        previous = (io.BytesIO(self.download(known, "apkg")), "旧.apkg")
        self.assertEqual(apply(source, {"0": old}, previous_pdf=previous).status_code, 400)

    def test_cloze_sentence_stop_requires_the_source_and_both_old_fields_including_hints(self):
        from core.package_index import PackageIndex, recover_reference

        first = "词义 {{c2::河边::地方}}，同义 {{c2::岸边}}，英文 {{c5::bank}}。"
        other, extra = "甲是 {{c5::甲。乙::括号。内}}。", "解析：测试补充"
        text = first + other + "\n" + extra
        table = f"Front\tBack\n{first}\t\n{other}\t{extra}\n".encode()

        def submit(route="/upload", **form):
            res = self.client.post(route, data=form)
            self.assertEqual(res.status_code, 200, res.get_json())
            return res.get_json()

        with patch("core.anki_exporter.time", return_value=1759900000):
            old = submit(file=(io.BytesIO(table), "旧.tsv"))
        pkg = self.root / "旧.apkg"
        pkg.write_bytes(self.download(old, "apkg"))
        ref = recover_reference([pkg], compact=True)[0]
        plain = submit("/editor", text=text)
        self.assertEqual([n["front"] for n in plain["notes"]], [first[:-1], other[:-1]])
        for raw, name in [(table, "旧.tsv"), (pkg.read_bytes(), pkg.name), (ref, "恢复.ankiref")]:
            def previous():
                return io.BytesIO(raw), name

            edited = submit("/editor", text=text, previous_pdf=previous())
            self.assertEqual(edited["batch_key"], plain["batch_key"])
            self.assertEqual([(n["front"], n["back"]) for n in edited["notes"]], [(first, ""), (other, extra)])
            self.assertTrue(all(n["restored_period"] for n in edited["notes"]))
            result = submit(text=text, update_cloze_answers="true", previous_pdf=previous())
            stats = result["stats"]
            self.assertEqual((stats["previous_matches"], stats["matched_changes"], stats["cards_generated"]), (2, 0, 3))
            for secret in ("河边", "岸边", "bank", "括号", "甲。乙", "测试补充"):
                self.assertNotIn(secret, str(result))
            revised = self.root / "output" / result["files"]["apkg"]
            self.assertEqual(PackageIndex(revised).guids, PackageIndex(pkg).guids)
            for nonmatch in (first[:-1], first[:-1] + ".", first.replace("地方", "提示"), first.replace("c5", "c6"),
                             first.replace("河边", "岸上"), first + "\n" + extra, other, other + "\n" + extra + "改",
                             other[:-1] + "\n" + extra):
                check = submit("/check", text=nonmatch, previous_pdf=previous())
                self.assertEqual(check["stats"]["previous_matches"], 0, (name, nonmatch))

        # 另一条成品已逐字命中时，不抢用标识。旧库已有两种写法时仍优先按原提取结果匹配。
        for reverse in (False, True):
            files = [(io.BytesIO(first.encode()), "文.txt"), (io.BytesIO(table), "旧.tsv")]
            result = submit(file=files[::-1] if reverse else files, previous_pdf=(io.BytesIO(pkg.read_bytes()), pkg.name))
            self.assertEqual([n["previous_match"] for n in result["preview"]],
                             [True, True, False] if reverse else [False, True, True])
            combined = self.download(result, "apkg")
            only = submit(text=first, previous_pdf=(io.BytesIO(combined), "两种.apkg"))
            self.assertEqual(only["stats"]["previous_matches"], 1)
            self.assertFalse(only["preview"][0]["front"].endswith("。"))

    def test_cloze_revision_can_use_a_verified_sentence_stop_but_not_choose_between_two_prompts(self):
        from core.package_index import PackageIndex, recover_reference

        old = "词义 {{c2::河边::地点}}，同义 {{c2::岸边}}，英文 {{c5::bank}}。"
        revised, other = old.replace("河边", "湖边"), old.replace("河边", "对岸")
        moved = old.replace("河边", "bank").replace("c5::bank", "c5::河边")

        def table(*lines):
            return ("Front\tBack\n" + "".join(row + "\t\n" for row in lines)).encode()

        def package(*lines):
            with patch("core.anki_exporter.time", return_value=1759900000):
                result = self.client.post("/upload", data={"file": (io.BytesIO(table(*lines)), "旧.tsv")})
            self.assertEqual(result.status_code, 200, result.get_json())
            return self.root / "output" / result.get_json()["files"]["apkg"]

        pkg = package(old)
        ref = recover_reference([pkg], compact=True)[0]
        plain = self.client.post("/editor", data={"text": revised}).get_json()
        for raw, name in ((table(old), "旧.tsv"), (pkg.read_bytes(), pkg.name), (ref, "旧.ankiref")):
            def request(text=revised, route="/upload", status=200, **options):
                form = dict(text=text, previous_pdf=(io.BytesIO(raw), name), update_cloze_answers="true")
                result = self.client.post(route, data={**form, **options})
                self.assertEqual(result.status_code, status, result.get_json())
                return result.get_json()

            editor = request(route="/editor")
            self.assertEqual(editor["batch_key"], plain["batch_key"])
            self.assertEqual(editor["notes"][0]["front"], revised)
            self.assertTrue(editor["notes"][0]["restored_period"])
            result = request()
            stats = result["stats"]
            self.assertEqual((stats["previous_matches"], stats["answers_revised"], stats["cards_generated"]), (1, 1, 2))
            self.assertEqual(PackageIndex(self.root / "output" / result["files"]["apkg"]).guids, PackageIndex(pkg).guids)
            for word in ("河边", "湖边", "岸边", "bank"):
                self.assertNotIn(word, str(result))
            self.assertEqual(request(update_cloze_answers="false")["stats"]["previous_matches"], 0)
            for route in ("/check", "/upload"):
                self.assertIn("换了编号", request(moved, route, 400)["error"])
            separate = request(edits="{}", separate_answers="[0]")
            self.assertEqual(separate["stats"]["separate_answers"], 1)
            self.assertTrue(PackageIndex(self.root / "output" / separate["files"]["apkg"]).guids.isdisjoint(
                PackageIndex(pkg).guids))
            for changed in (revised[:-1], revised.replace("地点", "提示"), revised.replace("c5", "c6")):
                self.assertEqual(request(changed)["stats"]["previous_matches"], 0)
            removed = request(edits=json.dumps({"0": {"front": revised[:-1], "back": ""}}))
            self.assertEqual(removed["stats"]["previous_matches"], 0)
            for second in (other, other[:-1]):
                for options in ({"card_limit": "1"}, {"export_indices": "[0]", "edits": "{}"}):
                    data = request(revised + "\n" + second, **options)
                    self.assertEqual(data["stats"]["previous_matches"], 0)
                    self.assertEqual(data["preview"][0]["answer_status"], "ambiguous")

        for previous in (package(old, other), package(old, other[:-1])):
            result = self.client.post("/upload", data={"text": revised, "update_cloze_answers": "true",
                                                       "previous_pdf": (io.BytesIO(previous.read_bytes()), previous.name)})
            self.assertEqual(result.status_code, 200, result.get_json())
            self.assertEqual(result.get_json()["stats"]["answer_conflicts"], 1)
            self.assertEqual(result.get_json()["stats"]["previous_matches"], 0)

    def test_legacy_blank_numbers_require_both_original_sides_and_never_displace_explicit_clozes(self):
        from core.package_index import PackageIndex

        earlier = ("功率 {{c1::MW}} 和 {{c1::mW}}、{{c2::ＭＷ}}\n"
                   "读数 {{c1::µA}} 与 {{c2::μA}}\n"
                   "单位 {{c1::MW}} 与 {{c1::mW}}")
        raw = ("功率 ___ 和 ___、___ 答案：MW、mW、ＭＷ\n"
               "读数 ___ 与 ___ 答案：µA、μA\n"
               "单位 ___ 与 ___ 答案：MW、mW")
        with patch("core.anki_exporter.time", return_value=1750000000):
            initial = self.client.post("/upload", data={"text": earlier}).get_json()
        old = self.download(initial, "apkg")

        def compare(source, route="/upload", **options):
            data = dict(text=source, previous_pdf=(io.BytesIO(old), "旧.apkg"), full_preview="1", **options)
            response = self.client.post(route, data=data)
            self.assertEqual(response.status_code, 200, response.get_json())
            return response.get_json()

        for route in ("/check", "/upload"):
            result = compare(raw, route, update_cloze_answers="true")
            stats = result["stats"]
            self.assertEqual((stats["previous_matches"], stats["matched_changes"], stats["kept_blank_numbers"]), (3, 0, 3))
            self.assertEqual(stats["cards_generated"], 5)
            self.assertNotIn("mW", str(result))
        self.assertTrue(all(c["kept_blank_numbers"] for c in result["preview"]))
        path = self.root / "output" / result["files"]["apkg"]
        old_path = self.root / "original.apkg"
        old_path.write_bytes(old)
        self.assertEqual(PackageIndex(path).guids, PackageIndex(old_path).guids)
        self.assertEqual(compare(raw, export_indices="[1]")["stats"]["kept_blank_numbers"], 1)

        # 另有手写旧题时，自动编号的新题不得占用其标识。背面改动也不能据此跨编号套用旧卡。
        for source in (raw + "\n" + earlier.splitlines()[1], earlier.splitlines()[1] + "\n" + raw):
            result = compare(source)
            self.assertEqual((result["stats"]["notes_generated"], result["stats"]["previous_matches"]), (4, 3))
            self.assertEqual(result["stats"]["kept_blank_numbers"], 2)
            self.assertEqual([c["card_count"] for c in result["preview"] if c["front"].startswith("读数")].count(1), 1)
        changed = compare("单位 ___ 与 ___ 答案：MW、mW。解析：新备注")
        self.assertEqual(changed["stats"]["previous_matches"], 0)
        self.assertNotIn("kept_blank_numbers", changed["stats"])
        self.assertEqual(changed["preview"][0]["card_count"], 2)

    def test_field_strength_restores_only_the_complete_previously_grouped_blanks(self):
        raw = "比较 ___ 和 ___、___、___ 与 ___ 答案：3 000 m、3000m、12mV/m、12 mV /m、12MV/m"
        prior = "比较 {{c1::3 000 m}} 和 {{c1::3000m}}、{{c2::12mV/m}}、{{c3::12 mV /m}} 与 {{c2::12MV/m}}"
        fresh = "比较 {{c1::3 000 m}} 和 {{c1::3000m}}、{{c2::12mV/m}}、{{c2::12 mV /m}} 与 {{c3::12MV/m}}"
        self.assertEqual(self.client.post("/editor", data=dict(text=raw)).get_json()["notes"][0]["front"], fresh)
        with patch("core.anki_exporter.time", return_value=1750000000):
            old = self.client.post("/upload", data=dict(text=prior)).get_json()
        for source, expected in ((raw, prior), (fresh, fresh)):
            ref = io.BytesIO(self.download(old, "apkg"))
            data = self.client.post("/editor", data=dict(text=source, previous_pdf=(ref, "旧.apkg"))).get_json()
            self.assertEqual(data["notes"][0]["front"], expected)
            self.assertEqual(data.get("original_matches", []), [0] if source == raw else [])
        ref = io.BytesIO(self.download(old, "apkg"))
        result = self.client.post("/upload", data=dict(text=raw, previous_pdf=(ref, "旧.apkg"))).get_json()
        stats = result["stats"]
        self.assertEqual((stats["cards_generated"], stats["kept_blank_numbers"], stats["matched_changes"]), (3, 1, 0))

    def test_tolerances_restore_historical_groups_even_with_a_scientific_reading_in_the_same_note(self):
        raw = "比较 ___、___、___、___ 和 ___ 答案：5.0 × 10⁻³ V、5.0x10^-3V、12 mV ±5%、12mV±5%、12 MV ±5%"
        first = "比较 {{c1::5.0 × 10⁻³ V}}、{{c1::5.0x10^-3V}}、{{c2::12 mV ±5%}}、"
        prior = first + "{{c3::12mV±5%}} 和 {{c2::12 MV ±5%}}"
        fresh = first + "{{c2::12mV±5%}} 和 {{c3::12 MV ±5%}}"
        self.assertEqual(self.client.post("/editor", data=dict(text=raw)).get_json()["notes"][0]["front"], fresh)
        old = self.client.post("/upload", data=dict(text=prior)).get_json()
        for text, expected in ((raw, prior), (fresh, fresh), (raw.replace("±5%", "±6%"), fresh.replace("±5%", "±6%"))):
            ref = io.BytesIO(self.download(old, "apkg"))
            data = self.client.post("/editor", data=dict(text=text, previous_pdf=(ref, "旧.apkg"))).get_json()
            self.assertEqual(data["notes"][0]["front"], expected)
            self.assertEqual(data.get("original_matches", []), [0] if text == raw else [])

    def test_editor_distinguishes_raw_matches_missing_pdf_locations_or_historical_groups(self):
        from test_pdf_recovery import SCAN, synthetic_pdf

        before = ["问：词义？答：金融机构", "仪表 ___ 和 ___ 答案：12 mV ±5%、12mV±5%", "问：站点？答：山岸"]
        after = ["问：词义？答：河岸", *before[1:], "问：新题？答：月光"]
        pdf = synthetic_pdf([SCAN] * len(before))

        def form(lines):
            return dict(file=(io.BytesIO(pdf), "原页.pdf"), text=lines[3] if len(lines) > 3 else "",
                        page_texts=json.dumps([dict(file=1, page=i, text=t) for i, t in enumerate(lines[:3], 1)]))

        old = self.client.post("/upload", data=form(before)).get_json()
        package = self.download(old, "apkg")
        raw = "\n".join(before).encode()

        def send(path, prior=raw, name="摘录.txt", **options):
            response = self.client.post(path, data=dict(**form(after), previous_pdf=(io.BytesIO(prior), name),
                                                        update_answers="true", **options))
            self.assertEqual(response.status_code, 200, response.get_json())
            return response.get_json()

        editor = send("/editor")
        expected = {"0": "page", "1": "both", "2": "page"}
        self.assertEqual(editor["inferred_matches"], expected)
        self.assertEqual(editor["original_matches"], [1, 2])
        self.assertEqual(editor["previous_answers"]["0"]["back"], "金融机构")
        self.assertEqual(send("/check")["stats"]["material_checks"], expected)
        self.assertEqual(send("/editor", card_limit="1")["inferred_matches"], {"0": "page"})
        checked = send("/editor", package, "首次.apkg")
        self.assertNotIn("inferred_matches", checked)
        self.assertEqual(editor["batch_key"], checked["batch_key"])
        self.assertEqual(editor["notes"], checked["notes"])
        self.assertNotIn("material_checks", send("/check", package, "首次.apkg")["stats"])
        text = self.client.post("/editor", data=dict(text=raw.decode(), previous_pdf=(io.BytesIO(raw), "旧.txt")))
        self.assertEqual(text.get_json()["inferred_matches"], {"1": "blank"})

    def test_raw_material_cannot_prove_historic_blank_groups_for_the_selected_notes(self):
        from core.package_index import recover_reference

        raw = ("对照 ___ 和 ___ 答案：35 V、12 mV\n"
               "甲 ___，乙 ___，丙 ___ 答案：12 mV ±5%、12mV±5%、12 MV ±5%\n"
               "符号 ___ 与 ___ 答案：−15 mV、-15mV\n"
               "明示 {{c1::12 mV ±5%}} 和 {{c2::12mV±5%}}")
        old = self.root / "原稿.txt"
        old.write_text(raw, encoding="utf-8")

        def send(path, prior=old, **extra):
            result = self.client.post(path, data=dict(text=raw, previous_pdf=(io.BytesIO(prior.read_bytes()), prior.name),
                                                       **extra))
            self.assertEqual(result.status_code, 200, result.get_json())
            return result.get_json()

        for path in ("/check", "/upload"):
            stats = send(path)["stats"]
            self.assertEqual((stats["previous_matches"], stats["matched_changes"]), (4, 0))
            self.assertEqual(stats["material_checks"], {"1": "blank", "2": "blank"})
            self.assertIn("2 条下划线题", stats["material_warning"])
            self.assertNotIn("mV", stats["material_warning"])
            selected = send(path, edits='{"0":null}', export_indices="[2,3]")["stats"]
            self.assertEqual(selected["material_checks"], {"2": "blank"})
            self.assertIn("1 条下划线题", selected["material_warning"])
            clean = send(path, export_indices="[0,3]")["stats"]
            self.assertNotIn("material_warning", clean)
            self.assertNotIn("material_checks", clean)

        package, ref = self.root / "实际.apkg", self.root / "恢复.ankiref"
        package.write_bytes(self.download(self.client.post("/upload", data=dict(text=raw)).get_json(), "apkg"))
        ref.write_bytes(recover_reference([package], compact=True)[0])
        for prior in (package, ref):
            stats = send("/check", prior)["stats"]
            self.assertEqual(stats["previous_matches"], 4)
            self.assertNotIn("material_warning", stats)
            self.assertNotIn("material_checks", stats)

    def test_unverified_automatic_groups_need_more_than_the_other_old_meaning(self):
        from core.package_index import INDEX_FILE, recover_reference

        def line(n, word, label="编号"):
            return label + str(n) + "、".join("___" for _ in range(n)) + " 答案：" + "、".join(
                ["词" + str(i) for i in range(n - 1)] + [word])

        orig = "\n".join(line(size, "词0") for size in (4, 17, 40))
        second = "\n".join(line(size, "另解") for size in (4, 17, 40))
        current = second.replace("另解", "本次")
        clean = orig.replace("编号", "别题") + "\n" + second
        old = orig + "\n" + second

        def earlier(text):
            data = self.client.post("/upload", data=dict(text=text)).get_json()
            with ZipFile(io.BytesIO(self.download(data, "apkg"))) as z:
                record = json.loads(z.read(INDEX_FILE))
            record.pop("blank_layouts")
            path = self.root / "旧.apkg"
            with ZipFile(path, "w") as z:
                z.writestr(INDEX_FILE, json.dumps(record))
                z.writestr("collection.anki2", b"unused")
            ref = self.root / "旧.ankiref"
            ref.write_bytes(recover_reference([path], compact=True)[0])
            return path, ref

        def send(path, proof=None, text=current, **extra):
            form = dict(previous_pdf=(io.BytesIO(prior.read_bytes()), prior.name), text=text,
                        update_cloze_answers="true", **extra)
            if proof:
                form["previous_original"] = (io.BytesIO(proof.encode()), "原稿.txt")
            response = self.client.post(path, data=form)
            self.assertEqual(response.status_code, 200, response.get_json())
            return response.get_json()

        for prior in earlier(old):
            for proof in (None, second, old):
                with self.subTest(path=prior.suffix, proof=bool(proof)):
                    editor = send("/editor", proof)
                    self.assertEqual(editor.get("blank_proof_needed", []), [] if proof == old else [2])
                    self.assertFalse(editor["previous_answers"])
                    for path in ("/check", "/upload"):
                        data = send(path, proof)
                        stats = data["stats"]
                        self.assertEqual(stats["material_checks"], {"0": "conflict", "1": "conflict", "2": "conflict"})
                        self.assertEqual((stats["answers_revised"], stats["previous_matches"]), (0, 0))
                        self.assertEqual("完整核对稿" in stats["material_warning"], proof != old)
                        self.assertNotIn("另解", str(data))
                        one = send(path, proof, export_indices="[0]")["stats"]
                        self.assertNotIn("完整核对稿", one["material_warning"])
                    exact = send("/check", proof, text=old)["stats"]
                    self.assertEqual(exact["previous_matches"], 6)
                    self.assertNotIn("material_checks", exact)
        for prior in earlier(clean):
            self.assertEqual(send("/check", clean)["stats"]["answers_revised"], 3)
        for prior in earlier(line(40, "另解")):
            stats = send("/check", text=line(40, "修订"))["stats"]
            self.assertEqual(stats["answers_revised"], 1)
            self.assertNotIn("material_checks", stats)

    def test_only_exported_blank_layouts_replace_their_own_shapes_in_cumulative_references(self):
        from core.package_index import PackageIndex, recover_reference

        old = "读数甲___、乙___。答案：12 mV、12mV\n相位甲___、乙___。答案：甲、乙\n问：保留？答：原答"
        before = self.client.post("/upload", data=dict(text=old)).get_json()
        initial = self.root / "原包.apkg"
        initial.write_bytes(self.download(before, "apkg"))
        source = PackageIndex(initial)
        original = source.blank_layouts
        self.assertEqual(len(original), 2)

        def send(path, previous, **kwargs):
            data = dict(text=old, previous_pdf=(io.BytesIO(previous.read_bytes()), previous.name), **kwargs)
            response = self.client.post(path, data=data)
            self.assertEqual(response.status_code, 200, response.get_json())
            return response.get_json()

        current = send("/editor", initial)["notes"][0]["front"]
        for name, edited in (("变更", current.replace("读数", "量程")), ("单空", "量程甲{{c1::12 mV}}")):
            changes = {"0": dict(front=edited, back=""), "1": None}
            out = send("/upload", initial, changes_only="true", edits=json.dumps(changes))
            self.assertEqual(out["stats"]["notes_generated"], 1)
            partial = self.root / (name + ".apkg")
            partial.write_bytes(self.download(out, "apkg"))
            update = PackageIndex(partial).blank_layouts
            self.assertEqual(len(update), 1)
            guid, = update
            self.assertIn(guid, original)
            self.assertNotEqual(update[guid], original[guid])
            self.assertEqual(bool(update[guid]), name != "单空")
            rebuilt = self.root / (name + ".ankiref")
            rebuilt.write_bytes(recover_reference([initial, partial], compact=True)[0])
            saved = self.root / "output" / out["reference"]["url"].split("/")[-1]
            for ref in (rebuilt, saved):
                result = PackageIndex(ref)
                self.assertEqual(result.blank_layouts, {**original, **update})
                self.assertEqual(len(result.guids), 3)
                self.assertFalse(any(result.regrouped_prompts("读数甲{{c1::12 mV}}、乙{{c2::11mV}}。")))
                conflict = any(result.regrouped_prompts("量程甲{{c1::12 mV}}、乙{{c2::11mV}}。"))
                self.assertEqual(conflict, name == "变更")

    def test_automatic_blank_regrouping_does_not_target_another_answer_with_the_new_numbers(self):
        from core.package_index import PackageIndex, recover_reference

        first = "读数甲___，乙___，丙___，丁___。答案：12 mV、12mV、24 mV、36 mV"
        other = "读数甲___，乙___，丙___，丁___。答案：91 mV、92 mV、93 mV、94 mV"
        explicit = "读数甲{{c1::91 mV}}，乙{{c2::22 mV}}，丙{{c3::93 mV}}，丁{{c4::94 mV}}。"
        split = first.replace("12 mV", "13 mV")
        move = first.replace("12mV", "24mV")
        original = first + "\n" + other
        paper = self.root / "旧稿.txt"
        paper.write_text(original, encoding="utf8")
        with patch("core.anki_exporter.time", return_value=1750000000):
            data = self.client.post("/upload", data=dict(text=original)).get_json()
        pkg = self.root / "旧.apkg"
        pkg.write_bytes(self.download(data, "apkg"))
        ref = self.root / "旧.ankiref"
        ref.write_bytes(recover_reference([pkg], compact=True)[0])
        old_ids = PackageIndex(pkg).guids
        self.assertEqual(len(old_ids), 2)

        def send(path, text, **options):
            form = dict(text=text, previous_pdf=(io.BytesIO(old.read_bytes()), old.name),
                        update_cloze_answers="true", **options)
            if proof:
                form["previous_original"] = (io.BytesIO(paper.read_bytes()), paper.name)
            response = self.client.post(path, data=form)
            self.assertEqual(response.status_code, 200, response.get_json())
            return response.get_json()

        for old, proof in ((paper, False), (pkg, False), (ref, False), (ref, True)):
            with self.subTest(old=old.name, proof=proof):
                editor = send("/editor", split)
                self.assertEqual(editor["blank_choices"], {"0": []})
                self.assertFalse(editor.get("previous_answers"))
                self.assertNotIn("blank_comparisons", editor)
                self.assertNotIn("92 mV", str(editor))
                for path in ("/check", "/upload"):
                    for text, params in ((split, {}), (move, dict(edits="{}")),
                                         (split + "\n" + other, dict(card_limit="1"))):
                        data = send(path, text, **params)
                        stats = data["stats"]
                        self.assertEqual(stats["material_checks"], {"0": "conflict"})
                        self.assertEqual((stats["answers_revised"], stats["previous_matches"]), (0, 0))
                        self.assertNotIn("92 mV", str(data))
                    if path == "/upload":
                        new = self.root / "另存.apkg"
                        new.write_bytes(self.download(data, "apkg"))
                        self.assertTrue(PackageIndex(new).guids.isdisjoint(old_ids))
                    for text, matches, edits in ((original, 2, 0), (explicit, 1, 1),
                                                 (split.replace("读数", "另一题"), 0, 0)):
                        stats = send(path, text)["stats"]
                        self.assertEqual((stats["previous_matches"], stats["answers_revised"]), (matches, edits))
                        self.assertNotIn("conflict", stats.get("material_checks", {}).values())
                    kept = send(path, split + "\n" + other, edits='{"0":null}')["stats"]
                    self.assertNotIn("material_checks", kept)
                    self.assertEqual((kept["previous_matches"], kept["cards_generated"]), (1, 4))

    def test_a_lone_old_blank_can_split_merge_or_move_without_exposing_the_old_answer(self):
        form = "甲___，乙___，丙___。答案："
        for old, new, pos, counts in (("青、青、红", "橙、青、红", 1, (2, 3)),
                                     ("绿、青、红", "青、青、红", 1, (3, 2)),
                                     ("绿、青、绿", "绿、青、青", 3, (2, 2))):
            with self.subTest(old=old):
                result = self.client.post("/upload", data=dict(text=form + old)).get_json()
                pkg = self.download(result, "apkg")

                def send(path, text):
                    data = dict(text=form + text, previous_pdf=(io.BytesIO(pkg), "旧.apkg"),
                                previous_original=(io.BytesIO((form + old).encode()), "旧稿.txt"),
                                update_cloze_answers="true")
                    response = self.client.post(path, data=data)
                    self.assertEqual(response.status_code, 200, response.get_json())
                    return response.get_json()

                panel = send("/editor", new)["blank_comparisons"]["0"]
                self.assertEqual(panel["position"], pos)
                self.assertEqual((panel["old_cards"], panel["new_cards"]), counts)
                for path in ("/check", "/upload"):
                    data = send(path, new)
                    self.assertNotIn("blank_comparisons", data)
                    self.assertEqual(data["stats"]["material_checks"], {"0": "conflict"})
                    self.assertEqual(data["stats"]["answers_revised"], 0)
                    stats = send(path, old.replace("青", "黄"))["stats"]
                    self.assertEqual((stats["previous_matches"], stats["answers_revised"]), (1, 1))
                    self.assertNotIn("material_checks", stats)

    def test_compare_one_changed_legacy_blank_only_in_editor_and_with_a_unique_confirmed_old_text(self):
        from core.package_index import recover_reference

        first = "电感甲{{c1::12 mH}}，乙{{c2::12mH}}，批次{{c3::第一批}}"
        paper = "电感甲___，乙___，批次___ 答案：12 mH、12mH、第一批"
        source = paper.replace("第一批", "第二批")
        other = "问：对照？答：保留"
        client = self.client

        def make(content):
            data = client.post("/upload", data=dict(text=content)).get_json()
            return self.root / "output" / data["files"]["apkg"]

        package = make(first + "\n" + other)
        reference = self.root / "对照.ankiref"
        reference.write_bytes(recover_reference([package], compact=True)[0])
        ambiguous = make(first + "\n" + first.replace("第一批", "另一批"))

        def send(path="/editor", text=source, old=package, proof=paper, enabled=True, status=200, limit=0):
            data = dict(text=text, previous_pdf=(io.BytesIO(old.read_bytes()), old.name), card_limit=str(limit))
            if proof:
                data["previous_original"] = (io.BytesIO(proof.encode()), "原稿.txt")
            data["update_cloze_answers" if enabled else "update_answers"] = "true"
            response = client.post(path, data=data)
            self.assertEqual(response.status_code, status, response.get_json())
            return response.get_json()

        for old in (package, reference):
            d = send(old=old)
            self.assertEqual(d["blank_choices"], {"0": []})
            self.assertEqual(d["previous_answers"], {})
            self.assertEqual(d["blank_comparisons"], {"0": dict(
                position=3, old_number="3", new_number="2", old_answer="第一批", new_answer="第二批",
                old_cards=3, new_cards=2, source="原稿.txt")})
            self.assertNotIn("第一批", str(d["notes"]))
            self.assertEqual(send(old=old, proof=None)["batch_key"], d["batch_key"])
            for path in ("/check", "/upload"):
                data = send(path, old=old)
                self.assertNotIn("blank_comparisons", data)
                self.assertNotIn("第一批", str(data))
                stats = data["stats"]
                self.assertEqual((stats["previous_matches"], stats["matched_changes"]), (0, 0))
                self.assertEqual(stats["material_checks"], {"0": "conflict"})
        self.assertIn("补充原稿没有", send(proof=other, status=422)["error"])
        for args in (dict(proof=None), dict(old=ambiguous), dict(proof=other, enabled=False),
                     dict(text=source.replace("12", "13")), dict(text=source + "。解析：改动说明"),
                     dict(text=source + "\n" + first), dict(text=source + "\n" + first, limit=1),
                     dict(text=source + "\n" + source.replace("第二批", "第三批"), limit=1),
                     dict(text=source + "\n" + source.replace("第二批", "第三批"))):
            self.assertNotIn("blank_comparisons", send(**args), args)

    def test_legacy_blank_layout_alone_warns_about_a_duplicate_after_another_answer_changed(self):
        from core.package_index import PackageIndex, recover_reference

        old = "电感甲{{c1::12 mH}}，乙{{c2::12mH}}，批次{{c3::第一批}}"
        source = "电感甲___，乙___，批次___ 答案：12 mH、12mH、第一批"
        changed = source.replace("第一批", "第二批")
        paper = self.root / "原编号.txt"
        paper.write_text(old, encoding="utf-8")
        prior = self.root / "旧.apkg"
        with patch("core.anki_exporter.time", return_value=1750000000):
            result = self.client.post("/upload", data=dict(text=old)).get_json()
        prior.write_bytes(self.download(result, "apkg"))
        ref = self.root / "旧.ankiref"
        ref.write_bytes(recover_reference([prior], compact=True)[0])

        def send(path, text, **options):
            response = self.client.post(path, data=dict(text=text, update_cloze_answers="true",
                                        previous_pdf=(io.BytesIO(previous.read_bytes()), previous.name), **options))
            self.assertEqual(response.status_code, 200, response.get_json())
            return response.get_json()

        for previous in (paper, prior, ref):
            with self.subTest(old=previous.name):
                other = changed.replace("电感甲", "另一题甲")
                mixed = "\n".join((other, changed, "问：对照？答：保留"))
                editor = send("/editor", mixed)
                self.assertEqual(editor["blank_choices"], {"1": []})
                self.assertNotIn("第一批", str(editor))
                for path in ("/check", "/upload"):
                    result = send(path, mixed)
                    stats = result["stats"]
                    self.assertEqual(stats["material_checks"], {"1": "conflict"})
                    self.assertEqual((stats["previous_matches"], stats["answers_revised"]), (0, 0))
                    self.assertNotIn("第一批", str(result))
                    self.assertNotIn("mH", stats["material_warning"])
                    for params in (dict(export_indices="[0,2]"), dict(edits='{"1":null}'),
                                   dict(edits="{}", separate_answers="[1]")):
                        self.assertNotIn("material_checks", send(path, mixed, **params)["stats"])
                    self.assertNotIn("material_checks", send(path, old.replace("第一批", "第二批"))["stats"])
                    restored = send(path, source, edits=json.dumps(
                        {"0": dict(front=old.replace("第一批", "第二批"), back="")}))
                    self.assertEqual((restored["stats"]["matched_changes"], restored["stats"]["cards_generated"]), (1, 3))
                    self.assertNotIn("material_checks", restored["stats"])
                output = self.root / "本次.apkg"
                output.write_bytes(self.download(result, "apkg"))
                self.assertTrue(PackageIndex(prior).guids.isdisjoint(PackageIndex(output).guids))
                output.write_bytes(self.download(restored, "apkg"))
                self.assertEqual(PackageIndex(prior).guids, PackageIndex(output).guids)

    def test_ambiguous_blank_groups_never_displace_a_third_answer_with_the_new_layout(self):
        from core.package_index import PackageIndex, recover_reference

        raw = "读数 ___、___、___、___ 答案：3 000 mV、3000 mV、2 / 3kg、2/3kg"
        first = "读数 {{c1::3 000 mV}}、{{c2::3000 mV}}、{{c3::2 / 3kg}}、{{c4::2/3kg}}"
        second = first.replace("c4::", "c3::")
        other = "读数 {{c1::5 000 mV}}、{{c1::5000 mV}}、{{c2::1 / 3kg}}、{{c2::1/3kg}}"
        old = "\n".join((first, second, other))
        src, package, ref = (self.root / name for name in ("题.txt", "题.apkg", "题.ankiref"))
        src.write_text(old, encoding="utf-8")
        with patch("core.anki_exporter.time", return_value=1750000000):
            result = self.client.post("/upload", data=dict(text=old)).get_json()
        package.write_bytes(self.download(result, "apkg"))
        ref.write_bytes(recover_reference([package], compact=True)[0])
        prior = PackageIndex(package).guids
        self.assertEqual(len(prior), 3)

        def send(previous, path, text, **extra):
            data = dict(text=text, previous_pdf=(io.BytesIO(previous.read_bytes()), previous.name),
                        update_cloze_answers="true", **extra)
            response = self.client.post(path, data=data)
            self.assertEqual(response.status_code, 200, response.get_json())
            return response.get_json()

        for previous in (src, package, ref):
            with self.subTest(previous=previous.suffix):
                for path in ("/check", "/upload"):
                    for source in (raw, raw + "\n" + first, first + "\n" + raw):
                        i = int(source.startswith(first))
                        stats = send(previous, path, source, export_indices=json.dumps([i]))["stats"]
                        self.assertEqual(stats["material_checks"], {str(i): "conflict"})
                        self.assertEqual((stats["previous_matches"], stats["answers_revised"]), (0, 0))
                        self.assertNotIn("mV", stats["material_warning"])
                    kept = send(previous, path, raw + "\n" + first, edits='{"0":null}')["stats"]
                    self.assertNotIn("material_warning", kept)
                    self.assertEqual(kept["previous_matches"], 1)
                new = self.root / "新增.apkg"
                new.write_bytes(self.download(send(previous, "/upload", raw, edits="{}"), "apkg"))
                self.assertTrue(PackageIndex(new).guids.isdisjoint(prior))
        # 两组旧题都加过补充说明，成品不再完全相同，仍不能覆盖第三组。
        edits = {str(i): dict(front=f, back=f"旧说明{i}") for i, f in enumerate((first, second))}
        with patch("core.anki_exporter.time", return_value=1750000000):
            result = self.client.post("/upload", data=dict(text=old, edits=json.dumps(edits))).get_json()
        package.write_bytes(self.download(result, "apkg"))
        ref.write_bytes(recover_reference([package], compact=True)[0])
        for previous in (package, ref):
            for path in ("/check", "/upload"):
                stats = send(previous, path, raw)["stats"]
                self.assertEqual(stats["material_checks"], {"0": "conflict"})
                self.assertEqual((stats["previous_matches"], stats["answers_revised"]), (0, 0))
                self.assertNotIn("旧说明", str(stats))
        src.write_text(first + "\n" + other, encoding="utf-8")
        for source in (raw, first + "\n" + raw):
            data = self.client.post("/upload", data=dict(text=source, update_cloze_answers="true",
                                    previous_pdf=(io.BytesIO(src.read_bytes()), src.name))).get_json()
            stats = data["stats"]
            self.assertEqual((stats["previous_matches"], stats["answers_revised"]), (1, 0))
            if source == raw:
                self.assertEqual(stats["kept_blank_numbers"], 1)
            else:
                self.assertEqual(stats["material_checks"], {"1": "conflict"})

    def test_blank_choices_only_allow_verified_free_groups_and_never_revise_a_replacement_package_by_shape(self):
        from core.package_index import PackageIndex, recover_reference

        raw = "比较 ___、___、___、___、___ 答案：12 mV、12mV、12 MV、12 mV ±5%、12mV±5%"
        first = "比较 {{c1::12 mV}}、{{c2::12mV}}、{{c1::12 MV}}、{{c3::12 mV ±5%}}、{{c4::12mV±5%}}"
        second = first.replace("c2::12mV", "c1::12mV").replace("c1::12 MV", "c2::12 MV")
        source = first + "\n" + second
        prior = self.root / "旧.apkg"
        with patch("core.anki_exporter.time", return_value=1750000000):
            for text, path in ((source, prior), (first.replace("12", "99"), self.root / "另一本.apkg")):
                result = self.client.post("/upload", data=dict(text=text)).get_json()
                path.write_bytes(self.download(result, "apkg"))

        def post(route, previous, text=raw, **params):
            return self.client.post(route, data=dict(text=text, previous_pdf=(io.BytesIO(previous[1]), previous[0]),
                                                    update_cloze_answers="true", **params))

        edits = json.dumps({"0": dict(front=first, back="补充说明")})
        choices = dict(edits=edits, blank_bases=json.dumps({"0": first}))
        matched = json.dumps({"0": dict(front=first, back="")})
        for old in (("原题.txt", source.encode()), ("旧.ankiref", recover_reference([prior], compact=True)[0]),
                    ("旧.apkg", prior.read_bytes())):
            with self.subTest(previous=old[0]):
                for rest, expected in (("", [first, second]), ("\n" + first, [second]), ("\n" + source, [])):
                    editor = post("/editor", old, raw + rest).get_json()
                    offered = editor["notes"][0].get("blank_fronts", [])
                    self.assertEqual([offered[p] for p in editor["blank_choices"]["0"]], expected)
                taken = post("/upload", old, raw + "\n" + first, matched_edits=matched, **choices)
                self.assertEqual(taken.status_code, 400, taken.get_json())
                changed = post("/upload", old, **choices).get_json()
                self.assertEqual(changed["stats"]["previous_matches"], 1)
                self.assertEqual(changed["stats"]["matched_changes"], 1)
                self.assertNotIn("material_warning", changed["stats"])
                self.assertNotIn("blank_choices", changed)
                self.assertNotIn("blank_fronts", str(changed))
                separate = post("/check", old, separate_answers="[0]", **choices).get_json()["stats"]
                self.assertEqual((separate["separate_answers"], separate["previous_matches"]), (1, 0))
                self.assertNotIn("material_checks", separate)
        replaced = self.root / "另一本.apkg"
        for route in ("/check", "/upload"):
            stale = post(route, (replaced.name, replaced.read_bytes()), **choices).get_json()
            stats = stale["stats"]
            self.assertEqual(stats["material_checks"], {"0": "conflict"})
            self.assertEqual((stats["previous_matches"], stats["answers_revised"]), (0, 0))
            self.assertNotIn("99 mV", str(stale))
        new = self.root / "本次.apkg"
        new.write_bytes(self.download(stale, "apkg"))
        self.assertTrue(PackageIndex(new).guids.isdisjoint(PackageIndex(replaced).guids))

    def test_reapply_a_chosen_blank_draft_after_the_other_group_becomes_the_only_original_match(self):
        from core.package_index import PackageIndex, recover_reference

        raw = "单位 ___ 和 ___ 及 ___ 与 ___ 答案：MW、mW、MWh、mWh"
        first = "单位 {{c1::MW}} 和 {{c1::mW}} 及 {{c2::MWh}} 与 {{c2::mWh}}"
        second = "单位 {{c1::MW}} 和 {{c2::mW}} 及 {{c3::MWh}} 与 {{c3::mWh}}"
        base = self.root / "原包.apkg"
        with patch("core.anki_exporter.time", return_value=1750000000):
            initial = self.client.post("/upload", data=dict(text=first + "\n" + second)).get_json()
        base.write_bytes(self.download(initial, "apkg"))

        def compare(old, route="/upload", **params):
            data = dict(text=raw, previous_pdf=(io.BytesIO(old.read_bytes()), old.name),
                        update_cloze_answers="true", **params)
            return self.client.post(route, data=data)

        for selected, other in ((first, second), (second, first)):
            def version(back):
                return json.dumps({"0": dict(front=selected, back=back)})

            choice = json.dumps({"0": selected})
            result = compare(base, edits=version("初稿"), blank_bases=choice, changes_only="true").get_json()
            delta = self.root / "第一次.apkg"
            delta.write_bytes(self.download(result, "apkg"))
            cumulative = self.root / "累计.ankiref"
            cumulative.write_bytes(recover_reference([base, delta], compact=True)[0])
            [note] = compare(cumulative, "/editor").get_json()["notes"]
            self.assertEqual(note["front"], other)
            self.assertIn(selected, note["blank_fronts"])
            same = compare(cumulative, edits=version("初稿"), blank_bases=choice).get_json()["stats"]
            self.assertEqual((same["previous_matches"], same["matched_changes"]), (1, 0))
            for basis in ("matched_edits", "restored_edits"):
                updated = compare(cumulative, edits=version("再修订"), blank_bases=choice, **{basis: version("初稿")})
                self.assertEqual(updated.status_code, 200, updated.get_json())
                second_delta = self.root / "第二次.apkg"
                second_delta.write_bytes(self.download(updated.get_json(), "apkg"))
                self.assertEqual(PackageIndex(delta).guids, PackageIndex(second_delta).guids)
            for route in ("/check", "/upload"):
                for stale in ({}, {"restored_edits": version("并未导入过的草稿")}):
                    rejected = compare(cumulative, route, edits=version("误改"), blank_bases=choice, **stale)
                    self.assertEqual(rejected.status_code, 400)
                    self.assertIn("旧填空编号", rejected.get_json()["error"])

    def test_scientific_readings_restore_the_previous_field_strength_numbering(self):
        raw = "比较 ___ 和 ___、___、___ 与 ___ 答案：12mV/m、12 mV /m、5.0 × 10⁻³ mV、5.0x10^-3mV、5.0 × 10⁻³ MV"
        prior = "比较 {{c1::12mV/m}} 和 {{c1::12 mV /m}}、{{c2::5.0 × 10⁻³ mV}}、{{c3::5.0x10^-3mV}} 与 {{c2::5.0 × 10⁻³ MV}}"
        fresh = "比较 {{c1::12mV/m}} 和 {{c1::12 mV /m}}、{{c2::5.0 × 10⁻³ mV}}、{{c2::5.0x10^-3mV}} 与 {{c3::5.0 × 10⁻³ MV}}"
        self.assertEqual(self.client.post("/editor", data=dict(text=raw)).get_json()["notes"][0]["front"], fresh)
        old = self.client.post("/upload", data=dict(text=prior)).get_json()
        for source, expected in ((raw, prior), (fresh, fresh)):
            ref = io.BytesIO(self.download(old, "apkg"))
            data = self.client.post("/editor", data=dict(text=source, previous_pdf=(ref, "旧.apkg"))).get_json()
            self.assertEqual(data["notes"][0]["front"], expected)
            self.assertEqual(data.get("original_matches", []), [0] if source == raw else [])

    def test_grouped_readings_preserve_verified_older_fraction_and_unit_numbers(self):
        raw = "比较 ___ 和 ___ 与 ___ 及 ___ 答案：1/3 kg、1 ／ 3㎏、3 000 m、3000m"
        prior = "比较 {{c1::1/3 kg}} 和 {{c1::1 ／ 3㎏}} 与 {{c2::3 000 m}} 及 {{c3::3000m}}"
        self.assert_kept_prior_grouping(raw, prior)

    def test_fraction_numbering_keeps_the_previous_printed_unit_version(self):
        raw = "比较 ___ 和 ___ 与 ___ 及 ___ 答案：12 m²、12㎡、1/3 kg、1 ／ 3㎏"
        prior = "比较 {{c1::12 m²}} 和 {{c1::12㎡}} 与 {{c2::1/3 kg}} 及 {{c3::1 ／ 3㎏}}"
        self.assert_kept_prior_grouping(raw, prior)

    def assert_kept_prior_grouping(self, raw, prior):
        first = self.client.post("/upload", data={"text": raw}).get_json()
        self.assertEqual(first["stats"]["cards_generated"], 2)
        with patch("core.anki_exporter.time", return_value=1750000000):
            old = self.client.post("/upload", data={"text": prior}).get_json()
        ref = io.BytesIO(self.download(old, "apkg"))
        data = self.client.post("/upload", data=dict(text=raw, previous_pdf=(ref, "旧.apkg"))).get_json()
        stats = data["stats"]
        self.assertEqual((stats["cards_generated"], stats["kept_blank_numbers"], stats["previous_matches"]), (3, 1, 1))
        self.assertEqual(stats["matched_changes"], 0)

    def test_printed_unit_blank_numbers_match_each_verified_legacy_grouping_without_guessing(self):
        raw = "比较 ___ 和 ___、___、___ 与 ___ 答案：MW、mW、MWh、mWh、㎿"

        def version(numbers):
            fields = ["{{c" + n + "::" + answer + "}}" for n, answer in zip(numbers, ("MW", "mW", "MWh", "mWh", "㎿"))]
            return "比较 {} 和 {}、{}、{} 与 {}".format(*fields)

        for previous, total, kept in ((version("11223"), 3, 1), (version("12334"), 4, 1), (version("12345"), 5, 1),
                                      (version("12345") + "\n" + version("12334"), 4, 0)):
            with patch("core.anki_exporter.time", return_value=1750000000):
                initial = self.client.post("/upload", data={"text": previous}).get_json()
            old = self.download(initial, "apkg")
            data = self.client.post("/upload", data=dict(text=raw, previous_pdf=(io.BytesIO(old), "旧.apkg"))).get_json()
            self.assertEqual(data["stats"]["cards_generated"], total)
            self.assertEqual(data["stats"].get("kept_blank_numbers", 0), kept)
            self.assertEqual(data["stats"]["previous_matches"], kept)

    def test_mixed_units_keep_a_unique_known_numbering_only_for_automatic_blanks(self):
        earlier = "单位 {{c1::MW}} 和 {{c1::mW}} 及 {{c2::MWh}} 与 {{c2::mWh}}"
        later = "单位 {{c1::MW}} 和 {{c2::mW}} 及 {{c3::MWh}} 与 {{c3::mWh}}"
        current = later.replace("c3::mWh", "c4::mWh")
        raw = "单位 ___ 和 ___ 及 ___ 与 ___ 答案：MW、mW、MWh、mWh"
        for previous, source, cards, kept in ((earlier, raw, 2, 1), (later, raw, 3, 1),
                                              (earlier + "\n" + later, raw, 4, 0), (later, current, 4, 0),
                                              (later + "\n" + current, raw, 4, 0)):
            with patch("core.anki_exporter.time", return_value=1750000000):
                initial = self.client.post("/upload", data={"text": previous}).get_json()
            old = self.download(initial, "apkg")
            form = dict(text=source, previous_pdf=(io.BytesIO(old), "旧.apkg"))
            data = self.client.post("/upload", data=form).get_json()
            self.assertEqual(data["stats"]["cards_generated"], cards)
            self.assertEqual(data["stats"].get("kept_blank_numbers", 0), kept)
            self.assertEqual(data["stats"]["previous_matches"], int(bool(kept) or current in previous))

    def test_charge_grouping_keeps_the_imported_inductance_and_charge_numbers(self):
        prior = "测量 {{c1::10 nC}} 和 {{c2::10nC}} 及 {{c3::12 μH}} 与 {{c3::12μH}}"
        source = "测量 ___ 和 ___ 及 ___ 与 ___ 答案：10 nC、10nC、12 μH、12μH"
        with patch("core.anki_exporter.time", return_value=1750000000):
            initial = self.client.post("/upload", data=dict(text=prior)).get_json()
        old = self.download(initial, "apkg")
        fresh = self.client.post("/upload", data=dict(text=source)).get_json()
        self.assertEqual(fresh["stats"]["cards_generated"], 2)
        for route in ("/check", "/upload"):
            form = dict(text=source, previous_pdf=(io.BytesIO(old), "旧.apkg"))
            data = self.client.post(route, data=form).get_json()
            self.assertEqual(data["stats"]["cards_generated"], 3)
            self.assertEqual(data["stats"]["kept_blank_numbers"], 1)
            self.assertEqual(data["stats"]["previous_matches"], 1)

    def test_scored_table_choice_accepts_only_unique_complete_old_fields(self):
        from core import AnkiCard, AnkiExporter
        from core.package_index import PackageIndex

        title = "哪个大（B）（2分） A. 4 B. 5"
        front = "问：" + title
        for fields, back, count in (
                ([(title, "B")], "B", 1), ([(front, "B")], "B", 1), ([(title, "A")], "B", 0),
                ([(title, "B"), (front, "B")], "B", 0), ([(title[:-1] + "6", "B")], "B", 0),
                ([(title, "B")], "答案：B", 1), ([(front, "答案：B")], "答案：B", 1),
                ([(title, "B"), (front, "答案：B")], "答案：B", 0)):
            old = AnkiExporter()
            old.add_cards([AnkiCard(question, key, "qa", [], "") for question, key in fields])
            source = self.root / "旧.apkg"
            with patch("core.anki_exporter.time", return_value=1750000000):
                old.export(str(source))
            form = dict(text=front + "\t" + back, paste_format="tsv", previous_pdf=(io.BytesIO(source.read_bytes()), source.name))
            result = self.client.post("/upload", data=form).get_json()
            self.assertEqual(result["stats"]["previous_matches"], count)
            self.assertEqual(result["stats"].get("choices_masked", 0), count)
            self.assertEqual(result["preview"][0]["front"], "哪个大（ ）（2分）\nA. 4\nB. 5")
            self.assertNotIn("（B）", str(result["preview"]))
            package = PackageIndex(self.root / "output" / result["files"]["apkg"])
            self.assertEqual(len(package.guids & PackageIndex(source).guids), count)

    def test_repair_dotted_choice_value_requires_full_old_options_answer_and_table_extra(self):
        from core import AnkiCard, AnkiExporter
        from core.package_index import PackageIndex, recover_reference

        raw = "Q: Which city? A. Lyon B. Rome C. Washington, D.C. Answer: C"
        front = "Which city?\nA. Lyon\nB. Rome\nC. Washington,\nD. C."
        back = "C. Washington,"
        for suffix in ("", "District"):
            pkg = self.root / "abbreviation.apkg"
            old = AnkiExporter()
            old.add_cards([AnkiCard(front, back + ("\n" + suffix if suffix else ""), "qa", [], "")])
            old.export(str(pkg))
            for name, content in ((pkg.name, pkg.read_bytes()), ("old.ankiref", recover_reference([pkg])[0])):
                def export(text, extra=suffix, **options):
                    data = dict(previous_pdf=(io.BytesIO(content), name), full_preview="1", **options)
                    if suffix:
                        data["file"] = (io.BytesIO(f"{text}\t{extra}".encode()), "quiz.tsv")
                    else:
                        data["text"] = text
                    return self.client.post("/upload", data=data).get_json()

                data = export(raw)
                stats = data["stats"]
                self.assertEqual((stats["previous_matches"], stats["matched_changes"]), (1, 1))
                self.assertEqual((stats["choices_rejoined"], stats.get("choices_masked", 0)), (1, 0))
                current = PackageIndex(self.root / "output" / data["files"]["apkg"])
                sides = (front.replace("\nD. C.", " D.C."), back + " D.C." + ("\n" + suffix if suffix else ""))
                self.assertIn(current.find_note("qa", sides), PackageIndex(pkg).guids)
                for other in (raw.replace("Rome", "Paris"), raw.replace("Answer: C", "Answer: A")):
                    self.assertEqual(export(other)["stats"]["previous_matches"], 0)
                if suffix:
                    self.assertEqual(export(raw, "Not the same")["stats"]["previous_matches"], 0)
                else:
                    together = "Q: First? A: Main\n" + raw
                    for options in ({"card_limit": "1"}, {"export_indices": "[0]"}):
                        limited = export(together, **options)["stats"]
                        self.assertEqual(limited["notes_generated"], 1)
                        self.assertEqual(limited.get("choices_rejoined", 0), 0)

    def test_old_prefilled_choice_matches_only_complete_original_and_can_be_exported_alone(self):
        from core import AnkiCard, AnkiExporter
        from core.package_index import PackageIndex

        old = AnkiExporter()
        old.add_cards([AnkiCard("质数？[B]\nA. 4\nB. 5", "B. 5", "qa", [], ""),
                       AnkiCard("城市？[B]\nA. 西湖\nB. 巴黎", "B. 巴黎\n解析：旧注", "qa", [], "")])
        source = self.root / "旧.apkg"
        with patch("core.anki_exporter.time", return_value=1750000000):
            old.export(str(source))
        text = "质数？[B] A. 4 B. 5 答案：B\n城市？[B] A. 西湖 B. 巴黎 答案：B"
        for options in ({}, {"export_indices": "[0]", "edits": "{}"}):
            data = {"text": text, "previous_pdf": (io.BytesIO(source.read_bytes()), source.name), **options}
            result = self.client.post("/upload", data=data).get_json()
            stats = result["stats"]
            self.assertEqual((stats["matched_changes"], stats["previous_matches"], stats["choices_masked"]), (1, 1, 1))
            self.assertNotIn("source_conflicts", stats)
            self.assertTrue(result["preview"][0]["previous_changed"])
            self.assertNotIn("[B]", str(result["preview"]))
            index = PackageIndex(self.root / "output" / result["files"]["apkg"])
            self.assertEqual(index.guids & PackageIndex(source).guids, {old.deck.notes[0].guid})

    def test_legacy_warning_counts_exported_notes_and_session_versions_stay_out_of_excluded_rows(self):
        from core.package_index import INDEX_FILE, PackageIndex

        raw = "问：原始？答：内容\n问：另一题？答：保留"
        base = self.client.post("/upload", data={"text": raw}).get_json()
        with ZipFile(io.BytesIO(self.download(base, "apkg"))) as archive:
            index = json.loads(archive.read(INDEX_FILE))
        original, kept = [row[0] for row in index["notes"]]
        digest = index.pop("note_versions")[original][0]
        legacy = io.BytesIO()
        with ZipFile(legacy, "w") as archive:
            archive.writestr(INDEX_FILE, json.dumps(index))
            archive.writestr("collection.anki2", b"not a database")

        def send(endpoint, **options):
            return self.client.post(endpoint, data={"text": raw, "edits": '{"0":null}',
                "previous_pdf": (io.BytesIO(legacy.getvalue()), "旧.apkg"),
                "previous_mod": str(base["modified"]), **options})

        for versions in ("bad", {"other": [digest, 0]}, {original: [digest, base["modified"] + 1]}):
            response = send("/upload", session_versions=json.dumps(versions))
            self.assertEqual(response.status_code, 400)
        self.assertEqual(send("/check").get_json()["stats"]["unversioned_matches"], 1)
        result = send("/upload", session_versions=json.dumps({original: [digest, base["modified"]]})).get_json()
        self.assertEqual(result["stats"]["unversioned_matches"], 1)
        self.assertEqual(set(result["session_versions"]), {kept})
        package = self.root / "output" / result["files"]["apkg"]
        self.assertEqual(PackageIndex(package).guids, {kept})
        with self.client.get(result["reference"]["url"]) as ref:
            history = json.loads(ref.get_data())
        self.assertEqual(set(history["note_versions"]), {kept})
        self.assertNotIn(digest, str(history))

    def test_legacy_recovery_is_explicit_and_keeps_private_history_out_of_the_output_directory(self):
        from core.package_index import INDEX_FILE

        raw = "问：原始？答：保密旧值"
        result = self.client.post("/upload", data={"text": raw}).get_json()
        buf = io.BytesIO()
        with ZipFile(io.BytesIO(self.download(result, "apkg"))) as current, ZipFile(buf, "w") as old:
            index = json.loads(current.read(INDEX_FILE))
            del index["scope"]
            old.writestr(INDEX_FILE, json.dumps(index))
            old.writestr("collection.anki2", b"not a database")
        before = set((self.root / "output").iterdir())
        for endpoint in ("/check", "/upload"):
            response = self.client.post(endpoint, data={
                "text": raw, "previous_pdf": (io.BytesIO(buf.getvalue()), "未标范围.apkg")})
            self.assertEqual(response.status_code, 422)
            self.assertTrue(response.get_json()["recover_history"])
            self.assertNotIn("保密", str(response.get_json()))
        for confirmed, filename, expected in (("0", "旧.apkg", 400), ("1", "旧.txt", 400), ("1", "旧.apkg", 200)):
            with self.client.post("/reference/recover", data={
                    "confirmed": confirmed, "history": (io.BytesIO(buf.getvalue()), filename)}) as response:
                self.assertEqual(response.status_code, expected)
                if expected == 200:
                    self.assertTrue(response.cache_control.no_store)
                    self.assertEqual(response.headers["X-Note-Count"], "1")
                    self.assertIn("history.ankiref", response.headers["Content-Disposition"])
                    content = response.get_data()
                    self.assertEqual(json.loads(content)["notes"], index["notes"])
                    self.assertNotIn("保密", content.decode())
        self.assertEqual(set((self.root / "output").iterdir()), before)
        self.assertFalse(any(self.uploads.iterdir()))
        response = self.client.post("/check", data={"text": raw,
            "previous_pdf": (io.BytesIO(content), "恢复.ankiref")})
        self.assertEqual(response.get_json()["stats"]["previous_matches"], 1)

    def test_previous_apkg_is_only_accepted_as_a_single_indexed_reference(self):
        for payload in [
            {"file": (io.BytesIO(b"bad"), "上次.apkg")},
            {"previous_pdf": [(io.BytesIO(b"bad"), "上次.apkg"), (io.BytesIO(b""), "另一个.txt")]},
            {"previous_pdf": (io.BytesIO(b"bad"), "上次.apkg")},
        ]:
            result = self.client.post("/upload", data={"text": "问：哪题？答：保密", **payload})
            self.assertIn(result.status_code, {400, 422})
            self.assertNotIn("保密", str(result.get_json()))
        self.assertFalse(any(self.uploads.glob("*")))
        self.assertFalse((self.root / "output").exists())

    @unittest.skipUnless(find_spec("anki"), "需要可选的 Anki Python 后端")
    def test_previous_pdf_matches_before_edits_across_pages_without_exporting_old_notes(self):
        from anki.collection import Collection, ImportAnkiPackageRequest, ImportAnkiPackageOptions

        old = "问：原题？答：原答\n问：同题？答：旧答案\n{{c1::春}}和{{c3::秋}}\n问：待排除？答：相同\n问：仅旧版？答：不带入"
        new = old.replace("旧答案", "新答案").replace("仅旧版？答：不带入", "仅新版？答：新增")
        opts = {"bidirectional": "true", "format": "all"}
        with patch("pdfplumber.page.Page.extract_text", lambda page: old if page.page_number == 1 else ""), \
                patch("core.anki_exporter.time", return_value=1750000000):
            first = self.upload(**opts).get_json()

        def shifted(page):
            if Path(page.pdf.stream.name).name.startswith("previous-"):
                return old if page.page_number == 1 else ""
            return new if page.page_number == 2 else ""

        edits = {"0": {"front": "修订题", "back": "修订答"}, "3": None}
        with patch("pdfplumber.page.Page.extract_text", shifted), patch("core.anki_exporter.time", return_value=1750000010):
            updated = self.upload(previous_pdf=(io.BytesIO(DEMO.read_bytes()), "旧版.pdf"),
                                  edits=json.dumps(edits), **opts).get_json()
        stats = updated["stats"]
        self.assertEqual((stats["previous_matches"], stats["notes_generated"], stats["cards_generated"]), (2, 4, 8))
        self.assertEqual((len(stats["files"]), stats["total_pages"]), (1, 11))
        self.assertNotIn("不带入", self.download(updated, "flashcards").decode())
        self.assertNotIn("旧答案", str(updated))
        with closing(Collection(str(self.root / "shifted.anki2"))) as collection:
            for result, count in [(first, 5), (updated, 7), (updated, 7)]:
                path = self.root / result["files"]["apkg"]
                path.write_bytes(self.download(result, "apkg"))
                collection.import_anki_package(ImportAnkiPackageRequest(
                    package_path=str(path), options=ImportAnkiPackageOptions()))
                self.assertEqual((collection.note_count(), collection.card_count()), (count, 2 * count))
            fields = [s.split("\x1f") for s in collection.db.list("SELECT flds FROM notes")]
            self.assertEqual([row[1] for row in fields if row[0] == "修订题"], ["修订答"])
            self.assertCountEqual([row[1] for row in fields if row[0] == "同题？"], ["旧答案", "新答案"])
            self.assertEqual([row[3] for row in fields if row[0].startswith("{{c")], ["第2页"])

    @unittest.skipUnless(find_spec("anki"), "需要可选的 Anki Python 后端")
    def test_unmatched_answer_continuations_and_choices_do_not_replace_legacy_ids(self):
        from anki.collection import Collection, ImportAnkiPackageRequest, ImportAnkiPackageOptions

        old = ("问：过渡季节？\n答案：{{c1::春季}}和\n{{c2::秋季}}\n问：四季包括？答：春、夏、\n秋和冬\n"
               "问：哪些是质数？\nA: 4\nB: 5\n答案：B\n问：不变题？答：保留")
        new = old.replace("c2::", "c3::").replace("秋和冬", "秋季和冬季").replace("答案：B", "C: 7\n答案：B、C")

        def package(text, timestamp, *, compare=False, **options):
            if compare:
                options["previous_pdf"] = (io.BytesIO(old.encode()), "旧版.txt")
            with patch("core.anki_exporter.time", return_value=timestamp):
                result = self.client.post("/upload", data={"text": text, **options}).get_json()
            if compare:
                self.assertEqual(result["stats"]["previous_matches"], 1)
            path = self.root / result["files"]["apkg"]
            path.write_bytes(self.download(result, "apkg"))
            return path

        first = package(old, 1750000000)
        changed = package(new, 1750000010, compare=True)
        edited = package(new, 1750000020, compare=True,
                         edits=json.dumps({"1": {"front": "四季包括？", "back": "修订后的四季"}, "2": None}))
        with closing(Collection(str(self.root / "distinct.anki2"))) as collection:
            for path, counts in [(first, (4, 5)), (changed, (7, 9)), (changed, (7, 9)), (edited, (7, 9))]:
                collection.import_anki_package(ImportAnkiPackageRequest(
                    package_path=str(path), options=ImportAnkiPackageOptions()))
                self.assertEqual((collection.note_count(), collection.card_count()), counts)
            rows = [s.split("\x1f") for s in collection.db.list("SELECT flds FROM notes")]
            self.assertCountEqual([r[1] for r in rows if r[0] == "四季包括？"], ["春、夏、秋和冬", "修订后的四季"])
            self.assertCountEqual([r[1] for r in rows if "质数" in r[0]], ["B. 5", "B. 5<br>C. 7"])
            clozes = [collection.get_card(cid) for cid in collection.find_cards("note:Cloze*")]
            self.assertEqual(sorted(c.ord for c in clozes), [0, 0, 1, 2])
            self.assertTrue(all("[...]" in c.question() for c in clozes))

    @unittest.skipUnless(find_spec("anki"), "需要可选的 Anki Python 后端")
    def test_opt_in_answer_correction_updates_one_note_and_keeps_ambiguous_answers(self):
        from anki.collection import Collection, ImportAnkiPackageRequest, ImportAnkiPackageOptions

        old = "问：三加四？答：旧错答\n问：多义？答：甲\n问：多义？答：乙\n问：待排除？答：丙"
        new = "问：三加四？答：更正答案\n问：多义？答：新义\n问：待排除？答：丁"
        data = {"text": new, "previous_pdf": (io.BytesIO(old.encode()), "原始题库.txt"),
                "bidirectional": "true", "update_answers": "true", "edits": '{"2":null}'}
        now = 1750000000.25

        def advance(seconds):
            nonlocal now
            now += seconds

        with patch("core.anki_exporter.time", lambda: now), patch("core.batch.time", lambda: now), \
                patch("core.batch.sleep", advance):
            before = self.client.post("/upload", data={"text": old, "bidirectional": "true"}).get_json()
            after = self.client.post("/upload", data=data).get_json()
        self.assertEqual(after["modified"], before["modified"] + 1)
        stats = after["stats"]
        self.assertEqual((stats["previous_matches"], stats["answers_revised"], stats["answers_ambiguous"]), (1, 1, 1))
        self.assertNotIn("previous_match", before["preview"][0])
        self.assertEqual([row["previous_match"] for row in after["preview"]], [True, False])
        self.assertEqual([row["answer_status"] for row in after["preview"]], ["revised", "ambiguous"])
        for secret in ("旧错答", "更正答案", "新义"):
            self.assertNotIn(secret, str(after))
        with closing(Collection(str(self.root / "revised.anki2"))) as collection:
            for result, count in [(before, 4), (after, 5), (after, 5)]:
                path = self.root / result["files"]["apkg"]
                path.write_bytes(self.download(result, "apkg"))
                collection.import_anki_package(ImportAnkiPackageRequest(
                    package_path=str(path), options=ImportAnkiPackageOptions()))
                self.assertEqual((collection.note_count(), collection.card_count()), (count, count * 2))
            answers = [s.split("\x1f")[1] for s in collection.db.list("SELECT flds FROM notes")]
            self.assertCountEqual(answers, ["更正答案", "甲", "乙", "新义", "丙"])

    def test_reverting_answers_and_swapping_notes_match_the_same_ids_with_material_or_package_references(self):
        from core.package_index import INDEX_FILE

        def entries(result):
            with ZipFile(io.BytesIO(self.download(result, "apkg"))) as archive:
                return json.loads(archive.read(INDEX_FILE))["notes"]

        old = "问：法国首都？答：巴黎\n问：同题？答：甲\n问：同题？答：乙\n四季{{c1::春}}和{{c3::秋}}"
        new = old.replace("巴黎", "柏林").replace("春", "夏").replace("秋", "冬")
        edits = {"0": {"front": "法国首都？", "back": "巴黎"}, "1": {"front": "同题？", "back": "乙"},
                 "2": {"front": "同题？", "back": "甲"}, "3": {"front": "四季{{c1::春}}和{{c3::秋}}", "back": ""}}
        with patch("core.anki_exporter.time", return_value=1750000000):
            first = self.client.post("/upload", data={"text": old}).get_json()
        a, b, c, d = entries(first)
        for name, content in (("旧.txt", old.encode()), ("旧.apkg", self.download(first, "apkg"))):
            for enabled in ("true", "false"):
                with self.subTest(name=name, enabled=enabled):
                    data = {"text": new, "previous_pdf": (io.BytesIO(content), name), "edits": json.dumps(edits),
                            "update_answers": enabled}
                    result = self.client.post("/upload", data=data).get_json()
                    self.assertEqual(entries(result), [a, c, b, d])
                    self.assertEqual(result["stats"]["previous_matches"], 4)
                    self.assertEqual(result["stats"]["matched_changes"], 0)
                    self.assertEqual(result["stats"].get("previous_package", False), name.endswith(".apkg"))
                    self.assertTrue(all(r["previous_match"] and "answer_status" not in r for r in result["preview"]))
                    if enabled == "true":
                        self.assertEqual(result["stats"]["answers_revised"], 0)
                    self.assertNotIn("巴黎", str(result))
                    self.assertNotIn("春", str(result))

    def test_same_second_manual_updates_from_raw_or_reused_package_reach_reviewed_cards(self):
        from anki.collection import Collection, ImportAnkiPackageRequest, ImportAnkiPackageOptions
        from core.package_index import recover_reference

        source = "Q: Color? A: Gray\nQ: City? A: Milan"
        raw = self.root / "原文.txt"
        raw.write_text(source, encoding="utf8")
        now = 1750000000.25

        def advance(seconds):
            nonlocal now
            now += seconds

        def render(name, prior=None, answer=None, **extra):
            form = dict(text=source, bidirectional="true", **extra)
            if prior:
                form.update(previous_pdf=(io.BytesIO(prior.read_bytes()), prior.name),
                            edits=json.dumps({"0": dict(front="Color?", back=answer)}))
            response = self.client.post("/upload", data=form)
            self.assertEqual(response.status_code, 200, response.get_json())
            result = response.get_json()
            path = self.root / (name + ".apkg")
            path.write_bytes(self.download(result, "apkg"))
            return path, result["modified"]

        with patch("core.anki_exporter.time", lambda: now), patch("core.batch.time", lambda: now), \
                patch("core.batch.sleep", side_effect=advance) as pause:
            first, stamp = render("初版")
            raw_change, second = render("修订", raw, "Grey")
            self.assertEqual(second, stamp + 1)
            advance(4.25)
            updated, third = render("银色", first, "Silver")
            latest, fourth = render("金色", first, "Gold")
            self.assertGreater(fourth, third)
            pause.reset_mock()
            render("仅未改项", first, "Red", export_indices="[1]")
            render("仅另存项", first, "Green", separate_answers="[0]", export_indices="[0]")
            render("实际未改", raw, "Gray")
            pause.assert_not_called()

        history = [first, raw_change, updated, latest]
        self.assertEqual(recover_reference(history)[1], 2)
        with closing(Collection(str(self.root / "重导.anki2"))) as db:
            def apply(path):
                db.import_anki_package(ImportAnkiPackageRequest(package_path=str(path), options=ImportAnkiPackageOptions()))
                self.assertEqual((db.note_count(), db.card_count()), (2, 4))

            def records():
                return db.db.all("select c.id, c.nid, c.ord, c.reps, c.due, c.ivl, r.id, r.ease "
                                 "from cards c join revlog r on r.cid=c.id order by c.id")

            apply(first)
            for cid in db.find_cards(""):
                card = db.get_card(cid)
                card.start_timer()
                db.sched.answerCard(card, 4 if card.ord else 1)
            grades = records()
            self.assertEqual(len(grades), 4)
            for item, expected in ((raw_change, "Grey"), (updated, "Silver"), (latest, "Gold"),
                                   (updated, "Gold"), (latest, "Gold")):
                apply(item)
                self.assertEqual(records(), grades)
                answers = [row.split("\x1f")[1] for row in db.db.list("select flds from notes")]
                self.assertCountEqual(answers, [expected, "Milan"])

    def test_preflight_rejects_future_revisions_without_waiting_on_the_current_second(self):
        with patch("core.anki_exporter.time", return_value=1750000001):
            base = self.client.post("/upload", data={"text": "城市 {{c2::台北}}"}).get_json()
        package = self.download(base, "apkg")

        def submit(path):
            return self.client.post(path, data=dict(text="城市 {{c2::新北}}", update_cloze_answers="true",
                                                    previous_pdf=(io.BytesIO(package), "旧.apkg")))

        with patch("core.batch.sleep") as pause:
            with patch("core.batch.time", return_value=1750000000.25):
                future = submit("/check")
                self.assertEqual(future.status_code, 422)
                self.assertIn("上次导出时间晚于本机", future.get_json()["error"])
            with patch("core.batch.time", return_value=1750000001.25):
                result = submit("/check").get_json()
                self.assertEqual(result["stats"]["answers_revised"], 1)
                self.assertNotIn("files", result)
                self.assertEqual([p.name for p in (self.root / "output").iterdir()], [base["files"]["apkg"]])
                pause.assert_not_called()
                with patch("core.anki_exporter.time", return_value=1750000002):
                    written = submit("/upload").get_json()
                pause.assert_called_once_with(0.75)
                self.assertGreater(written["modified"], base["modified"])

    def test_future_timestamp_refuses_stale_revisions_without_sleeping_or_writing(self):
        old = "问：合成成绩？答：80"
        edit = {"0": {"front": "合成成绩？", "back": "95"}}
        with patch("core.anki_exporter.time", return_value=1750000001):
            before = self.client.post("/upload", data={"text": old}).get_json()
        package = self.download(before, "apkg")
        with patch("core.batch.time", return_value=1749999999.25), patch("core.batch.sleep") as pause:
            for data in ({"text": old, "edits": json.dumps(edit), "previous_mod": str(before["modified"])},
                         {"text": old.replace("80", "95"), "previous_pdf": (io.BytesIO(package), "上次.apkg"),
                          "update_answers": "true"}):
                response = self.client.post("/upload", data=data)
                self.assertEqual(response.status_code, 422)
                self.assertIn("上次导出时间晚于本机", response.get_json()["error"])
                self.assertNotIn("合成成绩", str(response.get_json()))
            self.assertEqual([p.name for p in (self.root / "output").iterdir()], [before["files"]["apkg"]])
            data = {"text": old + "\n问：新题？答：新增", "previous_pdf": (io.BytesIO(package), "上次.apkg"),
                    "export_indices": "[1]"}
            selected = self.client.post("/upload", data=data).get_json()
            self.assertEqual(selected["stats"]["previous_matches"], 0)
            pause.assert_not_called()
        with patch("core.batch.time", return_value=1750000001.25), patch("core.batch.sleep") as pause, \
                patch("core.anki_exporter.time", side_effect=lambda: 1750000001.25 + pause.call_args.args[0]):
            after = self.client.post("/upload", data={"text": old, "edits": json.dumps(edit),
                                                      "previous_pdf": (io.BytesIO(package), "上次.apkg")}).get_json()
            pause.assert_called_once_with(0.75)
            self.assertGreater(after["modified"], before["modified"])

    def test_old_answers_are_only_returned_for_unique_revisions_in_explicit_editor(self):
        old = "问：修订？答：旧值\n问：多义？答：旧义甲\n问：多义？答：旧义乙\n问：已删？答：旧版独有"
        current = "问：修订？答：新值\n问：多义？答：新义"
        for endpoint, enabled in [("/upload", True), ("/editor", False), ("/editor", True)]:
            data = {"text": current, "previous_pdf": (io.BytesIO(old.encode()), "首次.txt"),
                    "update_answers": str(enabled)}
            response = self.client.post(endpoint, data=data)
            result = response.get_json()
            self.assertNotIn("旧义", str(result))
            self.assertNotIn("旧版独有", str(result))
            if endpoint == "/editor" and enabled:
                self.assertTrue(response.cache_control.no_store)
                self.assertEqual(result["previous_answers"], {"0": {"back": "旧值", "source": "首次.txt"}})
                self.assertNotIn("旧值", str(result["notes"]))
            else:
                self.assertNotIn("previous_answers", result)
                self.assertNotIn("旧值", str(result))

    def test_answer_correction_does_not_infer_uniqueness_from_exclusions(self):
        opts = {"text": "问：同题？答：甲\n问：同题？答：乙", "update_answers": "true", "edits": '{"0":null}'}
        self.assertEqual(self.client.post("/upload", data=opts).status_code, 400)
        opts["previous_pdf"] = (io.BytesIO("问：同题？答：原答".encode()), "旧题.txt")
        after = self.client.post("/upload", data=opts).get_json()
        self.assertEqual(after["stats"]["previous_matches"], 0)
        self.assertEqual(after["stats"]["answers_ambiguous"], 1)
        self.assertEqual(after["preview"][0]["answer_status"], "ambiguous")

    def test_pasted_questions_can_be_edited_without_a_pdf(self):
        data = {"text": "问：最近的行星？答：水星\nQ: Capital of Italy?\nA: Rome.\n{{c1::春}}与{{c3::秋}}",
                "format": "all", "bidirectional": "on"}
        result = self.client.post("/upload", data=data).get_json()
        self.assertEqual((result["stats"]["total_pages"], result["stats"]["text_lines"]), (0, 4))
        self.assertEqual((result["stats"]["notes_generated"], result["stats"]["cards_generated"]), (3, 6))
        self.assertNotIn("Rome", str(result))
        self.assertNotIn("春", str(result))
        self.check_deck(result, "学习卡片")
        notes = self.client.post("/editor", data=data).get_json()["notes"]
        self.assertEqual(notes[1]["back"], "Rome.")
        self.assertEqual(notes[1]["source"], "粘贴文本")
        data["edits"] = json.dumps({"0": {"front": "最近的行星？", "back": "Mercury"}})
        edited = self.client.post("/upload", data=data).get_json()
        records = json.loads(self.download(edited, "flashcards"))
        self.assertEqual(records[0]["back"], "Mercury")
        self.assertEqual(records[2]["front"], "［…］与［…］")

    def test_numbered_questions_keep_only_prompts_on_front_and_deduplicate(self):
        text = ("1.光年是什么？答：距离单位 问：谁提出？答：某人\n问：光年是什么？答：距离单位\n"
                "序列中少了什么？\n答案：a___b\n二、哪项正确？ A. 甲 B. 乙 答案：B\n"
                "{{c1::隐一}}与{{c3::隐二}}")
        result = self.client.post("/upload", data={"text": text, "format": "all"}).get_json()
        self.assertEqual((result["stats"]["notes_generated"], result["stats"]["cards_generated"]), (5, 6))
        for answer in ("距离单位", "某人", "a___b", "隐一", "隐二"):
            self.assertNotIn(answer, str(result))
        records = json.loads(self.download(result, "flashcards"))
        self.assertEqual([(r["front"], r["back"]) for r in records[:3]],
                         [("光年是什么？", "距离单位"), ("谁提出？", "某人"), ("序列中少了什么？", "a___b")])
        self.assertIn("A. 甲", records[3]["front"])
        self.assertNotIn("答案", records[3]["front"])
        self.assertEqual(records[4]["front"], "［…］与［…］")

    def test_pasted_text_follows_pdfs_and_uses_the_same_limit(self):
        with patch("pdfplumber.page.Page.extract_text", return_value="问：一加一？答：二"):
            data = self.upload(text="问：一加一？答：二\n{{c1::三个}}\n{{c1::四个}}",
                               card_limit="2", format="flashcards").get_json()
        first, second = data["stats"]["files"]
        self.assertEqual(first["notes_generated"], 1)
        self.assertEqual((second["duplicate_notes"], second["limited_notes"]), (1, 1))
        records = json.loads(self.download(data, "flashcards"))
        self.assertEqual([item["back"] for item in records], ["二", "三个"])

    def test_pasted_table_respects_pdf_order_duplicates_limits_and_line_numbers(self):
        text = ("题面\t答案\n一加一？\t二\n单词\t翻译\n单词\t翻译\n多列\t不应\t泄露\n"
                "季节\t{{c1::春}}与{{c3::秋}}\n最后\t超限")
        with patch("pdfplumber.page.Page.extract_text", return_value="问：一加一？答：二"):
            result = self.upload(text=text, format="all", bidirectional="true", card_limit="3").get_json()
        row = result["stats"]["files"][1]
        self.assertEqual((row["notes_generated"], row["duplicate_notes"], row["limited_notes"]), (2, 2, 1))
        self.assertIn("第 5 行", row["issues"][0])
        self.assertEqual(result["stats"]["cards_generated"], 6)
        for hidden in ("春", "秋", "翻译", "泄露"):
            self.assertNotIn(hidden, str(result))
        self.check_deck(result, "学习卡片")
        records = json.loads(self.download(result, "flashcards"))
        self.assertEqual([r["back"] for r in records], ["二", "翻译", "季节\n春与秋"])

    def test_tab_pairs_and_exported_csv_preserve_quotes_commas_and_multiline_answers(self):
        text = 'say "hi"\t"hello, world"\nB\t"第一行\r\n第二行"'
        first = self.client.post("/upload", data={"text": text, "format": "all"}).get_json()
        csv_text = self.download(first, "quizlet").decode("utf-8")
        self.assertTrue(csv_text.startswith("\ufeffTerm,Definition"))
        restored = self.client.post("/editor", data={"text": csv_text}).get_json()["notes"]
        self.assertEqual([(r["front"], r["back"]) for r in restored],
                         [('say "hi"', "hello, world"), ("B", "第一行\n第二行")])
        last = "题目\t答案\n{{c1::甲}}\t"
        note = self.client.post("/editor", data={"text": last}).get_json()["notes"][0]
        self.assertEqual((note["type"], note["back"]), ("cloze", ""))

    def test_explicit_paste_format_applies_only_to_the_paste_and_keeps_physical_line_numbers(self):
        text = '太阳,Sun\n月亮,"Moon,\nsatellite"\n缺列\n季节,{{c1::春}}与{{c3::秋}}'
        table = {"file": (io.BytesIO("地球\tEarth\n太阳\tSun".encode()), "现有.tsv"),
                 "text": text, "paste_format": "csv", "format": "all", "bidirectional": "true"}
        data = self.client.post("/upload", data=table).get_json()
        stats = data["stats"]
        self.assertEqual((stats["notes_generated"], stats["cards_generated"]), (4, 8))
        self.assertEqual(stats["files"][1]["duplicate_notes"], 1)
        self.assertEqual(stats["paste_issue_lines"], [4])
        self.assertNotIn("satellite", str(data))
        self.assertNotIn("秋", str(data))
        records = json.loads(self.download(data, "flashcards"))
        self.assertEqual([n["back"] for n in records], ["Earth", "Sun", "Moon,\nsatellite", "季节\n春与秋"])
        text = "第一章\t天文\n问：最近的恒星？答：太阳"
        for mode, expected in [("text", ["最近的恒星？"]), ("tsv", ["第一章"]), ("auto", ["第一章", "最近的恒星？"])]:
            data = self.client.post("/editor", data={"text": text, "paste_format": mode}).get_json()
            self.assertEqual([n["front"] for n in data["notes"]], expected)
        invalid = self.client.post("/upload", data={"text": text, "paste_format": "other"})
        self.assertEqual(invalid.status_code, 422)
        self.assertIn("粘贴格式", invalid.get_json()["error"])

    def test_unclosed_quote_rejects_incomplete_table_instead_of_exporting_partial_file(self):
        bad = 'Term,Definition\nfirst,answer\nsecond,"未闭合'
        result = self.client.post("/upload", data={"text": bad})
        self.assertEqual(result.status_code, 422)
        self.assertIn("第 3 行", result.get_json()["error"])
        self.assertEqual(result.get_json()["paste_issue_lines"], [3])
        self.assertTrue(result.get_json()["paste_is_table"])
        self.assertNotIn("未闭合", str(result.get_json()))
        result = self.client.post("/upload", data={"file": (io.BytesIO(bad.encode()), "题库.csv"), "text": bad})
        self.assertEqual(result.status_code, 422)
        self.assertNotIn("paste_issue_lines", result.get_json())
        self.assertFalse((self.root / "output").exists())

    def test_table_line_count_and_locations_only_split_cr_or_lf(self):
        text = '题面\t答案\r\n"首题\u2028补充"\t"一\f二\n三"\r无效行'
        result = self.client.post("/upload", data={"text": text, "format": "flashcards"}).get_json()
        self.assertTrue(result["stats"]["paste_is_table"])
        self.assertEqual(result["stats"]["text_lines"], 4)
        self.assertEqual(result["stats"]["paste_issue_lines"], [4])

    def test_quoted_first_cell_and_answer_lines_in_unprefixed_stems(self):
        text = ('\n"首都\n【答案】北京"\t补充\n"两行\n问题"\t正确\n'
                '"City\nAnswer: London"\t{{c1::London}}\n"首府\n答案：西安"\t{{c1::太原}}\n'
                '作者【答案】李白\t\n"选项\nA: 甲\nB: 乙"\t乙')
        for source in ({"text": text}, {"file": (io.BytesIO(text.encode()), "题库.tsv")}):
            with self.subTest(kind=next(iter(source))):
                result = self.client.post("/upload", data=dict(source, format="all")).get_json()
                [file] = result["stats"]["files"]
                self.assertEqual((file["notes_generated"], file["issue_count"]), (5, 1))
                self.assertIn("第 8 行", file["issues"][0])
                for hidden in ("北京", "London", "西安", "太原", "李白"):
                    self.assertNotIn(hidden, str(result))
                records = json.loads(self.download(result, "flashcards"))
                self.assertEqual([(r["front"], r["back"]) for r in records], [
                    ("首都", "北京\n补充"), ("两行\n问题", "正确"), ("City\n［…］", "City\nLondon"),
                    ("作者", "李白"), ("选项\nA: 甲\nB: 乙", "乙")])

    def test_explicit_question_lines_followed_by_tabbed_cloze_do_not_expose_the_answer(self):
        text = "Q: colour?\tA: blue\n问：{{c1::北京}}是首都\t北京\n{{c1::甲}}\t甲"
        result = self.client.post("/upload", data={"text": text}).get_json()
        self.assertEqual([c["front"] for c in result["preview"]], ["colour?", "［…］是首都", "［…］"])

    def test_prefixed_pasted_questions_keep_unlabelled_and_multiline_table_rows(self):
        text = ('问：一加一？\t二\nQ: City?\tA: Rome\n普通\t"保密一\n保密二"\n'
                '问：首都是___\t北京\n问：首都？\t{{c1::伦敦}}\n问：多列\t秘密\t多余\n一加一？\t二')
        result = self.client.post("/upload", data={"text": text, "bidirectional": "true", "format": "all"}).get_json()
        [row] = result["stats"]["files"]
        self.assertEqual((row["notes_generated"], row["duplicate_notes"], result["stats"]["cards_generated"]), (5, 1, 8))
        self.assertIn("第 7 行", row["issues"][0])
        for secret in ("保密", "秘密", "伦敦", "北京", "Rome"):
            self.assertNotIn(secret, str(result))
        records = json.loads(self.download(result, "flashcards"))
        self.assertEqual([(r["front"], r["back"]) for r in records], [
            ("一加一？", "二"), ("City?", "Rome"), ("普通", "保密一\n保密二"),
            ("首都是［…］", "首都是北京"), ("首都？\n［…］", "首都？\n伦敦")])

    def test_answers_in_the_left_column_are_removed_even_for_choices_and_cloze_targets(self):
        text = ("题面\t答案\n问：城市？答：巴黎\t补充说明\nQ: City? A: Rome\tRome\n"
                "问：首都？答：伦敦\t{{c1::伦敦}}\n问：选哪项？ A: 甲 B: 乙 答案：B\t解析内容\n"
                "问：一加一？答：二\t{{c1::三}}\n元素？【答案】氢\t正确答案补充")
        data = self.client.post("/upload", data={"text": text, "format": "all"}).get_json()
        self.assertEqual(data["stats"]["files"][0]["issue_count"], 1)
        self.assertEqual([r["front"] for r in data["preview"]],
                         ["城市？", "City?", "首都？\n［…］", "选哪项？\nA. 甲\nB. 乙", "元素？"])
        self.assertEqual([r["back"] for r in json.loads(self.download(data, "flashcards"))],
                         ["巴黎\n补充说明", "Rome", "首都？\n伦敦", "B. 乙\n解析内容", "氢\n正确答案补充"])

    def test_misread_answers_in_table_prompts_are_reported_without_exposing_the_row(self):
        text = ("题面\t答案\n问：城市？答罗马\t答：伦敦\n首都？答 · 东京都\t其他城市\n"
                "Q: Place? Answer. Hidden A: Elsewhere\tDetails\n问：{{c1::地点}}？答秘密\t备注\n"
                "问：格式？答案限两字\t正常\n问：填空？答：{{c1::内部}}\t说明\n"
                "问：式子？ A - B\t差值\n问：例子？答：正确示范\t背面")
        for source in ({"text": text}, {"file": (io.BytesIO(text.replace("\t", ",").encode()), "练习.csv")}):
            data = self.client.post("/upload", data=dict(source, format="all")).get_json()
            self.assertEqual(data["stats"]["files"][0]["issue_count"], 4)
            self.assertIn("左列问号", str(data["stats"]["files"][0]["issues"]))
            self.assertEqual([r["front"] for r in data["preview"]],
                             ["格式？答案限两字", "填空？\n［…］", "式子？ A - B", "例子？"])
            output = str(data) + self.download(data, "flashcards").decode() + self.download(data, "quizlet").decode()
            for value in ("罗马", "伦敦", "东京都", "其他城市", "Hidden", "Details", "Elsewhere", "秘密", "备注"):
                self.assertNotIn(value, output)

    def test_table_choice_stems_do_not_reveal_letters_in_preview_or_download(self):
        text = ('题面\t答案\n"下列质数（B）\nA. 4\nB. 5"\t答案：B\n'
                '问：请选择（A） A. 甲 B. 乙 答案：A\t说明\n'
                '请选质数（A） A. 4 B. 5\tB')
        data = self.client.post("/upload", data={"text": text, "format": "all"}).get_json()
        self.assertEqual(data["stats"]["paste_issue_lines"], [6])
        self.assertNotIn("（B）", str(data))
        self.assertNotIn("（A）", str(data))
        rows = json.loads(self.download(data, "flashcards"))
        self.assertEqual([n["front"] for n in rows], [n["front"] for n in data["preview"]])
        self.assertEqual([n["back"] for n in rows], ["B", "A. 甲\n说明"])
        self.assertTrue(all("（ ）" in n["front"] for n in rows))

    def test_tab_alignment_does_not_swallow_the_next_two_line_pair_or_change_quizlet_placeholders(self):
        data = self.client.post("/editor", data={"text": "问：试题？\t甲\n问：下题？\n答：乙"}).get_json()
        self.assertEqual([c["back"] for c in data["notes"]], ["甲", "乙"])
        table = "Term,Definition\nQ: City? A: ［…］,Q: City? A: Rome"
        [note] = self.client.post("/editor", data={"text": table}).get_json()["notes"]
        self.assertEqual((note["front"], note["back"]), ("Q: City? A: ［…］", "Q: City? A: Rome"))

    def test_adjacent_question_lines_do_not_drop_tab_rows_or_break_multiline_answers(self):
        text = ('q: Word?\t"first line\nnext line"\nfirst\t1\nQ: Second?\nA: yes\n'
                '问：下题？答：乙\n"跨行\n问题"\t{{c1::甲}}和{{c2::丙}}\n'
                'first\t1\n问：缺答？\n\n答：未配对\n多列\t多余\t秘密')
        result = self.client.post("/upload", data={"text": text, "format": "all", "full_preview": "1"}).get_json()
        [row] = result["stats"]["files"]
        self.assertEqual((row["notes_generated"], row["duplicate_notes"], result["stats"]["cards_generated"]), (5, 1, 6))
        self.assertEqual(result["stats"]["paste_issue_lines"], [10, 12, 13])
        for hidden in ("next line", "yes", "乙", "甲", "丙", "未配对", "秘密"):
            self.assertNotIn(hidden, str(result))
        records = json.loads(self.download(result, "flashcards"))
        self.assertEqual([(r["front"], r["back"]) for r in records], [
            ("Word?", "first line\nnext line"), ("first", "1"), ("Second?", "yes"), ("下题？", "乙"),
            ("跨行\n问题\n［…］和［…］", "跨行\n问题\n甲和丙")])

    def test_question_first_and_then_two_columns_in_paste_and_text_files(self):
        text = ('Q: sky?\nA: blue\n\n题面\t答案\n太阳\tSun\n水的化学式____\tH2O\n'
                '"甲{{c1::一}}\n乙{{c2::二}}"\t补充\n太阳\tSun\n问：收尾？答：秘密')
        for source in [{"text": text}, {"file": (io.BytesIO(text.encode()), "中英.txt")}]:
            result = self.client.post("/upload", data={**source, "format": "all", "bidirectional": "true"}).get_json()
            [row] = result["stats"]["files"]
            self.assertEqual((row["notes_generated"], row["duplicate_notes"], row["issue_count"]), (5, 1, 0))
            self.assertEqual(result["stats"]["cards_generated"], 9)
            self.assertNotIn("H2O", str(result))
            self.assertNotIn("补充", str(result))
            records = json.loads(self.download(result, "flashcards"))
            self.assertEqual([(r["front"], r["back"]) for r in records], [
                ("sky?", "blue"), ("太阳", "Sun"), ("水的化学式［…］", "水的化学式H2O"),
                ("甲［…］\n乙［…］", "甲一\n乙二\n补充"), ("收尾？", "秘密")])

    def test_numbered_and_choice_exercises_before_a_table_preserve_all_rows_and_issue_locations(self):
        text = ("1. 日本首都是哪里？\n答案：东京\n\n下列属于质数的是（ ）\nA. 4\tB. 5\n答案：B\n"
                "判断：地球自转（对）\n题目\t答案\n中国首都\t北京\n"
                '"季节{{c1::春}}\n和{{c3::秋}}"\t补充\n多列\t原值\t不导出\n缺列\n问：尾题？答：终点')
        for source in ({"text": text}, {"file": (io.BytesIO(text.encode()), "题库.txt")}):
            result = self.client.post("/upload", data={**source, "format": "all", "bidirectional": "true",
                                                         "full_preview": "1"}).get_json()
            stats = result["stats"]
            self.assertEqual((stats["text_lines"], stats["notes_generated"], stats["cards_generated"]), (14, 6, 12))
            self.assertEqual(stats["files"][0]["issue_count"], 2)
            if "text" in source:
                self.assertEqual(stats["paste_issue_lines"], [12, 13])
                self.assertTrue(stats["paste_is_table"])
            rows = json.loads(self.download(result, "flashcards"))
            self.assertEqual([r["back"] for r in rows], ["东京", "B. 5", "对", "北京", "季节春\n和秋\n补充", "终点"])
            for hidden in ("北京", "东京", "春", "秋", "终点", "不导出"):
                self.assertNotIn(hidden, str(result))

    def test_repeated_headers_do_not_take_slots_or_change_multiline_cells(self):
        for sep, ext in [(",", "csv"), ("\t", "tsv")]:
            text = ('Front|Back\n太阳|"Sun\nFront|Back\n结束"\n"Front"|"Back"\n月亮|Moon\n'
                    'Front|Back\n季节|{{c1::春}}和{{c3::秋}}\n错行\n末条|超限').replace("|", sep)
            for source in ({"text": text}, {"file": (io.BytesIO(text.encode()), "词汇." + ext)}):
                result = self.client.post("/upload", data={**source, "card_limit": "3", "format": "all",
                                                            "bidirectional": "true"}).get_json()
                [row] = result["stats"]["files"]
                self.assertEqual((row["notes_generated"], row["limited_notes"], row["duplicate_notes"]), (3, 1, 0))
                self.assertEqual(result["stats"]["cards_generated"], 6)
                self.assertIn("第 9 行", row["issues"][0])
                records = json.loads(self.download(result, "flashcards"))
                self.assertEqual([r["back"] for r in records], [f"Sun\nFront{sep}Back\n结束", "Moon", "季节\n春和秋"])
        for prefix, expected in [("问：题？答：甲\n题目\t答案\n", ["题？", "太阳", "月亮"]),
                                 ("", ["太阳", "题目", "月亮"])]:
            text = prefix + "太阳\tSun\n题目\t答案\n月亮\tMoon"
            result = self.client.post("/editor", data={"text": text}).get_json()
            self.assertEqual([n["front"] for n in result["notes"]], expected)

    def test_explicit_table_imports_stay_two_column_even_with_question_labels(self):
        text = "Q: Word?\tone\nQ: Second?\nA: yes\nlast\ttwo"
        for data in [{"file": (io.BytesIO(text.encode()), "题库.tsv")}, {"text": "题面\t答案\n" + text}]:
            result = self.client.post("/upload", data=data).get_json()
            [row] = result["stats"]["files"]
            self.assertEqual((row["notes_generated"], row["issue_count"]), (2, 2))

    def test_tabs_between_choices_are_recognized_only_in_automatic_text_mode(self):
        text = "问：选出偶数？ A. 4\tB. 5\n答案：A\n太阳\tSun"
        for source in ({"text": text}, {"file": (io.BytesIO(text.encode()), "练习.txt")}):
            rows = self.client.post("/editor", data=source).get_json()["notes"]
            self.assertEqual([r["back"] for r in rows], ["A. 4", "Sun"])
        for source in ({"text": "题目\t答案\n" + text}, {"file": (io.BytesIO(text.encode()), "练习.tsv")}):
            rows = self.client.post("/editor", data=source).get_json()["notes"]
            self.assertEqual([r["back"] for r in rows], ["B. 5", "Sun"])

    def test_exported_choices_and_multiple_masked_clozes_round_trip_as_plain_csv_sides(self):
        text = ("问：___是___。\nA. 行星\nB. 恒星\n答案：A\n问：半径___？\nA. 1\nB. 2\n答案：B\n"
                "Q: Two? A: {{c1::Rome}} and {{c2::London}}\n问：首都？答：{{c1::北京}}和{{c2::巴黎}}")
        first = self.client.post("/upload", data={"text": text, "format": "all"}).get_json()
        self.assertEqual((first["stats"]["notes_generated"], first["stats"]["cards_generated"]), (4, 6))
        exported = self.download(first, "quizlet")
        for source in ({"text": exported.decode()}, {"file": (io.BytesIO(exported), "回贴.csv")}):
            result = self.client.post("/upload", data=dict(source, format="all")).get_json()
            self.assertEqual((result["stats"]["notes_generated"], result["stats"]["cards_generated"]), (4, 4))
            self.assertEqual(self.download(result, "quizlet"), exported)
            self.assertEqual([r["type"] for r in result["preview"]], ["qa"] * 4)
            for hidden in ("Rome", "London", "北京", "巴黎"):
                self.assertNotIn(hidden, str(result))

    def test_underscores_and_mask_symbols_do_not_disable_embedded_answer_checks(self):
        text = ("Term,Definition\n问：哪个___？ A: 甲 B: 乙 答案：B,补充说明\n"
                "问：首都？答：北京和［…］,补充\n问：另一题？答：［…］和［…］【答案】保密,说明")
        data = self.client.post("/upload", data={"text": text, "format": "all"}).get_json()
        self.assertEqual([r["front"] for r in data["preview"]], ["哪个___？\nA. 甲\nB. 乙", "首都？", "另一题？"])
        records = json.loads(self.download(data, "flashcards"))
        self.assertEqual([r["back"] for r in records],
                         ["B. 乙\n补充说明", "北京和［…］\n补充", "［…］和［…］【答案】保密\n说明"])

    def test_repeat_count_includes_equivalent_questions_but_not_other_answers(self):
        text = "问：第一题？答：甲\n问：第一题？答：乙\n问：第一题？答：乙\nQ: 第一题？ A: 甲"
        result = self.client.post("/upload", data={"text": text, "format": "all"}).get_json()
        self.assertEqual(result["stats"]["files"][0]["duplicate_notes"], 2)
        records = json.loads(self.download(result, "flashcards"))
        self.assertEqual([record["back"] for record in records], ["甲", "乙"])

    def test_import_equivalent_text_deduplicates_across_files_and_masks_repeated_clozes(self):
        table = "题目\t答案\n词形？\tCafe\u0301\n分隔？\t甲\x1f乙\n控制？\t甲\x07乙"
        pasted = "问：词形？答：Café\n问：分隔？答：甲 乙\n问：控制？答：甲乙\n{{c1::Cafe\u0301}}等于Café"
        result = self.client.post("/upload", data={"file": (io.BytesIO(table.encode()), "词表.tsv"),
                                                   "text": pasted, "format": "all"}).get_json()
        self.assertEqual(result["stats"]["files"][1]["duplicate_notes"], 3)
        self.assertEqual(result["preview"][-1]["front"], "［…］等于［…］")
        self.assertIn("未挖空", result["preview"][-1]["cloze_warning"])
        records = json.loads(self.download(result, "flashcards"))
        self.assertEqual([record["back"] for record in records], ["Café", "甲 乙", "甲乙", "Café等于Café"])
        filled = self.client.post("/editor/fill-repeats", json={"front": "{{c1::Café}}等于Cafe\u0301"})
        self.assertEqual(filled.get_json()["front"], "{{c1::Café}}等于{{c1::Café}}")
        old = io.BytesIO(self.download(result, "apkg"))
        second = self.client.post("/upload", data={"text": pasted.replace("Cafe\u0301", "Café"),
                                                   "previous_pdf": (old, "旧.apkg")}).get_json()
        self.assertEqual(second["stats"]["previous_matches"], 4)

    def test_edits_check_imported_content_before_review_or_export(self):
        change = {"front": "英\x00文？", "back": "Cafe\u0301\r\n解释"}
        side = self.client.post("/review", json={"type": "qa", "original_front": "甲", "edit": change,
                                                "reveal": True}).get_json()
        self.assertEqual((side["question"], side["answer"]), ("英文？", "Café\n解释"))
        data = {"text": "问：英文？答：Café\n问：其他？答：其他"}
        for back, field in (("Cafe\u0301", "front"), ("\x07", "back")):
            change["back"] = back
            result = self.client.post("/upload", data=dict(data, edits=json.dumps({"1": change})))
            self.assertEqual(result.status_code, 400)
            self.assertEqual(result.get_json()["field"], field)

    def test_primary_and_fallback_extraction_dont_inflate_repeat_count(self):
        data = {"text": "监督学习是指从标注数据中学习一个映射函数的机器学习方法。"}
        stats = self.client.post("/upload", data=data).get_json()["stats"]
        self.assertEqual((stats["notes_generated"], stats["files"][0]["duplicate_notes"]), (3, 0))

    def test_blank_and_oversized_text_produce_no_files(self):
        for text in ("  \n", "长" * 100001):
            response = self.client.post("/upload", data={"text": text}, content_type="multipart/form-data")
            self.assertEqual(response.status_code, 400)
        self.assertFalse((self.root / "output").exists())

    def test_empty_batch_distinguishes_blank_files_and_unselected_formats(self):
        files = [(io.BytesIO(data.encode()), name) for name, data in [
            ("空.txt", "  \n"), ("表头.csv", "Front,Back"), ("问答.txt", "问：首题？答：保密"),
            ("普通.txt", "没有格式的短句"), ("错题.tsv", "题目\t答案\n保密\t")]]
        response = self.upload(file=files, card_types="cloze")
        self.assertEqual(response.status_code, 422)
        error = response.get_json()["error"]
        for name, reason in [("空.txt", "文件内容为空"), ("表头.csv", "没有有效数据行"),
                             ("问答.txt", "请勾选问答卡"), ("普通.txt", "未识别到可制卡内容"),
                             ("错题.tsv", "第 2 行")]:
            self.assertIn(name, error)
            self.assertIn(reason, error)
        self.assertNotIn("保密", error)
        self.assertFalse((self.root / "output").exists())

    def test_non_text_pages_do_not_hide_successful_pages_or_expose_answers(self):
        def read(page):
            return "问：原题？答：保密" if page.page_number == 3 else ""

        def objects(page):
            if page.page_number == 2:
                return {"image": [{}]}
            return {"rect": [{}]} if page.page_number == 4 else {}

        with patch("pdfplumber.page.Page.extract_text", read), \
                patch("pdfplumber.page.Page.objects", property(objects)):
            result = self.upload().get_json()
        [row] = result["stats"]["files"]
        self.assertEqual((row["total_pages"], row["notes_generated"], row["issue_count"]), (11, 1, 0))
        self.assertEqual(result["preview"][0]["source"], "第3页")
        warnings = " ".join(row["warnings"])
        self.assertIn("第 2 页，有图片", warnings)
        self.assertIn("OCR", warnings)
        self.assertIn("第 4 页，未提取到文字", warnings)
        self.assertIn("等 8 页，未检测到页面内容", warnings)
        self.assertNotIn("保密", str(result))

    def test_large_edit_field_is_allowed_but_the_total_request_limit_still_applies(self):
        text = "\n".join(f"问：第{i}题？答：原答案" for i in range(600))
        edits = {str(i): {"front": f"第{i}题？", "back": "改后的答案" * 60} for i in range(600)}
        data = {"text": text, "edits": json.dumps(edits, ensure_ascii=False), "format": "flashcards"}
        self.assertGreater(len(data["edits"].encode()), 500000)
        response = self.client.post("/upload", data=data, content_type="multipart/form-data")
        self.assertEqual(response.status_code, 200)
        records = json.loads(self.download(response.get_json(), "flashcards"))
        self.assertEqual(len(records), 600)
        self.assertEqual(records[-1]["back"], edits["599"]["back"])
        with patch.dict(app.config, MAX_CONTENT_LENGTH=500000):
            response = self.client.post("/upload", data=data, content_type="multipart/form-data")
        self.assertEqual(response.status_code, 413)
        self.assertEqual(len(list((self.root / "output").iterdir())), 1)

    def test_incomplete_marked_entries_report_positions_without_exposing_answers(self):
        text = "\n问：没有答案？\n{{c0::保密一}}\n{{c1::保密二}\n问：正常问题？答：保密三\n{{c2::保密四。解释。}}。"
        result = self.client.post("/upload", data={"text": text, "format": "all"}).get_json()
        [row] = result["stats"]["files"]
        self.assertEqual(row["issue_count"], 3)
        self.assertEqual(result["stats"]["paste_issue_lines"], [2, 3, 4])
        for line, warning in enumerate(row["issues"], 2):
            self.assertIn(f"第 {line} 行", warning)
        self.assertNotIn("保密", str(result))
        self.assertEqual(result["stats"]["notes_generated"], 2)
        records = json.loads(self.download(result, "flashcards"))
        self.assertEqual([item["back"] for item in records], ["保密三", "保密四。解释。"])
        self.assertEqual(records[-1]["front"], "［…］")

    def test_optional_issue_report_keeps_all_locations_and_omits_original_content(self):
        def extract(page):
            if page.page_number == 1:
                return "问：完整？答：保密答案\n" + "{{c0::保密内容}}\n" * 7
            return ""

        with patch("pdfplumber.page.Page.extract_text", autospec=True, side_effect=extract):
            result = self.upload(all_issues="1", text="问：秘密问题？", format="flashcards").get_json()
        pdf, pasted = result["stats"]["files"]
        self.assertEqual((pdf["issue_count"], len(pdf["issues"]), pasted["issue_count"]), (7, 5, 1))
        self.assertEqual(result["stats"]["paste_issue_lines"], [1])
        report = result["issue_report"]
        self.assertIn("1. 示例.PDF", report)
        self.assertIn("第 1 页第 8 行", report)
        self.assertIn(str(pdf["total_pages"]) + " 页", report)
        self.assertIn("2. 粘贴文本", report)
        self.assertNotIn("保密", report)
        self.assertNotIn("秘密", report)
        self.assertEqual(len(list((self.root / "output").iterdir())), 1)

    def test_full_paste_issue_locations_include_all_lines_without_disclosing_content(self):
        errors = "".join("{{c0::保密内容}}\n" for _ in range(8))
        basic = self.client.post("/upload", data={"text": errors}).get_json()
        self.assertEqual(basic["paste_issue_lines"], [1, 2, 3, 4, 5])
        for valid in ["", "问：尾题？答：保密答案"]:
            result = self.client.post("/upload", data={"text": errors + valid, "all_issues": "1"}).get_json()
            details = result.get("stats", result)
            self.assertEqual(details["paste_issue_lines"], list(range(1, 9)))
            self.assertEqual(list(details["paste_issue_reasons"].values()), [list(range(1, 9))])
            self.assertNotIn("保密", str(result))

    def test_all_invalid_markers_give_an_actionable_error_and_no_export(self):
        response = self.client.post("/upload", data={"text": "\n{{c501::保密}}"})
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.get_json()["paste_issue_lines"], [2])
        message = response.get_json()["error"]
        self.assertIn("第 2 行", message)
        self.assertIn("500", message)
        self.assertNotIn("保密", message)
        self.assertFalse((self.root / "output").exists())

    def test_full_preview_keeps_original_positions_after_exclusions(self):
        lines = [f"问：第{i}题？答：保密答案{i}" for i in range(7)]
        lines.append("前缀" * 60 + "{{c1::末尾答案}}结束")
        data = {"text": "\n".join(lines)}
        limited = self.client.post("/upload", data=data).get_json()
        self.assertEqual(len(limited["preview"]), 5)
        data.update(full_preview="1", edits='{"0":null,"3":null}')
        full = self.client.post("/upload", data=data).get_json()["preview"]
        self.assertEqual([card["index"] for card in full], [1, 2, 4, 5, 6, 7])
        self.assertTrue(full[-1]["front"].endswith("［…］结束"))
        self.assertNotIn("答案", str(full))

    def test_manual_edit_flags_only_changed_exported_notes_after_normalization_and_selection(self):
        data = {"text": "问：排除？答：略\n问：原文？答：Café\n问：新版？答：自动\n四季有{{c1::春}}和{{c3::夏}}",
                "previous_pdf": (io.BytesIO("问：新版？答：旧版".encode()), "old.txt"),
                "update_answers": "true", "full_preview": "1", "export_indices": "[3,1,2]",
                "edits": json.dumps({"0": None, "1": {"front": " 原文？", "back": "Cafe\u0301 "},
                                     "3": {"front": "四季有{{c1::春}}和{{c3::夏}}", "back": "隐藏补充"}})}
        preview = self.client.post("/upload", data=data).get_json()["preview"]
        self.assertEqual([r["index"] for r in preview], [1, 2, 3])
        self.assertEqual(preview[1]["answer_status"], "revised")
        self.assertEqual([r["index"] for r in preview if r.get("manual_edit")], [3])
        for secret in ["自动", "春", "夏", "隐藏补充"]:
            self.assertNotIn(secret, str(preview))

    def test_fill_repeats_preserves_original_markers_and_skips_conflicting_numbers(self):
        raw = ("Paris 和{{c2::PARIS::city}}与 paris，{{c5::C++}}和C++，"
               "{{c3::巴黎::Paris}}与{{c1::巴黎}}和巴黎。{{c1::cat}} in category")
        response = self.client.post("/editor/fill-repeats", json={"front": raw})
        self.assertTrue(response.cache_control.no_store)
        data = response.get_json()
        self.assertEqual((data["count"], data["skipped"]), (3, 1))
        self.assertEqual(data["front"], "{{c2::Paris}} 和{{c2::PARIS::city}}与 {{c2::paris}}，"
                         "{{c5::C++}}和{{c5::C++}}，{{c3::巴黎::Paris}}与{{c1::巴黎}}和巴黎。{{c1::cat}} in category")
        for bad in [[], {}, {"front": None}, {"front": "无空"}, {"front": "{{c0::隐答}}隐答"},
                    {"front": "{{c2::隐答}}{隐答}"}]:
            error = self.client.post("/editor/fill-repeats", json=bad)
            self.assertEqual(error.status_code, 400)
            self.assertNotIn("隐答", error.get_json()["error"])
        self.assertFalse((self.root / "output").exists())

    def test_review_uses_unsaved_changes_without_generating_files(self):
        data = {"type": "qa", "original_front": "原题", "bidirectional": True,
                "edit": {"front": "修正问题", "back": "修正答案"}}
        for pos, (question, answer) in enumerate([("修正问题", "修正答案"), ("修正答案", "修正问题")]):
            response = self.client.post("/review", json=dict(data, position=pos))
            side = response.get_json()
            self.assertTrue(response.cache_control.no_store)
            self.assertEqual((side["count"], side["question"]), (2, question))
            self.assertNotIn(answer, str(side))
            revealed = self.client.post("/review", json=dict(data, position=pos, reveal=True)).get_json()
            self.assertEqual(revealed["answer"], answer)
        for change in ({"position": 2}, {"type": "other"}, {"edit": {"front": "题", "back": ""}},
                       {"type": "cloze", "original_front": "{{c1::甲}}"}):
            self.assertEqual(self.client.post("/review", json=dict(data, **change)).status_code, 400)
        self.assertFalse((self.root / "output").exists())

    @unittest.skipUnless(find_spec("anki"), "需要可选的 Anki Python 后端")
    def test_review_questions_match_native_cloze_rendering_in_order(self):
        from anki.collection import Collection, ImportAnkiPackageRequest, ImportAnkiPackageOptions

        text = "元素包括{{c2::甲}}、{{c2::乙}}和{{c3::丙::提示}}"
        result = self.client.post("/upload", data={"text": text}).get_json()
        path = self.root / result["files"]["apkg"]
        path.write_bytes(self.download(result, "apkg"))
        with closing(Collection(str(self.root / "render.anki2"))) as collection:
            collection.import_anki_package(ImportAnkiPackageRequest(
                package_path=str(path), options=ImportAnkiPackageOptions()))
            cards = sorted((collection.get_card(cid) for cid in collection.find_cards("")), key=lambda c: c.ord)
            self.assertEqual([card.ord for card in cards], [1, 2])
            for i, card in enumerate(cards):
                data = {"type": "cloze", "original_front": text, "position": i,
                        "edit": {"front": text, "back": "补充说明"}, "bidirectional": True}
                side = self.client.post("/review", json=data).get_json()
                question = re.sub(r"<[^>]*>", "", card.question().split("</style>")[-1]).strip()
                self.assertEqual(side["question"], question)
                self.assertEqual(side["count"], len(cards))
                self.assertNotIn("answer", side)
                self.assertNotIn("补充说明", str(side))
                answer = self.client.post("/review", json=dict(data, reveal=True)).get_json()["answer"]
                self.assertEqual(answer, "元素包括甲、乙和丙\n补充说明")

    @unittest.skipUnless(find_spec("anki"), "需要可选的 Anki Python 后端")
    def test_plain_text_examples_do_not_create_media_in_reverse_or_cloze_cards(self):
        from anki.collection import Collection, ImportAnkiPackageRequest, ImportAnkiPackageOptions

        examples = ["[sound:foo.mp3]", "[anki:tts lang=en_US]hi[/anki:tts]", "[$$]x^2[/$$]"]
        text = "\n".join([f"问：示例{i}？答：{answer}" for i, answer in enumerate(examples)] +
                         ["提示{{c2::中文::[sound:hint.mp3]}}", "符号{{c1::[latex]x^2[/latex]}}"])
        result = self.client.post("/upload", data={"text": text, "bidirectional": "on"}).get_json()
        path = self.root / result["files"]["apkg"]
        path.write_bytes(self.download(result, "apkg"))
        with closing(Collection(str(self.root / "literal.anki2"))) as collection:
            for _ in range(2):
                collection.import_anki_package(ImportAnkiPackageRequest(
                    package_path=str(path), options=ImportAnkiPackageOptions()))
                self.assertEqual((collection.note_count(), collection.card_count()), (5, 8))
            rendered = {}
            for cid in collection.find_cards(""):
                card = collection.get_card(cid)
                question = unescape(re.sub(r"<[^>]*>", "", card.question().split("</style>")[-1]).strip())
                rendered[question] = unescape(re.sub(r"<[^>]*>", "", card.answer()))
                self.assertFalse(card.question_av_tags())
                self.assertFalse(card.answer_av_tags())
            for example in examples:
                self.assertIn(example, rendered)
            self.assertIn("中文", rendered["提示[[sound:hint.mp3]]"])
            self.assertIn("[latex]x^2[/latex]", rendered["符号[...]"])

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

    def test_measurement_echoes_use_the_same_mask_in_both_downloads_and_keep_old_review_numbers(self):
        raw = ("角度 {{c2::−30 °}}，复测 -30°，保留 -30°C\n"
               "转矩 {{c5::12 N·m}}，复测 12N ⋅ m，另有 12 N·m/s")
        data = self.client.post("/upload", data=dict(text=raw, format="all", full_preview="1")).get_json()
        expected = ["角度 ［…］，复测 ［…］，保留 -30°C", "转矩 ［…］，复测 ［…］，另有 12 N·m/s"]
        self.assertEqual([row["front"] for row in data["preview"]], expected)
        self.assertTrue(all("未挖空" in row["cloze_warning"] for row in data["preview"]))
        records = json.loads(self.download(data, "flashcards"))
        self.assertEqual([row["front"] for row in records], expected)
        self.assertEqual([row["back"] for row in records], ["角度 −30 °，复测 -30°，保留 -30°C",
                                                            "转矩 12 N·m，复测 12N ⋅ m，另有 12 N·m/s"])
        rows = list(csv.reader(io.StringIO(self.download(data, "quizlet").decode("utf-8-sig"))))
        self.assertEqual(rows[1:], [[row["front"], row["back"]] for row in records])

        old = "读数{{c1::−30 °}}，复核{{c2::-30°}}，电容{{c3::12 µF ±5%}}，另记{{c3::12μF±5%}}"
        prior = self.client.post("/upload", data=dict(text=old)).get_json()
        self.assertEqual(prior["stats"]["cards_generated"], 3)
        changed = "读数___，复核___，电容___，另记___答案：−30 °、-30°、15 µF ±5%、15μF±5%"
        result = self.client.post("/upload", data=dict(
            text=changed, full_preview="1", update_cloze_answers="true", changes_only="true",
            previous_pdf=(io.BytesIO(self.download(prior, "apkg")), "旧版.apkg")))
        self.assertEqual(result.status_code, 200)
        result = result.get_json()
        self.assertEqual(result["stats"]["cards_generated"], 3)
        self.assertEqual(result["stats"]["matched_changes"], 1)
        self.assertIn("不同编号", result["preview"][0]["cloze_warning"])

    def test_unmarked_echo_is_hidden_before_truncation_and_in_both_plain_downloads(self):
        source = "北京" + "位于" * 60 + "{{c1::北京}}"
        for full in ("0", "1"):
            data = {"text": source, "format": "all", "full_preview": full}
            result = self.client.post("/upload", data=data).get_json()
            self.assertNotIn("北京", str(result))
            self.assertIn("未挖空", result["preview"][0]["cloze_warning"])
            self.assertEqual(result["stats"]["cards_generated"], 1)
            [entry] = json.loads(self.download(result, "flashcards"))
            self.assertEqual(entry["front"], "［…］" + "位于" * 60 + "［…］")
            self.assertEqual(entry["back"].count("北京"), 2)
            rows = list(csv.reader(io.StringIO(self.download(result, "quizlet").decode("utf-8-sig"))))
            self.assertEqual(rows[1:], [[entry["front"], entry["back"]]])

    def test_explicit_questions_keep_short_answers_and_do_not_create_extra_notes(self):
        text = "\n".join([
            "问：离太阳最近的行星？答：水星",
            "问题：物质包括哪些形态？", "答案：固态、液态和气态。还有其他形态。",
            "Q: Capital of Italy?", "A: Rome.",
            "Question: Capital of Italy? Answer: Rome.",
            "问：缺少回答？", "问：一加一等于几？", "答：2",
            "Q: Seasons? A: {{c1::Spring}} and {{c2::Fall}}",
            "答案：不能把这个孤立的回答当成另一道题。"
        ])
        with patch("pdfplumber.page.Page.extract_text", return_value=text):
            result = self.upload(format="all", bidirectional="true").get_json()
            only_cloze = self.upload(card_types="cloze").get_json()
        self.assertEqual((result["stats"]["notes_generated"], result["stats"]["cards_generated"]), (5, 10))
        self.assertEqual(only_cloze["stats"]["notes_generated"], 1)
        self.check_deck(result, "学习卡片")
        self.assertEqual([note["type"] for note in result["preview"]], ["qa"] * 4 + ["cloze"])
        self.assertNotIn("水星", str(result["preview"]))
        self.assertNotIn("Spring", str(result["preview"]))
        records = json.loads(self.download(result, "flashcards"))
        self.assertEqual([item["back"] for item in records[:4]],
                         ["水星", "固态、液态和气态。还有其他形态。", "Rome.", "2"])
        self.assertEqual(records[3]["front"], "一加一等于几？")

    def test_tightly_joined_answers_are_never_in_cloze_questions(self):
        text = ("问：{{c1::北京}}是中国首都答：北京\n{{c2::巴黎}}是法国首都，答案：巴黎\n"
                "问题：{{c1::罗马}}是意大利首都参考答案：罗马\n问：英国首都答：伦敦")
        result = self.client.post("/upload", data={"text": text, "format": "all"}).get_json()
        expected = ["［…］是中国首都", "［…］是法国首都", "［…］是意大利首都", "英国首都"]
        self.assertEqual([item["front"] for item in result["preview"]], expected)
        records = json.loads(self.download(result, "flashcards"))
        self.assertEqual([item["front"] for item in records], expected)
        rows = list(csv.reader(io.StringIO(self.download(result, "quizlet").decode("utf-8-sig"))))
        self.assertEqual([row[0] for row in rows[1:]], expected)
        self.check_deck(result, "学习卡片")
        with closing(sqlite3.connect(self.root / "collection.anki2")) as conn:
            fronts = [fields.split("\x1f")[0] for fields, in conn.execute("SELECT flds FROM notes ORDER BY id")]
        self.assertEqual(fronts, ["{{c1::北京}}是中国首都", "{{c2::巴黎}}是法国首都",
                                  "{{c1::罗马}}是意大利首都", "英国首都"])

    def test_english_answer_keys_never_appear_after_numbered_blanks_in_study_or_edits(self):
        front = "France: {{c1::Paris}}, Germany: {{c2::Berlin}}."
        for label in ("Answers:", "[Answer]", "【Answers】", "Ans:", "[ANS]："):
            labelled = front + " " + label + " Paris, Berlin"
            for text in [labelled, "题面\t答案\n" + labelled + "\t提示"]:
                with self.subTest(text=text):
                    data = self.client.post("/upload", data={"text": text, "format": "all"}).get_json()
                    [preview] = data["preview"]
                    self.assertEqual(preview["front"], "France: ［…］, Germany: ［…］.")
                    self.assertEqual(preview["card_count"], 2)
                    self.assertNotIn("cloze_warning", preview)
                    for i, answer in enumerate(["Paris", "Berlin"]):
                        side = self.client.post("/study", json={"filename": data["files"]["apkg"],
                                                               "index": 0, "position": i}).get_json()
                        self.assertNotIn(answer, side["question"])
                        self.assertNotIn(label, side["question"])
            result = self.client.post("/review", json={"type": "cloze", "original_front": front,
                                                       "edit": {"front": labelled, "back": ""}})
            self.assertEqual(result.status_code, 400)
            self.assertNotIn("Paris", str(result.get_json()))

    def test_judgment_answers_and_explanations_stay_out_of_previews_and_plain_fronts(self):
        text = ("判断：水星是恒星。答案：错误。解析：水星是行星。\n地球是太阳系的一颗行星（正确）\n"
                "判断题：{{c1::太阳}}是恒星（正确）\n机器学习等于AI（对/错）答案：错")
        result = self.client.post("/upload", data={"text": text, "format": "all"}).get_json()
        self.assertEqual(result["stats"]["cards_generated"], 4)
        self.assertEqual(result["preview"][2]["front"], "判断正误：［…］是恒星")
        fronts = [note["front"] for note in result["preview"]]
        for answer in ("错误", "正确", "解析", "水星是行星", "（对/错）"):
            self.assertNotIn(answer, str(result))
        self.check_deck(result, "学习卡片")
        rows = list(csv.reader(io.StringIO(self.download(result, "quizlet").decode("utf-8-sig"))))[1:]
        self.assertEqual([r[0] for r in rows], fronts)
        self.assertEqual([r[1] for r in rows], ["错误。解析：水星是行星。", "正确", "判断正误：太阳是恒星\n正确", "错"])

    def test_explanation_sentences_do_not_generate_notes_or_disclose_cloze_answers(self):
        text = ("最大行星是{{c2::木星}}。\n答案：木星\n解析：体积最大。木星是太阳系最大的行星。\n"
                "Q: Capital?\nA: Paris\nExplanation: France.\n问：哪个季节？答：{{c1::春}}\n解释：气候温和。")
        result = self.client.post("/upload", data={"text": text, "format": "all", "full_preview": "1"}).get_json()
        self.assertEqual((result["stats"]["notes_generated"], result["stats"]["cards_generated"]), (3, 3))
        for word in ("木星", "体积", "Paris", "France", "春", "气候"):
            self.assertNotIn(word, str(result))
        rows = list(csv.reader(io.StringIO(self.download(result, "quizlet").decode("utf-8-sig"))))[1:]
        self.assertEqual([r[0] for r in rows], [note["front"] for note in result["preview"]])
        self.assertEqual([r[1] for r in rows], ["最大行星是木星。\n解析：体积最大。木星是太阳系最大的行星。",
                                               "Paris\nExplanation: France.", "问：哪个季节？答：春\n解释：气候温和。"])
        self.check_deck(result, "学习卡片")

    def test_bad_uploads_return_actionable_errors_without_leaving_files(self):
        for opts in ({"card_types": ""}, {"card_limit": "-1"}, {"card_limit": "x"},
                     {"format": "unknown"}):
            with self.subTest(opts=opts):
                self.assertEqual(self.upload(**opts).status_code, 400)
        self.assertEqual(self.upload(content=b"not a PDF").status_code, 422)
        self.assertFalse((self.root / "output").exists())

    def test_omitted_numbered_answers_stay_out_of_exported_headings_and_tags(self):
        for private, secret in (
            ("1 私有词的定义是内部知识", "内部知识"),
            ("问：顺序？答：\n1 内部知识", "内部知识"),
            ("问：质量？答：\n2.543 kg", "2.543"),
        ):
            data = {"text": f"第一章 公开\n{private}\n问：公开问题？答：公开答案",
                    "format": "all", "card_types": "qa", "full_preview": "1"}
            omitted, kept = self.client.post("/editor", data=data).get_json()["notes"]
            self.assertIn(secret, omitted["back"])
            self.assertEqual(kept["headings"], ["第一章 公开"])
            for selection in ({"edits": '{"0":null}'}, {"export_indices": "[1]"}):
                with self.subTest(private=private, selection=selection):
                    result = self.client.post("/upload", data={**data, **selection}).get_json()
                    self.assertEqual(result["stats"]["notes_generated"], 1)
                    self.assertNotIn(secret, str(result))
                    [record] = json.loads(self.download(result, "flashcards"))
                    self.assertEqual(record["tags"], ["第一章 公开"])
                    self.assertEqual(record["back"], "公开答案")
                    self.assertNotIn(secret.encode(), self.download(result, "quizlet"))
                    with ZipFile(io.BytesIO(self.download(result, "apkg"))) as package:
                        for name in package.namelist():
                            self.assertNotIn(secret.encode(), package.read(name))

    def test_section_title_that_names_a_cloze_answer_is_only_shown_in_the_editor(self):
        data = {"text": "第一章 城市\n第一节 北京\n首都为{{c1::北京}}", "full_preview": "1"}
        result = self.client.post("/upload", data=data).get_json()
        self.assertNotIn("北京", str(result))
        response = self.client.post("/editor", data=data)
        self.assertTrue(response.cache_control.no_store)
        [note] = response.get_json()["notes"]
        self.assertEqual(note["headings"], ["第一章 城市", "第一节 北京"])
        self.assertEqual(note["source"], "粘贴文本")

    def test_answers_require_editor_and_edits_replace_all_three_downloads(self):
        text = "行星的优点是适合反复观测\n元素包括{{c2::甲}}和{{c3::乙}}"
        opts = {"card_types": "qa,cloze", "format": "all", "bidirectional": "on"}
        with patch("pdfplumber.page.Page.extract_text", return_value=text):
            response = self.upload(endpoint="/editor", **opts)
            self.assertTrue(response.cache_control.no_store)
            notes = response.get_json()["notes"]
            self.assertEqual(len(notes), 3)
            self.assertEqual(notes[2]["back"], "")
            self.assertFalse((self.root / "output").exists())
            edits = {"0": {"front": "改后的问题", "back": "改后的答案"}, "1": None,
                     "2": {"front": "元素包括{{c2::丙}}和{{c3::丁::提示}}", "back": "补充"}}
            result = self.upload(edits=json.dumps(edits), **opts).get_json()
        self.assertEqual((result["stats"]["notes_generated"], result["stats"]["cards_generated"]), (2, 4))
        self.assertNotIn("改后的答案", str(result["preview"]))
        self.assertNotIn("丙", str(result["preview"]))
        self.check_deck(result, "学习卡片")
        records = json.loads(self.download(result, "flashcards"))
        self.assertEqual([item["back"] for item in records], ["改后的答案", "元素包括丙和丁\n补充"])
        csv_data = self.download(result, "quizlet").decode("utf-8-sig")
        self.assertEqual(list(csv.reader(io.StringIO(csv_data)))[1:],
                         [[item["front"], item["back"]] for item in records])

    def test_invalid_changes_never_create_partial_files(self):
        with patch("pdfplumber.page.Page.extract_text", return_value="{{c2::甲}}\n{{c2::乙}}"):
            for edits in ([], {"0": None, "1": None}, {"2": None}, {"0": {"front": "无答案"}},
                          {"0": {"front": "{{c3::甲}}", "back": ""}},
                          {"0": {"front": "{{c2::甲}}和{{c2:不应显示}}", "back": ""}},
                          {"0": {"front": "{{c2::乙}}", "back": ""}},
                          {"1": {"front": "{{c2::}}", "back": ""}}):
                with self.subTest(edits=edits):
                    self.assertEqual(self.upload(edits=json.dumps(edits)).status_code, 400)
        self.assertFalse((self.root / "output").exists())

    def test_cloze_edits_keep_review_numbers_attached_to_the_same_answers(self):
        original = "大陆 {{c2::亚洲}} 和城市 {{c5::台北}}"
        text = "问：另题？答：保留\n" + original
        for front in ("大陆 {{c5::亚洲}} 和城市 {{c2::台北}}",
                      "城市 {{c2::台北::城市}}，洲名 {{c5::亚洲::洲名}}",
                      "大陆 {{c5::亚洲::提示}} 和城市 {{c2::北京}}"):
            edit = dict(front=front, back="")
            preview = self.client.post("/review", json=dict(type="cloze", original_front=original, edit=edit))
            self.assertEqual(preview.status_code, 400)
            for url in ("/check", "/upload"):
                rejected = self.client.post(url, data=dict(text=text, edits=json.dumps({"1": edit})))
                self.assertEqual(rejected.status_code, 400)
                error = rejected.get_json()
                self.assertEqual((error["note_index"], error["field"]), (1, "front"))
                self.assertIn("复习记录", error["error"])
                self.assertNotIn("亚洲", str(error))
        self.assertFalse((self.root / "output").exists())
        for front in ("城市 {{c5::台北}}，位于 {{c2::亚洲::洲名}}",
                      "大陆 {{c2::亚洲}}，城市 {{c5::北京}}",
                      "大陆 {{c2::欧洲}}，城市 {{c5::巴黎}}",
                      "大陆 {{c2::亚洲}} 和城市 {{c5::台北}}，又名 {{c5::台北}}"):
            change = {"1": dict(front=front, back="")}
            checked = self.client.post("/check", data=dict(text=text, edits=json.dumps(change)))
            self.assertEqual(checked.get_json()["stats"]["cards_generated"], 3)

    def test_cloze_cycles_keep_nonconsecutive_number_groups_even_when_answers_repeat(self):
        original = "洲 {{c2::亚洲}}，城市 {{c5::台北}}，河 {{c9::淡水河}}，城市 {{c5::台北}}"

        def check(before, after, code):
            result = self.client.post("/review", json=dict(type="cloze", original_front=before,
                                                          edit=dict(front=after, back="")))
            self.assertEqual(result.status_code, code, result.get_json())
            if code == 400:
                self.assertIn("复习记录", result.get_json()["error"])

        check(original, "河 {{c2::淡水河}}，洲 {{c5::亚洲}}，城市 {{c9::台北}}，城市 {{c9::台北}}", 400)
        check(original, "河 {{c9::淡水河}}，城市 {{c5::台北}}，洲 {{c2::亚洲}}", 200)
        check(original, original.replace("淡水河", "基隆河"), 200)
        check(original, original + "，又写作 {{c5::台北}}", 200)
        # 只增减同一答案的重复空仍可编辑。保留一处重复不能掩盖其他编号之间的交换。
        repeated = "{{c2::甲}} {{c5::乙}} {{c9::甲}} {{c9::乙}}"
        check(repeated, "{{c2::乙}} {{c5::甲}} {{c9::甲}} {{c9::乙}}", 400)
        check(repeated, "{{c2::甲}} {{c5::乙}} {{c9::乙}}", 200)
        check(repeated, repeated + " {{c5::甲}}", 200)

    def test_matched_and_restored_cloze_edits_check_the_last_imported_numbering(self):
        text = "旧题 {{c2::甲}}，旧题 {{c5::乙}}"
        prior = json.dumps({"0": dict(front="大陆 {{c2::亚洲}} 和城市 {{c5::台北}}", back="")})
        first = self.client.post("/upload", data=dict(text=text, edits=prior)).get_json()
        package = self.download(first, "apkg")
        before = set((self.root / "output").iterdir())
        for front in ("大陆 {{c5::亚洲}} 和城市 {{c2::台北}}", "城市 {{c2::台北}}，大陆 {{c5::亚洲}}"):
            swapped = json.dumps({"0": dict(front=front, back="")})
            for base in ("matched_edits", "restored_edits"):
                data = {"text": text, "previous_pdf": (io.BytesIO(package), "旧包.apkg"), base: prior, "edits": swapped}
                rejected = self.client.post("/upload", data=data)
                self.assertEqual(rejected.status_code, 400)
                self.assertIn("复习记录", rejected.get_json()["error"])
        self.assertEqual(set((self.root / "output").iterdir()), before)

    def test_edit_errors_target_the_modified_note_and_omit_its_contents(self):
        data = {"text": "问：甲？答：秘密一\n问：乙？答：秘密二"}
        for index, change, field in [
                (0, {"front": "乙？", "back": "秘密二"}, "front"),
                (1, {"front": "甲？", "back": "秘密一"}, "front"),
                (0, {"front": "甲？", "back": "秘密\ud800"}, "back"),
                (1, {"front": "秘密\udfff", "back": "秘密二"}, "front"),
                (1, {"front": "乙？", "back": "{{c1::秘密}}"}, "back")]:
            request = dict(data, edits=json.dumps({str(index): change}))
            result = self.client.post("/upload", data=request)
            self.assertEqual(result.status_code, 400)
            error = result.get_json()
            self.assertNotIn("秘密", str(error))
            self.assertEqual((error["note_index"], error["field"]), (index, field))
            if "重复" in error["error"]:
                self.assertEqual(error["duplicate_index"], 1 - index)
            else:
                self.assertNotIn("duplicate_index", error)
        for index in (0, 1):
            other = 1 - index
            change = {"front": "同题？", "back": f"秘密{other}"}
            request = {"text": "问：同题？答：秘密0\n问：同题？答：秘密1", "edits": json.dumps({str(index): change})}
            error = self.client.post("/upload", data=request).get_json()
            self.assertEqual((error["note_index"], error["duplicate_index"], error["field"]), (index, other, "back"))
            self.assertNotIn("秘密", str(error))
        self.assertFalse((self.root / "output").exists())

    @unittest.skipUnless(find_spec("anki"), "需要可选的 Anki Python 后端")
    def test_edits_update_only_the_intended_note_even_with_ambiguous_legacy_ids(self):
        from anki.collection import Collection, ImportAnkiPackageRequest, ImportAnkiPackageOptions

        sentence = "机器学习的优点是速度快，缺点是较昂贵"
        text = f"{sentence}\n问：机器学习的优点是什么？答：{sentence}\nQ: left A: middle__right\nQ: left__middle A: right"
        data = {"text": text, "card_types": "qa", "bidirectional": "on"}
        with closing(Collection(str(self.root / "identity.anki2"))) as collection:
            def import_edits(timestamp, edits):
                with patch("core.anki_exporter.time", return_value=timestamp):
                    result = self.client.post("/upload", data=dict(data, edits=json.dumps(edits))).get_json()
                path = self.root / result["files"]["apkg"]
                path.write_bytes(self.download(result, "apkg"))
                for _ in range(2):
                    collection.import_anki_package(ImportAnkiPackageRequest(
                        package_path=str(path), options=ImportAnkiPackageOptions()))
                    self.assertEqual((collection.note_count(), collection.card_count()), (5, 10))
                return {guid: fields.split("\x1f")[1] for guid, fields in collection.db.all("select guid, flds from notes")}

            initial = import_edits(1750000000, {})
            self.assertEqual(len(initial), 5)
            self.assertCountEqual(initial.values(), ["速度快", "较昂贵", sentence, "middle__right", "right"])
            for i, (target, excluded, old_answer) in enumerate([
                    (0, 2, "速度快"), (2, 0, sentence), (3, 4, "middle__right"), (4, 3, "right")]):
                edits = {str(target): {"front": "修订题面", "back": "修订答案"}, str(excluded): None}
                expected = {guid: "修订答案" if answer == old_answer else answer for guid, answer in initial.items()}
                self.assertEqual(import_edits(1750000010 + i * 10, edits), expected)
                self.assertEqual(import_edits(1750000015 + i * 10, {}), initial)

    @unittest.skipUnless(find_spec("anki"), "需要可选的 Anki Python 后端")
    def test_edited_download_updates_original_notes_in_a_temporary_collection(self):
        from anki.collection import Collection, ImportAnkiPackageRequest, ImportAnkiPackageOptions

        text = "元素包括氢元素和氧元素\n{{c1::春}}与{{c3::秋}}"
        opts = {"card_types": "qa,cloze", "bidirectional": "on"}
        edits = {"0": {"front": "新问题", "back": "新答案"},
                 "2": {"front": "{{c1::夏}}与{{c3::冬}}", "back": ""}}
        with patch("pdfplumber.page.Page.extract_text", return_value=text):
            original = self.upload(**opts).get_json()
            edited = self.upload(edits=json.dumps(edits), previous_mod=str(original["modified"]),
                                 **opts).get_json()
        self.assertGreater(edited["modified"], original["modified"])
        with closing(Collection(str(self.root / "isolated.anki2"))) as collection:
            for result in (original, edited, edited):
                path = self.root / result["files"]["apkg"]
                path.write_bytes(self.download(result, "apkg"))
                collection.import_anki_package(ImportAnkiPackageRequest(
                    package_path=str(path), options=ImportAnkiPackageOptions()))
                self.assertEqual((collection.note_count(), collection.card_count()), (3, 5))
            answers = "".join(collection.get_card(cid).answer() for cid in collection.find_cards(""))
            for value in ("夏", "冬", "新问题", "新答案"):
                self.assertIn(value, answers)
            self.assertNotIn("春", answers)
