"""把连续的选择题选项和明示答案作为一整道题处理。"""

import re
from dataclasses import dataclass
from typing import Optional, Tuple

from .cloze import CLOZE_START, bracketed_label, outside_cloze


QUESTION_LABEL = r"(?:问题?|Q(?:uestion)?)\s*[:：]\s*"
QUESTION = re.compile("^" + QUESTION_LABEL, re.IGNORECASE)
# 英文答标与问答、填空共用。保留 data[answer] 这样的下标表达式。
ENGLISH_ANSWER = r"(?<!\w)(?:Ans(?:wers?)?\s*[:：]|" + bracketed_label(r"Ans(?:wers?)?") + r")\s*"
ANSWER_KEYWORD = r"(?:参考|正确|标准)?答案"
BRACKETED_ANSWER = bracketed_label(ANSWER_KEYWORD)
_HEADING = re.compile(r"^(?:(?:单|多)(?:项?选择|选)|选择)题?\s*[:：]")
_NUMBERED = re.compile(r"^[0-9０-９]{1,4}[.．、)）]")
_STEM = re.compile(r"[？?]|[（(]\s*[)）]|下列|以下|下述|哪[一几]?项|请(?:选择|选出)")
_OPTION = re.compile(r"(?:(?<!\S)|(?<=[?？。;；)）]))(?:([A-HＡ-Ｈ])[.．、:：)）]|[（(]([A-HＡ-Ｈ])[)）])")
_DAMAGED_OPTION = re.compile(r"(?<!\S)([A-HＡ-Ｈb-h])(?:[ \t]*·|[ \t]+[.．]|(?<=[b-h])[.．])(?=[ \t]*\S)")
_CURRENT_BLANK = re.compile(r"(?:电流(?:强度)?(?:约?[为是])?|\bcurrent\b(?:\s+(?:is|equals))?)\s*"
                            r"(?:[_＿]{3,}|}{2,})\s*$", re.I)
_AMPERE_KEY = re.compile(r"(?:A(?:ns(?:wer)?)?|答案?)\s*[:：]\s*(?:[+±−–—-]\s*)?([\dIO]+(?:[.,][\dIO]+)?)[。.]*", re.I)
_INITIALS = re.compile(r"[ \t]*(?:[A-Z]\.[ \t]*)+[A-Z][a-z]+")
_ANSWER = re.compile(
    BRACKETED_ANSWER + r"|(?:" + ANSWER_KEYWORD + r"(?:是|为)?|(?<![回解作问抢简应对])答)\s*[:：]"
    r"|" + ENGLISH_ANSWER, re.IGNORECASE)
EXPLANATION = re.compile(bracketed_label("解析") + r"|(?:解析|解释|Explanation)\s*[:：]", re.IGNORECASE)
_ASCII = str.maketrans("ＡＢＣＤＥＦＧＨ", "ABCDEFGH")
# 只检查题干末尾紧接首个选项或换行的括号，避开 f(A) 一类表达式。
_PICK = r"[A-HＡ-Ｈ](?:[ \t,，、]*[A-HＡ-Ｈ]){0,7}"
# OCR 会把【B】识别成「〖 B 〗」甚至「(B 〗」。只用另列的明确答案核对，不能凭括号推断。
# 预填字母后还可能标注本题分值。识别单位和括号，分数按原文保留，包括扫描件中的 I 和 O。
_SCORE = (r"[（(【\[［〔〖]\s*(?:(?:本|每)小?[题題]\s*)?[0-9０-９IO]{1,3}"
          r"(?:\s*[.．,，·]\s*[0-9０-９]{1,2})?\s*(?:分|points?|pts?\.?)\s*[)）】\]］〕〗]")
_PICK_END = (r"(?=\s*(?:[。.?？:：]{1,2}\s*)?(?:" + _SCORE + r"\s*(?:[。.?？:：]{1,2}\s*)?)?"
             r"(?:$|[AＡ][.．、:：)）]|[（(][AＡ][)）]|" + _ANSWER.pattern + r"))")
_FILLED = re.compile(r"(?<![A-Za-z0-9_])[（(【\[［〔〖][ \t]*(?:" + ANSWER_KEYWORD + r"[ \t]*[:：·][ \t]*)?("
                     + _PICK + r")[ \t]*[)）】\]］〕〗]" + _PICK_END, re.I)
_LABELED_PICK = re.compile(BRACKETED_ANSWER + r"[ \t]*(" + _PICK + r")" + _PICK_END, re.I)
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
    options: Tuple[Tuple[int, str], ...] = ()  # 选项相对题干的行偏移和原值，供校对定位。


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


