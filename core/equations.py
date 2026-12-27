"""限于一项四则运算的十进制等式。仅比对数值，不求解或执行输入。"""

from fractions import Fraction
import re


_NUMBER = r"[+-]?[0-9]{1,9}(?:\.[0-9]{1,6})?"
_EQUATION = re.compile(rf"({_NUMBER})(?:([+×xX*÷/-])({_NUMBER}))?=({_NUMBER})[。.]?")


def equation_matches(value, *, exact=False):
    """返回等式是否成立，不支持的写法返回 None。"""
    match = _EQUATION.fullmatch(value.replace("−", "-"))
    if not match:
        return None
    left, op, right, result = match.groups()
    a, c = Fraction(left), Fraction(result)
    if not op:
        return a == c
    b = Fraction(right)
    if op == "+":
        return a + b == c
    if op == "-":
        return a - b == c
    if op in "×xX*":
        return a * b == c
    if not b:
        return False
    if exact:
        return a == b * c
    # 保留按显示位数截断或四舍五入的商，例如 1/3=0.33。
    places = len(result.partition(".")[2])
    return abs(a - b * c) * 10**places < abs(b)


def continues_equation(answer, fragment):
    """只在续行前有运算符且接回首个数后等式精确成立时报告，不拼接答案。"""
    if len(answer) > 24 or len(fragment) > 64:
        return False
    head = "".join(answer.split()).replace("−", "-")
    if not re.fullmatch(_NUMBER, head):
        return False
    tail = "".join(fragment.split()).replace("一", "-").replace("−", "-")
    return (tail.startswith(("+", "-", "×", "x", "X", "*", "÷", "/"))
            and equation_matches(tail, exact=True) is not True and equation_matches(head + tail, exact=True) is True)
