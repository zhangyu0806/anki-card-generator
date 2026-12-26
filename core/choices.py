"""把连续的选择题选项和明示答案作为一整道题处理。"""

import re
from dataclasses import dataclass
from typing import Optional, Tuple

from .cloze import CLOZE_START, outside_cloze


QUESTION_LABEL = r"(?:问题?|Q(?:uestion)?)\s*[:：]\s*"
QUESTION = re.compile("^" + QUESTION_LABEL, re.IGNORECASE)
_HEADING = re.compile(r"^(?:(?:单|多)(?:项?选择|选)|选择)题?\s*[:：]")
_NUMBERED = re.compile(r"^[0-9０-９]{1,4}[.．、)）]")
_OPTION = re.compile(r"(?:(?<!\S)|(?<=[?？。;；]))(?:([A-HＡ-Ｈ])[.．、:：)）]|[（(]([A-HＡ-Ｈ])[)）])")
_ANSWER = re.compile(
    r"(?:【(?:参考|正确|标准)?答案】|\[(?:参考|正确|标准)?答案\])\s*[:：]?"
    r"|(?:(?:参考|正确|标准)?答案(?:是|为)?|(?<![回解作问抢简应对])答|\bAnswer)\s*[:：]", re.IGNORECASE)
_EXPLANATION = re.compile(r"【解析】\s*[:：]?|(?:解析|解释|Explanation)\s*[:：]", re.IGNORECASE)
_ASCII = str.maketrans("ＡＢＣＤＥＦＧＨ", "ABCDEFGH")


@dataclass
class ChoiceBlock:
    end: int
    text: str
    sides: Optional[Tuple[str, str]] = None


def choice_block(lines, start=0):
    """非选择题返回 None。残缺选择题保留行范围，避免把干扰项当成独立定义。"""
    if start >= len(lines):
        return None
    first = lines[start].strip()
    prefix = QUESTION.match(first)
    title = first[prefix.end():] if prefix else first
    heading = _HEADING.match(title)
    if not (prefix or heading or _NUMBERED.match(title) or "？" in title or "?" in title):
        return None
    end = start + 1
    while end < len(lines) and _OPTION.match(lines[end].strip()):
        end += 1
    block = "\n".join(line.strip() for line in lines[start:end])
    visible = outside_cloze(block)
    first_option = _OPTION.search(visible)
    if not first_option:
        return None
    key = _ANSWER.search(visible, first_option.end())
    if not key and end < len(lines) and _ANSWER.match(lines[end].strip()):
        block += "\n" + lines[end].strip()
        key = _ANSWER.search(block, len(visible))
        end += 1
    question = visible[:key.start()] if key else visible
    options = list(_OPTION.finditer(question))
    # 保留原有英文问答「Q: … A: …」的含义。
    if len(options) < 2 and not heading:
        return None
    if key and end < len(lines) and _EXPLANATION.match(lines[end].strip()):
        block += "\n" + lines[end].strip()
        end += 1
    result = ChoiceBlock(end, block)
    if len(options) < 2 or not key or CLOZE_START.search(block):
        return result
    stem = QUESTION.sub("", question[:options[0].start()]).strip()
    labels = [(match[1] or match[2]).translate(_ASCII) for match in options]
    if not stem or "".join(labels) != "ABCDEFGH"[:len(options)]:
        return result
    stops = [match.start() for match in options[1:]] + [len(question)]
    values = [question[match.end():stop].strip() for match, stop in zip(options, stops)]
    if not all(values):
        return result
    answer = block[key.end():].strip()
    explanation = _EXPLANATION.search(answer)
    letters = answer[:explanation.start()] if explanation else answer
    letters = re.sub(r"[,，、\s]", "", letters.strip().rstrip("。.")).upper().translate(_ASCII)
    if (not letters or len(set(letters)) != len(letters) or not set(letters) <= set(labels)
            or (heading and title.startswith("单") and len(letters) != 1)):
        return result
    choices = {label: f"{label}. {value}" for label, value in zip(labels, values)}
    back = "\n".join(choices[letter] for letter in letters)
    if explanation:
        back += "\n" + answer[explanation.start():]
    result.sides = "\n".join([stem, *choices.values()]), back
    return result
