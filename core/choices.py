"""把连续的选择题选项和明示答案作为一整道题处理。"""

import re
from dataclasses import dataclass
from typing import Optional, Tuple

from .cloze import CLOZE_START, outside_cloze


QUESTION_LABEL = r"(?:问题?|Q(?:uestion)?)\s*[:：]\s*"
QUESTION = re.compile("^" + QUESTION_LABEL, re.IGNORECASE)
# 英文答标与问答、填空共用。保留 data[answer] 这样的下标表达式。
ENGLISH_ANSWER = (r"(?<!\w)(?:Ans(?:wers?)?\s*[:：]"
                  r"|(?:\[\s*Ans(?:wers?)?\s*\]|【\s*Ans(?:wers?)?\s*】)\s*[:：]?)\s*")
_HEADING = re.compile(r"^(?:(?:单|多)(?:项?选择|选)|选择)题?\s*[:：]")
_NUMBERED = re.compile(r"^[0-9０-９]{1,4}[.．、)）]")
_STEM = re.compile(r"[？?]|[（(]\s*[)）]|下列|以下|下述|哪[一几]?项|请(?:选择|选出)")
_OPTION = re.compile(r"(?:(?<!\S)|(?<=[?？。;；)）]))(?:([A-HＡ-Ｈ])[.．、:：)）]|[（(]([A-HＡ-Ｈ])[)）])")
_INITIALS = re.compile(r"[ \t]*(?:[A-Z]\.[ \t]*)+[A-Z][a-z]+")
_ANSWER = re.compile(
    r"(?:【(?:参考|正确|标准)?答案】|\[(?:参考|正确|标准)?答案\])\s*[:：]?"
    r"|(?:(?:参考|正确|标准)?答案(?:是|为)?|(?<![回解作问抢简应对])答)\s*[:：]"
    r"|" + ENGLISH_ANSWER, re.IGNORECASE)
EXPLANATION = re.compile(r"(?:【解析】|\[解析\])\s*[:：]?|(?:解析|解释|Explanation)\s*[:：]", re.IGNORECASE)
_ASCII = str.maketrans("ＡＢＣＤＥＦＧＨ", "ABCDEFGH")
# 只检查题干末尾紧接首个选项或换行的括号，避开 f(A) 一类表达式。
_PICK = r"[A-HＡ-Ｈ](?:[ \t,，、]*[A-HＡ-Ｈ]){0,7}"
_FILLED = re.compile(r"(?<![A-Za-z0-9_])[（(][ \t]*(" + _PICK
                     + r")[ \t]*[)）](?=\s*[。.?？:：]?\s*(?:$|[AＡ][.．、:：)）]|[（(][AＡ][)）]))", re.I)
_WRAPPED_KEY = re.compile(r"[（(]\s*(" + _PICK + r")\s*[)）][。.]?", re.I)
_LABELED_VALUE = re.compile(r"([A-HＡ-Ｈ])(?:[.．、:：)）]\s*(.+)|\s+(.+)|（(.+)）|\((.+)\))", re.I)


@dataclass
class ChoiceBlock:
    end: int
    text: str
    sides: Optional[Tuple[str, str]] = None
    key: Optional[str] = None  # 空串表示存在答标但无法确认选项。
    filled: bool = False
    original_sides: Optional[Tuple[str, str]] = None
    issue: str = ""


def _answer_letters(key, labels, values):
    """字母优先。附带的文字必须对应同一选项，单独的文字必须唯一。"""
    if wrapped := _WRAPPED_KEY.fullmatch(key):
        key = wrapped[1]
    letters = re.sub(r"[,，、\s]", "", key.rstrip("。.")).upper().translate(_ASCII)
    if re.fullmatch(r"[A-H]+|[A-Z]", letters):
        return letters
    match = _LABELED_VALUE.fullmatch(key)
    if match:
        label = match[1].upper().translate(_ASCII)
        value = next(part for part in match.groups()[1:] if part).strip()
        return label if label in labels and value == values[labels.index(label)] else ""
    return labels[values.index(key)] if values.count(key) == 1 else ""


def option_line(line):
    return bool(_OPTION.match(line.strip()))


