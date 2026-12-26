"""从页面文本区分完整问答和普通教材段落。"""

import re

from .cloze import CLOZE_START


QUESTION = re.compile(r"^(?:问题?|Q(?:uestion)?)\s*[:：]\s*", re.IGNORECASE)
ANSWER = re.compile(r"(?:答案?|A(?:nswer)?)\s*[:：]\s*", re.IGNORECASE)
_DIVIDER = re.compile(r"(?:\s+|(?<=[?？]))" + ANSWER.pattern, re.IGNORECASE)
# 术语可含空格和技术词常用符号，遇到第一个匹配的谓语即停止。
TERM = r"(\w[\w .+#/-]{0,38}?[\w+#])"
SUBJECT = "^" + TERM + r"[ \t]*"
DEFINITION = re.compile(SUBJECT + r"是(?!否)(.{5,})")


def _continues_definition(line, following):
    """仅拼回较长的中文定义末尾，不跨页、不合并下一道题或独立陈述。"""
    return (
        len(line) >= 24 and "是" in line and not re.search(r"[。！？?!]$", line)
        and following.endswith("。") and "。" not in following[:-1]
        and not re.search(r"是|包括|分为|[：:]", following)
        and not CLOZE_START.search(line + following)
    )


def split_qa(text):
    start = QUESTION.match(text)
    if start:
        divider = _DIVIDER.search(text, start.end())
        if divider:
            question = text[start.end():divider.start()].strip()
            answer = text[divider.end():].strip()
            if question and answer:
                return question, answer
    return None


def page_entries(text):
    """返回已配对的整道题或普通句子，跳过缺少配对的单独标记行。"""
    lines = [line.strip() for line in text.splitlines()]
    i = 0
    while i < len(lines):
        line = lines[i]
        i += 1
        if QUESTION.match(line):
            if not split_qa(line) and i < len(lines) and ANSWER.match(lines[i]):
                line += "\n" + lines[i]
                i += 1
            if split_qa(line) or CLOZE_START.search(line):
                yield line
        elif not ANSWER.match(line) or CLOZE_START.search(line):
            if i < len(lines) and _continues_definition(line, lines[i]):
                line += lines[i]
                i += 1
            for sentence in line.split("。"):
                if sentence.strip():
                    yield sentence.strip()
