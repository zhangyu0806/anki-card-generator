"""用合成文本核对填空题面、答案补充和双冒号的含义。"""

import unittest

from core import AnkiCard, AnkiCardGenerator, AnkiExporter
from core.batch import generate_batch
from core.cloze import (cloze_answer_variants, cloze_preview, cloze_warning, fill_repeated_clozes,
                        remove_revealing_hints, reveal_cloze)
from core.note_editor import NoteEditError, apply_edits, review_side
from core.pasted_table import parse_pasted_table
from web.app import preview_note


class ClozeBoundaryTests(unittest.TestCase):
    def test_readings_compare_one_blank_one_number_or_all_exact_copies_without_permutations(self):
        pattern = "15 {{c2::%s::15}} {{c5::%s}} {{c2::%s::hint}} {{c5::%s}} {{c2::%s}}"
        raw = pattern % ("15", "15", "15", "15", "16")
        variants = list(cloze_answer_variants(raw, lambda v: ["-" + v]))
        expected = set()
        for group in ((0,), (1,), (2,), (3,), (4,), (0, 2), (1, 3), (0, 1, 2, 3)):
            fields = ["15", "15", "15", "15", "16"]
            for i in group:
                fields[i] = "-" + fields[i]
            expected.add(pattern % tuple(fields))
        self.assertCountEqual(variants, expected)
        repeated = " ".join(["{{c7::15}}"] * 60)
        self.assertEqual(sum(1 for _ in cloze_answer_variants(repeated, lambda v: ["-15", "+15"])), 122)

    def test_shared_old_reading_style_needs_unique_values_and_preserves_the_rest_of_the_question(self):
        raw = "18 {{c2::18::12}} and {{c5::12::18}} plus {{c2::18}} and {{c7::safe}}"
        def options(value):
            if value.isdigit():
                yield "−" + value + " ℃"
                yield "−" + value + " ℃"
                yield value + " mV"
        styles = list(cloze_answer_variants(raw, options, shared_style=True))
        self.assertEqual(styles[-2:], [
            "18 {{c2::−18 ℃::12}} and {{c5::−12 ℃::18}} plus {{c2::−18 ℃}} and {{c7::safe}}",
            "18 {{c2::18 mV::12}} and {{c5::12 mV::18}} plus {{c2::18 mV}} and {{c7::safe}}"])
        self.assertEqual(len(styles), len(list(cloze_answer_variants(raw, options))) + 2)
        def ambiguous(value):
            return ["10⁻⁶", "10⁻⁹"] if value == "1000" else ["10⁻³"]
        readings = "读数 {{c1::1000}}、{{c1::1003}}"
        self.assertEqual(list(cloze_answer_variants(readings, ambiguous, shared_style=True)),
                         list(cloze_answer_variants(readings, ambiguous)))
        for count, expected in ((1024, 3072), (1025, 2050)):
            def variants(value):
                return (value + chr(0x3400 + i) for i in range(count))
            self.assertEqual(sum(1 for _ in cloze_answer_variants(readings, variants, shared_style=True)), expected)
        for size in (9, 17):
            source = " ".join("{{c1::" + str(10 + i % (9 if size == 9 else 2)) + "}}" for i in range(size))
            self.assertEqual(list(cloze_answer_variants(source, options, shared_style=True)),
                             list(cloze_answer_variants(source, options)))

    def test_mixed_digit_counts_never_guess_between_ambiguous_candidates_or_exceed_the_limit(self):
        from core.cloze import cloze_answer_variants

        raw = "电容 {{c2::22 pF::标称}}，容差 {{c5::0.2 pF}}，复测 {{c2::22 pF}}。"

        def change(value):
            return [value.replace("p", "μ")]

        base = list(cloze_answer_variants(raw, change))
        self.assertEqual(list(cloze_answer_variants(raw, change, shared_style=True)), base + [raw.replace("p", "μ")])

        def ambiguous(value):
            return ["0.2 μF"] if value.startswith("0") else ["2 μF", "22 μF"]

        self.assertEqual(list(cloze_answer_variants(raw, ambiguous, shared_style=True)),
                         list(cloze_answer_variants(raw, ambiguous)))
        for count, expected in ((512, 768), (514, 514)):
            def many(value):
                return [value + chr(0x3400 + i) for i in range(count // 2)]

            pair = "电容 {{c2::22 pF}}，容差 {{c5::0.2 pF}}"
            self.assertEqual(sum(1 for _ in cloze_answer_variants(pair, many, shared_style=True)), expected)

    def test_plain_front_masks_unmarked_repeats_without_changing_the_anki_note(self):
        cases = [
            ("{{c1::巴黎}}是法国首都，巴黎位于塞纳河畔", "［…］是法国首都，［…］位于塞纳河畔"),
            ("PARIS 与{{c2::Paris::城市}}", "［…］ 与［…］"),
            ("语言{{c1::C++}}，熟悉C++语法", "语言［…］，熟悉［…］语法"),
            ("{{c1::水}}能结冰，水能蒸发", "［…］能结冰，［…］能蒸发"),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                card, note, preview = self.marked_note(raw)
                self.assertEqual(card.plain_sides(), (expected, reveal_cloze(raw)))
                self.assertEqual(preview["front"], expected)
                self.assertIn("未挖空", preview["cloze_warning"])
                self.assertEqual(note.fields[0], raw)
                self.assertEqual(preview["card_count"], 1)
        self.assertEqual(cloze_preview("{{c1::cat}} in category and cat2"), ("［…］ in category and cat2", ""))
        self.assertEqual(cloze_preview("{{c2::1}} 与 10 或 x1"), ("［…］ 与 10 或 x1", ""))
        self.assertEqual(cloze_preview("{{c1::A}} is a letter"), ("［…］ is a letter", ""))
        self.assertEqual(cloze_preview("{{c2::…}}和{{c3::甲}}"), ("［…］和［…］", ""))

    def test_repeats_and_hints_use_horizontal_spacing_without_rewriting_any_words_or_ids(self):
        raw = "城市{{c4::New York::NEW\u00a0YORK}}又称 New  York，另写 NEW\u3000YORK"
        card, note, preview = self.marked_note(raw)
        self.assertEqual(note.fields[0], raw)
        self.assertEqual(card.plain_sides(), ("城市［…］又称 ［…］，另写 ［…］", reveal_cloze(raw)))
        self.assertEqual(preview["front"], card.plain_sides()[0])
        self.assertIn("未挖空", preview["cloze_warning"])
        self.assertIn("提示与同号", preview["cloze_warning"])
        clean, count = remove_revealing_hints(raw)
        self.assertEqual((count, clean), (1, raw.replace("::NEW\u00a0YORK", "")))
        filled, count, skipped = fill_repeated_clozes(clean)
        self.assertEqual((count, skipped), (2, 0))
        self.assertEqual(filled, "城市{{c4::New York}}又称 {{c4::New  York}}，另写 {{c4::NEW\u3000YORK}}")
        self.assertEqual(reveal_cloze(filled), reveal_cloze(raw))
        self.assertEqual(cloze_warning(filled), "")

        mixed = "{{c1::New\u202fYork}} / {{c3::New York}} / New\tYork"
        self.assertIn("不同编号", cloze_warning(mixed))
        self.assertEqual(fill_repeated_clozes(mixed), (mixed, 0, 1))
        other = "{{c4::New York}} NewYork | New\nYork | New  Yorker | XNew York"
        self.assertEqual(cloze_preview(other), ("［…］ NewYork | New\nYork | New  Yorker | XNew York", ""))

    def test_measurements_match_without_unit_spacing_only_for_the_same_complete_reading(self):
        raw = "距离{{c3::15 km::１５ｋｍ}}，标牌 15km、１５\u202fkm。功率{{c1::150MW}}，另有 150 mW。"
        card, note, preview = self.marked_note(raw)
        self.assertEqual(note.fields[0], raw)
        self.assertEqual(preview["front"], "距离［…］，标牌 ［…］、［…］。功率［…］，另有 150 mW。")
        self.assertIn("未挖空", preview["cloze_warning"])
        self.assertIn("同号", preview["cloze_warning"])
        cleaned, count = remove_revealing_hints(raw)
        self.assertEqual(count, 1)
        fixed, count, skipped = fill_repeated_clozes(cleaned)
        self.assertEqual((count, skipped), (2, 0))
        self.assertIn("{{c3::15km}}、{{c3::１５\u202fkm}}", fixed)
        self.assertEqual(reveal_cloze(fixed), reveal_cloze(raw))
        self.assertEqual(cloze_warning(fixed), "")
        shared = "{{c2::3.5 kg}} / {{c1::3.5kg}}，另称3.5kg"
        self.assertIn("不同编号", cloze_warning(shared))
        self.assertEqual(fill_repeated_clozes(shared), (shared, 0, 1))
        self.assertIn("相邻文字", cloze_warning("{{c1::50 Hz}} 和 50{{c2::Hz}}"))
        for other in ("115m", "0.15m", "1,15 m", "-15m", "+15 m", "15m²", "15m3", "15 m/s", "15 m / s",
                      "15 m·s", "15m^2", "15 mA", "15 M", "15\nm", "A15m"):
            text = "{{c1::15 m}} / " + other
            self.assertEqual(cloze_preview(text), ("［…］ / " + other, ""))
            self.assertEqual(fill_repeated_clozes(text), (text, 0, 0))

    def test_compound_measurements_hide_complete_echoes_without_shortening_other_units(self):
        for value, echo, others in (
                ("−30 °", "-30°", "-30 °C、-30°F、-30° F、-30 °/s、30°"),
                ("＋60 °", "+60°", "+60℃、+60 ° C、+60°/s、+60°30′"),
                ("5°", "5 °", "5°C、5° F、15°、.5°、−5°、− 5°、X5°、5°²"),
                ("−3.2 V/s", "-3.2V / s", "3.2 V/s、-3.2 V / s²、-3.2 mV/s、-3.2 V/S"),
                ("30 mmol/L", "30mmol ／ L", "30 mmol / l、30 mmol / L/s、30 mol/L"),
                ("12 mL/min", "12mL / min", "12 mL/min²、12 ml/min、12 mL/minute"),
                ("55 mWb", "55mWb", "55 MWb、55 mWb/turn、55 mwb、55 mW"),
                ("12 N·m", "12N ⋅m", "12 Nm、12 N·m/s、12 n·m、12 N·m^2、12 N·mm"),
                ("N ∙ m", "N·m", "N·m/s、Nm、N×m、n·m"),
                ("V / s", "V／s", "V/s²、V/S、kV/s、V/(s)、mV/s"),
                ("°", "°", "° F、°C、℃、°/s")):
            with self.subTest(value=value):
                marked = "{{c2::" + value + "}}"
                unchanged = marked + "，参见 " + others
                self.assertEqual(cloze_preview(unchanged), ("［…］，参见 " + others, ""))
                self.assertEqual(fill_repeated_clozes(unchanged), (unchanged, 0, 0))
                raw = marked + "，复测 " + echo + "，参见 " + others
                front, warning = cloze_preview(raw)
                self.assertEqual(front, "［…］，复测 ［…］，参见 " + others)
                self.assertIn("未挖空", warning)
                fixed, count, skipped = fill_repeated_clozes(raw)
                self.assertEqual((count, skipped), (1, 0))
                self.assertEqual(fixed, marked + "，复测 {{c2::" + echo + "}}，参见 " + others)
                self.assertEqual(reveal_cloze(fixed), reveal_cloze(raw))
                self.assertEqual(cloze_warning(fixed), "")
                hint = "{{c2::" + value + "::" + echo + "}}"
                self.assertEqual(remove_revealing_hints(hint), (marked, 1))
                both = marked + "、{{c7::" + echo + "}}，复测 " + echo
                self.assertIn("不同编号", cloze_warning(both))
                self.assertEqual(fill_repeated_clozes(both), (both, 0, 1))
        self.assertIn("相邻文字", cloze_warning("{{c3::3 V/s}}，旁边是 3{{c2::V / s}}"))
        self.assertNotIn("相邻文字", cloze_warning("{{c3::5°}}，旁边是 5{{c2::° C}}"))

    def test_model_repeats_keep_case_and_digits_and_do_not_take_parts_of_longer_codes(self):
        for value, echo, others in (
                ("HX-30O", "HX‑30O", "HX-300、hx-30O、HX-30o、HX-30O-XL"),
                ("AB‐125", "AB–125", "AB-12S、AB−125、ab‐125、AB‐125-007"),
                ("KY‑AX82", "ＫＹ－ＡＸ８２", "Ky‑ax82、KY−AX82、KY-AX82-11"),
                ("MR–05Q", "MR‐05Q", "MR–05q、MR–050、A/MR–05Q、MR–05Q.1"),
                ("LX-2345", "LX‐2345", "LX-23450、LX-2345.2、ABC-LX-2345、LX-2345/A")):
            with self.subTest(code=value):
                raw = "型号 {{c4::" + value + "}}，复测 " + echo + "，对比 " + others
                marked = raw.replace("复测 " + echo, "复测 {{c4::" + echo + "}}")
                front, warning = cloze_preview(raw)
                self.assertEqual(front, "型号 ［…］，复测 ［…］，对比 " + others)
                self.assertIn("未挖空", warning)
                self.assertEqual(fill_repeated_clozes(raw), (marked, 1, 0))
                self.assertEqual(reveal_cloze(marked), reveal_cloze(raw))
                self.assertEqual(cloze_warning(marked), "")
                self.assertEqual(remove_revealing_hints(raw.replace("}}", "::" + echo + "}}")), (raw, 1))
                ambiguous = raw + "，另有 {{c7::" + echo + "}}"
                self.assertIn("不同编号", cloze_warning(ambiguous))
                self.assertEqual(fill_repeated_clozes(ambiguous), (ambiguous, 0, 1))

    def test_new_repeat_spellings_preserve_underlined_layouts_and_warn_when_two_numbers_expose_them(self):
        from core.cloze import fill_blanks
        front, _ = fill_blanks("甲___乙___丙___丁___戊___", "−30 °、-30°、30 °C、12 µF ±5% 、12μF±5%")
        self.assertEqual(front, "甲{{c1::−30 °}}乙{{c2::-30°}}丙{{c3::30 °C}}丁{{c4::12 µF ±5%}}戊{{c4::12μF±5%}}")
        self.assertIn("不同编号", cloze_warning(front))
        self.assertEqual(fill_repeated_clozes(front + "，复测 −30°"), (front + "，复测 −30°", 0, 1))

    def test_unit_only_clozes_keep_distinct_prefixes_and_match_joined_values(self):
        raw = "功率 3 {{c2::MW::mW}} 对 4 {{c5::mW::5ｍＷ}}，标牌 3MW,4mW,4.5ＭＷ，另有 X3.5MW、4MW·h。"
        front, warning = cloze_preview(raw)
        self.assertEqual(front, "功率 3 ［…］ 对 4 ［…］，标牌 3［…］,4［…］,4.5［…］，另有 X3.5MW、4MW·h。")
        self.assertNotIn("不同编号", warning)
        self.assertIn("同号", warning)
        clean, removed = remove_revealing_hints(raw)
        self.assertEqual((clean, removed), (raw.replace("::5ｍＷ", ""), 1))
        fixed, count, skipped = fill_repeated_clozes(clean)
        self.assertEqual((count, skipped), (3, 0))
        self.assertIn("3{{c2::MW}},4{{c5::mW}},4.5{{c2::ＭＷ}}", fixed)
        self.assertEqual(reveal_cloze(fixed), reveal_cloze(raw))
        self.assertEqual(cloze_warning(fixed), "")
        self.assertIn("不同编号", cloze_warning("{{c1::μg/mL}} 与 {{c2::µg / mL}}"))
        self.assertIn("相邻文字", cloze_warning("{{c1::MW}} 与 {{c3::3MW}}"))
        # 平方符号不是下一项小数逗号前的数字。
        self.assertEqual(fill_repeated_clozes("{{c4::mA}} 3m²,4mA"), ("{{c4::mA}} 3m²,4{{c4::mA}}", 1, 0))

    def test_tolerance_repeats_preserve_complete_measurements_in_hints_preview_and_fill(self):
        for a, b in (("10 µF ±5%", "１０㎌± ５ ％"), ("−1.2 V ± 0.1 V", "-1.2V±0.1V"),
                     ("1/3 kg ±5%", "１ ／ ３ ㎏±５％"), ("12 °C ±0.1 °C", "12℃±0.1℃"),
                     ("5.0 × 10⁻³ V / m ±5%", "5.0x10^-3V/m±5%"), ("12 mV ±5%", "12\u200bmV ±\xa05 %"),
                     ("3 000 mV ±1 000 mV", "3000mV±1000mV"), ("10 ±2 mm", "10±2mm"),
                     ("−5.0 × 10⁻³ V/s ±0.1 V/s", "-5.0x10^-3V / s±0.1V/s"),
                     ("30 ° ±2 °", "30°±2°"), ("3.0 mWb ±5%", "3.0mWb±5%"),
                     ("1.6 × 10⁻³ N⋅m ±5%", "1.6x10^-3N·m±5%"), ("28 mmol / L ±2%", "28mmol/L±2%")):
            with self.subTest(a=a, b=b):
                raw = "题 {{c5::" + a + "::" + b + "}}，另见 " + b + "。"
                front, warning = cloze_preview(raw)
                self.assertEqual(front, "题 ［…］，另见 ［…］。")
                self.assertIn("同号", warning)
                self.assertIn("题干", warning)
                clean, count = remove_revealing_hints(raw)
                self.assertEqual(count, 1)
                expected = "题 {{c5::" + a + "}}，另见 {{c5::" + b + "}}。"
                self.assertEqual(fill_repeated_clozes(clean), (expected, 1, 0))
                self.assertEqual(reveal_cloze(raw), reveal_cloze(expected))
                self.assertEqual(cloze_warning(expected), "")
                shared = "{{c2::" + a + "}} 与 {{c3::" + b + "}}，另见 " + b
                self.assertIn("不同编号", cloze_warning(shared))
                self.assertEqual(fill_repeated_clozes(shared), (shared, 0, 1))

    def test_compound_scientific_repeats_require_coefficient_sign_margin_and_whole_unit(self):
        for original, compact, other in (
                ("−5.0 × 10⁻³ V / s", "-5.0x10^-3V/s", "-5.0x10^-3V/s²、-5.0x10^3V/s、5.0x10^-3V/s"),
                ("1.6 × 10⁻³ N⋅m ±5%", "1.6x10^-3N·m±5%", "1.6x10^-3N·m±5、1.6x10^-3N·m±5% ±3%"),
                ("12 mL/min ±0.5 mL/min", "12mL/min±0.5mL/min", "12mL/min±0.5mL、12mL/min±0.5mL/min²"),
                ("−30 ° ±2 °", "-30°±2°", "-30°C±2°C、-30°±2° F、30°±2°、-30°±2.0°")):
            with self.subTest(original=original):
                text = "题 {{c3::" + original + "}}、" + compact + "，其他 " + other
                self.assertEqual(cloze_preview(text)[0], "题 ［…］、［…］，其他 " + other)
                self.assertEqual(fill_repeated_clozes(text),
                                 (text.replace("、" + compact + "，", "、{{c3::" + compact + "}}，"), 1, 0))
        self.assertIn("其他编号", cloze_warning("{{c2::5.0 × 10⁻³ V/s ±2%}}，5.0x10^-3{{c7::V/s±2%}}"))

    def test_many_tolerances_only_warn_for_readings_visible_under_a_different_number(self):
        blanks = ["{{c%d::−%d mV ±5%%}}" % (i, i) for i in range(1, 101)]
        raw = "，".join(blanks)
        self.assertEqual(cloze_warning(raw), "")
        self.assertEqual(cloze_warning(raw + "，{{c1::参照 -1mV±5%}}"), "")
        self.assertIn("其他编号", cloze_warning(raw + "，{{c2::参照 -1mV±5%}}"))
        self.assertEqual(cloze_warning(raw + "，{{c2::参照 -1MV±5%}}"), "")

    def test_tolerances_are_not_partial_matches_for_other_units_margins_or_numbers(self):
        for value in ("12 MV ±5%", "12 mV ±15%", "− 12 mV ±5%", "12 mV ±5‰", "12 mV ±5% ±1%",
                      "12 mV ±5%o", "12 mV ±5%/h", "1 / 12 mV ±5%", "1.12 mV ±5%", "X12 mV ±5%",
                      "12 mV ±5% s⁻¹", "12 mV ±5%²", "12 mV ±50/0", "12 mV ±5.0%"):
            with self.subTest(value=value):
                raw = "甲 {{c2::12 mV ±5%}}，乙 " + value
                self.assertEqual(cloze_preview(raw), ("甲 ［…］，乙 " + value, ""))
                self.assertEqual(fill_repeated_clozes(raw), (raw, 0, 0))
        raw = "{{c2::300 mV ±5%}}，12 300 mV ±5%，2026 300 mV ±5%"
        expected = "{{c2::300 mV ±5%}}，12 300 mV ±5%，2026 {{c2::300 mV ±5%}}"
        self.assertEqual(fill_repeated_clozes(raw), (expected, 1, 0))
        self.assertIn("其他编号", cloze_warning("{{c2::12 mV ±5%}}，另记 12{{c5::mV±5%}}"))

    def test_fraction_readings_match_whole_units_and_keep_original_shapes_and_spaces(self):
        raw = ("读数{{c2::1/3 kg::１ ⁄ ３㎏}}，另有 1 ∕ 3kg 和 １／３㎏，"
               "1/3 g、1/3 kg/m³、1/3 Kg、11/3kg、2 1/3 kg、−1/3kg")
        front, warning = cloze_preview(raw)
        self.assertEqual(front, "读数［…］，另有 ［…］ 和 ［…］，1/3 g、1/3 kg/m³、1/3 Kg、11/3kg、2 1/3 kg、−1/3kg")
        self.assertIn("同号", warning)
        clean, removed = remove_revealing_hints(raw)
        self.assertEqual(removed, 1)
        expected = clean.replace("1 ∕ 3kg 和 １／３㎏", "{{c2::1 ∕ 3kg}} 和 {{c2::１／３㎏}}")
        self.assertEqual(fill_repeated_clozes(clean), (expected, 2, 0))
        self.assertEqual(reveal_cloze(expected), reveal_cloze(raw))
        self.assertEqual(cloze_warning(expected), "")
        ambiguous = "{{c1::1/3}} 和 {{c2::1 ／ 3}}，1⁄3"
        self.assertIn("不同编号", cloze_warning(ambiguous))
        self.assertEqual(fill_repeated_clozes(ambiguous), (ambiguous, 0, 1))

    def test_fraction_and_concentration_repeats_keep_their_numbers_in_long_notes(self):
        blanks = "，".join("{{c" + str(i) + "::−" + str(i) + "/101 μg/μL}}" for i in range(1, 101))
        visible = ["- " + str(i) + " ⁄ 101 µg / µL" for i in range(100, 0, -1)]
        raw = blanks + "，" + "。".join(visible)
        repaired, count, skipped = fill_repeated_clozes(raw)
        expected = ["{{c" + str(i) + "::" + word + "}}" for i, word in enumerate(reversed(visible), 1)]
        self.assertEqual(repaired, blanks + "，" + "。".join(reversed(expected)))
        self.assertEqual((count, skipped), (100, 0))
        self.assertEqual(reveal_cloze(repaired), reveal_cloze(raw))
        self.assertEqual(cloze_preview(raw)[0].count("［…］"), 200)

    def test_field_strength_requires_whole_readings_with_matching_sign_and_both_prefixes(self):
        for answer, same, different in [
            ("12 V/m", "12V/m、１２ V ／ m、12 V/ m、12V /m",
             "12 v/m、−12 V/m、- 12 V/m、2.12 V/m、12 V/m²、12 V/m/s、12 V/m·h、12 mV/m、12 V/mm"),
            ("−12 mV/cm", "- 12㎷ /cm、−12mV/cm", "12mV/cm、−12 MV/cm、−12mV/m、−12 mV/cm^2"),
            ("12 μV/μm", "12µV / µm、12㎶/㎛", "12 μV/mm、12 mV/μm、12 μV/μm³"),
            ("V/m", "V /m、V/ m", "v/m、kV/m、V/mm、V/m²、V / m / s")
        ]:
            raw = "{{c3::" + answer + "}} 再见 " + same + "。另见 " + different
            marked = "、".join("{{c3::" + part + "}}" for part in same.split("、"))
            with self.subTest(answer=answer):
                self.assertEqual(fill_repeated_clozes(raw), (raw.replace(same, marked), same.count("、") + 1, 0))
                preview, warning = cloze_preview(raw)
                self.assertTrue(preview.endswith(different))
                self.assertNotIn(same, preview)
                self.assertIn("未挖空", warning)

    def test_scientific_readings_require_the_complete_coefficient_power_and_unit(self):
        for answer, same, different in (
                ("5.0 × 10⁻³ mV", "5.0×10⁻³mV、５．０ x １０^−３㎷",
                 "5.0 × 10⁻³ MV、5.0 × 10⁻³ mV/s、-5.0 × 10⁻³ mV、− 5.0 × 10⁻³ mV、5 × 10⁻³ mV"),
                ("5.0x10^-3 V/m", "5.0 ×10⁻³ V /m、5.0 X 10 ^ - 3V/ m",
                 "5.0x10^-3 v/m、5.0x10^-3 V/m²、5.0x10^-3 V/mm、5.0x1003 V/m、5.0x10^3 V/m"),
                ("−5 × 10⁺² μA", "- 5x10^+2µA、−5×10⁺²㎂", "5 × 10⁺² μA、−5 × 10⁻² μA、−5 × 10⁺² μA s⁻¹"),
                ("10⁻³ V/m", "10^-3V/m、10⁻³ V / m", "5 × 10⁻³ V/m、3×10⁻³ V/m、−10⁻³ V/m、10⁻³ V/m²"),
                ("10⁻³", "10^-3、10⁻³", "2×10⁻³、2 × 10⁻³、10⁻³⁴、10^-34、10^-3.4、10³、1003")):
            prefix = "{{c4::" + answer + "}} 参照 "
            raw = prefix + same + "。另见 " + different
            marked = "、".join("{{c4::" + part + "}}" for part in same.split("、"))
            with self.subTest(answer=answer):
                self.assertEqual(fill_repeated_clozes(raw), (prefix + marked + "。另见 " + different, 2, 0))
                self.assertEqual(cloze_preview(raw)[0], "［…］ 参照 ［…］、［…］。另见 " + different)
        raw = "{{c1::10⁻³}}，1 − 10⁻³ 和 − 10⁻³"
        self.assertEqual(fill_repeated_clozes(raw), ("{{c1::10⁻³}}，1 − {{c1::10⁻³}} 和 − 10⁻³", 1, 0))

    def test_scientific_hint_and_other_numbers_share_the_preview_rules(self):
        answer = "{{c3::5.0 × 10⁻³ mV}}"
        self.assertEqual(remove_revealing_hints("{{c3::5.0 × 10⁻³ mV::同5.0x10^-3㎷}}"), (answer, 1))
        self.assertIn("相邻文字", cloze_preview(answer + " 与 5.0x{{c5::10^-3}}㎷")[1])
        raw = answer + " 与 {{c5::5.0x10^-3㎷}}，5.0 x 10⁻³mV"
        self.assertIn("不同编号有相同答案", cloze_preview(raw)[1])
        self.assertEqual(fill_repeated_clozes(raw), (raw, 0, 1))

    def test_grouped_digits_match_only_complete_readings_and_keep_the_printed_spacing(self):
        raw = "标称 {{c2::3 000 m::３０００ｍ}}，3000m、３\u202f０００m、3 000 M、3 000 m/s、13 000 m"
        front, warning = cloze_preview(raw)
        self.assertEqual(front, "标称 ［…］，［…］、［…］、3 000 M、3 000 m/s、13 000 m")
        self.assertIn("未挖空", warning)
        self.assertIn("同号", warning)
        cleaned, removed = remove_revealing_hints(raw)
        self.assertEqual((removed, cleaned), (1, raw.replace("::３０００ｍ", "")))
        filled, count, skipped = fill_repeated_clozes(cleaned)
        self.assertEqual((count, skipped), (2, 0))
        self.assertIn("{{c2::3000m}}、{{c2::３\u202f０００m}}", filled)
        self.assertEqual(reveal_cloze(filled), reveal_cloze(raw))
        self.assertEqual(cloze_warning(filled), "")
        for plain, grouped in (("1000000", "１ ０００ ０００"), ("-12000.5kg", "− 12\u00a0000.5 ㎏"),
                               ("3000MW", "3\u2009000 MW"), ("1234,56", "1 234,56")):
            text = "{{c3::" + plain + "}} 与 {{c4::" + grouped + "}}，另有 " + grouped
            self.assertIn("不同编号", cloze_warning(text))
            self.assertEqual(fill_repeated_clozes(text), (text, 0, 1))

    def test_group_boundaries_do_not_turn_part_of_a_larger_reading_into_a_new_answer(self):
        for answer, others in (("3", "3 000、３\u2009０００、3 000.5 kg、3 x 10^4"),
                               ("100", "100 000、3\u202f100、12 003 100V、100 001,01"),
                               ("100 m", "3 100 m、11 100m、3\u3000100m"),
                               ("100 000", "1 100 000、100 000 000"),
                               ("3000", "30 00、3\n000、3 000/5、3 000 × 10²、3.000、3,000")):
            text = "{{c1::" + answer + "}}，" + others
            self.assertEqual(cloze_preview(text), ("［…］，" + others, ""))
            self.assertEqual(fill_repeated_clozes(text), (text, 0, 0))
        text = "{{c2::100 m}} 和 {{c1::3}}，2026 100m、3 ４、3 × 4"
        self.assertEqual(fill_repeated_clozes(text),
                         ("{{c2::100 m}} 和 {{c1::3}}，2026 {{c2::100m}}、{{c1::3}} ４、{{c1::3}} × 4", 3, 0))

    def test_repeats_skip_parts_of_fractions_scientific_notation_and_unit_products(self):
        for value, rest in (
                ("3", "3/4、1 / 3、1／3、3 ∕ 2、3⁄5、1.1/3V、3 × 10²、3*10^4、3 × 10 ** 4、3**2、10^{3}、3 1/2"),
                ("−3", "1/-3、1/− 3、−3/4、−3 × 10²、10^(-3)"), ("1/3", "1/3.5、11/3、-1/3、0.1/3、1/30、2 1/3"),
                ("3 m", "1/3 m、1 ／ 3m、3m s⁻¹、3m s^-1、3m s^(-2)、3 m * s、3 m **2"),
                ("3 mg", "1 / 3 mg、3mg kg⁻¹、3 mg kg^-1、3 mg·kg⁻¹、3mg/kg"), ("s", "3 m * s、3 m s⁻¹"),
                ("kg", "3 kg m/s²、3kg m⁻²、3 kg*m、3 kg m ^ 2")):
            raw = "{{c1::" + value + "}}，" + rest
            self.assertEqual(cloze_preview(raw), ("［…］，" + rest, ""))
            self.assertEqual(fill_repeated_clozes(raw), (raw, 0, 0))
        normal = "{{c1::3}} 和 {{c4::3 V}}，6 ÷ 3、3 × 4、3 V / 4 V"
        self.assertEqual(fill_repeated_clozes(normal),
                         ("{{c1::3}} 和 {{c4::3 V}}，6 ÷ {{c1::3}}、{{c1::3}} × 4、{{c4::3 V}} / 4 V", 3, 0))

    def test_printed_units_match_in_both_directions_without_swallowing_half_a_unit(self):
        from core.cloze import PRINTED_UNITS

        for printed, unit in PRINTED_UNITS.items():
            for one, other in ((unit, printed), (printed, unit)):
                with self.subTest(one=one, other=other):
                    raw = "{{c3::5 " + one + "}}，读数5" + other
                    self.assertEqual(cloze_preview(raw)[0], "［…］，读数［…］")
                    self.assertEqual(fill_repeated_clozes(raw),
                                     (raw.replace("读数5" + other, "读数{{c3::5" + other + "}}"), 1, 0))
        for value, rest in (("m", "3㎡、3㎥、3㎧"), ("mm", "3㎟、3㎣"), ("MW", "3㎽、3㎿·h"),
                            ("5 m/s", "5㎨"), ("²", "㎡、㎟"), ("/", "㎧、㎨"), ("kg", "X3㎏、4㎏/㎥")):
            raw = "{{c1::" + value + "}} 和 " + rest
            self.assertEqual(cloze_preview(raw), ("［…］ 和 " + rest, ""))
            self.assertEqual(fill_repeated_clozes(raw), (raw, 0, 0))

    def test_charge_readings_preserve_case_prefix_temperature_and_original_spelling(self):
        from core.cloze import fill_blanks, moved_cloze_answers, previous_blank_fronts

        for answer, repeat, others in (
                ("10 nC", "10nC", "10NC、10 nc、10°C、110 nC、10 nC/s"),
                ("−10 μC", "-10µC", "−10mC、10 µC、-10µc、-10 µC²"),
                ("1.6 × 10⁻¹⁹ C", "1.6x10^-19C", "1.6x10^19C、1.6x10^-19°C、1.6x10^-19c"),
                ("10 pC", "10pC", "10 PC、10PC、10pc、X10pC"),
                ("10 C", "10C", "10°C、10℃、10c、10mC、10C/s、10 C++"),
                ("3 mC ±0.1 mC", "3mC±0.1mC", "3mC±0.1C、3 mC ±0.1 MC")):
            with self.subTest(answer=answer):
                original = "{{c2::" + answer + "}}"
                source = original + " 与 " + repeat + "，另有 " + others
                self.assertEqual(cloze_preview(source)[0], "［…］ 与 ［…］，另有 " + others)
                self.assertEqual(fill_repeated_clozes(source),
                                 (original + " 与 {{c2::" + repeat + "}}，另有 " + others, 1, 0))
                new, _ = fill_blanks("甲 ___，乙 ___", "、".join((answer, repeat)))
                self.assertEqual(new, "甲 {{c1::" + answer + "}}，乙 {{c1::" + repeat + "}}")
        mixed, _ = fill_blanks("甲 ___，乙 ___，丙 ___，丁 ___", "10 nC、10nC、12 μH、12μH")
        self.assertIn("甲 {{c1::10 nC}}，乙 {{c2::10nC}}，丙 {{c3::12 μH}}，丁 {{c3::12μH}}",
                      list(previous_blank_fronts(mixed)))
        for unit in ("PC", "MC", "nc", "°C", "µC", "C"):
            self.assertFalse(moved_cloze_answers("甲 {{c1::10 pC}}，乙 {{c5::20 pC}}",
                                                 "甲 {{c1::20" + unit + "}}，乙 {{c5::10" + unit + "}}"))
        for value in ("C", "F", "10"):
            raw = "{{c1::" + value + "}} 以及 10C++、10C#、12°C、12° C、20°\u202fF、20 ° F"
            self.assertEqual(fill_repeated_clozes(raw), (raw, 0, 0))

    def test_inductance_and_signal_level_keep_scale_and_grouping_across_repeat_edits(self):
        from core.cloze import fill_blanks, moved_cloze_answers, previous_blank_fronts
        for value, same, other in (("12 μH", "12µH", "12pH"), ("3 mH", "3mH", "3 MH"),
                                   ("12 pH", "12pH", "12 PH"), ("−3.5 dBm", "-3.5dBm", "-3.5 dB")):
            original = "{{c2::" + value + "}}"
            source = original + " 与 " + same + "，另有 " + other
            self.assertEqual(cloze_preview(source)[0], "［…］ 与 ［…］，另有 " + other)
            self.assertEqual(fill_repeated_clozes(source),
                             (original + " 与 {{c2::" + same + "}}，另有 " + other, 1, 0))
            new, _ = fill_blanks("甲 ___，乙 ___，丙 ___", "、".join((value, same, other)))
            self.assertEqual(new, "甲 {{c1::" + value + "}}，乙 {{c1::" + same + "}}，丙 {{c2::" + other + "}}")
        old = "线圈 {{c2::12 μH}} 和 {{c5::24 μH}}"
        self.assertTrue(moved_cloze_answers(old, "线圈 {{c2::24μH}} 和 {{c5::12μH}}"))
        self.assertFalse(moved_cloze_answers(old, "线圈 {{c5::24μH}} 和 {{c2::12μH}}"))
        new, _ = fill_blanks("次序 ___、___、___、___", "12 μH、12μH、2 mV ±5%、2mV±5%")
        self.assertIn("次序 {{c1::12 μH}}、{{c2::12μH}}、{{c3::2 mV ±5%}}、{{c3::2mV±5%}}",
                      list(previous_blank_fronts(new)))

    def test_small_unit_prefixes_keep_their_case_with_or_without_a_printed_unit(self):
        for symbol, printed, other in (("nm", "㎚", "Nm、3 nM、3 nm²"), ("nA", "㎁", "NA、3 μA"),
                                       ("pF", "㎊", "PF、3 nF"), ("Pa", "㎩", "pA、3㎀")):
            raw = "{{c1::3 " + symbol + "}}，3" + printed + "，3" + symbol + "，3 " + other
            self.assertEqual(cloze_preview(raw)[0], "［…］，［…］，［…］，3 " + other)
            self.assertEqual(fill_repeated_clozes(raw)[0], "{{c1::3 " + symbol + "}}，{{c1::3" + printed
                             + "}}，{{c1::3" + symbol + "}}，3 " + other)

    def test_printed_measurements_keep_original_spelling_and_detect_hints_and_shared_numbers(self):
        raw = "读数{{c2::3 mg/L::3㎎／L}}和{{c3::㎡::㎥}}，3㎎／L、3㎎/mL、4\u200bm² 及 5㎥"
        self.assertEqual(cloze_preview(raw)[0], "读数［…］和［…］，［…］、3㎎/mL、4\u200b［…］ 及 5㎥")
        cleaned, removed = remove_revealing_hints(raw)
        self.assertEqual((cleaned, removed), (raw.replace("::3㎎／L", ""), 1))
        filled, count, skipped = fill_repeated_clozes(cleaned)
        self.assertEqual((count, skipped), (2, 0))
        self.assertEqual(reveal_cloze(filled), reveal_cloze(raw))
        self.assertIn("{{c2::3㎎／L}}、3㎎/mL、4\u200b{{c3::m²}}", filled)
        other = "{{c1::12 m²}} 和 {{c4::12㎡}} 另有 12ｍ²"
        self.assertIn("不同编号", cloze_warning(other))
        self.assertEqual(fill_repeated_clozes(other), (other, 0, 1))

    def test_energy_capacity_and_data_units_keep_case_and_restore_spacing(self):
        for symbol, printed, other in (("MWh", "ＭＷ · ｈ", "mWh"), ("mAh", "mA h", "MAh"),
                                       ("µAh", "μA⋅h", "mAh"), ("MJ", "ＭＪ", "mJ"), ("MN", "ＭＮ", "mN"),
                                       ("µF", "μF", "mF"), ("MB", "ＭＢ", "Mb"), ("MB/s", "MB / s", "Mb/s"),
                                       ("Mbps", "Ｍｂｐｓ", "MBps"), ("mW/m²", "mW / m ²", "MW/m²")):
            with self.subTest(symbol=symbol):
                for number, next_number in (("", "3"), ("5 ", "5")):
                    raw = "{{c3::" + number + symbol + "}}，" + next_number + printed + "，" + next_number + other
                    repeat = (next_number if number else "") + printed
                    front = "［…］，" + ("" if number else next_number) + "［…］，" + next_number + other
                    self.assertEqual(cloze_preview(raw)[0], front)
                    self.assertEqual(fill_repeated_clozes(raw), (raw.replace(repeat, "{{c3::" + repeat + "}}"), 1, 0))
                text = "比较 ___ 和 ___ 与 ___ 答案：" + "、".join((symbol, printed, other))
                [note], _ = generate_batch([], ["cloze"], text=text)
                self.assertEqual(note.front, "比较 {{c1::" + symbol + "}} 和 {{c1::" + printed + "}} 与 {{c2::" + other + "}}")

    def test_unit_matches_do_not_take_only_a_piece_of_a_larger_unit_or_rate(self):
        for value, rest in (("MW", "5MWh、5MW h、5MW·h、5MW ⋅ h、5ＭＷ/m²"), ("A", "4Ah、4A h、4A·h"),
                            ("3 MW", "3MW h、3MW·h、3ＭＷ / m²"), ("h", "3MW h、3MW·h、3ＭＷ ∙ h、9 mA h"),
                            ("MWh", "X3MWh、4kWh、4MW·h/m²、4MW、4mW h"), ("MB", "3Mb、3MB/s、4MBps、3MiB")):
            raw = "{{c1::" + value + "}} 对 " + rest
            self.assertEqual(cloze_preview(raw), ("［…］ 对 " + rest, ""))
            self.assertEqual(fill_repeated_clozes(raw), (raw, 0, 0))

    def test_standalone_unit_variants_and_longer_readings(self):
        for unit, repeated, other in (("µm", "μm", "mm"), ("℃", "° C", "°F"),
                                      ("mg/L", "ｍｇ／ L", "Mg/L"), ("m/s²", "m / s ²", "m/s"),
                                      ("kg/m³", "kg / m ³", "kg/m3"), ("MHz", "ＭHz", "mHz")):
            raw = "{{c3::" + unit + "}}，3" + repeated + "，3 " + other
            self.assertEqual(cloze_preview(raw)[0], "［…］，3［…］，3 " + other)
            self.assertEqual(fill_repeated_clozes(raw), (raw.replace(repeated, "{{c3::" + repeated + "}}"), 1, 0))
        for value, rest in (("m", "3m³、3mm、3μm、kg / m、3m/ s、3m²、3m·s"),
                            ("m³", "12 kg/m³"), ("s", "3 m / s、3 ms"), ("L", "3 mg/L"),
                            ("3 m", "3 m⁴、3m⁻²、3 m ^(-1)、3 m ∕ (s²)、3 m⋅µs、3 m × s"),
                            ("3 mg", "3 mg⋅L⁻¹"), ("3", "3²、3⁵、3⁻²、3^4")):
            raw = "{{c1::" + value + "}} 和 " + rest
            self.assertEqual(cloze_preview(raw), ("［…］ 和 " + rest, ""))
            self.assertEqual(fill_repeated_clozes(raw), (raw, 0, 0))

    def test_scanned_compound_units_keep_original_spacing_and_the_correct_power(self):
        source = "车速{{c4::36 km/h::36km / h}}，标牌36km／ h。加速度{{c2::12 m/ s²}}，另记12m / s ²。"
        front, warning = cloze_preview(source)
        self.assertEqual(front, "车速［…］，标牌［…］。加速度［…］，另记［…］。")
        self.assertIn("未挖空", warning)
        self.assertIn("同号", warning)
        text, removed = remove_revealing_hints(source)
        self.assertEqual(removed, 1)
        fixed, count, skipped = fill_repeated_clozes(text)
        self.assertEqual((count, skipped), (2, 0))
        self.assertIn("{{c4::36km／ h}}", fixed)
        self.assertIn("{{c2::12m / s ²}}", fixed)
        self.assertEqual(reveal_cloze(fixed), reveal_cloze(source))
        self.assertEqual(cloze_warning(fixed), "")
        self.assertIn("不同编号", cloze_warning("{{c1::12m/ s}} 和 {{c2::12 m / s}}"))
        self.assertIn("相邻文字", cloze_warning("{{c1::12m/s}} 和 12m / {{c2::s}}"))
        other = "{{c1::12 m/ s}} 和 12 m / s ²、12 m / s2、12m/ s / h、12 m/\ns、12 m/ S"
        self.assertEqual(cloze_warning(other), "")
        self.assertEqual(fill_repeated_clozes(other), (other, 0, 0))

    def test_grouped_repeat_patterns_keep_longest_matches_and_independent_boundaries(self):
        raw = ("{{c3::3}}、{{c5::3 kg}}、{{c7::3 kg/m³}}、{{c9::3.5 kg}}、{{c8::13}}。"
               "另有3kg/m³、3.5kg、3kg、3、13、3.05kg、13.5、-3kg和A3。")
        fixed, count, skipped = fill_repeated_clozes(raw)
        self.assertEqual((count, skipped), (5, 0))
        self.assertEqual(fixed.split("另有")[1],
                         "{{c7::3kg/m³}}、{{c9::3.5kg}}、{{c5::3kg}}、{{c3::3}}、{{c8::13}}、3.05kg、13.5、-3kg和A3。")
        self.assertEqual(reveal_cloze(fixed), reveal_cloze(raw))
        self.assertEqual(cloze_preview(raw)[0].count("［…］"), 10)

    def test_density_and_concentration_repeats_preserve_scaled_units_and_numbering(self):
        raw = "密度{{c4::1 g/cm³::1g／cm ³}}，即1g /cm³，另记{{c2::15 µg/μL}}和15μg/ µL。"
        card, note, preview = self.marked_note(raw)
        expected = "密度［…］，即［…］，另记［…］和［…］。"
        self.assertEqual(note.fields[0], raw)
        self.assertEqual(card.plain_sides(), (expected, reveal_cloze(raw)))
        self.assertEqual(preview["front"], expected)
        self.assertEqual(preview["card_count"], 2)
        self.assertIn("同号", preview["cloze_warning"])
        self.assertIn("未挖空", preview["cloze_warning"])
        cleaned, removed = remove_revealing_hints(raw)
        fixed, filled, skipped = fill_repeated_clozes(cleaned)
        self.assertEqual((removed, filled, skipped), (1, 2, 0))
        self.assertIn("{{c4::1g /cm³}}", fixed)
        self.assertIn("{{c2::15μg/ µL}}", fixed)
        self.assertEqual(reveal_cloze(fixed), reveal_cloze(raw))
        self.assertEqual(cloze_warning(fixed), "")
        self.assertIn("不同编号", cloze_warning("{{c1::1 kg/m3}}或{{c2::1kg / m3}}"))
        self.assertIn("相邻文字", cloze_warning("{{c1::15 mg/L}}和15mg / {{c2::L}}"))
        other = "{{c1::15 mg/L}}和15 Mg/L、15 mg/l、15 mg/mL、15mg/L/h、-15mg/L、115mg/L"
        self.assertEqual(cloze_warning(other), "")
        self.assertEqual(fill_repeated_clozes(other), (other, 0, 0))

    def test_equivalent_minus_temperature_and_micro_signs_do_not_give_away_a_reading(self):
        pairs = [("−35", "-35"), ("−3.5 V", "-3.5V"), ("−5 ℃", "－５°C"), ("20℉", "20 °F"),
                 ("−5 ℃", "-5 ° C"), ("20℉", "20° F"), ("−5 ℃", "- 5 °C"), ("-35", "−\u2009 35"),
                 ("-3.5 V", "－　３．５Ｖ"), ("+5 V", "＋ 5V"), ("±1 μg/μL", "± 1µg / µL"),
                 ("13 µm", "13 μm"), ("-20 μA", "−20µA"), ("−1µm²", "-1 μm ²"), ("−1,5", "-1,5")]
        for left, right in pairs:
            for answer, repeated in ((left, right), (right, left)):
                with self.subTest(answer=answer):
                    raw = "读数{{c2::" + answer + "::" + repeated + "}}，标牌" + repeated + "。"
                    front, warning = cloze_preview(raw)
                    self.assertEqual(front, "读数［…］，标牌［…］。")
                    self.assertIn("同号", warning)
                    self.assertIn("未挖空", warning)
                    original, removed = remove_revealing_hints(raw)
                    updated, count, skipped = fill_repeated_clozes(original)
                    self.assertEqual((removed, count, skipped), (1, 1, 0))
                    self.assertEqual(reveal_cloze(updated), reveal_cloze(raw))
                    self.assertEqual(cloze_warning(updated), "")
                    marked = "{{c2::" + answer + "}}和{{c1::" + repeated + "}}，另有" + answer
                    self.assertIn("不同编号", cloze_warning(marked))
                    self.assertEqual(fill_repeated_clozes(marked), (marked, 0, 1))
        for value in ("5°C", "+5℃", "−5°F", "−5°c", "15−5℃", "-5.2℃", "1.5℃", "-5℃/h", "-5°\nC"):
            text = "{{c2::−5 ℃}}，" + value
            self.assertEqual(cloze_warning(text), "")
            self.assertEqual(fill_repeated_clozes(text), (text, 0, 0))
        for other in ("10 mm", "10 Mm", "10um", "10μm²"):
            self.assertEqual(cloze_warning("{{c2::10µm}}，" + other), "")

    def test_separated_signs_do_not_mix_up_readings_or_take_a_subtraction_sign(self):
        raw = "{{c2::3 V}}，其他读数− 3V、+　３ Ｖ、±3V、±  3V。"
        self.assertEqual(cloze_preview(raw), ("［…］，其他读数− 3V、+　３ Ｖ、±3V、±  3V。", ""))
        self.assertEqual(fill_repeated_clozes(raw), (raw, 0, 0))
        self.assertEqual(cloze_preview("C++ 20 对 {{c1::20}}")[0], "C++ ［…］ 对 ［…］")
        both = "{{c1::−3}} 与 {{c2::3}}，计算 5 − 3，温度 − 3"
        expected = "{{c1::−3}} 与 {{c2::3}}，计算 5 − {{c2::3}}，温度 {{c1::− 3}}"
        self.assertEqual(fill_repeated_clozes(both), (expected, 2, 0))
        for left in ("15", "(12+3)", "x", "{{c3::5}}"):
            text = "{{c2::−3}}，计算 " + left + " − 3"
            self.assertEqual(cloze_warning(text), "")
            self.assertEqual(fill_repeated_clozes(text), (text, 0, 0))
            text = text.replace("::−3", "::3")
            self.assertEqual(fill_repeated_clozes(text), (text[:-1] + "{{c2::3}}", 1, 0))

    def test_standalone_numbers_can_repeat_before_units_but_not_inside_a_different_reading(self):
        text = "电压{{c2::3::3V}} V，铭牌 ３Ｖ、13V、3.25V、-3V，备用 3 mV。"
        self.assertEqual(cloze_preview(text)[0], "电压［…］ V，铭牌 ［…］Ｖ、13V、3.25V、-3V，备用 ［…］ mV。")
        clean, removed = remove_revealing_hints(text)
        self.assertEqual(removed, 1)
        fixed = "电压{{c2::3}} V，铭牌 {{c2::３}}Ｖ、13V、3.25V、-3V，备用 {{c2::3}} mV。"
        self.assertEqual(fill_repeated_clozes(clean), (fixed, 2, 0))
        self.assertEqual(cloze_warning(fixed), "")
        disjoint = "{{c1::15::15.25}}、{{c2::25}} 比较 15.25、15,000、0.15、.25、X15V、15mmol。"
        self.assertEqual(cloze_warning(disjoint), "")
        self.assertEqual(remove_revealing_hints(disjoint), (disjoint, 0))
        self.assertEqual(fill_repeated_clozes(disjoint), (disjoint, 0, 0))
        signed = "{{c3::-2.5}} km 与 -2.5km、2.5km"
        self.assertEqual(fill_repeated_clozes(signed), ("{{c3::-2.5}} km 与 {{c3::-2.5}}km、2.5km", 1, 0))

    def test_width_variants_are_checked_without_rewriting_units_or_word_boundaries(self):
        raw = "式子{{c4::Ｈ２Ｏ::H2O}}，H２o / {{c2::12}} Ａ12Ｂ １２｜{{c7::A}} ａ Ａ"
        expected = "式子［…］，［…］ / ［…］ Ａ12Ｂ ［…］｜［…］ ａ ［…］"
        card, note, preview = self.marked_note(raw)
        self.assertEqual(note.fields[0], raw)
        self.assertEqual(card.plain_sides(), (expected, reveal_cloze(raw)))
        self.assertEqual(preview["front"], expected)
        self.assertIn("提示与同号", preview["cloze_warning"])
        fixed, removed = remove_revealing_hints(raw)
        self.assertEqual(removed, 1)
        filled, count, skipped = fill_repeated_clozes(fixed)
        self.assertEqual((count, skipped), (3, 0))
        self.assertEqual(filled, "式子{{c4::Ｈ２Ｏ}}，{{c4::H２o}} / {{c2::12}} Ａ12Ｂ {{c2::１２}}｜"
                                 "{{c7::A}} ａ {{c7::Ａ}}")
        self.assertEqual(reveal_cloze(filled), reveal_cloze(raw))
        self.assertEqual(cloze_warning(filled), "")
        conflict = "{{c1::C++}} {{c2::Ｃ＋＋}} c＋+"
        self.assertIn("不同编号", cloze_warning(conflict))
        self.assertEqual(fill_repeated_clozes(conflict), (conflict, 0, 1))
        self.assertIn("相邻文字", cloze_warning("{{c1::New York}} New {{c2::Ｙｏｒｋ City}}"))
        self.assertEqual(cloze_preview("{{c1::m²}} m2 {{c2::①}} 1"), ("［…］ m2 ［…］ 1", ""))

    def test_invisible_layout_characters_cannot_reveal_a_repeat_or_rewrite_the_source(self):
        for gap in ("\u200b", "\u2060", "\ufeff", "\u00ad", "\u061c", "\u200e", "\u200f",
                    "\u202a", "\u202b", "\u202c", "\u202d", "\u202e", "\u2066", "\u2067", "\u2068", "\u2069"):
            with self.subTest(gap=ascii(gap)):
                raw = "{{c4::北" + gap + "京::北京}} 中文北京 {{c2::New York}} ＮＥ" + gap + "Ｗ  York"
                card, note, preview = self.marked_note(raw)
                self.assertEqual(note.fields[0], raw)
                self.assertEqual(preview["front"], "［…］ 中文［…］ ［…］ ［…］")
                self.assertIn("未挖空", preview["cloze_warning"])
                self.assertIn("提示与同号", preview["cloze_warning"])
                fixed, removed = remove_revealing_hints(raw)
                self.assertEqual(removed, 1)
                filled, count, skipped = fill_repeated_clozes(fixed)
                self.assertEqual((count, skipped), (2, 0))
                self.assertIn("中文{{c4::北京}}", filled)
                self.assertIn("{{c2::ＮＥ" + gap + "Ｗ  York}}", filled)
                self.assertEqual(reveal_cloze(filled), reveal_cloze(raw))
                self.assertEqual(cloze_warning(filled), "")
                self.assertIn("不同编号", cloze_warning("{{c2::北京}}与{{c4::北" + gap + "京}}"))
                self.assertIn("相邻文字", cloze_warning("{{c2::北京}} {{c4::北" + gap + "}}京"))
                self.assertEqual(cloze_preview("{{c1::cat}} cat" + gap + "egory")[1], "")
                word = "cafe" + gap + "\u0301"
                phrase = "{{c1::Café}} / " + word + " / CAFÉ"
                self.assertEqual(fill_repeated_clozes(phrase), ("{{c1::Café}} / {{c1::" + word + "}} / {{c1::CAFÉ}}", 2, 0))
        self.assertEqual(cloze_preview("{{c1::👩‍💻}} 👩💻"), ("［…］ 👩💻", ""))

    def test_printed_english_variants_keep_word_boundaries_and_original_offsets(self):
        for answer, variant in [("office", "oﬃce"), ("oﬀer", "offer"), ("ﬁle", "FILE"),
                                ("flow", "ﬂow"), ("waﬄe", "waffle"), ("lost", "loﬆ"),
                                ("don't", "don’t"), ("ﬁrst‐class", "FIRST‑CLASS")]:
            with self.subTest(variant=variant):
                raw = "{{c3::" + answer + "::" + variant + "}} 看 " + variant + "。"
                front, warning = cloze_preview(raw)
                self.assertEqual(front, "［…］ 看 ［…］。")
                self.assertIn("未挖空", warning)
                self.assertIn("提示与同号", warning)
                fixed, count = remove_revealing_hints(raw)
                self.assertEqual(count, 1)
                self.assertEqual(fill_repeated_clozes(fixed),
                                 ("{{c3::" + answer + "}} 看 {{c3::" + variant + "}}。", 1, 0))
        # 连字多出的两个字母与排版字符、重音合成抵消，不能用转换后的下标切原文。
        sentence = "{{c2::office}} 与 {{c5::café}} 读 oﬃce 和 cafe\u200b\u0301。"
        self.assertEqual(fill_repeated_clozes(sentence),
                         ("{{c2::office}} 与 {{c5::café}} 读 {{c2::oﬃce}} 和 {{c5::cafe\u200b\u0301}}。", 2, 0))
        self.assertIn("不同编号", cloze_warning("{{c1::lost}} 和 {{c3::loﬅ}}"))
        self.assertIn("相邻文字", cloze_warning("{{c1::office}} 或 o{{c3::ﬃce desk}}"))
        self.assertIn("相邻文字", cloze_warning("{{c1::don't}} don’{{c2::t show}}"))
        self.assertIn("相邻文字", cloze_warning("{{c1::first-class}} ﬁrst‑{{c2::class ticket}}"))
        raw = "{{c1::off}} oﬃce {{c3::file}} ﬁles {{c2::3 m²}} 3 m2 {{c4::A-B}} A−B"
        self.assertEqual(cloze_preview(raw), ("［…］ oﬃce ［…］ ﬁles ［…］ 3 m2 ［…］ A−B", ""))
        self.assertEqual(fill_repeated_clozes(raw), (raw, 0, 0))

    def test_warning_finds_repeated_answers_and_visible_hints_without_disclosing_them(self):
        for text in ["{{c1::Paris}}和{{c1::Paris}}", "{{c1::巴黎::城市}}和{{c3::罗马::城市}}",
                     "{{c2::甲::乙}}和{{c5::乙}}"]:
            self.assertEqual(cloze_warning(text), "")
        text = "{{c1::Paris}}和{{c3:: PARIS ::首都}}以及{{c3::首都}}"
        message = cloze_warning(text)
        self.assertIn("不同编号", message)
        self.assertIn("提示与同号", message)
        self.assertNotIn("paris", message.lower())
        self.assertNotIn("首都", message)

    def test_another_number_can_reveal_an_answer_across_a_blank_boundary(self):
        for text, leaked in [
            ("{{c1::New York}} in NEW\u00a0{{c2::York City}}", "NEW\u00a0York"),
            ("{{c1::苹果}}在苹{{c7::果园}}中", "苹果"),
            ("{{c1::宏观经济}}与{{c2::微观宏观}}经济", "宏观经济"),
            ("{{c1::Apple}} in {{c2::Green Ap}}{{c3::ple juice}}", "Apple"),
        ]:
            with self.subTest(text=text):
                card, note, preview = self.marked_note(text)
                self.assertIn("其他编号", preview["cloze_warning"])
                self.assertNotIn(leaked, str(preview))
                self.assertEqual(note.fields[0], text)
                self.assertEqual(fill_repeated_clozes(text), (text, 0, 0))
                side = review_side(dict(type="cloze", original_front=text, edit={"front": card.front, "back": ""}))
                self.assertIn(leaked, side["question"])
        for text in ("{{c1::cat}} and c{{c2::ategory}}", "{{c1::苹果}}在苹{{c1::果园}}和{{c3::城市}}",
                     "{{c1::Paris}} from Pa{{c3::risotto}}", "{{c1::甲乙}}和甲{{c2::其他::乙}}"):
            self.assertEqual(cloze_warning(text), "")
        self.assertNotIn("其他编号", cloze_warning("{{c1::苹果}}和{{c2::梨}}都是水果，如苹果"))

    def test_hints_only_reveal_answers_hidden_on_the_same_card(self):
        original = "{{c2::Paris::city: PARIS}}和{{c2::Claire::Paris, France}} / {{c4::Berlin::Paris}}"
        clean = "{{c2::Paris}}和{{c2::Claire}} / {{c4::Berlin::Paris}}"
        self.assertIn("提示与同号", cloze_warning(original))
        self.assertEqual(remove_revealing_hints(original), (clean, 2))
        self.assertEqual(cloze_warning(clean), "")
        self.assertEqual(remove_revealing_hints("{{c7::β::使用β系数}}"), ("{{c7::β}}", 1))
        for text in ["{{c1::cat::category}}", "{{c1::A::a letter}}", "{{c1::A}} + {{c3::a letter}}",
                     "{{c1::北京}}与{{c1::北京市}}", "{{c1::cat}} / {{c2::category}}"]:
            self.assertEqual(remove_revealing_hints(text), (text, 0))
            self.assertEqual(cloze_warning(text), "")
        other = "{{c1::Paris}} / {{c3::New PARIS}}"
        self.assertIn("其他编号", cloze_warning(other))
        self.assertEqual(remove_revealing_hints(other), (other, 0))
        with self.assertRaises(ValueError):
            remove_revealing_hints("{{c1::Paris::Paris}} {{c2::broken")

    def test_repeated_words_share_a_number_but_single_letter_variables_remain_distinct(self):
        text = "重复___与___，再比较___和___。答案：Café、CAFE\u0301、A、a"
        [note], _ = generate_batch([], ["cloze"], text=text)
        self.assertEqual(note.front, "重复{{c1::Café}}与{{c1::CAFÉ}}，再比较{{c2::A}}和{{c3::a}}。")
        self.assertEqual(cloze_warning(note.front), "")
        raw = "{{c3::A}} and {{c5::a}} with A and a"
        updated, count, skipped = fill_repeated_clozes(raw)
        self.assertEqual((count, skipped), (2, 0))
        self.assertEqual(updated, "{{c3::A}} and {{c5::a}} with {{c3::A}} and {{c5::a}}")
        self.assertEqual(cloze_warning(updated), "")
        explicit = "{{c1::Paris}} and {{c4::PARIS}}"
        [manual], _ = generate_batch([], ["cloze"], text=explicit)
        self.assertEqual(manual.front, explicit)
        self.assertIn("不同编号", cloze_warning(manual.front))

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
        for bad in ("{c1::乙}", "｛｛c1::乙｝｝", "｛ｃ１：：乙｝", "{{c1::乙}}}", "{{{c1::乙}}",
                    "{c1\u20601::乙}", "{{\u200bc1::乙}}", "{{c\u20601::乙}}", "{\ufeffc1:\u200b:乙}", "{{c1::\u200b::乙}}",
                    "{{c1::\u061c::乙}}", "{{c\u061c1::乙}}"):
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

    def test_prior_unit_blanks_only_try_one_lost_group_or_basic_with_complete_numeric_readings(self):
        from core.cloze import prior_unit_blanks, reveal_cloze

        def variants(line, extra=""):
            return list(prior_unit_blanks(line, extra or reveal_cloze(line)))

        item = "电流 {{c1::10}} mA"
        self.assertEqual(variants(item), [("qa", ("电流 ___mA", "10"))])
        self.assertLessEqual(len(variants("、".join([item] * 4))), 40)
        same = variants(item + " 与 {{c1::10}} mA", "解析：数值相同")
        self.assertIn(("cloze", ("电流 ___mA 与 {{c1::10、10}} mA", "解析：数值相同")), same)
        self.assertNotIn("qa", {kind for kind, _ in same})
        for value in (item * 5, item + "甲" * 1024, "探头 {{c1::10}} µA", "型号 {{c1::10}} ABC",
                      "电流 {{c1::10::提示}} mA", "电流 {{c1::10mA}} A", "长度 {{c1::10}}cm",
                      "题号 {{c1::10}} A1", "电压 {{c1::10}} V / mm²", "电阻 {{c1::10}} Ω"):
            self.assertFalse(variants(value), value)

    def test_mixed_unit_key_preserves_values_origins_hints_and_unsupported_units(self):
        from core.cloze import cloze_unit_layout, cloze_unit_spacing_variants

        old = "甲 {{c2::1::值}} V/m，乙 {{c2::2}}V / m，丙 {{c6::3}} V/ m，丁 {{c9::4}}mA"
        new = "甲 {{c2::1::值}}V /m，乙 {{c2::2}} V /m，丙 {{c6::3}} V/m，丁 {{c9::4}} mA"
        layout = cloze_unit_layout(old)
        self.assertIsNotNone(layout)
        self.assertEqual(cloze_unit_layout(new), layout)
        for part, changed in (("c2", "c3"), ("值", "数量"), ("::2", "::3"), ("甲 ", "甲"), (" V/", " kV/"),
                              ("V/m", "V/mm"), ("mA", "MA"), ("丙", "乙"), ("V/m", "V/mm²")):
            self.assertNotEqual(cloze_unit_layout(old.replace(part, changed, 1)), layout, (part, changed))
        for invalid in ("题 {{c1::1A}} V", "型号 {{c1::2}} ABC", "长" * 1024 + old, old * 5):
            self.assertIsNone(cloze_unit_layout(invalid))
        mixed = "甲 {{c2::1}} V，乙 {{c3::2}}V，丙 {{c5::3}} V"
        self.assertIn("甲 {{c2::1}}V，乙 {{c3::2}} V，丙 {{c5::3}}V", list(cloze_unit_spacing_variants(mixed)))

    def test_reading_comma_variants_are_bounded_and_only_touch_the_two_outer_units(self):
        from core.cloze import cloze_pair_layout_variants

        pair = "电压 {{c2::3.3::提示, a}} V, 电流 {{c2::−12}} mA。"
        variants = dict(cloze_pair_layout_variants(pair))
        self.assertLessEqual(len(variants), 32)
        self.assertNotIn(pair, variants)
        self.assertEqual(variants[pair[:-1]], "cloze_period")
        self.assertEqual(variants[pair[:-1].replace(" V, ", "V，")], "reading_comma")
        self.assertTrue(all("{{c2::3.3::提示, a}}" in v and "{{c2::−12}}" in v for v in variants))
        for text in (pair + "{{c3::8}} W", pair * 12, "字" * 1024 + pair,
                     pair.replace(" V,", " PC,"), pair.replace("−12", "负数"), pair.replace("3.3", "3.3 V"),
                     pair.replace("mA。", "mA0。"), pair.replace("mA。", "mA，后文")):
            self.assertFalse(list(cloze_pair_layout_variants(text)), text)

    def test_external_unit_spacing_variants_do_not_enumerate_combinations_or_shorten_units(self):
        from core.cloze import cloze_unit_spacing_variants

        def line(n):
            return "，".join("{{c" + str(i) + "::5.0}} V / m" for i in range(1, n + 1))

        before = line(16)
        candidates = list(cloze_unit_spacing_variants(before))
        self.assertLessEqual(len(candidates), 16 * 7 + 8)
        self.assertIn(before.replace(" V / m", "V/m"), candidates)
        self.assertIn(before.replace(" V / m", " V/ m", 1), candidates)
        for text in (line(17), "甲" * 1024 + line(1), "{{c1::5}}C#", "{{c1::5}}nH/mm", "{{c1::5}}m/s³",
                     "{{c1::5}}V/mm²", "{{c1::5}}A1", "{{c1::5m}}A", "{{c1::甲}}mA", "{{c1::5}}PC"):
            self.assertFalse(list(cloze_unit_spacing_variants(text)), text)

    def test_compact_measurement_gaps_never_pack_two_values_in_one_blank(self):
        prompt = "电流 ___ mA 与 ___mA。"
        key = "10、20"
        for raw in (prompt + "答：" + key, "问：" + prompt + "\n答案：" + key, prompt + "\t" + key,
                    '题面,答案\n' + prompt + ',' + key, "电荷量为 ___C。答：1.7 × 10⁻¹⁹", "长度___cm\n答案：5"):
            with self.subTest(raw=raw):
                cards, stats = generate_batch([], ["qa", "cloze"], text=raw)
                self.assertFalse(cards)
                self.assertIn("单位之间", str(stats["files"][0]["issues"]))
                self.assertNotIn(key, str(stats))
        for raw in (prompt + "答：" + key, prompt + "\t" + key):
            cards, _ = generate_batch([], ["qa", "cloze"], text=raw.replace("___mA", "___ mA"))
            self.assertEqual([c.front for c in cards], ["电流 {{c1::10}} mA 与 {{c2::20}} mA。"])
        # 以前能生成的独立问答和表格仍保留原来的题型。改成填空后会另建笔记。
        for raw in ("问：电流 ___mA。答：10", "电流 ___mA。\t10", "电流 ___mA？答：10"):
            cards, _ = generate_batch([], ["qa", "cloze"], text=raw)
            self.assertEqual([(c.card_type, c.back) for c in cards], [("qa", "10")])

    def test_review_unit_spacing_only_when_the_raw_line_checks_out(self):
        from core.batch import check_page_text

        types = ["qa", "cloze"]
        first = "  📐 电压是___V，电流是＿＿＿mA。答：3.3、10  "
        second = "Q: Charge ___C. Answer: 1823"
        third = "电荷量为 ___C。答：1.7 × 10⁻¹⁹"
        report = check_page_text(first + "\n\n" + second + "\n" + third, types)
        self.assertEqual(report["notes"], 1)
        self.assertEqual(report["unit_spaces"], {1: 2, 3: 1, 4: 1})
        self.assertEqual(list(report["issues"].values()), [[1, 4]])
        self.assertIn([3], report["symbols"].values())
        for value in ("3.3", "1.7", "10⁻¹⁹", "1823"):
            self.assertNotIn(value, str(report))
        for value in ("电流 ___ mA 与 ___mA。答：10", "电流 ___mA。答：1O", "长度 ___cm。答：5 cm",
                      "长度 ___cm。", "长度 ___cm。答：5 答：6", "长度 ___cm。答：5\n答案：6",
                      "长度 ___cm。答：5\n答 · 6", "电流 ___mA 与 ___Q。答：10,20",
                      "Q: Current ___A. 10 B. 20 Answer: B", "问：电流 ___mA。答：{{c1::10}}"):
            self.assertNotIn("unit_spaces", check_page_text(value, types), value)
        for value in ("问：型号 ___C。答：10", "Q: Length ___cmd. A: 3", "问：温度传感器型号 ___C。答：10",
                      "问：代码 x___mA。答：10", "问：电荷 ___PC。答：10", "问：电荷 ___C++。答：10",
                      "问：电流 ___mA01。答：10", "问：电流 ___mA/s。答：10", "问：电压 ___A。答：10",
                      "问：电流 ___ｍＡ。答：10", "Q: Charge ___Ｃ. A: 18", "问：温度 ___mC。答：10",
                      "问：什么是变量？答：电流 ___mA。", "电流 ___ mA。答：10", "电荷 {{c2::10}}C。"):
            with self.subTest(value=value):
                checked = check_page_text(value, types)
                self.assertNotIn("unit_spaces", checked)
                self.assertNotIn("单位之间", str(checked))
                self.assertEqual(checked["notes"], 1)
        self.assertNotIn("unit_spaces", check_page_text(first, ["qa"]))

    def test_mixed_unit_blanks_keep_the_first_printed_unit_and_require_numeric_evidence(self):
        from core.batch import check_page_text

        types = ["qa", "cloze"]
        for first in ("μA", "µA", "Ａ", "ｍＡ", "mA"):
            row = f"电流 ___ {first} 与 ___mA（复测）。答：10、20"
            result = check_page_text(row, types)
            self.assertEqual((result["notes"], result["unit_spaces"]), (0, {1: 1}))
            [note], _ = generate_batch([], types, text=row.replace("___mA", "___ mA"))
            self.assertIn("{{c1::10}} " + first + " 与 {{c2::20}} mA", note.front)
        for row in ("实测 ___ mA 与 ___mA。答：10、20", "电流 ___ 安 与 ___mA。答：10、20"):
            result = check_page_text(row, types)
            self.assertEqual(result["notes"], 0)
            self.assertIn("单位之间", str(result["issues"]))
            self.assertNotIn("unit_spaces", result)
        code = "常量 ___mA 的值为 ___。答：10"
        [note], _ = generate_batch([], types, text=code)
        self.assertIn("常量 ___mA 的值为 {{c1::10}}", note.front)

    def test_split_reading_pair_requires_two_complete_numbers_and_intact_units(self):
        from core.batch import check_page_text, generate_batch

        types = ["qa", "cloze"]
        first = "电流\n\nmA 与\n\nmA。\n\n答： 10 、 20"
        second = "电压为\n\nV, 功率为\n\nW。\n\n答： 3.3、8"
        third = "电流\n\nμA 与\n\nmA\n\n答案：−12.5；+12"
        for part in (first, second, third):
            text = "01\n\n" + part + "\n\n02"
            report = check_page_text(text, types)
            self.assertEqual(report["split_blanks"], {9: {"first": 3, "fillable": True, "readings": True}})
            self.assertNotIn(part.splitlines()[-1], str(report))
            self.assertEqual((report["notes"], report["cards"]), (0, 0))
            self.assertFalse(generate_batch([], types, text=text)[0])
            self.assertNotIn("split_blanks", check_page_text(text, ["qa"]))
        for part in (first.replace("mA。", "mA0"), first.replace("mA。", "mAO"),
                     first.replace("mA。", "mV。"), second.replace("W。", "WO"),
                     second.replace("V,", "v,"), second.replace("W。", "w。"),
                     first.replace("mA 与", "mA 与\n\n02"), first.replace("电流", "型号电流"),
                     first.replace("答：", "A."), first.replace("mA 与", "mA\t与"),
                     first.replace("电流\n\n", "电流 "), first + "\nB. 30", "Q: Other?\n\n" + first,
                     first + "\n\n答：其他", first.replace("mA 与", "mA 与\n注：x")):
            self.assertFalse(any(group["fillable"] for group in
                                 check_page_text(part, types).get("split_blanks", {}).values()), part)
        for key in ("3 ， 3 、 8", "3，3", "3,3", "3 ． 3、8", "3.3、8、9", "3.3", "3.3、",
                    "3 3、8", "1.6 × 10 一、8", "3.3±0.1、8", "1.7 x C、8", "３.３、８"):
            part = second.replace("3.3、8", key)
            self.assertFalse(any(group["fillable"] for group in
                                 check_page_text(part, types).get("split_blanks", {}).values()), key)

    def test_split_unit_and_reading_fragments_only_locate_numeric_answers(self):
        from core.batch import check_page_text

        types = ["qa", "cloze"]
        first = "电流\n\nmA 与\n\nmA0\n\n答： 10 、 20"
        second = "电压为\n\nV, 功率为\n\nWO\n\n答： 3 ， 3 、 8"
        third = "电荷量为\n\nCO\n\n答： 1 ． 7 × 10 一"
        for part in (first, first.replace("电流\n\n", "电流 "), second, second.replace("V,", "v,"),
                     third, third.replace("CO", "C。"), "体积为\n\ncm³\n\n答案：−1.5"):
            report = check_page_text("01\n\n" + part + "\n\n02", types)
            self.assertEqual(report["notes"], 0)
            self.assertEqual(report["split_blanks"], {part.count("\n") + 3: {
                "first": 3, "fillable": False, "readings": True}})
            self.assertNotIn("measurement_gaps", report)
            self.assertNotIn(part.splitlines()[-1], str(report))
        for part in (first.replace("mA0", "B. 10"), first.replace("mA 与", "mA 与\n\n02"),
                     first.replace("mA 与", "电压 V 与"), second.replace("WO", "mA"),
                     third.replace("电荷量为", "化学式"), third.replace("电荷量为", "型号电量"),
                     third.replace("CO", "CO2"), third.replace("CO", "C\tO"),
                     third.replace("CO", "C\n\nA. 7"), third.replace("CO", "\tCO"),
                     third.replace("\n\n", "\n"), third.replace("答： 1", "答：型号 1"),
                     third + "  答：2", "Q: A?\nQ: B?\nA: 2\nA: 5\n\n" + third):
            self.assertNotIn("split_blanks", check_page_text(part, types), part)
        self.assertNotIn("split_blanks", check_page_text(first, ["qa"]))

    def test_split_measurement_repair_rejects_options_and_uncertain_values(self):
        from core.batch import check_page_text

        types = ["qa", "cloze"]
        raw = "Q: Length\n\ncm.\n\nA. 12"
        for value in (raw, raw.replace("A.", "A．"), raw.replace("A.", "A:"),
                      "问：电流为\n\nmA。\n\n答：−12.5"):
            text = "04\n\n" + value + "\n\n05\n\nQ: Model?\n\nA. 1 OA"
            report = check_page_text(text, types)
            self.assertEqual(report["notes"], 0)
            self.assertEqual(report["measurement_gaps"], {3: 7})
            self.assertNotIn("12", str(report))
            self.assertNotIn("1 OA", str(report))
        for value in (raw + "\n\nB. 15", raw + "\nC: 12", raw + "\n\n答案：12", raw + "\n\n05\nB. 10",
                      raw.replace("Length", "Length model"), raw.replace("Length", "Which?"),
                      raw.replace("cm.", "mA."), raw.replace("cm.", "cmO"), raw.replace("cm.", "A. cm"),
                      raw.replace("12", "1O"), raw.replace("12", "12; 15"), raw.replace("12", "12 cm"),
                      raw.replace("A.", "B."), raw.replace("A.", "a."), raw.replace("A.", ""),
                      raw.replace("\n\n", "\n"), raw.replace("Length", "Length ___"),
                      raw.replace("cm.", "\tcm."), "Q: A?\nQ: B?\nA: 2\nA: 5\n\n" + raw):
            self.assertNotIn("measurement_gaps", check_page_text(value, types), value)
        self.assertNotIn("measurement_gaps", check_page_text(raw, ["qa"]))

    def test_offer_single_dot_repair_only_for_one_checkable_blank_and_one_answer(self):
        from core.batch import check_page_text

        types = ["qa", "cloze"]
        first = "问：长度 ___ 厘米。答 · 20"
        second = " 问题：宽度 ＿＿＿ mm。参考答案 · ２００ "
        report = check_page_text("材料\n" + first + "\n\n" + second, types)
        self.assertEqual(report["blank_marks"], [2, 4])
        self.assertEqual(report["notes"], 0)
        self.assertNotIn("２００", str(report))
        for value in (first + "\n\n答：保密", first + "\n答 · 保密", first + " 答：保密", first + " 答 · 30",
                      first + "\t保密", first[2:], first.replace("·", "."), first.replace("·", "．"),
                      first.replace("·", "，"), first.replace("___", "___ 和 ___"), first.replace("答", "回答"),
                      first.replace("20", ".20"), first + " 问：另一题？", first.replace("20", "{{c1::20}}")):
            with self.subTest(value=value):
                self.assertNotIn("blank_marks", check_page_text(value, types))

    def test_table_answer_cannot_hide_a_damaged_key_on_the_left_of_a_blank(self):
        for fmt, sep in (("csv", ","), ("tsv", "\t")):
            text = (f"题目{sep}答案\n问：长度 ___ 厘米。答 · 私密内容{sep}错位数值\n"
                    f"Q: Example ___ . Answer. Private{sep}Misplaced\n高度 ___ 米{sep}15")
            cards, stats = generate_batch([], ["cloze"], text=text, paste_format=fmt)
            self.assertEqual([card.front for card in cards], ["高度 {{c1::15}} 米"])
            self.assertEqual(stats["paste_issue_lines"], [2, 3])
            for value in ("私密", "错位", "Private", "Misplaced"):
                self.assertNotIn(value, str(stats))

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

    def test_mixed_tab_rows_retain_the_old_truncated_and_cloze_identities(self):
        text = 'Q: Word?\t"first line\nsecond line"\n问：季节？\t{{c1::春}}\n问：下题？\n答：乙'
        cards, _ = generate_batch([], ["qa", "cloze"], text=text)
        self.assertEqual(cards[0].original_sides, ("Word?", '"first line'))
        self.assertEqual(cards[1].original_sides, ("问：季节？\t{{c1::春}}", "问：季节？\t春"))
        self.assertEqual(cards[2].note_key, ("下题？", "乙"))
        # 没有独立问答行时，旧版已经完整解析右列，无需沿用截短的答案。
        [word], _ = generate_batch([], ["qa"], text=text.split("\n问：")[0])
        self.assertEqual(word.note_key, cards[0].note_key)
        self.assertIsNone(word.original_sides)

    def test_pasted_table_reports_clozes_in_both_columns(self):
        text = "题目\t答案\n{{c2::春}}与{{c3::秋}}\t{{c1::两个季节}}"
        cards, stats = generate_batch([], ["qa", "cloze", "concept"], text=text)
        self.assertFalse(cards)
        self.assertEqual(stats["files"][0]["issue_count"], 1)

    def test_questions_before_tab_rows_retain_old_raw_text_identities(self):
        text = ('问：首都？答：北京\n太阳\tSun\n问：月亮？\t"Moon"\n城市\t{{c1::Paris}}\n'
                '法国首都？\t答：巴黎\n问：跨行？\t"第一行\n第二行"\n问：尾题？答：尾答')
        notes, stats = generate_batch([], ["qa", "cloze"], text=text)
        self.assertEqual(stats["files"][0]["issue_count"], 0)
        self.assertEqual([c.front for c in notes],
                         ["首都？", "太阳", "月亮？", "城市\n{{c1::Paris}}", "法国首都？", "跨行？", "尾题？"])
        self.assertEqual(notes[2].original_sides, ("月亮？", '"Moon"'))
        self.assertEqual(notes[3].original_sides, ("城市\t{{c1::Paris}}", "城市\tParis"))
        self.assertEqual(notes[4].back, "巴黎")
        self.assertEqual(notes[5].original_sides, ("跨行？", '"第一行'))
        self.assertEqual(notes[5].back, "第一行\n第二行")

    def test_question_first_detection_preserves_prose_and_indentation(self):
        for text in ("太阳是恒星，恒星会发光。", "第一章 天文\n问：有几颗？答：两颗", "目录\n第一章\t1"):
            self.assertIsNone(parse_pasted_table(text + "\n题目\t答案\n中国首都\t北京"))
        for row in ["光合作用是植物制造有机物的过程。\n太阳\tSun", "第一章 地理\t12",
                    "目录\t1", "\t缩进行", "词汇\t答案\t注解", "太阳,Sun", "第二题？\n\t答：乙"]:
            with self.subTest(row=row):
                self.assertIsNone(parse_pasted_table("问：首都？答：北京\n" + row))

    def test_indexed_question_after_an_ordinary_pair_never_exposes_the_previous_answer(self):
        raw = "问：日本首都？答：东京。问2：法国首都{{c1::巴黎}}？答2：位于塞纳河畔"
        expected = [("日本首都？", "东京。"), ("法国首都{{c1::巴黎}}？", "位于塞纳河畔")]
        cards, _ = generate_batch([], ["qa", "cloze"], text=raw)
        direct = AnkiCardGenerator().generate_from_text(raw, ["qa", "cloze"])
        for notes in (cards, direct):
            self.assertEqual([note.note_key for note in notes], expected)
            self.assertEqual(notes[1].original_sides, (raw, reveal_cloze(raw)))
            self.assertEqual(notes[1].plain_sides()[0], "法国首都［…］？")
        for text in (raw, "{{c1::甲}}。问3：新的？答3：乙"):
            notes, stats = generate_batch([], ["qa", "cloze"], text="题面\t答案\n" + text + "\t补充")
            self.assertFalse(notes)
            self.assertEqual(stats["paste_issue_lines"], [2])
            with self.assertRaisesRegex(NoteEditError, "多道问答"):
                apply_edits(cards, {"1": {"front": text, "back": ""}})
        notes, _ = generate_batch([], ["qa", "cloze"], text="{{c2::甲}}。问3：新的？答3：乙")
        self.assertIsNone(notes[0].original_sides)

    def test_numbered_keys_are_not_exposed_in_cloze_previews_tables_or_edits(self):
        raw = "Q8: City {{c2::Paris::A2: clue}}? A8: secret"
        for source, extra in [(raw, "secret"), ("题面\t答案\n" + raw + "\tmore", "secret\nmore"),
                              ("Q8: City {{c2::Paris::A2: clue}}?\tA8: secret", "secret")]:
            [card], stats = generate_batch([], ["qa", "cloze"], text=source)
            self.assertFalse(stats["files"][0]["issues"])
            self.assertEqual(card.note_key, ("City {{c2::Paris::A2: clue}}?", extra))
            self.assertNotIn("secret", str(preview_note(card, True, 0, True)))
            self.assertNotIn("secret", review_side({"type": "cloze", "original_front": card.front,
                                                    "edit": {"front": card.front, "back": extra}})["question"])
            with self.assertRaisesRegex(NoteEditError, "补充说明"):
                apply_edits([card], {"0": {"front": raw, "back": ""}})
        [legacy], _ = generate_batch([], ["cloze"], text=raw)
        self.assertEqual(legacy.original_sides, (raw, reveal_cloze(raw)))
        for text in ("Q1: {{c1::Paris}} A1: Where?", "Q1: {{c1::Paris}} A1: CO2"):
            [note], _ = generate_batch([], ["cloze"], text=text)
            self.assertEqual(note.front, "{{c1::Paris}}")
        text = "题目\t答案\nQ1: Capital?\tA1: Rome\nQ2: City?\tA3: wrong\nQ4: Title? A4: one\tA4: two"
        [note], stats = generate_batch([], ["qa"], text=text)
        self.assertEqual(note.note_key, ("Capital?", "Rome"))
        self.assertEqual(stats["paste_issue_lines"], [3, 4])

    def test_numbered_keys_after_unlabelled_clozes_stay_off_both_table_sides_and_drafts(self):
        for raw in ("Q: Town {{c2::Paris}}? A2: hidden", "首都{{c1::巴黎}}。答案 1：hidden",
                    "1. {{c2::Madrid}}? [Answer 3]: hidden", "问：题目{{c2::雪}}。【答案１２】：hidden"):
            with self.subTest(raw=raw):
                for source in (raw, "题面\t答案\n" + raw + "\t备注", "题面\t答案\n提示\t" + raw):
                    [note], _ = generate_batch([], ["cloze"], text=source)
                    self.assertNotIn("hidden", note.front)
                    self.assertIn("hidden", note.back)
                    self.assertNotIn("hidden", str(preview_note(note, True, 0, True)))
                    with self.assertRaisesRegex(NoteEditError, "补充说明"):
                        apply_edits([note], {"0": {"front": raw, "back": ""}})
                    if source.endswith("备注"):
                        self.assertEqual(note.original_sides, (raw, "备注"))
        for raw in ("Excel {{c1::区域}} A1:B2 是矩形", "答案在{{c1::表格::答案3：提示}}的 data[A1] 中"):
            [note], _ = generate_batch([], ["cloze"], text=raw)
            self.assertEqual(note.front, raw)
        _, stats = generate_batch([], ["cloze"], text="问题1：{{c1::雨}}？【答案2】错")
        self.assertEqual(stats["paste_issue_lines"], [1])

    def test_sentence_with_context_before_a_cloze_is_separate_from_a_completed_answer(self):
        from core.qa import single_cloze_prompt

        raw = "问：河流？答：尼罗河。城市是{{c5::巴黎}}。问：语言？答：法语"
        for line in (raw, raw.replace("答：", "\n答：", 1)):
            notes, _ = generate_batch([], ["qa", "cloze"], text=line)
            self.assertEqual([n.note_key for n in notes],
                             [("河流？", "尼罗河。"), ("城市是{{c5::巴黎}}", "城市是巴黎"), ("语言？", "法语")])
        for separator in ("", " "):
            prompt = "问：根据提示。城市是{{c5::巴黎}}。"
            notes, _ = generate_batch([], ["qa", "cloze"], text="问：颜色？答：红色" + separator + prompt)
            self.assertEqual([n.front for n in notes], ["颜色？", prompt])
        for line in ("问：城市？答：法国首都是 {{c1::巴黎}}", "问：城市？答：{{c1::巴黎}}。另一个是{{c3::里昂}}。"):
            notes, _ = generate_batch([], ["qa", "cloze"], text=line)
            self.assertEqual([n.front for n in notes], [line])
        for text in (raw, "问：河流？答：尼罗河。城市是{{c5::巴黎}}"):
            with self.assertRaisesRegex(ValueError, "多道问答"):
                single_cloze_prompt(text)

    def test_standalone_cloze_after_complete_qa_keeps_the_previous_answer_private(self):
        raw = "问：第一题？答：秘密。{{c1::巴黎}}。"
        notes, _ = generate_batch([], ["qa", "cloze"], text=raw)
        self.assertEqual([n.note_key for n in notes], [("第一题？", "秘密。"), ("{{c1::巴黎}}", "巴黎")])
        self.assertEqual(notes[1].original_sides, (raw, reveal_cloze(raw)))
        for value in (raw, "问：第一题？答：秘密。问2：{{c2::答案}}？答2：补充"):
            notes, stats = generate_batch([], ["cloze"], text="题目\t答案\n提示\t" + value)
            self.assertFalse(notes)
            self.assertEqual(stats["paste_issue_lines"], [2])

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

    def test_scanned_brackets_match_pairs_and_keep_extra_text_off_the_front(self):
        for start, end in ("〖", "〗"), ("〔", "〕"):
            with self.subTest(start=start):
                key = start + " 答案 " + end
                explanation = start + " 解析 " + end
                source = ("1. 一周有____天。\n" + key + " 七\n"
                          "2 · 漏掉了横线\n" + key + " 隐藏内容\n"
                          "问题3：颜色？\n" + start + " 答案 3 " + end + " 蓝色\n"
                          "选偶数？\nA. 1 B. 2\n" + key + " B\n"
                          "问：字母？" + key + " 甲\n"
                          "首都{{c2::巴黎}}" + explanation + " 背面")
                cards, stats = generate_batch([], ["qa", "cloze"], text=source)
                self.assertEqual(stats["paste_issue_lines"], [4])
                self.assertIn("___", stats["files"][0]["issues"][0])
                self.assertEqual([c.back for c in cards], ["1. 一周有七天。", "蓝色", "B. 2", "甲", "背面"])
                self.assertEqual(cards[-1].plain_sides()[0], "首都［…］")
                for label in (key, explanation):
                    raw = "{{c1::巴黎}}" + label + " 补充内容"
                    card, note, preview = self.marked_note(raw)
                    self.assertNotIn("补充内容", str(preview))
                    self.assertEqual(note.fields[:2], ["{{c1::巴黎}}", "补充内容"])
                    with self.assertRaisesRegex(NoteEditError, "补充说明"):
                        apply_edits([card], {"0": {"front": raw, "back": ""}})
        notes, _ = generate_batch([], ["cloze"], text="一周有____天。\n〖答案〕七")
        self.assertFalse(notes)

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

    def test_inline_explanations_cannot_reveal_cloze_answers_in_source_edits_or_review(self):
        prompt = "中国首都是{{c1::北京::城市}}"
        for label in ("[解析]", "[解析]：", "【解析】", "解释：", "Explanation: ", "EXPLANATION："):
            raw = prompt + "，" + label + "北京是中国首都"
            for text in (raw, "题面\t答案\n" + raw + "\t额外说明", "问：首都？答：" + raw):
                with self.subTest(label=label, source=text[:2]):
                    [card], stats = generate_batch([], ["cloze"], text=text)
                    self.assertFalse(stats["files"][0]["issues"])
                    self.assertNotIn("北京", str(preview_note(card, False, 0, True)))
                    self.assertNotIn("北京", card.plain_sides()[0])
                    self.assertIn("北京是中国首都", card.plain_sides()[1])
                    edit = {"front": raw, "back": ""}
                    with self.assertRaisesRegex(NoteEditError, "补充说明"):
                        apply_edits([card], {"0": edit})
                    with self.assertRaisesRegex(NoteEditError, "补充说明"):
                        review_side({"type": "cloze", "original_front": card.front, "edit": edit})
        for text in ("{{c1::词义::Explanation: hint}}", "{{c1::词义}}的解释：需查词典"):
            [card], _ = generate_batch([], ["cloze"], text=text)
            self.assertEqual(card.front, text)

    def test_wrapped_numbered_answers_share_one_note_with_a_guid_based_on_both_numbers(self):
        first = "问：过渡季节？\n答案：{{c1::春季}}和"
        second = "{{c2::秋季}}"
        cards, stats = generate_batch([], ["qa", "cloze"], text=first + "\n" + second)
        self.assertFalse(stats["files"][0]["issues"])
        [card] = cards
        self.assertEqual(card.plain_sides(), ("问：过渡季节？\n答案：［…］和［…］", "问：过渡季节？\n答案：春季和秋季"))
        self.assertEqual(preview_note(card, True, 0, True)["card_count"], 2)

        def identity(text):
            [card] = generate_batch([], ["cloze"], text=text)[0]
            exporter = AnkiExporter()
            exporter.add_cards([card])
            return exporter.deck.notes[0].guid

        wrapped = identity(first + "\n" + second)
        self.assertEqual(wrapped, identity(first + second))
        self.assertNotEqual(wrapped, identity(first + "\n" + second.replace("c2::", "c3::")))

    def test_multi_sentence_clozes_do_not_borrow_the_first_sentences_identity(self):
        def identity(text):
            [card], stats = generate_batch([], ["cloze"], text=text)
            self.assertFalse(stats["files"][0]["issues"])
            exporter = AnkiExporter()
            exporter.add_cards([card])
            return exporter.deck.notes[0].guid

        first = "中国首都{{c1::北京}}"
        identities = {identity(first)}
        for number, answer in [(1, "巴黎"), (2, "巴黎"), (3, "巴黎"), (2, "里昂")]:
            front = first + "。法国首都{{c" + str(number) + "::" + answer + "}}。"
            keys = "北京、" + answer
            expected = identity("题面\t答案\n" + front + "\t" + keys)
            self.assertNotIn(expected, identities)
            identities.add(expected)
            for divider in ("【答案】", "答案：", "\n答案："):
                self.assertEqual(identity(front + divider + keys), expected)

    def test_answered_underscores_become_one_numbered_note_without_answer_labels(self):
        text = ("人工智能的三大要素是___、___、___。\n参考答案：数据、算法、算力\n"
                "填空：人工智能的三大要素是＿＿＿、＿＿＿、＿＿＿。【答案】数据、算法、算力")
        cards, stats = generate_batch([], ["qa", "cloze", "concept"], text=text)
        [card] = cards
        self.assertEqual(stats["files"][0]["duplicate_notes"], 1)
        self.assertEqual(card.front, "人工智能的三大要素是{{c1::数据}}、{{c2::算法}}、{{c3::算力}}。")
        self.assertEqual(card.plain_sides(), ("人工智能的三大要素是［…］、［…］、［…］。", "人工智能的三大要素是数据、算法、算力。"))
        self.assertEqual(preview_note(card, True, 0, True)["card_count"], 3)
        self.assertFalse(generate_batch([], ["qa"], text=text)[0])

    def test_automatic_blank_numbers_follow_visible_equivalents_and_unit_case(self):
        prompt = "比较 ___ 与 ___ 以及 ___，还有 ___ 和 ___，词 ___ 与 ___。"
        keys = "MW、mW、ＭＷ、−5 ℃、-5°C、office、oﬃce"
        expected = ("比较 {{c1::MW}} 与 {{c2::mW}} 以及 {{c1::ＭＷ}}，还有 {{c3::−5 ℃}} 和 {{c3::-5°C}}，"
                    "词 {{c4::office}} 与 {{c4::oﬃce}}。")
        for source, fmt in ((prompt + "答案：" + keys, "auto"), (prompt + "\n答案：" + keys, "auto"),
                            (prompt + "\t" + keys, "auto"), ("Front,Back\n" + prompt + "," + keys, "auto"),
                            (prompt + "," + keys, "csv")):
            cards, _ = generate_batch([], ["cloze"], text=source, paste_format=fmt)
            self.assertEqual([c.front for c in cards], [expected])
            self.assertEqual(cards[0].review_count(), 4)
            self.assertFalse(cards[0].kept_blank_numbers)
            self.assertEqual(cloze_warning(cards[0].front), "")
        [explicit] = generate_batch([], ["cloze"], text="比较 {{c3::MW}} 与 {{c3::mW}}，词 {{c2::office}} 与 {{c5::oﬃce}}")[0]
        self.assertEqual(explicit.review_count(), 3)
        self.assertIsNone(explicit.prior_blank_front)
        self.assertIn("不同编号", cloze_warning(explicit.front))

    def test_table_underscores_share_numbers_and_preserve_explanations(self):
        source = "题面\t答案\n___与___或___\t春、春、秋。解析：季节\n地名___\tParis, France"
        cards, _ = generate_batch([], ["qa", "cloze"], text=source)
        first, second = cards
        self.assertEqual(first.front, "{{c1::春}}与{{c1::春}}或{{c2::秋}}")
        self.assertEqual(first.plain_sides()[1], "春与春或秋\n解析：季节")
        self.assertEqual(second.front, "地名{{c1::Paris, France}}")
        editor = {"type": "cloze", "original_front": first.front, "edit": {"front": first.front, "back": first.back}}
        self.assertEqual(review_side(editor)["question"], "[...]与[...]或秋")
        self.assertEqual(review_side(dict(editor, position=1))["question"], "春与春或[...]")

    def test_table_keys_strip_labels_and_keep_explanations_off_each_review_question(self):
        source = ("题面\t答案\n中国首都是___，英国首都是___\t答案：北京、伦敦，解析：两国首都\n"
                  "First ___ and next ___\tAnswer: Red, Blue, Explanation: colors\n"
                  "方案 A: ___；方案 B: ___\t【答案】甲、乙\n"
                  "两次___和___\t参考答案：低、低；解释：相同\n空题___\t【答案】")
        cards, stats = generate_batch([], ["cloze"], text=source)
        self.assertEqual(stats["files"][0]["issue_count"], 1)
        self.assertEqual([c.front for c in cards], [
            "中国首都是{{c1::北京}}，英国首都是{{c2::伦敦}}", "First {{c1::Red}} and next {{c2::Blue}}",
            "方案 A: {{c1::甲}}；方案 B: {{c2::乙}}", "两次{{c1::低}}和{{c1::低}}"])
        self.assertEqual(cards[0].original_sides[0], "中国首都是{{c1::答案：北京}}，英国首都是{{c2::伦敦，解析：两国首都}}")
        self.assertIsNone(cards[-1].original_sides)  # 旧版错误拆成两张卡，不能直接丢掉旧编号。
        for card, extra in zip(cards, ("解析：两国首都", "Explanation: colors")):
            data = {"type": "cloze", "original_front": card.front, "edit": {"front": card.front, "back": card.back}}
            for position in (0, 1):
                self.assertNotIn(extra, review_side(dict(data, position=position))["question"])
                self.assertIn(extra, review_side(dict(data, position=position, reveal=True))["answer"])

    def test_probe_a_before_the_first_blank_keeps_its_label_and_uses_the_explicit_answer(self):
        for source in ("Probe A: ___ and ___. A: 12; 14",
                       "Probe A: ___ and ___.\nAnswer: 12; 14",
                       "Probe A: ___ and ___.\t12; 14",
                       "题面\t答案\nProbe A: ___ and ___.\t【答案】12、14",
                       "Q: Probe A: ___ and ___. A: 12; 14",
                       "Question: Probe A: ___ and ___.\nA: 12; 14"):
            with self.subTest(source=source):
                cards, stats = generate_batch([], ["qa", "cloze", "concept"], text=source)
                self.assertEqual(stats["files"][0]["issue_count"], 0)
                [card] = cards
                self.assertEqual(card.card_type, "cloze")
                self.assertEqual(card.front, "Probe A: {{c1::12}} and {{c2::14}}.")
                self.assertEqual(card.plain_sides(), ("Probe A: ［…］ and ［…］.", "Probe A: 12 and 14."))
        rows = ("1. Probe A: ___ and ___. Answer: 12; 14\nProbe B: ___ and ___. A: 20; 24\n"
                "问：测点 A：＿＿＿。答：18 ℃")
        cards, stats = generate_batch([], ["qa", "cloze"], text=rows)
        self.assertEqual(stats["files"][0]["issue_count"], 0)
        self.assertEqual([card.front for card in cards], [
            "1. Probe A: {{c1::12}} and {{c2::14}}.", "Probe B: {{c1::20}} and {{c2::24}}.",
            "测点 A：{{c1::18 ℃}}。"])

    def test_named_blanks_preserve_literal_answers_choices_and_incomplete_rows(self):
        for source, answer in (("Q: Symbol A: ___", "___"), ("Q: Mark? A: ___", "___"),
                               ("Q: Example? A: literal ___", "literal ___"),
                               ("Q: Which? A: ___ B: Fill Answer: B", "B. Fill")):
            with self.subTest(source=source):
                cards, _ = generate_batch([], ["qa", "cloze"], text=source)
                [card] = cards
                self.assertEqual((card.card_type, card.back), ("qa", answer))
        text = "Probe A: ___\nQ: Next? A: beta\nQ: missing? A:\nProbe A: ___ and ___. A: 12; 14"
        cards, stats = generate_batch([], ["qa", "cloze"], text=text)
        self.assertEqual(stats["files"][0]["issue_count"], 2)
        self.assertEqual([card.front for card in cards], ["Next?", "Probe A: {{c1::12}} and {{c2::14}}."])

    def test_unfinished_answer_does_not_swallow_the_next_underscore_exercise(self):
        for separator in (" ", "\n"):
            text = "问：漏答？答：\n方案 A: ___；方案 B: ___" + separator + "答案：北京、伦敦，解析：城市"
            cards, stats = generate_batch([], ["qa", "cloze"], text=text)
            self.assertEqual(stats["files"][0]["issue_count"], 1)
            [card] = cards
            self.assertEqual(card.plain_sides(), ("方案 A: ［…］；方案 B: ［…］", "方案 A: 北京；方案 B: 伦敦\n解析：城市"))

    def test_underscores_without_matching_keys_never_fall_back_to_definitions(self):
        source = ("人工智能的三大要素是___、___、___\n问：成分___和___？答：保密\n"
                  "示例___ 与 ___，答案：甲、、乙\n容器___，答案：std::vector\n"
                  "Q: What is __init__? A: Initializer\n问：x___y？答：变量")
        cards, stats = generate_batch([], ["qa", "cloze", "concept"], text=source)
        self.assertEqual([c.back for c in cards], ["Initializer", "变量"])
        self.assertEqual(stats["files"][0]["issue_count"], 4)
        self.assertNotIn("保密", str(stats))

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