CHOICE_KEY_ISSUE = "选择题答标的冒号可能识别有误，请对照原页核对。"
_DUPLICATE_KEY = "选择题有多个疑似答标，请核对后只保留一处答案。"
_DAMAGED_KEY = re.compile(r"(" + ANSWER_KEYWORD + r"|答)\s*[·．，,]\s*(" + _PICK + r"[。.]?)$", re.I)


def damaged_choice_key(lines, start, block):
    """只在单改标点就能通过完整选择题校验时，返回答标所在行和整题结束位置。"""
    if block.key is not None or block.issue:
        return None
    for pos in (block.end - 1, block.end):
        if pos >= len(lines):
            break
        line = lines[pos].strip()
        mark = _DAMAGED_KEY.search(line)
        if not mark or (pos == block.end and mark.start() != 0):
            continue
        # 连同后两行检查预填字母、错排的选项和解析。试算结果不直接制卡。
        corrected = line[:mark.start()] + mark[1] + "：" + mark[2]
        checked = choice_block([*lines[start:pos], corrected, *lines[pos + 1:pos + 3]])
        if checked and checked.sides:
            return pos, start + checked.end
    return None


def option_line(line):
    return bool(_OPTION.match(line.strip()))


def _label(match):
    return (match[1] or match[2]).upper().translate(_ASCII)


def scored_choice_row(prompt, mark, score, following):
    """识别被扫描引擎拆开的「问句、预填、分值」。下一行需以明确的 A 选项开头。"""
    prefix = QUESTION.match(prompt)
    if (not prefix or not re.fullmatch(r"[^?？]+[?？]", prompt[prefix.end():])
            or _OPTION.search(prompt) or _ANSWER.search(prompt) or CLOZE_START.search(prompt)):
        return False
    option = _OPTION.match(following)
    filled = _FILLED.fullmatch(mark)
    return bool(option and _label(option) == "A" and option[0][-1] not in ":：" and following[option.end():].strip()
                and filled and re.fullmatch(_PICK, filled[1]) and re.fullmatch(_SCORE, score, re.I))


def _misplaced_option(lines, end, question, options, labels, key):
    """只将紧接的下一编号视作线索，不用不确定的分隔符拆分答案。"""
    if (not labels or len(labels) >= 8 or "".join(labels) != "ABCDEFGH"[:len(labels)]
            or (len(labels) == 1 and options[0][0] in ("A:", "A："))):
        return end, ""
    expected = "ABCDEFGH"[len(labels)]
    last = options[-1]
    # 仅针对观察到的中文或数字选项，避免把 Born c. 1860 等正文当成分隔符。
    value = question[last.end():].strip()
    if re.match(r"[\d\u3400-\u9fff]", value):
        for marker in _DAMAGED_OPTION.finditer(value):
            if marker.start() and _label(marker) == expected:
                return end, "下一选项可能混入上一项，请对照原页检查大写字母和分隔符（如「C. 内容」）。"
    if end >= len(lines):
        return end, ""
    # 扫描页偶尔会把最后一个选项排到答案之后，或在选项行之间夹入一行碎字。
    if key:
        index = end
        issue = "答标后面还有连续编号的选项，请对照原页调整顺序，把答案放到所有选项之后。"
    elif end + 1 < len(lines) and re.fullmatch(r"\S{1,2}[ ·．:：]*", lines[end]):
        issue = "选项之间可能混入了其他文字，请核对选项顺序和答标。"
        index = end + 1
    else:
        return end, ""
    following = lines[index].strip()
    marker = _OPTION.match(following)
    if not marker or _label(marker) != expected or _INITIALS.match(following):
        return end, ""
    # 残缺块里的干扰项也不能单独变成定义卡。
    end = index + 1
    while end < len(lines) and option_line(lines[end]):
        end += 1
    return end, issue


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


def _missing_options(lines, end, block, visible, filled, first_option):
    """带预填字母的题若只剩一个独立答标，不能退回普通问答或定义。"""
    marker = _ANSWER.search(visible, filled.end())
    if first_option and (not marker or first_option.start() < marker.start()):
        # 单独的「A: B」也可能是答标，后面还有选项时按整题核对。
        if marker or first_option[0] not in ("A:", "A：") or _OPTION.search(visible, first_option.end()):
            return None
        marker = first_option
    elif not marker and end < len(lines) and _ANSWER.match(lines[end].strip()):
        block += "\n" + lines[end].strip()
        marker = _ANSWER.search(block, len(visible))
        end += 1
    # 答标后的「B. 北京」属于答案，不能把它当作首个选项。
    if marker:
        value = EXPLANATION.split(block[marker.end():], maxsplit=1)[0].strip()
        if not (re.fullmatch(_PICK + r"[。.]?", value, re.I) or _WRAPPED_KEY.fullmatch(value)
                or re.match(r"[A-HＡ-Ｈ](?:[.．、)）:：，,]\s*\S|[ \t]+[0-9\u3400-\u9fff])", value)):
            return None
    elif "答案" not in filled[0] or not re.search(_SCORE, visible[filled.end():], re.I):
        return None
    return ChoiceBlock(end, block, key="", filled=True,
                       issue="题干有预填字母但未读到选项，请对照原页补齐选项。")


