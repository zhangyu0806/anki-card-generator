"""仅供逐页校对的字符提示，不修订题意，也不改变制卡结果。"""

import re
from unicodedata import normalize

from .choices import CHOICE_SCORE, ELECTRICAL_CF, QUESTION, choice_block, option_line, temperature_prompt
from .equations import equation_matches
from .cloze import BLANK, CLOZE_START, cloze_contexts, cloze_layout
from .qa import (ANSWER, BLANK_JOINER, INDEXED_QUESTION, UNIT_SPACE_HINT, blank_sides, indexed_pair, label_question,
                 numbered_rows, split_qa, symbol_rows, unit_blank_spaces)


_FORMULA = re.compile(r"化学式|分子式|化学方程式|氧化[\u4e00-\u9fff]{1,3}\s*\?|(?:chemical|molecular)\s+formula\b", re.I)
_FORMULA_ZERO = "化学式中可能混淆了数字 0 和字母 O，请核对原页。"
# 英文常见的简写为 Water formula?，不凭 formula 单独判断数学公式或表格单元格。
_FORMULA_SUBJECT = re.compile(
    r"\b(?:water|oxygen|ozone|hydrogen|salt|methane|ammonia|glucose|limestone|acid|"
    r"(?:[a-z]+)?(?:oxide|chloride|carbonate|sulfate|sulphate|nitrate))\b", re.I)
_CHLORIDE = re.compile(r"氯|食盐|盐酸|\b(?:salt|[a-z]*chloride|hydrochloric acid)\b", re.I)
_TEMPERATURE = re.compile(r"温度|温差|气温|常温|低温|高温|室温|体温|水温|摄氏|华氏|沸点|熔点|冰点|凝固点|temperature|"
                          r"\b(?:celsius|fahrenheit|(?:freezing|boiling|melting) point)\b", re.I)
_ZERO = re.compile(r"(?<![A-Za-z])(?!(?:Q|A)\d+:)[A-Z][a-z]?\d*0")
_DEGREE_HINT = "请核对温度数值及度数符号 °，留意数字 0、字母 O 和句号。"
_DEGREE = re.compile(r"\d[0O。]{1,2}[CF](?![A-Za-z])", re.I)
# 题干只有「范围」时仍可识别整段 oc / OF 读数。保留 300C、10 F 和普通英文 of 的其他含义。
_DEGREE_NUMBER = r"[+±−一–—-]?\d+(?:[.,·]\d+)?"
_DEGREE_RANGE = rf"(?:{_DEGREE_NUMBER}(?:to|至|到|~|–|—|-))?{_DEGREE_NUMBER}"
_DEGREE_READING = re.compile(_DEGREE_RANGE + r"(?:[Oo。•][CcF]|[。•]f)[。.]*")
_BARE_DEGREE = re.compile(_DEGREE_RANGE + r"[CF][。.]*")
_POINT = re.compile(r"\d(?:\s*[·∙⋅]\s*|\s+\.\s*|\.\s+)\d")
_MINUS = re.compile(r"(?:^|[=(+×÷*/−-])一\d")
_DECIMAL_COMMA = re.compile(r"(?:[+±−一-]\d+,\d{1,2}|[+±−一-]?\d+,\d{1,2}(?:%|°[CF]|[kcmμ]?m|m/s))", re.I)
_CHINESE_UNIT = r"(?:米(?:每小时|/小时)?|克|瓦时?|伏)"
_NUMERAL = r"[\d零〇一二三四五六七八九十百千两]"
_MILLI_UNIT = r"(?:米|升|克|秒|安时?|伏|瓦)"
# 仅在数字、单位或算术语境核对「干」，避免「若干米」「晒干米饭」「一干二净」。
_KILO = re.compile(r"(?:" + _NUMERAL + r"|___)干(?:[干千]?" + _CHINESE_UNIT + r"|升|毫" + _MILLI_UNIT + r")"
                   + r"(?=$|[。，,.?!；;、=/）)]|等于|是|有多)")
_KILO_NUMBER = re.compile(
    _NUMERAL + r"干(?:万|亿|分之|[一二三四五六七八九两][百十]|(?:乘以?|除以?|加|减)" + _NUMERAL
    + r"|等于|(?:的|用)?科学[记计]数)|的干分之" + _NUMERAL)
_KILO_ANSWER = re.compile(r"(?:^|答(?:案)?[:·])" + _NUMERAL + r"干[。.]*$")
_MILLI = re.compile(r"亳" + _MILLI_UNIT + r"(?=$|[。，,.?!；;、=/）)]|等于|是|有多)")
_MEASUREMENT = re.compile(
    r"(?P<sign>[·∙⋅+±−–—-]?)\s*(?P<number>\d+(?:\s+\d+)*(?:\.\d+)?)\s*"
    r"(?:%|°\s*[CF]|[kcdmnμu]?m(?:\s*[23])?|[kc]?m\s*/\s*(?:h|s\s*2?)|"
    r"[kμm]?g(?:\s*/\s*[kcdmμu]?m(?:\s*3)?)?|[kpμm]?[AVWΩ]|(?:[pnμm]\s*)?F|[pμm]H|n[AC]|dBm?|[mμ]?L|k?Hz|"
    r"毫?升|(?:[千干厘毫]\s*)?" + _CHINESE_UNIT + r")[。.]*", re.I)
_NUMBER_LIST = re.compile(r"序列|数列|排列|排序|一组|哪组|坐标|矩阵|号码|电话|邮编|"
                          r"\b(?:sequence|order|matrix|coordinates?)\b", re.I)
_PICK_FRAGMENT = re.compile(r"\?\s*(?:[\u3400-\u9fff]|(?:[(\[【〔〖]\s*)?\d(?:\s*[)\]】〕〗])?)\s*$")
_SPLIT_DIGITS = re.compile(r"\d\s+\d{1,2}(?!\d)")
# NFKC 会把正确的 10³ 也压成 103。仅在校对用的副本中保留上标边界。
_TEN_POWER = re.compile(r"([1１]\s*[0０])(?=\s*[⁺⁻⁰¹²³⁴⁵⁶⁷⁸⁹])")
_NOTATION = re.compile(r"科学[记计]数(?:法|氵去)|scientificnotation", re.I)
_FLAT_POWER = re.compile(
    r"[+−-]?\d(?:\.\d+)?[×x*]10(?P<tail>[+−一-]?\d{0,3})"
    r"(?P<unit>[kcmμn]?m[23]?|m/s2?|[kμm]?(?:[gAVΩ]|V/m)|k?Hz)?[。.]*", re.I)
# 只核对直接询问物理量的短问答。保留常用写法 m2、m^2 和 m²，不能从裸数字反推单位。
_UNIT_POWERS = (
    (r"(?:面积|体积|容积)", r"\b(?:area|volume)", r"[kcdmμun]?(?:m|ms|rn(?:\^?[23])?)"),
    (r"(?<!线)(?<!线性)密度", r"(?<!linear )\bdensity", r"[kmμ]?g/[kcdmμun]?m"),
    (r"加速度", r"\bacceleration", r"[kcm]?m/s"),
)
# 扫描件中 10 km 可变成 IO km，150 mg 可变成「巧 0 mg」。只检查询问物理量的短读数。
_QUANTITY = re.compile(
    r"密度|长度|波长|高度|海拔|宽度|深度|距离|面积|体积|容积|流量|速度|质量|重量|功率|电流|电压|电容|容量|频率|多长|多高|多宽|多深|多重"
    r"|\b(?:density|length|wavelength|height|altitude|width|depth|distance|area|volume|flow rate|speed|acceleration|mass|weight|power|"
    r"current|voltage|capacitor|capacitance|capacity|frequency|how (?:far|long|high|wide|deep|heavy))\b", re.I)
_READING = re.compile(
    r"[+±−–—-]?(?P<number>[\dIOS巧]+(?:[.·][\dIOS巧]+)?)"
    r"(?:[kcdmnμu]?m[23]?|[kc]?m/(?:h|s2?)|[kμm]?g(?:/[kcdmμu]?m3?)?|[kμm]?[AVWw]|[pnμm]?F|[mμ]?L|k?Hz|"
    r"毫?升|[千厘毫]?[米克])[。.]*")
_BROKEN_METRE = re.compile(r"[+±−-]?\d+(?:[.·]\d+)?(?:[kμm]?g/(?:[cC]111|[Il]{3})|[Il]{3}(?:[Il]{3})?)[23]?[。.]*")
# 扫描件中的 μ/µ 可能变成 P、p、g 或一小串字母。按题目的物理量核对，不能据此改写量级。
_MICRO_LENGTH = re.compile(r"长度|高度|宽度|深度|距离|多长|多高|多宽|多深|"
                           r"\b(?:length|height|width|depth|distance|how (?:long|far|wide|high|deep))\b", re.I)
_ELECTRICAL_QUANTITY = {
    "A": re.compile(r"电流|\bcurrent\b", re.I),
    "V": re.compile(r"电压|\bvoltage\b", re.I),
    "W": re.compile(r"功率|\bpower\b", re.I),
    "F": re.compile(r"电容|\b(?:capacitance|capacitor)\b", re.I),
}
_PREFIX_REVIEW = re.compile(
    r"[+±−-]?\d+(?:[.,·]\d+)?(?:(?P<length>[pu]rn|[gwp]m)|"
    r"(?P<electric>(?:[PgWHB]|[EPVLY]I|1(?:-|\.\.)[IL])[AVWF]|[py]v|[pg]w))[。.]*")
_RESISTANCE = re.compile(r"电阻|阻值|\bresistance\b", re.I)
_OHM_HINT = "电阻单位 Ω 可能被识别成数字 0 或字母 O、Q，请核对原页。"
_BROKEN_PERCENT = re.compile(r"%|\d+(?:\.\d+)?[0O]/[0O]")
_ELECTRICAL_CASE = "请对照原页核对电流或电压单位的大小写，留意毫与兆的区别。"
# Windows 低清扫描中，数字 10 和单位前缀可能同时变形。纯字母读数必须与单位有间隔。
_SCANNED_ELECTRIC = re.compile(
    r"(?P<sign>[+±−-]?)(?:(?P<ten>IO|I0|1O)\s+(?P<unit>[pµμnmMk]?[AVWF]|PA|HF|WV|gW)|"
    r"(?P<number>\d+(?:[.·,]\d+)?)\s*(?P<broken>rn[AVWF]|gv))(?P<end>[。.]?)")
_EXPRESSION = re.compile(r"变量|表达式|公式|\b(?:variable|expression|formula)s?\b", re.I)
_READING_SEPARATOR = re.compile(r"[;、和与及或至]|(?<!\d),|\b(?:and|or|to)\b", re.I)
_SHORT_VALUE = re.compile(_DEGREE_NUMBER + r"([a-zA-ZμΩ°。•]{1,4}?)[。.]*")
_PROBE_LABEL = re.compile(
    r"(?:(?:问题?|Q(?:uestion)?)\s*:\s*)?(?:探头|测点|探针|读数|probe|readings?|measurements?)"
    r"\s*(?:[A-Z]|\d{1,3})?[:?]?", re.I)
_PLURAL_QUANTITY = re.compile(r"\b(voltage|current|temperature|resistance|capacitance|capacitor)s\b", re.I)
# 只在题目直接问读数时提醒。题中写了单位、限填数字或只有「电阻？」时，裸数字也可能是完整答案。
_ELECTRICAL_READING = re.compile(
    r"(?:(?:问题?|Q(?:uestion)?)[:·])?(?:(?:总|额定|输出|输入)?(?:电阻|阻值|电压|电流|电容值?|电?功率)约?[是为]?(?:多少|多大)"
    r"|whatis(?:the)?(?:resistance|voltage|capacitance|electriccurrent|electricpower))\?", re.I)
_LENGTH_UNIT = re.compile(r"(?:(?:问题?|Q(?:uestion)?)[:·])?(?:长度的?单位|unitoflength|lengthunit)\?", re.I)
_MICRO_HINT = "请对照原页核对长度单位，留意微米 μm 与 pm 等相似写法的区别。"
# 读数可在容差、单位注释或另一项读数前结束。不要截断 MOhm、Q2 或三位分组的 10 000。
_OHM_END = r"(?=\s*(?:[。.]*$|[,;、(【\[±]|\+\s*/\s*[-−]|或|和|及|(?i:or|and)\b))"
# 检查完整数字的起点，避免把 HX-30O、HX-3.0Q 等型号的尾部当成读数。
_OHM = re.compile(
    r"(?<![A-Za-z0-9_.‐‑−-])[+−-]?\d+(?:\.\d+)?"
    r"(?:\s+0|\s*(?:[Oo]|(?P<q>Q)|[kKMm]\s*[0OoQ]))" + _OHM_END)
# 低清页曾将 10 kΩ、1.0 MΩ、4.7 kΩ 分别读成 IO kQ、1 .O MQ、4.7 ICQ。
_SCANNED_OHM = re.compile(
    r"(?<![A-Za-z0-9_.])(?P<sign>[+±−-]?)"
    r"(?:(?P<number>(?:IO|I0|1O)(?=\s)|[0-9]{1,8}\s*\.\s*O)\s*(?P<unit>[kM]?[ΩQO]|[kM]0)|"
    r"(?P<icq>[0-9]{1,8}(?:\.[0-9]{1,8})?)\s+ICQ)(?P<end>[。.]?)" + _OHM_END)
# 电路图中的 R1、C10 可能被识别成 RI、CIO。只检查题面，避免把欧姆定律中的乘积 RI 当成编号。
_COMPONENT = re.compile(r"(?<![A-Za-z0-9_])[RC]((?:\s*[0-9IOl]){1,4})(?![A-Za-z0-9_-])")
_COMPONENT_BEFORE = re.compile(
    r"(?:电阻|电容|阻值|\b(?:capacitor|resistor|(?:capacitance|resistance|voltage|current)"
    r"\s+(?:of|across|through)(?:\s+the)?))\s*$", re.I)
