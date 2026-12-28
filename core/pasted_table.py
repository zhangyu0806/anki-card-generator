"""识别从表格复制的两列文本或带表头的 CSV，不拆分单元格里的句子。"""

import csv
import re
from contextlib import contextmanager
from io import StringIO, TextIOWrapper
from itertools import chain

from .card_generator import AnkiCard, AnkiCardGenerator
from .choices import EXPLANATION, QUESTION_LABEL, choice_block, tabbed_options
from .cloze import BLANK, CLOZE_START, cloze_back, cloze_numbers, reveal_cloze
from .package_index import cloze_prompt, fingerprint
from .pdf_parser import CHAPTER
from .plain_text import field_text, material_text, normalize_newlines, would_join_digits
from .qa import (ANSWER, QUESTION, blank_sides, has_extra_answer, indexed_columns, is_exercise, numbered_cloze_key,
                 numbered_rows, single_cloze_prompt, split_qa)


HEADERS = {
    ("term", "definition"), ("front", "back"), ("question", "answer"),
    ("题面", "答案"), ("题目", "答案"), ("问题", "答案"), ("正面", "背面"), ("术语", "定义"),
}


class TableLimitError(ValueError):
    """增加本批可用字符数后，可以重新尝试拆分。"""


class TableReadError(ValueError):
    """无法安全分批或读取时，保留原始文件的物理行号。"""

    def __init__(self, line, message=None):
        self.line = line
        super().__init__(message or f"无法读取表格第 {line} 行，请检查单元格的引号。")


def check_digit_separators(text, start=1, *, header=False):
    """避免清理控制字符时把受损的数值拼成另一答案。出错时只报告物理行号。"""
    if would_join_digits(text):
        for i, line in enumerate(StringIO(text, newline=None)):
            if would_join_digits(line):
                n = 1 if header and i == 0 else start + i - int(header)
                raise TableReadError(n, f"第 {n} 行的数字间含有控制字符，请对照原文修正后重试。")


def _empty_row(row):
    return not any(cell.strip() for cell in row)


def _first_line(text, delimiter):
    """找第一个有内容的记录。表格导出时空行也可能带分隔符、引号甚至换行。"""
    lines = StringIO(text, newline=None)
    for raw in lines:
        if not raw.strip():
            continue
        line = raw.rstrip("\n")
        if line.lstrip().startswith(('"', ',')):
            if delimiter is None:
                delimiter = "\t" if "\t" in line or _quoted_tsv(text) else ","
            try:
                reader = csv.reader(chain([raw], lines), delimiter=delimiter, strict=True)
                if _empty_row(next(reader)):
                    continue
            except csv.Error:
                pass  # 由实际读取步骤报告原始行号。
        return line
    return ""


def _quoted_tsv(text):
    """复制的第一格可能有换行，列间的制表符要到引号结束后才出现。"""
    if "\t" not in text:
        return False
    reader = csv.reader(StringIO(text, newline=None), delimiter="\t", strict=True)
    try:
        row = next((r for r in reader if not _empty_row(r)), [])
    except csv.Error:
        return False
    return len(row) > 1


def _unprefixed_pair(front):
    """没有问标时，只信任问号后的答案、独立答行或带括号的答标。"""
    if CLOZE_START.search(front):
        return None  # 原生填空由 _plain_note 处理。
    pair = split_qa("问：" + front)
    if not pair:
        return None
    tail = front[len(pair[0]):].lstrip(" ，,\t")
    if not pair[0].endswith(("？", "?")) and not tail.startswith(("\n", "【", "[")):
        return None
    if re.match(r"\s*A\s*[:：]", tail, re.I) and re.search(r"\n\s*B\s*[:：]", tail, re.I):
        return None  # 题面中的 A:、B: 是并列选项。
    return pair


def _matches_masked_front(front, back):
    """导出的填空背面是展开后的题面。保留其上下文，不能只凭一个遮盖符信任整行。"""
    prefix, *parts = front.split("［…］")
    if not parts or not back.startswith(prefix):
        return False
    end = len(prefix)
    for part in parts:
        pos = back.find(part, end + 1)  # 每处遮盖必须对应非空答案。
        if pos < 0:
            return False
        end = pos + len(part)
    return True


