"""从明确已导入的历史导出恢复摘要。旧格式与新格式均不读取包内数据库。"""

import bz2
import io
import json
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from core.package_index import (
    FORMAT, INDEX_FILE, PARTIAL_FORMAT, PackageIndex, fingerprint, recover_reference, write_reference,
)
from recover_reference import main


def entry(guid, front, back, kind="qa"):
    return [guid, kind, fingerprint((front, back)), fingerprint(front) if kind == "qa" else ""]


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.out = self.root / "历史.ankiref"
        self.planet = entry("first", "planet", "old answer")
        self.river = entry("second", "river", "unchanged")
        self.revised = entry("first", "planet", "new answer")
        self.apple = entry("third", "apple", "fruit")
        self.first = self.package("full", 100, [self.planet, self.river])

    def package(self, stem, modified, rows, reverse=False, **extra):
        path = self.root / (stem + ".apkg")
        data = dict(format=FORMAT, modified=modified, bidirectional=reverse, notes=rows)
        data.update(extra)
        with ZipFile(path, "w") as package:
            package.writestr(INDEX_FILE, json.dumps(data))
            package.writestr("collection.anki2", b"not a database")
        return path

    def test_empty_start_needs_a_marked_first_batch_and_explicit_confirmation(self):
        def part(name, scope, **extra):
            return self.package(name, 100, [self.planet], format=PARTIAL_FORMAT, scope=scope, **extra)

        delta = self.package("delta", 101, [self.revised, self.apple], format=PARTIAL_FORMAT, scope=["changes"])
        for scope in (["limited"], ["selection"], ["pages"], ["rows", "limited", "selection"]):
            first = part("first", scope, no_previous=True)
            with self.assertRaisesRegex(ValueError, "部分卡包"):
                recover_reference([first, delta])
            with redirect_stdout(io.StringIO()):
                result = self.root / (scope[0] + ".ankiref")
                args = ["--from-empty", str(first), str(delta), "-o", str(result)]
                self.assertEqual(main(args), 0)
            index = PackageIndex(result)
            self.assertEqual(index.entries, [self.revised, self.apple])
            self.assertFalse(index.no_previous)
        for unsafe in (self.first, delta, result, part("legacy", ["pages"]), part("subset", ["subset"])):
            with self.assertRaisesRegex(ValueError, "未用旧版对照"):
                recover_reference([unsafe], from_empty=True)
        for scope, flag in [(["changes"], True), (["pages", "subset"], True), (["rows"], 1), (["rows"], "yes")]:
            with self.assertRaisesRegex(ValueError, "索引"):
                PackageIndex(part("conflict", scope, no_previous=flag))

    def test_recovery_replaces_only_exported_ids_and_never_overwrites_existing_files(self):
        second = self.package("amended", 101, [self.revised])
        third = self.package("delta", 101, [self.apple], format=PARTIAL_FORMAT, scope=["changes"])
        args = [str(path) for path in (self.first, second, third, "-o", self.out)]
        log = io.StringIO()
        with redirect_stdout(log), redirect_stderr(log):
            self.assertEqual(main(args), 0)
            self.assertIn("3 条", log.getvalue())
            before = self.out.read_bytes()
            with self.assertRaises(SystemExit):
                main(args)
            self.assertEqual(self.out.read_bytes(), before)
        self.assertTrue(PackageIndex(self.first).unmarked)
        self.assertEqual(PackageIndex(self.out).entries, [self.revised, self.river, self.apple])
        for word in ("planet", "new answer", "fruit", "river", "full.apkg"):
            self.assertNotIn(word, log.getvalue() + before.decode())
        repeated, count = recover_reference([self.out, third])
        self.assertEqual(count, 3)
        self.assertEqual(repeated, before)

    def test_large_private_reference_preserves_rows_versions_and_history_with_bounded_expansion(self):
        previous = PackageIndex(self.first)
        rows = [entry(str(i), f"question {i}", "answer") for i in range(80)]
        versions = {row[0]: [fingerprint(row), 102] for row in rows}
        amended = self.package("revised", 103, [self.revised], format=PARTIAL_FORMAT, scope=["changes"])
        write_reference(self.out, previous, rows, False, 102, {}, note_versions=versions)
        plain = self.out.read_bytes()
        self.assertEqual(len(json.loads(plain)["notes"]), 82)
        with patch("core.package_index.MAX_INDEX_BYTES", len(plain) * 3 // 4):
            with self.assertRaisesRegex(ValueError, "32 MB"):
                PackageIndex(self.out)
            with self.assertRaisesRegex(ValueError, "旧卡包"):
                PackageIndex(self.package("large", 102, rows, note_versions=versions))
            write_reference(self.out, previous, rows, False, 102, {}, note_versions=versions)
            packed = self.out.read_bytes()
            self.assertEqual(bz2.decompress(packed), plain)
            recovered, count = recover_reference([self.out, amended])
            self.assertEqual(count, 82)
            self.out.write_bytes(recovered)
            updated = PackageIndex(self.out)
            self.assertEqual(updated.entries, [self.revised, self.river, *rows])
            self.assertEqual(updated.note_versions, versions)
            self.assertEqual(updated.modified, 103)
            with patch("core.package_index._MAX_REFERENCE_JSON", len(plain) - 1):
                with self.assertRaisesRegex(ValueError, "累计对照"):
                    write_reference(self.out, previous, rows, False, 102, {}, note_versions=versions)
                self.assertEqual(self.out.read_bytes(), recovered)
                self.out.write_bytes(packed)
                with self.assertRaisesRegex(ValueError, "ankiref"):
                    PackageIndex(self.out)
            with patch("core.package_index._MAX_REFERENCE_JSON", len(plain)):
                self.assertEqual(len(PackageIndex(self.out).entries), 82)
        duplicate = json.loads(plain)
        duplicate["notes"].append(rows[0])
        for broken in (packed[:-1], packed + b"tail", packed + packed, b"BZh0", bz2.compress(b"{}"),
                       bz2.compress(json.dumps(duplicate).encode())):
            self.out.write_bytes(broken)
            with self.assertRaisesRegex(ValueError, "ankiref"):
                PackageIndex(self.out)

    def test_only_pdf_continuations_reuse_the_last_visible_source_in_private_history(self):
        guid = "first"
        a, b = fingerprint("finance.pdf"), fingerprint("geography.pdf")
        history = [self.package("multi", 101, [self.planet], partial_pages={guid: 1}, pdf_sources={a: [guid]})]
        self.out.write_bytes(recover_reference(history, compact=True)[0])
        for time, pages, sources, expected in (
                (102, {guid: 2}, {}, {guid: a}),          # 单份 PDF 只给出新页码
                (103, {guid: 3}, {guid: b}, {guid: b}),  # 新卡已展示另一文件名
                (104, {}, {}, {}),                       # 转为非 PDF 材料，不沿用旧定位
                (105, {guid: 4}, {}, {})):               # 不能猜测未记录的文件名
            row = self.revised
            package = self.package(str(time), time, [row], partial_pages=pages,
                                   pdf_sources={name: [key] for key, name in sources.items()})
            history.append(package)
            write_reference(self.out, PackageIndex(self.out), [row], False, time, {},
                            partial_pages=pages, pdf_sources=sources)
            self.assertEqual(recover_reference(history, compact=True), (self.out.read_bytes(), 1))
            current = PackageIndex(self.out)
            self.assertEqual(current.partial_pages, pages)
            self.assertEqual(current.pdf_sources, expected)

    def test_repackaged_older_notes_cannot_erase_pdf_locations_in_recovered_history(self):
        source = fingerprint("finance.pdf")
        other = fingerprint("geography.pdf")
        digest = fingerprint("same fields and tags")
        original = self.package("indexed", 105, [self.planet], partial_pages={"first": 3},
                                pdf_sources={source: ["first"]}, note_versions={"first": [digest, 104]})
        base = self.root / "base.ankiref"
        base.write_bytes(recover_reference([original], compact=True)[0])
        # 整包时间较晚不代表每条笔记都更新。旧版可能没有页码，也可能带着更早的定位。
        for stamp, extra in ((101, {}), (101, dict(partial_pages={"first": 1}, pdf_sources={other: ["first"]})),
                             (104, {}), (106, {})):
            with self.subTest(stamp=stamp, extra=extra):
                repeat = self.package("repeat", 107, [self.planet, self.apple],
                                      note_versions={"first": [digest, stamp]}, **extra)
                result = recover_reference([original, repeat], compact=True)
                self.assertEqual(result, recover_reference([base, repeat]))
                self.out.write_bytes(result[0])
                current = PackageIndex(self.out)
                self.assertEqual(current.guids, {"first", "third"})
                self.assertEqual(current.partial_pages, {"first": 3})
                self.assertEqual(current.pdf_sources, {"first": source})
                self.assertEqual(current.note_versions["first"], [digest, max(stamp, 104)])
        # 实际导出字段已有变化，转为无页码的普通材料后不沿用旧定位。
        converted = self.package("converted", 108, [self.planet],
                                 note_versions={"first": [fingerprint("text fields"), 108]})
        self.out.write_bytes(recover_reference([base, converted])[0])
        self.assertEqual(PackageIndex(self.out).partial_pages, {})
        self.assertEqual(PackageIndex(self.out).pdf_sources, {})

    def test_partial_pages_cannot_refer_to_unknown_notes_or_invalid_page_numbers(self):
        self.assertEqual(PackageIndex(self.first).partial_pages, {})
        for pages in ([], {"missing": 1}, {"first": True}, {"first": 0}, {"first": 10**9}):
            with self.subTest(pages=pages), self.assertRaisesRegex(ValueError, "索引无效"):
                PackageIndex(self.package("invalid", 102, [self.planet], partial_pages=pages))

    def test_compact_reference_keeps_layout_versions_and_edits_after_the_next_partial(self):
        rows = [entry(str(i), f"question {i}", "answer") for i in range(100)]
        rows.append(entry("blank", "sample {{c2::two}}", "", "cloze"))
        versions = {row[0]: [fingerprint(row), 102] for row in rows}
        write_reference(self.out, PackageIndex(self.first), rows, False, 102, {},
                        note_versions=versions, cloze_prompts={"blank": fingerprint("sample")},
                        batch_edits={"blank", "7"})
        plain = self.out.read_bytes()
        packed, count = recover_reference([self.out], compact=True)
        self.assertEqual(count, 103)
        self.assertLess(len(packed), len(plain))
        self.assertEqual(bz2.decompress(packed), plain)
        self.assertEqual(self.out.read_bytes(), plain)
        small = self.root / "compact.ankiref"
        small.write_bytes(packed)
        previous = PackageIndex(small)
        self.assertTrue(previous.compact)
        self.assertEqual(previous.note_versions, versions)
        self.assertEqual(previous.batch_edits, {"blank": rows[-1][2], "7": rows[7][2]})
        self.assertEqual(previous.cloze_prompts, {"blank": fingerprint("sample")})
        amended = self.package("revised", 103, [self.revised], format=PARTIAL_FORMAT, scope=["changes"])
        write_reference(self.out, previous, [self.revised], False, 103, {})
        updated = PackageIndex(self.out)
        self.assertTrue(updated.compact)
        self.assertEqual(updated.entries, [self.revised, self.river, *rows])
        self.assertEqual(recover_reference([small, amended]), (self.out.read_bytes(), 103))

    def test_cloze_layout_order_matches_recovery_after_reopening_a_cumulative_reference(self):
        def row(guid, value):
            return entry(guid, guid + "{{c2::" + value + "}}", guid + value, "cloze")

        keys = {guid: fingerprint([guid, ["2", ""], ""]) for guid in ("a", "b", "c")}
        first = self.package("base", 100, [row("a", "one"), row("b", "two")],
                             cloze_prompts={k: keys[k] for k in ("a", "b")})
        history = [first]
        previous = PackageIndex(first)
        for step, guid in enumerate(("a", "c"), 101):
            rows = [row(guid, "new")]
            changed = {guid: keys[guid]}
            history.append(self.package(guid, step, rows, cloze_prompts=changed, scope=["changes"],
                                        format=PARTIAL_FORMAT))
            write_reference(self.out, previous, rows, False, step, {}, cloze_prompts=changed)
            previous = PackageIndex(self.out)
            self.assertEqual(recover_reference(history), (self.out.read_bytes(), len(previous.guids)))

    def test_batch_edits_survive_history_and_exact_repeats_until_the_content_changes(self):
        first = self.package("marked", 101, [self.planet, self.river], batch_edits=["first"])
        previous = PackageIndex(first)
        history = [first]
        for stamp, rows, marked, expected in (
                (102, [self.apple], ["third"], {"first", "third"}),
                (103, [self.planet], [], {"first", "third"}),
                (104, [self.revised], [], {"third"})):
            history.append(self.package(str(stamp), stamp, rows, batch_edits=marked,
                                        scope=["rows"], format=PARTIAL_FORMAT))
            write_reference(self.out, previous, rows, False, stamp, {}, batch_edits=marked)
            previous = PackageIndex(self.out)
            self.assertEqual(set(previous.batch_edits), expected)
            self.assertEqual(recover_reference(history), (self.out.read_bytes(), 3))
        for invalid in (None, "first", [1], [[]], ["third"], ["first", "first"]):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                PackageIndex(self.package("invalid", 101, [self.planet], batch_edits=invalid))

    def test_group_checks_survive_exact_legacy_copies_but_never_follow_unverified_revisions(self):
        from core.package_index import cloze_assignment, cloze_prompt, cloze_subsets

        text = "地理 {{c2::亚洲}}、{{c5::台北}}、{{c9::淡水河}}"
        new = text.replace("淡水河", "长江")
        one, two = (entry("geo", front, "", "cloze") for front in (text, new))
        pairs = {"geo": cloze_assignment(text, "geo")}
        checks = {"geo": cloze_subsets(text, "geo")}
        keys = {"geo": cloze_prompt(text)}
        history = [self.package("first", 100, [one], cloze_prompts=keys, cloze_assignments=pairs,
                                cloze_subsets=checks)]
        prior = PackageIndex(history[0])
        self.assertEqual(len(prior.cloze_subsets["geo"]), 3)
        for i, (row, expected) in enumerate(((one, checks), (two, {})), 101):
            old = {"geo": cloze_assignment(new, "geo")} if row == two else {}
            history.append(self.package(str(i), i, [row], cloze_prompts=keys, cloze_assignments=old))
            write_reference(self.out, prior, [row], False, i, {}, cloze_prompts=keys, cloze_assignments=old)
            prior = PackageIndex(self.out)
            self.assertEqual(prior.cloze_subsets, expected)
            self.assertEqual(recover_reference(history), (self.out.read_bytes(), 1))
        for invalid in ([], {"other": checks["geo"]}, {"geo": {}}, {"geo": {"x": "bad"}},
                        {"geo": {"a" * 64: 123}}, {"geo": {str(i) * 64: "a" * 64 for i in range(9)}}):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "旧卡包"):
                PackageIndex(self.package("bad", 102, [one], cloze_prompts=keys,
                                          cloze_assignments=pairs, cloze_subsets=invalid))

    def test_pair_checks_survive_identical_legacy_notes_and_clear_on_changed_contents(self):
        from core.package_index import cloze_assignment, cloze_pairs

        text = "字母 " + "、".join("{{c%d::%s}}" % (i, c) for i, c in enumerate("ABCDEFGH", 1))
        one, two = (entry("alpha", front, "", "cloze") for front in (text, text.replace("A", "Z")))
        pairs = {"alpha": cloze_pairs(text, "alpha")}
        self.assertEqual(len(pairs["alpha"]), 28)
        self.assertFalse(cloze_pairs(text + "{{c9::I}}", "alpha"))
        self.assertFalse(cloze_pairs("字母 {{c2::A}}{{c2::B}}{{c2::C}}{{c2::D}}", "alpha"))
        data = {"alpha": cloze_assignment(text, "alpha")}
        history = [self.package("abc", 100, [one], cloze_assignments=data, cloze_pairs=pairs)]
        prior = PackageIndex(history[0])
        self.assertEqual(prior.cloze_pairs, pairs)
        for i, (row, expected) in enumerate(((one, pairs), (two, {})), 101):
            history.append(self.package(str(i), i, [row]))
            write_reference(self.out, prior, [row], False, i, {})
            prior = PackageIndex(self.out)
            self.assertEqual(prior.cloze_pairs, expected)
            self.assertEqual(recover_reference(history), (self.out.read_bytes(), 1))

        for bad in ([], {"unknown": pairs["alpha"]}, {"alpha": {}}, {"alpha": {"a" * 64: "bad"}},
                    {"alpha": {**pairs["alpha"], "a" * 64: "b" * 64}}):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "旧卡包"):
                PackageIndex(self.package("bad", 102, [one], cloze_assignments=data, cloze_pairs=bad))

    def test_unit_layouts_follow_changed_and_unchanged_notes_across_legacy_batches(self):
        one = entry("tw", "甲 {{c2::10}} mA 和 {{c5::20}}mA", "原题", "cloze")
        two = entry("tw", "甲 {{c2::12}} mA 和 {{c5::20}}mA", "新题", "cloze")
        old = {"tw": fingerprint("old")}
        new = {"tw": fingerprint("new")}
        history = [self.package("first", 100, [one, self.river], unit_layouts=old)]
        previous = PackageIndex(history[0])
        for step, (row, supplied, expected) in enumerate((
                (self.apple, {}, old), (one, {}, old), (two, new, new), (one, {}, {})), 101):
            history.append(self.package(str(step), step, [row], unit_layouts=supplied))
            write_reference(self.out, previous, [row], False, step, {}, unit_layouts=supplied)
            previous = PackageIndex(self.out)
            self.assertEqual(previous.unit_layouts, expected)
            self.assertEqual(recover_reference(history), (self.out.read_bytes(), 3))
        with self.assertRaisesRegex(ValueError, "更早"):
            recover_reference([history[0], history[-1], history[-2]])

    def test_changed_cloze_assignments_follow_the_note_through_legacy_packages_and_recovery(self):
        from core.package_index import cloze_assignment, cloze_prompt

        text = "两个城市 {{c2::台北}} 和 {{c5::台中}}"
        new = text.replace("台中", "高雄")
        keys = {"tw": cloze_prompt(text)}
        one = entry("tw", text, "旧", "cloze")
        two = entry("tw", new, "新", "cloze")
        pairs = {"tw": cloze_assignment(text, "tw")}
        changed = {"tw": cloze_assignment(new, "tw")}
        history = [self.package("first", 100, [one], cloze_prompts=keys, cloze_assignments=pairs)]
        previous = PackageIndex(history[0])
        for step, (row, supplied, expected) in enumerate((
                (one, {}, pairs), (two, changed, changed), (one, {}, {})), 101):
            history.append(self.package(str(step), step, [row], cloze_prompts=keys, cloze_assignments=supplied))
            write_reference(self.out, previous, [row], False, step, {}, cloze_prompts=keys, cloze_assignments=supplied)
            previous = PackageIndex(self.out)
            self.assertEqual(previous.cloze_assignments, expected)
            self.assertEqual(recover_reference(history), (self.out.read_bytes(), 1))

    def test_legacy_history_cannot_leave_a_stale_cloze_layout_for_changed_contents(self):
        first = entry("cloze", "距离{{c1::12}}千米", "距离12千米", "cloze")
        revised = entry("cloze", "速度{{c1::40}}千米每小时", "速度40千米每小时", "cloze")
        keys = {"cloze": fingerprint(["距离", ["1", ""], "千米"])}
        start = self.package("known", 101, [first], cloze_prompts=keys)
        exact = self.package("same", 102, [first])
        old = self.package("old", 103, [revised])
        self.out.write_bytes(recover_reference([start, exact])[0])
        self.assertEqual(PackageIndex(self.out).cloze_prompts, keys)
        self.out.write_bytes(recover_reference([start, exact, old])[0])
        self.assertEqual(PackageIndex(self.out).cloze_prompts, {})

    def test_preserve_actual_note_versions_and_reject_stale_or_conflicting_revisions(self):
        digest = fingerprint("one")
        changed = fingerprint("changed metadata")
        version = {"first": [digest, 101]}
        second = self.package("edited", 102, [self.revised], note_versions=version)
        copy = self.package("copy", 103, [self.revised], note_versions={"first": [digest, 100]})
        self.out.write_bytes(recover_reference([self.first, second, copy])[0])
        self.assertEqual(PackageIndex(self.out).note_versions, version)
        for stamp, error in [(100, "更早"), (101, "同一秒")]:
            stale = self.package("stale", 104, [self.revised], note_versions={"first": [changed, stamp]})
            with self.assertRaisesRegex(ValueError, error):
                recover_reference([self.out, stale])
        legacy = self.package("legacy", 105, [self.revised])
        self.out.write_bytes(recover_reference([self.out, legacy])[0])
        self.assertEqual(PackageIndex(self.out).note_versions, {})

    def test_note_versions_must_belong_to_the_package_and_not_exceed_its_time(self):
        digest = fingerprint("original")
        for bad in ([], {"absent": [digest, 10]}, {"first": ["bad", 1]}, {"first": [digest, True]},
                    {"first": [digest, -1]}, {"first": [digest, 101]}, {"first": 100}):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "索引"):
                PackageIndex(self.package("bad", 100, [self.planet], note_versions=bad))

    def test_reject_ambiguous_histories_without_guessing_which_answer_was_imported(self):
        changed = self.package("same-time", 100, [self.revised])
        earlier = self.package("earlier", 99, [self.apple])
        other = self.package("direction", 101, [self.apple], reverse=True)
        duplicate = self.package("duplicate", 101, [entry("other", "planet", "old answer")])
        model = self.package("incompatible", 101, [entry("first", "不同题", "补充", "cloze")])
        small = self.package("partial", 101, [self.apple], format=PARTIAL_FORMAT, scope=["limited"])
        for args, message in (([self.first, changed], "同一秒"), ([self.first, earlier], "顺序"),
                              ([self.first, other], "复习方向"), ([self.first, duplicate], "标识不同"),
                              ([self.first, model], "类型"), ([small], "部分卡包"), ([], "完整卡包")):
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                recover_reference(args)

    def test_concept_history_survives_a_table_copy_and_a_later_cloze_only_package(self):
        original = self.package("concept", 100, [entry("first", "planet", "old answer", "concept")])
        table = self.package("copy", 101, [self.planet, entry("other", "planet", "other answer")])
        cloze = self.package("blanks", 102, [entry("blank", "填空", "", "cloze")], reverse=True)
        data, count = recover_reference([original, table, cloze])
        self.assertEqual(count, 3)
        self.out.write_bytes(data)
        recovered = PackageIndex(self.out)
        self.assertFalse(recovered.bidirectional)
        self.assertEqual(recovered.concept_guids, {"first"})
        self.assertEqual(recovered.conflicts, {fingerprint("planet")})