_COMPONENT_AFTER = re.compile(r"的?(?:阻值|电容值|两端|压降|电压|电流)")
_COMPONENT_NAMES = {"C": r"(?:\bcapacitance|电容值)", "R": r"\bresistance"}
_HEAT_OR_CHARGE = re.compile(r"热量|发热|放热|吸热|电热|热能|电荷|电量|\b(?:heat|charge)\b", re.I)
_IDENTIFIER = re.compile(r"编号|序列号|批号|型号|订单号|零件号|(?:产品|商品|物料)代码"
                         r"|\b(?:(?:serial|model|part)\s+(?:no|number)|product\s+(?:id|code))\b", re.I)
_INTERRUPTED = re.compile(r"[A-Za-z0-9][\u3400-\u9fff|°][A-Za-z0-9]")
# 限定词边界和长度，避开路径、邮箱、版本后缀和成串的数字。
_DIGIT_IN_WORD = re.compile(r"(?<![\w./@#=-])(?![vV][01])[01]?[A-Za-z]{1,24}[01][A-Za-z]{1,24}(?![\w/@-]|\.[A-Za-z])")
_CODE_CONTEXT = re.compile(r"\b(?:ids?|codes?|username|password|serial|model|token|version)\b|代码|用户名|密码", re.I)


# 校对稿已做 NFKC，问号、冒号和数字都是半角。没有数字时不提供一键修正。
_LETTER_PAIR = re.compile(r"^Q[Il|]\s*:\s*[^\s?][^?]*\?\s*A[Il|]\s*:\s*\S", re.I)


def possible_columns(text):
    """相邻两道问句后才连续出现两行答案。只提示版式，不推断对应顺序。"""
    markers = ""
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if QUESTION.match(line) and line.endswith(("?", "？")) and not split_qa(line):
            markers = markers[-3:] + "Q"
        elif ANSWER.match(line):
            markers = markers[-3:] + "A"
        else:
            markers = ""
        if markers == "QQAA":
            return True
    return False


def _pair_end(rows, i, number):
    if i >= len(rows):
        return None
    prefix = INDEXED_QUESTION.match(rows[i])
    if not prefix or int(prefix[1]) != number:
        return None
    for end in (i + 1, i + 2):
        if end > len(rows):
            break
        text = "\n".join(rows[i:end])
        try:
            pair = indexed_pair(text)
        except ValueError:
            break
        if pair != text and split_qa(pair):
            return end
        if not rows[i].endswith("?"):
            break
    return None


_BROKEN_PROMPT = re.compile(r"^问题?\s*[·.,]\s*[^\s?:.,]")
_DAMAGED_Q = re.compile(r"^Q\s*['’]?[.·,、]\s*[A-Za-z\u3400-\u9fff]", re.I)
_INTACT_Q = re.compile(r"^Q\s*:\s*([a-z]{2,})\b", re.I)
_MISSING_COLON = re.compile(r"^[Q0]\s+([a-z]{2,})\b", re.I)
_INTACT_A = re.compile(r"^A(?:nswer)?\s*:\s*\S", re.I)
_ANSWER_CUE = re.compile(r"(?:(?:参考|正确|标准)?答案|答|[:·])\s*\S")
_DAMAGED_ANSWER = re.compile(r"(?:^|(?<=\?))\s*(?:(?:参考|正确|标准)?答案|答)\s*[·•.,、]\s*(?=\S)")


# Windows OCR 可能把「Sample 11」读成「Sample II」。单独的罗马数字也可能完全正确。
_SERIES_QUESTION = re.compile(
    r"^(?i:Q(?:uestion)?|问题?)\s*:\s*([A-Za-z]{2,24}\s+|[\u3400-\u9fff]{1,12}\s*)([0-9IOol|]{1,6})\s*\?")
_SERIES_DIGITS = str.maketrans("IOol|", "10011")


def _series_checks(rows, checks):
    """同名的三道连续短问答中有两道用数字编号，另一道恰好能接上才提示。"""
    window = []
    answer_line = -1
    for i, row in enumerate(rows):
        if i == answer_line:
            continue
        prompt = _SERIES_QUESTION.match(row)
        if not prompt:
            window.clear()
            continue
        tail = row[prompt.end():].strip()
        if not tail and i + 1 < len(rows):
            tail = rows[i + 1]
        marker = ANSWER.match(tail)
        if not marker or not tail[marker.end():].strip() or "?" in tail:
            window.clear()
            continue
        if prompt.end() == len(row):
            answer_line = i + 1
        name, token = prompt[1].strip().lower(), prompt[2]
        if window and window[-1][0] != name:
            window.clear()
        window = window[-2:] + [(name, token, i + 1)]
        if len(window) != 3:
            continue
        suspect = [n for _, label, n in window if not label.isdigit()]
        if len(suspect) == 1:
            a, b, c = (int(label.translate(_SERIES_DIGITS)) for _, label, _ in window)
            if b - a == c - b and abs(b - a) == 1:
                checks.setdefault("连续题目的编号可能混淆了数字和字母。请对照原页核对题干，避免重导时新增卡片。", []).extend(suspect)


def _gloss_checks(row, following, number, checks):
    """短英文词条配中文释义。只定位残缺的字形，不能从偏旁或上下文推断原字。"""
    prompt, _, tail = row.partition("?")
    question = "".join(prompt.split())
    answer = "".join((tail.strip() or following or "").split())
    if not re.fullmatch(r"(?:答案?|[Aa])[:·.,、]:?[\u3400-\u9fff]{1,16}[。.]?", answer):
        return
    word = re.sub(r"^(?:问题?[:·.,、]|[Qq]:)", "", question)
    if re.fullmatch(r"(?:\(0[A-Za-z\u3400-\u9fff]{0,12}|\|[a-z]{3,16})", word):
        checks.setdefault("短词题面中的左括号、数字或竖线可能由字母误读，请对照原页核对。", []).append(number)
        return
    if not re.fullmatch(r"[A-Za-z][A-Za-z'’-]{1,31}", word):
        return
    if question.startswith(("问、", "问题、")):
        checks.setdefault("英文词条前的问标出现顿号，请对照原页核对冒号。", []).append(number)
    target = number if tail.strip() else number + 1
    if "::" in answer:
        checks.setdefault("词义的答标后可能多出冒号，请对照原页核对答案开头。", []).append(target)
    if re.search(r"[氵忄冫][\u3400-\u9fff]", answer):
        checks.setdefault("中文词义中可能把汉字拆成了偏旁，请对照原页核对。", []).append(target)


_SCAN_LABEL = re.compile(r"(?:问题? *[·.．,，、] *|Q *['’]?[·.．] +(?=[A-Za-z]{2}))")
_SPLIT_MEASUREMENT = re.compile(
    r"(?:(?:气|室|体|水)?氵昷度|(?:总|额定|输入|输出)?电阝且)约?[是为]?(?:多少|多大)?[?？]")


def _split_measurement(question):
    if len(question) > 64 or ("氵" not in question and "阝" not in question):
        return
    compact = "".join(question.split())
    if _SPLIT_MEASUREMENT.fullmatch(compact):
        return compact


def scan_prompt_variant(front):
    """仅供旧题摘要核对。就算题面候选存在，也不据此改字、显示旧答或沿用标识。"""
    if (len(front) > 128 or not front.endswith(("?", "？")) or "\n" in front
            or front.count("?") + front.count("？") != 1):
        return
    stem = front[label.end():] if (label := _SCAN_LABEL.match(front)) else front
    if broken := _split_measurement(stem):
        return "split_prompt", broken.replace("氵昷", "温").replace("阝且", "阻")
    if stem != front and len(stem) > 1:
        return "prompt_label", stem


def _label_checks(rows, checks):
    # 单独的 Q 或 0 也可能是题意的一部分。仅在同页有相同起首词的 Q: 问句时提示漏冒号。
    starts = {m[1].lower() for row in rows if "?" in row and (m := _INTACT_Q.match(row))}
    for i, row in enumerate(rows):
        if not row or row[0] not in "Qq问0" or CLOZE_START.search(row) or BLANK.search(row):
            continue
        following = rows[i + 1] if i + 1 < len(rows) else None
        one_question = row.count("?") == 1
        if one_question:
            _gloss_checks(row, following, i + 1, checks)
            if ("氵" in row or "阝" in row) and _split_measurement(
                    re.sub(r"^问题?\s*[:·.,、]\s*", "", row.partition("?")[0]) + "?"):
                checks.setdefault("题面可能有汉字拆成偏旁，请核对量名和读数。", []).append(i + 1)
        # 问标损坏时，整行可能被跳过，也可能带着错标制成卡片。仅提示，不改变题面和标识。
        if one_question and _BROKEN_PROMPT.match(row):
            tail = row.partition("?")[2].strip()
            if re.fullmatch(r"(?:(?:参考|正确|标准)?答案|答)", tail):
                checks.setdefault("题首问标可能有误，行末答标后未见答案。请对照原页核对行序和答案。", []).append(i + 1)
            elif _ANSWER_CUE.match(tail or following or ""):
                checks.setdefault("题首问标的冒号可能识别有误，请对照原页核对问标和答标。", []).append(i + 1)
        elif one_question:
            missing = _MISSING_COLON.match(row)
            if _DAMAGED_Q.match(row) or (missing and missing[1].lower() in starts):
                answer = row.partition("?")[2].strip() or following or ""
                if _INTACT_A.match(answer):
                    checks.setdefault("Q: 问标可能误读。请核对原页，避免漏题或题首多出字符。", []).append(i + 1)
        # QI 和 AI 单独出现不能证明是第一题。紧接两道完整的编号题时才建议核对。
        end = None
        if _LETTER_PAIR.match(row):
            end = i + 1
        elif following and row.endswith("?") and _LETTER_PAIR.match(row + " " + following):
            end = i + 2
        second = _pair_end(rows, end, 2) if end else None
        if second and _pair_end(rows, second, 3):
            checks.setdefault("后面是第 2、3 题。首题的两个 1 可能都被读成字母或竖线，请核对原页。", []).append(i + 1)

        # 到页尾或下一题时仍无答标，可能是整行遗漏，也可能是答案在下一页。
        if (row.endswith("?") and INDEXED_QUESTION.match(row)
                and (following is None or INDEXED_QUESTION.match(following))):
            try:
                if indexed_pair(row) == row:
                    checks.setdefault("编号问句后未见答标，请核对原页是否漏行或答案在下一页。", []).append(i + 1)
            except ValueError:
                pass  # 错号已由制卡流程单独报告。


def _missing_unit_power(question, answer):
    # 识别时上标可能消失，m³ 也可能变为 ms、m² 变为 rn2。
    if len(answer) > 64:
        return False
    match = re.fullmatch(r"[+±−-]?\d+(?:[.,·]\d+)?([a-zμ/]+(?:\^?[23])?)[。.]*", "".join(answer.split()), re.I)
    if not match:
        return False
    for zh, en, unit in _UNIT_POWERS:
        if not re.fullmatch(unit, match[1], re.I):
            continue
        prompt = " ".join(question.split())
        if re.search(zh + r"(?:约?[是为]?(?:多少|多大))?\?$", prompt.replace(" ", "")):
            return True
        if field := re.fullmatch(r"(?:(?:Q(?:uestion)?|问题?): *)?(?:what is |find |calculate )?"
                                 r"(?:(?:the|its) )?([a-z'-]+ )?" + en + r"(?: of(?: [a-z'-]+){1,4})? *\?",
                                 prompt, re.I):
            # 型号、编码字段不作测量题处理。保留 Volume of the model? 这类直接量名。
            return not _CODE_CONTEXT.search(field[1] or "")
    return False


def _formula_issue(question, answer):
    """只对明确询问化学式的短答案提示字形，不猜测元素或改写下标。"""
    if len(answer) > 64 or not (_FORMULA.search(question) or (
            re.search(r"\bformula\b", question, re.I) and _FORMULA_SUBJECT.search(question))):
        return
    value = "".join(answer.split()).rstrip("。.")
    if not re.fullmatch(r"[A-Za-z0-9|丨囗□《》()]+", value):
        return
    # 0 可能位于式首或元素之间。扫描稿有时还会拆开字母并混用大小写。
    if value in ("0", "02", "03") or re.search(r"[A-Za-z]\d*0|\(0[A-Z]", value):
        return _FORMULA_ZERO
    if _CHLORIDE.search(question) and re.search(r"[Cc][1I|丨《》]|[a-z]cl(?:\d|$)", value):
        return "请核对化学式中的字母大小写，留意小写字母 l、数字 1、大写 I 和竖线。"
    # 扫描稿会把 O 拆成一对空括号。保留 Ca(OH)2 等正常的原子团和下标。
    if re.search(r"[囗□|丨《》]|\(\)|^[a-z](?:[A-Z]?\d|[a-z]?\()", value):
        return "化学式可能有缺字或字母大小写异常，请对照原页核对下标和符号。"