def tabbed_options(row, previous):
    """表格自动识别时，仅将选项之间的制表符当作题内分隔符。"""
    if len(row) < 2 or not _OPTION.match(row[1].lstrip()) or any("\t" in part for part in row):
        return False
    # 若左列已有一整组选项，右列的 B. … 仍是单独的答案。
    if len(list(_OPTION.finditer(row[0]))) > 1:
        return False
    line = "\t".join(row)
    if _OPTION.match(line.strip()):
        block = choice_block([previous, line]) if previous else None
        return bool(block and block.end == 2)
    return bool(choice_block([line]))


def choice_block(lines, start=0):
    """非选择题返回 None。残缺选择题保留行范围，避免把干扰项当成独立定义。"""
    if start >= len(lines):
        return None
    first = lines[start].strip()
    prefix = QUESTION.match(first)
    title = first[prefix.end():] if prefix else first
    heading = _HEADING.match(title)
    orphan = _OPTION.match(first)
    filled = _FILLED.search(first)
    if filled and _OPTION.search(first[:filled.start()]):
        filled = None  # 选项文字里的括号不属于题干。
    if not (prefix or heading or _NUMBERED.match(title) or _STEM.search(title) or orphan or filled):
        return None
    if orphan and start and _OPTION.match(lines[start - 1].strip()):
        return None
    end = start + 1
    while end < len(lines) and option_line(lines[end]):
        end += 1
    block = "\n".join(line.strip() for line in lines[start:end])
    visible = outside_cloze(block)
    if filled:
        # 题干里独立的「（B）」也形似选项。只为定位遮住字母，保留原始偏移。
        left, right = filled.span(1)
        visible = visible[:left] + " " * (right - left) + visible[right:]
    # 人名出现在问题中时，缩写的首字母不是选项。
    stop = re.search(r"[?？]", visible[:len(first)])
    offset = 0
    first_option = _OPTION.search(visible)
    if (prefix and stop and first_option and first_option.start() < stop.start()
            and _INITIALS.match(visible, first_option.start())):
        offset = stop.end()
        first_option = _OPTION.search(visible, offset)
    if not first_option:
        return None
    key = _ANSWER.search(visible, first_option.end())
    if not key and end < len(lines) and _ANSWER.match(lines[end].strip()):
        block += "\n" + lines[end].strip()
        key = _ANSWER.search(block, len(visible))
        end += 1
    question = visible[:key.start()] if key else visible
    if orphan and not key:
        return None  # 无答标的普通字母列表。
    options = []
    name_end = 0
    for match in _OPTION.finditer(question, offset):
        if match.start() < name_end:
            continue
        options.append(match)
        # 「A: A. Einstein」是一个答案，「A. C. S. Lewis」是一个选项。
        name = _INITIALS.match(question, match.end())
        if name:
            name_end = name.end()
    if len(options) < 2 and not heading and (not key or (prefix and first_option[0] in ("A:", "A："))):
        return None
    if key and end < len(lines) and EXPLANATION.match(lines[end].strip()):
        block += "\n" + lines[end].strip()
        end += 1
    result = ChoiceBlock(end, block, key="" if key else None, filled=bool(filled))
    if len(options) < 2 or not key or CLOZE_START.search(block):
        return result
    stem = QUESTION.sub("", block[:options[0].start()]).strip()
    labels = [(match[1] or match[2]).translate(_ASCII) for match in options]
    if not stem or "".join(labels) != "ABCDEFGH"[:len(options)]:
        return result
    stops = [match.start() for match in options[1:]] + [len(question)]
    values = [question[match.end():stop].strip() for match, stop in zip(options, stops)]
    if not all(values):
        return result
    answer = block[key.end():].strip()
    explanation = EXPLANATION.search(answer)
    key_text = answer[:explanation.start()].strip() if explanation else answer
    letters = _answer_letters(key_text, labels, values)
    if (not letters or len(set(letters)) != len(letters) or not set(letters) <= set(labels)
            or (heading and title.startswith("单") and len(letters) != 1)):
        return result
    choices = {label: f"{label}. {value}" for label, value in zip(labels, values)}
    if filled and sorted(_answer_letters(filled[1], labels, values)) != sorted(letters):
        result.issue = "题干括号中的选项与答案不一致，请核对后重新生成。"
        return result
    result.key = letters
    back = "\n".join(choices[letter] for letter in letters)
    if explanation:
        back += "\n" + answer[explanation.start():]
    if filled:
        result.original_sides = "\n".join([stem, *choices.values()]), back
        stem = _FILLED.sub("（ ）", stem, count=1)
    result.sides = "\n".join([stem, *choices.values()]), back
    return result
