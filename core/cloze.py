"""单层 Anki 填空标记，支持同号多空和可选提示。"""

import re


CLOZE_START = re.compile(r"{{\s*c\s*[\d:]", re.IGNORECASE)
_CLOZE = re.compile(r"{{c([1-9][0-9]{0,2})::((?:(?!{{|}}).)+?)}}", re.DOTALL)


def cloze_numbers(text: str) -> set:
    """Anki 最多生成 500 号填空。整句含残缺或嵌套标记时拒绝部分解析。"""
    numbers = set()
    remainder = _CLOZE.sub("", text)
    if "{{" in remainder or "}}" in remainder:
        return set()
    for match in _CLOZE.finditer(text):
        number = int(match[1])
        if number > 500 or not match[2].partition("::")[0].strip():
            return set()
        numbers.add(number)
    return numbers


def reveal_cloze(text: str) -> str:
    return _CLOZE.sub(lambda m: m[2].partition("::")[0], text)


def mask_cloze(text: str) -> str:
    return _CLOZE.sub("［…］", text)