def _ohm_issue(question, answer):
    if not (_RESISTANCE.search(question) or _RESISTANCE.search(answer)):
        return
    # 「4.7 1<0」中的 kΩ 被拆散。要求前面另有数值，不能将 R1<0 或 4.71<0 当作单位。
    if re.search(r"\d\s+[1Il]<[0OQ](?=\s*(?:$|[。.，,;、±(]))", answer):
        return "请对照原页核对千欧单位 kΩ，留意字母和符号被拆成数字与小于号。"
    # 在发热量和电荷量题中，「2Q」可能只是变量的倍数。带 k、M 的可疑单位仍需核对。
    variable = _HEAT_OR_CHARGE.search(question) or _HEAT_OR_CHARGE.search(answer)
    if not _CODE_CONTEXT.search(question) and not _EXPRESSION.search(question):
        if any(not variable or match["unit"] != "Q" for match in _SCANNED_OHM.finditer(answer)):
            return "电阻读数中的数字或单位可能识别有误，请对照原页核对 1、0、小数点和 Ω。"
    if any(not variable or not match["q"] for match in _OHM.finditer(answer)):
        if "±" in answer and _BROKEN_PERCENT.fullmatch("".join(answer.partition("±")[2].split()).rstrip("。.")):
            return _OHM_HINT + "请同时核对 ± 后的数值和百分号。"
        return _OHM_HINT
    if re.search(r"\bR[Il]\s*\+\s*R[2-9]\s*=", answer):
        return "请核对电阻编号中的数字 1 与字母 I、l，并检查等式后的读数和单位。"


_ANGLE_QUESTION = re.compile(
    r"(?:(?:问题?|Q(?:uestion)?)\s*[:.·]\s*)?(?:"
    r"(?:角度|(?:直|平|仰|俯|转|入射|反射|折射|倾|夹|方位|旋转|观测)角度?)约?[是为]?(?:多少度?|多大|几度)?|"
    r"(?:what is (?:(?:the|a) )?)?(?:(?:(?:right|launch|rotation|incidence|reflection|inclination) )?angle|inclination))"
    r"\s*\?", re.I)
_ANGLE_FRAGMENT = re.compile(
    r"(?:[+±−一–—-]?\s*\d{1,4}(?:[ \t]*[.,·][ \t]*\d{1,4})?(?:[ \t]+[0。]|[ \t]*[Oo•])"
    r"|[一–—]\s*\d{1,3}[.,]\d{1,3}0|\d[ \t]*&[ \t]*\d[ \t]+。)[。.]*")
_ANGLE_HINT = "角度读数的正负号和 °，留意数字 0、字母 O 和句号"


def _unclear_angle(question, answer):
    # 真实扫描里 90° 读作 900。只在直角题检查这个连写值，不能把普通数字或旋转圈数当错答。
    prompt = " ".join(question.split())
    if not _ANGLE_QUESTION.fullmatch(prompt):
        return False
    value = answer.strip()
    return bool(_ANGLE_FRAGMENT.fullmatch(value)
                or (value.rstrip("。.") == "900" and re.search(r"直角|right angle", prompt, re.I)))


def _degree_reading(question, answer):
    if len(answer) > 64 or _CODE_CONTEXT.search(question):
        return False
    value = "".join(answer.split())
    if _TEMPERATURE.search(question) and re.fullmatch(r"O[O。°][CF][。.]*", value, re.I):
        return True
    if _BARE_DEGREE.fullmatch(value) and temperature_prompt(question):
        return True
    return bool(_DEGREE_READING.fullmatch(value))


_POWER_HINT = "科学记数法的符号可能识别有误，请核对 10、上标和指数的正负号。"
_FIELD_READING = re.compile(r"场强|电场|\belectric\s+field\b|\bfield\s+strength\b", re.I)
_BROKEN_FIELD = re.compile(
    r"[+−–—-]?\d(?:\.\d+)?[×x*]10(?:\?(?:V[/iIl]m|wm)|\^?[+−-]?\d{1,3}V[iIl]m)[。.]*")
_FIELD_PROMPT = re.compile(
    r"(?:(?:问题?|Q(?:uestion)?)\s*:\s*)?(?:电场强度|场强|electric\s+field|field\s+strength)[?为]?", re.I)
_BROKEN_FREQUENCY = re.compile(r"[+−–—-]?\d(?:\.\d+)?[×x*](?:10|IO)\?[kM]?Hz[。.]*")
_FIELD_HINT = "场强读数可能丢失上标或将单位中的斜线读成字母，请对照原页核对指数和 V/m。"


def _broken_field(question, answer):
    # WinRT 会把 5.0 × 10⁻³ V/m 读成 5.0 x 10? Vim。不从问号推算数字，普通的乘法仍可直接保留。
    if (len(answer) > 64 or not _FIELD_READING.search(question)
            or _CODE_CONTEXT.search(question) or _EXPRESSION.search(question)):
        return False
    if _BROKEN_FIELD.fullmatch("".join(answer.split())):
        return True
    # 只在直接问场强、带小数的系数与乘号间有空格时提示截断，避免把 5x 当成缺失指数。
    return (_FIELD_PROMPT.fullmatch(question.strip()) and
            re.fullmatch(r"[+−–—-]?\d\.\d+\s+[x×]", answer.strip()))


def _damaged_power(question, answer):
    """单看 1003 无法判断是否丢了上标，只检查短读数中异常的指数标记。"""
    if len(answer) > 64 or ("10" not in answer and "IO" not in answer):
        return False
    if ("?" in answer and re.search(r"频率|\bfrequency\b", question, re.I)
            and not _CODE_CONTEXT.search(question) and not _EXPRESSION.search(question)
            and _BROKEN_FREQUENCY.fullmatch("".join(answer.split()))):
        return True
    part = _POWER_READING.fullmatch(answer.strip())
    if not part or not part["mark"] or _CODE_CONTEXT.search(question):
        return False
    if not (_QUANTITY.search(question) or _NOTATION.search("".join(question.split()))
            or re.search(r"读数|量级|指数|电荷|能量|\b(?:reading|charge|energy|exponent)\b", question, re.I)):
        return False
    if part["mark"] == "^":
        return part["sign"] in {"一", "—", "–"} or part["base"] == "IO"
    unit = part["tail"].strip(" 。.")
    if part["mark"] == "=":
        return bool(unit)
    # OCR 会将 ^ 认作 A。不要把 10 A 或 10A-3 mA 这样的电流运算当成指数。
    return bool(part["sign"]) and (
        part["base"] == "IO" or (bool(unit) and not unit.endswith("A")))


# WinRT 可能整段漏掉 10 及上标，或把百分号识别成 0/0。
# 只检查直接询问物理量的短题，避免把“电压单位？”的 V 也标成漏读。
_SHORT_MEASUREMENT = re.compile(
    r"(?:(?:问题?|Q(?:uestion)?)[:·])?(?:(?:总|额定|输出|输入)?"
    r"(?:电荷量?|能量|电压|电流|电阻|阻值|电容值?|功率|长度|距离|波长|速度|频率|质量|重量|精度|容差|公差)"
    r"约?[是为]?(?:多少|多大)?|(?:whatis(?:the)?)?(?:electriccharge|charge|energy|voltage|current|resistance|"
    r"capacitance|power|length|distance|wavelength|speed|frequency|mass|weight|accuracy|tolerance))\?", re.I)
_READING_FRAGMENT = re.compile(
    r"(?P<partial>[+−-]?\d(?:[.,]\d+)?[×x](?:[IOD]{2,5})?|1[OD]{2,3})?"
    r"(?:[pμnmMk]?(?:[AVCJFΩWmg]|Hz)|m/s)")
_DAMAGED_START = "读数开头的「住」可能是数字和小数点，请对照原页核对。"
_LOOKALIKE_DIGIT = "读数中有形似数字的字母或汉字，请对照原页核对数值。"
# 至少有一位是字母。独立的「1.7 x 10」可以是完整乘法，不据此提示指数缺失。
_MISREAD_TEN = r"(?:[IＩ][0０OＯ]|[1１][OＯ])"
_MISSING_EXPONENT = re.compile(
    r"[+−-]?[1-9](?:[ \t]*[.,][ \t]*[0-9]+)?[ \t]*(?P<times>[×xX*])[ \t]*"
    rf"(?P<base>10|{_MISREAD_TEN})(?P<gap>[ \t]*)(?P<mark>\^[ \t]*[+−一—–-]?|[+−一—–-])"
    r"(?:[ \t]*(?:[pμnmMk]?(?P<unit>Hz|[CVAFWΩgJ])"
    r"|(?P<distance>[pμnumck]?m)|(?P<speed>[cmk]?m[ \t]*/[ \t]*s)|(?P<field>[mk]?V[ \t]*/[ \t]*m)))?[。.]*")
_FIELD_QUANTITY = re.compile(
    r"(?:(?:问题?|Q(?:uestion)?)\s*[:·]\s*)?(?:(?:电场强度|场强)约?[是为]?(?:多少|多大)?|"
    r"(?:what\s+is\s+(?:the\s+)?)?(?:electric\s+field(?:\s+strength)?|field\s+strength))\s*\?", re.I)
_FACTOR_WARNING = "读数中可能漏了数字或指数，请对照原页核对乘号和形似数字的字母。"
_EXPONENT_HINT = "指数符号后是否漏了上标数字"
_EXPONENT_WARNING = "请对照原页核对" + _EXPONENT_HINT + "。"


def _scan_symbols(raw):
    # 单页与逐题检查都要在 NFKC 前区分上标正负号和普通加减号。仅标记校对副本。
    marked = _TEN_POWER.sub(r"\1^", raw)
    if "⁻" in marked or "⁺" in marked:
        marked = re.sub(_MISREAD_TEN + r"(?=\s*[⁺⁻])", r"\g<0>^", marked)
    return normalize("NFKC", marked)


def _missing_exponent(question, value):
    # 低清页的「1 ． 7 × 10 一」可能只剩指数的符号。限直接量名，不推算位数或正负号。
    if not (part := _MISSING_EXPONENT.fullmatch(value.strip())):
        return False
    # IO 也可能是变量。普通的「IO+C」和「2.0 X 10 - m」按表达式保留。
    if part["mark"] in "+−-":
        if part["base"] != "10":
            return False
        if part["gap"] and (part["distance"] == "m" or part["times"] in "X*"):
            return False
    if part["field"]:
        return bool(_FIELD_QUANTITY.fullmatch(question.strip()))
    if not _SHORT_MEASUREMENT.fullmatch("".join(question.split())):
        return False
    if part["distance"]:
        return bool(re.search(r"长度|距离|波长|\b(?:length|distance|wavelength)\b", question, re.I))
    if part["speed"]:
        return bool(re.search(r"速度|\bspeed\b", question, re.I))
    unit = part["unit"]
    if not unit:
        return True
    return bool(_EXPONENT_QUANTITIES[unit].search(question))


def _isolated_reading(row, previous):
    # OCR 可能把表格中的短读数单独放在一行。只标明显异常的整行，不把它配给附近的题目。
    if len(row) > 32 or ("住" not in row and "S" not in row):
        return
    if _IDENTIFIER.search(previous) or _CODE_CONTEXT.search(previous):
        return
    if re.fullmatch(r"住\s*\d{1,4}\s*(?:mm|nm|mA|mV)[。.]*", row):
        return _DAMAGED_START
    if re.fullmatch(r"\d{1,4}S\d{1,4}\s+nm[。.]*", row):
        return _LOOKALIKE_DIGIT


def _short_unit_fragment(prompt, value):
    # 英文识别同一电荷题时，上标和单位可能一起消失，只剩「1.7 X」或「1.7 x IO」。
    # 没有单位时要求系数与乘号分开，避免把 1.7X 等倍率当作漏读。
    if part := re.fullmatch(r"[+−-]?\d[ \t]*[.,][ \t]*\d+(?P<gap>[ \t]*)[×xX]"
                            rf"(?:[ \t]*{_MISREAD_TEN})?[ \t]*(?P<unit>C)?", value):
        if (part["gap"] or part["unit"]) and re.fullmatch(
                r"(?:(?:what is (?:the )?)?(?:electric )?charge|电荷量?约?[是为]?(?:多少|多大)?)\s*\?", prompt, re.I):
            return "missing_factor" if part["unit"] else "truncated_factor"
    # 低清的 m 也会在长度单位中拆成 rn。pm、μm、mm 本身都是正常写法。
    if re.fullmatch(r"[+−-]?\d+(?:[ \t]*[.,][ \t]*\d+)?[ \t]*(?:(?:[pkcdmμun]|r[ \t]*n)[ \t]*)?r[ \t]*n", value):
        if re.fullmatch(r"(?:(?:what is (?:the )?)?(?:small )?(?:length|distance|width|depth|height|wavelength)"
                        r"(?: reading)?|(?:长度|距离|宽度|深度|高度|波长)约?[是为]?(?:多少|多大)?)\s*\?", prompt, re.I):
            return "unclear_length"


def _incomplete_reading(question, answer):
    if len(answer) > 48 or len(question) > 80:
        return
    if _missing_exponent(question, answer):
        return _EXPONENT_WARNING
    if _unclear_angle(question, answer):
        return f"请对照原页核对{_ANGLE_HINT}。"
    value = "".join(answer.split()).rstrip("。.")
    if any(c in value for c in "×xXr"):
        prompt = re.sub(r"^(?:问题?|Q(?:uestion)?)\s*[:·]\s*", "", question.strip(), flags=re.I)
        kind = _short_unit_fragment(prompt, answer.strip().rstrip("。."))
        if kind == "missing_factor":
            return _FACTOR_WARNING
        if kind == "unclear_length" and value.endswith(("prn", "urn")):
            return _MICRO_HINT
        if kind:
            return f"请对照原页核对{SCAN_FRAGMENTS[kind]}。"
    # 低清扫描的 0.5 mA、0.42 mm 可能读成「住 5 mA」「住 42 mm」。只核对有单位的短答。
    if (value.startswith("住") and value[1:2].isdigit() and _MEASUREMENT.fullmatch(value[1:])
            and _SHORT_MEASUREMENT.fullmatch("".join(question.split()))):
        return _DAMAGED_START
    if (value.startswith("±") and _SHORT_MEASUREMENT.fullmatch("".join(question.split()))
            and (margin := _SCANNED_MARGIN.fullmatch(value[1:]))
            and re.search("[IOlS]", margin["number"]) and re.search(r"[\d.·,]", margin["number"])):
        return _LOOKALIKE_DIGIT
    fragment = _READING_FRAGMENT.fullmatch(value)
    if not fragment and not re.fullmatch(r"±(?:\d+0/0)?", value):
        return
    if not _SHORT_MEASUREMENT.fullmatch("".join(question.split())):
        return
    if not fragment:
        return "读数可能不完整，请对照原页核对 ± 后的数值和百分号。"
    if fragment["partial"]:
        return _FACTOR_WARNING
    return "读数只识别到单位或符号。若题目要求具体数值，请核对是否漏读。"


