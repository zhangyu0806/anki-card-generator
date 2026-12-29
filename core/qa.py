"""从页面文本区分完整问答和普通教材段落。"""

import re
from unicodedata import normalize

from .equations import continues_equation
from .choices import (ANSWER_KEYWORD, BRACKETED_ANSWER, CHOICE_KEY_ISSUE, ENGLISH_ANSWER, EXAMPLE_ANSWER,
                      EXPLANATION, QUESTION, QUESTION_LABEL, choice_block, damaged_choice_key, measurement_prompt,
                      named_blank, option_line, split_score_end)
from .cloze import (BLANK, CLOZE_EXPLANATION, CLOZE_START, READING, SCIENTIFIC, cloze_back, cloze_contexts,
                    cloze_numbers, fill_blanks, outside_cloze, reveal_cloze, split_sentences)


_CHINESE_ANSWER = r"(?:答案?|(?:参考|正确)答案)"
_PLAIN_ANSWER = re.compile(r"(?:" + _CHINESE_ANSWER + r"|回答|A(?:nswer)?)\s*[:：]\s*", re.IGNORECASE)
# 中文答标可紧接题面，避开「请回答：」「请简答：」等提示语。
_PLAIN_DIVIDER = re.compile(r"(?<=[\s?？。.!！;；,，}])" + _PLAIN_ANSWER.pattern +
                            r"|(?<![回解作问抢简应对])" + _CHINESE_ANSWER + r"\s*[:：]\s*", re.IGNORECASE)
_LABEL = (BRACKETED_ANSWER + r"\s*|" + ANSWER_KEYWORD + r"\s*(?:[是为]\s*)?[:：]\s*|" + ENGLISH_ANSWER)
ANSWER = re.compile(_LABEL + "|" + _PLAIN_ANSWER.pattern, re.IGNORECASE)
_DIVIDER = re.compile(_LABEL + "|" + _PLAIN_DIVIDER.pattern, re.IGNORECASE)
_QUESTION_NUMBER = re.compile(
    r"^(?:第[一二三四五六七八九十百零\d]+题\s*[:：、]?|[（(]\d{1,4}[）)]"
    r"|\d{1,4}(?:[.．](?!\d)|[、)）])|[一二三四五六七八九十百零]+、)\s*"
)
_BULLET = re.compile(r"^(?:[①-⑳•●▪]|[-*]\s+|[（(][一二三四五六七八九十百零]+[)）])\s*")
_QUESTION_ANSWER = re.compile(r"[?？]\s*(?=" + ANSWER.pattern + r")", re.I)
# 允许点号紧接文字或挖空（outside_cloze 会用 } 遮住整段），保留 Q4.5 等普通表达式。
_INDEX_SEPARATOR = r"(?:[:：]|[.．](?=[ \ta-z\u3400-\u9fff]|__|\{\{|\}\}))"
_INDEX_SUFFIX = r"[ \t]*([0-9０-９]{1,4})[ \t]*" + _INDEX_SEPARATOR + r"[ \t]*"
_INDEX_START = r"(?<!\w)(?:问题?|Q(?:uestion)?)"
INDEXED_QUESTION = re.compile(_INDEX_START + _INDEX_SUFFIX, re.I)
# 按行识别可能漏掉两题间的空格。排除「请问」「反问」等词，以及 FAQ: 一类缩写。
_ATTACHED_LABEL = (r"(?:(?<=[a-zA-Z\d\u3400-\u9fff])(?<![请反提疑追访询发质试如例])问题?"
                   r"|(?<=[a-z\d\u3400-\u9fff])Q(?:uestion)?)")
_ATTACHED_QUESTION = re.compile(_ATTACHED_LABEL + r"\s*[:：]\s*")
INLINE_INDEXED_QUESTION = re.compile(r"(?:(?i:" + _INDEX_START + r")|" + _ATTACHED_LABEL + r")(?i:" + _INDEX_SUFFIX + ")")
# OCR 会把 A: 读作 A•。保留 A•B、A•3 等乘式和并列选项，只检查独立单词或带单位的读数。
_BULLET_ANSWER = (r"[AＡ]•(?![^?？\n]*\b[BＢ][.．•、])"
                  r"(?=\s+[a-zA-Z]{2,}\b|\s*[+−-]?\d+(?:\.\d+)?\s*[pµμmMk]?(?:[AVFCΩWmg]|Hz|m/s|°[CF])\b)")
_SUSPECT_ANSWER = re.compile(
    r"(?:(?:" + ANSWER_KEYWORD + r"|答)\s*[·•.．，,、]|"
    r"(?i:Ans(?:wers?)?)\s*(?:[·•．，,、]|\.(?=\s|[\u3400-\u9fff]))|" + _BULLET_ANSWER + r")\s*\S"
)
# 填空题通常没有问号。只核对下划线后独立的残缺答标，避免匹配「回答，…」或 Answer.id。
_BLANK_KEY_ISSUE = re.compile(
    r"(?<=[\s_＿。.!！?？;；,，）)】])" + _SUSPECT_ANSWER.pattern
    + r"|(?<![回解作问抢简应对])(?:" + ANSWER_KEYWORD + r"|答)\s*[·.．]\s*\S"
)
_UNPAIRED_QUESTION = "请补全问答，答案应标在同一行或紧接的下一行。"
_INCOMPLETE_CHOICE = "请用从 A 开始的连续选项并明确标注答案（例如「答案：B」或「答案：A、C」），请勿混用填空。"
BLANK_KEY_ISSUE = "下划线后的答标可能识别有误，请对照原页核对冒号，只保留一处正确答案。"
UNIT_SPACE_ISSUE = "下划线与单位连写，可能漏掉空位。请在下划线和单位之间加空格，再核对答案个数。"
UNIT_SPACE_HINT = "下划线与单位连写。若想将问答改成填空，请在下划线和单位之间加空格。改题型会生成新笔记。"
_ATTACHED_UNIT = re.compile(r"(?<![a-zA-Z_＿])[_＿]{3,}(?=[A-Za-z])")
_QUANTITY_BLANK = re.compile(r"(?<![a-zA-Z_＿])[_＿]{3,}(?![_＿])")
_BLANK_UNIT = re.compile(r"(?:[pnumk]?C|[pnumkM]?[AVW]|[pnum]?F|[pnumk]?H|[kmMG]?Hz|[mcdukn]?m(?:[²³23])?)"
                         r"(?=$|[\s。，.．,；;、?？!！()（）和与及或至答])")
BLANK_JOINER = re.compile(r"and|or|to|[、,，和与及或至]", re.I)
BLANK_HEADING = re.compile(r"[^\W\d_]{2,} +[A-HＡ-Ｈ][:：]")
_ORPHAN_ANSWER = "这行答案缺少与之配对的问题。请检查上一行，填空题在空位补上 ___，问答题在开头加「问：」。"
_BROKEN_READINGS = "题名、连接词和读数可能被拆成多行，请对照原页检查下划线和答标。"
_BLANK_DOT = re.compile(r"(?<![回解作问抢简应对])(" + ANSWER_KEYWORD + r"|答) *· *(?=[0-9０-９A-Za-z\u3400-\u9fff])")
_LETTER_PROMPT = re.compile(r"^[QＱ0０](?:\s*[:：.．·、]\s*|[ \t]+)(?=[a-zA-Z\u3400-\u9fff])")
_LETTER_ANSWER = re.compile(r"^[AＡ]\s*[.．·、]\s*\S")
# 仅用于「两题在前、一条明确答案在后」的排版。孤立的冒号或点号不能单独证明是答标。
_STACKED_KEY = re.compile(r"(?:(?<!\S)[:：]|(?:" + ANSWER_KEYWORD +
                          r"|答|(?<!\w)(?:A(?:ns(?:wer)?)?|Ａ))\s*[·.．，,、])\s*\S", re.I)
_SUSPECT_INLINE = re.compile(r"[?？]\s*" + _SUSPECT_ANSWER.pattern)
# OCR 丢了「答」或识错冒号，后面的另一条答案不能再把这段文字挤进题面。
# 保留程序片段中的半角连写 ?:、成组选项 a. … b. … 及 A - B 等算式。
# 单独的 A 加横线容易与减号混淆，只拦截「A - Rome」这样横线后仅有英文单词的片段。
# 识别稿也可能只漏了冒号（如「？答罗马」）。保留常见的答题说明和答案格式要求。
_BARE_ANSWER = ("(?:" + ANSWER_KEYWORD + r"(?!\s*(?:格式|要求|字数|保留|不超过|必须|应当|只能|请|需|须|限))"
                r"|答(?!案|题|复|疑|辩|应|谢))(?!\s*[:：}])")
_EXTRA_ANSWER = re.compile(r"(?:？|\?(?!:))\s*(?:[：:·]\s*\S|" + _SUSPECT_ANSWER.pattern + "|" + _BARE_ANSWER +
                           r"|[AaＡ]\s*[,，.．·、](?![^?？]*\b[Bb][.．、])\s+(?![a-zA-Z]\b)\S"
                           r"|[AＡ][ \t]+[-–—][ \t]+[a-zA-Z]{2,}(?:[ \t]+[a-zA-Z]+)*$)[^?？]*$")
_QUESTION_ONE = re.compile(r"^Q([1Il|])\s*[:：]\s*\S", re.I)
# Q2 常被识别成 02。排除 01:20 这样的时间，只有问号后紧接答标才提示。
_ZERO_QUESTION = re.compile(r"^[0０]([1-9１-９][0-9０-９]{0,3})\s*[:：](?!\d{2}(?!\d))\s*\S")
_ANSWER_ONE = re.compile(r"^A([1Il|])\s*[:：]\s*\S", re.I)
_ANSWER_PREFIX = (
    r"(?P<wrapped>(?:(?P<wide>【)|(?P<square>(?<![a-z0-9_])\[)|(?P<book>〖)|(?P<shell>〔))[ \t]*)?"
    r"(?:(?<![a-z0-9_])A(?:ns(?:wers?)?)?|(?<![回解作问抢简应对])(?:答|(?:参考|正确|标准)?答案))"
    r"[ \t]*(?P<number>[0-9０-９]{1,4})[ \t]*"
    r"(?(wide)】)(?(square)\])(?(book)〗)(?(shell)〕)")
_INDEXED_ANSWER = re.compile(_ANSWER_PREFIX + r"(?(wrapped)[ \t]*[:：]?|[:：])[ \t]*", re.I)
# 只在编号问答里扩展答标，普通填空后面的 A4. 仍可能表示纸张大小。
_PAIRED_ANSWER = re.compile(_ANSWER_PREFIX + r"(?(wrapped)[ \t]*[:：]?|" + _INDEX_SEPARATOR + r")[ \t]*", re.I)
# 独占一行或紧接问号的残缺答标只用于保护后面的内容，不据此拼接答案。
_EMPTY_MARK = re.compile(r"(?:^|[?？])\s*(?:(?:" + ANSWER_KEYWORD + r"|答)\s*[·.．，,]?|"
                         + _ANSWER_PREFIX + r"[.．])$", re.I)