def _plain_note(front, back, *, choice=None):
    marked = CLOZE_START.search(front)
    if not front or (not back and not marked):
        raise ValueError("请填写题面和答案。")
    if marked and CLOZE_START.search(back):
        raise ValueError("题面和答案都含填空，请将标记放在其中一侧。")
    filled = None if choice else blank_sides(front, back)
    if filled:
        question, answer, original = filled
        return AnkiCard(question, answer, "cloze", ["未知章节"], "", original_sides=original,
                        automatic_blanks=True)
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


def _note(front, back, *, was_text=False, literal=False):
    single_cloze_prompt(front)
    # 右列含原生填空时也会成为 Anki 题面的一部分。
    single_cloze_prompt(back)
    current = indexed_columns(front, back)
    note = _read_columns(*current, was_text=was_text, literal=literal)
    if current != (front, back):
        try:
            old = _read_columns(front, back, was_text=was_text, literal=literal)
        except ValueError:
            return note
        if old.card_type == note.card_type and cloze_numbers(old.front) == cloze_numbers(note.front):
            note.original_sides = old.original_sides or old.note_key
    return note


def _read_columns(front, back, *, was_text=False, literal=False):
    """显式的题标、答标按普通问答处理，左列带出的答案不能留在题面上。"""
    prefix = QUESTION.match(front)
    choice = choice_block(front.splitlines())
    blanks = BLANK.search(front) and not CLOZE_START.search(front)
    if blanks and not choice and "\n" in front and not prefix:
        # 导出的选择题已经去掉问标，题干也可能没有问号。下划线仍属于题干。
        choice = choice_block(("问：" + front).splitlines())
    # 左列的选项可能残缺，单看题面像普通问答。连同右列答案核对，不能用预填字母推测答案。
    if ((choice and choice.filled and choice.key is None)
            or (not choice and not blanks and re.search(r"[（(【\[［〔〖]|[?？]\s*[A-HＡ-Ｈ]", front))):
        label = ANSWER.match(back)
        answer = back[label.end():].strip() if label else back
        checked = choice_block([*front.splitlines(), "答案：" + answer])
        if choice:
            if not checked or not checked.sides:
                raise ValueError((checked and checked.issue) or "请核对题干预填的选项与右列答案。")
            note = _plain_note(checked.sides[0], back if literal else answer, choice=choice)
            note.original_sides = front, back
            note.prefilled_sides = front, back
            if prefix or label:
                note.parsed_prefill = (front[prefix.end():].strip() if prefix else front), answer
            return note
        if checked and checked.filled and not checked.sides:
            raise ValueError(checked.issue or "题干有预填字母，请在左列补齐选项。")
    if choice and choice.key is not None and not choice.sides:
        raise ValueError(choice.issue or "左列的选择题答案无效，请核对选项和答标。")
    if blanks and not choice:
        return _plain_note(front, back)
    if choice:
        pair = choice.sides
    elif prefix:
        pair = split_qa(front)
    else:
        pair = _unprefixed_pair(front)
    # 「题干？ A. 白」和「B. 黑」分列时，A. 是选项。旧版题面也用这一对列来匹配标识。
    if not choice and has_extra_answer(pair[0] if pair else front) and not tabbed_options([front, back], ""):
        raise ValueError("左列问号后可能已有答案，请核对答标和两列的对应关系，将答案放在右列。")
    if not prefix and not choice and not pair:
        return _plain_note(front, back)
    if literal and (not pair or pair[1] == "［…］" or (not choice and _matches_masked_front(front, back))):
        return _plain_note(front, back, choice=choice)
    question = front[prefix.end():].strip() if prefix else front
    label = ANSWER.match(back)
    answer = back[label.end():].strip() if label else back
    prior_options = None
    if pair and not CLOZE_START.search(pair[0]):
        question, embedded = pair
        if choice:
            if choice.split_sides:
                stem, value = choice.split_sides
                if answer and answer not in (choice.key, value):
                    value += "\n" + answer
                prior_options = stem, value
            if answer and answer not in (choice.key, embedded):
                embedded += "\n" + answer
            answer = embedded
        elif CLOZE_START.search(embedded):
            question += "\n" + embedded
        elif CLOZE_START.search(answer):
            if reveal_cloze(answer).strip() != embedded:
                raise ValueError("请只在右列保留填空答案，移除左列的答标和答案。")
        elif answer != embedded:
            answer = embedded + "\n" + answer if answer else embedded
    note = _plain_note(question, answer, choice=choice)
    note.prior_option_sides = prior_options
    # 旧版把以 Q: 开头的无表头粘贴内容交给普通文本解析，其余表格原样入库。
    if was_text:
        old = AnkiCardGenerator().generate_from_text(front + "\t" + back, [note.card_type])
        previous = old[0] if len(old) == 1 else None
    elif back or CLOZE_START.search(front):
        previous = _plain_note(front, back, choice=choice)
    else:
        previous = None
    if previous and previous.card_type == note.card_type and (
            previous.note_key != note.note_key or (prefix and numbered_cloze_key(front))):
        note.original_sides = previous.original_sides or previous.note_key
    elif choice and choice.original_sides:
        note.original_sides = choice.original_sides[0], answer
    if choice and choice.original_sides:
        note.prefilled_sides = choice.original_sides[0], answer
    return note