_SCANNED_MARGIN = re.compile(
    r"(?P<number>[\dIOlS]+(?:[.·,][\dIOlS]+)?)(?P<unit>[pnumkcMμ]?[AVWFΩmg]|k?Hz|%|[0O]/[0O])")


def _damaged_tolerance(question, nominal, tolerance):
    """低清扫描会把 ±1% 读成 ±I%，也可能同时损坏两边的数字。"""
    if (not re.search("[IOlS]", tolerance) or _IDENTIFIER.search(question)
            or not (_QUANTITY.search(question) or _RESISTANCE.search(question))):
        return False
    left = _SCANNED_MARGIN.fullmatch(re.sub(r"^[+−–—-]", "", "".join(nominal.split())))
    right = _SCANNED_MARGIN.fullmatch("".join(tolerance.split()))
    if (not left or not right or not re.search(r"\d", left["number"])
            or not re.search("[IOlS]", right["number"])):
        return False
    # 一侧必须是实际读数。电学公式中的 I V、任意字母和另一种量纲的单位都不足以判断。
    if right["unit"] == "%" or "/" in right["unit"]:
        return True
    return (left["unit"][-1] == right["unit"][-1]
            and bool(re.search(r"[\d.·,]", right["number"])))


def _tolerance_issue(question, answer, *, blank=False, margin_only=False):
    """容差可能丢失百分号，也可能遮住前一项原有的单位疑点。仅检查一个完整的短读数。"""
    if ("±" not in answer or len(answer) > 64 or len(question) > 128
            or _CODE_CONTEXT.search(question) or _EXPRESSION.search(question)):
        return
    nominal, _, tolerance = answer.partition("±")
    nominal, tolerance = nominal.strip(), tolerance.strip().rstrip("。.")
    if not nominal or "±" in tolerance:
        return
    if _damaged_tolerance(question, nominal, tolerance):
        return "容差中有形似数字的字母，请对照原页核对 ± 两侧的数字、小数点和单位。"
    # 分开的两个空也可能正好以 ± 相连，不能断定丢失了后一个读数。
    if (not tolerance and not blank) or _BROKEN_PERCENT.fullmatch("".join(tolerance.split())):
        if _MEASUREMENT.fullmatch(nominal):
            return "读数可能不完整，请对照原页核对 ± 后的数值和百分号。"
        return
    if margin_only or not _MEASUREMENT.fullmatch(tolerance):
        return
    if _degree_reading(question, nominal):
        return _DEGREE_HINT
    if issue := _unit_issue(question, nominal):
        return issue
    if _MEASUREMENT.fullmatch(nominal):
        return _unit_issue(question, tolerance)


def _parallel_reading_issue(question, answers):
    """只给完整的并列短读数共用题干，避免把单位借给另一道题或一段公式。"""
    if (not 2 <= len(answers) <= 8 or len(question) > 256
            or _IDENTIFIER.search(question) or _CODE_CONTEXT.search(question)):
        return
    units = []
    for answer in answers:
        if len(answer) > 64:
            return
        if part := _SHORT_VALUE.fullmatch("".join(answer.split())):
            units.append(part[1])
        elif scan := _SCANNED_ELECTRIC.fullmatch(_compact_sign(answer)):
            units.append(scan["unit"] or scan["broken"])
        else:
            return
    # 低清扫描的探头读数可能都写成 mv。要求每项都像同类读数，避开动量公式里的 mv。
    if (_PROBE_LABEL.fullmatch(question.strip()) and len({unit.lower() for unit in units}) == 1
            and units[0].lower() in {"mv", "ma"} and any(unit[-1].islower() for unit in units)):
        return _ELECTRICAL_CASE
    question = _PLURAL_QUANTITY.sub(r"\1", question)
    for answer in answers:
        if _degree_reading(question, answer):
            return _DEGREE_HINT
        if issue := _ohm_issue(question, answer) or _unit_issue(question, answer):
            return issue


def _measurement_issue(row, previous, marker, raw):
    # 问句后「答 ·」等仍由制卡流程拦截。在同一行或紧接的答案行上提前提示读数疑点。
    if not marker and (damaged := _DAMAGED_ANSWER.search(row)):
        if damaged.start() or previous.endswith("?"):
            marker = damaged
    explicit = True
    if marker:
        answer = row[marker.end():]
        question = row[:marker.start()] or previous
    elif (previous.endswith((":", "：")) and (label := ANSWER.search(previous))
          and label.end() == len(previous)):
        answer, question = row, previous[:label.start()]
    elif "=" in row:
        explicit = False
        answer, question = row, row
    else:
        return
    if _IDENTIFIER.search(question):
        return
    if explicit and _degree_reading(question, answer):
        return _DEGREE_HINT
    if issue := _ohm_issue(question, answer):
        return issue
    if explicit and len(answer) <= 512 and not BLANK.search(question) and not CLOZE_START.search(question):
        parts = _READING_SEPARATOR.split(answer, maxsplit=8)
        if issue := _parallel_reading_issue(question, [part.strip() for part in parts]):
            return issue
    if explicit and (issue := _incomplete_reading(question, answer)):
        return issue
    if explicit and (issue := _tolerance_issue(question, answer)):
        return issue
    if explicit and len(answer) <= 64 and len(question) <= 80:
        prompt = "".join(question.split())
        value = "".join(answer.split())
        if _ELECTRICAL_READING.fullmatch(prompt) and re.fullmatch(r"[+±−一-]?\d+(?:[.,·]\d+)?[。.]*", value):
            return "电学读数只识别到数字和符号，请对照原页核对单位是否漏读。"
        if _LENGTH_UNIT.fullmatch(prompt) and value.rstrip("。.") in {"um", "pm", "prn", "urn", "gm", "wm"}:
            return _MICRO_HINT
    if explicit and not _CODE_CONTEXT.search(question) and (issue := _formula_issue(question, answer)):
        return issue
    if explicit and _broken_field(question, answer):
        return _FIELD_HINT
    if explicit and _damaged_power(question, answer):
        return _POWER_HINT
    if explicit and "=" in answer and _equation_issue(answer, question, raw):
        return "等式可能有误，请对照原页核对运算符、等号和数字。"
    # WinRT 可能把十的负指数读成方框或部首「囗」，不把汉字「口」当作占位符。
    if re.search(r"(?<![A-Za-z\d])1\s*0\s*[囗□]", answer):
        return "数字 10 后出现方框形字符，请对照原页核对指数和负号。"
    # 科学记数法的上标可能变成普通数字或直接消失。没有题干提示时只检查异常负号和换算单位。
    if len(answer) <= 64 and (power := _FLAT_POWER.fullmatch("".join(answer.split()))):
        tail = power["tail"]
        if tail == "一":
            return _EXPONENT_WARNING
        if (_NOTATION.search("".join(question.split())) or tail.startswith("一")
                or (power["unit"] and "等于多少" in question and re.fullmatch(r"[1-9]", tail))):
            return "请核对科学记数法中 10 的上标和负号，留意指数被读成普通数字或遗漏。"
    return _unit_issue(question, answer)


def _blank_unit_issues(row, previous, marker):
    """只核对明确的填空。单位可能留在空的后面，答标后只写了数字。"""
    if not CLOZE_START.search(row):
        if not marker:
            return
        prompt = previous + "\n" + row if marker.start() == 0 else row
        if not BLANK.search(prompt):
            return
        try:
            filled = blank_sides(prompt)
        except ValueError:
            return
        if not filled:
            return
        row = filled[0]
    # 第二个空的局部题干可能只剩「和」。只在空之间全是连接词时共用第一处的题干。
    fields = cloze_contexts(row)
    if 2 <= row.count("{{c") <= 8:
        fields = list(fields)
        if len(fields) >= 2 and all(BLANK_JOINER.fullmatch(before) for before, _, _ in fields[1:]):
            if issue := _parallel_reading_issue(fields[0][0], [answer for _, answer, _ in fields]):
                yield issue
    for before, answer, after in fields:
        if not answer or len(answer) > 64:
            continue
        if _broken_model(before, answer, blank=True):
            yield f"请对照原页核对{SCAN_FRAGMENTS['broken_model']}。"
            continue
        if _IDENTIFIER.search(before) or _CODE_CONTEXT.search(before):
            continue
        if _degree_reading(before, answer):
            yield _DEGREE_HINT
        # 温度单位在空外时，答标和填空编号会隔断数字和度数符号。「。C」也要先于分句检查。
        if (_TEMPERATURE.search(before) and re.fullmatch(r"[+±−一–—-]?\d+(?:[.,·]\d+)?", "".join(answer.split()))
                and re.match(r"\s*[0O。]\s*[CF]\s*(?:[,.，。;；、!?！？]|$)", after, re.I)):
            yield _DEGREE_HINT
        suffix = _blank_suffix(after)
        reading = answer + " " + suffix if suffix else answer
        if suffix in ("C", "F") and _degree_reading(before, reading):
            yield _DEGREE_HINT
        if issue := _ohm_issue(before, reading):
            yield issue
        if _broken_field(before, reading):
            yield _FIELD_HINT
        if _damaged_power(before, reading):
            yield _POWER_HINT
        question = before.rstrip("是为 ") + "?"
        if issue := _tolerance_issue(question, answer + " " + after, blank=True):
            yield issue
        if incomplete := _incomplete_reading(question, reading):
            yield incomplete
        # 上标也可能在空外，例如「面积 {{c1::2 m}}²」。先核对完整读数，再判断是否漏了上标。
        issue = _formula_issue(before, answer) or _unit_issue(before if suffix else question, answer)
        if not issue and suffix:
            issue = _unit_issue(question, answer + " " + suffix)
        if issue:
            yield issue
        elif not incomplete and (kind := _blank_fragment(before, reading)):
            yield f"请对照原页核对{SCAN_FRAGMENTS[kind]}。"


def _unit_issue(question, answer):
    # 仅看带单位的短数值。保留正常的三位分组，不把算式、列表或型号当成读数。
    value = _MEASUREMENT.fullmatch(answer) if len(answer) <= 64 else None
    if value and value["sign"] in {"·", "∙", "⋅"}:
        return "数值前有点号，请对照原页核对正负号和小数点。"
    if value and value["sign"] in {"–", "—"}:
        return "数值前的长横线可能是负号，请对照原页核对正负号、数字和小数点。"
    if value and _SPLIT_DIGITS.search(value["number"]):
        return "带单位的数值中有分开的数字，请对照原页核对数值和小数点。"
    # 只有题干明确指出物理量，才把 nc、IIF 等当作可疑单位。
    if len(answer) <= 64:
        nano = re.fullmatch(r"[+±−-]?\d+(?:[.,·]\d+)?(nr-|IIF|nc)[。.]*", "".join(answer.split()))
        if nano and not _CODE_CONTEXT.search(question):
            if nano[1] == "nc" and re.search(r"电荷|\bcharge\b", question, re.I):
                return "电荷读数的单位大小写可能有误，请对照原页核对 nC。"
            if nano[1] != "nc" and _ELECTRICAL_QUANTITY["F"].search(question):
                return "电容读数的单位可能识别有误，请对照原页核对 nF。"
    if len(answer) <= 64 and _QUANTITY.search(question) and not _CODE_CONTEXT.search(question):
        compact = "".join(answer.split())
        if not _EXPRESSION.search(question) and (scan := _SCANNED_ELECTRIC.fullmatch(_compact_sign(answer.strip()))):
            unit = scan["unit"] or scan["broken"]
            if _ELECTRICAL_QUANTITY[unit[-1].upper()].search(question):
                if scan["ten"]:
                    return _LOOKALIKE_DIGIT
                if unit.startswith("rn"):
                    return "电学单位中的 rn 可能是毫的符号 m，请对照原页核对。"
                return "电压单位可能识别有误，请对照原页核对微符号 μ 和字母大小写。"
        if (re.search(r"功率|\bpower\b", question, re.I)
                and re.fullmatch(r"[+±−-]?\d+(?:[.,]\d+)?[mM]w[。.]*", compact)):
            return "功率单位大小写可能有误，请对照原页核对 mW（毫瓦）或 MW（兆瓦）。"
        if unit := re.fullmatch(r"[+±−-]?\d+(?:[.,·]\d+)?[mM]([va])[。.]*", compact):
            if _ELECTRICAL_QUANTITY[unit[1].upper()].search(question):
                return _ELECTRICAL_CASE
        if suspect := _PREFIX_REVIEW.fullmatch(compact):
            # “2pw” 也可能是变量的倍数。不能仅凭题干提到“单位符号”就略过实际读数。
            if (re.fullmatch(r"[+−-]?\d+[A-Za-z]+[。.]*", answer.strip())
                    and re.search(r"变量|表达式|\b(?:variable|expression)s?\b", question, re.I)):
                return None
            if suspect["length"] and _MICRO_LENGTH.search(question) and not re.search(
                    r"时[长间刻]|\b(?:duration|time|hours?)\b", question, re.I):
                return _MICRO_HINT
            if (unit := suspect["electric"]) and _ELECTRICAL_QUANTITY[unit[-1].upper()].search(question):
                return "请对照原页核对电学单位，留意微符号 μ 及前缀大小写对量级的影响。"
        reading = _READING.fullmatch(compact)
        if reading and re.search(r"[IO巧]|\dS\d", reading["number"]):
            # 全是字母时要求数值和单位之间有间隔。电学单位前至少两个疑似数字，避开 I V。
            if (re.search(r"\d", reading["number"]) or re.search(r"[IO]\s+[kcdmμu]?[mg]", answer)
                    or re.search(r"[IO]{2}\s+[kμm]?[AVWw]", answer)):
                return _LOOKALIKE_DIGIT
        if _BROKEN_METRE.fullmatch(compact):
            return "单位中的 m 可能被读成连续的字母或数字，请对照原页核对单位。"
    if _missing_unit_power(question, answer):
        return "单位中的上标可能漏读或识别有误，请对照原页核对单位和指数。"


