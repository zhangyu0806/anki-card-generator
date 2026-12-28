"""离线教材的取文、章节边界和定义提取回归。"""

import unittest
from pathlib import Path
from unittest.mock import patch

from pdfplumber.page import Page

from core import AnkiCardGenerator, AnkiExporter, PDFParser


DEMO = Path(__file__).resolve().parents[1] / "examples" / "demo_ai_textbook.pdf"


class ParserTests(unittest.TestCase):
    def test_demo_reads_each_page_once_and_preserves_complete_definitions(self):
        parser = PDFParser(str(DEMO))
        with patch.object(Page, "extract_text", autospec=True, side_effect=Page.extract_text) as read:
            stats = parser.parse()
        self.assertEqual(read.call_count, stats["total_pages"])
        self.assertEqual(stats["sections"], 21)  # 5 章、15 节和总结
        self.assertTrue(all(3 <= s.page_start <= s.page_end <= 11 for s in parser.sections))
        cards = AnkiCardGenerator().generate_from_keypoints([vars(k) for k in parser.key_points], ["qa"])
        self.assertTrue(any(c.front == "什么是F1分数？" for c in cards))
        self.assertTrue(any(c.back.endswith("做出反应的智能机器") for c in cards))
        self.assertTrue(any(c.back.endswith("一门新的技术科学") for c in cards))

    def test_selected_pages_use_previous_headings_but_only_report_selected_content(self):
        pages = {1: "第一章 教材\n1.1 练习\n{{c0::不应进入报告}}", 3: "问：当前？答：正常\n{{c0::隐藏}}"}
        parser = PDFParser(str(DEMO))
        with patch.object(Page, "extract_text", autospec=True, side_effect=lambda p: pages.get(p.page_number, "")):
            result = parser.parse("３，5—6, 5")
        self.assertEqual((result["total_pages"], result["selected_pages"], result["sections"]), (11, 3, 2))
        self.assertNotIn("不应进入报告", result["full_text"])
        self.assertEqual(sorted(p for group in result["pages_without_text"].values() for p in group), [5, 6])
        self.assertEqual([(r["page"], r["line"]) for r in parser.issues], [(3, 2)])
        [point] = parser.key_points
        self.assertEqual((point.page, point.section, point.subsection), (3, "第一章 教材", "1.1 练习"))

    def test_same_page_headings_and_last_chapter_have_valid_ranges(self):
        parser = PDFParser("")
        parser.parse_pages(["目录\n第一章 标题\n第二章 标题",
                            "第一章 标题\n一、概述\n二、方法\n要点包括输入、处理、输出。",
                            "第二章 标题\n2.1 内容", "常见方法包括甲、乙和丙。"])
        self.assertEqual([(s.title, s.page_start, s.page_end) for s in parser.sections], [
            ("第一章 标题", 2, 2), ("一、概述", 2, 2), ("二、方法", 2, 2),
            ("第二章 标题", 3, 4), ("2.1 内容", 3, 4),
        ])
        self.assertEqual(parser.key_points[-1].section, "第二章 标题")

    def test_headings_apply_from_their_own_line_and_do_not_change_existing_note_ids(self):
        parser = PDFParser("")
        parser.parse_pages([
            "问：序言？答：甲\n第一章 开始\n问：开篇？答：乙\n1.1 细节\n问：细节？\n答：丙\n"
            "第二章 进阶\n一、操作\n问：甲题？答：丁 问：乙题？答：戊",
            "问：继续？答：己\n第三章 末尾\n问：选择？\nA. 甲\nB. 乙\n答案：A",
        ])
        points = parser.get_key_points()
        cards = AnkiCardGenerator().generate_from_keypoints([vars(p) for p in points])
        self.assertEqual([c.tags for c in cards], [
            ["未知章节"], ["第一章 开始"], ["第一章 开始", "1.1 细节"],
            ["第二章 进阶", "一、操作"], ["第二章 进阶", "一、操作"],
            ["第二章 进阶", "一、操作"], ["第三章 末尾"],
        ])
        self.assertEqual([s.page_end for s in parser.sections], [1, 1, 2, 2, 2])
        old = AnkiCardGenerator().generate_from_keypoints([
            dict(vars(p), section="第一章 开始" if p.page == 1 else "第三章 末尾",
                 subsection="", identity_section="") for p in points])
        for reverse in (False, True):
            prior = AnkiExporter(bidirectional=reverse)
            prior.add_cards(old)
            current = AnkiExporter(bidirectional=reverse)
            current.add_cards(cards)
            self.assertEqual([n.guid for n in current.deck.notes], [n.guid for n in prior.deck.notes])

    def test_correcting_a_zero_instead_of_q_keeps_unrelated_notes_on_their_original_ids(self):
        def ids(prompt):
            parser = PDFParser("")
            parser.parse_pages(["0 Introduction\n问：序言？答：甲", prompt + "\n问：保留？答：乙",
                                "问：下页？答：丙"])
            points = parser.get_key_points()
            self.assertTrue(all(p.identity_section == "0 Introduction" for p in points))
            cards = AnkiCardGenerator().generate_from_keypoints([vars(p) for p in points], ["qa"])
            exporter = AnkiExporter()
            exporter.add_cards(cards)
            return {c.front: note.guid for c, note in zip(cards, exporter.deck.notes)}

        prior = ids("0 Capital of Italy? A. Rome")
        self.assertEqual(set(prior), {"序言？", "保留？", "下页？"})
        self.assertEqual(prior, ids("０ Capital of Italy?\nA. Rome"))
        revised = ids("Q: Capital of Italy? A: Rome")
        self.assertEqual(len(revised), 4)
        self.assertTrue(prior.items() <= revised.items())

    def test_numbered_study_content_does_not_label_following_pages(self):
        for private in (
            "1 术语的定义是内部知识", "1.2 术语是内部使用的名称", "第一节 术语包括甲和乙",
            "Chapter 3 术语由甲和乙组成", "一、术语指的是内部知识", "1.3 加法公式：a=b+c",
            "Q1. 质量？ A1.\n5 kg", "Q1. 速度？\nA1.\n4.2 磅/秒", "问：质量？\n答 ·\n5 kg",
            "2 例子。词组是指内部知识", "问：顺序？答：\n1 内部知识", "问：顺序？答：甲、\n1 内部知识",
        ):
            with self.subTest(private=private):
                pages = ["第一章 地理\n1.1 概述", private, "问：公开问题？答：公开答案"]
                parser = PDFParser("")
                parser.parse_pages(pages, selected={3})
                self.assertEqual([s.title for s in parser.sections], ["第一章 地理", "1.1 概述"])
                [point] = parser.get_key_points()
                self.assertEqual((point.section, point.subsection), ("第一章 地理", "1.1 概述"))
                if private.startswith("1 "):
                    self.assertEqual(point.identity_section, private)

    def test_questions_footers_and_continued_contents_cannot_become_tags(self):
        parser = PDFParser("")
        parser.parse_pages([
            "第一章 地理\n1.1 概述\n一、哪座是中国首都？ A. 上海 B. 北京 答案：B\n"
            "1 中国首都是北京（对）\n二、参考答案：保密\n1 地球是从太阳向外的第三颗行星\n地名{{c1::北京}}\n9 / 100",
            "目录（续）\n第二章 历史 ...... 12\n第三章 文化 23",
            "第二章 历史……12\n问：仍在概述？答：是\n第二节 气候\n问：最低温？答：一月",
        ])
        self.assertEqual([s.title for s in parser.sections], ["第一章 地理", "1.1 概述", "第二节 气候"])
        cards = AnkiCardGenerator().generate_from_keypoints([vars(p) for p in parser.get_key_points()])
        self.assertEqual(cards[-1].tags, ["第一章 地理", "第二节 气候"])
        self.assertTrue(all(c.tags == ["第一章 地理", "1.1 概述"] for c in cards[:-1]))
        self.assertEqual(cards[-2].identity_section, "第二章 历史……12")
        self.assertEqual(cards[0].back, "B. 北京")
        self.assertIn("对", [c.back for c in cards])
        self.assertEqual(cards[-2].front, "仍在概述？")

    def test_wrapping_does_not_consume_next_definition_or_explicit_question(self):
        parser = PDFParser("")
        first = "第一术语是用来检查一条长句后面是否还存在另一条独立定义的句子"
        parser.parse_pages([first + "\n第二术语是另一个独立定义。\n问：紧跟的问题？答：独立答案"])
        self.assertEqual([kp.text for kp in parser.get_key_points()],
                         [first, "第二术语是另一个独立定义", "问：紧跟的问题？答：独立答案"])

    def test_compound_terms_survive_every_card_type_with_spacing_preserved(self):
        for term, predicate, expected in [
            ("TF-IDF", "是指词频与逆文档频率的乘积", "什么是TF-IDF？"),
            ("Faster R-CNN", "包括区域提议网络和Fast R-CNN两个部分", "Faster R-CNN包括哪些？"),
            ("C++", " 是支持多种编程范式的语言", "什么是C++？"),
            ("H.264", " 是视频压缩编码标准", "什么是H.264？"),
            ("卷积神经网络（CNN）", "是一种前馈神经网络", "什么是卷积神经网络（CNN）？"),
            ("自然语言处理（Natural Language Processing，NLP）", "是研究计算机处理人类语言的技术",
             "什么是自然语言处理（Natural Language Processing，NLP）？"),
            ("处理器 ( CPU )", " 是执行程序指令的硬件", "什么是处理器 ( CPU )？"),
            ("计算机（Computer）", "包括硬件和软件两部分", "计算机（Computer）包括哪些？"),
        ]:
            with self.subTest(term=term):
                parser = PDFParser("")
                parser.parse_pages([term + predicate])
                qa, cloze, concept = AnkiCardGenerator().generate_from_keypoints(
                    [vars(k) for k in parser.key_points])
                self.assertEqual(qa.front, expected)
                self.assertEqual(cloze.plain_sides()[1], term + predicate)
                self.assertEqual(concept.front, "📖 " + term)
                if predicate.strip().startswith("是") and not predicate.startswith("是指"):
                    self.assertEqual(cloze.plain_sides()[0], "［…］" + predicate)

    def test_aliases_keep_the_method_and_skip_negatives_years_and_option_labels(self):
        parser = PDFParser("")
        parser.parse_pages(["ResNet（残差网络）通过引入残差连接解决梯度消失问题。\n"
                            "定义：机器学习（ML）并不是某一个具体算法。\n硬件（CPU）不包括网络设备。\n"
                            "机器学习（ML）是指什么\n卷积网络（CNN）是否需要训练样本\n"
                            "数字（2026）是年份示例。\n选项（A）是一个错误选项。\n"
                            "数学题（第二题）是这次的练习。\nHTTP (协议）是一种传输协议。\n"
                            "判断：处理器（CPU）是硬件。（对）"])
        cards = AnkiCardGenerator().generate_from_keypoints([vars(k) for k in parser.key_points])
        self.assertEqual([c.front for c in cards], [
            "ResNet（残差网络）如何解决梯度消失问题？", "ResNet（残差网络）通过{{c1::引入残差连接}}解决梯度消失问题",
            "📖 ResNet（残差网络）的工作原理", "判断正误：处理器（CPU）是硬件"])
        self.assertEqual([e["line"] for e in parser.issues], [2, 3, 4, 5])

    def test_unfinished_inline_answers_do_not_take_the_next_question_or_its_key(self):
        generator = AnkiCardGenerator()
        for line, expected in (
                ("问：河流？答：Q: City? A: Paris", [("City?", "Paris")]),
                ("Q: River? A: Q: City? A: Paris", [("City?", "Paris")]),
                ("问：河流？\n答：问：城市？答：巴黎", [("城市？", "巴黎")]),
                ("河流？【答案】问：城市？\n答：巴黎", [("城市？", "巴黎")]),
                ("问：河流？答：问2：城市？答2：巴黎", [("城市？", "巴黎")]),
                ("问：河流？答：问：城市{{c5::巴黎}}？答：欧洲", [("城市{{c5::巴黎}}？", "欧洲")]),
                ("问：河流？答：尼罗河问：城市？答.巴黎 问：国家？答：法国", [("河流？", "尼罗河"), ("国家？", "法国")]),
                ("问：河流？答：尼罗河 问：城市？答：", [("河流？", "尼罗河")]),
                ("问：河流？答：尼罗河 城市？答：巴黎", []),
                ("问：河流？答：城市？答：巴黎", []),
                ("问：河流？答：尼罗河问.城市？答：巴黎", [])):
            with self.subTest(line=line):
                parser = PDFParser("")
                parser.parse_pages([line])
                self.assertEqual([issue["line"] for issue in parser.issues], [1])
                self.assertNotIn("巴黎", str(parser.issues))
                cards = generator.generate_from_keypoints([vars(p) for p in parser.key_points], ["qa", "cloze"])
                self.assertEqual([card.note_key for card in cards], expected)
                direct = generator.generate_from_text(line, ["qa", "cloze"])
                self.assertEqual([card.note_key for card in direct], expected)
                for card in cards + direct:
                    if card.front in ("City?", "城市？"):
                        self.assertIsNone(card.original_sides)

    def test_quoted_and_example_answers_are_not_extra_cards_or_choice_options(self):
        answers = ["例如 问：天气？答：晴", "“ Q: City? A: Paris ”", "FAQ: Name? A: Fred",
                   "e.g. Q: Time? A: 6pm", "问：与答：是标记。", "Q: 这类前缀。", "请问：还有什么？"]
        for answer in answers:
            parser = PDFParser("")
            parser.parse_pages(["Q: Example? A: " + answer])
            self.assertFalse(parser.issues, answer)
            cards = AnkiCardGenerator().generate_from_keypoints([vars(p) for p in parser.key_points])
            self.assertEqual([card.note_key for card in cards], [("Example?", answer)])
        self.assertEqual([c.back for c in AnkiCardGenerator().generate_from_text(
            "问：缩写？答：FAQ 问：数值？答：1.5")], ["FAQ", "1.5"])
        parser = PDFParser("")
        parser.parse_pages(['Q: Which? A: "One" A: "Two"'])
        self.assertFalse(parser.key_points)
        self.assertEqual([issue["line"] for issue in parser.issues], [1])

    def test_multiple_inline_questions_have_separate_sides_and_keep_physical_line_numbers(self):
        parser = PDFParser("")
        parser.parse_pages(["问：一加一？答：二。问：三加三？答：六。\n"
                            "Q: Capital? A: Rome. Q: Currency? A: Euro.\n"
                            "问：首题？\n答：甲 问：次题？答：乙 问：末题？\n答案：丙\n"
                            "问：完整？答：丁 问：漏答？\n{{c0::错号}}"])
        self.assertEqual([issue["line"] for issue in parser.issues], [6, 7])
        cards = AnkiCardGenerator().generate_from_keypoints([vars(p) for p in parser.key_points])
        self.assertEqual([c.note_key for c in cards], [
            ("一加一？", "二。"), ("三加三？", "六。"), ("Capital?", "Rome."), ("Currency?", "Euro."),
            ("首题？", "甲"), ("次题？", "乙"), ("末题？", "丙"), ("完整？", "丁")])
        self.assertEqual(cards[0].original_sides, ("一加一？", "二。问：三加三？答：六。"))
        self.assertEqual(cards[4].original_sides, ("首题？", "甲 问：次题？答：乙 问：末题？"))

    def test_attached_question_labels_need_a_complete_second_question_or_cloze(self):
        parser = PDFParser("")
        parser.parse_pages(["问：河流？答：尼罗河问：城市？答：巴黎\n"
                            "Q: A city? A: TokyoQ: Country? A: Japan\n"
                            "问：洲名？答：亚洲Q: City {{c5::台北::见 Q: X? A: Y}}\n"
                            "问：问句？答：请问：还有什么？\n问：简称？答：FAQ: Name? A: Fred\n"
                            "问：格式？答：例如问：谁？答：甲\n问：术语？答：反问：真的？"])
        self.assertFalse(parser.issues)
        cards = AnkiCardGenerator().generate_from_keypoints([vars(p) for p in parser.key_points])
        self.assertEqual([c.note_key for c in cards], [
            ("河流？", "尼罗河"), ("城市？", "巴黎"), ("A city?", "Tokyo"), ("Country?", "Japan"),
            ("洲名？", "亚洲"), ("Q: City {{c5::台北::见 Q: X? A: Y}}", "Q: City 台北"),
            ("问句？", "请问：还有什么？"), ("简称？", "FAQ: Name? A: Fred"),
            ("格式？", "例如问：谁？答：甲"), ("术语？", "反问：真的？")])
        self.assertEqual(cards[0].original_sides, ("河流？", "尼罗河问：城市？答：巴黎"))

    def test_inline_clozes_do_not_expose_the_previous_answer_or_split_hints(self):
        line = "问：二加二？答：四 问：元素{{c1::氢}}和{{c2::氧}} 答：氢、氧"
        generator = AnkiCardGenerator()
        qa, cloze = generator.generate_from_text(line, ["qa", "cloze"])
        self.assertEqual(qa.note_key, ("二加二？", "四"))
        self.assertEqual(cloze.plain_sides(), ("元素［…］和［…］", "元素氢和氧"))
        self.assertEqual(cloze.original_sides[0], line)
        parser = PDFParser("")
        parser.parse_pages(["{{c1::甲}}。答案：甲。{{c1::乙}}。答案：乙\n"
                            "问：前缀的写法？答：如 Q: 这类前缀。\n"
                            "词语{{c1::秘密::见 Q: 问？ A: 答}}"])
        self.assertFalse(parser.issues)
        cards = generator.generate_from_keypoints([vars(p) for p in parser.key_points])
        self.assertEqual([c.plain_sides() for c in cards], [
            ("［…］。", "甲。"), ("［…］。", "乙。"), ("前缀的写法？", "如 Q: 这类前缀。"), ("词语［…］", "词语秘密")])

    def test_explanation_may_end_with_a_separate_question_but_not_a_quoted_example(self):
        parser = PDFParser("")
        parser.parse_pages(["问：甲？答：一\n解析：这里是例句。问：乙？\n答：二\n"
                            "四季{{c2::春}}和{{c3::秋}}\nExplanation: Two seasons. Q: More? A: Summer.\n"
                            "问：丙？答：三\n【解析】举例 问：谁？答：甲\n"
                            "问：丁？答：四\n解释：第四题。问：哪个{{c5::城市}}"])
        self.assertFalse(parser.issues)
        cards = AnkiCardGenerator().generate_from_keypoints([vars(p) for p in parser.key_points])
        self.assertEqual([c.note_key for c in cards], [
            ("甲？", "一\n解析：这里是例句。"), ("乙？", "二"),
            ("四季{{c2::春}}和{{c3::秋}}", "Explanation: Two seasons."), ("More?", "Summer."),
            ("丙？", "三\n【解析】举例 问：谁？答：甲"), ("丁？", "四\n解释：第四题。"),
            ("问：哪个{{c5::城市}}", "问：哪个城市")])
        self.assertIsNone(cards[-1].original_sides)

    def test_explicit_qa_joins_only_clear_answer_continuations(self):
        parser = PDFParser("")
        parser.parse_pages(["问：四季？答：春、夏、\n秋、冬。\nQ: Colours?\nA: Red, green,\nand blue.\n"
                            "问：大小？\n答：\n小、中、大。\n问：{{c1::北京}}是首都？\n答案：补充说明，\n第二部分。"])
        self.assertFalse(parser.issues)
        cards = AnkiCardGenerator().generate_from_keypoints([vars(k) for k in parser.key_points])
        self.assertEqual([c.plain_sides() for c in cards], [
            ("四季？", "春、夏、秋、冬。"), ("Colours?", "Red, green, and blue."),
            ("大小？", "小、中、大。"), ("［…］是首都？", "北京是首都？\n补充说明，第二部分。")])
        self.assertEqual(cards[0].original_sides, ("四季？", "春、夏、"))
        self.assertEqual(cards[1].original_sides, ("Colours?", "Red, green,"))

    def test_decimal_answers_are_not_list_numbers_or_the_next_chapter(self):
        for stem in ("问：读数？答：", "Q: Reading?\nA:", "Q1: Reading?\nA1:", "Q1. Reading? A1:"):
            for value in ("3.14159", "2.5 kg", "１．５ ㎏", "10.5 m/s²", "1.2 × 10³", "23.5℃", "2.5 kg、\n3.4 kg"):
                with self.subTest(stem=stem, value=value):
                    parser = PDFParser("")
                    pages = [f"第一章 物理\n1.1 测量\n{stem}\n{value}", "问：其他？答：公开"]
                    parser.parse_pages(pages)
                    self.assertFalse(parser.issues)
                    cards = AnkiCardGenerator().generate_from_keypoints([vars(p) for p in parser.key_points])
                    self.assertEqual([c.back for c in cards], [value.replace("\n", ""), "公开"])
                    parser.parse_pages(pages, selected={2})
                    [point] = parser.get_key_points()
                    self.assertEqual((point.section, point.subsection), ("第一章 物理", "1.1 测量"))

        parser = PDFParser("")
        parser.parse_pages(["第一章 物理\n1.1 测量\n问：读数？答：\n1.2 单位不详\n问：公开？答：正常\n"
                            "1.3 交流电\n问：下一题？答：下一节"])
        self.assertEqual([(r["page"], r["line"]) for r in parser.issues], [(1, 3)])
        self.assertEqual([p.subsection for p in parser.get_key_points()], ["1.1 测量", "1.3 交流电"])

    def test_answer_continuations_never_cross_pages_or_consume_another_entry(self):
        for following in ("问：后一题？答：乙", "单选题：哪项？\nA. 甲\nB. 乙\n答案：B",
                          "损失函数用于衡量预测误差。", "数据库是一种存储数据的软件系统。"):
            with self.subTest(following=following):
                parser = PDFParser("")
                parser.parse_pages(["问：前题？答：甲、\n" + following, "问：第三题？\n答：春、夏、", "秋、冬。"])
                self.assertEqual([(r["page"], r["line"]) for r in parser.issues], [(1, 1), (2, 1)])
                [point] = parser.key_points
                self.assertTrue(following.startswith(point.text))
                self.assertNotIn("前题", point.text)

    def test_answer_labels_pair_with_unprefixed_and_numbered_questions_without_guessing(self):
        text = ("1.光年是什么？答：距离单位\n2、两加三等于几？答案：五\n（3） 问：地球绕什么转？答：太阳\n"
                "4) Q: Capital of France? A: Paris\n第一题：谁写了《背影》？【答案】朱自清\n"
                "Who wrote Hamlet?\nAnswer: Shakespeare\n3.14 是哪个常数的近似值？\n答：圆周率")
        expected = [("光年是什么？", "距离单位"), ("两加三等于几？", "五"), ("地球绕什么转？", "太阳"),
                    ("Capital of France?", "Paris"), ("谁写了《背影》？", "朱自清"),
                    ("Who wrote Hamlet?", "Shakespeare"), ("3.14 是哪个常数的近似值？", "圆周率")]
        parser = PDFParser("")
        parser.parse_pages([text])
        self.assertFalse(parser.issues)
        generator = AnkiCardGenerator()
        cards = generator.generate_from_keypoints([vars(p) for p in parser.key_points])
        self.assertEqual([c.note_key for c in cards], expected)
        self.assertEqual({c.card_type for c in cards}, {"qa"})
        for raw, pair in zip(text.splitlines()[:5], expected):
            self.assertEqual([c.note_key for c in generator.generate_from_text(raw)], [pair])
        parser.parse_pages(["第六题：同页缺答？", "答案：跨页\n2. 未作答？\n\n答：跨空行\n问：正常？答：保留"])
        self.assertEqual([p.text for p in parser.key_points], ["问：正常？答：保留"])

    def test_numbered_labels_pair_before_parsing_choices_blanks_and_inline_questions(self):
        text = ("Q1: Capital?\nA1: Rome Q2: Weather? A2: Sunny\n问题３：作者？答案3：甲\n"
                "问 4：下一题？\n答 4：乙\nQuestion 5: Which? A. Blue B. Red\nAnswer 5: B\n"
                "问6：___和___。答案6：春、夏\nQ7: Range A1:B2? A7: four cells\nQ8: Country? Answer: Italy")
        expected = [("Capital?", "Rome"), ("Weather?", "Sunny"), ("作者？", "甲"), ("下一题？", "乙"),
                    ("Which?\nA. Blue\nB. Red", "B. Red"), ("{{c1::春}}和{{c2::夏}}。", "春和夏。"),
                    ("Range A1:B2?", "four cells"), ("Country?", "Italy")]
        parser = PDFParser("")
        parser.parse_pages([text])
        self.assertFalse(parser.issues)
        generator = AnkiCardGenerator()
        notes = generator.generate_from_keypoints([vars(p) for p in parser.key_points])
        self.assertEqual([c.note_key for c in notes], expected)
        self.assertEqual(notes[-1].original_sides, ("Q8: Country?", "Italy"))
        direct = generator.generate_from_text(text, ["qa", "cloze"])
        self.assertEqual([c.note_key for c in direct], expected)

    def test_numbered_questions_with_dots_are_not_study_definitions_or_extra_clozes(self):
        from core.batch import TYPE_NAMES, generate_batch

        guids = set()
        for text in ("Q4: 电阻是多少？ A4: 470 Ω", "Q4. 电阻是多少？ A4 ： 470 Ω",
                     "Q４．电阻是多少？\nA４． 470 Ω", "问题4．电阻是多少？答案4：470 Ω",
                     "Q4. 电阻是多少？ A4. 470 Ω", "Q4. 电阻是多少？\nA4: 470 Ω"):
            for types in (["qa"], list(TYPE_NAMES)):
                with self.subTest(text=text, types=types):
                    [card], stats = generate_batch([], types, text=text, paste_format="text")
                    self.assertEqual((card.card_type, *card.note_key), ("qa", "电阻是多少？", "470 Ω"))
                    self.assertFalse(stats["files"][0]["issues"])
                    exporter = AnkiExporter()
                    exporter.add_cards([card])
                    guids.add(exporter.deck.notes[0].guid)
        self.assertEqual(len(guids), 1)

    def test_dotted_answers_after_short_prompts_and_clozes_stay_on_the_back(self):
        from core.batch import TYPE_NAMES, generate_batch

        text = ("Q1. 疑问 A1. 测试 Q2. 内容 A2. 结果\nQ3. 水的化学式是{{c1::水}} A3. H2O\n"
                "问题４．金属？{{c1::铁}}\n答案４．Fe\nQ5. 计算 A1:B2 A5. 四格\n"
                "Q6．{{c1::盐}}的化学式 A6. NaCl")
        cards, stats = generate_batch([], list(TYPE_NAMES), text=text, paste_format="text")
        self.assertFalse(stats["files"][0]["issues"])
        self.assertEqual([card.note_key for card in cards], [
            ("疑问", "测试"), ("内容", "结果"), ("水的化学式是{{c1::水}}", "H2O"),
            ("金属？{{c1::铁}}", "Fe"), ("计算 A1:B2", "四格"), ("{{c1::盐}}的化学式", "NaCl"),
        ])

    def test_dotted_question_boundaries_preserve_examples_and_reject_uncertain_keys(self):
        parser = PDFParser("")
        parser.parse_pages(["问：月份？答：三月 Q4. 电阻是多少？ A4: 470 Ω Q5. 水？ A5. H2O\n"
                            "Q6. 查找 A1:B2？\nA6. 四格\n"
                            "问：示例？答：例如 Q4. 标签？ A4: 保留\n"
                            "Q7. 电阻是多少？ A8: 保密\nQ9. 电阻是多少？ 470 Ω\n"
                            "Q4.5 电阻是多少？ A4: 隐藏\nQ10. 选择？ A. 甲 B. 乙\n答案：A"])
        cards = AnkiCardGenerator().generate_from_keypoints([vars(p) for p in parser.key_points])
        self.assertEqual([card.back for card in cards],
                         ["三月", "470 Ω", "H2O", "四格", "例如 Q4. 标签？ A4: 保留", "A. 甲"])
        self.assertEqual(cards[3].front, "查找 A1:B2？")
        self.assertEqual([issue["line"] for issue in parser.issues], [5, 6, 7])
        self.assertIn("编号不一致", parser.issues[0]["message"])
        self.assertNotIn("保密", str(parser.issues))

    def test_attached_numbered_pairs_need_answer_evidence_and_preserve_line_numbers(self):
        text = ("问1：河流？答1：尼罗河问题２：城市{{c5::巴黎}}？答案２：补充\n"
                "Q1. River? A1. NileQ2.City? A2. ParisQuestion 3: Country? Answer 3: France\n"
                "问：来源？答：长江问2：河流乙？\n答2：辽河问3：河流丙？答3：淮河\n"
                "问1：甲？答1：乙问2：丙？答3：保密\n"
                "Q1: Quarter? A1: 2025Q2: 15%Q2. Time? A2. June\n"
                "Q1: Code? A1: FAQ2: Is it open? A2: Yes\n"
                "问1：例句？答1：例如问2：天气？答2：晴\n"
                "问1：首都{{c1::新德里::提示问2：地点？答2：首都}}？答1：南亚")
        expected = [("河流？", "尼罗河"), ("城市{{c5::巴黎}}？", "补充"), ("River?", "Nile"),
                    ("City?", "Paris"), ("Country?", "France"), ("来源？", "长江"), ("河流乙？", "辽河"),
                    ("河流丙？", "淮河"), ("甲？", "乙"), ("Quarter?", "2025Q2: 15%"), ("Time?", "June"),
                    ("Code?", "FAQ2: Is it open? A2: Yes"), ("例句？", "例如问2：天气？答2：晴"),
                    ("首都{{c1::新德里::提示问2：地点？答2：首都}}？", "南亚")]
        parser = PDFParser("")
        parser.parse_pages([text])
        self.assertEqual([i["line"] for i in parser.issues], [5])
        self.assertIn("编号不一致", parser.issues[0]["message"])
        self.assertNotIn("保密", str(parser.issues))
        generator = AnkiCardGenerator()
        cards = generator.generate_from_keypoints([vars(p) for p in parser.key_points], ["qa", "cloze"])
        self.assertEqual([card.note_key for card in cards], expected)
        self.assertEqual([c.note_key for c in generator.generate_from_text(text, ["qa", "cloze"])], expected)

    def test_ranges_and_quarter_labels_in_numbered_answers_do_not_swallow_the_next_question(self):
        text = ("问1：表格？答1：=SUM(Q1:A2)+MAX(Q3:Z9)\n"
                "Q1: Billing? A1: 2025 Q2: 12% Q2: Result? A2: Up\n"
                "Q3: Formula? A3: =SUM(Q1:$AB$42) Q4: Units?\nA4: kg\n"
                "Q5: Source? A5: Q1:R10 Q6:A3? A6: Paper\n"
                "Q7: Location? A7: Q1:R10 Q8: Colour A8: Green\n"
                "Q9: Range? A9: =SUM(Q1:R10) Q10: Which? A11: Wrong\n"
                "Q1: First? A1: One Q2: Formula =SUM(Q1:A2)? A2: Two\n"
                "Q3: Next? A3: Three Q4: Q1:R10? A4: Four")
        expected = [("表格？", "=SUM(Q1:A2)+MAX(Q3:Z9)"), ("Billing?", "2025 Q2: 12%"), ("Result?", "Up"),
                    ("Formula?", "=SUM(Q1:$AB$42)"), ("Units?", "kg"), ("Source?", "Q1:R10"),
                    ("A3?", "Paper"), ("Location?", "Q1:R10"), ("Colour", "Green"), ("Range?", "=SUM(Q1:R10)"),
                    ("First?", "One"), ("Formula =SUM(Q1:A2)?", "Two"), ("Next?", "Three"), ("Q1:R10?", "Four")]
        parser = PDFParser("")
        parser.parse_pages([text])
        self.assertEqual([i["line"] for i in parser.issues], [7])
        self.assertIn("编号不一致", parser.issues[0]["message"])
        generator = AnkiCardGenerator()
        cards = generator.generate_from_keypoints([vars(p) for p in parser.key_points])
        self.assertEqual([card.note_key for card in cards], expected)
        self.assertEqual([card.note_key for card in generator.generate_from_text(text)], expected)

    def test_quarters_paper_sizes_and_decimal_identifiers_remain_plain_text(self):
        parser = PDFParser("")
        parser.parse_pages(["Q1: When? A1: In Q4. The total grew. Q2. What size? Use A4. Why? A2: It fits.\n"
                            "问：纸张？答：A4. 推荐 Q4. 采购\nQ4.5 是一个评分值而非编号"])
        cards = AnkiCardGenerator().generate_from_keypoints([vars(p) for p in parser.key_points], ["qa"])
        self.assertFalse(parser.issues)
        self.assertEqual([c.note_key for c in cards], [
            ("When?", "In Q4. The total grew."), ("What size? Use A4. Why?", "It fits."),
            ("纸张？", "A4. 推荐 Q4. 采购"), ("什么是Q4.5？", "Q4.5 是一个评分值而非编号"),
        ])

    def test_mismatched_numbered_questions_report_the_original_line_and_do_not_cross_pages(self):
        parser = PDFParser("")
        parser.parse_pages(["Q1: Capital?\nA2: Rome\n问题3：甲？答4：错\n问5：正确？答5：是\nQ6: Next?",
                            "A6: Never paired\nQ1: A1:B2\nQ7: One? A7: 1 Q8: Two? A9: incorrect"])
        notes = AnkiCardGenerator().generate_from_keypoints([vars(p) for p in parser.key_points])
        self.assertEqual([n.note_key for n in notes], [("正确？", "是"), ("One?", "1")])
        self.assertEqual([(i["page"], i["line"]) for i in parser.issues], [(1, 1), (1, 3), (2, 3)])
        self.assertTrue(all("编号不一致" in i["message"] for i in parser.issues))

    def test_mixed_labels_split_complete_questions_but_keep_examples_and_later_valid_answers(self):
        text = ("Q: Who?\nA: Adam Q2: Who else? A2: Beth\n"
                "问：还有？答：继续。问题4：时间？\n答案4：早晨\n"
                "问：材料？答：例如 问2：示范？答2：示范答案\n"
                "Q1: One? A1: answer Q2: Two? A3: wrong Q: Third? A: last")
        parser = PDFParser("")
        parser.parse_pages([text])
        notes = AnkiCardGenerator().generate_from_keypoints([vars(p) for p in parser.key_points])
        self.assertEqual([n.back for n in notes], ["Adam", "Beth", "继续。", "早晨",
                                                   "例如 问2：示范？答2：示范答案", "answer", "last"])
        self.assertEqual(notes[0].original_sides, ("Who?", "Adam Q2: Who else? A2: Beth"))
        self.assertEqual([i["line"] for i in parser.issues], [6])

    def test_next_line_explanations_stay_on_back_without_changing_original_identity(self):
        generator = AnkiCardGenerator()
        for stem in ["问：最大行星？答：木星", "Which planet?\nAnswer: Jupiter", "木星是恒星（错）",
                     "判断：木星是恒星\n答案：错误", "最大行星是___。\n答案：木星", "行星{{c1::木星}}",
                     "最大行星是{{c2::木星}}。\n答案：木星", "问：哪颗行星？答：{{c1::木星}}",
                     "问：有哪两颗？答：木星、\n火星", "问：{{c1::木星}}旁边？答：火星"]:
            with self.subTest(stem=stem):
                parser = PDFParser("")
                parser.parse_pages([stem])
                [old] = generator.generate_from_keypoints([vars(p) for p in parser.key_points])
                extra = "【解析】体积最大。木星是太阳系最大的行星。"
                parser.parse_pages([stem + "\n" + extra + "\n问：下一题？答：保留"])
                self.assertFalse(parser.issues)
                card, other = generator.generate_from_keypoints([vars(p) for p in parser.key_points])
                self.assertEqual(other.note_key, ("下一题？", "保留"))
                self.assertEqual(card.front, old.front)
                self.assertEqual(card.plain_sides()[1], old.plain_sides()[1] + "\n" + extra)
                self.assertEqual(card.original_sides, old.original_sides or old.note_key)
                self.assertEqual(generator.generate_from_text(stem + "\n" + extra, ["qa", "cloze"])[0].note_key,
                                 card.note_key)

    def test_explanations_do_not_cross_pages_or_turn_into_answers(self):
        parser = PDFParser("")
        parser.parse_pages(["问：完整？答：甲", "解析：木星是太阳系最大的行星。\n问：缺答？答：\n解析：误答"
                            "\n问：另一题？答：乙\n\nExplanation: missing\n问：最后？答：丙\n解析：{{c1::隐藏}}"])
        cards = AnkiCardGenerator().generate_from_keypoints([vars(p) for p in parser.key_points])
        self.assertEqual([c.back for c in cards], ["甲", "乙", "丙"])
        self.assertEqual([(e["page"], e["line"]) for e in parser.issues], [(2, i) for i in (1, 2, 3, 6, 8)])

    def test_unanswered_heading_is_not_a_definition(self):
        cards = AnkiCardGenerator().generate_from_text("什么是机器学习算法？", ["qa", "concept", "cloze"])
        self.assertEqual(cards, [])

    def test_composition_usage_and_advantage_sentences_are_standalone_questions(self):
        examples = [
            ("卷积神经网络由", "卷积层、池化层和全连接层", "组成", "卷积神经网络的组成"),
            ("网络路由器主要由", "处理器和缓冲区", "构成", "网络路由器的组成"),
            ("损失函数用于", "衡量模型预测值与真实值之间的差距", "", "损失函数的用途"),
            ("太阳能主要用于", "发电", "", "太阳能的用途"),
            ("卷积神经网络的优势是", "局部连接和权重共享", "", "卷积神经网络的优势"),
        ]
        parser = PDFParser("")
        parser.parse_pages(["。\n".join(a + b + c for a, b, c, _ in examples)])
        self.assertEqual(len(parser.key_points), len(examples))
        for point, (prefix, value, suffix, label) in zip(parser.key_points, examples):
            qa, cloze, concept = AnkiCardGenerator().generate_from_keypoints([vars(point)])
            self.assertEqual(qa.front, prefix + "什么" + suffix + "？")
            self.assertEqual(cloze.front, prefix + "{{c1::" + value + "}}" + suffix)
            self.assertEqual(concept.front, "📖 " + label)
            self.assertEqual(qa.back, cloze.plain_sides()[1])

    def test_list_numbers_are_not_terms_or_headings_and_equal_facts_are_deduplicated(self):
        parser = PDFParser("")
        parser.parse_pages(["第一章 导论\n一、基础知识\n1. 梯度下降是常用的优化算法。\n2、梯度下降是常用的优化算法。\n"
                            "一、细胞膜的主要功能是控制物质进出细胞\n（4）定义：光年是长度单位。\n"
                            "• 水的化学式是H2O。\n（五）鱼类不是哺乳动物。\n问：尾题？答：尾答"])
        self.assertEqual([issue["line"] for issue in parser.issues], [8])
        self.assertEqual([section.title for section in parser.sections], ["第一章 导论", "一、基础知识"])
        cards = AnkiCardGenerator().generate_from_keypoints([vars(p) for p in parser.key_points])
        self.assertTrue(all(c.tags == ["第一章 导论", "一、基础知识"] for c in cards))
        self.assertEqual([c.front for c in cards if c.card_type == "qa"],
                         ["什么是梯度下降？", "细胞膜的主要功能是什么？", "光年的定义是什么？", "水的化学式是什么？", "尾题？"])
        self.assertEqual(cards[0].original_sides[0], "什么是1. 梯度下降？")
        self.assertEqual(cards[1].front, "{{c1::梯度下降}}是常用的优化算法")
        self.assertEqual(cards[2].front, "📖 梯度下降")

    def test_decimal_terms_and_explicit_exercises_keep_their_numbers(self):
        parser = PDFParser("")
        parser.parse_pages(["1.5T 磁共振是常用的成像方法。\n3D 建模是建立三维模型的过程。\n"
                            "1.2 版本是首个稳定发布的版本。\n6. 太阳是{{c1::恒星}}。\n7. 哪个是质数？ A. 4 B. 5 答案：B"])
        cards = AnkiCardGenerator().generate_from_keypoints([vars(p) for p in parser.key_points])
        self.assertEqual([c.front for c in cards if c.card_type == "qa"],
                         ["什么是1.5T 磁共振？", "什么是3D 建模？", "什么是1.2 版本？", "7. 哪个是质数？\nA. 4\nB. 5"])
        self.assertTrue(any(c.front == "6. 太阳是{{c1::恒星}}" for c in cards))

    def test_labelled_definitions_include_single_character_terms_and_mask_only_the_explanation(self):
        cases = [
            ("定义：光年是长度单位", "光年", "长度单位"),
            ("定义：栈是后进先出的数据结构", "栈", "后进先出的数据结构"),
            ("定义：水是液体", "水", "液体"),
            ("名词解释：深度学习，是机器学习的一个分支", "深度学习", "机器学习的一个分支"),
            ("概念：热量是指在热传递过程中转移的能量", "热量", "在热传递过程中转移的能量"),
            ("【定义】信息熵是刻画信息不确定性的度量", "信息熵", "刻画信息不确定性的度量"),
            ("[定义] 贝叶斯网络是有向无环图", "贝叶斯网络", "有向无环图"),
            ("名词解释：人工智能（AI）是计算机科学的一个分支", "人工智能（AI）", "计算机科学的一个分支"),
            ("名词解释：指令系统是指令的集合", "指令系统", "指令的集合"),
            ("术语：地壳指地球表面的固体外壳", "地壳", "地球表面的固体外壳"),
            ("【概念】先入先出：最先入队的元素最先移出", "先入先出", "最先入队的元素最先移出"),
        ]
        parser = PDFParser("")
        parser.parse_pages(["。\n".join(text for text, _, _ in cases)])
        self.assertEqual(len(parser.key_points), len(cases))
        generator = AnkiCardGenerator()
        for point, (text, term, detail) in zip(parser.key_points, cases):
            with self.subTest(text=text):
                qa, cloze, concept = generator.generate_from_keypoints([vars(point)])
                self.assertEqual(qa.note_key, (term + "的定义是什么？", text))
                self.assertEqual(concept.note_key, ("📖 " + term, text))
                self.assertEqual(cloze.front, text.removesuffix(detail) + "{{c1::" + detail + "}}")
                self.assertEqual(cloze.plain_sides()[1], text)
                if term == "光年":
                    self.assertEqual(cloze.original_sides[0], "定义：{{c1::光年是长度单位}}")

    def test_explicit_meanings_keep_quoted_terms_and_words_starting_with_zhi_intact(self):
        rows = [
            ("所谓“光年”，是", "光年", "光在一年中走过的距离"),
            ("所谓「缓存」，指的是", "缓存", "临时保存的数据"),
            ("所谓深度学习，是指", "深度学习", "使用多层网络的学习方法"),
            ("内存（RAM）指的是", "内存（RAM）", "临时存储数据的硬件"),
            ("动量，指的是", "动量", "质量与速度的乘积"),
            ("熵指的是", "熵", "系统的无序程度"),
            ("所谓手指指的是", "手指", "手的分支部分"),
            ("指南针是", "指南针", "指示方向的工具"),
            ("计算机程序是", "计算机程序", "指令序列"),
        ]
        parser = PDFParser("")
        parser.parse_pages(["。".join(prefix + value for prefix, _, value in rows)])
        self.assertEqual(len(parser.key_points), len(rows))
        for point, (prefix, term, value) in zip(parser.key_points, rows):
            qa, cloze, concept = AnkiCardGenerator().generate_from_keypoints([vars(point)])
            self.assertEqual(qa.note_key, (term + "的定义是什么？", prefix + value))
            self.assertEqual(cloze.front, prefix + "{{c1::" + value + "}}")
            self.assertEqual(concept.front, "📖 " + term)
            if term == "熵":
                self.assertEqual(qa.original_sides[0], "什么是熵指的？")
            if term == "指南针":
                self.assertEqual(cloze.original_sides[0], "指南针是指{{c1::示方向的工具}}")
        text = "软件的主要功能是指导用户完成设置"
        [card] = AnkiCardGenerator().generate_from_text(text, ["cloze"])
        self.assertEqual(card.front, "软件的主要功能是{{c1::指导用户完成设置}}")

    def test_definition_labels_never_convert_negations_or_open_questions_into_facts(self):
        texts = ["名词解释：算法不是指某种编程语言", "定义：鱼类，不是哺乳动物", "【概念】地壳是什么？",
                 "术语：如果温度是常数", "定义：熵是指什么", "[定义] 算法不包括在线推断",
                 "所谓“效率”，并不是指工作时长", "所谓热量，是否指热能？", "动量指的是什么？",
                 "热量指的是不是热能", "如果热量指的是能量变化", "功并非指的是力的大小"]
        parser = PDFParser("")
        parser.parse_pages(["\n".join(texts)])
        self.assertFalse(parser.key_points)
        self.assertEqual([issue["line"] for issue in parser.issues], list(range(1, len(texts) + 1)))
        for text in texts:
            self.assertEqual(AnkiCardGenerator().generate_from_text(text, ["qa", "cloze", "concept"]), [])

    def test_explicit_attributes_keep_the_question_and_hide_the_stated_value(self):
        examples = [
            ("细胞膜的主要功能是", "控制物质进出细胞", "细胞膜的主要功能"),
            ("叶绿体的功能：", "进行光合作用", "叶绿体的功能"),
            ("人工智能的三大要素是", "数据、算法和算力", "人工智能的三大要素"),
            ("信号的基本特征为：", "振幅、频率和相位", "信号的基本特征"),
            ("神经网络（NN）的主要作用是", "提取复杂特征", "神经网络（NN）的主要作用"),
            ("软件的定义是指", "程序和相关的文档", "软件的定义"),
            ("计划的作用是", "指导工作", "计划的作用"),
            ("水的化学式为", "H2O", "水的化学式"),
        ]
        parser = PDFParser("")
        parser.parse_pages(["。\n".join(prefix + value for prefix, value, _ in examples)])
        self.assertEqual(len(parser.key_points), len(examples))
        for point, (prefix, value, label) in zip(parser.key_points, examples):
            qa, cloze, concept = AnkiCardGenerator().generate_from_keypoints([vars(point)])
            self.assertEqual(qa.note_key, (label + "是什么？", prefix + value))
            self.assertEqual(cloze.front, prefix + "{{c1::" + value + "}}")
            self.assertEqual(concept.front, "📖 " + label)
        first = AnkiCardGenerator().generate_from_keypoints([vars(parser.key_points[0])])
        self.assertEqual(first[0].original_sides[0], "什么是细胞膜的主要功能？")
        self.assertEqual(first[1].original_sides[0], "{{c1::细胞膜的主要功能}}是控制物质进出细胞")
        for text in ("软件的功能是什么", "光合作用的主要功能是否需要阳光", "数据库的主要功能不是播放音乐",
                     "水的化学式是？", "系统的功能：……"):
            self.assertFalse(AnkiCardGenerator().generate_from_text(text), text)

    def test_usage_in_a_definition_and_usage_on_the_following_line_are_distinct(self):
        first = "数据库系统是一种用于管理和组织数据并且保证数据完整性的软件系统"
        second = "损失函数用于衡量预测误差"
        parser = PDFParser("")
        parser.parse_pages([first + "\n" + second + "。"])
        qa = AnkiCardGenerator().generate_from_keypoints([vars(p) for p in parser.key_points], ["qa"])
        self.assertEqual([c.plain_sides() for c in qa], [("什么是数据库系统？", first), ("损失函数用于什么？", second)])
        for text in ("系统由什么组成", "模型用于什么", "工具不能用于代替人工检查"):
            self.assertFalse(AnkiCardGenerator().generate_from_text(text, ["qa", "cloze", "concept"]))

    def test_causal_statements_and_comparisons_preserve_explicit_qualifiers(self):
        examples = [
            ("昼夜交替的原因是地球自转", "昼夜交替的原因是什么？", "地球自转"),
            ("冰融化是因为吸收了热量", "冰融化的原因是什么？", "吸收了热量"),
            ("过度训练可能会导致模型过拟合", "过度训练可能会导致什么结果？", "模型过拟合"),
            ("因为水分蒸发，所以地面逐渐变干", "为什么地面逐渐变干？", "水分蒸发"),
            ("由于地球自转，出现了昼夜交替现象", "为什么出现了昼夜交替现象？", "地球自转"),
            ("数组和链表的区别在于元素存储方式不同", "数组和链表的区别是什么？", "元素存储方式不同"),
            ("栈与队列的主要区别是出入顺序不同", "栈与队列的主要区别是什么？", "出入顺序不同"),
        ]
        parser = PDFParser("")
        parser.parse_pages(["。".join(text for text, _, _ in examples)])
        self.assertEqual(len(parser.key_points), len(examples))
        for point, (text, question, answer) in zip(parser.key_points, examples):
            qa, cloze, concept = AnkiCardGenerator().generate_from_keypoints([vars(point)])
            self.assertEqual(qa.front, question)
            self.assertEqual(cloze.front, text.replace(answer, "{{c1::" + answer + "}}"))
            self.assertNotIn(answer, concept.front)
            for card in (qa, cloze, concept):
                self.assertEqual(card.plain_sides()[1], text)

    def test_cause_questions_and_denials_do_not_imply_an_effect(self):
        for text in ("训练时间增加不一定导致过拟合", "训练时间增加未必会导致过拟合",
                     "训练时间增加会导致过拟合吗", "训练时间增加可能导致哪些结果",
                     "由于天气变化，是否会导致交通延误", "两者的区别在于元素存储方式不同"):
            self.assertFalse(AnkiCardGenerator().generate_from_text(text, ["qa", "cloze", "concept"]), text)

    def test_process_cards_hide_the_method_or_action_and_keep_the_complete_statement(self):
        examples = [
            ("反向传播算法通过链式法则计算梯度，更新网络参数", "反向传播算法如何计算梯度？", "链式法则"),
            ("ResNet通过引入残差连接，解决了梯度消失问题", "ResNet如何解决梯度消失问题？", "引入残差连接"),
            ("注意力机制允许模型在处理序列数据时，动态地关注不同位置的信息",
             "注意力机制允许模型在处理序列数据时做什么？", "动态地关注不同位置的信息"),
            ("梯度下降通过不断更新参数来降低误差", "梯度下降如何降低误差？", "不断更新参数"),
            ("模型通过交叉验证来判断是否存在过拟合", "模型如何判断是否存在过拟合？", "交叉验证"),
        ]
        parser = PDFParser("")
        parser.parse_pages(["。".join(text for text, _, _ in examples)])
        self.assertEqual(len(parser.key_points), len(examples))
        for point, (text, question, answer) in zip(parser.key_points, examples):
            qa, cloze, concept = AnkiCardGenerator().generate_from_keypoints([vars(point)])
            self.assertEqual(qa.front, question)
            self.assertEqual(cloze.front, text.replace(answer, "{{c1::" + answer + "}}"))
            for card in (qa, cloze, concept):
                front, back = card.plain_sides()
                self.assertNotIn(answer, front)
                self.assertEqual(back, text)

    def test_explicit_method_outcomes_become_independent_questions_and_clozes(self):
        examples = [
            ("ResNet通过引入残差连接，解决了深层网络中的梯度消失问题，使得训练非常深的网络成为可能",
             "ResNet如何解决深层网络中的梯度消失问题？", "引入残差连接", "训练非常深的网络成为可能"),
            ("缓存通过复用数据，减少了重复计算，从而提高响应速度",
             "缓存如何减少重复计算？", "复用数据", "提高响应速度"),
            ("模型通过调整参数来降低误差，因此可能提高预测精度",
             "模型如何降低误差？", "调整参数", "可能提高预测精度"),
        ]
        parser = PDFParser("")
        parser.parse_pages(["。".join(text for text, *_ in examples)])
        self.assertEqual(len(parser.key_points), len(examples))
        for point, (text, question, method, effect) in zip(parser.key_points, examples):
            first, second, cloze, outcome, concept = AnkiCardGenerator().generate_from_keypoints([vars(point)])
            self.assertEqual(first.note_key, (question, method))
            self.assertEqual(second.front, question.replace("如何", "").replace("？", "后有什么效果？"))
            self.assertEqual(second.back, effect)
            self.assertEqual(first.original_sides, (question, text))
            previous = text.replace(method, "{{c1::" + method + "}}")
            self.assertEqual(cloze.original_sides, (previous, text))
            self.assertEqual(cloze.front, previous.rsplit("，", 1)[0])
            self.assertTrue(outcome.front.endswith("{{c1::" + effect + "}}"))
            self.assertIsNone(outcome.original_sides)
            for card in (first, second, cloze, outcome, concept):
                self.assertNotIn(method, card.plain_sides()[0])
                self.assertNotIn(effect, card.plain_sides()[0])
            self.assertEqual(cloze.plain_sides()[1], text.rsplit("，", 1)[0])
            self.assertIn(effect, outcome.plain_sides()[1])
            self.assertEqual(concept.back, text)

    def test_no_extra_effect_for_unmarked_tails_multiple_clauses_or_exercises(self):
        generator = AnkiCardGenerator()
        for suffix in ("，继续观察数据", "，从而提高速度，但降低精度", "，从而获得什么", "，因此请继续学习"):
            text = "缓存通过复用数据来减少重复计算" + suffix
            self.assertEqual(len(generator.generate_from_text(text)), 1)
        prompt = "问：缓存有何作用？答：缓存通过复用数据来减少重复计算，从而提高速度"
        self.assertEqual(len(generator.generate_from_text(prompt, ["qa", "concept", "cloze"])), 1)

    def test_process_cards_skip_passage_denials_and_questions(self):
        for text in ("公交车通过隧道后降低行驶速度", "代码通过测试后更新系统配置",
                     "算法通过调整参数无法降低误差", "模型未通过调整参数提高准确率",
                     "系统不允许用户在登录前修改设置", "如何通过调整参数降低误差"):
            self.assertFalse(AnkiCardGenerator().generate_from_text(text, ["qa", "cloze", "concept"]), text)

    def test_named_equations_keep_the_original_expression_off_both_fronts(self):
        parser = PDFParser("")
        formulas = [("牛顿第二定律", "：", "F=ma"), ("勾股定理", ": ", "a²+b²=c²"),
                    ("三角形面积公式", "为 ", "S=ah/2"), ("圆面积公式", "是 ", "S = πr²"),
                    ("欧姆定律公式", "：", "U＝IR"), ("理想气体状态方程", "：", "pV = nRT")]
        parser.parse_pages(["。\n".join("".join(line) for line in formulas)])
        self.assertEqual(len(parser.key_points), len(formulas))
        for point, (name, separator, expression) in zip(parser.key_points, formulas):
            qa, cloze = AnkiCardGenerator().generate_from_keypoints([vars(point)], ["qa", "cloze"])
            self.assertEqual(qa.plain_sides(), (name + "？", expression))
            self.assertEqual(cloze.plain_sides(), (name + separator + "［…］", point.text))
            self.assertEqual(cloze.front, name + separator + "{{c1::" + expression + "}}")

    def test_unlabelled_and_incomplete_equations_are_not_interpreted_as_formulas(self):
        for text in ("x=1", "示例：x=1", "公式：F=ma", "勾股定理：说明略", "速度公式：v=",
                     "速度公式：v==s/t", "速度公式：v=？"):
            with self.subTest(text=text):
                self.assertEqual(AnkiCardGenerator().generate_from_text(text, ["qa", "cloze"]), [])

    def test_negative_statements_are_not_rewritten_as_positive_definitions(self):
        generator = AnkiCardGenerator()
        lines = ["水不是有机化合物", "算法不是指某种编程语言", "软件不能分为这些类型",
                 "定义：鱼类不是哺乳动物", "算法是不是某种语言", "Transformer 不 是 循环神经网络"]
        for text in lines:
            with self.subTest(text=text):
                self.assertEqual(generator.generate_from_text(text, ["qa", "cloze", "concept"]), [])
        parser = PDFParser("")
        parser.parse_pages(["。\n".join(lines) + "。\n问：水是不是有机化合物？答：不是\n水{{c1::不是}}有机化合物"])
        self.assertEqual([issue["line"] for issue in parser.issues], list(range(1, len(lines) + 1)))
        qa, cloze = generator.generate_from_keypoints([vars(point) for point in parser.key_points])
        self.assertEqual(qa.plain_sides(), ("水是不是有机化合物？", "不是"))
        self.assertEqual(cloze.plain_sides(), ("水［…］有机化合物", "水不是有机化合物"))

    def test_answered_judgments_are_questions_even_if_the_statement_looks_like_a_definition(self):
        parser = PDFParser("")
        parser.parse_pages(["地球是太阳系的一颗行星（正确）。\n判断：水不是有机化合物。（对）\n"
                            "机器学习等于AI（对/错）\n答案：错\n判断题：水星是恒星。答案：错误。解析：水星是行星。"])
        self.assertFalse(parser.issues)
        cards = AnkiCardGenerator().generate_from_keypoints([vars(k) for k in parser.key_points])
        self.assertEqual([c.card_type for c in cards], ["qa"] * 4)
        self.assertEqual([c.plain_sides() for c in cards], [
            ("判断正误：地球是太阳系的一颗行星", "正确"), ("判断正误：水不是有机化合物", "对"),
            ("判断正误：机器学习等于AI", "错"), ("判断正误：水星是恒星", "错误。解析：水星是行星。"),
        ])

    def test_missing_or_ambiguous_judgment_keys_are_reported_without_guessing(self):
        parser = PDFParser("")
        parser.parse_pages(["机器学习等于AI（对/错）\n判断：一加一等于二（对）。判断：二加二等于五（错）\n"
                            "判断：第一题（对）答案：错\n判断：仅有题面", "答案：对"])
        self.assertFalse(parser.key_points)
        self.assertEqual([(i["page"], i["line"]) for i in parser.issues], [(1, 1), (1, 2), (1, 3), (1, 4), (2, 1)])
        self.assertEqual(AnkiCardGenerator().generate_from_text("机器学习等于AI（对/错）"), [])

    def test_negatives_in_the_term_or_explanation_do_not_discard_a_definition(self):
        parser = PDFParser("")
        parser.parse_pages(["不等式是数学中的一种关系。集合是指不包括重复元素的无序容器。"])
        self.assertFalse(parser.issues)
        cards = AnkiCardGenerator().generate_from_keypoints([vars(k) for k in parser.key_points], ["qa"])
        self.assertEqual([c.front for c in cards], ["什么是不等式？", "什么是集合？"])

    def test_supplementary_definitions_survive_more_questions_and_keep_page_order(self):
        first = "本初子午线是地理坐标系中经度为零的经线"
        last = "行星是沿椭圆轨道环绕恒星运动的天体"
        pages = ["第一章 地理\n1.1 定义\n" + first, "", "第三章 天文\n先复习，再练习；" + last,
                 "第四章 复习\n" + first, "附录；隐藏定义是排除页面不应出现在卡包中的说明"]
        parser = PDFParser("")
        generator = AnkiCardGenerator()
        parser.parse_pages(pages, selected={1, 3})
        original = generator.generate_from_keypoints([vars(p) for p in parser.key_points])
        self.assertEqual(len(original), 5)
        for n in (4, 5, 9):
            with self.subTest(n=n):
                pages[1] = "\n".join(f"问：练习{i}？答：保留" for i in range(n))
                seen = []
                parser.parse_pages(pages, selected={1, 2, 3, 4}, progress=lambda **kw: seen.append(kw))
                points = parser.key_points
                self.assertEqual([p.text for p in points[n:]], [first, last])
                self.assertEqual((points[n].page, points[n].occurrences, points[n].repeated_pages), (1, 2, [4]))
                self.assertEqual((points[n].section, points[n].subsection), ("第一章 地理", "1.1 定义"))
                self.assertEqual((points[-1].page, points[-1].section), (3, "第三章 天文"))
                cards = generator.generate_from_keypoints([vars(p) for p in points])
                self.assertEqual([c.front for c in cards[:n]], [f"练习{i}？" for i in range(n)])
                self.assertEqual([c.note_key for c in cards[n:]], [c.note_key for c in original])
                if n >= 5:
                    self.assertEqual([r["page"] for r in seen if r["stage"] == "supplement"], [1, 3, 4])

    def test_attribute_order_and_semicolon_do_not_create_an_extra_half_sentence(self):
        parser = PDFParser("")
        parser.parse_pages(["抽象层的缺点是需要额外的空间开销；优点是增强了代码的可维护性。"])
        [point] = parser.key_points
        qa1, qa2, cloze = AnkiCardGenerator().generate_from_keypoints([vars(point)], ["qa", "cloze"])
        self.assertEqual([qa1.back, qa2.back], ["需要额外的空间开销", "增强了代码的可维护性"])
        self.assertEqual(cloze.front, "抽象层的缺点是{{c1::需要额外的空间开销}}；优点是{{c2::增强了代码的可维护性}}")