def _aligned_questions(rows, start, notes, issues, *, old_choices=None):
    """只在无表头的制表符文本中，处理相邻的独立问答行。"""
    def report(line, message):
        issues.append({"line": start + line - 1, "message": message})

    generator = AnkiCardGenerator()
    exercises_only = True
    for entry, previous, number in numbered_rows(rows, report, with_previous=True):
        if not is_exercise(entry):
            exercises_only = False
            report(number, "请保留两列，左列为题面，右列为答案。")
            continue
        point = {"text": entry, "previous_text": previous, "section": "未知章节"}
        for note in generator.generate_from_keypoints([point]):
            note.source = ""
            if old_choices and note.card_type == "qa":
                note.original_sides = old_choices.pop(number, None) or note.original_sides
            notes.append(note)
    return exercises_only


def _after_question(front, back, raw):
    """旧版问答开头的文本按物理行解析，原标识可能含制表符、引号或只含首行答案。"""
    label = ANSWER.match(back)
    if label and front.endswith(("?", "？")):
        back = back[label.end():].strip()
    note = _note(front, back)
    if is_exercise(raw) or label:
        old = []
        _aligned_questions([raw], 1, old, [])
        if len(old) == 1 and old[0].card_type == note.card_type:
            if note.card_type != "cloze" or cloze_numbers(old[0].front) == cloze_numbers(note.front):
                note.original_sides = old[0].original_sides or old[0].note_key
    return note


def _exercises_before_header(lines):
    """表头前整段必须是可独立解析的练习题。先整题读取，保留选项之间的制表符。"""
    for i, raw in enumerate(lines):
        if "\t" not in raw:
            continue
        if tuple(field.strip().strip('"').lower() for field in raw.split("\t")) in HEADERS:
            notes, issues = [], []
            if _aligned_questions(lines[:i], 1, notes, issues) and notes and not issues:
                return notes, i + 1
            break
    return [], 0


def _old_choice_sides(row, raw, question_first, was_text):
    """旧版可能把题干和第一个选项作为正面，另一个选项当成答案。"""
    if len(row) != 2 or not choice_block([raw]):
        return None
    front, back = (field_text(value).strip() for value in row)
    try:
        old = _after_question(front, back, raw) if question_first else _note(front, back, was_text=was_text)
    except ValueError:
        return None
    if old.card_type == "qa":
        return old.original_sides or old.note_key


def _columns(line, delimiter):
    return tuple(field.strip().strip('"').lower() for field in line.split(delimiter))


_ALSO_QUESTION = re.compile(QUESTION_LABEL, re.I)


def question_line(text):
    """只按完整的单行问答分批。制卡仍交给正文流程，不能将正文中的逗号当作表格分隔符。"""
    line = text.strip()
    start = QUESTION.match(line)
    if (not start or _ALSO_QUESTION.search(line, start.end()) or "\t" in text
            or len(text.splitlines()) != 1 or CLOZE_START.search(line) or BLANK.search(line)
            or EXPLANATION.search(line)):
        return
    pair = split_qa(line)
    if pair and not ANSWER.search(pair[1]) and not choice_block([line]):
        return pair


def header_delimiter(text):
    """只凭明确的两列表头拆分 TXT，正文中的对齐空白不能决定整份文件的格式。"""
    first = _first_line(material_text(text).lstrip("\ufeff"), None)
    delimiter = "\t" if "\t" in first else ","
    return delimiter if _columns(first, delimiter) in HEADERS else None


