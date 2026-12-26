"""单层 Anki 填空标记，支持同号多空和可选提示。"""

import re

from .plain_text import field_text


# 单括号和全角标记也需要进入校验，不能把打错的答案当作普通题面。
CLOZE_START = re.compile(r"[{｛]{2}\s*[cｃ]\s*[\d:：]|[{｛]\s*[cｃ]\s*\d+\s*[:：]{2}", re.IGNORECASE)
_CLOZE = re.compile(r"(?<!{){{c([1-9][0-9]{0,2})::((?:(?!{{|}}).)+?)}}(?!})", re.DOTALL)
BLANK = re.compile(r"(?<![a-zA-Z_＿])[_＿]{3,}(?![a-zA-Z_＿])")
_OLD_EXTRA = re.compile(r"【解析】|(?:^|(?<=[\s。;；.]))(?:解析|解释|Explanation)\s*[:：]", re.IGNORECASE)
CLOZE_EXPLANATION = re.compile(
    r"(?:【解析】|\[解析\])\s*[:：]?|(?:^|(?<=[\s?？。.!！;；,，}]))(?:解析|解释|Explanation)\s*[:：]",
    re.IGNORECASE,
)


def _answer_key(value):
    """单字母可能代表不同变量。较长词按大小写变体一起复习，保留原文写法。"""
    value = value.strip()
    return value.lower() if len(value) > 1 else value


def fill_blanks(prompt, key, *, previous=False):
    """只把逐一对应的显式答案写入下划线。同一个答案用同号，避免互相提示。"""
    prompt = prompt.strip()
    segments = BLANK.split(prompt)
    size = len(segments) - 1
    explanation = (_OLD_EXTRA if previous else CLOZE_EXPLANATION).search(key)
    extra = key[explanation.start():].strip() if explanation else ""
    answers = key[:explanation.start()] if explanation else key
    answers = answers.strip().rstrip("，,；;。" if explanation and not previous else "。")
    if not answers or not "".join(segments).strip():
        raise ValueError("下划线填空需要题干和明确答案，请在题后标明「答案：…」。")
    values = [answers]
    if size > 1:
        delimiter = next((sep for sep in ("、", "；", ";", "，", ",") if sep in answers), None)
        if delimiter:
            values = [part.strip() for part in answers.split(delimiter)]
    if len(values) != size or not all(values):
        raise ValueError(f"这道题有 {size} 处下划线，请按顺序用顿号分隔同样数量的答案。")
    numbers = {}
    parts = [segments[0]]
    for value, tail in zip(values, segments[1:]):
        number = numbers.setdefault(value if previous else _answer_key(value), len(numbers) + 1)
        parts.extend(("{{c" + str(number) + "::" + value + "}}", tail))
    front = "".join(parts)
    if ("::" in answers or not cloze_numbers(front) or CLOZE_START.search(extra)
            or BLANK.search(answers)):
        raise ValueError("请检查下划线答案，避免混用填空标记或双冒号，编号不能超过 500。")
    return front, extra or reveal_cloze(front)


def cloze_numbers(text: str) -> set:
    """Anki 最多生成 500 号填空。整句含残缺或嵌套标记时拒绝部分解析。"""
    numbers = set()
    remainder = _CLOZE.sub(" ", text)
    if "{{" in remainder or "}}" in remainder or CLOZE_START.search(remainder):
        return set()
    for match in _CLOZE.finditer(text):
        number = int(match[1])
        if number > 500 or not match[2].partition("::")[0].strip() or CLOZE_START.search(match[2]):
            return set()
        numbers.add(number)
    return numbers


def reveal_cloze(text: str) -> str:
    return _CLOZE.sub(lambda m: m[2].partition("::")[0], text)


def cloze_back(question: str, answer: str) -> str:
    """独立的答案行只作背面补充，不重复列出填空已经揭示的答案。"""
    revealed = reveal_cloze(question)
    parts = [m[2].partition("::")[0].strip() for m in _CLOZE.finditer(question)]
    plain = answer.strip().rstrip("。.")
    if any(plain == sep.join(parts) for sep in ("", "、", "，", ", ", "和", "与", " and ")):
        return revealed
    return answer


