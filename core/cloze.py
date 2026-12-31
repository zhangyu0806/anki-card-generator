"""单层 Anki 填空标记，支持同号多空和可选提示。"""

from bisect import bisect_right
from collections import Counter
from itertools import groupby, product
import re
from unicodedata import normalize

from .plain_text import field_text


def bracketed_label(pattern):
    """扫描件常把【】识别成〖〗或〔〕。只接受成对的标记，保留题面中的其他括号。"""
    forms = (re.escape(left) + r"\s*" + pattern + r"\s*" + re.escape(right)
             for left, right in ("【】", "[]", "〖〗", "〔〕"))
    return "(?:" + "|".join(forms) + r")\s*[:：]?"


# 单括号和全角标记也需要进入校验，不能把打错的答案当作普通题面。
_INVISIBLE = r"\s\u00ad\u061c\u200b-\u200f\u202a-\u202e\u2060\u2066-\u2069\ufeff"
_GAP = f"[{_INVISIBLE}]*"
_VISIBLE = re.compile(f"[^{_INVISIBLE}]")
CLOZE_START = re.compile(
    r"[{｛]" + _GAP + r"[{｛]" + _GAP + r"[cｃ]" + _GAP + r"[\d:：]|"
    r"[{｛]" + _GAP + r"[cｃ]" + _GAP + r"(?:\d" + _GAP + r")+[:：]" + _GAP + r"[:：]", re.IGNORECASE)
