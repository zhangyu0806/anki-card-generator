"""把连续的选择题选项和明示答案作为一整道题处理。"""

import re
from dataclasses import dataclass
from typing import Optional, Tuple

from .cloze import BLANK, CLOZE_START, bracketed_label, outside_cloze, reveal_cloze


QUESTION_LABEL = r"(?:问题?|Q(?:uestion)?)\s*[:：]\s*"
QUESTION = re.compile("^" + QUESTION_LABEL, re.IGNORECASE)
EXAMPLE_ANSWER = re.compile(
    r"""[「『“"'《]|例如|比如|示例|举例|(?:请|反|提|追)问\s*[:：]|FAQ\d*\s*[:：]|e\.g\.|examples?\b""", re.I)
# 英文答标与问答、填空共用。保留 data[answer] 这样的下标表达式。
ENGLISH_ANSWER = r"(?<!\w)(?:Ans(?:wers?)?\s*[:：]|" + bracketed_label(r"Ans(?:wers?)?") + r")\s*"
ANSWER_KEYWORD = r"(?:参考|正确|标准)?答案"
BRACKETED_ANSWER = bracketed_label(ANSWER_KEYWORD)
_HEADING = re.compile(r"^(?:(?:单|多)(?:项?选择|选)|选择)题?\s*[:：]")
_NUMBERED = re.compile(r"^[0-9０-９]{1,4}[.．、)）]")
_STEM = re.compile(r"[？?]|[（(]\s*[)）]|下列|以下|下述|哪[一几]?项|请(?:选择|选出)")
_OPTION = re.compile(r"(?:(?<!\S)|(?<=[?？。;；)）]))(?:([A-HＡ-Ｈ])[.．、:：)）]|[（(]([A-HＡ-Ｈ])[)）])")
_DAMAGED_OPTION = re.compile(r"(?<!\S)([A-HＡ-Ｈb-h])(?:[ \t]*·|[ \t]+[.．]|(?<=[b-h])[.．])(?=[ \t]*\S)")
_END_BLANK = re.compile(r"(?<![a-zA-Z_＿])[_＿]{3,}$|(?<!})}{2,}$")
_NUMERIC_KEY = re.compile(r"(?:A(?:ns(?:wer)?)?|答案?)\s*[:：]\s*(?P<reading>(?:[+±−–—-]\s*)?"
                          r"[\dIO]+(?:[.,][\dIO]+)?)[。.]*", re.I)
_MEASUREMENTS = {
    "A": r"电流(?:强度)?|\bcurrent\b",
    "C": r"电荷量?|电量|\bcharge\b",
    "F": r"电容量?|\bcapacitance\b",
    "H": r"电感量?|\binductance\b",
    "V": r"电压|\bvoltage\b",
    "W": r"功率|\bpower\b",
    "Hz": r"频率|\bfrequency\b",
    "m": r"长度|高度|宽度|距离|路程|\b(?:length|height|width|distance)\b",
    "m²": r"面积|\barea\b",
    "m³": r"体积|容积|\bvolume\b",
}
_QUANTITY_END = r"(?:约?[为是]|等于|\s+(?:is|equals))?$"
_UNIT_PROMPTS = {key: re.compile(f"(?:{term})" + _QUANTITY_END, re.I) for key, term in _MEASUREMENTS.items()}
ELECTRICAL_CF = re.compile(_MEASUREMENTS["C"] + "|" + _MEASUREMENTS["F"], re.I)
_TEMP_QUANTITY = re.compile(
    r"(?:(?:温度|温差|气温|体温|水温|室温|摄氏|华氏|沸点|熔点|冰点|凝固点)(?:范围|是多少|多少)?"
    r"|\b(?:temperature(?: range)?|fahrenheit|celsius|(?:freezing|boiling|melting) point)\b)" + _QUANTITY_END, re.I)