_SKIP_EQUATION = re.compile(
    r"约|近似|估算|保留|取整|舍入|进制|判断|错误|错例|反例|错的|不成立|"
    r"\b(?:round\w*|approx\w*|estimate\w*|integer|incorrect|wrong|false|invalid|binary)\b", re.I)


def _equation_issue(answer, question, raw):
    # 归一化会把 2² 变成 22，不能用归一化后的指数或下标直接验算。
    if len(answer) > 80 or _SKIP_EQUATION.search(question) or re.search(r"[⁰¹²³⁴⁵⁶⁷⁸⁹₀-₉]", raw):
        return False
    return equation_matches("".join(answer.split())) is False


def _component_issue(prompt):
    if len(prompt) > 256 or ("R" not in prompt and "C" not in prompt):
        return False
    if _IDENTIFIER.search(prompt) or _CODE_CONTEXT.search(prompt):
        return False
    for label in _COMPONENT.finditer(prompt):
        if label[1].isdigit():
            continue
        tail = prompt[label.end():].strip()
        if _COMPONENT_AFTER.match(tail):
            return True
        before = prompt[:label.start()]
        if not _EXPRESSION.search(prompt):
            # 短题可能没有 of，如 Capacitance Cl?。量名必须对应元件，不能把独立的 Cl 或 RI 当成编号。
            name = _COMPONENT_NAMES[prompt[label.start()]]
            if (tail == "?" and re.search(name + r"\s*$", before, re.I)
                    or re.fullmatch(name + r"\s*\?", tail, re.I)):
                return True
        if (_COMPONENT_BEFORE.search(before)
                and tail.startswith(("?", "为", "是", "约", "=", "___", "{{"))):
            return True
    return False


def _mixed_identifier(row, previous, marker) -> bool:
    # 仅检查明确答标后的短编号。单独的汉字前缀、英文字母 O 或 I 都不足以判定有疑点。
    if not marker or not _IDENTIFIER.search(row[:marker.start()] if marker.start() else previous):
        return False
    value = "".join(row[marker.end():].split()).rstrip("。.")
    if re.fullmatch(r"[A-Za-z]{1,6}型[0-9]{1,6}[A-Za-z]?", value):  # 如 Z 型 300
        return False
    if not re.fullmatch(r"[A-Za-z0-9_./+#°|\u3400-\u9fff-]{4,64}", value) or not _INTERRUPTED.search(value):
        return False
    return (re.search("[A-Za-z]", value) is not None and re.search("[0-9]", value) is not None
            and len(re.findall(r"[\u3400-\u9fff]", value)) <= 2)


def _word_with_digit(row, context):
    # 英文小字可能把字母读成 0 或 1。短缩写和编号不据此判断，提示中不回显原词。
    if "0" not in row and "1" not in row:
        return False
    if _IDENTIFIER.search(context) or _CODE_CONTEXT.search(context) or _FORMULA.search(context):
        return False
    return any(sum(c.islower() for c in m[0]) >= 4 for m in _DIGIT_IN_WORD.finditer(row))


def _broken_word_prompt(row, marker):
    # 中文识别有时把 color 读成「（ 0 《 or」。只定位短英文题面内不成对的书名号。
    if "《" not in row and "》" not in row:
        return False
    prompt = row[:marker.start()] if marker else row
    word = "".join(QUESTION.sub("", prompt).split())
    return (word.count("《") != word.count("》") and re.fullmatch(r"[A-Za-z01()《》]{3,32}\?", word)
            and sum(c.isalpha() for c in word) >= 2)


def ocr_language_warning(text, language):
    """中文引擎可能读出像英文的错词，即使问答数量正确。只在识别后提醒核对。"""
    if not language or language.split("-")[0].lower() != "zh":
        return
    words = re.findall(r"[a-zA-Z]{2,}", text)
    letters = sum(map(len, words))
    if len(words) >= 6 and letters >= 32 and letters >= sum(c.isalpha() for c in text) * 0.85:
        return "当前使用中文识别，结果以拉丁字母为主。若原页是英文且本机有英语（如 en-US），可切换后重新识别并对照原稿。"


def _kilo_issue(compact, previous):
    if "干" not in compact:
        return False
    if _KILO.search(compact) or _KILO_NUMBER.search(compact):
        return True
    # 单独的「一干」也有其他含义。只参考本题或紧邻的数量问句，不跨空行。
    match = _KILO_ANSWER.search(compact)
    if not match:
        return False
    prompt = compact[:match.start()] or previous
    return "?" in prompt and re.search(r"多少|等于|几倍", prompt) is not None


def _choice_checks(rows, checks):
    # 只核对完整选择题。复用制卡时的编号配对和选项范围，避免把分值或解析算进选项。
    def candidate(row):
        return _SPLIT_DIGITS.search(row) or re.search(r"分|[点點]|points?\b|pts?\b", row, re.I)

    if not any(map(candidate, rows)):
        return
    for entry, _, number in numbered_rows(rows):
        if not candidate(entry):
            continue
        block = choice_block(entry.splitlines())
        if not block or not block.sides:
            continue
        prompt = block.sides[0].split("\n", 1)[0]
        if _CODE_CONTEXT.search(prompt) or _IDENTIFIER.search(prompt) or _NUMBER_LIST.search(prompt):
            continue
        if score := CHOICE_SCORE.search(prompt):
            value = score["points"]
            if re.search(r"[IOl(),]|\d\s+\d", value, re.I):
                checks.setdefault("选择题分值中有字母、空格或异常标点，请核对数字和小数点。", []).append(number)
            # 括号和字母有时会被识别为单个汉字或数字。不能反推原字母。
            if not block.filled and _PICK_FRAGMENT.search(prompt[:score.start()]):
                checks.setdefault("问号和分值之间有可疑字符，请核对是否漏读了选项字母。", []).append(number)
        for offset, value in block.options:
            if len(value) > 64 or not _SPLIT_DIGITS.search(value):
                continue
            compact = "".join(value.split())
            if re.fullmatch(r"[+±−–—-]?\d+(?:\.\d+)?[。.]*", compact) or _MEASUREMENT.fullmatch(compact):
                checks.setdefault("选项中有分开的数字，请对照原页核对数值和小数点。", []).append(number + offset)


# 补录值本身可能完全合法。仅核对短读数的一处符号或前缀差异，不替换原文。
_REVISION_READING = re.compile(
    r"(?P<sign>[+−-]?)(?P<number>\d+(?:\.\d+)?)(?:(?:\s*[×x]\s*10)?(?P<exponent>[⁻⁺]?)[⁰¹²³⁴⁵⁶⁷⁸⁹]+)?"
    r"(?:\s*(?P<prefix>[pnµμmMk]?)(?P<unit>[AVFWΩmg]|V/m|(?<=n)C|Hz|(?<=[pµμmM])H|(?<=[pµμ])s|dBm?|°[CF]|[℃℉%]|m/s|[厘千毫]?米|度))?[。.]*")


# 英文识别可把 10⁻³ 读成 1003 或 1023，也会把 10^ 读成 IOA 或把上标负号读成等号。单看这些数字无法断定有错。
_POWER_READING = re.compile(
    r"(?P<lead>[+−-]?[0-9](?:\.[0-9]+)?\s*[×x]\s*)?"
    r"(?P<base>10|IO)(?:\s*(?P<mark>[A=^])\s*)?(?P<sign>[+−一—–-]?)\s*(?P<digits>[0-9]{1,3})"
    r"(?P<tail>(?:\s*(?:[pµμnmMk]?(?:[AVFCWJΩmg]|V\s*/\s*m|Hz)|[kcdm]?m[23²³]|m\s*/\s*s[2²]?))?[。.]*)")
_NORMAL_EXPONENT = str.maketrans("⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻", "0123456789+-")
_RAISED = str.maketrans("0123456789+-−", "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁻")


def _operator_spacing(operator):
    """旧包只有完整题答的摘要。仅在运算符左右各核对零或一个空格。"""
    return operator, " " + operator, operator + " ", " " + operator + " "


def power_variants(value):
    """只提出带明确上标或 ^ 的旧写法。须再核对完整题答，不能用来匹配旧标识。"""
    if len(value) > 64 or ("10" not in value and "IO" not in value):
        return
    text = _TEN_POWER.sub(r"\1^", value).translate(_NORMAL_EXPONENT)
    if not (part := _POWER_READING.fullmatch(text)):
        return
    digits, sign = part["digits"], part["sign"]
    if part["mark"] == "^" and part["base"] == "10" and sign not in {"一", "—", "–"}:
        # 10^3 与 10³ 数值一致，正常转换记号无需提醒。
        signs = ("", "+") if sign in ("-", "−") else ("-", "−")
    elif sign:
        signs = ("+",) if sign == "+" else ("-", "−")
    else:
        signs = ("", "-", "−")
    exponents = {s + digits for s in signs}
    if not sign and not part["mark"] and len(digits) > 1 and digits[0] in "02":
        exponents.update(s + digits[1:] for s in ("-", "−"))
        # 实测 10⁻⁶ 和 10⁻⁹ 都可变为 1000，10⁻¹⁹ 可变为 10010。只核对末位的 6 和 9。
        if digits.startswith("0") and digits.endswith("0"):
            exponents.update(s + digits[1:-1] + d for s in ("-", "−") for d in "69")
    lead, tail = part["lead"] or "", part["tail"]
    suffixes = {tail}
    if tail.strip(" 。."):
        # 读数与单位之间的单个空格可能消失或新出现，单位及其大小写必须相同。
        suffixes.update((tail.lstrip(), " " + tail.lstrip()))
        if "/" in tail:
            # V / m 和 V/m 哪一边来自旧稿都要核对，不能只把本次的空格去掉。
            left, right = (part.strip() for part in tail.split("/", 1))
            suffixes.update(space + left + slash + right
                            for slash in _operator_spacing("/") for space in ("", " "))
    suffixes |= {suffix.translate(_RAISED) for suffix in suffixes}
    powers = {"^" + e for e in exponents} | {e.translate(_RAISED) for e in exponents}
    # 系数的负号可能换了字形。保留正负方向和数字，不用相反的系数核对指数。
    prefixes = {lead, lead.replace("x", "×")}
    if lead:
        # 识别时乘号两侧可能被加空格。仅调整分隔，不合并数字。
        coefficient = lead.rstrip()[:-1].rstrip()
        prefixes.update(coefficient + mark for op in ("×", "x") for mark in _operator_spacing(op))
    if lead.startswith(("-", "−")):
        prefixes |= {("-" if p.startswith("−") else "−") + p[1:] for p in prefixes}
    for prefix in prefixes:
        for suffix in suffixes:
            for power in powers:
                yield prefix + "10" + power + suffix


_TEMPERATURE_READING = re.compile(
    r"(?P<sign>[+±−一–—-]?)(?P<space>\s*)(?P<number>(?:\d+(?:\.\d+)?\s*(?:to|至|到|~|–|—|-)\s*[+−-]?)?"
    r"\d+(?:\.\d+)?|O)\s*(?:(?P<mark>[oO。•]|(?<=\s)0)?\s*(?P<unit>[CFcf]))?(?P<end>[。.]?)")


def temperature_variants(value):
    """只提出含明确度数符号的旧读数，不能仅凭 300C 断定数字 0 是误识别。"""
    if len(value) > 64 or not (m := _TEMPERATURE_READING.fullmatch(value)):
        return
    sign, number = m["sign"], m["number"]
    signs = set(_same_sign("-" if sign in ("–", "—", "一") else sign))
    if m["space"]:
        signs.update(prefix.rstrip() + m["space"] for prefix in tuple(signs))
    if not sign:
        # 负号与度数符号可能一起漏读。只有旧题含明确的温度单位才能命中。
        signs.update(_same_sign("-"))
    if number == "O":
        if not m["unit"]:
            return
        number = "0"
    values = [number]
    if m["unit"] and not m["mark"] and number.endswith("0") and number[-2:-1].isdigit():
        values.append(number[:-1])
    for unit in (m["unit"] or "CF").upper():
        for symbol in ("°" + unit, "℃" if unit == "C" else "℉"):
            for prefix in signs:
                for reading in values:
                    for gap in ("", " "):
                        yield prefix + reading + gap + symbol + m["end"]


def _compact_sign(value):
    return re.sub(r"^([+−-])[ \t]+(?=\d)", r"\1", value)


def _same_sign(sign):
    if sign in ("-", "−"):
        return ("-", "−", "- ", "− ")
    return (sign, sign + " ") if sign in ("+", "±") else ("",)