_CELL_RANGE = re.compile(r"A\d+:[A-Z]{1,3}\d+\b", re.I)
_QUESTION_RANGE = re.compile(r"Q\d+:\$?[A-Z]{1,3}\$?\d+\b", re.I)
# 只有挖空后才将无冒号的「答案为…」或解析视为补充，避免误拆「答案是什么？」。
_CLOZE_DIVIDER = re.compile(
    _DIVIDER.pattern + r"|(?<=[\s?？。.!！;；,，}（(])" + ANSWER_KEYWORD + r"[是为](?!\s*(?:什么|哪|否|[?？]|$))"
    # 没写问号或问标时，答案仍可能带编号。保留表格表达式中的 A1:B2。
    + r"|(?!" + _CELL_RANGE.pattern + r")" + _INDEXED_ANSWER.pattern
    + r"|(?:" + CLOZE_EXPLANATION.pattern + r")\s*", re.IGNORECASE
)
_JUDGMENT = re.compile(r"^判断(?:题|正误|对错)?\s*[:：]\s*")
_VERDICT = r"正确|错误|[对错√✓×✗]"
_MARK = re.compile(r"[（(]\s*(" + _VERDICT + r"|对\s*[/／]\s*错|正确\s*[/／]\s*错误)?\s*[)）]\s*[。.]*$")
_EMBEDDED_VERDICT = re.compile(r"[（(]\s*(?:" + _VERDICT + r")\s*[)）]")
_KEY = re.compile(r"(" + _VERDICT + r")(?=$|[\s。.!！,，、;；（(])")
# 术语可含技术词常用符号和一组配对的别名。括号里的年份、单个选项字母不算别名。
_ALIAS = (r"[ \t]*(?!(?:\d+年?|正确|错误|第[一二三四五六七八九十\d]+题)[ \t]*[)）])"
          r"\w[\w .+#/&，、,-]{0,62}[\w+#][ \t]*")
_TERM_ALIAS = rf"[ \t]*(?:（{_ALIAS}）|\({_ALIAS}\))"
_TERM_NAME = rf"\w[\w .+#/-]{{0,38}}?[\w+#](?:{_TERM_ALIAS})?"
TERM = "(" + _TERM_NAME + ")"
SUBJECT = "^" + TERM + r"[ \t]*"
DEFINITION = re.compile(SUBJECT + r"是(?!否)(.{5,})")
_DEFINITION_LABEL = r"(?:定义|名词解释|概念|术语)"
_DEFINITION_PREFIX = re.compile(
    rf"^(?:所谓的?|{_DEFINITION_LABEL}\s*[:：]|(?:【{_DEFINITION_LABEL}】|\[{_DEFINITION_LABEL}\])\s*[:：]?)\s*"
)
_DEFINED_TERM = (r'(?:(?P<curly>“)|(?P<corner>「)|(?P<quote>"))?'
                 rf"(?P<term>[\u4e00-\u9fff]|{_TERM_NAME})"
                 r'(?(curly)”)(?(corner)」)(?(quote)")\s*')
# 「是指令的集合」的「指」属于解释，不能按「是指」拆开。
_ZHI_WORD = r"指[令针标导数南向定示明着]"
_MEANS = rf"(?:指的是|是?(?!{_ZHI_WORD})指(?!是|指的是))"
_DEFINED = re.compile(
    _DEFINED_TERM + rf"[,，]?\s*(?:{_MEANS}|是|[:：])\s*(?P<detail>.+)"
)
_EXPLICIT_MEANING = re.compile(
    _DEFINED_TERM + rf"(?:指的是|[,，]\s*{_MEANS}|是(?={_ZHI_WORD}))\s*(?P<detail>.+)"
)
# 别名后也可能有「并不」「不再」等否定词，判断时保留紧随其后的修饰语。
_FIRST_RELATION = re.compile(r"^([\w .+#/\t-]{1,45}?(?:" + _TERM_ALIAS
                             + r"[\w \t]{0,12}?)?)(是|包括|分为)")
_NEGATION = re.compile(r"(?:并非|[不未](?:再|能|会|可以?|一定|仅|只|都|全|应该?|曾|必然)?)$")
_ACTION_VERB = r"(?:计算|解决|降低|减少|提高|提升|实现|提取|获取|吸收|生成|识别|更新|预测|优化|控制|判断|保护)"
_PROCESS = (
    # 仅在方法之后还有明确的动作和目标时提问。「通过审核」「通过隧道」不单独出题。
    r"通过\s*(?P<method>[^，,；;。]{2,48}?)(?:[，,]\s*|来|以|从而)?"
    # 「通过不断更新参数来降低误差」中，更新参数是方法，降低误差才是目标。
    r"(?P<verb>" + _ACTION_VERB + r")(?![^，,；;。]*(?:来|以|从而)" + _ACTION_VERB + r")"
    r"了?(?P<target>[^，,；;。]{2,48})(?:[，,].+)?"
    r"|允许(?P<actor>\w{2,12}?)在(?P<when>[^，,；;。]{2,32}?(?:时|前|后))[，,]?\s*(?P<action>.+)"
)
_ATTRIBUTE = (r"的(?:定义|化学式|结构特点|(?:主要|基本|核心)?(?:功能|特点|作用|用途|特征|成分|目的|要素)"
              r"|(?:[二两三四五六七八九十]|[2-9])(?:大|个|项|种)(?:要素|状态|特点|特征|类型|功能|作用|原则))")
_RELATION = re.compile(
    # 「路由器由…组成」中，前一个「由」是术语的一部分。
    r"(?!因为|由于)(" + _TERM_NAME + r"|[\u4e00-\u9fff](?=的化学式))\s*(?:"
    r"(?P<composition>(?:主要)?由)(?![器表]\s*(?:主要)?由)\s*(?P<parts>.+?)\s*(?P<ending>组成|构成)"
    r"|(?:(?P<usage>(?:主要|通常|一般|常|可以?)?用于|的优势是)"
    # 只在「的定义是指」中吞掉「指」，保留「主要功能是指导…」里的完整动词。
    r"|(?P<attribute>" + _ATTRIBUTE + rf")\s*(?:(?<=的定义)是(?!{_ZHI_WORD})指|[是为]\s*[:：]?|[:：]))\s*(?P<detail>.+)"
    r"|(?:(?P<reason>的(?:主要|直接|根本)?原因是|是因为)|(?P<effect>(?:可能|通常)?会?导致)"
    r"|(?P<contrast>的(?:主要|本质)?(?:区别|差异|不同))(?:是|在于))\s*(?P<description>.+)"
    r"|" + _PROCESS +
    r"|(?:(?:主要|通常|一般|大致|大体)(?:可以?)?|可以?)(?:包括|分为).+)"
    r"|(?:因为|由于)\s*(?P<cause>[^，,；;。]{2,80})[，,]\s*(?:所以|因此)?(?P<result>[^，,；;。]{2,48})"
)
_FORMULA = re.compile(
    r"([\w .+#/-]{1,40}?(?:公式|定律|定理|方程式?|恒等式|关系式))\s*(?:[：:]|[是为]\s*[：:]?)\s*"
    r"([^，,；;。！？!?：:{}\n]{3,200})"
)
_METHOD_EFFECT = re.compile(r"[,，]\s*(?:使得|从而|因此)\s*([^，,；;。！？!?：:]{3,80})")


def method_effect(relation):
    """只拆方法和目标之后明确标注的单一结果，不推断并列或转折关系。"""
    if not relation["method"]:
        return None
    match = _METHOD_EFFECT.fullmatch(relation[0], relation.end("target"))
    if not match:
        return None
    effect = match[1].strip()
    if (len(effect) < 3 or "::" in effect or effect.startswith(("请", "若", "如果", "但是", "然而"))
            or re.search(r"什么|哪些|是否|怎样|如何|为什么", effect)
            or effect in relation[0][:match.start(1)] or relation["method"] in effect):
        return None
    return effect


def named_formula(text):
    """只识别标有名称和完整等式的单行纯文本，不尝试计算或推导。"""
    if len(text) > 300:
        return None
    match = _FORMULA.fullmatch(text)
    if not match:
        return None
    sides = re.split(r"[=＝≈]", match[2])
    if len(sides) > 1 and all(re.search(r"\w", side) for side in sides):
        return match
    return None


def labelled_definition(text):
    """显式定义允许单字术语和简短解释，保留原文中两个字段的位置。"""
    prefix = _DEFINITION_PREFIX.match(text)
    if len(text) > 300 or (not prefix and "指" not in text):
        return None
    match = _DEFINED.fullmatch(text, prefix.end()) if prefix else _EXPLICIT_MEANING.fullmatch(text)
    if (not match or ambiguous_statement(text) or _NEGATION.search(match["term"])
            or (not prefix and (study_relation(text) or match["term"].startswith(("这", "那", "它", "其", "本"))))
            or match["term"].startswith(("什么", "是否", "请问", "如何"))
            or match["detail"].startswith(("否", "不是", "什么", "如何", "哪些"))
            or not re.search(r"\w", match["detail"])):
        return None
    return match


def study_relation(text):
    """按教材明示的关系出题，保留原文中的条件和可能性。"""
    if not 5 <= len(text) <= 300 or text.endswith(("?", "？", "吗", "呢")):
        return None
    match = _RELATION.fullmatch(text)
    if not match:
        return None
    if match["cause"]:
        if (match["cause"].startswith(("什么", "哪", "何")) or
                match["result"].startswith(("如果", "是否", "为什么", "如何", "什么"))):
            return None
        return match
    term = match[1].strip()
    detail = match["parts"] or match["detail"] or match["description"] or ""
    if (re.search(r"是|包括|分为|用于", term) or _NEGATION.search(term)
            or term.startswith(("这", "那", "它", "其", "本", "什么", "如何", "为什么", "是否", "如果", "若"))
            or detail.startswith(("什么", "哪", "如何", "怎样"))
            or term.endswith(("适", "被", "而"))):
        return None
    if match["attribute"]:
        if (not re.search(r"\w", detail) or detail.startswith(("否", "不是", "指什么", "谁"))
                or term.startswith(("该", "请", "当", "能否"))):
            return None
        if match["attribute"] == "的定义" and re.match(re.escape(term) + r"\s*是", detail):
            return None  # 「X的定义：X是…」已有专门的定义规则和对应的重导标识。
    if match["description"] and (len(detail.strip()) < 2 or detail.startswith(("的", "否", "不是"))
                                 or term.endswith(("未必", "不见得")) or term == "原因"):
        return None
    if match["contrast"] and not re.search(r".(?:与|和|跟|及|vs\.?).", term, re.I):
        return None
    method = match["method"]
    if method or match["action"]:
        if (term.startswith(("该", "请", "当", "能否")) or term.endswith(("已经", "成功", "通过", "无法", "需要", "未必"))
                or re.search(r"[?？]|什么|如何|怎样|哪些|是否", term + (method or match["action"]))):
            return None
        if method and (method.startswith(("后", "时", "了", "审核", "考试")) or _NEGATION.search(method)
                       or method.endswith(("后", "前", "时", "无法", "难以", "没有", "没能", "可能", "未必"))
                       or match["target"].startswith(("的", "了", "什么", "哪些"))):
            return None
        if match["action"] and len(match["action"].strip()) < 3:
            return None
    return match