def _repeat_pattern(value):
    # 英文和数字按完整词匹配，避免将 cat 从 category 中挖掉。单字母区分大小写。
    def word(char):
        return char.isascii() and (char.isalnum() or char == "_")
    left = r"(?<![A-Za-z0-9_])" if word(value[0]) else ""
    right = r"(?![A-Za-z0-9_])" if word(value[-1]) else ""
    literal = re.escape(value)
    return left + (f"(?i:{literal})" if len(value) > 1 else literal) + right


def _cloze_parts(text):
    """预览和编辑共用相同的词边界。只查找标记外的文字。"""
    blanks = list(_CLOZE.finditer(text))
    values = set()
    parts = []
    offset = 0
    for match in blanks:
        parts.append(text[offset:match.start()])
        offset = match.end()
        value = match[2].partition("::")[0].strip()
        if value:
            values.add(value)
    parts.append(text[offset:])
    visible = " ".join(parts).casefold()
    repeats = [v for v in values if v.casefold() in visible]
    pattern = None
    if repeats:
        pattern = re.compile("|".join(_repeat_pattern(v) for v in sorted(repeats, key=len, reverse=True)))
    return parts, blanks, pattern


def cloze_preview(text: str):
    """遮盖普通题面中的答案和漏标的重复词。原生 Anki 仍按原编号出题。"""
    parts, blanks, pattern = _cloze_parts(text)
    answers, hints = set(), set()
    for match in blanks:
        value, _, hint = match[2].partition("::")
        answers.add((match[1], _answer_key(value)))
        if hint.strip():
            hints.add((match[1], _answer_key(hint)))
    warnings = []
    if len(answers) > len({value for _, value in answers}):
        warnings.append("不同编号有相同答案，复习时会互相提示。")
    if hints & answers:
        warnings.append("提示与同号的填空答案相同。")
    if pattern and any(pattern.search(part) for part in parts):
        warnings.append("题干中另有未挖空的相同答案，Anki 会直接显示。")
        parts = [pattern.sub("［…］", part) for part in parts]
    return "［…］".join(parts), "".join(warnings)


def fill_repeated_clozes(text):
    """用户主动补空。保留原标记、提示、大小写与编号，无法确定编号的词留给用户处理。"""
    text = field_text(text) if isinstance(text, str) else ""
    if not (numbers := cloze_numbers(text)):
        raise ValueError("请先检查题面的填空标记。")
    parts, blanks, pattern = _cloze_parts(text)
    if not pattern:
        return text, 0, 0
    by_answer = {}
    for blank in blanks:
        key = _answer_key(blank[2].partition("::")[0])
        by_answer.setdefault(key, set()).add(blank[1])
    count = skipped = 0

    def fill(match):
        nonlocal count, skipped
        choices = by_answer.get(_answer_key(match[0]), set())
        if len(choices) != 1:
            skipped += 1
            return match[0]
        count += 1
        return "{{c" + next(iter(choices)) + "::" + match[0] + "}}"

    updated = "".join(pattern.sub(fill, part) + blank[0] for part, blank in zip(parts, blanks))
    updated += pattern.sub(fill, parts[-1])
    if cloze_numbers(updated) != numbers or reveal_cloze(updated) != reveal_cloze(text):
        raise ValueError("补空会影响原标记，请手动选词挖空。")
    return updated, count, skipped


def mask_cloze(text: str) -> str:
    return cloze_preview(text)[0]


def cloze_warning(text: str) -> str:
    return cloze_preview(text)[1]


def review_cloze(text: str, number: int) -> str:
    """试看单张卡时，同号一起隐藏，其他编号作为上下文显示。"""
    def render(match):
        answer, separator, hint = match[2].partition("::")
        return f"[{hint if separator else '...'}]" if int(match[1]) == number else answer

    return _CLOZE.sub(render, text)


def outside_cloze(text: str) -> str:
    """保留字符位置，避免把答案或提示里的分隔符当作题目边界。"""
    return _CLOZE.sub(lambda m: "}" * len(m[0]), text)


def split_sentences(text: str):
    """填空答案或提示内部的句号不作为分隔符。"""
    if "。" not in text or not CLOZE_START.search(text):
        return text.split("。")
    outside = outside_cloze(text)
    boundaries = [-1, *(i for i, ch in enumerate(outside) if ch == "。"), len(text)]
    return [text[left + 1:right] for left, right in zip(boundaries, boundaries[1:])]
