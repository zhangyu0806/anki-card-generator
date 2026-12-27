"""用合成笔记检查真实 .apkg 内的模型、字段与复习卡。"""

import csv
import json
import sqlite3
import unittest
from contextlib import closing
from html import unescape
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from zipfile import ZipFile

from core import AnkiCard, AnkiCardGenerator, AnkiExporter, export_cards


class AnkiExportTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)

    def read_package(self, path):
        with ZipFile(path) as package:
            db = package.extract("collection.anki2", self.folder)
        with closing(sqlite3.connect(db)) as conn:
            self.assertEqual(conn.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
            models = json.loads(conn.execute("SELECT models FROM col").fetchone()[0])
            rows = conn.execute(
                "SELECT mid, flds, tags, ord FROM notes JOIN cards ON notes.id = cards.nid "
                "ORDER BY notes.id, ord"
            ).fetchall()
        return [(models[str(mid)], fields.split("\x1f"), tags.strip(), ordinal)
                for mid, fields, tags, ordinal in rows]

    def test_mixed_deck_uses_cloze_model_and_counts_distinct_ordinals(self):
        cards = AnkiCardGenerator().generate_from_text(
            "大连是指辽宁省的沿海城市。", ["qa", "cloze"]
        )
        cards.append(AnkiCard("{{c1::甲}}、{{c1::乙}}、{{c2::丙}}", "甲乙丙", "cloze", [], ""))
        exporter = AnkiExporter()
        exporter.add_cards(cards)
        rows = self.read_package(exporter.export(str(self.folder / "mixed.apkg")))
        self.assertEqual(exporter.get_stats()["card_count"], len(rows))
        self.assertEqual([(model["type"], ordinal) for model, _, _, ordinal in rows],
                         [(0, 0), (1, 0), (1, 0), (1, 1)])
        self.assertEqual(rows[1][0]["tmpls"][0]["qfmt"], "{{cloze:Text}}")
        self.assertEqual(rows[1][1][:2], [cards[1].front, ""])
        self.assertEqual(rows[2][1][1], cards[2].back)

    def test_source_names_are_single_unique_levels_even_after_exclusion_and_repeated_adds(self):
        names = ["章节.pdf", "章节 (2).txt", "章节.csv", "e\u0301.txt", "É.txt", "名::称\n二.tsv"]
        exporter = AnkiExporter("教材::练习", source_names=names)
        a = AnkiCard("A__B", "C", "qa", [], "", source_index=2)
        b = AnkiCard("A", "B__C", "qa", [], "", source_index=3)
        exporter.add_cards([a])
        exporter.add_cards([a, b, AnkiCard("丙", "丁", "qa", [], "", source_index=4),
                            AnkiCard("数字{{c2::二}}", "数字二", "cloze", [], "", source_index=5)])
        stats = exporter.get_stats()
        self.assertEqual(stats["subdecks"], {2: "教材::练习::章节 (3)", 3: "教材::练习::é",
                                              4: "教材::练习::É (2)", 5: "教材::练习::名_称_二"})
        self.assertEqual((stats["note_count"], stats["card_count"]), (4, 4))
        self.assertEqual(len({n.guid for deck in exporter.subdecks for n in deck.notes}), 4)
        with self.assertRaisesRegex(ValueError, "来源"):
            exporter.add_cards([AnkiCard("超出", "范围", "qa", [], "", source_index=-1)])
        self.read_package(exporter.export(str(self.folder / "mixed.apkg")))
        with closing(sqlite3.connect(self.folder / "collection.anki2")) as conn:
            decks = json.loads(conn.execute("SELECT decks FROM col").fetchone()[0])
            self.assertEqual({d["name"] for d in decks.values() if d["id"] != 1}, set(stats["subdecks"].values()))

    def test_method_and_effect_keep_the_old_question_and_cloze_ordinals(self):
        text = "缓存通过复用数据，减少了重复计算，从而提高响应速度"
        old = AnkiExporter(bidirectional=True)
        old.add_cards([AnkiCard("缓存如何减少重复计算？", text, "qa", [], "手动输入"),
                       AnkiCard(text.replace("复用数据", "{{c1::复用数据}}"), text, "cloze", [], "手动输入")])
        new = AnkiExporter(bidirectional=True)
        new.add_cards(AnkiCardGenerator().generate_from_text(text, ["qa", "cloze"]))
        self.assertEqual([note.guid for note in old.deck.notes], [note.guid for note in new.deck.notes[::2]])
        rows = self.read_package(new.export(str(self.folder / "process.apkg")))
        self.assertEqual([row[3] for row in rows], [0, 1, 0, 1, 0, 0])
        self.assertEqual([row[1][0] for row in rows[-2:]],
                         ["缓存通过{{c1::复用数据}}，减少了重复计算", "缓存减少了重复计算，从而{{c1::提高响应速度}}"])

    def test_cloze_shows_answer_once_without_changing_source_note(self):
        card = AnkiCard("{{c1::甲}}与{{c2::乙}}", "甲与乙", "cloze", [], "")
        exporter = AnkiExporter()
        exporter.add_cards([card])
        rows = self.read_package(exporter.export(str(self.folder / "cloze.apkg")))
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0][1][1], "")
        self.assertEqual(card.back, "甲与乙")

    def test_marked_text_is_not_wrapped_or_used_in_reverse_questions(self):
        text = "元素包括{{c2::甲}}、{{c2::乙}}和{{c3::丙::提示}}"
        generator = AnkiCardGenerator()
        self.assertEqual(generator.generate_from_text(text, ["qa", "concept"]), [])
        [card] = generator.generate_from_text(text, ["qa", "cloze", "concept"])
        self.assertEqual((card.front, card.back), (text, "元素包括甲、乙和丙"))
        exporter = AnkiExporter(bidirectional=True)
        exporter.add_cards([card, card])
        exporter.add_cards([card])
        rows = self.read_package(exporter.export(str(self.folder / "numbered.apkg")))
        self.assertEqual(exporter.get_stats()["note_count"], 1)
        self.assertEqual([row[3] for row in rows], [1, 2])
        self.assertEqual(rows[0][1][:2], [text, ""])

    def test_duplicate_notes_are_removed_from_every_download(self):
        qa = AnkiCard("问", "答", "qa", [], "")
        cloze = AnkiCard("{{c1::甲}}与{{c2::乙}}", "补充", "cloze", [], "")
        stats = {}
        paths = export_cards([qa, cloze] * 2, output_format="all", bidirectional=True,
                             output_dir=str(self.folder), anki_stats=stats)
        self.assertEqual((stats["note_count"], stats["card_count"]), (2, 4))
        self.assertEqual(len(self.read_package(paths["apkg"])), 4)
        records = json.loads(Path(paths["flashcards"]).read_text(encoding="utf-8"))
        self.assertEqual(len(records), 2)
        self.assertEqual(records[-1]["back"], "甲与乙\n补充")
        with open(paths["quizlet"], encoding="utf-8-sig", newline="") as csv_file:
            self.assertEqual(list(csv.reader(csv_file))[1:], [["问", "答"], ["［…］与［…］", "甲与乙\n补充"]])

    def test_pros_and_cons_are_separate_prompts_with_one_two_number_cloze(self):
        text = "决策树的优点是易于理解和解释，缺点是容易过拟合"
        legacy = [
            AnkiCard(front, text, kind, [], "手动输入") for kind, front in [
                ("qa", "决策树的优点是什么？"),
                ("cloze", "{{c1::决策树的优点}}是易于理解和解释，缺点是容易过拟合"),
                ("concept", "📖 决策树的优点"),
            ]
        ]
        cards = AnkiCardGenerator().generate_from_text(text, ["qa", "cloze", "concept"])
        self.assertEqual([c.plain_sides() for c in cards[:2]],
                         [("决策树的优点是什么？", "易于理解和解释"), ("决策树的缺点是什么？", "容易过拟合")])
        self.assertEqual(cards[2].plain_sides(), ("决策树的优点是［…］，缺点是［…］", text))
        self.assertEqual(cards[3].front, "📖 决策树的优缺点")
        for reverse in (False, True):
            old = AnkiExporter(bidirectional=reverse)
            old.add_cards(legacy)
            new = AnkiExporter(bidirectional=reverse)
            new.add_cards(cards)
            self.assertTrue({n.guid for n in old.deck.notes} < {n.guid for n in new.deck.notes})
            self.assertEqual(new.get_stats()["card_count"], 8 if reverse else 5)

    def test_reverse_template_only_applies_to_basic_notes(self):
        cards = [AnkiCard("问", "答", "qa", [], ""), AnkiCard("词", "释义", "concept", [], ""),
                 AnkiCard("{{c1::甲}}", "甲", "cloze", [], "")]
        paths = export_cards(cards, output_dir=str(self.folder), bidirectional=True)
        rows = self.read_package(paths["apkg"])
        self.assertEqual([ordinal for _, _, _, ordinal in rows], [0, 1, 0, 1, 0])
        reverse = rows[1][0]["tmpls"][1]
        self.assertIn("{{Back}}", reverse["qfmt"])
        self.assertIn("{{Front}}", reverse["afmt"])
        self.assertNotIn("{{Front}}", reverse["qfmt"])

    def test_named_equation_reuses_previous_definition_identities(self):
        text = "圆面积公式是 S = πr²"
        original = AnkiExporter()
        original.add_cards([AnkiCard(front, text, kind, [], "手动输入") for kind, front in [
            ("qa", "什么是圆面积公式？"), ("cloze", "{{c1::圆面积公式}}是 S = πr²"), ("concept", "📖 圆面积公式"),
        ]])
        current = AnkiExporter()
        current.add_cards(AnkiCardGenerator().generate_from_text(text, ["qa", "cloze", "concept"]))
        self.assertEqual([n.guid for n in original.deck.notes], [n.guid for n in current.deck.notes])
        self.assertEqual(current.deck.notes[1].fields[:2], ["圆面积公式是 {{c1::S = πr²}}", ""])

    def test_rephrased_causal_questions_update_the_original_definition(self):
        text = "冰融化是因为吸收了热量"
        previous = AnkiExporter()
        previous.add_cards([AnkiCard(front, text, kind, [], "手动输入") for kind, front in [
            ("qa", "什么是冰融化？"), ("cloze", "{{c1::冰融化}}是因为吸收了热量"), ("concept", "📖 冰融化")]])
        current = AnkiExporter()
        current.add_cards(AnkiCardGenerator().generate_from_text(text, ["qa", "cloze", "concept"]))
        self.assertEqual([n.guid for n in current.deck.notes], [n.guid for n in previous.deck.notes])
        self.assertEqual(current.deck.notes[1].fields[0], "冰融化是因为{{c1::吸收了热量}}")

    def test_qualified_enumeration_keeps_previous_concept_identity_without_the_adverb(self):
        for term, modifier, detail in [
                ("行星", "主要", "包括水星、金星、地球和火星"),
                ("计算机", "可", "分为台式机和笔记本电脑两类")]:
            text = term + modifier + detail
            original = AnkiExporter()
            original.add_cards([AnkiCard("📖 " + term + modifier, text, "concept", [], "手动输入")])
            current = AnkiExporter()
            [note] = AnkiCardGenerator().generate_from_text(text, ["concept"])
            self.assertEqual(note.front, "📖 " + term)
            current.add_cards([note])
            self.assertEqual(current.deck.notes[0].guid, original.deck.notes[0].guid)

    def test_distinct_questions_keep_stable_ids_across_order_and_repeated_adds(self):
        cards = [AnkiCard("left", "middle__right", "qa", [], ""),
                 AnkiCard("left__middle", "right", "qa", [], "")]
        for reverse in (False, True):
            def ids(*batches):
                exporter = AnkiExporter(bidirectional=reverse)
                for batch in batches:
                    exporter.add_cards(batch)
                return {n.fields[0]: n.guid for n in exporter.deck.notes}

            original = ids(cards)
            self.assertEqual(len(set(original.values())), 2)
            self.assertEqual(original, ids(cards[::-1]))
            self.assertEqual(original, ids(cards[:1], cards))
            self.assertEqual(len(set(ids(cards[1:], cards).values())), 2)

    def test_plain_text_keeps_fields_separate_and_csv_json_unchanged(self):
        card = AnkiCard("a < b & c\n<code>", "甲\x1f乙", "qa", ["第一 章", "a\tb"], "第1页")
        paths = export_cards([card], output_dir=str(self.folder), output_format="all")
        [(model, fields, tags, ordinal)] = self.read_package(paths["apkg"])
        self.assertEqual(len(model["tmpls"]), 1)
        self.assertEqual(fields, ["a &lt; b &amp; c<br>&lt;code&gt;", "甲 乙", "第一 章, a\tb", "第1页"])
        self.assertEqual(tags, "第一_章 a_b")
        with open(paths["quizlet"], encoding="utf-8-sig", newline="") as csv_file:
            self.assertEqual(list(csv.reader(csv_file))[1], [card.front, card.back])
        data = json.loads(Path(paths["flashcards"]).read_text(encoding="utf-8"))
        self.assertEqual(data[0]["front"], card.front)

    def test_literal_anki_markup_survives_as_plain_text_without_altering_other_brackets(self):
        answer = "[sound:foo.mp3] [anki:tts lang=en_US]hi[/anki:tts] [LaTeX]x[/latex] [$]a[/$] [$$]b[/$$]"
        card = AnkiCard("[1] a[i] < b", answer, "qa", [], "")
        paths = export_cards([card], output_dir=str(self.folder), output_format="all")
        [(_, fields, _, _)] = self.read_package(paths["apkg"])
        self.assertEqual(fields[0], "[1] a[i] &lt; b")
        self.assertNotIn("[", fields[1])
        self.assertEqual(unescape(fields[1]), answer)
        data = json.loads(Path(paths["flashcards"]).read_text(encoding="utf-8"))
        self.assertEqual(data[0]["back"], answer)

    def test_invalid_cloze_is_not_silently_dropped(self):
        for front in ("没有标记", "{{c1::}}", "{{c0::甲}}", "{{c501::甲}}",
                      "{{c1::甲}}与{{c2::乙", "{{c1::{{c2::乙}}}}"):
            with self.subTest(front=front), self.assertRaisesRegex(ValueError, "填空"):
                AnkiExporter().add_cards([AnkiCard(front, "答案", "cloze", [], "")])

    def test_invalid_deck_levels_cannot_become_implicit_blank_subdecks(self):
        for name in ("::首", "末::", "甲::::乙", "甲::  ::乙", "甲:::乙", ":", "A\x1fB", "甲\n乙"):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "牌组名称"):
                AnkiExporter(name)
        self.assertEqual(AnkiExporter(" 父 :: 子 组 :: 原文:示例 ").deck.name, "父::子 组::原文:示例")

    def test_same_second_exports_keep_both_versions_and_the_real_deck_name(self):
        name = "教材::第二章/复习"
        with patch("core.anki_exporter.datetime") as clock:
            clock.now.return_value.strftime.return_value = "20261226_230000"
            for answer in ("旧答案", "新答案"):
                paths = export_cards([AnkiCard("问", answer, "qa", [], "")], deck_name=name,
                                     output_format="all", output_dir=str(self.folder))
                self.assertTrue(all(Path(path).parent == self.folder for path in paths.values()))
        self.assertEqual(len(list(self.folder.iterdir())), 6)
        self.assertEqual({json.loads(p.read_text(encoding="utf-8"))[0]["back"]
                          for p in self.folder.glob("*.json")}, {"旧答案", "新答案"})
        with ZipFile(paths["apkg"]) as archive:
            self.assertEqual(json.loads(archive.read("media")), {})
            db = archive.extract("collection.anki2", self.folder)
        with closing(sqlite3.connect(db)) as conn:
            decks = json.loads(conn.execute("SELECT decks FROM col").fetchone()[0])
            self.assertIn(name, [deck["name"] for deck in decks.values()])

    def test_export_cleans_up_temporary_database_and_failed_downloads(self):
        card = AnkiCard("问", "敏感答案", "qa", [], "")
        output = self.folder / "output"
        with patch("tempfile.tempdir", str(self.folder)):
            with patch("core.anki_exporter.FlashcardsExporter.export", side_effect=OSError("write failed")):
                with self.assertRaisesRegex(OSError, "write failed"):
                    export_cards([card], output_format="all", output_dir=str(output))
            self.assertFalse(any(output.iterdir()))
            export_cards([card], output_dir=str(output))
        self.assertEqual(list(self.folder.iterdir()), [output])

    def test_failure_at_each_publish_step_rolls_back_only_this_batch_and_publishes_apkg_last(self):
        card = AnkiCard("题目", "私有答案", "qa", [], "")
        previous = self.folder / "此前.apkg"
        previous.write_bytes(b"previous")
        rename = Path.rename
        for suffix in (".ankiref", ".csv", ".json", ".apkg"):
            with self.subTest(suffix=suffix):
                published = []

                def fail_one(source, target):
                    if target.suffix == suffix:
                        raise PermissionError("busy")
                    published.append(target.suffix)
                    return rename(source, target)

                with patch.object(Path, "rename", fail_one), self.assertRaisesRegex(PermissionError, "busy"):
                    export_cards([card], output_format="all", output_dir=self.folder, package_scope=["limited"])
                self.assertNotIn(".apkg", published)
                if suffix == ".apkg":
                    self.assertCountEqual(published, [".csv", ".json", ".ankiref"])
                self.assertEqual(list(self.folder.iterdir()), [previous])
                self.assertEqual(previous.read_bytes(), b"previous")

    def test_publish_conflict_preserves_existing_and_externally_modified_files(self):
        card = AnkiCard("题目", "答案", "qa", [], "")
        rename = Path.rename

        def occupy_target():
            [staged] = self.folder.glob("*/*.apkg")
            (self.folder / staged.name).write_bytes(b"existing")

        def change_csv(source, target):
            result = rename(source, target)
            if target.suffix == ".csv":
                target.write_bytes(b"edited externally")
            return result

        with patch.object(Path, "rename", change_csv), self.assertRaises(FileExistsError):
            export_cards([card], output_format="all", output_dir=self.folder, package_scope=["limited"],
                         before_publish=occupy_target)
        self.assertEqual({p.suffix: p.read_bytes() for p in self.folder.iterdir()},
                         {".apkg": b"existing", ".csv": b"edited externally"})