def list_statement(text):
    """只去掉已识别教材陈述的列表序号。小数、章节编号和显式练习题不在这里改写。"""
    marker = _QUESTION_NUMBER.match(text) or _BULLET.match(text)
    if not marker or CLOZE_START.search(text):
        return None
    body = text[marker.end():].strip()
    if (not body or body.endswith(("?", "？")) or body.startswith(("什么", "如何", "为什么"))
            or QUESTION.match(body) or ANSWER.match(body) or is_judgment(body)):
        return None
    if DEFINITION.match(body) or labelled_definition(body) or study_relation(body) or named_formula(body):
        return body
    return None


def ambiguous_statement(text):
    """只看首个关系，保留「集合是指不包括重复元素的…」等肯定定义。"""
    if marker := _QUESTION_NUMBER.match(text) or _BULLET.match(text):
        text = text[marker.end():]
    prefix = _DEFINITION_PREFIX.match(text)
    if prefix or "指的是" in text:
        if prefix:
            text = text[prefix.end():]
        if text.endswith(("?", "？", "吗", "呢")) or text.startswith(("如果", "假如", "请解释", "什么是", "是否")):
            return True
        text = re.sub(r'^“[^”]+”|^「[^」]+」|^"[^"]+"', lambda m: m[0][1:-1], text)
        text = text.replace("指的是", "是", 1)
        text = re.sub(r"[,，]\s*(?=(?:并)?不?是)", "", text, count=1)
    match = _FIRST_RELATION.match(text)
    if not match:
        return False
    if _NEGATION.search(match[1].rstrip()):
        return True
    if re.fullmatch(r"(?:指)?(?:什么|哪些|哪几类|哪几种)呢?[。.]?", text[match.end():].strip()):
        return True
    if match[2] == "是" and text[match.end():].lstrip().startswith(("否", "不是")):
        # 「通过…判断是否…」针对判断依据提问，原句没有断言结果。
        relation = study_relation(text)
        return not (relation and relation["verb"] == "判断")
    return False


def _continues_definition(line, following):
    """仅拼回较长的中文定义末尾，不跨页、不合并下一道题或独立陈述。"""
    return (
        len(line) >= 24 and "是" in line and not re.search(r"[。！？?!]$", line)
        and following.endswith("。") and "。" not in following[:-1]
        and not re.search(r"是|包括|分为|[：:]", following)
        and not CLOZE_START.search(line + following)
        and not study_relation(following[:-1]) and not named_formula(following[:-1])
    )


def is_judgment(text):
    if _JUDGMENT.match(text):
        return True
    if not (")" in text or "）" in text) or QUESTION.match(text) or ANSWER.match(text):
        return False
    visible = outside_cloze(text)
    divider = _DIVIDER.search(visible)
    mark = _MARK.search(visible[:divider.start()].strip() if divider else visible)
    return bool(mark and (mark[1] or divider))


def _judgment_pair(text):
    """只用教材明示的判断结果，绝不从陈述本身推断正误。"""
    statement = _JUDGMENT.sub("", text, count=1)
    divider = _DIVIDER.search(outside_cloze(statement))
    answer = ""
    if divider:
        answer = statement[divider.end():].strip()
        statement = statement[:divider.start()].strip()
    mark = _MARK.search(statement)
    if mark:
        statement = statement[:mark.start()].strip()
        if mark[1] and _KEY.fullmatch(mark[1]):
            if answer and answer != mark[1]:
                return None
            answer = mark[1]
    statement = statement.rstrip("。").strip()
    visible = outside_cloze(statement)
    if not statement or not _KEY.match(answer) or "。" in visible or _EMBEDDED_VERDICT.search(visible):
        return None
    return "判断正误：" + statement, answer


def label_question(text, next_answer=False):
    """只在题号后有问标，或问号紧接答标时补全问答格式。"""
    if QUESTION.match(text) or ANSWER.match(text) or CLOZE_START.search(text) or is_judgment(text):
        return text
    prompt = _QUESTION_NUMBER.sub("", text, count=1)
    if QUESTION.match(prompt):
        return prompt
    if _QUESTION_ANSWER.search(prompt) or (next_answer and prompt.endswith(("?", "？"))):
        return "问：" + prompt
    return text


def _indexed_key(visible, start):
    stop = re.search(r"[?？]\s*", visible[start:])
    if stop:
        after = start + stop.end()
        # 点号答标优先紧接问号，避免误把题干中的纸张型号 A4. 当成答案。
        if key := _PAIRED_ANSWER.match(visible, after) or _INDEXED_ANSWER.search(visible, after):
            return key
    blank = visible.find("}")
    dotted = None
    for key in _PAIRED_ANSWER.finditer(visible, start):
        # 跳过题干中的单元格范围，例如 A1:B2。
        if _CELL_RANGE.match(visible, key.start()) and (blank < 0 or blank > key.start()):
            continue
        if not key[0].rstrip().endswith((".", "．")):
            return key
        # 名词题和填空可能没有问号，先找更明确的冒号或括号答标。
        if not dotted and (not stop or (blank >= 0 and key.start() >= after)) and key.start() > blank:
            dotted = key
    if dotted and not _QUESTION_ANSWER.search(visible):
        return dotted


def indexed_pair(text):
    """仅在有编号问标的题内解释 A1: 一类标记。保留原题中的普通数字。"""
    prefix = INDEXED_QUESTION.match(text)
    if not prefix:
        return text
    visible = outside_cloze(text)
    key = _indexed_key(visible, prefix.end())
    if not key:
        if _QUESTION_ANSWER.search(visible):
            return "问：" + text[prefix.end():]
        return text
    if int(prefix[1]) != int(key["number"]):
        raise ValueError("问题和答案的编号不一致，请核对同号的问答标记。")
    prompt = text[prefix.end():key.start()].strip()
    if not prompt:
        raise ValueError("请在编号问标后填写题面。")
    return "问：" + prompt + " 答案：" + text[key.end():].strip()


def indexed_columns(front, back):
    """左右列各有编号时一并核对。左列本身是一道完整题时仍按普通问答处理。"""
    prefix = INDEXED_QUESTION.match(front)
    if not prefix:
        return front, back
    key = _PAIRED_ANSWER.match(back)
    if not key:
        return indexed_pair(front), back
    if int(prefix[1]) != int(key["number"]):
        raise ValueError("问题和答案的编号不一致，请核对同号的问答标记。")
    if _indexed_key(outside_cloze(front), prefix.end()):
        raise ValueError("请只在右列保留带编号的答案。")
    return front[prefix.end():].strip(), back[key.end():].strip()


def _question_boundaries(visible, following):
    """答案中也会出现季度 Q4.，只在后续有同号答标或完整问答时拆题。"""
    markers = []
    answer_start = None
    for marker in INLINE_INDEXED_QUESTION.finditer(visible):
        pos = marker.start()
        # 在切片前排除公式内部或未作答题干里的范围，避免截掉下一题的问号和答标。
        if pos and _QUESTION_RANGE.match(visible, pos):
            if visible[pos - 1] in "(=+$,-*/":
                continue
            if answer_start is not None and not _PAIRED_ANSWER.search(visible, answer_start, pos):
                answer_start = marker.end()
                continue
            answer_start = None
        else:
            answer_start = marker.end()
        markers.append(marker)
    for i, marker in enumerate(markers):
        if marker.start():
            last = i + 1 == len(markers)
            rest = visible[marker.end():None if last else markers[i + 1].start()]
            key = _indexed_key(rest, 0)
            asked = re.search(r"[?？]", rest)
            # 公式 =SUM(Q1:R10) 也包含 Q1:。不能拿下一行的答标拆开单元格范围。
            cell = _QUESTION_RANGE.match(visible, marker.start())
            if not key and last and (not cell or rest.rstrip().endswith(("?", "？"))):
                key = _PAIRED_ANSWER.match(following)
            attached = visible[marker.start() - 1].isalnum()
            if attached or marker[0].rstrip().endswith((".", "．")) or cell:
                if not (key and int(key["number"]) == int(marker[1])) and not (
                        asked and (key or _QUESTION_ANSWER.search(rest))):
                    continue
            elif not key and not asked and "}" not in rest and re.match(r"Q\s*[1-4１-４]\s*[:：]", marker[0], re.I):
                # 答案内的「2025 Q2: 12%」缺少另一道题的依据，保留整段。
                if not (last and (ANSWER.match(following) or option_line(following))):
                    continue
        yield marker


_EXAMPLE = re.compile(
    r"""(?:(?:例如|比如|示例|举例|\bexamples?(?: include)?|e\.g\.)\s*[:：]?|\bFAQ\d*\s*[:：]|[「『“]|[:：]\s*["'])$""", re.I)


def _empty_answer(line):
    visible = outside_cloze(line)
    key = _DIVIDER.search(visible)
    return bool(key and key.end() == len(line) and (QUESTION.match(line) or _QUESTION_ANSWER.search(visible)))


def _mixed_index_start(line, following):
    """只在已完成的练习之后拆出有明确答标的新题，保留答案内的标签示例。"""
    if not (marker := INLINE_INDEXED_QUESTION.search(line)) or not marker.start():
        return 0
    visible = outside_cloze(line)
    marker = next(_question_boundaries(visible, following), None)
    if not marker or not marker.start():
        return 0
    first, rest = line[:marker.start()].strip(), visible[marker.end():]
    if not (_indexed_key(rest, 0) or _QUESTION_ANSWER.search(rest) or _PAIRED_ANSWER.match(following)):
        return 0
    if _EXAMPLE.search(first):
        return 0
    if EXPLANATION.match(first) or (CLOZE_START.search(first) and not split_qa(first)):
        return marker.start() if first.endswith(("。", ".", "！", "!")) else 0
    if split_qa(label_question(first)) or ANSWER.match(first) or _empty_answer(first):
        return marker.start()
    return 0


def _joined_parts(line, cuts, number, previous, rows):
    """旧版已按空格拆过题。仅在确实连写的一段内核对唯一一道填空的旧题面。"""
    if not cuts:
        yield line, number, previous
        return
    parts = [line[a:b].strip() for a, b in zip([0, *cuts], [*cuts, len(line)])]
    clozes = [i for i, part in enumerate(parts) if CLOZE_START.search(part)]
    prior = {0: previous}
    if len(clozes) == 1:
        original = previous or line
        if not previous and number > 1 and _PAIRED_ANSWER.match(line):
            question = rows[number - 2].strip()
            if INDEXED_QUESTION.match(question) and not _indexed_key(outside_cloze(question), 0):
                try:
                    original = indexed_pair(question + "\n" + line)
                except ValueError:
                    original = ""
        prior = {clozes[0]: original}
    for i, part in enumerate(parts):
        yield part, number, prior.get(i, "")