@contextmanager
def open_text_input(path, *, encoding="utf-8-sig", newline=None):
    """大段粘贴直接复用请求流，测量和分批都从头读取，无需另存一份上传文件。"""
    if not hasattr(path, "read"):
        with open(path, encoding=encoding, newline=newline) as stream:
            yield stream
        return
    path.seek(0)
    stream = TextIOWrapper(path, encoding=encoding, newline=newline)
    try:
        yield stream
    finally:
        stream.detach()  # 请求流由网页请求统一关闭。


# 限制分批试算期间的额外内存。超过此数仍可正常分批和精确匹配。
_MAX_REVIEW_ROWS = 250_000
_LITERAL_HEADERS = {("term", "definition"), ("术语", "定义")}


def _track_answers(questions, row, literal, group):
    """记录每个问答或填空题面在哪些批次出现，以及答案是否一致。只留摘要和批号。"""
    if len(row) != 2:
        return
    front, back = (field_text(value).strip() for value in row)
    # 普通词表无需重复构造卡片。带题标、选项或填空的单元格必须按最终题面核对。
    if not re.fullmatch(r"[\w -]+", front) or "___" in front or CLOZE_START.search(back):
        try:
            card = _note(front, back, literal=literal)
        except ValueError:
            return  # 无法成题的行仍由对应批次报告。
        if card.card_type == "cloze":
            key = cloze_prompt(card.front)
            if key:
                _track_digests(questions, key, fingerprint(card.note_key), group)
            return
        front, back = card.note_key
    elif not back:
        return
    _track_pair(questions, front, back, group)


def _track_pair(questions, front, back, group):
    _track_digests(questions, fingerprint(front), fingerprint(back), group)


def _track_digests(questions, prompt, answer, group):
    if prompt not in questions:
        questions[prompt] = (answer, [group])
        return
    previous, batches = questions[prompt]
    if batches[-1] != group:
        batches.append(group)
    if previous is not None and answer != previous:
        questions[prompt] = (None, batches)


def _append_table(path, delimiter, limit, progress, groups, questions, records, *, joint):
    """追加完整记录的字节范围。每份材料独立读取表头、行号和偏移，批号和题面核对跨表延续。"""
    # delimiter 为 None 时原文件是逐行问答。两种格式都按物理行累计字节位置。
    end = chars = line_num = 0
    first, first_line = True, 1
    header = group = None
    header_chars = base = 0
    titles = None
    first_text = ""
    literal = False

    def lines(stream):
        nonlocal end, chars, first_text, line_num
        for n, raw in enumerate(iter(lambda: stream.readline(limit + 2), ""), 1):
            if progress and n % 500 == 1:
                progress(stage="table", item=n)
            line_num = n
            end += len(raw.encode("utf-8"))
            if n == 1:
                raw = raw.removeprefix("\ufeff")
            line = normalize_newlines(raw)
            chars += len(line)
            if "\x00" in line:
                raise ValueError(f"第 {n} 行含有无效字符，请检查文件格式。")
            if chars - before > limit:
                if delimiter is None and not joint:
                    raise TableReadError(n, f"第 {n} 行超过 {limit} 个字符，请缩短此行或减少其他材料。")
                raise TableLimitError(f"第 {first_line} 行开始的单条记录超过 {limit} 个字符，请先缩短这一条。")
            check_digit_separators(line, n)
            line = material_text(line)
            if first and not first_text and line.strip():
                first_text = line.rstrip("\n")
            yield line

    try:
        with open_text_input(path, encoding="utf-8", newline="") as stream:
            raw_lines = lines(stream)
            reader = csv.reader(raw_lines, delimiter=delimiter, strict=True) if delimiter else raw_lines
            while True:
                start, before, first_line = end, chars, line_num + 1
                row = next(reader, None)
                if row is None:
                    break
                if delimiter is None:
                    if not row.strip():
                        continue
                    row = question_line(row)
                    if not row:
                        raise TableReadError(line_num, f"第 {line_num} 行不是独立的单行问答，请核对问答标记或手动分批。")
                if _empty_row(row):
                    first_text = ""
                    continue
                if first:
                    first = False
                    columns = _columns(first_text, delimiter) if delimiter and first_line == line_num else ()
                    if columns in HEADERS:
                        literal = columns in _LITERAL_HEADERS
                        header = (start, end)
                        header_chars = chars - before
                        titles = [s.strip() for s in row]
                        continue
                if header and first_line == line_num and [s.strip() for s in row] == titles:
                    continue
                if joint and len(row) != 2:
                    raise ValueError(f"第 {first_line} 行不是两列，请修正后再分批。")
                if chars - before + header_chars > limit:
                    raise TableLimitError(f"第 {first_line} 行开始的记录连同表头超过 {limit} 个字符，请先缩短这一条。")
                if not group or chars - base + header_chars > limit:
                    base = before
                    # 其他材料挤占容量时可能每条都要单独一批，避免生成海量浏览器选项。
                    if len(groups) >= 2000:
                        raise TableLimitError("按记录分批超过 2000 批，请减少其他材料或分开处理。")
                    group = {"start": start, "line": first_line}
                    groups.append(group)
                group.update(end=end, through=line_num, chars=chars - base + header_chars)
                records += 1
                if records <= _MAX_REVIEW_ROWS:
                    if delimiter is None:
                        _track_pair(questions, *row, len(groups) - 1)
                    else:
                        _track_answers(questions, row, literal, len(groups) - 1)
                elif questions is not None:
                    questions = None
    except csv.Error as error:
        raise TableReadError(first_line) from error
    return header, questions, records


