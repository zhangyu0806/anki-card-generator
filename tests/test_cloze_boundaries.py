"""用合成文本核对填空题面、答案补充和双冒号的含义。"""

import unittest

from core import AnkiCard, AnkiCardGenerator, AnkiExporter
from core.batch import generate_batch
from core.cloze import reveal_cloze
from core.note_editor import NoteEditError, apply_edits, review_side
from web.app import preview_note


class ClozeBoundaryTests(unittest.TestCase):
    def marked_note(self, text):
        [card] = AnkiCardGenerator().generate_from_text(text, ["qa", "cloze", "concept"])
        self.assertEqual(card.card_type, "cloze")
        exporter = AnkiExporter(bidirectional=True)
        exporter.add_cards([card])
        [note] = exporter.deck.notes
        return card, note, preview_note(card, True, 0, True)

    def test_question_clozes_keep_the_separate_answer_off_the_front(self):
        question = "法国首都是{{c2::巴黎::城市}}，德国首都是{{c3::柏林}}？"
        extra = "这两个城市都位于欧洲。"
        card, note, preview = self.marked_note(f"问：{question}\n答：{extra}")
        self.assertEqual(card.front, question)
        self.assertEqual(note.fields[:2], [question, extra])
        self.assertEqual(preview["card_count"], 2)
        front, back = card.plain_sides()
        for hidden in ("巴黎", "柏林", extra):
            self.assertNotIn(hidden, preview["front"])
            self.assertNotIn(hidden, front)
            self.assertIn(hidden, back)

    def test_answer_repeating_the_blank_is_not_shown_twice(self):
        card, note, preview = self.marked_note("Q: Capital of France is {{c1::Paris}}? A: Paris")
        self.assertNotIn("Paris", preview["front"])
        self.assertEqual(card.plain_sides()[1].count("Paris"), 1)
        self.assertEqual(note.fields[1], "")

    def test_partial_markers_cannot_expose_a_second_answer_in_input_or_edits(self):
        original = "{{c1::甲}}与{{c1::乙}}"
        card, _, _ = self.marked_note(original)
        for bad in ("{c1::乙}", "｛｛c1::乙｝｝", "｛ｃ１：：乙｝", "{{c1::乙}}}", "{{{c1::乙}}"):
            with self.subTest(marker=bad):
                front = "{{c1::甲}}与" + bad
                for text in (front, f"问：{bad}？答：补充", f"题面\t答案\n{front}\t补充"):
                    cards, stats = generate_batch([], ["qa", "cloze", "concept"], text=text)
                    self.assertFalse(cards)
                    self.assertEqual(stats["files"][0]["issue_count"], 1)
                    self.assertNotIn("乙", str(stats))
                edit = {"front": front, "back": ""}
                with self.assertRaises(NoteEditError):
                    apply_edits([card], {"0": edit})
                with self.assertRaises(NoteEditError):
                    review_side({"type": "cloze", "original_front": original, "edit": edit})

    def test_empty_hint_and_math_braces_match_native_review(self):
        front = "{{c1::甲::}}与{{c1::乙}}和{{c3::x^{2} }}"
        data = {"type": "cloze", "original_front": front, "edit": {"front": front, "back": ""}}
        self.assertEqual(review_side(data)["question"], "[]与[...]和x^{2} ")
        self.assertEqual(review_side(dict(data, position=1))["question"], "甲与乙和[...]")
        self.assertFalse(AnkiCardGenerator().generate_from_text("公式{{c1::x^{2}}}", ["cloze"]))

    def test_answer_list_after_cloze_is_not_part_of_the_question(self):
        text = "问：法国首都是{{c2::巴黎}}，德国首都是{{c3::柏林}}答：巴黎和柏林"
        card, note, preview = self.marked_note(text)
        self.assertEqual(preview["front"], "法国首都是［…］，德国首都是［…］")
        self.assertEqual(note.fields[1], "")
        self.assertEqual(card.plain_sides()[1], "法国首都是巴黎，德国首都是柏林")

    def test_ambiguous_two_sided_cloze_is_reported_before_export(self):
        for prefix in ("问：{{c1::甲}}是什么？", "问：{{c1::甲}}是代号", "{{c1::甲}}是代号"):
            cards, stats = generate_batch([], ["qa", "cloze"], text=prefix + "答：甲是{{c2::乙}}")
            self.assertFalse(cards)
            self.assertIn("其中一侧", stats["files"][0]["issues"][0])

    def test_pasted_table_keeps_the_answer_column_off_cloze_fronts(self):
        question = "{{c2::春}}与{{c3::秋}}"
        for answer, extra in (("春与秋", ""), ("两个季节", "两个季节")):
            with self.subTest(answer=answer):
                text = f"题目\t答案\n{question}\t{answer}"
                cards, stats = generate_batch([], ["qa", "cloze", "concept"], text=text)
                self.assertEqual(stats["files"][0]["issue_count"], 0)
                [card] = cards
                self.assertEqual(card.card_type, "cloze")
                preview = preview_note(card, True, 0, True)
                self.assertEqual(preview["card_count"], 2)
                front, back = card.plain_sides()
                for hidden in ("春", "秋", answer):
                    self.assertNotIn(hidden, preview["front"])
                    self.assertNotIn(hidden, front)
                    self.assertIn(hidden, back)
                self.assertEqual(back.count("春与秋"), 1)
                exporter = AnkiExporter(bidirectional=True)
                exporter.add_cards(cards)
                [note] = exporter.deck.notes
                self.assertEqual(note.fields[:2], [question, extra])
                self.assertEqual(sorted(c.ord for c in note.cards), [1, 2])

    def test_pasted_table_reports_clozes_in_both_columns(self):
        text = "题目\t答案\n{{c2::春}}与{{c3::秋}}\t{{c1::两个季节}}"
        cards, stats = generate_batch([], ["qa", "cloze", "concept"], text=text)
        self.assertFalse(cards)
        self.assertEqual(stats["files"][0]["issue_count"], 1)

    def test_answer_labels_inside_a_prompt_or_blank_are_not_dividers(self):
        question = "请回答：{{c1::A 答：甲::提示 答：乙}}是代号？"
        card, note, preview = self.marked_note(f"问：{question}\n参考答案：额外说明")
        self.assertEqual(preview["front"], "请回答：［…］是代号？")
        self.assertEqual(note.fields[:2], [question, "额外说明"])
        self.assertEqual(card.plain_sides()[1], "请回答：A 答：甲是代号？\n额外说明")

    def test_annotated_keys_leave_the_front_and_update_legacy_notes(self):
        for text in ("问：法国首都{{c1::巴黎}}。参考答案是：巴黎", "{{c1::巴黎}}，【答案】巴黎",
                     "{{c1::巴黎}}[正确答案]：巴黎", "首都{{c1::巴黎}}，答案为巴黎",
                     "问：首都？答：{{c1::巴黎}}【答案】巴黎"):
            with self.subTest(text=text):
                card, note, preview = self.marked_note(text)
                original = AnkiExporter()
                original.add_cards([AnkiCard(text, reveal_cloze(text), "cloze", [], "手动输入")])
                self.assertEqual(note.guid, original.deck.notes[0].guid)
                self.assertNotIn("巴黎", str(preview))
                self.assertEqual(card.plain_sides()[1].count("巴黎"), 1)
                self.assertEqual(note.fields[1], "")

    def test_existing_answer_labels_after_a_period_keep_their_original_identity(self):
        for label in ("答：", "答案：", "参考答案："):
            card, _, _ = self.marked_note("水是{{c1::化合物}}。" + label + "说明")
            self.assertIsNone(card.original_sides)
            self.assertEqual(card.front, "水是{{c1::化合物}}。")

    def test_answer_explanations_are_preserved_without_moving_prompts_or_hints(self):
        text = ("{{c1::地球}}\n【答案】第三颗行星\n问：答案是什么？【标准答案】甲\n"
                "问：{{c1::乙::【答案】}}的答案是什么？答：补充\n首都{{c1::北京}}（答案：北京）")
        cards, stats = generate_batch([], ["qa", "cloze"], text=text)
        self.assertEqual(stats["files"][0]["issue_count"], 0)
        self.assertEqual([c.plain_sides() for c in cards], [
            ("［…］", "地球\n第三颗行星"), ("答案是什么？", "甲"),
            ("［…］的答案是什么？", "乙的答案是什么？\n补充"), ("首都［…］", "首都北京")])
        self.assertIn("::【答案】", cards[2].front)

    def test_extra_labels_in_tables_and_edits_cannot_reveal_answers(self):
        text = "题面\t答案\n{{c1::甲}}【答案】甲\t说明\n{{c1::乙}}【解析】解析内容\t第二行"
        cards, _ = generate_batch([], ["cloze"], text=text)
        self.assertEqual([c.plain_sides() for c in cards], [
            ("［…］", "甲\n说明"), ("［…］", "乙\n解析内容\n第二行")])
        edit = {"front": "{{c1::甲}}【答案】甲", "back": ""}
        with self.assertRaisesRegex(NoteEditError, "补充说明"):
            apply_edits(cards, {"0": edit})

    def test_wrapped_numbered_answers_share_one_note_and_the_original_guid(self):
        previous = "问：过渡季节？\n答案：{{c1::春季}}和"
        cards, stats = generate_batch([], ["qa", "cloze"], text=previous + "\n{{c2::秋季}}")
        self.assertFalse(stats["files"][0]["issues"])
        [card] = cards
        self.assertEqual(card.original_sides, (previous, reveal_cloze(previous)))
        self.assertEqual(card.plain_sides(), ("问：过渡季节？\n答案：［…］和［…］", "问：过渡季节？\n答案：春季和秋季"))
        self.assertEqual(preview_note(card, True, 0, True)["card_count"], 2)

    def test_cloze_in_answer_keeps_question_context_and_explicit_hint(self):
        card, note, preview = self.marked_note("问：法国首都？答：{{c1::巴黎::城市}}")
        self.assertIn("法国首都", preview["front"])
        self.assertNotIn("巴黎", preview["front"])
        self.assertIn("{{c1::巴黎::城市}}", note.fields[0])
        self.assertEqual(card.plain_sides()[1].count("巴黎"), 1)

    def test_automatic_cloze_never_treats_cpp_scope_as_a_hint(self):
        text = "定义：动态数组是指std::vector容器"
        cards = AnkiCardGenerator().generate_from_text(text, ["qa", "cloze"])
        self.assertEqual([card.card_type for card in cards], ["qa", "cloze"])
        for card in cards:
            self.assertEqual(card.plain_sides()[1], text)
            if card.card_type == "cloze":
                self.assertEqual(reveal_cloze(card.front), text)
