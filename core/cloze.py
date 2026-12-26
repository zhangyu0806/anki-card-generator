"""单层 Anki 填空标记，支持同号多空和可选提示。"""

import re


# 单括号和全角标记也需要进入校验，不能把打错的答案当作普通题面。
CLOZE_START = re.compile(r"[{｛]{2}\s*[cｃ]\s*[\d:：]|[{｛]\s*[cｃ]\s*\d+\s*[:：]{2}", re.IGNORECASE)
_CLOZE = re.compile(r"(?<!{){{c([1-9][0-9]{0,2})::((?:(?!{{|}}).)+?)}}(?!})", re.DOTALL)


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