def _indexed_parts(rows):
    rows = list(rows)
    for number, raw in enumerate(rows, 1):
        line = raw.strip()
        following = rows[number].strip() if number < len(rows) else ""
        previous = ""
        if not _INDEXED_ANSWER.match(line):
            cut = _mixed_index_start(line, following)
            if cut:
                first = line[:cut].strip()
                # 旧版整行若被当成填空，旧标识应给含标记的那一条。
                later = not CLOZE_START.search(first) and CLOZE_START.search(line)
                # 不带答标的独立填空本来就按中文句号分开，沿用各句的标识。
                separate = first.endswith("。") and CLOZE_START.search(first) and not split_qa(first)
                yield first, number, "" if later or separate else line
                previous = line if later else ""
                line = line[cut:]
        start = 0
        joined = []
        if INDEXED_QUESTION.match(line) or _PAIRED_ANSWER.match(line) or _ZERO_QUESTION.match(line):
            visible = outside_cloze(line)
            key = _PAIRED_ANSWER.search(visible)
            for marker in _question_boundaries(visible, following):
                if not key:
                    break
                pos = marker.start()
                if pos >= key.end():
                    if visible[pos - 1].isalnum():
                        joined.append(pos - start)
                    else:
                        yield from _joined_parts(line[start:pos].strip(), joined, number, previous, rows)
                        previous = ""
                        start = pos
                        joined = []
                    key = _PAIRED_ANSWER.search(visible, marker.end())
        yield from _joined_parts(line[start:], joined, number, previous, rows)


def symbol_rows(rows):
    """用与制卡相同的边界校对编号题，分行答案保留自己的原行号。"""
    pending = None
    for part, number, _ in _indexed_parts(rows):
        if pending and (key := _PAIRED_ANSWER.match(part)):
            line, index, asked = pending
            if (number == line + 1 and int(key["number"]) == index
                    and (asked or not _CELL_RANGE.match(part))):
                part = "答案：" + part[key.end():]
            elif number == line + 1 and key[0].rstrip().endswith((".", "．")):
                # 错号已经由配对流程提示。去掉编号点，不用前一题推断单位。
                part = part[key.end():]
        pending = None
        if prefix := INDEXED_QUESTION.match(part):
            try:
                normalized = indexed_pair(part)
            except ValueError:
                # 制卡已单独报告错号。避免用错配的题面解释数值。
                yield "", number
                continue
            if normalized == part:
                pending = number, int(prefix[1]), part.endswith(("?", "？"))
                normalized = part[prefix.end():]
            part = normalized
        yield part, number


def single_cloze_prompt(text):
    """编辑器和两列表格不能把多道问答合为同一条填空，否则前一道的答案会进入题面。"""
    if not CLOZE_START.search(text):
        return text
    normalized = indexed_pair(text)
    if len(list(_indexed_parts([text]))) > 1 or len(inline_questions(normalized)) > 1:
        raise ValueError("填空题面含多道问答，请分开填写，避免答案出现在正面。")
    return normalized


def _suspect_number(part, following):
    """只提示问号后同行或下一行的疑似编号，绝不代填题目或答案。"""
    zero = _ZERO_QUESTION.match(part)
    one = _QUESTION_ONE.match(part)
    if not (zero or one):
        return None
    visible = outside_cloze(part)
    stop = re.search(r"[?？]\s*", visible)
    if not stop or stop.start() < (zero or one).end():
        return None
    tail = visible[stop.end():]
    answer = tail or following
    a = _ANSWER_ONE.match(answer)
    if zero:
        key = _PAIRED_ANSWER.match(answer)
        if key and answer[key.end():].strip():
            if int(key["number"]) != int(zero[1]):
                return "题首的 0 可能是 Q，问答编号也可能不一致，请核对原页。", not tail
            return "题首的数字 0 可能是问标 Q，请核对原页和问答编号。", not tail
        if a and int(zero[1]) == 1:
            return "题首的 0 可能是 Q，答标中的 1 也可能识别有误，请核对原页。", not tail
    elif a and (one[1] == "1") != (a[1] == "1"):
        if one[1] == "1" and (_indexed_key(visible, 0) or _QUESTION_ANSWER.search(visible)):
            return None  # 题面里的 AI: 之后已有明确答标。
        return "问答编号中的 1 可能被识别成字母或竖线，请核对原页。", not tail
    return None


def _skip_indexed(part, number):
    yield "", "", number
    # 同行后面的完整普通问答不受前一题错号影响。
    for marker in _NEXT_QUESTION.finditer(outside_cloze(part)):
        following = part[marker.start():]
        if split_qa(following):
            yield following, "", number
            break


def _indexed_rows(rows, report):
    """配对同一行或紧接下一行的编号问答。错号时保留空行边界，不把答案接到上一题。"""
    parts = list(_indexed_parts(rows))
    i = 0
    while i < len(parts):
        part, number, prior = parts[i]
        i += 1
        following = parts[i][0] if i < len(parts) and parts[i][1] == number + 1 else ""
        if suspect := _suspect_number(part, following):
            message, paired = suspect
            if report:
                report(number, message)
            if paired:
                part = following
                i += 1
            yield from _skip_indexed(part, number + int(paired))
            continue
        prefix = INDEXED_QUESTION.match(part)
        if not prefix:
            yield part, prior, number
            continue
        visible = outside_cloze(part)
        original = label_question(part)
        if i < len(parts) and not _indexed_key(visible, 0):
            following = parts[i][0]
            if (report and part.endswith(("?", "？")) and parts[i][1] == number + 1
                    and _EMPTY_MARK.fullmatch(following) and not CLOZE_START.search(part)):
                report(number, "下一行只有疑似答标，请核对编号，把答案和答标写在同一行。")
            end = i
            while end < len(parts) and option_line(parts[end][0]):
                end += 1
            if (end < len(parts) and _PAIRED_ANSWER.match(parts[end][0])
                    and (end > i or not _QUESTION_ANSWER.search(visible))):
                part += "\n" + "\n".join(row[0] for row in parts[i:end + 1])
                i = end + 1
            elif (ANSWER.match(following) and part.endswith(("?", "？")) and not CLOZE_START.search(part)
                  and not _QUESTION_ANSWER.search(visible)):
                original = label_question(part, True) + "\n" + following
                part += "\n" + following
                i += 1
        try:
            normalized = indexed_pair(part)
        except ValueError as error:
            if report:
                report(number, str(error))
            yield from _skip_indexed(part, number)
        else:
            # 旧版可能把「Q4. 电阻是多少？ A4: …」误当作定义。不能让这条错误定义
            # 仅在单选问答卡时决定新题标识，也不能让变更问标标点导致重复导入。
            if (prefix[0].rstrip().endswith((".", "．")) and original == part
                    and not CLOZE_START.search(part) and not choice_block(part.splitlines())):
                original = ""
            yield normalized, prior or (original if normalized != part else ""), number


def join_page_regions(parts):
    """不同栏或页眉、页脚交界的残题不能向另一个区域借答案或选项。"""
    result = []
    for part in parts:
        part = part.strip()
        if not part:
            continue
        if result:
            last = result[-1].splitlines()[-1].strip()
            first = part.splitlines()[0].strip()
            if (ANSWER.match(first) or _PAIRED_ANSWER.match(first) or EXPLANATION.match(first)
                    or option_line(first) or last.endswith(("?", "？", ":", "："))
                    or _UNFINISHED.search(last) or _continues_definition(last, first)
                    or (QUESTION.match(last) and not split_qa(last))):
                result.append("")
        result.append(part)
    return "\n".join(result)


def has_extra_answer(question):
    """第二处答标或表格答案列之前，不应有疑似遗漏的答案。"""
    return bool(_EXTRA_ANSWER.search(outside_cloze(question)))


def split_qa(text):
    if is_judgment(text):
        return _judgment_pair(text)
    start = QUESTION.match(text)
    blank = CLOZE_START.search(text)
    if not start and not blank:
        return None
    # 没有「问：」前缀时，只拆分已有填空后面单独标注的答案。
    begin = start.end() if start else 0
    visible = outside_cloze(text) if blank else text
    divider = _DIVIDER.search(visible, begin) if start else None
    if blank:
        # 「问：…答：{{c1::…}}【答案】…」第二个答标才是填空背面的起点。
        trailing = _CLOZE_DIVIDER.search(visible, blank.end())
        if trailing:
            if divider and divider.start() < blank.start():
                begin = 0
            divider = trailing
    if divider:
        question = text[begin:divider.start()].strip().rstrip("，,")
        answer = text[divider.end():].strip()
        if (question[-1:], answer[-1:]) in (("（", "）"), ("(", ")")):
            question, answer = question[:-1].rstrip(" ，,"), answer[:-1].strip()
    elif blank and (tab := visible.find("\t", blank.end())) >= 0:
        # 普通问答之间偶有从表格复制的填空行，右列也不能进入题面。
        question, answer = text[begin:tab].strip(), text[tab + 1:].strip()
    elif start and not blank and visible.count("\t") == 1:
        question, answer = (part.strip() for part in text[begin:].split("\t"))
    else:
        return None
    return (question, answer) if question and answer else None


def _blank_divider(text, start=0, *, keep_qa=False):
    divider = _DIVIDER.search(text, start)
    if divider and re.fullmatch(r"A\s*[:：]\s*", divider[0], re.I):
        # 「方案 A: ___；方案 B: ___」的 A 是题干中的名称，不能当作英文答标。
        if re.search(r"\bB\s*[:：]", text[divider.end():], re.I):
            return _DIVIDER.search(text, divider.end())
        if named_blank(text, divider):
            following = _DIVIDER.search(text, divider.end())
            # 独立「Q: Symbol A: ___」可能就是在问下划线的写法，须有另一个明确的答案来源。
            if following or not keep_qa:
                return following
    return divider


def unit_blank_spaces(text, *, mixed_key=""):
    """定位紧邻明确量名的空。只查题干，不扩大普通下划线规则去匹配代码标识符。"""
    if not _ATTACHED_UNIT.search(text) or CLOZE_START.search(text):
        return []
    if divider := _blank_divider(text):
        text = text[:divider.start()]
    # 已有普通空位而数字答案更多时，未知题名也不能把几个数挤进一空。仅拦截，不据此给出修正。
    values = re.split(r"[、;；，,]", mixed_key.strip().rstrip("。")) if mixed_key else []
    crowded = (len(values) > 1 and len(values) > len(BLANK.findall(text))
               and all(READING.fullmatch(v.strip()) for v in values))
    places, context, end = [], "", 0
    for blank in _QUANTITY_BLANK.finditer(text):
        before = text[max(end, blank.start() - 96):blank.start()].strip()
        # 「电流 ___ μA 与 ___mA」的第一个空已能单独识别，只借用连接词前的量名。
        between = normalize("NFKC", before).replace("μ", "u")
        if end and (previous := _BLANK_UNIT.match(between)):
            between = between[previous.end():].strip()
        if not end or not (BLANK_JOINER.fullmatch(between) or between.lower() == "vs"):
            context = before
        end = blank.end()
        unit = _BLANK_UNIT.match(text, end)
        if not unit or re.search(r"型号|编号|代码|\b(?:model|code|variable)\b", context, re.I):
            continue
        name = unit[0].replace("2", "²").replace("3", "³")
        suffix = name[-2:] if name.endswith(("Hz", "²", "³")) else name[-1]
        if crowded or measurement_prompt(context, suffix, prefixed=name != suffix):
            places.append(blank.end())
    return places