def table_batches(path, delimiter, limit, progress=None, *, companions=None):
    """按完整记录划分文件字节范围。只返回位置和核对用的摘要，浏览器按批读取原文件。"""
    groups = []
    header, questions, _ = _append_table(path, delimiter, limit, progress, groups, {}, 0, joint=False)
    plan = {"header": header, "groups": groups}
    _review_batches(plan, questions, companions)
    return plan


def joint_table_batches(tables, limit, progress, file_count, companions):
    """按原文件顺序分批，逐行问答与两列表格可混用。相同题面在不同文件出现时也核对是否有多份答案。"""
    groups, questions, records = [], {}, 0
    for number, path, delimiter in tables:
        if progress:
            progress(stage="table", file=number, files=file_count, item=1)
        start = len(groups)
        try:
            header, questions, records = _append_table(path, delimiter, limit, progress, groups,
                                                       questions, records, joint=True)
        except (UnicodeDecodeError, OSError) as exc:
            raise ValueError(f"第 {number} 份材料无法读取，请检查文件和 UTF-8 编码。") from exc
        except TableLimitError as exc:
            raise TableLimitError(f"第 {number} 份材料{exc}") from exc
        except ValueError as exc:
            raise ValueError(f"第 {number} 份材料{exc}") from exc
        if len(groups) == start:
            raise ValueError(f"第 {number} 份材料没有可分批的记录。")
        for group in groups[start:]:
            group.update(source=number, header=header)
    plan = {"file": tables[0][0], "joint": True, "groups": groups}
    _review_batches(plan, questions, companions)
    return plan


def _review_batches(plan, questions, companions):
    groups = plan["groups"]
    if questions is None:
        for group in groups:
            group["multiple_answers"] = None  # 未查完整。不能把此前没见过的题面当作唯一。
    else:
        for group in groups:
            group["multiple_answers"] = []
            group["shared_prompts"] = []
        for prompt, (answer, batches) in questions.items():
            if len(batches) > 1:
                # 原答案相同的重复题在手工改答后也可能变为同题多答。
                field = "multiple_answers" if answer is None else "shared_prompts"
                for batch in batches:
                    groups[batch][field].append(prompt)
    if questions is not None and groups and companions:
        # 每批都会带上附件。若附件抢先改了另一批中旧题的答案，后来补入原题也无法找回复习记录。
        notes, conflicts, shared = set(), set(), set()
        for card in companions():
            note = fingerprint(card.note_key)
            notes.add(note)
            if card.card_type == "cloze":
                key, answer = cloze_prompt(card.front), note
            else:
                key, answer = fingerprint(card.front), fingerprint(card.back)
            if key in questions:
                (shared if questions[key][0] == answer else conflicts).add(key)
        plan["companion_key"] = fingerprint(sorted(notes))
        if shared:
            plan["companion_shared"] = sorted(shared)
        if conflicts:
            plan["companion_answers"] = sorted(conflicts)


