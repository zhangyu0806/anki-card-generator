"""仅供逐页校对的字符提示，不修订题意，也不改变制卡结果。"""

import re
from unicodedata import normalize

from .qa import ANSWER


_FORMULA = re.compile(r"化学式|分子式|化学方程式|氧化[\u4e00-\u9fff]{1,3}\s*\?|(?:chemical|molecular)\s+formula\b", re.I)
_TEMPERATURE = re.compile(r"温度|气温|常温|摄氏|华氏|沸点|熔点|temperature", re.I)
_ZERO = re.compile(r"(?<![A-Za-z])(?!(?:Q|A)\d+:)[A-Z][a-z]?\d*0")
_DEGREE = re.compile(r"\d[0O。]{1,2}[CF](?![A-Za-z])")
_POINT = re.compile(r"\d(?:\s*[·∙⋅]\s*|\s+\.\s*|\.\s+)\d")


def symbol_checks(text):
    """提示原行供人核实。数字 0、乘点本身也可能正确，不提供一键替换。"""
    checks = {}
    previous = ""
    for number, raw in enumerate(text.splitlines(), 1):
        row = normalize("NFKC", raw).strip()
        compact = "".join(row.split())
        # 仅把紧邻的显式答案和上一行放在同一语境内，不跨段借用题干。
        context = previous + "\n" + row if ANSWER.match(row) else row
        if _FORMULA.search(context) and _ZERO.search(compact):
            checks.setdefault("化学式中可能混淆了数字 0 和字母 O，请核对原页。", []).append(number)
        if _TEMPERATURE.search(context) and _DEGREE.search(compact):
            checks.setdefault("请核对温度数值及度数符号 °，留意数字 0、字母 O 和句号。", []).append(number)
        if _POINT.search(row):
            checks.setdefault("数字间的点号可能是小数点或乘号，请核对原页。", []).append(number)
        previous = row
    return checks
