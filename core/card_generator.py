#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Anki卡片生成器
从知识点生成多种类型的Anki卡片
"""

import re
import json
from typing import List, Dict, Optional, Tuple
from dataclasses import dataclass
from abc import ABC, abstractmethod

from .cloze import CLOZE_START, cloze_back, cloze_numbers, mask_cloze, reveal_cloze
from .choices import QUESTION, choice_block
from .qa import (DEFINITION, INLINE_INDEXED_QUESTION, SUBJECT, TERM, ambiguous_statement, blank_sides, inline_questions,
                 is_judgment, join_answer_lines, label_question, labelled_definition, list_statement, method_effect,
                 named_formula, nested_qa, page_entries, previous_cloze_sides, split_explanation, split_qa,
                 study_relation)


@dataclass
class AnkiCard:
    """Anki卡片"""
    front: str  # 问题/正面
    back: str   # 答案/背面
    card_type: str  # 类型: qa(问答), cloze(填空), concept(概念)
    tags: List[str]  # 标签
    source: str  # 来源页/章节
    original_sides: Optional[Tuple[str, str]] = None
    source_file: str = ""
    source_index: int = 0
    anki_identity: Optional[Tuple[int, str]] = None  # 编辑或排除前确定的模型 ID 和 GUID
    identity_section: str = ""  # 兼容旧版按整页分章的导入标识
    prefilled_sides: Optional[Tuple[str, str]] = None  # 仅记录明确核对过答案的旧选择题
    partial_page: int = 0  # 实际收录的 PDF 原页码，沿用选页包的索引字段
    parsed_prefill: Optional[Tuple[str, str]] = None  # 旧表格去掉问标、答标后的完整预填题和答案
    automatic_blanks: bool = False  # 仅下划线题允许核对旧版自动编号
    prior_blank_front: Optional[str] = None  # 核对后实际保留的旧题面
    prior_option_sides: Optional[Tuple[str, str]] = None  # 缩写被错拆成选项时，旧版生成的完整题答
    joined_cloze_sides: Optional[Tuple[str, str]] = None  # 旧版填空实际包含的后题、答案和解析
    cloze_sentence: str = ""  # 原文按中文句号分句前的完整填空，供旧卡逐字核对
    blank_conflict: bool = False  # 旧分组无法完整核对、不唯一或已被占用，禁止按题面推断改答
    has_transcript: bool = False  # 本题至少一处来自 PDF 补录页，仅用于校对
    transcript_location: Optional[Tuple[int, int]] = None  # 来源以外的首个补录副本，不改变制卡页码
    blank_evidence_missing: bool = False  # 早期对照中有其他填空未能核对分组，不能断言实际存在两套编号

    @property
    def kept_blank_numbers(self):
        return self.prior_blank_front == self.front

    @property
    def display_source(self):
        return " · ".join(part for part in (self.source_file, self.source) if part)

    @property
    def note_key(self):
        return self.front, self.back

    def review_count(self, bidirectional=False):
        """填空按不同编号出卡；同一编号的多个空一起复习。"""
        if self.card_type == "cloze":
            return len(cloze_numbers(self.front))
        return 2 if bidirectional else 1

    def plain_sides(self):
        """不支持 Anki 模板的预览与导出使用纯文本正反面。"""
        if self.card_type != "cloze":
            return self.front, self.back
        answer = reveal_cloze(self.front)
        if self.back and self.back != answer:
            answer += "\n" + self.back
        return mask_cloze(self.front), answer


def unique_cards(cards: List[AnkiCard]) -> List[AnkiCard]:
    """相同题面和答案只保留首次出现的来源。"""
    seen = set()
    unique = []
    for card in cards:
        if card.note_key not in seen:
            unique.append(card)
            seen.add(card.note_key)
    return unique


class CardGenerator(ABC):
    """卡片生成器基类"""
    
    @abstractmethod
    def generate(self, text: str, context: str, metadata: Dict) -> List[AnkiCard]:
        """生成卡片"""
        pass


class QACardGenerator(CardGenerator):
    """问答卡片生成器"""
    
    def generate(self, text: str, context: str, metadata: Dict) -> List[AnkiCard]:
        """从知识点生成问答卡"""
        cards = []
        tags = metadata.get("tags", [])
        source = metadata.get("source", "")
        
        # 模式1: "定义：X是Y" → "X的定义是什么？"
        def_match = re.match(r'定义[：:]\s*(.+?)(?:是指|是)(.+)', text)
        if def_match:
            concept = def_match.group(1).strip()
            if 2 <= len(concept) <= 40:
                cards.append(AnkiCard(
                    front=f"{concept}的定义是什么？",
                    back=text,
                    card_type="qa", tags=tags, source=source
                ))
                return cards
        
        # 模式2: "X是指Y" → "什么是X？"
        m = re.match(SUBJECT + r'是指(.+)', text)
        if m:
            concept = m.group(1).strip()
            cards.append(AnkiCard(
                front=f"什么是{concept}？",
                back=text,
                card_type="qa", tags=tags, source=source
            ))
            return cards
        
        # 模式3: "X包括Y" → "X包括哪些？"
        m = re.match(SUBJECT + r'包括(.+)', text)
        if m:
            concept = m.group(1).strip()
            cards.append(AnkiCard(
                front=f"{concept}包括哪些？",
                back=text,
                card_type="qa", tags=tags, source=source
            ))
            return cards
        
        # 模式4: "X分为Y" → "X分为哪些？"
        m = re.match(SUBJECT + r'分为(.+)', text)
        if m:
            concept = m.group(1).strip()
            cards.append(AnkiCard(
                front=f"{concept}分为哪几类？",
                back=text,
                card_type="qa", tags=tags, source=source
            ))
            return cards
        
        # 模式5: "X的特点是Y" → "X有什么特点？"
        m = re.match(SUBJECT + r'的特点是(.+)', text)
        if m:
            concept = m.group(1).strip()
            cards.append(AnkiCard(
                front=f"{concept}有什么特点？",
                back=text,
                card_type="qa", tags=tags, source=source
            ))
            return cards
        
        # 模式6: "X的作用是Y" → "X的作用是什么？"
        m = re.match(SUBJECT + r'的作用是(.+)', text)
        if m:
            concept = m.group(1).strip()
            cards.append(AnkiCard(
                front=f"{concept}的作用是什么？",
                back=text,
                card_type="qa", tags=tags, source=source
            ))
            return cards
        
        # 模式7: "X的优点是Y" / "X的缺点是Y"
        m = re.match(SUBJECT + r'的(优点|缺点)是(.+)', text)
        if m:
            concept = m.group(1).strip()
            cards.append(AnkiCard(
                front=f"{concept}的{m.group(2)}是什么？",
                back=text,
                card_type="qa", tags=tags, source=source
            ))
            return cards
        
        # 模式8: "X是Y" (通用定义) → "什么是X？"
        m = DEFINITION.match(text)
        if m:
            subject = m.group(1).strip()
            # 排除太泛的主语
            if not re.match(r'^(这|那|它|其|本)', subject):
                cards.append(AnkiCard(
                    front=f"什么是{subject}？",
                    back=text,
                    card_type="qa", tags=tags, source=source
                ))
                return cards
        
        return cards
    
    def _extract_subject(self, text: str) -> str:
        """从句子中提取主语概念"""
        m = re.match(r'^(.+?)(?:是|为|指|，)', text)
        if m and 2 <= len(m.group(1)) <= 20:
            return m.group(1)
        return ""


class ClozeCardGenerator(CardGenerator):
    """填空卡片生成器"""
    
    def generate(self, text: str, context: str, metadata: Dict) -> List[AnkiCard]:
        """从知识点生成填空卡"""
        cards = []
        tags = metadata.get("tags", [])
        source = metadata.get("source", "")
        
        # Anki填空格式: {{c1::答案}}
        cloze_text = self._create_cloze(text)
        if cloze_text and reveal_cloze(cloze_text) != text:
            # 像 std::vector 这样的原文会被 Anki 当成「答案::提示」，改为挖掉术语。
            term = re.match(r'^(?:定义[：:]\s*)?' + TERM + r'(?=\s*(?:是|包括|分为))', text)
            if term:
                cloze_text = text[:term.start(1)] + "{{c1::" + term[1] + "}}" + text[term.end(1):]
        if cloze_text and cloze_numbers(cloze_text) and reveal_cloze(cloze_text) == text:
            cards.append(AnkiCard(
                front=cloze_text,
                back=text,
                card_type="cloze",
                tags=tags,
                source=source
            ))
        
        return cards
    
    def _create_cloze(self, text: str) -> str:
        """创建填空题 - 挖掉关键概念"""
        
        # 模式0: "定义：X是Y" → "定义：X是{{c1::Y}}"
        m = re.match(r'^(定义[：:]\s*.+?(?:是指|是))(.{5,})', text)
        if m:
            return f"{m.group(1)}{{{{c1::{m.group(2)}}}}}"
        
        # 模式1: "X是指Y" → "X是指{{c1::Y}}"
        m = re.match(r'^(.+?是指)(.+)', text)
        if m and len(m.group(2)) > 3:
            return f"{m.group(1)}{{{{c1::{m.group(2)}}}}}"
        
        # 模式2: "X包括Y" → "X包括{{c1::Y}}"
        m = re.match(SUBJECT + r'(?:包括|分为)(.+)', text)
        if m and len(m.group(2)) > 3:
            return f"{text[:m.start(2)]}{{{{c1::{m.group(2)}}}}}"
        
        # 模式4: "X的特点是Y" → "X的特点是{{c1::Y}}"
        m = re.match(r'^(.+?的特点是)(.+)', text)
        if m and len(m.group(2)) > 3:
            return f"{m.group(1)}{{{{c1::{m.group(2)}}}}}"
        
        # 模式5: "X的作用是Y" → "X的作用是{{c1::Y}}"
        m = re.match(r'^(.+?的作用是)(.+)', text)
        if m and len(m.group(2)) > 3:
            return f"{m.group(1)}{{{{c1::{m.group(2)}}}}}"
        
        # 模式6: "定义：X是Y" → "定义：{{c1::X是Y}}"
        m = re.match(r'^(定义[：:]\s*)(.+)', text)
        if m:
            return f"{m.group(1)}{{{{c1::{m.group(2)}}}}}"
        
        # 模式7: "X是Y"（通用） → "{{c1::X}}是Y"
        m = DEFINITION.match(text)
        if m:
            return f"{{{{c1::{m.group(1)}}}}}{text[m.end(1):]}"
        
        return ""


class ConceptCardGenerator(CardGenerator):
    """概念卡片生成器"""
    
    def generate(self, text: str, context: str, metadata: Dict) -> List[AnkiCard]:
        """从知识点生成概念卡"""
        cards = []
        tags = metadata.get("tags", [])
        source = metadata.get("source", "")
        
        # 提取概念和解释
        concept, explanation = self._split_concept(text)
        
        if concept and explanation and len(explanation) > 5:
            cards.append(AnkiCard(
                front=f"📖 {concept}",
                back=explanation,
                card_type="concept",
                tags=tags,
                source=source
            ))
        
        return cards
    
    def _split_concept(self, text: str):
        """将文本拆分为概念+解释"""
        # "定义：X是Y" → (X, 完整文本)
        m = re.match(r'定义[：:]\s*' + TERM + r'\s*(?:是指|是)(.+)', text)
        if m:
            return m.group(1).strip(), text
        
        # "X是指Y" → (X, Y)
        m = re.match(SUBJECT + r'是指(.+)', text)
        if m:
            return m.group(1).strip(), m.group(2).strip()
        
        # "X是Y" → (X, Y)
        m = DEFINITION.match(text)
        if m:
            return m.group(1).strip(), text
        
        # "X包括Y" → (X, Y)
        m = re.match(SUBJECT + r'(?:包括|分为)(.+)', text)
        if m:
            return m.group(1).strip(), text
        
        return "", ""


class AnkiCardGenerator:
    """主卡片生成器"""
    
    def __init__(self):
        self.generators = {
            "qa": QACardGenerator(),
            "cloze": ClozeCardGenerator(),
            "concept": ConceptCardGenerator()
        }

    def _pros_cons(self, text, context, metadata, card_types, match):
        """两种属性分别提问，并在原句中按出现顺序挖空。"""
        term, first, description = match.groups()
        second = "缺点" if first == "优点" else "优点"
        parts = re.split(r"([，,；;]\s*(?:但(?:是)?|而)?" + second + r"是)", description, maxsplit=1)
        if not all(part.strip() for part in parts):
            return []
        answers = parts[::2]
        cloze = text[:match.start(3)] + "{{c1::" + answers[0] + "}}"
        if len(answers) == 2:
            cloze += parts[1] + "{{c2::" + answers[1] + "}}"

        cards = []
        for kind in card_types:
            if kind not in self.generators:
                continue
            # 复用旧版第一条问答、单空及概念笔记的标识，重导时保留已有复习记录。
            old = self.generators[kind].generate(text, context, metadata)
            original = old[0].note_key if old else None
            if kind == "qa":
                for i, (label, answer) in enumerate(zip((first, second), answers)):
                    cards.append(AnkiCard(f"{term}的{label}是什么？", answer.strip(), kind,
                                          original_sides=original if i == 0 else None, **metadata))
            elif kind == "cloze" and cloze_numbers(cloze) and reveal_cloze(cloze) == text:
                cards.append(AnkiCard(cloze, text, kind, original_sides=original, **metadata))
            elif kind == "concept" and len(answers) == 2:
                cards.append(AnkiCard(f"📖 {term}的优缺点", text, kind, original_sides=original, **metadata))
            else:
                cards.extend(old)
        return cards

    def _specialized(self, text, context, metadata, card_types, sides):
        """改进特定句式的题面，同时沿用旧规则的标识和未调整的题型。"""
        cards = []
        for kind in card_types:
            if kind not in self.generators:
                continue
            old = self.generators[kind].generate(text, context, metadata)
            if kind not in sides:
                cards.extend(old)
                continue
            front, back = sides[kind]
            if kind == "cloze" and (not cloze_numbers(front) or reveal_cloze(front) != text):
                cards.extend(old)
                continue
            original = old[0].note_key if old else None
            cards.append(AnkiCard(front, back, kind, original_sides=original, **metadata))
        return cards

    @staticmethod
    def _relation_sides(match):
        text, term = match[0], (match[1] or match["result"]).strip()
        if match["cause"]:
            question, label, field = "为什么" + term + "？", term + "的原因", "cause"
        elif match["reason"]:
            label = term + ("的原因" if match["reason"] == "是因为" else match["reason"][:-1])
            question, field = label + "是什么？", "description"
        elif match["effect"]:
            question = term + match["effect"] + "什么结果？"
            label = term + ("可能的影响" if "可能" in match["effect"] else "的影响")
            field = "description"
        elif match["contrast"]:
            label = term + match["contrast"]
            question, field = label + "是什么？", "description"
        elif match["method"]:
            question = term + "如何" + match["verb"] + match["target"] + "？"
            label, field = term + "的工作原理", "method"
        elif match["action"]:
            question = term + "允许" + match["actor"] + "在" + match["when"] + "做什么？"
            label, field = term + "的作用", "action"
        elif match["composition"]:
            question = term + match["composition"] + "什么" + match["ending"] + "？"
            label, field = term + "的组成", "parts"
        elif match["attribute"]:
            label, field = term + match["attribute"], "detail"
            question = term + "有什么特点？" if match["attribute"] == "的特点" else label + "是什么？"
        elif match["usage"]:
            usage = match["usage"]
            question = term + usage + "什么？"
            label, field = term + ("的优势" if usage == "的优势是" else "的用途"), "detail"
        else:
            # 「可分为」「主要包括」的副词不能当作术语的一部分。
            return {"concept": ("📖 " + term, text)}
        start, end = match.span(field)
        cloze = text[:start] + "{{c1::" + text[start:end] + "}}" + text[end:]
        return {"qa": (question, text), "cloze": (cloze, text), "concept": ("📖 " + label, text)}

    def _relation_cards(self, match, context, metadata, card_types):
        cards = self._specialized(match[0], context, metadata, card_types, self._relation_sides(match))
        effect = method_effect(match)
        if not effect:
            return cards
        result = []
        for card in cards:
            result.append(card)
            if card.card_type == "qa":
                card.original_sides = card.original_sides or card.note_key
                card.back = match["method"].strip()
                question = match[1].strip() + match["verb"] + match["target"] + "后有什么效果？"
                result.append(AnkiCard(question, effect, "qa", **metadata))
            elif card.card_type == "cloze" and card.front.endswith(effect):
                # 若 Anki 保留较新的旧题面，向旧笔记添加 c2 会产生空卡。两道题都只用 c1。
                full = match[0]
                first = card.front.removesuffix(full[match.end("target"):]).rstrip()
                second = match[1].strip() + full[match.start("verb"):]
                front = second[:-len(effect)] + "{{c1::" + effect + "}}"
                if not cloze_numbers(front) or reveal_cloze(front) != second:
                    continue
                card.original_sides = card.original_sides or card.note_key
                card.front, card.back = first, reveal_cloze(first)
                result.append(AnkiCard(front, second, "cloze", **metadata))
        return result

    def _generate(self, text, context, metadata, card_types):
        lines = text.splitlines()
        choice = choice_block(lines)
        if choice:
            if not choice.sides or "qa" not in card_types:
                return []
            # 旧版可能把「A:」当成唯一的回答。沿用其标识，让重导更正该笔记。
            old = (split_qa(lines[0]) or split_qa("\n".join(lines[:2]))
                   or choice.split_sides or choice.original_sides)
            return [AnkiCard(*choice.sides, "qa", original_sides=old, prior_option_sides=choice.split_sides,
                             prefilled_sides=choice.original_sides, **metadata)]
        body, extra = split_explanation(text)
        cards = self._generate_body(body, lines[:-1] if extra else lines, context, metadata, card_types)
        if extra and len(cards) == 1 and not CLOZE_START.search(extra):
            card = cards[0]
            card.original_sides = card.original_sides or card.note_key
            if card.card_type == "cloze" and card.back == reveal_cloze(card.front):
                card.back = extra
            else:
                card.back += "\n" + extra
        return cards

    def _generate_body(self, text, lines, context, metadata, card_types):
        try:
            filled = blank_sides(text)
        except ValueError:
            return []
        if filled:
            front, back, original = filled
            return [AnkiCard(front, back, "cloze", original_sides=original, automatic_blanks=True,
                             **metadata)] if "cloze" in card_types else []
        labeled = label_question(text)
        joined, previous = join_answer_lines(labeled, lines if labeled == text else labeled.splitlines())
        statement = list_statement(joined)
        cards = self._from_statement(statement or joined, context, metadata, card_types)
        if statement:
            # 之前生成过带序号的题面。按题型对应同一陈述，沿用已导入的笔记标识。
            old = self._from_statement(joined, context, metadata, card_types)
            for kind in card_types:
                revised = (c for c in cards if c.card_type == kind)
                prior = (c for c in old if c.card_type == kind)
                for card, before in zip(revised, prior):
                    if kind != "cloze" or cloze_numbers(card.front) == cloze_numbers(before.front):
                        card.original_sides = before.original_sides or before.note_key
        if previous and len(cards) == 1:
            old = self._from_statement(previous, context, metadata, card_types)
            if old and old[0].card_type == cards[0].card_type:
                # 续行中的填空编号和答案也决定笔记身份。只用首行会使换号后
                # 的新笔记覆盖旧笔记，Anki 会保留旧编号对应的空卡。
                if cards[0].card_type != "cloze" or not CLOZE_START.search(text[len(previous):]):
                    cards[0].original_sides = old[0].original_sides or old[0].note_key
        return cards

    def _from_statement(self, text, context, metadata, card_types):
        pair = split_qa(text)
        if not pair and is_judgment(text):
            return []
        # 已标注的原句只对应一条填空笔记。再次按定义等规则处理会嵌套挖空，
        # 还会把含答案的标记放到反向问答卡的正面。
        if CLOZE_START.search(text):
            if "cloze" in card_types and cloze_numbers(text):
                if pair and CLOZE_START.search(pair[0]):
                    question, answer = pair
                    if CLOZE_START.search(answer) or not cloze_numbers(question):
                        return []
                    back = cloze_back(question, answer)
                    original = previous_cloze_sides(text, question, back)
                    return [AnkiCard(question, back, "cloze", original_sides=original, **metadata)]
                return [AnkiCard(text, reveal_cloze(text), "cloze", **metadata)]
            return []

        if pair:
            return [AnkiCard(*pair, "qa", **metadata)] if "qa" in card_types else []
        definition = labelled_definition(text)
        if definition:
            term = definition["term"]
            start, end = definition.span("term" if "::" in definition["detail"] else "detail")
            cloze = text[:start] + "{{c1::" + text[start:end] + "}}" + text[end:]
            question = term + ("是什么？" if not definition.start() and "的" in term else "的定义是什么？")
            sides = {"qa": (question, text), "concept": ("📖 " + term, text), "cloze": (cloze, text)}
            return self._specialized(text, context, metadata, card_types, sides)
        relation = study_relation(text.rstrip("。"))
        if relation:
            return self._relation_cards(relation, context, metadata, card_types)
        formula = named_formula(text.rstrip("。"))
        if formula:
            name, expression = formula.groups()
            front = text[:formula.start(2)] + "{{c1::" + expression + "}}"
            sides = {"qa": (name + "？", expression), "cloze": (front, formula[0])}
            return self._specialized(formula[0], context, metadata, card_types, sides)
        if (text.rstrip().endswith(("?", "？")) or text.startswith(("什么是", "如何", "为什么"))
                or ambiguous_statement(text)):
            return []

        match = re.match(SUBJECT + r"的(优点|缺点)是(.+)", text)
        if match:
            return self._pros_cons(text, context, metadata, card_types, match)

        # 教材常用「术语的定义：术语是……」，复用同一条定义规则。
        text = re.sub(SUBJECT + r"的定义[：:]\s*(?=\1\s*是)", "定义：", text)
        cards = []
        for kind in card_types:
            if kind in self.generators:
                cards.extend(self.generators[kind].generate(text, context, metadata))
        return cards
    
    def generate_from_keypoints(
        self,
        key_points: List[Dict],
        card_types: List[str] = None
    ) -> List[AnkiCard]:
        """从知识点列表生成卡片"""
        if card_types is None:
            card_types = ["qa", "cloze", "concept"]
        
        all_cards = []
        
        for kp in key_points:
            text = kp.get("text", "")
            context = kp.get("context", "")
            metadata = {
                "tags": [kp.get("section", "")],
                "source": f"第{kp.get('page', '')}页"
            }
            if kp.get("subsection"):
                metadata["tags"].append(kp["subsection"])
            
            generated = self._generate(text, context, metadata, card_types)
            if generated and kp.get("previous_text"):
                self._reuse_inline_identity(generated, kp["previous_text"], context, metadata, card_types)
            for card in generated:
                card.identity_section = kp.get("identity_section", "")
            all_cards.extend(generated)

        return unique_cards(all_cards)
    
    def generate_from_text(
        self,
        text: str,
        card_types: List[str] = None
    ) -> List[AnkiCard]:
        """从文本生成卡片"""
        if card_types is None:
            card_types = ["qa"]
        
        metadata = {
            "tags": [],
            "source": "手动输入"
        }
        
        if (INLINE_INDEXED_QUESTION.search(text) or len(inline_questions(text)) > 1
                or nested_qa(split_qa(label_question(text)))):
            cards = []
            for part, previous in page_entries(text, with_previous=True):
                generated = self._generate(part, "", metadata, card_types)
                if previous:
                    self._reuse_inline_identity(generated, previous, "", metadata, card_types)
                cards.extend(generated)
            return unique_cards(cards)
        return unique_cards(self._generate(text, "", metadata, card_types))

    def _reuse_inline_identity(self, cards, original, context, metadata, card_types):
        if label_question(original) != original and not choice_block(original.splitlines()):
            return  # 旧版未把这类题识别成整行问答，没有可沿用的问答标识。
        old = self._generate(original, context, metadata, card_types)
        if len(old) != 1:
            return
        for card in cards:
            if card.card_type != old[0].card_type:
                continue
            if card.card_type == "cloze" and cloze_numbers(card.front) != cloze_numbers(old[0].front):
                continue
            card.original_sides = old[0].original_sides or old[0].note_key
            if card.card_type == "cloze" and card.back == reveal_cloze(card.front):
                first = QUESTION.sub("", card.front, count=1)
                tail = old[0].front.removeprefix(first).lstrip()
                if (first.endswith((".", "!", "！")) and old[0].front.startswith(first)
                        and QUESTION.match(tail) and not CLOZE_START.search(tail)):
                    # 标识可能来自截短的首行。重导须另存完整旧字段，不能据首行猜测。
                    card.joined_cloze_sides = old[0].note_key
            break
    
    def export_to_dict(self, cards: List[AnkiCard]) -> List[Dict]:
        """导出为字典格式"""
        return [
            {
                "front": card.front,
                "back": card.back,
                "type": card.card_type,
                "tags": card.tags,
                "source": card.source
            }
            for card in cards
        ]


def main():
    """测试代码"""
    generator = AnkiCardGenerator()
    
    # 测试知识点
    test_keypoints = [
        {"text": "机器学习是人工智能的一个分支，它使计算机能够从数据中学习。", "page": 10, "section": "第一章"},
        {"text": "深度学习包括神经网络、卷积神经网络、循环神经网络等。", "page": 15, "section": "第二章"},
        {"text": "过拟合是指模型在训练数据上表现很好，但在新数据上表现差。", "page": 20, "section": "第三章"},
    ]
    
    cards = generator.generate_from_keypoints(test_keypoints)
    
    print(f"📝 生成卡片数: {len(cards)}")
    print("\n卡片预览:")
    for i, card in enumerate(cards[:10], 1):
        print(f"\n卡片 {i} [{card.card_type}]:")
        print(f"  问: {card.front}")
        print(f"  答: {card.back}")
        print(f"  标签: {card.tags}")


if __name__ == "__main__":
    main()