_ABBREVIATION = re.compile(r"(?<!\w)[A-H]\.(?:[A-Za-z]\.)+(?!\w)")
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
_SCORE_OPEN, _SCORE_CLOSE = r"[（(【\[［〔〖]", r"[)）】\]］〕〗]"
_POINTS = (r"(?:(?:本|每)\s*(?:小\s*)?[题題]\s*)?(?:共\s*)?"
           r"(?P<points>(?:[0-9０-９IOl](?:[ \t]*[0-9０-９IOl]){0,2}|[（(][)）](?=\s*[.．,，·]))"
           r"(?:\s*[.．,，·]\s*[0-9０-９IOl]{1,2})?|[一二两兩三四五六七八九十]{1,3})"
           r"\s*(?:分|[点點]|(?:points?|pts?\.?)(?:\s+total)?)")
# 跨框合并仍须完整分值括号。同行已有预填标记时，分值可能不带括号或扫描时漏掉一侧。
_SCORE = _SCORE_OPEN + r"\s*" + _POINTS + r"\s*" + _SCORE_CLOSE
_INLINE_SCORE = r"(?:" + _SCORE_OPEN + r"\s*)?" + _POINTS + r"(?:\s*" + _SCORE_CLOSE + r")?"
CHOICE_SCORE = re.compile(_INLINE_SCORE + r"\s*[。.?？:：]{0,2}$", re.I)
_BARE_SCORE = _SCORE_OPEN + r"\s*[0-9０-９]{1,3}(?:[.．][0-9０-９]{1,2})?\s*" + _SCORE_CLOSE
_PICK_END = (r"(?=\s*(?:[。.?？:：]{1,2}\s*)?(?:(?:"
             + _INLINE_SCORE + r"|(?P<bare_score>" + _BARE_SCORE + r"))"
             + r"\s*(?:[。.?？:：]{1,2}\s*)?)?"
             r"(?:$|[AＡ][.．、:：)）]|[（(][AＡ][)）]|" + _ANSWER.pattern + r"))")
_FILLED = re.compile(r"(?<![A-Za-z0-9_])[（(【\[［〔〖][ \t]*(?:" + ANSWER_KEYWORD + r"[ \t]*[:：·][ \t]*)?("
                     + _PICK + r")[ \t]*[)）】\]］〕〗]" + _PICK_END, re.I)
_LABELED_PICK = re.compile(BRACKETED_ANSWER + r"[ \t]*(" + _PICK + r")" + _PICK_END, re.I)
# 仅处理问号后独立的大写字母。无括号时多选须有分隔符，不拆开 AC 之类的缩写。
_PICK_LABEL = r"(?:" + ANSWER_KEYWORD + r"(?:是|为)?|答(?=[ \t]*[:：])|(?i:Ans(?:wers?)?)\b)[ \t]*(?:[:：·][ \t]*)?"
_AFTER_QUESTION = re.compile(r"(?:" + _PICK_LABEL + r"|" + _SCORE_OPEN + r"[ \t]*)?"
                             r"([A-HＡ-Ｈ](?:[ \t]*[,，、][ \t]*[A-HＡ-Ｈ]){0,7})"
                             r"(?:[ \t]*" + _SCORE_CLOSE + r")?(?i:" + _PICK_END + r")")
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
    split_sides: Optional[Tuple[str, str]] = None  # 旧版把缩写错拆成独立选项时的完整题答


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


# 缺冒号只提示核对完整的「答案」标记和大写选项。中文 OCR 会消去「北京 答案」中的空格。
_MISSING_COLON = re.compile(r"(" + ANSWER_KEYWORD + r")\s*(" + _PICK + r"[。.]?)$")
# 排查第二份答标时也拦截括号、英文答标和小写单字母，不为这些可疑形式提供自动修复。
_LOOSE_KEY = r"(?:" + ANSWER_KEYWORD + r"|(?<![回解作问抢简应对])答|(?<!\w)(?i:answers?)\b)\s*(?:[·．，,]\s*)?"
_EXTRA_KEY = re.compile(_LOOSE_KEY + r"(?:[（(]\s*(?i:" + _PICK + r")\s*[）)]|" + _PICK + r"|[a-hａ-ｈ])[。.]?$")


def _second_answer(line):
    marker = _ANSWER.match(line) or re.match(_LOOSE_KEY, line)
    if not marker:
        return False
    value = line[marker.end():].strip()
    return bool(re.fullmatch(_PICK + r"[。.]?", value, re.I) or _WRAPPED_KEY.fullmatch(value)
                or _LABELED_VALUE.fullmatch(value))