# 仅对照旧答，不凭单独的 Q、PA 或一串数字推断物理量。
_UNIT_READING = re.compile(
    r"(?P<sign>[+−-]?)(?P<number>\d+(?:\.\d+)?)"
    r"(?:\s*(?P<unit>[kM]?[QO]|[kM]0|(?<=\s)(?:0|[1Il]<[0OQ]|1-IF)|[mkM]?v|"
    r"(?P<nano>nr-|IIF|nc)|(?P<micro>P[AF]|VIA|EIF|[pu]rn|[gw]m|[uv]s|pv|[pg]w|W[AV])))?(?P<end>[。.]?)")
_MISSING_UNITS = ("Ω", "kΩ", "MΩ", "V", "mV", "A", "mA", "μA", "µA", "F", "μF", "µF", "nF", "pF",
                  "W", "kW", "Hz", "kHz", "%", "μm", "µm", "μV", "µV", "nC", "nA", "dB")


def unit_variants(value):
    """短读数的单位可能漏读、字形相近或大小写有误。数字必须匹配同一条旧题答。"""
    if len(value) > 64:
        return
    value = _compact_sign(value)
    resistance = _SCANNED_OHM.fullmatch(value)
    scan = _SCANNED_ELECTRIC.fullmatch(value)
    match = resistance or scan or _UNIT_READING.fullmatch(value)
    if not match:
        return
    unit, number = match["unit"], match["number"]
    if resistance:
        # 保留小数位、正负号和量级。只用于完整旧答案比对。
        number = resistance["icq"] or "".join(number.split()).replace("I", "1").replace("O", "0")
        unit = "kΩ" if resistance["icq"] else unit[:-1] + "Ω"
    elif scan:
        unit, number = unit or scan["broken"], number or "10"
    numbers = {number}
    if scan and unit.startswith("rn"):
        units = ("m" + unit[-1],)
    elif scan and unit in ("PA", "HF", "WV", "gW", "gv", "pF"):
        # 只在完整旧答案也相符时提醒，不能把独立的 pF 判为 μF 或直接写回 10。
        symbol = unit[-1].upper()
        units = ("μ" + symbol, "µ" + symbol)
        if unit in ("PA", "pF"):
            units += ("p" + symbol,)
    elif scan or resistance:
        units = (unit,)
    elif not unit:
        units = _MISSING_UNITS
    elif "<" in unit:
        units = ("kΩ",)
    elif unit.endswith(("Q", "O", "0")):
        units = (unit[:-1] + "Ω",)
        # 小图可能同时把 4.7 kΩ 读成 47 kQ。只复查数字顺序相同的读数。
        if "." not in number and 2 <= len(number) <= 8:
            numbers.update(number[:i] + "." + number[i:] for i in range(1, len(number)))
    elif match["nano"]:
        units = ("nC",) if unit == "nc" else ("nF",)
    elif match["micro"]:
        # 英文识别可把 μm 读成 prn，μV 读成 pv 或 WV，pA 也可能变成 PA。
        symbol = unit[-1].upper()
        if unit.endswith(("m", "rn")):
            symbol = "m"
        elif unit.endswith("s"):
            symbol = "s"
        units = ("μ" + symbol, "µ" + symbol)
        if unit.startswith(("p", "P")):
            units += ("p" + symbol,)
    elif unit.endswith("v"):
        units = (unit[:-1] + "V",)
    else:
        units = ("μ" + unit[-1], "µ" + unit[-1])
    signs = _same_sign(match["sign"])
    if not unit and not match["sign"]:
        # 扫描件有时只留下数字，负号和单位一起消失。仍须逐字命中同题旧答案。
        signs += ("-", "−")
    for sign in signs:
        for reading in numbers:
            for symbol in units:
                for space in ("", " "):
                    yield sign + reading + space + symbol + match["end"]


def _reading_tails(match):
    """仅在核对其他差异时兼容同一温标的两种写法，保留指数、单位前缀和句末符号。"""
    value = match.string
    tails = {value[match.end("number"):]}
    if match["unit"]:
        power = value[match.end("number"):match.start("prefix")].rstrip()
        units = [value[match.start("prefix"):]]
        other = {"°C": "℃", "℃": "°C", "°F": "℉", "℉": "°F"}.get(match["unit"])
        if other and not match["prefix"]:
            units.append(other + value[match.end("unit"):])
        tails.update(power + gap + unit for gap in ("", " ") for unit in units)
    return tails


def decimal_variants(value):
    """只变动小数点位置，数字次序、正负方向和单位须与整条旧答案相符。"""
    if len(value) > 64:
        return
    value = _compact_sign(value)
    if not (match := _REVISION_READING.fullmatch(value)):
        return
    number = match["number"]
    digits = number.replace(".", "")
    if not 2 <= len(digits) <= 12 or not digits.isascii() or not digits.strip("0"):
        return
    signs = _same_sign(match["sign"])
    tails = _reading_tails(match)
    for i in range(1, len(digits) + 1):
        reading = digits if i == len(digits) else digits[:i] + "." + digits[i:]
        if reading != number:
            for sign in signs:
                for tail in tails:
                    yield sign + reading + tail


_PREFIX_QUANTITIES = {**_ELECTRICAL_QUANTITY, "Ω": _RESISTANCE, "Hz": re.compile(r"频率|\bfrequency\b", re.I)}
_EXPONENT_QUANTITIES = {
    **_PREFIX_QUANTITIES, "C": re.compile(r"电荷|\bcharge\b", re.I),
    "g": re.compile(r"质量|重量|\b(?:mass|weight)\b", re.I), "J": re.compile(r"能量|\benergy\b", re.I),
}
_METER_PREFIXES = {"A": "mμµn", "V": "mμµk", "F": "mμµnp", "W": "mμµkM", "Hz": "kM", "Ω": "M"}


def meter_unit(question):
    """只给明确的单一量名核对前缀缺失，排除型号、公式及其他单位恰好相同的短答。"""
    if not short_meter_prompt(question) or _IDENTIFIER.search(question):
        return
    # "Current speed?" 中的 current 不是电流。只认直接量名、常见限定词及元件编号。
    prompt = re.sub(r"^(?:input|output|rated|total|peak|nominal|supply|operating|load)\s+", "", question, flags=re.I)
    compact = "".join(prompt.split()).replace("？", "?")
    if (_SHORT_MEASUREMENT.fullmatch(compact)
            or re.fullmatch(r"(?:电容值?C|电阻R|capacitanceC|resistanceR)[0-9]{1,4}\?", compact, re.I)):
        return next((unit for unit, pattern in _PREFIX_QUANTITIES.items() if pattern.search(question)), None)


def reading_variants(value, *, expected_unit=None):
    """只用于与同题的完整旧题答核对。不会将候选值加入导出或传给网页。"""
    if len(value) > 64:
        return
    value = _compact_sign(value)
    if not (match := _REVISION_READING.fullmatch(value)):
        return

    def changed(group, replacements):
        start, end = match.span(group)
        for symbol in replacements:
            # 先改变一处有意义的符号，再核对等价的负号和空格，不能只因排版差异提示改答。
            other = _REVISION_READING.fullmatch(value[:start] + symbol + value[end:])
            if not other:
                continue
            tails = _reading_tails(other)
            for sign in _same_sign(other["sign"]):
                for tail in tails:
                    yield sign + other["number"] + tail

    yield from changed("sign", ("", "+") if match["sign"] in ("-", "−") else ("-",))
    if match["exponent"] is not None:
        yield from changed("exponent", ("", "⁺") if match["exponent"] == "⁻" else ("⁻",))
    prefix, unit = match["prefix"], match["unit"]
    if unit in ("F", "A", "V", "W", "m", "H", "s"):
        if prefix in ("μ", "µ", "p"):
            yield from changed("prefix", ("μ", "µ") if prefix == "p" else ("p",))
        elif unit != "m" and prefix in ("m", "M"):
            yield from changed("prefix", ("M" if prefix == "m" else "m",))
    elif unit == "Ω" and prefix in ("", "k"):
        yield from changed("prefix", ("k" if not prefix else "",))
    # 两种读数都可能正确。数值、单位及题干明确相符时才核对前缀的增减。
    if unit and unit == expected_unit and (prefixes := _METER_PREFIXES.get(unit)):
        if not prefix:
            yield from changed("prefix", prefixes)
        elif prefix in prefixes:
            yield from changed("prefix", ("",))


def _reading_with_tolerance(value):
    if len(value) > 64 or "\n" in value or "\r" in value:
        return
    reading, _, tolerance = value.partition("±")
    match = _REVISION_READING.fullmatch(tolerance.lstrip(" "))
    if (not match or match["sign"] or match["exponent"] is not None or not match["unit"]
            or (match["unit"] == "%" and match["prefix"])):
        return
    return reading.rstrip(" "), match


def _complete_tolerance(value):
    parts = _reading_with_tolerance(value)
    return bool(parts and (reading := _REVISION_READING.fullmatch(parts[0])) and reading["unit"])


_SERIES_DIVIDER = re.compile(r"([、，；;和与及]|(?<!\d),|\band\b)", re.I)
_SERIES_LABEL = re.compile(r"([甲乙丙丁戊己庚辛]|[A-Za-z]{1,4}\d{0,3})\s*[:：=为]\s*")


def _nominal(value):
    return "".join(value.partition("±")[0].split()).replace("−", "-").rstrip("。.")


def _parallel_values(answer):
    """只拆同一行的 2 至 8 个短读数，保留分隔符和元件标号用于逐项核对。"""
    if len(answer) > 640 or "\n" in answer or "\r" in answer:
        return
    parts = _SERIES_DIVIDER.split(answer, maxsplit=8)
    if not 3 <= len(parts) <= 15:
        return
    labels, values = [], []
    for part in parts[::2]:
        value = part.strip()
        if label := _SERIES_LABEL.match(value):
            labels.append(label[1])
            value = value[label.end():]
        if not short_meter_reading(value):
            # 上标可能已被读成普通数字。仍须有完整单位，之后还要核实旧指数。
            power = len(value) <= 64 and _POWER_READING.fullmatch(value)
            if not power or not power["tail"].strip(" 。."):
                return
        values.append(value)
    if labels and len(set(labels)) != len(values):
        return
    return parts[1::2], labels, values


def _parallel_pairs(original, card):
    if original.front != card.front:
        return
    before, after = _parallel_values(original.back), _parallel_values(card.back)
    if not before or not after or before[:2] != after[:2]:
        return
    _, labels, old_values = before
    new_values = after[2]
    if not labels:
        # 无标签时不把重复值或从别处移来的值当成同一位置的修订。
        left, right = list(map(_nominal, old_values)), list(map(_nominal, new_values))
        if (len(set(left)) != len(left) or len(set(right)) != len(right)
                or any(a != b and (a in right or b in left) for a, b in zip(left, right))):
            return
    unit = meter_unit(card.front)
    return ((f"第 {i} 项", old, new, unit) for i, (old, new) in enumerate(zip(old_values, new_values), 1))


def _located_blanks(front, layout):
    occurrences = {}
    for (number, _), context in zip(layout[1::2], cloze_contexts(front)):
        occurrences[number] = occurrences.get(number, 0) + 1
        yield f"c{number} 第 {occurrences[number]} 处", context


def _blank_meter(before, previous):
    return previous if BLANK_JOINER.fullmatch(before) else meter_unit(_blank_prompt(before))


def cloze_meter_units(front):
    """按答案复查旧摘要时，相同答案所在的每处空都须明确对应同一物理量。"""
    units = {}
    unit = None
    for before, answer, _ in cloze_contexts(front):
        unit = _blank_meter(before, unit)
        if units.setdefault(answer, unit) != unit:
            units[answer] = None
    return units


def _cloze_pairs(original, card, layout):
    unit = None
    for (position, (before, current, _)), (_, old, _) in zip(
            _located_blanks(card.front, layout), cloze_contexts(original.front)):
        unit = _blank_meter(before, unit)
        if old != current:
            yield position, old, current, unit


def reading_positions(original, card, checks):
    """完整旧稿能逐项对齐时返回各类疑点首个位置。不能对齐时仍由调用方核对整题。"""
    if not original or original.card_type != card.card_type:
        return
    if card.card_type == "cloze":
        layout = cloze_layout(original.front)
        if not layout or layout != cloze_layout(card.front):
            return
        pairs = _cloze_pairs(original, card, layout)
    elif card.card_type == "qa":
        pairs = _parallel_pairs(original, card)
        if pairs is None:
            return
    else:
        return
    positions = {}
    for position, old, current, unit in pairs:
        if old == current:
            continue
        if ("±" not in current and _complete_tolerance(old)
                and (card.card_type == "cloze" or _nominal(old) == _nominal(current))):
            positions.setdefault("tolerance", position)
        # 其他项或补充说明可以同时修订。旧读数须完整命中，不拼接多项候选。
        for kind, variants in checks.items():
            if kind not in positions and old in revision_variants(current, variants, expected_unit=unit):
                positions[kind] = position
                break
    return positions


def tolerance_count(card, *, include_partial=False):
    """只数问答的背面或每处填空的答案。不统计题干、提示、背面解析或整句重复。"""
    cloze = card.card_type == "cloze"
    if "±" not in (card.front if cloze else card.back):
        return 0
    answers = (a for _, a, _ in cloze_contexts(card.front)) if cloze else (card.back,)
    if include_partial:
        # 新稿只要仍有 ± 就不据此断言整段漏读，残缺的百分号等另作检查。
        return sum("±" in value for value in answers)
    return sum(_complete_tolerance(value) for value in answers)


