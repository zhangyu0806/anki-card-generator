"""选择题的干扰项不能单独变成知识点。"""

import unittest

from core import AnkiCard, AnkiExporter, PDFParser
from core.batch import generate_batch
from web.app import preview_note


TYPES = ["qa", "cloze", "concept"]


class ChoiceTests(unittest.TestCase):
    def test_indexed_choice_keys_follow_contiguous_options_without_crossing_blank_lines(self):
        source = ("问题1：下列哪个是质数？\nA. 4\nB. 5\n答案1：B\n"
                  "Q2: Choose?\nA: 4\nB: 5\nAnswer 2: A\nExplanation: even\n"
                  "问3：选择？ A. 1\nB. 2\n答9：A\n问4：哪一个？\nA. 甲\nB. 乙\n\n答4：A\n问：保留？答：正确")
        cards, stats = generate_batch([], TYPES, text=source)
        self.assertEqual([c.back for c in cards], ["B. 5", "A. 4\nExplanation: even", "正确"])
        self.assertEqual(stats["paste_issue_lines"], [10, 13])
        self.assertIn("编号不一致", stats["files"][0]["issues"][0])

    def test_auto_detected_tabbed_options_use_the_key_and_keep_existing_note_ids(self):
        rows = ("问：哪个是偶数？ A. 4\tB. 5\n答案：A\n"
                "1. 颜色？ A. 白\tB. 黑 答案：B\n"
                "多选题：质数？\tA. 5\tB. 4\tC. 7\n答案：A、C\n"
                "题目\t答案\n太阳\tSun\n题目\t答案\n月亮\tMoon")
        cards, stats = generate_batch([], TYPES, text=rows)
        self.assertFalse(stats["files"][0]["issues"])
        self.assertEqual([c.back for c in cards], ["A. 4", "B. 黑", "A. 5\nC. 7", "Sun", "Moon"])
        self.assertEqual(cards[0].front, "哪个是偶数？\nA. 4\nB. 5")
        self.assertEqual(cards[0].original_sides, ("哪个是偶数？ A. 4", "B. 5"))
        self.assertEqual(cards[1].original_sides, ("1. 颜色？ A. 白", "B. 黑 答案：B"))

    def test_tabbed_choices_keep_later_table_rows_and_reject_missing_or_invalid_keys(self):
        stem = "问：偶数？ A. 4\tB. 5"
        for key in ("", "\n答案：D"):
            text = "问：前题？答：甲\n" + stem + key + "\n题目\t答案\n后题\t乙"
            cards, stats = generate_batch([], TYPES, text=text)
            self.assertEqual([c.note_key for c in cards], [("前题？", "甲"), ("后题", "乙")])
            self.assertEqual(stats["paste_issue_lines"], [2])
        text = "太阳\tSun\n下列哪个是偶数？\nA. 4\tB. 5\n答案：A\n选择？ A. 甲 B. 乙\tB. 乙\n问：作者？\tA. Smith"
        cards, stats = generate_batch([], TYPES, text=text)
        self.assertEqual([c.back for c in cards], ["Sun", "A. 4", "B. 乙", "A. Smith"])
        self.assertFalse(stats["files"][0]["issues"])

    def test_options_stay_with_the_stem_and_explanation_stays_on_the_back(self):
        text = ("问：请选择正确答案：\nA. 地球是太阳系最大的行星。\nB. 木星是太阳系最大的行星。\n"
                "【答案】B\n解析：这是一段背面说明。\n问：下一题？答：正常答案")
        cards, stats = generate_batch([], TYPES, text=text)
        self.assertEqual(stats["files"][0]["issue_count"], 0)
        self.assertEqual([c.card_type for c in cards], ["qa", "qa"])
        self.assertEqual(cards[0].front, text.split("\n【")[0][2:])
        self.assertEqual(cards[0].back, "B. 木星是太阳系最大的行星。\n解析：这是一段背面说明。")
        self.assertNotIn("背面说明", str(preview_note(cards[0], True, 0, True)))
        self.assertEqual(cards[1].plain_sides(), ("下一题？", "正常答案"))

    def test_inline_and_full_width_multi_answer_choices_normalize_and_deduplicate(self):
        text = ("多选题：哪些是质数？ A: 4 B: 5 C: 7 答案：B、C\n"
                "多选题：哪些是质数？\n（Ａ）4\n（Ｂ）5\n（Ｃ）7\n参考答案：ＢＣ\n"
                "1. 请选出偶数（ ）\nA、2\nB、3\n答案：A\nQ: Which? A. Earth B. Sun Answer: B")
        cards, stats = generate_batch([], TYPES, text=text)
        self.assertEqual([c.back for c in cards], ["B. 5\nC. 7", "A. 2", "B. Sun"])
        self.assertEqual(stats["files"][0]["duplicate_notes"], 1)
        self.assertFalse(generate_batch([], ["cloze", "concept"], text=text)[0])

    def test_single_answer_with_option_text_matches_letter_only_and_keeps_explanation(self):
        stem = "单选题：太阳系最大的行星是？\nA. 地球\nB. 木星\nC. 火星\n"
        answers = ["答案：B", "答案：Ｂ. 木星", "参考答案：B（木星）", "【答案】木星", "答案：B、木星", "答案：b 木星"]
        text = "\n".join(stem + key + "\n解析：体积最大。" for key in answers)
        cards, stats = generate_batch([], TYPES, text=text)
        [card] = cards
        self.assertEqual(stats["files"][0]["duplicate_notes"], len(answers) - 1)
        self.assertFalse(stats["files"][0]["issues"])
        self.assertEqual(card.back, "B. 木星\n解析：体积最大。")
        self.assertEqual(card.front, stem.rstrip())
        text = ("Q: Which? A. Earth B. Sun Answer: A) Earth\n"
                "Q: Pick one? A. Earth B. Mars Answer: Mars\n问：选一项？ A. B B. A 答案：A")
        cards, _ = generate_batch([], TYPES, text=text)
        self.assertEqual([card.back for card in cards], ["A. Earth", "B. Mars", "A. B"])

    def test_conflicting_partial_or_ambiguous_text_is_not_a_choice_key(self):
        for answer in ("B. 火星", "B（木）", "木", "D、木星", "木星", "B. 木星（理由）"):
            text = "单选题：行星？ A. 木星 B. 木星 C. 火星 答案：" + answer + "\n问：下一题？答：甲"
            cards, stats = generate_batch([], TYPES, text=text)
            self.assertEqual([c.note_key for c in cards], [("下一题？", "甲")], answer)
            self.assertEqual(stats["files"][0]["issue_count"], 1)

    def test_invalid_keys_and_non_contiguous_labels_skip_the_whole_block(self):
        for tail in ["B. 木星是太阳系最大的行星。", "C. 选项\n答案：C", "B. 选项\n答案：D",
                     "B. 选项\n答案：AA", "B. 选项\n答案：A、B", "B. {{c1::乙}}\n答案：B"]:
            text = "单选题：请选一项\nA. 地球是太阳系最大的行星。\n" + tail + "\n问：下一题？答：甲"
            cards, stats = generate_batch([], TYPES, text=text)
            self.assertEqual([c.plain_sides() for c in cards], [("下一题？", "甲")])
            [issue] = stats["files"][0]["issues"]
            self.assertIn("第 1 行", issue)
            self.assertNotIn("地球", issue)

    def test_separate_pages_do_not_supply_an_answer_or_change_normal_english_pairs(self):
        parser = PDFParser("")
        parser.parse_pages(["问：哪些正确？\nA: 甲\nB: 乙", "答案：B\nQ: City?\nA: Rome."])
        self.assertEqual([point.text for point in parser.get_key_points()], ["Q: City?\nA: Rome."])
        self.assertEqual([issue["page"] for issue in parser.issues], [1, 2])

    def test_damaged_ocr_separators_never_append_a_distractor_to_the_answer(self):
        for damaged in ("C · 31", "c. 31", "Ｃ ． 31"):
            with self.subTest(marker=damaged):
                text = "哪个是偶数？\nA. 13 B. 20 " + damaged + "\n答案：B\n解析：可被二整除。\n问：保留？答：正常"
                cards, stats = generate_batch([], TYPES, text=text)
                self.assertEqual([card.note_key for card in cards], [("保留？", "正常")])
                self.assertEqual(stats["paste_issue_lines"], [1])
                self.assertIn("分隔符", stats["files"][0]["issues"][0])
                fixed, stats = generate_batch([], TYPES, text=text.replace(damaged, "C. 31"))
                self.assertFalse(stats["files"][0]["issues"])
                self.assertEqual(fixed[0].back, "B. 20\n解析：可被二整除。")

    def test_ocr_lines_out_of_order_report_stems_and_do_not_generate_stray_definitions(self):
        source = ("1 · 以下哪个是行星？\nA. 地球 B · 月球 c. 太阳\n答案 A\n"
                  "2 · 哪个是偶数？\nA. 1 3\n安\nB. 20 C. 31\nB\n"
                  "3 ． 选水果？\nA. 地球 B. 苹果\n答案： B\nC. 太阳是太阳系里唯一的恒星。\n"
                  "问：保留？答：独立")
        cards, stats = generate_batch([], TYPES, text=source)
        self.assertEqual(stats["paste_issue_lines"], [1, 4, 9])
        self.assertEqual([card.note_key for card in cards], [("保留？", "独立")])
        self.assertNotIn("太阳", str(stats["files"][0]["issues"]))

    def test_ordinary_english_values_and_names_are_not_ocr_separators(self):
        source = ("Q: When?\nA. 1800 B. Born c. 1860\nAnswer: B\n"
                  "Q: Which?\nA. Water B. Vitamin C · D\nAnswer: B\nC. S. Lewis\n"
                  "Q: Another?\nA: 5 B · 3")
        cards, stats = generate_batch([], TYPES, text=source)
        self.assertFalse(stats["files"][0]["issues"])
        self.assertEqual([card.back for card in cards], ["B. Born c. 1860", "B. Vitamin C · D", "5 B · 3"])

    def test_unnumbered_stems_and_parentheses_keep_distractors_out_of_definitions(self):
        options = "\nA. 地球是太阳系最大的行星。\nB. 木星是太阳系最大的行星。\n答案：B"
        for stem in ["下列说法正确的是（ ）", "太阳系最大的行星是( )", "请选择正确选项", "以下说法中，正确的一项是："]:
            cards, stats = generate_batch([], TYPES, text=stem + options)
            self.assertFalse(stats["files"][0]["issues"])
            [card] = cards
            self.assertEqual(card.front, stem + options.split("\n答案")[0])
            self.assertEqual(card.back, "B. 木星是太阳系最大的行星。")
        [card] = generate_batch([], TYPES, text="下列标点是问号（）A. ? B. ! 答案：A")[0]
        self.assertEqual(card.back, "A. ?")

    def test_missing_stems_or_single_options_with_keys_never_become_standalone_facts(self):
        for start in ("", "问：请选择一项？\n"):
            text = start + "A. 地球是太阳系最大的行星。\n答案：A\n问：下一题？答：正常"
            cards, stats = generate_batch([], TYPES, text=text)
            self.assertEqual([c.note_key for c in cards], [("下一题？", "正常")])
            self.assertEqual(stats["files"][0]["issue_count"], 1)

    def test_damaged_english_answer_marker_cannot_hide_a_skipped_pair_or_become_a_definition(self):
        raw = ("Q. Capital of Italy? A. Rome\n0 Capital of Spain? A. Madrid\n"
               "Q CapitaI Of Japan? A 、 Tokyo\nQ. 首都是哪里？ A. 北京是中国的首都。\n"
               "Q: 首都在哪里？\nA. 巴黎是法国的首都。\n问：保留？答：正确")
        cards, stats = generate_batch([], TYPES, text=raw, full_issues=True)
        self.assertEqual([card.note_key for card in cards], [("保留？", "正确")])
        self.assertEqual(stats["paste_issue_lines"], [1, 2, 3, 4, 5])
        self.assertIn("Q:", stats["issue_report"])
        for hidden in ("Rome", "Madrid", "Tokyo", "北京", "巴黎"):
            self.assertNotIn(hidden, str(stats))

        # 保留明确作答的选择题及独立标出的填空。
        raw = "Q. Capital? A. Tokyo B. Rome Answer: B\nQ: Another?\nA. {{c1::Paris}}"
        cards, stats = generate_batch([], TYPES, text=raw)
        self.assertEqual([card.back for card in cards], ["B. Rome", "A. Paris"])
        self.assertEqual(stats["paste_issue_lines"], [2])

    def test_amps_after_an_electric_current_blank_are_not_option_a(self):
        for text in ("Q: Current ___ A. A: 10", "Q: Electric current ___ A.\nAnswer: 10",
                     "问：电流强度为 ___ A. 答：10", "问：电流 ___ A．\n答案：10",
                     "Q: Current {{c1::10}} A. A: 10"):
            with self.subTest(text=text):
                cards, stats = generate_batch([], TYPES, text=text)
                self.assertFalse(stats["files"][0]["issues"])
                self.assertEqual([card.card_type for card in cards], ["cloze"])
                self.assertIn("{{c1::10}} A", cards[0].front)
        options = "Q: Current ___ A. 10 B. 20 Answer: B"
        cards, _ = generate_batch([], TYPES, text=options)
        self.assertEqual([card.back for card in cards], ["B. 20"])
        for text in ("Q: Current ___ A. 10 Answer: A", "Q: Current ___ A. B. 20 A: 10",
                     "Q: Current ___ A. Secret\nA: 10", "Q: Item ___ A. A: 10",
                     "Q: Current ___ A. A: 10 A: 20"):
            self.assertFalse(generate_batch([], TYPES, text=text)[0])
        for text in ("Q: Current ___ A. A: IO", "问：电流 ___ A.\n答：1O"):
            cards, stats = generate_batch([], TYPES, text=text + "\n问：保留？答：正常")
            self.assertEqual([c.back for c in cards], ["正常"])
            self.assertIn("安培", str(stats["files"][0]["issues"]))
            self.assertNotIn(text[-2:], str(stats))

    def test_numeric_blanks_keep_charge_capacitance_inductance_and_temperature_units(self):
        for prompt, unit in (("Temperature", "C"), ("Temperature is", "F"), ("Charge", "C"),
                             ("Capacitance", "F"), ("Inductance", "H"), ("气温为", "Ｃ"),
                             ("电荷量", "C"), ("电容是", "F"), ("电感量为", "H")):
            for sep in (". A: ", "．\n答案："):
                with self.subTest(prompt=prompt, unit=unit, sep=sep):
                    text = f"Q: {prompt} ___ {unit}{sep}18.5"
                    cards, stats = generate_batch([], TYPES, text=text)
                    self.assertEqual([c.card_type for c in cards], ["cloze"])
                    self.assertIn("{{c1::18.5}} " + unit, cards[0].front)
                    self.assertFalse(stats["files"][0]["issues"])
        native = "Q: Temperature {{c2::−18::reading}} C. A: −18"
        self.assertIn("{{c2::−18::reading}} C.", generate_batch([], TYPES, text=native)[0][0].front)
        for text in ("Q: Temperature___ C. A: 18", "Q: Temperature }} C. A: 18", "Q: Code ___ H. A: 18",
                     "Q: Current ___ C. A: 18", "Q: Temperature ___ C. 10 Answer: C",
                     "Q: Temperature ___ C. A: 1 B. 2 Answer: B", "Q: Charge ___ C. A: 1 A: 3",
                     "Q: Temperature ___ C. B. 20 A: 15", "Q: Temperature sensor model ___ C. A: 18"):
            self.assertFalse(generate_batch([], TYPES, text=text)[0], text)
        for text, hint in (("问：电感 ___ H. 答：1O", "形似数字"), ("Q: Charge ___ C.\nAnswer: IO", "形似数字"),
                           ("Q: Charge {{c2::18}} C. A: 17", "不一致")):
            cards, stats = generate_batch([], TYPES, text=text + "\n问：保留？答：正常")
            self.assertEqual([c.back for c in cards], ["正常"])
            self.assertIn(hint, str(stats["files"][0]["issues"]))
        options, _ = generate_batch([], TYPES, text="Q: Temperature ___ A. Low B. High C. Equal Answer: B")
        self.assertEqual([c.back for c in options], ["B. High"])

    def test_signed_ampere_answers_stay_in_the_blank_without_swallowing_choices(self):
        for answer in ("− 10", "±5", "– 2.5", "—23"):
            with self.subTest(answer=answer):
                cards, _ = generate_batch([], TYPES, text=f"Q: Current ___ A.\nA: {answer}")
                self.assertEqual([card.card_type for card in cards], ["cloze"])
                self.assertIn("{{c1::" + answer + "}} A", cards[0].front)
        for tail in ("A: —IO", "A: —23 B. 10", "A: − 10 A: 2"):
            self.assertFalse(generate_batch([], TYPES, text="Q: Current ___ A. " + tail)[0])

    def test_contiguous_dotted_abbreviations_are_not_choice_labels(self):
        text = ("Q: Capital? A: Washington, D.C.\nQuestion: What does A.C. mean? Answer: alternating current\n"
                "Q: Start time?\nA: 7 A.M.\nQ: Date? A: 400 B.C.\nQ: Example? A: E.g. London.\n"
                "Q: Define D.C.? A: {{c2::direct current}}\nQ: Which city? A. Washington, D.C. B. Boston Answer: A\n"
                "Q: Which current? A. A.C. B. D.C. Answer: B\nQ: Which author? A.A. Smith B.B. Harris Answer: A")
        cards, stats = generate_batch([], TYPES, text=text)
        self.assertFalse(stats["files"][0]["issues"])
        self.assertEqual([c.back for c in cards], ["Washington, D.C.", "alternating current", "7 A.M.", "400 B.C.",
                                                   "E.g. London.", "Q: Define D.C.? A: direct current",
                                                   "A. Washington, D.C.", "B. D.C.", "A. A. Smith"])
        self.assertEqual(cards[5].plain_sides()[0], "Q: Define D.C.? A: ［…］")
        self.assertEqual(cards[6].front, "Which city?\nA. Washington, D.C.\nB. Boston")
        self.assertEqual(cards[7].front, "Which current?\nA. A.C.\nB. D.C.")

    def test_dotted_values_cannot_create_extra_answers_or_cover_missing_choices(self):
        stem = "Q: Which capital? A. Lyon B. Rome C. Washington, D.C."
        text = (stem + " Answer: D\nQ: Which? A. A.C. C. D.C. Answer: C\n"
                "Q: Which? A. Washington, D.C. B. Boston\nQ: Which? A.B. C.D. Answer: A\n"
                "Q: Keep? A: OK")
        cards, stats = generate_batch([], TYPES, text=text)
        self.assertEqual([c.note_key for c in cards], [("Keep?", "OK")])
        self.assertEqual(stats["paste_issue_lines"], [1, 2, 3, 4])
        cards, _ = generate_batch([], TYPES, text=stem + " Answer: AC")
        self.assertEqual(cards[0].back, "A. Lyon\nC. Washington, D.C.")
        self.assertNotIn("\nD.", cards[0].front)

    def test_initials_in_names_do_not_count_as_options_in_english_answers_or_stems(self):
        text = ("Q: Who developed relativity?\nA: A. Einstein.\nQ: Author? A: C. S. Lewis.\n"
                "Q: Where was A. Einstein born? A: Ulm\n"
                "Q: Which physicist?\nA. A. Einstein\nB. N. Bohr\nAnswer: A\n"
                "Q: Word? A: {{c1::Apple}} 【答案】Apple")
        cards, stats = generate_batch([], TYPES, text=text)
        self.assertFalse(stats["files"][0]["issues"])
        self.assertEqual([c.back for c in cards], ["A. Einstein.", "C. S. Lewis.", "Ulm", "A. A. Einstein",
                                                   "Q: Word? A: Apple"])
        self.assertEqual(cards[-1].plain_sides()[0], "Q: Word? A: ［…］")

    def test_new_question_after_an_explanation_is_independent_of_the_previous_key(self):
        stem = "下列哪项为质数？\nA. 2\nB. 4\n答案："
        tail = "解析：可被整除。问：第二题？答：乙"
        for key in ("A", "C"):
            cards, stats = generate_batch([], TYPES, text=stem + key + "\n" + tail + "\n问：漏答？")
            self.assertEqual(cards[-1].note_key, ("第二题？", "乙"))
            if key == "A":
                self.assertEqual(cards[0].back, "A. 2\n解析：可被整除。")
                self.assertEqual(cards[0].original_sides, (cards[0].front, "A. 2\n" + tail))
                self.assertEqual(stats["paste_issue_lines"], [6])
            else:
                self.assertEqual(len(cards), 1)
                self.assertEqual(stats["paste_issue_lines"], [1, 6])
        inline = "下列哪项为质数？ A. 2 B. 4 答案：A "
        cards, _ = generate_batch([], TYPES, text=inline + tail)
        self.assertEqual([c.back for c in cards], ["A. 2\n解析：可被整除。", "乙"])
        self.assertEqual(cards[0].original_sides, (cards[0].front, "A. 2\n" + tail))

    def test_english_keys_work_for_multi_select_blanks_and_qa_without_splitting_identifiers(self):
        text = ("Q: Which? A. First B. Second C. Third Answers: A,C\n"
                "Q: What is data[answer]? [Answer] Value\n"
                "Q: Check myAnswers: is it a list?\nAns: Yes\n"
                "Colors are ___ and ___. [Answers] Red, Blue")
        cards, stats = generate_batch([], TYPES, text=text)
        self.assertFalse(stats["files"][0]["issues"])
        self.assertEqual([c.note_key for c in cards], [
            ("Which?\nA. First\nB. Second\nC. Third", "A. First\nC. Third"),
            ("What is data[answer]?", "Value"), ("Check myAnswers: is it a list?", "Yes"),
            ("Colors are {{c1::Red}} and {{c2::Blue}}.", "Colors are Red and Blue.")])

    def test_prefilled_letters_are_checked_and_removed_before_preview_and_keep_the_old_id(self):
        original = "下列属于质数的是（B）\nA. 4\nB. 5"
        text = (original + "\n答案：B\n问：请选择质数？ （Ａ、Ｃ）。 A. 3 B. 6 C. 7 答案：（CA）\n"
                "太阳系最大的行星是（B）\nA. 地球\nB. 木星\n答案：木星\n"
                "问：求 f(A)\nA. 1\nB. 2\n答案：B\n下列说法（A）(A) 甲 (B) 乙 答案：A")
        cards, stats = generate_batch([], TYPES, text=text)
        self.assertFalse(stats["files"][0]["issues"])
        self.assertEqual([preview_note(c, False, i, True)["front"].splitlines()[0] for i, c in enumerate(cards)],
                         ["下列属于质数的是（ ）", "请选择质数？ （ ）。", "太阳系最大的行星是（ ）", "求 f(A)", "下列说法（ ）"])
        self.assertEqual([c.back for c in cards], ["B. 5", "C. 7\nA. 3", "B. 木星", "B. 2", "A. 甲"])
        self.assertEqual(cards[0].original_sides, (original, "B. 5"))

    def test_prefilled_letters_before_score_keep_the_score_and_check_the_key(self):
        for stem, mark, score in (
                ("哪个数字较大", "（B）", "（2分）"),
                ("1. 选择较大值", "【Ｂ】", "？〔每小题 １．５ 分〕"),
                ("下列哪个较大", "〖 B 〗", " 〖1 ， 5 分 〕"),
                ("Which is larger? ", "[B]", " [2 points]"),
                ("Which? ", "(B)", " [I .5 pts]"),
                ("Which? ", "[B]", " (3 pts.)")):
            for sep in (" ", "\n"):
                with self.subTest(stem=stem, score=score, sep=sep):
                    text = sep.join([stem + mark + score, "A. 4", "B. 5", "答案："])
                    cards, stats = generate_batch([], TYPES, text=text + "B")
                    self.assertFalse(stats["files"][0]["issues"])
                    self.assertEqual([c.note_key for c in cards], [(stem + "（ ）" + score + "\nA. 4\nB. 5", "B. 5")])
                    cards, stats = generate_batch([], TYPES, text=text + "A\n问：后题？答：保留")
                    self.assertEqual([c.note_key for c in cards], [("后题？", "保留")])
                    self.assertIn("不一致", stats["files"][0]["issues"][0])

    def test_score_labels_may_be_unwrapped_or_lose_one_bracket_on_a_scan(self):
        for score in (" 2 分", "（共2分）", "（ 本 题 共 3 分 ）", " 〖 1. 5 分", "0 ， 5 分 〕", "(). 5 分 〗",
                      " (2.0)", "［５］", " 1 point", " 3 pts.", " [1.5 pts", " (1 point total)", "（两分）", "［２點］"):
            for sep in (" ", "\n"):
                with self.subTest(score=score, sep=sep):
                    first = "Q: Which is larger? [B]" + score
                    raw = sep.join([first, "A. 12", "B. 31", "Answer: "])
                    cards, _ = generate_batch([], TYPES, text=raw + "B")
                    self.assertEqual([c.note_key for c in cards], [
                        ("Which is larger? （ ）" + score + "\nA. 12\nB. 31", "B. 31")])
                    cards, stats = generate_batch([], TYPES, text=raw + "A")
                    self.assertFalse(cards)
                    self.assertIn("不一致", stats["files"][0]["issues"][0])
                    self.assertFalse(generate_batch([], TYPES, text=first + sep + "答案：B")[0])
        for stem in ("求 f(A) 2分", "求矩阵（A）（2）", "求 data[B] (2.0)", "求 data[B]（共2分）", "Which contains [be]? 1 point", "物体（A）2 分钟", "物体 [A] 2 分钟"):
            [card], _ = generate_batch([], TYPES, text=f"问：{stem}\nA. 1\nB. 2\n答案：B")
            self.assertEqual(card.front, stem + "\nA. 1\nB. 2")

        # 独立 (A) 紧接时长也可能是选项。原来判为选项重复的情况仍需人工核对。
        from core.choices import choice_block
        ambiguous = ["问：物体 (A) 2 分钟", "A. 1", "B. 2", "答案：B"]
        self.assertFalse(choice_block(ambiguous).filled)
        self.assertFalse(generate_batch([], TYPES, text="\n".join(ambiguous))[0])

    def test_lost_pick_brackets_require_a_question_mark_and_matching_independent_key(self):
        for mark, key in (("B", "B"), ("Ｂ", "B"), ("【 B", "B"), ("B ）", "B"), ("答案 B", "B"),
                          ("A）", "A"), ("A、C", "AC"), ("C, B", "BC")):
            for sep in ("\n", " "):
                for score in ("", " （共 2 分）", " 1 point"):
                    stem = "Which? " + mark + score
                    text = sep.join(["Q: " + stem, "A. 12", "B. 31", "C. 37", "Answer: "])
                    with self.subTest(text=text):
                        [card], _ = generate_batch([], TYPES, text=text + key)
                        self.assertEqual(card.front, "Which? （ ）" + score + "\nA. 12\nB. 31\nC. 37")
                        self.assertEqual(card.prefilled_sides, (stem + "\nA. 12\nB. 31\nC. 37", card.back))
                        self.assertFalse(generate_batch([], TYPES, text=text + "C")[0])
                        self.assertFalse(generate_batch([], TYPES, text="Q: " + stem + sep + "Answer: " + key)[0])
                        self.assertFalse(generate_batch([], TYPES, text=stem + "\t" + key, paste_format="tsv")[0])
        for sep in ("\t", ","):
            fmt = "tsv" if sep == "\t" else "csv"
            row = "问：哪个更大？ B A. 12 B. 31" + sep
            [card], _ = generate_batch([], TYPES, text=row + "B", paste_format=fmt)
            self.assertEqual(card.note_key, ("哪个更大？ （ ）\nA. 12\nB. 31", "B"))
            self.assertFalse(generate_batch([], TYPES, text=row + "A", paste_format=fmt)[0])

    def test_labeled_pick_before_options_is_not_a_separate_short_answer(self):
        for mark in ("答案：B", "答案是：B", "答：B", "Answer: B", "Ans: B", "Answer B"):
            first = "Q: Which? " + mark
            for sep in (" ", "\n"):
                text = sep.join([first, "A. Paris", "B. Tokyo", "Answer: "])
                [card], _ = generate_batch([], TYPES, text=text + "B")
                self.assertEqual(card.note_key, ("Which? （ ）\nA. Paris\nB. Tokyo", "B. Tokyo"))
                self.assertFalse(generate_batch([], TYPES, text=text + "A")[0])
            if ":" in mark or "：" in mark:
                [card], _ = generate_batch([], TYPES, text=first)
                self.assertEqual(card.note_key, ("Which?", "B"))
        for prefix, stem in (("(A)", "Which? （ ）"), ("Answer: (A)", "Which? Answer: （ ）")):
            body = f"Q: Which? {prefix} A. Paris B. Tokyo\nAnswer: "
            [card], _ = generate_batch([], TYPES, text=body + "A")
            self.assertEqual(card.note_key, (stem + "\nA. Paris\nB. Tokyo", "A. Paris"))
            self.assertFalse(generate_batch([], TYPES, text=body + "B")[0])

    def test_a_real_first_option_or_expression_is_not_a_preprinted_letter(self):
        for a, b in (("A. ", "B. "), ("A）", "B）"), ("A、", "B、"), ("(A) ", "(B) "), ("（A）", "（B）")):
            for left, right in (("2 points", "3 points"), ("2分", "4分"), ("A. Einstein", "C. S. Lewis"), ("C", "D")):
                for sep in (" ", "\n"):
                    text = "Q: Which? " + a + left + sep + b + right + "\nAnswer: B"
                    with self.subTest(text=text):
                        [card], _ = generate_batch([], TYPES, text=text)
                        self.assertEqual(card.note_key, ("Which?\nA. " + left + "\nB. " + right, "B. " + right))
                        self.assertIsNone(card.prefilled_sides)
        for stem in ("Which? B cells", "Which? B12", "Which? A + B", "Which? AC", "What is B", "电流？4 A"):
            [card], _ = generate_batch([], TYPES, text=f"Q: {stem}\nA. 1\nB. 2\nAnswer: B")
            self.assertEqual(card.front, stem + "\nA. 1\nB. 2")

    def test_split_score_requires_a_self_contained_choice_before_suggesting_a_join(self):
        from core.batch import check_page_text

        raw = "问：哪个数更大？ B\n\n（共 2 分）\n\nA. 14\nB. 33\n答案：B"
        for case in (raw, raw.replace("？ B", "？"), raw.replace("？ B", "？（Ｂ）"),
                     raw.replace("（共 2 分）", "(1.5 points)"), raw.replace("\n\n", "\n　\n")):
            page = "问：首题？答：保留\n\n" + case + "\n问：后题？答：保留"
            report = check_page_text(page, TYPES)
            self.assertEqual(report["notes"], 2)
            self.assertEqual(report["score_gaps"], {3: 9})
            self.assertEqual(list(report["issues"].values()), [[3]])
            self.assertNotIn("33", str(report))
            self.assertNotIn("答案：B", str(report))
        for case in (raw.replace("？ B", "？ A"), raw.replace("？ B", "？ 4 A"),
                     raw.replace("2 分", "2 米"), raw.replace("（共", "共"),
                     raw.replace("A. 14", "A: 14"), raw.replace("B. 33", "C. 33"),
                     raw.replace("答案：B", "答案 B"), raw.replace("答案：B", ""),
                     raw.replace("答案：B", "答案：A"), raw + "\n\n答案：A",
                     raw.replace("A. 14", "A.\t14"), raw.replace("\n\n", "\f\n"),
                     raw.replace("\n\n", "\n\n\n"), raw + "\n另一栏",
                     "问：另一题？\n\n" + raw, "问：左？\n问：右？\n答：甲\n答：乙\n" + raw):
            self.assertNotIn("score_gaps", check_page_text(case, TYPES), case)
        self.assertNotIn("score_gaps", check_page_text(raw, ["cloze"]))

    def test_missing_scored_options_do_not_make_qa_or_definitions(self):
        for first, key in (("问：我国首都是（B）（2分）", "答案：B"), ("我国首都是【B】（2分）", "答案：A"),
                           ("Q: Choose capital [B] [1 point]", "Answer: B"), ("问：选出一个（B）", "答案：B"),
                           ("选出较大值【答案】B（5分）", "Answer: (B)"), ("问：下列哪个是（B）（3分）", "A: B"),
                           ("问：中国的首都是（B）（3分）", "答案：B. 北京 解析：补充")):
            for sep in (" ", "\n"):
                cards, stats = generate_batch([], TYPES, text=first + sep + key + "\n问：后题？答：保留")
                self.assertEqual([c.note_key for c in cards], [("后题？", "保留")])
                self.assertEqual(stats["paste_issue_lines"], [1])
                self.assertIn("补齐选项", stats["files"][0]["issues"][0])
        first = "问：哪个较大（B）（2分）"
        for option in ("", " A: 4"):
            for text, fmt in ((first + option + "\tB", "tsv"), (first + option + " 答案：B", "auto")):
                cards, stats = generate_batch([], TYPES, text=text, paste_format=fmt)
                self.assertFalse(cards)
                self.assertEqual(stats["paste_issue_lines"], [1])

    def test_split_choice_numbers_locate_option_lines_without_guessing_the_value(self):
        from core.batch import check_page_text

        first = "问：下列哪个数更大？（ B ）（ 5 分）\nA. 1 5\nB. 34\n答案： B"
        second = "Q: Which is larger? [B] [2 pts]\nA. 15\nB. 3 4\nAnswer: B"
        third = "问3：选择电压？ A. １ ２ V B. 35 V 答3：B"
        fourth = "Q4: Pick?\nA. 1 2 B. 3 4\nAnswer 4: A"
        shared = "Q5: Which? A. 2 B. 1 0 A5: B Q6: Which?\nA. 11\nB. 2.2 4 m\nA6: B"
        text = "\n".join([first, second, third, fourth, shared])
        report = check_page_text(text, TYPES)
        self.assertEqual((report["notes"], report["cards"], report["issues"]), (6, 6, {}))
        self.assertEqual(list(report["symbols"].values()), [[2, 7, 9, 11, 13, 15]])
        self.assertNotIn("3 4", str(report))
        cards, _ = generate_batch([], TYPES, text=text)
        self.assertIn("A. 1 5", cards[0].front)
        self.assertEqual(cards[1].back, "B. 3 4")

    def test_suspect_score_or_pick_points_to_the_source_line_without_guessing_a_value(self):
        from core.batch import check_page_text

        rows = ["问：开头？答：保留", "", "问：哪个数更大？佃（共 1.5 分）", "A. 12", "B. 31", "答案：B",
                "问：还有哪个？（ 0 （每题 3 分） A. 15 B. 28 答案：B"]
        report = check_page_text("\n".join(rows), TYPES)
        self.assertEqual(report["notes"], 3)
        self.assertEqual(list(report["symbols"].values()), [[3, 7]])
        self.assertNotIn("佃", str(report))
        self.assertNotIn("choice_marks", report)
        cards, _ = generate_batch([], TYPES, text="\n".join(rows))
        self.assertIn("佃", cards[1].front)
        self.assertIn("（ 0", cards[2].front)

        for score in ("（共 I. 5 分）", "（l.5 分）", " （共 1 5 分）", " 1O 分", " [1,5 pts]", "(). 5 分 〗"):
            with self.subTest(score=score):
                first = "Q: Which? [B]" + score
                text = "\n" + first + "\nA. 12\nB. 31\nAnswer: B"
                report = check_page_text(text, TYPES)
                self.assertEqual(report["notes"], 1)
                self.assertEqual(list(report["symbols"].values()), [[2]])
                [card], _ = generate_batch([], TYPES, text=text)
                self.assertEqual(card.note_key, ("Which? （ ）" + score + "\nA. 12\nB. 31", "B. 31"))
                self.assertFalse(generate_batch([], TYPES, text=text.replace("Answer: B", "Answer: A"))[0])
        for stem in ("Which? [B] (1 point)", "Which? (B) (10 points)", "选出较大者？B（共1.5分）",
                     "哪一个？（B）（两分）", "物体（A）2 分钟", "求 f(A)（1分）", "Which? (B) [0.5 pts.]"):
            report = check_page_text("Q: " + stem + "\nA. 12 B. 31\n答案：B", TYPES)
            self.assertEqual(report["notes"], 1)
            self.assertNotIn("symbols", report)

    def test_choice_numbers_leave_grouped_values_lists_codes_and_explanations_alone(self):
        from core.batch import check_page_text

        rows = ["问：哪个数大？ A. 1 000 B. 2 000 000 答案：B",
                "Q: Which area? A. 2 000 m² B. 1 m² Answer: A",
                "Q: Which order? A. 1 2 B. 2 1 Answer: A",
                "问：哪个型号？ A. 1 2 B. 1 3 答案：A",
                "问：哪个比较小？ A. 1 B. 3 答案：A 解析：1 2"]
        report = check_page_text("\n".join(rows), TYPES)
        self.assertEqual(report["notes"], len(rows))
        self.assertNotIn("symbols", report)

    def test_scores_do_not_turn_subscripts_or_quoted_words_into_keys(self):
        for stem in ("求 f(A) (2分)", "求 data[B]（2 分）", "Which contains [be]? [1 point]"):
            cards, stats = generate_batch([], TYPES, text=f"问：{stem}\nA. 4\nB. 5\n答案：B")
            self.assertEqual([c.note_key for c in cards], [(stem + "\nA. 4\nB. 5", "B. 5")])
            self.assertFalse(stats["files"][0]["issues"])
        cards, _ = generate_batch([], TYPES, text="Q: Say (be) (1 point) Answer: be")
        self.assertEqual([c.note_key for c in cards], [("Say (be) (1 point)", "be")])

    def test_choice_key_repair_requires_valid_options_and_one_consistent_answer(self):
        from core.batch import check_page_text

        for key in ("答案 · B", "参考答案，Ｂ", "答． b"):
            for sep, row in [(" ", 2), ("\n", 3)]:
                source = "下列质数【B】\nA. 4 B. 5 C. 6" + sep + key + "\n解析：补充\n问：后题？答：保留"
                result = check_page_text(source, TYPES)
                self.assertEqual(result["choice_marks"], [row])
                self.assertEqual(list(result["issues"].values()), [[row]])
                self.assertEqual(result["notes"], 1)
                self.assertNotIn(key, str(result))
        for options in ("A. 4 B. 5 答案 · F", "A. 4 B. 5 答案 · A", "A. 4 B. 5\n答案 · B\nC. 7",
                        "A. 4 B. 5 答案 · B\n答案：A", "A. 4 B. 5 答案：B\n答案 · A",
                        "A. 4 B. 5 答案：B\n答案：A", "A. 4 B. 5 答案 · A 答案 · B"):
            text = "下列质数【B】\n" + options + "\n问：后题？答：保留"
            report = check_page_text(text, TYPES)
            self.assertNotIn("choice_marks", report)
            self.assertTrue(report["issues"])
            self.assertEqual([c.note_key for c in generate_batch([], TYPES, text=text)[0]], [("后题？", "保留")])

    def test_missing_choice_colon_needs_one_verified_key_and_never_exposes_a_second_key(self):
        from core.batch import check_page_text

        first = "问：哪个更大？（ B ） 2 分\nA. 14\nB. 33"
        for key in ("答案 B", "参考答案Ｂ", "正确答案  B。", "答案　B"):
            for sep, n in ((" ", 3), ("\n", 4)):
                report = check_page_text(first + sep + key + "\n解析：补充", TYPES)
                self.assertEqual(report["notes"], 0)
                self.assertEqual(report["choice_marks"], [n])
                self.assertNotIn(key, str(report))
        for body in (first + "\n答案 A", first + "\n答案 C", first + "\n答案：B\n答案 A",
                     first + " 答案 A\n答案：B", first + " 答案　A\n答案：B", first + " Answer A\n答案：B",
                     first + " 答案 a\n答案：B", first + " 答 A\n答案：B", first + " Answer · A\n答案：B",
                     first + "\n答案：B\nAnswer: (A)", first + "\n答案：B\n答案：A. 14", first + "\n答案：B\n答案 (A)",
                     first.replace("33", "乙答案A") + "\n答案：B", first + " 参考答案Ｂ\n答案：B",
                     first.replace("14", "14 答案 A") + "\n答案：B",
                     first.replace("14", "14 答案 · A") + "\n答案：B"):
            text = body + "\n问：后题？答：保留"
            report = check_page_text(text, TYPES)
            self.assertNotIn("choice_marks", report)
            self.assertTrue(report["issues"])
            self.assertEqual([c.note_key for c in generate_batch([], TYPES, text=text)[0]], [("后题？", "保留")])

    def test_scan_brackets_and_preprinted_labels_are_checked_before_hiding_them(self):
        for mark in ("【B】", "[ B ]", "［Ｂ］", "〔 B 〕", "〖 B 〗", "(B 〗", "【答案：B】", "【答案】B"):
            with self.subTest(mark=mark):
                stem = "下列属于质数的是" + mark
                text = stem + "\nA. 4 B. 5 C. 6\n答案：B\n" + stem + " A. 4 B. 5 C. 6 答案：A"
                cards, stats = generate_batch([], TYPES, text=text)
                self.assertEqual([c.note_key for c in cards], [("下列属于质数的是（ ）\nA. 4\nB. 5\nC. 6", "B. 5")])
                self.assertIn("不一致", stats["files"][0]["issues"][0])
                self.assertNotIn(mark, str(stats["files"][0]["issues"]))
                cards, stats = generate_batch([], TYPES, text=stem + " A. 4 B. 5\tB", paste_format="tsv")
                self.assertEqual(cards[0].note_key, ("下列属于质数的是（ ）\nA. 4\nB. 5", "B"))

    def test_lost_options_never_become_definitions_or_swallow_other_questions(self):
        text = ("1. 下列属于质数的是 〖 B 〗\n答案： B\n问：保留？答：正确\n"
                "问：求 data[B]？\nA. 1\nB. 2\n答案：A\n"
                "Which sentence contains [be]?\nA. Be good\nB. Good day\n答案：A")
        cards, stats = generate_batch([], TYPES, text=text)
        self.assertEqual([c.front.splitlines()[0] for c in cards],
                         ["保留？", "求 data[B]？", "Which sentence contains [be]?"])
        self.assertEqual(stats["paste_issue_lines"], [1])
        self.assertIn("补齐选项", stats["files"][0]["issues"][0])

    def test_prefilled_choices_do_not_override_conflicting_or_missing_keys(self):
        for key in ("答案：B", "答案：B. 5", "答案：A、B", ""):
            text = f"下列属于质数的是（A）\nA. 4\nB. 5\n{key}\n问：后题？答：保留"
            cards, stats = generate_batch([], TYPES, text=text)
            self.assertEqual([c.note_key for c in cards], [("后题？", "保留")])
            [issue] = stats["files"][0]["issues"]
            if key:
                self.assertIn("不一致", issue)
            self.assertNotIn("质数", issue)

    def test_colon_option_updates_the_legacy_incorrect_answer_in_place(self):
        text = "问：哪个是质数？\nA: 4\nB: 5\nC: 6\n答案：B"
        [card] = generate_batch([], TYPES, text=text)[0]
        self.assertEqual(card.plain_sides(), ("哪个是质数？\nA. 4\nB. 5\nC. 6", "B. 5"))
        old = AnkiExporter(bidirectional=True)
        old.add_cards([AnkiCard("哪个是质数？", "4", "qa", card.tags, card.source)])
        now = AnkiExporter(bidirectional=True)
        now.add_cards([card])
        self.assertEqual(now.deck.notes[0].guid, old.deck.notes[0].guid)
        self.assertEqual(now.get_stats()["card_count"], 2)