def measurement_blank_pair(left, right, value):
    """检查单个量名、独立单位和明示数字答案。不能只凭文字间距补横线。"""
    question, answer = QUESTION.match(left), ANSWER.match(value)
    if (not question or not answer or not READING.fullmatch(value[answer.end():].strip())
            or not re.fullmatch(r"[A-Za-z][A-Za-z²³23]{0,4}[.。．]?", right)
            or re.search(QUESTION_LABEL, left[question.end():], re.I) or ANSWER.search(left)
            or BLANK.search(left) or not unit_blank_spaces(left + " ___" + right)):
        return False
    candidate = left + " ___ " + right
    try:
        return not choice_block([candidate, value]) and bool(blank_sides(candidate + "\n" + value))
    except ValueError:
        return False


def split_measurement_rows(text, issues):
    """定位量名、单位和答案分开的五行，先由用户核实原图上的横线和答标。"""
    ranges = {}
    if not (unpaired := issues.get(_UNPAIRED_QUESTION)):
        return ranges
    lines = text.splitlines()
    for n in unpaired:
        block = lines[n - 1:n + 4]
        if len(block) != 5 or any("\t" in row for row in block):
            continue
        prompt, gap, unit, second, key = (row.strip() for row in block)
        if gap or second or len(prompt) > 128 or len(key) > 64:
            continue
        # A. 也可能是选项。只接受行尾或紧接下一道明确问题（可有独立题号）。
        rest = (lines[i].strip() for i in range(n + 4, len(lines)) if lines[i].strip())
        following = next(rest, "")
        if re.fullmatch(r"[0-9０-９]{1,4}", following):
            following = next(rest, "")
            if not following:
                continue
        if following and not QUESTION.match(following):
            continue
        candidate = re.sub(r"^A[.．](?= )", "A:", key)
        if measurement_blank_pair(prompt, unit, candidate):
            ranges[n] = n + 4
    return ranges


def repairable_unit_spaces(row, following):
    """只给逐空试算成功、答案都是完整数字的一行返回需加的空格数。"""
    if (len(row) > 1024 or "\t" in row or len(ANSWER.findall(row)) != 1 or INDEXED_QUESTION.search(row)
            or ANSWER.match(following) or _SUSPECT_ANSWER.match(following)):
        return
    positions = unit_blank_spaces(row)
    # 还有未知的 ___Q 或混入代码时，不能把「10,20」误当成仅一空的小数。
    if not 1 <= len(positions) <= 8 or len(re.findall(r"[_＿]{3,}(?=[A-Za-z])", row)) != len(positions):
        return
    for pos in reversed(positions):
        row = row[:pos] + " " + row[pos:]
    try:
        sides = blank_sides(row.strip())
    except ValueError:
        return
    if not sides or choice_block([row.strip()]):
        return
    for _, value, _ in cloze_contexts(sides[0]):
        if not READING.fullmatch(value) and not ((power := SCIENTIFIC.fullmatch(value)) and not power[3]):
            return
    return len(positions)


def blank_sides(text, answer=None):
    """解析带答案的下划线题。显式编号填空和答案中的代码沿用原格式。"""
    blank = BLANK.search(text)
    if not blank or CLOZE_START.search(text):
        return None
    prefix = QUESTION.match(text)
    start = prefix.end() if prefix else 0
    divider = _blank_divider(text, start, keep_qa=bool(prefix and answer is None))
    if divider and divider.start() < blank.start():
        return None
    if divider:
        if answer is not None:
            raise ValueError("下划线填空请只在表格右列填写答案。")
        answer = text[divider.end():]
        text = text[:divider.start()].rstrip(" ，,")
    if _BLANK_KEY_ISSUE.search(text, blank.end()) or has_extra_answer(text[blank.end():]):
        raise ValueError(BLANK_KEY_ISSUE)
    if unit_blank_spaces(text, mixed_key=answer or ""):
        raise ValueError(UNIT_SPACE_ISSUE)
    prompt = re.sub(r"^填空题?\s*[:：]\s*", "", text[start:])
    key = answer or ""
    # CSV / TSV 的右列可能自带答案标签。仅移除开头的一次，不拆答案正文。
    label = ANSWER.match(key) if not divider else None
    front, back = fill_blanks(prompt, key[label.end():] if label else key)
    original = None
    if label or re.search(r"解析|解释|Explanation", key, re.I):
        try:
            old = fill_blanks(prompt, key, previous=True)
        except ValueError:
            old = None
        if old and old != (front, back) and cloze_numbers(old[0]) == cloze_numbers(front):
            original = old
    return front, back, original


def join_blank_fragments(parts):
    """只验证题干和答案能否对应。自动补空还必须逐条核实原图笔画。"""
    if not 3 <= len(parts) <= 5 or not all(BLANK_JOINER.fullmatch(mid) for mid in parts[1:-1]):
        return None
    first = parts[0]
    prompt = QUESTION.match(first)
    if not prompt and not BLANK_HEADING.fullmatch(first):
        return None
    rest = " ".join([first[prompt.end():] if prompt else first, *parts[1:]])
    if (BLANK.search(rest) or CLOZE_START.search(rest) or re.search(QUESTION_LABEL, rest, re.I)
            or INDEXED_QUESTION.search(rest) or len(ANSWER.findall(parts[-1])) != 1):
        return None
    candidate = first + "".join((" ___" if part.startswith(tuple(".。?？,，、")) else " ___ ") + part
                                for part in parts[1:])
    try:
        if not blank_sides(candidate) or choice_block([candidate]):
            return None
    except ValueError:
        return None
    return candidate


def _reading_start(lines, end):
    """定位被空行拆开的量名、单位和数字答案。这里只找范围，不推断空数、数值或单位。"""
    block = lines[end - 5:end]
    if any(len(row) > 128 or "\t" in row for row in block):
        return
    head, gap, last, second, key = (row.strip() for row in block)
    mark = _PLAIN_ANSWER.match(key)
    if (gap or second or not mark or not re.fullmatch(
            r"[+−—-]? *\d[\d .．,，、；;×xX±+−—一⁺⁻⁰¹²³⁴⁵⁶⁷⁸⁹-]*[。.]?", key[mark.end():])):
        return

    def matches(name, unit):
        # v 也可能是电压单位。仅供定位，不能据此改大小写或去掉疑似误读的句号。
        unit = normalize("NFKC", unit).replace("μ", "u")
        if unit == "v":
            unit = "V"
        return (re.fullmatch(r"[^\W\d_]+(?: +[^\W\d_]+)*", name)
                and _BLANK_UNIT.fullmatch(unit) and unit_blank_spaces(name + " ___" + unit))

    unit = re.sub(r"[。．.O０0]$", "", last)
    if matches(head, unit):
        return end - 4
    # 「电流 / mA 与 / mA0」或「电压为 / V, 功率为 / WO」。两侧须分别对应量名。
    pair = re.fullmatch(r"(?:(.+?) +)?([A-Za-zµμ²³23]+) *[、,，和与及或至] *(.*)", head)
    if not pair:
        return
    name, left, other = pair.groups()
    start = end - 4
    if not name:
        prefix = lines[end - 7:end - 5] if end >= 7 else []
        if not prefix or prefix[1].strip() or any("\t" in row or len(row) > 128 for row in prefix):
            return
        start = end - 6
        name = prefix[0].strip()
    if matches(name, left) and matches(other or name, unit):
        return start


def _can_restore_reading_pair(lines, start, end):
    """仅供用户在原图确认两处横线后补空。定位时容忍的单位错字不能进入修复。"""
    if end - start != 6:
        return False
    name, middle, last, key = (row.strip() for row in lines[start - 1:end:2])
    pair = re.split(r"[、,，和与及或至]", middle)
    if len(pair) != 2:
        return False
    left = pair[0].rstrip()
    right = re.sub(r"[。．.]$", "", last)
    if not all(_BLANK_UNIT.fullmatch(unit.replace("µ", "u").replace("μ", "u")) for unit in (left, right)):
        return False
    # 两个数字之间的逗号也可能是小数点，缺失的指数或容差同样需要人工核对。
    number = r"[+−-]?[0-9]+(?:\.[0-9]+)?"
    mark = _PLAIN_ANSWER.match(key)
    if not mark or not re.fullmatch(number + r" *[、;；] *" + number, key[mark.end():]):
        return False
    for positions in (range(start - 2, -1, -1), range(end, len(lines))):
        neighbor = next((lines[i].strip() for i in positions if lines[i].strip()), "")
        if neighbor and not re.fullmatch(r"[0-9０-９]{1,4}", neighbor):
            return False
    try:
        result = blank_sides(f"{name} ___ {middle} ___ {last}\n{key}")
        return bool(result and cloze_numbers(result[0]) == {1, 2})
    except ValueError:
        return False


def split_blank_rows(text, issues):
    """返回待人工对照的行范围。没有完整答标或答案数不符时只定位，不能替用户补空。"""
    ends = [*issues.get(_ORPHAN_ANSWER, ()), *issues.get(_BROKEN_READINGS, ())]
    if not ends:
        return {}
    lines = text.splitlines()
    prompts = set(issues.get(_UNPAIRED_QUESTION, ()))
    ranges = {}
    for end in ends:
        if not 5 <= end <= len(lines):
            continue
        if start := _reading_start(lines, end):
            ranges[end] = {"first": start, "fillable": _can_restore_reading_pair(lines, start, end), "readings": True}
            continue
        for distance in (2, 4, 6, 8):
            first = end - distance
            if first < 1 or lines[first].strip():
                break
            head = lines[first - 1].strip()
            if BLANK_JOINER.fullmatch(head):
                continue
            if distance >= 4 and (BLANK_HEADING.fullmatch(head) or (first in prompts and QUESTION.match(head))):
                parts = [line.strip() for line in lines[first - 1:end:2]]
                ranges[end] = {"first": first, "fillable": bool(join_blank_fragments(parts))}
            break
    return ranges


def repairable_blank_key(text):
    """仅试算一个明确问标、一道空和一个残缺答标。原文仍须手动确认。"""
    prompt = QUESTION.match(text)
    blank = BLANK.search(text)
    if (not prompt or not blank or "\t" in text or ANSWER.search(text) or BLANK.search(text, blank.end())
            or INDEXED_QUESTION.search(text) or text.count("·") != 1):
        return False
    mark = _BLANK_DOT.search(text, blank.end())
    if (not mark or len(_SUSPECT_ANSWER.findall(text)) != 1
            or re.search(QUESTION_LABEL, text[prompt.end():], re.I)):
        return False
    try:
        return bool(blank_sides(text[:mark.end(1)] + "：" + text[mark.end():]))
    except ValueError:
        return False