def _margin_variants(value, variants, expected_unit):
    """标称值和单位不变时也核对容差。只生成能与完整旧答逐字比对的候选。"""
    if (variants not in (decimal_variants, reading_variants, unit_variants)
            or len(value) > 64 or "\r" in value or "\n" in value):
        return
    left, _, right = value.partition("±")
    nominal = _REVISION_READING.fullmatch(_compact_sign(left.rstrip(" ")))
    margin = _REVISION_READING.fullmatch(right.lstrip(" "))
    if (not nominal or not nominal["unit"] or nominal["exponent"] is not None
            or nominal.end("unit") != len(nominal.string)
            or not margin or margin["sign"] or margin["exponent"] is not None
            or (margin["unit"] == "%" and margin["prefix"])):
        return
    if not margin["unit"]:
        if variants is not unit_variants:
            return
        # 只剩数字，先查百分号及与标称值相同的单位。不能同时移动小数点或推测其他量级。
        units = {"%", nominal["prefix"] + nominal["unit"]}
        end = margin.string[margin.end("number"):]
        readings = (margin["number"] + gap + unit + end for gap in ("", " ") for unit in units)
    elif variants is unit_variants:
        return
    elif variants is reading_variants and nominal["unit"] == expected_unit:
        readings = reading_variants(margin.string, expected_unit=expected_unit)
    else:
        readings = variants(margin.string)
    heads = {sign + nominal["number"] + tail for sign in _same_sign(nominal["sign"])
             for tail in _reading_tails(nominal)}
    same_unit = (variants is reading_variants and nominal["unit"] == margin["unit"]
                 and nominal["prefix"].replace("µ", "μ") == margin["prefix"].replace("µ", "μ"))
    for reading in readings:
        if not reading[0].isdigit():  # 不能把 ± 后的负号当成可选符号
            continue
        # 同一印刷符号可能两次都读错，如 22 μF ±0.2 μF 变成 22 pF ±0.2 pF。
        # 两侧均无指数，且容差不带符号，reading_variants 在这里仅替换单位前缀。
        candidates = heads
        if same_unit and (prior := _REVISION_READING.fullmatch(reading)):
            prefixes = ("μ", "µ") if prior["prefix"] in ("μ", "µ") else (prior["prefix"],)
            # 当前候选只搭配自己的前缀，不让上一轮的 mV 和这一轮的 μV 拼成虚假证据。
            candidates = heads | {sign + nominal["number"] + gap + prefix + nominal["unit"]
                                  for sign in _same_sign(nominal["sign"]) for gap in ("", " ") for prefix in prefixes}
        for head in candidates:
            for pm in _operator_spacing("±"):
                yield head + pm + reading


def short_meter_prompt(question):
    """只检查简短的测量题。元件编号须与旧题面完全一致。"""
    if len(question) > 80 or _CODE_CONTEXT.search(question) or _EXPRESSION.search(question):
        return False
    compact = "".join(question.split()).replace("？", "?")
    return (_SHORT_MEASUREMENT.fullmatch(compact)
            or re.fullmatch(r"(?:电容值?C|电阻R|电感L)[0-9]{1,4}\?", compact)
            or re.fullmatch(r"(?:capacitance C|resistance R|inductance L)[0-9]{1,4}[?？]", question, re.I)
            or re.fullmatch(r"(?:电感|时长|持续时间|延迟|上升时间|下降时间|响应时间|脉宽|温度)约?[是为]?(?:多少|多大)?\?", compact)
            or re.fullmatch(r"(?:rise time|fall time|response time|pulse width|delay)[?？]", question, re.I)
            or re.fullmatch(r"(?:[a-z]+ ){0,3}(?:voltage|current|capacitance|inductance|resistance|power|"
                            r"duration|frequency|distance|length|temperature|mass|weight|speed|accuracy)[?？]",
                            question, re.I))


def scan_model_prompts(question):
    """只核对直接问型号的短题，保留其他词和问号。Model 的末字母可能被读作 I 或 1。"""
    if len(question) > 48:
        return
    if re.fullmatch(r"(?:设备|产品|机器|仪器)?型号(?:是什么|是多少|为何)?[?？]", question):
        yield question
    elif match := re.fullmatch(r"(?i:what is (?:the )?)?[Mm]ode([lI1])(?: [Nn]umber)?[?？]", question):
        for char in "lI1":
            yield question[:match.start(1)] + char + question[match.end(1):]


def _broken_model(prompt, value, *, blank=False):
    # 实际扫描中出现 H × ． 300、HX 刁 00 和 0<-200。仅标出短型号内的断点，不猜字母或数字。
    if len(value) > 24:
        return False
    # 低清页中「DX-OI 5」可能把紧挨的数字读成两个字母。仅提醒核对，不在 O、I 与 0、1 之间选边。
    isolated = re.fullmatch(r"[A-Z]{2,6}-(?:O[Il]|[Il]O) +[0-9]", value.strip())
    if not isolated and not re.search(r"[×一刁卜丨|<]| [·.。] ", value):
        return False
    code = "".join(value.split())
    damaged = r"(?:[A-Za-z]{0,5}×[A-Za-z]{0,3}[-.·。一刁]?|[A-Za-z]{1,6}[一刁卜丨|])[0-9]{2,6}[A-Za-z]?"
    # 点号和 <- 只看原来的间距，跳过 HT.301、10 < -200 等普通写法。
    if not (isolated or re.fullmatch(damaged, code)
            or re.fullmatch(r"[A-Za-z]{1,6} +[.·。] +[0-9]{2,6}[A-Za-z]?", value.strip())
            or re.fullmatch(r"[0-9]{1,3}<-[0-9]{2,6}", value.strip())):
        return False
    if blank:
        prompt = _blank_prompt(prompt)
    if len(prompt) > 64:
        return False
    prompt = re.sub(r"^(?:问题?|Q(?:uestion)?)\s*[:·]\s*", "", prompt.strip(), flags=re.I)
    return next(scan_model_prompts(prompt), None) is not None


def scan_model_codes(value):
    """试算短型号里一处形似字符或整串同向误读。只供核对已有完整旧答，不用于修正或分配标识。"""
    if (not 2 <= len(value) <= 20 or not re.fullmatch(r"[A-Za-z0-9](?:[ -]?[A-Za-z0-9])+", value)
            or not re.search(r"[0-9IOl]", value)):
        return
    yield value
    code = value.replace(" ", "")
    # 一次只换一处，允许该字符与紧邻数字之间多出一格，例如「10A」与「1 OA」。
    alternatives = {"0": "O", "O": "0", "1": "Il", "I": "1", "l": "1"}
    forms = set()
    for pos, char in enumerate(value):
        for other in alternatives.get(char, ""):
            before, after = value[:pos], value[pos + 1:]
            forms.add(before + other + after)
            before, after = before.replace(" ", ""), after.replace(" ", "")
            forms.add(before + other + after)
            if before[-1:].isdigit():
                forms.add(before + " " + other + after)
            if after[:1].isdigit():
                forms.add(before + other + " " + after)
    for table in ({"O": "0", "I": "1", "l": "1"}, {"0": "O", "1": "I"}, {"0": "O", "1": "l"}):
        changed = value.translate(str.maketrans(table))
        forms.update((changed, changed.replace(" ", "")))
    yield from sorted(forms - {value, code})


SCAN_FRAGMENTS = {
    "missing_factor": "乘号与单位之间是否漏了数字或指数",
    "truncated_factor": "乘号后是否漏了数字、指数或单位",
    "unclear_length": "长度单位中形似的字母",
    "missing_exponent": _EXPONENT_HINT,
    "unclear_unit": "单位字母和上标",
    "unclear_power": "数字 10、上标和指数的正负号",
    "unclear_degree": "温度读数中的度数符号",
    "unclear_angle": _ANGLE_HINT,
    "split_measurement": "题面中可能拆成偏旁的字及对应读数",
    "broken_model": "型号中的字母、连接符和数字是否连贯",
    "unclear_ohm": "电阻数值、Ω 和可能附带的容差百分号",
    "unclear_tolerance": "容差中的数字、单位和百分号",
}


def _separated_degree_zero(question, value):
    # 只在明确温度题中提示单独隔开的 0，不能把 300C 猜成 30°C，也不拼接拆散的数位。
    if not (part := re.fullmatch(r"(.+?)[ \t]+0[ \t]*[CF]", value)):
        return False
    if not temperature_prompt(question) or re.search(r"\d\s+\d", part[1]):
        return False
    return bool(re.fullmatch(_DEGREE_RANGE, "".join(part[1].split())))


def scan_fragment(question, answer, *, include_symbols=False):
    """只定位本次读数的残缺处。不能从残片推算旧值，也不能用它判定两次是同一题。"""
    if len(question) > 80 or len(answer) > 48:
        return
    prompt = " ".join(normalize("NFKC", question).split())
    value = _scan_symbols(answer).strip()
    if include_symbols and _split_measurement(prompt):
        return "split_measurement"
    if _broken_model(prompt, value.rstrip("。.")):
        return "broken_model"
    if _unclear_angle(prompt, value):
        return "unclear_angle"
    value = value.rstrip("。.")
    if _missing_exponent(prompt, value):
        return "missing_exponent"
    if fragment := _short_unit_fragment(prompt, value):
        return fragment
    # 小写 rn 常见于低清的面积、体积单位。只在量名和尾数相符时核对，保留原单位。
    # 只容许小数点、单位字形和上标旁的间隔，不把两组整数并成一个值。
    if unit := re.fullmatch(r"[+−-]?\d+(?:[ \t]*[.,][ \t]*\d+)?\s*(?:[kcdmμun][ \t]*)?"
                            r"r[ \t]*n[ \t]*(?:\^[ \t]*)?([23])", value):
        en, zh = ("area", "面积") if unit[1] == "2" else ("volume", "(?:体积|容积)")
        if re.fullmatch(rf"(?:(?:what is (?:the )?)?{en}|{zh}约?[是为]?(?:多少|多大)?)\s*\?", prompt, re.I):
            return "unclear_unit"
    if not include_symbols:
        return
    # 新增笔记没有旧答可对照。只把单页已能定位的明显错符号带入筛选，不猜 1003 或 pm 的原意。
    short = _SHORT_MEASUREMENT.fullmatch("".join(prompt.split()))
    if short:
        # 只把直接量名下的短读数带入初次制卡筛选。型号、热量变量和公式中的 Q 不能认作单位。
        if (_RESISTANCE.search(prompt) and re.match(r"(?:[+±−–—-]?\s*[\dIO]|R\d+\s*=)", value)
                and not (_CODE_CONTEXT.search(value) or _EXPRESSION.search(value) or _HEAT_OR_CHARGE.search(value))
                and _ohm_issue(prompt, value)):
            return "unclear_ohm"
        # ± 后也可能另有一个填空，仅凭结尾的 ± 不提示缺数。
        if _tolerance_issue(prompt, value, blank=True, margin_only=True):
            return "unclear_tolerance"
    if (short
            or re.fullmatch(r"(?:(?:small )?reading|读数|量级|指数|科学[记计]数法)\s*\?", prompt, re.I)):
        if _damaged_power(prompt, value):
            return "unclear_power"
    if (re.fullmatch(r"(?:(?:what is (?:the )?)?(?:temperature(?: (?:rise|range))?|rise|range)|"
                     r"(?:温度(?:范围)?|气温|室温|温差|温升|体温|水温)约?[是为]?(?:多少|多大)?)\s*\?", prompt, re.I)
            and (_DEGREE_READING.fullmatch("".join(value.split()))
                 or ("⁰" not in answer and _separated_degree_zero(prompt, value)))):
        return "unclear_degree"


def _detached_exponents(rows):
    """英文识别可能把上标放在乘号一行的前面或后面。只框出原文，绝不拼接数值。"""
    def kind(row):
        if len(row) > 32 or "\t" in row:
            return
        value = normalize("NFKC", row).strip()
        if re.fullmatch(r"[+−-][1-9][0-9]?", value):
            return "sign"
        if re.fullmatch(r"[+−-]?[1-9][.,][0-9]{1,4} +[×xX] +" + _MISREAD_TEN, value):
            return "factor"

    parts = [kind(row) for row in rows]
    for i in range(len(rows) - 1):
        if not parts[i] or not parts[i + 1] or parts[i] == parts[i + 1]:
            continue
        # 有第三个相邻的候选行时不选边。跳过型号、编号及表达式语境。
        if (i and parts[i - 1]) or (i + 2 < len(rows) and parts[i + 2]):
            continue
        before = rows[i - 1] if i else ""
        if _IDENTIFIER.search(before) or _CODE_CONTEXT.search(before) or _EXPRESSION.search(before):
            continue
        yield i + 1, i + 2, "这两行可能是拆开的读数，请核对原图中的乘号、上标位置和正负号。"