def damaged_choice_key(lines, start, block):
    """只在单改标点就能通过完整选择题校验时，返回答标所在行和整题结束位置。"""
    if block.key is not None or block.issue:
        return None
    for pos in (block.end - 1, block.end):
        if pos >= len(lines):
            break
        line = lines[pos].strip()
        mark = _DAMAGED_KEY.search(line) or _MISSING_COLON.search(line)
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


def temperature_prompt(text):
    """只在明确询问温度时检查单独的 C 和 F，避开低温下的电荷量和电容。"""
    return bool(_TEMP_QUANTITY.search(text.rstrip(" \t?？:：,，"))) and not ELECTRICAL_CF.search(text)


def measurement_prompt(prompt, unit, *, prefixed=False):
    return bool(_UNIT_PROMPTS[unit].search(prompt)
                or (not prefixed and unit in ("C", "F") and temperature_prompt(prompt)))


def named_blank(text, marker):
    """Probe A: ___ 的字母属于名称。避开问号后的选项和已出现空位后的答标。"""
    if not re.fullmatch(r"[A-HＡ-Ｈ][ \t]*[:：][ \t]*", marker[0], re.I):
        return False
    before = text[:marker.start()].rpartition("\n")[2].rstrip()
    return (before[-1:].isalnum() and not BLANK.search(before)
            and bool(BLANK.match(text[marker.end():].lstrip(" \t"))))


def _measurement_blank(visible, block, option):
    unit = _label(option)
    if not option[0].endswith((".", "．")) or unit not in _UNIT_PROMPTS:
        return None
    blank = _END_BLANK.search(visible[:option.start()].rstrip())
    if not blank or (blank[0].startswith("}") and not CLOZE_START.match(block, blank.start())):
        return None
    prompt = visible[:blank.start()].rstrip()
    if measurement_prompt(prompt, unit):
        return blank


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


def split_score_end(lines, start):
    """只为明确的「题干、空行、分值、空行、选项」试算一次合并，返回整题末行的下一位置。"""
    if start < 0 or start + 4 >= len(lines):
        return
    prompt, gap, score, other = lines[start:start + 4]
    if gap.strip(" \t　") or other.strip(" \t　") or not re.fullmatch(_SCORE, score.strip(), re.I):
        return
    option = _OPTION.match(lines[start + 4].strip())
    if not option or _label(option) != "A" or option[0][-1] in ":：":
        return
    prompt = prompt.strip()
    prefix = QUESTION.match(prompt)
    if (not prefix or not re.fullmatch(r"[^?？:：]+[?？][^?？:：]*", prompt[prefix.end():])
            or _ANSWER.search(prompt) or re.search(r"[_＿]{3}", prompt)):
        return
    previous = next((lines[i].strip() for i in range(start - 1, -1, -1) if lines[i].strip()), "")
    if previous.endswith(("?", "？")) or (QUESTION.match(previous) and not _ANSWER.search(previous)):
        return
    # 最多八项，再检查答标、解析及后续行。不得跨空行继续找答案。
    block = choice_block([prompt + " " + score.strip(), *lines[start + 4:start + 15]])
    if not block or not block.sides or (not block.filled and not prompt.endswith(("?", "？"))):
        return
    end = start + 3 + block.end
    if any("\t" in line for line in lines[start:end]):
        return
    following = next((lines[i].strip() for i in range(end, len(lines)) if lines[i].strip()), "")
    if not following or QUESTION.match(following):
        return end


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
    elif "答案" not in filled[0] or not re.search(_INLINE_SCORE, visible[filled.end():], re.I):
        return None
    return ChoiceBlock(end, block, key="", filled=True,
                       issue="题干有预填字母但未读到选项，请对照原页补齐选项。")