def numbered_cloze_key(text):
    """旧版只把无编号答标移出填空题面。表格重导时需要区分两种旧标识。"""
    if blank := CLOZE_START.search(text):
        divider = _CLOZE_DIVIDER.search(outside_cloze(text), blank.end())
        return bool(divider and divider["number"])
    return False


def previous_cloze_sides(text, question, back):
    """对照旧版未拆出的答案标签，让重新生成的填空更新原笔记。"""
    if is_judgment(text):
        return None
    start = QUESTION.match(text)
    first, newline, following = text.partition("\n")
    if newline and not (start and _PLAIN_ANSWER.match(following)):
        text = first
    begin = start.end() if start else 0
    blank = CLOZE_START.search(text)
    if not blank:
        return None
    divider = _PLAIN_DIVIDER.search(outside_cloze(text), begin if start else blank.end())
    if divider and divider.start() > blank.start():
        front = text[begin:divider.start()].strip().rstrip("，,")
        old = front, cloze_back(front, text[divider.end():])
    elif "\t" in text:
        return None
    else:
        if not start:
            marked = [part.strip() for part in split_sentences(text) if CLOZE_START.search(part)]
            # 分句后只用第一句会把后续空的编号和答案都丢掉。即便同号也要保留完整身份。
            if len(marked) != 1:
                return None
            text = marked[0]
        old = text, reveal_cloze(text)
    return old if old != (question, back) else None


_UNFINISHED = re.compile(r"[、，,]$|}}\s*(?:和|与|或|及|and|or)$", re.IGNORECASE)
_BOUNDARY = re.compile(r"^(?:第[一二三四五六七八九十百零\d]+[章节讲]|Chapter\s+\d+|"
                       r"[一二三四五六七八九十\d]+[、.．)]|(?:单|多)?(?:选|选择)题?\s*[:：])", re.IGNORECASE)
# 允许「答：」后单独一行的 2.5 kg，保留「1.2 交流电」等标题边界。
_DECIMAL_VALUE = re.compile(
    r"\d+\.\d+(?:\s*(?:[eE]|[×x]\s*10\^?)[+−-]?\d+)?"
    r"(?:\s*(?:%|‰|°\s*[CF]?|[kcmμn]?m[23]?|km/h|m/s2?|[kμm]?[gAVΩ]|[kM]?Hz|"
    r"m?[Ls]|[kM]?(?:Wh?|J|N)|[kM]?Pa|[km]?g/(?:m?L|m3)|"
    r"千克|公斤|克|毫克|千米|公里|米|厘米|毫米|升|毫升|秒|伏特?|安培?|欧姆|摄氏度))?[。.,、]?")


def _decimal_value(line):
    return len(line) <= 64 and _DECIMAL_VALUE.fullmatch(normalize("NFKC", line)) is not None


def contains_study_content(line, previous):
    """筛掉可能包含答案的章、节候选行，包括续行及同一行的其他知识点。"""
    if ANSWER.search(line) or INDEXED_QUESTION.search(line) or _decimal_value(line):
        return True
    # 未知单位也可能是续答。避免把未配对的疑似小数行传播到其他题的章节字段。
    if previous and (not _BOUNDARY.match(line) or re.match(r"\d+[.．]\d", line)):
        if (_UNFINISHED.search(previous) or _EMPTY_MARK.search(previous) or
                any(m.end() == len(previous) for m in ANSWER.finditer(previous)) or
                any(m.end() == len(previous) for m in _INDEXED_ANSWER.finditer(previous))):
            return True
    for part in re.split(r"[。；]", line):
        part = part.strip()
        if (DEFINITION.match(part) or list_statement(part) or labelled_definition(part)
                or study_relation(part) or named_formula(part)
                or re.search(r"是指|包括|分为|的(?:作用|特点|优点|缺点)是|定义[：:]", part)):
            return True
    return False


def _answer_continuation(line, pair, lines, index):
    """只接在明确的答标或未完的并列答案之后，不跨题、空行或章节。"""
    if not pair:
        divider = _DIVIDER.search(outside_cloze(line))
        if not divider or divider.end() != len(line):
            return line, index
    start = index
    tail = pair[1] if pair else ""
    while not tail or _UNFINISHED.search(tail):
        if index >= len(lines):
            return None, index
        following = lines[index]
        if (not following or QUESTION.match(following) or ANSWER.match(following) or EXPLANATION.match(following)
                or (_BOUNDARY.match(following) and not _decimal_value(following)) or is_judgment(following)
                or (BLANK.search(following) and (_blank_divider(following)
                    or (index + 1 < len(lines) and ANSWER.match(lines[index + 1]))))
                or re.search(r"[?？]", outside_cloze(following)) or choice_block(lines, index)
                or (tail and (DEFINITION.match(following) or study_relation(following.rstrip("。"))
                              or named_formula(following.rstrip("。"))))):
            return None, index
        tail = following
        index += 1
    if index > start:
        line = "\n".join([line, *lines[start:index]])
    return line, index


def join_answer_lines(text, lines):
    """合并已配对的答案续行，同时保留原先被截短的笔记供重导。"""
    if len(lines) < 2:
        return text, None
    stop = 2 if ANSWER.match(lines[1]) and not split_qa(lines[0]) else 1
    prefix = "\n".join(lines[:stop])
    if stop == len(lines) or not split_qa(text):
        return text, None
    divider = _DIVIDER.search(outside_cloze(prefix))
    if not divider or not (divider.end() == len(prefix) or _UNFINISHED.search(prefix)):
        return text, None
    parts = [prefix]
    for line in lines[stop:]:
        if re.search(r"(?:,| and| or)$", parts[-1], re.IGNORECASE):
            parts.append(" ")
        parts.append(line.strip())
    return "".join(parts), prefix


_NEXT_QUESTION = re.compile(r"(?<=[\s。.!！;；}])" + QUESTION_LABEL, re.IGNORECASE)
_INLINE_LABEL = re.compile(QUESTION_LABEL, re.I)
_STACKED_PROMPT = re.compile(r"[?？\s]" + QUESTION_LABEL, re.IGNORECASE)


def _damaged_answer(part):
    if not QUESTION.match(part):
        return False
    visible = outside_cloze(part)
    return _QUESTION_ANSWER.search(visible) or _EMPTY_MARK.search(visible) or _EXTRA_ANSWER.search(visible)


def nested_qa(pair):
    """同一背面又有「题目？答：…」时不能自动改答。保留引文和标记示例。"""
    if not pair or not pair[0].endswith(("?", "？")):
        return False
    answer = pair[1]
    return not CLOZE_START.search(answer) and not EXAMPLE_ANSWER.match(answer) and bool(
        _QUESTION_ANSWER.search(answer) or _SUSPECT_INLINE.search(answer))


# 在已分开的问答中再核对英文句末，避免下一条填空的正面带上上一题的答案。
_ENGLISH_STOP = re.compile(r"(?<=[a-zA-Z0-9])[.!][ \t]+(?=[A-Z]|\{\{)")
_SINGLE_UNIT = re.compile(r"\d[ \t]+[mgsVAWFC]$")
_ABBREVIATED_STOP = re.compile(r"(?:,[ \t]*D\.C|\d[ \t]*(?:(?P<clock>[ap]\.m)|B\.C(?:\.E)?|A\.D))$", re.I)
_TIME_ZONE = re.compile(r"(?:UTC|GMT|[ECMP][SD]T|Pacific|Eastern|Central|Mountain|Atlantic)\b|"
                        r"[A-Z][a-z]+ (?:[Ss]tandard |[Dd]aylight )?[Tt]ime\b")
_SHORT_FORM = re.compile(
    r"\b(?:[a-z]|Mr|Mrs|Ms|Dr|Prof|Rev|Gen|Capt|Lt|St|Mt|Jr|Sr|Inc|Ltd|Corp|Co|Dept|Univ|"
    r"Ave|Blvd|Rd|No|Fig|Sec|Ch|Art|Vol|Ref|Eq|Ex|pp|pg|etc|approx|vs|"
    r"Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sept?|Oct|Nov|Dec|Mon|Tues?|Wed|Thu(?:rs?)?|Fri|Sat)$", re.I)


def _before_english_cloze(line):
    blank = CLOZE_START.search(line)
    if not blank:
        return [line]
    end = 0
    for stop in _ENGLISH_STOP.finditer(line):
        if stop.end() > blank.start():
            break
        # 跳过 Dr. Smith、U.S. 等称谓和缩写。15.2 m. 一类单位后仍能另起一句。
        tail = line[max(0, stop.start() - 24):stop.start()]
        if stop[0].startswith(".") and _SHORT_FORM.search(tail) and not _SINGLE_UNIT.search(tail):
            # 时间、年代和市名后的缩写也能结束一题。保留时区和仅有一个裸空的后缀。
            ending = _ABBREVIATED_STOP.search(tail)
            if not ending or (ending["clock"] and _TIME_ZONE.match(line, stop.end())):
                continue
            if stop.end() == blank.start() and not re.search(r"\w", outside_cloze(line[stop.end():])):
                continue
        end = stop.end()
    if not end:
        return [line]
    before = line[:end].rstrip()
    if marker := ANSWER.match(before):
        answer = before[marker.end():]
    elif pair := split_qa(label_question(before)):
        answer = pair[1]
    else:
        return [line]
    if EXAMPLE_ANSWER.match(answer) or _EXAMPLE.search(before):
        return [line]
    return [before, line[end:]]


def inline_questions(line):
    return [part for group in _labelled_questions(line) for part in _before_english_cloze(group)]


def _question_after_cloze(current, following, pair):
    if not (current.endswith(("。", ".", "！", "!")) and QUESTION.match(following) and CLOZE_START.search(current)):
        return False
    if current.endswith("。"):
        return True
    # 英文句点和叹号后还要有明确问号。两边原有空位时保留整组编号及其评分。
    prompt = pair[0] if pair else following
    if not pair and (key := _DIVIDER.search(outside_cloze(following))):
        prompt = following[:key.start()].rstrip()
    return prompt.endswith(("?", "？")) and not CLOZE_START.search(prompt)


