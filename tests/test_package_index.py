"""合成卡包索引与首次导入标识的兼容性。"""

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

from core import AnkiExporter
from core.anki_exporter import assign_note_ids
from core.batch import AnswerUpdates, BatchReadError, generate_batch, match_package_edits, reuse_previous_ids
from core.note_editor import apply_edits
from core.package_index import INDEX_FILE, PARTIAL_FORMAT, REFERENCE_FORMAT, PackageIndex


class PackageIndexTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "旧版.apkg"
        self.previous = [(self.path, self.path.name)]
        self.types = ["qa", "cloze", "concept"]
        self.text = ("第一章 试题\n问：独立？答：旧答\n问：相同？答：乙\n问：相同？答：丙\n"
                     "问：另一题？答：原值\n季节{{c2::春}}和{{c5::秋}}")
        notes, _ = generate_batch([], self.types, text=self.text)
        self.ids = assign_note_ids(notes)
        exporter = AnkiExporter()
        exporter.add_cards(notes[:2])
        exporter.add_cards(notes)
        with patch("core.anki_exporter.time", return_value=1710000000):
            exporter.export(str(self.path))

    def test_index_does_not_store_answer_text_and_respects_the_direction_and_numbering(self):
        with ZipFile(self.path) as package:
            content = package.read(INDEX_FILE).decode("utf-8")
        self.assertNotIn("旧答", content)
        self.assertNotIn("季节", content)
        self.assertNotIn("试题", content)
        self.assertEqual(PackageIndex(self.path).guids, {guid for _, guid in self.ids.values()})
        cards, _ = generate_batch([], self.types, text=self.text.replace("c5", "c3"))
        matched = reuse_previous_ids(cards, self.previous, self.types)
        self.assertEqual(matched, {0, 1, 2, 3})
        self.assertNotIn(cards[-1].anki_identity, self.ids.values())
        with self.assertRaisesRegex(BatchReadError, "方向"):
            reuse_previous_ids(cards, self.previous, self.types, True)
        with self.assertRaisesRegex(BatchReadError, "单独"):
            reuse_previous_ids(cards, self.previous * 2, self.types)

    def test_blank_layout_keys_only_describe_exported_cloze_positions(self):
        from core.cloze import cloze_layout
        from core.package_index import blank_layout_key, recover_reference

        lines = ["标签甲___乙___ 答案：晨星、晨星", "标签甲___乙___ 答案：北斗、猎户",
                 "单项 {{c5::留空}}", "带提示 {{c2::甲::提示}} 及 {{c2::乙}}",
                 "问：无关？答：对照", "不共享甲___乙___ 答案：天狼、南极"]
        cards, _ = generate_batch([], self.types, text="\n".join(lines))
        self.assertEqual(len(cards), len(lines))
        ids = assign_note_ids(cards)
        guids = [ids[card.note_key][1] for card in cards]
        shape = blank_layout_key(cloze_layout(cards[0].front))
        self.assertRegex(shape, r"^[0-9a-f]{64}$")
        expected = {guids[0]: shape, guids[1]: shape, guids[2]: "", guids[3]: ""}
        exporter = AnkiExporter()
        exporter.add_cards(cards[:-1])
        exporter.export(str(self.path))
        with ZipFile(self.path) as archive:
            raw = archive.read(INDEX_FILE).decode()
        data = json.loads(raw)
        self.assertEqual(data["blank_layouts"], expected)
        for secret in ("晨星", "北斗", "猎户", "标签甲", "不共享", "天狼", guids[-1],
                       blank_layout_key(cloze_layout(cards[-1].front))):
            self.assertNotIn(secret, raw)
        ref = self.path.with_suffix(".ankiref")
        ref.write_bytes(recover_reference([self.path], compact=True)[0])
        for index in (PackageIndex(self.path), PackageIndex(ref)):
            self.assertEqual(index.blank_layouts, expected)
            self.assertEqual(set(index.regrouped_prompts(cards[0].front)), {index.cloze_prompts[guids[1]]})
        bad = self.path.with_name("异常.apkg")
        for records in ([], {guids[0]: True}, {guids[0]: "tiny"}, {guids[-1]: shape}, {guids[4]: shape}):
            with ZipFile(bad, "w") as archive:
                archive.writestr(INDEX_FILE, json.dumps(dict(data, blank_layouts=records)))
                archive.writestr("collection.anki2", b"")
            with self.assertRaisesRegex(ValueError, "索引无效"):
                PackageIndex(bad)

    def test_packaged_groups_alone_protect_a_long_split_but_do_not_block_other_prompts(self):
        from core.package_index import recover_reference

        def line(prefix, words):
            return prefix + "、".join("___" for _ in words) + " 答案：" + "、".join(words)

        words = ["甲" + str(i) for i in range(24)]
        split = line("名称", words)
        other = line("名称", ["乙" + str(i) for i in range(24)])
        regular = line("别名", words)
        words[0], words[10] = words[1], words[11]
        first = line("名称", words)
        cards, _ = generate_batch([], self.types, text="\n".join((first, other, regular)))
        exporter = AnkiExporter()
        exporter.add_cards(cards)
        exporter.export(str(self.path))
        ref = self.path.with_suffix(".ankiref")
        ref.write_bytes(recover_reference([self.path], compact=True)[0])
        for path in (self.path, ref):
            updates = AnswerUpdates(cloze=True)
            text = "\n".join((split, regular.replace("甲12", "新答")))
            notes, _ = generate_batch([], self.types, text=text, answer_updates=updates)
            matched = reuse_previous_ids(notes, [(path, path.name)], self.types, answer_updates=updates)
            self.assertEqual(matched, {1})
            self.assertEqual(updates.revised, {1: None})
            self.assertTrue(notes[0].blank_conflict)
            self.assertFalse(notes[1].blank_conflict)
            self.assertNotIn(notes[0].anki_identity[1], PackageIndex(path).guids)

    def test_unit_layouts_use_full_exported_notes_only_and_cannot_match_identities(self):
        from core.package_index import recover_reference, unit_layout_digest

        first = "测点 {{c2::5.74::值}} V / m 与 {{c2::5.74::值}}V/m，电流 {{c5::20}}mA"
        new = first.replace("}} V / m", "}}V/m").replace("}}mA", "}} mA")
        notes, _ = generate_batch([], self.types, text=first + "\n解析：传感器\n"
                                  "单项 {{c8::13}} mA\n问：型号？答：20X\n"
                                  "未选择 {{c2::6.54}} V/m 与 {{c3::7}} mA")
        self.assertEqual(len(notes), 4)
        ids = assign_note_ids(notes)
        keys = [ids[note.note_key][1] for note in notes]
        self.assertEqual(notes[0].back, "解析：传感器")
        export = AnkiExporter()
        export.add_cards(notes[:-1])
        path = self.path.with_name("测点.apkg")
        export.export(str(path))
        with ZipFile(path) as archive:
            raw = archive.read(INDEX_FILE).decode()
        data = json.loads(raw)
        known = {keys[0]: unit_layout_digest(notes[0])}
        self.assertEqual(data["unit_layouts"], known)
        self.assertRegex(known[keys[0]], r"^[0-9a-f]{64}$")
        for secret in ("传感器", "5.74", "6.54", "20mA", "V/m", "未选择", keys[3], unit_layout_digest(notes[3])):
            self.assertNotIn(secret, raw)
        reference = path.with_suffix(".ankiref")
        reference.write_bytes(recover_reference([path], compact=True)[0])
        for prior in (PackageIndex(path), PackageIndex(reference)):
            self.assertEqual(prior.unit_layouts, known)
            notes[0].has_transcript = True
            self.assertIsNone(prior.transcript_conflict(notes[0]))
            for line, extra, expected in ((new, "传感器", "unit_spacing"), (new, "改说明", None),
                                          (new.replace("5.74", "5.75"), "传感器", None),
                                          (new.replace("mA", "MA"), "传感器", None),
                                          (new.replace("::值", "::读数"), "传感器", None),
                                          (new.replace("c5::", "c6::"), "传感器", None)):
                item = generate_batch([], self.types, text=line + "\n解析：" + extra)[0][0]
                item.has_transcript = True
                self.assertIsNone(prior.exact(item))
                details = {}
                self.assertEqual(prior.transcript_conflict(item, details=details), expected, line)
                self.assertFalse(details)
        broken = self.path.with_name("bad.apkg")
        digest = known[keys[0]]
        for records in ([], {keys[0]: True}, {keys[0]: "1"}, {keys[2]: digest}, {keys[3]: digest}):
            with ZipFile(broken, "w") as archive:
                archive.writestr("collection.anki2", b"")
                archive.writestr(INDEX_FILE, json.dumps(dict(data, unit_layouts=records)))
            with self.assertRaises(ValueError):
                PackageIndex(broken)

    def test_tolerance_counts_contain_only_exported_readings_and_no_answer_text(self):
        from core.package_index import recover_reference

        source = ("问：仪表？答：10 μF ±5%\n问：误差符号？答：±\n问：表达式？答：x ± y\n"
                  "测点 {{c2::4.7 kΩ ±1%}}，复测 {{c2::4.7 kΩ ±1%}}，温度 {{c5::−18 ℃ ±0.5 ℃}}\n"
                  "标志 {{c2::正常::10 V ±2%}}\n解析：100 V ±5%\n问：未选？答：128 mV ±0.25 mV")
        notes, _ = generate_batch([], self.types, text=source)
        self.assertEqual(len(notes), 6)
        lookup = assign_note_ids(notes)
        ids = [lookup[note.note_key][1] for note in notes]
        export = AnkiExporter()
        export.add_cards(notes[:-1])
        path = self.path.with_name("仪表.apkg")
        export.export(str(path))
        with ZipFile(path) as package:
            raw = package.read(INDEX_FILE).decode()
        for word in ("仪表", "μF", "4.7 kΩ", "复测", "±", "0.5 ℃", "128 mV", ids[-1]):
            self.assertNotIn(word, raw)
        data = json.loads(raw)
        known = {ids[0]: 1, ids[3]: 3}
        self.assertEqual(data["tolerance_counts"], known)
        self.assertEqual(PackageIndex(path).tolerance_counts, known)
        reference = path.with_suffix(".ankiref")
        reference.write_bytes(recover_reference([path], compact=True)[0])
        self.assertEqual(PackageIndex(reference).tolerance_counts, known)
        broken = self.path.with_name("bad.apkg")
        for counts in ([], {ids[-1]: 1}, {ids[3]: "1"}, {ids[0]: True}, {ids[3]: -1}, {ids[0]: 2}, {ids[3]: 0}):
            with ZipFile(broken, "w") as package:
                package.writestr("collection.anki2", b"")
                package.writestr(INDEX_FILE, json.dumps(dict(data, tolerance_counts=counts)))
            with self.assertRaisesRegex(ValueError, "索引无效"):
                PackageIndex(broken)
        data.pop("tolerance_counts")
        with ZipFile(broken, "w") as package:
            package.writestr("collection.anki2", b"")
            package.writestr(INDEX_FILE, json.dumps(data))
        self.assertEqual(PackageIndex(broken).tolerance_counts, {})
        self.assertEqual(PackageIndex(broken).guids, set(ids[:-1]))

    def test_pdf_name_index_requires_one_digest_per_included_paginated_note(self):
        from core.package_index import pdf_name_key

        with ZipFile(self.path) as package:
            data = json.loads(package.read(INDEX_FILE))
        a, b = [row[0] for row in data["notes"][:2]]
        data["partial_pages"] = {a: 1}
        key = pdf_name_key("目录/é.pdf")
        self.assertEqual(key, pdf_name_key("别处\\e\u0301.pdf"))
        for invalid in ([], {"name": [a]}, {key: []}, {key: a}, {key: [b]}, {key: [[]]},
                        {key: [a, a]}, {key: [a], pdf_name_key("其他.pdf"): [a]}):
            with self.subTest(sources=invalid):
                with ZipFile(self.path, "w") as archive:
                    archive.writestr(INDEX_FILE, json.dumps(dict(data, pdf_sources=invalid)))
                    archive.writestr("collection.anki2", b"unused")
                with self.assertRaisesRegex(ValueError, "索引无效"):
                    PackageIndex(self.path)

    def test_old_concept_with_another_answer_blocks_prompt_only_updates_but_not_exact_matches(self):
        root = self.path.parent
        book, table = root / "教材.txt", root / "摘录.tsv"
        prompt = "📖 光合作用"
        book.write_text("光合作用是植物制造有机物的过程。", encoding="utf-8")
        table.write_text(prompt + "\t不同解释\n术语\t原答", encoding="utf-8")
        for order in ((book, table), (table, book)):
            sources = [(p, p.name) for p in order]
            old, _ = generate_batch(sources, self.types)
            ids = assign_note_ids(old)
            exporter = AnkiExporter()
            for note in old:
                exporter.add_cards([note])
            with patch("core.anki_exporter.time", return_value=1710000000):
                exporter.export(str(self.path))
            with ZipFile(self.path) as package:
                raw = package.read(INDEX_FILE).decode("utf-8")
            self.assertNotIn("光合作用", raw)
            self.assertEqual(len(json.loads(raw)["concept_conflicts"]), 1)
            for ref in (sources, self.previous):
                for exact in (True, False):
                    answer = "不同解释" if exact else "另一种解释"
                    updates = AnswerUpdates()
                    cards, _ = generate_batch([], self.types, text=f"{prompt}\t{answer}\n术语\t新答")
                    matched = reuse_previous_ids(cards, ref, self.types, answer_updates=updates)
                    self.assertEqual(matched, {0, 1} if exact else {1})
                    self.assertEqual(updates.ambiguous, set() if exact else {0})
                    self.assertEqual(set(updates.revised), {1})
                    if exact:
                        self.assertEqual(cards[0].anki_identity, ids[prompt, answer])
                    else:
                        self.assertNotIn(cards[0].anki_identity, ids.values())

    def test_cloze_revision_needs_the_same_visible_text_hints_ordinals_and_positions(self):
        old = "季节{{c2::春}}和{{c5::秋}}"
        new = "季节{{c2::夏}}和{{c5::冬}}"
        saved = next(identity for (front, _), identity in self.ids.items() if front == old)
        for text, enabled, match in (
                (new, False, False), (new, True, True), (new.replace("夏", "夏::季节"), True, False),
                (new.replace("c5", "c3"), True, False), ("季节{{c5::夏}}和{{c2::冬}}", True, False),
                ("季节{{c2::夏和}}{{c5::冬}}", True, False), ("季节{{c2::夏}}或{{c5::冬}}", True, False),
                (new + "和{{c2::夏}}", True, False), (new + "\n" + old, True, False)):
            with self.subTest(text=text, enabled=enabled):
                updates = AnswerUpdates(qa=False, cloze=enabled)
                notes, _ = generate_batch([], self.types, text=text, answer_updates=updates, limit=1)
                matched = reuse_previous_ids(notes, self.previous, self.types, answer_updates=updates)
                self.assertEqual(matched, {0} if match else set())
                self.assertEqual(bool(updates.revised), match)
                self.assertEqual(notes[0].anki_identity == saved, match)
                self.assertEqual(updates.ambiguous, {0} if "\n" in text else set())

    def test_edited_or_excluded_clozes_still_check_for_conflicts_without_touching_the_qa_toggle(self):
        text = "季节{{c2::夏}}和{{c5::冬}}\n颜色{{c2::红}}和{{c5::蓝}}\n问：独立？答：新值"
        for excluded in (False, True):
            updates = AnswerUpdates(qa=False, cloze=True)
            notes, _ = generate_batch([], self.types, text=text, answer_updates=updates)
            matched = reuse_previous_ids(notes, self.previous, self.types, answer_updates=updates)
            self.assertEqual(matched, {0})
            edits = {"1": {"front": "季节{{c2::秋}}和{{c5::冬}}", "back": ""}}
            if excluded:
                edits["0"] = None
            edited = apply_edits(notes, edits)
            index = PackageIndex(self.path)
            match_package_edits(edited, [1, 2] if excluded else [0, 1, 2], matched, index, updates)
            self.assertFalse(matched)
            self.assertEqual(updates.ambiguous, {1} if excluded else {0, 1})
            self.assertFalse(updates.revised)
            self.assertTrue(index.guids.isdisjoint(c.anki_identity[1] for c in edited))

    def test_cloze_assignment_is_one_pair_per_exported_multi_number_note_and_legacy_still_checks_swaps(self):
        with ZipFile(self.path) as package:
            data = json.loads(package.read(INDEX_FILE))
        saved = data.pop("cloze_assignments")
        guid, = saved
        self.assertEqual({guid}, set(data["cloze_prompts"]))
        self.assertEqual(len(saved[guid]), 2)
        self.assertNotIn("春", str(saved))
        self.assertNotIn("秋", str(saved))

        def rewrite(**extra):
            with ZipFile(self.path, "w") as archive:
                archive.writestr(INDEX_FILE, json.dumps(dict(data, **extra)))
                archive.writestr("collection.anki2", b"unused")

        for bad in ([], {guid: True}, {guid: saved[guid][:1]}, {guid: ["x", 2]},
                    {"unknown": saved[guid]}, {data["notes"][0][0]: saved[guid]}):
            rewrite(cloze_assignments=bad)
            with self.assertRaisesRegex(ValueError, "旧卡包"):
                PackageIndex(self.path)
        rewrite()
        self.assertFalse(PackageIndex(self.path).cloze_assignments)
        updates = AnswerUpdates(cloze=True)
        cards, _ = generate_batch([], self.types, text="季节{{c2::秋}}和{{c5::春}}", answer_updates=updates)
        self.assertEqual(reuse_previous_ids(cards, self.previous, self.types, answer_updates=updates), {0})
        self.assertEqual(updates.reassigned_clozes, {0})

    def test_assignment_checks_arbitrary_permutations_but_allows_reordering_within_a_number(self):
        def front(values, labels):
            return "顺序 " + " ".join("{{c" + str(i) + "::" + v + "}}" for i, v in zip(labels, values))

        for before, after, labels, conflict in (
                ("甲乙丙丁", "乙丁甲丙", [2, 5, 9, 12], True),
                ("甲乙丙", "乙甲丁", [2, 5, 9], True),
                ("甲乙丙", "甲乙丁", [2, 5, 9], False),
                ("甲乙丙丁", "乙丙甲戊", [2, 5, 9, 12], True),
                ("甲乙甲丙", "乙甲甲丁", [2, 5, 9, 9], True),
                ("甲甲乙丙", "甲甲乙丁", [2, 2, 5, 9], False),
                ("甲乙丙丁戊己庚辛", "庚甲丙丁戊己乙壬", range(1, 9), True),
                ("甲乙丙丁", "乙甲丁丙", [2, 2, 5, 5], False),
                ("甲乙丙丁", "乙甲戊丁", [2, 2, 5, 5], False),
                ("甲乙丙甲", "乙甲丙甲", [2, 5, 9, 9], True),
                ("甲乙丙丁戊己庚辛壬", "乙丙丁戊己庚辛壬甲", range(1, 10), True)):
            with self.subTest(after=after):
                exporter = AnkiExporter()
                exporter.add_cards(generate_batch([], self.types, text=front(before, labels) + " 答：旧注")[0])
                exporter.export(str(self.path))
                updates = AnswerUpdates(cloze=True)
                cards, _ = generate_batch([], self.types, text=front(after, labels) + " 答：新注",
                                           answer_updates=updates)
                self.assertEqual(reuse_previous_ids(cards, self.previous, self.types, answer_updates=updates), {0})
                self.assertEqual(updates.reassigned_clozes, {0} if conflict else set())

    def test_changing_the_number_of_repeated_answers_does_not_mask_a_swap(self):
        cases = [
            ("甲乙甲", "乙甲丙", [2, 5, 9], True),
            ("甲乙丙", "乙甲甲", [2, 5, 9], True),
            ("甲乙甲", "甲乙丙", [2, 5, 9], False),
            ("甲乙丙", "甲乙甲", [2, 5, 9], False),
            ("甲乙甲甲", "乙甲丙丁", [2, 5, 9, 12], True),
            ("甲乙甲乙", "甲乙丙丙", [2, 5, 9, 12], False),
            ("甲乙甲乙", "乙甲丙丙", [2, 5, 9, 12], True),
            ("甲乙甲丙丁", "乙甲戊己庚", [2, 5, 9, 9, 12], True),
            ("甲乙甲丙丁", "甲乙戊己庚", [2, 5, 9, 9, 12], False),
            ("甲乙丙", "丙乙甲", [2, 5, 5], True),
            ("甲乙丙", "丁乙甲", [2, 5, 5], True),
            ("甲乙丙", "甲乙乙", [2, 5, 5], False),
        ]
        for size in (9, 12, 28):
            tail = [f"Z{i}" for i in range(size - 4)]
            repeated = ["Paris", "Berlin", "Paris", "Berlin"] + tail
            corrected = ["Paris", "Berlin", "Seoul", "Oslo"] + tail
            numbers = list(range(1, size + 1))
            for original, revision in ((repeated, corrected), (corrected, repeated)):
                swapped = [revision[1], revision[0], *revision[2:]]
                cases.append((original, revision, numbers, False))
                cases.append((original, swapped, numbers, True))
                # 同号空内部交换顺序不转移复习记录。
                cases.append((original, swapped, [1, 1, *numbers[2:]], False))

        def source(version, extra):
            return "\n".join(f"路线{i} " + "，".join("{{c%d::%s}}" % (n, a) for n, a in zip(row[2], row[version]))
                             + " 答：" + extra for i, row in enumerate(cases))

        exporter = AnkiExporter()
        exporter.add_cards(generate_batch([], self.types, text=source(0, "旧注"))[0])
        exporter.export(str(self.path))
        updates = AnswerUpdates(cloze=True)
        cards, _ = generate_batch([], self.types, text=source(1, "新注"), answer_updates=updates)
        self.assertEqual(reuse_previous_ids(cards, self.previous, self.types, answer_updates=updates),
                         set(range(len(cases))))
        self.assertEqual(updates.reassigned_clozes, {i for i, row in enumerate(cases) if row[3]})

    def test_same_number_pairs_can_move_together_while_other_answers_are_replaced(self):
        from core.package_index import cloze_neighbors, cloze_subsets, recover_reference

        cases = []
        for count in (4, 8, 9, 12, 28):
            tail = [f"Z{i:02d}" for i in range(count - 4)]
            before = ["Alpha", "Bravo", "Charlie", "Delta"] + tail
            numbers = [2, 2, 5, 5] + list(range(6, count + 2))
            for head, moved in ((["Echo", "Foxtrot", "Alpha", "Bravo"], True),
                                (["Delta", "Charlie", "Echo", "Foxtrot"], True),
                                (["Bravo", "Alpha", "Echo", "Foxtrot"], False)):
                cases.append((numbers, before, head + tail, moved))

        def lines(version):
            return "\n".join(f"组合{i} " + "、".join("{{c%d::%s}}" % p for p in zip(row[0], row[version]))
                             for i, row in enumerate(cases))

        single = "同号 {{c2::A}} 和 {{c2::B}} 与 {{c2::C}}"
        self.assertFalse(cloze_subsets(single, "one"))
        self.assertFalse(cloze_neighbors(single + "".join("{{c2::%s}}" % c for c in "DEFGHI"), "one"))
        exporter = AnkiExporter()
        exporter.add_cards(generate_batch([], self.types, text=lines(1) + "\n" + single)[0])
        exporter.export(str(self.path))
        ref = self.path.with_suffix(".ankiref")
        ref.write_bytes(recover_reference([self.path], compact=True)[0])
        for path in (self.path, ref):
            prior = PackageIndex(path)
            self.assertEqual(len(prior.cloze_assignments), len(cases))
            self.assertEqual(len(prior.cloze_pairs), len(cases))
            self.assertEqual(max(map(len, prior.cloze_pairs.values())), 28)
            self.assertEqual(min(map(len, prior.cloze_pairs.values())), 6)
            updates = AnswerUpdates(cloze=True)
            cards, _ = generate_batch([], self.types, text=lines(2), answer_updates=updates)
            self.assertEqual(reuse_previous_ids(cards, [(path, path.name)], self.types, answer_updates=updates),
                             set(range(len(cases))))
            self.assertEqual(updates.reassigned_clozes, {i for i, row in enumerate(cases) if row[3]})
        self.assertNotIn(b"Alpha", ref.read_bytes())

    def test_cached_repeat_keys_never_replace_label_checks_or_lookup_in_the_current_index(self):
        from core import package_index

        def question(words):
            return "地名 " + "、".join("{{c%d::%s}}" % (i, word) for i, word in enumerate(words, 1))

        names = [f"Place{i:02d}" for i in range(12)]
        before = question(names)
        swapped = question([names[1], names[0], *names[2:]])
        prior = package_index.cloze_neighbors(before, "old")
        other = package_index.cloze_neighbors(swapped, "old")
        keys = {}

        def incompatible(front, checks, guid="old"):
            return package_index.incompatible_repeats(front, guid, checks, 0, pair_keys=keys)

        self.assertFalse(incompatible(before, prior))
        self.assertTrue(keys)
        with patch.object(package_index, "fingerprint", wraps=package_index.fingerprint) as build, \
                patch.object(package_index, "_assignment_labels", wraps=package_index._assignment_labels) as labels:
            self.assertTrue(incompatible(swapped, prior))
            self.assertFalse(incompatible(swapped, other))
            self.assertTrue(incompatible(before, other))
            # 仍核对实际编号，只有相同的两种答案和相同次数的查找键不必重建。
            self.assertGreater(labels.call_count, 0)
            self.assertEqual(build.call_count, labels.call_count)
        self.assertTrue(incompatible(swapped, package_index.cloze_neighbors(before, "new"), "new"))
        full = {i: "occupied" for i in range(4096)}
        self.assertTrue(package_index.incompatible_repeats(swapped, "old", prior, 0, pair_keys=full))
        self.assertEqual(len(full), 4096)

    def test_long_repeat_checks_keep_uncertain_when_the_search_budget_is_used_up(self):
        from unittest.mock import patch
        from core import package_index

        names = [f"A{i:02d}" for i in range(14)]

        def line(words):
            return "地名 " + "、".join("{{c%d::%s}}" % (i, word) for i, word in enumerate(words, 1))

        # 每个地名都合法地减少了一处重复。即使超过核对上限也不能将其判为换号。
        old = line(names * 2)
        current = line(names + [f"Z{i:02d}" for i in range(14)])
        checks = package_index.cloze_neighbors(old, "g")
        with patch.object(package_index, "_assignment_labels", wraps=package_index._assignment_labels) as compare:
            self.assertFalse(package_index.incompatible_repeats(current, "g", checks, 0))
            self.assertEqual(compare.call_count, 2048)
        self.assertIsNone(package_index.compare_cloze_pairs(current, "g", checks))

    def test_printed_word_swaps_keep_case_power_and_coexisting_spellings_distinct(self):
        from core.cloze import moved_cloze_answers

        def sentence(words):
            return "记录 " + " ".join("{{c%d::%s}}" % (i, word) for i, word in enumerate(words, 1))

        cases = [
            (["Ｐａｒｉｓ", "Ｂｅｒｌｉｎ"], ["Berlin", "Paris"], True),
            (["Ａ１", "Ｂ２"], ["B2", "A1"], True),
            (["Ｏ’Neill", "oﬃce", "New‑York"], ["office", "New-York", "O'Neill"], True),
            (["Ｐａｒｉｓ", "Berlin", "Seoul"], ["Berlin", "Paris", "Oslo"], True),
            (["Ｐａｒｉｓ", "Berlin", "Seoul"], ["Paris", "Berlin", "Oslo"], False),
            (["Ａ", "A", "Ｐaris", "Ｂerlin"], ["Ａ", "B", "Berlin", "Paris"], True),
            (["Ａ", "A", "Ｐaris", "Ｂerlin"], ["Ａ", "B", "Paris", "Berlin"], False),
            (["Ａ", "A", "Ｐaris", "Ｂerlin"], ["B", "A", "Paris", "Berlin"], False),
            (["B²", "B³"], ["B3", "B2"], False),
            (["Ｐ", "Ｍ"], ["m", "p"], False),
            (["1 ｍＷ", "2 ｍＡ"], ["2 MA", "1 MW"], False),
            (["X−Y", "P−Q"], ["P-Q", "X-Y"], False),
            (["甲①", "乙②"], ["乙2", "甲1"], False),
        ]
        for size in (9, 12, 28):
            rest = [f"Item{i}" for i in range(3, size + 1)]
            cases.append((["Ｐａｒｉｓ", "Ｂｅｒｌｉｎ", *rest], ["Berlin", "Paris", *rest], True))
        for old, new, conflict in cases:
            before, after = sentence(old), sentence(new)
            with self.subTest(old=old, new=new):
                self.assertIs(moved_cloze_answers(before, after), conflict)
                exporter = AnkiExporter()
                exporter.add_cards(generate_batch([], self.types, text=before)[0])
                exporter.export(str(self.path))
                updates = AnswerUpdates(cloze=True)
                cards, _ = generate_batch([], self.types, text=after, answer_updates=updates)
                self.assertEqual(reuse_previous_ids(cards, self.previous, self.types, answer_updates=updates), {0})
                self.assertEqual(updates.reassigned_clozes, {0} if conflict else set())
                self.assertEqual(cards[0].front, after)

    def test_old_indexes_with_fullwidth_terms_check_only_confirmed_printed_swaps(self):
        from core.cloze import single_printed_forms

        def line(j, words, labels):
            return f"路线{j} " + "、".join("{{c%d::%s}}" % pair for pair in zip(labels, words))

        cases = [
            (["Ａ１", "Ｂ２"], ["A1", "B2"], [2, 5]),
            (["Ｐaris", "Ｂerlin"], ["Paris", "Berlin"], [2, 5]),
            (["O’Neill", "O’Brien"], ["O'Neill", "O'Brien"], [2, 5]),
            (["New‑York", "Cape‑Town"], ["New-York", "Cape-Town"], [2, 5]),
            (["oﬃce", "ﬂower"], ["office", "flower"], [2, 5]),
            (["Ｐａｒｉｓ", "Berlin", "Seoul"], ["Paris", "Berlin", "Oslo"], [2, 5, 8]),
            (["Ｐａｒｉｓ", "Ｂｅｒｌｉｎ"] * 2, ["Paris", "Berlin"] * 2, [2, 5, 2, 5]),
        ]
        for size in (9, 12, 28):
            tail = [f"Item{i}" for i in range(3, size + 1)]
            cases.append((["Ｐａｒｉｓ", "Ｂｅｒｌｉｎ", *tail], ["Paris", "Berlin", *tail], list(range(1, size + 1))))

        old_text = "\n".join(line(i, words, labels) for i, (words, _, labels) in enumerate(cases))
        # 早期卡包对这些答案保留原字宽和词内标点。
        with patch("core.cloze._layout_key", side_effect=lambda word: word):
            exporter = AnkiExporter()
            exporter.add_cards(generate_batch([], self.types, text=old_text)[0])
            exporter.export(str(self.path))
        for swapped in (True, False):
            lines = []
            for i, (_, words, labels) in enumerate(cases):
                change = {words[0]: words[1], words[1]: words[0]} if swapped else {}
                lines.append(line(i, [change.get(word, word) for word in words], labels))
            updates = AnswerUpdates(cloze=True)
            cards, _ = generate_batch([], self.types, text="\n".join(lines), answer_updates=updates)
            self.assertEqual(reuse_previous_ids(cards, self.previous, self.types, answer_updates=updates),
                             set(range(len(cases))))
            self.assertEqual(updates.reassigned_clozes, set(range(len(cases))) if swapped else set())
        self.assertLessEqual(max(len(v) for _, v in single_printed_forms(lines[-1])), 4)
        self.assertFalse(list(single_printed_forms(lines[-1] + " {{c29::End}}")))
        self.assertFalse(list(single_printed_forms(lines[0] + "长" * 4096)))
        self.assertFalse(list(single_printed_forms("甲 {{c2::A}}、乙 {{c5::Ａ}}")))

    def test_model_codes_only_compare_identical_letters_and_digits_across_printed_hyphens(self):
        from core.cloze import moved_cloze_answers, single_printed_forms

        def line(i, pair):
            return "型号%d 甲 {{c2::%s}}，乙 {{c5::%s}}" % (i, *pair)

        cases = [
            (("HX‐30O", "VX‐125"), ("HX-30O", "VX-125")),
            (("HX‑30O", "VX‑125"), ("HX-30O", "VX-125")),
            (("ＨＸ－３０Ｏ", "ＶＸ－１２５"), ("HX-30O", "VX-125")),
            (("ＤＭ－501", "ＴＬ－WR841N"), ("DM-501", "TL-WR841N")),
            (("DM–501", "MX–700"), ("DM-501", "MX-700")),
            (("HX－30O", "VX－125"), ("HX-30O", "VX-125")),
        ]
        original = [line(i, old) for i, (old, _) in enumerate(cases)]
        with patch("core.cloze._layout_key", side_effect=lambda word: word):
            exporter = AnkiExporter()
            exporter.add_cards(generate_batch([], self.types, text="\n".join(original))[0])
            exporter.export(str(self.path))
        for swap in (False, True):
            revised = [line(i, pair[::-1] if swap else pair) for i, (_, pair) in enumerate(cases)]
            self.assertEqual([moved_cloze_answers(a, b) for a, b in zip(original, revised)], [swap] * len(cases))
            updates = AnswerUpdates(cloze=True)
            cards, _ = generate_batch([], self.types, text="\n".join(revised), answer_updates=updates)
            all_indices = set(range(len(cases)))
            self.assertEqual(reuse_previous_ids(cards, self.previous, self.types, answer_updates=updates), all_indices)
            self.assertEqual(updates.reassigned_clozes, all_indices if swap else set())
            self.assertEqual([card.front for card in cards], revised)
        for forms in (single_printed_forms(row) for row in original):
            self.assertTrue(all(len(values) <= 8 for _, values in forms))

        for a, b in (("HX‐300", "HX-30O"), ("HX−300", "HX-300"), ("HX–300", "Hx-300"), ("HX-300", "HX－301"),
                     ("HX-300", "HX300"), ("R–345", "R-345"), ("300–301", "300-301"), ("HX – 300", "HX - 300")):
            self.assertFalse(moved_cloze_answers(line(0, (a, "旧")), line(0, ("新", b))), a)

    def test_prior_symbol_index_distinguishes_parallel_spellings_after_one_meaning_changes(self):
        from core.cloze import _prior_layout_key

        def line(i, pair, tail=("3 mV", "8 mV")):
            return "表%d {{c2::%s}}、{{c3::%s}}、{{c5::%s}}、{{c8::%s}}" % (i, *pair, *tail)

        pairs = [("−30 °", "-30 °"), ("−30 V / s", "-30V/s"), ("HX-30O", "ＨＸ－３０Ｏ"),
                 ("＋１３．５ °", "+13.5°"), ("−２３．８ mmol/L", "-23.8mmol/L"),
                 ("ＨＸ－３０Ｏ", "ＨＸ-３０Ｏ"), ("TL-WR841N", "ＴＬ－ＷＲ８４１Ｎ")]
        with patch("core.cloze._layout_key", side_effect=_prior_layout_key):
            exporter = AnkiExporter()
            original = "\n".join(line(i, pair) for i, pair in enumerate(pairs))
            exporter.add_cards(generate_batch([], self.types, text=original)[0])
            exporter.export(str(self.path))
        for edit, swap in ((0, False), (1, False), (0, True), (1, True), (None, False)):
            revised = []
            for i, original in enumerate(pairs):
                pair = list(original)
                if edit is None:
                    pair.reverse()
                else:
                    pair[edit] = "改答"
                revised.append(line(i, pair, ("8mV", "3mV") if swap else ("3 mV", "8 mV")))
            updates = AnswerUpdates(cloze=True)
            cards, _ = generate_batch([], self.types, text="\n".join(revised), answer_updates=updates)
            expected = set(range(len(pairs)))
            self.assertEqual(reuse_previous_ids(cards, self.previous, self.types, answer_updates=updates), expected)
            self.assertEqual(updates.reassigned_clozes, expected if swap or edit is None else set(), (edit, swap))

    def test_verified_single_revision_does_not_probe_legacy_symbol_combinations(self):
        def line(row):
            return "仪表 " + "，".join("{{c%d::%s}}" % (n, value) for n, value in enumerate(row, 1))

        old = [f"−{i} V / s" for i in range(6)] + [f"HX‐{i}" for i in range(100, 106)]
        new = [f"-{i}V/s" for i in range(6)] + [f"HX-{i}" for i in range(100, 106)]
        new[2] = "校正"
        exporter = AnkiExporter()
        exporter.add_cards(generate_batch([], self.types, text=line(old))[0])
        exporter.export(str(self.path))
        with (patch("core.package_index.legacy_quantity_fronts") as quantities,
              patch("core.package_index.legacy_code_fronts") as models):
            updates = AnswerUpdates(cloze=True)
            cards, _ = generate_batch([], self.types, text=line(new), answer_updates=updates)
            self.assertEqual(reuse_previous_ids(cards, self.previous, self.types, answer_updates=updates), {0})
            self.assertFalse(updates.reassigned_clozes | updates.unverified_clozes)
            quantities.assert_not_called()
            models.assert_not_called()

    def test_old_indexes_check_signed_quantities_through_punctuation_changes_without_guessing_units(self):
        from core.cloze import layout_aliases, legacy_quantity_fronts, moved_cloze_answers

        def line(i, values):
            return f"测量题{i} " + "，".join("{{c%d::%s}}" % (n, v) for n, v in enumerate(values, 2))

        cases = [
            (["−30 °", "−60 °"], ["-30°", "-60°"]),
            (["−30 °", "＋60 °", "Q0"], ["-30°", "+60°", "Q4"]),
            (["＋10 °", "＋30 °", "Q0"], ["+10°", "+30°", "Q4"]),
            (["−3.2 V/s", "+1.8 V/s", "Q0"], ["-3.2V/s", "+1.8V/s", "Q4"]),
            (["−10 V / s", "＋30 V / s", "Q0"], ["-10V/s", "+30V/s", "Q4"]),
            (["－30 °", "－60 °"], ["-30°", "-60°"]),
            (["−30 °", "－60 °"], ["-30°", "-60°"]),
            (["−30 V / s", "60 V/s"], ["-30V/s", "60V/s"]),
            (["−30.0 mWb", "−60 mWb"], ["-30.0mWb", "-60mWb"]),
            (["2 mmol／L", "8 mmol／L"], ["2mmol/L", "8mmol/L"]),
            (["2 mL ／ min", "8 mL ／ min"], ["2mL/min", "8mL/min"]),
            (["12 N⋅m", "48 N⋅m"], ["12N·m", "48N·m"]),
            (["12 N · m", "48 N · m"], ["12N∙m", "48N∙m"]),
            (["−20 °", "−30 °", "旧答"], ["-20°", "-30°", "新答"]),
        ]
        cases += [(new, old) for old, new in cases]
        for size in (9, 12, 28):
            cases.append(([f"−{n} V / s" for n in range(size)], [f"-{n}V/s" for n in range(size)]))

        before = [line(i, old) for i, (old, _) in enumerate(cases)]
        for legacy in (True, False):
            initial = generate_batch([], self.types, text="\n".join(before))[0]
            exporter = AnkiExporter()
            exporter.add_cards(initial)
            if legacy:
                with patch("core.cloze._layout_key", side_effect=lambda word: word):
                    exporter.export(str(self.path))
            else:
                exporter.export(str(self.path))
            for swap in (False, True):
                rows = []
                for i, (_, values) in enumerate(cases):
                    current = list(values)
                    if swap:
                        pos = 0 if len(values) <= 8 else -2
                        current[pos], current[pos + 1] = current[pos + 1], current[pos]
                    rows.append(line(i, current))
                    self.assertEqual(moved_cloze_answers(before[i], rows[-1]), swap)
                updates = AnswerUpdates(cloze=True)
                cards, _ = generate_batch([], self.types, text="\n".join(rows), answer_updates=updates)
                expected = set(range(len(cases)))
                self.assertEqual(reuse_previous_ids(cards, self.previous, self.types, answer_updates=updates), expected)
                self.assertEqual(updates.reassigned_clozes, expected if swap else set())
                self.assertEqual([card.front for card in cards], rows)

        for a, b in (("−30 °", "30°"), ("－30 °", "+30°"), ("−30 °", "-30°C"), ("−30.0 °", "-30°"),
                     ("24 N⋅m", "24Nm"), ("2 mL／min", "2ml/min"), ("45 V／s", "45V"), ("HX－30", "HX-30")):
            self.assertFalse(moved_cloze_answers(line(1, [a, "old"]), line(1, ["new", b])), (a, b))
        self.assertFalse(moved_cloze_answers(line(1, ["−30 °", "-30°"]), line(1, ["−30 °", "45°"])))
        (_, hint), = layout_aliases(line(1, ["−30 °", "－30 °"]))
        self.assertIn("读数符号", hint)
        self.assertNotIn("30", hint)
        variants = list(legacy_quantity_fronts(rows[-1], lambda _: False, lambda _: False))
        self.assertTrue(0 < len(variants) <= 18)
        self.assertFalse(list(legacy_quantity_fronts(rows[-1] + " {{c99::−4 °}}", None, None)))

    def test_old_nonadjacent_spellings_do_not_move_an_unchanged_reading_to_an_edited_slot(self):
        from core.cloze import _prior_layout_key

        def row(values):
            return "读数 " + "、".join("{{c%d::%s}}" % pair for pair in enumerate(values, 1))

        values = ["-13.5 °", "−１３．５ °", "+13.4°", "−13.41°", "＋13．42°", "-13.6°", "-13.6V/s",
                  "−14.6V/s", "＋14．6°"]
        with patch("core.cloze._layout_key", side_effect=_prior_layout_key):
            exporter = AnkiExporter()
            exporter.add_cards(generate_batch([], self.types, text=row(values))[0])
            exporter.export(str(self.path))
        for which in (0, 1):
            for swapped in (False, True):
                revised = values.copy()
                revised[which] = "校正"
                if swapped:
                    revised[-2:] = reversed(revised[-2:])
                updates = AnswerUpdates(cloze=True)
                cards, _ = generate_batch([], self.types, text=row(revised), answer_updates=updates)
                self.assertEqual(reuse_previous_ids(cards, self.previous, self.types, answer_updates=updates), {0})
                self.assertEqual(updates.reassigned_clozes, {0} if swapped else set())
                self.assertFalse(updates.unverified_clozes)

    def test_mixed_decimal_readings_need_old_pair_evidence_and_do_not_guess_missing_signs(self):
        from core.cloze import _prior_layout_key, mixed_decimal_forms, single_printed_forms
        from core.package_index import _reading_pairs

        def row(i, values):
            return f"读数{i} " + "、".join("{{c%d::%s}}" % pair for pair in zip((2, 7, 8), values))

        cases = [
            ("＋１３．５ °", "−23.8 °", "+13.5°", "-23.8°"),
            ("＋１３．５ mmol / L", "−２３．８mmol / L", "+13.5mmol/L", "-23.8mmol/L"),
            ("＋１３．５ V/s", "−２３.８V/s", "+13.5V/s", "-23.8V/s"),
            ("＋１３．５ N·m", "-23.8N·m", "+13.5N·m", "-23.8N·m"),
        ]
        initial = "\n".join(row(i, [a, b, "9 V"]) for i, (a, b, _, _) in enumerate(cases))
        for style in (lambda value: value, _prior_layout_key):
            with patch("core.cloze._layout_key", side_effect=style):
                exporter = AnkiExporter()
                exporter.add_cards(generate_batch([], self.types, text=initial)[0])
                exporter.export(str(self.path))
            for mode in ("change", "swap", "missing sign", "other precision", "other unit"):
                rows = []
                for i, (_, _, a, b) in enumerate(cases):
                    first, second = {
                        "change": (a, b), "swap": (b, a), "missing sign": (b[1:], a[1:]),
                        "other precision": (b.replace(".8", ".80"), a.replace(".5", ".50")),
                        "other unit": (b.replace("°", "°C").swapcase(), a.replace("°", "°C").swapcase()),
                    }[mode]
                    rows.append(row(i, [first, second, "12 V"]))
                updates = AnswerUpdates(cloze=True)
                cards, _ = generate_batch([], self.types, text="\n".join(rows), answer_updates=updates)
                ids = set(range(len(cases)))
                self.assertEqual(reuse_previous_ids(cards, self.previous, self.types, answer_updates=updates), ids)
                self.assertEqual(updates.reassigned_clozes, ids if mode == "swap" else set(), mode)

        self.assertFalse(list(mixed_decimal_forms(row(1, ["−１．１ °", "-1.1°", "2.1°"]))))
        self.assertFalse(list(mixed_decimal_forms(row(1, ["HX-10.5", "1.2V", "3.1°"]))))
        text = "、".join("{{c%d::-%d.5mmol/L}}" % (n, n) for n in range(1, 9))
        forms = dict(single_printed_forms(text))
        counts = [sum(1 for _, _, pairs in _reading_pairs(text, forms, extra) for _ in pairs) for extra in (False, True)]
        self.assertEqual(counts[1] - counts[0], 2048)
        self.assertFalse(list(mixed_decimal_forms(text + "、{{c9::-4.5mmol/L}}")))

    def test_signed_fullwidth_decimals_survive_both_generations_of_legacy_indexes(self):
        from core.cloze import _prior_layout_key, legacy_quantity_fronts

        def row(i, values):
            numbers = (2, 7, 8) if len(values) == 3 else range(1, len(values) + 1)
            return f"对照{i} " + "、".join("{{c%d::%s}}" % pair for pair in zip(numbers, values))

        cases = []
        for unit in ("°", "mmol/L", "mL/min", "mWb", "V/s", "N·m"):
            for sign, gap in (("−", " "), ("－", "")):
                cases.append((["＋１３．５" + gap + unit, sign + "２３．８" + gap + unit, "9 V"],
                              ["+13.5" + unit, "-23.8" + unit, "12 V"]))
        for size in (9, 12, 28):
            # 长题最后两个读数也必须核对，不能在试完前几空的排版差异后就漏掉它们。
            new = [("+" if i % 2 else "-") + str(i) + ".1mmol/L" for i in range(size)]
            wide = str.maketrans("0123456789.+-", "０１２３４５６７８９．＋−")
            old = [value.translate(wide).replace("mmol", " mmol") for value in new]
            cases.append((old, ["改答", *new[1:]]))
        self.assertLessEqual(len(list(legacy_quantity_fronts(row(1, new), lambda _: False, lambda _: False))), 60)
        original = "\n".join(row(i, old) for i, (old, _) in enumerate(cases))
        for style in (lambda value: value, _prior_layout_key):
            with patch("core.cloze._layout_key", side_effect=style):
                exporter = AnkiExporter()
                exporter.add_cards(generate_batch([], self.types, text=original)[0])
                exporter.export(str(self.path))
            for swap in (False, True):
                lines = []
                for i, (_, values) in enumerate(cases):
                    revised = values.copy()
                    if swap:
                        pos = 0 if len(values) == 3 else -2
                        revised[pos], revised[pos + 1] = revised[pos + 1], revised[pos]
                    lines.append(row(i, revised))
                updates = AnswerUpdates(cloze=True)
                cards, _ = generate_batch([], self.types, text="\n".join(lines), answer_updates=updates)
                expected = set(range(len(lines)))
                self.assertEqual(reuse_previous_ids(cards, self.previous, self.types, answer_updates=updates), expected)
                self.assertEqual(updates.reassigned_clozes, expected if swap else set())
                self.assertFalse(updates.unverified_clozes)
                self.assertEqual([card.front for card in cards], lines)

    def test_complete_degree_and_compound_readings_check_ordinals_across_unit_spacing(self):
        from core.cloze import moved_cloze_answers, single_printed_forms

        def line(i, values):
            return f"读数{i} " + "，".join("{{c%d::%s}}" % (n, v) for n, v in enumerate(values, 2))

        cases = [
            (["30 °", "60 °"], ["30°", "60°"]),
            (["−30.0 °", "45 °"], ["−30.0°", "45°"]),
            (["2 mmol/L", "8 mmol/L"], ["2mmol/L", "8mmol/L"]),
            (["2 mL/min", "8 mL/min"], ["2mL/min", "8mL/min"]),
            (["2 V/s", "8 V/s"], ["2V/s", "8V/s"]),
            (["5 mWb", "6 mWb"], ["5mWb", "6mWb"]),
            (["24 N·m", "16 N·m"], ["24N·m", "16N·m"]),
            (["12 N · m", "48 V / s"], ["12N·m", "48V/s"]),
            (["2 mmol /L", "8 mmol/ L"], ["2mmol/L", "8mmol/L"]),
            (["12N ·m", "48V/ s"], ["12N·m", "48V/s"]),
            (["30°", "60°", "甲"], ["30 °", "60 °", "乙"]),
            (["30 °", "60 °", "20 °", "20°"], ["30°", "60°", "20 °", "20°"]),
        ]
        for size in (9, 12, 28):
            keep = [f"Item{n}" for n in range(3, size)]
            cases.append((["30 °", "60 °", "甲", *keep], ["30°", "60°", "乙", *keep]))

        before = [line(i, old) for i, (old, _) in enumerate(cases)]
        for legacy in (True, False):
            def export():
                exporter = AnkiExporter()
                exporter.add_cards(generate_batch([], self.types, text="\n".join(before))[0])
                exporter.export(str(self.path))

            if legacy:
                # 早期卡包逐字区分读数中的空格。
                with patch("core.cloze._layout_key", side_effect=lambda word: word):
                    export()
            else:
                export()
            for swap in (True, False):
                revised = [line(i, [b, a, *tail] if swap else [a, b, *tail])
                           for i, (_, (a, b, *tail)) in enumerate(cases)]
                with self.subTest(legacy=legacy, swap=swap):
                    self.assertEqual([moved_cloze_answers(a, b) for a, b in zip(before, revised)],
                                     [swap] * len(cases))
                    updates = AnswerUpdates(cloze=True)
                    cards, _ = generate_batch([], self.types, text="\n".join(revised), answer_updates=updates)
                    all_items = set(range(len(cases)))
                    self.assertEqual(reuse_previous_ids(cards, self.previous, self.types, answer_updates=updates), all_items)
                    self.assertEqual(updates.reassigned_clozes, all_items if swap else set())
                    self.assertEqual([c.front for c in cards], revised)

        for first, second in (("30 °", "30°C"), ("30 °", "30°N"), ("30 °", "30°20′"), ("−30 °", "30°"),
                              ("30.0 °", "30°"), ("30 O", "30°"), ("2 mL/min", "2ml/min"),
                              ("24 N·m", "24Nm"), ("2 V/s", "2V"), ("5 mWb", "5MWb"), ("HX-30 °", "HX-30°")):
            self.assertFalse(moved_cloze_answers(line(0, [first, "旧"]), line(0, ["新", second])), first)
        self.assertFalse(list(single_printed_forms(line(0, ["30 °", "30°"]))))
        self.assertFalse(moved_cloze_answers(line(0, ["30 °", "60 °"]), line(0, ["30°", "65°"])))

    def test_cloze_spacing_in_copied_answers_does_not_hide_a_number_swap(self):
        from core.cloze import moved_cloze_answers

        repeated = "{{c2::北京}} 和 {{c3::北\u200b京}}，"
        places = repeated + "{{c5::New York}} 和 {{c8::São Paulo}}"
        # 连编号一起移动可在编辑器保存。空位顺序已变，不属于按原题面自动匹配的用例。
        self.assertFalse(moved_cloze_answers(places, repeated + "{{c8::São\u202fPaulo}} 和 {{c5::New York}}"))
        for old, new, blocked in (
                (places, repeated + "{{c5::São\u202fPaulo}} 和 {{c8::New  York}}", True),
                (repeated + "{{c5::Ber\u2060lin}} 和 {{c8::Pa\u00adris}}",
                 repeated + "{{c5::Paris}} 和 {{c8::Berlin}}", True),
                (places, repeated + "{{c5::New  York}} 和 {{c8::São\u202fPaulo}}", False),
                (places, repeated + "{{c5::New  York}} 和 {{c8::Berlin}}", False),
                ("{{c2::亚洲}} 和 {{c5::台北}}", "{{c2::台\u200b北}} 和 {{c5::亚\u00ad洲}}", True),
                ("{{c2::47\u202fkΩ}} 和 {{c5::4.7\xa0kΩ}}", "{{c2::4.7 kΩ}} 和 {{c5::47  kΩ}}", True),
                ("{{c2::São Paulo}} 和 {{c5::New York}}", "{{c2::New York}} 和 {{c5::Sã\u2060o Paulo}}", True),
                ("{{c2::甲}} 和 {{c5::甲\u200b}}", "{{c2::甲\u200b}} 和 {{c5::甲}}", True),
                ("{{c2::亚洲}} 和 {{c5::台北}}", "{{c2::亚\u200b洲}} 和 {{c5::高雄}}", False),
                ("{{c2::1 mW}} 和 {{c5::3 m²}}", "{{c2::3 m2}} 和 {{c5::1 MW}}", False),
                ("{{c2::👩‍🔬}} 和 {{c5::👨‍🔬}}", "{{c2::👨🔬}} 和 {{c5::👩🔬}}", False)):
            with self.subTest(old=old, new=new):
                self.assertEqual(moved_cloze_answers(old, new), blocked)
                exporter = AnkiExporter()
                exporter.add_cards(generate_batch([], self.types, text="两项 " + old + " 答：旧注")[0])
                exporter.export(str(self.path))
                updates = AnswerUpdates(cloze=True)
                cards, _ = generate_batch([], self.types, text="两项 " + new + " 答：新注", answer_updates=updates)
                self.assertEqual(reuse_previous_ids(cards, self.previous, self.types, answer_updates=updates), {0})
                self.assertEqual(updates.reassigned_clozes, {0} if blocked else set())

    def test_replacing_one_of_two_layout_spellings_keeps_the_other_label_and_checks_other_swaps(self):
        from core.cloze import moved_cloze_answers

        def line(first, second, left="São Paulo", right="Long Beach"):
            return "甲 {{c2::%s}} 乙 {{c3::%s}} 丙 {{c5::%s}} 丁 {{c8::%s}}" % (first, second, left, right)

        for a, b in (("New York", "New  York"), ("New York", "New\xa0York"),
                     ("台北", "台\u200b北"), ("12 mV", "12  mV")):
            old = line(a, b)
            exporter = AnkiExporter()
            exporter.add_cards(generate_batch([], self.types, text=old)[0])
            exporter.export(str(self.path))
            for new, blocked in ((line("改答", b), False), (line(a, "改答"), False),
                                 (line("改答", b, "São\u202fPaulo", "Long  Beach"), False),
                                 (line("改答", b, "Long  Beach", "São\u202fPaulo"), True),
                                 (line(b, a), True), (line(b, "改答"), True)):
                with self.subTest(old=old, new=new):
                    self.assertEqual(moved_cloze_answers(old, new), blocked)
                    updates = AnswerUpdates(cloze=True)
                    cards, _ = generate_batch([], self.types, text=new, answer_updates=updates)
                    self.assertEqual(reuse_previous_ids(cards, self.previous, self.types, answer_updates=updates), {0})
                    self.assertEqual(updates.reassigned_clozes, {0} if blocked else set())

    def test_original_groups_protect_long_questions_and_multiple_splits_without_inferring_an_answer(self):
        from core.batch import load_previous_index, reuse_package_ids

        paper = self.path.with_suffix(".txt")
        partial = self.path.with_name("只补第一组.txt")

        def line(values):
            return "词语" + "、".join("___" for _ in values) + "。答案：" + "、".join(values)

        for count in (4, 17, 40):
            words = ["甲" + str(i) for i in range(count)]
            words[0] = words[1]
            words[2] = words[3]
            first = line(words)
            other = line(["乙" + str(i) for i in range(count)])
            changed = first.replace("甲1、", "改甲、", 1).replace("甲3", "改乙", 1)
            paper.write_text(first + "\n" + other, encoding="utf8")
            partial.write_text(first, encoding="utf8")
            exporter = AnkiExporter()
            exporter.add_cards(generate_batch([], self.types, text=paper.read_text(encoding="utf8"))[0])
            exporter.export(str(self.path))
            for path, proof in ((paper, None), (self.path, paper), (self.path, partial)):
                with self.subTest(size=count, path=path.suffix, proof=proof):
                    index = load_previous_index([(path, path.name)], self.types, False)
                    updates = AnswerUpdates(cloze=True)
                    if proof:
                        updates.verify_originals(index, [(proof, proof.name)])
                    for text, conflict, present in ((changed, True, False), (other, False, True),
                                                    (first, False, True), (changed.replace("词语", "外语"), False, False)):
                        notes, _ = generate_batch([], self.types, text=text, answer_updates=updates)
                        matched = reuse_package_ids(notes, index, False, updates)
                        self.assertEqual(matched, {0} if present else set())
                        self.assertFalse(updates.revised)
                        self.assertEqual(notes[0].blank_conflict, conflict)

    def test_reused_blank_variants_never_share_answers_or_previous_matches(self):
        from core.package_index import NoteIndex, _blank_groupings, _blank_variants, cloze_prompt

        def text(prefix, labels, value):
            return prefix + "、".join("{{c" + label + "::" + value + "}}" for label in labels)

        _blank_variants.cache_clear()
        self.addCleanup(_blank_variants.cache_clear)
        for size in (2, 5, 6, 12, 32):
            for numbers in (tuple(str(i + 1) for i in range(size)), ("1",) * size,
                            tuple(str(1 + i % 3) for i in range(size))):
                rows = _blank_variants(numbers)
                self.assertEqual([tuple(n for n, _ in row) for row in rows],
                                 [tuple(group) for group in _blank_groupings(list(numbers))])
                self.assertTrue(all(not hint for row in rows for _, hint in row))
        self.assertEqual(_blank_variants(("1",) * 33), ())
        self.assertLessEqual(_blank_variants.cache_info().currsize, 4)

        labels = tuple(str(i + 1) for i in range(32))
        old = cloze_prompt(text("甲", labels[:-1] + ("1",), "旧"))
        other = cloze_prompt(text("乙", labels[:-1] + ("2",), "旧"))
        first, second = NoteIndex(False), NoteIndex(False)
        first.by_cloze[old] = "甲"
        second.by_cloze[other] = "乙"
        hits = _blank_variants.cache_info().hits
        for index, prefix, expected in ((first, "甲", [old]), (second, "甲", []),
                                        (second, "乙", [other]), (first, "乙", [])):
            self.assertEqual(list(index.regrouped_prompts(text(prefix, labels, "新"))), expected)
        self.assertGreaterEqual(_blank_variants.cache_info().hits - hits, 3)

    def test_reviewed_blank_group_ignores_a_different_hint_or_fixed_text_and_resets_between_files(self):
        from core.package_index import NoteIndex, cloze_prompt, index_entry

        old = ["甲{{c8::红}}乙{{c8::红}}", "甲{{c2::绿::颜色}}乙{{c2::绿}}", "甲乙{{c1::白}}{{c1::白}}"]
        notes, _ = generate_batch([], self.types, text="\n".join(old))
        self.assertEqual(len(notes), len(old))
        index = NoteIndex(False)
        for i, note in enumerate(notes):
            index.add(*index_entry(note, str(i)), original=note)
        front = "甲{{c1::蓝}}乙{{c2::红}}"
        index.review_cloze_layouts(notes)
        self.assertEqual(list(index.regrouped_prompts(front)), [cloze_prompt(old[0])])
        index.review_cloze_layouts(notes[1:])
        # 部分原稿重算时，短题仍会用其余笔记的分组摘要。显式非顺序编号不能由下划线猜出。
        self.assertFalse(any(index.regrouped_prompts(front)))

    def test_new_layout_collision_does_not_confirm_an_unproven_blank_number(self):
        old = "甲 {{c2::New  York}} 乙 {{c3::Chicago}} 丙 {{c5::São Paulo}}"
        new = "甲 {{c2::New York}} 乙 {{c3::New  York}} 丙 {{c5::São Paulo}}"
        exporter = AnkiExporter()
        exporter.add_cards(generate_batch([], self.types, text=old)[0])
        exporter.export(str(self.path))
        updates = AnswerUpdates(cloze=True)
        cards, _ = generate_batch([], self.types, text=new, answer_updates=updates)
        self.assertEqual(reuse_previous_ids(cards, self.previous, self.types, answer_updates=updates), {0})
        self.assertEqual(updates.unverified_clozes, {0})

    def test_reading_swaps_survive_format_changes_and_legacy_assignment_digests(self):
        from core.cloze import moved_cloze_answers
        from core.package_index import cloze_assignment

        def line(a, b):
            return "读数 {{c2::" + a + "::甲}} 和 {{c5::" + b + "::乙}}"

        for initial, revised in (
                (("12 mV", "24 mV"), ("24mV", "12mV")),
                (("12mV", "24mV"), ("２４ ㎷", "１２ ㎷")),
                (("−18 ℃", "−12 ℃"), ("-12°C", "-18°C")),
                (("5.0 × 10⁻³ mV", "6.0 × 10⁻³ mV"), ("6.0x10^-3mV", "5.0x10^-3mV")),
                (("1.6 × 10⁻¹⁹ C", "3.2 × 10⁻¹⁹ C"), ("3.2x10^-19C", "1.6x10^-19C")),
                (("10 nC", "20 nC"), ("20nC", "10nC")),
                (("10 μC", "20 µC"), ("20μC", "10µC")),
                (("10 C", "20 C"), ("20C", "10C")),
                (("3 000 m", "4 000 m"), ("4000m", "3000m")),
                (("1/3 kg", "2/3 kg"), ("2 ／ 3㎏", "1 ／ 3㎏"))):
            old = line(*initial)
            exporter = AnkiExporter()
            exporter.add_cards(generate_batch([], self.types, text=old + " 答：旧注")[0])
            exporter.export(str(self.path))
            with ZipFile(self.path) as package:
                index = json.loads(package.read(INDEX_FILE))
            guid, = index["cloze_assignments"]
            self.assertNotIn(initial[0], json.dumps(index, ensure_ascii=False))
            for legacy in (False, True):
                if legacy:
                    index["cloze_assignments"][guid] = cloze_assignment(old, guid)
                    with ZipFile(self.path, "w") as package:
                        package.writestr(INDEX_FILE, json.dumps(index))
                        package.writestr("collection.anki2", b"unused")
                for pair, blocked in ((revised, True), (revised[::-1], False), (("另一个值", revised[0]), False)):
                    with self.subTest(old=old, pair=pair, legacy=legacy):
                        new = line(*pair)
                        self.assertEqual(moved_cloze_answers(old, new), blocked)
                        updates = AnswerUpdates(cloze=True)
                        cards, _ = generate_batch([], self.types, text=new + " 答：新注", answer_updates=updates)
                        self.assertEqual(reuse_previous_ids(cards, self.previous, self.types, answer_updates=updates), {0})
                        self.assertEqual(updates.reassigned_clozes, {0} if blocked else set())

    def test_reading_assignment_checks_do_not_conflate_distinct_units_or_repeated_values(self):
        from core.cloze import moved_cloze_answers

        for old, revised, blocked in (
                ("{{c2::1 mW}} {{c5::2 m²}}", "{{c2::2m2}} {{c5::1MW}}", False),
                ("{{c2::12 mV}} {{c5::12mV}}", "{{c2::12 mV}} {{c5::14mV}}", False),
                ("{{c2::12 mV}} {{c5::12mV}}", "{{c2::14 mV}} {{c5::12mV}}", False),
                ("{{c2::−18 ℃}} {{c5::6 °C}}", "{{c2::6°F}} {{c5::18℃}}", False),
                ("{{c2::12 mV}} {{c5::24 mV}} {{c8::A}}", "{{c2::24mV}} {{c5::12mV}} {{c8::B}}", True)):
            with self.subTest(old=old, revised=revised):
                self.assertEqual(moved_cloze_answers(old, revised), blocked)
                exporter = AnkiExporter()
                exporter.add_cards(generate_batch([], self.types, text="读数 " + old)[0])
                exporter.export(str(self.path))
                updates = AnswerUpdates(cloze=True)
                cards, _ = generate_batch([], self.types, text="读数 " + revised, answer_updates=updates)
                self.assertEqual(reuse_previous_ids(cards, self.previous, self.types, answer_updates=updates), {0})
                self.assertEqual(updates.reassigned_clozes, {0} if blocked else set())

    def test_ambiguous_reading_formats_do_not_disable_other_assignment_checks(self):
        from core.cloze import cloze_answer_groups, cloze_reading_front, moved_cloze_answers
        from core.package_index import cloze_assignment, cloze_pairs, cloze_subsets

        def line(a, b, repeated="12mV"):
            return ("甲 {{c2::12 mV}}，乙 {{c3::" + repeated + "}}，丙 {{c5::" + a +
                    "::左}}，丁 {{c8::" + b + "::右}}。")

        old = line("24 mV", "36 mV")
        groups = cloze_answer_groups(cloze_reading_front(old), literal=True)
        self.assertEqual((groups["12 mV"], groups["12mV"]), ({"2"}, {"3"}))
        exporter = AnkiExporter()
        exporter.add_cards(generate_batch([], self.types, text=old)[0])
        exporter.export(str(self.path))
        with ZipFile(self.path) as package:
            index = json.loads(package.read(INDEX_FILE))
        guid, = index["cloze_assignments"]
        for legacy in (False, True):
            if legacy:
                # 旧包只存了逐字摘要。连同甲乙原样核对整组写法，不猜甲乙的编号。
                index["cloze_assignments"][guid] = cloze_assignment(old, guid)
                index["cloze_subsets"][guid] = cloze_subsets(old, guid)
                index["cloze_pairs"][guid] = cloze_pairs(old, guid)
                with ZipFile(self.path, "w") as package:
                    package.writestr(INDEX_FILE, json.dumps(index))
                    package.writestr("collection.anki2", b"unused")
            for new, blocked in ((line("36mV", "24mV"), True), (line("２４㎷", "３６㎷"), False),
                                 (line("36mV", "24mV", "12 mV"), True),
                                 (line("36mV", "24mV").replace("12 mV", "12mV"), True),
                                 (line("36mV", "24mV", "16mV"), True),
                                 (line("24mV", "36mV", "16mV"), False),
                                 (line("24mV", "38mV"), False), (line("24mV", "36mV", "12 mV"), False)):
                with self.subTest(new=new, legacy=legacy):
                    self.assertEqual(moved_cloze_answers(old, new), blocked)
                    updates = AnswerUpdates(cloze=True)
                    cards, _ = generate_batch([], self.types, text=new, answer_updates=updates)
                    self.assertEqual(reuse_previous_ids(cards, self.previous, self.types, answer_updates=updates), {0})
                    self.assertEqual(updates.reassigned_clozes, {0} if blocked else set())

    def test_removing_one_of_two_old_spellings_does_not_move_the_other_answer(self):
        def line(a, b, c):
            return "一 {{c2::" + a + "}} 二 {{c5::" + b + "}} 三 {{c8::" + c + "}}"

        for left, right, other in (("12 μH", "12μH", "24μH"), ("12 mV ±5%", "12mV±5%", "24mV±5%"),
                                   ("10 nC", "10nC", "20nC")):
            current = line(left, right, "3 mV")
            exporter = AnkiExporter()
            exporter.add_cards(generate_batch([], self.types, text=current)[0])
            exporter.export(str(self.path))
            for new, blocked in ((line(left, other, "3mV"), False), (line(other, right, "3mV"), False),
                                 (line(left, "3 mV", "3 mV"), False), (line(right, left, "3mV"), True),
                                 (line("3mV", right, left), True)):
                with self.subTest(new=new):
                    updates = AnswerUpdates(cloze=True)
                    cards, _ = generate_batch([], self.types, text=new, answer_updates=updates)
                    self.assertEqual(reuse_previous_ids(cards, self.previous, self.types, answer_updates=updates), {0})
                    self.assertEqual(updates.reassigned_clozes, {0} if blocked else set())

    def test_compound_power_and_tolerance_check_swaps_after_a_separate_revision(self):
        from core.cloze import moved_cloze_answers

        def line(i, left, right, tag):
            return f"示例{i} " + "甲{{c2::%s}}，乙{{c5::%s}}，丙{{c8::%s}}" % (left, right, tag)

        cases = []
        for unit in ("V/s", "°", "mmol/L", "N·m", "mWb", "mL/min"):
            for first, second in (("−5.0 × 10⁻³ ", "+3.1 × 10⁻³ "), ("−5.0 ", "+3.1 ")):
                for tail in (" ±5%", " ±0.1 " + unit, ""):
                    left, right = first + unit + tail, second + unit + tail
                    compact = tuple(v.replace(" ", "").replace("−", "-").replace("×10⁻³", "x10^-3")
                                    for v in (left, right))
                    cases.extend([((left, right), compact), (compact, (left, right))])
            cases.append((("５．０ " + unit, "３．１ " + unit), ("5.0" + unit, "3.1" + unit)))

        first = [line(i, *a, "旧") for i, (a, _) in enumerate(cases)]
        cards, _ = generate_batch([], self.types, text="\n".join(first))
        for legacy in (True, False):
            exporter = AnkiExporter()
            exporter.add_cards(cards)
            if legacy:
                with patch("core.anki_exporter.cloze_reading_front", side_effect=lambda t: t), \
                        patch("core.cloze._layout_key", side_effect=lambda t: t):
                    exporter.export(str(self.path))
            else:
                exporter.export(str(self.path))
            for swap in (False, True):
                other = [line(i, *(pair[::-1] if swap else pair), "新") for i, (_, pair) in enumerate(cases)]
                for old, new in zip(first, other):
                    self.assertEqual(moved_cloze_answers(old, new), swap, old)
                updates = AnswerUpdates(cloze=True)
                revised, _ = generate_batch([], self.types, text="\n".join(other), answer_updates=updates)
                matched = reuse_previous_ids(revised, self.previous, self.types, answer_updates=updates)
                self.assertEqual(len(matched), len(cases))
                self.assertEqual(updates.reassigned_clozes, matched if swap else set(), (legacy, swap))
                self.assertEqual([c.front for c in revised], other)

        # 只差正负号、幂次、精度、容差、单位大小写或缺失单位都不是同一个答案。
        for value in ("5.0x10^3V/s±5%", "5.0x10^-3V/S±5%", "-5.0x10^-3V/s±5%", "5x10^-3V/s±5%",
                      "5.0x1003V/s±5%", "5.0x10^-3V/s±6%", "5.0x10^-3V/s±5", "5.0x10^-3V±5%"):
            self.assertFalse(moved_cloze_answers(line(1, "5.0 × 10⁻³ V/s ±5%", "左", "旧"),
                                                 line(1, "右", value, "新")), value)

    def test_tolerance_swaps_compare_both_readings_and_keep_ambiguous_or_invalid_values_distinct(self):
        from core.cloze import cloze_reading_front, moved_cloze_answers, single_reading_forms

        def line(a, b):
            return "甲 {{c2::" + a + "::左}}，乙 {{c5::" + b + "::右}}"

        for before, after in (
                (("12 mV ±5%", "12 mV ±10%"), ("12mV±5%", "12mV±10%")),
                (("−1.28 V ± 0.01 V", "−2.56 V ±0.02 V"), ("-1.28V±0.01V", "-2.56V±0.02V")),
                (("10 µF ±5 %", "47 μF ±5%"), ("10μF±5%", "47μF±5%")),
                (("5.0 × 10⁻³ V/m ±5%", "12 mV"), ("5.0x10^-3V/m±5%", "12mV"))):
            old = line(*before)
            with self.subTest(old=old):
                self.assertTrue(moved_cloze_answers(old, line(*after[::-1])))
                self.assertFalse(moved_cloze_answers(old, line(*after)))
                self.assertFalse(moved_cloze_answers(old, line(after[0], "新值")))

        for a, b in (("12 mV ±5%", "12mV±5%"), ("12 mV ±5", "12 ± -5%"),
                     ("12 mV ±O.5 V", "12 ± 5% ± 1%")):
            self.assertEqual(cloze_reading_front(line(a, b)), line(a, b))
        self.assertFalse(moved_cloze_answers(line("12 mV ±5%", "24 mV ±1%"),
                                             line("24mV±5%", "12MV±5%")))
        long = " ".join("{{c%d::−%d µF ± 5 %%}}" % (i, i) for i in range(1, 29))
        forms = dict(single_reading_forms(long))
        self.assertEqual(len(forms), 28)
        self.assertTrue(all(1 <= len(values) <= 8 for values in forms.values()))
        self.assertEqual(list(single_reading_forms(long + " {{c29::29 µF ±5%}}")), [])

    def test_mixed_legacy_reading_styles_require_a_proven_exchange(self):
        from core.package_index import cloze_assignment

        def line(a, b):
            return "对照 {{c2::" + a + "}} 和 {{c5::" + b + "}}"

        old = line("−18 ℃", "24mV")
        exporter = AnkiExporter()
        exporter.add_cards(generate_batch([], self.types, text=old)[0])
        exporter.export(str(self.path))
        with ZipFile(self.path) as archive:
            data = json.loads(archive.read(INDEX_FILE))
        guid, = data["cloze_assignments"]
        data["cloze_assignments"][guid] = cloze_assignment(old, guid)
        with ZipFile(self.path, "w") as archive:
            archive.writestr(INDEX_FILE, json.dumps(data))
            archive.writestr("collection.anki2", b"unused")
        for a, b, blocked in (("24 mV", "-18°C", True), ("-18°C", "24 mV", False),
                              ("-18°C", "25mV", False), ("24 MV", "-19°C", False),
                              ("24 mV", "18°C", False)):
            with self.subTest(a=a, b=b):
                updates = AnswerUpdates(cloze=True)
                cards, _ = generate_batch([], self.types, text=line(a, b), answer_updates=updates)
                self.assertEqual(reuse_previous_ids(cards, self.previous, self.types, answer_updates=updates), {0})
                self.assertEqual(updates.reassigned_clozes, {0} if blocked else set())

    def test_legacy_reading_pair_check_skips_reused_values_numbers_and_large_notes(self):
        from core.package_index import cloze_assignment, compare_legacy_readings

        old = "甲 {{c2::−18 ℃}}，乙 {{c5::24mV}}"
        swapped = "甲 {{c2::24 mV}}，乙 {{c5::-18°C}}"
        group, labels = cloze_assignment(old, "g")
        checks = {group: labels}
        self.assertTrue(compare_legacy_readings(swapped, "g", checks))
        for suffix in ("，再写 {{c7::24mV}}", "，再写 {{c2::另一项}}", "长" * 4096,
                       "".join(" {{c%d::%d mV}}" % (n, n) for n in range(10, 17))):
            self.assertIsNone(compare_legacy_readings(swapped + suffix, "g", checks))
        self.assertIsNone(compare_legacy_readings(swapped, "g", {group: "unknown"}))
        self.assertIsNone(compare_legacy_readings(swapped, "different", checks))

    def test_legacy_mixed_units_distinguish_formatting_cycles_and_unproven_changes(self):
        from core.package_index import cloze_assignment, cloze_pairs

        def line(values):
            return "读数 " + "、".join("{{c%d::%s}}" % pair for pair in zip((2, 5, 8, 9), values))

        old = line(("−18 ℃", "24mV", "3 000 m", "12V/m"))
        exporter = AnkiExporter()
        exporter.add_cards(generate_batch([], self.types, text=old)[0])
        exporter.export(str(self.path))
        with ZipFile(self.path) as archive:
            data = json.loads(archive.read(INDEX_FILE))
        guid, = data["cloze_assignments"]
        data["cloze_assignments"][guid] = cloze_assignment(old, guid)
        data["cloze_pairs"][guid] = cloze_pairs(old, guid)
        data.pop("cloze_subsets", None)
        with ZipFile(self.path, "w") as archive:
            archive.writestr(INDEX_FILE, json.dumps(data))
            archive.writestr("collection.anki2", b"unused")
        a, b, c, d = "-18°C", "２４㎷", "3000m", "12 V / m"
        for values, blocked, unknown in (((a, b, c, d), False, False), ((b, c, a, d), True, False),
                                         ((d, c, a, b), True, False), ((b, c, a, "13 V/m"), True, False),
                                         ((a, b, c, "13 V/m"), False, True),
                                         ((b, c, "500 m", "13 V/m"), False, True)):
            with self.subTest(values=values):
                updates = AnswerUpdates(cloze=True)
                cards, _ = generate_batch([], self.types, text=line(values), answer_updates=updates)
                self.assertEqual(reuse_previous_ids(cards, self.previous, self.types, answer_updates=updates), {0})
                self.assertEqual(updates.reassigned_clozes, {0} if blocked else set())
                self.assertEqual(updates.unverified_clozes, {0} if unknown else set())

    def test_legacy_neighbor_checks_guard_long_reading_swaps_and_cycles_after_reformatting(self):
        from core.package_index import cloze_assignment, cloze_neighbors

        def line(words):
            return "读数 " + "、".join("{{c%d::%s}}" % pair for pair in enumerate(words, 1))

        for size in (9, 12, 28):
            old = line([str(11 + i) + ("mV" if i % 2 else " mV") for i in range(size)])
            exporter = AnkiExporter()
            exporter.add_cards(generate_batch([], self.types, text=old)[0])
            exporter.export(str(self.path))
            with ZipFile(self.path) as archive:
                data = json.loads(archive.read(INDEX_FILE))
            guid, = data["cloze_assignments"]
            # 旧索引能核对按原写法排序的相邻读数，但没有统一单位空格。
            data["cloze_assignments"][guid] = cloze_assignment(old, guid)
            data["cloze_pairs"][guid] = cloze_neighbors(old, guid)
            self.assertEqual(len(data["cloze_pairs"][guid]), size)
            with ZipFile(self.path, "w") as package:
                package.writestr(INDEX_FILE, json.dumps(data))
                package.writestr("collection.anki2", b"unused")
            values = [f"{i + 11}mV" for i in range(size)]
            for prefix, blocked, unknown in (
                    (["１１㎷", "１２ ｍＶ"], False, False),
                    (["11mV", "12mV", "98mV"], False, True),
                    (["12MV", "11MV"], False, True),
                    (["−12mV", "−11mV"], False, True),
                    (["12mV", "11mV", "98mV"], True, False),
                    (["13mV", "12mV", "15mV", "14mV", "11mV"], True, False),
                    (values[1:] + values[:1], True, False)):
                with self.subTest(size=size, prefix=prefix):
                    updates = AnswerUpdates(cloze=True)
                    new = line(prefix + values[len(prefix):])
                    cards, _ = generate_batch([], self.types, text=new, answer_updates=updates)
                    self.assertEqual(reuse_previous_ids(cards, self.previous, self.types, answer_updates=updates), {0})
                    self.assertEqual(updates.reassigned_clozes, {0} if blocked else set())
                    self.assertEqual(updates.unverified_clozes, {0} if unknown else set())

    def test_shuffled_long_readings_follow_verified_neighbors_with_a_bounded_number_of_checks(self):
        from core import package_index

        old = " ".join("{{c%d::%d%s}}" % (i + 1, i + 11, "mV" if i % 2 else " mV") for i in range(28))
        neighbors = package_index.cloze_neighbors(old, "g")
        # 每隔三个读数取一个，先验证单纯打乱顺序，再将编号整体错开一位。
        order = [i * 3 % 28 for i in range(28)]
        for offset in (0, 1):
            front = " ".join("{{c%d::%dmV}}" % ((i + offset) % 28 + 1, i + 11) for i in order)
            with patch.object(package_index, "_assignment_labels", wraps=package_index._assignment_labels) as labels:
                self.assertIs(package_index.compare_legacy_readings(front, "g", {}, neighbors=neighbors),
                              bool(offset))
                self.assertLessEqual(labels.call_count, 2048 + 2 * len(neighbors))

    def test_long_reading_comparison_leaves_ambiguous_or_incomplete_neighbors_for_review(self):
        from core.package_index import cloze_neighbors, compare_legacy_readings

        old = " ".join("{{c%d::%d mV}}" % (i, i) for i in range(1, 10))
        pairs = cloze_neighbors(old, "g")
        changed = old.replace(" mV", "mV").replace("::1mV", "::2mV").replace("c2::2mV", "c2::1mV")

        def compare(front, prior):
            return compare_legacy_readings(front, "g", {}, neighbors=prior)

        self.assertTrue(compare(changed, pairs))
        self.assertIsNone(compare(changed, dict(list(pairs.items())[1:])))
        for new in (changed.replace("c3::", "c2::"), changed.replace("::4mV", "::3 mV"),
                    changed.replace("::4mV", "::未知"), "长" * 4096 + changed):
            self.assertIsNone(compare(new, pairs))

    def test_older_card_with_unusual_spacing_keeps_its_literal_assignment_check(self):
        from core.package_index import cloze_assignment, cloze_pairs, cloze_subsets

        old = "四季 {{c2::春\u200b天}}、{{c5::夏 天}}、{{c8::秋天}}、{{c9::冬天}}"
        exporter = AnkiExporter()
        exporter.add_cards(generate_batch([], self.types, text=old)[0])
        exporter.export(str(self.path))
        with ZipFile(self.path) as package:
            data = json.loads(package.read(INDEX_FILE))
        guid, = data["cloze_assignments"]
        for key, fn in (("cloze_assignments", cloze_assignment), ("cloze_subsets", cloze_subsets),
                        ("cloze_pairs", cloze_pairs)):
            data[key][guid] = fn(old, guid, literal=True)
        with ZipFile(self.path, "w") as package:
            package.writestr(INDEX_FILE, json.dumps(data))
            package.writestr("collection.anki2", b"unused")
        for suffix in ("秋天}}、{{c9::冬天}}", "秋季}}、{{c9::冬季}}"):
            swapped = "四季 {{c2::夏 天}}、{{c5::春\u200b天}}、{{c8::" + suffix
            updates = AnswerUpdates(cloze=True)
            cards, _ = generate_batch([], self.types, text=swapped + " 答：新注", answer_updates=updates)
            self.assertEqual(reuse_previous_ids(cards, self.previous, self.types, answer_updates=updates), {0})
            self.assertEqual(updates.reassigned_clozes, {0})

    def test_missing_or_invalid_cloze_keys_cannot_match_a_new_answer_by_guessing(self):
        with ZipFile(self.path) as archive:
            data = json.loads(archive.read(INDEX_FILE))
        keys = data.pop("cloze_prompts")
        guid, = keys
        self.assertNotIn("春", str(keys))
        for invalid in ([], {guid: True}, {guid: "x"}, {data["notes"][0][0]: keys[guid]}):
            with ZipFile(self.path, "w") as archive:
                archive.writestr(INDEX_FILE, json.dumps(dict(data, cloze_prompts=invalid)))
                archive.writestr("collection.anki2", b"unused")
            with self.assertRaisesRegex(ValueError, "旧卡包"):
                PackageIndex(self.path)
        with ZipFile(self.path, "w") as archive:
            archive.writestr(INDEX_FILE, json.dumps(data))
            archive.writestr("collection.anki2", b"unused")
        old, _ = generate_batch([], self.types, text=self.text)
        self.assertEqual(reuse_previous_ids(old, self.previous, self.types), set(range(5)))
        new, _ = generate_batch([], self.types, text=self.text.replace("春", "夏"))
        with self.assertRaisesRegex(BatchReadError, "缺少填空题干摘要"):
            reuse_previous_ids(new, self.previous, self.types, answer_updates=AnswerUpdates(cloze=True))
        self.assertEqual(reuse_previous_ids(new, self.previous, self.types, answer_updates=AnswerUpdates()),
                         set(range(4)))

    def test_answer_updates_stay_opt_in_and_count_all_candidates_before_limit(self):
        text = "第二章 复习\n问：独立？答：修正\n问：相同？答：新答\n问：另一题？答：新答\n问：另一题？答：别解"
        for updates in (None, AnswerUpdates()):
            notes, _ = generate_batch([], self.types, text=text, limit=3, answer_updates=updates)
            matched = reuse_previous_ids(notes, self.previous, self.types, answer_updates=updates)
            if updates:
                self.assertEqual(matched, {0})
                self.assertEqual(updates.ambiguous, {1, 2})
                self.assertEqual(updates.revised, {0: None})
                self.assertEqual(notes[0].anki_identity, self.ids["独立？", "旧答"])
            else:
                self.assertEqual(matched, set())
            for i, note in enumerate(notes):
                if i not in matched:
                    self.assertNotIn(note.anki_identity, self.ids.values())

    def test_final_exact_matches_win_over_swapped_answer_updates_even_after_exclusion(self):
        index = PackageIndex(self.path)
        text = "问：独立？答：原值\n问：另一题？答：旧答"
        swapped = {"0": {"front": "另一题？", "back": "原值"}, "1": {"front": "独立？", "back": "旧答"}}
        for edits, kept in [(swapped, [0, 1]), ({**swapped, "0": None}, [1])]:
            updates = AnswerUpdates()
            cards, _ = generate_batch([], self.types, text=text, answer_updates=updates)
            matched = reuse_previous_ids(cards, self.previous, self.types, answer_updates=updates)
            self.assertEqual(updates.revised, {0: None, 1: None})
            edited = apply_edits(cards, edits)
            match_package_edits(edited, kept, matched, index, updates)
            self.assertEqual(matched, set(kept))
            for i, card in zip(kept, edited):
                self.assertEqual(card.anki_identity, self.ids[card.note_key])
                self.assertNotIn(i, updates.revised)
                self.assertNotIn(i, updates.ambiguous)

    def test_reconsider_inferred_updates_after_renaming_questions_without_reusing_other_notes(self):
        index = PackageIndex(self.path)
        one = self.ids["独立？", "旧答"]
        two = self.ids["另一题？", "原值"]
        for initial, final, expected, ambiguous, limit in [
                (["独立", "另一题"], ["另一题", "独立"], [two, one], set(), 0),
                (["新题"], ["另一题"], [two], set(), 0),
                (["独立"], ["新题"], [None], set(), 0),
                (["独立", "独立"], ["独立", "另一题"], [one, two], set(), 0),
                (["独立", "新题"], ["独立", "独立"], [None, None], {0, 1}, 0),
                (["独立", "另一题"], ["另一题", None], [None], {0}, 0),
                (["独立", "另一题"], ["另一题"], [None], {0}, 1)]:
            with self.subTest(initial=initial, final=final):
                text = "\n".join(f"问：{q}？答：新值{i}" for i, q in enumerate(initial))
                updates = AnswerUpdates()
                cards, _ = generate_batch([], self.types, text=text, answer_updates=updates, limit=limit)
                matched = reuse_previous_ids(cards, self.previous, self.types, answer_updates=updates)
                edits = {str(i): {"front": q + "？", "back": f"新值{i}"} if q else None
                         for i, q in enumerate(final)}
                edited = apply_edits(cards, edits)
                changed = match_package_edits(edited, range(len(edited)), matched, index, updates)
                self.assertEqual(changed, {i for i, identity in enumerate(expected) if identity})
                self.assertEqual(matched, changed)
                self.assertEqual(set(updates.revised), changed)
                self.assertEqual(updates.ambiguous, ambiguous)
                for card, identity in zip(edited, expected):
                    if identity:
                        self.assertEqual(card.anki_identity, identity)
                    else:
                        self.assertNotIn(card.anki_identity[1], index.guids)

    def test_displaced_exact_or_answer_match_gets_a_separate_unreserved_id(self):
        index = PackageIndex(self.path)
        edits = {"0": {"front": "独立？", "back": "旧答"}, "1": {"front": "独立？", "back": "修订"}}
        for answer in ["旧答", "修订"]:
            text = f"问：改名前？答：旧答\n问：独立？答：{answer}\n问：新题？答：保留"
            updates = AnswerUpdates()
            cards, _ = generate_batch([], self.types, text=text, answer_updates=updates)
            matched = reuse_previous_ids(cards, self.previous, self.types, answer_updates=updates)
            self.assertEqual(matched, {1})
            edited = apply_edits(cards, edits)
            match_package_edits(edited, range(3), matched, index, updates)
            self.assertEqual(matched, {0})
            self.assertEqual(edited[0].anki_identity, self.ids["独立？", "旧答"])
            self.assertNotIn(edited[1].anki_identity[1], index.guids)
            self.assertEqual(edited[2].anki_identity, cards[2].anki_identity)
            self.assertEqual(len({c.anki_identity for c in edited}), 3)
            self.assertEqual(updates.revised, {})
            self.assertEqual(updates.ambiguous, {1})

    def test_repeated_renames_can_reserve_more_than_two_ids_for_one_original(self):
        original = "问：首都？答：北京"
        rows = []
        occupied = set()
        pairs = [("中国", "北京"), ("法国", "巴黎"), ("日本", "东京"), ("德国", "柏林")]
        for i, (country, capital) in enumerate(pairs):
            text = "\n".join(rows + [original])
            expected = None
            for _ in range(2):
                cards, _ = generate_batch([], self.types, text=text)
                if i:
                    matched = reuse_previous_ids(cards, self.previous, self.types)
                    self.assertEqual(matched, set(range(i)))
                assigned = assign_note_ids(cards)
                ids = [assigned[card.note_key][1] for card in cards]
                self.assertEqual(set(ids[:-1]), occupied)
                self.assertNotIn(ids[-1], occupied)
                if expected is not None:
                    self.assertEqual(ids, expected)
                expected = ids
            edit = {"front": country + "首都？", "back": capital}
            updated = apply_edits(cards, {str(i): edit})
            exporter = AnkiExporter()
            exporter.add_cards(updated)
            with patch("core.anki_exporter.time", return_value=1710000000 + i):
                exporter.export(str(self.path))
            occupied = set(ids)
            self.assertEqual(PackageIndex(self.path).guids, occupied)
            rows.append("问：" + edit["front"] + "答：" + edit["back"])

        cards, _ = generate_batch([], self.types, text=text)
        matched = reuse_previous_ids(cards, self.previous, self.types)
        self.assertEqual(matched, {0, 1, 2})
        restored = apply_edits(cards, {"3": edit})
        match_package_edits(restored, range(4), matched, PackageIndex(self.path), None)
        self.assertEqual(matched, {0, 1, 2, 3})
        self.assertEqual({c.anki_identity[1] for c in restored}, occupied)

    def test_concept_may_match_both_sides_of_a_previous_question_but_never_update_its_answer(self):
        table = self.path.with_suffix(".tsv")
        table.write_text("📖 光合作用\t光合作用是植物制造有机物的过程", encoding="utf-8")
        other = self.path.with_name("同题.tsv")
        other.write_text("📖 光合作用\t其他", encoding="utf-8")
        for answer in ["制造有机物", "利用光能"]:
            updates = AnswerUpdates()
            text = f"光合作用是植物{answer}的过程。"
            cards, _ = generate_batch([(other, other.name)], self.types, text=text, answer_updates=updates)
            concept = next(i for i, c in enumerate(cards) if c.card_type == "concept")
            matched = reuse_previous_ids(cards, [(table, table.name)], self.types, answer_updates=updates)
            self.assertEqual(matched, {concept} if answer == "制造有机物" else set())
            self.assertFalse(updates.revised)
            self.assertEqual(updates.ambiguous, {0})

    def test_reference_cannot_be_a_renamed_package_index_or_an_invalid_partial_index(self):
        with ZipFile(self.path) as package:
            index = json.loads(package.read(INDEX_FILE))
        path = self.path.with_suffix(".ankiref")
        valid = dict(index, format=REFERENCE_FORMAT)
        for data in (index, dict(valid, scope=["changes"]), dict(valid, notes=valid["notes"] * 2),
                     dict(index, format=PARTIAL_FORMAT, scope=["changes"]), {"format": REFERENCE_FORMAT}):
            path.write_text(json.dumps(data), encoding="utf8")
            with self.assertRaisesRegex(ValueError, "ankiref"):
                PackageIndex(path)
        path.write_text(json.dumps(valid), encoding="utf8")
        with patch("core.package_index.MAX_INDEX_BYTES", 16), self.assertRaisesRegex(ValueError, "32 MB"):
            PackageIndex(path)
        for scope in ([], ["limited", "limited"], ["bad"], [["changes"]], True):
            with ZipFile(self.path, "w") as package:
                package.writestr("collection.anki2", b"unused")
                package.writestr(INDEX_FILE, json.dumps(dict(index, format=PARTIAL_FORMAT, scope=scope)))
            with self.assertRaisesRegex(ValueError, "旧卡包"):
                PackageIndex(self.path)

    def test_bad_or_missing_index_never_falls_back_to_guessing_or_opens_the_database(self):
        notes, _ = generate_batch([], self.types, text=self.text)
        with ZipFile(self.path) as package:
            index = json.loads(package.read(INDEX_FILE))
        duplicated = dict(index, notes=index["notes"] * 2)
        invalid_conflicts = dict(index, concept_conflicts=[["not a question digest"]])
        invalid_concept = dict(index, concept_prompts={index["notes"][0][0]: index["notes"][0][2]})
        for body, method in [(None, ZIP_STORED), (b"bad", ZIP_STORED), (json.dumps(duplicated), ZIP_STORED),
                             (json.dumps(invalid_conflicts), ZIP_STORED),
                             (json.dumps(invalid_concept), ZIP_STORED),
                             (json.dumps(index), ZIP_DEFLATED), (json.dumps({"format": "other"}), ZIP_STORED)]:
            with self.subTest(body=body), ZipFile(self.path, "w") as package:
                package.writestr("collection.anki2", b"unused")
                if body is not None:
                    package.writestr(INDEX_FILE, body, compress_type=method)
            with patch("sqlite3.connect", side_effect=AssertionError("unexpected database access")):
                with self.assertRaisesRegex(BatchReadError, "卡包"):
                    reuse_previous_ids(notes, self.previous, self.types)
            self.assertTrue(all(note.anki_identity is None for note in notes))