def _starts_options(first, following, pick):
    """问号后紧接 A 选项时，分值或姓名缩写可能让选项看起来像预填答案。"""
    mark = _OPTION.match(first, pick.start())
    if not mark or _label(mark) != "A":
        return False
    name = _INITIALS.match(first, mark.end())
    if mark[2]:
        # 括号里的 A 也可能是已填字母，如「(A) A. Paris B. Tokyo」。仅接纳格式一致的两项。
        row = (first[name.end():].strip() if name else "") or following
        other = _OPTION.match(row)
        if not other or not other[2] or _label(other) != "B":
            return False
        if name:
            return bool(_INITIALS.match(row, other.end()))
        return bool(re.fullmatch(_POINTS, first[mark.end():].strip(), re.I)
                    and re.fullmatch(_POINTS, row[other.end():].strip(), re.I))
    if name or mark[0][-1] in ".．:：":
        return True
    # 「A、C」或「A）2分」也可能是第一个选项。若下一项已是 B，保留原来的 A。
    another = _OPTION.search(first, pick.end()) or _OPTION.match(following)
    return bool(another and _label(another) != "A")


def choice_block(lines, start=0):
    block = _choice_block(lines, start)
    if not block or not _ABBREVIATION.search(block.text):
        return block
    corrected = _choice_block(lines, start, mask_abbreviations=True, keep_names=bool(block.sides))
    if block.sides and corrected and corrected.sides and block.sides != corrected.sides:
        corrected.split_sides = block.sides
    if not corrected:
        if block.sides or block.filled or block.issue:
            return block
        # 前一句可能是另一道题的完整答案。边界不确定时不能把它放到填空正面。
        if blank := CLOZE_START.search(block.text):
            prefix = block.text[:blank.start()]
            marker = _ANSWER.search(prefix) or re.search(r"[?？]\s*A\s*[:：]\s*", prefix, re.I)
            if marker and marker.end() < len(prefix) and not EXAMPLE_ANSWER.match(prefix[marker.end():]):
                block.issue = "缩写后又有填空，请把独立问答与填空分行，避免答案出现在正面。"
                return block
        # 不把缺项的「A.B. C.D. Answer: A」作为普通问答。
        front = re.split(r"[?？]", block.text, maxsplit=1)
        if len(front) == 2 and _ABBREVIATION.match(front[1].lstrip()) and _ANSWER.search(front[1]):
            return block
    return corrected


_COMPACT_NAME = re.compile(r"[ \t]+[A-Z][a-z]+\b(?![：:])")


def _option_text(text, keep_names):
    # 只改变定位选项所用的副本。保留「A.A. Smith B.B. Harris」紧贴姓名的选项编号。
    def hide(match):
        if keep_names and (_COMPACT_NAME.match(text, match.end()) or match[0].count(".") >= 3):
            i = match.start()
            while i and text[i - 1] in " \t":
                i -= 1
            if i and text[i - 1] in ",，":
                return "_" * len(match[0])
            return match[0]
        return "_" * len(match[0])
    return _ABBREVIATION.sub(hide, text)