def model_answer_lines(text, issues):
    """给出可核对的问句行号。仅有残留标点的短码可由用户逐条确认修复。"""
    if not issues or "\f" in text or not re.search(r"型号|[Mm]odel", text):
        return
    wanted = {n for group in issues.values() for n in group}
    rows = text.splitlines()
    nonempty = [i for i, row in enumerate(rows) if row.strip()]
    for j, i in enumerate(nonempty[:-1]):
        if i + 1 not in wanted or nonempty[j + 1] != i + 2 or len(rows[i]) > 80 or len(rows[i + 2]) > 48:
            continue
        # 只处理隔一个空行的短型号。制表、缺失整个答标或后面还有选项、答案时不允许补标。
        if not re.fullmatch(r"[ 　]*", rows[i + 1]) or any("\t" in line for line in rows[i:i + 3]):
            continue
        label = re.fullmatch(r"(问题?|Q(?:uestion)?) *[:：] *(.*)", rows[i].strip(), re.I)
        key = re.fullmatch(r"([:：.．·] +)?([A-Za-z0-9×.·。．一刁卜丨|型 -]{1,24})", rows[i + 2].strip())
        if not label or not key or not next(scan_model_prompts(label[2]), None):
            continue
        prompt, value = label[2], key[2]
        if re.search(r"[Mm]ode[I1]", prompt) or re.match(r"[A-Ha-h] *[.．·]", value):
            continue
        code = r"[A-Z]{1,6}(?:-[A-Z]{1,4})?[- ]?[0-9]{2,6}(?: ?[A-Za-z]{1,3})?"
        # 无答标时只圈出有明显断点或带完整前缀与连字符的短码，跳过单个编号和普通单位。
        if not key[1]:
            if not re.search(r"[-一刁卜丨|]", value):
                continue
            code = r"[A-Z]{2,6}-[A-Z]{0,4}[0-9]{2,6}[A-Za-z]{0,3}"
        # 「Z 型 300」「M.2 2280」的空格和点属于型号，必须连同原文保留。没有残留答标时不猜。
        typed = key[1] and re.fullmatch(r"(?:[A-Z]{1,4} *型 *[0-9]{3,6}|M[.．]2 +[0-9]{4,5})", value)
        if not typed and not re.fullmatch(code, value) and not _broken_model(prompt, value.replace("．", ".")):
            continue
        previous = rows[nonempty[j - 1]].strip() if j else ""
        if (previous.endswith(("?", "？")) or option_line(previous)
                or (QUESTION.match(previous) and not split_qa(previous))):
            continue
        if j + 2 < len(nonempty) and not QUESTION.match(rows[nonempty[j + 2]].strip()):
            continue
        mark = "答：" if label[1].startswith("问") else "A: "
        if split_qa(rows[i].strip() + "\n" + mark + value) == (prompt, value):
            yield i + 1, bool(key[1])


def broken_answer_fragments(text, issues):
    """定位本页的残缺读数和已报错的短问句，绝不据疑似选项或空行决定答案。"""
    if "\f" in text:
        return
    rows = text.splitlines()
    if re.search(_MISREAD_TEN, text):
        yield from _detached_exponents(rows)
    for n in sorted({number for group in issues.values() for number in group}):
        if not 1 <= n <= len(rows) or len(rows[n - 1]) > 160:
            continue
        line = rows[n - 1].strip()
        label = QUESTION.match(line)
        if not label or not (prompt := re.match(r"[^:：?？]{1,64}[?？]", line[label.end():])):
            continue
        question = prompt[0]
        end = n
        tail = line[label.end() + prompt.end():].strip()
        # 冒号的两点有时分别落在「答」后和下一行读数前。只定位，不拼接或套用到 A. 选项。
        split = bool(re.fullmatch(r"答案? *[.．·]", tail))
        if (not tail or split) and n < len(rows):
            end = n + (1 if rows[n].strip() else 2)
            if end > len(rows) or len(rows[end - 1]) > 80:
                continue
            tail = rows[end - 1].strip()
        pattern = r"[.．·] +(.+)" if split else r"(?:A|答案?) *(?:[:：] *|[.．] +)(.+)"
        if any("\t" in row for row in rows[n - 1:end]):
            continue
        # 型号清单的答标有时只剩冒号或一个点。仅定位带明显断点的短码，不能据此补上答标。
        partial = not split and end > n and re.fullmatch(r"[:：.．·] +(.+)", tail)
        if not (key := partial or re.fullmatch(pattern, tail)):
            continue
        value = key[1]
        kind = scan_fragment(question, value)
        if partial and kind != "broken_model":
            continue
        if kind:
            clue = SCAN_FRAGMENTS[kind]
        elif (split and re.fullmatch(r"(?:体积|容积)约?[是为]?(?:多少|多大)?\?", normalize("NFKC", question))
              and re.fullmatch(r"\d+(?:\.\d+)? *(?:[kcdmμun]?m) *3[。.]*", normalize("NFKC", value))):
            clue = "体积读数及单位上标"
        elif (not split and next(scan_model_prompts(question), None) and next(scan_model_codes(value), None)
              and (re.search(r"[Mm]ode[I1]", question) or re.search(r"\d [IOl]|[IOl] \d", value))):
            clue = "型号题中的字母 I、l、O 与数字 1、0"
        else:
            continue
        previous = next((rows[i].strip() for i in range(n - 2, -1, -1) if rows[i].strip()), "")
        following = next((rows[i].strip() for i in range(end, len(rows)) if rows[i].strip()), "")
        if QUESTION.match(previous) and previous.endswith(("?", "？")):
            continue
        # 后续选项也可能损坏，如「b.」「B ·」或仅留下空格。
        if (option_line(following) or ANSWER.match(following)
                or re.match(r"[A-H](?:[\s.·、:)]|$)", normalize("NFKC", following[:4]), re.I)):
            continue
        issue = "答标的两点可能被拆到不同行。" if split else ""
        if partial:
            issue = "答标可能残缺。"
        yield n, end, issue + "请对照原页核对" + clue + "。"


def _blank_suffix(after):
    return re.split(r"[,.，。;；、!?！？]", after, maxsplit=1)[0].strip()


def _blank_prompt(before):
    prompt = re.split(r"[，,、;；。]", before)[-1].strip().rstrip("：:?？ ")
    return re.sub(r"\s+is$", "", prompt, flags=re.I) + "?"


def _blank_fragment(before, reading, *, include_symbols=False):
    # 限当前空的直接量名。单位或指数可留在空外，不把相邻空的答案和提示拼进读数。
    return scan_fragment(_blank_prompt(before), reading, include_symbols=include_symbols)


def scan_cloze_hint(front, *, include_symbols=False):
    """只显示补录原文中可疑读数的位置。不能由此还原旧答或决定是否匹配旧卡。"""
    layout = cloze_layout(front)
    if not layout:
        return
    hints = []
    for position, (before, answer, after) in _located_blanks(front, layout):
        if not answer or len(answer) > 48:
            continue
        suffix = _blank_suffix(after)
        reading = answer + " " + suffix if suffix else answer
        if kind := _blank_fragment(before, reading, include_symbols=include_symbols):
            if len(hints) == 3:
                return "、".join(hints) + "等处"
            hints.append(f"{position}（{SCAN_FRAGMENTS[kind]}）")
    if hints:
        return "、".join(hints)


def scan_reading_candidates(question, answer, *, meter):
    """仅为补录后的潜在重复生成旧读数，调用者还须匹配同一题的唯一旧答。"""
    if len(question) > 80 or len(answer) > 64:
        return
    # 只认明确的阿拉伯编号，不根据相邻题推断 I、l 等字符代表哪个数字。
    numbered = re.fullmatch(r"(?:(?:meter|probe|reading|sample) |(?:仪表|读数|测点|探头|样本) ?)[0-9]{1,4}[?？]",
                            question, re.I)
    # 样本编号不一定表示测量题。仅仪表类短题允许对照带单位的旧答查找漏掉的单位。
    if numbered and (not question.lower().startswith(("sample ", "样本")) or short_meter_reading(answer)):
        for variants in (unit_variants, temperature_variants):
            for old in revision_variants(answer, variants):
                if short_meter_reading(old):
                    yield "reading_change", old
        # 合法前缀或正负方向的变化本身不足以提示重复。负号字形同时改变时，仅核对同为负数的读数。
        if answer.startswith(("-", "−")):
            other = "−" if answer[0] == "-" else "-"
            for old in revision_variants(answer, reading_variants):
                if old.startswith(other) and short_meter_reading(old):
                    yield "reading_change", old
    if meter or re.fullmatch(r"(?:rise|range|温差|温升|温度范围)[?？]", question, re.I):
        temperature = _TEMPERATURE_READING.fullmatch(answer)
        if temperature and temperature["mark"] and temperature["unit"]:
            for old in temperature_variants(answer):
                yield "reading_change", old
    # m3 与 m³ 只提示可能重复，不据此把体积数值当成 10 的指数变化。
    if (re.fullmatch(r"(?:area|volume|acceleration|面积|体积|加速度)[?？]", question, re.I)
            and re.fullmatch(r"[+−-]?\d+(?:\.\d+)?\s*(?:[kcdm]?m[23²³]|m/s[2²])[。.]*", answer)):
        end = len(answer.rstrip("。."))
        other = {"2": "²", "3": "³", "²": "2", "³": "3"}[answer[end - 1]]
        yield "reading_format", answer[:end - 1] + other + answer[end:]
    if (meter or numbered or re.fullmatch(
            r"(?:ratio|area|volume|charge|(?:small )?reading|electric field|比值|面积|体积|电荷量?|读数|场强)[?？]",
            question, re.I)):
        for old in revision_variants(answer, power_variants):
            yield "power_change", old


def short_meter_reading(answer):
    """只对带单位的短答核对正负号和前缀，不依据读数推断旧卡身份。"""
    if len(answer) > 64:
        return False
    if "±" in answer:
        if not (parts := _reading_with_tolerance(answer)):
            return False
        answer = parts[0]
    value = _compact_sign(answer)
    reading = _REVISION_READING.fullmatch(value) or _UNIT_READING.fullmatch(value)
    return bool(reading and reading["unit"])


def revision_variants(value, variants, *, expected_unit=None):
    """只核对一侧的变化或同一前缀的重复误读，仍须完整匹配旧题答。"""
    if "±" not in value or value.startswith("±"):
        if variants is reading_variants:
            yield from reading_variants(value, expected_unit=expected_unit)
        else:
            yield from variants(value)
        return
    yield from _margin_variants(value, variants, expected_unit)
    if not (parts := _reading_with_tolerance(value)):
        return
    nominal, match = parts
    unit = match.string[match.start("prefix"):]
    if variants is power_variants:
        # 指数已有乘号、符号、上标和单位的多种组合。容差只核对原样和常用写法，避免逐空放大开销。
        suffixes = {value[len(nominal):], " ±" + match["number"] + ("" if unit.startswith("%") else " ") + unit}
    else:
        suffixes = [pm + match["number"] + gap + unit for pm in _operator_spacing("±") for gap in ("", " ")]
    readings = (reading_variants(nominal, expected_unit=expected_unit) if variants is reading_variants
                else variants(nominal))
    for old in readings:
        for suffix in suffixes:
            yield old + suffix


def symbol_checks(text):
    """提示原行供人核实。数字 0、乘点本身也可能正确，不提供一键替换。"""
    checks = {}
    previous = ""
    raw_rows = text.rstrip().splitlines()
    rows = [_scan_symbols(raw).strip() for raw in raw_rows]
    _label_checks(rows, checks)
    _series_checks(rows, checks)
    _choice_checks(rows, checks)
    for row, number in symbol_rows(rows):
        compact = "".join(row.split())
        # 仅把紧邻的显式答案和上一行放在同一语境内，不跨段借用题干。
        marker = ANSWER.search(row)
        context = previous + "\n" + row if marker and marker.start() == 0 else row
        # 全角字母和 μ 已能紧接下划线。不能只看 NFKC 后的字母就提示用户改变题型。
        if (unit_blank_spaces(row) and not BLANK.search(row) and QUESTION.match(label_question(row, True))
                and unit_blank_spaces(raw_rows[number - 1]) and not choice_block([row])):
            checks.setdefault(UNIT_SPACE_HINT, []).append(number)
        if _FORMULA.search(context) and _ZERO.search(compact):
            checks.setdefault(_FORMULA_ZERO, []).append(number)
        if (_TEMPERATURE.search(context) and _DEGREE.search(compact) and not ELECTRICAL_CF.search(context)
                and not _IDENTIFIER.search(context) and not _CODE_CONTEXT.search(context)):
            checks.setdefault(_DEGREE_HINT, []).append(number)
        if _kilo_issue(compact, previous):
            checks.setdefault("数字或单位中的「干」可能是「千」，请对照原页核对。", []).append(number)
        if _MILLI.search(compact):
            checks.setdefault("计量单位中的「亳」可能是「毫」，请对照原页核对。", []).append(number)
        if _POINT.search(row):
            checks.setdefault("数字间的点号可能是小数点或乘号，请核对原页。", []).append(number)
        # 中文识别常把负号读成汉字「一」。只看明确的答案和等式，避免把日期和序号当算式。
        model = marker and _broken_model(row[:marker.start()] or previous, row[marker.end():].rstrip("。."))
        if marker or "=" in row:
            value = "".join(row[marker.end():].split()) if marker else compact
            if not model and (_MINUS.search(value) or ("=" in value and re.search(r"\d一\d", value))):
                checks.setdefault("数字旁的「一」可能是负号或减号，请核对原页。", []).append(number)
            if _DECIMAL_COMMA.fullmatch(value):
                checks.setdefault("数值中的逗号可能是小数点，请核对原页。", []).append(number)
        if issue := _measurement_issue(row, previous, marker, raw_rows[number - 1]):
            checks.setdefault(issue, []).append(number)
        elif not marker and (issue := _isolated_reading(row, previous)):
            checks.setdefault(issue, []).append(number)
        for issue in _blank_unit_issues(row, previous, marker):
            checks.setdefault(issue, []).append(number)
        if (marker or "?" in row) and _word_with_digit(row, context):
            checks.setdefault("英文单词中间出现 0 或 1，请对照原页核对字母和空格。", []).append(number)
        if _broken_word_prompt(row, marker):
            checks.setdefault("英文题面中有不成对的书名号，请对照原页核对字母、数字和括号。", []).append(number)
        if _component_issue(row[:marker.start()] if marker else row):
            checks.setdefault("请对照原页核对元件编号，留意数字 1、0，字母 I、l、O 和多余空格。", []).append(number)
        if _mixed_identifier(row, previous, marker):
            checks.setdefault("编号中的字母或数字之间出现汉字、竖线或度数符号，请对照原页核对。", []).append(number)
        elif model:
            checks.setdefault(f"请对照原页核对{SCAN_FRAGMENTS['broken_model']}。", []).append(number)
        previous = row
    # 同一行有多道编号题时，每类提示只列一次行号。
    return {reason: list(dict.fromkeys(lines)) for reason, lines in checks.items()}