def choice_block(lines, start=0):
    """非选择题返回 None。残缺选择题保留行范围，避免把干扰项当成独立定义。"""
    if start >= len(lines):
        return None
    first = lines[start].strip()
    prefix = QUESTION.match(first)
    title = first[prefix.end():] if prefix else first
    heading = _HEADING.match(title)
    orphan = _OPTION.match(first)
    # 「【答案】B ... Answer: (B)」中的括号可能是末尾的答标，先核对靠前的预填处。
    filled = min(filter(None, (_FILLED.search(first), _LABELED_PICK.search(first))),
                 key=lambda mark: mark.start(), default=None)
    # 保留题干引用的英文单词，如 Which sentence contains [be]?。
    word = (filled and re.fullmatch(r"[a-h]{2,}", filled[1]) and "答案" not in filled[0]
            and re.search(r"[A-Za-z]{2,}", first[:filled.start()]))
    if word and filled[0][0] in "[【［〔〖":
        filled = None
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
        left, right = filled.span()
        visible = visible[:left] + " " * (right - left) + visible[right:]
    # 人名出现在问题中时，缩写的首字母不是选项。
    stop = re.search(r"[?？]", visible[:len(first)])
    offset = 0
    first_option = _OPTION.search(visible)
    if (prefix and stop and first_option and first_option.start() < stop.start()
            and _INITIALS.match(visible, first_option.start())):
        offset = stop.end()
        first_option = _OPTION.search(visible, offset)
    if filled and not word:
        missing = _missing_options(lines, end, block, visible, filled, first_option)
        if missing:
            return missing
    if not first_option:
        return None
    # 电流填空后的「A.」可能是安培和句号。仅接受紧跟明确数值答标、没有选项内容的题。
    if (first_option and first_option[0] in ("A.", "A．") and not heading and not filled
            and _CURRENT_BLANK.search(visible[:first_option.start()])):
        tail = visible[first_option.end():].strip()
        extra = not tail and end < len(lines)
        answer = _AMPERE_KEY.fullmatch(lines[end].strip() if extra else tail)
        if answer:
            if re.search(r"[IO]", answer[1], re.I):
                return ChoiceBlock(end + int(extra), block, key="",
                                   issue="电流读数含形似数字的字母，请对照原页核对安培数值。")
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
    labels = [_label(match) for match in options]
    end, issue = _misplaced_option(lines, end, question, options, labels, key)
    if issue:
        block = "\n".join(lines[start:end])
    elif len(options) < 2 and not heading and (not key or (not filled and prefix and first_option[0] in ("A:", "A："))):
        return None
    if key and not issue and len(options) >= 2 and end < len(lines):
        following = lines[end].strip()
        marker = _ANSWER.match(following)
        if (_DAMAGED_KEY.fullmatch(following)
                or (marker and re.fullmatch(_PICK + r"[。.]?", following[marker.end():].strip(), re.I))):
            return ChoiceBlock(end + 1, block + "\n" + following, key="", filled=bool(filled),
                               issue=_DUPLICATE_KEY)
    if key and end < len(lines) and EXPLANATION.match(lines[end].strip()):
        block += "\n" + lines[end].strip()
        end += 1
    result = ChoiceBlock(end, block, key="" if key else None, filled=bool(filled), issue=issue)
    if issue or len(options) < 2 or not key or CLOZE_START.search(block):
        return result
    stem = QUESTION.sub("", block[:options[0].start()]).strip()
    if not stem or "".join(labels) != "ABCDEFGH"[:len(options)]:
        return result
    # 独立答标与选项末尾的残缺答标可能互相矛盾，不把后者留在正面。
    if _DAMAGED_KEY.search(question[first_option.end():].rstrip()):
        result.issue = _DUPLICATE_KEY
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
        stem = filled.re.sub("（ ）", stem, count=1)
    result.options = tuple((question.count("\n", 0, match.start()), value)
                           for match, value in zip(options, values))
    result.sides = "\n".join([stem, *choices.values()]), back
    return result