def _choice_block(lines, start, *, mask_abbreviations=False, keep_names=False):
    """非选择题返回 None。残缺选择题保留行范围，避免把干扰项当成独立定义。"""
    if start >= len(lines):
        return None
    first = lines[start].strip()
    prefix = QUESTION.match(first)
    title = first[prefix.end():] if prefix else first
    heading = _HEADING.match(title)
    orphan = _OPTION.match(first)
    # 「【答案】B ... Answer: (B)」中的括号可能是末尾的答标，先核对靠前的预填处。
    question = re.search(r"[?？][ \t]*", first)
    loose = _AFTER_QUESTION.match(first, question.end()) if question else None
    filled = min(filter(None, (_FILLED.search(first), _LABELED_PICK.search(first), loose)),
                 key=lambda mark: mark.start(), default=None)
    if filled and _starts_options(first, lines[start + 1].strip() if start + 1 < len(lines) else "", filled):
        filled = None
    # 单独的括号数字也可能是下标或式号，仅在问句后、明确要求选择或写明答案时接纳。
    if (filled and filled["bare_score"] and "答案" not in filled[0] and not heading
            and not re.search(r"[?？]|选出|选择|哪[一几]?[个项]", first[:filled.start()])):
        filled = None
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
    scan = _option_text(visible, keep_names) if mask_abbreviations else visible
    first_option = _OPTION.search(scan)
    if (prefix and stop and first_option and first_option.start() < stop.start()
            and _INITIALS.match(visible, first_option.start())):
        offset = stop.end()
        first_option = _OPTION.search(scan, offset)
    # 普通问答里的「Answer: B」本身就是答案，需另有选项才当作题干预填。
    if filled and not first_option and filled is loose and _ANSWER.match(filled[0]):
        return None
    if filled and not word:
        missing = _missing_options(lines, end, block, visible, filled, first_option)
        if missing:
            return missing
    if not first_option:
        return None
    # 「A.」「C.」等可能是单位和句号。须与填空前的物理量相符，紧跟数值答标且没有选项内容。
    if not heading and not filled and (blank := _measurement_blank(visible, block, first_option)):
        tail = visible[first_option.end():].strip()
        extra = not tail and end < len(lines)
        answer = _NUMERIC_KEY.fullmatch(lines[end].strip() if extra else tail)
        if answer:
            if re.search(r"[IO]", answer["reading"], re.I):
                issue = ("电流读数含形似数字的字母，请对照原页核对安培数值。" if _label(first_option) == "A"
                         else "填空读数含形似数字的字母，请对照原页核对数值和单位。")
                return ChoiceBlock(end + int(extra), block, key="", issue=issue)
            if blank[0].startswith("}"):
                reading = reveal_cloze(block[blank.start():blank.end()]).strip()
                if reading != answer["reading"]:
                    return ChoiceBlock(end + int(extra), block, key="",
                                       issue="填空内容与答标后的数值不一致，请对照原页核对。")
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
    for match in _OPTION.finditer(scan, offset, len(question)):
        if match.start() < name_end:
            continue
        options.append(match)
        # 「A: A. Einstein」是一个答案，「A. C. S. Lewis」是一个选项。
        name = _INITIALS.match(scan, match.end(), len(question))
        if name:
            name_end = name.end()
    labels = [_label(match) for match in options]
    if (not heading and not filled and named_blank(visible, first_option)
            and not _STEM.search(visible, 0, first_option.start())):
        if ((key and len(options) == 1) or
                (not key and len(options) == 2 and options[1][0] in ("A:", "A："))):
            return None  # Probe A: ___ and ___. A: 12; 14
    # 引用问答示例时会出现两次 A:，例如「Q: Example? A: “Q: Time? A: Noon”」。
    if (prefix and not key and not filled and end == start + 1 and len(options) == 2
            and all(opt[0] in ("A:", "A：") for opt in options)
            and all(visible[:opt.start()].rstrip().endswith(("?", "？")) for opt in options)
            and EXAMPLE_ANSWER.match(visible[options[0].end():].lstrip())):
        return None
    end, issue = _misplaced_option(lines, end, question, options, labels, key)
    if issue:
        block = "\n".join(lines[start:end])
    elif len(options) < 2 and not heading and (not key or (not filled and prefix and first_option[0] in ("A:", "A："))):
        return None
    if key and not issue and len(options) >= 2 and end < len(lines):
        following = lines[end].strip()
        if _second_answer(following):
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
    stops = [match.start() for match in options[1:]] + [len(question)]
    values = [question[match.end():stop].strip() for match, stop in zip(options, stops)]
    # 任一选项末尾都可能另有残缺答标，不能把第二份答案留在题面或干扰项里。
    if any(_DAMAGED_KEY.search(value) or _EXTRA_KEY.search(value) for value in values):
        result.issue = _DUPLICATE_KEY
        return result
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
        result.issue = "题干预填的选项与答案不一致，请核对后重新生成。"
        return result
    result.key = letters
    back = "\n".join(choices[letter] for letter in letters)
    if explanation:
        back += "\n" + answer[explanation.start():]
    if filled:
        result.original_sides = "\n".join([stem, *choices.values()]), back
        masked = block[:filled.start()] + "（ ）" + block[filled.end():options[0].start()]
        stem = QUESTION.sub("", masked).strip()
    result.options = tuple((question.count("\n", 0, match.start()), value)
                           for match, value in zip(options, values))
    result.sides = "\n".join([stem, *choices.values()]), back
    return result