def _labelled_questions(line):
    """PDF 可能把多道题排在同一行。只拆明确的问题，保留答案内的标记示例。"""
    if not (QUESTION.match(line) or ANSWER.match(line) or CLOZE_START.search(line)
            or _QUESTION_ANSWER.search(line) or EXPLANATION.search(line)):
        return [line]
    visible = outside_cloze(line)
    starts = {m.start() for m in _NEXT_QUESTION.finditer(visible)}
    # 空答标可能紧贴下一道题，不能把后题连同答案写回上一张卡。
    starts.update(key.end() for key in _DIVIDER.finditer(visible) if _INLINE_LABEL.match(visible, key.end()))
    attached = {m.start() for m in _ATTACHED_QUESTION.finditer(visible)}
    starts = list(starts | attached)
    cloze_sentence = None
    if blank := CLOZE_START.search(line):
        # 「{{c1::甲}}。答案：甲。{{c1::乙}}。答案：乙」也有两套独立答标。
        for boundary in re.finditer(r"。\s*", visible):
            if CLOZE_START.match(line, boundary.end()):
                starts.append(boundary.end())
            elif boundary.end() < blank.start():
                # 第一处空前可能还有几字题干，找最后一个完整句号，避免带上前题答案。
                cloze_sentence = boundary.end()
        if cloze_sentence and cloze_sentence not in starts:
            # 前面的完整问标可能属于这道填空，保留它与空位之间的提示句。
            begin = max((pos for pos in starts if pos < cloze_sentence), default=0)
            before = line[begin:cloze_sentence].strip()
            if split_qa(label_question(before)) or ANSWER.match(before):
                starts.append(cloze_sentence)
    if not starts:
        return [line]
    starts.sort()
    parts = []
    start = 0
    for pos, stop in zip(starts, starts[1:] + [len(line)]):
        following = line[pos:stop].strip()
        pair = split_qa(following)
        # 问标紧贴上一个答案时，后题还要有明确的问答或原生填空，不能只凭一个问号截断。
        damaged = not pair and _damaged_answer(following)
        if pos in attached and not (damaged or CLOZE_START.search(following)
                                    or (pair and pair[0].endswith(("?", "？")))):
            continue
        current = line[start:pos].strip()
        if _EXAMPLE.search(current):
            continue
        empty = _empty_answer(current)
        if empty and pair and not pair[0].endswith(("?", "？")) and not CLOZE_START.search(following):
            continue
        # 已完整作答的普通问答之后，句首的原生填空即使没有答标也应单独出题。
        starts_cloze = CLOZE_START.match(following) or (pos == cloze_sentence and CLOZE_START.search(following))
        separate_cloze = starts_cloze and not CLOZE_START.search(current)
        if not (pair or damaged or following.endswith(("?", "？")) or
                (QUESTION.match(following) and CLOZE_START.search(following)) or separate_cloze):
            continue
        # 解析后的新题必须另起一句，不能把「例如 问：…答：…」拆成练习。
        after_explanation = (current.endswith(("。", ".", "！", "!")) and EXPLANATION.search(current)
                             and (EXPLANATION.match(current) or choice_block([current])))
        after_cloze = _question_after_cloze(current, following, pair)
        if (empty or split_qa(label_question(current)) or _damaged_answer(current)
                or ANSWER.match(current) or after_cloze
                or (QUESTION.match(current) and current.endswith(("?", "？"))) or after_explanation):
            parts.append(current)
            start = pos
    return [*parts, line[start:].strip()]


def split_explanation(text):
    """解析行不参与题型判断或填空编号的提取。"""
    question, separator, last = text.rpartition("\n")
    if separator and EXPLANATION.match(last):
        return question, last
    return text, ""


def is_exercise(entry):
    """已标注的题目可直接制卡，不按普通教材段落筛选。"""
    return bool(QUESTION.match(entry) or CLOZE_START.search(entry) or BLANK.search(entry)
                or is_judgment(split_explanation(entry)[0]) or choice_block(entry.splitlines()))


def _take_explanation(entry, lines, index):
    if index < len(lines):
        next_line = lines[index]
        label = EXPLANATION.match(next_line)
        if label and next_line[label.end():].strip() and not CLOZE_START.search(next_line):
            return entry + "\n" + next_line, index + 1
    return entry, index


def page_entries(text, report=None, *, with_previous=False):
    """返回已配对的整道题或普通句子，跳过缺少配对的单独标记行。"""
    for value, original, _ in numbered_entries(text, report, with_previous=with_previous):
        yield (value, original) if with_previous else value


def numbered_entries(text, report=None, *, with_previous=False, cloze_periods=None):
    """同时保留每道题开始的物理行号，续行、选项和同行多题不会偏移位置。"""
    yield from numbered_rows(text.splitlines(), report, with_previous=with_previous, cloze_periods=cloze_periods)


def _damaged_letter_pair(question, following):
    """选择题已先处理。其余疑似 Q/A 题不能把「A. …」当成独立定义。"""
    if not _LETTER_PROMPT.match(question) or CLOZE_START.search(question):
        return 0
    stop = re.search(r"[?？]\s*", question)
    if not stop or ANSWER.search(question[:stop.start()]):
        return 0
    tail = question[stop.end():]
    answer = tail or following
    if _LETTER_ANSWER.match(answer) and not CLOZE_START.search(answer):
        return 1 if tail else 2
    return 0


def _suspect_pair(question, following):
    """只提示紧邻的问答标记，不据此认定题意、编号或答案。"""
    if not question.endswith(("?", "？")) or CLOZE_START.search(question):
        return None
    if _SUSPECT_ANSWER.match(following) and not CLOZE_START.search(following):
        return "下一行疑似把答标的冒号识别成其他标点，请对照原页核对。"
    return None


WORD_GLOSS_ISSUE = "英文问句下一行可能是词义，缺少答标。请对照原页确认这两行是否属于同一题。"
_WORD_QUESTION = re.compile(r"[A-Za-z][A-Za-z'’-]+(?:[ \t]+[A-Za-z][A-Za-z'’-]*){0,3}[ \t]*[?？]")
_SHORT_GLOSS = re.compile(r"(?!答|问|参考|正确|标准|解析|说明|选项|请|练习|附录|讨论|目录|第)[\u3400-\u9fff]{1,16}")


def _word_gloss_issue(lines, i):
    """词表扫描可能同时丢掉问标和答标。只提示检查，不把未标记的两行当作题答。"""
    question = lines[i]
    if (len(question) > 64 or not question.endswith(("?", "？")) or not _SHORT_GLOSS.fullmatch(lines[i + 1])
            or (i and lines[i - 1].endswith(("?", "？")))):
        return None
    after = lines[i + 2] if i + 2 < len(lines) else ""
    if after and not (QUESTION.match(after) or _WORD_QUESTION.fullmatch(after)
                      or re.fullmatch(r"\d{1,4}\s*/\s*\d{1,4}", after)):
        return None
    if _WORD_QUESTION.fullmatch(question):
        if split_qa(label_question(question, True) + "\n答：" + lines[i + 1]) == (question, lines[i + 1]):
            return WORD_GLOSS_ISSUE
    elif re.fullmatch(r"[A-Za-z0-9 ]*[《》|][A-Za-z0-9 ]+[?？]", question) and re.search(r"[A-Za-z]", question):
        return "英文题面可能含识别错的括号或竖线，下一行可能是词义。请先对照原页核对单词和答标。"
    return None


def repairable_word_marks(text, candidates):
    # 解析时按段落分组。允许补标前再核对物理行和跨段的相邻题答，避免隔行还有另一份答案。
    numbers, lines = [], []
    for n, line in enumerate(text.splitlines(), 1):
        if value := line.strip():
            numbers.append(n)
            lines.append(value)
    wanted = set(candidates)
    return [n for i, n in enumerate(numbers[:-1]) if n in wanted and numbers[i + 1] == n + 1
            and _word_gloss_issue(lines, i) == WORD_GLOSS_ISSUE]


def _missing_answer(line):
    if not line or ANSWER.match(line) or EXPLANATION.match(line) or CLOZE_START.search(line):
        return False
    if BLANK.search(line):
        return not _blank_divider(line)
    if is_judgment(line):
        return not split_qa(line) and not _DIVIDER.search(line)
    return (QUESTION.match(line) or line.endswith(("?", "？"))) and not split_qa(label_question(line, True))


def _stacked_answers(lines, index, prefix):
    """返回不能安全配对的答案行数。同一行双栏题之间可能没有空格。"""
    answer = lines[index + 1]
    following = lines[index + 2] if index + 2 < len(lines) else ""
    separate = ANSWER.match(following) or _STACKED_KEY.match(following)
    if not (separate or _DIVIDER.search(answer, prefix.end()) or _STACKED_KEY.search(answer, prefix.end())):
        return 0
    current = lines[index]
    if _missing_answer(current) and (_STACKED_PROMPT.search(current)
                                     or index and _missing_answer(lines[index - 1])):
        return 2 if separate else 1
    return 0


def _answer_fragment(line):
    return (line and not is_exercise(line) and not ANSWER.match(line) and not option_line(line)
            and not EXPLANATION.match(line) and not _UNFINISHED.search(line) and not re.search(r"[?？]", line)
            and (not _BOUNDARY.match(line) or _decimal_value(line)))


def _calculation_end(lines, i, pending):
    """只越过与前面空答标同数的独立答案，不跨空行、章节或新题。"""
    line = lines[i]
    separate = line.endswith(("?", "？")) and i + 1 < len(lines) and ANSWER.match(lines[i + 1])
    start = i + (2 if separate else 1)
    end = start + pending
    if end >= len(lines) or "=" not in lines[end] or QUESTION.match(lines[end]):
        return
    if separate:
        line += "\n" + lines[i + 1]
    if CLOZE_START.search(line) or BLANK.search(line):
        return
    pair = split_qa(label_question(line, bool(separate)))
    if pair and continues_equation(pair[1], lines[end]) and all(_answer_fragment(v) for v in lines[start:end]):
        return end + 1


def _detached_answers(lines):
    """识别连续空答标后另成一列的答案，不把第一条接给最后一题。"""
    groups = {}
    start = i = count = 0
    while i < len(lines):
        line = lines[i]
        width = 0
        if (line.endswith(("?", "？", ":", "：", "】", "]", "〗", "〕"))
                and not CLOZE_START.search(line) and not ANSWER.match(line)):
            if (line.endswith(("?", "？")) and i + 1 < len(lines) and ANSWER.fullmatch(lines[i + 1])
                    and not split_qa(line)):
                width = 2
            else:
                match = _DIVIDER.search(line)
                if (match and match.end() == len(line)
                        and (QUESTION.match(line) or line[:match.start()].rstrip().endswith(("?", "？")))):
                    width = 1
        if width:
            if not count:
                start = i
            count += 1
            i += width
            continue
        # 部分识别稿把 5−8=−3 拆成 5 和「一 8 = 一 3」，中间还可能夹着前面几题的答案。
        if end := _calculation_end(lines, i, count):
            groups[start if count else i] = (
                end, "算式可能拆到了后面的行。请对照原页补全答案，扫描稿可试「按行合并识别片段」。")
            i = end
            count = 0
            continue
        # 保留最后一题唯一的续答、逗号续行及紧随其后的独立练习。
        if count >= 2:
            end = i
            for candidate in lines[i:i + count]:
                if not _answer_fragment(candidate):
                    break
                end += 1
            if end - i >= 2:
                groups[start] = (
                    end, "连续题目的答标为空，答案可能集中在后面。请逐题配对，扫描稿可试「按行合并识别片段」。")
        count = 0
        i += 1
    return groups


