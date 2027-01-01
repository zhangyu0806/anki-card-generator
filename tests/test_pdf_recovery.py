"""离线混合 PDF，验证页码诊断和制卡结果。"""

import hashlib
import io
import json
import sys
import unittest
import zlib
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from pdfplumber.page import Page
from pdfplumber.utils.exceptions import PdfminerException
from PIL import Image

from anki_gen import main
from core.ocr import OCRError
from web.app import app


def synthetic_pdf(pages, image=None, *, page_options=b""):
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
        objects.append(b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 600 800] " + page_options +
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
INCOMPLETE = b" BT /F 16 Tf 20 455 Td (Q: Largest planet?) Tj ET"
TWO_COLUMNS = (b"BT /F 13 Tf 25 600 Td (Q: Capital of Italy?) Tj 0 -30 Td (A: Rome) Tj ET\n"
               b"BT /F 13 Tf 325 600 Td (Q: Capital of Japan?) Tj 0 -30 Td (A: Tokyo) Tj ET\n")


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
        response.request.input_stream.close()
        self.assertFalse(any((self.root / "uploads").glob("*")))
        return response

    def test_partial_scan_revisions_keep_signed_cloze_positions_in_recovered_references(self):
        from core.package_index import PackageIndex, recover_reference

        values = [("−30 °", "＋60 °", "-30°", "+60°"), ("−3.2 V/s", "+1.8 V/s", "-3.2V/s", "+1.8V/s"),
                  ("＋10 °", "＋30 °", "+10°", "+30°")]
        pdf = synthetic_pdf([SCAN] * len(values))

        def send(prior=None, *, indices=None, revision=0, compact=False, switch=None, path="/upload"):
            pages = []
            for i, (a, b, left, right) in enumerate(values):
                if compact:
                    a, b = (right, left) if i == switch else (left, right)
                text = "观测%d 甲 {{c2::%s}}，乙 {{c7::%s}}，组 {{c8::Q%d}}" % (i, a, b, revision)
                pages.append(dict(file=1, page=i + 1, text=text))
            data = dict(file=(io.BytesIO(pdf), "实验记录.pdf"), page_texts=json.dumps(pages))
            if prior:
                data.update(previous_pdf=(io.BytesIO(prior.read_bytes()), prior.name),
                            changes_only="true", update_cloze_answers="true")
            if indices is not None:
                data["export_indices"] = json.dumps(indices)
            response = self.client.post(path, data=data)
            result = response.get_json()
            if switch is not None:
                self.assertEqual(response.status_code, 400, result)
                self.assertIn("复习记录", result["error"])
                self.assertNotIn(values[switch][2], str(result))
                return
            self.assertEqual(response.status_code, 200, result)
            self.assertEqual(result["stats"]["notes_generated"], len(indices or values))
            if path == "/upload":
                return self.root / "output" / result["files"]["apkg"]

        with patch("core.cloze._layout_key", side_effect=lambda word: word):
            prior = send()
        history = [prior]
        for r, selection in enumerate(([0, 1], [1, 2], [2, 0]), 1):
            delta = send(prior, indices=selection, revision=r)
            history.append(delta)
            payload, count = recover_reference([prior, delta], compact=r == 2)
            self.assertEqual(count, len(values))
            prior = self.root / f"第{r}轮.ankiref"
            prior.write_bytes(payload)
        self.assertEqual(PackageIndex(prior).guids, PackageIndex(history[0]).guids)
        for source in (prior, self.root / "合并.ankiref", self.root / "精简.ankiref"):
            if source != prior:
                source.write_bytes(recover_reference(history, compact=source.stem == "精简")[0])
            send(source, revision=4, compact=True, path="/check")
            for i in range(len(values)):
                send(source, revision=4, compact=True, indices=[i], switch=i, path="/check")
                send(source, revision=4, compact=True, indices=[i], switch=i)

    def test_selected_old_answer_still_requires_the_relevant_scan_pages(self):
        from core.package_index import recover_reference

        before = ["问：bank？答：银行", "问：bank？答：河岸"]
        original = self.upload([SCAN, SCAN], page_texts=json.dumps(
            [dict(file=1, page=i, text=t) for i, t in enumerate(before, 1)])).get_json()
        package = self.root / "output" / original["files"]["apkg"]
        ref = json.loads(recover_reference([package])[0])

        def send(path, *pages, **params):
            data = dict(file=(io.BytesIO(synthetic_pdf([SCAN, SCAN])), "讲义.pdf"),
                        previous_pdf=(io.BytesIO(json.dumps(ref).encode()), "旧.ankiref"),
                        previous_original=(io.BytesIO("\n".join(before).encode()), "摘录.txt"),
                        update_answers="true", pages="1" if len(pages) == 1 else "",
                        page_texts=json.dumps([dict(file=1, page=i, text=t) for i, t in enumerate(pages, 1) if t]))
            return self.client.post(path, data={**data, **params})

        current, other = "问：bank？答：河堤", "问：loan？答：贷款"
        for known in (True, False):
            if not known:
                del ref["partial_pages"]
            choices = send("/editor", current).get_json()["original_groups"][0]["choices"]
            choice = next(x for x in choices if x["back"] == "河岸")
            self.assertEqual(choice["page"], 2 if known else None)
            flags = dict(edits="{}", answer_links=json.dumps({"0": choice["key"]}))
            for path in ("/check", "/upload"):
                for args in [(current,), (current, None)]:
                    blocked = send(path, *args, **flags)
                    self.assertEqual(blocked.status_code, 400)
                    self.assertIn("选齐", blocked.get_json()["error"])
                result = send(path, current, other, **flags).get_json()
                stats = result["stats"]
                self.assertEqual((stats["previous_matches"], stats["answer_links"], stats["review_required"]), (1, 1, 1))
                self.assertEqual(stats["cross_page_revisions" if known else "unlocated_revisions"], 1)
                self.assertNotIn("河岸", str(result))

    def test_same_page_in_different_pdfs_does_not_transfer_meaning_or_leak_other_file_names(self):
        from core.package_index import PackageIndex, pdf_name_key, recover_reference

        first = "问：bank？答：银行\nbank 指 {{c2::银行}} 和 {{c4::金融机构}}。"
        second = first.replace("银行", "河岸").replace("金融机构", "河边")
        a, b = "金融.pdf", "地理.pdf"
        loan, river = "问：loan？答：贷款", "问：river？答：河流"

        def generate(materials, prior=None, **extra):
            form = dict(file=[(io.BytesIO(synthetic_pdf([SCAN])), name) for name, _ in materials],
                        full_preview="1", page_texts=json.dumps(
                            [dict(file=i, page=1, text=text) for i, (_, text) in enumerate(materials, 1)]))
            if prior:
                form.update(previous_pdf=(io.BytesIO(prior.read_bytes()), prior.name),
                            update_answers="true", update_cloze_answers="true")
            result = self.upload([SCAN], **form, **extra)
            self.assertEqual(result.status_code, 200, result.get_json())
            data = result.get_json()
            output = self.root / "output"
            reference = data["reference"]
            return data, output / data["files"]["apkg"], output / Path(reference["url"]).name if reference else None

        _, old, _ = generate([(a, first + "\n" + loan), (b, river)])
        ref = self.root / "对照.ankiref"
        ref.write_bytes(recover_reference([old])[0])
        original = PackageIndex(ref)
        self.assertEqual(len(original.pdf_sources), 4)
        changed = [(b, second + "\n" + river), (a, loan)]
        data, delta, new = generate(changed, old, export_indices="[0,1]")
        self.assertEqual(data["stats"]["other_pdf_answers"], 2)
        self.assertEqual(data["stats"]["answers_revised"], 0)
        self.assertEqual([row["other_pdf"] for row in data["preview"]], [True, True])
        part = PackageIndex(delta)
        self.assertTrue(part.guids.isdisjoint(original.guids))
        self.assertEqual(part.pdf_sources, dict.fromkeys(part.guids, pdf_name_key(b)))
        self.assertEqual(PackageIndex(new).pdf_sources, original.pdf_sources | part.pdf_sources)
        self.assertEqual(recover_reference([old, delta]), (new.read_bytes(), 6))
        self.assertEqual(recover_reference([ref, delta]), (new.read_bytes(), 6))
        again, _, _ = generate([(a, first + "\n" + loan), (b, second + "\n" + river)], new)
        self.assertEqual(again["stats"]["previous_matches"], 6)
        self.assertNotIn("other_pdf_answers", again["stats"])

        # 单独修订一份 PDF 时包内不带文件名，但私用对照仍应保护这个来源的同题。
        revised = first.replace("银行", "商业银行")
        update, single, cumulative = generate([(a, revised)], ref)
        self.assertEqual(update["stats"]["answers_revised"], 2)
        self.assertFalse(PackageIndex(single).pdf_sources)
        self.assertEqual(PackageIndex(cumulative).pdf_sources, original.pdf_sources)
        self.assertEqual(recover_reference([old, single]), (cumulative.read_bytes(), 4))
        self.assertEqual(recover_reference([ref, single]), (cumulative.read_bytes(), 4))
        after, other, latest = generate([(b, second)], cumulative)
        self.assertEqual(after["stats"]["other_pdf_answers"], 2)
        self.assertEqual(after["stats"]["answers_revised"], 0)
        self.assertTrue(PackageIndex(other).guids.isdisjoint(original.guids))
        self.assertFalse(PackageIndex(other).pdf_sources)
        self.assertEqual(recover_reference([old, single, other]), (latest.read_bytes(), 6))
        self.assertEqual(PackageIndex(latest).pdf_sources, original.pdf_sources)

        # 若单份 PDF 刚好覆盖旧包所有标识，应额外给出私用对照，卡包依旧是完整包。
        full, combined, private = generate([(a, revised + "\n" + loan + "\n" + river)], old)
        self.assertEqual(full["stats"]["previous_matches"], 4)
        self.assertEqual(PackageIndex(combined).scope, ())
        self.assertFalse(PackageIndex(combined).pdf_sources)
        self.assertIsNotNone(private)
        self.assertEqual(PackageIndex(private).pdf_sources, original.pdf_sources)
        self.assertEqual(recover_reference([old, combined]), (private.read_bytes(), 4))
        check, _, _ = generate([(b, second)], private)
        self.assertEqual(check["stats"]["other_pdf_answers"], 2)
        self.assertEqual(check["stats"]["answers_revised"], 0)

        # 恢复原名、调换顺序或仅更新原文件时，仍能修订。单份 PDF 没有展示文件名。
        for materials in ([(b, river), (a, second)], [(a, second)]):
            result, pkg, _ = generate(materials, ref)
            self.assertEqual(result["stats"]["answers_revised"], 2)
            self.assertNotIn("other_pdf_answers", result["stats"])
            if len(materials) == 1:
                self.assertFalse(PackageIndex(pkg).pdf_sources)
        for materials in ([(b, second)], [(a, second), (a, river)]):
            data, _, _ = generate(materials, ref)
            self.assertEqual(data["stats"]["other_pdf_answers"], 2)
        same, _, _ = generate([(b, first)], ref)
        self.assertEqual(same["stats"]["previous_matches"], 2)
        self.assertNotIn("other_pdf_answers", same["stats"])

    def test_missing_pdf_source_does_not_transfer_reviews_across_partial_or_mixed_materials(self):
        from zipfile import ZipFile
        from core.package_index import INDEX_FILE, PackageIndex, recover_reference

        bank = "问：bank？答：银行\nbank 指 {{c2::银行}} 和 {{c5::金融机构}}。"
        river = bank.replace("银行", "河岸").replace("金融机构", "河边")
        loan = "问：loan？答：贷款"
        original = self.upload([SCAN], page_texts=json.dumps([dict(file=1, page=1, text=bank)])).get_json()
        output = self.root / "output"
        full = output / original["files"]["apkg"]
        legacy = self.root / "旧版.apkg"
        with ZipFile(full) as src, ZipFile(legacy, "w") as dest:
            for name in src.namelist():
                payload = src.read(name)
                if name == INDEX_FILE:
                    index = json.loads(payload)
                    del index["partial_pages"]
                    payload = json.dumps(index).encode()
                dest.writestr(name, payload)
        ref = self.root / "历史.ankiref"
        ref.write_bytes(recover_reference([legacy])[0])
        old = PackageIndex(legacy)
        self.assertFalse(old.partial_pages)

        def generate(texts, prior=legacy, **extra):
            sources = [(io.BytesIO(synthetic_pdf([SCAN] * len(pages))), name) for name, pages in texts]
            values = [dict(file=i, page=j, text=t) for i, (_, pages) in enumerate(texts, 1)
                      for j, t in enumerate(pages, 1) if t is not None]
            result = self.upload([SCAN], file=sources, full_preview="1", page_texts=json.dumps(values),
                                 previous_pdf=(io.BytesIO(prior.read_bytes()), prior.name),
                                 update_answers="true", update_cloze_answers="true", **extra)
            self.assertEqual(result.status_code, 200, result.get_json())
            return result.get_json()

        split = [("词义.pdf", [None, river])]
        mixed = [("地理.pdf", [river]), ("金融.pdf", [loan])]
        data = generate(split, pages="2")
        stats = data["stats"]
        self.assertEqual((stats["answers_revised"], stats["unknown_pdf_answers"], stats["cards_generated"]), (0, 2, 3))
        self.assertNotIn("unlocated_revisions", stats)
        self.assertEqual([note["unknown_pdf"] for note in data["preview"]], [True, True])
        delta = output / data["files"]["apkg"]
        self.assertTrue(PackageIndex(delta).guids.isdisjoint(old.guids))
        cumulative = output / Path(data["reference"]["url"]).name
        self.assertEqual(recover_reference([legacy, delta]), (cumulative.read_bytes(), 4))
        self.assertEqual(generate(split, cumulative, pages="2")["stats"]["previous_matches"], 2)
        # 旧包未记录页码，即使这次的新词义来自粘贴文字，缺页时也不能当作对原义的修订。
        for prior in (legacy, ref):
            plain = generate([("词义.pdf", [None, loan])], prior, pages="2", text=river)
            self.assertEqual(plain["stats"]["unknown_pdf_answers"], 2)
            self.assertEqual(plain["stats"]["answers_revised"], 0)
            self.assertNotIn("银行", str(plain))
        for materials, prior in ((split, ref), (mixed, legacy), (mixed[::-1], ref), (mixed, full)):
            check = generate(materials, prior)["stats"]
            self.assertEqual((check["answers_revised"], check["unknown_pdf_answers"]), (0, 2))
        limited = generate(split, pages="2", card_limit="1")
        self.assertEqual(limited["stats"]["unknown_pdf_answers"], 1)
        exact = generate([("词义.pdf", [None, bank])], pages="2")["stats"]
        self.assertEqual(exact["previous_matches"], 2)
        self.assertNotIn("unknown_pdf_answers", exact)
        # 整份、已读齐的单份 PDF 仍可明确要求按唯一题面修订，旧版原材料也可用来核对。
        complete = [("词义.pdf", [loan, river])]
        result = generate(complete)
        updated = result["stats"]
        self.assertEqual(updated["answers_revised"], 2)
        self.assertNotIn("unknown_pdf_answers", updated)
        self.assertEqual(updated["unlocated_revisions"], 2)
        self.assertEqual(updated["unverified_clozes"], 1)
        self.assertEqual(updated["review_required"], 2)  # 填空同时缺少旧页码和完整的编号核对依据。
        self.assertEqual([n.get("unlocated_revision", False) for n in result["preview"]], [False, True, True])
        self.assertNotIn("河岸", str(result["preview"]))
        for prior in (legacy, ref):
            for selection, expected in (("[0]", 0), ("[1]", 1), ("[2]", 1)):
                part = generate(complete, prior, export_indices=selection)["stats"]
                self.assertEqual(part.get("unlocated_revisions", 0), expected)
                self.assertEqual(part.get("review_required", 0), expected)
        self.assertNotIn("unlocated_revisions", generate(complete, full)["stats"])
        # 先完整匹配再手改，也会沿用这张缺少旧页码的卡。另存不应继续报警。
        manual = json.dumps({"0": {"front": "bank？", "back": "河岸"}})
        for prior in (legacy, ref):
            changed = generate([("词义.pdf", [bank])], prior, edits=manual)
            self.assertEqual((changed["stats"]["answers_revised"], changed["stats"]["review_required"]), (0, 1))
            self.assertTrue(changed["preview"][0]["unlocated_revision"])
            self.assertNotIn("old_pdf_page", changed["preview"][0])
            kept = generate([("词义.pdf", [bank])], prior, edits=manual, separate_answers="[0]")
            self.assertNotIn("review_required", kept["stats"])

    def test_paste_cannot_overwrite_omitted_or_unread_pdf_meanings_in_a_mixed_batch(self):
        from core.package_index import PackageIndex, recover_reference

        first = "问：bank？答：银行\nbank 指 {{c2::银行}}。"
        other = "问：color？答：颜色"
        river = first.replace("银行", "河岸")
        output = self.root / "output"

        def pages(values):
            return json.dumps([dict(file=1, page=i, text=t) for i, t in values.items()])

        for companion in ("", "问：附题？答：保留"):
            old = self.upload([SCAN, SCAN], page_texts=pages({1: first, 2: other}), text=companion).get_json()
            package = output / old["files"]["apkg"]
            self.assertEqual(bool(PackageIndex(package).pdf_sources), bool(companion))
            ref = self.root / "已导入.ankiref"
            ref.write_bytes(recover_reference([package])[0])

            def compare(prior, *, name="讲义.pdf", selected="2", values=None, text=river, **extra):
                data = self.upload([SCAN, SCAN], file=(io.BytesIO(synthetic_pdf([SCAN, SCAN])), name),
                                   page_texts=pages(values or {2: other}), pages=selected, text=text,
                                   previous_pdf=(io.BytesIO(prior.read_bytes()), prior.name), full_preview="1",
                                   update_answers="true", update_cloze_answers="true", **extra)
                self.assertEqual(data.status_code, 200, data.get_json())
                return data.get_json()

            for previous in (package, ref):
                partial = compare(previous, export_indices="[1,2]")
                self.assertEqual(partial["stats"]["omitted_page_answers"], 2)
                self.assertEqual(partial["stats"]["answers_revised"], 0)
                self.assertEqual([n["omitted_page"] for n in partial["preview"]], [True, True])
                delta = output / partial["files"]["apkg"]
                self.assertTrue(PackageIndex(delta).guids.isdisjoint(PackageIndex(previous).guids))
                merged = output / Path(partial["reference"]["url"]).name
                self.assertEqual(recover_reference([previous, delta])[0], merged.read_bytes())
                self.assertEqual(compare(merged)["stats"]["previous_matches"], 3)
                self.assertEqual(compare(previous, text=first)["stats"]["previous_matches"], 3)
                missed = compare(previous, selected="")
                self.assertEqual(missed["stats"]["unverified_page_answers"], 2)
                self.assertEqual(missed["stats"]["answers_revised"], 0)
                if companion:
                    self.assertEqual(compare(previous, name="另一份.pdf")["stats"]["other_pdf_answers"], 2)
                moved = compare(previous, selected="", values={1: "问：完整？答：是", 2: other})
                self.assertEqual((moved["stats"]["answers_revised"], moved["stats"]["from_pdf_revisions"],
                                  moved["stats"]["review_required"]), (2, 2, 2))
                self.assertEqual([n["old_pdf_page"] for n in moved["preview"] if "old_pdf_page" in n], [1, 1])
                self.assertNotIn("银行", str(moved))

    def test_paginated_answer_revisions_keep_other_meanings_and_only_export_selected_page_numbers(self):
        from core.package_index import PackageIndex, recover_reference

        first = "问：bank？答：银行\nbank 指 {{c2::银行}}。\n问：同题？答：相同\n问：保密？答：未导出"
        second = first.replace("银行", "河岸")
        pages = [SCAN, SCAN, SCAN]

        def generate(values, prior=None, **extra):
            form = dict(pages=",".join(map(str, values)), full_preview="1",
                        page_texts=json.dumps([dict(file=1, page=n, text=v) for n, v in values.items()]))
            if prior:
                form.update(previous_pdf=(io.BytesIO(prior.read_bytes()), "对照.ankiref"),
                            update_answers="true", update_cloze_answers="true")
            result = self.upload(pages, **form, **extra)
            self.assertEqual(result.status_code, 200, result.get_json())
            data = result.get_json()
            output = self.root / "output"
            return data, output / data["files"]["apkg"], output / Path(data["reference"]["url"]).name

        _, old, ref = generate({1: first}, edits='{"3":null}')
        original = PackageIndex(ref)
        self.assertEqual(original.partial_pages, dict.fromkeys(original.guids, 1))
        self.assertEqual(len(original.guids), 3)
        data, selected, new = generate({2: second}, ref, edits='{"3":null}', export_indices="[0,1]")
        self.assertEqual(data["stats"]["omitted_page_answers"], 2)
        self.assertEqual(data["stats"]["answer_conflicts"], 0)
        editor = self.client.post("/editor", data={
            "file": (io.BytesIO(synthetic_pdf(pages)), "讲义.pdf"), "pages": "2",
            "page_texts": json.dumps([dict(file=1, page=2, text=second)]),
            "previous_pdf": (io.BytesIO(ref.read_bytes()), "对照.ankiref"),
            "update_answers": "true", "update_cloze_answers": "true"}).get_json()
        self.assertEqual(editor["unmerged_answers"], {
            str(i): {"answer_status": "ambiguous", "omitted_page": True} for i in (0, 1)})
        self.assertEqual(editor["previous_answers"], {})
        self.assertNotIn("银行", str(editor))
        self.assertEqual(data["stats"]["answers_revised"], 0)
        self.assertEqual([row["omitted_page"] for row in data["preview"]], [True, True])
        part = PackageIndex(selected)
        self.assertTrue(part.guids.isdisjoint(original.guids))
        self.assertEqual(part.partial_pages, dict.fromkeys(part.guids, 2))
        self.assertEqual(PackageIndex(new).partial_pages, original.partial_pages | part.partial_pages)
        self.assertEqual(recover_reference([old, selected], from_empty=True), (new.read_bytes(), 5))
        self.assertEqual(recover_reference([ref, selected]), (new.read_bytes(), 5))
        again, _, _ = generate({2: second}, new, edits='{"3":null}')
        self.assertEqual(again["stats"]["previous_matches"], 3)
        self.assertNotIn("omitted_page_answers", again["stats"])

        # 同页校正可以修订。确认移页后把旧页也选入，仍须只剩一份待修订的答案。
        for values in ({1: second}, {1: "问：其他？答：原文", 2: second}):
            updated, _, _ = generate(values, ref)
            self.assertEqual(updated["stats"]["answers_revised"], 2)
            self.assertNotIn("omitted_page_answers", updated["stats"])

    def test_unread_old_page_cannot_transfer_its_reviews_to_another_meaning(self):
        from core.package_index import PackageIndex, recover_reference

        first = "问：bank？答：银行\nbank 指 {{c2::银行}}。\n问：同题？答：相同"
        second = first.replace("银行", "河岸")

        def submit(texts, prior=None, **form):
            form.update(full_preview="1", page_texts=json.dumps(
                [dict(file=1, page=n, text=text) for n, text in texts.items()]))
            if prior:
                form.update(previous_pdf=(io.BytesIO(prior.read_bytes()), prior.name),
                            update_answers="true", update_cloze_answers="true")
            response = self.upload([SCAN] * 3, **form)
            self.assertEqual(response.status_code, 200, response.get_json())
            data = response.get_json()
            output = self.root / "output"
            ref = output / Path(data["reference"]["url"]).name if data.get("reference") else None
            return data, output / data["files"]["apkg"], ref

        _, _, ref = submit({1: first}, pages="1")
        _, full, _ = submit({1: first})
        self.assertEqual(PackageIndex(full).partial_pages, dict.fromkeys(PackageIndex(ref).guids, 1))
        for prior in (ref, full):
            for pages in ("1-2", ""):
                with self.subTest(previous=prior.suffix, pages=pages):
                    data, new, updated = submit({2: second}, prior, pages=pages, edits='{"2":null}')
                    self.assertEqual(data["stats"]["unverified_page_answers"], 2)
                    self.assertEqual(data["stats"]["answers_revised"], 0)
                    self.assertEqual([row["unverified_page"] for row in data["preview"]], [1, 1])
                    self.assertNotIn("银行", str(data["preview"]))
                    self.assertTrue(PackageIndex(prior).guids.isdisjoint(PackageIndex(new).guids))
                    self.assertEqual(len(PackageIndex(updated).guids), 5)
                    self.assertEqual(recover_reference([prior, new]), (updated.read_bytes(), 5))
                    again, _, _ = submit({1: first, 2: second}, updated)
                    self.assertEqual(again["stats"]["previous_matches"], 5)
                    self.assertEqual(again["stats"]["matched_changes"], 0)

        # 原页没有匹配到题目，或者虽有其他题但仍有漏答，均不宜直接改写旧卡。
        for text in ("目录", "问：其他？答：正确\n问：bank？"):
            data, _, _ = submit({1: text, 2: second}, full)
            self.assertEqual(data["stats"]["unverified_page_answers"], 2)
            self.assertEqual(data["stats"]["previous_matches"], 1)
        # 排除、限量按原序号处理。确认旧页有其他完整题目后，正常的移页改答仍可进行。
        data, _, _ = submit({2: second}, full, card_limit="1")
        self.assertEqual(data["stats"]["unverified_page_answers"], 1)
        for values in ({1: second}, {1: "问：其他？答：正确", 2: second}):
            data, _, _ = submit(values, full)
            self.assertEqual(data["stats"]["answers_revised"], 2)
            self.assertNotIn("unverified_page_answers", data["stats"])

    def test_pdf_upload_is_independent_of_server_console_encoding(self):
        with io.TextIOWrapper(io.BytesIO(), encoding="gbk") as log, redirect_stdout(log):
            data = self.upload([QA]).get_json()
            self.assertEqual(data["stats"]["notes_generated"], 1)
            self.assertEqual(log.errors, "strict")
            log.flush()
            self.assertEqual(log.buffer.getvalue(), b"")

    def test_scans_with_page_numbers_and_visible_questions_are_counted_separately(self):
        pages = [QA, SCAN + FOOTER, SCAN, b"", LOGO + FOOTER, SCAN + QA, b"20 50 10 10 re f"]
        data = self.upload(pages).get_json()
        row, = data["stats"]["files"]
        self.assertEqual(row["page_issues"], {"images": [3], "blank": [4], "sparse": [2, 6], "other": [7]})
        self.assertEqual((row["notes_generated"], row["duplicate_notes"]), (1, 1))
        self.assertEqual(row["mixed_pages"], [6])
        self.assertEqual(data["preview"][0]["source"], "第1页")
        self.assertIn("第 2、6 页，大图", data["issue_report"])
        self.assertNotIn("Rome", str(data))
        selected = self.upload(pages, pages="5-6").get_json()
        self.assertEqual(selected["stats"]["files"][0]["page_issues"], {"sparse": [6]})
        self.assertEqual(selected["preview"][0]["source"], "第6页")
        self.assertNotIn("第 2", selected["issue_report"])

    def test_off_page_questions_never_become_cards_or_hide_scans(self):
        invisible = b"BT /F 10 Tf 640 500 Td (Q: Outside? A: Private) Tj ET"
        pages = [QA, SCAN + invisible, invisible.replace(b"640 500", b"20 900"),
                 SCAN + invisible.replace(b"640 500", b"-400 320")]
        data = self.upload(pages).get_json()
        self.assertEqual([row["front"] for row in data["preview"]], ["Capital of Italy?"])
        self.assertEqual(data["stats"]["files"][0]["page_issues"], {"images": [2, 4], "blank": [3]})
        self.assertNotIn("Outside", str(data))

    def test_crop_box_excludes_other_quadrants_from_single_and_batch_text_in_all_rotations(self):
        page = QA + (b" BT /F 12 Tf 350 550 Td (SECRET1) Tj ET"
                     b" BT /F 12 Tf 20 300 Td (SECRET2) Tj ET"
                     b" BT /F 12 Tf 350 300 Td (SECRET3) Tj ET")
        for angle in (0, 90, 180, 270):
            options = b"/Rotate %d /CropBox [0 400 300 800] " % angle
            pdf = synthetic_pdf([page], page_options=options)
            for endpoint in ("/pdf/page-text", "/pdf/page-texts"):
                with self.subTest(angle=angle, endpoint=endpoint), self.client.post(endpoint, data={
                        "file": (io.BytesIO(pdf), "裁切.pdf"), "page": "1", "pages": "1"}) as response:
                    row = json.loads(response.data.splitlines()[0])
                    self.assertIn("Rome" if angle < 180 else "emoR", row["text"])
                    self.assertNotIn("SECRET" if angle < 180 else "TERCES", row["text"])
        data = self.upload([QA], file=(io.BytesIO(synthetic_pdf([page], page_options=b"/CropBox [0 400 300 800] ")),
                                      "裁切.pdf")).get_json()
        self.assertEqual(data["stats"]["notes_generated"], 1)

    def test_long_headers_and_footers_do_not_hide_scans_or_replace_usable_questions(self):
        header = b"BT /F 8 Tf 20 735 Td (" + b"Reference " * 10 + b") Tj ET\n"
        footer = header.replace(b"735", b"35")
        body = header.replace(b"735", b"400")
        question = QA.replace(b"500", b"770")
        pages = [SCAN + header, SCAN + footer, SCAN + body, LOGO + header, SCAN + header + question,
                 SCAN + header + QA, SCAN + footer + header]
        data = self.upload(pages).get_json()
        row, = data["stats"]["files"]
        self.assertEqual(row["page_issues"], {"sparse": [1, 2, 5, 7]})
        self.assertEqual(data["preview"][0]["source"], "第5页")
        self.assertIn("页眉页脚", data["issue_report"])
        self.assertNotIn("Rome", str(data))
        selected = self.upload(pages, pages="2-6", page_texts=json.dumps([
            {"file": 1, "page": 2, "text": "问：已校对？答：是"}])).get_json()
        self.assertEqual(selected["stats"]["files"][0]["page_issues"], {"sparse": [5]})

    def test_half_page_scans_beside_long_native_questions_require_manual_review(self):
        questions = b"".join(
            b"BT /F 12 Tf 15 %d Td (Q: What is the capital of %s? A: %s) Tj ET\n" % row
            for row in [(690, b"Italy", b"Rome"), (645, b"Japan", b"Tokyo"), (110, b"France", b"Paris")])
        middle = b"q 600 0 0 400 0 200 cm /Im Do Q\n"
        right = b"q 300 0 0 800 300 0 cm /Im Do Q\n"
        strip = b"q 600 0 0 200 0 200 cm /Im Do Q\n"
        tiles = strip + strip.replace(b"0 200 cm", b"0 400 cm")
        pages = [middle, right, tiles, SCAN, strip * 3, LOGO, middle + QA]
        pdf = synthetic_pdf([image + questions + FOOTER for image in pages])
        data = self.upload([], file=(io.BytesIO(pdf), "混排.pdf")).get_json()
        row, = data["stats"]["files"]
        self.assertEqual(row["page_issues"], {"sparse": [1, 2, 3]})
        self.assertEqual(row["mixed_pages"], [1, 2, 3])
        self.assertEqual(row["notes_generated"], 4)
        self.assertEqual([q["source"] for q in data["preview"]], ["第1页"] * 3 + ["第7页"])
        self.assertIn("图外", data["issue_report"])
        self.assertNotIn("Rome", str(data))
        with self.client.post("/pdf/page-texts", data={
                "file": (io.BytesIO(pdf), "混排.pdf"), "pages": "1,4", "card_types": "qa"}) as response:
            mixed, normal, _ = map(json.loads, response.data.splitlines())
            self.assertIn("大图页", mixed["error"])
            self.assertNotIn("text", mixed)
            self.assertEqual(normal["check"]["notes"], 3)
        with self.client.post("/pdf/page-text", data={
                "file": (io.BytesIO(pdf), "混排.pdf"), "page": "1"}) as response:
            self.assertIn("Rome", response.get_json()["text"])

    def test_native_text_above_and_beside_scan_does_not_count_as_text_inside(self):
        top = b"BT /F 11 Tf 232 708 Td (Q: What is the capital of Italy? A: Rome) Tj ET\n"
        side = b"".join(b"BT /F 11 Tf 18 %d Td (Q: Capital of %s? A: %s) Tj ET\n" % row
                        for row in [(620, b"UK", b"London"), (420, b"US", b"Washington"), (220, b"Canada", b"Ottawa")])
        inside = b"BT /F 11 Tf 260 315 Td (Body text) Tj ET\n"
        single = b"q 400 0 0 600 200 90 cm /Im Do Q\n"
        tiled = b"".join(b"q 200 0 0 300 %d %d cm /Im Do Q\n" % (x, y)
                         for x in (200, 400) for y in (90, 390))
        pages = [top + side + image for image in (single, tiled, single + inside, tiled + inside,
                                                  single.replace(b"400", b"399"))]
        row, = self.upload(pages).get_json()["stats"]["files"]
        self.assertEqual(row["page_issues"], {"sparse": [1, 2]})
        self.assertEqual(row["mixed_pages"], [1, 2])
        self.assertEqual(row["notes_generated"], 4)
        with self.client.post("/pdf/page-texts", data={
                "file": (io.BytesIO(synthetic_pdf(pages)), "组合.pdf"), "pages": "1-3", "card_types": "qa"}) as response:
            one, two, three, end = map(json.loads, response.data.splitlines())
            self.assertEqual(end, {"done": True})
            self.assertEqual([one["page"], two["page"], three["page"]], [1, 2, 3])
            self.assertIn("大图页", one["error"])
            self.assertIn("大图页", two["error"])
            self.assertEqual(three["check"]["notes"], 4)

    def test_body_overlap_uses_both_coordinates_and_includes_shared_tile_edges(self):
        from core.pdf_parser import _outside_body

        rectangles = {(0, 0, 2, 2), (2, 2, 4, 4), (0, 4, 1, 5), (4, 0, 5, 1)}
        for points in ([], [(2, 2)], [(0, 0), (5, 1), (1, 5)], [(2, 1), (3, 4), (2, 1)], [(1, 2), (3, 1)]):
            expected = {r for r in rectangles if not any(r[0] <= x <= r[2] and r[1] <= y <= r[3] for x, y in points)}
            self.assertEqual(_outside_body(rectangles, points), expected)
            for r in rectangles:
                self.assertEqual(_outside_body({r}, points), {r} & expected)

    def test_tiled_images_union_counts_only_visible_area_even_at_the_half_page_boundary(self):
        def tile(x, y, w, h):
            return b"q %d 0 0 %d %d %d cm /Im Do Q\n" % (w, h, x, y)

        tiles = [tile(x, y, 150, 200) for y in range(0, 800, 200) for x in range(0, 600, 150)]
        overlap = tile(0, 0, 240, 800) + tile(10, 0, 240, 800)
        outside = tile(-500, 0, 600, 800) + tile(500, 0, 600, 800)
        pages = [QA, b"".join(tiles) + FOOTER, overlap + FOOTER, outside + FOOTER,
                 b"".join(tiles[:8]) + FOOTER, b"".join(tiles[:7]) * 2 + FOOTER,
                 tile(0, 0, 300, 410) + tile(0, 400, 300, 400) + QA]
        row, = self.upload(pages).get_json()["stats"]["files"]
        self.assertEqual(row["page_issues"], {"sparse": [2, 5, 7]})
        self.assertEqual(row["duplicate_notes"], 1)

    def test_undecodable_glyphs_are_not_literal_cid_examples_or_a_second_sparse_warning(self):
        glyphs = b"BT /F 12 Tf 20 600 Td (" + b"\\001\\002\\003" * 8 + b") Tj ET"
        literal = b"BT /F 12 Tf 20 600 Td (\\(cid:123\\)) Tj ET"
        pages = [QA, glyphs, literal, SCAN + glyphs + QA]
        data = self.upload(pages).get_json()
        self.assertEqual(data["stats"]["files"][0]["page_issues"], {"damaged": [2, 4]})
        self.assertIn("第 2、4 页，文字层含无法识别的字符", data["issue_report"])
        self.assertNotIn("cid:", data["issue_report"])
        repaired = self.upload(pages, pages="1-3", page_texts=json.dumps([
            dict(file=1, page=2, text="问：校对？答：正常")])).get_json()
        self.assertIsNone(repaired["issue_report"])
        self.assertEqual(repaired["stats"]["notes_generated"], 2)
        self.assertEqual(self.upload([glyphs]).get_json()["pdf_issues"][0]["page_issues"], {"damaged": [1]})

    def test_coverage_distinguishes_blank_skipped_and_unmatched_pages_before_dedup_limit_and_edits(self):
        pages = [QA, FOOTER, QA, SCAN, b"", INCOMPLETE, QA.replace(b"Italy", b"Spain"), FOOTER]
        entries = [dict(file=1, page=4, text="本页仅包含一些文字")]

        def send(url, **options):
            data = {"file": (io.BytesIO(synthetic_pdf(pages)), "讲义.pdf"), "all_issues": "1",
                    "page_texts": json.dumps(entries), "pages": "1-7", **options}
            return self.client.post(url, data=data).get_json()

        for options in ({"card_limit": "1"}, {"edits": '{"0":null}'}):
            data = send("/check", **options)
            row, = data["stats"]["files"]
            self.assertEqual((row["matched_pages"], row["selected_pages"]), (3, 7))
            self.assertEqual(row["page_issues"], {"blank": [5], "questions": [6], "unmatched": [2, 4]})
            self.assertEqual((row["notes_generated"], row["duplicate_notes"]), (1, 1))
            self.assertIn("第 2、4 页，有文字", data["issue_report"])
            self.assertNotIn("本页仅", str(data))
        actual = send("/upload")
        row, = actual["stats"]["files"]
        self.assertEqual(row["page_issues"]["unmatched"], [4])
        self.assertEqual(actual["stats"]["notes_generated"], 2)

    def test_check_distinguishes_matching_card_types_and_preserves_old_material_diagnostics(self):
        page_texts = json.dumps([dict(file=1, page=2, text="本页{{c1::隐答}}")])
        data = self.client.post("/check", data={
            "file": (io.BytesIO(synthetic_pdf([QA, SCAN])), "新版.pdf"),
            "page_texts": page_texts, "card_types": "cloze",
            "previous_pdf": (io.BytesIO(synthetic_pdf([QA, SCAN, FOOTER])), "旧版.pdf"),
            "previous_page_texts": page_texts, "previous_pages": "2-3"}).get_json()
        stats = data["stats"]
        self.assertEqual(stats["previous_matches"], 1)
        self.assertEqual(stats["files"][0]["matched_pages"], 1)
        self.assertEqual(stats["files"][0]["page_issues"], {"unmatched": [1]})
        self.assertEqual(stats["previous_issues"][0]["page_issues"], {"unmatched": [3]})
        self.assertNotIn("隐答", str(data))
        self.assertFalse(any((self.root / "output").glob("*")))

    def test_short_summary_and_complete_report_when_no_page_generated_cards(self):
        result = self.upload([SCAN + FOOTER] * 7 + [LOGO + FOOTER])
        self.assertEqual(result.status_code, 422)
        data = result.get_json()
        self.assertIn("第 1、2、3、4、5 页等 7 页", data["error"])
        self.assertIn("第 1、2、3、4、5、6、7 页，大图", data["issue_report"])
        self.assertEqual(data["pdf_issues"][0]["page_issues"]["sparse"], list(range(1, 8)))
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
            self.assertEqual(failed["pdf_issues"], [{"index": 0, "page_issues": {"failed": [1, 4]}}])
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
            self.assertEqual(data["pdf_issues"][0].get("previous", False), previous)
            self.assertEqual(data["pdf_issues"][0]["index"], 2)
            self.assertFalse(list((self.root / "uploads").iterdir()))

    def test_multiple_failures_preserve_pdf_group_order_and_original_material_indices(self):
        for previous in (False, True):
            docs = [(io.BytesIO(synthetic_pdf([QA, BROKEN, SCAN, QA])), "同名.pdf"),
                    (io.BytesIO(b"Q: Text? A: Private"), "表.txt"),
                    (io.BytesIO(synthetic_pdf([BROKEN, QA, BROKEN, QA])), "同名.pdf"),
                    (io.BytesIO(synthetic_pdf([BROKEN, QA])), "同名.pdf")]
            prefix = "previous_" if previous else ""
            fields = {"previous_pdf": docs, "text": "问：新题？答：保密"} if previous else {"file": docs}
            fields[prefix + "pages"] = "*|1-3|2"
            with fail_marked_pages():
                result = self.client.post("/upload", data=fields)
            data = result.get_json()
            self.assertEqual(result.status_code, 422)
            self.assertEqual(data["page_retry"], {"pages": "1,3-4|2|2", "previous": previous})
            self.assertEqual([item["index"] for item in data["pdf_issues"]], [0, 2])
            self.assertEqual(data["pdf_issues"][0]["page_issues"], {"failed": [2], "images": [3]})
            self.assertEqual(data["pdf_issues"][1]["page_issues"], {"failed": [1, 3]})
            self.assertTrue(all(item.get("previous", False) == previous for item in data["pdf_issues"]))
            self.assertIn("第 3 份材料", data["error"])
            self.assertNotIn("Private", str(data))
            self.assertFalse(any((self.root / "uploads").glob("*")))
            self.assertFalse(any((self.root / "output").glob("*")))

    def test_failed_batch_includes_review_links_for_intact_pdfs_on_either_side_of_the_failure(self):
        for previous in (False, True):
            for broken in (b"not a pdf", synthetic_pdf([QA, BROKEN, QA])):
                with self.subTest(previous=previous, partial=broken.startswith(b"%PDF")):
                    docs = [(io.BytesIO(synthetic_pdf([SCAN, QA, SCAN, SCAN])), "同名.pdf"),
                            (io.BytesIO(b"Q: Example? A: Private"), "例题.txt"),
                            (io.BytesIO(broken), "同名.pdf"), (io.BytesIO(synthetic_pdf([TWO_COLUMNS])), "同名.pdf")]
                    fields = {"previous_pdf": docs, "previous_pages": "2-3|*|1", "text": "问：新题？答：保密"} \
                        if previous else {"file": docs, "pages": "2-3|*|1"}
                    with fail_marked_pages(), self.client.post("/check", data=fields) as result:
                        self.assertEqual(result.status_code, 422)
                        data = result.get_json()
                    expected = [(0, {"images": [3]}), (3, {"questions": [1]})]
                    if broken.startswith(b"%PDF"):
                        expected.insert(1, (2, {"failed": [2]}))
                        self.assertEqual(data["page_retry"], {"pages": "2-3|1,3|1", "previous": previous})
                    else:
                        self.assertNotIn("page_retry", data)
                    self.assertEqual([(i["index"], i["page_issues"]) for i in data["pdf_issues"]], expected)
                    self.assertTrue(all(i.get("previous", False) == previous for i in data["pdf_issues"]))
                    self.assertIn("第 3 页，有图片", data["error"])
                    self.assertIn("第 4 份材料", data["error"])
                    for secret in ("Private", "保密", "Rome", "Tokyo", "Capital"):
                        self.assertNotIn(secret, str(data))
                    self.assertFalse(any((self.root / "uploads").glob("*")))
                    self.assertFalse((self.root / "output").exists())

    def test_no_combined_retry_if_one_pdf_has_no_usable_pages(self):
        for content in (synthetic_pdf([BROKEN]), b"not a pdf"):
            docs = [(io.BytesIO(synthetic_pdf([BROKEN, QA])), "甲.pdf"), (io.BytesIO(content), "乙.pdf")]
            with fail_marked_pages():
                response = self.client.post("/upload", data={"file": docs})
            data = response.get_json()
            self.assertEqual(response.status_code, 422)
            self.assertIn("甲.pdf", data["error"])
            self.assertIn("乙.pdf", data["error"])
            self.assertNotIn("page_retry", data)
            self.assertFalse(any((self.root / "output").glob("*")))

    def test_cli_check_reports_scans_and_preserves_failure_status_before_export(self):
        pdf = self.root / "扫描页.pdf"
        args = ["anki_gen.py", str(pdf), "--output-dir", str(self.root / "output"), "--check", "--all-issues"]
        for pages, code, message in [([QA, SCAN], 0, "第 2 页，有图片"),
                                     ([SCAN], 1, "没有生成笔记"), ([QA, BROKEN], 1, '--pages "1"')]:
            pdf.write_bytes(synthetic_pdf(pages))
            output = io.StringIO()
            with patch.object(sys, "argv", args), fail_marked_pages(), redirect_stdout(output):
                self.assertEqual(main(), code, output.getvalue())
            self.assertIn(message, output.getvalue())
            self.assertNotIn("Capital", output.getvalue())
            self.assertFalse((self.root / "output").exists())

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

    def test_replacement_is_a_complete_page_with_original_number_and_works_on_broken_pages(self):
        texts = [{"file": 1, "page": 1, "text": "第一章 练习\n问：第一题？答：保密"},
                 {"file": 1, "page": 2, "text": "答案{{c1::甲}}与{{c500::乙}}"},
                 {"file": 1, "page": 3, "text": "问：第一题？答：保密"}]
        with fail_marked_pages():
            data = self.upload([QA, BROKEN, SCAN, QA], page_texts=json.dumps(texts),
                               bidirectional="true", pages="1-3", format="all").get_json()
        row, = data["stats"]["files"]
        self.assertEqual(row["replaced_pages"], [1, 2, 3])
        self.assertNotIn("page_issues", row)
        self.assertEqual((row["duplicate_notes"], data["stats"]["cards_generated"]), (1, 4))
        self.assertNotIn("保密", str(data))
        self.assertNotIn("甲", str(data))
        records = json.loads((self.root / "output" / data["files"]["flashcards"]).read_text("utf8"))
        self.assertEqual([r["source"] for r in records], ["第1页", "第2页"])
        self.assertEqual([r["back"] for r in records], ["保密", "答案甲与乙"])
        self.assertEqual(records[1]["tags"], ["第一章 练习"])

    def test_suspect_characters_in_supplied_pages_do_not_skip_notes_or_duplicate_repair_targets(self):
        rows = [dict(file=1, page=i, text=f"问：第{i}题的化学式？\n答：H20") for i in range(1, 9)]
        rows[1]["text"] += "\n问：缺答？"
        data = self.upload([SCAN] * 8, pages="1-7", page_texts=json.dumps(rows), format="all").get_json()
        row, = data["stats"]["files"]
        self.assertEqual(row["notes_generated"], 7)
        self.assertEqual(row["issue_count"], 1)
        self.assertEqual(row["page_issues"], {"unselected": [8], "questions": [2], "symbols": [1, 3, 4, 5, 6, 7]})
        self.assertIn("另有 2 页补录需核对字符", str(row["warnings"]))
        self.assertNotIn("第 7 页补录第", str(row["warnings"]))
        self.assertIn("第 7 页补录第 2 行需核对字符", data["issue_report"])
        self.assertIn("第 2 页补录第 2 行需核对字符", data["issue_report"])
        self.assertNotIn("第 8 页补录第", data["issue_report"])
        self.assertNotIn("H20", str(data))
        records = json.loads((self.root / "output" / data["files"]["flashcards"]).read_text("utf8"))
        self.assertEqual([record["back"] for record in records], ["H20"] * 7)

    def test_cli_checks_supplied_characters_without_disclosing_answers_or_writing_files(self):
        from core.page_draft import write_draft
        pdf, draft = self.root / "扫描.pdf", self.root / "补录.json"
        pdf.write_bytes(synthetic_pdf([QA, SCAN]))
        write_draft(pdf, draft, [dict(page=2, text="问：温度？\n答：300C")])
        for flags in ([], ["--all-issues"]):
            output = io.StringIO()
            args = ["anki_gen.py", str(pdf), "--check", "--page-draft", "1", str(draft),
                    "--output-dir", str(self.root / "output")]
            with patch.object(sys, "argv", args + flags), redirect_stdout(output):
                self.assertEqual(main(), 0, output.getvalue())
            self.assertIn("第 2 页补录第 2 行需核对字符", output.getvalue())
            self.assertIn("预计导出 2 条笔记", output.getvalue())
            self.assertNotIn("300C", output.getvalue())
        self.assertFalse(any((self.root / "output").glob("*")))

    def test_unselected_page_text_is_reported_but_not_included(self):
        texts = [{"file": 1, "page": 1, "text": "问：漏选？答：机密"}]
        data = self.upload([SCAN, QA], pages="2", page_texts=json.dumps(texts)).get_json()
        row, = data["stats"]["files"]
        self.assertNotIn("replaced_pages", row)
        self.assertEqual(row["page_issues"], {"unselected": [1]})
        self.assertEqual([r["source"] for r in data["preview"]], ["第2页"])
        self.assertIn("第 1 页，不在选页范围", data["issue_report"])
        self.assertNotIn("机密", str(data))

    def test_web_budget_counts_only_selected_transcriptions_in_each_version(self):
        def value(page):
            return dict(file=1, page=page, text=f"问：第{page}题？答：隐藏".ljust(60000))

        entries = json.dumps([value(2), value(1)])
        result = self.upload([SCAN, SCAN], page_texts=entries)
        self.assertEqual(result.status_code, 422)
        self.assertIn("第 2 页补录有 60000 个字符，当前还可用 40000 个", result.get_json()["error"])
        self.assertNotIn("隐藏", str(result.get_json()))
        self.assertFalse((self.root / "output").exists())
        for page in (1, 2):
            response = self.upload([SCAN, SCAN], pages=f"{page},{page}", page_texts=entries,
                                   previous_pdf=(io.BytesIO(synthetic_pdf([SCAN, SCAN])), "旧.pdf"),
                                   previous_pages=str(page), previous_page_texts=entries)
            stats = response.get_json()["stats"]
            self.assertEqual((stats["notes_generated"], stats["previous_matches"]), (1, 1))
            self.assertEqual(stats["files"][0]["replaced_pages"], [page])
            self.assertEqual(stats["files"][0]["page_issues"], {"unselected": [3 - page]})
        invalid = self.upload([SCAN, SCAN], pages="1", page_texts=json.dumps([value(1), value(3)]))
        self.assertIn("超过文件总页数", invalid.get_json()["error"])

    def test_omitted_transcripts_still_validate_page_bounds_selection_and_conflicts(self):
        def submit(rows, pages="1"):
            return self.upload([QA, SCAN], pages=pages, page_texts=json.dumps(rows))

        second = {"file": 1, "page": 2, "omitted": True}
        large = submit([{"file": 1, "page": 1, "chars": 100001}, second], "*")
        self.assertEqual(large.status_code, 422)
        self.assertIn("第 2 页已选中但缺少补录文字", large.get_json()["error"])
        accepted = submit([second])
        self.assertEqual(accepted.status_code, 200)
        self.assertEqual(accepted.get_json()["stats"]["files"][0]["page_issues"]["unselected"], [2])
        for rows, pages, reason in (([second], "2", "缺少补录文字"),
                                    ([second], "", "缺少补录文字"),
                                    ([dict(second, page=3)], "1", "超过文件总页数"),
                                    ([dict(second, text="秘密")], "1", "补录"),
                                    ([dict(second, omitted=1)], "1", "补录"),
                                    ([second, dict(file=1, page=2, text="秘密")], "1", "重复")):
            response = submit(rows, pages)
            self.assertEqual(response.status_code, 422)
            self.assertIn(reason, response.get_json()["error"])
            self.assertNotIn("秘密", str(response.get_json()))

    def test_transcript_sizes_can_only_request_batch_advice_and_never_replace_material(self):
        rows = [{"file": 1, "page": n, "chars": 42000} for n in (1, 2, 4)]
        files = [(io.BytesIO(synthetic_pdf([QA] * 4)), "讲义.pdf"),
                 (io.BytesIO("题目\t答案".ljust(18000).encode()), "词汇表.tsv")]
        result = self.upload([], file=files, page_texts=json.dumps(rows))
        self.assertEqual(result.status_code, 422)
        self.assertEqual(result.get_json()["page_batches"], [
            {"pages": "1", "chars": 42000}, {"pages": "2-3", "chars": 42000}, {"pages": "4", "chars": 42000}])
        for entry in (rows[0], dict(rows[0], chars=True), dict(rows[0], chars=-1),
                      dict(rows[0], chars=0), dict(rows[0], text="正文"), dict(rows[0], omitted=True)):
            for spec in ("1", "2"):
                result = self.upload([QA, QA], pages=spec, page_texts=json.dumps([entry]))
                self.assertEqual(result.status_code, 422)
                self.assertNotIn("page_batches", result.get_json())
        self.assertFalse((self.root / "output").exists())

    def test_split_several_pdfs_reserves_fixed_files_and_never_drops_late_pages(self):
        pdf = synthetic_pdf([SCAN] * 6)

        def propose(rows):
            files = [(io.BytesIO(pdf), "同名.pdf"), (io.BytesIO(b"x" * 18000), "附件.txt"),
                     (io.BytesIO(pdf), "同名.pdf"), (io.BytesIO(pdf), "单页.pdf"),
                     (io.BytesIO(synthetic_pdf([QA])), "原文.pdf")]
            response = self.client.post("/check", data={
                "file": files, "text": "甲" * 2000, "pages": "1,3,5|1-4,6|2|*",
                "page_texts": json.dumps(rows)})
            self.assertEqual(response.status_code, 422)
            return response.get_json()

        rows = [dict(file=1, page=n, chars=35000) for n in (1, 3, 5)]
        rows.extend(dict(file=3, page=n, chars=17500) for n in (1, 2, 3, 4, 6))
        rows.extend([dict(file=4, page=2, chars=10000), dict(file=1, page=2, chars=90000)])
        self.assertEqual(propose(rows)["page_batches"], [
            dict(joint=True, pages="1|1|2|*", chars=62500),
            dict(joint=True, pages="3|2-3|2|*", chars=80000),
            dict(joint=True, pages="5|4,6|2|*", chars=80000)])
        rows[2]["chars"] += 1
        blocked = propose(rows)
        self.assertNotIn("page_batches", blocked)
        self.assertIn("分别处理", blocked["error"])

    def test_table_batches_reserve_fixed_materials_and_only_selected_transcripts_in_both_orders(self):
        raw = ('\ufeffTerm,Definition\r\n' + ''.join(f'city{i},"secret\n{"文" * 29960}"\r\n'
                                                    for i in range(3))).encode()
        for index in (0, 2):
            def submit(data, *, parts=None, pages="1", text=3500):
                files = [(io.BytesIO(b'Q: hello? A: yes'.ljust(1500)), "附录.txt")]
                files.insert(0 if index else 1, (io.BytesIO(synthetic_pdf([SCAN, SCAN])), "页.pdf"))
                files.insert(index, (io.BytesIO(data), "练习.csv"))
                rows = [dict(file=3 - index, page=n, text=f"问：第{n}页？答：保密".ljust(35000)) for n in (1, 2)]
                return self.client.post("/check", data={
                    "file": files, "pages": pages, "page_texts": json.dumps(rows),
                    "text": "Q: Next? A: No".ljust(text, "a"), "table_parts": json.dumps(parts or [])})

            response = submit(raw)
            self.assertEqual(response.status_code, 422)
            self.assertNotIn("secret", str(response.get_json()))
            plan = response.get_json()["table_plan"]
            self.assertEqual(plan["file"], index + 1)
            self.assertEqual([g["line"] for g in plan["groups"]], [2, 6])
            for g in plan["groups"]:
                part = raw[slice(*plan["header"])] + raw[g["start"]:g["end"]]
                meta = [dict(file=index + 1, header=True, line=g["line"])]
                result = submit(part, parts=meta).get_json()
                self.assertEqual(result["stats"]["files"][index]["table_lines"], [g["line"], g["through"]])
                self.assertEqual(result["stats"]["notes_generated"], 3 + (g["through"] - g["line"] + 1) // 2)
            changed = submit(part, parts=meta, text=35000).get_json()
            self.assertIn("切回原表", changed["error"])
            self.assertNotIn("table_plan", changed)
            # 选页足以解决超限时，保留原有的页码建议。
            single = b"one,answer".ljust(30000)
            self.assertEqual([g["pages"] for g in submit(single, pages="*").get_json()["page_batches"]], ["1", "2"])

    def test_split_table_protects_answers_from_other_files_and_only_the_selected_pdf_transcript(self):
        from core.package_index import fingerprint

        header = b"Front,Back\n"
        raw = header + b"one," + b"x" * 53000 + b"\ntwo," + b"y" * 53000 + b"\nbank,finance\nfile,saved\n"
        pdf = synthetic_pdf([SCAN, SCAN])
        for pasted in (True, False):
            def read(table, page, meta=None):
                files = [(io.BytesIO(pdf), "讲义.pdf"), (io.BytesIO(b"file\tarchive"), "同名.tsv")]
                data = {"file": files, "page_texts": json.dumps([
                    dict(file=1, page=1, text="Q: bank A: river"), dict(file=1, page=2, text="Q: bank A: finance")]),
                    "pages": str(page), "update_answers": "true",
                    "previous_pdf": (io.BytesIO(b"bank\tfinance\nfile\tsaved"), "old.tsv")}
                if pasted:
                    data.update(paste_format="csv", paste_table=(io.BytesIO(table), "表.csv"))
                else:
                    files.append((io.BytesIO(table), "表.csv"))
                if meta:
                    data["table_parts"] = json.dumps([meta])
                return self.client.post("/check", data=data).get_json()

            plan = read(raw, 1)["table_plan"]
            self.assertCountEqual(plan["companion_answers"], [fingerprint("bank"), fingerprint("file")])
            self.assertEqual(read(raw, 2)["table_plan"]["companion_answers"], [fingerprint("file")])
            self.assertNotIn("finance", str(plan))
            self.assertNotIn("archive", str(plan))
            first = plan["groups"][0]
            selected = header + raw[first["start"]:first["end"]]
            meta = dict(file=3, line=first["line"], header=True, companion_key=plan["companion_key"],
                        multiple_answers=first["multiple_answers"] + plan["companion_answers"])
            stats = read(selected, 1, meta)["stats"]
            self.assertEqual((stats["answers_revised"], stats["answers_ambiguous"]), (0, 2))
            self.assertIn("重新检查分批", read(selected, 2, meta)["error"])

    def test_multiple_pdfs_reserve_other_ranges_and_attachments_before_splitting_one(self):
        def submit(spec, rows, old=False):
            pdf = synthetic_pdf([SCAN, QA, SCAN, SCAN])
            files = [(io.BytesIO(pdf), "同名.pdf"), (io.BytesIO(b"Q: test? A: yes".ljust(18000)), "附件.txt"),
                     (io.BytesIO(pdf), "同名.pdf")]
            prefix = "previous_" if old else ""
            return self.client.post("/check", data={
                "text": "问：还有？答：题目".ljust(2000, "甲"),
                "previous_pdf" if old else "file": files, prefix + "pages": spec,
                prefix + "page_texts": json.dumps(rows)})

        for variable, fixed in ((1, 3), (3, 1)):
            def spec(group):
                return group + "|1,3" if variable == 1 else "1,3|" + group

            rows = [dict(file=variable, page=n, text=f"问：第{n}页？答：大稿".ljust(size))
                    for n, size in [(1, 35000), (3, 35000), (4, 20000)]]
            rows.extend([dict(file=fixed, page=1, text="问：另一份？答：固定".ljust(10000)),
                         dict(file=fixed, page=2, text="这页不选".ljust(90000))])
            result = submit(spec("*"), rows)
            self.assertEqual(result.status_code, 422)
            groups = result.get_json()["page_batches"]
            self.assertEqual(groups, [dict(file=variable, pages=spec("1-3"), range="1-3", chars=80000),
                                      dict(file=variable, pages=spec("4"), range="4", chars=30000)])
            self.assertNotIn("这页不选", str(result.get_json()))
            for group in groups:
                retry = submit(group["pages"], rows)
                self.assertEqual(retry.status_code, 200)
                stats = retry.get_json()["stats"]["files"]
                self.assertEqual(stats[fixed - 1]["selected_pages"], 2)
                self.assertEqual(stats[fixed - 1]["page_issues"]["unselected"], [2])
            old = submit(spec("*"), rows, old=True)
            self.assertEqual(old.status_code, 422)
            self.assertNotIn("page_batches", old.get_json())
            self.assertIn("累计 .ankiref", old.get_json()["error"])

        # 最大的一份只有一页，改拆另一份。若两份都放不下，不推荐会遗漏材料的页码。
        sizes = [dict(file=1, page=1, chars=60000), dict(file=3, page=1, chars=15000),
                 dict(file=3, page=3, chars=15000)]
        result = submit("1|1-3", sizes)
        self.assertEqual([g["pages"] for g in result.get_json()["page_batches"]], ["1|1-2", "1|3"])
        sizes[0]["chars"] = 85000
        result = submit("1|1-3", sizes)
        self.assertEqual(result.status_code, 422)
        self.assertNotIn("page_batches", result.get_json())
        self.assertIn("分别处理", result.get_json()["error"])
        self.assertFalse((self.root / "output").exists())

    def test_misnumbered_transcripts_link_all_affected_files_and_reference_pages(self):
        for previous in (False, True):
            with self.subTest(previous=previous):
                files = [(io.BytesIO(synthetic_pdf([SCAN])), "同名.pdf") for _ in range(2)]
                rows = [dict(file=i, page=n, text="隐藏") for i, n in [(2, 7), (1, 9), (1, 8)]]
                options = {"previous_pdf" if previous else "file": files,
                           "previous_page_texts" if previous else "page_texts": json.dumps(rows)}
                result = self.upload([QA], **options)
                self.assertEqual(result.status_code, 422)
                data = result.get_json()
                self.assertNotIn("隐藏", str(data))
                self.assertIn("第 8-9 页超过文件总页数 1", data["error"])
                self.assertNotIn("page_retry", data)
                self.assertEqual([(item["index"], item["page_issues"], item.get("previous", False))
                                  for item in data["pdf_issues"]],
                                 [(0, {"out_of_range": [8, 9]}, previous), (1, {"out_of_range": [7]}, previous)])
        self.assertFalse((self.root / "output").exists())

    def test_windows_transcript_line_breaks_share_the_text_file_budget_and_check_results(self):
        unit = "问：城市𠀀？\n答：北京\n".ljust(100)
        text = (unit * 500).replace("\n", "\r\n")
        self.assertGreater(len(text), 50000)
        pair = [text, text]
        result = self.client.post("/pdf/check-texts", data={"text": pair})
        self.assertEqual([r["notes"] for r in result.get_json()["checks"]], [1, 1])
        report = self.client.post("/pdf/check-text", data={"text": text * 2}).get_json()
        self.assertEqual(report["notes"], 1)
        pages = [dict(file=1, page=i + 1, text=t) for i, t in enumerate(pair)]
        data = self.upload([SCAN, SCAN], page_texts=json.dumps(pages)).get_json()
        self.assertEqual(data["stats"]["notes_generated"], 1)
        pages[1]["text"] += "多"
        self.assertEqual(self.upload([SCAN, SCAN], page_texts=json.dumps(pages)).status_code, 422)
        self.assertEqual(self.client.post("/pdf/check-texts", data={"text": [text, text + "多"]}).status_code, 422)
        self.assertIn("10 万", str(self.client.post("/pdf/check-text", data={"text": text * 2 + "多"}).get_json()))

    def test_page_check_and_export_measure_the_same_cleaned_transcript(self):
        unit = "问：咖啡？答：café\n".ljust(100)
        text = "\ufeff" + (unit * 500).replace("é", "e\x02\u0301")
        pair = [text, text]
        checks = self.client.post("/pdf/check-texts", data={"text": pair}).get_json()["checks"]
        self.assertEqual([check["notes"] for check in checks], [1, 1])
        report = self.client.post("/pdf/check-text", data={"text": text + text[1:]}).get_json()
        self.assertEqual(report, checks[0])
        rows = [dict(file=1, page=i + 1, text=t) for i, t in enumerate(pair)]
        data = self.upload([SCAN, SCAN], page_texts=json.dumps(rows)).get_json()
        self.assertEqual(data["stats"]["notes_generated"], 1)
        self.assertEqual(self.client.post("/pdf/check-texts", data={"text": [text, text + "字"]}).status_code, 422)
        self.assertNotIn("notes", self.client.post("/pdf/check-text", data={"text": unit + "\0"}).get_json())

    def test_page_replacement_never_concatenates_digits_around_corrupted_control_bytes(self):
        for reading in ("3\x077", "３\x02\x1b７", "٣\x7f٧", "𝟛\x08𝟟"):
            with self.subTest(reading=reading):
                text = f"Q: Hidden? A: {reading} kΩ"
                page = self.client.post("/pdf/check-text", data={"text": text}).get_json()
                self.assertNotIn("notes", page)
                upload = self.upload([SCAN], page_texts=json.dumps([dict(file=1, page=1, text=text)]))
                self.assertEqual(upload.status_code, 422)
                self.assertIn("第 1 页的数字间含有控制字符", upload.get_json()["error"])
                self.assertNotIn("Hidden", str(upload.get_json()))
        self.assertFalse((self.root / "output").exists())

    def test_shared_text_budget_handles_both_file_orders_multiple_ranges_and_exact_boundary(self):
        for position in (0, 2):
            for delta in (0, 1):
                files = [(io.BytesIO(synthetic_pdf([SCAN, SCAN])), "同名.pdf") for _ in range(2)]
                files.insert(position, (io.BytesIO(b"Q: Third? A: Yes".ljust(20000 + delta)), "附录.txt"))
                text = [{"file": n + 1, "page": page, "text": f"问：第{n}份第{page}题？答：隐藏".ljust(35000)}
                        for n in range(3) if n != position for page in [1, 2]]
                # 网页会移除粘贴内容末尾的空格，使用实际字符撑到边界。
                result = self.upload([], file=files, text="问：粘贴？答：正常".ljust(10000, "文"),
                                     pages="1|2", page_texts=json.dumps(text))
                if delta:
                    self.assertEqual(result.status_code, 422)
                    self.assertIn("10 万", result.get_json()["error"])
                else:
                    self.assertEqual(result.get_json()["stats"]["notes_generated"], 4)

    def test_text_budget_reserves_attachments_and_suggests_only_complete_batches_for_current_pdf(self):
        for index in (0, 1):
            def check(spec, *, old=False, size=31000):
                files = [(io.BytesIO("问：独立？答：不变".ljust(18000).encode()), "附件.txt")]
                files.insert(index, (io.BytesIO(synthetic_pdf([SCAN, SCAN, SCAN, SCAN, QA])), "课堂.pdf"))
                entries = [dict(file=index + 1, page=n, text=f"问：第{n}题？答：隐私".ljust(size))
                           for n in (1, 3, 4)]
                prefix = "previous_" if old else ""
                return self.client.post("/check", data={
                    "previous_pdf" if old else "file": files, "text": "问：粘贴？答：保留",
                    prefix + "pages": spec, prefix + "page_texts": json.dumps(entries)})

            result = check("5,3-4,1,4")
            self.assertEqual(result.status_code, 422)
            self.assertNotIn("隐私", str(result.get_json()))
            groups = result.get_json()["page_batches"]
            self.assertEqual(groups, [{"pages": "1,3", "chars": 62000}, {"pages": "4-5", "chars": 31000}])
            for group in groups:
                retry = check(group["pages"])
                self.assertEqual(retry.status_code, 200)
                self.assertEqual(retry.get_json()["stats"]["notes_generated"], 4)
            for error in [check("1,3-5", old=True), check("1", size=90000)]:
                self.assertEqual(error.status_code, 422)
                self.assertNotIn("page_batches", error.get_json())
        self.assertFalse((self.root / "output").exists())

    def test_invalid_and_ambiguous_replacements_fail_without_creating_downloads(self):
        entry = dict(file=1, page=1, text="问：测试？答：隐藏")
        for rows in [None, {}, [1], [entry, entry], [dict(entry, page=True)], [dict(entry, file=0)],
                     [dict(entry, text="  ")], [dict(entry, text="a\x00b")], [dict(entry, page=2)],
                     [dict(entry, text="问：题？答：隐藏\ud800")],
                     [dict(entry, text="密" * 100001)], [dict(entry, file=2)], [dict(entry, test="bad")]]:
            with self.subTest(entry_type=type(rows)):
                result = self.upload([QA], page_texts=json.dumps(rows))
                self.assertIn(result.status_code, (400, 422))
                self.assertNotIn("隐藏", str(result.get_json()))
        self.assertFalse((self.root / "output").exists())

    def test_mixed_pages_remain_protected_in_previous_pdf_and_partial_batch_failure(self):
        def mixed():
            return io.BytesIO(synthetic_pdf([SCAN + FOOTER, SCAN + QA])), "混排.pdf"

        data = self.upload([QA], previous_pdf=mixed()).get_json()
        row, = data["stats"]["previous_issues"]
        self.assertEqual(row["mixed_pages"], [2])
        self.assertNotIn("Rome", str(row))
        for key in ("file", "previous_pdf"):
            with fail_marked_pages(), self.client.post("/check", data={
                    key: [mixed(), (io.BytesIO(synthetic_pdf([BROKEN])), "故障.pdf")],
                    "text": "问：新题？答：保密"}) as response:
                self.assertEqual(response.status_code, 422)
                row, failed = response.get_json()["pdf_issues"]
                self.assertEqual(row["mixed_pages"], [2])
                self.assertEqual(failed["page_issues"], {"failed": [1]})
                self.assertNotIn("Rome", str(row))

    def test_partial_previous_pdf_reports_missing_pages_separately_from_new_material(self):
        def compare(**options):
            return self.upload([QA, SCAN], previous_pdf=[
                (io.BytesIO(synthetic_pdf([QA])), "同名.pdf"),
                (io.BytesIO(synthetic_pdf([QA] + [SCAN] * 6)), "同名.pdf"),
            ], **options).get_json()

        data = compare()
        self.assertEqual(data["stats"]["previous_matches"], 1)
        self.assertEqual(data["stats"]["total_pages"], 2)
        row, = data["stats"]["previous_issues"]
        self.assertEqual((row["index"], row["page_issues"]), (1, {"images": list(range(2, 8))}))
        self.assertIn("等 6 页", row["warnings"][0])
        current, previous = data["issue_report"].split("旧版对照材料")
        self.assertIn("讲义.pdf", current)
        self.assertNotIn("同名.pdf", current)
        self.assertIn("第 2、3、4、5、6、7 页", previous)
        self.assertNotIn("Rome", str(row))
        selected = compare(previous_pages="1|1")
        self.assertNotIn("previous_issues", selected["stats"])
        self.assertNotIn("旧版对照材料", selected["issue_report"])

    def test_text_transcript_cannot_prove_the_original_pdf_identity(self):
        def generate(**options):
            return self.upload([QA], text="Q: Second? A: Two", previous_pdf=(
                io.BytesIO(b"Q: Capital of Italy? A: Rome\nQ: Second? A: Two"), "old.txt"), **options).get_json()

        full = generate()
        self.assertEqual(full["stats"]["previous_matches"], 2)
        warning = full["stats"]["material_warning"]
        self.assertIn("1 条 PDF", warning)
        self.assertIn("重复新增", warning)
        self.assertNotIn("Rome", warning)
        self.assertNotIn("old.txt", warning)
        self.assertEqual(generate(export_indices="[0]")["stats"]["material_warning"], warning)
        self.assertNotIn("material_warning", generate(export_indices="[1]")["stats"])
        raw_pdf = self.upload([QA], previous_pdf=(io.BytesIO(synthetic_pdf([QA])), "原.pdf")).get_json()
        self.assertEqual(raw_pdf["stats"]["previous_matches"], 1)
        self.assertNotIn("material_warning", raw_pdf["stats"])

        current, previous = self.root / "current.pdf", self.root / "old.txt"
        current.write_bytes(synthetic_pdf([QA]))
        previous.write_text("Q: Capital of Italy? A: Milano", encoding="utf-8")
        args = ["anki_gen.py", str(current), "--previous-file", str(previous), "--check", "--update-answers"]
        for flags in ([], ["--changes-only"]):
            output = io.StringIO()
            with patch.object(sys, "argv", args + flags), redirect_stdout(output):
                self.assertEqual(main(), 0)
            self.assertIn(warning, output.getvalue())
            self.assertNotIn("Milano", output.getvalue())
            self.assertIn("本次收录序号 1。", output.getvalue())

    def test_raw_automatic_blanks_report_only_the_included_positions(self):
        current, previous = self.root / "本次.txt", self.root / "旧稿.txt"
        raw = "问：普通？答：甲\n仪表 ___ 和 ___ 答案：12 mV ±5%、12mV±5%"
        previous.write_text(raw, encoding="utf-8")
        current.write_text(raw + "\n问：新增？答：丙", encoding="utf-8")
        args = ["anki_gen.py", str(current), "--previous-file", str(previous), "--check"]
        for flags, warned in (([], True), (["--limit", "1"], False), (["--changes-only"], False)):
            output = io.StringIO()
            with patch.object(sys, "argv", args + flags), redirect_stdout(output):
                self.assertEqual(main(), 0)
            self.assertEqual("1 条下划线题" in output.getvalue(), warned)
            self.assertEqual("本次收录序号 2。" in output.getvalue(), warned)
            self.assertNotIn("mV", output.getvalue())

    def test_cli_warns_about_partial_previous_pdf_even_when_changes_only_is_empty(self):
        new, old = self.root / "新.pdf", self.root / "旧.pdf"
        new.write_bytes(synthetic_pdf([QA]))
        old.write_bytes(synthetic_pdf([QA, SCAN, SCAN + FOOTER]))
        args = ["anki_gen.py", str(new), "--previous-file", str(old), "--changes-only",
                "--output-dir", str(self.root / "output")]
        for flags in ([], ["--all-issues"]):
            output = io.StringIO()
            with patch.object(sys, "argv", args + flags), redirect_stdout(output):
                self.assertEqual(main(), 0)
            self.assertIn("没有需要导出的笔记", output.getvalue())
            self.assertIn("匹配和修订结果可能不完整", output.getvalue())
            self.assertIn("第 2 页，有图片", output.getvalue())
            self.assertIn("第 3 页，大图", output.getvalue())
            self.assertNotIn("Rome", output.getvalue())
        self.assertFalse(any((self.root / "output").glob("*")))

    def test_two_readings_of_different_widths_require_one_matching_old_note_including_both_hints(self):
        from core.package_index import recover_reference

        readings = [
            (("22 μF", "0.2 μF"), ("22 pF", "0.2 pF")),
            (("−3.3 V", "−12.8 V"), ("3.3 V", "12.8 V")),
            (("2.2 mV", "24 mV"), ("2.2 MV", "24 MV")),
            (("3.3 V", "12.8 V"), ("33 V", "128 V")),
            (("4.7 kΩ", "150 kΩ"), ("4.7 Ω", "150 Ω")),
            (("12 mV ±0.5 mV", "3 mV ±1 mV"), ("12 MV ±0.5 MV", "3 MV ±1 MV")),
            (("22 μF", "0.2 μF"), ("22 pF", "0.3 pF")),
            (("22 μF", "0.2 μF"), ("22 pF", "0.2 pA")),
            (("3.3 V", "12.8 V"), ("33 V", "129 V")),
            (("21 ℃", "1 ℃"), ("21 °C", "1 °C")),
        ]

        def pair(i, a, b):
            return f"仪表 {i} 甲 " + "{{c2::" + a + "::一号}}，乙 {{c2::" + b + "::二号}}。"

        def scan(v, **options):
            text = "\n".join(pair(i, *values[v]) for i, values in enumerate(readings))
            res = self.upload([SCAN], full_preview="1", page_texts=json.dumps([dict(file=1, page=1, text=text)]),
                              **options)
            self.assertEqual(res.status_code, 200, res.get_json())
            return res.get_json()

        with patch("core.anki_exporter.time", return_value=1759900000):
            base = self.root / "output" / scan(0)["files"]["apkg"]
        ref = self.root / "重建.ankiref"
        ref.write_bytes(recover_reference([base], compact=True)[0])
        for path in (base, ref):
            data = scan(1, previous_pdf=(io.BytesIO(path.read_bytes()), path.name), update_cloze_answers="true")
            self.assertEqual(data["stats"]["answers_revised"], 10)
            self.assertEqual([r["index"] for r in data["preview"] if r.get("review_revision")], list(range(6)))
            self.assertEqual((data["stats"]["reading_revisions"], data["stats"]["decimal_revisions"]), (5, 1))
            self.assertNotIn("22 μF", str(data))
            self.assertNotIn("0.2 pF", str(data))

    def test_repeated_cloze_readings_recheck_sign_power_decimal_and_unit_only_against_whole_old_notes(self):
        from core.package_index import PackageIndex, recover_reference

        samples = [("-1.28 V", "-128V"), ("−18 ℃", "18 ℃"), ("4.7 kΩ", "47 kQ"),
                   ("5.0 × 10⁻³ V /m", "5.0 x 1003 V/m"), ("-125 m", "125 m"),
                   ("12 pF", "16 pF"), ("20°C", "22°C"), ("-11.5 V", "115V")]

        def prompt(i, a, b):
            return f"Probe {i}: " + "{{c2::" + a + "::value}} and {{c2::" + b + "::again}}."

        old = [prompt(i, a, a) for i, (a, _) in enumerate(samples)]
        old.append("Extra {{c2::-15 m}} and {{c5::15 m}} plus {{c2::-15 m}}.")
        new = [prompt(i, b, b) for i, (_, b) in enumerate(samples)]
        new.append("Extra {{c2::15 m}} and {{c5::15 m}} plus {{c2::15 m}}.")

        def export(rows, **extra):
            data = self.upload([SCAN], full_preview="1", **extra,
                               page_texts=json.dumps([dict(file=1, page=1, text="\n".join(rows))]))
            self.assertEqual(data.status_code, 200, data.get_json())
            return data.get_json()

        output = self.root / "output"
        package = output / export(old)["files"]["apkg"]
        ref = self.root / "恢复.ankiref"
        ref.write_bytes(recover_reference([package], compact=True)[0])
        for path in (package, ref):
            result = export(new, previous_pdf=(io.BytesIO(path.read_bytes()), path.name), update_cloze_answers="true")
            stats = result["stats"]
            self.assertEqual((stats["notes_generated"], stats["cards_generated"], stats["answers_revised"]), (9, 10, 9))
            self.assertEqual((stats["decimal_revisions"], stats["unit_revisions"], stats["power_revisions"]), (1, 1, 1))
            self.assertEqual([n["index"] for n in result["preview"] if n.get("review_revision")], [0, 1, 2, 3, 4, 8])
            self.assertEqual(PackageIndex(output / result["files"]["apkg"]).guids, PackageIndex(package).guids)
            for value in ("1.28", "128V", "1003", "47 kQ"):
                self.assertNotIn(value, str(result["preview"]))

    def test_different_readings_need_matching_whole_old_note_for_shared_ocr_warning(self):
        from core.package_index import PackageIndex, recover_reference

        pairs = [
            (("−18 °C", "−12 °C"), ("-18 •C", "-12 oc")),
            (("−15℃", "−28℃"), ("-150C", "-280C")),
            (("10⁻³", "10⁻⁵"), ("1003", "1005")),
            (("−125 m", "−250 m"), ("125 m", "250 m")),
            (("-1.28 V", "-2.48 V"), ("-128V", "-248V")),
            (("4.7 kΩ", "2.2 kΩ"), ("47 kQ", "22 kQ")),
            (("5.0 × 10⁻³ V /m", "6.0 × 10⁻⁴ V /m"), ("5.0 x 1003 V/m", "6.0 x 1004 V/m")),
            (("20°C", "40°C"), ("22°C", "44°C")),
            (("−18 ℃", "−12 ℃"), ("18 °C", "13 °C")),
            (("−18 ℃", "−12 ℃"), ("18 °F", "12 °F")),
        ]

        def export(side, **options):
            lines = []
            for i, pair in enumerate(pairs):
                a, b = pair[side]
                number = "2" if i % 2 else "5"
                lines.append(f"Probe {i} " + "{{c2::" + a + "::low}} and {{c" + number + "::" + b + "::high}}.")
            res = self.upload([SCAN], full_preview="1", **options,
                              page_texts=json.dumps([dict(file=1, page=1, text="\n".join(lines))]))
            self.assertEqual(res.status_code, 200, res.get_json())
            return res.get_json()

        output = self.root / "output"
        with patch("core.anki_exporter.time", return_value=1757000000):
            original = output / export(0)["files"]["apkg"]
        ref = self.root / "精简.ankiref"
        ref.write_bytes(recover_reference([original], compact=True)[0])
        for path in (original, ref):
            result = export(1, previous_pdf=(io.BytesIO(path.read_bytes()), path.name), update_cloze_answers="true")
            stats = result["stats"]
            self.assertEqual((stats["notes_generated"], stats["cards_generated"], stats["answers_revised"]), (10, 15, 10))
            self.assertEqual([r["index"] for r in result["preview"] if r.get("review_revision")], list(range(7)))
            self.assertEqual((stats["temperature_revisions"], stats["power_revisions"], stats["decimal_revisions"],
                              stats["unit_revisions"]), (2, 2, 1, 1))
            self.assertEqual(PackageIndex(output / result["files"]["apkg"]).guids, PackageIndex(original).guids)
            for hidden in ("−18 °C", "-280C", "1003", "5.0 ×", "47 kQ"):
                self.assertNotIn(hidden, str(result["preview"]))

    def test_manual_cross_page_edits_review_only_retained_notes_even_with_answer_updates_off(self):
        from core.package_index import recover_reference

        old = b"BT /F 14 Tf 20 540 Td (Q: Bank? A: Money) Tj 0 -50 Td (Gloss {{c2::finance}}.) Tj ET"
        with patch("core.anki_exporter.time", return_value=1759900000):
            result = self.upload([old, QA], bidirectional="true").get_json()
        package = self.root / "output" / result["files"]["apkg"]
        ref = self.root / "恢复.ankiref"
        ref.write_bytes(recover_reference([package], compact=True)[0])
        prior = {"1": dict(front="Bank?", back="Money"), "2": dict(front="Gloss {{c2::finance}}.", back="")}
        current = {"1": dict(front="Bank?", back="Shore"), "2": dict(front="Gloss {{c2::river}}.", back="")}
        other = old.replace(b"Bank", b"Tree").replace(b"Gloss", b"Color")

        def submit(source, *, pages=(QA, old), edits=current, **options):
            previous = ((io.BytesIO(source.read_bytes()), source.name) if source else
                        (io.BytesIO(synthetic_pdf([old, QA])), "原书.pdf"))
            response = self.upload(pages, full_preview="1", previous_pdf=previous, edits=json.dumps(edits),
                                   bidirectional="true", **options)
            self.assertEqual(response.status_code, 200, response.get_json())
            return response.get_json()

        for source in (None, package, ref):
            result = submit(source)
            stats = result["stats"]
            self.assertEqual((stats["review_required"], stats["cross_page_revisions"], stats["matched_changes"],
                              stats["cards_generated"]), (2, 2, 2, 5))
            self.assertNotIn("answers_revised", stats)
            self.assertEqual([n.get("old_pdf_page") for n in result["preview"]], [None, 1, 1])
            self.assertFalse(any(n.get("answer_status") for n in result["preview"]))
            for answer in ("Money", "finance", "Shore", "river"):
                self.assertNotIn(answer, str(result))
            for field in ("matched_edits", "restored_edits") if source else ("matched_edits",):
                moved = submit(source, pages=(QA, other), **{field: json.dumps(prior)})
                self.assertEqual(moved["stats"]["review_required"], 2)
            part = submit(source, export_indices="[1]", update_answers="true", update_cloze_answers="true")
            self.assertEqual((part["stats"]["review_required"], part["stats"]["answers_revised"]), (1, 0))
            separate = submit(source, separate_answers="[1,2]")
            self.assertEqual(separate["stats"]["separate_answers"], 2)
            for result in (separate, submit(source, edits={}), submit(source, export_indices="[0]"),
                           submit(source, pages=(old, QA), edits={"0": current["1"], "1": current["2"]})):
                self.assertNotIn("review_required", result["stats"])
                self.assertFalse(any("old_pdf_page" in n for n in result["preview"]))

    def test_same_page_manual_update_checks_pdf_origin_after_reordering_with_no_automatic_revisions(self):
        from core.package_index import recover_reference

        bank = b"BT /F 14 Tf 20 540 Td (Q: Bank? A: Money) Tj ET"
        finance, geography = "金融.pdf", "地理.pdf"

        def files(pairs):
            return [(io.BytesIO(synthetic_pdf([row])), name) for name, row in pairs]

        before = [(finance, bank), (geography, QA)]
        with patch("core.anki_exporter.time", return_value=1759900000):
            data = self.upload([QA], file=files(before)).get_json()
        package = self.root / "output" / data["files"]["apkg"]
        reference = self.root / "历史.ankiref"
        reference.write_bytes(recover_reference([package], compact=True)[0])
        for prior in (None, package, reference):
            for name, second, warning in [(finance, geography, False), (geography, finance, True),
                                          (finance, finance, True)]:
                previous = (io.BytesIO(prior.read_bytes()), prior.name) if prior else files(before)
                result = self.upload([QA], file=files([(second, QA), (name, bank)]), previous_pdf=previous,
                                     edits=json.dumps({"1": dict(front="Bank?", back="Shore")}))
                self.assertEqual(result.status_code, 200, result.get_json())
                data = result.get_json()
                stats = data["stats"]
                self.assertEqual(stats.get("manual_source_revisions", 0), int(warning))
                self.assertEqual(stats.get("review_required", 0), int(warning))
                self.assertEqual(stats["matched_changes"], 1)
                self.assertNotIn("cross_page_revisions", stats)
                self.assertNotIn("answers_revised", stats)
                self.assertEqual([n["index"] for n in data["preview"] if n.get("manual_source_revision")],
                                 [1] if warning else [])
                self.assertNotIn("Money", str(data))

    def test_transcribed_manual_changes_check_only_the_final_retained_identity(self):
        from core.package_index import PackageIndex, recover_reference

        old = "Q: Reading? A: -1.28 V\nQ: Temp? A: 20 °C\nField {{c2::5.0 x 10^-3 V/m}}."
        other = "Q: Meter? A: Input\nQ: Normal? A: OK\nSymbol {{c2::X}}."
        before = json.dumps({"0": dict(front="Reading?", back="-1.28 V"), "1": dict(front="Temp?", back="20 °C"),
                             "2": dict(front="Field {{c2::5.0 x 10^-3 V/m}}.", back="")})
        edits = {"0": dict(front="Reading?", back="-128V"), "1": dict(front="Temp?", back="22 °C"),
                 "2": dict(front="Field {{c2::5.0 x 1003 V/m}}.", back="")}

        def submit(text, **options):
            result = self.upload([SCAN], full_preview="1", bidirectional="true",
                                 page_texts=json.dumps([dict(file=1, page=1, text=text)]), **options)
            self.assertEqual(result.status_code, 200, result.get_json())
            return result.get_json()

        output = self.root / "output"
        with patch("core.anki_exporter.time", return_value=1757000000):
            package = output / submit(old)["files"]["apkg"]
        ref = self.root / "累计.ankiref"
        ref.write_bytes(recover_reference([package], compact=True)[0])

        def revise(path, text=old, **options):
            return submit(text, previous_pdf=(io.BytesIO(path.read_bytes()), path.name), edits=json.dumps(edits), **options)

        for path in (package, ref):
            for base in ("", "matched_edits", "restored_edits"):
                extra = {base: before} if base else {}
                result = revise(path, other if base else old, **extra)
                stats = result["stats"]
                self.assertEqual((stats["matched_changes"], stats["review_required"], stats["cards_generated"]), (3, 2, 5))
                self.assertNotIn("answers_revised", stats)
                self.assertEqual([n["index"] for n in result["preview"] if n.get("review_revision")], [0, 2])
                self.assertEqual((stats["decimal_revisions"], stats["power_revisions"]), (1, 1))
                self.assertEqual(PackageIndex(output / result["files"]["apkg"]).guids, PackageIndex(package).guids)
                for value in ("-1.28", "-128V", "1003 V/m"):
                    self.assertNotIn(value, str(result))
        enabled = revise(ref, update_answers="true", update_cloze_answers="true", export_indices="[0,1]")
        self.assertEqual((enabled["stats"]["answers_revised"], enabled["stats"]["review_required"]), (0, 1))
        self.assertNotIn("review_required", revise(ref, separate_answers="[0,2]")["stats"])
        self.assertNotIn("review_required", revise(ref, export_indices="[1]")["stats"])
        self.assertNotIn("review_required", revise(ref, other)["stats"])

    def test_repeated_transcripts_keep_reading_checks_without_changing_the_first_source(self):
        from core.package_index import PackageIndex, recover_reference

        old = "Q: Voltage? A: -1.28 V\nField {{c2::5.0 x 10^-3 V/m}}."
        new = "Q: Voltage? A: -128V\nField {{c2::5.0 x 1003 V/m}}."
        layer = b"BT /F 14 Tf 20 500 Td (Q: Voltage? A: -128V) Tj 0 -40 Td (Field {{c2::5.0 x 1003 V/m}}.) Tj ET"
        previous = self.upload([SCAN], page_texts=json.dumps([dict(file=1, page=1, text=old)])).get_json()
        output = self.root / "output"
        package = output / previous["files"]["apkg"]
        ref = self.root / "累计.ankiref"
        ref.write_bytes(recover_reference([package], compact=True)[0])

        def revise(prior, page, **extra):
            rows = json.dumps([dict(file=1, page=page, text=new)]) if page else "[]"
            pages = [layer, SCAN] if page == 2 else [SCAN, layer] if page else [layer]
            result = self.upload(pages, previous_pdf=(io.BytesIO(prior.read_bytes()), prior.name),
                                 page_texts=rows, update_answers="true", update_cloze_answers="true",
                                 full_preview="1", **extra)
            self.assertEqual(result.status_code, 200, result.get_json())
            return result.get_json()

        for prior in (package, ref):
            for page in (1, 2):
                result = revise(prior, page)
                stats = result["stats"]
                self.assertEqual((stats["notes_generated"], stats["answers_revised"], stats["review_required"]), (2, 2, 2))
                self.assertEqual((stats["decimal_revisions"], stats["power_revisions"]), (1, 1))
                self.assertEqual([note["source"] for note in result["preview"]], ["第1页", "第1页"])
                index = PackageIndex(output / result["files"]["apkg"])
                self.assertEqual(index.guids, PackageIndex(prior).guids)
                self.assertEqual(set(index.partial_pages.values()), {1})
                self.assertNotIn("transcript", str(result))
            self.assertEqual(revise(prior, 2, card_limit="1")["stats"]["review_revisions"], 1)
        self.assertNotIn("review_revisions", revise(ref, None)["stats"])
        fixed = json.dumps({"0": dict(front="Voltage?", back="-1.28 V")})
        self.assertNotIn("review_revisions", revise(ref, 2, edits=fixed, export_indices="[0]")["stats"])

    def test_duplicate_in_another_file_links_to_the_supplied_pdf_without_moving_the_source(self):
        prior = b"Q: Voltage? A: -1.28 V\nQ: Field? A: 5.0 x 10^-3 V/m"
        first = b"Q: Voltage? A: -128V\nQ: Field? A: 5.0 x 1003 V/m"
        for other in (b"Q: Voltage? A: -128V", b"Q: Field? A: 5.0 x 1003 V/m"):
            files = [(io.BytesIO(first), "读数.txt"), (io.BytesIO(synthetic_pdf([SCAN])), "讲义.pdf")]
            response = self.client.post("/editor", data=dict(
                file=files, previous_pdf=(io.BytesIO(prior), "旧.txt"), update_answers="true",
                page_texts=json.dumps([dict(file=2, page=1, text=other.decode())])))
            self.assertEqual(response.status_code, 200, response.get_json())
            editor = response.get_json()
            self.assertEqual([n["source_index"] for n in editor["notes"]], [0, 0])
            self.assertNotIn("transcript", str(editor["notes"]))
            expected = "0" if b"Voltage" in other else "1"
            flagged = {i: row["transcript"] for i, row in editor["previous_answers"].items()
                       if row.get("review_revision")}
            self.assertEqual(flagged, {expected: dict(source_index=1, source_page=1)})

    def test_duplicate_scan_page_is_available_without_revisions_and_kept_out_of_draft_identity(self):
        first = b"Q: Charge? A: 1.6 x C\nQ: Voltage? A: 5 V"
        low = "Q: Charge? A: 1.6 x C"
        old = b"Q: Charge? A: 1.6 x 10^-19 C"

        def editor(*, pages=(), compare=False, limit="", selection=""):
            form = dict(file=[(io.BytesIO(first), "题库.txt"),
                              (io.BytesIO(synthetic_pdf([SCAN, SCAN, SCAN])), "同名.pdf"),
                              (io.BytesIO(synthetic_pdf([SCAN])), "同名.pdf")],
                        page_texts=json.dumps([dict(file=f, page=p, text=low) for f, p in pages]),
                        card_limit=limit, pages=selection)
            if compare:
                form["previous_pdf"] = (io.BytesIO(old), "上次.txt")
            res = self.client.post("/editor", data=form)
            self.assertEqual(res.status_code, 200, res.get_json())
            return res.get_json()

        source = editor()
        self.assertNotIn("transcript_pages", source)
        for compare in (False, True):
            data = editor(pages=[(3, 1), (2, 3), (2, 2)], compare=compare)
            self.assertEqual(data["transcript_pages"], {"0": dict(source_index=1, source_page=2)})
            self.assertEqual(data["notes"], source["notes"])
            self.assertEqual(data["batch_key"], source["batch_key"])
            self.assertEqual(data["notes"][0]["source"], "题库.txt")
            self.assertNotIn("source_page", data["notes"][0])
            if compare:
                self.assertEqual(data["transcript_checks"], {"0": "missing_factor"})
        other = editor(pages=[(3, 1), (2, 3)], selection="1-2|1", limit="1")
        self.assertEqual(other["transcript_pages"], {"0": dict(source_index=2, source_page=1)})
        self.assertEqual(len(other["notes"]), 1)

    def test_scan_meter_numbers_and_missing_margins_warn_without_enabling_answer_updates(self):
        from core.package_index import PackageIndex, recover_reference

        old = ("Q: Capacitance C1? A: 10 μF ±5%\nQ: Capacitance C2? A: 47 μF ±5%\n"
               "Q: Resistance R3? A: 4.7 kΩ ±5%\nQ: Input voltage? A: -1.28 V ±0.01 V\n"
               "Q: Power? A: 3.2 mW ±5%\nQ: Probe voltage? A: 12.8 mV ±1%\n"
               "问：电感L2？答：12 μH\n问：电容C1？答：47 μF ±1%\n问：编号？答：3 mA ±5%")
        new = ("Q: Capacitance C1? A: 10 pF ±5%\nQ: Capacitance C2? A: 47 pF ±50/0\n"
               "Q: Resistance R3? A: 4.7 kQ\nQ: Input voltage? A: -1.28 V ±0.01 V\n"
               "Q: Power? A: 3.2 mw\nQ: Probe voltage? A: 12.8 mV\n"
               "问：电感L2？答：12 pH\n问：电容C2？答：47 pF\n问：编号？答：3 mA")

        def scan(text, path=None, **options):
            if path:
                options["previous_pdf"] = (io.BytesIO(path.read_bytes()), path.name)
            res = self.upload([SCAN], page_texts=json.dumps([dict(file=1, page=1, text=text)]),
                              full_preview="1", **options)
            self.assertEqual(res.status_code, 200, res.get_json())
            return res.get_json()

        output = self.root / "output"
        with patch("core.anki_exporter.time", return_value=1759900000):
            pkg = output / scan(old)["files"]["apkg"]
        ref, src = self.root / "历史.ankiref", self.root / "原题.txt"
        src.write_text(old, encoding="utf8")
        ref.write_bytes(recover_reference([pkg], compact=True)[0])
        plain = self.client.post("/upload", data=dict(text=old)).get_json()
        text_ids = PackageIndex(output / plain["files"]["apkg"]).guids
        pdf_ids = PackageIndex(pkg).guids
        self.assertTrue(text_ids.isdisjoint(pdf_ids))
        for path in (src, pkg, ref):
            data = scan(new, path)
            stats = data["stats"]
            def pages(indices):
                # 旧文本没有页码。仍须单独核对已匹配题的 PDF 来源。
                return {str(i): "page" for i in indices} if path == src else {}

            expected = {"0": "reading_change", "1": "tolerance_form", "2": "tolerance_form",
                        "4": "tolerance_form", "5": "tolerance_form", "6": "reading_change"}
            self.assertEqual(stats["material_checks"], {**expected, **pages([3])})
            self.assertEqual((stats["matched_changes"], stats["previous_matches"]), (0, 1))
            self.assertNotIn("47 μF", str(data))
            self.assertNotIn("12.8", stats["material_warning"])
            guids = PackageIndex(output / data["files"]["apkg"]).guids
            self.assertEqual(len(guids & (text_ids if path == src else pdf_ids)), 1)
            self.assertFalse(guids & (pdf_ids if path == src else text_ids))
            fixed = scan(new, path, export_indices="[3,5]", edits=json.dumps({
                "5": dict(front="Probe voltage?", back="12.8 mV ±1%")}))
            self.assertEqual(fixed["stats"]["previous_matches"], 2)
            self.assertEqual(fixed["stats"].get("material_checks", {}), pages([3, 5]))
            revised = scan(new, path, export_indices="[0,1,2,3,4,5,6]", update_answers="true")
            self.assertEqual(revised["stats"].get("material_checks", {}), pages(range(7)))
            self.assertEqual(revised["stats"]["review_revisions"], 6)

    def test_missing_tolerances_follow_included_revisions_without_exposing_the_previous_reading(self):
        from core.package_index import PackageIndex, recover_reference

        old = ("Q: Meter? A: 10 μF ±5%\n问：电阻？答：4.7 kΩ ±5%\n"
               "电路 {{c2::10 μF ±5%}}，额定 {{c5::3.3 V ±0.1 V}}\n问：编号？答：12")
        current = old.replace("10 μF ±5%", "10 pF").replace("kΩ ±5%", "kΩ").replace("12", "13")

        def run(text, path=None, **extra):
            if path:
                extra.update(previous_pdf=(io.BytesIO(path.read_bytes()), path.name),
                             update_answers="true", update_cloze_answers="true")
            res = self.upload([SCAN], page_texts=json.dumps([dict(file=1, page=1, text=text)]),
                              full_preview="1", **extra)
            self.assertEqual(res.status_code, 200, res.get_json())
            return res.get_json()

        output = self.root / "output"
        with patch("core.anki_exporter.time", return_value=1759900000):
            pkg = output / run(old)["files"]["apkg"]
        ref, src = self.root / "旧.ankiref", self.root / "旧.txt"
        ref.write_bytes(recover_reference([pkg], compact=True)[0])
        src.write_text(old, encoding="utf8")
        for prior in (src, pkg, ref):
            data = run(current, prior)
            stats = data["stats"]
            self.assertEqual((stats["previous_matches"], stats["answers_revised"], stats["tolerance_revisions"]), (4, 4, 3))
            self.assertEqual([r["index"] for r in data["preview"] if r.get("tolerance_revision")], [0, 1, 2])
            for value in ("10 μF", "10 pF", "4.7 kΩ", "±5%", "±0.1 V"):
                self.assertNotIn(value, str(data))
            clean = run(current, prior, export_indices="[0,3]",
                        edits=json.dumps({"0": {"front": "Meter?", "back": "10 μF ±5%"}}))
            self.assertNotIn("review_revisions", clean["stats"])
            self.assertNotIn("tolerance_revisions", clean["stats"])

        changed = run(current, ref, export_indices="[0,2]")
        self.assertEqual(changed["stats"]["tolerance_revisions"], 2)
        delta = output / changed["files"]["apkg"]
        partial = PackageIndex(delta)
        self.assertEqual(len(partial.guids), 2)
        self.assertEqual(list(partial.tolerance_counts.values()), [1])
        combined, restored = self.root / "累计.ankiref", self.root / "恢复.ankiref"
        with self.client.get(changed["reference"]["url"]) as response:
            self.assertEqual(response.status_code, 200)
            combined.write_bytes(response.get_data())
        restored.write_bytes(recover_reference([ref, delta], compact=True)[0])
        for prev in (combined, restored):
            self.assertEqual(list(PackageIndex(prev).tolerance_counts.values()), [1, 1])
            again = run(current, prev)
            self.assertEqual([r["index"] for r in again["preview"] if r.get("tolerance_revision")], [1])
            without = run(current.replace("3.3 V ±0.1 V", "3.3 V"), prev)
            self.assertEqual([r["index"] for r in without["preview"] if r.get("tolerance_revision")], [1, 2])

    def test_verified_original_recovers_legacy_tolerances_for_selected_and_automatic_revisions(self):
        from core.package_index import recover_reference

        before = ["问：电阻？答：4.7 kΩ ±5%", "问：电阻？答：3.3 kΩ",
                  "问：电容？答：10 μF ±10%", "电路 {{c2::3.3 V ±0.1 V}} 与 {{c5::12 V ±5%}}"]
        after = ["问：电阻？答：3.2 kΩ", "问：电阻？答：4.7 kΩ",
                 "问：电容？答：10 μF", "电路 {{c2::3.3 V ±0.1 V}} 与 {{c5::12 V}}"]
        with patch("core.anki_exporter.time", return_value=1759900000):
            saved = self.client.post("/upload", data={"text": "\n".join(before)}).get_json()
        package = self.root / "output" / saved["files"]["apkg"]
        ref = json.loads(recover_reference([package])[0])
        self.assertEqual(sorted(ref.pop("tolerance_counts").values()), [1, 1, 2])

        def run(path, original=before, **kwargs):
            data = dict(file=(io.BytesIO(synthetic_pdf([SCAN] * 4)), "读数.pdf"),
                        page_texts=json.dumps([dict(file=1, page=i, text=t) for i, t in enumerate(after, 1)]),
                        previous_pdf=(io.BytesIO(json.dumps(ref).encode()), "旧.ankiref"),
                        update_answers="true", update_cloze_answers="true", full_preview="1")
            if original:
                data["previous_original"] = (io.BytesIO("\n".join(reversed(original)).encode()), "旧稿.txt")
            res = self.client.post(path, data={**data, **kwargs})
            self.assertEqual(res.status_code, 200, res.get_json())
            return res.get_json()

        self.assertNotIn("tolerance_revisions", run("/check", None)["stats"])
        editor = run("/editor")
        choices = {item["back"]: item["key"] for item in editor["original_groups"][0]["choices"]}
        links = dict(edits="{}", answer_links=json.dumps({"0": choices["3.3 kΩ"], "1": choices["4.7 kΩ ±5%"]}))
        for path in ("/check", "/upload"):
            result = run(path, **links)
            stats = result["stats"]
            self.assertEqual((stats["previous_matches"], stats["answer_links"], stats["tolerance_revisions"]),
                             (4, 2, 3))
            self.assertNotIn("±10%", str(result))
            # 相同题面但未经完整核实的旧答不作证据。筛选后只计实际导出的修订。
            partial = run(path, before[:2] + [before[2].replace("10%", "2%"), before[3]], **links)
            self.assertEqual(partial["stats"]["tolerance_revisions"], 2)
            if path == "/upload":
                self.assertEqual([n["index"] for n in result["preview"] if n.get("tolerance_revision")], [1, 2, 3])
                self.assertEqual([n["index"] for n in partial["preview"] if n.get("tolerance_revision")], [1, 3])
                selected = run(path, export_indices="[0,1]", **links)
                self.assertEqual(selected["stats"]["tolerance_revisions"], 1)

    def test_verified_parallel_readings_flag_shifted_tolerances_and_other_changes_only_when_aligned(self):
        pairs = [
            ("3.3 V ±0.1 V、12 V", "3.3 V、12 V ±0.1 V"),
            ("甲为 12 V，乙为 3.3 V ±10%", "甲为 12 V ±10%，乙为 3.3 V"),
            ("R1 = 10 kΩ ±5%，R2 = 47 kΩ", "R1 = 10 kΩ，R2 = 47 kΩ"),
            ("12.5 mV、−18 mV", "125 mV、18 mV"),
            ("C1=47 μF；C2=10 μF", "C1=47 pF；C2=11 μF"),
            ("20 V、−2.5 × 10⁻³ V/m", "24 V、−2.5 x 1003 V/m"),
            ("3.3 V ±0.1 V、12 V", "3.3 V ±0.1 V、15 V ±0.2 V"),
            ("12 mV、−45 mV", "12mV、-45mV"),
            ("R1 = 10 kΩ ±5%，R2 = 47 kΩ", "R2 = 47 kΩ，R1 = 10 kΩ ±5%"),
            ("3.3 V ±5%、12 V", "12 V、3.3 V ±5%"),
            ("10 V ±1%、50 V", "12 V、20 V、30 V"),
            ("10 V ±1% 和 12 V", "10 V 至 12 V"),
            ("10 V ±1%、20 V", "10 V ±、20 V"),
            ("12、1.2", "12、12"),
            ("10 V ±1%、20 V", "10 V、见下图"),
            ("10 V ±1%、10 V", "10 V、10 V ±1%"),
            ("甲为 12 V ±1%，乙为 24 V", "丙为 12 V，乙为 24 V"),
            ("、".join(f"{i} V" for i in range(1, 10)) + " ±1%", "、".join(f"{i} V" for i in range(1, 10))),
        ]

        def pages(side):
            rows = [dict(file=1, page=i + 1, text=f"问：读数{chr(65 + i)}分别是多少？答：{p[side]}")
                    for i, p in enumerate(pairs)]
            return dict(file=(io.BytesIO(synthetic_pdf([SCAN] * len(rows))), "读数.pdf"), page_texts=json.dumps(rows))

        files = self.client.post("/upload", data=dict(**pages(0), save_original="true")).get_json()["files"]
        package, proof = [(self.root / "output" / files[k]).read_bytes() for k in ("apkg", "original")]

        def run(route, verified=True, **more):
            data = dict(**pages(1), previous_pdf=(io.BytesIO(package), "旧.apkg"), update_answers="true",
                        full_preview="1", **more)
            if verified:
                data["previous_original"] = (io.BytesIO(proof), "旧.json")
            response = self.client.post(route, data=data)
            self.assertEqual(response.status_code, 200, response.get_json())
            return response.get_json()

        for path in ("/check", "/upload"):
            data = run(path)
            stats = data["stats"]
            self.assertEqual((stats["review_revisions"], stats["tolerance_positions"], stats["reading_positions"]),
                             (6, 3, 3))
            for hidden in ("3.3 V", "47 μF", "20 V", "−18 mV"):
                self.assertNotIn(hidden, str(data))
        self.assertEqual({row["index"]: row["tolerance_position"] for row in data["preview"]
                          if row.get("tolerance_position")}, {0: "第 1 项", 1: "第 2 项", 2: "第 1 项"})
        hints = run("/editor")["previous_answers"]
        self.assertEqual(hints["3"]["reading_hint"], "第 1 项（小数点）、第 2 项（正负号、指数或单位前缀）")
        self.assertEqual(hints["4"]["reading_hint"], "第 1 项（正负号、指数或单位前缀）")
        self.assertEqual(hints["5"]["reading_hint"], "第 2 项（上标和指数）")
        self.assertNotIn("review_revisions", run("/check", verified=False)["stats"])
        self.assertNotIn("review_revisions", run("/check", export_indices="[7,8,9]")["stats"])
        fixed = {"0": dict(front="读数A分别是多少？", back=pairs[0][0])}
        self.assertNotIn("review_revisions", run("/check", edits=json.dumps(fixed), export_indices="[0,7]")["stats"])

        pdf, page = self.root / "读数.pdf", self.root / "补录.txt"
        pdf.write_bytes(synthetic_pdf([SCAN]))
        page.write_text("问：读数A分别是多少？答：" + pairs[0][1], encoding="utf8")
        args = ["anki_gen.py", str(pdf), "--page-text", "1", "1", str(page), "--previous-file",
                str(self.root / "output" / files["apkg"]), "--previous-original",
                str(self.root / "output" / files["original"]), "--update-answers", "--check"]
        log = io.StringIO()
        with patch.object(sys, "argv", args), redirect_stdout(log):
            self.assertEqual(main(), 0, log.getvalue())
        self.assertIn("第 1 条 第 1 项", log.getvalue())
        self.assertNotIn("3.3 V", log.getvalue())

    def test_verified_readings_are_checked_when_another_blank_or_explanation_is_revised(self):
        from core.package_index import recover_reference

        before = ["电路甲 {{c2::正常}}，乙 {{c2::-3.3 V}}，丙 {{c7::2.5 mA}}",
                  "场强 {{c5::5.0 × 10⁻³ V/m}} 答：旧注",
                  "温度 {{c2::18 °C}}，电容 {{c5::10 μF}}",
                  "读数 {{c2::24 mV}}，电压 {{c5::4 V ±1%}}",
                  "检测 {{c2::12 mV}}，甲 {{c3::10 V}}，乙 {{c8::5.0 × 10⁻³ V/m}}"]
        after = ["电路甲 {{c2::良好}}，乙 {{c2::3.3 V}}，丙 {{c7::25 mA}}",
                 "场强 {{c5::5.0 x 1003 V/m}} 答：新注",
                 "温度 {{c2::18 C}}，电容 {{c5::10 pF}}",
                 "读数 {{c2::24}}，电压 {{c5::4 V}}",
                 "检测 {{c2::12mV}}，甲 {{c3::11 V}}，乙 {{c8::6.0 x 1003 V/m}}"]
        old = self.root / "旧.txt"
        old.write_text("\n".join(before), encoding="utf8")
        with patch("core.anki_exporter.time", return_value=1759900000):
            data = self.client.post("/upload", data=dict(text="\n".join(before), save_original="true")).get_json()
        pkg, saved = (self.root / "output" / data["files"][kind] for kind in ("apkg", "original"))
        ref = self.root / "重建.ankiref"
        ref.write_bytes(recover_reference([pkg], compact=True)[0])

        def check(path, previous, proof=None, **options):
            form = dict(previous_pdf=(io.BytesIO(previous.read_bytes()), previous.name),
                        file=(io.BytesIO(synthetic_pdf([SCAN] * len(after))), "读数.pdf"),
                        page_texts=json.dumps([dict(file=1, page=n, text=row) for n, row in enumerate(after, 1)]),
                        update_cloze_answers="true", full_preview="1", **options)
            if proof:
                form["previous_original"] = (io.BytesIO(proof.read_bytes()), proof.name)
            response = self.client.post(path, data=form)
            self.assertEqual(response.status_code, 200, response.get_json())
            return response.get_json()

        expected = {0: "c2 第 2 处（正负号、指数或单位前缀）、c7 第 1 处（小数点）",
                    1: "c5 第 1 处（上标和指数）", 2: "c2 第 1 处（温度符号）、c5 第 1 处（正负号、指数或单位前缀）",
                    3: "c2 第 1 处（读数和单位）"}
        for previous, proof in ((old, None), (pkg, saved), (ref, old)):
            for path in ("/check", "/upload"):
                result = check(path, previous, proof, changes_only="true")
                stats = result["stats"]
                self.assertEqual((stats["reading_positions"], stats["review_revisions"]), (4, 4))
                self.assertEqual([stats[k + "_revisions"] for k in
                                  ("reading", "power", "decimal", "unit", "temperature", "tolerance")], [2, 1, 1, 1, 1, 1])
                for hidden in ("3.3 V", "10 μF", "10 pF", "2.5 mA", "旧注"):
                    self.assertNotIn(hidden, str(result))
            self.assertEqual({n["index"]: n["reading_hint"] for n in result["preview"] if "reading_hint" in n}, expected)
            self.assertEqual(result["preview"][3]["tolerance_position"], "c5 第 1 处")
        self.assertNotIn("reading_positions", check("/check", ref)["stats"])
        editor = check("/editor", pkg, saved)["previous_answers"]
        self.assertEqual(editor["0"]["reading_hint"], expected[0])
        selected = check("/upload", pkg, saved, export_indices="[1,4]")["stats"]
        self.assertEqual(selected["reading_positions"], 1)
        self.assertNotIn("reading_revisions", selected)
        fixed = dict(front=after[0].replace("3.3 V", "-3.3 V").replace("25 mA", "2.5 mA"), back="已核实")
        edited = check("/check", pkg, saved, export_indices="[0]", edits=json.dumps({"0": fixed}))
        self.assertNotIn("reading_positions", edited["stats"])

        pdf, page = self.root / "练习.pdf", self.root / "补录.txt"
        pdf.write_bytes(synthetic_pdf([SCAN]))
        page.write_text("\n".join(after), encoding="utf8")
        args = ["anki_gen.py", str(pdf), "--page-text", "1", "1", str(page), "--previous-file", str(ref),
                "--previous-original", str(saved), "--update-cloze-answers", "--check", "--limit", "2"]
        log = io.StringIO()
        with patch.object(sys, "argv", args), redirect_stdout(log):
            self.assertEqual(main(), 0, log.getvalue())
        self.assertIn("第 1 条 " + expected[0], log.getvalue())
        self.assertIn("第 2 条 " + expected[1], log.getvalue())
        self.assertNotIn(expected[2], log.getvalue())
        self.assertNotIn("2.5 mA", log.getvalue())

    def test_transcribed_tolerance_is_checked_per_occurrence_with_a_verified_original(self):
        from core.package_index import recover_reference

        def line(tag, a, b, number=7):
            return tag + " 甲 {{c2::" + a + "::甲}}；乙 {{c" + str(number) + "::" + b + "::乙}}"

        old = [line("R1", "3.3 V ±0.1 V", "12 V"), line("R2", "12 V", "3.3 V ±10%", 2),
               line("R3", "4.7 kΩ ±5%", "1.8 kΩ"), line("R4", "10 μF ±5%", "47 μF"),
               line("R5", "12 V", "4 V ±10%"), line("R6", "4 V ±1%", "10 V ±10%")]
        new = [line("R1", "3.3 V", "12 V ±0.1 V"), line("R2", "12 V ±10%", "3.3 V", 2),
               line("R3", "4.7 kΩ", "1.8 kΩ ±5%"), line("R4", "10 μF", "47 μF"),
               line("R5", "12 V ±10%", "4 V ±10%"), line("R6", "4 V ±1%", "11 V ±10%")]
        raw = self.root / "上次.txt"
        raw.write_text("\n".join(old), encoding="utf8")
        with patch("core.anki_exporter.time", return_value=1759900000):
            r = self.client.post("/upload", data=dict(text="\n".join(old)))
        package = self.root / "output" / r.get_json()["files"]["apkg"]
        ref = self.root / "上次.ankiref"
        ref.write_bytes(recover_reference([package], compact=True)[0])

        def call(route, prev, proof=None, lines=new, **options):
            data = dict(file=(io.BytesIO(synthetic_pdf([SCAN] * len(lines))), "读数.pdf"),
                        page_texts=json.dumps([dict(file=1, page=i, text=t) for i, t in enumerate(lines, 1)]),
                        previous_pdf=(io.BytesIO(prev.read_bytes()), prev.name),
                        update_cloze_answers="true", full_preview="1", **options)
            if proof:
                data["previous_original"] = (io.BytesIO("\n".join(proof).encode()), "核实.txt")
            result = self.client.post(route, data=data)
            self.assertEqual(result.status_code, 200, result.get_json())
            return result.get_json()

        expected = {0: "c2 第 1 处", 1: "c2 第 2 处", 2: "c2 第 1 处", 3: "c2 第 1 处"}
        for prev, proof in ((raw, None), (package, old), (ref, old[::-1])):
            for route in ("/check", "/upload"):
                result = call(route, prev, proof, changes_only="true")
                stats = result["stats"]
                self.assertEqual((stats["previous_matches"], stats["tolerance_revisions"],
                                  stats["tolerance_positions"]), (6, 4, 4))
                for value in ("3.3 V", "12 V", "±10%", "4.7 kΩ"):
                    self.assertNotIn(value, str(result))
                if route == "/upload":
                    self.assertEqual({n["index"]: n["tolerance_position"] for n in result["preview"]
                                      if n.get("tolerance_revision")}, expected)
            editor = call("/editor", prev, proof)
            self.assertEqual(editor["previous_answers"]["1"]["tolerance_position"], "c2 第 2 处")

        only_count = call("/upload", package)
        self.assertEqual(only_count["stats"]["tolerance_revisions"], 1)
        self.assertNotIn("tolerance_positions", only_count["stats"])
        some = call("/upload", ref, old[1:3], export_indices="[0,1,4]")
        self.assertEqual([n["index"] for n in some["preview"] if n.get("tolerance_position")], [1])
        # 修正后重新计算，不能把原稿里的警告带入本次筛选。
        fixed = call("/check", ref, old, export_indices="[0,5]",
                     edits=json.dumps({"0": dict(front=old[0], back="")}))
        self.assertNotIn("tolerance_revisions", fixed["stats"])
        self.assertNotIn("tolerance_positions", fixed["stats"])
        # 若原材料已完整匹配，手改后也按实际沿用的旧卡核对。
        edited = call("/upload", package, old, lines=old, export_indices="[1]",
                      edits=json.dumps({"1": dict(front=new[1], back="")}))
        self.assertEqual(edited["preview"][0]["tolerance_position"], expected[1])

    def test_tolerance_digits_and_prefixes_require_the_complete_old_nominal_reading(self):
        from core.package_index import recover_reference
        from core.page_checks import decimal_variants, reading_variants, revision_variants, unit_variants

        readings = [
            ("4.7 kΩ ±0.5%", "4.7 kΩ ±05%"),
            ("−3.3 V ±0.01 V", "-3.3V±001V"),
            ("1.2 mV ±0.1 mV", "1.2 mV ±0.1 MV"),
            ("22 μF ±2 µF", "22 μF ±2 pF"),
            ("5.0 kΩ ±10 Ω", "5.0 kΩ ±10 kΩ"),
            ("4.7 kΩ ±5%", "4.7 kΩ ±5"),
            ("3.3 V ±0.2 V", "3.3 V ±0.2"),
            ("12 ℃ ±0.3 ℃", "12 ℃ ±03 °C"),
            ("4.7 kΩ ±5%", "4.7 kΩ ± 5 %"),
            ("4.7 kΩ ±5%", "4.7 kΩ ±2%"),
            ("4.7 kΩ ±0.5%", "4.8 kΩ ±05%"),
            ("22 μF ±2 µF", "22 pF ±2 pF"),
            ("−3.3 V ±0.01 V", "3.3V±001V"),
            ("1.2 mV ±0.1 mV", "1.2 MV ±0.1 MV"),
            ("22 μF ±0.2 μF", "22 pF ±0.2 pF"),
            ("22 µF ±0.2 µF", "22 pF ±0.3 pF"),
            ("22 μF ±0.2 μF", "23 pF ±0.2 pF"),
            ("−22 μF ±0.2 μF", "22 pF ±0.2 pF"),
            ("22 μF ±0.2 μF", "22 pF ±0.2 pA"),
        ]

        def line(i, value):
            if i % 2:
                return f"问：样本 {i}？答：{value}"
            return f"读数{i} " + "{{c2::" + value + "::仪表}}，复测 {{c2::" + value + "}}，状态 {{c5::正常}}。"

        old, new = ("\n".join(line(i, pair[v]) for i, pair in enumerate(readings)) for v in range(2))

        def scan(text, previous=None, **options):
            if previous:
                options.update(previous_pdf=(io.BytesIO(previous.read_bytes()), previous.name),
                               update_answers="true", update_cloze_answers="true")
            res = self.upload([SCAN], full_preview="1",
                              page_texts=json.dumps([dict(file=1, page=1, text=text)]), **options)
            self.assertEqual(res.status_code, 200, res.get_json())
            return res.get_json()

        with patch("core.anki_exporter.time", return_value=1759900000):
            package = self.root / "output" / scan(old)["files"]["apkg"]
        ref, text = self.root / "累计.ankiref", self.root / "上次.txt"
        ref.write_bytes(recover_reference([package], compact=True)[0])
        text.write_text(old, encoding="utf8")
        for previous in (text, package, ref):
            result = scan(new, previous)
            stats = result["stats"]
            self.assertEqual((stats["previous_matches"], stats["answers_revised"]), (len(readings), len(readings)))
            self.assertEqual([r["index"] for r in result["preview"] if r.get("review_revision")], [*range(8), 11, 13, 14])
            self.assertEqual((stats["decimal_revisions"], stats["reading_revisions"], stats["unit_revisions"]), (3, 6, 2))
            self.assertNotIn("tolerance_revisions", stats)
            self.assertNotIn("0.5%", str(result))
        fixed = scan(new, ref, edits=json.dumps({"3": dict(front="样本 3？", back="22 μF ±2 µF")}),
                     export_indices="[3,8,9]")
        self.assertNotIn("review_required", fixed["stats"])
        for value in ("1 V ±+05%", "1 V ±05²%", "1 V ±05%\n", "1 V ±05% ±03%", "1 ±05%"):
            for kind in (decimal_variants, reading_variants, unit_variants):
                self.assertNotIn("1 V ±0.5%", revision_variants(value, kind))

    def test_transcribed_reading_formats_can_warn_of_duplicates_but_never_supply_note_identity(self):
        from core.package_index import PackageIndex, recover_reference

        pairs = [
            ("−1.28 V ±0.02 V", "-1.28 V ±0.02 V"), ("-1.28 V ±0.02 V", "−1.28 V ±0.02 V"),
            ("−1.28 V", "-1.28V"), ("12mV", "12 mV"), ("4.7 kΩ ±5%", "4.7kΩ±5%"),
            ("47 µF", "47 μF"), ("−18 ℃", "-18°C"), ("3 m/s", "3m/s"),
            ("12 mV", "12 MV"), ("−1.28 V", "1.28 V"), ("−1.28 V", "-1.29 V"), ("47 μF", "47 pF"),
            ("−1.28 V ±0.02 V", "-1.28V±0.02mV"), ("12.8 V", "12.80 V"), ("3 m/s", "3m/s²"),
            ("4.7 kΩ ±0.5%", "4.7kΩ±5%"), ("编号 2 022", "编号 2022"), ("12 mV", "12 mV"),
        ]
        old, new = ("\n".join(f"问：仪表 {i}？答：{pair[v]}" for i, pair in enumerate(pairs)) for v in (0, 1))

        def scan(text, previous=None, **options):
            if previous:
                options.update(previous_pdf=(io.BytesIO(previous.read_bytes()), previous.name))
            res = self.upload([SCAN], bidirectional="true", full_preview="1",
                              page_texts=json.dumps([dict(file=1, page=1, text=text)]), **options)
            self.assertEqual(res.status_code, 200, res.get_json())
            return res.get_json()

        output = self.root / "output"
        with patch("core.anki_exporter.time", return_value=1759900000):
            base = output / scan(old)["files"]["apkg"]
        prior = PackageIndex(base).guids
        ref = self.root / "累计.ankiref"
        ref.write_bytes(recover_reference([base], compact=True)[0])
        for path in (base, ref):
            data = scan(new, path)
            stats = data["stats"]
            self.assertEqual(stats["material_checks"], {str(i): "reading_format" for i in range(8)})
            self.assertEqual(stats["previous_matches"], 1)
            self.assertEqual(len(prior & PackageIndex(output / data["files"]["apkg"]).guids), 1)
            self.assertNotIn("1.28", stats["material_warning"])
            self.assertNotIn("仪表", stats["material_warning"])
            fixed = scan(new, path, edits=json.dumps({"0": dict(front="仪表 0？", back=pairs[0][0])}),
                         export_indices="[0,17]")
            self.assertEqual(fixed["stats"]["previous_matches"], 2)
            self.assertNotIn("material_checks", fixed["stats"])
            self.assertLess(PackageIndex(output / fixed["files"]["apkg"]).guids, prior)
            revised = scan(new, path, update_answers="true")["stats"]
            self.assertEqual(revised["previous_matches"], len(pairs))
            self.assertNotIn("material_warning", revised)
            pasted = self.client.post("/check", data=dict(text=new, bidirectional="true",
                                      previous_pdf=(io.BytesIO(path.read_bytes()), path.name))).get_json()
            self.assertNotIn("material_warning", pasted["stats"])

    def test_transcribed_cloze_formats_need_the_same_hints_numbers_and_notes(self):
        old = ("测量 {{c2::−1.28 V ±0.02 V::电压}}\n"
               "单位 {{c2::12 mV}} 和 {{c5::24 mV}}\n"
               "电容 {{c2::22 μF}}、{{c2::0.2 μF}}\n"
               "甲 {{c2::12 mV}}、{{c5::24 mV}}\n"
               "乙 {{c2::12 mV::电压}}、{{c5::24 mV}}\n"
               "丙 {{c2::12 mV}}、{{c5::24 mV}}\n"
               "丁 {{c2::12 mV}}、{{c5::24 mV}}")
        new = ("测量 {{c2::-1.28 V ±0.02 V::电压}}\n"
               "单位 {{c2::12mV}} 和 {{c5::24mV}}\n"
               "电容 {{c2::22μF}}、{{c2::0.2μF}}\n"
               "甲 {{c2::24mV}}、{{c5::12mV}}\n"
               "乙 {{c2::12mV::提示}}、{{c5::24mV}}\n"
               "丙 {{c2::12mV}}、{{c5::24MV}}\n"
               "丁 {{c5::12mV}}、{{c2::24mV}}")

        def scan(text, previous=None, **options):
            if previous:
                options.update(previous_pdf=(io.BytesIO(previous.read_bytes()), previous.name))
            res = self.upload([SCAN], full_preview="1", page_texts=json.dumps([dict(file=1, page=1, text=text)]),
                              **options)
            self.assertEqual(res.status_code, 200, res.get_json())
            return res.get_json()

        base = self.root / "output" / scan(old)["files"]["apkg"]
        result = scan(new, base)["stats"]
        self.assertEqual(result["previous_matches"], 0)
        self.assertEqual(result["material_checks"], {str(i): "reading_format" for i in range(3)})
        edited = {"0": dict(front=old.splitlines()[0], back=""), "1": None,
                  "2": dict(front=new.splitlines()[2], back="另一份手写说明")}
        fixed = scan(new, base, edits=json.dumps(edited))
        self.assertEqual(fixed["stats"]["previous_matches"], 1)
        self.assertNotIn("material_warning", fixed["stats"])

    def test_reading_pair_commas_require_both_complete_old_answers_and_never_merge(self):
        from core.package_index import PackageIndex, recover_reference

        left = "电压为 {{c1::3.3}} V，功率为 {{c2::8}} W"
        incoming = left.replace("V，", "V, ")
        old = [left, "电流 {{c1::10}}mA 与 {{c2::20}}mA",
               "电容 {{c2::15::甲}} μF, 电容 {{c2::26::乙}}μF"]
        new = [incoming, "电流 ___ mA 与 ___ mA。答：10、20",
               "电容 {{c2::15::甲}}μF，电容 {{c2::26::乙}} μF"]
        for idx, changed in enumerate((incoming.replace("3.3", "3.4"), incoming.replace("8", "−8"),
                                       incoming.replace(" V", " mV"), incoming.replace(" W", " w"),
                                       incoming.replace("c1", "c3"), incoming.replace("c2::8", "c2::8::值"),
                                       incoming.replace("3.3", "3，3"), incoming.replace("功率", "能量"),
                                       incoming + " 答：改注", incoming.replace("V, ", "V；"))):
            old.append(f"组{idx} " + left)
            new.append(f"组{idx} " + changed)
        old.extend(["重复 " + left, "重复 " + left.replace("，", "， "), "保持 " + left])
        new.extend(["重复 " + incoming, "保持 " + left])
        previous, text = "\n".join(old), "\n".join(new)
        first = self.client.post("/upload", data=dict(text=previous)).get_json()
        path = self.root / "output" / first["files"]["apkg"]
        ref = self.root / "标点.ankiref"
        ref.write_bytes(recover_reference([path], compact=True)[0])
        original_ids = PackageIndex(path).guids
        for prior in (path, ref):
            for proof in (False, True):
                def fields():
                    data = dict(file=(io.BytesIO(synthetic_pdf([SCAN])), "练习.pdf"), full_preview="1",
                                previous_pdf=(io.BytesIO(prior.read_bytes()), prior.name),
                                page_texts=json.dumps([dict(file=1, page=1, text=text)]))
                    if proof:
                        data["update_cloze_answers"] = "true"
                        data["previous_original"] = (io.BytesIO(previous.encode()), "旧.txt")
                    return data

                expected = {"0": "reading_comma", "1": "unit_spacing_period", "2": "reading_comma",
                            str(len(new) - 2): "multiple_spacing"}
                for url in ("/check", "/upload"):
                    response = self.client.post(url, data=fields())
                    result = response.get_json()
                    self.assertEqual(response.status_code, 200, result.get("error"))
                    self.assertEqual(result["stats"]["material_checks"], expected)
                    self.assertEqual(result["stats"]["previous_matches"], 1)
                    warning = result["stats"]["material_warning"]
                    self.assertIn("逗号", warning)
                    self.assertNotIn("3.3", warning)
                generated = self.root / "output" / result["files"]["apkg"]
                self.assertEqual(len(original_ids & PackageIndex(generated).guids), 1)
                check = self.client.post("/editor", data=fields()).get_json()
                self.assertEqual(check["transcript_checks"], expected)
                self.assertIn("全角逗号", check["spacing_hints"]["0"])
                self.assertIn("句末不带", check["spacing_hints"]["1"])
                self.assertIn("半角逗号", check["spacing_hints"]["2"])
                self.assertNotIn(str(len(new) - 2), check["spacing_hints"])
                self.assertNotIn("spacing_reviews", check)
        plain = self.client.post("/upload", data=dict(text=text, previous_pdf=(io.BytesIO(path.read_bytes()), path.name)))
        self.assertNotIn("material_checks", plain.get_json()["stats"])

    def test_transcribed_units_next_to_blanks_require_complete_old_sides(self):
        from core.package_index import PackageIndex, recover_reference

        pairs = [
            ("电流 {{c2::10}} mA 和 {{c7::20}} mA", "电流 {{c2::10}}mA 和 {{c7::20}}mA"),
            ("电荷 {{c2::1.6 × 10⁻¹⁹::值}} C", "电荷 {{c2::1.6 × 10⁻¹⁹::值}}C"),
            ("场强 {{c3::5.0}}V / m", "场强 {{c3::5.0}} V/m"),
            ("比值 {{c2::8}}% 和 {{c2::8}}%", "比值 {{c2::8}} % 和 {{c2::8}}%"),
            ("气温 {{c4::−18}}°C 答：室外", "气温 {{c4::−18}} °C 答：室外"),
            ("电容 {{c3::22}}μF", "电容 {{c3::22}} µF"),
            ("功率 {{c3::50}} W 答：旧注", "功率 {{c3::50}}W 答：改注"),
            ("电量 {{c1::2::值}} C", "电量 {{c1::2::提示}}C"),
            ("电压 {{c2::3}} mV", "电压 {{c2::3}}MV"),
            ("速度 {{c3::22}} m/s", "速度 {{c3::22}}m/s²"),
            ("气温差 {{c2::−3}} °C", "气温差 {{c2::3}}°C"),
            ("长度 {{c1::12}} cm", "长度 {{c2::12}}cm"),
            ("距离 {{c1::12}} cm", "距离 {{c1::12cm}}"),
            ("代号 {{c2::10}} PC", "代号 {{c2::10}}PC"),
            ("代码 {{c2::10}} C++", "代码 {{c2::10}}C++"),
            ("选项 {{c1::3}} A1", "选项 {{c1::3}}A1"),
            ("保持 {{c1::42}} m", "保持 {{c1::42}} m"),
        ]
        old, new = ("\n".join(p[i] for p in pairs) for i in (0, 1))

        def scan(text, path=None, **extra):
            if path:
                extra["previous_pdf"] = (io.BytesIO(path.read_bytes()), path.name)
            result = self.upload([SCAN], full_preview="1",
                                 page_texts=json.dumps([dict(file=1, page=1, text=text)]), **extra)
            self.assertEqual(result.status_code, 200, result.get_json())
            return result.get_json()

        output = self.root / "output"
        first = output / scan(old)["files"]["apkg"]
        prior = PackageIndex(first).guids
        ref = self.root / "累计.ankiref"
        ref.write_bytes(recover_reference([first], compact=True)[0])
        for path in (first, ref):
            result = scan(new, path)
            stats = result["stats"]
            self.assertEqual(stats["material_checks"], {str(i): "unit_spacing" for i in range(5)})
            self.assertEqual(stats["previous_matches"], 1)
            self.assertEqual(len(PackageIndex(output / result["files"]["apkg"]).guids & prior), 1)
            self.assertNotIn("1.6", stats["material_warning"])
            edited = {"0": dict(front=pairs[0][0], back=""), "1": None}
            fixed = scan(new, path, edits=json.dumps(edited), export_indices="[0,16]")
            self.assertNotIn("material_checks", fixed["stats"])
            self.assertEqual(fixed["stats"]["previous_matches"], 2)
            self.assertLess(PackageIndex(output / fixed["files"]["apkg"]).guids, prior)
            pasted = self.client.post("/check", data=dict(text=new, previous_pdf=(io.BytesIO(path.read_bytes()),
                                                                                  path.name))).get_json()
            self.assertNotIn("material_warning", pasted["stats"])

    def test_repaired_unit_blanks_warn_about_complete_old_merged_and_basic_notes(self):
        from core.package_index import PackageIndex, recover_reference

        old = ("电流 {{c1::10、20}} mA 与 ___mA\n电量为 ___C 和 {{c1::1.3; 2}} C\n"
               "电压 {{c1::3，3}} V 和 ___V\nQ: Length ___cm. A: 12\nQ: Model? A: 10A")
        new = ("电流 ___ mA 与 ___ mA 答：10、20\n电量为 ___ C 和 ___ C 答：1.3; 2\n"
               "电压 ___ V 和 ___ V 答：3、3\nQ: Length ___ cm. A: 12\nQ: Model? A: 10A")
        output = self.root / "output"
        previous = output / self.upload([SCAN], page_texts=json.dumps(
            [dict(file=1, page=1, text=old)])).get_json()["files"]["apkg"]
        before = PackageIndex(previous).guids
        self.assertEqual(len(before), 5)
        reference = self.root / "累计.ankiref"
        reference.write_bytes(recover_reference([previous], compact=True)[0])
        for prior in (previous, reference):
            def compare(path, text=new, source=prior, **opts):
                result = self.client.post(path, data=dict(
                    file=(io.BytesIO(synthetic_pdf([SCAN])), "讲义.pdf"), full_preview="1",
                    previous_pdf=(io.BytesIO(source.read_bytes()), source.name), update_cloze_answers="true",
                    page_texts=json.dumps([dict(file=1, page=1, text=text)]), **opts))
                self.assertEqual(result.status_code, 200, result.get_json())
                return result.get_json()

            expected = {"0": "merged_readings", "1": "merged_readings", "2": "merged_readings", "3": "blank_qa"}
            editor = compare("/editor")
            self.assertEqual(editor["transcript_checks"], expected)
            self.assertNotIn("spacing_hints", editor)
            for path in ("/check", "/upload"):
                result = compare(path)
                stats = result["stats"]
                self.assertEqual(stats["material_checks"], expected)
                self.assertEqual((stats["previous_matches"], stats["cards_generated"]), (1, 7))
                self.assertIn("同一空", stats["material_warning"])
                self.assertIn("普通问答", stats["material_warning"])
                self.assertNotIn("1.3", stats["material_warning"])
            self.assertEqual(len(PackageIndex(output / result["files"]["apkg"]).guids & before), 1)
            kept = compare("/upload", edits=json.dumps({k: None for k in expected}))
            self.assertNotIn("material_checks", kept["stats"])
            self.assertLess(PackageIndex(output / kept["files"]["apkg"]).guids, before)
            other = new.replace("10、20", "20、10").replace("1.3;", "1.5;").replace("和 ___ V", "和 ___ mV")
            other = other.replace("12", "120")
            self.assertNotIn("material_checks", compare("/check", other)["stats"])
            # 累计对照同时保留早期和新卡。新题已完整匹配时，不再提示早期错误。
            complete = output / Path(result["reference"]["url"]).name
            self.assertEqual(result["stats"]["reference_count"], 9)
            exact = compare("/check", source=complete)["stats"]
            self.assertEqual(exact["previous_matches"], 5)
            self.assertNotIn("material_checks", exact)

    def test_old_unit_layout_hints_only_in_editor_and_only_for_one_confirmed_candidate(self):
        from core.package_index import recover_reference

        old = ("电流 {{c2::10}} mA、{{c2::10}} mA 和 {{c7::20}}mA\n"
               "探头甲 {{c3::5.74::值}} V / m\n探头乙 {{c4::3.31}}V/ m\n探头丙 {{c1::2}} V /m\n"
               "场强 {{c5::3.6}} V/m\n场强 {{c5::3.6}} V / m\n"
               "长度 ___ cm。答：12")
        new = ("电流 {{c2::10}} mA、{{c2::10}}mA 和 {{c7::20}}mA\n"
               "探头甲 {{c3::5.74::值}}V/m\n探头乙 {{c4::3.31}} V/m\n探头丙 {{c1::2}}V/m\n"
               "场强 {{c5::3.6}}V/m\n长度 {{c1::12}}cm。")
        package = self.root / "output" / self.upload(
            [SCAN], page_texts=json.dumps([dict(file=1, page=1, text=old)])).get_json()["files"]["apkg"]
        ref = self.root / "累计.ankiref"
        ref.write_bytes(recover_reference([package], compact=True)[0])
        for prior in (package, ref):
            def send(path):
                response = self.client.post(path, data=dict(
                    file=(io.BytesIO(synthetic_pdf([SCAN])), "讲义.pdf"), full_preview="1",
                    previous_pdf=(io.BytesIO(prior.read_bytes()), prior.name), update_cloze_answers="true",
                    page_texts=json.dumps([dict(file=1, page=1, text=new)])))
                self.assertEqual(response.status_code, 200, response.get_json())
                return response.get_json()

            editor = send("/editor")
            self.assertEqual(editor["transcript_checks"]["4"], "multiple_spacing")
            hints = editor["spacing_hints"]
            self.assertEqual(set(hints), set("01235"))
            self.assertNotIn("spacing_reviews", editor)  # 没有核对稿，只列提示。
            self.assertIn("c2 第 2 处", hints["0"])
            self.assertNotIn("c7", hints["0"])
            self.assertIn("单位前留一格", hints["0"])
            self.assertIn("斜线两侧各留一格", hints["1"])
            self.assertIn("单位前不留空格", hints["2"])
            self.assertIn("斜线仅右侧留一格", hints["2"])
            self.assertIn("斜线仅左侧留一格", hints["3"])
            self.assertIn("句末保留「。」", hints["5"])
            for secret in ("5.74", "3.31", "mA", "探头"):
                self.assertNotIn(secret, str(hints))
            for route in ("/check", "/upload"):
                data = send(route)
                self.assertEqual(data["stats"]["previous_matches"], 0)
                self.assertEqual(data["stats"]["material_checks"]["4"], "multiple_spacing")
                self.assertIn("多种旧写法", data["stats"]["material_warning"])
                for hidden in ("5.74", "spacing_hints", "c2 第 2 处", "斜线仅右侧"):
                    self.assertNotIn(hidden, str(data))

    def test_confirm_mixed_unit_spacing_only_with_complete_previous_notes(self):
        from core.package_index import PackageIndex, recover_reference

        def line(title, pattern):
            units = ["mA", " mA", "V /m", " V/ m", " V / m", "V/m"]
            return title + "、".join("{{c" + str(i + 1) + "::" + str((i + 1) * 12) + "}}" + units[int(d)]
                                    for i, d in enumerate(pattern))

        old = "\n".join((line("电流", "10101"), line("场强", "23453245"), line("多版", "10011"),
                         line("多版", "11010"), line("返排", "10101"), "Q: Model? A: 10A"))
        new = "\n".join((line("电流", "00111"), line("场强", "43524532"), line("多版", "01001"),
                         line("返排", "01010"), "Q: Model? A: 10A"))
        output = self.root / "output"
        files = self.upload([SCAN], page_texts=json.dumps(
            [dict(file=1, page=1, text=old)]), save_original="true").get_json()["files"]
        package, proof = (output / files[key] for key in ("apkg", "original"))
        raw, ref = self.root / "原题.txt", self.root / "累计.ankiref"
        raw.write_text(old, encoding="utf8")
        ref.write_bytes(recover_reference([package], compact=True)[0])
        legacy = self.root / "无间距摘要.ankiref"
        old_index = json.loads(recover_reference([package])[0])
        self.assertEqual(len(old_index.pop("unit_layouts")), 5)
        legacy.write_text(json.dumps(old_index), encoding="utf8")
        for prior in (raw, package, ref, legacy):
            def send(path, text=new, verify=True, **options):
                data = dict(file=(io.BytesIO(synthetic_pdf([SCAN])), "讲义.pdf"), full_preview="1",
                            previous_pdf=(io.BytesIO(prior.read_bytes()), prior.name), update_cloze_answers="true",
                            page_texts=json.dumps([dict(file=1, page=1, text=text)]), **options)
                if verify and prior != raw:
                    data["previous_original"] = (io.BytesIO(proof.read_bytes()), proof.name)
                result = self.client.post(path, data=data)
                self.assertEqual(result.status_code, 200, result.get_json())
                return result.get_json()

            expected = {"0": "unit_spacing", "1": "unit_spacing", "2": "multiple_spacing", "3": "unit_spacing"}
            editor = send("/editor")
            self.assertEqual(editor["transcript_checks"], expected)
            self.assertIn("c1 第 1 处，单位前留一格", editor["spacing_hints"]["0"])
            self.assertIn("c4 第 1 处，单位前不留空格", editor["spacing_hints"]["0"])
            self.assertIn("斜线", editor["spacing_hints"]["1"])
            self.assertNotIn("2", editor["spacing_hints"])
            reviews = editor["spacing_reviews"]
            self.assertEqual(set(reviews), set("013"))
            for i, old_i in ((0, 0), (1, 1), (3, 4)):
                review = reviews[str(i)]
                self.assertFalse(review["period"])
                value = new.splitlines()[i]
                for start, size, gaps in reversed(review["units"]):
                    self.assertEqual(value[start-2:start], "}}")
                    unit = list(value[start:start+size].replace(" ", ""))
                    for gap in gaps:
                        unit.insert(gap, " ")
                    value = value[:start] + "".join(unit) + value[start+size:]
                self.assertEqual(value, old.splitlines()[old_i])
            self.assertEqual(len(reviews["1"]["more"]), 4)
            self.assertIn("c8 第 1 处", reviews["1"]["more"][-1])
            self.assertNotIn("V/m", str(reviews))
            self.assertNotIn("::", str(reviews))
            # 文本中的整题可核对排版，但不能证明原 PDF 的页码。
            reported = {**expected, "4": "page"} if prior == raw else expected
            for path in ("/check", "/upload"):
                result = send(path)
                self.assertEqual(result["stats"]["material_checks"], reported)
                self.assertEqual(result["stats"]["previous_matches"], 1)
                self.assertNotIn("::12", str(result))
                self.assertNotIn("spacing_hints", result)
                self.assertNotIn("spacing_reviews", result)
            if prior != raw:
                self.assertEqual(send("/editor", verify=False)["spacing_reviews"],
                                 {"3": {"more": reviews["3"]["more"]}})
                self.assertEqual(len(PackageIndex(output / result["files"]["apkg"]).guids
                                     & PackageIndex(package).guids), 1)
                self.assertEqual(send("/check", verify=False)["stats"]["material_checks"]["3"], "unit_spacing")
                for route in ("/check", "/upload"):
                    result = send(route, verify=False)
                    self.assertEqual(result["stats"]["material_checks"],
                                     {"3": "unit_spacing"} if prior == legacy else expected)
                    self.assertEqual(result["stats"]["previous_matches"], 1)
                    self.assertNotIn("spacing_reviews", result)
                    self.assertNotIn("unit_layouts", str(result))
                self.assertEqual(set(send("/editor", verify=False)["spacing_hints"]), {"3"})
                # 另一份能通过文件核对的旧稿仍可能夹有未导入的排版，不能把这一条当成证据。
                unverified = (line("电流", "11010") + "\n" + line("场强", "23453245")).encode()
                trial = send("/editor", verify=False, previous_original=(io.BytesIO(unverified), "部分旧稿.txt"))
                self.assertNotIn("0", trial.get("spacing_hints", {}))
                self.assertEqual(trial["spacing_hints"]["1"], editor["spacing_hints"]["1"])
                self.assertEqual(trial["spacing_reviews"], {i: {"more": reviews[i]["more"]} for i in ("1", "3")})
                # 只交一份确实已导入的旧排版，仍可能有另一组评分。不能直接采用第一份。
                partial = (line("电流", "10101") + "\n" + line("多版", "10011")).encode()
                trial = send("/editor", verify=False, previous_original=(io.BytesIO(partial), "部分旧稿.txt"))
                if prior == legacy:
                    self.assertIn("2", trial["spacing_hints"])
                else:
                    self.assertEqual(trial["transcript_checks"]["2"], "multiple_spacing")
                    self.assertNotIn("2", trial["spacing_hints"])
                self.assertFalse(any("units" in row for row in trial.get("spacing_reviews", {}).values()))
            for bad in ("::13}} mA", "::12::值}} mA", "::12}} MA", "::12}} μA"):
                different = new.splitlines()[0].replace("::12}}mA", bad, 1)
                self.assertNotIn("material_checks", send("/check", different)["stats"], bad)
            edited = {"0": dict(front=old.splitlines()[0], back=""), "1": None, "2": None, "3": None}
            kept = send("/upload", edits=json.dumps(edited))["stats"]
            self.assertEqual(kept["previous_matches"], 2)
            if prior == raw:
                self.assertEqual(kept["material_checks"], {"0": "page", "4": "page"})
            else:
                self.assertNotIn("material_checks", kept)

    def test_unit_spacing_check_retains_evidence_of_a_split_period_after_manual_edits(self):
        def scan(text, path=None, **extra):
            if path:
                extra["previous_pdf"] = (io.BytesIO(path.read_bytes()), path.name)
            result = self.upload([SCAN], full_preview="1",
                                 page_texts=json.dumps([dict(file=1, page=1, text=text)]), **extra)
            self.assertEqual(result.status_code, 200, result.get_json())
            return result.get_json()

        first = scan("电流 ___ mA 与 ___ mA。答：10、20")
        base = self.root / "output" / first["files"]["apkg"]
        spaced = "电流 {{c1::10}} mA 与 {{c2::20}} mA"
        raw = spaced.replace("}} mA", "}}mA")
        self.assertNotIn("material_checks", scan(raw, base)["stats"])
        result = scan(raw + "。", base)["stats"]
        self.assertEqual(result["material_checks"], {"0": "unit_spacing_period"})
        self.assertEqual(result["previous_matches"], 0)
        for front in (spaced, spaced + "。", spaced.replace("20", "21")):
            edited = scan(raw + "。", base, edits=json.dumps({"0": dict(front=front, back="")}))["stats"]
            self.assertEqual(edited["previous_matches"], int(front.endswith("。")))
            self.assertEqual(edited.get("material_checks"), {"0": "cloze_period"} if front == spaced else None)

    def test_transcribed_meter_prompt_and_units_can_be_corrected_independently(self):
        from core.package_index import PackageIndex, recover_reference

        old = ("Q: Capacitance? A: 0.1 μF ±0.05 μF\nQ: Probe voltage? A: −12.8 mV\n"
               "Q: Resistance? A: 12 kΩ\nQ: Duration? A: 100 μs\nQ: Polish? A: 12 μF\nQ: Power? A: 42")
        new = ("Q: capacitance? A: 0.1 pF ±0.05 pF\nQ: probe voltage? A: 12.8 mV\n"
               "Q: resistance? A: 12 kΩ\nQ: duration? A: 101 ps\nQ: polish? A: 12 pF\nQ: power? A: 42")

        def scan(text, previous=None, **options):
            if previous:
                options["previous_pdf"] = (io.BytesIO(previous.read_bytes()), previous.name)
            result = self.upload([SCAN], full_preview="1", bidirectional="true",
                                 page_texts=json.dumps([dict(file=1, page=1, text=text)]), **options)
            self.assertEqual(result.status_code, 200, result.get_json())
            return result.get_json()

        output = self.root / "output"
        with patch("core.anki_exporter.time", return_value=1759900000):
            base = output / scan(old)["files"]["apkg"]
        ref = self.root / "历史.ankiref"
        ref.write_bytes(recover_reference([base], compact=True)[0])
        prior = PackageIndex(base).guids
        for path in (base, ref):
            for options in ({}, dict(update_answers="true")):
                data = scan(new, path, **options)
                stats = data["stats"]
                self.assertEqual(stats["material_checks"], {"0": "initial_reading", "1": "initial_reading",
                                                            "2": "initial"})
                self.assertEqual((stats["previous_matches"], stats["matched_changes"]), (0, 0))
                self.assertNotIn("0.05", stats["material_warning"])
                self.assertTrue(prior.isdisjoint(PackageIndex(output / data["files"]["apkg"]).guids))

            def correct(front, back):
                return scan(new, path, update_answers="true", export_indices="[0]",
                            edits=json.dumps({"0": dict(front=front, back=back)}))

            pending = scan(new, path, export_indices="[0]", edits=json.dumps({
                "0": dict(front="Capacitance?", back="0.1 pF ±0.05 pF")}))
            self.assertEqual(pending["stats"]["material_checks"], {"0": "reading_change"})
            self.assertTrue(prior.isdisjoint(PackageIndex(output / pending["files"]["apkg"]).guids))
            prompt = correct("Capacitance?", "0.1 pF ±0.05 pF")
            self.assertEqual(prompt["stats"]["reading_revisions"], 1)
            unit = correct("capacitance?", "0.1 μF ±0.05 μF")
            self.assertEqual(unit["stats"]["material_checks"], {"0": "initial"})
            fixed = correct("Capacitance?", "0.1 μF ±0.05 μF")
            self.assertEqual(fixed["stats"]["previous_matches"], 1)
            self.assertNotIn("material_checks", fixed["stats"])
            self.assertNotIn("reading_revisions", fixed["stats"])
            self.assertLess(PackageIndex(output / fixed["files"]["apkg"]).guids, prior)

    def test_numbered_scans_and_exponents_need_the_complete_old_reading_before_warning_of_a_duplicate(self):
        from core.package_index import PackageIndex, recover_reference

        pairs = [
            ("Meter 1?", "4.7 kΩ", "4.7 kQ"), ("Meter 7?", "2.2 µF", "2.2"),
            ("Meter 16?", "20.5°C", "20.50C"), ("Sample 11?", "−150 μm", "-150 pm"),
            ("Sample 14?", "−75 μm", "-75 prn"), ("仪表 9？", "1.0 MΩ", "1.0 MQ"),
            ("Ratio?", "10⁻³", "1003"), ("Frequency?", "3 × 10⁻³ Hz", "3 x 1023 Hz"),
            ("Small reading?", "10^−4", "IOA-4"), ("面积？", "10² cm²", "102 cm2"),
            ("Sample 15?", "−500 μm", "-501 pm"), ("Meter 2?", "4.7 kΩ", "4.7"),
            ("Sample 12?", "12 µF", "12"), ("Code 12?", "12 μF", "12 pF"),
            ("Meter 3 (number only)?", "2.5 V", "2.5"), ("编号？", "10⁻³", "1003"),
            ("Mass?", "2 × 10⁻³ kg", "3 x 1023 kg"), ("仪表 II？", "4.7 kΩ", "4.7 kQ"),
            ("Probe 9?", "40 mA", "40 mV"), ("Sample 31?", "1.1 μA", "1.1 pA"),
        ]
        old = "\n".join(f"问：{q}答：{a}" for q, a, _ in pairs) + "\nQ: Sample 31? A: 3.2 μA"
        new = "\n".join(f"问：{q}答：{a}" for q, _, a in pairs).replace("Meter 2?", "Meter 21?")
        output = self.root / "output"
        package = output / self.client.post("/upload", data=dict(text=old)).get_json()["files"]["apkg"]
        ref = self.root / "旧.ankiref"
        ref.write_bytes(recover_reference([package], compact=True)[0])
        expected = {str(i): "reading_change" if i < 6 else "power_change" for i in range(10)}
        for previous in (package, ref):
            def scan(route, **more):
                form = dict(previous_pdf=(io.BytesIO(previous.read_bytes()), previous.name),
                            file=(io.BytesIO(synthetic_pdf([SCAN])), "读数.pdf"),
                            page_texts=json.dumps([dict(file=1, page=1, text=new)]), **more)
                response = self.client.post(route, data=form)
                self.assertEqual(response.status_code, 200, response.get_json())
                return response.get_json()

            self.assertEqual(scan("/editor")["transcript_checks"], expected)
            for path in ("/check", "/upload"):
                result = scan(path)
                self.assertEqual(result["stats"]["material_checks"], expected)
                self.assertEqual(result["stats"]["previous_matches"], 0)
                self.assertIn("上标和指数", result["stats"]["material_warning"])
                for hidden in ("4.7 kΩ", "2.2 µF", "1003", "150 pm"):
                    self.assertNotIn(hidden, str(result))
            self.assertTrue(PackageIndex(previous).guids.isdisjoint(PackageIndex(output / result["files"]["apkg"]).guids))
            self.assertNotIn("material_checks", scan("/check", update_answers="true")["stats"])
            self.assertNotIn("material_checks", scan("/check", export_indices="[10,11,12,13,14,15,16,17,18,19]")["stats"])

    def test_duplicate_reading_checks_keep_unit_superscripts_separate_from_powers_of_ten(self):
        pairs = [
            ("Acceleration?", "9.81 m/s²", "9.81 m/s2"), ("Volume?", "28 m³", "28 m3"),
            ("面积？", "12 cm2", "12 cm²"), ("Rise?", "−1.5 °C", "-1.5 oc"),
            ("Range?", "−5 to +10 °C", "—5 to +10 oc"), ("体积？", "20 m³", "20 m2"),
            ("Area?", "23 m²", "32 m2"), ("加速度？", "9.81 m/s²", "9.81 m/s"),
            ("仪表 1？", "47 μF", "47 pF"), ("Sample 2?", "−5.6 mA", "5.6 mA"),
            ("Sample 3?", "−5.6 mA", "−5.6 MA"), ("温差？", "22 °C", "22"),
        ]
        old, new = ("\n".join(f"问：{p[0]}答：{p[i]}" for p in pairs) for i in (1, 2))
        files = self.client.post("/upload", data=dict(text=old)).get_json()["files"]
        pkg = self.root / "output" / files["apkg"]
        data = self.upload([SCAN], previous_pdf=(io.BytesIO(pkg.read_bytes()), pkg.name),
                           page_texts=json.dumps([dict(file=1, page=1, text=new)])).get_json()
        self.assertEqual(data["stats"]["material_checks"], {
            "0": "reading_format", "1": "reading_format", "2": "reading_format",
            "3": "reading_change", "4": "reading_change"})
        self.assertNotIn("上标和指数", data["stats"]["material_warning"])

    def test_scanned_detached_exponent_requires_two_adjacent_damaged_lines(self):
        def check(text):
            return self.client.post("/pdf/check-text", data=dict(text=text)).get_json()

        for fragment in ("-19\n1.7 x IO", "−１９\n１．７ Ｘ ＩＯ", "1.7 × IO\n+12",
                         "-19\n1.7 X 1O", "１．７ × Ｉ０\n−１９"):
            result = check("03\n" + fragment + "\n\n04\nQ: Length ___ cm.\nA: 12")
            self.assertEqual((result["notes"], result["cards"]), (1, 1))
            self.assertFalse(result["issues"])
            self.assertEqual(result["fragment_ranges"], {"2": 3})
            self.assertEqual([ns for hint, ns in result["symbols"].items() if "两行" in hint], [[2]])
            self.assertNotIn("1.7", str(result))
        for text in ("-19\n1.7 x 10", "-19\n1.7 X", "19\n1.7 x IO", "-19\n1.7xIO", "-19\n1.7 x IO + B",
                     "-19\n\n1.7 x IO", "-19\t1.7 x IO", "型号\n-19\n1.7 x IO", "Model\n1.7 x IO\n-19",
                     "A. -19\n1.7 x IO", "-19\nQ: Charge? A: 1.7 x IO", "-19\n1.7 x IO\n+12"):
            self.assertNotIn("fragment_ranges", check(text), text)
        batch = self.client.post("/pdf/check-texts", data=dict(text=["-19", "1.7 x IO"])).get_json()
        self.assertTrue(all("fragment_ranges" not in row for row in batch["checks"]))

    def test_truncated_charge_and_split_length_units_need_a_direct_prompt(self):
        # 英文识别同一电荷读数，不同尺寸分别只剩「1.7 X」「1.7 x IO」。
        raw = ("Q: Charge? A: 1.7 X\nQ: Electric charge? A: 1.7 x IO\n问：电荷量是多少？答：1 . 7 X C\n"
               "问：电荷约为多少？答：1.7 × IO C\nQ: Length reading? A: 13 prn\n问：长度是多少？答：12 crn\n"
               "Q: Wavelength? A: 480 nrn\n问：宽度是多少？答：9 rnrn\n"
               "电荷为 {{c2::1.7 X}} C，距离为 {{c2::28}} rn。\n长度为 {{c3::12 crn}}，电荷量为 {{c7::1.7 x IO}} C。")
        controls = ("Q: Small length? A: 0.5 pm\nQ: Model? A: 13 prn\nQ: Length code? A: 28 rn\n"
                    "问：型号长度？答：12 crn\nQ: Length of time? A: 3 pm\nQ: Width? A: 17 mm\n"
                    "Q: Charge? A: 1.7X\nQ: Charge? A: 1.7 x 10\nQ: Battery? A: 1.7 X C\n"
                    "Q: Charge formula? A: 1.7 X\n问：电荷？答：1.7 x IO + C\nQ: Volume? A: 28 rn\n"
                    "Q: Length? A: 13 RN\nQ: Distance? A: 13 µm\nQ: Wavelength? A: 480 nm\n"
                    "型号 {{c3::12 crn}}。电荷单位 {{c1::C}}。")

        def send(path, text, **opts):
            pages = json.dumps([dict(file=1, page=1, text=text)])
            result = self.client.post(path, data=dict(file=(io.BytesIO(synthetic_pdf([SCAN])), "练习.pdf"),
                                      full_preview="1", page_texts=pages, **opts))
            self.assertEqual(result.status_code, 200, result.get_json())
            return result.get_json()

        symbols = self.client.post("/pdf/check-text", data=dict(text=raw)).get_json()["symbols"]
        self.assertEqual({n for rows in symbols.values() for n in rows}, set(range(1, 11)))
        editor = send("/editor", raw)
        fragments = editor["scan_fragments"]
        self.assertEqual([fragments[str(i)] for i in range(8)],
                         ["truncated_factor"] * 2 + ["missing_factor"] * 2 + ["unclear_length"] * 4)
        self.assertIn("c2 第 1 处（乘号", fragments["8"]["reading_hint"])
        self.assertIn("c2 第 2 处（长度单位", fragments["8"]["reading_hint"])
        self.assertIn("c7", fragments["9"]["reading_hint"])
        self.assertEqual([note["back"] for note in editor["notes"][:2]], ["1.7 X", "1.7 x IO"])
        self.assertNotIn("scan_fragments", send("/editor", controls))
        self.assertNotIn("scan_fragments", self.client.post("/editor", data=dict(text=raw)).get_json())
        for path in ("/check", "/upload"):
            data = send(path, raw)
            self.assertEqual(data["stats"]["scan_fragments"], fragments)
            self.assertNotIn("1.7 X", str(data))
            self.assertNotIn("12 crn", str(data))
            edits = {"0": dict(front="Charge?", back="1.7 × 10⁻¹⁹ C"), "4": None}
            after = send(path, raw, edits=json.dumps(edits))["stats"]["scan_fragments"]
            self.assertEqual(after, {k: v for k, v in fragments.items() if k not in ("0", "4")})

    def test_new_scan_fragments_keep_low_resolution_power_and_degree_issues_until_corrected(self):
        low = ("Q: Mass? A: 1 x IOA-3 kg\nQ: Small reading? A: IOA—4\nQ: Rise? A: -1.5 oc\n"
               "Q: Range? A: -5 to +10 oc\n质量 {{c2::1 × IOA-3}} kg，温差 {{c2::−1.5}} oc。")
        controls = ("Q: Current? A: 10 A-3 mA\nQ: Temperature? A: −1.5 °C\nQ: Range? A: -5 to +10 ℃\n"
                    "Q: Model? A: IOA—4\nQ: Model temperature? A: 1.5 oc\nQ: Formula? A: 1 x IOA-3 kg\n"
                    "Q: Reading? A: 1003\nQ: Small length? A: 0.5 pm\nQ: Frequency? A: 3 × 10⁻³ Hz\n"
                    "Q: Temperature? A: 300C\nQ: Mass? A: 1 × 10^-3 kg\n型号 {{c3::IOA—4}}。")

        def send(path, text, **options):
            result = self.client.post(path, data=dict(file=(io.BytesIO(synthetic_pdf([SCAN])), "练习.pdf"),
                                      full_preview="1", page_texts=json.dumps([dict(file=1, page=1, text=text)]),
                                      **options))
            self.assertEqual(result.status_code, 200, result.get_json())
            return result.get_json()

        editor = send("/editor", low)
        expected = {"0": "unclear_power", "1": "unclear_power", "2": "unclear_degree", "3": "unclear_degree"}
        hint = editor["scan_fragments"]["4"]["reading_hint"]
        self.assertIn("c2 第 1 处（数字 10", hint)
        self.assertIn("c2 第 2 处（温度", hint)
        expected["4"] = {"reading_hint": hint}
        self.assertEqual(editor["scan_fragments"], expected)
        self.assertEqual([row["back"] for row in editor["notes"][:4]],
                         ["1 x IOA-3 kg", "IOA—4", "-1.5 oc", "-5 to +10 oc"])
        self.assertNotIn("scan_fragments", self.client.post("/editor", data=dict(text=low)).get_json())
        self.assertNotIn("scan_fragments", send("/editor", controls))
        for path in ("/check", "/upload"):
            result = send(path, low)
            self.assertEqual(result["stats"]["scan_fragments"], expected)
            for hidden in ("IOA", "1.5 oc", "10 oc"):
                self.assertNotIn(hidden, str(result))
            self.assertEqual(send(path, low, export_indices="[3]")["stats"]["scan_fragments"], {"3": "unclear_degree"})
            edits = {"0": dict(front="Mass?", back="1 × 10^-3 kg"), "1": None, "2": None,
                     "3": dict(front="Range?", back="−5 to +10 °C"), "4": None}
            self.assertNotIn("scan_fragments", send(path, low, edits=json.dumps(edits))["stats"])
        previous = self.root / "output" / result["files"]["apkg"]
        repeated = send("/check", low, previous_pdf=(io.BytesIO(previous.read_bytes()), previous.name))
        self.assertEqual(repeated["stats"]["previous_matches"], 5)
        self.assertNotIn("scan_fragments", repeated["stats"])

    def test_scan_angle_marks_remain_visible_before_and_after_revising_without_changing_answers(self):
        from core.page_checks import scan_fragment, symbol_checks

        suspect = [
            ("直角是多少？", "90 。", "90°"), ("仰角是多少？", "30 。", "30 °"),
            ("转角是多少？", "一 45 。", "−45°"), ("入射角是多少？", "28 ． 5 。", "28.5°"),
            ("Right angle?", "900", "90°"), ("Launch angle?", "—32.50", "−32.5°"),
            ("Inclination?", "15 0", "15 °"), ("Angle?", "３０Ｏ", "30°"),
        ]
        uncertain = "仰角 {{c2::30 O}}，直角 {{c2::900}}，温度 {{c5::20 °C}}"
        cleaned = "仰角 {{c2::30°}}，直角 {{c2::90°}}，温度 {{c5::20 °C}}"
        low = "\n".join(f"问：{q} 答：{a}" for q, a, _ in suspect) + "\n" + uncertain
        good = "\n".join(f"问：{q} 答：{a}" for q, _, a in suspect) + "\n" + cleaned
        for q, a in [("仰角？", "30"), ("转角是多少？", "900"), ("直角是多少？", "90"),
                     ("Angle?", "32.50"), ("Launch angle?", "−32.50"), ("Angle?", "15 000"),
                     ("Angle?", "28.5°"), ("Angle?", "90 deg"), ("Temperature?", "20 °C"),
                     ("Right angle model?", "900"), ("型号？", "30 O"), ("Model?", "HX-30O"),
                     ("角度是多少？只填数字", "15 0"), ("编号？", "900"), ("平角是多少？", "180")]:
            with self.subTest(q=q, a=a):
                self.assertIsNone(scan_fragment(q, a, include_symbols=True))
        angles = [lines for hint, lines in symbol_checks(low).items() if "角度" in hint]
        self.assertEqual(angles, [list(range(1, 10))])
        self.assertFalse(any("角度" in hint for hint in symbol_checks(good)))

        def send(path, text=low, **opts):
            reply = self.client.post(path, data=dict(file=(io.BytesIO(synthetic_pdf([SCAN, SCAN])), "角度.pdf"),
                full_preview="1", page_texts=json.dumps([dict(file=1, page=2, text=text)]), **opts))
            self.assertEqual(reply.status_code, 200, reply.get_json())
            return reply.get_json()

        editor = send("/editor")
        self.assertEqual([n["back"] for n in editor["notes"][:8]], [r[1] for r in suspect])
        expected = {str(i): "unclear_angle" for i in range(8)}
        hint = editor["scan_fragments"]["8"]["reading_hint"]
        self.assertIn("c2 第 1 处（角度", hint)
        self.assertIn("c2 第 2 处（角度", hint)
        self.assertNotIn("c5", hint)
        expected["8"] = {"reading_hint": hint}
        self.assertEqual(editor["scan_fragments"], expected)
        for path in ("/check", "/upload"):
            result = send(path)
            self.assertEqual(result["stats"]["scan_fragments"], expected)
            self.assertNotIn("—32.50", str(result))
            self.assertNotIn("30 O", str(result))
            self.assertEqual(send(path, export_indices="[4]")["stats"]["scan_fragments"], {"4": "unclear_angle"})
            edits = {str(i): dict(front=q, back=answer) for i, (q, _, answer) in enumerate(suspect)}
            edits["8"] = None
            self.assertNotIn("scan_fragments", send(path, edits=json.dumps(edits))["stats"])
            self.assertNotIn("scan_fragments", send(path, good)["stats"])
        self.assertNotIn("scan_fragments", self.client.post("/check", data=dict(text=low)).get_json()["stats"])

    def test_electrical_scan_unit_and_tolerance_doubts_follow_the_selected_answer(self):
        from core.page_checks import scan_cloze_hint, scan_fragment, symbol_checks

        resistance = ["4.7 kQ ±5%", "47 kQ ± 5 ％", "4 ． 7 kQ ± 5 ％", "4.7 kQ ±50/0",
                      "4.7 kQ（千欧）", "R1 = 4.7 kQ，R2 = 10 kΩ", "4.7 kQ 或 4700 Ω", "4.7 kO", "IO kQ"]
        for prompt in ("电阻是多少？", "总电阻？", "阻值？", "Resistance?", "What is the resistance?"):
            for value in resistance:
                self.assertEqual(scan_fragment(prompt, value, include_symbols=True), "unclear_ohm", (prompt, value))
        for question, value in (("电压？", "12 mV ±0.50/0"), ("Resistance?", "4.7 kΩ ±50/0"),
                                ("Current?", "3 mA ±5O/O"), ("电容？", "4.7 μF ±I%")):
            self.assertEqual(scan_fragment(question, value, include_symbols=True), "unclear_tolerance")
        for question, value in (("电阻与热量关系的例子？", "R 加倍时发热量为 2Q"), ("Model?", "4.7 kQ ±50/0"),
                                ("电阻型号？", "4.7 kQ"), ("Resistance?", "HX-30O"), ("电阻？", "4.7"),
                                ("电阻？", "4.7 kΩ ± 5 ％"), ("电阻？", "R1 = 4.7 kΩ，R2 = 10 kΩ"),
                                ("电压？", "12 mV ±0.5%"), ("电压？", "12 mV ±5/10"),
                                ("Current?", "12 mA ±0.1 mA"), ("电压公式？", "3 V ±50/0"),
                                ("Resistance?", "4.7 kΩ ±50.0%"), ("Resistance?", "2Q + kQ")):
            self.assertIsNone(scan_fragment(question, value, include_symbols=True), (question, value))
        for code in ("123-HX-30O", "5A-30O", "R1 = HX-30O", "4.7 kΩ，型号 HX-30O", "HX-3.0O", "HX-120Q"):
            self.assertIsNone(scan_fragment("Resistance?", code, include_symbols=True), code)
            self.assertFalse(any("Ω" in hint for hint in symbol_checks("问：电阻是多少？答：" + code)), code)
        self.assertIsNone(scan_cloze_hint("电压 {{c2::12 mV}} ± {{c5::0.1 mV}}", include_symbols=True))
        doubt = "Q: Resistance? A: 4.7 kQ ±50/0"
        self.assertTrue(any("Ω" in w and "百分号" in w for w in symbol_checks(doubt)))
        lines = [doubt, "问：电压是多少？答：12 mV ±0.50/0", "问：电阻是多少？答：4.7 kΩ ±5%",
                 "电阻 {{c2::4.7}} kQ ±5%，电阻 {{c2::2}} kΩ ±50/0，电阻 {{c5::3}} kΩ"]
        low = "\n".join(lines)

        def send(path, **opts):
            reply = self.client.post(path, data=dict(file=(io.BytesIO(synthetic_pdf([SCAN])), "电阻.pdf"),
                full_preview="1", page_texts=json.dumps([dict(file=1, page=1, text=low)]), **opts))
            self.assertEqual(reply.status_code, 200, reply.get_json())
            return reply.get_json()

        editor = send("/editor")
        self.assertEqual(editor["notes"][0]["back"], "4.7 kQ ±50/0")
        expected = {"0": "unclear_ohm", "1": "unclear_tolerance"}
        hint = editor["scan_fragments"]["3"]["reading_hint"]
        self.assertIn("c2 第 1 处（电阻", hint)
        self.assertIn("c2 第 2 处（容差", hint)
        self.assertNotIn("c5", hint)
        expected["3"] = {"reading_hint": hint}
        for path in ("/check", "/upload"):
            result = send(path)
            self.assertEqual(result["stats"]["scan_fragments"], expected)
            self.assertNotIn("4.7 kQ", str(result))
            self.assertNotIn("0.50/0", str(result))
            self.assertEqual(send(path, export_indices="[1]")["stats"]["scan_fragments"], {"1": "unclear_tolerance"})
            edits = {"0": dict(front="Resistance?", back="4.7 kΩ ±5%"), "1": None, "3": None}
            self.assertNotIn("scan_fragments", send(path, edits=json.dumps(edits))["stats"])
        self.assertNotIn("scan_fragments", self.client.post("/check", data=dict(text=low)).get_json()["stats"])

    def test_first_import_scan_fragment_counts_follow_edits_selection_and_retained_old_notes(self):
        low = "Q: Model? A: 28 rn3\nQ: Charge? A: 1.6 x C\nQ: Volume? A: 28 rn3\nQ: Area? A: 20 m²"
        expected = {"1": "missing_factor", "2": "unclear_unit"}

        def submit(route, prior=None, **more):
            form = dict(file=(io.BytesIO(synthetic_pdf([SCAN])), "本次.pdf"), full_preview="1",
                        page_texts=json.dumps([dict(file=1, page=1, text=low)]), **more)
            if prior:
                form["previous_pdf"] = (io.BytesIO(prior.read_bytes()), prior.name)
            response = self.client.post(route, data=form)
            self.assertEqual(response.status_code, 200, response.get_json())
            return response.get_json()

        editor = submit("/editor")
        self.assertEqual(editor["scan_fragments"], expected)
        self.assertNotIn("previous_answers", editor)
        plain = self.client.post("/editor", data=dict(text=low)).get_json()
        self.assertNotIn("scan_fragments", plain)
        for route in ("/check", "/upload"):
            data = submit(route)
            self.assertEqual(data["stats"]["scan_fragments"], expected)
            self.assertNotIn("1.6 x C", str(data))
            self.assertNotIn("28 rn3", str(data))
            self.assertNotIn("scan_fragments", submit(route, export_indices="[0,3]")["stats"])
            excluded = submit(route, edits=json.dumps({"0": None, "1": None}))
            self.assertEqual(excluded["stats"]["scan_fragments"], {"2": "unclear_unit"})
            edits = {"1": dict(front="Charge?", back="1.6 × 10⁻¹⁹ C"), "2": None}
            self.assertNotIn("scan_fragments", submit(route, edits=json.dumps(edits))["stats"])
        output = self.root / "output"
        same = output / data["files"]["apkg"]
        self.assertNotIn("scan_fragments", submit("/check", same)["stats"])
        partial = self.client.post("/upload", data=dict(text="Q: Charge? A: 1.6 × 10⁻¹⁹ C")).get_json()
        old = output / partial["files"]["apkg"]
        mixed = submit("/check", old)["stats"]
        self.assertEqual(mixed["material_checks"], {"1": "missing_factor"})
        self.assertEqual(mixed["scan_fragments"], {"2": "unclear_unit"})
        revised = submit("/check", old, update_answers="true")["stats"]
        self.assertEqual(revised["review_revisions"], 1)
        self.assertEqual(revised["scan_fragments"], {"2": "unclear_unit"})

    def test_scan_fragments_locate_each_cloze_by_number_and_occurrence_without_revealing_answers(self):
        from core.package_index import recover_reference
        from core.page_checks import symbol_checks

        low = ("型号 {{c2::28 rn3}}，电荷量为 {{c2::1.6 x}} C，体积为 {{c7::28 rn3}}。\n"
               "Area: {{c3::13 crn²::单位}}.\nVolume {{c5::28}} rn3.\n"
               "样品编号 {{c2::28 rn3}}。\n型号 {{c1::X3::1.6 x C}}。\nCharge {{c8::1.6 × 10⁻¹⁹ C}}.\n"
               "体积为 {{c4::28 m}}³。\n公式 {{c1::1.6 x C}}。\nModel volume: {{c5::28 rn3}}.")
        prior = (low.replace("1.6 x}} C", "1.6 × 10⁻¹⁹}} C").replace("c7::28 rn3", "c7::28 m³")
                 .replace("13 crn²", "13 cm²").replace("c5::28}}", "c5::27}}"))

        def submit(route, text, previous=None, **opts):
            form = dict(file=(io.BytesIO(synthetic_pdf([SCAN])), "讲义.pdf"), full_preview="1",
                        page_texts=json.dumps([dict(file=1, page=1, text=text)]), **opts)
            if previous:
                form["previous_pdf"] = (io.BytesIO(previous.read_bytes()), previous.name)
            response = self.client.post(route, data=form)
            self.assertEqual(response.status_code, 200, response.get_json())
            return response.get_json()

        self.assertEqual(set().union(*symbol_checks(low).values()), {1, 2, 3})
        hints = submit("/editor", low)["scan_fragments"]
        self.assertEqual(set(hints), {"0", "1", "2"})
        first = hints["0"]["reading_hint"]
        self.assertIn("c2 第 2 处（乘号", first)
        self.assertIn("c7 第 1 处（单位", first)
        self.assertNotIn("c2 第 1 处", first)
        self.assertIn("c3 第 1 处（单位", hints["1"]["reading_hint"])
        self.assertIn("c5 第 1 处（单位", hints["2"]["reading_hint"])
        self.assertNotIn("scan_fragments", self.client.post("/editor", data=dict(text=low)).get_json())
        for route in ("/check", "/upload"):
            data = submit(route, low)
            self.assertEqual(data["stats"]["scan_fragments"], hints)
            self.assertEqual(data["stats"]["notes_generated"], 9)
            self.assertEqual(data["stats"]["cards_generated"], 10)
            for value in ("28 rn3", "1.6 x", "13 crn²", "10⁻¹⁹"):
                self.assertNotIn(value, str(data))
            selected = submit(route, low, export_indices="[1,4]")
            self.assertEqual(selected["stats"]["scan_fragments"], {"1": hints["1"]})

        with patch("core.anki_exporter.time", return_value=1757000000):
            files = submit("/upload", prior, save_original="true")["files"]
        pkg, proof = (self.root / "output" / files[f] for f in ("apkg", "original"))
        ref = self.root / "old.ankiref"
        ref.write_bytes(recover_reference([pkg], compact=True)[0])
        for previous in (pkg, ref):
            self.assertEqual(submit("/check", low, previous)["stats"]["scan_fragments"], hints)
            self.assertNotIn("scan_fragments", submit("/check", prior, previous)["stats"])
            for verify in (False, True):
                def revise(route):
                    opts = dict(update_cloze_answers="true")
                    if verify:
                        opts["previous_original"] = (io.BytesIO(proof.read_bytes()), proof.name)
                    return submit(route, low, previous, **opts)

                answers = revise("/editor")["previous_answers"]
                self.assertEqual(answers["0"]["reading_hint"], first)
                for route in ("/check", "/upload"):
                    data = revise(route)
                    stats = data["stats"]
                    self.assertEqual(stats["previous_matches"], 9)
                    self.assertEqual(stats["review_revisions"], 3)
                    self.assertNotIn("scan_fragments", stats)
                    for value in ("28 rn3", "1.6 x", "13 crn²", "10⁻¹⁹"):
                        self.assertNotIn(value, str(data))
                for i in range(3):
                    self.assertEqual(data["preview"][i]["reading_hint"], hints[str(i)]["reading_hint"])

    def test_isolated_model_without_an_answer_label_is_located_for_manual_review_only(self):
        def check(text):
            return self.client.post("/pdf/check-text", data={"text": text}).get_json()

        zh = "问：型号是什么？\n\nK × 一 200"
        en = "Q: Model number?\n\nHXT-210"
        for text in (zh, en, zh.replace("K × 一 200", "HT 一 301"), zh.replace("K × 一 200", "DX-015")):
            d = check(text)
            self.assertEqual(d["fragment_ranges"], {"1": 3})
            self.assertIn("没有答标", str(d["symbols"]))
            self.assertNotIn("model_marks", d)
            self.assertNotIn(text.splitlines()[-1], str(d))
            self.assertEqual((d["notes"], d["cards"]), (0, 0))
        checks = self.client.post("/pdf/check-texts", data={"text": [zh, en]}).get_json()["checks"]
        self.assertEqual([d["fragment_ranges"] for d in checks], [{"1": 3}, {"1": 3}])
        mixed = check(zh + "\n\nQ: Model?\n\n· HX-300")
        self.assertEqual(mixed["model_marks"], [5])
        self.assertEqual(mixed["fragment_ranges"], {"1": 3})
        for invalid in ("问：左栏？\n\n" + zh, zh + "\n答：KX-200", en + "\n\nB. VX-301",
                        "问：甲？\n问：乙？\n答：一\n答：二\n" + zh, zh.replace("型号", "序号"),
                        en.replace("Model", "ModeI"), en.replace("\n\n", "\n\t\n"), zh.replace("\n\n", "\f\n"),
                        zh.replace("\n\n", "\n\n\n"), zh.replace("\n\n", "\n")):
            self.assertNotIn("没有答标", str(check(invalid)))
        for other in ("A × 12", "A. HX-300", "4.7 kQ", "M8×30", "A-123", "RX 7800 XT", "HT.301",
                      "10 < -200", "1.6 x C", "100-200", "12 mV", "KX-", "1.234", "12：30", "HX-300: HT-210"):
            result = check("问：型号是什么？\n\n" + other)
            self.assertNotIn("没有答标", str(result), other)
            self.assertNotIn("model_marks", result)

    def test_model_repair_needs_a_residual_label_and_preserves_internal_type_and_decimal_marks(self):
        from core.page_checks import scan_fragment, symbol_checks

        def check(text):
            return self.client.post("/pdf/check-text", data={"text": text}).get_json()

        for value in ("Z 型 300", "T型1200", "M.2 2280", "M．2 22110", "DX-OI 5", "XZ-lO 8"):
            for prompt, separator in (("问：型号是什么？", "： "), ("Q: Model?", "· ")):
                with self.subTest(value=value, prompt=prompt):
                    raw = prompt + "\n\n" + separator + value
                    d = check(raw)
                    self.assertEqual(d["model_marks"], [1])
                    self.assertNotIn(value, str(d))
                    self.assertEqual((d["notes"], d["cards"]), (0, 0))
                    for other in (raw + "\nB. 选项", raw + "\n答：另一种", prompt + "\n\n" + value,
                                  raw.replace(prompt, "问：长度？")):
                        self.assertNotIn("model_marks", check(other), other)
        for value in ("A.2 2280", "A. Z 型 300", "M.2 22", "3.2 2200", "M.2 2280 mm", "Z 型 300 V",
                      "M.2 2280 / M.2 2230", "Z 型 -300", "Z 型 100.5", "M.2-2280"):
            self.assertNotIn("model_marks", check("问：型号是什么？\n\n· " + value), value)
        self.assertEqual(scan_fragment("Model?", "DX-OI 5"), "broken_model")
        self.assertIn("型号", str(symbol_checks("问：型号是什么？\n答： DX-OI 5")))
        self.assertNotIn("DX-OI 5", str(symbol_checks("问：型号是什么？\n答： DX-OI 5")))
        for value in ("DX-OI5", "DX-015", "DX-IO 15", "DX-II 5", "M.2 2280", "Z 型 300"):
            self.assertIsNone(scan_fragment("Model?", value), value)
        self.assertIsNone(scan_fragment("电压？", "DX-OI 5"))

    def test_missing_model_label_after_a_gap_requires_an_explicit_prompt_and_an_isolated_code(self):
        def check(value, **opts):
            return self.client.post("/pdf/check-text", data=dict(text=value, **opts)).get_json()

        zh = "问：型号是什么？\n\n： H × ． 300"
        en = "Q: Model?\n\n· HX-30O"
        text = zh + "\n\n" + en
        report = check(text)
        self.assertEqual(report["model_marks"], [1, 5])
        self.assertEqual(report["fragment_ranges"], {"1": 3})
        self.assertEqual((report["notes"], report["cards"]), (0, 0))
        self.assertNotIn("300", str(report))
        self.assertNotIn("30O", str(report))
        result = self.client.post("/pdf/check-texts", data={"text": [zh, en]}).get_json()["checks"]
        self.assertEqual([r["model_marks"] for r in result], [[1], [1]])
        self.assertEqual(check("问：产品型号？\n　\n． A × 一 310")["model_marks"], [1])
        self.assertEqual(check("Question: What is the model number?\n\n: T14s")["model_marks"], [1])

        for invalid in ("问：左栏？\n\n" + zh, zh + "\n答：HX-300", zh + "\n\nB. HX-301", en + "\n\n· VX-125",
                        "问：甲？\n问：乙？\n答：一\n答：二\n" + zh, "A. 选项\n" + zh,
                        zh.replace("\n\n", "\f\n"), en.replace("\n\n", "\n\t\n"), en.replace("\n\n", "\n"),
                        en.replace("\n\n", "\n\n\n"), en.replace("Model?", "ModeI?"), zh.replace("型号", "序号"),
                        zh.replace("： H", "H"), en.replace("· ", "A. "), en.replace("· ", "A: "),
                        en.replace("· ", "· A. "), en.replace("HX-30O", "A ． 12"), en.replace("HX-30O", "AC"),
                        en.replace("HX-30O", "1.6 × 10"), "Q: Left\n\n" + en, en.replace("HX-30O", "0<-200"),
                        en.replace("HX-30O", "12 mV"), en.replace("HX-30O", "HX_{{c2::300}}"),
                        en.replace("HX-30O", "HX-30O: HX-300"), en.replace("HX-30O", "H" * 65 + "300")):
            self.assertNotIn("model_marks", check(invalid), invalid)

    def test_scan_model_fragments_require_a_short_code_and_a_direct_question(self):
        from core.page_checks import scan_fragment, symbol_checks

        damaged = ("H × ． 300", "HX 刁 00", "H × 刁 00", "× T 一 075", "D × 一 01 5", "0<-200",
                   "HT ． 710", "VX 一 125", "× 100v", "H ． 24A", "KO 卜 381", "10<-200")
        for value in damaged:
            self.assertEqual(scan_fragment("型号是什么？", value), "broken_model")
            self.assertEqual(scan_fragment("Model number?", value), "broken_model")
            self.assertIsNone(scan_fragment("模型的面积是多少？", value))
            self.assertIsNone(scan_fragment("What is the model output?", value))
            self.assertTrue(symbol_checks("Q: Model? A: " + value))
        for code in ("Z 型 300", "HX-30O", "HX-300", "X100V", "T14s", "RX 7800 XT", "DM–501",
                     "M.2 2280", "HT.301", "M8×30", "4 × 100", "10 < -200", "A × B", "H.264", "华夏一号"):
            self.assertIsNone(scan_fragment("Model?", code, include_symbols=True), code)
            self.assertFalse(symbol_checks("问：型号是什么？答：" + code), code)

        def check(text):
            return self.client.post("/pdf/check-text", data=dict(text=text)).get_json()

        for label in ("答：", "：", "．", "·"):
            data = check("问：型号是什么？\n\n" + label + " V × 一 125")
            self.assertEqual((data["notes"], data["fragment_ranges"]), (0, {"1": 3}))
            self.assertIn("型号", str(data["symbols"]))
            self.assertNotIn("125", str(data))
        for text in ("问：型号？\n\n： HX-300", "问：型号？\n\n： VX 一 125\nB. 其他",
                     "问：型号？\n\n： VX 一 125\n答案：A", "问：型号？\n\n\n： VX 一 125",
                     "Q: Model?\n\n· X100V", "Q: Volume?\n\n： 28 rn3"):
            self.assertNotIn("fragment_ranges", check(text), text)

    def test_scanned_model_review_keeps_answers_private_and_only_marks_included_broken_codes(self):
        old = "问：型号是什么？答：HX-30O\nQ: Model? A: KX-200\n型号 {{c2::VX-125}}，型号 {{c2::HX-300}}"
        raw = "问：型号是什么？答：H × ． 300\nQ: Model? A: 0<-200\n型号 {{c2::VX 一 125}}，型号 {{c2::HX 刁 00}}"

        def send(path, text, prior=None, **opts):
            pages = json.dumps([dict(file=1, page=1, text=text)])
            if prior:
                opts.update(previous_pdf=(io.BytesIO(prior), "型号.apkg"), update_answers="true",
                            update_cloze_answers="true")
                if path != "/editor":
                    opts["changes_only"] = "true"
            result = self.client.post(path, data=dict(file=(io.BytesIO(synthetic_pdf([SCAN])), "型号.pdf"),
                                      full_preview="1", page_texts=pages, **opts))
            self.assertEqual(result.status_code, 200, result.get_json())
            return result.get_json()

        self.assertNotIn("scan_fragments", self.client.post("/editor", data=dict(text=raw)).get_json())
        editor = send("/editor", raw)
        self.assertEqual([note["back"] for note in editor["notes"][:2]], ["H × ． 300", "0<-200"])
        fragments = editor["scan_fragments"]
        self.assertEqual([fragments[str(i)] for i in (0, 1)], ["broken_model"] * 2)
        for occurrence in (1, 2):
            self.assertIn(f"c2 第 {occurrence} 处（型号", fragments["2"]["reading_hint"])
        good = send("/upload", old)
        self.assertNotIn("scan_fragments", good["stats"])
        package = (self.root / "output" / good["files"]["apkg"]).read_bytes()
        revised = send("/editor", raw, package)["previous_answers"]
        self.assertEqual(set(revised), {"0", "1", "2"})
        for row in revised.values():
            self.assertTrue(row["review_revision"])
            self.assertIn("型号", row["reading_hint"])
        for path in ("/check", "/upload"):
            data = send(path, raw)
            self.assertEqual(data["stats"]["scan_fragments"], fragments)
            edits = {"0": dict(front="型号是什么？", back="HX-30O"), "1": None}
            fixed = send(path, raw, edits=json.dumps(edits))
            self.assertEqual(fixed["stats"]["scan_fragments"], {"2": fragments["2"]})
            update = send(path, raw, package)
            self.assertEqual(update["stats"]["matched_changes"], 3)
            for value in ("H × ． 300", "0<-200", "HX 刁 00", "VX 一 125", "HX-30O"):
                self.assertNotIn(value, str([data, fixed, update]))

    def test_scanned_model_letters_need_full_old_code_and_never_choose_a_previous_card(self):
        from core.package_index import PackageIndex, recover_reference

        pairs = [("Model?", "10A", "1 OA"), ("型号？", "XI-01", "XI-O1"),
                 ("设备型号？", "1 OA", "10A"), ("Model number?", "IOA", "10A"),
                 ("产品型号？", "X-10A", "X-10B"), ("Model volume?", "10A", "1 OA"),
                 ("类型？", "IOA", "10A"), ("型号是什么？", "11V", "12V")]
        old, new = ("\n".join(f"Q: {q} A: {v[i]}" for q, *v in pairs) for i in (0, 1))

        def check(path, text, prior=None, **options):
            data = dict(file=(io.BytesIO(synthetic_pdf([SCAN])), "型号.pdf"), full_preview="1",
                        page_texts=json.dumps([dict(file=1, page=1, text=text)]), **options)
            if prior:
                data["previous_pdf"] = (io.BytesIO(prior.read_bytes()), prior.name)
            if source := options.get("previous_original"):
                data["previous_original"] = (io.BytesIO(source.read_bytes()), source.name)
            response = self.client.post(path, data=data)
            self.assertEqual(response.status_code, 200, response.get_json())
            return response.get_json()

        output = self.root / "output"
        original = check("/upload", old, save_original="true")
        package, proof = (output / original["files"][key] for key in ("apkg", "original"))
        ref = self.root / "累计.ankiref"
        ref.write_bytes(recover_reference([package], compact=True)[0])
        self.assertNotIn("scan_fragments", check("/check", new)["stats"])
        for prior in (package, ref):
            expected = {str(i): "model_code" for i in range(4)}
            result = check("/check", new, prior)["stats"]
            self.assertEqual(result["material_checks"], expected)
            self.assertNotIn("10A", result["material_warning"])
            self.assertEqual(result["previous_matches"], 0)
            for title in ("ModeI?", "Mode1?"):
                for code in ("10A", "1 OA"):
                    added = check("/upload", f"Q: {title} A: {code}", prior, update_answers="true")
                    self.assertEqual(added["stats"]["material_checks"], {"0": "model_code"})
                    self.assertEqual(added["stats"]["previous_matches"], 0)
                    self.assertTrue(PackageIndex(output / added["files"]["apkg"]).guids.isdisjoint(
                        PackageIndex(package).guids))
            for value in ("10B", "1 OA-2", "110A", "10 mA", "V = 10A", "X-10A", "10a"):
                other = check("/check", f"Q: ModeI? A: {value}", prior)["stats"]
                self.assertNotIn("material_checks", other, value)
            for verified in (False, True):
                opts = {"update_answers": "true"}
                if verified:
                    opts["previous_original"] = proof
                revised = check("/upload", new, prior, **opts)
                stats = revised["stats"]
                self.assertEqual(stats["previous_matches"], len(pairs))
                self.assertEqual(stats["review_revisions"], 4)
                self.assertEqual(stats["model_revisions"], 4)
                self.assertNotIn("material_checks", stats)
                self.assertEqual([c["index"] for c in revised["preview"] if c.get("model_revision")], [0, 1, 2, 3])
                self.assertIn("型号", revised["preview"][0]["reading_hint"])
                self.assertNotIn("1 OA", str(revised["preview"]))
                same = check("/check", old, prior, **opts)["stats"]
                self.assertNotIn("review_revisions", same)

        pdf, draft = self.root / "型号.pdf", self.root / "本页.txt"
        pdf.write_bytes(synthetic_pdf([SCAN]))
        draft.write_text(new, encoding="utf8")
        log = io.StringIO()
        args = ["anki_gen.py", str(pdf), "--page-text", "1", "1", str(draft), "--previous-file", str(ref),
                "--update-answers", "--changes-only", "--limit", "2", "--check"]
        with patch.object(sys, "argv", args), redirect_stdout(log):
            self.assertEqual(main(), 0, log.getvalue())
        self.assertIn("2 条需核对型号", log.getvalue())
        self.assertNotIn("1 OA", log.getvalue())

    def test_model_code_checks_keep_spacing_and_bound_the_number_of_alternatives(self):
        from core.page_checks import scan_model_codes

        for left, right in (("10 A", "1O A"), ("X-IO A", "X-10 A"), ("1 OA", "10A")):
            self.assertIn(left, set(scan_model_codes(right)))
            self.assertIn(right, set(scan_model_codes(left)))
        for code in ("1" * 21, "10A?", "A-12.3", "10A/5", "型号 1 OA", "I"):
            self.assertFalse(list(scan_model_codes(code)), code)
        candidates = list(scan_model_codes("1" * 20))
        self.assertLessEqual(len(candidates), 124)
        self.assertEqual(len(candidates), len(set(candidates)))

    def test_prefix_loss_needs_matching_quantity_number_and_full_prior_reading(self):
        from core.package_index import recover_reference
        from core.page_checks import symbol_checks

        pairs = [
            ("Current?", "10 mA", "10 A"), ("输出电压？", "−3.3 mV", "-3.3V"),
            ("Capacitance?", "10 μF", "10 F"), ("功率是多少？", "3 kW", "3 W"),
            ("Frequency?", "10 kHz", "10 Hz"), ("电阻R1？", "10 MΩ", "10 Ω"),
            ("电流？", "2 A", "2 µA"), ("Voltage?", "1.2 mV ±0.1 mV", "1.2V±0.1V"),
            ("电容？", "22 µF ±5%", "22 F ± 5 %"),
            ("Model?", "10mA", "10A"), ("电流表型号？", "10 mA", "10 A"),
            ("Current code?", "2 A", "2 mA"), ("电阻？", "2 mV", "2 V"),
            ("Voltage formula?", "2 mV", "2 V"), ("Input current?", "10 mA", "11 A"),
            ("Output current?", "−10 mA", "10 A"), ("Input power?", "3.0 kW", "3 W"),
            ("电压？", "1.2 mV ±0.1 mV", "1.2V±0.2V"),
            ("输入电压？", "1.2 mV ±0.1 μV", "1.2V±0.1V"),
            ("Current speed?", "10 mA", "10 A"), ("Part current?", "20 mA", "20 A"),
        ]
        blanks = [
            ("电流 {{c2::10 mA}}，电压 {{c5::3.3V}}", "电流 {{c2::10 A}}，电压 {{c5::3.3V}}"),
            ("频率 {{c5::5 kHz}} 与 {{c5::5 kHz}}", "频率 {{c5::5 Hz}} 与 {{c5::5 Hz}}"),
            ("系列 {{c1::AB}}，型号 {{c2::10mA}}", "系列 {{c1::AB}}，型号 {{c2::10A}}"),
        ]
        old, new = ("\n".join([f"Q: {row[0]} A: {row[v+1]}" for row in pairs] + [row[v] for row in blanks])
                    for v in (0, 1))
        self.assertFalse(symbol_checks(new))

        def send(route, text, previous=None, **opts):
            form = dict(file=(io.BytesIO(synthetic_pdf([SCAN])), "电路.pdf"), full_preview="1",
                        page_texts=json.dumps([dict(file=1, page=1, text=text)]), **opts)
            if previous:
                form["previous_pdf"] = (io.BytesIO(previous.read_bytes()), previous.name)
            res = self.client.post(route, data=form)
            self.assertEqual(res.status_code, 200, res.get_json())
            return res.get_json()

        with patch("core.anki_exporter.time", return_value=1757000000):
            files = send("/upload", old, save_original="true")["files"]
        pkg, proof = (self.root / "output" / files[key] for key in ("apkg", "original"))
        ref = self.root / "重建.ankiref"
        ref.write_bytes(recover_reference([pkg], compact=True)[0])
        self.assertNotIn("scan_fragments", send("/check", new)["stats"])
        for previous in (pkg, ref):
            initial = send("/check", new, previous)["stats"]
            self.assertEqual(initial["previous_matches"], 0)
            self.assertEqual(initial["material_checks"], {str(i): "reading_change" for i in range(9)})
            for verify in (False, True):
                def revise(route, **opts):
                    if verify:
                        opts["previous_original"] = (io.BytesIO(proof.read_bytes()), proof.name)
                    return send(route, new, previous, update_answers="true", update_cloze_answers="true", **opts)

                expected = list(range(9)) + [len(pairs), len(pairs) + 1]
                for route in ("/check", "/upload"):
                    result = revise(route)
                    stats = result["stats"]
                    self.assertEqual(stats["previous_matches"], len(pairs) + len(blanks))
                    self.assertEqual(stats["review_revisions"], len(expected))
                    self.assertEqual(stats["reading_revisions"], len(expected))
                    self.assertNotIn("10 mA", str(result))
                    self.assertNotIn("10 A", str(result))
                self.assertEqual([n["index"] for n in result["preview"] if n.get("review_revision")], expected)
                if verify:
                    self.assertIn("c2 第 1 处", result["preview"][len(pairs)]["reading_hint"])
                selected = revise("/check", export_indices="[0,9,10,11,12]")["stats"]
                self.assertEqual(selected["review_revisions"], 1)

    def test_cloze_fragment_does_not_hide_verified_sign_or_missing_tolerance(self):
        before = "电压 {{c3::3.3 V ±1%}}，电荷 {{c2::1.6 × 10⁻¹⁹ C}}，电流 {{c8::−10 mA}}"
        after = "电压 {{c3::3.3 V}}，电荷 {{c2::1.6 x C}}，电流 {{c8::10 mA}}"
        result = self.upload([SCAN], previous_pdf=(io.BytesIO(before.encode()), "旧.txt"),
                             page_texts=json.dumps([dict(file=1, page=1, text=after)]),
                             update_cloze_answers="true", full_preview="1").get_json()
        self.assertEqual(result["stats"]["review_required"], 1)
        self.assertEqual(result["preview"][0]["tolerance_position"], "c3 第 1 处")
        self.assertIn("c8 第 1 处（正负号", result["preview"][0]["reading_hint"])
        self.assertIn("c2 第 1 处（乘号", result["preview"][0]["reading_hint"])

    def test_scan_fragments_locate_unmatched_and_revised_answers_without_guessing_a_value(self):
        from core.package_index import PackageIndex, recover_reference

        old = "Q: Charge? A: 1.6 × 10⁻¹⁹ C\nQ: Volume? A: 28 m³\n问：面积是多少？答：13 cm²"
        low = "Q: Charge? A: 1.6 x C\nQ: Volume? A: 28 rn3\n问：面积是多少？答：13 crn²"
        expected = {"0": "missing_factor", "1": "unclear_unit", "2": "unclear_unit"}

        def pages(text):
            return json.dumps([dict(file=1, page=1, text=text)])

        output = self.root / "output"
        with patch("core.anki_exporter.time", return_value=1757000000):
            files = self.upload([SCAN], page_texts=pages(old), save_original="true").get_json()["files"]
        pkg = output / files["apkg"]
        proof = output / files["original"]
        ref = self.root / "旧.ankiref"
        ref.write_bytes(recover_reference([pkg], compact=True)[0])
        for prior in (pkg, ref):
            def submit(path, source=low, **opts):
                form = dict(file=(io.BytesIO(synthetic_pdf([SCAN])), "讲义.pdf"), page_texts=pages(source),
                            previous_pdf=(io.BytesIO(prior.read_bytes()), prior.name), full_preview="1", **opts)
                response = self.client.post(path, data=form)
                self.assertEqual(response.status_code, 200, response.get_json())
                return response.get_json()

            editor = submit("/editor")
            self.assertEqual(editor["transcript_checks"], expected)
            self.assertEqual([n["back"] for n in editor["notes"]], ["1.6 x C", "28 rn3", "13 crn²"])
            for route in ("/check", "/upload"):
                result = submit(route)
                self.assertEqual(result["stats"]["material_checks"], expected)
                self.assertEqual(result["stats"]["previous_matches"], 0)
                self.assertIn("乘号与单位之间", result["stats"]["material_warning"])
                self.assertNotIn("旧答带指数", result["stats"]["material_warning"])
                for answer in ("1.6", "10⁻¹⁹", "28 rn3", "28 m³", "13 cm²"):
                    self.assertNotIn(answer, str(result))
            self.assertTrue(PackageIndex(output / result["files"]["apkg"]).guids.isdisjoint(PackageIndex(pkg).guids))
            self.assertNotIn("material_checks", submit("/check", old)["stats"])
            fixed = json.dumps({"0": dict(front="Charge?", back="1.6 × 10⁻¹⁹ C"), "1": None, "2": None})
            corrected = submit("/upload", edits=fixed)
            self.assertEqual(corrected["stats"]["previous_matches"], 1)
            self.assertNotIn("material_checks", corrected["stats"])
            for with_proof in (False, True):
                options = dict(update_answers="true")
                if with_proof:
                    options["previous_original"] = (io.BytesIO(proof.read_bytes()), proof.name)
                revised = submit("/upload", **options)
                self.assertEqual(revised["stats"]["review_required"], 3)
                self.assertNotIn("material_checks", revised["stats"])
                self.assertNotIn("power_revisions", revised["stats"])
                self.assertIn("乘号与单位之间", revised["preview"][0]["reading_hint"])
                self.assertIn("上标", revised["preview"][1]["reading_hint"])
                self.assertNotIn("10⁻¹⁹", str(revised))
                self.assertEqual(PackageIndex(output / revised["files"]["apkg"]).guids, PackageIndex(pkg).guids)

    def test_missing_exponent_before_distance_speed_and_field_units_needs_matching_quantity(self):
        from core.package_index import recover_reference

        raw = ("Q: Length? A: 1.6 x 10^- m\nQ: Distance? A: 2.4 × 10⁻ km\nQ: Wavelength? A: 2.1 × 10 一 nm\n"
               "Q: Speed? A: 3.0 × 10^+ m/s\nQ: Electric field? A: 5.0 × 10⁻ V/m\n"
               "Q: Field strength? A: 2.0 x 10^− V / m\n问：长度？答：3 ． 2 × 10 一 cm\n问：速度？答：1.2x10⁻ m / s\n"
               "问：波长？答：1.2 × 10⁻ μm\n问：场强？答：4.7 x 10^- V/m\n问：电场强度？答：4.7 x 10⁻ V/m\n"
               "波长为 {{c2::3.6 × 10⁻}} nm，速度为 {{c5::4.0 x 10^−}} m/s。\n场强为 {{c3::5.0 × 10⁻}} V / m。")
        good = (raw.replace("10⁻", "10⁻³").replace("10^-", "10^-3").replace("10^−", "10^−3")
                .replace("10^+", "10^+3").replace("10 一", "10⁻³").replace("3 ． 2", "3.2"))
        controls = ("Q: Model? A: 2.5 x 10^- m\nQ: Current? A: 1.4 x 10^- V/m\nQ: Speed? A: 1.4 x 10^- km\n"
                    "Q: Wavelength? A: 1.4 x 10^- m/s\nQ: Field strength? A: 5.0 x 10 V/m\n"
                    "Q: Length? A: 2.0 x 10 - m\nQ: Expression? A: 2.4 x 10^- m\n"
                    "问：波长单位？答：2.4 x 10^- cm\n问：电场公式？答：5.0 x 10^- V/m\n问：长度？答：1.2×10 -m\n"
                    "问：场强单位？答：4.7 x 10^- V/m\nQ: Model of electric field? A: 5.0 × 10⁻ V/m\n"
                    "Q: Speed? A: 2 × 10^−5 m / s\nQ: Length? A: 9.1 x 10^2 mm\n问：场强？答：3 × 10⁻ V/mm")

        def send(source, prior=None, route="/upload", **fields):
            if prior:
                fields["previous_pdf"] = (io.BytesIO(prior.read_bytes()), prior.name)
            response = self.client.post(route, data=dict(file=(io.BytesIO(synthetic_pdf([SCAN])), "练习.pdf"),
                                        full_preview="1", page_texts=json.dumps([dict(file=1, page=1, text=source)]),
                                        **fields))
            self.assertEqual(response.status_code, 200, response.get_json().get("error"))
            return response.get_json()

        page = self.client.post("/pdf/check-text", data=dict(text=raw)).get_json()
        self.assertEqual({i for reason, rows in page["symbols"].items() if "指数符号" in reason for i in rows},
                         set(range(1, 14)))
        direct = ("Q: What is the electric field? A: 5.0 × 10⁻ V/m\nQ: Electric field strength? A: 5.0 × 10⁻ V / m\n"
                  "问：场强是多少？答：4.7 x 10^- V/m\n问：电场强度约为多少？答：4.7 x 10^- V/m")
        self.assertEqual(send(direct)["stats"]["scan_fragments"], {str(i): "missing_exponent" for i in range(4)})
        for safe in (good, controls):
            self.assertNotIn("scan_fragments", send(safe)["stats"])
            symbols = self.client.post("/pdf/check-text", data=dict(text=safe)).get_json().get("symbols", {})
            self.assertFalse(any("指数符号" in reason for reason in symbols))
        result = send(raw)
        fragments = result["stats"]["scan_fragments"]
        self.assertEqual(len(fragments), 13)
        self.assertTrue(all(fragments[str(i)] == "missing_exponent" for i in range(11)))
        for number in (2, 5):
            self.assertIn(f"c{number} 第 1 处", fragments["11"]["reading_hint"])
        self.assertIn("c3 第 1 处", fragments["12"]["reading_hint"])
        self.assertNotIn("3.6 × 10", str(result))
        self.assertNotIn("scan_fragments", self.client.post("/upload", data=dict(text=raw)).get_json()["stats"])
        previous = send(good, save_original="true")["files"]
        folder = self.root / "output"
        pack, original = folder / previous["apkg"], folder / previous["original"]
        ref = self.root / "重建.ankiref"
        ref.write_bytes(recover_reference([pack], compact=True)[0])
        for prior in (pack, ref):
            for route in ("/check", "/upload"):
                options = {} if prior == pack else {"previous_original": (io.BytesIO(original.read_bytes()), original.name)}
                data = send(raw, prior, route, update_answers="true", update_cloze_answers="true",
                            changes_only="true", **options)
                stats = data["stats"]
                self.assertEqual((stats["matched_changes"], stats["review_revisions"], stats["review_required"]),
                                 (13, 13, 13))
                self.assertNotIn("5.0 × 10", str(data))

    def test_incomplete_powers_with_misread_tens_are_reviewed_before_incremental_import(self):
        from core.package_index import recover_reference

        old = ("Q: Charge? A: 1.6 × 10⁻¹⁹ C\n问：频率？答：2.4 × 10⁻³ Hz\nQ: Field strength? A: 5.0 × 10⁻³ V/m\n"
               "问：波长？答：6.2 × 10⁻⁵ m\nQ: Mass? A: 2.0 × 10⁻³ kg\n问：速度？答：3.0 × 10⁸ m/s\n"
               "电荷量为 {{c2::1.6 × 10⁻¹⁹}} C，频率为 {{c2::2.4 × 10⁻³}} Hz，场强为 {{c7::5.0 × 10⁻³}} V/m。")
        raw = ("Q: Charge? A: 1.6 X 10 ⁻ C\n问：频率？答：2.4 x I0^- Hz\nQ: Field strength? A: 5.0 X 10^- V / m\n"
               "问：波长？答：6.2 × 1O ⁻ m\nQ: Mass? A: 2.0 * 10^- kg\n问：速度？答：３．０ × ＩＯ⁺ m/s\n"
               "电荷量为 {{c2::1.6 X 10⁻}} C，频率为 {{c2::2.4 x I0^-}} Hz，场强为 {{c7::5.0 × IO^-}} V/m。")
        safe = ("Q: Charge? A: 1.6 X 10⁻¹⁹ C\nQ: Frequency? A: 2.0 * 10^-3 Hz\n问：速度？答：3.0 X 10^8 m/s\n"
                "Q: Charge? A: 1.7 x IO + C\n问：电荷量？答：1.7 x IO+C\n问：长度？答：2.0 X 10 - m\nQ: Model? A: 1.6 X 10⁻ C\n"
                "Q: Charge? A: 1.6 X 10\nQ: Mass? A: 1.2 x IO^- Hz\n问：场强公式？答：2.1 × IO^- V/m")

        def send(text, path="/check", **opts):
            pages = json.dumps([dict(file=1, page=1, text=text)])
            response = self.client.post(path, data=dict(file=(io.BytesIO(synthetic_pdf([SCAN])), "测量.pdf"),
                                        page_texts=pages, full_preview="1", **opts))
            self.assertEqual(response.status_code, 200, response.get_json().get("error"))
            return response.get_json()

        for text in (safe, old):
            self.assertNotIn("scan_fragments", send(text)["stats"])
            self.assertNotIn("指数符号", str(self.client.post("/pdf/check-text", data=dict(text=text)).get_json()))
        page = self.client.post("/pdf/check-text", data=dict(text=raw)).get_json()
        self.assertEqual({n for hint, lines in page["symbols"].items() if "指数符号" in hint for n in lines},
                         set(range(1, 8)))
        editor = send(raw, "/editor")
        self.assertEqual(editor["notes"][1]["back"], "2.4 x I0^- Hz")
        self.assertEqual(editor["notes"][6]["front"], raw.splitlines()[-1].removesuffix("。"))
        short = send("Q: Charge? A: 1.6 X I0 C\n问：电荷量？答：1.7 x 1O", "/editor")
        self.assertEqual(short["scan_fragments"], {"0": "missing_factor", "1": "truncated_factor"})
        hint = editor["scan_fragments"]["6"]["reading_hint"]
        for position in ("c2 第 1 处", "c2 第 2 处", "c7 第 1 处"):
            self.assertIn(position, hint)
        self.assertEqual(send(raw)["stats"]["scan_fragments"],
                         {**{str(i): "missing_exponent" for i in range(6)}, "6": {"reading_hint": hint}})
        previous = send(old, "/upload", save_original="true")["files"]
        folder = self.root / "output"
        pkg, proof = folder / previous["apkg"], folder / previous["original"]
        ref = self.root / "上次.ankiref"
        ref.write_bytes(recover_reference([pkg], compact=True)[0])
        for prior in (pkg, ref):
            for path in ("/check", "/upload"):
                opts = {} if prior == pkg else dict(previous_original=(io.BytesIO(proof.read_bytes()), proof.name))
                result = send(raw, path, previous_pdf=(io.BytesIO(prior.read_bytes()), prior.name),
                              update_answers="true", update_cloze_answers="true", changes_only="true", **opts)
                stats = result["stats"]
                self.assertEqual((stats["matched_changes"], stats["review_revisions"], stats["review_required"]),
                                 (7, 7, 7))
                self.assertNotIn("2.4 x I0", str(result))
                self.assertNotIn("10⁻¹⁹", str(result))
                if path == "/upload":
                    self.assertEqual(result["preview"][6]["reading_hint"], hint)

    def test_missing_exponent_after_sign_stays_visible_across_first_scan_and_verified_revision(self):
        from core.package_index import recover_reference

        low = ("问：电荷量？答：1 ． 7 × 10 一\nQ: Charge? A: 1.7 × 10 一 C\n"
               "Q: Frequency? A: 2.0 x 10^- Hz\nQ: Mass? A: 1.7 x 10⁻ kg\n"
               "电荷量为 {{c2::1 ． 7 × 10 一}} C，频率为 {{c2::2.0 x 10^-}} Hz。")
        old = ("问：电荷量？答：1.7 × 10⁻¹⁹ C\nQ: Charge? A: 1.7 × 10⁻¹⁹ C\n"
               "Q: Frequency? A: 2.0 x 10^-2 Hz\nQ: Mass? A: 1.7 x 10⁻³ kg\n"
               "电荷量为 {{c2::1.7 × 10⁻¹⁹}} C，频率为 {{c2::2.0 x 10^-2}} Hz。")
        controls = ("Q: Charge? A: 1.7 × 10 C\nQ: Charge formula? A: 1.7 × 10 - C\n"
                    "Q: Model? A: 1.7 x 10- C\nQ: Charge? A: 1.7 × 10^-19 C\nQ: Range? A: 10—14 m\n"
                    "Q: Mass? A: 1.7 × 10^- Hz\nQ: Frequency? A: 1.7 × 10^+ kg\nQ: Area? A: 10 cm²\n"
                    "问：型号？答：IOA-3\n问：电荷？答：1.7 × 10⁻¹⁹ C\n电荷为 {{c2::1.7 × 10^-19}} C。")

        def send(route, source, prior=None, **opts):
            if prior:
                opts["previous_pdf"] = (io.BytesIO(prior.read_bytes()), prior.name)
            response = self.client.post(route, data=dict(file=(io.BytesIO(synthetic_pdf([SCAN])), "读数.pdf"),
                                        full_preview="1", page_texts=json.dumps([dict(file=1, page=1, text=source)]),
                                        **opts))
            self.assertEqual(response.status_code, 200, response.get_json())
            return response.get_json()

        page = self.client.post("/pdf/check-text", data=dict(text=low)).get_json()
        self.assertEqual({line for hint, lines in page["symbols"].items() if "指数符号" in hint for line in lines},
                         {1, 2, 3, 4, 5})
        single = self.client.post("/pdf/check-text", data=dict(text="电荷量为 ___ C。答：1 ． 7 × 10 一")).get_json()
        self.assertEqual([ns for message, ns in single["symbols"].items() if "指数" in message], [[1]])
        clean = self.client.post("/pdf/check-text", data=dict(text=controls)).get_json()
        self.assertNotIn("指数符号", str(clean))
        self.assertNotIn("scan_fragments", send("/editor", controls))
        editor = send("/editor", low)
        self.assertEqual(editor["notes"][0]["back"], "1 ． 7 × 10 一")
        self.assertEqual(editor["notes"][3]["back"], "1.7 x 10⁻ kg")
        self.assertNotIn("scan_fragments", self.client.post("/editor", data=dict(text=low)).get_json())
        hint = editor["scan_fragments"]["4"]["reading_hint"]
        for n in (1, 2):
            self.assertIn(f"c2 第 {n} 处（指数符号", hint)
        expected = {str(i): "missing_exponent" for i in range(4)}
        for route in ("/check", "/upload"):
            result = send(route, low)
            self.assertEqual(result["stats"]["scan_fragments"], {**expected, "4": {"reading_hint": hint}})
            self.assertNotIn("1 ． 7", str(result))
            self.assertNotIn("1.7 x 10", str(result))
        output = self.root / "output"
        previous = send("/upload", old, save_original="true")
        self.assertNotIn("scan_fragments", previous["stats"])
        pkg = output / previous["files"]["apkg"]
        original = output / previous["files"]["original"]
        ref = self.root / "旧.ankiref"
        ref.write_bytes(recover_reference([pkg], compact=True)[0])
        for prior in (pkg, ref):
            for route in ("/check", "/upload"):
                checked = send(route, low, prior)["stats"]
                self.assertEqual(checked["material_checks"], expected)
                self.assertEqual(checked["scan_fragments"], {"4": {"reading_hint": hint}})
                changed = send(route, low, prior, update_answers="true", update_cloze_answers="true",
                               previous_original=(io.BytesIO(original.read_bytes()), original.name))
                self.assertEqual(changed["stats"]["review_required"], 5)
                self.assertNotIn("10⁻¹⁹", str(changed))
                if route == "/upload":
                    self.assertEqual(changed["preview"][4]["reading_hint"], hint)
            after = send("/check", old, prior)["stats"]
            self.assertEqual(after["previous_matches"], 5)
            self.assertNotIn("material_checks", after)

    def test_scan_fragments_follow_split_decimal_and_unit_glyphs_without_rewriting_cards(self):
        from core.package_index import PackageIndex, recover_reference

        low = ("Q: Electric charge? A: 1 . 6 x C\n问：电荷量？答：１ ． ６ × Ｃ\nQ: Volume? A: 28 r n ³\n"
               "问：容积？答：28 crn ^ 3\nQ: Area? A: 13 crn^2\n电荷为 {{c2::1. 6 x}} C，面积为 {{c2::13 c rn ²}}。")
        good = ("Q: Electric charge? A: 1.6 × 10⁻¹⁹ C\n问：电荷量？答：1.6 × 10⁻¹⁹ C\nQ: Volume? A: 28 m³\n"
                "问：容积？答：28 cm^3\nQ: Area? A: 13 cm²\n电荷为 {{c2::1.6 × 10⁻¹⁹}} C，面积为 {{c2::13 cm²}}。")
        controls = ("Q: Model volume? A: 28 rn3\nQ: Code area? A: 13 rn^2\n问：型号体积？答：28 r n ³\n"
                    "Q: Volume? A: 28 m ^ 3\nQ: Volume? A: 2 8 rn3\nQ: Volume? A: 28 RN3\n"
                    "Q: Volume? A: 28 rn^2\nQ: Area? A: 3 rn² + x\nQ: Charge? A: 1 . 6 x C + x\n"
                    "Q: Charge? A: 1.6 x 10^-19 C\nQ: Charge formula? A: 1. 6 x C\n型号 {{c2::28 r n3}}。")

        def send(route, text, prior=None, **opts):
            if prior:
                opts["previous_pdf"] = (io.BytesIO(prior.read_bytes()), prior.name)
            response = self.client.post(route, data=dict(file=(io.BytesIO(synthetic_pdf([SCAN])), "实验.pdf"),
                                        full_preview="1", page_texts=json.dumps([dict(file=1, page=1, text=text)]),
                                        **opts))
            self.assertEqual(response.status_code, 200, response.get_json())
            return response.get_json()

        editor = send("/editor", low)
        self.assertEqual([n["back"] for n in editor["notes"][:5]],
                         ["1 . 6 x C", "１ ． ６ × Ｃ", "28 r n ³", "28 crn ^ 3", "13 crn^2"])
        fragments = editor["scan_fragments"]
        self.assertEqual(set(fragments), set("012345"))
        self.assertEqual([fragments[str(i)] for i in range(5)], ["missing_factor"] * 2 + ["unclear_unit"] * 3)
        self.assertIn("c2 第 1 处（乘号", fragments["5"]["reading_hint"])
        self.assertIn("c2 第 2 处（单位", fragments["5"]["reading_hint"])
        self.assertNotIn("scan_fragments", send("/editor", controls))
        for route in ("/check", "/upload"):
            result = send(route, low)
            self.assertEqual(result["stats"]["scan_fragments"], fragments)
            for reading in ("1 . 6", "28 crn", "13 crn", "13 c rn"):
                self.assertNotIn(reading, str(result))
        output = self.root / "output"
        prior = send("/upload", good)
        self.assertNotIn("scan_fragments", prior["stats"])
        pkg = output / prior["files"]["apkg"]
        ref = self.root / "旧.ankiref"
        ref.write_bytes(recover_reference([pkg], compact=True)[0])
        for history in (pkg, ref):
            check = send("/check", low, history)["stats"]
            self.assertEqual(check["previous_matches"], 0)
            self.assertEqual(check["material_checks"]["0"], "missing_factor")
            self.assertEqual(check["material_checks"]["3"], "unclear_unit")
            revised = send("/upload", low, history, update_answers="true", update_cloze_answers="true")
            self.assertEqual(revised["stats"]["review_required"], 6)
            self.assertEqual(revised["preview"][5]["reading_hint"], fragments["5"]["reading_hint"])
            self.assertEqual(PackageIndex(output / revised["files"]["apkg"]).guids, PackageIndex(pkg).guids)
            # 若可疑的单位实际在空外，题面已变。仍定位到该处，但不能据此沿用旧卡。
            outside = low.replace("13 c rn ²}}", "13}} c rn ²")
            other = send("/check", outside, history, update_answers="true", update_cloze_answers="true")["stats"]
            self.assertEqual(other["previous_matches"], 5)
            self.assertEqual(other["scan_fragments"], {"5": fragments["5"]})
            checked = send("/check", good, history)["stats"]
            self.assertEqual(checked["previous_matches"], 6)
            self.assertNotIn("material_checks", checked)

    def test_page_unit_power_skips_code_prompts_and_keeps_physical_questions(self):
        text = ("Q: Model volume? A: 28 rn3\nQ: Model area? A: 28 rn²\nQ: Code volume? A: 28 rn3\n"
                "Q: What is model volume? A: 28 rn3\nQ: Volume of the model? A: 28 rn3\n"
                "Q: Volume? A: 28 r n ^ 3\n问：面积？答：13 crn^2\n问：面积？答：13 cm^2\n"
                "Q: Volume? A: 28 m ^ 3\nQ: Code area? A: 13 rn^2")
        report = self.client.post("/pdf/check-text", data=dict(text=text)).get_json()
        self.assertEqual([ns for reason, ns in report["symbols"].items() if "单位中的上标" in reason],
                         [[5, 6, 7]])

    def test_fragment_warnings_require_a_measurement_prompt_and_a_unique_different_previous_answer(self):
        pairs = [
            ("Charge?", "1.6 × 10⁻¹⁹ C"), ("Volume?", "28 m³"), ("面积？", "28 cm2"),
            ("电荷量是多少？", "1.6 C"), ("Area?", "18 m²"), ("What is the volume?", "3.5 L"),
            ("Model?", "28 rn3"), ("型号？", "1.6 x C"), ("Unit of charge?", "C"),
            ("Charge formula?", "1.6 x C"), ("Volume code?", "28 rn3"), ("容积型号？", "28 rn3"),
            ("Battery?", "1.6xC"), ("电荷？", "1.6 x C + Q"), ("体积？", "28 RN3"),
            ("Electric charge?", "1.6 x C"), ("容积？", "28 rn3"),
        ]
        old = "\n".join(f"问：{q}答：旧答" for q, _ in pairs[:-1]) + "\nQ: Electric charge? A: 另一种旧答"
        text = "\n".join(f"问：{q}答：{a}" for q, a in pairs)
        prior = self.client.post("/upload", data=dict(text=old)).get_json()["files"]["apkg"]
        package = self.root / "output" / prior
        result = self.upload([SCAN], previous_pdf=(io.BytesIO(package.read_bytes()), package.name),
                             page_texts=json.dumps([dict(file=1, page=1, text=text)])).get_json()
        self.assertEqual(result["stats"]["notes_generated"], len(pairs))
        self.assertNotIn("material_checks", result["stats"])

    def test_transcribed_short_readings_warn_before_adding_a_note_only_with_a_complete_old_reading(self):
        pairs = [
            ("电感是多少？", "12 μH", "12 pH"), ("Duration?", "100 μs", "100 ps"),
            ("输出电压？", "−12.8 mV", "12.8mV"), ("Current?", "1.25 mA", "1.25 MA"),
            ("时长？", "100 μs", "101 ps"), ("电容？", "47 μF", "47 pH"),
            ("编号？", "47 μF", "47 pF"), ("Code voltage?", "−3.3 V", "3.3 V"),
            ("电压？", "−3.3 V", "3.3"), ("电压单位？", "−3.3 V", "3.3 V"),
            ("电容值？", "47 μF ±5%", "47 pF ±6%"), ("Power?", "20 W", "21 W"),
        ]
        before, after = ("\n".join(f"问：{p[0]}答：{p[n]}" for p in pairs) for n in (1, 2))

        def scan(text, **options):
            result = self.upload([SCAN], full_preview="1", page_texts=json.dumps([dict(file=1, page=1, text=text)]),
                                 **options)
            self.assertEqual(result.status_code, 200, result.get_json())
            return result.get_json()

        base = self.root / "output" / scan(before)["files"]["apkg"]
        checked = scan(after, previous_pdf=(io.BytesIO(base.read_bytes()), base.name))["stats"]
        self.assertEqual(checked["material_checks"], {str(i): "reading_change" for i in range(4)})
        self.assertEqual(checked["previous_matches"], 0)
        self.assertNotIn("12.8", checked["material_warning"])
        self.assertNotIn("电感", checked["material_warning"])
        revised = scan(after, previous_pdf=(io.BytesIO(base.read_bytes()), base.name), update_answers="true")["stats"]
        self.assertEqual(revised["previous_matches"], len(pairs))
        self.assertNotIn("material_checks", revised)

    def test_editor_exposes_unmatched_scan_risks_without_prior_text_or_stale_revisions(self):
        from core.package_index import recover_reference

        before = ["Q: Supply voltage? A: 15 mV", "Q: Capacitance? A: 0.1 μF ±0.05 μF",
                  "问：电阻是多少？答：4.7 kΩ ±5%", "Q: Pulse width? A: 1.2 μs",
                  "问：电容是多少？答：47 μF", "问：bank？答：河岸", "Q: Duration? A: 100 μs"]
        after = ["Q: supply voltage? A: 15 mV", "Q: capacitance? A: 0.1 pF ±0.05 pF",
                 "问：电阻是多少？答：4.7 kΩ", "Q: Pulse width? A: 1.2 ps",
                 "问：电容是多少？答：47μF", "问：bank? 答：河岸", "Q: Duration? A: 101 ps"]

        def pages(lines):
            return dict(file=(io.BytesIO(synthetic_pdf([SCAN] * len(lines))), "仪表.pdf"),
                        page_texts=json.dumps([dict(file=1, page=n, text=s) for n, s in enumerate(lines, 1)]))

        pkg = self.root / "output" / self.client.post("/upload", data=pages(before)).get_json()["files"]["apkg"]
        ref = self.root / "旧.ankiref"
        ref.write_bytes(recover_reference([pkg], compact=True)[0])
        expected = {"0": "initial", "1": "initial_reading", "2": "tolerance_form",
                    "3": "reading_change", "4": "reading_format"}
        for previous in (pkg, ref):
            def run(route, data, **more):
                r = self.client.post(route, data=dict(**data, **more,
                                    previous_pdf=(io.BytesIO(previous.read_bytes()), previous.name)))
                self.assertEqual(r.status_code, 200, r.get_json())
                return r.get_json()

            for revise in ("false", "true"):
                editor = run("/editor", pages(after), update_answers=revise)
                risks = expected if revise == "false" else {k: expected[k] for k in ("0", "1")}
                self.assertEqual(editor["transcript_checks"], risks)
                self.assertEqual(editor["question_mark_checks"], [5])
                for answer in ("0.1 μF", "±5%", "1.2 μs", "47 μF"):
                    self.assertNotIn(answer, str(editor))
                actual = run("/check", pages(after), update_answers=revise)["stats"]
                self.assertEqual(actual["material_checks"], {**risks, "5": "question_mark"})
            plain = run("/editor", dict(text="\n".join(after)))
            self.assertNotIn("transcript_checks", plain)
            self.assertNotIn("transcript_checks", run("/editor", pages(before)))

    def test_scanned_markers_and_split_measurement_prompts_warn_without_claiming_an_old_answer(self):
        from core.package_index import PackageIndex, recover_reference
        from core.page_checks import symbol_checks

        old = ("问：温度是多少？答：20 °C\n问：电阻是多少？答：4.7 kΩ ±5%\n问：入射角是多少？答：28.5°\n"
               "Q: Launch angle? A: 30°\n问：bank？答：银行\n问：bank？答：河岸")
        text = ("问：氵昷度是多少？答：20 OC\n问：电阝且是多少？答：4 ． 7 kQ ± 5 ％\n"
                "问 ． 入射角是多少？答：2 & 5 。\nQ. Launch angle? A: 300\n问、bank？答：河堤\n"
                "问：氵昷字根？答：偏旁\n问：电阝且型号？答：RX-01\nQ. L. Anderson? A: XX\n问：起点？答：甲")
        base = self.client.post("/upload", data=dict(text=old)).get_json()
        output = self.root / "output"
        package = output / base["files"]["apkg"]
        reference = self.root / "旧版.ankiref"
        reference.write_bytes(recover_reference([package], compact=True)[0])

        def scan(path, route, transcript=text, **kw):
            data = dict(file=(io.BytesIO(synthetic_pdf([SCAN])), "扫描.pdf"), full_preview="1",
                        page_texts=json.dumps([dict(file=1, page=1, text=transcript)]))
            if path:
                data["previous_pdf"] = (io.BytesIO(path.read_bytes()), path.name)
            result = self.client.post(route, data={**data, **kw})
            self.assertEqual(result.status_code, 200, result.get_json())
            return result.get_json()

        expected = {"0": "split_prompt", "1": "split_prompt", "2": "prompt_label",
                    "3": "prompt_label", "4": "prompt_label"}
        for path in (package, reference):
            for update in ("false", "true"):
                options = dict(update_answers=update, changes_only="true")
                editor = scan(path, "/editor", update_answers=update)
                self.assertEqual(editor["transcript_checks"], expected)
                self.assertNotIn("scan_fragments", editor)
                self.assertFalse(editor.get("original_matches"))
                self.assertEqual(editor["notes"][0]["front"], "氵昷度是多少？")
                self.assertEqual(editor["notes"][1]["back"], "4 ． 7 kQ ± 5 ％")
                for route in ("/check", "/upload"):
                    result = scan(path, route, **options)
                    self.assertEqual(result["stats"]["material_checks"], expected)
                    self.assertEqual(result["stats"]["previous_matches"], 0)
                    self.assertIn("新增", result["stats"]["material_warning"])
                    for hidden in ("20 OC", "2 & 5", "银行", "河岸", "4.7 kΩ"):
                        self.assertNotIn(hidden, str(result))
                self.assertTrue(PackageIndex(output / result["files"]["apkg"]).guids.isdisjoint(PackageIndex(path).guids))
            selected = scan(path, "/check", export_indices="[2,5,6,7,8]")
            self.assertEqual(selected["stats"]["material_checks"], {"2": "prompt_label"})
            edits = {"0": dict(front="温度是多少？", back="20 °C"), "1": dict(front="电阻是多少？", back="4.7 kΩ ±5%"),
                     "2": None, "3": None, "4": None}
            corrected = scan(path, "/check", edits=json.dumps(edits), update_answers="true", changes_only="true")
            self.assertEqual(corrected["stats"]["unchanged_notes"], 2)
            self.assertNotIn("material_checks", corrected["stats"])
            plain = self.client.post("/check", data=dict(text=text, previous_pdf=(io.BytesIO(path.read_bytes()), path.name)))
            self.assertNotIn("material_checks", plain.get_json()["stats"])
            unrelated = scan(path, "/editor", "问 ． 终点？答：乙\n问：氵昷度计编号？答：XX\n问：温度是多少？答：20 °C")
            self.assertNotIn("transcript_checks", unrelated)
        initial = scan(None, "/editor")
        self.assertEqual(initial["scan_fragments"], {"0": "split_measurement", "1": "split_measurement",
                                                     "2": "unclear_angle"})
        self.assertEqual([lines for hint, lines in symbol_checks(text).items() if "题面" in hint and "偏旁" in hint],
                         [[1, 2]])

    def test_transcribed_question_marks_only_flag_differences_at_the_end_of_an_unmatched_prompt(self):
        from core.package_index import PackageIndex, recover_reference

        old = ("问：bank？答：银行\n问：bank？答：河岸\n问：方向? 答：向东\n问：城市 ？答：台北\n"
               "问：word? 答：单词\n问：word？答：承诺\n问：note？答：笔记")
        new = ("问：bank? 答：银行\n问：bank? 答：河滩\n问：方向 ？答：向东\n问：城市？答：台北\n"
               "问：word? 答：其他\n问：Note? 答：笔记\n问：note?? 答：笔记\n问：note？答：笔记")
        base = self.client.post("/upload", data=dict(text=old)).get_json()
        output = self.root / "output"
        package = output / base["files"]["apkg"]
        prior = self.root / "词汇.ankiref"
        prior.write_bytes(recover_reference([package], compact=True)[0])

        def scan(path, route, **kw):
            data = dict(file=(io.BytesIO(synthetic_pdf([SCAN])), "扫描.pdf"), full_preview="1",
                        page_texts=json.dumps([dict(file=1, page=1, text=new)]),
                        previous_pdf=(io.BytesIO(path.read_bytes()), path.name))
            result = self.client.post(route, data={**data, **kw})
            self.assertEqual(result.status_code, 200, result.get_json())
            return result.get_json()

        for path in (package, prior):
            for update in ("false", "true"):
                opts = dict(update_answers=update, repair_ocr_prompts=update)
                self.assertEqual(scan(path, "/editor", **opts)["question_mark_checks"], [0, 1, 2, 3])
                for route in ("/check", "/upload"):
                    result = scan(path, route, **opts)
                    stats = result["stats"]
                    self.assertEqual(stats["material_checks"], {str(i): "question_mark" for i in range(4)})
                    self.assertEqual(stats["previous_matches"], 2 if update == "true" else 1)
                    self.assertNotIn("河岸", str(result))
                    self.assertNotIn("银行", str(result))
            selected = scan(path, "/upload", export_indices="[0,1,2,3]")
            self.assertTrue(PackageIndex(output / selected["files"]["apkg"]).guids.isdisjoint(PackageIndex(path).guids))
            clean = scan(path, "/check", export_indices="[4,5,6,7]")
            self.assertNotIn("material_warning", clean["stats"])
            pasted = self.client.post("/check", data=dict(text=new,
                                      previous_pdf=(io.BytesIO(path.read_bytes()), path.name))).get_json()
            self.assertNotIn("material_warning", pasted["stats"])

    def test_transcribed_initial_changes_warn_only_for_unmatched_full_answers_without_guessing_a_match(self):
        from core.package_index import PackageIndex, recover_reference

        before = ("Q: Supply voltage? A: 3.3 V ±0.01 V\nQ: probe voltage? A: 12.8 mV\n"
                  "Q: Power range? A: 5.0 kW\nQ: UV light? A: short\nQ: Heat transfer? A: conduction\n"
                  "Q: Polish? A: language\nQ: Max current? A: 12 mA")
        after = ("Q: supply voltage? A: 3.3 V ±0.01 V\nQ: Probe voltage? A: 12.8 mV\n"
                 "Q: power range? A: 6.0 kW\nQ: uV light? A: short\nQ: heat Transfer? A: conduction\n"
                 "Q: polish? A: language\nQ: Max current? A: 12 mA")

        def generate(text, previous=None, **options):
            if previous:
                options.update(previous_pdf=(io.BytesIO(previous.read_bytes()), previous.name))
            result = self.upload([SCAN], full_preview="1", bidirectional="true",
                                 page_texts=json.dumps([dict(file=1, page=1, text=text)]), **options)
            self.assertEqual(result.status_code, 200, result.get_json())
            return result.get_json()

        output = self.root / "output"
        with patch("core.anki_exporter.time", return_value=1759900000):
            base = output / generate(before)["files"]["apkg"]
        ref = self.root / "历史.ankiref"
        ref.write_bytes(recover_reference([base], compact=True)[0])
        prior = PackageIndex(base).guids
        for path in (base, ref):
            for options in ({}, dict(update_answers="true", repair_ocr_prompts="true")):
                result = generate(after, path, **options)
                stats = result["stats"]
                self.assertEqual(stats["material_checks"], {"0": "initial", "1": "initial"})
                self.assertEqual((stats["previous_matches"], stats["matched_changes"]), (1, 0))
                self.assertNotIn("Supply", stats["material_warning"])
                self.assertNotIn("3.3", stats["material_warning"])
            added = generate(after, path, export_indices="[0]")
            self.assertTrue(prior.isdisjoint(PackageIndex(output / added["files"]["apkg"]).guids))
            fixed = generate(after, path, edits=json.dumps({"0": dict(front="Supply voltage?", back="3.3 V ±0.01 V")}),
                             export_indices="[0,6]")
            self.assertEqual(fixed["stats"]["previous_matches"], 2)
            self.assertNotIn("material_warning", fixed["stats"])
            self.assertLess(PackageIndex(output / fixed["files"]["apkg"]).guids, prior)
            pasted = self.client.post("/check", data=dict(text=after, bidirectional="true",
                                      previous_pdf=(io.BytesIO(path.read_bytes()), path.name))).get_json()
            self.assertNotIn("material_warning", pasted["stats"])

    def test_transcribed_reading_with_tolerance_requires_a_complete_prior_answer(self):
        from core.package_index import PackageIndex, recover_reference
        from core.page_checks import power_variants, reading_variants, revision_variants

        pairs = [
            ("问：甲读数？答：47 μF ±5%", "问：甲读数？答：47 pF ±5%"),
            ("乙 {{c2::22 µF ±10%::读数}}，复测 {{c2::22 µF ±10%}}，丙 {{c5::正常}}",
             "乙 {{c2::22pF± 10 %::读数}}，复测 {{c2::22pF± 10 %}}，丙 {{c5::正常}}"),
            ("问：丁读数？答：−1.28 V ±0.01 V", "问：丁读数？答：1.28V ± 0.01V"),
            ("问：戊读数？答：4.7 kΩ ±5%", "问：戊读数？答：47 kΩ ±5%"),
            ("问：己读数？答：30 °C ±2 °C", "问：己读数？答：300 C ±2 °C"),
            ("庚 {{c4::5.0 ×10⁻³ V /m ±10%}}", "庚 {{c4::5.0 x 1003 V/m±10%}}"),
            ("问：辛读数？答：10 µF ±5%", "问：辛读数？答：IO pF ±5%"),
            ("问：壬读数？答：47 pF ±5%", "问：壬读数？答：47pF±5%"),
            ("问：癸读数？答：22 μF ±10%", "问：癸读数？答：22 pF ±5%"),
            ("问：另一读数？答：−1.28 V ±0.01 V", "问：另一读数？答：1.28 V ±0.01 mV"),
            ("问：新读数？答：12 pF ±5%", "问：新读数？答：22 pF ±5%"),
        ]
        old, revised = ["\n".join(rows) for rows in zip(*pairs)]

        def export(text, **options):
            if "previous_pdf" in options:
                options.update(update_answers="true", update_cloze_answers="true")
            result = self.upload([SCAN], full_preview="1",
                                 page_texts=json.dumps([dict(file=1, page=1, text=text)]), **options)
            self.assertEqual(result.status_code, 200, result.get_json())
            return result.get_json()

        output = self.root / "output"
        package = output / export(old)["files"]["apkg"]
        ref = self.root / "历史.ankiref"
        ref.write_bytes(recover_reference([package], compact=True)[0])
        for path in (package, ref):
            result = export(revised, previous_pdf=(io.BytesIO(path.read_bytes()), path.name))
            stats = result["stats"]
            self.assertEqual((stats["previous_matches"], stats["answers_revised"], stats["cards_generated"]), (11, 11, 12))
            self.assertEqual((stats["review_revisions"], stats["review_required"]), (7, 7))
            for key, indices in (("reading", [0, 1, 2]), ("decimal", [3]), ("temperature", [4]),
                                 ("power", [5]), ("unit", [6])):
                self.assertEqual([r["index"] for r in result["preview"] if r.get(key + "_revision")], indices)
            self.assertEqual(PackageIndex(output / result["files"]["apkg"]).guids, PackageIndex(path).guids)
            for value in ("47 μF", "22pF", "47 pF", "1.28", "IO pF", "1003 V/m"):
                self.assertNotIn(value, str(result))
        fixed = export(revised, previous_pdf=(io.BytesIO(ref.read_bytes()), ref.name), export_indices="[0,7,8]",
                       edits=json.dumps({"0": {"front": "甲读数？", "back": "47 μF ±5%"}}))
        self.assertNotIn("review_required", fixed["stats"])
        for suffix in ("±", "±5", "±−5%", "±5% ±2%", "±5%\n", "±10² V", "±5% extra", "±" + "1" * 60 + "%"):
            self.assertFalse(list(revision_variants("47 pF " + suffix, reading_variants)))
        # 避免把上标、负号、乘号、单位空格的组合逐空再放大八倍。
        base = "−5.00 x 1000 V/m"
        count = len(list(power_variants(base)))
        self.assertGreater(count, 0)
        for suffix in (" ±5%", "± 5 %"):
            self.assertLessEqual(len(list(revision_variants(base + suffix, power_variants))), count * 2)

    def test_recheck_plausible_transcript_readings_only_when_a_sign_or_scale_matches_the_prior_note(self):
        from core.package_index import PackageIndex, recover_reference

        pairs = [
            ("问：低温？答：−18 ℃", "问：低温？答：18 ℃"),
            ("问：海拔？答：-125 m", "问：海拔？答：125 m"),
            ("问：电容？答：4.7 µF", "问：电容？答：4.7 pF"),
            ("问：电压？答：3.3 mV", "问：电压？答：3.3 MV"),
            ("问：幂？答：10⁻³", "问：幂？答：10³"),
            ("电容值 {{c2::4.7 μF}}，误差 {{c5::5%}}", "电容值 {{c2::4.7 pF}}，误差 {{c5::5%}}"),
            ("温度 {{c4::−15::读数}} ℃", "温度 {{c4::15::读数}} ℃"),
            ("问：寄生电容？答：12 pF", "问：寄生电容？答：16 pF"),
            ("问：水温？答：13 ℃", "问：水温？答：18 ℃"),
            ("问：编号？答：026", "问：编号？答：026"),
            ("问：指数？答：10³", "问：指数？答：10⁻³"),
        ]
        old, revised = ["\n".join(rows) for rows in zip(*pairs)]
        result = self.upload([SCAN], page_texts=json.dumps([dict(file=1, page=1, text=old)])).get_json()
        output = self.root / "output"
        previous = output / result["files"]["apkg"]
        ref = self.root / "历史.ankiref"
        ref.write_bytes(recover_reference([previous], compact=True)[0])

        def export(path, **options):
            data = self.upload([SCAN], full_preview="1", update_answers="true", update_cloze_answers="true",
                               previous_pdf=(io.BytesIO(path.read_bytes()), path.name),
                               page_texts=json.dumps([dict(file=1, page=1, text=revised)]), **options)
            self.assertEqual(data.status_code, 200, data.get_json())
            return data.get_json()

        self.assertNotIn("symbols", self.client.post("/pdf/check-text", data={"text": revised}).get_json())
        for path in (previous, ref):
            data = export(path)
            stats = data["stats"]
            self.assertEqual((stats["previous_matches"], stats["answers_revised"], stats["cards_generated"]), (11, 10, 12))
            self.assertEqual((stats["review_revisions"], stats["reading_revisions"]), (8, 8))
            self.assertEqual([i for i, row in enumerate(data["preview"]) if row.get("reading_revision")],
                             [0, 1, 2, 3, 4, 5, 6, 10])
            self.assertEqual(PackageIndex(output / data["files"]["apkg"]).guids, PackageIndex(path).guids)
            for value in ("−18", "125 m", "4.7 pF", "3.3 MV", "10⁻³"):
                self.assertNotIn(value, str(data))
        selected = export(ref, export_indices="[5,7,8]")
        self.assertEqual((selected["stats"]["reading_revisions"], selected["stats"]["review_revisions"]), (1, 1))
        clean = export(ref, edits=json.dumps({"0": {"front": "低温？", "back": "−18 ℃"}}),
                       export_indices="[0,7,8]")
        self.assertNotIn("review_revisions", clean["stats"])
        self.assertNotIn("reading_revisions", clean["stats"])

        pdf, draft = self.root / "readings.pdf", self.root / "page.txt"
        pdf.write_bytes(synthetic_pdf([SCAN]))
        draft.write_text(revised, encoding="utf8")
        args = ["anki_gen.py", str(pdf), "--page-text", "1", "1", str(draft), "--previous-file", str(ref),
                "--update-answers", "--update-cloze-answers", "--check", "--changes-only", "--limit", "8"]
        log = io.StringIO()
        with patch.object(sys, "argv", args), redirect_stdout(log):
            self.assertEqual(main(), 0, log.getvalue())
        self.assertIn("其中 7 条与旧题只差正负号、指数符号或单位前缀", log.getvalue())
        self.assertNotIn("4.7 pF", log.getvalue())

    def test_only_known_readings_allow_alerts_for_lost_or_misread_electrical_units(self):
        from core.package_index import PackageIndex, recover_reference
        from core.page_checks import unit_variants

        pairs = [
            ("4.7 kΩ", "47 kQ"), ("47.5 Ω", "47.5 Q"), ("−1.28 V", "-1.28v"), ("2.2 µF", "2.2"),
            ("1.0 MΩ", "1.0 MQ"), ("6.75 µA", "6.75 PA"), ("1 kΩ", "1 1<0"), ("2.5 mV", "2.5 mv"),
            ("20.5°C", "20.5•C"), ("2Q", "3Q"), ("4.7 kg", "4.8 kg"), ("2 Q", "2Q"), ("5 Pa", "5 PA"),
            ("7.5 kΩ", "4.5 kQ"), ("2.2 Q", "2.2"), ("2.2 A", "-2.2"),
        ]
        for new, old in [("470 0", "470 Ω"), ("100 k0", "100 kΩ"), ("4.7 1-IF", "4.7 μF"), ("4.7 EIF", "4.7 µF")]:
            self.assertIn(old, set(unit_variants(new)))
        self.assertNotIn("47 Ω", set(unit_variants("470")))
        for expression in ("4.71<0", "4.71-IF", "R1<0"):
            self.assertFalse(list(unit_variants(expression)))
        for i, (old, new) in enumerate(pairs):
            self.assertEqual(old in set(unit_variants(new)), i < 8, (old, new))

        def source(n):
            lines = [f"Q: Meter {i}? A: {pair[n]}" for i, pair in enumerate(pairs, 1)]
            return "\n".join(lines + ["电流 {{c2::" + ("6.75 μA", "6.75 VIA")[n] + "::读数}}，时间 {{c5::5 min}}"])

        output = self.root / "output"
        first = self.client.post("/upload", data={"text": source(0)}).get_json()
        pkg = output / first["files"]["apkg"]
        ref = self.root / "校对.ankiref"
        ref.write_bytes(recover_reference([pkg], compact=True)[0])

        def export(prior, **extra):
            return self.upload([SCAN], full_preview="1", update_answers="true", update_cloze_answers="true",
                               previous_pdf=(io.BytesIO(prior.read_bytes()), prior.name),
                               page_texts=json.dumps([dict(file=1, page=1, text=source(1))]), **extra).get_json()

        for prior in (pkg, ref):
            data = export(prior)
            stats = data["stats"]
            self.assertEqual((stats["previous_matches"], stats["answers_revised"], stats["cards_generated"]), (17, 17, 18))
            self.assertEqual((stats["review_revisions"], stats["unit_revisions"], stats["temperature_revisions"]),
                             (10, 9, 1))
            self.assertEqual([n["index"] for n in data["preview"] if n.get("unit_revision")], [*range(8), 16])
            self.assertEqual(PackageIndex(output / data["files"]["apkg"]).guids, PackageIndex(prior).guids)
            for secret in ("4.7 kΩ", "6.75 VIA", "1.28v"):
                self.assertNotIn(secret, str(data))
        selected = export(ref, export_indices="[9,16]")["stats"]
        self.assertEqual((selected["unit_revisions"], selected["review_revisions"]), (1, 1))
        clean = export(ref, edits=json.dumps({"0": {"front": "Meter 1?", "back": "4.7 kΩ"}}),
                       export_indices="[0,9,10]")["stats"]
        self.assertNotIn("review_revisions", clean)
        self.assertNotIn("unit_revisions", clean)

    def test_micro_readings_with_changed_sign_typography_are_compared_to_complete_prior_answers(self):
        from core.page_checks import decimal_variants, reading_variants, unit_variants

        for old, new in (("−150 μm", "- 150 pm"), ("-1.5 µA", "−1.5pA"), ("−12.5 V", "12.5V"),
                         ("− 4.5mV", "-4.5 MV"), ("−15 × 10⁻³ m", "-15 × 10³m")):
            self.assertIn(old, set(reading_variants(new)))
            self.assertIn(new, set(reading_variants(old)))
        self.assertIn("− 1.25 V", set(decimal_variants("- 125V")))
        for old, new in (("−75 μm", "-75 prn"), ("−2.4 µV", "- 2.4 pv"), ("−3.2 μW", "-3.2 pw"),
                         ("−0.5 μW", "-0.5 gw"), ("−9.0 pA", "-9.0 PA"), ("−4.0 μV", "-4.0 WV"),
                         ("−5 μm", "-5"), ("3 µm", "3 wm"), ("4 µA", "4 WA")):
            self.assertIn(old, set(unit_variants(new)))
        for old, new in (("−45 mV", "-45 mV"), ("−12 mA", "- 12mA"), ("-75 µm", "-75 μm"),
                         ("3.2 μW", "-3.2 pw"), ("9 pA", "9.0 PA"), ("4.0 mV", "4.0 WV"), ("3 μm", "4 pm")):
            self.assertNotIn(old, {*reading_variants(new), *unit_variants(new), *decimal_variants(new)})

        old = ("Q: Sample 11? A: −150 μm\nQ: Sample 18? A: −2.4 μV\nQ: Sample 23? A: −45 mV\n"
               "读数 {{c2::−3.2 μW::功率}}，序号 {{c5::甲}}")
        raw = ("Q: Sample 11? A: -150 pm\nQ: Sample 18? A: -2.4 pv\nQ: Sample 23? A: -45 mV\n"
               "读数 {{c2::-3.2 pw::功率}}，序号 {{c5::甲}}")
        output = self.root / "output"
        first = self.client.post("/upload", data={"text": old}).get_json()
        pkg = output / first["files"]["apkg"]

        def export(**options):
            return self.upload([SCAN], full_preview="1", update_answers="true", update_cloze_answers="true",
                               previous_pdf=(io.BytesIO(pkg.read_bytes()), pkg.name),
                               page_texts=json.dumps([dict(file=1, page=1, text=raw)]), **options).get_json()

        result = export()
        stats = result["stats"]
        self.assertEqual((stats["previous_matches"], stats["answers_revised"], stats["cards_generated"]), (4, 4, 5))
        self.assertEqual((stats["review_revisions"], stats["reading_revisions"], stats["unit_revisions"]), (3, 1, 2))
        self.assertEqual([row["index"] for row in result["preview"] if row.get("review_revision")], [0, 1, 3])
        for answer in ("−150 μm", "-150 pm", "−2.4 μV", "-2.4 pv", "−3.2 μW", "-3.2 pw"):
            self.assertNotIn(answer, str(result))
        clean = export(export_indices="[0,2]", edits=json.dumps({"0": {"front": "Sample 11?", "back": "−150 μm"}}))
        self.assertNotIn("review_revisions", clean["stats"])

    def test_lowercase_misread_prefixes_in_power_and_length_require_a_matching_quantity(self):
        from core.page_checks import symbol_checks

        lines = ["问：功率是多少？答：−3.2 pw", "Q: Power? A: -0.5 gw", "长度 {{c2::−24 wm}}",
                 "问：长度单位？答：wm", "问：功率？答：3.2 pW", "问：功率？答：0.5 GW",
                 "问：长度？答：24 μm", "问：功率的变量表达式？答：2pw", "Q: Code? A: 3 wm", "问：电压？答：2 pw",
                 "问：电流是多少，写出数值和单位符号？答：2.5 PA", "Q: Voltage in the expression? A: -0.5 pv"]
        issues = symbol_checks("\n".join(lines))
        self.assertEqual({i for group in issues.values() for i in group}, {1, 2, 3, 4, 11, 12})

    def test_nanofarad_and_charge_scans_need_a_matching_quantity_or_previous_reading(self):
        from core.page_checks import symbol_checks, unit_variants

        for line, clue in (("问：电容值？答：5.6 nr-", "nF"), ("Q: Capacitance? A: 33 IIF", "nF"),
                           ("电容 {{c2::0.47 nr-}}", "nF"), ("问：电荷量？答：−1.6 nc", "nC"),
                           ("Q: Charge? A: -3.8 nc", "nC"), ("Q: Level? A: —12.8 dB", "长横线"),
                           ("Q: Sample? A: —1.6 nC", "长横线"), ("Q: Sample? A: −0 5 nA", "分开的数字")):
            self.assertIn(clue, "".join(symbol_checks(line)), line)
        for line in ("问：电容值？答：5.6 nF", "Q: Charge? A: −1.6 nC", "Q: Sample? A: 33 IIF",
                     "Q: Sample? A: -1.6 nc", "Q: Charge? A: 2 nc + 4", "Q: Code? A: 5.6 nr-"):
            self.assertFalse(symbol_checks(line), line)
        for old, new in (("5.6 μF", "5.6 nr-"), ("4.7 nF", "4.8 nr-"), ("3.3 nF", "33 IIF"),
                         ("−0.5 nA", "0.6"), ("0.5 nA", "-0.5"), ("1.6 NC", "1.6 nc")):
            self.assertNotIn(old, set(unit_variants(new)))

    def test_scanned_readings_can_lose_both_sign_and_unit_without_changing_the_digits(self):
        pairs = [("−1.6 nC", "-1.6 nc"), ("0.47 nF", "0.47 nr-"), ("33 nF", "33 IIF"),
                 ("−0.5 nA", "0.5"), ("−12.8 dB", "12.8 dB"), ("−3.8 nC", "3.8 nC"),
                 ("5.6 nF", "56 nF"), ("6.8 nC", "68nC"), ("−3.8 nC", "-3.8 nC"), ("4.8 nF", "4.7 nr-")]

        def text(side):
            examples = [f"Q: Sample {i}? A: {row[side]}" for i, row in enumerate(pairs, 11)]
            return "\n".join(examples + ["读数 {{c2::" + ("−0.5 nA", "0.5")[side] + "}}，符号 {{c5::I}}"])

        old = self.client.post("/upload", data={"text": text(0)}).get_json()
        package = (self.root / "output" / old["files"]["apkg"]).read_bytes()

        def export(**options):
            r = self.upload([SCAN], full_preview="1", update_answers="true", update_cloze_answers="true",
                            previous_pdf=(io.BytesIO(package), "old.apkg"),
                            page_texts=json.dumps([dict(file=1, page=1, text=text(1))]), **options)
            self.assertEqual(r.status_code, 200, r.get_json())
            return r.get_json()

        data = export()
        self.assertEqual(data["stats"]["review_revisions"], 9)
        for kind, expected in (("unit", [0, 1, 2, 3, 10]), ("reading", [4, 5]), ("decimal", [6, 7])):
            self.assertEqual([n["index"] for n in data["preview"] if n.get(kind + "_revision")], expected)
        for answer in ("−1.6 nC", "0.47 nr-", "33 IIF", "−0.5 nA"):
            self.assertNotIn(answer, str(data))
        fixed = export(export_indices="[3,8,9]", edits=json.dumps({"3": {"front": "Sample 14?", "back": "−0.5 nA"}}))
        self.assertNotIn("review_revisions", fixed["stats"])

    def test_decimal_changes_use_all_digits_and_only_the_known_unit(self):
        from core.page_checks import decimal_variants

        for a, b in [("47 kΩ", "4.7 kΩ"), ("−128V", "-1.28 V"), ("047", "0.47"),
                     ("7.2 W", "72W"), ("3.14", "31.4"), ("12.8%", "1.28%"),
                     ("126 × 10⁻³ m", "1.26 × 10⁻³ m"), ("12.3 ℃", "1.23℃"), ("21.5 mm", "2.15mm")]:
            with self.subTest(a=a, b=b):
                self.assertIn(a, set(decimal_variants(b)))
                self.assertIn(b, set(decimal_variants(a)))
        for value in ("00.0", "V2.3", "3.14.2", "1,000 V", "2Q", "2024-03-02", "0.0%", "8", "1e-3",
                      "128.6 Ω / 34 V", "1234567890123"):
            self.assertFalse(list(decimal_variants(value)), value)
        self.assertFalse({"72 kW", "7.2 W", "-7.2 kW", "7.3 kW"} & set(decimal_variants("72 kW")))

    def test_recheck_decimal_readings_is_scoped_to_matched_transcribed_edits(self):
        from core.package_index import PackageIndex, recover_reference

        pairs = [
            ("问：测量？答：−1.28 V", "问：测量？答：-128V"),
            ("问：频率？答：355 Hz", "问：频率？答：35.5 Hz"),
            ("问：比例？答：3.14%", "问：比例？答：31.4%"),
            ("电量 {{c2::0.47::读数}} A，时间 {{c5::5 min}}", "电量 {{c2::047::读数}} A，时间 {{c5::5 min}}"),
            ("问：变化？答：3.7 m", "问：变化？答：3.8 m"),
            ("问：另测？答：4.7 kW", "问：另测？答：47 V"),
            ("问：序号？答：026", "问：序号？答：026"),
        ]
        old, revised = ["\n".join(rows) for rows in zip(*pairs)]
        result = self.upload([SCAN], page_texts=json.dumps([dict(file=1, page=1, text=old)])).get_json()
        output = self.root / "output"
        previous = output / result["files"]["apkg"]
        ref = self.root / "历史.ankiref"
        ref.write_bytes(recover_reference([previous], compact=True)[0])

        def export(path, **extra):
            data = self.upload([SCAN], full_preview="1", update_answers="true", update_cloze_answers="true",
                               previous_pdf=(io.BytesIO(path.read_bytes()), path.name),
                               page_texts=json.dumps([dict(file=1, page=1, text=revised)]), **extra)
            self.assertEqual(data.status_code, 200, data.get_json())
            return data.get_json()

        for path in (previous, ref):
            data = export(path)
            stats = data["stats"]
            self.assertEqual((stats["previous_matches"], stats["answers_revised"], stats["cards_generated"]), (7, 6, 8))
            self.assertEqual((stats["review_revisions"], stats["decimal_revisions"]), (4, 4))
            self.assertEqual([n["index"] for n in data["preview"] if n.get("decimal_revision")], [0, 1, 2, 3])
            self.assertEqual(PackageIndex(output / data["files"]["apkg"]).guids, PackageIndex(path).guids)
            for value in ("−1.28", "-128V", "355 Hz", "31.4%", "0.47"):
                self.assertNotIn(value, str(data))
        selected = export(ref, export_indices="[3,4,5]")
        self.assertEqual(selected["stats"]["decimal_revisions"], 1)
        clean = export(ref, edits=json.dumps({"0": {"front": "测量？", "back": "−1.28 V"}}), export_indices="[0,4,5]")
        self.assertNotIn("review_revisions", clean["stats"])
        self.assertNotIn("decimal_revisions", clean["stats"])

        pdf, draft = self.root / "readings.pdf", self.root / "page.txt"
        pdf.write_bytes(synthetic_pdf([SCAN]))
        draft.write_text(revised, encoding="utf8")
        args = ["anki_gen.py", str(pdf), "--page-text", "1", "1", str(draft), "--previous-file", str(ref),
                "--update-answers", "--update-cloze-answers", "--check", "--changes-only", "--limit", "3"]
        log = io.StringIO()
        with patch.object(sys, "argv", args), redirect_stdout(log):
            self.assertEqual(main(), 0, log.getvalue())
        self.assertIn("3 条需对照旧题核对小数点位置", log.getvalue())
        self.assertNotIn("31.4%", log.getvalue())

    def test_long_dashes_in_scanned_exponents_prompt_comparison_with_a_negative_power(self):
        from core.page_checks import power_variants, symbol_checks

        for value in ("IOA—4", "IOA–4", "10^—4", "10^–4"):
            self.assertIn("10^−4", set(power_variants(value)))
            self.assertTrue(any("指数" in msg for msg in symbol_checks("Q: Small reading? A: " + value)))
        charges = set(power_variants("-1.6 x 10010 C"))
        self.assertIn("−1.6 × 10⁻¹⁹ C", charges)
        self.assertNotIn("1.6 × 10⁻¹⁹ C", charges)
        self.assertNotIn("10^−4", set(power_variants("10^-4")))
        self.assertFalse(symbol_checks("问：范围？答：10—14 m"))

    def test_zero_in_place_of_the_last_superscript_digit_still_needs_the_entire_previous_reading(self):
        from core.package_index import recover_reference

        pairs = [("10⁻⁶ m", "1000 m"), ("10⁻⁹ m", "1000m"), ("1.6 × 10⁻¹⁹ C", "1.6 x 10010 C"),
                 ("10^-16 kg", "10010 kg"), ("10⁻¹ m", "1001m"), ("10⁻⁶ m²", "1000m2"),
                 ("1001 m", "1000 m"), ("10⁻⁶ kg", "1000 m"), ("10⁻⁶ m", "10⁰ m"), ("10⁻¹⁸", "10010"),
                 ("1.7 × 10⁻¹⁹ C", "1.6 x 10010 C"), ("10⁻⁶ m", "1000 M")]

        def pages(version):
            rows = [f"问：题{i}？答：{p[version]}" for i, p in enumerate(pairs)]
            rows += ["距离 {{c2::" + ("10⁻⁶ m", "1000 m")[version] + "}}，标记 {{c5::保持}}"]
            return json.dumps([dict(file=1, page=1, text="\n".join(rows))])

        data = self.upload([SCAN], page_texts=pages(0)).get_json()
        pkg = self.root / "output" / data["files"]["apkg"]
        ref = self.root / "历史.ankiref"
        ref.write_bytes(recover_reference([pkg], compact=True)[0])
        for path in (pkg, ref):
            result = self.upload([SCAN], page_texts=pages(1), full_preview="1", update_answers="true",
                                 update_cloze_answers="true", previous_pdf=(io.BytesIO(path.read_bytes()), path.name))
            data = result.get_json()
            self.assertEqual((data["stats"]["previous_matches"], data["stats"]["power_revisions"]), (13, 7))
            self.assertEqual([n["index"] for n in data["preview"] if n.get("power_revision")], [0, 1, 2, 3, 4, 5, 12])
            self.assertNotIn("10010 C", str(data))

    def test_field_strength_rechecks_only_full_old_powers_even_with_scanned_spacing(self):
        from core.package_index import recover_reference

        original = ("问：电场强度？答：5.0 × 10⁻³ V/m\n电场 {{c2::5.0×10⁻³ V/m}}，方向 {{c5::北}}\n"
                    "问：场强？答：−5.0 × 10⁻³ V/m\n问：乘积？答：5.0 × 1003 V/m\n"
                    "问：系数？答：4.0 × 10⁻³ V/m\n问：单位？答：5.0×10⁻³ V")
        changed = ("问：电场强度？答：5.0 x 1003 V/m\n电场 {{c2::5.0 x 1003 V / m}}，方向 {{c5::北}}\n"
                   "问：场强？答：-5.0 x 1003 V/m\n问：乘积？答：5.0 x 1003 V/m\n"
                   "问：系数？答：5.0 x 1003 V/m\n问：单位？答：5.0 x 1003 V/m")

        def transcript(text):
            return json.dumps([dict(file=1, page=1, text=text)])

        old = self.upload([SCAN], page_texts=transcript(original)).get_json()
        package = self.root / "output" / old["files"]["apkg"]
        ref = self.root / "历史.ankiref"
        ref.write_bytes(recover_reference([package], compact=True)[0])
        for previous in (package, ref):
            def compare(**flags):
                return self.upload([SCAN], page_texts=transcript(changed), update_answers="true",
                                   update_cloze_answers="true", previous_pdf=(io.BytesIO(previous.read_bytes()),
                                                                             previous.name), **flags).get_json()
            data = compare()
            self.assertEqual(data["stats"]["answers_revised"], 6)
            self.assertEqual((data["stats"]["review_required"], data["stats"]["power_revisions"]), (3, 3))
            self.assertEqual([r["index"] for r in data["preview"] if r.get("power_revision")], [0, 1, 2])
            self.assertNotIn("1003", str(data))
            self.assertNotIn("10⁻³", str(data))
            self.assertNotIn("review_required", compare(export_indices="[3,4,5]")["stats"])

    def test_old_field_units_and_multiplication_can_have_spaces_on_either_side(self):
        from core.page_checks import power_variants

        def layouts(exponent):
            return {"5.0" + times + exponent + space + "V" + slash + "m"
                    for times in ("×", " ×", "× ", " × ", "x", " x", "x ", " x ")
                    for space in ("", " ") for slash in ("/", " /", "/ ", " / ")}

        prior = layouts("10⁻³")
        for scanned in layouts("1003"):
            with self.subTest(scanned=scanned):
                candidates = set(power_variants(scanned))
                self.assertFalse(prior - candidates)
                self.assertTrue(candidates.isdisjoint({"5.0 × 1003 V/m", "4.0 × 10⁻³ V/m", "5.0 × 10⁻³ V",
                                                       "5.0 × 10⁻³ mV/m", "5.0 × 10⁻³ V/M", "−5.0 × 10⁻³ V/m"}))
        for valid in layouts("10^-3"):
            self.assertTrue(prior.isdisjoint(power_variants(valid)))
        self.assertFalse(list(power_variants("5.0 x 10 0 3 V/m")))
        self.assertIn("−5.0 ×10⁻³ V /m", power_variants("-5.0x 1003 V/ m"))
        self.assertIn("3× 10⁻³ m/s²", power_variants("3 x 1003 m / s2"))

    def test_flat_or_misread_exponents_need_an_exact_old_power_before_warning(self):
        from core.package_index import PackageIndex, recover_reference

        pairs = [
            ("问：甲？答：10⁻³", "问：甲？答：1003"),
            ("问：乙？答：10⁴", "问：乙？答：104"),
            ("Q: Frequency? A: 3 × 10⁻³ Hz", "Q: Frequency? A: 3 x 1023 Hz"),
            ("问：面积？答：10² cm²", "问：面积？答：102 cm2"),
            ("问：电容？答：4.7 × 10⁻⁶ F", "问：电容？答：4.7 x 106 F"),
            ("问：读数？答：10^−4", "问：读数？答：IOA-4"),
            ("问：倍率？答：10^-4", "问：倍率？答：10^4"),
            ("频率 {{c2::3 × 10⁻³ Hz}}，级别 {{c5::甲}}", "频率 {{c2::3 x 1023 Hz}}，级别 {{c5::甲}}"),
            ("问：结果？答：10^-4", "问：结果？答：10⁴"),
            ("问：重量？答：1 × 10⁻³ kg", "问：重量？答：1 × 10 ^ 一 3 kg"),
            ("Q: Distance? A: 10⁻⁶ m", "Q: Distance? A: 10=6 m"),
            ("问：编号？答：2003", "问：编号？答：1003"),
            ("问：换单位？答：3 × 10⁻³ V", "问：换单位？答：3 x 1023 Hz"),
            ("问：系数？答：4 × 10⁻³ Hz", "问：系数？答：3 x 1023 Hz"),
            ("问：标准写法？答：10⁵", "问：标准写法？答：10^5"),
            ("问：体积？答：28 m³", "问：体积？答：28 m3"),
        ]
        old, current = ["\n".join(rows) for rows in zip(*pairs)]

        def pages(text):
            return json.dumps([dict(file=1, page=1, text=text)])

        before = self.upload([SCAN], page_texts=pages(old)).get_json()
        original = self.root / "output" / before["files"]["apkg"]
        ref = self.root / "历史.ankiref"
        ref.write_bytes(recover_reference([original], compact=True)[0])
        for previous in (original, ref):
            def export(**options):
                return self.upload([SCAN], page_texts=pages(current), full_preview="1",
                                   previous_pdf=(io.BytesIO(previous.read_bytes()), previous.name),
                                   update_answers="true", update_cloze_answers="true", **options).get_json()

            result = export()
            stats = result["stats"]
            self.assertEqual((stats["previous_matches"], stats["cards_generated"]), (16, 17))
            self.assertEqual((stats.get("power_revisions"), stats.get("review_revisions")), (11, 11))
            self.assertEqual([i for i, row in enumerate(result["preview"]) if row.get("power_revision")], list(range(11)))
            self.assertEqual(PackageIndex(self.root / "output" / result["files"]["apkg"]).guids, PackageIndex(ref).guids)
            for value in ("1003", "10⁻³", "1023 Hz", "IOA-4"):
                self.assertNotIn(value, str(result))
            checked = export(export_indices="[0,11,12]", edits=json.dumps({"0": dict(front="甲？", back="10⁻³")}))
            self.assertNotIn("review_revisions", checked["stats"])
            self.assertNotIn("power_revisions", checked["stats"])

        pdf, draft = self.root / "讲义.pdf", self.root / "补录.txt"
        pdf.write_bytes(synthetic_pdf([SCAN]))
        draft.write_text(current, encoding="utf8")
        args = ["anki_gen.py", str(pdf), "--page-text", "1", "1", str(draft), "--previous-file", str(ref),
                "--update-answers", "--update-cloze-answers", "--check", "--changes-only", "--limit", "3"]
        log = io.StringIO()
        with patch.object(sys, "argv", args), redirect_stdout(log):
            self.assertEqual(main(), 0, log.getvalue())
        self.assertIn("3 条需对照旧题核对 10 的上标和指数正负号", log.getvalue())
        self.assertNotIn("1023 Hz", log.getvalue())

    def test_negative_temperature_review_allows_spacing_and_equivalent_units_but_not_another_scale(self):
        from core.package_index import recover_reference

        pairs = [
            ("−18 °C", "18℃"), ("−18℃", "18 °C"), ("−40 °F", "40℉"), ("40℉", "− 40°F"),
            ("−18℃", "- 180C"), ("− 18 °C", "-180C"), ("− 40℉", "-400 F"), ("−40 °F", "一 40 0F"),
            ("−18 ℃", "18"), ("−18℃", "180C"), ("−40°F", "− 40"), ("± 0.5 °C", "±0.5 oc"),
            ("−1.8℃", "-18 °C"), ("− 4.0 °F", "-40℉"),
            ("−18℃", "18 ℉"), ("−18℃", "19 °C"), ("−18℃", "-18 °C"), ("−40 °F", "− 40℉"),
            ("−18℃", "180F"), ("18 C", "180C"), ("18 °C", "18℃"), ("−18℃", "1 8 0C"),
        ]

        def rows(version):
            return "\n".join(("问：测点%s？答：%s" if i % 2 == 0 else "测点%s {{c2::%s::读数}}")
                             % (chr(65 + i), pair[version]) for i, pair in enumerate(pairs))

        def upload(version, **options):
            return self.upload([SCAN], page_texts=json.dumps([dict(file=1, page=1, text=rows(version))]),
                               full_preview="1", **options).get_json()

        package = self.root / "output" / upload(0)["files"]["apkg"]
        ref = self.root / "温度.ankiref"
        ref.write_bytes(recover_reference([package], compact=True)[0])
        for prior in (package, ref):
            def export(**options):
                return upload(1, previous_pdf=(io.BytesIO(prior.read_bytes()), prior.name),
                              update_answers="true", update_cloze_answers="true", **options)

            result = export()
            self.assertEqual(result["stats"]["answers_revised"], len(pairs))
            for key, group in (("reading", range(4)), ("temperature", range(4, 12)), ("decimal", range(12, 14))):
                self.assertEqual([p["index"] for p in result["preview"] if p.get(key + "_revision")], list(group))
            self.assertFalse(any(p.get("review_revision") for p in result["preview"][14:21]))
            for private in ("−18", "180C", "40℉", "0.5 oc"):
                self.assertNotIn(private, str(result))
            clean = export(export_indices="[0,16]", edits=json.dumps({"0": dict(front="测点A？", back="−18 °C")}))
            self.assertNotIn("review_revisions", clean["stats"])

    def test_temperature_revisions_need_the_complete_previous_reading_for_ambiguous_numbers(self):
        from core.package_index import PackageIndex, recover_reference

        old = ("Q: Reading? A: 30°C\n问：甲？答：−40 °F\n乙 {{c2::5 ℃::读数}} 与 {{c9::一}}\n"
               "问：丙？答：21 ℉\n问：丁？答：-20°C\n问：戊？答：0℃\n问：己？答：−5 to +10 °C\n问：差值？答：± 0.5 °C\n"
               "问：庚？答：300 C\n问：辛？答：30 °C\n问：壬？答：10 °C\n问：癸？答：30 °C")
        raw = ("Q: Reading? A: 300C\n问：甲？答：-400F\n乙 {{c2::5 C::读数}} 与 {{c9::一}}\n"
               "问：丙？答：21F\n问：丁？答：−20\n问：戊？答：OOC\n问：己？答：—5 to +10 oc\n问：差值？答：± 0.5 oc\n"
               "问：庚？答：300C\n问：辛？答：31 C\n问：壬？答：10 ℃\n问：癸？答：300 F")
        prior = self.client.post("/upload", data={"text": old}).get_json()
        package = self.root / "output" / prior["files"]["apkg"]
        ref = self.root / "累计.ankiref"
        ref.write_bytes(recover_reference([package], compact=True)[0])
        for previous in (package, ref):
            def export(**options):
                return self.upload([SCAN], page_texts=json.dumps([dict(file=1, page=1, text=raw)]), full_preview="1",
                                   previous_pdf=(io.BytesIO(previous.read_bytes()), previous.name),
                                   update_answers="true", update_cloze_answers="true", **options).get_json()

            result = export()
            stats = result["stats"]
            self.assertEqual((stats["answers_revised"], stats["temperature_revisions"], stats["review_revisions"]),
                             (12, 8, 8))
            self.assertEqual([i for i, row in enumerate(result["preview"]) if row.get("temperature_revision")],
                             list(range(8)))
            self.assertEqual(PackageIndex(self.root / "output" / result["files"]["apkg"]).guids, PackageIndex(ref).guids)
            self.assertNotIn("300C", str(result))
            self.assertNotIn("30°C", str(result))
            clean = export(export_indices="[0,8,9]", edits=json.dumps({"0": dict(front="Reading?", back="30°C")}))
            self.assertNotIn("temperature_revisions", clean["stats"])
            self.assertNotIn("review_revisions", clean["stats"])

        pdf, draft = self.root / "问答.pdf", self.root / "补录.txt"
        pdf.write_bytes(synthetic_pdf([SCAN]))
        draft.write_text(raw, encoding="utf8")
        args = ["anki_gen.py", str(pdf), "--page-text", "1", "1", str(draft), "--previous-file", str(ref),
                "--update-answers", "--update-cloze-answers", "--check", "--changes-only", "--limit", "3"]
        log = io.StringIO()
        with patch.object(sys, "argv", args), redirect_stdout(log):
            self.assertEqual(main(), 0, log.getvalue())
        self.assertIn("3 条需对照旧题核对温度单位和度数符号", log.getvalue())
        self.assertNotIn("300C", log.getvalue())

    def test_transcript_review_uses_final_notes_independently_of_neighbors(self):
        prior = "问：Room area? 答：20 m²\n问：功率？答：150 mW"
        for tail, expected in [("", 1), ("\n问：功率？答：200 W", 1), ("\n问：功率？答：150 mw", 2)]:
            text = "问：Room area? 答：20 m" + tail
            summary = self.client.post("/pdf/check-text", data={"text": text}).get_json()
            self.assertIn("单位中的上标", str(summary))
            data = self.upload([SCAN], previous_pdf=(io.BytesIO(prior.encode()), "old.txt"),
                               update_answers="true", page_texts=json.dumps([dict(file=1, page=1, text=text)])).get_json()
            self.assertEqual(data["stats"]["review_revisions"], expected)
            self.assertTrue(data["preview"][0]["review_revision"])

    def test_damaged_chinese_answer_colon_locates_the_detached_scan_without_filling_it(self):
        def check(text):
            return self.client.post("/pdf/check-text", data=dict(text=text)).get_json()

        for question, value, hint in (("直角", "90 。", "角度"), ("体积", "28 m3", "上标")):
            for gap in ("\n", "\n\n"):
                sample = f"问：{question}是多少？答 ．{gap}． {value}"
                result = check(sample)
                self.assertEqual((result["notes"], result["cards"]), (0, 0))
                self.assertEqual(result["fragment_ranges"], {"1": 1 + len(gap)})
                self.assertTrue(any("答标" in msg and hint in msg for msg in result["symbols"]))
                self.assertNotIn(value, str(result))
        text = "问：体积是多少？答 ．\n\n· 28 m3"
        self.assertEqual(check(text)["fragment_ranges"], {"1": 3})
        for invalid in (text.replace("答", "A"), text.replace("体积", "型号"),
                        text.replace("m3", "m2"), text.replace("· ", "·"),
                        text.replace("\n\n", "\n\n\n"), text.replace("\n\n", "\n题注\n"),
                        text.replace(" 28", "\t28"), "问：上题？\n" + text,
                        text + "\n答案：正确", text + "\nB. 19 m3", text + "\n\nb · 19 m3"):
            self.assertNotIn("fragment_ranges", check(invalid), invalid)
        separate = self.client.post("/pdf/check-texts", data={"text": text.split("\n\n")}).get_json()
        self.assertTrue(all("fragment_ranges" not in row for row in separate["checks"]))

    def test_check_page_text_locates_broken_readings_without_guessing_a_choice_or_changing_answers(self):
        def check(text, **opts):
            return self.client.post("/pdf/check-text", data=dict(text=text, **opts)).get_json()

        samples = (("Q: Charge?", "1.6 x C", "乘号"), ("Q: Volume?", "28 rn3", "上标"),
                   ("Q: ModeI?", "1 OA", "型号"), ("Q: Model?", "1 OA", "型号"))
        for title, value, message in samples:
            for gap in (" ", "\n", "\n\n"):
                result = check("01\n\n" + title + gap + "A. " + value + "\n\n核对要点")
                self.assertEqual(result["notes"], 0)
                self.assertEqual(result["fragment_ranges"], {"3": 3 + gap.count("\n")})
                self.assertTrue(any(message in k and 3 in rows for k, rows in result["symbols"].items()))
                self.assertNotIn(value, str(result))
        for row in ("Q: Charge?\n\nA: 1.6 x C", "问：体积？\n\n答：28 rn3"):
            self.assertEqual(check(row)["fragment_ranges"], {"1": 3})
        broken = "Q: Volume?\n\nA. 28 rn3"
        for value in ("Q: Volume?\n\nA. 28 m³", "Q: Model?\n\nA. 10A", "Q: Model?\n\nA. 28 rn3",
                      "Q: Model volume?\n\nA. 28 rn3", "Q: Charge?\n\nA. 1.6 × 10⁻¹⁹ C",
                      "Q: Charge?\n\nA. 1.6 x C\n\nB. 1.8 x C", broken + "\n答案：A",
                      broken + "\n\nb. 10 m³", broken + "\nB · 10 m³", broken + "\nB 10 m³",
                      broken.replace("A.", "B."), broken.replace("A.", "A.\t"),
                      broken.replace("\n\n", "\n\n\n"), broken.replace("\n\n", "\n02\n"),
                      "Q: Test?\n\n" + broken, "Q: A?\nQ: B?\nA: 2\nA: 5\n\n" + broken):
            self.assertNotIn("fragment_ranges", check(value), value)
        result = self.client.post("/pdf/check-texts", data={"text": ["Q: Charge?", "A. 1.6 x C"]}).get_json()
        self.assertTrue(all("fragment_ranges" not in row for row in result["checks"]))

    def test_separated_blank_fragments_only_offer_complete_same_page_repair(self):
        def report(text, **options):
            return self.client.post("/pdf/check-text", data=dict(options, text=text)).get_json()

        first = "Probe A:\n\nand\n\n. A: 12; 14"
        second = "Probe E:\n\nand\n\n. A: 7"
        text = "问：首题？答：原答\n" + first + "\n\n" + second
        result = report(text)
        self.assertEqual((result["notes"], result["cards"]), (1, 1))
        self.assertEqual(result["split_blanks"], {"6": {"first": 2, "fillable": True},
                                                  "12": {"first": 8, "fillable": False}})
        self.assertNotIn("12; 14", str(result))
        self.assertNotIn("Probe", str(result))
        self.assertEqual(report("Q: Values\n\nand\n\nand\n\nA: 1; 2; 3")["split_blanks"],
                         {"7": {"first": 1, "fillable": True}})
        for invalid in ("12; 14; 16", "12; 14 A: extra", "12; {{c1::14}}"):
            groups = report(first.replace("12; 14", invalid)).get("split_blanks", {})
            self.assertFalse(any(group["fillable"] for group in groups.values()))
        for invalid in ("Probe A:\n\nand", ". A: 12; 14", first.replace("and", "B. option"),
                        first.replace("\n\nand", "\nnext row\nand"), first.replace("Probe A:", "Summary")):
            self.assertNotIn("split_blanks", report(invalid))
        results = self.client.post("/pdf/check-texts", data={"text": ["Probe A:\n\nand", ". A: 12; 14"]}).get_json()
        self.assertTrue(all("split_blanks" not in row for row in results["checks"]))

    def test_unmarked_scanned_glosses_warn_on_mixed_pages_without_pairing_or_disclosing_them(self):
        first = "问：课次？答：第七课\n"
        text = first + "  bank?  \n  河岸\nNew York？\n纽约\n02 / 02"
        report = self.client.post("/pdf/check-text", data={"text": text, "bidirectional": "true"}).get_json()
        self.assertEqual((report["notes"], report["cards"]), (1, 2))
        self.assertEqual(report["word_marks"], [2, 4])
        self.assertNotIn("河岸", str(report))
        self.assertNotIn("纽约", str(report))
        damaged = first + "CO 《 or ？\n颜色\n01 / 02"
        report = self.client.post("/pdf/check-text", data={"text": damaged}).get_json()
        self.assertEqual(list(report["issues"].values()), [[2]])
        self.assertIn("单词", str(report))
        self.assertNotIn("word_marks", report)
        rows = [dict(file=1, page=i, text=t) for i, t in enumerate((damaged, text), 1)]
        data = self.upload([SCAN, SCAN], page_texts=json.dumps(rows)).get_json()
        row, = data["stats"]["files"]
        self.assertEqual(row["page_issues"]["questions"], [1, 2])
        self.assertEqual(row["issue_count"], 3)
        self.assertEqual(data["stats"]["notes_generated"], 1)
        self.assertNotIn("河岸", str(data))
        self.assertNotIn("颜色", str(data))

    def test_no_word_repair_for_separate_lines_choices_measurements_or_other_answers(self):
        for section in ("bank?\n\n河岸", "bank?\n答：河岸", "bank?\n河岸\n答：银行", "Which?\n甲\n乙",
                        "问：首题？\nbank?\n河岸", "Which?\n选项甲", "Value?\n4.7 kΩ", "Grade?\n第二章",
                        "Which?\n讨论题", "bank?\n{{c1::河岸}}", "bank?\n河岸\n\nA: test"):
            with self.subTest(section=section):
                text = "问：课次？答：第七课\n" + section
                report = self.client.post("/pdf/check-text", data={"text": text}).get_json()
                self.assertNotIn("word_marks", report)

    def test_named_probe_blanks_keep_page_counts_and_ocr_warnings_without_borrowing_other_pages(self):
        rows = ["Q: Voltage A: ___ V. A: 2O", "问：电压 B：＿＿＿ V。答：2O",
                "1. Probe Ｈ: ___ and ___. Answer: 12; 14", "Probe A: ___ and ___.", "Answer: 12; 14"]
        reports = self.client.post("/pdf/check-texts", data={"text": rows}).get_json()["checks"]
        self.assertEqual([(r["notes"], r["cards"]) for r in reports], [(1, 1), (1, 1), (1, 2), (0, 0), (0, 0)])
        for report in reports[:2]:
            self.assertEqual(list(report["symbols"].values()), [[1]])
        for report in reports[-2:]:
            self.assertEqual(list(report["issues"].values()), [[1]])
        self.assertNotIn("2O", str(reports))
        self.assertNotIn("12; 14", str(reports))

    def test_check_units_after_blanks_and_keep_the_answer_line_for_each_measurement(self):
        text = ("问：电压 ___ V。答：1 5\n问：长度 ___ 厘米。\n答：2O\n"
                "问：质量 ___ g。答：1 200\n海拔{{c1::3OO}}米\n功率为{{c1::150 mw}}\n"
                "问：面积 ___ m。答：15\n问：编号 ___ m。答：1 5\nQ: Voltage ___ V. A: 15\n"
                "问：电流为 ___ mA，电压为 ___ V。答：2O、3 5\n问：容量 ___ 毫升。答：1 8\n"
                "问：流量 ___ 升。答：2O\n速度{{c1::15::1 5}} m/s。")
        report = self.client.post("/pdf/check-text", data={"text": text}).get_json()
        self.assertEqual(report["notes"], 12)
        self.assertEqual(set(map(tuple, report["symbols"].values())),
                         {(1, 10, 11), (3, 5, 10, 12), (6,), (7,)})
        good = ("问：面积{{c1::2 m}}²。\n体积{{c1::3 cm}}³。\n加速度{{c1::10 m/s}}²。\n"
                "问：代码 ___ V。答：1 5\n问：质量 ___ 克。答：1 200")
        self.assertNotIn("symbols", self.client.post("/pdf/check-text", data={"text": good}).get_json())
        for word in ("2O", "3OO", "150 mw", "3 5"):
            self.assertNotIn(word, str(report))

    def test_review_ocr_cloze_revisions_again_after_corrections_and_selection(self):
        old = "问：路线 ___ 千米。答：12\n问：流量 ___ 升。答：20\n电压{{c1::15::电表}} V\n问：正常 ___ 克。答：20"
        text = old.replace("12", "1 2").replace("20\n", "2O\n").replace("15", "1 5").replace("答：20", "答：21")
        prior = self.client.post("/upload", data={"text": old}).get_json()
        package = self.root / "output" / prior["files"]["apkg"]

        def export(**options):
            return self.upload([SCAN], previous_pdf=(io.BytesIO(package.read_bytes()), "旧版.apkg"),
                               update_cloze_answers="true", page_texts=json.dumps([dict(file=1, page=1, text=text)]),
                               **options).get_json()

        result = export()
        self.assertEqual((result["stats"]["answers_revised"], result["stats"]["review_revisions"]), (4, 3))
        self.assertEqual([c["index"] for c in result["preview"] if c.get("review_revision")], [0, 1, 2])
        for value in ("1 2", "2O", "1 5", "电表"):
            self.assertNotIn(value, str(result))
        subset = export(export_indices="[3]")
        self.assertEqual(subset["stats"]["answers_revised"], 1)
        self.assertNotIn("review_revisions", subset["stats"])
        fixed = export(edits=json.dumps({"0": None, "1": {"front": "流量 {{c1::25}} 升。", "back": ""},
                                          "2": {"front": "电压{{c1::15::电表}} V", "back": ""}}))
        self.assertEqual(fixed["stats"]["answers_revised"], 2)
        self.assertNotIn("review_revisions", fixed["stats"])

    def test_revision_alerts_only_include_suspicious_changes_in_this_export(self):
        old = "Q: Same? A: kept\nQ: Other? A: original\nQ: Speed? A: 150 km/h\nQ: Result? A: 56÷7=8"
        text = old.replace("original", "new").replace("150 km/h", "1 50 km/h").replace("÷", "+")
        prior = self.client.post("/upload", data={"text": old}).get_json()
        package = self.root / "output" / prior["files"]["apkg"]

        def export(**options):
            return self.upload([SCAN], previous_pdf=(io.BytesIO(package.read_bytes()), "v1.apkg"),
                               update_answers="true", page_texts=json.dumps([dict(file=1, page=1, text=text)]),
                               **options).get_json()

        data = export()
        self.assertEqual(data["stats"]["answers_revised"], 3)
        self.assertEqual(data["stats"]["review_revisions"], 2)
        self.assertEqual([row["index"] for row in data["preview"] if row.get("review_revision")], [2, 3])
        self.assertNotIn("56+7=8", str(data))
        for options in (dict(card_limit=2), dict(export_indices="[1]"),
                        dict(edits=json.dumps({"2": None, "3": {"front": "Result?", "back": "56/7=8"}}))):
            subset = export(**options)
            self.assertGreater(subset["stats"]["answers_revised"], 0)
            self.assertNotIn("review_revisions", subset["stats"])
            self.assertFalse(any(row.get("review_revision") for row in subset["preview"]))

        pdf, draft = self.root / "input.pdf", self.root / "page.txt"
        pdf.write_bytes(synthetic_pdf([SCAN]))
        draft.write_text(text, encoding="utf8")
        for flags, warning in [([], "本次收录序号 3、4"), (["--changes-only", "--limit", "2"], "本次收录序号 2"),
                               (["--changes-only", "--limit", "1"], None)]:
            args = ["anki_gen.py", str(pdf), "--page-text", "1", "1", str(draft), "--previous-file", str(package),
                    "--update-answers", "--check", *flags]
            out = io.StringIO()
            with patch.object(sys, "argv", args), redirect_stdout(out):
                self.assertEqual(main(), 0, out.getvalue())
            messages = [line for line in out.getvalue().splitlines() if "答案修订仍有字符疑点" in line]
            self.assertEqual(len(messages), int(bool(warning)))
            if warning:
                self.assertIn(warning + "。", messages[0])
            self.assertNotIn("56+7=8", out.getvalue())

    def test_raw_pdf_revisions_require_unique_matching_sources_when_either_batch_has_multiple_pdfs(self):
        from core.package_index import PackageIndex, pdf_name_key

        bank = "问：bank？答：银行\n词义 {{c2::银行}} 和 {{c5::金融机构}}。"
        shore = bank.replace("银行", "河岸").replace("金融机构", "河边")
        loan, river = "问：loan？答：贷款", "问：river？答：河流"
        a, b = "金融.pdf", "地理.pdf"
        old = [(a, bank + "\n" + loan), (b, river)]
        changed = [(b, shore + "\n" + river), (a, loan)]

        def materials(rows):
            return ([(io.BytesIO(synthetic_pdf([SCAN])), name) for name, _ in rows],
                    json.dumps([dict(file=i, page=1, text=text) for i, (_, text) in enumerate(rows, 1)]))

        def generate(rows, previous=old, **options):
            files, texts = materials(rows)
            prior, past = materials(previous)
            response = self.upload([SCAN], file=files, page_texts=texts, previous_pdf=prior,
                                   previous_page_texts=past, full_preview="1", update_answers="true",
                                   update_cloze_answers="true", bidirectional="true", **options)
            self.assertEqual(response.status_code, 200, response.get_json())
            return response.get_json()

        data = generate(changed)
        self.assertEqual((data["stats"]["previous_matches"], data["stats"]["other_pdf_answers"],
                          data["stats"]["answers_revised"]), (2, 2, 0))
        self.assertEqual([row.get("other_pdf", False) for row in data["preview"]], [True, True, False, False])
        part = generate(changed, edits=json.dumps({"0": {"front": "bank？", "back": "岸边"}}),
                        export_indices="[0]")
        self.assertEqual((part["stats"]["other_pdf_answers"], part["stats"]["cards_generated"]), (1, 2))
        package = PackageIndex(self.root / "output" / part["files"]["apkg"])
        self.assertEqual(package.pdf_sources, dict.fromkeys(package.guids, pdf_name_key(b)))
        for before, after in ((old, [(b, shore)]), ([(a, bank)], changed),
                              ([(a, bank), (a, river)], [(a, shore)]), (old, [(a, shore), (a, river)])):
            with self.subTest(before=before, after=after):
                stats = generate(after, before)["stats"]
                self.assertEqual((stats["other_pdf_answers"], stats["answers_revised"]), (2, 0))
        for before, after in ((old, [(b, river), (a, shore)]), (old, [(a, shore)]),
                              ([(a, bank)], [(b, river), (a, shore)])):
            stats = generate(after, before)["stats"]
            self.assertEqual(stats["answers_revised"], 2)
            self.assertNotIn("other_pdf_answers", stats)
        exact = generate([(b, bank)])["stats"]
        self.assertEqual(exact["previous_matches"], 2)
        self.assertNotIn("other_pdf_answers", exact)

    def test_raw_pdf_cross_page_revisions_keep_explicit_matches_but_warn_until_separated(self):
        bank = "问：bank？答：银行\n词义 {{c2::银行}} 和 {{c5::金融机构}}。"
        river = bank.replace("银行", "河岸").replace("金融机构", "河边")
        pdf = synthetic_pdf([SCAN, SCAN])

        def generate(page, text, **extra):
            return self.upload([SCAN, SCAN], previous_pdf=(io.BytesIO(pdf), "旧名.pdf"),
                               previous_page_texts=json.dumps([dict(file=1, page=1, text=bank)]),
                               previous_pages="1", page_texts=json.dumps([dict(file=1, page=page, text=text)]),
                               pages=str(page), update_answers="true", update_cloze_answers="true",
                               bidirectional="true", full_preview="1", **extra).get_json()

        for options in ({}, {"edits": json.dumps({"0": {"front": "bank？", "back": "河岸旁"}})}):
            data = generate(2, river, **options)
            stats = data["stats"]
            self.assertEqual((stats["previous_matches"], stats["answers_revised"], stats["cross_page_revisions"],
                              stats["review_required"], stats["cards_generated"]), (2, 2, 2, 2, 4))
            self.assertEqual([row["old_pdf_page"] for row in data["preview"]], [1, 1])
            self.assertNotIn("银行", str(data))
        part = generate(2, river, export_indices="[1]")
        self.assertEqual((part["stats"]["cross_page_revisions"], part["stats"]["review_required"]), (1, 1))
        kept = generate(2, river, edits="{}", separate_answers="[0,1]")
        self.assertEqual((kept["stats"]["previous_matches"], kept["stats"]["separate_answers"]), (0, 2))
        for data in (kept, generate(1, river), generate(2, bank)):
            self.assertNotIn("cross_page_revisions", data["stats"])
            self.assertNotIn("review_required", data["stats"])
            self.assertFalse(any("old_pdf_page" in row for row in data["preview"]))

    def test_packaged_pdf_cross_page_revisions_still_need_review_when_old_page_has_other_questions(self):
        from core.package_index import recover_reference

        old = b"BT /F 14 Tf 20 550 Td (Q: Bank? A: Money) Tj 0 -50 Td (Word {{c2::finance}}.) Tj ET"
        new = old.replace(b"Money", b"River").replace(b"finance", b"shore")
        with patch("core.anki_exporter.time", return_value=1759900000):
            initial = self.upload([old, QA]).get_json()
        package = self.root / "output" / initial["files"]["apkg"]
        reference = self.root / "恢复.ankiref"
        reference.write_bytes(recover_reference([package], compact=True)[0])
        pdf = self.root / "讲义.pdf"
        pdf.write_bytes(synthetic_pdf([QA, new]))

        def compare(pages, prior, **options):
            response = self.upload(pages, previous_pdf=(io.BytesIO(prior.read_bytes()), prior.name),
                                   full_preview="1", update_answers="true", update_cloze_answers="true", **options)
            self.assertEqual(response.status_code, 200, response.get_json())
            return response.get_json()

        for prior, label in [(package, "旧卡包"), (reference, "累计对照")]:
            moved = compare([QA, new], prior)
            stats = moved["stats"]
            self.assertEqual((stats["cross_page_revisions"], stats["review_required"], stats["answers_revised"]),
                             (2, 2, 2))
            self.assertEqual([n.get("old_pdf_page") for n in moved["preview"]], [None, 1, 1])
            self.assertNotIn("Money", str(moved))
            self.assertNotIn("finance", str(moved))
            selected = compare([QA, new], prior, export_indices="[2]")
            self.assertEqual(selected["stats"]["review_required"], 1)
            separate = compare([QA, new], prior, edits="{}", separate_answers="[1,2]")
            self.assertEqual(separate["stats"]["separate_answers"], 2)
            for data in (separate, compare([new, QA], prior), compare([QA, old], prior)):
                self.assertNotIn("review_required", data["stats"])
                self.assertFalse(any("old_pdf_page" in row for row in data["preview"]))
            args = ["anki_gen.py", str(pdf), "--previous-file", str(prior), "--update-answers",
                    "--update-cloze-answers", "--changes-only", "--limit", "1", "--check"]
            with patch.object(sys, "argv", args), redirect_stdout(io.StringIO()) as output:
                self.assertEqual(main(), 0)
            self.assertIn(f"1 条按{label}跨页改答，本次收录序号 1（旧第 1 页，本次第 2 页）", output.getvalue())
            self.assertNotIn("Money", output.getvalue())
            self.assertNotIn("River", output.getvalue())

    def test_cli_cross_page_revision_reports_selected_positions_and_both_pages_without_answers(self):
        source = self.root / "book.pdf"
        a = b"BT /F 14 Tf 20 540 Td (Q: Bank? A: Money) Tj 0 -50 Td (Word {{c2::finance}} and {{c5::cash}}.) Tj ET"
        b = b"BT /F 14 Tf 20 540 Td (Q: Bank? A: River) Tj 0 -50 Td (Word {{c2::shore}} and {{c5::water}}.) Tj ET"
        source.write_bytes(synthetic_pdf([a, b]))
        args = ["anki_gen.py", str(source), "--previous-file", str(source), "--previous-pages", "1", "--pages", "2",
                "--update-answers", "--update-cloze-answers", "--changes-only", "--check", "--limit", "1"]
        output = io.StringIO()
        with patch.object(sys, "argv", args), redirect_stdout(output):
            self.assertEqual(main(), 0)
        self.assertIn("1 条按原材料跨页改答，本次收录序号 1（旧第 1 页，本次第 2 页）", output.getvalue())
        self.assertNotIn("Money", output.getvalue())
        self.assertNotIn("River", output.getvalue())

    def test_web_revision_reuses_previous_pdf_with_different_page_text_and_page_number(self):
        data = self.upload([QA, SCAN], pages="2", previous_pdf=(io.BytesIO(synthetic_pdf([SCAN])), "讲义.pdf"),
                           page_texts=json.dumps([dict(file=1, page=2, text="问：题目？答：修订")]),
                           previous_page_texts=json.dumps([dict(file=1, page=1, text="问：题目？答：原答")]),
                           update_answers="true").get_json()
        self.assertEqual(data["stats"]["previous_matches"], 1)
        self.assertEqual(data["stats"]["answers_revised"], 1)
        self.assertNotIn("原答", str(data))
        self.assertNotIn("修订", str(data))

    def test_cli_replacement_order_uses_all_materials_and_separate_previous_numbering(self):
        old, new = self.root / "旧.pdf", self.root / "新.pdf"
        old.write_bytes(synthetic_pdf([SCAN]))
        new.write_bytes(synthetic_pdf([SCAN, SCAN]))
        answer = self.root / "整页.txt"
        answer.write_text("问：这是哪一题？答：首题", encoding="utf-8-sig")
        extra = self.root / "附带.txt"
        extra.write_text("问：另一题？答：另一答案", encoding="utf8")
        output = io.StringIO()
        cmd = ["anki_gen.py", str(extra), str(new), "--output-dir", str(self.root / "output"),
               "--page-text", "2", "2", str(answer), "--previous-file", str(old),
               "--previous-page-text", "1", "1", str(answer), "--changes-only", "--format", "all"]
        with patch.object(sys, "argv", cmd), redirect_stdout(output):
            self.assertEqual(main(), 0)
        self.assertIn("旧版对照匹配 1 条", output.getvalue())
        path, = (self.root / "output").glob("*.json")
        self.assertEqual([r["front"] for r in json.loads(path.read_text("utf8"))], ["另一题？"])

    def test_skipped_pdf_questions_link_to_selected_pages_once_without_duplicating_sparse_pages(self):
        twice = INCOMPLETE + INCOMPLETE.replace(b"455", b"420")
        pages = [QA + INCOMPLETE, SCAN + twice, twice, twice]
        data = self.upload(pages, pages="1-3").get_json()
        row, = data["stats"]["files"]
        self.assertEqual(row["issue_count"], 5)
        self.assertEqual(row["page_issues"], {"sparse": [2], "questions": [1, 3]})
        self.assertNotIn("Largest", str(data))
        self.assertNotIn("Rome", str(data))
        self.assertEqual(self.upload([twice]).get_json()["pdf_issues"][0]["page_issues"], {"questions": [1]})

    def test_page_text_is_explicit_and_independent_of_other_failed_pages_and_ocr(self):
        pdf = synthetic_pdf([BROKEN, QA + INCOMPLETE, SCAN])

        def read(number):
            response = self.client.post("/pdf/page-text", data={
                "file": (io.BytesIO(pdf), "原件.pdf"), "page": str(number), "card_types": "qa"})
            response.request.input_stream.close()
            self.assertFalse(any((self.root / "uploads").glob("*")))
            self.assertFalse(any((self.root / "output").glob("*")))
            return response

        with fail_marked_pages(), patch("web.app.ocr.recognize_page") as engine:
            response = read(2)
            self.assertTrue(response.cache_control.no_store)
            data = response.get_json()
            self.assertEqual(data["text"], "Q: Capital of Italy? A: Rome\nQ: Largest planet?")
            self.assertEqual(list(data["check"]["issues"].values()), [[2]])
            for n, reason in [(0, "页码"), (1, "无法读取"), (3, "没有可提取"), (4, "没有第 4 页")]:
                response = read(n)
                self.assertEqual(response.status_code, 400 if not n else 422)
                self.assertIn(reason, response.get_json()["error"])
                self.assertNotIn("内部错误", str(response.get_json()))
            engine.assert_not_called()
        with patch.object(Page, "extract_text", return_value="题" * 100001):
            self.assertEqual(read(2).status_code, 422)

    def test_stacked_questions_never_borrow_the_first_answer_from_the_next_row(self):
        samples = [
            "问：首都在哪里？\n问：一年几个月？\n答：私密地名\n答：十二",
            "问：首都在哪里？ 问：一年几个月？\n答案：私密地名    答案：十二",
            "问：首都在哪里？问：一年几个月？\n答：私密地名答：十二",
            "首都在哪里？\n一年几个月？\n答：私密地名\n答案 · 十二",
            "Question: Capital?\nQuestion: Months?\nAnswer: Private\nAnswer: Twelve",
            "问：首都？\n问：月份？\n答：私密地名\n：十二",
            "问：首都？\n问：月份？\n答：私密地名\n答. 私密内容是不可公开的定义",
            "Q: City?\nQ: Months?\nA: Private\nAnswer. Twelve",
            "Q: City?\nQ: Months?\nAnswer: Private\nA. Twelve",
            "问：首都？ 问：月份？\n答：私密地名   答. 十二",
            "问：首都？ 问：月份？\n答：私密地名   ：十二",
            "Q: City? Q: Months?\nA: Private   Answer. Twelve",
            "填空：太阳系有___颗行星。\n填空：一年有___个月。\n答案：八\n答案：十二",
            "问：首都？\n问：月份___？\n答案：私密地名\n答案：十二",
            "判断：太阳是行星。\n判断：地球是行星。\n答：错\n答：对",
            "判断：太阳是行星。\n问：月份？\n答：错\n答：十二",
        ]
        for raw in samples:
            text = raw + "\n问：保留？答：是"
            report = self.client.post("/pdf/check-text", data={"text": text}).get_json()
            self.assertEqual((report["notes"], report["cards"]), (1, 1), report)
            self.assertIn("可能串栏", str(report["issues"]))
            self.assertNotIn("私密", str(report))
            self.assertNotIn("Private", str(report))
            pages = json.dumps([dict(file=1, page=1, text=text)])
            data = self.upload([SCAN], page_texts=pages, format="all").get_json()
            self.assertIn("可能串栏", data["issue_report"])
            output = (self.root / "output" / data["files"]["flashcards"]).read_text("utf8")
            self.assertEqual([row["back"] for row in json.loads(output)], ["是"])

    def test_detached_answers_after_empty_markers_never_replace_an_old_answer(self):
        old = self.client.post("/upload", data={"text": "Q: Frequency? A: 150 kHz"}).get_json()
        path = self.root / "output" / old["files"]["apkg"]
        for block in ("Q: Difference? A:\nQ: Resistance? A:\nQ: Frequency? A:\n15 OF\n150 Q\n150 kHz",
                      "Q1: Difference? A1:\nQ2: Frequency? A2:\n15 OF\n150 kHz",
                      "Q1. Difference?\nA1:\nQ2. Frequency?\nA2:\n15 OF\n150 kHz",
                      "问：首都？答：\n问：月份？答：\n私密地名\n十二",
                      "问：首都？\n答案：\n问：月份？\n答案：\n私密地名\n十二",
                      "首都？【答案】\n月份？〔答案〕\n私密地名\n十二"):
            text = block + "\n问：保留？答：公开"
            report = self.client.post("/pdf/check-text", data={"text": text}).get_json()
            self.assertEqual(report["notes"], 1, report)
            self.assertEqual([v for k, v in report["issues"].items() if "按行合并" in k],
                             [list(range(1, len(block.splitlines()) + 1))])
            pages = json.dumps([dict(file=1, page=1, text=text)])
            data = self.upload([SCAN], page_texts=pages, format="all", update_answers="true",
                               previous_pdf=(io.BytesIO(path.read_bytes()), "old.apkg")).get_json()
            self.assertEqual(data["stats"]["answers_revised"], 0)
            self.assertIn("按行合并", data["issue_report"])
            records = json.loads((self.root / "output" / data["files"]["flashcards"]).read_text("utf8"))
            self.assertEqual([r["back"] for r in records], ["公开"])
            for secret in ("15 OF", "私密地名", "150 Q"):
                self.assertNotIn(secret, str(report) + data["issue_report"])

    def test_empty_markers_keep_single_or_explicitly_continued_answers_and_separate_exercises(self):
        for tail, count in [("北京", 1), ("北京、\n上海", 1), ("北京\n解析：首都", 1),
                            ("北京\nQ: Next? A: done", 2), ("北京\n水是{{c1::液体}}。", 2),
                            ("北京\n\n问：另一题？答：保留", 2), ("北京\n第二章 物理", 1),
                            ("A. 甲\nB. 乙\n答案：A", 1)]:
            text = "问：缺答？答：\n问：城市？答：\n" + tail
            report = self.client.post("/pdf/check-text", data={"text": text}).get_json()
            self.assertEqual(report["notes"], count, (tail, report))
            self.assertNotIn("按行合并", str(report))

    def test_stacked_guard_keeps_completed_exercises_and_single_answer_after_a_gap(self):
        samples = [
            ("问：漏答？\n填空：一年有___个月。\n答案：十二", 1),
            ("问：漏答？\n判断：地球是行星。\n答：对", 1),
            ("问：漏答？\n问：时间？\n答：12:30 在 USA. 开始", 1),
            ("问：首都？答：北京\n问：月份？\n答：十二\n：附注", 2),
            ("判断：地球是行星。（对）\n问：月份？\n答：十二\n答：额外一行", 2),
            ("填空：一年有___个月。答案：十二\n问：首都？\n答：北京\n答：额外一行", 2),
        ]
        for text, expected in samples:
            report = self.client.post("/pdf/check-text", data={"text": text}).get_json()
            self.assertEqual(report["notes"], expected, (text, report))
            self.assertNotIn("可能串栏", str(report))

    def test_incomplete_question_does_not_hide_an_unambiguous_pair_choice_or_cloze(self):
        text = ("问：缺答？\n问：首都在哪里？\n答：北京\n"
                "问：上一题？\n问：颜色？\nA: 红\nB: 蓝\n答案：A\n"
                "问：上一问？答：是吗？\n问：例子？\n答：示例 答：原文\n"
                "问：未完成？\n问：原生{{c1::填空}}？\n答：说明\n答：另一行")
        report = self.client.post("/pdf/check-text", data={"text": text}).get_json()
        self.assertEqual((report["notes"], report["cards"]), (5, 5), report)
        self.assertNotIn("可能串栏", str(report["issues"]))

    def test_separate_columns_never_complete_a_trailing_question_or_answer_fragment(self):
        pages = [b"BT /F 13 Tf 25 600 Td (" + left + b") Tj ET\n"
                 b"BT /F 13 Tf 325 600 Td (" + right + b") Tj ET\n"
                 b"BT /F 13 Tf 325 500 Td (Q: Keep? A: Yes) Tj ET\n"
                 for left, right in [(b"Q: Left?", b"A: Right"), (b"Q1: One?", b"A1: First"),
                                     (b"Q: City? A:", b"Rome"), (b"Q: Name? A: Left,", b"Right")]]
        pdf = synthetic_pdf(pages)
        for page in range(1, len(pages) + 1):
            with self.client.post("/pdf/page-text", data={"file": (io.BytesIO(pdf), "双栏.pdf"),
                                  "page": str(page), "card_types": "qa", "columns": "2"}) as response:
                data = response.get_json()
                self.assertEqual(response.status_code, 200, data)
                self.assertIn("\n\n", data["text"])
                self.assertEqual(data["check"]["notes"], 1)
                self.assertNotIn("Right", str(data["check"]))

    def test_native_columns_can_keep_separate_margins_without_running_ocr(self):
        header = b"BT /F 13 Tf 275 760 Td (Geography) Tj ET\n"
        pages = [header + TWO_COLUMNS + FOOTER, TWO_COLUMNS + header.replace(b"760", b"405"), QA, SCAN,
                 TWO_COLUMNS.replace(b"325 600", b"325 590")]
        pdf = synthetic_pdf(pages)

        def read(number, columns="2"):
            with self.client.post("/pdf/page-text", data={"file": (io.BytesIO(pdf), "练习.pdf"),
                                  "page": str(number), "card_types": "qa", "columns": columns}) as response:
                response.request.input_stream.close()
                return response.status_code, response.get_json()

        with patch("web.app.ocr.recognize_page") as engine:
            expected = "Q: Capital of Italy?\nA: Rome\nQ: Capital of Japan?\nA: Tokyo"
            for n, text in [(1, "Geography\n" + expected + "\nPage 2"), (5, expected)]:
                status, data = read(n)
                self.assertEqual(status, 200)
                self.assertEqual(data["text"], text)
                self.assertEqual(data["check"]["notes"], 2)
            for n, reason in [(2, "中线有文字"), (3, "一栏没有"), (4, "没有可提取")]:
                status, data = read(n)
                self.assertEqual(status, 422)
                self.assertIn(reason, data["error"])
                self.assertNotIn("Rome", str(data))
            self.assertEqual(read(1, "3")[0], 400)
            engine.assert_not_called()
        self.assertFalse(any((self.root / "uploads").glob("*")))
        self.assertFalse(any((self.root / "output").glob("*")))

    def test_ocr_is_request_only_and_cleans_up_on_success_and_failure(self):
        def recognize(path, page, language, rotation, *, max_edge, columns):
            self.assertEqual(columns, 1)
            self.assertEqual(max_edge, 3000)
            self.assertTrue(Path(path).is_file())
            self.assertEqual((page, language), (2, "zh-Hans-CN"))
            self.assertEqual(rotation, 0)
            return "问：识别稿？答：保密"

        def read():
            return self.client.post("/ocr/page", data={
                "file": (io.BytesIO(synthetic_pdf([QA, SCAN])), "样本.PDF"), "page": "2", "language": "zh-Hans-CN"})

        with patch("web.app.ocr.languages", return_value=["zh-Hans-CN"]) as available, \
                patch("web.app.ocr.recognize_page", side_effect=recognize) as engine:
            self.assertEqual(self.upload([SCAN]).status_code, 422)
            available.assert_not_called()
            engine.assert_not_called()
            self.assertEqual(self.client.get("/ocr/languages").get_json()["languages"], ["zh-Hans-CN"])
            result = read()
            self.assertTrue(result.cache_control.no_store)
            self.assertEqual(result.get_json(), {"text": "问：识别稿？答：保密"})
            self.assertFalse(any((self.root / "uploads").iterdir()))
            engine.side_effect = OCRError("本页识别超时")
            self.assertEqual(read().status_code, 422)
            self.assertFalse(any((self.root / "uploads").iterdir()))
            self.assertFalse((self.root / "output").exists())

    def test_ocr_missing_engine_and_invalid_input_do_not_create_files(self):
        with patch("web.app.ocr.languages", side_effect=OCRError("不可用")):
            self.assertEqual(self.client.get("/ocr/languages").status_code, 422)
        with patch("web.app.ocr.recognize_page") as engine:
            for name, number in [("教材.pdf", "0"), ("教材.pdf", "1.5"), ("教材.pdf", "1-3"), ("教材.txt", "1")]:
                response = self.client.post("/ocr/page", data={
                    "file": (io.BytesIO(b"sample"), name), "page": number, "language": "en-US"})
                self.assertEqual(response.status_code, 400)
            engine.assert_not_called()
            self.assertFalse(list(self.root.iterdir()))

    def test_page_image_is_original_page_without_ocr_cache_or_persistent_artifacts(self):
        content = synthetic_pdf([b"", SCAN], (1, 1, b"\x30"))

        def get(number, headers=None):
            return self.client.post("/pdf/page-image", headers=headers, data={
                "file": (io.BytesIO(content), "需校对.pdf"), "page": str(number)})

        with patch("web.app.ocr._windows") as engine:
            result = get(2)
            self.assertEqual((result.status_code, result.mimetype), (200, "image/png"))
            self.assertTrue(result.cache_control.no_store)
            with Image.open(io.BytesIO(result.data)) as image:
                self.assertEqual(image.size, (1500, 2000))
                self.assertEqual(image.getpixel((750, 1000)), (48, 48, 48))
            self.assertNotIn("X-Anki-Batch", result.headers)
            key = "bd" * 16
            tagged = get(2, {"X-Anki-Batch": key})
            self.assertEqual(tagged.data, result.data)
            self.assertEqual(tagged.headers["X-Anki-Batch"], key)
            self.assertEqual(tagged.headers["X-Anki-Result-SHA256"], hashlib.sha256(result.data).hexdigest())
            self.assertEqual(get(0).status_code, 400)
            self.assertEqual(get(3).status_code, 422)
            engine.assert_not_called()
        self.assertFalse(list((self.root / "uploads").iterdir()))
        self.assertFalse((self.root / "output").exists())

    def test_checking_page_text_counts_the_same_cards_without_returning_answers_or_exporting(self):
        text = "\n问：中国的首都？\n答：北京\n问：法国的首都？\n答 · 巴黎\n城市{{c1::广州}}与{{c2::南京}}"
        response = self.client.post("/pdf/check-text", data={
            "text": text, "card_types": "qa,cloze", "bidirectional": "true"})
        self.assertTrue(response.cache_control.no_store)
        report = response.get_json()
        self.assertEqual((report["notes"], report["cards"]), (2, 4))
        self.assertEqual(list(report["issues"].values()), [[4]])
        self.assertTrue(all(term not in str(report) for term in ("北京", "巴黎", "广州", "南京")))
        self.assertFalse(list(self.root.iterdir()))
        data = self.upload([SCAN], page_texts=json.dumps([dict(file=1, page=1, text=text)]),
                           card_types="qa,cloze", bidirectional="true").get_json()
        self.assertEqual((data["stats"]["notes_generated"], data["stats"]["cards_generated"]), (2, 4))
        self.assertIn("第 1 页第 4 行", data["issue_report"])

    def test_grouped_page_reports_equal_individual_reports_and_never_pair_across_pages(self):
        texts = ["问：未配对？", "答：保密原文", "问：完整？答：私有",
                 "城市{{c1::北京}}与{{c3::南京}}", "问：完整？答：私有", "问：化学式？答：H20"]
        options = dict(card_types="qa,cloze", bidirectional="true")
        expected = [self.client.post("/pdf/check-text", data=dict(options, text=s)).get_json() for s in texts]
        response = self.client.post("/pdf/check-texts", data=dict(options, text=texts))
        self.assertTrue(response.cache_control.no_store)
        self.assertEqual(response.get_json()["checks"], expected)
        self.assertEqual([r["cards"] for r in expected], [0, 0, 2, 2, 2, 2])
        for word in ("保密原文", "私有", "北京", "南京"):
            self.assertNotIn(word, str(response.get_json()))
        for oversized in ([], ["短"] * 33, ["题" * 50000, "题" * 50001]):
            self.assertEqual(self.client.post("/pdf/check-texts", data={"text": oversized}).status_code, 422)
        self.assertFalse((self.root / "output").exists())

    def test_check_reports_lost_ocr_pairs_without_guessing_the_answer_or_number(self):
        text = ("1 ，我国首都？\n答，北京\n2 ，化学式？\n参考答案， H20\n"
                "QI: First?\nA1: Seven\nQ1: Other?\nAI: June\nQ2: Color?\nA2: Green")
        report = self.client.post("/pdf/check-text", data={"text": text}).get_json()
        self.assertEqual((report["notes"], report["cards"]), (1, 1))
        self.assertEqual(sorted(report["issues"].values()), [[1, 3], [5, 7]])
        self.assertFalse(any(term in str(report) for term in ("北京", "H20", "Seven", "June", "Green")))

        # A paragraph break or two unnumbered labels give no evidence for the proposed fix.
        text = "题面？\n\n答，保留\nQI: First?\nAI: Seven\nQ2: Color?\nA2: Green"
        report = self.client.post("/pdf/check-text", data={"text": text}).get_json()
        self.assertEqual(report["notes"], 1)
        self.assertEqual(report["issues"], {})

    def test_empty_dotted_answer_label_after_numbered_question_requires_review(self):
        text = "Q1. 质量？\nA1.\n5 kg\nQ2. 单位？\n答 ·\n千克\nQ3. 城市？\nA3. 北京"
        report = self.client.post("/pdf/check-text", data={"text": text}).get_json()
        self.assertEqual(report["notes"], 1)
        self.assertEqual(list(report["issues"].values()), [[1, 4]])
        self.assertIn("答标", str(report["issues"]))
        self.assertNotIn("5 kg", str(report))
        self.assertNotIn("千克", str(report))

    def test_damaged_prompt_is_flagged_even_when_a_pair_was_generated(self):
        text = ("问 · 左列 1 城市？答：北京\n问 · 左列 2 城市？ · 上海\n\n问题．右列水果？答苹果\n"
                "问 ，型号？\n答：机密编号\n问 · 水果？答 · 西瓜")
        report = self.client.post("/pdf/check-text", data={"text": text}).get_json()
        self.assertEqual((report["notes"], report["cards"]), (2, 2))
        self.assertEqual(list(report["symbols"].values()), [[1, 2, 4, 5, 7]])
        self.assertEqual(list(report["issues"].values()), [[7]])
        pages = json.dumps([dict(file=1, page=1, text=text)])
        data = self.upload([SCAN], page_texts=pages).get_json()
        self.assertEqual(data["stats"]["notes_generated"], 2)
        self.assertIn("题首问标", data["issue_report"])
        for value in ("城市", "北京", "上海", "苹果", "机密编号", "西瓜"):
            self.assertNotIn(value, str(report) + data["issue_report"])

        other = ("问，路在何方？\n问 · 句子？\n\n答：另起一段\n问：完整？答：是\n"
                 "问 · {{c1::填空}}？答：备注\n问 · ___？答：填空\n问 · 哪个？还是哪个？答：甲")
        self.assertNotIn("symbols", self.client.post("/pdf/check-text", data={"text": other}).get_json())

    def test_only_flag_damaged_english_prompt_with_an_answer_and_supporting_context(self):
        text = ("Q: Capital of Spain? A: Madrid\nQ Capital of France? A: Paris\n"
                "Q'. Capital of Japan? A: Tokyo\n0 capital of Italy?\nA: Rome\n"
                "Ｑ． 谁？Ａ：秘密\nQ: Who? A: test")
        report = self.client.post("/pdf/check-text", data={"text": text}).get_json()
        self.assertEqual(list(report["symbols"].values()), [[2, 3, 4, 6]])
        self.assertNotIn("Paris", str(report))
        data = self.upload([SCAN], page_texts=json.dumps([dict(file=1, page=1, text=text)])).get_json()
        self.assertIn("Q: 问标", data["issue_report"])
        self.assertNotIn("Tokyo", data["issue_report"])
        self.assertEqual(data["stats"]["notes_generated"], report["notes"])
        other = ("Q: What is current? A: 1 A\nQ factor? A: quality\n0 degrees? A: cold\n"
                 "Q. Who? A. One B. Two Answer: A\nQ. Word? A: {{c1::term}}\n"
                 "Q What?\n\nA: gap\nQ. Where? Why? A: unsure\nQ1: Plain? A1: normal")
        self.assertNotIn("symbols", self.client.post("/pdf/check-text", data={"text": other}).get_json())

    def test_scanned_series_number_needs_two_numeric_neighbors_and_does_not_change_card_matching(self):
        from core.page_checks import symbol_checks

        rows = ["Q: Sample II? A: amber", "Q: Sample 12? A: red", "Q: Sample 13? A: blue"]
        text = "\n".join(rows)
        for sample, line in ((text, 1), ("\n".join(reversed(rows)), 3),
                             ("问：样本9？答：甲\n问：样本IO？答：乙\n问：样本11？答：丙", 2),
                             ("Q: Meter 09?\nA: one\nQ: Meter 10?\nA: two\nQ: Meter Il?\nA: three", 5),
                             ("Q: Sample 10? A: white\n" + text + "\nQ: Sample 14? A: gold", 2)):
            report = self.client.post("/pdf/check-text", data={"text": sample}).get_json()
            self.assertEqual(list(report["symbols"].values()), [[line]])
            self.assertIn("连续题目", str(report["symbols"]))
            self.assertNotIn("amber", str(report))
        for sample in ("\n".join(rows[:2]), text.replace("Sample II", "Model II"), text.replace("13", "14"),
                       text.replace("12", "II"), text.replace("12", "I").replace("13", "III"),
                       text.replace(" A: red", ""), text.replace("\n", "\n其他章节\n"), text.replace("II", "11")):
            self.assertNotIn("连续题目", str(symbol_checks(sample)))

        original = text.replace("II", "11")
        old = self.client.post("/upload", data={"text": original}).get_json()
        raw = (self.root / "output" / old["files"]["apkg"]).read_bytes()

        def generate(source):
            return self.upload([SCAN], update_answers="true", previous_pdf=(io.BytesIO(raw), "old.apkg"),
                               page_texts=json.dumps([dict(file=1, page=1, text=source)])).get_json()

        warning = generate(text)
        self.assertEqual(warning["stats"]["previous_matches"], 2)
        self.assertEqual(warning["stats"]["notes_generated"], 3)
        self.assertIn("连续题目", warning["issue_report"])
        self.assertNotIn("amber", warning["issue_report"])
        corrected = generate(original)
        self.assertEqual(corrected["stats"]["previous_matches"], 3)
        self.assertNotIn("连续题目", str(corrected))

    def test_adjacent_numbered_questions_reveal_silent_ocr_omissions_without_guessing_content(self):
        for first in ("QI ：地球的卫星？\nAI: 月球", "Ql: 地球的卫星？ A|: 月球"):
            text = first + "\nQ2: 中国首都？\nA2: 北京\nQ3: 法国首都？ A3: 巴黎\nQ4 ：昆虫的足有几对？\n\n"
            report = self.client.post("/pdf/check-text", data={"text": text}).get_json()
            self.assertEqual((report["notes"], report["issues"]), (2, {}))
            last = len(text.strip().splitlines())
            self.assertEqual(sorted(report["symbols"].values()), [[1], [last]])
            pages = json.dumps([dict(file=1, page=1, text=text)])
            data = self.upload([SCAN], page_texts=pages).get_json()
            self.assertEqual(data["stats"]["files"][0]["page_issues"]["symbols"], [1])
            self.assertIn("竖线", data["issue_report"])
            self.assertIn("漏行", data["issue_report"])
            self.assertFalse(any(x in str(report) + data["issue_report"] for x in ("月球", "北京", "巴黎", "昆虫")))
        isolated = ("QI: First? AI: Unknown\nQ2: Second? A2: Two\n\nQ3: Third? A3: Three\n"
                    "Q4. {{c1::A}}是什么？\nQ5: 问句？ A5: What?\nQ6: 选择？\nA. 甲\nB. 乙\n答案：B")
        self.assertNotIn("symbols", self.client.post("/pdf/check-text", data={"text": isolated}).get_json())
        missing = "问题１：第一题？\n问题２：第二题？答案２：乙"
        report = self.client.post("/pdf/check-text", data={"text": missing}).get_json()
        self.assertEqual(list(report["symbols"].values()), [[1]])

    def test_lost_question_letters_are_skipped_and_reported_without_joining_answers(self):
        text = ("01 ：低温是多少？\nAI: 一 18 ℃\n０２：水的化学式？\nA2: H20\n"
                "03: 电阻是多少？ A3: 470 0\n04: {{c1::盐}}？ A4. NaCl\n"
                "05: 题面？\nA6: 保密\nQ1: First? AI: Secret\nQI: Second? A1: Another\n"
                "07: 哪个？ A7: 隐藏 Q8: 保留？ A8: 正常")
        report = self.client.post("/pdf/check-text", data={"text": text}).get_json()
        self.assertEqual((report["notes"], report["cards"]), (1, 1))
        self.assertEqual(sorted(report["issues"].values()), [[1], [3, 5, 6, 11], [7], [9, 10]])
        for value in ("H20", "NaCl", "470 0", "保密", "Secret", "隐藏"):
            self.assertNotIn(value, str(report))
        mixed = "01: 漏题？ A1: 错 问：保留？答：对\nQ1: Title? AI: a tool. Why? A1: to think"
        checked = self.client.post("/pdf/check-text", data={"text": mixed}).get_json()
        self.assertEqual(checked["notes"], 2)
        self.assertEqual(list(checked["issues"].values()), [[1]])
        ordinary = ("01:20 发车？\nA1: 车次\n02: 没有相邻答标？\n\nA2: 不相邻\n"
                    "01: 普通正文\nA1: 独立编号\nQI: Prompt?\nAI: Not a number\nQ9: 九？ A9: 九")
        checked = self.client.post("/pdf/check-text", data={"text": ordinary}).get_json()
        self.assertEqual(checked["issues"], {})

    def test_damaged_inline_answer_labels_are_reported_without_guessing_or_revealing_text(self):
        text = ("问：型号？答 · 华夏一号\n编号？ 答 · 京 AI 2345\nQ: City? 标准答案， Paris\n"
                "问：保留标点？答：原样 · 不改\n问：水果？平果")
        report = self.client.post("/pdf/check-text", data={"text": text}).get_json()
        self.assertEqual(report["notes"], 1)
        self.assertEqual(sorted(report["issues"].values()), [[1, 2, 3], [5]])
        self.assertTrue(any("同一行" in reason for reason in report["issues"]))
        self.assertFalse(any(x in str(report) for x in ("华夏", "2345", "Paris", "平果", "原样")))
        corrected = text.replace("答 · ", "答：").replace("标准答案， ", "标准答案：")
        report = self.client.post("/pdf/check-text", data={"text": corrected}).get_json()
        self.assertEqual(report["notes"], 4)
        self.assertEqual(list(report["issues"].values()), [[5]])

    def test_damaged_key_after_an_underline_never_pairs_with_a_later_answer(self):
        text = ("问：长度 ___ 厘米。答 · 私密读数\n答：错位内容\n"
                "高度 ＿＿＿米答.私密高度 答：错位数值\n"
                "Q: Colour ___ . Answer. Hidden\nA: Misplaced\n"
                "问：距离 ___ （看刻度）答 · 1 2 千米\n"
                "问：首都 ___ ？答罗马\n答：伦敦\n问：保留？答：正常")
        report = self.client.post("/pdf/check-text", data={"text": text}).get_json()
        self.assertEqual((report["notes"], report["cards"]), (1, 1))
        self.assertEqual(list(report["issues"].values()), [[1, 3, 4, 6, 7]])
        self.assertIn("下划线后的答标", str(report["issues"]))
        pages = json.dumps([dict(file=1, page=1, text=text)])
        data = self.upload([SCAN], page_texts=pages, format="all").get_json()
        output = self.root / "output"
        exported = (output / data["files"]["flashcards"]).read_text("utf8")
        quizlet = (output / data["files"]["quizlet"]).read_text("utf8")
        self.assertEqual([row["back"] for row in json.loads(exported)], ["正常"])
        for value in ("私密", "错位", "Hidden", "Misplaced", "罗马", "伦敦"):
            self.assertNotIn(value, str(report) + str(data) + exported + quizlet)
        fixed = ("问：长度 ___ 厘米。答：20\n问：距离 ___ （看刻度）答：12 千米\n"
                 "Q: Code ___ Answer.id A: 13\n问：填入 ___ 后回答，注意单位。答：千米\n"
                 "问：电流 ___ A。答：3\n问：先写下答案，再填写 ___ 。答：结果")
        check = self.client.post("/pdf/check-text", data={"text": fixed}).get_json()
        self.assertEqual((check["notes"], check["issues"]), (6, {}))

    def test_damaged_answer_words_do_not_expose_answers_or_generate_standalone_definitions(self):
        for label in ("Answer. ", "Ans. ", "ANSWER · ", "答. ", "a. ", "A, ", "A - ", "A• ", "Answer• "):
            for separator in (" ", "\n"):
                text = (f"Q: Capital? {label}Helsinki{separator}A: Ottawa\n"
                        "Q: Material?\nAnswer. 私密物质是常温下的透明液体\n"
                        "Q: Keep? Answer: Yes")
                with self.subTest(label=label, separator=separator):
                    check = self.client.post("/pdf/check-text", data={"text": text}).get_json()
                    self.assertEqual(check["notes"], 1)
                    self.assertIn("另一处答标", str(check["issues"]))
                    pages = json.dumps([dict(file=1, page=1, text=text)])
                    data = self.upload([SCAN], page_texts=pages, format="all").get_json()
                    output = self.root / "output"
                    exported = (output / data["files"]["flashcards"]).read_text("utf8")
                    quizlet = (output / data["files"]["quizlet"]).read_text("utf8")
                    self.assertEqual([row["back"] for row in json.loads(exported)], ["Yes"])
                    for value in ("Helsinki", "Ottawa", "私密物质", "透明液体"):
                        self.assertNotIn(value, str(check) + str(data) + exported + quizlet)

    def test_ambiguous_bullet_readings_do_not_leak_into_another_question(self):
        controls = ("Q: Product? A•B A: multiplication\nQ: Scale? A•3 A: number\n"
                    "Q: Factor? A • B A: formula\nQ: Example? A: A• 0.25 A\n"
                    "Q: Pair? A• Paris B• Rome Answer: A\nQ: Dot? {{c2::A•B}} = 3")
        for separator in (" ", "\n"):
            with self.subTest(separator=separator):
                text = (f"Q: Reading? A• 9.25 A{separator}A: second\n"
                        f"Q: Length? A•0.42 mm{separator}A: extra\n" + controls)
                report = self.client.post("/pdf/check-text", data={"text": text}).get_json()
                self.assertEqual(report["notes"], 6)
                self.assertIn("另一处答标", str(report["issues"]))
                result = self.upload([SCAN], page_texts=json.dumps([dict(file=1, page=1, text=text)]),
                                     full_preview="1", format="all").get_json()
                path = self.root / "output" / result["files"]["flashcards"]
                exported = path.read_text(encoding="utf8")
                self.assertEqual(len(json.loads(exported)), 6)
                for secret in ("9.25", "0.42", "second", "extra"):
                    self.assertNotIn(secret, str(report) + str(result) + exported)

    def test_answer_word_checks_preserve_formulas_options_code_and_cloze(self):
        text = ("Q: Field? Answer.id A: value\nQ: Version? Ans.v2 A: code\n"
                "Q: Expression? A - B = C A: formula\nQ: Subtract? A - B A: difference\n"
                "Q: Pair? a, b A: tuple\nQ: Sequence? A, B, C A: alphabet\n"
                "Q: Which? a. red b. blue Answer: a\nQ: Choice?\nA. Red\nB. Blue\nAnswer: B\n"
                "Q: Example? A: Answer. This is an example.\n"
                "Q: Last?\nAnswer. {{c1::水}}是液体")
        report = self.client.post("/pdf/check-text", data={"text": text}).get_json()
        self.assertEqual((report["notes"], report["cards"]), (10, 10))
        self.assertNotIn("另一处答标", str(report))

    def test_misread_inline_answer_cannot_become_the_prompt_for_another_answer(self):
        text = ("问：质量？： 2 ， 5 kg\n答： 35 ％\n问题：地点？答 · 私藏地点\n答案：私有内容\n"
                "Q1: Place? : Private\nA1: Redacted\n问：名称？ 答案， 私密名称 答：其他文字\n"
                "问：路线？ 甲→乙\n答：丙\n问：检查？：表示冒号吗？\n答：是的\n问：正常？答：正常 · 保存\n"
                "问：比较 (?:abc) 和 x?:y\n答：示例\n问：口令{{c1::甲？：乙}}\n答：补充")
        report = self.client.post("/pdf/check-text", data={"text": text, "bidirectional": "true"}).get_json()
        self.assertEqual((report["notes"], report["cards"]), (5, 9))
        self.assertEqual(list(report["issues"].values()), [[1, 3, 5, 7]])
        pages = json.dumps([dict(file=1, page=1, text=text)])
        data = self.upload([SCAN], page_texts=pages, format="all", bidirectional="true").get_json()
        self.assertEqual(data["stats"]["notes_generated"], 5)
        self.assertIn("另一处答标", data["issue_report"])
        output = self.root / "output"
        exported = (output / data["files"]["flashcards"]).read_text("utf8")
        csv = (output / data["files"]["quizlet"]).read_text("utf8")
        self.assertEqual([row["back"] for row in json.loads(exported)],
                         ["丙", "是的", "正常 · 保存", "示例", "口令甲？：乙\n补充"])
        for value in ("5 kg", "35 ％", "私藏", "私有", "Private", "Redacted", "私密", "其他文字"):
            self.assertNotIn(value, str(report) + str(data) + exported + csv)

    def test_ocr_colon_loss_cannot_put_another_answer_on_the_front(self):
        text = ("问：甲国首都？答罗马\n答：伦敦\n问题：长度？答案 一千米 答：三升\n"
                "问：重量？答\n答：一千瓦\n问：口令？参考答案秘密\n答：另一个值\n"
                "问 · 城市？答\n问 · 名称？答案\n北京\n其他名称\n"
                "问：颜色？答题要求写中文\n答：红色\n问：范围？答案格式为区间\n答：闭区间\n"
                "问：检查？答案是什么？\n答：见上题\n问：{{c1::甲？答乙}}\n答：补充")
        report = self.client.post("/pdf/check-text", data={"text": text, "bidirectional": "true"}).get_json()
        self.assertEqual((report["notes"], report["cards"]), (4, 7))
        self.assertEqual(list(report["issues"].values()), [[1, 3, 4, 6]])
        self.assertEqual(list(report["symbols"].values()), [[8, 9]])
        self.assertIn("行序", str(report["symbols"]))
        pages = json.dumps([dict(file=1, page=1, text=text)])
        data = self.upload([SCAN], page_texts=pages, format="all", bidirectional="true").get_json()
        self.assertEqual(data["stats"]["notes_generated"], 4)
        self.assertIn("另一处答标", data["issue_report"])
        self.assertIn("行序", data["issue_report"])
        output = self.root / "output"
        exported = (output / data["files"]["flashcards"]).read_text("utf8")
        csv = (output / data["files"]["quizlet"]).read_text("utf8")
        self.assertEqual([row["back"] for row in json.loads(exported)], ["红色", "闭区间", "见上题", "甲？答乙\n补充"])
        for value in ("罗马", "伦敦", "一千米", "三升", "一千瓦", "秘密", "另一个值", "北京", "其他名称"):
            self.assertNotIn(value, str(report) + str(data) + exported + csv)

    def test_short_formula_questions_check_entire_answers_without_guessing_elements(self):
        bad = ("Q: Water formula? A: H20\nQ2: Oxygen formula?\nA2. ０ ２\nQ: Formula of limestone? A: CaC03\n"
               "问：二氧化碳的分子式？答： c 02\n问：氯化镁的化学式？\n答： Mgc | 2\n食盐的化学式___。答案：NaC1\n"
               "Q: Magnesium chloride formula? A: MgCI2\n甲烷的化学式{{c2::c H4}}\n问：水的化学式？答：H 囗 O")
        good = ("Q: Water formula? A: H₂O\nQ: Oxygen formula? A: O2\nQ: Formula of limestone? A: CaCO3\n"
                "问：二氧化碳的分子式？答：CO₂\n问：氯化镁的化学式？答：MgCl2\n食盐的化学式___。答案：NaCl\n"
                "Q: Excel formula? A: C02\nQ: Line formula? A: x0\n问：产品型号？答：NaC1\n"
                "Q: Oxygen formula?\n\nA: 02\n问：编号？答：c H4\n甲烷的化学式{{c2::CH4}}")
        report = self.client.post("/pdf/check-text", data={"text": bad}).get_json()
        self.assertEqual((report["notes"], report["issues"]), (9, {}))
        self.assertEqual(sorted(report["symbols"].values()), [[1, 3, 4, 5], [7, 8, 9], [10, 11]])
        for value in ("H20", "CaC03", "NaC1", "MgCI2", "c H4", "H 囗 O"):
            self.assertNotIn(value, str(report))
        self.assertNotIn("symbols", self.client.post("/pdf/check-text", data={"text": good}).get_json())

    def test_ocr_distinguishes_empty_or_damaged_formula_groups_from_intact_parentheses(self):
        bad = ("问：盐酸的化学式？答：HC 1\nQ: Hydrochloric acid formula?\nA: HCI\n"
               "氯化钙的化学式{{c1::CaC 丨 2}}\n问：食盐的化学式？答：Nacl\n"
               "问：氢氧化钙的化学式？答：Ca（０H）₂\n问：碳酸钠的化学式？答：Na₂C()₃\n"
               "Q: Calcium hydroxide formula? A: ca (OH) 2")
        result = self.client.post("/pdf/check-text", data={"text": bad}).get_json()
        self.assertEqual((result["notes"], result["issues"]), (7, {}))
        self.assertEqual(sorted(result["symbols"].values()), [[1, 3, 4, 5], [6], [7, 8]])
        for answer in ("HC 1", "HCI", "CaC", "Nacl", "Na₂C"):
            self.assertNotIn(answer, str(result))
        good = ("问：盐酸的化学式？答：HCl\n氯化钙的化学式{{c1::CaCl₂}}\n"
                "问：氢氧化钙的化学式？答：Ca(OH)₂\nQ: Calcium hydroxide formula? A: Ca (OH) 2\n"
                "问：硫酸铵的化学式？答：（NH₄）₂SO₄\n问：食盐的化学式？答：NaCl\n"
                "Q: Empty tuple? A: ()\n问：产品型号？答：HCI\nQ: Excel formula? A: NOW()")
        self.assertNotIn("symbols", self.client.post("/pdf/check-text", data={"text": good}).get_json())

    def test_formula_misreads_are_reviewed_only_until_the_exported_answers_are_corrected(self):
        old = "Q: Oxygen formula? A: O₂\n氯化镁的化学式{{c2::MgCl₂}}"
        raw = "Q: Oxygen formula? A: 02\n氯化镁的化学式{{c2::MgC12}}"
        prior = self.client.post("/upload", data={"text": old}).get_json()
        package = self.root / "output" / prior["files"]["apkg"]

        def export(**options):
            return self.upload([SCAN], previous_pdf=(io.BytesIO(package.read_bytes()), "old.apkg"),
                               update_answers="true", update_cloze_answers="true",
                               page_texts=json.dumps([dict(file=1, page=1, text=raw)]), **options).get_json()

        result = export()
        self.assertEqual((result["stats"]["answers_revised"], result["stats"]["review_revisions"]), (2, 2))
        self.assertNotIn("MgC12", str(result))
        self.assertEqual(export(export_indices="[1]")["stats"]["review_revisions"], 1)
        fixed = export(edits=json.dumps({"0": {"front": "Oxygen formula?", "back": "O2"},
                                         "1": {"front": "氯化镁的化学式{{c2::MgCl2}}", "back": ""}}))
        self.assertEqual(fixed["stats"]["answers_revised"], 2)
        self.assertNotIn("review_revisions", fixed["stats"])

    def test_symbol_checks_locate_suspect_answers_without_changing_counts_or_exposing_them(self):
        text = ("问：水的化学式？答：H20\r\n问：二氧化碳的分子式？\u2028答： C０2\n"
                "问：温度？答：10 。 C\n问：小数？答：2 · 54\n问：编号？答：P101\n"
                "Q: Chemical formula?\nA: Fe₂03")
        result = self.client.post("/pdf/check-text", data={"text": text, "bidirectional": "true"})
        self.assertTrue(result.cache_control.no_store)
        report = result.get_json()
        self.assertEqual((report["notes"], report["cards"], report["issues"]), (6, 12, {}))
        self.assertEqual(sorted(report["symbols"].values()), [[1, 3, 8], [4], [5]])
        self.assertFalse(any(value in str(report) for value in ("H20", "C０2", "10 。 C", "Fe₂03", "P101")))
        clean = text.replace("H20", "H2O").replace("C０2", "CO2").replace("Fe₂03", "Fe₂O3")
        clean = clean.replace("10 。 C", "10°C").replace("2 · 54", "2.54")
        self.assertNotIn("symbols", self.client.post("/pdf/check-text", data={"text": clean}).get_json())
        separate = "问：化学式？\n\n答：H20\n问：编号？答：C02\n问：温度？\n问：型号？答：10C"
        self.assertNotIn("symbols", self.client.post("/pdf/check-text", data={"text": separate}).get_json())

    def test_numeric_ocr_checks_flag_signs_decimals_and_units_even_with_every_answer_present(self):
        text = ("问：低温？答：一 18 ℃\n问：海拔？答：一 1 25 m\n问：差值？答：5 一 8 = 一 3\n"
                "问：误差上限？答：± 1 ， 5 mm\n问：冷库温度？\n答：一 15 。 c\n"
                "问：电阻 R？答：470 0\nQ: Resistance?\nA: 330 O\n问：变化率？答：一 3 ， 5 ％")
        report = self.client.post("/pdf/check-text", data={"text": text, "bidirectional": "true"}).get_json()
        self.assertEqual((report["notes"], report["cards"], report["issues"]), (8, 16, {}))
        for term, rows in (("负号", [1, 2, 3, 6, 10]), ("逗号", [4, 10]), ("°", [6]), ("Ω", [7, 9])):
            self.assertEqual([lines for reason, lines in report["symbols"].items() if term in reason], [rows])
        pages = json.dumps([dict(file=1, page=1, text=text)])
        data = self.upload([SCAN], page_texts=pages).get_json()
        self.assertEqual(data["stats"]["notes_generated"], 8)
        self.assertEqual(data["stats"]["files"][0]["page_issues"]["symbols"], [1])
        self.assertIn("负号", data["issue_report"])
        for value in ("一 18", "470 0", "330 O"):
            self.assertNotIn(value, str(report) + data["issue_report"])

    def test_ocr_reviews_thousands_fractions_and_milli_units_without_changing_values(self):
        text = ("问：一干的科学记数法？答：10³\n问：一毫升是多少升？答：一干分之一升\n"
                "问：三干二百的百分之一是多少？答：三十二\n问：五干乘二等于多少？答：一万\n"
                "问：四干万元是多少钱？答：四千万\n问：十的一百倍是多少？\n答：一干\n"
                "问：一秒是多少亳秒？答：一干毫秒\n问：一克多少毫克？答：一千亳克\n"
                "问：一立方米是多少升？答：一干升\n问：长度？答：15 亳米")
        report = self.client.post("/pdf/check-text", data={"text": text}).get_json()
        self.assertEqual(report["notes"], 10)
        self.assertEqual([v for k, v in report["symbols"].items() if "「千」" in k], [[1, 2, 3, 4, 5, 7, 8, 10]])
        self.assertEqual([v for k, v in report["symbols"].items() if "「毫」" in k], [[8, 9, 11]])
        pages = json.dumps([dict(file=1, page=1, text=text)])
        issue = self.upload([SCAN], page_texts=pages).get_json()["issue_report"]
        self.assertIn("「毫」", issue)
        self.assertNotIn("一干分之一升", str(report) + issue)
        payload = {"file": (io.BytesIO(synthetic_pdf([SCAN])), "算术.pdf"), "page_texts": pages}
        notes = self.client.post("/editor", data=payload).get_json()["notes"]
        self.assertEqual((notes[1]["back"], notes[8]["front"]), ("一干分之一升", "一立方米是多少升？"))

        clean = ("问：数量？答：若干升\n问：成语？答：一干二净\n问：人物？答：一干人等\n"
                 "问：地名？答：亳州\n问：单位？答：一千毫秒\n问：吃什么？答：饼干和米饭\n"
                 "问：几倍？答：一千\n\n答：一干\n问：地点？答：亳米街")
        self.assertNotIn("symbols", self.client.post("/pdf/check-text", data={"text": clean}).get_json())

    def test_kilo_and_split_chinese_units_flag_only_quantity_lines_without_rewriting_answers(self):
        text = ("问：山路长？答：一干米\n问：速度？答：1 5 干米每小时\n问：重量？\n答：一干干克\n"
                "问：一干米有多长？答：1000米\nQ5. 功率？ A5. ３ 干瓦\nQ6: 电压？\nA6: 四干伏\n问：路程？答：1 5 千米")
        report = self.client.post("/pdf/check-text", data={"text": text}).get_json()
        self.assertEqual((report["notes"], report["issues"]), (7, {}))
        symbols = report["symbols"]
        self.assertEqual([v for k, v in symbols.items() if "「千」" in k], [[1, 2, 4, 5, 6, 8]])
        self.assertEqual([v for k, v in symbols.items() if "分开的数字" in k], [[2, 9]])
        self.assertNotIn("一干米", str(report))
        pages = json.dumps([dict(file=1, page=1, text=text)])
        data = self.upload([SCAN], page_texts=pages).get_json()
        self.assertEqual(data["stats"]["files"][0]["page_issues"], {"symbols": [1]})
        self.assertIn("「千」", data["issue_report"])
        self.assertNotIn("一干干克", data["issue_report"])
        clean = ("问：路程？答：若干米\n问：食材？答：晒干米饭\n问：步行？答：1 000 千米\n"
                 "问：用电量？答：15 千瓦时\n问：质量？答：一千千克\n问：解释？答：三干米粉")
        self.assertNotIn("symbols", self.client.post("/pdf/check-text", data={"text": clean}).get_json())

    def test_numbered_ocr_answers_use_only_matching_labels_and_do_not_flag_the_numbers(self):
        text = ("Q1. 低温是多少？ A1. 一 1 8 ℃\nQ2: 水的化学式？\nA2: H20\n问题３：冷库温度？\n"
                "【答案３】一 1 50C\nQ4. 电阻是多少？ A4 ： 470 0\nQ5: 型号？\nA5: KO 卜 381\n"
                "Question 6: Resistance?\nAnswer 6. 330 O\nQ10. 分子式？ A10. H2O")
        report = self.client.post("/pdf/check-text", data={"text": text, "bidirectional": "true"}).get_json()
        self.assertEqual((report["notes"], report["cards"], report["issues"]), (7, 14, {}))
        self.assertEqual(sorted(report["symbols"].values()), [[1, 5], [3], [5], [6, 10], [8]])
        for term, rows in (("负号", [1, 5]), ("化学式", [3]), ("°", [5]), ("Ω", [6, 10]), ("编号", [8])):
            self.assertEqual([lines for reason, lines in report["symbols"].items() if term in reason], [rows])
        for value in ("一 1 8", "H20", "470 0", "KO 卜", "330 O"):
            self.assertNotIn(value, str(report))

        clean = ("Q10. 分子式？ A10. H2O\n问题１０．温度？\n【答案１０】20℃\nQ20: 化学式？\n"
                 "[A20] Fe₂O₃\nQ30: 水的化学式？\nA30：H2O\nQ40. 电阻？\nA40. 470 Ω")
        separate = ("Q1: 电阻？\nA2: 470 0\nQ3. 型号？\n\nA3: KO 卜 381\nQ5: 温度？ A5: 8°C\n"
                    "A5: 一 20 ℃\nQ6: 水的化学式？\n\nA6: H20\nQ7: 代号？\nA7:B2")
        for example in (clean, separate):
            self.assertNotIn("symbols", self.client.post("/pdf/check-text", data={"text": example}).get_json())

    def test_symbol_checks_split_numbered_questions_but_keep_physical_line_numbers(self):
        text = ("Q1. 型号？ A1. KO 卜 381 Q2. 冷库温度？ A2. 一 15 。 c\n"
                "Q3. 分子式？ A3. H20 Q4: 化学式？ A4: C02\nQ5: 水的化学式？\nA5:H20\n"
                "Q10. 1 mole 化学式？ A10. H2O Q20. 2 mole 化学式？ A20. H2O")
        report = self.client.post("/pdf/check-text", data={"text": text}).get_json()
        self.assertEqual((report["notes"], report["issues"]), (7, {}))
        self.assertEqual(sorted(report["symbols"].values()), [[1], [1], [1], [2, 4]])

    def test_split_calculation_never_exports_the_first_number_as_a_complete_answer(self):
        for block in ("问：差值？答：5\n一 8 = 一 3", "Q1. Product? A1: 7\n×6=42",
                      "Q: Sum?\nA: 11\n+ 6 = 17",
                      "问：面积？答：\n问：容积？答：\n问：差值？答： 5\n9 m2\n1 2 cm3\n一 8 = 一 3"):
            text = block + "\n问：保留？答：完整"
            report = self.client.post("/pdf/check-text", data={"text": text}).get_json()
            self.assertEqual((report["notes"], report["cards"]), (1, 1), report)
            lines = [ns for k, ns in report["issues"].items() if "算式" in k]
            self.assertEqual(lines, [list(range(1, len(block.splitlines()) + 1))])
            pages = json.dumps([dict(file=1, page=1, text=text)])
            data = self.upload([SCAN], page_texts=pages, format="all").get_json()
            self.assertIn("按行合并", data["issue_report"])
            records = json.loads((self.root / "output" / data["files"]["flashcards"]).read_text("utf8"))
            self.assertEqual([r["back"] for r in records], ["完整"])

        for tail in ("-8=-8", "×6=99", "÷3=1.67", "\n−8=−3", "问：差？答：5−8=−3"):
            text = "问：数量？答：5\n" + tail
            report = self.client.post("/pdf/check-text", data={"text": text}).get_json()
            self.assertNotIn("算式", str(report["issues"]))
            self.assertGreaterEqual(report["notes"], 1)

    def test_arithmetic_ocr_checks_do_not_change_answers_or_disclose_them_in_reports(self):
        text = ("Q: Quotient? A: 56+7=8\n问：乘积？答：50=15\nQ3: Total?\nA3: １．２＋３＝５\n"
                "问：差？答：\n5−8=3\n问：值？答：1÷0=3\n问：结果？答：7x6=40")
        report = self.client.post("/pdf/check-text", data={"text": text}).get_json()
        self.assertEqual((report["notes"], report["cards"]), (6, 6))
        self.assertEqual([ns for k, ns in report["symbols"].items() if "等式" in k], [[1, 2, 4, 6, 7, 8]])
        pages = json.dumps([dict(file=1, page=1, text=text)])
        data = self.upload([SCAN], page_texts=pages, format="all").get_json()
        self.assertIn("运算符", data["issue_report"])
        records = json.loads((self.root / "output" / data["files"]["flashcards"]).read_text("utf8"))
        for i, value in enumerate(("56+7=8", "50=15", "１．２＋３＝５", "5−8=3", "1÷0=3", "7x6=40")):
            self.assertEqual(records[i]["back"], value)
            self.assertNotIn(value, str(report) + data["issue_report"])

        clean = ("问：商？答：56÷7=8\n问：差？答：5−8=−3\n问：和？答：0.1+0.2=0.3\n问：积？答：7×6=42\n"
                 "问：值？答：2²+3²=13\n问：近似值？答：1.9+2.2=4\n问：商？答：1/3=0.33\n"
                 "Q: Rounded? A: 2.5+3=6\nQ: False example? A: 1+2=6\nQ: Value? A: x+2=5\n"
                 "问：判断题？答：2+3=4\n问：编号？答：2=4\nQ: Binary? A: 1+1=10\n1+1=10")
        self.assertNotIn("symbols", self.client.post("/pdf/check-text", data={"text": clean}).get_json())

    def test_scanned_minus_and_all_letter_electrical_readings_preserve_text_and_locations(self):
        text = ("Q: Voltage reading? A: —3 5 V\n问：海拔？\n答：– 5 m\nQ: Current ___ A. A: —23\n"
                "深度{{c1::—15}} m\nQ: Power reading? A: -IO W\n问：功率？答：—IO W\n电压{{c2::IO}} V")
        report = self.client.post("/pdf/check-text", data={"text": text}).get_json()
        self.assertEqual((report["notes"], report["cards"], report["issues"]), (7, 7, {}))
        self.assertEqual([ns for hint, ns in report["symbols"].items() if "长横线" in hint], [[1, 3, 4, 5]])
        self.assertEqual([ns for hint, ns in report["symbols"].items() if "形似数字" in hint], [[6, 7, 8]])
        pages = json.dumps([dict(file=1, page=1, text=text)])
        data = self.upload([SCAN], page_texts=pages, format="all").get_json()
        records = json.loads((self.root / "output" / data["files"]["flashcards"]).read_text("utf8"))
        for value in ("—3 5 V", "– 5 m", "—23", "—15", "-IO W", "—IO W"):
            self.assertIn(value, str(records))
            self.assertNotIn(value, str(report) + data["issue_report"])
        clean = ("问：海拔？答：−5 m\n问：电压？答：-3.5 V\n问：功率？答：-10 W\nQ: Range? A: 1–5 m\n"
                 "问：电功率公式？答：I V\nQ: Power? A: IV\nQ: Code? A: IO W\n问：功率编号？答：—IO W\n"
                 "问：年份？答：2018—2020\n问：标点？答：——\n问：符号？答：—3.5\n问：型号？答：—23 A")
        self.assertNotIn("symbols", self.client.post("/pdf/check-text", data={"text": clean}).get_json())

    def test_scanned_degree_symbols_inside_short_readings_are_not_silently_treated_as_letters(self):
        text = ("Q: Rise? A: -1.5 oc\nQ: Range? A: —5 to +10 oc\nQ: Ice? A: 32 OF\n"
                "Q: Freezing point? A: OOC\n问：读数？答：30 。 C\n问：冰点？答：32 0F\n"
                "问：室温？答：２００Ｃ\n差值 {{c2::± 0.5 oc}}\n问：范围？\n答：－５ 至 ＋１０ ＯＣ")
        report = self.client.post("/pdf/check-text", data={"text": text}).get_json()
        self.assertEqual((report["notes"], report["cards"]), (9, 9))
        self.assertEqual([ns for key, ns in report["symbols"].items() if "度数符号" in key],
                         [[1, 2, 3, 4, 5, 6, 7, 8, 10]])
        self.assertNotIn("1.5 oc", str(report))
        clean = ("问：电容量？答：300 F\n问：电荷量？答：300 C\n问：温度表型号？答：300C\n"
                 "Q: Reading B? A: 300C\nQ: Ratio? A: 5 of 10\nQ: Words? A: 3 of\n"
                 "Q: Model? A: 2OC\nQ: Reading? A: 32 °F\n问：气温？答：-10.5 ℃\n"
                 "问：室温？答：20\n问：单词 ___ OF。答：15\nQ: Range? A: −5 to +10 °C")
        report = self.client.post("/pdf/check-text", data={"text": clean}).get_json()
        self.assertFalse(any("度数符号" in key for key in report.get("symbols", {})))

    def test_bare_c_and_f_need_a_temperature_prompt_and_keep_the_exact_answer_line(self):
        raw = ("Q: Freezing temperature? A: -18 C\nQ: Melting point? A: 37F\n问：昨晚气温？\n答：- 18 C\n"
               "水温 {{c2::25C::数值}}\n问：体温范围？答：36.5 to 37.5 C\nQ: Temperature ___ C. A: 18\n"
               "气温 {{c1::−18}} F。\n问：室温 ___ Ｃ．\n答：18")
        controls = ("问：温度表型号？答：317C\n问：低温时电荷量？答：300 C\nQ: Temperature sensor code? A: 47C\n"
                    "Q: Temperature? A: 37 °C\n气温 {{c1::−18}} ℃。\n问：温度？答：18\n"
                    "Q: Capacitance at room temperature? A: 300 F\nQ: Charge ___ C. A: 20\n问：电容 ___ F. 答：5")
        report = self.client.post("/pdf/check-text", data={"text": raw + "\n" + controls}).get_json()
        self.assertEqual((report["notes"], report["cards"], report["issues"]), (17, 17, {}))
        self.assertEqual([nums for key, nums in report["symbols"].items() if "度数符号" in key],
                         [[1, 2, 4, 5, 6, 7, 8, 10]])
        self.assertNotIn("36.5", str(report))

    def test_revised_scan_temperatures_recheck_after_editing_and_exclusion(self):
        old = "Q: Rise? A: −1.5 °C\n差值 {{c2::± 0.5 °C}}\n问：电荷量？答：20 C"
        new = "Q: Rise? A: -1.5 oc\n差值 {{c2::± 0.5 oc}}\n问：电荷量？答：300 C"
        prior = self.client.post("/upload", data={"text": old}).get_json()
        package = self.root / "output" / prior["files"]["apkg"]

        def export(**extra):
            return self.upload([SCAN], previous_pdf=(io.BytesIO(package.read_bytes()), "v1.apkg"),
                               update_answers="true", update_cloze_answers="true",
                               page_texts=json.dumps([dict(file=1, page=1, text=new)]), **extra).get_json()

        data = export()
        self.assertEqual((data["stats"]["answers_revised"], data["stats"]["review_revisions"]), (3, 2))
        self.assertEqual(export(export_indices="[1]")["stats"]["review_revisions"], 1)
        safe = export(edits=json.dumps({"0": None, "1": {"front": "差值 {{c2::± 0.5 ℃}}", "back": ""}}))
        self.assertNotIn("review_revisions", safe["stats"])
        self.assertEqual(safe["stats"]["notes_generated"], 2)

    def test_separated_zero_in_temperature_unit_survives_into_first_import_review_only(self):
        positive = ("问：室温是多少？答：20 0C\nQ: Temperature? A: − 18 0 F\n问：体温？答：３６．５　０Ｃ\n"
                    "问：温度？答：−15 到 +20 0C\n"
                    "温度为 {{c3::20 0C}}，气温为 {{c3::−18}} 0 F。\n气温{{c5::−5 0}} C。")
        controls = ("Q: Temperature? A: 300C\nQ: Temperature? A: 1 8 0C\nQ: Temperature? A: 3. 0C\n"
                    "Q: Temperature? A: −18 °F\n问：体温？答：３６．５　℃\n问：气温？答：20\n"
                    "电荷量为 {{c2::20 0C}}，气温为 {{c7::300}} C。\n型号为 {{c2::20 0F}}。\n"
                    "问：温度表型号？答：20 0C\nQ: Capacitance at room temperature? A: 10 0F\n"
                    "Q: Range? A: 20 0C\n问：温度？答：20 0 K\n问：气温？答：20 ⁰C")
        corrected = ("问：室温是多少？答：20 °C\nQ: Temperature? A: −18 °F\n问：体温？答：36.5 ℃\n"
                     "问：温度？答：−15 到 +20 °C\n温度为 {{c3::20 °C}}，气温为 {{c3::−18}} °F。\n气温{{c5::−5 °}} C。")

        def send(path, text, **options):
            result = self.client.post(path, data=dict(file=(io.BytesIO(synthetic_pdf([SCAN])), "温度.pdf"),
                                      full_preview="1", page_texts=json.dumps([dict(file=1, page=1, text=text)]),
                                      **options))
            self.assertEqual(result.status_code, 200, result.get_json())
            return result.get_json()

        editor = send("/editor", positive)
        fragments = editor["scan_fragments"]
        self.assertEqual(set(fragments), set("012345"))
        self.assertEqual([fragments[str(i)] for i in range(4)], ["unclear_degree"] * 4)
        for n in (1, 2):
            self.assertIn(f"c3 第 {n} 处（温度", fragments["4"]["reading_hint"])
        self.assertIn("c5 第 1 处（温度", fragments["5"]["reading_hint"])
        self.assertNotIn("scan_fragments", send("/editor", controls))
        for path in ("/check", "/upload"):
            data = send(path, positive)
            self.assertEqual(data["stats"]["scan_fragments"], fragments)
            self.assertNotIn("20 0C", str(data))
            self.assertEqual(send(path, positive, export_indices="[1]")["stats"]["scan_fragments"],
                             {"1": "unclear_degree"})
            self.assertNotIn("scan_fragments", send(path, corrected)["stats"])
            self.assertNotIn("scan_fragments", self.client.post(path, data={"text": positive}).get_json()["stats"])

    def test_temperature_unit_after_the_blank_is_checked_without_confusing_english_of(self):
        text = ("Q: Temperature ___ OF. A: -20\nQ: Low temperature ___ oc.\nA: —5\n"
                "气温{{c1::一 5}} 。 C。\n问：水的沸点 ___ 0 C。答：100\n室内温度{{c2::20::读数}} O C。")
        report = self.client.post("/pdf/check-text", data={"text": text}).get_json()
        self.assertEqual((report["notes"], report["cards"], report["issues"]), (5, 5, {}))
        self.assertEqual([ns for hint, ns in report["symbols"].items() if "度数符号" in hint], [[1, 3, 4, 5, 6]])
        clean = ("Q: Temperature ___ °F. A: -20\n气温{{c1::−5}} ℃。\n问：气温编号 ___ OF。答：20\n"
                 "Q: Temperature ___ of sample. A: 10\nQ: Temperature {{c1::reading}} of.\n问：单词 ___ OF。答：15")
        self.assertNotIn("symbols", self.client.post("/pdf/check-text", data={"text": clean}).get_json())

    def test_revising_temperature_rechecks_units_outside_the_blank(self):
        prior = self.client.post("/upload", data={"text": "Temperature {{c1::-19}} OF."}).get_json()
        package = self.root / "output" / prior["files"]["apkg"]
        text = "Temperature {{c1::-20}} OF."

        def export(**options):
            return self.upload([SCAN], previous_pdf=(io.BytesIO(package.read_bytes()), "v1.apkg"),
                               update_cloze_answers="true", page_texts=json.dumps([dict(file=1, page=1, text=text)]),
                               **options).get_json()

        data = export()
        self.assertEqual(data["stats"]["review_revisions"], 1)
        fixed = export(edits=json.dumps({"0": {"front": "Temperature {{c1::-20}} °F.", "back": ""}}))
        # 修正空外的单位会改变题面，不得凭空位直接覆盖旧卡。
        self.assertEqual((fixed["stats"]["notes_generated"], fixed["stats"]["answers_revised"]), (1, 0))
        self.assertNotIn("review_revisions", fixed["stats"])

    def test_measurement_checks_cover_split_digits_and_leading_dots_without_rewriting(self):
        text = ("问：电压？答：1 2 V\nQ2. 温度？\nA2. 1 00 ℃\n问：气温？答：· 15 ℃\n问：容积？答：\n"
                "1 2 cm³\nQ3. 强度？ A3. ＋ １　２ mA Q4. 误差？ A4. ± 1 6.8％")
        report = self.client.post("/pdf/check-text", data={"text": text, "bidirectional": "true"}).get_json()
        self.assertEqual((report["notes"], report["cards"], report["issues"]), (6, 12, {}))
        self.assertEqual(sorted(report["symbols"].values()), [[1, 3, 6, 7], [4]])
        pages = json.dumps([dict(file=1, page=1, text=text)])
        data = self.upload([SCAN], page_texts=pages, format="all").get_json()
        self.assertEqual(data["stats"]["notes_generated"], 6)
        records = json.loads((self.root / "output" / data["files"]["flashcards"]).read_text("utf8"))
        self.assertEqual([r["back"] for r in records[:3]], ["1 2 V", "1 00 ℃", "· 15 ℃"])
        for reason in ("分开的数字", "数值前有点号"):
            self.assertIn(reason, data["issue_report"])
        for value in ("1 2 V", "1 00 ℃", "· 15 ℃", "1 2 cm³"):
            self.assertNotIn(value, str(report) + data["issue_report"])

        clean = ("问：海拔？答：1 000 m\n问：频率？答：12\u202f345\u202f678 Hz\n问：电压？答：- 12 V\n"
                 "问：编号？答：3 4 V\n问：值？答：± 1.5 V\n问：温度？答：100 ℃\n问：列表？答：1 2 3\n"
                 "问：坐标？答：1 2 m 3 m\n· 15 ℃\n问：例子？答：\n\n1 2 m\nQ3: 电源？\nA4: 1 2 V")
        self.assertNotIn("symbols", self.client.post("/pdf/check-text", data={"text": clean}).get_json())

    def test_low_resolution_readings_warn_on_original_lines_and_never_create_pairs_or_correct_digits(self):
        bare = "03 电流\n\n住 5 mA\n\n1 彐波长\n\n6S0 nm\n\n18 长度\n\n住 42 mm\n\n问：页数？答：2"
        report = self.client.post("/pdf/check-text", data={"text": bare}).get_json()
        self.assertEqual(report["notes"], 1)
        self.assertEqual(sorted(report["symbols"].values()), [[3, 11], [7]])
        text = ("问：波长是多少？答：6S0 nm\nQ: Wavelength? A: 6S0 nm\n波长{{c2::6S0}} nm\n"
                "问：电流？答：住 5 mA\n问：长度？\n答：住 42 mm\n电流为 {{c5::住 5}} mA\n长度 ___ mm。答：住 42\n"
                "问：用科学记数法表示电场强度？答：5.0 x 1003 V/m\nQ: Electric field in scientific notation? A: 5.0 x 1003 V/m")
        report = self.client.post("/pdf/check-text", data={"text": text}).get_json()
        self.assertEqual((report["notes"], sorted(report["symbols"].values())),
                         (9, [[1, 2, 3], [4, 6, 7, 8], [9, 10]]))
        result = self.upload([SCAN], page_texts=json.dumps([dict(file=1, page=1, text=text)]), format="all").get_json()
        self.assertEqual(result["stats"]["files"][0]["page_issues"]["symbols"], [1])
        cards = json.loads((self.root / "output" / result["files"]["flashcards"]).read_text("utf8"))
        for i, answer in [(0, "6S0 nm"), (3, "住 5 mA"), (4, "住 42 mm"), (7, "5.0 x 1003 V/m")]:
            self.assertEqual(cards[i]["back"], answer)
            self.assertNotIn(answer, str(report) + result["issue_report"])
        clean = ("Q: Wavelength? A: 650 nm\n问：波长型号？答：6S0 nm\nQ: Wavelength code? A: 6S0 nm\n"
                 "问：电流？答：0.5 mA\n问：长度？\n答：0.42 mm\n问：住宿？答：住 42 号\n问：电流？答：住 5 晚\n"
                 "问：电场强度？答：5.0 x 1003 V/m\nQ: Calculation? A: 5.0 x 1003 V/m\n"
                 "问：电场强度？答：5.0 × 10⁻³ V/m\n编号\n6S0 nm\n型号\n住 5 mm")
        self.assertNotIn("symbols", self.client.post("/pdf/check-text", data={"text": clean}).get_json())

    def test_readings_with_lookalike_letters_warn_without_rewriting_answers_or_formulas(self):
        text = ("Q: Water density? A: I g/cm3\nQ: Distance? A: IO km\nQ: Speed? A: I IO m/s\n"
                "问：油的密度？答：9S0 kg/m³\nQ1. Volume?\nA1. IO cm3\n问：高度？答：\nO.15 m\n"
                "问：木板宽度？答：150 llllll\n问：水的密度？答：1 g/C111 3\n问：质量？答：巧 0 mg")
        report = self.client.post("/pdf/check-text", data={"text": text}).get_json()
        self.assertEqual((report["notes"], report["cards"], report["issues"]), (9, 9, {}))
        self.assertEqual([ns for reason, ns in report["symbols"].items() if "形似数字" in reason],
                         [[1, 2, 3, 4, 6, 8, 11]])
        self.assertEqual([ns for reason, ns in report["symbols"].items() if "单位中的 m" in reason], [[9, 10]])
        pages = json.dumps([dict(file=1, page=1, text=text)])
        data = self.upload([SCAN], page_texts=pages, format="all").get_json()
        self.assertEqual(data["stats"]["files"][0]["page_issues"]["symbols"], [1])
        self.assertIn("形似数字", data["issue_report"])
        records = json.loads((self.root / "output" / data["files"]["flashcards"]).read_text("utf8"))
        for index, answer in [(0, "I g/cm3"), (1, "IO km"), (3, "9S0 kg/m³"), (6, "150 llllll"), (8, "巧 0 mg")]:
            self.assertEqual(records[index]["back"], answer)
            self.assertNotIn(answer, str(report) + data["issue_report"])

        clean = ("Q: Water density? A: 1 g/cm3\nQ: Distance? A: 10 km\nQ: Speed? A: 110 m/s\n"
                 "问：密度？答：950 kg/m³\n问：电功率公式？答：I V\nQ: Power? A: IV\nQ: Mass? A: Ig\n"
                 "问：宽度？答：150 mm\n问：质量？答：150 mg\n问：长度型号？答：IO km\nQ: Code? A: IO km\n"
                 "Q: Current user? A: I am\nQ: Current? A: 105 mA\n问：速度？答：1 000 m/s")
        self.assertNotIn("symbols", self.client.post("/pdf/check-text", data={"text": clean}).get_json())

    def test_power_volume_and_compound_unit_readings_are_flagged_without_guessing_a_value(self):
        samples = [("密度", "1 50 g/cm 3"), ("功率", "1 50 kW"), ("容量", "1 50 mL"), ("体积", "1 50 L"),
                   ("截面积", "1 50 dm2"), ("速度", "1 50 km/h"), ("加速度", "1 50 cm/s²"),
                   ("总功率", "巧 0 w"), ("水的体积", "巧 0 L"), ("频率", "巧 0 kHz"), ("功率", "150 Mw")]
        text = "\n".join(f"问：{q}？答：{a}" for q, a in samples) + "\nQ: Laser power?\nA: 150 mw"
        report = self.client.post("/pdf/check-text", data={"text": text}).get_json()
        self.assertEqual(report["notes"], 12)
        for reason, lines in [("分开的数字", list(range(1, 8))), ("形似数字", [8, 9, 10]), ("大小写", [11, 13])]:
            self.assertEqual([ns for k, ns in report["symbols"].items() if reason in k], [lines])
        pages = json.dumps([dict(file=1, page=1, text=text)])
        data = self.upload([SCAN], page_texts=pages, format="all").get_json()
        records = json.loads((self.root / "output" / data["files"]["flashcards"]).read_text("utf8"))
        self.assertEqual([r["back"] for r in records], [a for _, a in samples] + ["150 mw"])
        for answer in ("150 mw", "1 50 g/cm 3", "巧 0 kHz"):
            self.assertNotIn(answer, str(report) + data["issue_report"])
        clean = ("Q: Laser power? A: 150 mW\n问：总功率？答：1 000 MW\n问：功率？答：150 W\n"
                 "问：速度？答：150 km/h\n问：密度？答：1 000 kg/m³\n问：横截面积？答：12 345 dm²\n"
                 "问：功率型号？答：150 mw\nQ: Model power? A: 150 mw\n问：容量？答：150 mL\n"
                 "问：频率？答：150 kHz\n问：英文缩写？答：150 mw\nQ: Power? A: IV")
        self.assertNotIn("symbols", self.client.post("/pdf/check-text", data={"text": clean}).get_json())

    def test_scan_micro_prefix_review_requires_matching_quantity_and_preserves_readings(self):
        text = ("Q: Length reading? A: 13 prn\n问：宽度是多少？答：15 pm\n问：距离 ___ gm。答：18\n"
                "问：额定电流？答：15 PA\nQ: What voltage?\nA: 13 pv\nQ: Power reading? A: 15 1-LW\n"
                "电流{{c2::18 PIA}}\nQ: Output voltage {{c1::17}} g V")
        report = self.client.post("/pdf/check-text", data={"text": text}).get_json()
        self.assertEqual((report["notes"], report["cards"]), (8, 8))
        self.assertEqual([ns for hint, ns in report["symbols"].items() if "微米" in hint], [[1, 2, 3]])
        self.assertEqual([ns for hint, ns in report["symbols"].items() if "微符号" in hint], [[4, 6, 7, 8, 9]])
        pages = json.dumps([dict(file=1, page=1, text=text)])
        data = self.upload([SCAN], page_texts=pages, format="all").get_json()
        records = json.loads((self.root / "output" / data["files"]["flashcards"]).read_text("utf8"))
        for value in ("13 prn", "15 pm", "15 PA", "13 pv", "15 1-LW", "18 PIA"):
            self.assertIn(value, str(records))
            self.assertNotIn(value, str(report) + data["issue_report"])
        clean = ("Q: Length? A: 13 μm\n问：长度？答：15 µm\n问：电流？答：15 μA\nQ: Power? A: 15 pW\n"
                 "Q: Current voltage? A: 13 pV\n问：电流？答：15 pA\nQ: Pressure? A: 15 Pa\n"
                 "问：电流表型号？答：15 PA\nQ: Current time? A: 3 pm\nQ: Power model? A: 15 PW\n"
                 "Q: Length of time? A: 2 pm\n问：缩写？答：15 pm\n问：功率？答：15 MW")
        self.assertNotIn("symbols", self.client.post("/pdf/check-text", data={"text": clean}).get_json())

    def test_resistance_scans_check_damaged_digits_and_units_even_before_tolerances(self):
        from core.page_checks import symbol_checks, unit_variants

        for value, old in [("IO kQ", "10 kΩ"), ("IO Q", "10 Ω"), ("1 .O MQ", "1.0 MΩ"),
                           ("4.7 ICQ", "4.7 kΩ"), ("−1.O MΩ", "-1.0MΩ"), ("I0 kO", "10 kΩ"),
                           ("1O Ω", "10Ω"), ("1.O k0", "1.0 kΩ")]:
            with self.subTest(value=value):
                self.assertIn(old, set(unit_variants(value)))
                self.assertIn("Ω", str(symbol_checks("Q: Resistance 8? A: " + value)))
        for text in ("问：总电阻？答：IO kQ ±5%", "问：阻值？答：R1 = 1 .O MQ，R2 = 15 kΩ",
                     "问：电阻？答：４.７ ＩＣＱ（千欧）", "电阻 {{c2::IO}} kQ", "电阻 {{c5::4.7 ICQ}}",
                     "Q: Resistance? A: 4.7 ICQ or 4700 Ω", "问：电阻 ___ MQ。答：1 .O"):
            self.assertIn("Ω", str(symbol_checks(text)), text)
        for text in ("Q: Resistance? A: 10 Ω", "问：电阻？答：1.0 MΩ", "问：电阻值？答：10 kΩ ±5%",
                     "问：电阻型号？答：IO kQ", "问：电阻？答：4.7 ICQ2", "问：电阻？答：IO Q2",
                     "问：电阻与热量？答：2Q", "问：电阻与电荷量？答：IO Q", "问：软件？答：4.7 ICQ",
                     "Q: Resistance code? A: 4.7 ICQ", "问：电阻？答：R1 < 0", "问：电阻 ___ Ω。答：10"):
            self.assertFalse(symbol_checks(text), text)
        for value, old in (("1 .O MQ", "10 MΩ"), ("IO kQ", "10 MΩ"), ("IO Q", "10 kΩ"),
                           ("−4.7 ICQ", "4.7 kΩ"), ("1 .O MQ", "1 MΩ"), ("IO Q2", "10 Ω")):
            self.assertNotIn(old, set(unit_variants(value)))

    def test_damaged_electrical_readings_need_the_matching_quantity_and_a_complete_short_value(self):
        from core.page_checks import symbol_checks

        lines = [
            "Q: Power 12? A: 3.2 rnW", "问：功率？答：−3.2 rnW", "电压 {{c2::+10 rnV}}",
            "Q: Current? A: 0.3 rnA", "Q: Capacitance 3? A: IO pF", "问：电容？答：IO nF",
            "问：电容值？答：IO HF", "Q: Voltage 8? A: IO WV", "Q: Current 8? A: IO PA",
            "Q: Power? A: IO gW", "Q: Voltage? A: 3.2 gv", "问：电容器？答：３.２ ｒｎＦ",
            "电容 ___ pF。答：IO", "Q: Voltages? A: 12 mV and 13 rnV",
            "电压 {{c2::15 mV}} 和 {{c5::IO WV}}", "问：电容 ___ 和 ___。答：15 pF；IO pF",
            "Q: Capacitances? A: 5 nF and IO pF", "问：电流？答：3.2 mA 和 IO PA",
        ]
        for text in lines:
            with self.subTest(text=text):
                self.assertTrue(symbol_checks(text))
        self.assertEqual(list(symbol_checks("问：电容值？\n答：IO pF").values()), [[2]])
        clean = [
            "Q: Capacitance? A: 10 pF", "问：电容器？答：10 µF", "Q: Current? A: 12 pA",
            "Q: Power? A: 3.2 MW", "Q: Voltage? A: 10 μV", "Q: Power? A: 3.2 mW",
            "问：电容值？答：10 mF", "问：温度？答：10 °F", "Q: Sample? A: 3.2 rnW",
            "问：电压表型号？答：IO WV", "Q: Power model? A: 3.2 rnW", "Q: Voltage variable? A: 3gv",
            "问：电压表达式？答：2rnV", "Q: Current? A: IO pF", "问：功率？答：3.2 rnV",
            "问：电容？答：IOpF", "问：电容？答：I/O pF", "问：电流？答：2 nA", "问：功率？答：3.2 rnW + x",
            "Q: Voltage variables? A: IO WV and 3.2 rnV", "问：电容？答：15 pF 和 IO pF + x",
        ]
        for text in clean:
            with self.subTest(text=text):
                self.assertFalse(symbol_checks(text))

    def test_electrical_ocr_candidates_verify_the_whole_prior_reading_and_never_replace_text(self):
        from core.page_checks import unit_variants

        cases = [("3.2 rnW", "3.2 mW"), ("−3.2 rnV", "-3.2mV"), ("0.3 rnA", "0.3 mA"),
                 ("IO pF", "10 pF"), ("IO pF", "10 μF"), ("IO HF", "10 µF"),
                 ("IO WV", "10 μV"), ("IO PA", "10 µA"), ("IO gW", "10 μW"), ("3.2 gv", "3.2 µV")]
        for damaged, old in cases:
            with self.subTest(damaged=damaged, old=old):
                self.assertIn(old, set(unit_variants(damaged)))
        for damaged, old in (("IO pF", "11 μF"), ("3.2 rnW", "3.2 MW"), ("IO WV", "−10 μV"),
                             ("−3.2 rnW", "3.2 mW"), ("IOpF", "10 pF"), ("IO PA", "10 µV")):
            self.assertNotIn(old, set(unit_variants(damaged)))

        old = "Q: Sample? A: 10 μF\n读数 {{c2::3.2 mW}} 和 {{c5::4.2 mW}}"
        scan = old.replace("10 μF", "IO pF").replace(" mW", " rnW")
        prior = self.client.post("/upload", data={"text": old}).get_json()
        package = self.root / "output" / prior["files"]["apkg"]

        def compare(**options):
            return self.upload([SCAN], previous_pdf=(io.BytesIO(package.read_bytes()), "old.apkg"),
                               update_answers="true", update_cloze_answers="true", full_preview="1",
                               page_texts=json.dumps([dict(file=1, page=1, text=scan)]), **options).get_json()

        data = compare()
        self.assertEqual((data["stats"]["answers_revised"], data["stats"]["review_revisions"]), (2, 2))
        self.assertTrue(all(item["review_revision"] for item in data["preview"]))
        self.assertNotIn("10 μF", str(data))
        self.assertNotIn("3.2 mW", str(data))
        corrected = compare(edits=json.dumps({"0": {"front": "Sample?", "back": "10 μF"},
                                              "1": {"front": old.splitlines()[1], "back": ""}}))
        self.assertEqual(corrected["stats"]["previous_matches"], 2)
        self.assertNotIn("review_revisions", corrected["stats"])

    def test_corrected_micro_units_clear_revision_alerts_for_qa_and_cloze(self):
        old = "Q: Length reading? A: 12 μm\n电流{{c2::12 μA}}"
        text = "Q: Length reading? A: 13 prn\n电流{{c2::15 PA}}"
        prior = self.client.post("/upload", data={"text": old}).get_json()
        package = self.root / "output" / prior["files"]["apkg"]

        def export(**options):
            return self.upload([SCAN], previous_pdf=(io.BytesIO(package.read_bytes()), "v1.apkg"),
                               update_answers="true", update_cloze_answers="true",
                               page_texts=json.dumps([dict(file=1, page=1, text=text)]), **options).get_json()

        result = export()
        self.assertEqual((result["stats"]["answers_revised"], result["stats"]["review_revisions"]), (2, 2))
        self.assertNotIn("13 prn", str(result))
        self.assertNotIn("15 PA", str(result))
        fixed = export(edits=json.dumps({"0": {"front": "Length reading?", "back": "13 μm"},
                                          "1": {"front": "电流{{c2::15 μA}}", "back": ""}}))
        self.assertEqual(fixed["stats"]["answers_revised"], 2)
        self.assertNotIn("review_revisions", fixed["stats"])

    def test_missing_unit_exponents_are_flagged_only_for_the_matching_quantity(self):
        text = ("问：正方形面积是多少？答：16 cm\n问：房间面积？答：30 m\nQ1. 水的密度？\nA1. 1 g/cm\n"
                "Q2: 物体的密度？ A2: 950 kg/m\n问：加速度约为多少？答：4 m/s\n问：体积？答：\n0 · 3 m\n"
                "Q: Volume of the tank? A: 12 ms\nQ: Total area? A: 30 rn2\nQ: Area of the square?\nA: 16 cm")
        report = self.client.post("/pdf/check-text", data={"text": text}).get_json()
        self.assertEqual((report["notes"], report["cards"], report["issues"]), (9, 9, {}))
        self.assertEqual([ns for reason, ns in report["symbols"].items() if "单位中的上标" in reason],
                         [[1, 2, 4, 5, 6, 8, 9, 10, 12]])
        pages = json.dumps([dict(file=1, page=1, text=text)])
        data = self.upload([SCAN], page_texts=pages, format="all").get_json()
        self.assertEqual(data["stats"]["files"][0]["page_issues"]["symbols"], [1])
        self.assertIn("单位中的上标", data["issue_report"])
        records = json.loads((self.root / "output" / data["files"]["flashcards"]).read_text("utf8"))
        for i, answer in [(0, "16 cm"), (3, "950 kg/m"), (6, "12 ms"), (7, "30 rn2")]:
            self.assertEqual(records[i]["back"], answer)
            self.assertNotIn(answer, str(report) + data["issue_report"])

        clean = ("问：正方形面积是多少？答：16 cm²\n问：房间面积？答：30 m2\n问：体积？答：8 cm^3\n"
                 "问：水的密度？答：1 g/cm³\n问：物体加速度？答：3 m/s²\nQ: Volume of the tank? A: 12 m³\n"
                 "Q: Total area? A: 30 km2\n问：题目编号？答：12 ms\n问：线密度？答：2 g/m\n问：线性密度？答：3 g/m\n"
                 "Q: Linear density? A: 1 g/m\nQ: What is the width of the area? A: 16 cm\n"
                 "问：面积？答：90\n问：体积为 40 m³，长是多少？答：10 m\nQ3: 面积？\nA4: 1 cm")
        self.assertNotIn("symbols", self.client.post("/pdf/check-text", data={"text": clean}).get_json())

    def test_tolerance_check_locates_damaged_percentages_and_preserves_unit_checks_on_both_sides(self):
        from core.page_checks import symbol_checks

        damaged = [
            "Q: Meter 6? A: 3.2 mw ±50/0", "问：电阻？答：4.7 kΩ ±5O/O", "问：电压？答：1.8 V ±0.50/0",
            "问：电容？答：4.7 μF ±", "电流为 {{c2::10 mA ± 1 0 / 0}}", "阻值是 {{c5::4.7}} kΩ ±50/0",
            "问：温度？答：18 °C ±%", "Q: Power? A: 3.2 mw ±5%", "Q: Capacitance? A: IO pF ±5%",
            "问：电压？答：12.8 mv ±1%", "电压为 {{c2::10 pv ±5%}}", "Q: Voltage? A: 12.8 mV ±0.1 mv",
            "问：电流？答：1.8 mA ±0.05 ma", "问：电压？答：12.8 rnV ±1%", "Q: Current? A: 12 PA ±5%",
        ]
        response = self.client.post("/pdf/check-text", data={"text": "\n".join(damaged)}).get_json()
        alerts = response["symbols"]
        self.assertEqual(sorted({line for lines in alerts.values() for line in lines}), list(range(1, 16)))
        self.assertEqual(next(lines for reason, lines in alerts.items() if "百分号" in reason), list(range(1, 8)))
        for reading in ("3.2 mw", "IO pF", "50/0", "10 pv"):
            self.assertNotIn(reading, str(response))
        self.assertEqual(list(symbol_checks("Q: Meter 6?\nA: 3.2 mw ±50/0").values()), [[2]])
        clean = [
            "Q: Power? A: 3.2 mW ±5%", "问：电容是多少？答：47 pF ±5%", "问：电阻是多少？答：4.7 kΩ ±5%",
            "问：电流？答：1.8 mA ±0.05 mA", "Q: Voltage? A: 12.8 mV ±0.1 mV", "温度为 {{c2::30°C ±2 °C}}",
            "Q: Ratio? A: 10±5/10", "Q: Meter 6? A: 3.2 mW ±5/10", "问：公式怎么写？答：a ± b",
            "问：电压公式？答：3 mv ±5%", "问：代码？答：1mV ±50/0", "问：数学符号？答：±",
            "Q: Power? A: p ± 50/0", "电压是 {{c2::12 mV}} ±{{c3::0.1 mV}}", "Q: Current? A: 12 pA ±5%",
            "问：电压是多少？答：1.8 V ±0.5%", "长度为 {{c2::10 mm}} ±0.2 mm", "问：电压 ___ ± ___？答：12 mV；0.1 mV",
        ]
        self.assertEqual(symbol_checks("\n".join(clean)), {})

    def test_tolerance_scan_checks_letters_in_both_readings_and_marks_only_the_affected_revisions(self):
        from core.page_checks import symbol_checks

        bad = [
            "Q: Input voltage? A: -I .28 V ±O.OI V", "Q: Probe voltage? A: 12.8 mV ±I%",
            "Q: Resistance R3? A: 4.7 kΩ ±S%", "电容是 {{c5::47 pF ±I%}}",
            "电流为 {{c2::12 mA ±0.OI mA}}", "问：电压？答：１２ ｍＶ ±ｌ％",
            "电流为 {{c2::12}} mA ±0.OI mA", "Q: Resistance? A: 4.7 kΩ ±IO/0",
            "电压为 {{c2::—I.28 V ±O.OI V}}", "问：长度？答：10 m ±0.l m",
        ]
        clean = [
            "Q: Input voltage? A: -1.28 V ±0.01 V", "Q: Probe voltage? A: 12.8 mV ±1%",
            "Q: Resistance R3? A: 4.7 kΩ ±5%", "电容是 {{c5::47 pF ±1%}}", "电流为 {{c2::12 mA ±0.01 mA}}",
            "Q: Voltage formula? A: 12 mV ±I%", "问：电容编号？答：47 pF ±I%", "问：电压？答：I V ± I V",
            "Q: Current? A: 12 mA ±I", "Q: Voltage? A: 12 V ± 1.0 mV", "Q: Ratio? A: 2 ±I%",
            "Q: Input voltage? A: 12 V ±5O Hz", "Q: Voltage code? A: 12 V ±I%",
        ]
        resp = self.client.post("/pdf/check-text", data={"text": "\n".join(bad + clean)}).get_json()
        self.assertEqual(list(resp["symbols"].values()), [list(range(1, len(bad) + 1))])
        self.assertIn("容差", next(iter(resp["symbols"])))
        self.assertNotIn("O.OI", str(resp))
        self.assertEqual(list(symbol_checks("Q: Probe voltage?\nA: 12.8 mV ±I%").values()), [[2]])

        def generate(lines, **options):
            page = json.dumps([dict(file=1, page=1, text="\n".join(lines))])
            result = self.upload([SCAN], page_texts=page, **options)
            self.assertEqual(result.status_code, 200, result.get_json())
            return result.get_json()

        with patch("core.anki_exporter.time", return_value=1750000000):
            initial = generate(clean[:5] + ["Q: Power? A: 3 mW ±1%"])
        prior = (self.root / "output" / initial["files"]["apkg"]).read_bytes()
        for rows, alerts in ((bad, 5), (clean, 0)):
            data = generate(rows[:5] + ["Q: Power? A: 4 mW ±1%"], update_answers="true",
                            update_cloze_answers="true", previous_pdf=(io.BytesIO(prior), "旧.apkg"))
            stats = data["stats"]
            self.assertEqual((stats["previous_matches"], stats["answers_revised"]), (6, 1 + alerts))
            self.assertEqual(stats.get("review_required", 0), alerts)
            self.assertNotIn("O.OI", str(data))

    def test_incomplete_readings_on_scans_warn_until_repaired_without_marking_unit_questions(self):
        prior = ("Q: Charge? A: 1.6 × 10⁻¹⁹ C\nQ: Wavelength? A: 10⁻⁹ m\nQ: Voltage? A: 10⁻⁹ V\n"
                 "Q: Accuracy? A: ± 1%\n问：容差？答：± 5%\n能量 {{c5::2.1 × 10⁻³}} J")
        current = ("Q: Charge? A: 1.6 x C\nQ: Wavelength? A: 1 ODD m\nQ: Voltage? A: V\n"
                   "Q: Accuracy? A: ± 10/0\n问：容差？答：±\n能量 {{c5::2.1 x}} J")
        report = self.client.post("/pdf/check-text", data={"text": current}).get_json()
        self.assertEqual((report["notes"], report["cards"]), (6, 6))
        self.assertCountEqual(report["symbols"].values(), [[1, 2, 6], [3], [4, 5]])

        def pages(text):
            return json.dumps([dict(file=1, page=1, text=text)])

        first = self.upload([SCAN], page_texts=pages(prior)).get_json()
        package = self.root / "output" / first["files"]["apkg"]

        def export(**extra):
            return self.upload([SCAN], page_texts=pages(current), update_answers="true", update_cloze_answers="true",
                               previous_pdf=(io.BytesIO(package.read_bytes()), "原.apkg"), **extra).get_json()

        result = export(full_preview="1")
        self.assertEqual(result["stats"]["review_revisions"], 6)
        self.assertTrue(all(note["review_revision"] for note in result["preview"]))
        self.assertNotIn("1 ODD m", str(report) + str(result))
        corrected = json.dumps({"2": {"front": "Voltage?", "back": "10⁻⁹ V"}})
        self.assertNotIn("review_revisions", export(edits=corrected, export_indices="[2]")["stats"])
        clean = ("Q: Unit of voltage? A: V\nQ: Charge? A: 1.6 × 10⁻¹⁹ C\n问：电阻单位？答：Ω\n"
                 "问：容差符号？答：±\n电压是 3 {{c2::V}}\n问：电压单位为 ___？答：V\nQ: Accuracy? A: ± 1%")
        self.assertNotIn("symbols", self.client.post("/pdf/check-text", data={"text": clean}).get_json())

    def test_damaged_power_markers_in_readings_are_visible_before_the_first_import(self):
        text = ("Q: Distance? A: 10=6 m\nQ: Mass? A: 1 x 10A-3 kg\nQ: Small reading?\nA: IOA-4\n"
                "问：重量？答：1 × 10 ^ 一 3 kg\n问：读数？答：10 ^ 一 4\n问：频率？答：3 × IO^-3 Hz\n"
                "质量 {{c5::1 x IOA-3}} kg\n问：距离 ___ m？答：１０＝６")
        report = self.client.post("/pdf/check-text", data={"text": text}).get_json()
        self.assertEqual((report["notes"], report["cards"]), (8, 8))
        self.assertEqual([rows for msg, rows in report["symbols"].items() if "指数" in msg],
                         [[1, 2, 4, 5, 6, 7, 8, 9]])
        pages = json.dumps([dict(file=1, page=1, text=text)])
        result = self.upload([SCAN], page_texts=pages).get_json()
        self.assertIn("指数", result["issue_report"])
        self.assertNotIn("IOA-4", str(report) + result["issue_report"])
        data = {"file": (io.BytesIO(synthetic_pdf([SCAN])), "教材.pdf"), "page_texts": pages}
        notes = self.client.post("/editor", data=data).get_json()["notes"]
        self.assertEqual([row["back"] for row in notes[:3]], ["10=6 m", "1 x 10A-3 kg", "IOA-4"])
        clean = ("问：电流？答：10 A\n问：电流？答：10A-3 mA\n问：读数？答：10^−4\n问：长度？答：1003 m\n"
                 "Q: Code for small reading? A: IOA-4\n问：质量？答：1 × 10⁻³ kg\n问：算式？答：10=10\n"
                 "Q: Reading? A: 10 = 10\nQ: Distance? A: 10-6 m\n质量 {{c5::10^-3}} kg")
        self.assertNotIn("symbols", self.client.post("/pdf/check-text", data={"text": clean}).get_json())

    def test_flattened_exponents_warn_only_in_context_without_rewriting_the_answer(self):
        text = ("问：用科学记数法表示一千？答：1 × 1 03\n问：二万的科学计数氵去？答：2 × 104\n"
                "问：一微米等于多少米？答：1 × 1 0 一 6 m\n问：一公顷等于多少平方米？答：1 × 104 m2\n"
                "Q1. Scientific notation?\nA1. 2.1 x 107\nQ2. 科学计数法？ A2. 4 × 10")
        report = self.client.post("/pdf/check-text", data={"text": text}).get_json()
        self.assertEqual(report["notes"], 6)
        self.assertEqual(list(report["symbols"].values()), [[1, 2, 3, 4, 6, 7]])
        pages = json.dumps([dict(file=1, page=1, text=text)])
        result = self.upload([SCAN], page_texts=pages).get_json()
        self.assertIn("上标", result["issue_report"])
        self.assertNotIn("2.1 x 107", str(report) + result["issue_report"])
        data = {"file": (io.BytesIO(synthetic_pdf([SCAN])), "教材.pdf"), "page_texts": pages}
        notes = self.client.post("/editor", data=data).get_json()["notes"]
        self.assertEqual(notes[0]["back"], "1 × 1 03")

        clean = ("问：用科学记数法表示一千？答：1 × 10³\n问：用科学计数法表示？答：1 × 10⁻⁶ m\n"
                 "Q: Scientific notation? A: 1.5 x 10^3\n问：一公顷等于多少平方米？答：1 × 10⁴ m²\n"
                 "问：乘法？答：1 × 103\n问：等于多少？答：3 × 100 m\n问：编号？答：2X107")
        self.assertNotIn("symbols", self.client.post("/pdf/check-text", data={"text": clean}).get_json())

    def test_ocr_checks_lost_electrical_units_and_suspect_symbols_without_assuming_a_scale(self):
        text = ("问：电阻是多少？答：470\nQ1. 总电阻为多少？\nA1. 4.7\n问：阻值是多少？答：1.0 MQ\n"
                "电阻 {{c2::470 0}}\n电阻 {{c4::12}} kQ\n问：电阻 ___ Q。答：330\n"
                "问：电流是多少？答：一 1 5\n问：长度单位？答：um\nQ: Unit of length? A: pm\n"
                "Q: What is the resistance? A: 0.25\n问：电压是多少？答：\n−１２")
        report = self.client.post("/pdf/check-text", data={"text": text}).get_json()
        self.assertEqual((report["notes"], report["cards"], report["issues"]), (11, 11, {}))
        for term, lines in (("单位是否漏读", [1, 3, 8, 11, 13]), ("Ω", [4, 5, 6, 7]),
                            ("微米", [9, 10]), ("负号", [8])):
            self.assertEqual([rows for hint, rows in report["symbols"].items() if term in hint], [lines])
        data = self.upload([SCAN], format="all", page_texts=json.dumps([dict(file=1, page=1, text=text)])).get_json()
        notes = json.loads((self.root / "output" / data["files"]["flashcards"]).read_text("utf8"))
        for raw in ("1.0 MQ", "470 0", "一 1 5", "0.25"):
            self.assertIn(raw, str(notes))
            self.assertNotIn(raw, str(report) + data["issue_report"])
        clean = ("问：电阻是多少？答：470 Ω\n问：电阻？答：4700\n问：用欧姆表示电阻是多少？答：470\n"
                 "问：电流是多少（只填数字）？答：15\n问：导线电压是多少伏？答：12\n问：电阻个数？答：3\n"
                 "电阻 {{c2::470}} Ω\n问：电流 ___ μA。答：15\n问：长度单位？答：μm\nQ: Unit of length? A: µm\n"
                 "Q: What is the resistance in ohms? A: 470\nQ: Current time? A: 15\n问：皮米符号？答：pm\n"
                 "问：阻值编号？答：470 Q\nQ2. 电阻是多少？\nA3. 470")
        self.assertNotIn("symbols", self.client.post("/pdf/check-text", data={"text": clean}).get_json())

    def test_review_lost_units_on_revised_scan_answers_until_corrected(self):
        old = "问：电阻是多少？答：330 Ω\n电阻 {{c2::330 Ω}}\n问：长度单位？答：mm"
        text = "问：电阻是多少？答：470\n电阻 {{c2::470 Q}}\n问：长度单位？答：pm"
        prior = self.upload([SCAN], page_texts=json.dumps([dict(file=1, page=1, text=old)])).get_json()
        package = self.root / "output" / prior["files"]["apkg"]

        def export(source):
            return self.upload([SCAN], previous_pdf=(io.BytesIO(package.read_bytes()), "v1.apkg"),
                               update_answers="true", update_cloze_answers="true",
                               page_texts=json.dumps([dict(file=1, page=1, text=source)])).get_json()

        result = export(text)
        self.assertEqual((result["stats"]["answers_revised"], result["stats"]["review_revisions"]), (3, 3))
        fixed = export("问：电阻是多少？答：470 Ω\n电阻 {{c2::470 Ω}}\n问：长度单位？答：µm")
        self.assertEqual(fixed["stats"]["answers_revised"], 3)
        self.assertNotIn("review_revisions", fixed["stats"])

    def test_review_resistance_before_tolerance_parentheses_and_parallel_readings_but_not_heat(self):
        text = ("问：电阻为多少？答：4.7 kQ ±5%\n问：标注阻值？答：４．７ ｋＱ（千欧）\n"
                "问：电阻是多少？答：4.7 kQ 或 4700 Ω\n问：下列电阻值为多少？答：R1 = 4.7 kQ，R2 = 10 kΩ\n"
                "Q: Net resistance?\nA: 100 Q +/- 5%\nQ: First resistance? A: 4.7 kQ (kiloohms)\n"
                "Q: Second resistance? A: 4.7 kO or 4700 Ω\n问：并联电阻？答：R1=330 0、R2=220 O\n"
                "电阻 {{c2::4.7}} kQ ±5%\n问：总电阻 ___ kQ（千欧）。答：4.7")
        check = self.client.post("/pdf/check-text", data={"text": text}).get_json()
        self.assertEqual((check["notes"], check["cards"], check["issues"]), (10, 10, {}))
        self.assertEqual([ns for hint, ns in check["symbols"].items() if "电阻单位" in hint],
                         [[1, 2, 3, 4, 6, 7, 8, 9, 10, 11]])
        result = self.upload([SCAN], format="all", page_texts=json.dumps([dict(file=1, page=1, text=text)])).get_json()
        notes = json.loads((self.root / "output" / result["files"]["flashcards"]).read_text("utf8"))
        for raw in ("4.7 kQ ±5%", "4.7 kQ 或 4700 Ω", "100 Q +/- 5%"):
            self.assertIn(raw, str(notes))
            self.assertNotIn(raw, str(check) + result["issue_report"])
        clean = ("问：电阻与热量关系的例子？答：R 加倍时发热量为 2Q\nQ: Heat when resistance doubles? A: 2Q\n"
                 "电阻加倍时电热为 {{c2::2Q}}\n问：电阻与电荷量？答：电荷为 3 Q\n问：电阻是多少？答：4.7 kΩ ±5%\n"
                 "问：电阻的阻值？答：4.7 kΩ 或 4700 Ω\n问：电阻以欧姆为单位，只填数字。答：470\n"
                 "问：电阻？答：10 000 Ω\nQ: Resistance? A: 1.0 MOhm (nominal)\n"
                 "问：电阻型号？答：2Q（加长）\n问：电阻？答：R1=3 kΩ，R2=10 kΩ\n问：电阻？答：470 Q2")
        self.assertNotIn("symbols", self.client.post("/pdf/check-text", data={"text": clean}).get_json())

    def test_damaged_answer_marks_can_report_suspicious_units_without_importing_the_line(self):
        text = ("问：乙电阻为多少？答 · 4 · 7 kQ （干欧）\n问 · 丙电阻是多少？答 · 4 · 7 kQ 或 4700 0\n"
                "问：总电阻是多少？\n答 · 2.2 kQ ±1%\n问：热量和电阻？答 · 2Q\n问：正常？答：原文")
        report = self.client.post("/pdf/check-text", data={"text": text}).get_json()
        self.assertEqual((report["notes"], report["cards"]), (1, 1))
        self.assertTrue(report["issues"])
        self.assertEqual([ns for hint, ns in report["symbols"].items() if "电阻单位" in hint], [[1, 2, 4]])
        self.assertNotIn("4700", str(report))
        self.assertNotIn("干欧", str(report))

    def test_short_measurement_labels_require_a_corresponding_component_and_do_not_rewrite_numbers(self):
        damaged = [
            "Q: Capacitance Cl? A: 10 pF ±5%", "Q: Resistance RI? A: 4.7 kΩ", "Q: Capacitance CIO? A: 22 pF",
            "Q: Resistance R 1 0? A: 4.7 MΩ", "Q: C1O capacitance? A: 10 pF", "Q: Rl resistance? A: 10 Ω",
            "Q: Resistance RO1? A: 5.0 kΩ", "Q: Capacitance CI? A: 10 pF", "问：电容值 Cl？答：10 pF",
            "问：电阻值 RI？答：4.7 kΩ", "问：电容值 C l 0？答：10 nF", "Q: Capacitance Ｃｌ? A: 10 pF",
        ]
        clean = [
            "Q: Capacitance C1? A: 10 pF", "Q: Capacitance C10? A: 22 pF", "Q: Resistance R1? A: 4.7 kΩ",
            "Q: Resistance R10? A: 4.7 MΩ", "Q: Chlorine Cl? A: Cl", "Q: Symbol Cl? A: chlorine",
            "问：化学式 Cl？答：氯", "Q: Voltage RI? A: U", "Q: What is V = RI? A: law",
            "Q: Code of capacitor CI? A: CL-2", "问：电容型号 Cl？答：编号", "Q: Resistance CI? A: type",
            "Q: Capacitance RI? A: 10 pF", "Q: Resistance R 1 kΩ? A: 1", "Q: Resistance R1-O? A: 42",
            "Q: C10 capacitance? A: 10 pF", "Q: R01 resistance? A: 4 Ω", "Q: Power RI? A: U",
            "Q: RI resistance code? A: RI-110", "Q: Formula for resistance RI? A: V=RI",
        ]
        data = {"text": "\n".join(damaged + clean)}
        summary = self.client.post("/pdf/check-text", data=data).get_json()
        self.assertEqual([rows for hint, rows in summary["symbols"].items() if "元件编号" in hint],
                         [list(range(1, len(damaged) + 1))])
        self.assertNotIn("10 pF", str(summary))

        def generate(line):
            page = json.dumps([dict(file=1, page=1, text=line)])
            return self.upload([SCAN], page_texts=page, update_answers="true",
                               previous_pdf=(io.BytesIO("Q: Capacitance C1? A: 10 μF ±5%".encode()), "旧.txt")).get_json()

        first = generate(damaged[0])
        self.assertEqual(first["preview"][0]["front"], "Capacitance Cl?")
        self.assertEqual(first["stats"]["previous_matches"], 0)
        repaired = generate(damaged[0].replace("Cl?", "C1?"))
        self.assertEqual((repaired["stats"]["previous_matches"], repaired["stats"]["reading_revisions"]), (1, 1))

    def test_scan_component_numbers_only_in_electrical_question_context(self):
        text = ("Q: Resistance of RI? A: 470 Ω\nQ: Capacitance of C 1? A: 100 pF\n"
                "Q1. Capacitance of Cl? A1. 40 nF\nQ2. Capacitance of CIO?\nA2. 47 nF\n"
                "问：电阻 ＲＩ ０ 的阻值？答：33 Ω\n问：ＣＩ 两端的电压？答：3.3 V\n"
                "电容 Cll 为 {{c2::10 nF}}。\nQ: Voltage across RI? A: 5 V\n问：电阻 RO 1 阻值？答：1.2 MΩ")
        report = self.client.post("/pdf/check-text", data={"text": text}).get_json()
        self.assertEqual((report["notes"], report["cards"]), (9, 9))
        self.assertEqual([rows for hint, rows in report.get("symbols", {}).items() if "元件编号" in hint],
                         [[1, 2, 3, 4, 6, 7, 8, 9, 10]])
        for answer in ("470", "100 pF", "10 nF"):
            self.assertNotIn(answer, str(report))
        clean = ("Q: Resistance of R1? A: 1.0 kΩ\nQ: Capacitance of C10? A: 22 pF\n"
                 "问：电阻 R01 的阻值？答：330 Ω\n问：R1 两端电压？答：5 V\n"
                 "问：电压 U = RI 表示什么？答：欧姆定律\nQ: What does V=RI mean? A: Ohm's law\n"
                 "问：电阻与电流之积？答：RI\n问：化学式？答：NaCl\nQ: Symbol of chlorine? A: Cl\n"
                 "问：电阻 R 1 kΩ 时的电流？答：1 mA\n问：电阻型号？答：RI-010\nQ: What is ROI? A: Return\n"
                 "Q: Code of Capacitor CI? A: CI-900\n问：电流和电阻的乘积？答：RI")
        self.assertNotIn("symbols", self.client.post("/pdf/check-text", data={"text": clean}).get_json())

    def test_scan_broken_kiloohms_capacitance_and_electrical_case_without_changing_valid_scales(self):
        text = ("Q: Find the resistance. A: RI = 4.7 1<0, R2 = 10\n问：阻值？答：4.7 １＜０\n"
                "电阻 {{c2::4.7}} 1<0\nQ: Maximum resistance? A: RI + R2 = 14.7\n"
                "Q: Capacitance? A: 4.7 1-IF\nQ: Capacitor value?\nA: 4.7 EIF\n"
                "问：电容值？答：4.7 PIF\n问：电容 ___ PIF。答：4.7\n总电容 {{c5::1 5}} n F\n"
                "Q: Voltage drop? A: -15 mv\n问：额定电流？答：150 ma\n问：电容值是多少？答：4.7")
        report = self.client.post("/pdf/check-text", data={"text": text}).get_json()
        self.assertEqual((report["notes"], report["cards"], report["issues"]), (12, 12, {}))
        for term, lines in (("千欧", [1, 2, 3]), ("电阻编号", [4]), ("微符号", [5, 7, 8, 9]),
                            ("分开的数字", [10]), ("大小写", [5, 7, 8, 9, 11, 12]), ("单位是否漏读", [13])):
            self.assertEqual(sorted({n for hint, ns in report["symbols"].items() if term in hint for n in ns}), lines)
        for value in ("4.7", "14.7", "PIF", "EIF", "150 ma"):
            self.assertNotIn(value, str(report))
        clean = ("Q: Resistance? A: 0 < R1 < 10 kΩ\n问：电阻的比较？答：R1<0\n问：不等式？答：1<0\n"
                 "问：电阻？答：4.71<0\n问：电阻？答：R1 + R2 = 14.7 kΩ\n问：电阻型号？答：4.7 1<0\n"
                 "Q: Capacitor value? A: 4.7 μF\nQ: Stray capacitance? A: 22 pF\n问：电容？答：100 µF\n"
                 "问：电容？答：10 mF\n问：电容 ___ nF。答：15\n问：电压？答：−15 mV\n问：电流？答：150 mA\n"
                 "问：缩写？答：4.7 EIF\n问：电压型号？答：15 mv\nQ: Current time? A: 8 pm")
        self.assertNotIn("symbols", self.client.post("/pdf/check-text", data={"text": clean}).get_json())

    def test_paired_readings_check_each_unit_without_changing_the_answers(self):
        text = ("Q: Voltage across two probes? A: 5 mV; 1 mv\nQ: Voltage ___ and ___. A: -5 mV; -2.5 mv\n"
                "Voltage: {{c2::5 mV}} and {{c5::1 mv}}\n双路电压分别为 ___ 和 ___。答：0.2 mV；0.4 mv\n"
                "Probe F: ___ and ___. A: -5.0 mv; -2.5 mv\n温度 {{c2::20 °C}} 和 {{c5::18 C}}\n"
                "电容 ___ 和 ___。答：15 μF；10 PIF\nQ: Values? A: -18 •C; -12 oc\n"
                "Q: Voltage? A: 12 mV, 14 mv\nQ: Voltage? A: 12 mv or 14 mV\n"
                "问：电流？答：0.4 ma、0.8 ma\n问：功率？答：10 mW；15 mw\n"
                "问：温度？\n答：-18 ℃；-12 C\n电阻 {{c2::4.7 kΩ}} 和 {{c5::2.2 kQ}}\n"
                "Q: Voltages? A: 7 mV; 8 mv\nQ: What are the currents? A: 1 mA and 20 ma\n"
                "Q: Two temperatures? A: -5°C; -8 C\nQ: Measurements? A: 15 mv; 25 mv.\n"
                "问：读数？答：-5.0 mv；-2.0 mv。\n问：双路电压分别是多少？答：-0,5 mV；-2,2 mv。")
        report = self.client.post("/pdf/check-text", data={"text": text}).get_json()
        self.assertEqual((report["notes"], report["cards"], report["issues"]), (20, 27, {}))
        for term, lines in (("大小写", [1, 2, 3, 4, 5, 7, 9, 10, 11, 12, 16, 17, 19, 20, 21]),
                            ("°", [6, 8, 14, 18]), ("微符号", [7]), ("Ω", [15])):
            self.assertEqual(sorted({n for hint, ns in report["symbols"].items() if term in hint for n in ns}), lines)
        data = self.upload([SCAN], page_texts=json.dumps([dict(file=1, page=1, text=text)])).get_json()
        self.assertEqual(data["stats"]["notes_generated"], 20)
        self.assertIn("大小写", data["issue_report"])
        for value in ("2.5 mv", "10 PIF", "18 C", "2.2 kQ"):
            self.assertNotIn(value, str(report) + data["issue_report"])

    def test_paired_readings_do_not_guess_units_from_numbers_or_unrelated_text(self):
        clean = ("Q: Voltage? A: 12 mV; 14 MV\nProbe F: ___ and ___. A: -5.0 mV; -2.5 mV\n"
                 "Probe C: ___ and ___. A: -150C; -280C\n问：电荷量？答：15 C；20 C\n"
                 "温度 {{c2::18 °C}} 和电容 {{c5::22 F}}\n电压 {{c2::5 mV}}，动量 {{c3::2 mv}}\n"
                 "Q: Momentum? A: 2 mv or 3 mv\nQ: Probe model? A: 5 mv; 2 mv\n"
                 "Q: Voltage? A: 5; 12\nQ: Voltage? A: 2 mv + 1; 3 mv + 5\n"
                 "问：电压编号？答：10 mv；20 mv\n问：比例？答：1 of 5; 2 of 5\n"
                 "Q: Measurements? A: 1 mV; 2 mA\nQ: Two capacitor charges? A: 2 C; 8 C\n"
                 "Q: Temperatures and charges? A: -16 °C; 1 C\nQ: Voltages? A: 4.7 MV; 2 mV")
        self.assertNotIn("symbols", self.client.post("/pdf/check-text", data={"text": clean}).get_json())

    def test_review_broken_exponents_and_ohm_units_without_altering_the_answers(self):
        text = ("问：指数？答：10 囗 3\n问：长度？答：\n1 0 囗囗 m\nQ1. 质量？ A1. 3 × 10 □ 8 kg\n"
                "Q2: 电阻？\nA2: 470 Q\nQ: Resistance?\nA: 500 kQ\n电阻 R=330 0")
        report = self.client.post("/pdf/check-text", data={"text": text}).get_json()
        self.assertEqual(report["notes"], 5)
        for term, rows in (("指数", [1, 3, 4]), ("Ω", [6, 8, 9])):
            self.assertEqual([ns for reason, ns in report["symbols"].items() if term in reason], [rows])
        pages = json.dumps([dict(file=1, page=1, text=text)])
        data = self.upload([SCAN], page_texts=pages).get_json()
        self.assertEqual(data["stats"]["notes_generated"], 5)
        self.assertIn("方框", data["issue_report"])
        self.assertIn("Ω", data["issue_report"])
        for value in ("10 囗 3", "1 0 囗囗", "470 Q", "500 kQ", "330 0"):
            self.assertNotIn(value, str(report) + data["issue_report"])
        clean = ("问：指数？答：10⁻³\n问：电阻？答：500 kΩ\n问：电阻？答：4700\n问：家庭？答：10 口人\n"
                 "问：序列号？答：10 □ 4\n问：字母？答：500 Q\nQ1. 电阻？\nA2. 470 Q")
        self.assertNotIn("symbols", self.client.post("/pdf/check-text", data={"text": clean}).get_json())
        mismatch = "Q1. 电阻？\nA2. 4 · 7 Q"
        check = self.client.post("/pdf/check-text", data={"text": mismatch}).get_json()
        self.assertEqual(list(check["issues"].values()), [[1]])
        self.assertEqual(list(check["symbols"].values()), [[2]])
        self.assertIn("数字间的点号", str(check["symbols"]))
        self.assertNotIn("Ω", str(check["symbols"]))
        detail = self.client.post("/pdf/check-text", data={"text": "问：结果？答：电阻 470 0"}).get_json()
        self.assertIn("Ω", str(detail["symbols"]))

    def test_scan_flags_truncated_field_and_frequency_without_treating_valid_algebra_as_power(self):
        damaged = [
            "Q: Electric field? A: -5.0 x", "问：场强？答：−5.0 ×", "场强 {{c2::−5.0 x}}",
            "Q: Electric field? A: -5.0 x 10? wm", "场强 {{c2::5.0 × 10?}} wm",
            "Q: Frequency? A: 3.0 x IO? Hz", "问：频率？答：3.0 × 10？ Hz",
            "频率 {{c5::3.0 x 10?}} Hz", "Q: Inductance? A: —8.2 pH",
        ]
        check = self.client.post("/pdf/check-text", data=dict(text="\n".join(damaged))).get_json()
        self.assertEqual(check["notes"], len(damaged))
        self.assertEqual(sorted(check["symbols"].values()), [[1, 2, 3, 4, 5], [6, 7, 8], [9]])
        good = [
            "Q: Electric field? A: -5.0x", "Q: Electric field formula? A: -5.0 x",
            "Q: Electric field? A: 5 x", "Q: Electric field? A: 5.0 x 10⁻³ V/m",
            "问：电场？答：−5.0 x + 2", "Q: Electric field? A: 5.0 × 1003 V/m",
            "Q: Code for frequency? A: 3 x 10? Hz", "问：公式中的频率？答：3 × 10? Hz",
            "Q: Frequency? A: 3.0 x 1023 Hz", "Q: Frequency? A: 3.0 x 10⁻³ Hz",
            "问：频率？答：3.0 × 10? kg", "Q: Unit? A: 3.0 x 10? wm", "Q: Acidity? A: 7 pH",
            "Q: Inductance? A: -8.2 pH", "Q: Pulse width? A: 1.2 ps", "Q: Delay? A: 200 us",
        ]
        self.assertNotIn("symbols", self.client.post("/pdf/check-text", data=dict(text="\n".join(good))).get_json())

    def test_partial_scan_revisions_review_truncated_exponents_and_readings_against_both_references(self):
        from core.package_index import recover_reference

        old = ("Q: Frequency? A: 3.0 × 10⁻³ Hz\nQ: Electric field? A: −5.0 × 10⁻³ V/m\n"
               "Q: Response time? A: 60 μs\n问：上升时间？答：30 µs\nQ: Pulse width? A: 1.2 μs\n"
               "Q: Supply current? A: −1.22 μA\nQ: Delay? A: 10 μs\n问：时长？答：60 ms")
        new = ("Q: Frequency? A: 3.0 x 10? Hz\nQ: Electric field? A: -5.0 x\n"
               "Q: Response time? A: 60 vs\n问：上升时间？答：30 us\nQ: Pulse width? A: 1.2 ps\n"
               "Q: supply current? A: -1.22 WA\nQ: Delay? A: 11 us\n问：时长？答：60 vs")

        def scan(text, previous=None, **options):
            if previous:
                options["previous_pdf"] = (io.BytesIO(previous.read_bytes()), previous.name)
            res = self.upload([SCAN], full_preview="1", page_texts=json.dumps([dict(file=1, page=1, text=text)]),
                              **options)
            self.assertEqual(res.status_code, 200, res.get_json())
            return res.get_json()

        with patch("core.anki_exporter.time", return_value=1759900000):
            base = self.root / "output" / scan(old)["files"]["apkg"]
        ref = self.root / "累计.ankiref"
        ref.write_bytes(recover_reference([base], compact=True)[0])
        for path in (base, ref):
            result = scan(new, path)["stats"]
            self.assertEqual(result["material_checks"], {"2": "reading_change", "3": "reading_change",
                                                         "4": "reading_change", "5": "initial_reading"})
            self.assertNotIn("1.22", result["material_warning"])
            selected = scan(new, path, update_answers="true", export_indices="[0,1]")
            self.assertEqual(selected["stats"]["review_revisions"], 2)
            self.assertNotIn("material_checks", selected["stats"])
            data = scan(new, path, update_answers="true")
            self.assertEqual(data["stats"]["material_checks"], {"5": "initial_reading"})
            self.assertEqual([r["index"] for r in data["preview"] if r.get("review_revision")], list(range(5)))
            self.assertEqual(data["stats"]["unit_revisions"], 2)
            self.assertNotIn("10?", str(data["preview"]))

    def test_damaged_field_strength_accuracy_and_leading_dashes_point_to_original_lines(self):
        bad = [
            "Q: Electric field? A: 5.0 x 10? Vim", "问：电场强度？答：5.0 × 10？ V / m",
            "Electric field {{c2::5.0 x 10? Vim}}", "场强 {{c2::5.0 x 10?}} V / m",
            "问：电场强度？答：5.0 x 1003 Vim", "Q: Field strength? A: 5.0 x 10^-3 Vlm",
            "Q: Accuracy? A: ±O.OI mm", "问：精度？答：±O.OI mm", "精度 {{c2::±O.OI}} mm",
            "Q: Signal power? A: —3.5 dBm", "Q: Signal voltage? A: —2.50 PV", "Q: Current? A: —0.82 PA",
        ]
        report = self.client.post("/pdf/check-text", data=dict(text="\n".join(bad))).get_json()
        self.assertEqual(report["notes"], len(bad))
        self.assertEqual(sorted(report["symbols"].values()), [list(range(1, 7)), [7, 8, 9], [10, 11, 12]])
        self.assertNotIn("5.0", str(report))
        self.assertNotIn("±O.OI", str(report))
        good = [
            "Q: Electric field? A: 5.0 x 1003 V/m", "问：电场强度？答：5.0 × 10⁻³ V/m",
            "问：电场强度？答：5.0 x 10^-3 V/m", "Q: Code for electric field? A: 5.0 x 10? Vim",
            "Q: Editor? A: Vim", "Q: Field name? A: 5.0 x 10? Vim", "问：乘积？答：5.0 × 1003 V/m",
            "问：电场？答：5.0×10 V/m", "Q: Accuracy? A: ±0.01 mm", "Q: Accuracy? A: ±I V",
            "Q: Formula? A: ±O.OI mm", "Q: Signal power? A: -3.5 dBm", "Q: Voltage? A: -2.50 pV",
            "Q: Current? A: −0.82 pA", "Q: Electric field? A: V/m", "问：精度？答：±0.01%",
        ]
        self.assertNotIn("symbols", self.client.post("/pdf/check-text", data=dict(text="\n".join(good))).get_json())

    def test_damaged_field_and_micro_prefix_revisions_keep_text_and_need_evidence_for_valid_units(self):
        from core.package_index import recover_reference

        old = ("Q: Electric field? A: 5.0 × 10⁻³ V/m\nQ: Inductance? A: 12 μH\nQ: Duration? A: 100 µs\n"
               "时间 {{c2::15 μs}}，复测 {{c2::15 μs}}\n线圈 {{c5::3 mH}}\n"
               "Q: Duration B? A: 101 μs\nQ: Probe? A: 20 μA\nQ: Acidity? A: 7 pH")
        new = ("Q: Electric field? A: 5.0 x 10? Vim\nQ: Inductance? A: 12 pH\nQ: Duration? A: 100 ps\n"
               "时间 {{c2::15ps}}，复测 {{c2::15ps}}\n线圈 {{c5::3 MH}}\n"
               "Q: Duration B? A: 100 ps\nQ: Probe? A: 20 pH\nQ: Acidity? A: 6 pH")
        result = self.client.post("/pdf/check-text", data=dict(text=new)).get_json()
        self.assertEqual(list(result["symbols"].values()), [[1]])

        def scan(text, previous=None, **options):
            if previous:
                options.update(previous_pdf=(io.BytesIO(previous.read_bytes()), previous.name),
                               update_answers="true", update_cloze_answers="true")
            res = self.upload([SCAN], full_preview="1", page_texts=json.dumps([dict(file=1, page=1, text=text)]),
                              **options)
            self.assertEqual(res.status_code, 200, res.get_json())
            return res.get_json()

        with patch("core.anki_exporter.time", return_value=1759900000):
            base = self.root / "output" / scan(old)["files"]["apkg"]
        ref = self.root / "历史.ankiref"
        ref.write_bytes(recover_reference([base], compact=True)[0])
        for path in (base, ref):
            data = scan(new, path)
            self.assertEqual([row["index"] for row in data["preview"] if row.get("review_revision")], list(range(5)))
            self.assertEqual(data["stats"]["reading_revisions"], 4)
            self.assertNotIn("12 μH", str(data))
            self.assertNotIn("10? Vim", str(data))
            fixed = scan(new, path, edits=json.dumps({"0": dict(front="Electric field?", back="5.0 × 10⁻³ V/m")}),
                         export_indices="[0,5,6,7]")
            self.assertNotIn("review_revisions", fixed["stats"])

    def test_ordinary_numbers_dates_lists_and_correct_units_do_not_need_ocr_review(self):
        text = ("问：低温？答：−18 ℃\n问：列式？答：5 − 8 = −3\n问：海拔？答：-125 m\n"
                "问：单位？答：一千米\n问：误差？答：±1.5 mm\n问：时间？答：星期一 8:30\n"
                "问：电阻？答：470 Ω\n问：电阻 R？答：4700\n问：坐标？答：(-2, 4)\n问：列表？答：1, 2\n"
                "问：比例？答：1,250 %\n问：编号？答：X123 0\n问：首日？答：大年初一 12 点\n一 3 章")
        self.assertNotIn("symbols", self.client.post("/pdf/check-text", data={"text": text}).get_json())

    def test_low_resolution_glosses_mark_the_correct_line_without_guessing_letters_or_radicals(self):
        text = ("问：（ 0 ？答：颜色\n问：（ 0 尾？答：冷的\n问： | etter? 答，字母\n问、 ocean? 答：：每氵羊\n"
                "Q: river?\nA: 冫可氵充\n问： case? 答 ． 忄吉冫兄\n问：book (n.)？答：书本\n"
                "问：(0)？答：零\n问：|abc|？答：绝对值\n问：radical？答：氵\n问：|abc?答：123\n"
                "问、答的顺序？答：先问后答\n问：(0,1]？答：区间\n问：ocean？答：海洋\n问：偏旁？答：氵可")
        check = self.client.post("/pdf/check-text", data=dict(text=text)).get_json()
        self.assertEqual((check["notes"], check["cards"]), (13, 13))
        symbols = check["symbols"]
        self.assertEqual(len(symbols), 4)
        for keyword, expected in (("竖线", [1, 2, 3]), ("顿号", [4]), ("多出冒号", [4]), ("偏旁", [4, 6, 7])):
            self.assertEqual([v for k, v in symbols.items() if keyword in k], [expected])
        separate = "问：ocean？\n答：：海洋\n问：river？\n\n答：氵可氵充"
        self.assertEqual(list(self.client.post("/pdf/check-text", data=dict(text=separate))
                              .get_json()["symbols"].values()), [[2]])
        pages = json.dumps([dict(file=1, page=1, text=text)])
        result = self.upload([SCAN], page_texts=pages).get_json()
        self.assertEqual(result["stats"]["notes_generated"], check["notes"])
        self.assertIn("（ 0 ？", result["preview"][0]["front"])
        self.assertIn("问、 ocean?", result["preview"][2]["front"])
        self.assertIn("偏旁", result["issue_report"])
        for term in ("每氵羊", "冷的", "忄吉冫兄", "ocean"):
            self.assertNotIn(term, str(check) + result["issue_report"])

    def test_damaged_vocabulary_prompts_point_to_the_source_without_rewriting_or_echoing_it(self):
        text = ("问：（ 0 《 or ？\n答：颜色\n问： CO 《 our ？答：色彩\nQ: cl》ck? A: 时钟\n"
                "问：book (n.)？答：书本\n问：《Oliver Twist》？答：书名\n问：Ca(OH)2？答：物质\n"
                "问：title？答：《test\n问：x < y？答：小于\n问：编号《AB？答：一")
        r = self.client.post("/pdf/check-text", data={"text": text}).get_json()
        self.assertEqual((r["notes"], r["issues"]), (9, {}))
        self.assertEqual(list(r["symbols"].values()), [[1, 3, 4]])
        data = self.upload([SCAN], page_texts=json.dumps([dict(file=1, page=1, text=text)])).get_json()
        self.assertEqual(data["stats"]["notes_generated"], 9)
        self.assertIn("书名号", data["issue_report"])
        self.assertIn("（ 0 《 or ？", data["preview"][0]["front"])
        for private in ("0 《 or", "CO 《 our", "cl》ck", "时钟"):
            self.assertNotIn(private, str(r) + data["issue_report"])

    def test_check_digits_inside_english_words_without_rewriting_them_or_reporting_codes(self):
        text = ("Q: Capital 0fFin1and? A: Helsinki\nQ: Capital of Finland?\nA: He1sinki\n"
                "Q1: Country? A1: Fin１and Q2: City? A2: L0ndon")
        report = self.client.post("/pdf/check-text", data={"text": text}).get_json()
        self.assertEqual((report["notes"], report["cards"], report["issues"]), (4, 4, {}))
        self.assertEqual(list(report["symbols"].values()), [[1, 3, 4]])
        pages = json.dumps([dict(file=1, page=1, text=text)])
        result = self.upload([SCAN], page_texts=pages).get_json()
        self.assertEqual(result["stats"]["notes_generated"], 4)
        self.assertIn("英文单词", result["issue_report"])
        self.assertIn("0fFin1and", result["preview"][0]["front"])
        for word in ("0fFin1and", "He1sinki", "Fin１and", "L0ndon"):
            self.assertNotIn(word, str(report) + result["issue_report"])
        other = ("Q: Product ID?\nA: He1sinki\n问：序列号？答：he1sinki\nQ: Name? A: HELS1NKI\n"
                 "Q: Source? A: https://demo.test/0fFin1and\nQ: Email? A: abc1def@example.test\n"
                 "Q: Model? A: ab1cde\nQ: Tag? A: v1beta\nQ: Source? A: demo.Ab1cdef.test\n"
                 "问：单位？答：H2O\nQ: Short? A: B1b\nQ: Tool? A: abc10def\nQ: Pack? A: file_ab1cde")
        self.assertNotIn("symbols", self.client.post("/pdf/check-text", data={"text": other}).get_json())

    def test_mixed_identifier_checks_only_short_explicit_code_answers(self):
        text = ("问：编号是多少？答：P10 丨 50 创\n问：合同编号？答：XT-12 一 405\n"
                "问：产品代码？答：B ℃ 12A05\n问：序列号？\n答：SOOI 凵 50\n"
                "Q: Model number?\nAnswer: X|012")
        report = self.client.post("/pdf/check-text", data={"text": text}).get_json()
        self.assertEqual((report["notes"], report["cards"], report["issues"]), (5, 5, {}))
        self.assertEqual(list(report["symbols"].values()), [[1, 2, 3, 5, 7]])
        self.assertIn("编号", str(report["symbols"]))
        self.assertNotIn("12A05", str(report))
        ordinary = ("问：编号？答：京A12345\n问：编号？答：A1B-10\n问：序列号？答：P10I500l\n"
                    "问：型号？答：华夏一号\n问：编号？答：C02\n问：编号？答：第1组第2题\n"
                    "问：编号？\n\n答：X|012\n问：翻译？答：AB一23\n问：型号A1一3？答：正确")
        self.assertNotIn("symbols", self.client.post("/pdf/check-text", data={"text": ordinary}).get_json())

    def test_ocr_language_warning_only_for_recognition_not_native_or_manual_checks(self):
        text = "Q: Capital 0f Germany? A: BerIin\nQ: Capital of Finland? A: Helsinki"
        pdf = synthetic_pdf([SCAN, SCAN])
        with patch("web.app.ocr.languages", return_value=["zh-Hans-CN", "en-US"]), \
                patch("web.app.ocr.recognize_page", return_value=text), \
                patch("web.app.read_page_text", return_value=text):
            for route, warn in [("/ocr/page", True), ("/ocr/pages", True), ("/pdf/page-text", False),
                                ("/pdf/check-text", False)]:
                fields = {"language": "zh-Hans-CN", "page": "1", "pages": "1", "card_types": "qa"}
                if route == "/pdf/check-text":
                    fields["text"] = text
                else:
                    fields["file"] = (io.BytesIO(pdf), "地理.pdf")
                with self.subTest(route=route), self.client.post(route, data=fields) as response:
                    self.assertEqual(response.status_code, 200)
                    row = json.loads(response.data.splitlines()[0])
                    report = row.get("check", row)
                    self.assertEqual(report["notes"], 2)
                    self.assertEqual("en-US" in str(report["warnings"]), warn)
                    self.assertNotIn("BerIin", str(report))
                    if route != "/pdf/check-text":
                        self.assertEqual(row["text"], text)

    def test_ocr_checks_only_the_selected_types_and_reports_content_that_needs_review(self):
        with patch("web.app.ocr.recognize_page", return_value="问：题目？答：手录"):
            response = self.client.post("/ocr/page", data={"file": (io.BytesIO(synthetic_pdf([SCAN])), "页.pdf"),
                "page": "1", "language": "zh-Hans-CN", "card_types": "cloze"})
        report = response.get_json()["check"]
        self.assertEqual((report["notes"], report["cards"]), (0, 0))
        self.assertIn("问答卡", report["warnings"][0])

    def test_opt_in_page_checks_include_each_result_error_and_end_marker_and_close_on_disconnect(self):
        key = "01789abc" * 4

        def read(batch=key):
            return self.client.post("/ocr/pages", data={
                "file": (io.BytesIO(synthetic_pdf([SCAN, SCAN])), "离线.pdf"),
                "pages": "1,2", "language": "zh-Hans-CN"}, headers={"X-Anki-Page-Batch": batch}, buffered=False)

        def verify(row):
            entry = json.loads(row)
            self.assertEqual(entry["batch"], key)
            self.assertEqual(entry["sha256"], hashlib.sha256(entry["data"].encode()).hexdigest())
            return json.loads(entry["data"])

        rows = [{"page": 1, "text": '问：𠀀？\n答："4.7 mA"\\第二行'}, {"page": 2, "error": "本页未识别出文字"}]
        with patch("web.app.ocr.recognize_pages", return_value=rows) as engine:
            with read("invalid") as response:
                self.assertEqual(response.status_code, 400)
            engine.assert_not_called()
            with read() as response:
                self.assertTrue(response.cache_control.no_store)
                self.assertEqual(verify(next(iter(response.response))), rows[0])
            self.assertFalse(list((self.root / "uploads").iterdir()))
            with read() as response:
                self.assertEqual([verify(line) for line in response.data.splitlines()], [*rows, {"done": True}])
            self.assertFalse(list((self.root / "uploads").iterdir()))

    def test_batch_ocr_stream_releases_the_upload_on_disconnect_and_includes_failed_pages(self):
        def read():
            return self.client.post("/ocr/pages", data={
                "file": (io.BytesIO(synthetic_pdf([SCAN, SCAN])), "样本.pdf"),
                "pages": "1,2", "language": "zh-Hans-CN"}, buffered=False)

        rows = [{"page": 1, "text": "问：城市？\n答：北京"}, {"page": 2, "error": "本页未识别出文字"}]
        with patch("web.app.ocr.recognize_pages", return_value=rows):
            with read() as result:
                self.assertTrue(result.cache_control.no_store)
                self.assertEqual(json.loads(next(iter(result.response))), rows[0])
                self.assertTrue(list((self.root / "uploads").iterdir()))
            self.assertFalse(list((self.root / "uploads").iterdir()))
            with read() as result:
                self.assertEqual([json.loads(row) for row in result.data.splitlines()], [*rows, {"done": True}])
        self.assertFalse(list((self.root / "uploads").iterdir()))
        self.assertFalse((self.root / "output").exists())

    def test_batch_native_text_bounds_partial_failure_and_disconnect_cleanup(self):
        pdf = synthetic_pdf([QA, BROKEN, SCAN + FOOTER, SCAN, QA])

        def read(spec):
            return self.client.post("/pdf/page-texts", data={
                "file": (io.BytesIO(pdf), "教材.pdf"), "pages": spec, "card_types": "qa"}, buffered=False)

        with patch("web.app.ocr.recognize_pages") as engine, fail_marked_pages():
            with read("1-5") as response:
                self.assertTrue(response.cache_control.no_store)
                self.assertEqual(json.loads(next(iter(response.response)))["page"], 1)
                self.assertTrue(list((self.root / "uploads").iterdir()))
            self.assertFalse(list((self.root / "uploads").iterdir()))
            with read("5,1-4,3") as response:
                first, broken, footer, scan, last, end = map(json.loads, response.data.splitlines())
                self.assertEqual((first["page"], first["check"]["notes"], last["page"]), (1, 1, 5))
                self.assertEqual(first["text"], last["text"])
                self.assertIn("无法读取", broken["error"])
                self.assertNotIn("内部错误", str(broken))
                self.assertIn("大图页", footer["error"])
                self.assertNotIn("text", footer)
                self.assertIn("没有可提取", scan["error"])
                self.assertEqual(end, {"done": True})
            with patch.object(Page, "extract_text") as extract, read("1-6") as response:
                self.assertIn("页码", json.loads(response.data)["error"])
                extract.assert_not_called()
            engine.assert_not_called()
        self.assertFalse(list((self.root / "uploads").iterdir()))
        self.assertFalse((self.root / "output").exists())

    def test_manual_review_ranges_validate_real_page_count_before_loading_ocr(self):
        with patch("web.app.ocr._windows") as engine, patch("web.app.ocr._page_image") as image:
            for spec in ("４，２—３,2", "", "0", "4-3", "1-999999999", "1|2"):
                with self.client.post("/pdf/selected-pages", data={
                    "file": (io.BytesIO(synthetic_pdf([SCAN] * 4)), "选页.pdf"), "pages": spec}) as result:
                    if spec.startswith("４"):
                        self.assertTrue(result.cache_control.no_store)
                        self.assertEqual(result.get_json(), {"total": 4, "pages": [2, 3, 4]})
                    else:
                        self.assertEqual(result.status_code, 422)
                        self.assertIn("页码", result.get_json()["error"])
                self.assertFalse(any((self.root / "uploads").glob("*")))
            engine.assert_not_called()
            image.assert_not_called()
        self.assertFalse(any((self.root / "output").glob("*")))

    def test_rotations_are_validated_before_render_or_ocr_and_match_selected_pages(self):
        def submit(endpoint, **values):
            return self.client.post(endpoint, data={
                "file": (io.BytesIO(synthetic_pdf([SCAN, SCAN, SCAN])), "方向.pdf"),
                "page": "1", "language": "en-US", "pages": "1-2", **values})

        with patch("web.app.ocr.languages", return_value=["en-US"]), \
                patch("web.app.ocr.recognize_page", return_value="Q: Item? A: OK") as engine:
            for path in ("/ocr/page", "/pdf/page-image"):
                self.assertEqual(submit(path, rotation="45").status_code, 400)
            for path in ("/ocr/page", "/ocr/pages"):
                for edge in ("", "0", "-900", "1600.0", "2000000", "0900"):
                    self.assertEqual(submit(path, max_edge=edge).status_code, 400)
                for columns in ("", "0", "-1", "2.0", "02", "3"):
                    self.assertEqual(submit(path, columns=columns).status_code, 400)
            for angles in ([], {"1": True}, {"0": 90}, {"1": 180.0}, {"01": 90}, {"2": -90}):
                self.assertEqual(submit("/ocr/pages", rotations=json.dumps(angles)).status_code, 400)
            with submit("/ocr/pages", rotations='{"3":180}') as response:
                self.assertIn("未识别的页码", json.loads(response.data)["error"])
            engine.assert_not_called()
            with submit("/pdf/page-image", rotation="270") as response:
                with Image.open(io.BytesIO(response.data)) as preview:
                    self.assertGreater(preview.width, preview.height)
            with submit("/ocr/pages", rotations='{"2":90}', max_edge="1600", columns="2") as response:
                self.assertTrue(json.loads(response.data.splitlines()[-1])["done"])
            self.assertEqual(submit("/ocr/page", rotation="180", max_edge="900").status_code, 200)
            self.assertEqual([call.args[1:] for call in engine.call_args_list],
                             [(1, "en-US", 0), (2, "en-US", 90), (1, "en-US", 180)])
            self.assertEqual([call.kwargs["max_edge"] for call in engine.call_args_list], [1600, 1600, 900])
            self.assertEqual([call.kwargs["columns"] for call in engine.call_args_list], [2, 2, 1])
        self.assertFalse(any((self.root / "uploads").glob("*")))

    def test_batch_ocr_rejects_out_of_bounds_range_before_reading_a_page(self):
        with patch("web.app.ocr.recognize_page") as engine:
            with self.client.post("/ocr/pages", data={
                "file": (io.BytesIO(synthetic_pdf([SCAN])), "样本.pdf"),
                "pages": "1,3", "language": "en-US"}) as response:
                data = json.loads(response.data)
            self.assertIn("页码", data["error"])
            self.assertNotIn("done", data)
            engine.assert_not_called()
        self.assertFalse(list((self.root / "uploads").iterdir()))

    def test_cli_page_drafts_match_file_content_and_support_old_answer_updates(self):
        pdf = self.root / "讲义.pdf"
        pdf.write_bytes(synthetic_pdf([SCAN, SCAN]))
        folder = self.root / "旧"
        folder.mkdir()
        old = folder / pdf.name
        old.write_bytes(synthetic_pdf([SCAN]))
        word = self.root / "单词.tsv"
        word.write_text("保留题\t原答", encoding="utf8")

        def draft(book, page, answer):
            target = book.with_suffix(".json")
            data = {"format": "anki-card-generator/pdf-text-v1", "pdf_sha256": hashlib.sha256(book.read_bytes()).hexdigest(),
                    "pages": [{"page": page, "text": "问：扫描题？答：" + answer}]}
            target.write_text(json.dumps(data, ensure_ascii=False), encoding="utf8")
            return target

        previous = draft(old, 1, "原稿")
        current = draft(pdf, 2, "订正")
        cmd = ["anki_gen.py", str(word), str(pdf), "--page-draft", "2", str(current),
               "--previous-file", str(old), "--previous-page-draft", "1", str(previous),
               "--previous-file", str(word), "--changes-only", "--update-answers", "--format", "all",
               "--output-dir", str(self.root / "output")]
        output = io.StringIO()
        with patch.object(sys, "argv", cmd), redirect_stdout(output):
            self.assertEqual(main(), 0)
        self.assertIn("增量收录 1 条，其中修订答案 1 条", output.getvalue())
        path, = (self.root / "output").glob("*.json")
        record, = json.loads(path.read_text("utf8"))
        self.assertEqual((record["back"], record["source"]), ("订正", "讲义.pdf · 第2页"))

    def test_missing_draft_parts_cannot_replace_reviewed_answers_with_the_pdf_text(self):
        from core.page_draft import FORMAT, pdf_digest

        pdf = self.root / "校对.pdf"
        pdf.write_bytes(synthetic_pdf([QA, QA.replace(b"Rome", b"wrong")]))
        first, second = self.root / "前.json", self.root / "后.json"
        for n, path in enumerate((first, second), 1):
            data = dict(format=FORMAT, pdf_sha256=pdf_digest(pdf), backup_pages=[1, 2],
                        pages=[dict(page=n, text=f"Q: Capital of Italy? A: fixed{n}")])
            path.write_text(json.dumps(data), encoding="utf8")

        def run(label, *options):
            folder = self.root / label
            cmd = ["anki_gen.py", str(pdf), "--types", "qa", "--output-dir", str(folder), *map(str, options)]
            with patch.object(sys, "argv", cmd), redirect_stdout(io.StringIO()) as log:
                code = main()
            return code, log.getvalue(), folder

        code, _, prior = run("旧", "--page-draft", 1, second, "--pages", 2)
        self.assertEqual(code, 0)  # 未选择第 1 页，不要求补齐。
        [reference] = prior.glob("*.ankiref")
        current = ["--page-draft", 1, first, "--pages", 2, "--previous-file", reference,
                   "--update-answers", "--changes-only"]
        code, log, folder = run("漏读", *current)
        self.assertEqual(code, 1)
        self.assertIn("第 2 页已选中但缺少补录文字", log)
        self.assertFalse(folder.exists())
        code, log, folder = run("旧稿漏读", "--previous-file", pdf, "--previous-page-draft", 1, first)
        self.assertEqual(code, 1)
        self.assertIn("缺少补录文字", log)
        self.assertFalse(folder.exists())
        manual = self.root / "修订.txt"
        manual.write_text("Q: Capital of Italy? A: fixed2", encoding="utf8")
        for extra in (["--page-draft", 1, second], ["--page-text", 1, 2, manual]):
            code, log, folder = run("已补齐", *current, *extra)
            self.assertEqual(code, 0)
            self.assertIn("没有需要导出", log)
            self.assertFalse(folder.exists())

    def test_cli_checks_backup_versions_per_document_for_current_and_previous_materials(self):
        from core.page_draft import FORMAT, pdf_digest

        pdf = self.root / "材料.pdf"
        pdf.write_bytes(synthetic_pdf([QA, QA, QA, QA]))
        output = self.root / "结果"

        def part(page, version, pages=(1, 2)):
            draft = self.root / f"{page}-{version}.json"
            data = dict(format=FORMAT, pdf_sha256=pdf_digest(pdf), backup_id=version * 32,
                        backup_pages=pages, pages=[dict(page=page, text=f"问：第{page}题？答：私密{version}")])
            draft.write_text(json.dumps(data), encoding="utf8")
            return str(draft)

        def run(*opts):
            cmd = ["anki_gen.py", str(pdf), "--output-dir", str(output), *opts]
            with patch.object(sys, "argv", cmd), redirect_stdout(io.StringIO()) as log:
                return main(), log.getvalue()

        first, second = part(1, "a"), part(2, "b")
        for prefix, flag in (([], "--page-draft"), (["--previous-file", str(pdf)], "--previous-page-draft")):
            code, log = run(*prefix, flag, "1", first, flag, "1", second)
            self.assertEqual(code, 1)
            self.assertIn("不同备份批次", log)
            self.assertNotIn("私密", log)
            self.assertFalse(output.exists())
        old = self.root / "旧分份.json"
        legacy = json.loads(Path(second).read_bytes())
        del legacy["backup_id"]
        old.write_text(json.dumps(legacy), encoding="utf8")
        for a, b in ((first, str(old)), (str(old), first)):
            code, log = run("--page-draft", "1", a, "--page-draft", "1", b)
            self.assertEqual(code, 1)
            self.assertIn("不能混用", log)
            self.assertFalse(output.exists())
        # 同一材料可分章节保存，当前和旧版也要允许同时读取各自的版本。
        with patch("anki_gen.pdf_digest", wraps=pdf_digest) as digest:
            code, log = run("--page-draft", "1", first, "--page-draft", "1", part(2, "a"),
                            "--page-draft", "1", part(3, "c", (3, 4)), "--page-draft", "1", part(4, "c", (3, 4)),
                            "--previous-file", str(pdf), "--previous-page-draft", "1", second,
                            "--previous-page-draft", "1", part(1, "b"))
        self.assertEqual(code, 0, log)
        self.assertEqual(digest.call_count, 2)
        self.assertEqual(len(list(output.glob("*.apkg"))), 1)

    def test_combined_drafts_allow_original_parts_but_not_a_different_resaved_version(self):
        from core.page_draft import FORMAT, pdf_digest, read_draft

        pdf, draft = self.root / "校订.pdf", self.root / "合并.json"
        pdf.write_bytes(synthetic_pdf([QA] * 3))
        data = dict(format=FORMAT, pdf_sha256=pdf_digest(pdf), backup_pages=[1, 2, 3],
                    pages=[dict(page=1, text="校订")], backup_id="a" * 32)
        versions = {}

        def load(**changes):
            draft.write_text(json.dumps({**data, **changes}), encoding="utf8")
            return read_draft(pdf, draft, backup_ids=versions)

        origins = ["a" * 32] * 3
        load(backup_origins=origins, backup_id="b" * 32)
        load()  # 原稿不能抹掉重存时的批次。
        with self.assertRaisesRegex(ValueError, "不同备份批次"):
            load(backup_origins=origins, backup_id="c" * 32)
        load(backup_origins=[("a" * 32) + "." + ("b" * 32)] * 3, backup_id="d" * 32)
        for invalid in (None, origins[:2], ["a" * 32, 1, None], ["a" * 32, ".bad", None]):
            with self.assertRaisesRegex(ValueError, "JSON"):
                load(backup_origins=invalid)

    def test_cli_refuses_to_mix_drafts_if_source_changes_during_read(self):
        from core.page_draft import read_draft, write_draft

        pdf = self.root / "材料.pdf"
        output = self.root / "输出"
        first, second, revised = [self.root / name for name in ("一.json", "二.json", "新版二.json")]
        before = synthetic_pdf([QA, SCAN])
        after = synthetic_pdf([QA, QA])
        pdf.write_bytes(before)
        write_draft(pdf, first, [dict(page=1, text="问：旧题？答：私密旧答")])
        write_draft(pdf, second, [dict(page=2, text="问：另一题？答：私密旧答")])
        pdf.write_bytes(after)
        write_draft(pdf, revised, [dict(page=2, text="问：新题？答：私密新答")])

        def replace_pdf(*args, **kwargs):
            rows = read_draft(*args, **kwargs)
            if Path(args[1]) == first:
                pdf.write_bytes(after)
            return rows

        for prefix, flag in (([], "--page-draft"), (["--previous-file", str(pdf)], "--previous-page-draft")):
            for part, reason in ((revised, "不匹配"), (second, "原 PDF 发生变更")):
                pdf.write_bytes(before)
                cmd = ["anki_gen.py", str(pdf), "--output-dir", str(output), *prefix,
                       flag, "1", str(first), flag, "01", str(part)]
                with patch.object(sys, "argv", cmd), patch("anki_gen.read_draft", replace_pdf):
                    with redirect_stdout(io.StringIO()) as log:
                        self.assertEqual(main(), 1)
                self.assertIn(reason, log.getvalue())
                self.assertIn("旧版第 1 份" if prefix else "当前第 1 份", log.getvalue())
                self.assertNotIn("私密", log.getvalue())
                self.assertFalse(output.exists())

    def test_cli_invalid_page_drafts_stop_before_writing(self):
        pdf = self.root / "扫描页.pdf"
        pdf.write_bytes(synthetic_pdf([QA]))
        draft = self.root / "补录稿.json"
        page = {"page": 1, "text": "问：扫描题？答：隐藏内文"}
        valid = {"format": "anki-card-generator/pdf-text-v1", "pdf_sha256": hashlib.sha256(pdf.read_bytes()).hexdigest(),
                 "pages": [page]}
        cmd = ["anki_gen.py", str(pdf), "--output-dir", str(self.root / "output"), "--page-draft", "1", str(draft)]
        for data, reason in [({}, "JSON"), ({**valid, "pdf_sha256": "0" * 64}, "不匹配"),
                             ({**valid, "backup_pages": [True]}, "JSON"),
                             ({**valid, "backup_pages": [2]}, "JSON"),
                             ({**valid, "backup_pages": [1, 1]}, "JSON"),
                             ({**valid, "pages": [page, page]}, "重复补录"),
                             ({**valid, "pages": [dict(page, file=2)]}, "JSON"),
                             ({**valid, "pages": [dict(page, page=2)]}, "超过文件总页数")]:
            draft.write_text(json.dumps(data), encoding="utf8")
            output = io.StringIO()
            with patch.object(sys, "argv", cmd), redirect_stdout(output):
                self.assertEqual(main(), 1)
            self.assertIn(reason, output.getvalue())
            self.assertNotIn("隐藏内文", output.getvalue())
            self.assertFalse((self.root / "output").exists())
