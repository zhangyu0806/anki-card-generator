"""显式问答标记。只配对同一行或相邻两行，避免把正文当成答案。"""

import re

from .cloze import CLOZE_START


QUESTION = re.compile(r"^(?:问题?|Q(?:uestion)?)\s*[:：]\s*", re.IGNORECASE)
ANSWER = re.compile(r"(?:答案?|A(?:nswer)?)\s*[:：]\s*", re.IGNORECASE)
_DIVIDER = re.compile(r"(?:\s+|(?<=[?？]))" + ANSWER.pattern, re.IGNORECASE)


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
            for sentence in line.split("。"):
                if sentence.strip():
                    yield sentence.strip()
