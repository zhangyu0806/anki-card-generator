"""仅供逐页校对的字符提示，不修订题意，也不改变制卡结果。"""

import re
from unicodedata import normalize

from .qa import ANSWER, symbol_rows


_FORMULA = re.compile(r"化学式|分子式|化学方程式|氧化[\u4e00-\u9fff]{1,3}\s*\?|(?:chemical|molecular)\s+formula\b", re.I)
_TEMPERATURE = re.compile(r"温度|温差|气温|常温|低温|高温|摄氏|华氏|沸点|熔点|temperature", re.I)
_ZERO = re.compile(r"(?<![A-Za-z])(?!(?:Q|A)\d+:)[A-Z][a-z]?\d*0")
_DEGREE = re.compile(r"\d[0O。]{1,2}[CF](?![A-Za-z])", re.I)
_POINT = re.compile(r"\d(?:\s*[·∙⋅]\s*|\s+\.\s*|\.\s+)\d")
_MINUS = re.compile(r"(?:^|[=(+×÷*/−-])一\d")
_DECIMAL_COMMA = re.compile(r"(?:[+±−一-]\d+,\d{1,2}|[+±−一-]?\d+,\d{1,2}(?:%|°[CF]|[kcmμ]?m|m/s))", re.I)
_RESISTANCE = re.compile(r"电阻|\bresistance\b", re.I)
_OHM = re.compile(r"\d\s+[0Oo][。.]*$")
_IDENTIFIER = re.compile(r"编号|序列号|批号|型号|订单号|零件号|(?:产品|商品|物料)代码"
                         r"|\b(?:(?:serial|model|part)\s+(?:no|number)|product\s+(?:id|code))\b", re.I)
_INTERRUPTED = re.compile(r"[A-Za-z0-9][\u3400-\u9fff|°][A-Za-z0-9]")


def _mixed_identifier(row, previous, marker) -> bool:
    # 仅检查明确答标后的短编号。单独的汉字前缀、英文字母 O 或 I 都不足以判定有疑点。
    if not marker or not _IDENTIFIER.search(row[:marker.start()] if marker.start() else previous):
        return False
    value = "".join(row[marker.end():].split()).rstrip("。.")
    if not re.fullmatch(r"[A-Za-z0-9_./+#°|\u3400-\u9fff-]{4,64}", value) or not _INTERRUPTED.search(value):
        return False
    return (re.search("[A-Za-z]", value) is not None and re.search("[0-9]", value) is not None
            and len(re.findall(r"[\u3400-\u9fff]", value)) <= 2)


def symbol_checks(text):
    """提示原行供人核实。数字 0、乘点本身也可能正确，不提供一键替换。"""
    checks = {}
    previous = ""
    for row, number in symbol_rows(normalize("NFKC", raw) for raw in text.splitlines()):
        compact = "".join(row.split())
        # 仅把紧邻的显式答案和上一行放在同一语境内，不跨段借用题干。
        marker = ANSWER.search(row)
        context = previous + "\n" + row if marker and marker.start() == 0 else row
        if _FORMULA.search(context) and _ZERO.search(compact):
            checks.setdefault("化学式中可能混淆了数字 0 和字母 O，请核对原页。", []).append(number)
        if _TEMPERATURE.search(context) and _DEGREE.search(compact):
            checks.setdefault("请核对温度数值及度数符号 °，留意数字 0、字母 O 和句号。", []).append(number)
        if _POINT.search(row):
            checks.setdefault("数字间的点号可能是小数点或乘号，请核对原页。", []).append(number)
        # 中文识别常把负号读成汉字「一」。只看明确的答案和等式，避免把日期和序号当算式。
        if marker or "=" in row:
            value = "".join(row[marker.end():].split()) if marker else compact
            if _MINUS.search(value) or ("=" in value and re.search(r"\d一\d", value)):
                checks.setdefault("数字旁的「一」可能是负号或减号，请核对原页。", []).append(number)
            if _DECIMAL_COMMA.fullmatch(value):
                checks.setdefault("数值中的逗号可能是小数点，请核对原页。", []).append(number)
            if _RESISTANCE.search(context) and _OHM.search(row):
                checks.setdefault("电阻单位 Ω 可能被识别成数字 0 或字母 O，请核对原页。", []).append(number)
        if _mixed_identifier(row, previous, marker):
            checks.setdefault("编号中的字母或数字之间出现汉字、竖线或度数符号，请对照原页核对。", []).append(number)
        previous = row
    # 同一行有多道编号题时，每类提示只列一次行号。
    return {reason: list(dict.fromkeys(lines)) for reason, lines in checks.items()}
