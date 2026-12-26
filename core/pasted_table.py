"""识别从表格复制的两列文本或带表头的 CSV，不拆分单元格里的句子。"""

import csv
from io import StringIO

from .card_generator import AnkiCard
from .cloze import CLOZE_START, cloze_back, cloze_numbers, reveal_cloze
from .qa import QUESTION, blank_sides, split_qa


HEADERS = {
    ("term", "definition"), ("front", "back"), ("question", "answer"),
    ("题面", "答案"), ("题目", "答案"), ("问题", "答案"), ("正面", "背面"), ("术语", "定义"),
}


class TableReadError(ValueError):
    """引号不完整时无法安全确定下一行的起点。"""


def _note(front, back):
    marked = CLOZE_START.search(front)
    if not front or (not back and not marked):
        raise ValueError("请填写题面和答案。")
    if marked and CLOZE_START.search(back):
        raise ValueError("题面和答案都含填空，请将标记放在其中一侧。")
    filled = blank_sides(front, back)
    if filled:
        question, answer, original = filled
        return AnkiCard(question, answer, "cloze", ["未知章节"], "", original_sides=original)
    kind = "qa"
    original = None
    if marked or CLOZE_START.search(back):
        kind = "cloze"
        if not marked:
            front, back = front + "\n" + back, ""
        if not cloze_numbers(front):
            raise ValueError("请检查填空括号、答案和编号（1 至 500），不支持嵌套。")
        back = cloze_back(front, back) if back else reveal_cloze(front)
        pair = split_qa(front)
        if pair and CLOZE_START.search(pair[0]):
            if CLOZE_START.search(pair[1]):
                raise ValueError("题面和答案都含填空，请将标记放在其中一侧。")
            original = front, back
            extra = "" if back == reveal_cloze(front) else back
            front, answer = pair
            back = cloze_back(front, answer)
            if extra and extra != back:
                back = extra if back == reveal_cloze(front) else back + "\n" + extra
    return AnkiCard(front, back, kind, ["未知章节"], "", original_sides=original)


def parse_pasted_table(text, *, delimiter=None):
    """明确指定 CSV / TSV 时允许省略表头，粘贴文本仍需先判断是否为表格。"""
    text = text.lstrip("\ufeff")
    first = next((line for line in text.splitlines() if line.strip()), "")
    detect = delimiter is None
    if detect:
        delimiter = "\t" if "\t" in first else ","
    header = tuple(field.strip().strip('"').lower() for field in first.split(delimiter)) in HEADERS
    if detect and not header and (delimiter == "," or "\t" not in first.strip() or QUESTION.match(first.strip())):
        return None

    reader = csv.reader(StringIO(text, newline=None), delimiter=delimiter, strict=True)
    notes, issues = [], []
    try:
        while True:
            line = reader.line_num + 1
            row = next(reader, None)
            if row is None:
                break
            if not row or (len(row) == 1 and not row[0].strip()):
                continue
            if header:
                header = False
                continue
            try:
                if len(row) != 2:
                    raise ValueError("请保留两列，左列为题面，右列为答案。")
                notes.append(_note(*(value.strip() for value in row)))
            except ValueError as error:
                issues.append({"line": line, "message": str(error)})
    except csv.Error as error:
        raise TableReadError(f"无法读取表格第 {line} 行，请检查单元格的引号。") from error
    return notes, issues