def group_split_scores(text, issues):
    """将整题试算通过的题干和选项两条通用提示合并，返回可供手动确认的原文行号。"""
    questions = issues.get(_UNPAIRED_QUESTION)
    options = set(issues.get(_INCOMPLETE_CHOICE, ()))
    if not questions or not options or re.search(r"[\v\f\x1c-\x1e\x85\u2029]", text):
        return {}
    lines = text.splitlines()
    gaps = {n: end for n in questions if n + 4 in options and (end := split_score_end(lines, n - 1))}
    if gaps:
        for reason, offset in ((_UNPAIRED_QUESTION, 0), (_INCOMPLETE_CHOICE, 4)):
            keep = [n for n in issues.pop(reason) if n - offset not in gaps]
            if keep:
                issues[reason] = keep
        issues["分值可能把题干和选项隔开了，请对照原页核对是否为同一道题。"] = sorted(gaps)
    return gaps


def _joined_cloze_row(original, lines, i):
    """旧填空还带着后一道题。按旧版的题面、答行和解析核对，不吞掉第三题。"""
    first = lines[i]
    if (i + 1 >= len(lines) or not first.endswith((".", "！", "!")) or not original.startswith(first)
            or not CLOZE_START.search(first) or split_qa(first)):
        return original
    next_line = lines[i + 1]
    if not QUESTION.match(next_line) or not original[len(first):].lstrip().startswith(next_line):
        return original
    original = original[:original.index(next_line, len(first)) + len(next_line)]
    end = i + 2
    pair = split_qa(original)
    if not pair and end < len(lines) and ANSWER.match(lines[end]):
        original += "\n" + lines[end]
        end += 1
        pair = split_qa(original)
    # 无问标的旧填空没有完整答句时，仅取首行（包括行尾空的 A:）。
    if pair or QUESTION.match(original):
        original, end = _answer_continuation(original, pair, lines, end)
    return _take_explanation(original, lines, end)[0] if original else ""


def numbered_rows(rows, report=None, *, with_previous=False, cloze_periods=None):
    """正文按 splitlines 分行，表格由 csv.reader 提供物理行。"""
    lines, numbers, previous = [], [], {}
    for line, indexed_original, number in _indexed_rows(rows, report):
        parts = _labelled_questions(line)
        if with_previous and indexed_original:
            if ANSWER.match(line) and lines and QUESTION.match(lines[-1]) and not split_qa(lines[-1]):
                previous[len(lines) - 1] = lines[-1] + "\n" + indexed_original
            else:
                previous[len(lines)] = indexed_original
        if with_previous and len(parts) > 1:
            # 旧版整行最多生成一条笔记。优先给同类型的第一条沿用旧标识。
            original, offset = line, len(lines)
            if ANSWER.match(line) and lines and QUESTION.match(lines[-1]) and not split_qa(lines[-1]):
                original = lines[-1] + "\n" + line
                offset -= 1
            group = lines[offset:] + parts
            target = next((i for i, part in enumerate(group) if CLOZE_START.search(part)), 0)
            if EXPLANATION.match(line):
                target = 0  # 旧解析属于上面的选择题，不属于后面新拆出的填空。
            elif offset < len(lines) and target == 1:
                target = 0  # 第一段答案与上行问题组成同一道题。
            previous[offset + target] = original
        for part in parts:
            split = _before_english_cloze(part)
            if with_previous and len(split) == 2:
                # 英文句点分题前，旧填空只包含本段，不包含前后已单独识别的其他问答。
                original = part
                if ANSWER.match(part) and lines and QUESTION.match(lines[-1]) and not split_qa(lines[-1]):
                    original = lines[-1] + "\n" + part
                previous[len(lines) + 1] = original
            lines.extend(split)
            numbers.extend([number] * len(split))
    detached = _detached_answers(lines)
    i = 0
    while i < len(lines):
        if i in detached:
            end, reason = detached[i]
            if report:
                # 编号问答可能已把独占下一行的 A2: 并到题面，仍须标出原来的两行。
                for n in range(numbers[i], numbers[end - 1] + 1):
                    report(n, reason)
            i = end
            continue
        line = lines[i]
        original = _joined_cloze_row(previous[i], lines, i) if i in previous else ""
        if EXPLANATION.match(line):
            if report:
                report(numbers[i], "请将完整解析紧接在已作答的题目下一行，解析中请勿使用填空标记。")
            i += 1
            continue
        choice = choice_block(lines, i)
        if choice:
            if not choice.sides:
                if repair := damaged_choice_key(lines, i, choice):
                    index, i = repair
                    if report:
                        report(numbers[index], CHOICE_KEY_ISSUE)
                    continue
                if report:
                    report(numbers[i], choice.issue or _INCOMPLETE_CHOICE)
            else:
                # 旧选择题曾把整行解析（含下一题）写在背面，沿用其标识以便重导更正。
                last = choice.end - 1
                if last > i and last in previous and EXPLANATION.match(lines[last]):
                    original = "\n".join([*lines[i:last], previous[last]])
                yield choice.text, original, numbers[i]
            i = choice.end
            continue
        i += 1
        number = numbers[i - 1]
        following = lines[i] if i < len(lines) and numbers[i] == number + 1 else ""
        if span := _damaged_letter_pair(line, following):
            if report:
                report(number, "问答标点可能识别有误。请核对 Q: 和 A:，如为选择题请补齐选项和正确答案。")
            i += span - 1
            continue
        # 下划线和判断题也会读取下一行答案，需在任何一类题取走它之前检查。
        next_answer = i < len(lines) and ANSWER.match(lines[i])
        if next_answer and (span := _stacked_answers(lines, i - 1, next_answer)):
            if report:
                for n in dict.fromkeys(numbers[i - 1:i + span]):
                    report(n, "连续题目后出现多个疑似答标，可能串栏。请逐题配对，双栏材料可选「等宽双栏」重读。")
            i += span
            continue
        if BLANK.search(line) and not CLOZE_START.search(line):
            if next_answer and not _blank_divider(line):
                line += "\n" + lines[i]
                i += 1
            try:
                if blank_sides(line):
                    line, i = _take_explanation(line, lines, i)
                    yield line, original, number
                    continue
            except ValueError as error:
                if report:
                    report(number, str(error))
                continue
        judgment = is_judgment(line)
        if not judgment:
            line = label_question(line, i < len(lines) and ANSWER.match(lines[i]))
            # 已识别为问答的题保留旧题型。无问标的紧排题不能静默漏掉。
            if not QUESTION.match(line) and unit_blank_spaces(line):
                if report:
                    report(number, UNIT_SPACE_ISSUE)
                if next_answer and not _blank_divider(line):
                    i += 1
                continue
        if judgment and i < len(lines) and ANSWER.match(lines[i]) and not _DIVIDER.search(outside_cloze(line)):
            line = "判断：" + _JUDGMENT.sub("", line) + "\n" + lines[i]
            i += 1
        pair = split_qa(line)
        if judgment and not pair:
            if report:
                report(number, "请每行写一道判断题并标明结果，例如「判断：题干（对）」或在下一行写「答案：错」。")
            continue
        next_answer = i < len(lines) and ANSWER.match(lines[i])
        warning = None
        if not pair and not next_answer and not CLOZE_START.search(line):
            tail = re.search(r"[?？]\s*(?=\S)", line)
            if tail and (INDEXED_QUESTION.match(line) or _PAIRED_ANSWER.match(line, tail.end())):
                if report:
                    report(number, "编号问答缺少可配对的标记，请核对问答编号和标点。")
                continue
        if not pair and not next_answer and i < len(lines) and numbers[i] == number + 1:
            # 残缺答行不能再作为单独的定义提取，例如「Answer. 水是……」。
            if suspect := _suspect_pair(line, lines[i]):
                if report:
                    report(number, suspect)
                i += 1
                continue
            if report and (missing := _word_gloss_issue(lines, i - 1)):
                report(number, missing)
        if report and not pair and not next_answer:
            if _SUSPECT_INLINE.search(line) and not CLOZE_START.search(line):
                warning = "同一行问号后的答标可能识别有误，请对照原页核对冒号。"
                if not QUESTION.match(line):
                    report(number, warning)
        if pair or QUESTION.match(line) or (CLOZE_START.search(line) and next_answer):
            if not pair and next_answer:
                line += "\n" + lines[i]
                i += 1
                pair = split_qa(line)
            if not judgment:
                before = i
                line, i = _answer_continuation(line, pair, lines, i)
                if not line:
                    if report:
                        report(number, "答案似乎未写完，请补全同页的答案或检查末尾标点。")
                    continue
                if i > before:
                    pair = split_qa(line)
            if pair and not judgment and has_extra_answer(pair[0]):
                if report:
                    report(number, "问号后可能已有答案，又出现另一处答标。请对照原页核对题面和答案的对应关系。")
                continue
            if not judgment and nested_qa(pair):
                if report:
                    report(number, "答案里又出现一道疑似问答，请逐题分行填写。如需保留例句，请用引号括起。")
                continue
            if pair and all(CLOZE_START.search(side) for side in pair):
                if report:
                    report(number, "题面和答案都含填空，请将标记放在其中一侧，避免提前显示答案。")
                continue
            if not pair and not CLOZE_START.search(line):
                if report:
                    report(number, warning or _UNPAIRED_QUESTION)
                continue
            entries = [line]
        # 扫描引擎可能把画线后的「. A: 12; 14」单独拆成一行。仅提示，不跨行猜题干。
        elif ANSWER.match(line.lstrip(".．。• \t")) and not CLOZE_START.search(line):
            if report:
                report(number, _ORPHAN_ANSWER)
            continue
        else:
            # 按行合并会用空行隔开同高的宽间隙片段。答标也可能只剩圆点。
            if (report and i >= 5 and not lines[i - 4] and not lines[i - 2]
                    and BLANK_HEADING.fullmatch(lines[i - 5]) and BLANK_JOINER.fullmatch(lines[i - 3])
                    and re.match(r"^[.．。•] *[+−–—-]? *\d[^;；、\n]{0,48}[;；、] *[+−–—-]? *\d", line)):
                report(number, _BROKEN_READINGS)
            if i < len(lines) and _continues_definition(line, lines[i]):
                line += lines[i]
                i += 1
            parts = split_sentences(line)
            if cloze_periods is not None and len(parts) > 1:
                # 只记录确实被分句消耗的句号。答案和提示内的句号不在此列。
                cloze_periods.update((number, part.strip()) for part in parts[:-1] if CLOZE_START.search(part))
            entries = [part.strip() for part in parts if part.strip()]
        if entries and (pair or CLOZE_START.search(entries[-1])):
            entries[-1], i = _take_explanation(entries[-1], lines, i)
        for entry in entries:
            if CLOZE_START.search(entry) and not cloze_numbers(entry):
                if report:
                    report(number, "请检查填空括号、答案和编号（1 至 500），不支持嵌套。")
            elif not pair and not CLOZE_START.search(entry) and ambiguous_statement(entry.strip()):
                if report:
                    report(number, "否定或疑问句不自动转为定义，请写成「问：… 答：…」或标出填空。")
            elif entry.strip():
                yield entry.strip(), original, number