def parse_pasted_table(text, *, delimiter=None, headerless=False):
    """明确指定 CSV / TSV 时允许省略表头，粘贴文本仍需先判断是否为表格。"""
    text = material_text(text).lstrip("\ufeff")
    first = _first_line(text, delimiter)
    detect = delimiter is None
    quoted = detect and first.startswith('"') and "\t" not in first and _quoted_tsv(text)
    notes, issues = [], []
    offset = 0
    question_first = False
    if detect and not quoted and "\t" in text and "\t" not in first:
        physical = list(StringIO(text, newline=None))
        notes, offset = _exercises_before_header(physical)
        # 没有明确表头时仍要求以问标开头，避免将正文、目录和缩进当作表格。
        question_first = bool(offset or QUESTION.match(first.strip()))
    if detect:
        delimiter = "\t" if quoted or question_first or "\t" in first else ","
    # 无表头文件分批后，新一批的第一条也可能恰好是 Front / Back。
    columns = () if headerless else _columns(first, delimiter)
    header = columns in HEADERS
    # 只跳过与实际表头一致的整行。无表头词表中的 Front / Back 仍可以是普通数据。
    table_header = tuple(s.strip().strip('"') for s in physical[offset - 1].split("\t")) if offset else None
    if detect and not (header or quoted or question_first or "\t" in first.strip()):
        return None
    first_pair = not offset
    aligned = detect and not header and delimiter == "\t"
    was_text = aligned and not question_first and bool(QUESTION.match(first.strip()))
    literal = columns in _LITERAL_HEADERS

    rows = physical[offset:] if question_first else StringIO(text, newline=None)
    reader = csv.reader(rows, delimiter=delimiter, strict=True)
    pending = []
    old_choices = {}
    legacy_text = False
    multiline = {}
    try:
        while True:
            line = offset + reader.line_num + 1
            row = next(reader, None)
            if (aligned and not table_header and row and line == offset + reader.line_num
                    and tabbed_options(row, pending[-1] if pending else "")):
                raw = "\t".join(row)
                old_choices[len(pending) + 1] = _old_choice_sides(row, raw, question_first, was_text)
                pending.append(raw)
                continue
            if aligned and row and len(row) == 1 and row[0].strip() and line == offset + reader.line_num:
                pending.append(row[0])
                if was_text and (QUESTION.match(row[0].strip()) or ANSWER.match(row[0].strip())):
                    legacy_text = True
                continue
            if pending:
                after_choices = bool(old_choices)
                exercises_only = _aligned_questions(pending, line - len(pending), notes, issues, old_choices=old_choices)
                if question_first and not offset and not exercises_only:
                    return None
                if after_choices and exercises_only and row and tuple(s.strip().lower() for s in row) in HEADERS:
                    header = True
                    first_pair = False
                pending.clear()
                old_choices.clear()
            if row is None:
                break
            if _empty_row(row):
                continue
            if header:
                table_header = tuple(s.strip() for s in row)
                header = False
                continue
            if table_header and line == offset + reader.line_num and tuple(s.strip() for s in row) == table_header:
                continue
            if question_first:
                raw = physical[line - 1].strip()
                if not table_header and (len(row) != 2 or not row[0].strip() or CHAPTER.match(raw)
                                         or re.fullmatch(r"目\s*录|(?:Table of )?Contents", row[0].strip(), re.I)):
                    return None
                if first_pair:
                    if not notes or issues or not (row[1].strip() or CLOZE_START.search(row[0])):
                        return None
                    first_pair = False
                    if tuple(s.strip().lower() for s in row) in HEADERS:
                        table_header = tuple(s.strip() for s in row)
                        continue
            try:
                if len(row) != 2:
                    raise ValueError("请保留两列，左列为题面，右列为答案。")
                front, back = (field_text(value).strip() for value in row)
                if question_first:
                    note = _after_question(front, back, raw)
                else:
                    note = _note(front, back, was_text=was_text, literal=literal)
                if was_text and note.card_type == "qa" and "\n" in row[1] and QUESTION.match(row[0]):
                    multiline[line] = note
                notes.append(note)
            except ValueError as error:
                issues.append({"line": line, "message": str(error)})
    except csv.Error as error:
        raise TableReadError(line) from error
    if legacy_text and multiline:
        # 旧版遇到独立问答行就把整批退回正文，带引号的答案只导入了第一行。
        for line, raw in enumerate(StringIO(text, newline=None), 1):
            if line in multiline:
                old = split_qa(raw.strip())
                if old and old[0] == multiline[line].front:
                    multiline[line].original_sides = old
    return notes, issues
