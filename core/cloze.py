"""单层 Anki 填空标记，支持同号多空和可选提示。"""

import re


# 单括号和全角标记也需要进入校验，不能把打错的答案当作普通题面。
CLOZE_START = re.compile(r"[{｛]{2}\s*[cｃ]\s*[\d:：]|[{｛]\s*[cｃ]\s*\d+\s*[:：]{2}", re.IGNORECASE)
_CLOZE = re.compile(r"(?<!{){{c([1-9][0-9]{0,2})::((?:(?!{{|}}).)+?)}}(?!})", re.DOTALL)
BLANK = re.compile(r"(?<![a-zA-Z_＿])[_＿]{3,}(?![a-zA-Z_＿])")
_OLD_EXTRA = re.compile(r"【解析】|(?:^|(?<=[\s。;；.]))(?:解析|解释|Explanation)\s*[:：]", re.IGNORECASE)
CLOZE_EXPLANATION = re.compile(
    r"(?:【解析】|\[解析\])\s*[:：]?|(?:^|(?<=[\s?？。.!！;；,，}]))(?:解析|解释|Explanation)\s*[:：]",
    re.IGNORECASE,
)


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
        number = numbers.setdefault(value, len(numbers) + 1)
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


def mask_cloze(text: str) -> str:
    return _CLOZE.sub("［…］", text)


def cloze_warning(text: str) -> str:
    """找出复习时会直接显示的同一答案。只返回原因，不改写用户的填空编号。"""
    answers, hints = set(), set()
    unique = set()
    for match in _CLOZE.finditer(text):
        value, _, hint = match[2].partition("::")
        value = value.strip().casefold()
        unique.add(value)
        answers.add((match[1], value))
        if hint.strip():
            hints.add((match[1], hint.strip().casefold()))
    warnings = []
    if len(answers) > len(unique):
        warnings.append("不同编号有相同答案，复习时会互相提示。")
    if hints & answers:
        warnings.append("提示与同号的填空答案相同。")
    return "".join(warnings)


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