_CLOZE = re.compile(r"(?<!{){{c([1-9][0-9]{0,2})::((?:(?!{{|}}).)+?)}}(?!})", re.DOTALL)
BLANK = re.compile(r"(?<![a-zA-Z_＿])[_＿]{3,}(?![a-zA-Z_＿])")
_OLD_EXTRA = re.compile(r"【解析】|(?:^|(?<=[\s。;；.]))(?:解析|解释|Explanation)\s*[:：]", re.IGNORECASE)
CLOZE_EXPLANATION = re.compile(
    bracketed_label("解析") + r"|(?:^|(?<=[\s?？。.!！;；,，}]))(?:解析|解释|Explanation)\s*[:：]",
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
        number = numbers.setdefault(value if previous else _repeat_key(value), len(numbers) + 1)
        parts.extend(("{{c" + str(number) + "::" + value + "}}", tail))
    front = "".join(parts)
    if ("::" in answers or not cloze_numbers(front) or CLOZE_START.search(extra)
            or BLANK.search(answers)):
        raise ValueError("请检查下划线答案，避免混用填空标记或双冒号，编号不能超过 500。")
    return front, extra or reveal_cloze(front)


def previous_blank_fronts(front):
    """还原下划线题的历史分组，供旧包逐条核对题面和背面。"""
    if front.count("{{c") < 2:
        return

    def prior(match):
        key = answer_key(match[2])
        number = numbers.setdefault(key, len(numbers) + 1)
        return "{{c" + str(number) + "::" + match[2] + "}}"

    # 兼容仅忽略大小写、区分基础单位、扩展电能等单位、支持印刷合字的不同历史版本。
    keys = [_answer_key, lambda v: _repeat_key(v, previous=_BASE_RULES),
            lambda v: _repeat_key(v, previous=_ENERGY_RULES)]
    if re.search(r"[/／∕⁄]", front):
        keys.append(lambda v: _repeat_key(v, previous=_PRINTED_RULES))
    plain = _repeat_text(front)
    if re.search(r"[0-9] [0-9]{3}", plain):
        keys.append(lambda v: _repeat_key(v, previous=_FRACTION_RULES))
    # 已能处理三位分组的旧版仍把 V/m 当作普通词。只在完整旧题匹配时沿用旧编号。
    if re.search(r"V ?/", plain, re.I):
        keys.append(lambda v: _repeat_key(v, previous=_GROUPED_RULES))
    if _POWER_NUMBER.search(plain):
        keys.append(lambda v: _repeat_key(v, previous=_FIELD_RULES))
    if "±" in plain:
        keys.append(lambda v: _repeat_key(v, tolerance=False, old_meters=True))
    if _NEW_METER.search(plain):
        keys.append(lambda v: _repeat_key(v, old_meters=True))
    if _CHARGE_MARK.search(plain) and _METER_MARK.search(plain):
        keys.append(lambda v: _repeat_key(v, old_charge=True))
    for answer_key in keys:
        numbers = {}
        old = _CLOZE.sub(prior, front)
        if front != old and len(numbers) <= 500:
            yield old


def cloze_numbers(text: str) -> set:
    """Anki 最多生成 500 号填空。整句含残缺或嵌套标记时拒绝部分解析。"""
    numbers = set()
    remainder = _CLOZE.sub(" ", text)
    if "{{" in remainder or "}}" in remainder or CLOZE_START.search(remainder):
        return set()
    for match in _CLOZE.finditer(text):
        number = int(match[1])
        if number > 500 or not _VISIBLE.search(match[2].partition("::")[0]) or CLOZE_START.search(match[2]):
            return set()
        numbers.add(number)
    return numbers


def single_blank_change(before, after):
    """按出现次序比较已核实的同题空位。只返回一处答案差异，不用新旧编号配对。"""
    old, new = [list(_CLOZE.finditer(text)) for text in (before, after)]
    if len(old) != len(new) or len(old) < 2:
        return
    changes = [i for i, (a, b) in enumerate(zip(old, new)) if a[2] != b[2]]
    if len(changes) == 1:
        i = changes[0]
        return dict(position=i + 1, old_number=old[i][1], new_number=new[i][1],
                    old_answer=old[i][2].partition("::")[0], new_answer=new[i][2].partition("::")[0],
                    old_cards=len({a[1] for a in old}), new_cards=len({b[1] for b in new}))


def cloze_answer_groups(text, *, literal=False):
    answers = {}
    for match in _CLOZE.finditer(text):
        answer = match[2].partition("::")[0].strip()
        answers.setdefault(answer, set()).add(match[1])
    return answers if literal else _comparison_groups(answers)


def _unique_forms(keys):
    """只替换能唯一还原原写法的答案，避免一组排版歧义影响其他空。"""
    counts = Counter(keys.values())
    return {answer: key for answer, key in keys.items() if key and counts[key] == 1}


def _prior_layout_key(answer):
    """上一个索引版本已压缩部分间隔和字宽，但尚未统一读数符号或型号连接符。"""
    plain = " ".join(_LAYOUT_CHAR.sub("", answer).split())
    # 限于字母、数字、印刷连字和词内标点。整段 NFKC 会把上标、圈号等也变成普通数字。
    if _PRINTED.search(plain):
        plain = _IN_WORD.sub(lambda m: "'" if m[0] == "’" else "-", plain.translate(_PRINTED_WORD))
    if _LAYOUT_QUANTITY.fullmatch(plain):
        plain = plain.replace(" ", "")
    return normalize("NFC", plain)


def _layout_key(answer):
    plain = _prior_layout_key(answer)
    if code := _MODEL_CODE.fullmatch(plain):
        return code[1] + "-" + code[2]
    if _LAYOUT_QUANTITY.fullmatch(quantity := plain.translate(_QUANTITY_MARKS)):
        return quantity.replace(" ", "")
    return plain


def _layout_keys(answers):
    return _unique_forms({answer: _layout_key(answer) for answer in answers})


def layout_aliases(front):
    groups = cloze_answer_groups(front, literal=True)
    seen = {}
    for raw, labels in groups.items():
        form = _layout_key(raw)
        # 两种写法都未必是紧排半角，如「−30 °」与「－30 °」。只比较原有的两处。
        key = form if form in groups else seen.setdefault(form, raw)
        if form and raw != key:
            # 只指出本题中需要对照的编号，不把答案或提示带入预览和错误信息。
            first = min(labels - groups[key] or labels, key=int)
            second = min(groups[key] - {first} or groups[key], key=int)
            if _LAYOUT_CHAR.search(raw):
                difference = "有不可见字符"
            elif " ".join(raw.split()) != raw:
                difference = "有连续或特殊空白"
            elif _LAYOUT_QUANTITY.fullmatch(form) and raw.replace(" ", "") != key.replace(" ", ""):
                difference = "有不同的读数符号"
            elif _LAYOUT_QUANTITY.fullmatch(raw):
                difference = "有读数或单位间距"
            elif _MODEL_CODE.fullmatch(form):
                difference = "有不同的型号连接符或字宽"
            elif _PRINTED.search(raw):
                difference = "使用了全角字符、印刷连字或词内标点"
            else:
                difference = "使用了不同的字符组合"
            where = f"c{first} 与 c{second}" if first != second else f"c{first} 内"
            hint = f"{where} 有两处答案只差排版。c{first} {difference}，旧对照可能未区分这两种写法。"
            yield sorted(((raw, labels), (key, groups[key]))), hint


def _comparison_groups(answers, other=()):
    """核对编号时消除复制排版痕迹。不同答案若被折叠为同一项，保留逐字比较。"""
    keys = _layout_keys(answers)
    if other:
        # 另一版同时有这两种写法，不能把保留下来的一项套到被改掉的那一项上。
        keys = {raw: key for raw, key in keys.items() if raw not in other or key not in other}
    return {keys.get(answer, answer): numbers for answer, numbers in answers.items()}


def prior_layout_fronts(front):
    """同一题按旧版的两种方式核对。只有新旧排版规则不一致时才需要优先核对原写法。"""
    groups = cloze_answer_groups(front, literal=True)
    if len(groups) != front.count("{{c") or len(set().union(*groups.values())) != len(groups):
        return
    if not any(raw != _layout_key(raw) for raw in groups):
        return
    yield front
    prior = _replace_answer_keys(front, _unique_forms({raw: _prior_layout_key(raw) for raw in groups}))
    if prior != front:
        yield prior


def distinct_layouts(front, coexist):
    """旧包若同时记录了 New York 和 New  York，改掉前者后仍需保留后者的原写法。"""
    if len(front) > 4096 or front.count("{{c") > 28:
        return set()
    keys = _layout_keys(cloze_answer_groups(front, literal=True))
    return {raw for raw, key in keys.items() if raw != key and coexist({raw, _prior_layout_key(raw), key})}


def layout_front(front, distinct):
    keys = _layout_keys(cloze_answer_groups(front, literal=True))
    return _replace_answer_keys(front, {raw: key for raw, key in keys.items() if raw not in distinct})


def _reading_parts(plain, rules=None):
    """仅比较完整读数，不折叠普通单词的大小写或把上标改成行内数字。"""
    if rules is None and (power := SCIENTIFIC.fullmatch(plain)):
        return _power_key(power), _unit_key(power[3] or "")
    measurement, _, number = rules or _CURRENT_RULES
    if reading := measurement.fullmatch(plain):
        return reading[1].replace(" ", "").replace("−", "-"), _unit_key(reading[2])
    if number.fullmatch(plain):
        return plain.replace(" ", "").replace("−", "-"), ""
    return None


_RAISED = str.maketrans("0123456789+-", "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻")


def _printed_reading(number, unit):
    if "^" in number:
        base, power = number.split("^")
        number = base.replace("×", " × ") + power.translate(_RAISED)
    elif "/" not in number:
        # 旧印刷稿的三位分组，只取一种写法，不枚举各位的间隔。
        number = re.sub(r"^([+±-]?)([0-9]{4,})", lambda m: m[1] + _number_forms(m[2])[-1], number)
    return number.replace("-", "−") + (" " + _TEMPERATURE_FORMS.get(unit, unit) if unit else "")


def _complete_reading(plain, *, paired=False):
    """按整空核对复合单位。普通小数沿用旧的题面排版摘要，避免改变旧编号或下划线分组。"""
    if power := _COMPOUND_POWER.fullmatch(plain):
        return _power_key(power), _repeat_unit_key(power[3])
    if paired and (reading := _COMPOUND_MEASUREMENT.fullmatch(plain)):
        return reading[1].replace(" ", "").replace("−", "-"), _repeat_unit_key(reading[2])
    return _reading_parts(plain)


def _tolerance_parts(plain, *, compound=False):
    """只认完整的标称值、± 和带单位的非负容差。不会推断缺失的单位。"""
    if plain.find("±") > 0:
        value, _, margin = plain.partition("±")
        margin = margin.lstrip()
        if not margin[:1].isdigit():
            return None
        if compound:
            nominal = _complete_reading(value.rstrip(), paired=True)
            extra = _complete_reading(margin, paired=True)
        else:
            nominal, extra = _reading_parts(value.rstrip()), _reading_parts(margin)
        return (nominal, extra) if nominal and extra and extra[1] else None


def _assignment_reading(answer):
    plain = _repeat_text(answer).strip()
    if paired := _tolerance_parts(plain, compound=True):
        return paired
    if nominal := _complete_reading(plain):
        return nominal, None


# 每项依次表示数值与单位之间的写法、± 两侧间隔、百分号前间隔。空元组表示沿用原文。
# 两两组合限制在每空八种（含原文），整题共用同一排版时可多核对几种间隔。
_PAIRED_TOLERANCES = (("",), (" ",), ("printed",), ("micro",), (" ", " ± "), ("", " ± "), (" ", "±"))
_SHARED_TOLERANCES = ((), *_PAIRED_TOLERANCES, ("", " ±"), (" ", "± "), (" ", " ±", " "),
                      (" ", " ± ", " "), ("printed", " ± "))


def _reading_form(parts, style, operator=None, percent_gap=""):
    (number, unit), tolerance = parts
    if style is None:
        # 区别于旧版逐字摘要，防止把旧题中两个不同写法误当成一个答案。
        return "\0" + number + unit + ("±" + "".join(tolerance) if tolerance else "")
    if style == "micro":
        return _reading_form(parts, " ", operator, percent_gap).replace("μ", "µ")
    printed = style == "printed"
    reading = _printed_reading(number, unit) if printed else number + (style if unit else "") + unit
    if not tolerance:
        return reading
    amount, symbol = tolerance
    if symbol in ("%", "‰"):
        suffix = amount + percent_gap + symbol
    else:
        suffix = _printed_reading(amount, symbol) if printed else amount + style + symbol
    return reading + (operator or (" ±" if style else "±")) + suffix


def printed_reading_forms(answer):
    """供补录问答核对同一完整读数的其他写法。不转换单位，不推断缺失的正负号。"""
    if len(answer) > 64 or "\n" in answer or "\r" in answer:
        return
    parts = _assignment_reading(answer)
    if not parts or not parts[0][1]:
        return
    layouts = _SHARED_TOLERANCES if parts[1] else (("",), (" ",), ("printed",), ("micro",))
    forms = {_reading_form(parts, *layout) for layout in layouts if layout}
    forms.add(answer)
    if parts[0][0].startswith("-"):
        forms.update(sign + value[1:] for value in tuple(forms) if value.startswith(("−", "-"))
                     for sign in ("−", "-"))
    for value in sorted(forms):
        if value != answer and _assignment_reading(value) == parts:
            yield value


def _printed_codes(code):
    # 不用减号替代连接符，也不在 0/O 之间猜测。整串或前缀全角时仍要求完整核对。
    prefix, tail = code.groups()
    for mark in "‐‑－–":
        yield prefix + mark + tail
    yield (prefix + "－" + tail).translate(_WIDE_WORD)
    yield prefix.translate(_WIDE_WORD) + "－" + tail


def legacy_code_fronts(text, coexist, complete):
    """早期对照记录原样的型号。每次只尝试整题使用一种连接符或字宽。"""
    if len(text) > 4096 or text.count("{{c") > 28 or not re.search(r"[-‐‑－–]", text):
        return
    layouts, uncertain = {}, set()
    for raw, key in _layout_keys(cloze_answer_groups(text, literal=True)).items():
        if not (code := _MODEL_CODE.fullmatch(key)):
            continue
        forms = list(_printed_codes(code))
        if coexist({raw, key, *forms}):
            uncertain.add(raw)
        for style, value in enumerate(forms):
            layouts.setdefault(style, {})[raw] = value
    yield from _legacy_layouts(text, layouts, uncertain, complete)


def legacy_quantity_fronts(text, coexist, complete):
    """旧索引可能原样保留负号、全角斜杠或乘点。只试整题共用的符号和间距，不逐空组合。"""
    if len(text) > 4096 or text.count("{{c") > 28 or not re.search(r"[°/／·⋅∙]|mWb", text):
        return
    groups = cloze_answer_groups(text, literal=True)
    layouts, separated, uncertain = {}, {}, set()
    # 旧稿里数学负号、全角正负号与半角符号可以混排，正负方向始终不变。
    styles = (("−", "+", "/", "·"), ("－", "+", "/", "·"), ("−", "＋", "/", "·"), ("－", "＋", "/", "·"),
              ("-", "+", "／", "·"), ("－", "＋", "／", "·"), ("-", "+", "/", "⋅"), ("-", "+", "/", "∙"))
    # 三种间距分别对应紧排、数值与单位分开、单位内也留空。历史包可能已去掉部分空格。
    for raw, key in _layout_keys(groups).items():
        if not (quantity := _LAYOUT_QUANTITY.fullmatch(key)):
            continue
        number, unit = quantity.groups()
        separated[raw] = number + " " + unit
        variants = {}
        for style, (minus, plus, slash, dot) in enumerate(styles):
            amount = number.replace("-", minus).replace("+", plus)
            symbol = unit.replace("/", slash).replace("·", dot)
            if amount == number and symbol == unit:
                continue
            spaced = symbol.replace(slash, " " + slash + " ").replace(dot, " " + dot + " ")
            for n, value in enumerate((amount + symbol, amount + " " + symbol, amount + " " + spaced)):
                variants[style, n] = value
        # 旧稿的全角小数点可与正负号一起出现。逐题尝试统一写法，_legacy_layouts 也会核对
        # 只收窄了数字却没收窄小数点的中间版本。不改变正负方向或小数位数。
        if "." in number:
            wide = number.translate(_WIDE_WORD).replace(".", "．")
            for minus in ("-", "−", "－"):
                for plus in ("+", "＋"):
                    amount = wide.replace("-", minus).replace("+", plus)
                    for gap in ("", " "):
                        variants["wide", minus, plus, gap] = amount + gap + unit
        forms = {raw, key, separated[raw], *variants.values()}
        if coexist(forms | {_prior_layout_key(v) for v in forms if "．" in v}):
            uncertain.add(raw)
        for style, value in variants.items():
            layouts.setdefault(style, {})[raw] = value
    yield from _legacy_layouts(text, layouts, uncertain, complete, separated)


def _legacy_layouts(text, layouts, uncertain, complete, separated=None):
    seen = {text}
    for changes in layouts.values():
        # 如「−3.2 V/s、+1.8 V/s」，另一空可能只调整了单位间隔。统一尝试一次，不逐空组合。
        options = [changes]
        if separated and len(separated) > len(changes):
            options.append(separated | changes)
        # 中间版本已压缩「−3.2 V/s」的空格，却原样保留「＋1.8 V/s」。逐题复核当时的记录。
        for option in tuple(options):
            prior = {raw: _prior_layout_key(value) for raw, value in option.items()}
            if prior != option:
                options.append(prior)
        for mapping in options:
            candidate = _replace_answer_keys(text, mapping)
            if candidate in seen:
                continue
            # 存在并列写法或已用完区分它们的预算时，只有整组旧答案完全一致才可使用这些写法。
            if uncertain.intersection(mapping) and not complete(candidate):
                candidate = _replace_answer_keys(text, {k: v for k, v in mapping.items() if k not in uncertain})
            if candidate not in seen:
                seen.add(candidate)
                yield candidate


def _single_printed_answers(text):
    """旧索引可能保留全角字母等原写法。只核对独占一个编号、没有并列等价词的答案。"""
    slots = text.count("{{c")
    if len(text) > 4096 or not 2 <= slots <= 28:
        return
    groups = cloze_answer_groups(text, literal=True)
    occupied = Counter(n for labels in groups.values() for n in labels)
    for raw, key in _layout_keys(groups).items():
        if len(groups[raw]) != 1 or len(key) > 128 or _assignment_reading(raw):
            continue
        label = next(iter(groups[raw]))
        if occupied[label] == 1:
            yield label, raw, key


def mixed_decimal_forms(text):
    """短题中同一行的两处完整读数可能来自不同次补录。只供旧索引核对两空，不生成整题排列。"""
    if text.count("{{c") > 8 or not ("." in text or "．" in text):
        return
    quantities = {}
    for label, _, key in _single_printed_answers(text):
        if (match := _LAYOUT_QUANTITY.fullmatch(key)) and "." in match[1]:
            quantities[label] = match.groups()
    if len(quantities) < 2:
        return
    # 斜杠或乘点的间距只按同一套旧稿排版试。正负方向、数字、小数位数和单位都必须一致。
    for slash, point in (("/", "·"), (" / ", " · "), (" /", " ·"), ("/ ", "· "), ("／", "⋅")):
        variants = {}
        for label, (number, unit) in quantities.items():
            symbol = unit.replace("/", slash).replace("·", point)
            if slash != "/" and symbol == unit:
                continue
            signs = {"-": ("-", "−", "－"), "+": ("+", "＋")}.get(number[0], ("",))
            digits = number.lstrip("+-")
            numbers = (digits, digits.translate(_WIDE_WORD))
            amounts = [s.replace(".", "．") for s in numbers]
            if slash == "/":
                amounts.extend(numbers)
            variants[label] = [sign + amount + gap + symbol for amount in amounts
                               for sign in signs for gap in ("", " ")]
        if len(variants) >= 2:
            yield variants


def single_printed_forms(text):
    slots = text.count("{{c")
    for label, raw, key in _single_printed_answers(text):
        # 一次只试一种整词排版。不会逐个字符、按题序或根据近似拼写猜答案。
        if quantity := _LAYOUT_QUANTITY.fullmatch(key):
            number, unit = quantity.groups()
            forms = [raw, key, number + " " + unit]
            if "/" in unit or "·" in unit:
                for style in (r" \g<0> ", r" \g<0>", r"\g<0> "):
                    expanded = re.sub(r"[/·]", style, unit)
                    forms.extend((number + " " + expanded, number + expanded))
            elif number.startswith(("-", "+")):
                signs = ("−", "－") if number.startswith("-") else ("＋",)
                for sign in signs:
                    forms.extend((sign + key[1:], sign + number[1:] + " " + unit))
        else:
            forms = [raw, key, key.translate(_WIDE_WORD), key.translate(_WIDE_CAPS)]
            if code := _MODEL_CODE.fullmatch(key):
                forms.extend(_printed_codes(code))
            elif "'" in key or "-" in key:
                for dash in "‐‑":
                    forms.append(_IN_PRINT.sub(lambda m: "’" if m[0] == "'" else dash, key))
            if "f" in key or "st" in key:
                forms.append(_LATIN_PAIR.sub(lambda m: _LIGATURE_FOR[m[0]], key))
        # 长题沿用普通读数每空最多四种的预算。短题也不超过含容差读数的八种。
        yield label, list(dict.fromkeys(forms))[:4 if slots > 8 else 8]


def single_reading_forms(text):
    """独占一个编号且只出现一次的读数。普通读数最多四种完整写法，含容差的最多八种。"""
    if len(text) > 4096 or not 2 <= text.count("{{c") <= 28:
        return
    labels = Counter()
    readings = {}
    for match in _CLOZE.finditer(text):
        labels[match[1]] += 1
        answer = match[2].partition("::")[0].strip()
        if parts := _assignment_reading(answer):
            readings.setdefault(parts, []).append((match[1], answer))
    for parts, items in readings.items():
        if len(items) != 1:
            continue
        label, answer = items[0]
        if labels[label] == 1:
            layouts = _PAIRED_TOLERANCES if parts[1] else (("",), (" ",), ("printed",))
            forms = {_reading_form(parts, *layout) for layout in layouts}
            forms.add(answer)
            if not parts[1] and len(forms) < 4 and "μ" in parts[0][1]:
                forms.add(_reading_form(parts, "micro"))
            # 早期紧排稿可能把乘号写作 x。只替换已核实的科学计数乘号，保留系数和有符号的幂。
            if len(forms) < (8 if parts[1] else 4) and "×" in parts[0][0]:
                forms.add(_reading_form(parts, "").replace("×", "x"))
            yield label, sorted(forms)


def cloze_reading_front(text, *, legacy=None, tolerance_style=None, meter_style=None, keep_literal=(),
                        charge_only=False):
    """只用于编号摘要。普通文字、原卡字段和笔记标识都不改。"""
    keys = {}
    pattern = _CHARGE_MARK if charge_only else _NEW_METER
    for answer in cloze_answer_groups(text, literal=True):
        if answer in keep_literal:
            continue
        parts = _assignment_reading(answer)
        if not parts:
            continue
        style = tolerance_style if parts[1] else None
        if meter_style is not None and pattern.search(_repeat_text(answer)):
            style = meter_style
        if style is not None:
            if style:
                keys[answer] = _reading_form(parts, *style)
        else:
            keys[answer] = _reading_form(parts, legacy)
    # 同题并列 12 mV 和 12mV 时，两者各自保留原写法和编号。
    # 其他读数仍能独立比较，避免放过 24 mV、36 mV 紧排后的换号。
    return _replace_answer_keys(text, _unique_forms(keys))


def _replace_answer_keys(text, keys):
    if not keys:
        return text

    def replace(match):
        value, sep, hint = match[2].partition("::")
        return "{{c" + match[1] + "::" + keys.get(value.strip(), value) + sep + hint + "}}"

    return _CLOZE.sub(replace, text)


def legacy_reading_fronts(text, coexist):
    """早期卡包只对已识别的单位消除间隔。每个版本仅试整题共用的写法，不组合枚举。"""
    if len(text) > 4096 or text.count("{{c") > 28:
        return
    seen = {text}
    plain = _repeat_text(text)
    meter = _NEW_METER.search(plain)
    if not meter and "±" not in text:
        return
    # 旧题若曾同时使用紧排和带空格的两种写法，改掉其中一项后不能把另一项套到它的编号上。
    literal = set()
    meter_styles = ((), ("",), (" ",), ("printed",), ("micro",))
    for answer in cloze_answer_groups(text, literal=True):
        if "±" not in answer and not _NEW_METER.search(_repeat_text(answer)):
            continue
        if parts := _assignment_reading(answer):
            layouts = _SHARED_TOLERANCES if parts[1] else meter_styles
            forms = {_reading_form(parts, *style) for style in layouts if style}
            if coexist(forms | {answer}):
                literal.add(answer)
    if meter:
        # 认识 μH 而尚未识别 nC 的旧包只在电荷读数上保留原写法。
        mixed = _CHARGE_MARK.search(plain) and _METER_MARK.search(plain)
        for charge_only in ((True, False) if mixed else (False,)):
            for layout in meter_styles:
                old = cloze_reading_front(text, meter_style=layout, keep_literal=literal, charge_only=charge_only)
                if old not in seen:
                    seen.add(old)
                    yield old
    if "±" in text:
        for layout in _SHARED_TOLERANCES:
            old = cloze_reading_front(text, tolerance_style=layout, meter_style=layout if meter else None,
                                      keep_literal=literal)
            if old not in seen:
                seen.add(old)
                yield old


def moved_cloze_answers(before, after):
    """检查同一答案是否失去原编号又得到其他编号，不依赖空位的出现顺序。"""
    def moved(old, new):
        # 单独增减重复空不算换号。即使还留有一个共同编号，也可能交换了其余编号。
        return any(not old[key].issubset(new[key]) and not new[key].issubset(old[key])
                   for key in old.keys() & new.keys())

    old, new = (cloze_answer_groups(text, literal=True) for text in (before, after))
    if moved(old, new) or moved(_comparison_groups(old, new), _comparison_groups(new, old)):
        return True
    return moved(cloze_answer_groups(cloze_reading_front(before), literal=True),
                 cloze_answer_groups(cloze_reading_front(after), literal=True))


def reordered_cloze_fronts(text):
    """旧卡包只给出整题摘要。用本次材料中的答案核对常见两两交换和循环移位。"""
    matches = list(_CLOZE.finditer(text))
    if not 2 <= len(matches) <= 8 or len({m[1] for m in matches}) == 1:
        return
    answers = [m[2].partition("::")[0] for m in matches]
    parts = []
    offset = 0
    for m, answer in zip(matches, answers):
        parts.append(text[offset:m.start(2)])
        offset = m.start(2) + len(answer)

    def fill(values):
        return "".join(p + v for p, v in zip(parts, values)) + text[offset:]

    for i, m in enumerate(matches):
        for j in range(i):
            if matches[j][1] != m[1] and answers[i] != answers[j]:
                swapped = answers.copy()
                swapped[i], swapped[j] = answers[j], answers[i]
                yield fill(swapped)
    if len(matches) > 2:
        for i in range(1, len(matches)):
            yield fill(answers[i:] + answers[:i])


def cloze_contexts(text):
    """给扫描稿校对提供每处空附近的文字。提示和相邻空不属于这个答案。"""
    start = 0
    for match in _CLOZE.finditer(text):
        before = text[max(start, match.start() - 128):match.start()]
        after = text[match.end():match.end() + 64].partition("{{")[0]
        yield before.strip(), match[2].partition("::")[0].strip(), after.strip()
        start = match.end()


_DIGIT_STYLE = str.maketrans("0123456789⁰¹²³⁴⁵⁶⁷⁸⁹", "#" * 10 + "@" * 10)


def _shared_reading_styles(styles):
    """保留逐位相符的组合，再核对整数位数不同、或小数格式也不同的短读数。"""
    yield from styles.values()
    if not 2 <= len(styles) <= 512:
        return
    # 每个新组合至少合并两种原格式。两轮合计最多增加 len(styles) 组，仍不超过 1024。
    seen = set()
    for pattern in (r"(?<![.#])#+", r"#+(?:\.#+)?"):
        buckets = {}
        for style, entries in styles.items():
            buckets.setdefault(re.sub(pattern, "#", style), []).append(entries)
        for rows in buckets.values():
            if len(rows) < 2:
                continue
            changes = {}
            for row in rows:
                for answer, value in row.items():
                    if changes.setdefault(answer, value) != value:
                        changes[answer] = None
            # 一种原格式已覆盖的答案不再核对。有两个可能的旧值时不能擅选其中一个。
            if len(changes) > max(map(len, rows)) and all(changes.values()):
                key = frozenset(changes.items())
                if key not in seen:
                    seen.add(key)
                    yield changes


def cloze_answer_variants(text, alternatives, *, shared_style=False):
    """逐空、逐组核对。扫描读数可额外核对同一种旧写法，不做候选的排列组合。"""
    groups = {}
    for match in _CLOZE.finditer(text):
        answer = match[2].partition("::")[0]
        groups.setdefault(answer, []).append((match[1], match.start(2)))

    # 例如两处负温度都丢失了度数符号。每种旧写法每个读数只能有一个候选值。
    styles = {} if shared_style and 2 <= len(groups) <= 8 and text.count("{{c") <= 16 else None
    for answer, positions in groups.items():
        # 只动答案本身，保留编号、提示、可见文字与其他读数。每种候选最多多查每个重复编号及整组各一次。
        offsets = [start for _, start in positions]
        repeated = []
        if len(offsets) > 1:
            by_number = {}
            for number, start in positions:
                by_number.setdefault(number, []).append(start)
            batches = [offsets]
            if len(by_number) > 1:
                batches.extend(starts for starts in by_number.values() if len(starts) > 1)
            for starts in batches:
                left = [0] + [start + len(answer) for start in starts]
                repeated.append([text[a:b] for a, b in zip(left, [*starts, len(text)])])
        for value in alternatives(answer):
            if styles is not None and value != answer:
                style = value.translate(_DIGIT_STYLE)
                changes = styles.setdefault(style, {})
                if changes.setdefault(answer, value) != value:
                    changes[answer] = None
                if len(styles) > 1024:
                    styles = None  # 放弃整组额外核对，仍逐空检查。不按集合的遍历顺序取舍。
            for start in offsets:
                yield text[:start] + value + text[start + len(answer):]
            for parts in repeated:
                yield value.join(parts)

    def substitute(match):
        answer, sep, hint = match[2].partition("::")
        return "{{c" + match[1] + "::" + changes.get(answer, answer) + sep + hint + "}}"

    for changes in _shared_reading_styles(styles or {}):
        if len(changes) > 1 and all(changes.values()):
            yield _CLOZE.sub(substitute, text)


def cloze_layout(text):
    """保留每个空的位置、编号和提示。无固定文字的题不能仅凭编号推断是同一道题。"""
    parts = []
    offset = 0
    for match in _CLOZE.finditer(text):
        parts.append(text[offset:match.start()])
        _, sep, hint = match[2].partition("::")
        parts.append((match[1], sep + hint))
        offset = match.end()
    parts.append(text[offset:])
    if offset and any(char.isalnum() for part in parts[::2] for char in part):
        return parts
    return None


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


_SPACING = re.compile(r"[ \t\u00a0\u1680\u2000-\u200a\u202f\u205f\u3000]+")


# 整个答案是常用读数时才允许单位前有无空格。正则也供网页选词使用。
# 忽略大小写只用于辨认格式，比较时保留原符号（如 MW 与 mW）。
_DECIMAL = r"(?:[+±−-] ?)?[0-9]+(?:[.,][0-9]+)?"
# 只核对整空读数的排版，不据此选词、补挖或给未编号的原稿分配新编号。
# 紧排大写型号，连接符后至少三位并含连续数字。排除负数、日期和单字母变量。
_MODEL_CODE = re.compile(r"([A-Z]{2,6})[-‐‑－–]((?=[A-Z0-9]{3})[A-Z]{0,4}[0-9]{2,6}[A-Z]{0,2})")
_MODEL_ECHO = re.compile(_MODEL_CODE.pattern, re.ASCII | re.I)
_QUANTITY_MARKS = str.maketrans("−－＋／⋅∙．", "--+/··.")
_LAYOUT_QUANTITY = re.compile(rf"({_DECIMAL}) ?(°|mmol ?/ ?L|mL ?/ ?min|V ?/ ?s|mWb|N ?· ?m)")
_FRACTION_READING = r"(?:[+±−-] ?)?[0-9]+(?:[.,][0-9]+| ?/ ?[0-9]+)?"
# 印刷数字仅接受整数部分按三位分组。小数点、逗号和分数线仍按原文区分。
_READING = r"(?:[+±−-] ?)?(?:[0-9]+(?:[.,][0-9]+| ?/ ?[0-9]+)?|[0-9]{1,3}(?: [0-9]{3})+(?:[.,][0-9]+)?)"
_BASE = (r"[kcdmμu]?m(?: ?[²³]|[23])?|km ?/ ?h|m ?/ ?s(?: ?²|2)?|"
         r"[kmμu]?g(?: ?/ ?(?:[kcdmμu]?m(?: ?³|3)|[mμu]?[Ll]))?|[kMmμu]?[AVWΩ]|[kMGm]?Hz|[mμu]?[Ll]|"
         r"[kMm]?Pa|dB|[mμu]?s|min|h|° ?[CF]|℃|℉|%|‰")
# 电能、电荷、能量、力、电容、单位面积功率和带前缀的数据单位。
_ENERGY = (rf"(?:{_BASE}|[kMGmμu]?[WA](?: ?[·⋅∙] ?| )?h|[kMGmμun]?[JNF]|"
           r"[kMGmμu]?W ?/ ?[kcmμu]?m(?: ?²|2)|"
           r"[kMGT](?:i?B(?: ?/ ?s|ps)?|bit(?: ?/ ?s)?))")
_PRINTED_UNIT = rf"(?:{_ENERGY}|[fn]m(?: ?[²³]|[23])?|[pn][AVWs]|pF|G[AVWΩ]|GPa|THz)"
_FIELD_UNIT = rf"(?:{_PRINTED_UNIT}|[pnμumkMG]?V ?/ ?[μumckn]?m)"
_METER = r"(?:[pnμumk]H|dBm)"
_METER_MARK = re.compile(rf"(?<![A-Za-z]){_METER}(?![A-Za-z])", re.I)
# 电荷单位严格区分大小写。避免把 PC、nc 或带度数符号的 °C 当作 pC、nC 或 C。
_CHARGE = r"[pnuµμmk]?C"
_STRICT_CHARGE = rf"(?-i:{_CHARGE})(?!\+\+|#)"
_CHARGE_MARK = re.compile(rf"(?<![A-Za-z°])(?<!° ){_STRICT_CHARGE}(?![A-Za-z])")
_NEW_METER = re.compile(rf"{_METER_MARK.pattern}|{_CHARGE_MARK.pattern}", re.I)
_UNIT = rf"(?:{_FIELD_UNIT}|{_METER}|{_STRICT_CHARGE})"


def _unit_rules(pattern, number=_DECIMAL):
    return re.compile(f"({number}) ?({pattern})", re.I), re.compile(pattern, re.I), re.compile(number)


_BASE_RULES = _unit_rules(_BASE)
_ENERGY_RULES = _unit_rules(_ENERGY)
_PRINTED_RULES = _unit_rules(_PRINTED_UNIT)
_FRACTION_RULES = _unit_rules(_PRINTED_UNIT, _FRACTION_READING)
_GROUPED_RULES = _unit_rules(_PRINTED_UNIT, _READING)
_FIELD_RULES = _unit_rules(_FIELD_UNIT, _READING)
_CURRENT_RULES = MEASUREMENT, UNIT, READING = _unit_rules(_UNIT, _READING)
# 补挖和选词只比较完整读数。不能让新单位改变旧卡摘要、空外单位或容差的解析。
_EXTRA_UNIT = r"(?:°|mmol ?/ ?L|mL ?/ ?min|V ?/ ?s|mWb|N ?[·⋅∙] ?m)"
_EXTRA_UNIT_MARK = re.compile(_EXTRA_UNIT, re.I)
_REPEAT_UNITS = rf"(?:{_UNIT}|{_EXTRA_UNIT})"
_REPEAT_MEASUREMENT, _REPEAT_UNIT, _ = _unit_rules(_REPEAT_UNITS, _READING)
# 必须明确写出十的幂。1003 等扁平数字不能推断成 10⁻³。
_TEN = (r"((?:[+±−-] ?)?(?:[0-9]+(?:[.,][0-9]+)? ?[×xX] ?)?10) ?"
        r"([⁺⁻]?[⁰¹²³⁴⁵⁶⁷⁸⁹]+|\^ ?(?:[+−-] ?)?[0-9]+)")
_POWER_NUMBER = re.compile(r"(?<![0-9])" + _TEN)
SCIENTIFIC = re.compile(rf"{_TEN}(?: ?({_UNIT}))?", re.I)
# 预筛也用于折叠大小写的跨空文字。比对时保留单位原文和大小写。
_COMPOUND_POWER = re.compile(rf"{_TEN} ?({_EXTRA_UNIT})", re.I)
_COMPOUND_MEASUREMENT = re.compile(rf"({_READING}) ?({_EXTRA_UNIT})", re.I)


def _repeat_power(value):
    return SCIENTIFIC.fullmatch(value) or _COMPOUND_POWER.fullmatch(value)


def browser_reading_patterns():
    """浏览器分开核对大小写，兼容不支持局部正则标志的引擎。"""
    def pattern(regex):
        return regex.pattern.replace(_STRICT_CHARGE, _CHARGE)

    return dict(measurement=pattern(MEASUREMENT), unit=pattern(UNIT), reading=READING.pattern,
                scientific=pattern(SCIENTIFIC), compound_power=_COMPOUND_POWER.pattern,
                strict_unit=_CHARGE, extra_unit=_EXTRA_UNIT,
                model_code=_MODEL_CODE.pattern)


_TEMPERATURE_FORMS = {"℃": "°C", "°C": "℃", "℉": "°F", "°F": "℉"}
_NUMBER_START = r"(?<![A-Za-z0-9_+±−.-])(?<![0-9],)"
_GAP = f"(?:{_SPACING.pattern})?"
# 幂次、乘点和除号后的单位属于同一读数。只检查边界，不换算单位，不跨行。
_POWER = rf"(?:[⁺⁻+−-]?[⁰¹²³⁴⁵⁶⁷⁸⁹]|(?:\^|\*\*){_GAP}(?:[(\x7b]{_GAP})?(?:[+−-]{_GAP})?[0-9])"
_UNIT_TAIL = rf"(?:{_POWER}|[/·⋅∙×*]{_GAP}(?:\({_GAP})?[A-Za-zµμΩ°])"
_PRODUCT = re.compile(rf"{_SPACING.pattern}([A-Za-zµμΩ]{{1,4}}){_GAP}{_UNIT_TAIL}")
_NUMBER_TAIL = re.compile(rf"{_GAP}(?:/{_GAP}(?:[+±−-]{_GAP})?[0-9]|[×·⋅∙*xX]{_GAP}10{_GAP}{_POWER})"
                          rf"|{_SPACING.pattern}[0-9]+{_GAP}/{_GAP}[0-9]")
_TRIPLET = re.compile(r"[0-9]{3}(?![0-9])")
_NEXT_TRIPLET = re.compile(_SPACING.pattern + _TRIPLET.pattern)
_FRACTION_START = re.compile(rf"[0-9]+{_GAP}/")
_UNIT_END = rf"(?![A-Za-z0-9_µμΩ]|{_GAP}{_UNIT_TAIL})"
_OUTSIDE_UNIT = re.compile(rf" ?(?P<unit>{_UNIT}){_UNIT_END}(?=$|[\s，,。.;；、!?！？()（）与和及或至])")
# 可见题面已折叠行内空格。先查实际出现的完整容差，避免枚举两边的数字与单位写法。
# 不能从三位分组中间反复扫描余下数字。四位年份后的独立读数仍可匹配。
_GROUP_START = r"(?:(?<![0-9] )|(?<=[0-9]{4} )|(?![0-9]{3} ))"
_TOLERANCE = re.compile(rf"{_NUMBER_START}{_GROUP_START}(?:{_TEN}|{_READING})(?: ?{_REPEAT_UNITS})? ?± ?"
                        rf"(?=[0-9])(?:{_TEN}|{_READING}) ?{_REPEAT_UNITS}{_UNIT_END}", re.I)


# 只在比较时展开全角 ASCII、印刷连字、常用单位合字并统一英文词内标点。
_LIGATURES = {c: normalize("NFKC", c) for c in "ﬀﬁﬂﬃﬄﬅﬆ"}
# 只展开已支持且写法明确的单位合字。NFKC 会把 ㎡ 变成 m2，丢掉上标边界。
PRINTED_UNITS = {
    "㎀": "pA", "㎁": "nA", "㎂": "μA", "㎃": "mA", "㎄": "kA", "㎅": "KB", "㎆": "MB", "㎇": "GB",
    "㎊": "pF", "㎋": "nF", "㎌": "μF", "㎍": "μg", "㎎": "mg", "㎏": "kg", "㎐": "Hz", "㎑": "kHz",
    "㎒": "MHz", "㎓": "GHz", "㎔": "THz", "㎙": "fm", "㎚": "nm", "㎛": "μm", "㎜": "mm", "㎝": "cm",
    "㎞": "km", "㎟": "mm²", "㎠": "cm²", "㎡": "m²", "㎢": "km²", "㎣": "mm³", "㎤": "cm³",
    "㎥": "m³", "㎦": "km³", "㎧": "m/s", "㎨": "m/s²", "㎩": "Pa", "㎪": "kPa", "㎫": "MPa", "㎬": "GPa",
    "㎰": "ps", "㎱": "ns", "㎲": "μs", "㎳": "ms", "㎴": "pV", "㎵": "nV", "㎶": "μV", "㎷": "mV",
    "㎸": "kV", "㎹": "MV", "㎺": "pW", "㎻": "nW", "㎼": "μW", "㎽": "mW", "㎾": "kW", "㎿": "MW",
    "㏀": "kΩ", "㏁": "MΩ", "㏈": "dB",
}
_SQUARE = re.compile("[" + "".join(PRINTED_UNITS) + "]")
_EXPANSIONS = {**_LIGATURES, **PRINTED_UNITS}
_PRINTED = re.compile(r"[\uff01-\uff5e\ufb00-\ufb06’‐‑]")
_PLAIN = {code: code - 0xfee0 for code in range(0xff01, 0xff5f)}
_PLAIN.update(str.maketrans(_LIGATURES))
_WIDE_WORD = {ord(c): ord(c) + 0xfee0 for c in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"}
_WIDE_CAPS = {c: wide for c, wide in _WIDE_WORD.items() if chr(c).isupper()}
_PRINTED_WORD = {wide: ascii_code for ascii_code, wide in _WIDE_WORD.items()}
_PRINTED_WORD.update(str.maketrans(_LIGATURES))
_IN_WORD = re.compile(r"(?<=[A-Za-z])[’‐‑](?=[A-Za-z])")
_IN_PRINT = re.compile(r"(?<=[A-Za-z])['-](?=[A-Za-z])")
_LIGATURE_FOR = {word: mark for mark, word in _LIGATURES.items()}
_LATIN_PAIR = re.compile("|".join(sorted(_LIGATURE_FOR, key=len, reverse=True)))


# 只在比较时忽略排版和双向文字控制字符。保留表情和其他文字中的连接符 U+200C、U+200D。
_LAYOUT = ("\u00ad\u200b\u2060\ufeff\u061c\u200e\u200f"
           "\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")
_LAYOUT_CHAR = re.compile("[" + _LAYOUT + "]")


def _search_text(text, *, previous=None):
    if _LAYOUT_CHAR.search(text):
        text = normalize("NFC", _LAYOUT_CHAR.sub("", text))
    if _PRINTED.search(text):
        text = _IN_WORD.sub(lambda m: "'" if m[0] == "’" else "-", text.translate(_PLAIN))
    if previous in (None, _PRINTED_RULES, _FRACTION_RULES, _GROUPED_RULES, _FIELD_RULES) and _SQUARE.search(text):
        text = _SQUARE.sub(lambda m: PRINTED_UNITS[m[0]], text)
    if previous in (None, _FRACTION_RULES, _GROUPED_RULES, _FIELD_RULES):
        text = text.replace("∕", "/").replace("⁄", "/")
    return text


def _repeat_text(text, *, previous=None):
    return _SPACING.sub(" ", _search_text(text, previous=previous))


def _source_offsets(text, plain):
    # 连字或单位合字展开后的多个字符指回同一个原文位置。
    offsets = [i for i, c in enumerate(text) if c not in _LAYOUT for _ in _EXPANSIONS.get(c, c)]
    if len(offsets) == len(plain):
        return offsets, offsets
    # 零宽空格可能正好隔开字母和重音符。用分解后的码点数对齐合成字与原文。
    positions = [i for i in offsets for _ in normalize("NFD", text[i])]
    first, last = [], []
    pos = 0
    for char in plain:
        first.append(positions[pos])
        pos += len(normalize("NFD", char))
        last.append(positions[pos - 1])
    return first, last


def _repeat_matches(pattern, text, after_blank=False):
    """返回原文位置。符号后有空格时，区分「− 3」和「5 − 3」。"""
    plain = _search_text(text)
    # 去除排版字符和展开合字可能恰好抵消，长度相同也要对齐原文。
    offsets = _source_offsets(text, plain) if len(plain) != len(text) or _LAYOUT_CHAR.search(text) else None

    def previous(pos):
        while pos and _SPACING.fullmatch(plain[pos - 1]):
            pos -= 1
        return pos - 1

    def operator(sign):
        left = previous(sign)
        if left < 0:
            return after_blank
        # x − 3 是算式，Length − 3 m 等标签后的符号仍随读数处理。
        letter = re.fullmatch("[A-Za-z]", plain[left])
        return plain[left].isdigit() or plain[left] in ")+±−-" or (
            letter and not re.fullmatch("[A-Za-z]", plain[max(0, left - 1):left]))

    def inside_number(start, end):
        # 不能从 1/3 m 截取 3 m，或从 3 × 10² 截取 3。保留普通四则运算中的独立读数。
        if plain[end - 1].isdecimal() and _NUMBER_TAIL.match(plain, end):
            return True
        left = previous(start)
        if left >= 0 and plain[left] in "×·⋅∙*xX" and plain.startswith("10", start):
            factor = previous(left)
            if factor >= 0 and plain[factor].isdecimal() and _POWER_NUMBER.match(_repeat_text(plain[start:end])):
                return True  # 5 × 10⁻³ 里的幂不能单独补成 10⁻³。
        # 避免从 3 100 m 截取 3 或 100 m。四位年份后的独立读数如 2026 100m 仍可匹配。
        if (plain[end - 1].isdecimal() and _NEXT_TRIPLET.match(plain, end)
                and (end < 4 or not plain[end - 4:end].isdecimal())):
            return True
        if left >= 0 and plain[left].isdecimal():
            if _FRACTION_START.match(plain, start, end):
                return True  # 2 1/3 中的分数部分。
            if _TRIPLET.match(plain, start) and (left < 3 or not plain[left - 3:left + 1].isdecimal()):
                return True
        if left >= 0 and plain[left] == "/":
            top = previous(left)
            return top >= 0 and plain[top].isdecimal()
        if left >= 0 and plain[left] in "({":
            left = previous(left)
        return left >= 0 and (plain[left] == "^" or plain.endswith("**", 0, left + 1))

    def inside_unit(start):
        # 可接在 3MW、3.5MW 的数值后，但不从型号 X3MW 或 kg/m³ 的分母中截取单位。
        if plain[start - 1].isdecimal():
            left = start
            while left and plain[left - 1].isdecimal():
                left -= 1
            if left > 1 and plain[left - 1] in ".," and plain[left - 2].isdecimal():
                left -= 1
                while left and plain[left - 1].isdecimal():
                    left -= 1
            return left > 0 and bool(re.fullmatch("[A-Za-z_]", plain[left - 1]))
        op = previous(start)
        if plain[start] in "CFcf" and op >= 0 and plain[op] == "°":
            return True  # 不把有空格的 ° C 或 ° F 拆成独立单位。
        if plain[start] in "hH" and op >= 0 and plain[op] in "WwAa":
            # 不能把 kW h 中的 h 单独当作小时。排除以 a 结尾的普通单词。
            left = op
            while left and re.fullmatch(r"[A-Za-zµμ]", plain[left - 1]):
                left -= 1
            if UNIT.fullmatch(plain[left:op + 1]):
                return True
        if op < 0 or plain[op] not in "/·⋅∙×*":
            return False
        end = previous(op) + 1
        left = end
        while left and re.fullmatch(r"[A-Za-zµμΩ°%²³]", plain[left - 1]):
            left -= 1
        return end - left == 1 or bool(UNIT.fullmatch(plain[left:end]))

    def full_reading(value):
        return (_REPEAT_MEASUREMENT.fullmatch(value) or _repeat_power(value)
                or READING.fullmatch(value) or _tolerance_parts(value, compound=True))

    pos = 0
    while match := pattern.search(plain, pos):
        start = match.start()
        pos = match.end()
        if plain[start].isdigit() and start and _SPACING.fullmatch(plain[start - 1]):
            sign = previous(start)
            if sign >= 0 and plain[sign] in "+±−-" and not operator(sign):
                value = _repeat_text(match[0])
                if full_reading(value):
                    continue
        elif (plain[start] in "+±−-" and pos > start + 1 and _SPACING.fullmatch(plain[start + 1])
              and operator(start) and re.match(r"[+±−-] [0-9]", _repeat_text(match[0]))):
            # 跳过算符，再检查它右边的数值是否也是答案。
            pos = start + 1
            continue
        if plain[start].isdecimal() or plain[start] in "+±−-":
            if inside_number(start, pos):
                value = _repeat_text(match[0])
                if full_reading(value):
                    continue
        elif start and _REPEAT_UNIT.fullmatch(_repeat_text(match[0])) and inside_unit(start):
            continue
        # 读数后的另一个单位带幂次或除号时，视为完整复合单位，例如 3 m s⁻¹、3 kg m/s²。
        if (product := _PRODUCT.match(plain, pos)) and UNIT.fullmatch(product[1]):
            value = _repeat_text(match[0])
            if (_REPEAT_UNIT.fullmatch(value) or _REPEAT_MEASUREMENT.fullmatch(value)
                    or _repeat_power(value) or _tolerance_parts(value, compound=True)):
                continue
        if offsets is None:
            yield start, pos
        else:
            first, last = offsets
            # 单独挖「²」或「/」不能吞掉包含它的整个 ㎡ 或 ㎧。
            if ((start and first[start] == last[start - 1])
                    or (pos < len(plain) and first[pos] == last[pos - 1])):
                continue
            yield first[start], last[pos - 1] + 1


def _replace_repeats(pattern, text, replace, after_blank):
    parts = []
    start = 0
    for left, right in _repeat_matches(pattern, text, after_blank):
        parts.append(text[start:left])
        parts.append(replace(text[left:right]))
        start = right
    parts.append(text[start:])
    return "".join(parts)


def _unit_key(unit):
    unit = unit.replace(" ", "").replace("µ", "μ").replace("℃", "°C").replace("℉", "°F")
    return re.sub(r"(?<=[WA])[·⋅∙](?=h$)", "", unit, flags=re.I)


def _power_key(match):
    base = match[1].replace(" ", "").replace("−", "-").replace("X", "×").replace("x", "×")
    power = normalize("NFKC", match[2]).lstrip("^").replace(" ", "").replace("−", "-")
    return base + "^" + power


def _power_spellings(plain):
    # 每个题面只扫描一次，避免穷举正负号、乘号、指数与单位空格的组合。
    forms = {}
    if "10" in plain:
        for match in _POWER_NUMBER.finditer(plain):
            key = _power_key(match)
            forms.setdefault(key, set()).add(match[0])
            # 5 − 10⁻³ 的减号可能是算符。是否属于读数由原文边界判断。
            if key[0] in "+±-":
                forms.setdefault(key[1:], set()).add(match[0][1:].lstrip(" "))
    return forms


def _repeat_key(value, *, previous=None, tolerance=True, old_meters=False, old_charge=False, echo=False):
    # 仅为下划线题分组和查重。用户明确写出的编号一律保留。
    value = _repeat_text(value, previous=previous).strip()
    if (old_meters and _NEW_METER.search(value)) or (old_charge and _CHARGE_MARK.search(value)):
        return _answer_key(value)
    if previous is None and tolerance and (parts := _tolerance_parts(value, compound=echo)):
        return "".join(parts[0]) + "±" + "".join(parts[1])
    if parts := _reading_parts(value, previous):
        return "".join(parts)
    # 题面查重和主动补挖不改变已有下划线题的自动编号，避免下次改答时错配。
    if echo:
        if power := _COMPOUND_POWER.fullmatch(value):
            return _power_key(power) + _repeat_unit_key(power[3])
        if code := _MODEL_ECHO.fullmatch(value):
            return code[1] + "-" + code[2]
        if hit := _REPEAT_MEASUREMENT.fullmatch(value):
            return hit[1].replace(" ", "").replace("−", "-") + _repeat_unit_key(hit[2])
        if _EXTRA_UNIT_MARK.fullmatch(value):
            return _repeat_unit_key(value)
    _, unit, _ = previous or _CURRENT_RULES
    if unit.fullmatch(value):
        return _unit_key(value)
    return _answer_key(value)


def _number_forms(value):
    prefixes = ("",)
    if value and value[0] in "+±−-":
        signs = "-−" if value[0] in "-−" else value[0]
        prefixes = tuple(sign + gap for sign in signs for gap in ("", " "))
        value = value[1:].lstrip(" ")
    if "/" in value:
        top, bottom = value.replace(" ", "").split("/")
        return tuple(p + top + bar + bottom for p in prefixes for bar in ("/", " /", "/ ", " / "))
    compact = value.replace(" ", "")
    whole = re.match(r"[0-9]+", compact)[0]
    if len(whole) <= 3:
        return tuple(p + compact for p in prefixes)
    first = (len(whole) - 1) % 3 + 1
    groups = " ".join(whole[i:i + 3] for i in range(first, len(whole), 3))
    grouped = whole[:first] + " " + groups + compact[len(whole):]
    return tuple(p + form for p in prefixes for form in (compact, grouped))


def _micro_forms(unit):
    if unit.startswith(("µ", "μ")):
        return ("µ" + unit[1:], "μ" + unit[1:])
    return (unit,)


def _tolerance_spellings(plain, *, folded=False):
    forms = {}
    if "±" in plain:
        for match in _TOLERANCE.finditer(plain):
            reading = match[0]
            key = _repeat_key(reading, echo=True)
            if folded:
                key = key.casefold()
            forms.setdefault(key, set()).add(reading)
            if key[0] in "+-":
                # 如「5 − 12 V ±1%」，是否为减号仍由原文位置判断。
                forms.setdefault(key[1:], set()).add(reading[1:].lstrip(" "))
    return forms


def _repeat_forms(value, powers, tolerances, visible=None):
    value = _repeat_text(value).strip()
    if code := _MODEL_ECHO.fullmatch(value):
        # 全角横线已转为半角。这里只尝试连接符，不替换数学负号、字母或数字。
        return tuple(code[1] + dash + code[2] for dash in "-‐‑–")
    if _tolerance_parts(value, compound=True):
        key = _repeat_key(value, echo=True)
        return tolerances.get(key if visible is not None else key.casefold(), ())
    if power := _repeat_power(value):
        numbers = powers.get(_power_key(power), ())
        unit = power[3]
        if not unit or not numbers:
            return numbers
    elif reading := _REPEAT_MEASUREMENT.fullmatch(value):
        numbers, unit = _number_forms(reading[1]), reading[2]
    elif _REPEAT_UNIT.fullmatch(value):
        return tuple(_unit_forms(value.replace(" ", "")))
    else:
        return _number_forms(value) if READING.fullmatch(value) else (value,)
    units = _unit_forms(unit.replace(" ", ""))
    if visible is not None and len(numbers) * len(units) > 4:
        # 带符号的分数和复合单位有上百种写法。先分别筛选，避免每一对组合都扫描整篇。
        numbers = [n for n in numbers if n in visible]
        if not numbers:
            return ()
        units = [u for u in units if u in visible]
    return tuple(n + gap + variant for n in numbers for gap in ("", " ") for variant in units)


def prior_unit_blanks(text, back):
    """旧版可能把 ___mA 当成文字，只剩一处可填，或整题按问答制卡。只供核对完整旧笔记。"""
    if len(text) + len(back) > 1024 or not 1 <= text.count("{{c") <= 4:
        return
    marks = list(_CLOZE.finditer(text))
    if not marks or "___" in text:
        return
    values, tails = [], []
    for i, mark in enumerate(marks):
        unit = _OUTSIDE_UNIT.match(text, mark.end())
        value = mark[2]
        parts = len(value) <= 64 and _reading_parts(_repeat_text(value))
        if (not unit or not re.match(r" [a-zA-Z]", unit[0])
                or not parts or parts[1]):
            return
        values.append(value)
        end = marks[i + 1].start() if i + 1 < len(marks) else len(text)
        tails.append(text[mark.end():end])

    # 只试全部漏空、或恰好保留一空的旧解析。每种分隔符最多五种题面，不逐空组合。
    prefix = text[:marks[0].start()]
    tight = ["___" + tail[1:] for tail in tails]
    repeat = reveal_cloze(text) == back
    separators = ("、", "、 ", "，", ",", ", ", "；", ";", "; ") if len(values) > 1 else ("",)
    for sep in separators:
        answer = sep.join(values)
        if repeat:
            yield "qa", (prefix + "".join(tight), answer)
        if len(values) > 1:
            for i, tail in enumerate(tails):
                front = prefix + "".join(tight[:i]) + "{{c1::" + answer + "}}" + tail + "".join(tight[i + 1:])
                yield "cloze", (front, reveal_cloze(front) if repeat else back)


def _numeric_unit_spans(text):
    if len(text) > 1024 or text.count("{{c") > 16:
        return []
    spans = []
    for blank in _CLOZE.finditer(text):
        suffix = _OUTSIDE_UNIT.match(text, blank.end())
        if not suffix:
            continue
        value = blank[2].partition("::")[0].strip()
        parts = len(value) <= 64 and _reading_parts(_repeat_text(value))
        if parts and not parts[1]:
            spans.append(suffix)
    return spans


def cloze_unit_layout(text, *, multiple=False):
    """用核实过的整份题答比较混排，只忽略空外单位前和斜线两侧的一格。"""
    spans = _numeric_unit_spans(text)
    if multiple and len(spans) < 2:
        return
    offset, pieces = 0, []
    for m in spans:
        pieces.extend((text[offset:m.start()], re.sub(r" ?/ ?", "/", m["unit"])))
        offset = m.end()
    if pieces:
        return "".join(pieces) + text[offset:]


def cloze_unit_spacing_variants(text):
    """只试算数字空外紧接的完整单位。单独核对每处，再试统一排版，不组合各空的候选。"""
    spans = _numeric_unit_spans(text)
    if not spans:
        return
    # 保留符号、前缀与大小写，只试单位前及斜线两侧的空格。16 空至多 16 × 7 + 8 种。
    slashes = ("/", " /", "/ ", " / ") if any("/" in m["unit"] for m in spans) else ("/",)
    if len(slashes) == 1 and len({m[0].startswith(" ") for m in spans}) > 1:
        # 交替留空的题可能恰好整组反过来。只多核对一个完整题面。
        offset, pieces = 0, []
        for m in spans:
            gap = "" if m[0].startswith(" ") else " "
            pieces.extend((text[offset:m.start()], gap + m["unit"]))
            offset = m.end()
        yield "".join(pieces) + text[offset:]
    seen = set()
    for gap in ("", " "):
        for slash in slashes:
            offset, pieces = 0, []
            for match in spans:
                replacement = gap + re.sub(r" ?/ ?", slash, match["unit"])
                if replacement == match[0]:
                    continue
                key = match.start(), replacement
                if key not in seen:
                    seen.add(key)
                    yield text[:match.start()] + replacement + text[match.end():]
                pieces.extend((text[offset:match.start()], replacement))
                offset = match.end()
            if len(pieces) > 2:
                yield "".join(pieces) + text[offset:]


_BETWEEN_READINGS = re.compile(r"[,，] ?(?=[^\W\d_]|\{\{c)")


def cloze_pair_layout_variants(text):
    """只试算两处完整数字空的单位间距、单位后的逗号和旧题省略的句号。最多 32 种。"""
    if len(text) > 1024 or text.count("{{c") != 2:
        return
    spans = _numeric_unit_spans(text)
    if len(spans) != 2:
        return
    left, right = spans
    end = text[right.end():]
    if end not in ("", "。"):
        return
    mark = _BETWEEN_READINGS.match(text, left.end())
    if not mark and not end:
        return
    separator = mark[0] if mark else ""
    middle = text[left.end() + len(separator):right.start()]
    # 不改答案、提示、编号或单位内部写法。没看到句号时不替用户补上。
    commas = (",", ", ", "，", "， ") if mark else ("",)
    for comma, period in product(commas, ("。", "") if end else ("",)):
        if comma == separator and period == end:
            continue
        for first, second in product(("", " "), repeat=2):
            prefix = first + left["unit"]
            suffix = second + right["unit"]
            if comma != separator:
                kind = "reading_comma"
            elif prefix != left[0] or suffix != right[0]:
                kind = "unit_spacing_period"
            else:
                kind = "cloze_period"
            yield text[:left.start()] + prefix + comma + middle + suffix + period, kind


def cloze_spacing_details(text, prior, *, verified):
    """只说明空位和间距。核实过整份旧稿时，另给编辑器可撤销的空格操作，不返回题答。"""
    positions, changes, units = Counter(), [], []
    for now, old in zip(_CLOZE.finditer(text), _CLOZE.finditer(prior)):
        positions[now[1]] += 1
        current = _OUTSIDE_UNIT.match(text, now.end())
        previous = _OUTSIDE_UNIT.match(prior, old.end())
        if not current or not previous:
            continue
        parts = [f"c{now[1]} 第 {positions[now[1]]} 处"]
        comma = _BETWEEN_READINGS.match(text, current.end())
        before = _BETWEEN_READINGS.match(prior, previous.end())
        if comma and before and comma[0] != before[0]:
            parts.append("单位后用" + ("全角逗号" if before[0][0] == "，" else "半角逗号"))
            parts.append("逗号后留一格" if before[0].endswith(" ") else "逗号后不留空格")
        elif current[0] == previous[0]:
            continue
        if current[0].startswith(" ") != previous[0].startswith(" "):
            parts.append("单位前留一格" if previous[0].startswith(" ") else "单位前不留空格")
        if "/" in previous["unit"] and previous["unit"] != current["unit"]:
            left, _, right = previous["unit"].partition("/")
            spaces = {(True, True): "两侧各留一格", (True, False): "仅左侧留一格",
                      (False, True): "仅右侧留一格", (False, False): "两侧不留空格"}
            parts.append("斜线" + spaces[left.endswith(" "), right.startswith(" ")])
        changes.append("，".join(parts))
        if verified and current[0].replace(" ", "") == previous[0].replace(" ", ""):
            # 按 Unicode 字符计数，不能把含扩展汉字的题面当成 UTF-16 下标。
            units.append([current.start(), len(current[0]), [i for i, ch in enumerate(previous[0]) if ch == " "]])
    summary = changes[:3]
    if len(changes) > 3:
        summary.append(f"另有 {len(changes) - 3} 处需逐空核对")
    period = prior.endswith("。") and not text.endswith("。")
    if period:
        summary.append("句末保留「。」")
    elif text.endswith("。") and not prior.endswith("。"):
        summary.append("句末不带「。」")
    result = {"spacing": "。".join(summary)}
    review = {}
    if len(changes) > 3:
        review["more"] = changes[3:]
    if units and len(units) == len(changes):
        review.update(units=units, period=period)
    if review:
        result["spacing_review"] = review
    return result


def _repeat_unit_key(unit):
    return unit.replace(" ", "").replace("⋅", "·").replace("∙", "·")


def _unit_forms(unit):
    # 扫描件会把 m/s 切成 m/ s。只在已识别的复合单位内允许斜线两侧有空格。
    # 只对已识别的单位枚举等价字形，保留微、毫、兆等前缀的区别。
    if "/" in unit:
        first, last = unit.split("/")
        units = [a + gap + b for a in _micro_forms(first) for b in _micro_forms(last)
                 for gap in ("/", "/ ", " /", " / ")]
    elif re.search(r"[WA][·⋅∙]?h$", unit, re.I):
        units = list(_micro_forms(_unit_key(unit)))
        units += [s[:-1] + " " + s[-1] for s in units] + [
            s[:-1] + gap + s[-1] for s in units for dot in "·⋅∙"
            for gap in (dot, dot + " ", " " + dot, " " + dot + " ")]
    elif re.fullmatch(r"N[·⋅∙]m", unit, re.I):
        units = [unit[0] + left + dot + right + unit[2] for dot in "·⋅∙" for left in ("", " ") for right in ("", " ")]
    elif unit in _TEMPERATURE_FORMS:
        units = [unit, _TEMPERATURE_FORMS[unit]]
        units += ["° " + u[1:] for u in units if u.startswith("°")]
    else:
        units = list(_micro_forms(unit))
    if unit.endswith(("²", "³")):
        units += [u[:-1] + " " + u[-1] for u in units]
    return units


def _repeat_pattern(value):
    # 英文和数字按完整词匹配，避免将 cat 从 category 中挖掉。单字母区分大小写。
    def word(char):
        return char.isascii() and (char.isalnum() or char == "_")
    left = r"(?<![A-Za-z0-9_])" if word(value[0]) else ""
    right = r"(?![A-Za-z0-9_])" if word(value[-1]) else ""
    # 在原有空格处匹配，不改变长度，补挖时保留原文。
    literal = _SPACING.pattern.join(re.escape(part) for part in value.split(" "))
    if _MODEL_ECHO.fullmatch(value):
        # 型号按实际大小写比较，不能从带前后缀、斜线或点号的长型号中截出一部分。
        return (left + r"(?<![A-Za-z0-9_][./‐‑–−-])", right + r"(?![./‐‑–−-][A-Za-z0-9_])"), literal
    power = _repeat_power(value)
    if READING.fullmatch(value) or (power and not power[3]):
        # 只挖数值时允许紧跟单位，但不能从另一个小数或千分位中补出半个数。
        return (_NUMBER_START, rf"(?![.,][0-9]|{_GAP}{_POWER})(?=(?:{_REPEAT_UNITS})?(?![A-Za-z0-9_]))"), literal
    end = _UNIT_END
    if value.endswith("°"):
        # 角度不是温度的一部分。紧排温标由 _UNIT_END 覆盖，这里保护「5° C」等写法。
        end += rf"(?!{_SPACING.pattern}[CFcf](?![A-Za-z]))"
    if value.endswith("C"):
        end += r"(?!\+\+|#)"
    if value[-1] in "WwAa":
        end += rf"(?!{_SPACING.pattern}[hH](?![A-Za-z0-9_]))"
    if _tolerance_parts(value, compound=True):
        # 两段连续容差不能只挖前半段。
        return (_NUMBER_START, end + rf"(?!{_GAP}±)"), literal
    if _REPEAT_MEASUREMENT.fullmatch(value) or power:
        # 不从负数、小数或平方单位和复合单位中截取较短的读数。
        return (_NUMBER_START, end), literal
    if _REPEAT_UNIT.fullmatch(value):
        return (r"(?<![A-Za-z_µμ°Ω])", end), literal
    return (left, right), (f"(?i:{literal})" if len(value) > 1 else literal)


def _repeated_pattern(values, visible, *, tolerances=None):
    plain = _repeat_text(visible)
    folded = plain.casefold()
    powers = _power_spellings(plain)
    if tolerances is None:
        tolerances = _tolerance_spellings(plain)
    # 只保留确实出现在题面的写法，避免将所有分数、负号和复合单位的空格组合同时存入内存。
    repeats = {v for value in values for v in _repeat_forms(value, powers, tolerances, plain)
               if v and v.casefold() in folded
               and (v in plain or not (_REPEAT_MEASUREMENT.fullmatch(v) or _repeat_power(v)))}
    if not repeats:
        return None
    # 先按长度匹配。仅合并相邻且边界相同的候选，避免为每个读数重复编译同一份单位规则。
    parts = []
    patterns = map(_repeat_pattern, sorted(repeats, key=len, reverse=True))
    for (left, right), group in groupby(patterns, key=lambda item: item[0]):
        choices = "|".join(literal for _, literal in group)
        parts.append(left + "(?:" + choices + ")" + right)
    return re.compile("|".join(parts))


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
    return parts, blanks, _repeated_pattern(values, "\0".join(parts))


def _revealing_hints(blanks):
    """同号的提示会一起显示，只查提示是否包含这一组被遮住的词。"""
    answers, hints = {}, {}
    for blank in blanks:
        value, _, hint = blank[2].partition("::")
        if value.strip():
            answers.setdefault(blank[1], set()).add(value.strip())
        if hint.strip():
            hints.setdefault(blank[1], []).append((blank.start(), hint))
    for number, group in hints.items():
        pattern = _repeated_pattern(answers.get(number, ()), "\0".join(hint for _, hint in group))
        if pattern:
            for start, hint in group:
                if any(_repeat_matches(pattern, hint)):
                    yield start


def remove_revealing_hints(text):
    """仅在用户选择时移除含同号答案的提示，不改答案、编号或其他提示。"""
    text = field_text(text) if isinstance(text, str) else ""
    if not (numbers := cloze_numbers(text)):
        raise ValueError("请先检查题面的填空标记。")
    positions = set(_revealing_hints(_CLOZE.finditer(text)))

    def remove(blank):
        if blank.start() not in positions:
            return blank[0]
        return "{{c" + blank[1] + "::" + blank[2].partition("::")[0] + "}}"

    updated = _CLOZE.sub(remove, text)
    if cloze_numbers(updated) != numbers or reveal_cloze(updated) != reveal_cloze(text):
        raise ValueError("移除提示会影响原标记，请手动修改。")
    return updated, len(positions)


def _crossing_words(parts, blanks, answers):
    """快速筛选跨过空前或空后边界的词。最终仍按原题大小写、词界和编号检查。"""
    chunks, edges = [], []
    length = 0
    for part, blank in zip(parts, [*blanks, ""]):
        for raw in (part, blank):
            piece = _repeat_text(raw).casefold()
            if not piece:
                continue
            if chunks and chunks[-1].endswith(" "):
                piece = piece.removeprefix(" ")
                if not piece:
                    continue
            chunks.append(piece)
            length += len(piece)
            edges.append(length)
    # 弯撇号、连字符恰在空的边界时，拼接后才能确认两侧都是英文字母。
    full = _search_text("".join(chunks))

    def crosses_edge(word):
        if len(word) < 2:
            return False
        start = 0
        while (pos := full.find(word, start)) != -1:
            edge = edges[bisect_right(edges, pos)]
            if pos + len(word) > edge:
                return True
            start = edge - len(word) + 1
        return False

    powers = _power_spellings(full)
    tolerances = _tolerance_spellings(full, folded=True)
    for number, answer in answers:
        if any(crosses_edge(form.casefold()) for form in _repeat_forms(answer, powers, tolerances)):
            yield number, answer


def _answer_in_another_number(answers, parts, blanks, *, check_context):
    # 不同编号复习时其他答案可见。同号的多处答案不会互相提示。
    by_number = {}
    for number, value in answers:
        by_number.setdefault(number, []).append(value)
    if len(by_number) < 2:
        return False
    groups = {number: "\0".join(values) for number, values in by_number.items()}
    # 各编号用 NUL 分隔，容差不会跨组。只汇总一次所有写法，仍在其余组中逐一确认。
    tolerances = _tolerance_spellings(_repeat_text("\0".join(groups.values())))
    for number, values in by_number.items():
        visible = "\0".join(group for other, group in groups.items() if other != number)
        pattern = _repeated_pattern(values, visible, tolerances=tolerances)
        if pattern and any(_repeat_matches(pattern, visible)):
            return True
    if not check_context:
        return False

    # 「New {{c2::York City}}」会在复习 c1 时显示 New York。同号则一起遮住。
    words = [m[2].partition("::")[0] for m in blanks]
    candidates = {}
    for number, value in _crossing_words(parts, words, answers):
        candidates.setdefault(number, []).append(value)
    for number, values in candidates.items():
        visible = "".join(part + ("\0" if m[1] == number else word)
                          for part, word, m in zip(parts, words, blanks)) + parts[-1]
        pattern = _repeated_pattern(values, visible)
        if pattern and any(_repeat_matches(pattern, visible)):
            return True
    return False


def _mask_parts(parts, pattern):
    if pattern:
        return "［…］".join(_replace_repeats(pattern, part, lambda _: "［…］", i > 0)
                          for i, part in enumerate(parts))
    return "［…］".join(parts)


def cloze_preview(text: str):
    """遮盖普通题面中的答案和漏标的重复词。原生 Anki 仍按原编号出题。"""
    parts, blanks, pattern = _cloze_parts(text)
    raw_answers = {(m[1], m[2].partition("::")[0].strip()) for m in blanks}
    answers = {(number, _repeat_key(value, echo=True)) for number, value in raw_answers}
    unmarked = pattern and any(match for i, part in enumerate(parts)
                                for match in _repeat_matches(pattern, part, i > 0))
    warnings = []
    if len(answers) > len({value for _, value in answers}):
        warnings.append("不同编号有相同答案，复习时会互相提示。")
    elif _answer_in_another_number(raw_answers, parts, blanks, check_context=not unmarked):
        warnings.append("显示其他编号时能读到填空答案，请逐张试看并核对相邻文字。")
    if next(_revealing_hints(blanks), None) is not None:
        warnings.append("提示与同号的填空答案有重合，请核对或移除泄题提示。")
    if unmarked:
        warnings.append("题干中另有未挖空的相同答案，Anki 会直接显示。")
    return _mask_parts(parts, pattern), "".join(warnings)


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
        key = _repeat_key(blank[2].partition("::")[0], echo=True)
        by_answer.setdefault(key, set()).add(blank[1])
    count = skipped = 0

    def fill(value):
        nonlocal count, skipped
        choices = by_answer.get(_repeat_key(value, echo=True), set())
        if len(choices) != 1:
            skipped += 1
            return value
        count += 1
        return "{{c" + next(iter(choices)) + "::" + value + "}}"

    updated = "".join(_replace_repeats(pattern, part, fill, i > 0) + blank[0]
                      for i, (part, blank) in enumerate(zip(parts, blanks)))
    updated += _replace_repeats(pattern, parts[-1], fill, True)
    if cloze_numbers(updated) != numbers or reveal_cloze(updated) != reveal_cloze(text):
        raise ValueError("补空会影响原标记，请手动选词挖空。")
    return updated, count, skipped


def mask_cloze(text: str) -> str:
    parts, _, pattern = _cloze_parts(text)
    return _mask_parts(parts, pattern)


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
