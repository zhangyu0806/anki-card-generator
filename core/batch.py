"""按输入顺序合并 PDF、文本和两列表格，共用去重规则与笔记上限。"""

import re
from collections import Counter
from io import BytesIO, StringIO
from pathlib import Path
from time import sleep, time

from pdfplumber.utils.exceptions import PdfminerException

from .anki_exporter import CLOZE_MODEL_ID, MODEL_ID, REVERSE_MODEL_ID, assign_note_ids
from .card_generator import AnkiCardGenerator
from .choices import CHOICE_KEY_ISSUE, QUESTION
from .cloze import (CLOZE_START, cloze_answer_variants, cloze_back, cloze_numbers, cloze_reading_front,
                    moved_cloze_answers, outside_cloze, previous_blank_fronts,
                    reordered_cloze_fronts, reveal_cloze, single_blank_change)
from .original_notes import read_originals
from .package_index import (SCOPES, NoteIndex, PackageIndex, assignment_fronts, cloze_assignment, cloze_prompt, cloze_subsets,
                            compare_cloze_pairs, compare_legacy_readings, fingerprint, incompatible_repeats,
                            index_entry, pdf_name_key, unverified_layout_hint)
from .page_checks import (SCAN_FRAGMENTS, broken_answer_fragments, cloze_meter_units, decimal_variants,
                          meter_unit, model_answer_lines, ocr_language_warning, possible_columns, power_variants,
                          reading_positions, reading_variants, revision_variants,
                          scan_cloze_hint, scan_fragment, symbol_checks, temperature_variants, tolerance_count,
                          unit_variants)
from .pasted_table import (TableLimitError, TableReadError, check_digit_separators, header_delimiter, joint_table_batches,
                           open_text_input, parse_pasted_table, question_line, table_batches)
from .pdf_parser import (PDFParser, PageExtractionError, PageRangeError, PageTextLimitError, PageTextRangeError,
                         joint_page_text_batches, page_numbers, page_text_batches, page_text_sizes)
from .plain_text import transcript_text, would_join_digits
from .qa import (BLANK_KEY_ISSUE, INDEXED_QUESTION, INLINE_INDEXED_QUESTION, UNIT_SPACE_HINT,
                 UNIT_SPACE_ISSUE, WORD_GLOSS_ISSUE, group_split_scores, indexed_pair, inline_questions,
                 page_entries, repairable_blank_key, repairable_unit_spaces, repairable_word_marks,
                 split_blank_rows, split_measurement_rows, split_qa)


DELIMITERS = {".csv": ",", ".tsv": "\t"}
TEXT_SUFFIXES = {".txt", *DELIMITERS}
INPUT_SUFFIXES = {".pdf", *TEXT_SUFFIXES}
TYPE_NAMES = {"qa": "问答卡", "cloze": "填空卡", "concept": "概念卡"}


class BatchReadError(ValueError):
    """读取某份文件失败，不能将不完整的批次当作成功。"""

    def __init__(self, message, *, paste_table_line=None, page_retry=None, pdf_issues=None, page_batches=None,
                 table_plan=None):
        super().__init__(message)
        self.paste_table_line = paste_table_line
        self.page_retry = page_retry
        self.pdf_issues = pdf_issues
        self.page_batches = page_batches
        self.table_plan = table_plan


def check_original_files(names):
    suffixes = {Path(name).suffix.lower() for name in names}
    if suffixes != {".json"} and not (len(names) == 1 and suffixes <= TEXT_SUFFIXES):
        raise BatchReadError("补充原稿请选择一份 TXT、CSV、TSV，或一份或多份本工具的核对稿 JSON。")


class PDFReadError(BatchReadError):
    """当前或旧版 PDF 解析失败。"""


class _TextLimitError(BatchReadError):
    """可在核对其他材料实际占用后尝试拆分表格。"""


def _read_text(path, name, max_chars, *, measure=False):
    try:
        with open_text_input(path) as stream:
            content = stream.read(max_chars + 1 if max_chars is not None else -1)
    except (UnicodeDecodeError, OSError) as exc:
        raise BatchReadError(f"无法读取「{name}」，请确认文件可访问并另存为 UTF-8 文本。") from exc
    if "\x00" in content:
        raise BatchReadError(f"「{name}」不是有效的 UTF-8 文本，请检查文件格式。")
    if not measure and max_chars is not None and len(content) > max_chars:
        raise _TextLimitError(f"「{name}」超出文本容量。选中页补录、文本文件与粘贴内容合计最多 10 万个字符，请分批生成。")
    return content


def _suggest_table(sources, parts, ranges, supplied, budget, progress, error, paste_index, companions):
    """仅超限且无法拆 PDF 时尝试拆表。按材料位置区分同名文件。"""
    if parts:
        raise BatchReadError(f"{error}请先切回原表或原文，再检查材料并重新分批。")
    if budget <= 0:
        return
    for i, pages in supplied.items():
        if progress:
            progress(stage="reading", file=i + 1, files=len(sources), page=0, through=0)
        try:
            _, sizes = page_text_sizes(sources[i][0], ranges.get(i), pages)
        except (PageRangeError, PdfminerException, OSError):
            return
        if None in sizes.values():
            return
        budget -= sum(sizes.values())
        if budget <= 0:
            return

    # 只计到上限多一个字符即可判定能否保留该附件，不将大文件全文读入内存。
    lengths, tables, short_questions = {}, {}, set()
    for i, (path, name) in enumerate(sources):
        suffix = Path(name).suffix.lower()
        if path and suffix in TEXT_SUFFIXES:
            if progress:
                progress(stage="reading", file=i + 1, files=len(sources), page=0, through=0)
            sample = _read_text(path, name, budget, measure=True)
            lengths[i] = len(sample)
            if len(sample) > budget:
                sample = sample.rpartition("\n")[0]  # 截断的半行不能当表头。
            if i == paste_index and suffix == ".txt":
                # 粘贴区明确请求了逐行问答。第一行不完整时也要指出原文位置。
                tables[i] = None
            elif delimiter := DELIMITERS.get(suffix) or header_delimiter(sample):
                tables[i] = delimiter
            else:
                rows = (s for s in StringIO(sample) if s.strip())
                if question_line(next(rows, "")):
                    if lengths[i] > budget:
                        tables[i] = None
                    elif all(map(question_line, rows)):
                        short_questions.add(i)
    if not tables and len(short_questions) < 2:
        return
    total = sum(lengths.values())
    issue = ""
    for i in sorted(tables, key=lengths.get, reverse=True):
        available = budget - (total - lengths[i])
        if available <= 0:
            break
        path, name = sources[i]
        if i == paste_index and tables[i] is None:
            name = "粘贴文本"
        if progress:
            progress(stage="table", file=i + 1, files=len(sources), item=1)
        try:
            compare = (lambda i=i: companions({i})) if len(sources) > 1 else None
            plan = table_batches(path, tables[i], available, progress, companions=compare)
        except (UnicodeDecodeError, OSError) as exc:
            raise BatchReadError(f"无法读取「{name}」，请确认文件可访问并另存为 UTF-8 文本。") from exc
        except TableReadError as exc:
            if i != paste_index and tables[i] is None and (short_questions or len(tables) > 1):
                break  # 其他问答占用空间时，按文件重新核对行长和完整性。
            raise BatchReadError(f"「{name}」{exc}", paste_table_line=exc.line if i == paste_index else None) from exc
        except BatchReadError:
            raise
        except ValueError as exc:
            issue = issue or f"「{name}」{exc}"
            continue
        if plan["groups"]:
            kind = "完整记录"
            if tables[i] is None:
                plan["questions"] = True
                kind = "完整问答行"
            message = ("选中页补录、文本文件与粘贴内容合计最多 10 万个字符。"
                       f"第 {i + 1} 份「{name}」可按{kind}分批，每批最多 {available} 个字符。")
            if len(sources) > 1:
                message += "其他材料会保留在每批中。"
            raise BatchReadError(message, table_plan=dict(plan, file=i + 1))
    # 先保留问答附件。只有空间仍不够，才将能逐行拆分的小文件也纳入分批。
    primary = [i for i in tables if i != paste_index]
    options = [primary]
    if short_questions:
        tables.update(dict.fromkeys(short_questions))
        options.append(sorted([*primary, *short_questions]))
    for files in options:
        available = budget - total + sum(lengths[i] for i in files)
        if available <= 0 or len(files) < 2:
            continue
        if (all(tables[i] is not None and lengths[i] <= available for i in files)
                and any(total - lengths[i] < budget for i in files)):
            continue  # 普通小表沿用原有的单表分批约束。
        sequence = [(i + 1, sources[i][0], tables[i]) for i in files]
        compare = (lambda files=files: companions(set(files))) if len(files) < len(sources) else None
        try:
            plan = joint_table_batches(sequence, available, progress, len(sources), compare)
        except BatchReadError:
            raise
        except ValueError as exc:
            if isinstance(exc, TableLimitError) and files is primary and short_questions:
                continue
            raise BatchReadError(f"{exc}请检查其他材料或分开处理。") from exc
        message = "多份材料合计超出文本容量。可按文件顺序分批，每批只取一份文件的选中记录。"
        if compare:
            message += "其他材料和粘贴内容会保留在每批中。"
        raise BatchReadError(message, table_plan=plan)
    if issue and len(sources) == 1:
        raise BatchReadError(issue)
    raise BatchReadError(f"{error}无法只拆一份表格，请减少其他材料或单独添加表格后重试。")


def _page_issues(summary):
    groups = {**summary.get("pages_without_text", {}), "sparse": summary.get("sparse_image_pages", []),
              "unmatched": summary.get("unmatched_pages", []),
              "damaged": summary.get("damaged_text_pages", []), "unselected": summary.get("ignored_page_texts", [])}
    return {kind: pages for kind, pages in groups.items() if pages}


def _review_pages(row):
    return {key: row[key] for key in ("page_issues", "mixed_pages") if key in row}


def pdf_issue_locations(stats, *, previous=False):
    """没有生成任何笔记时也可定位原文件的缺字页，不传递原文。"""
    return [dict(index=i, previous=previous, **_review_pages(row))
            for i, row in enumerate(stats["files"]) if row.get("page_issues")]


def _page_warnings(summary, *, full=False):
    descriptions = {
        "images": "有图片但未提取到文字。如为扫描件，请先做文字识别（OCR）。",
        "other": "未提取到文字，请检查原页或改用可复制文字的 PDF。",
        "blank": "未检测到页面内容，可能是空白页。",
        "sparse": "大图覆盖至少半页，文字较少或仅在页眉页脚、图外。请核对图中是否有题，保留原文后再补录或识别（OCR）。",
        "damaged": "文字层含无法识别的字符。请对照原页检查题目和答案，必要时识别或补录整页。",
        "unselected": "不在选页范围内，本次未使用这些页的补录文字。",
        "unmatched": "有文字，但未匹配所选题型。若为目录或说明页可忽略，否则请核对题型、格式或补录内容。",
    }
    for kind, pages in _page_issues(summary).items():
        positions = "、".join(map(str, pages if full else pages[:5]))
        suffix = f"等 {len(pages)} 页" if not full and len(pages) > 5 else ""
        yield f"第 {positions} 页{suffix}，{descriptions[kind]}"
    symbols = summary.get("symbol_checks", {})
    for i, (page, checks) in enumerate(symbols.items()):
        if not full and i >= 5:
            yield f"另有 {len(symbols) - i} 页补录需核对字符，请查看完整问题清单。"
            break
        for reason, lines in checks.items():
            positions = "、".join(map(str, lines if full else lines[:5]))
            suffix = f"等 {len(lines)} 行" if not full and len(lines) > 5 else ""
            yield f"第 {page} 页补录第 {positions} 行{suffix}需核对字符。{reason}"


def _empty_reason(summary, is_pdf, table, content, available):
    if available:
        names = "、".join(name for kind, name in TYPE_NAMES.items() if kind in available)
        return f"未匹配所选题型，请勾选{names}。"
    if is_pdf:
        if not summary["total_pages"]:
            return "PDF 没有页面，请检查文件。"
        if sum(map(len, summary["pages_without_text"].values())) == summary["selected_pages"]:
            return ""  # 页码和具体原因已单独列出。
    elif not content.strip():
        return "文件内容为空，请补充文本。"
    if table:
        return "表格没有有效数据行，请在表头下填写题面和答案。"
    return "未识别到可制卡内容，请使用「问：… 答：…」格式或标出填空。"


def _issue_lines(issues, is_pdf):
    # 报告只使用位置和校验信息，不包含原文、答案或本地路径。
    for issue in issues:
        page = f"第 {issue['page']} 页" if is_pdf else ""
        yield f"{page}第 {issue['line']} 行，{issue['message']}"


def _reassigned_cloze(card, index, guid, old):
    """True 表示已确认换号，None 表示仍要对照原稿，单编号不会发生跨号修订。"""
    if old is not None:
        return moved_cloze_answers(old.front, card.front)
    numbers = cloze_numbers(card.front)
    if len(numbers) < 2:
        return False
    status = None
    if isinstance(index, PackageIndex) and (prior := index.cloze_assignments.get(guid)):
        # 只用于否决已经唯一匹配的修订，不能靠答案集合推断两题相同。
        # 旧版摘要保留答案里的排版字符，必要时再按原写法核对一次。
        checked = set()
        readings = cloze_reading_front(card.front)
        subsets = index.cloze_subsets.get(guid, {})
        checks = index.cloze_checks(guid)
        # 同一题会试几种旧排版。只在本次核对中复用未随排版变化的两空摘要。
        pair_keys = {}
        for front, literal in assignment_fronts(card.front, readings, guid, checks, len(subsets), prior[0]):
            current = cloze_assignment(front, guid, literal=literal)
            if not current or tuple(current) in checked:
                continue
            if prior[0] == current[0]:
                return prior[1] != current[1]
            checked.add(tuple(current))
            # 一处重复空改成新答案时，旧版整组也可能与新版略去该答案的分组相同。
            if current[0] in checks:
                if checks[current[0]] != current[1]:
                    return True
                status = False
            for group, labels in cloze_subsets(front, guid, literal=literal).items():
                known = checks.get(group)
                if known and labels != known:
                    return True
            result = compare_cloze_pairs(front, guid, checks, literal=literal)
            if result or (result is None and incompatible_repeats(
                    front, guid, checks, len(subsets), literal=literal, pair_keys=pair_keys)):
                return True
            if result is False:
                status = False
                # 原题布局完全一致且每号只出现一次。至少核实了除一空以外的编号，不可能再交换两空。
                if (readings == card.front and len(numbers) == card.front.count("{{c")
                        and index.cloze_prompts.get(guid) and index.cloze_prompts[guid] == cloze_prompt(card.front)):
                    break
        if readings != card.front:
            # 旧包按原写法记录。先核对整组，再核对独立的两空，不枚举整题的写法组合。
            for style in ("", " ", "printed"):
                old = cloze_reading_front(card.front, legacy=style)
                if old != card.front and (pair := cloze_assignment(old, guid)) and prior[0] == pair[0]:
                    return prior[1] != pair[1]
        if readings != card.front or status is None:
            # 长题已从新版记录核实编号时，无需再逐对尝试旧写法。
            neighbors = index.cloze_pairs.get(guid) if status is None else None
            result = compare_legacy_readings(card.front, guid, checks, neighbors=neighbors, printed=status is None)
            if result is not None:
                if result:
                    return True
                status = False
        if status is False and unverified_layout_hint(card.front, guid, checks):
            status = None
        # 重复答案可能同时改变了占用的编号数，仍可按旧版方式核对整句。
    if len(card.front) + len(card.back) > 1024:
        return status
    repeat = reveal_cloze(card.front) == card.back
    for front in reordered_cloze_fronts(card.front):
        back = reveal_cloze(front) if repeat else card.back
        if index.find_note("cloze", (front, back)) == guid and moved_cloze_answers(front, card.front):
            return True
    return status


_READING_CHECKS = {
    "reading": reading_variants,
    "power": power_variants,
    "temperature": temperature_variants,
    "decimal": decimal_variants,
    "unit": unit_variants,
}
_READING_LABELS = {
    "reading": "正负号、指数或单位前缀", "power": "上标和指数", "temperature": "温度符号",
    "decimal": "小数点", "unit": "读数和单位",
}


def _revised_reading(card, index, guid, variants):
    """仅对已确认的修订提示符号变化，不能用读数相似性分配旧标识。"""
    if len(card.front) + len(card.back) > 1024:
        return False
    if card.card_type != "cloze":
        unit = meter_unit(card.front) if variants is reading_variants else None
        return any(index.find_note(card.card_type, (card.front, value)) == guid
                   for value in revision_variants(card.back, variants, expected_unit=unit))
    repeat = reveal_cloze(card.front) == card.back
    units = cloze_meter_units(card.front) if variants is reading_variants else {}

    def alternatives(value):
        return revision_variants(value, variants, expected_unit=units.get(value))

    for front in cloze_answer_variants(card.front, alternatives, shared_style=True):
        if index.find_note("cloze", (front, reveal_cloze(front) if repeat else card.back)) == guid:
            return True
    return False


def _pdf_names(documents):
    return {i: pdf_name_key(name) for i, (_, name) in enumerate(documents)
            if Path(name).suffix.lower() == ".pdf"}


class AnswerUpdates:
    """本次自选的答案修订。歧义判断在去重后、限量和手工排除前完成。"""

    def __init__(self, *, qa=True, cloze=False, documents=()):
        self.qa = qa
        self.cloze = cloze
        self.started = int(time())
        self.questions = {}  # 包括排除项和超限题。按最初序号替换编辑后的题面。
        self.period_prompts = {}  # 仅按句提取的原题可另核对句末标点，显式手改不补标点。
        self.current = Counter()
        self.revised = {}  # 当前笔记序号 -> 对照材料中的匹配笔记
        self.verified_originals = {}  # 仅供修订和人工对照，不补写旧包的来源、页码或标识。
        self.ambiguous = set()
        self.reassigned_clozes = set()
        self.unverified_clozes = set()
        self.cloze_layout_hints = {}
        self.unlocated_revisions = set()  # 已选齐本次 PDF，仍无法从旧包确认上次导入的是哪一页。
        self.from_pdf_revisions = {}  # 用文字、表格或另一页修订旧 PDF，需逐条确认旧页。
        self.manual_source_revisions = {}  # 手改沿用已匹配的旧卡，但不能确认来自同一本 PDF。
        self.review_revisions = set()
        self.revision_groups = {kind: set() for kind in _READING_CHECKS}
        self.revision_groups["tolerance"] = set()
        self.revision_groups["model"] = set()
        self.tolerance_positions = {}  # 能核实完整旧稿时，记录首个缺少容差的位置。
        self.reading_hints = {}  # 只写编号、出现次序及需核对的符号，不携带答案。
        self.multiple_answers = set()  # 整表分批时发现的同题多答。编辑、限量后仍须保护。
        self.table_batch = False
        self.shared_prompts = set()  # 其他批次也有相同题答。旧版分批信息缺少这项时保守核对。
        self.before_edits = {}
        self.unverified_edits = set()
        self.pdf_names = _pdf_names(documents)  # 手改核对可在生成材料之后单独启用。
        self.other_pdfs = set()
        self.incomplete_pdfs = set()  # 有未选、未读到题目或仍有漏题风险的页。
        self.unknown_pdfs = set()  # 旧版缺文件名或页码，无法排除其他来源的同题。
        self.selected_pages = {}  # 分别记录各份 PDF 的本次选页。
        self.checked_pages = {}  # 每份 PDF 有题型匹配且无漏题迹象的页，选中扫描页不等于已读到题目。
        self.unverified_pages = {}  # 收录前序号 -> 跨页改答时未能核实的旧页码。
        self.omitted_pages = set()  # 旧题在另一个选页批次，不能只凭题面改答。

    def verify_originals(self, index, documents, *, progress=None):
        """补充原稿可只含部分题。只有完整命中旧包的题答能作为人工对照和换号依据。"""
        if not isinstance(index, PackageIndex) or not (self.qa or self.cloze):
            raise BatchReadError("补充原稿需要一份完整 APKG 或累计 .ankiref 对照，并开启对应的答案修订。")
        check_original_files([name for _, name in documents])
        kinds = [kind for kind, enabled in (("qa", self.qa), ("cloze", self.cloze)) if enabled]
        try:
            if Path(documents[0][1]).suffix.lower() == ".json":
                notes = read_originals(documents, kinds)
            else:
                notes, _ = generate_batch(documents, kinds, max_text_chars=100_000, progress=progress)
                # 补录的文本和表格与制卡材料采用相同的旧编号、原句核对。JSON 核对稿已是成品。
                if self.cloze:
                    _restore_known_clozes(notes, index, progress)
            # 旧稿可跨批次重复，或含有更早版本。以同一份对照的完整题答为准，不按文件次序覆盖。
            self.verified_originals = {guid: note for note in notes if (guid := index.exact(note))}
        except ValueError as exc:
            raise BatchReadError(f"补充原稿读取失败。{exc}") from exc
        if not self.verified_originals:
            raise BatchReadError("补充原稿没有与旧对照完全一致的题答。请核对启用的题型、上次导入的答案、"
                                 "填空编号和补充说明，或移除补充原稿。")
        index.review_cloze_layouts(self.verified_originals.values())

    def prepare(self, cards, indices):
        # 同题的概念卡也可能完整匹配旧问答，不能让另一条问答同时占用该标识。
        for i, card in zip(indices, cards):
            if card.card_type == "cloze":
                if self.cloze:
                    self.questions[i] = cloze_prompt(card.front)
                    self.period_prompts.pop(i, None)
                    if card.cloze_sentence and card.front == card.cloze_sentence[:-1] and not card.original_sides:
                        if alternative := cloze_prompt(card.cloze_sentence):
                            self.period_prompts[i] = alternative
            elif self.qa:
                self.questions[i] = fingerprint(card.front)
            if self.table_batch and i in self.questions:
                self.before_edits.setdefault(i, (self.questions[i], card.note_key))
        self.current = Counter(self.questions.values())
        self.current.update(self.period_prompts.values())
        self.revised.clear()
        self.ambiguous.clear()
        self.reassigned_clozes.clear()
        self.unverified_clozes.clear()
        self.cloze_layout_hints.clear()
        self.unlocated_revisions.clear()
        self.from_pdf_revisions.clear()
        self.manual_source_revisions.clear()
        self.unverified_edits.clear()
        self.unverified_pages.clear()
        self.omitted_pages.clear()
        self.other_pdfs.clear()
        self.unknown_pdfs.clear()
        counts = Counter(self.pdf_names.values())
        self.pdf_by_name = {name: i for i, name in self.pdf_names.items() if counts[name] == 1}
        self.review_revisions.clear()
        self.tolerance_positions.clear()
        self.reading_hints.clear()
        for group in self.revision_groups.values():
            group.clear()

    @property
    def answer_conflicts(self):
        """未合并中仅保留同题异答，页码、文件和分批缺证据的情况各自统计。"""
        return self.ambiguous.difference(self.unverified_edits, self.unverified_pages, self.omitted_pages,
                                         self.other_pdfs, self.unknown_pdfs)

    def cloze_conflict(self, indices):
        # 最终入选后再拦截，保留在编辑器中核对、排除及单独导出其他题的机会。
        if conflicts := self.reassigned_clozes.intersection(indices):
            i = min(conflicts)
            if hint := self.cloze_layout_hints.get(i):
                return i, (f"第 {i + 1} 条笔记的填空编号与旧对照冲突，复习记录可能对应到其他答案。{hint}"
                           "请对照上次导入的原文逐空确认是否换了编号，或先排除这条笔记。")
            return i, (f"第 {i + 1} 条笔记的填空答案与旧版相比换了编号，复习记录可能对应到其他答案。"
                       "请核对原编号或先排除这条笔记。网页中可将题面和补充说明完整改回旧版并应用。")

    def can_revise_page(self, i, card, index, guid):
        """同批的文本和表格也不能越过 PDF 的选页、漏页和文件名检查。"""
        if not isinstance(index, PackageIndex):
            # 两边各一份原稿时允许改名和移页。混合多本时不按上传顺序或同一页码推断来自同一本。
            if card.partial_page and (len(index.raw_pdfs) > 1 or len(self.pdf_names) > 1):
                original = index.originals.get(guid)
                if original and original.partial_page:
                    name = index.raw_pdfs.get(original.source_index)
                    if not name or self.pdf_by_name.get(name) != card.source_index:
                        self.other_pdfs.add(i)
                        return False
            return True
        old_name = index.pdf_sources.get(guid)
        old_page = index.partial_pages.get(guid)
        source = card.source_index if card.partial_page else None
        if old_page and not card.partial_page and self.pdf_names:
            # 文本来源的序号不指向 PDF。仅在能唯一定位时按本次 PDF 核对旧页。
            if old_name:
                source = self.pdf_by_name.get(old_name)
            elif len(self.pdf_names) == 1:
                source = next(iter(self.pdf_names))
        if old_name and (card.partial_page or self.pdf_names):
            if source is None or self.pdf_by_name.get(old_name) != source:
                self.other_pdfs.add(i)
                return False
        if old_page and source is not None and old_page != card.partial_page:
            if source in self.selected_pages and old_page not in self.selected_pages[source]:
                self.omitted_pages.add(i)
                return False
            if old_page not in self.checked_pages.get(source, ()):
                self.unverified_pages[i] = old_page
                return False
        incomplete = source in self.incomplete_pdfs if card.partial_page else bool(self.incomplete_pdfs)
        if ((not old_name and len(self.pdf_names) > 1 and (old_page or card.partial_page))
                or (not old_page and incomplete)):
            self.unknown_pdfs.add(i)
            return False
        return True

    def match_answer(self, i, card, index, claimed=()):
        if card.card_type == "cloze" and self.cloze:
            if index.cloze_count != len(index.cloze_prompts):
                raise BatchReadError("旧版对照缺少填空题干摘要，无法核对是否同题多答。请先用原来导入的材料和"
                                     "旧版对照重新导出，确认完整匹配后再用新对照。也可关闭填空修订。")
            # 自动生成的新分组可能碰巧与另一种旧答案同号，不能据此把那张旧卡改掉。
            if card.blank_conflict or card.prior_blank_front:
                return None
            prompts = index.by_cloze
        elif card.card_type == "qa" and self.qa:
            prompts = index.by_question
        else:
            return None
        key = self.questions[i]
        period = self.period_prompts.get(i)
        if period and period in prompts:
            # 两种题面都在旧库，或同题另有答案时不能按句号选一条。限量和排除前的题也要计入。
            if key in prompts or self.current[key] != 1 or key in self.multiple_answers:
                self.ambiguous.add(i)
                return None
            key = period
        if key not in prompts:
            return None
        guid = prompts[key]
        if not guid or key in self.multiple_answers or self.current[key] != 1 or guid in claimed:
            self.ambiguous.add(i)
            return None
        if not self.can_revise_page(i, card, index, guid):
            self.ambiguous.add(i)
            return None
        if self.table_batch:
            # 只收到了本批，改名后的题面没有经过全表核对。重复题改答后也不能再按旧答案推断。
            prompt, sides = self.before_edits[i]
            repeated = self.shared_prompts is None or key in self.shared_prompts
            if guid in index.batch_edits or prompt != key or (repeated and card.note_key != sides):
                self.ambiguous.add(i)
                self.unverified_edits.add(i)
                return None
        if key == period:
            # 仍然需要核对来源和编号。先还原已核实的完整题面，旧版整句对照才能发现换位。
            card.front, card.back = _cloze_sentence_sides(card)
        original = index.originals.get(guid) or self.verified_originals.get(guid)
        if card.card_type == "cloze":
            reassigned = _reassigned_cloze(card, index, guid, original)
            # 只补了碰巧同号的另一道题，仍不能证明本题应覆盖它。明确的换号继续交给原校验拦截。
            if not reassigned and card.automatic_blanks and index.unchecked_other_groups(card.front):
                if original is not None:
                    uncertain = original.front != card.front and not single_blank_change(original.front, card.front)
                else:
                    uncertain = reassigned is None or len(cloze_numbers(card.front)) == 1
                if uncertain:
                    card.blank_conflict = card.blank_evidence_missing = True
                    return None
            if reassigned:
                self.reassigned_clozes.add(i)
            elif reassigned is None:
                self.unverified_clozes.add(i)
            if reassigned is not False and isinstance(index, PackageIndex):
                if hint := unverified_layout_hint(card.front, guid, index.cloze_checks(guid)):
                    self.cloze_layout_hints[i] = hint
        self.revised[i] = original
        self.review_pdf_revision(i, card, index, guid)
        self.review_transcription(i, card, index, guid)
        return guid

    def review_pdf_revision(self, i, card, index, guid, *, manual=False):
        # 读全旧题所在页只能排除漏选，不能保证另一页的同题同义。以成品实际沿用的标识为准。
        original = index.originals.get(guid)
        old_page = original.partial_page if original else index.partial_pages.get(guid)
        if isinstance(index, PackageIndex) and card.partial_page and not old_page:
            self.unlocated_revisions.add(i)
        if manual and old_page and card.partial_page:
            name = index.pdf_sources.get(guid)
            multiple = len(index.raw_pdfs) > 1 or len(self.pdf_names) > 1
            if name or multiple:
                if original:
                    name = index.raw_pdfs.get(original.source_index)
                if not name or self.pdf_by_name.get(name) != card.source_index:
                    self.manual_source_revisions[i] = old_page
                    return
        if old_page and old_page != card.partial_page:
            self.from_pdf_revisions[i] = old_page

    def review_transcription(self, i, card, index, guid, *, manual=False):
        # 整页警告也可能来自其他题。仅对实际沿用旧标识的成品复查，读数不能用来推断匹配。
        if not card.has_transcript:
            return
        if card.card_type == "qa" and index.model_code_difference(card, guid):
            self.revision_groups["model"].add(i)
            self.reading_hints[i] = "型号中的字母 I、l、O 与数字 1、0"
            self.review_revisions.add(i)
            return
        old_count = index.previous_tolerances(guid)
        # 早期包没有容差计数。只看实际沿用的旧卡及其完整命中的旧稿，手选同题旧答也适用。
        original = index.originals.get(guid) or self.verified_originals.get(guid)
        if not old_count and original:
            old_count = tolerance_count(original)
        if card.card_type == "cloze" and (not manual or (original and original.front != card.front)):
            if hint := scan_cloze_hint(card.front):
                self.reading_hints[i] = hint
                self.review_revisions.add(i)
        positions = reading_positions(original, card, _READING_CHECKS)
        if positions:
            for kind in positions:
                self.revision_groups[kind].add(i)
            if position := positions.pop("tolerance", None):
                self.tolerance_positions[i] = position
            if positions:
                hints = [f"{place}（{_READING_LABELS[kind]}）" for kind, place in positions.items()]
                if i in self.reading_hints:
                    hints.append(self.reading_hints[i])
                self.reading_hints[i] = "、".join(hints)
            self.review_revisions.add(i)
            return
        if old_count and tolerance_count(card, include_partial=True) < old_count:
            self.revision_groups["tolerance"].add(i)
            self.review_revisions.add(i)
            return
        if positions is None:
            for kind, variants in _READING_CHECKS.items():
                if _revised_reading(card, index, guid, variants):
                    self.revision_groups[kind].add(i)
                    self.review_revisions.add(i)
                    return
        if card.card_type == "qa" and (not manual or (original and original.back != card.back)):
            if fragment := scan_fragment(card.front, card.back):
                self.reading_hints[i] = SCAN_FRAGMENTS[fragment]
                self.review_revisions.add(i)
                return
        if not manual:
            # 手工修改也可能只动了题面或备注。没有旧读数依据时不把原有字符疑点说成改答。
            text = f"{card.front}\n答：{card.back}"
            if card.card_type == "cloze":
                text += "\n" + reveal_cloze(card.front)
            if symbol_checks(text):
                self.review_revisions.add(i)


def wait_for_newer_timestamp(cards, previous=None, updates=None, previous_mod=None, *, manual_changes=False,
                             checking=False):
    """预检也要拒绝未来时间。只有写入时才需等到下一秒，以免 Anki 忽略同秒更新。"""
    if not cards:
        return
    cutoff = previous_mod or 0
    if previous and any(c.anki_identity and c.anki_identity[1] in previous.guids for c in cards):
        cutoff = max(cutoff, previous.modified or 0)
        if updates and updates.revised:
            # 对照原材料时没有旧包时间。原包可能刚在本次处理开始前导出。
            cutoff = max(cutoff, updates.started)
        elif manual_changes:
            # 原稿没有时间戳。用同一旧包连续改题时，旧包也不知道刚导出的中间版本。
            cutoff = max(cutoff, int(time()))
    if not cutoff:
        return
    now = time()
    if cutoff > int(now):
        raise BatchReadError("上次导出时间晚于本机当前时间，Anki 会忽略修订。请核对设备时间，等本机时间超过上次导出时间后再试。")
    if not checking and cutoff == int(now):
        sleep(cutoff + 1 - now)


def _pdf_ranges(sources, spec):
    """单组共用，多组按 PDF 顺序分配，其他材料不占位置。"""
    if not spec:
        return {}
    positions = [i for i, (_, name) in enumerate(sources) if Path(name).suffix.lower() == ".pdf"]
    if not positions:
        raise BatchReadError("设置 PDF 页码前请先添加本次制卡的 PDF。")
    groups = [part.strip() for part in spec.replace("｜", "|").split("|")]
    if len(groups) == 1:
        groups *= len(positions)
    if len(groups) != len(positions):
        raise BatchReadError(f"当前有 {len(positions)} 份 PDF，页码请填一组共用范围，或按 PDF 顺序逐份用 | 分隔。")
    if not all(groups):
        raise BatchReadError("分组指定 PDF 页码时不能留空。整份选取请用 *，例如 2-4|*。")
    return {i: ("" if pages == "*" else pages) for i, pages in zip(positions, groups)}


def _failed_pdfs(sources, ranges, failures, review):
    """一次报告多份 PDF 的失败位置。只有每份均能保留选页时才提供整批重试建议。"""
    messages, issues, replacements = [], [], {}
    for i, (reason, alternative, groups) in failures.items():
        messages.append(f"第 {i + 1} 份材料「{sources[i][1]}」{reason}")
        replacements[i] = alternative
        if groups:
            issues.append({"index": i, "page_issues": groups})
    for i, row in review.items():
        messages.append(f"第 {i + 1} 份材料「{sources[i][1]}」可读取，请核对。" + "".join(row["warnings"] + row["issues"]))
        issues.append(dict(index=i, **_review_pages(row)))
    issues.sort(key=lambda item: item["index"])
    messages.append("本次未导出。")
    retry = None
    if all(replacements.values()):
        # 只有 PDF 占选页组，材料序号和补录页仍按所有文件的原始顺序。
        pages = "|".join(replacements.get(i, ranges.get(i) or "*")
                         for i, (_, name) in enumerate(sources) if Path(name).suffix.lower() == ".pdf")
        retry = {"pages": pages, "previous": False}
        messages.append(f"如需排除失败页，可将 PDF 页码范围改为 {pages} 后重试。")
    return PDFReadError("\n".join(messages), page_retry=retry, pdf_issues=issues)


def _table_parts(sources, table_parts):
    """核对当前批次的原始行号、表头和同题多答摘要。"""
    invalid = "表格分批信息无效，请重新选择原表。"
    parts = {}
    if not isinstance(table_parts, (tuple, list)):
        raise BatchReadError(invalid)
    for part in table_parts:
        if not isinstance(part, dict):
            raise BatchReadError(invalid)
        number, start, header = part.get("file"), part.get("line"), part.get("header")
        if (type(number) is not int or not 1 <= number <= len(sources) or number - 1 in parts
                or Path(sources[number - 1][1]).suffix.lower() not in TEXT_SUFFIXES
                or type(header) is not bool or type(start) is not int or not 1 + int(header) <= start <= 999999999):
            raise BatchReadError(invalid)
        for field in ("multiple_answers", "shared_prompts"):
            prompts = part.get(field)
            if prompts is not None and (not isinstance(prompts, list) or any(
                    not isinstance(key, str) or not re.fullmatch(r"[0-9a-f]{64}", key) for key in prompts)):
                raise BatchReadError(invalid)
        if type(part.get("inactive", False)) is not bool:
            raise BatchReadError(invalid)
        parts[number - 1] = part
    if any(part.get("inactive") for part in parts.values()) and sum(
            not part.get("inactive") for part in parts.values()) != 1:
        raise BatchReadError(invalid)
    return parts


def _page_texts(sources, entries):
    """文件号、页码都从 1 开始。不同材料可同名，不能按文件名合并。"""
    if entries is None:
        return {}
    if not isinstance(entries, list):
        raise BatchReadError("请检查 PDF 补录格式。")
    result = {}
    for row in entries:
        # 未选补录只传页码，仍要检查文件归属、越界和重复。解析 PDF 时再次确认该页未被选中。
        omitted = isinstance(row, dict) and set(row) == {"file", "page", "omitted"} and row["omitted"] is True
        # 仅供超限时估算分批范围。PDFParser 核对选页后必须报错，不允许用字数代替正文制卡。
        measured = (isinstance(row, dict) and set(row) == {"file", "page", "chars"}
                    and type(row["chars"]) is int and 0 < row["chars"] <= 999999999)
        if (not isinstance(row, dict) or type(row.get("file")) is not int or type(row.get("page")) is not int
                or not (omitted or measured) and (set(row) != {"file", "page", "text"} or not isinstance(row["text"], str))):
            raise BatchReadError("请检查 PDF 补录的文件序号、页码和文字。")
        index, page = row["file"] - 1, row["page"]
        if not 0 <= index < len(sources) or Path(sources[index][1]).suffix.lower() != ".pdf":
            raise BatchReadError("补录文件序号应对应一份 PDF，从第 1 份材料开始计数。")
        if not 1 <= page <= 999999999:
            raise BatchReadError("补录页码应为从 1 开始的正整数，最多 9 位。")
        if omitted or measured:
            text = row.get("chars")
        else:
            text = transcript_text(row["text"])
            if not text.strip():
                if would_join_digits(row["text"]):
                    raise BatchReadError(f"第 {index + 1} 份材料第 {page} 页的数字间含有控制字符，请对照原页修正后重试。")
                raise BatchReadError(f"第 {index + 1} 份材料第 {page} 页请填写有效的整页文字。")
        pages = result.setdefault(index, {})
        if page in pages:
            raise BatchReadError(f"第 {index + 1} 份材料第 {page} 页重复补录，请只保留一份。")
        pages[page] = text
    return result


def _pdf_coverage(row, summary, issues, matched, check_pages):
    """题型匹配先于去重、限量与编辑。普通生成只额外检查主动补录的页。"""
    groups = _page_issues(summary)
    # 不让默认批量 OCR 覆盖原页上已经能制卡的题目。只交给网页页号，不传题面或答案。
    mixed = matched.intersection(groups.get("sparse", []) + groups.get("damaged", []))
    if mixed:
        row["mixed_pages"] = sorted(mixed)
    located = {n for pages in groups.values() for n in pages}
    questions = {issue["page"] for issue in issues} - located
    if questions:
        groups["questions"] = sorted(questions)
    if check_pages:
        row["matched_pages"] = len(matched)
    selected = summary["page_numbers"] if check_pages else summary.get("replaced_pages", [])
    unmatched = set(selected) - located - questions - matched
    if unmatched:
        summary["unmatched_pages"] = groups["unmatched"] = sorted(unmatched)
    # 同一页可能还缺答或未匹配题型。保留全部提示，但在网页核对列表中只出现一次。
    symbols = set(summary.get("symbol_checks", {})) - located - questions - unmatched
    if symbols:
        groups["symbols"] = sorted(symbols)
    if groups:
        row["page_issues"] = groups


def _check_multi_pdf_budget(sources, ranges, supplied, available, progress):
    pdfs = [i for i, (_, name) in enumerate(sources) if Path(name).suffix.lower() == ".pdf"]
    if len(pdfs) < 2 or sum(len(s) if isinstance(s, str) else s or 0
                            for pages in supplied.values() for s in pages.values()) <= available:
        return
    selections, totals = {}, {}
    for i in pdfs:
        if progress:
            progress(stage="reading", file=i + 1, files=len(sources), page=0, through=0)
        try:
            pages, sizes = page_text_sizes(sources[i][0], ranges.get(i), supplied.get(i, {}))
        except (PageRangeError, PdfminerException, OSError):
            return  # 由正常解析流程定位文件、失败页或待改的补录页。
        if None in sizes.values():
            return
        selections[i] = pages, sizes
        totals[i] = sum(sizes.values())
    used = sum(totals.values())
    if used <= available:
        return
    message = (f"多份 PDF 选中页补录共 {used} 个字符，扣除其他文本后可用 {available} 个。"
               "整批文本合计最多 10 万字符。")
    # 只拆一份，其他 PDF 仍按原范围参与每批。材料序号包含附件，页码组只包含 PDF。
    for i in sorted(pdfs, key=totals.get, reverse=True):
        fixed = used - totals[i]
        if fixed >= available:
            continue
        groups = page_text_batches(*selections[i], available - fixed)
        if not groups:
            continue
        for group in groups:
            spec = "|".join(group["pages"] if j == i else ranges.get(j) or "*" for j in pdfs)
            group.update(file=i + 1, range=group["pages"], pages=spec, chars=group["chars"] + fixed)
        raise BatchReadError(message + f"可将第 {i + 1} 份材料分批，其余文件保留原选页。", page_batches=groups)
    # 单页材料和没有选中补录的 PDF 留在每批，其他材料同时分段，范围顺序只数 PDF。
    split = {i: selections[i] for i in pdfs if totals[i] and len(selections[i][0]) > 1}
    fixed = sum(totals[i] for i in pdfs if i not in split)
    groups = []
    for parts, size in joint_page_text_batches(split, available - fixed):
        spec = "|".join(parts.get(i) or ranges.get(i) or "*" for i in pdfs)
        groups.append({"pages": spec, "chars": size + fixed, "joint": True})
    if groups:
        raise BatchReadError(message + f"可同时拆分 {len(split)} 份 PDF，页码按 PDF 顺序用 | 分隔。", page_batches=groups)
    raise BatchReadError(message + "无法按选页顺序自动分批，请缩小各份选页或分别处理。", page_batches=[])


def _card_inputs(items, progress, stage="cards"):
    """按输入而非产出检查停止请求，整批没有符合题型的笔记也能中断。"""
    if not progress:
        yield from items
        return
    for i, item in enumerate(items):
        if i % 100 == 0:
            progress(stage=stage, item=i + 1, items=len(items))
        yield item
    progress()


def generate_batch(documents, card_types, limit=0, *, text="", paste_format="auto", max_text_chars=None, full_issues=False,
                   answer_updates=None, page_range="", page_texts=None, check_pages=False, progress=None,
                   table_parts=(), plan_table=False, pasted_table=None):
    """文件使用 (本地路径, 展示文件名)，粘贴的文本在最后参与去重和限量。"""
    sources = list(documents)
    if paste_format not in ("auto", "text", "csv", "tsv"):
        raise BatchReadError("粘贴格式请选择自动识别、正文、CSV 或 TSV。")
    if pasted_table is not None:
        if text:
            raise BatchReadError("不可同时提交其他粘贴文本。")
        name = "粘贴文本.txt" if paste_format in {"auto", "text"} else "粘贴表格." + paste_format
        sources.append((pasted_table, name))
    parts = _table_parts(sources, table_parts)
    if answer_updates is not None:
        for part in parts.values():
            prompts = part.get("multiple_answers")
            if prompts is None:
                raise BatchReadError("未能完整核对跨批同题多答。请重新检查原文件分批，或关闭答案修订后重试。")
            answer_updates.multiple_answers.update(prompts)
            if not part.get("inactive"):
                answer_updates.table_batch = True
                shared = part.get("shared_prompts")
                if shared is None:
                    answer_updates.shared_prompts = None
                elif answer_updates.shared_prompts is not None:
                    answer_updates.shared_prompts.update(shared)
    ranges = _pdf_ranges(sources, page_range.strip())
    supplied = _page_texts(sources, page_texts)
    if text:
        sources.append((None, "粘贴文本"))
    # 分批粘贴材料按最后一份文件传输，保留普通粘贴的来源、行号和纠错入口。
    paste_index = len(sources) - 1 if text or pasted_table is not None else None
    remaining = max_text_chars - len(text) if max_text_chars is not None else None
    if remaining is not None and remaining < 0:
        raise BatchReadError("粘贴内容最多 10 万个字符，请分批生成。")

    def companions(skip):
        # 用空材料占位，不改变 PDF 的文件号、选页和补录。单独试算时不再请求分批。
        fixed = [(BytesIO(), "占位.txt") if i in skip else (path, name)
                 for i, (path, name) in enumerate(sources) if path is not None]
        notes, _ = generate_batch(fixed, card_types, text=text, paste_format=paste_format, page_range=page_range,
                                  page_texts=page_texts, max_text_chars=max_text_chars, progress=progress)
        return _card_inputs(notes, progress, "verify")

    companion_keys = set() if parts and answer_updates is not None else None
    # 附件在每批都会参与。先预留其实际字符数，保留原列表的解析、去重和导出顺序。
    attachments = {}
    can_split = plan_table and any(Path(name).suffix.lower() in TEXT_SUFFIXES for _, name in sources)
    if remaining is not None and (supplied or can_split):
        try:
            for i, (path, name) in enumerate(sources):
                if path is not None and Path(name).suffix.lower() in TEXT_SUFFIXES:
                    attachments[i] = _read_text(path, name, remaining)
                    remaining -= len(attachments[i])
            _check_multi_pdf_budget(sources, ranges, supplied, remaining, progress)
        except BatchReadError as error:
            if can_split and (isinstance(error, _TextLimitError) or error.page_batches == []):
                _suggest_table(sources, parts, ranges, supplied, max_text_chars - len(text),
                               progress, error, paste_index, companions)
            raise
    generator = AnkiCardGenerator()
    cards, seen = [], {}
    report = []
    failures, review = {}, {}
    stats = {"total_pages": 0, "text_lines": 0, "sections": 0, "key_points": 0, "files": []}
    for index, (path, name) in enumerate(sources):
        if progress:
            progress(stage="reading", file=index + 1, files=len(sources), page=0, through=0)
        suffix = Path(name).suffix.lower() if path is not None else ".txt"
        is_pdf = suffix == ".pdf"
        if failures and not is_pdf:
            continue
        table, lines, content = None, 0, ""
        part = parts.get(index)
        if not is_pdf:
            if suffix not in INPUT_SUFFIXES:
                raise BatchReadError(f"「{name}」格式不支持，请选择 PDF、TXT、CSV 或 TSV。")
            if index in attachments:
                content = attachments[index]
            else:
                content = text if path is None else _read_text(path, name, remaining)
                if remaining is not None and path is not None:
                    remaining -= len(content)
            try:
                # 在自动识别表格和正文之前核对原始数字，保留文件及粘贴文本的物理行号。
                check_digit_separators(content, part["line"] if part else 1, header=bool(part and part["header"]))
                if path is not None or paste_format != "text":
                    delimiter = DELIMITERS.get(suffix if path is not None else "." + paste_format)
                    pasted_questions = pasted_table is not None and index == paste_index and suffix == ".txt"
                    if pasted_questions and part and (part.get("inactive") or part["header"]):
                        raise BatchReadError("分批粘贴问答的行号无效，请重新检查原文。")
                    if pasted_questions or (part and suffix == ".txt" and not part.get("inactive")):
                        if part and part["header"]:
                            delimiter = header_delimiter(content)
                            if not delimiter:
                                raise BatchReadError("分批 TXT 缺少可识别的两列表头，请重新检查原表。")
                        else:
                            rows = (line for line in StringIO(content) if line.strip())
                            if not content.strip() or not all(map(question_line, rows)):
                                raise BatchReadError("分批 TXT 中有不完整的问答，请重新检查原文。")
                    table = parse_pasted_table(content, delimiter=delimiter,
                                               headerless=bool(part and not part["header"]))
            except TableReadError as exc:
                raise BatchReadError(f"「{name}」{exc}", paste_table_line=exc.line if index == paste_index else None) from exc
            # csv.reader 只在 CR/LF 处换行。普通正文使用 splitlines，也识别换页符等分隔符。
            lines = sum(1 for _ in StringIO(content, newline=None)) if table else len(content.splitlines())
            stats["text_lines"] += lines
            if index == paste_index:
                name = "粘贴表格" if table else "粘贴文本"
        if table:
            notes, source_issues = table
            if part:
                for issue in source_issues:
                    issue["line"] += part["line"] - 1 - int(part["header"])
            summary = {"total_pages": 0, "sections": 0, "key_points": len({c.note_key for c in notes})}
            generated = ((card, None) for card in _card_inputs(notes, progress) if card.card_type in card_types)
        else:
            parser = PDFParser(path)
            if not is_pdf:
                summary = parser.parse_pages([content])
                summary["total_pages"] = 0
            else:
                try:
                    summary = parser.parse(ranges.get(index, ""), page_texts=supplied.get(index),
                                           max_page_text_chars=remaining, progress=progress)
                    # 导入 JSON 后可能未经单页试算。只检查实际用到的文字，不计入跳题数。
                    summary["symbol_checks"] = {
                        n: checks for n in summary["replaced_pages"] if (checks := symbol_checks(supplied[index][n]))
                    }
                    if remaining is not None:
                        remaining -= summary["replaced_chars"]
                except PageExtractionError as exc:
                    reason = str(exc)
                    if not exc.retry:
                        reason += "选中页全部无法读取，请补录、更换页码或替换该文件。"
                    if remaining is not None:
                        remaining -= exc.details["replaced_chars"]
                    reason += "".join(_page_warnings(exc.details))
                    failures[index] = (reason, exc.retry, {"failed": exc.failed, **_page_issues(exc.details)})
                    continue
                except PageTextRangeError as exc:
                    failures[index] = (str(exc), None, {"out_of_range": exc.pages})
                    continue
                except PageRangeError as exc:
                    if not failures:
                        # 多份 PDF 共用预算，单独缩小这一份的范围不一定能解决超限。
                        batches = None
                        if isinstance(exc, PageTextLimitError) and sum(
                                Path(n).suffix.lower() == ".pdf" for _, n in sources) == 1:
                            batches = exc.batches
                            if can_split and not batches:
                                _suggest_table(sources, parts, ranges, supplied, max_text_chars - len(text),
                                               progress, exc, paste_index, companions)
                        raise BatchReadError(f"「{name}」{exc}", page_batches=batches) from exc
                    failures[index] = (str(exc), None, None)
                    continue
                except (PdfminerException, OSError):
                    failures[index] = ("无法读取，请检查 PDF 是否损坏或受到密码保护。", None, None)
                    continue
            source_issues = parser.issues
            generated = ((card, point) for point in _card_inputs(parser.get_key_points(), progress)
                         for card in generator.generate_from_keypoints([vars(point)], card_types))
        for field in ("total_pages", "sections", "key_points"):
            stats[field] += summary[field]
        row = {
            "name": name, "total_pages": summary["total_pages"], "key_points": summary["key_points"],
            "is_pdf": is_pdf, "text_lines": lines,
            "issue_count": len(source_issues), "issues": list(_issue_lines(source_issues[:5], is_pdf)),
            "duplicate_notes": 0, "limited_notes": 0, "notes_generated": 0,
        }
        inactive = part and part.get("inactive")
        if inactive:
            if content:
                raise BatchReadError("本批不处理的文件仍含正文，请重新检查原文件分批。")
            row["other_batch"] = True
        elif part:
            first = part["line"]
            key = "table_lines" if table else "qa_lines"
            row[key] = [first, first + lines - 1 - int(part["header"])]
        if summary.get("replaced_pages"):
            row["replaced_pages"] = summary["replaced_pages"]
        if index == paste_index and source_issues:
            # 同一行拆出的多道题可能分别报错。完整报告按原因归组，避免逐行重复长提示。
            located = source_issues if full_issues else source_issues[:5]
            stats["paste_issue_lines"] = list(dict.fromkeys(issue["line"] for issue in located))
            if full_issues:
                reasons = {}
                for issue in located:
                    reasons.setdefault(issue["message"], []).append(issue["line"])
                stats["paste_issue_reasons"] = reasons
            stats["paste_is_table"] = bool(table)
        if is_pdf and ranges:
            row["page_range"] = ranges[index] or "*"
            row["selected_pages"] = summary["selected_pages"]
            stats["selected_pages"] = stats.get("selected_pages", 0) + row["selected_pages"]
        partial = "selected_pages" in row and row["selected_pages"] < row["total_pages"]
        if partial and answer_updates is not None:
            answer_updates.selected_pages[index] = page_numbers(ranges[index], row["total_pages"])
        matched_pages = set()
        for card, point in generated:
            if point is not None:
                row["duplicate_notes"] += point.occurrences - 1
                if is_pdf:
                    matched_pages.add(point.page)
                    matched_pages.update(point.repeated_pages)
            if failures:
                # 仍要检查其他 PDF 的匹配页，但不再收录卡片或登记修订。
                continue
            if companion_keys is not None and not part:
                companion_keys.add(fingerprint(card.note_key))
            position = seen.get(card.note_key, len(cards))
            if is_pdf and point and (pages := supplied.get(index)):
                # 去重保留第一份材料作来源。另存首个补录位置，即使本批没有旧卡也能对图。
                original = cards[position] if position < len(cards) else card
                if not original.has_transcript:
                    page = point.page if point.page in pages else next(
                        (n for n in point.repeated_pages if n in pages), None)
                    if page is not None:
                        original.has_transcript = True
                        if original is not card or page != point.page:
                            original.transcript_location = (index, page)
            if position < len(cards):
                # 同一概念也可能抄入问答表格。保留首次来源，但不能因表格排在前面就允许自动改写概念。
                first = cards[position]
                if first.card_type == "qa" and card.card_type == "concept":
                    first.card_type = "concept"
                row["duplicate_notes"] += 1
                continue
            seen[card.note_key] = position
            card.source_index = index
            if point and point.cloze_period and card.card_type == "cloze" and card.front == point.text.partition("\n")[0]:
                card.cloze_sentence = card.front + "。"
            if is_pdf and point is not None:
                card.partial_page = point.page
            if not is_pdf:
                card.source = ""
            if len(sources) > 1 or not is_pdf:
                card.source_file = name
            cards.append(card)
            row["notes_generated"] += 1
        if is_pdf:
            _pdf_coverage(row, summary, source_issues, matched_pages, check_pages)
            if answer_updates is not None:
                answer_updates.pdf_names[index] = pdf_name_key(name)
                # 检查和直接导出都用同一份、未限量也未手工排除的匹配页。字符提示不表示漏题。
                problems = row.get("page_issues", {})
                answer_updates.checked_pages[index] = matched_pages.difference(
                    *(pages for kind, pages in problems.items() if kind != "symbols"))
                if len(answer_updates.checked_pages[index]) < row["total_pages"]:
                    answer_updates.incomplete_pdfs.add(index)
        row["warnings"] = list(_page_warnings(summary))
        if is_pdf and "page_issues" in row:
            review[index] = row
        if failures:
            continue
        matched = row["notes_generated"] or row["duplicate_notes"]
        reason = ""
        if not inactive and not matched and (summary["key_points"] or not source_issues):
            # 仅在整份材料没有产出时试算未选题型，不将试算结果计入去重和限量。
            other_types = [kind for kind in TYPE_NAMES if kind not in card_types]
            available = set()
            if table:
                available = {note.card_type for note in _card_inputs(notes, progress, "types")}
            elif other_types:
                points = _card_inputs(parser.get_key_points(), progress, "types")
                available = {card.card_type for point in points
                             for card in generator.generate_from_keypoints([vars(point)], other_types)}
            reason = _empty_reason(summary, is_pdf, table, content, available)
            if reason:
                row["warnings"].append(reason)
        if full_issues and (source_issues or row["warnings"]):
            title = " ".join(name.splitlines())
            report.append(f"{index + 1}. {title}（跳过 {len(source_issues)} 处）")
            report.extend(_page_warnings(summary, full=True))
            if reason:
                report.append(reason)
            report.extend(_issue_lines(source_issues, is_pdf))
            report.append("")
        stats["files"].append(row)
    if failures:
        raise _failed_pdfs(sources, ranges, failures, review)
    if companion_keys is not None:
        actual = fingerprint(sorted(companion_keys)) if len(sources) > len(parts) else None
        active = [part for part in parts.values() if not part.get("inactive")]
        if len(active) != 1 or active[0].get("companion_key") != actual:
            raise BatchReadError("分批后其他材料已变化。请切回原表或原文重新检查分批，或关闭答案修订。")
    if report:
        stats["issue_report"] = "\n".join(report)
    if answer_updates is not None and limit and limit < len(cards):
        answer_updates.prepare(cards, range(len(cards)))
    limit_batch(cards, stats, limit)
    return cards, stats


def check_page_text(text, card_types, bidirectional=False, *, ocr_language=None):
    """只试算这一页，复用正文的题型和行号规则，不写入任何下载文件。"""
    notes, stats = generate_batch([], card_types, text=text,
                                  paste_format="text", full_issues=True)
    counts = sum(note.review_count(bidirectional) for note in notes)
    warnings = [warning for row in stats["files"] for warning in row["warnings"]]
    if warning := ocr_language_warning(text, ocr_language):
        warnings.insert(0, warning)
    columns = stats.get("paste_issue_reasons") and possible_columns(text)
    if columns:
        warnings.append("多道问题和答案分开排列，可能串栏。请对照原页，双栏材料可选「等宽双栏」重读，或关闭按行合并再试。")
    report = {"notes": len(notes), "cards": counts, "warnings": warnings,
              "issues": stats.get("paste_issue_reasons", {})}
    if not columns and "qa" in card_types and (gaps := group_split_scores(text, report["issues"])):
        report["score_gaps"] = gaps
    if not columns and "cloze" in card_types:
        if ranges := split_blank_rows(text, report["issues"]):
            report["split_blanks"] = ranges
        if measurements := split_measurement_rows(text, report["issues"]):
            report["measurement_gaps"] = measurements
    if repairs := report["issues"].get(CHOICE_KEY_ISSUE):
        report["choice_marks"] = repairs
    if not columns and "qa" in card_types and (rows := report["issues"].get(WORD_GLOSS_ISSUE)):
        if repairs := repairable_word_marks(text, rows):
            report["word_marks"] = repairs
    if rows := report["issues"].get(BLANK_KEY_ISSUE):
        lines = text.splitlines()
        repairs = []
        for n in rows:
            if 0 < n <= len(lines) and repairable_blank_key(lines[n - 1].strip()):
                # 跳过空行也要防止下一行还有另一份答案。
                following = next((lines[i].strip() for i in range(n, len(lines)) if lines[i].strip()), "")
                if not following or QUESTION.match(following):
                    repairs.append(n)
        if repairs:
            report["blank_marks"] = repairs
    symbols = symbol_checks(text)
    if not columns and "qa" in card_types:
        for first, marker in model_answer_lines(text, report["issues"]):
            if marker:
                report.setdefault("model_marks", []).append(first)
            else:
                report.setdefault("fragment_ranges", {})[first] = first + 2
                symbols.setdefault("型号问句后没有答标。请核对原页和分栏，确认下方短码是否属于同一道题。", []).append(first)
        for first, end, reason in broken_answer_fragments(text, report["issues"]):
            report.setdefault("fragment_ranges", {})[first] = end
            symbols.setdefault(reason, []).append(first)
    if symbols:
        report["symbols"] = symbols
    rows = set(report["issues"].get(UNIT_SPACE_ISSUE, ())) | set(symbols.get(UNIT_SPACE_HINT, ()))
    if rows and not columns and "cloze" in card_types:
        lines = text.splitlines()
        for n in sorted(rows):
            if not 1 <= n <= len(lines):
                continue
            following = next((lines[i].strip() for i in range(n, len(lines)) if lines[i].strip()), "")
            if count := repairable_unit_spaces(lines[n - 1], following):
                report.setdefault("unit_spaces", {})[n] = count
    return report


def limit_batch(cards, stats, limit, bidirectional=False, *, matched=None, updates=None):
    """旧版对照后按原顺序截取，同时缩小统计和编辑器可见的对照范围。"""
    if not limit or limit >= len(cards):
        return
    if matched is None:
        # 不同选择题可能沿用同一旧题干的标识。无对照时也须按完整批次决定归属。
        identities = assign_note_ids(cards, bidirectional)
        for card in cards[:limit]:
            card.anki_identity = identities[card.note_key]
    else:
        matched.intersection_update(range(limit))
    if updates is not None:
        updates.revised = {i: old for i, old in updates.revised.items() if i < limit}
        updates.ambiguous.intersection_update(range(limit))
        updates.reassigned_clozes.intersection_update(range(limit))
        updates.unverified_clozes.intersection_update(range(limit))
        updates.cloze_layout_hints = {i: v for i, v in updates.cloze_layout_hints.items() if i < limit}
        updates.unlocated_revisions.intersection_update(range(limit))
        updates.from_pdf_revisions = {i: n for i, n in updates.from_pdf_revisions.items() if i < limit}
        updates.review_revisions.intersection_update(range(limit))
        updates.tolerance_positions = {i: v for i, v in updates.tolerance_positions.items() if i < limit}
        updates.reading_hints = {i: v for i, v in updates.reading_hints.items() if i < limit}
        for group in updates.revision_groups.values():
            group.intersection_update(range(limit))
        updates.unverified_pages = {i: n for i, n in updates.unverified_pages.items() if i < limit}
        updates.omitted_pages.intersection_update(range(limit))
        updates.other_pdfs.intersection_update(range(limit))
        updates.unknown_pdfs.intersection_update(range(limit))
    for card in cards[limit:]:
        row = stats["files"][card.source_index]
        row["limited_notes"] += 1
        row["notes_generated"] -= 1
    del cards[limit:]


def _assign_unmatched(cards, matched, bidirectional, reserved):
    # 不同笔记可能共用旧解析器截短的题面或答案。未匹配项不能借此覆盖旧包中的任何笔记。
    unmatched = [card for i, card in enumerate(cards) if i not in matched]
    if unmatched:
        fresh = assign_note_ids(unmatched, bidirectional, reserved)
        for card in unmatched:
            card.anki_identity = fresh[card.note_key]


def export_scope(stats, *, changes_only=False, selection=False):
    """标记本批实际裁剪的范围。选中所有页或未达到限量时不影响完整对照。"""
    scope = []
    if changes_only:
        scope.append("changes")
    if selection:
        scope.append("selection")
    rows = stats["files"]
    if any(row.get("table_lines") for row in rows):
        scope.append("rows")
    if any(row.get("qa_lines") for row in rows):
        scope.append("lines")
    if any(row["limited_notes"] for row in rows):
        scope.append("limited")
    if any("selected_pages" in row and row["selected_pages"] < row["total_pages"] for row in rows):
        scope.append("pages")
    return scope


def load_previous_package(previous_documents, previous_pages=""):
    if not any(Path(name).suffix.lower() in (".apkg", ".ankiref") for _, name in previous_documents):
        return None
    if len(previous_documents) != 1 or previous_pages:
        raise BatchReadError("请单独选择一份旧 APKG 或 .ankiref 对照，不要同时添加其他文件或指定旧版页码。")
    path, name = previous_documents[0]
    try:
        index = PackageIndex(path, reference=Path(name).suffix.lower() == ".ankiref")
    except ValueError as error:
        raise BatchReadError(str(error)) from error
    if index.scope:
        label = "、".join(SCOPES[s] for s in index.scope)
        hint = "若这是首批且导入前没有旧卡，也可确认从空白开始恢复。" if index.no_previous else ""
        raise BatchReadError(f"这份{label}卡包只含本次导出的笔记，不能单独作为完整对照。"
                             "请确认已导入后改选同名 .ankiref 文件。若没有，请从已导入的完整卡包或累计对照"
                             "开始，按导入顺序恢复对照。" + hint)
    return index


def _joined_numbered_cloze(card, original):
    """旧版只读出第一组问答时，核对整行能否还原出唯一、未改动的编号填空。"""
    visible = outside_cloze(original)
    if not any(m.start() and visible[m.start() - 1].isalnum() for m in INLINE_INDEXED_QUESTION.finditer(visible)):
        return None
    parts = list(page_entries(original))
    clozes = [part for part in parts if CLOZE_START.search(part)]
    if len(parts) < 2 or len(clozes) != 1:
        return None
    part = clozes[0]
    split = split_qa(part)
    if split and CLOZE_START.search(split[0]):
        if (split[0], cloze_back(*split)) != card.note_key:
            return None
    elif (part, reveal_cloze(part)) != card.note_key:
        return None
    prior = split_qa(original)
    if prior and CLOZE_START.search(prior[0]):
        return prior[0], cloze_back(*prior)
    return original, reveal_cloze(original)


def _cloze_label_match(card, index):
    """只有旧题面本身能完整还原新笔记，才沿用旧标识。截断的首行和新增补充均不匹配。"""
    if card.card_type != "cloze" or not card.original_sides:
        return None
    if card.joined_cloze_sides:
        return index.find_note("cloze", card.joined_cloze_sides)
    front, back = card.original_sides
    if cloze_numbers(front) != cloze_numbers(card.front):
        return None
    try:
        normalized = indexed_pair(front)
    except ValueError:
        return None
    candidates = set()
    if back == reveal_cloze(front):
        pair = split_qa(normalized)
        if ((pair and pair[0] == card.front and cloze_back(*pair) == card.back)
                or (normalized != front and normalized == card.front and reveal_cloze(normalized) == card.back)):
            candidates.add(index.find_note("cloze", card.original_sides))

        if joined := _joined_numbered_cloze(card, normalized):
            candidates.add(index.find_note("cloze", joined))

        # 旧版把前一题的答案一并写入填空正面。只沿用原文中唯一、内容和编号不变的填空。
        parts = inline_questions(normalized)
        clozes = [p for p in parts if CLOZE_START.search(p)]
        if len(parts) > 1 and len(clozes) == 1:
            part = clozes[0]
            prefix = normalized.partition(part)[0]
            if card.back == reveal_cloze(card.front) and part in (card.front, card.front + "。"):
                candidates.add(index.find_note("cloze", card.original_sides))
                # 旧版可能已把后面的问答拆走，但仍把前一道答案留在正面。
                if prefix and not normalized.endswith(part):
                    prior = prefix + part
                    candidates.add(index.find_note("cloze", (prior, reveal_cloze(prior))))
            if prefix and (split := split_qa(part)) and split[0] == card.front and cloze_back(*split) == card.back:
                # 题后另有补充时，按旧题面的实际前缀和完整补充一起核对。
                candidates.add(index.find_note("cloze", (prefix + card.front, card.back)))

    # 部分旧包已把补充移到背面，只保留了题面开头的编号。要同时核对完整旧题面和背面。
    if prefix := INDEXED_QUESTION.match(front):
        labeled = prefix[0] + card.front
        if front.startswith(labeled):
            candidates.add(index.find_note("cloze", (labeled, card.back)))
    candidates.discard(None)
    return candidates.pop() if len(candidates) == 1 else None


_CHINESE_MARKS = tuple(
    label + separator
    for label in ("问", "问题")
    for mark in "·.．，,"
    for separator in (mark, " " + mark, mark + " ", " " + mark + " ")
)
# Q 和 0 可能是题意的一部分。仅处理有明确错标、隔一个空格接英文词的题首。
_ENGLISH_MARKS = ("Q. ", "Q． ", "Q· ", "Q . ", "Q ． ", "Q · ", "Q'. ", "Q’. ")


def _repaired_prompt_match(card, index, current):
    """用户确认改过问标后，只接受完整旧题、旧答都吻合的唯一配对。"""
    front = card.front
    if (card.card_type != "qa" or current[front] != 1 or not front.endswith(("?", "？"))
            or front.count("?") + front.count("？") != 1 or "\n" in front
            or fingerprint(front) in index.by_question):
        return None
    match = None
    prefixes = _CHINESE_MARKS
    if front[:2].isascii() and front[:2].isalpha():
        prefixes += _ENGLISH_MARKS
    for prefix in prefixes:
        old = prefix + front
        if old in current:
            return None
        key = fingerprint(old)
        if key in index.by_question:
            guid = index.by_question[key]
            if not guid or match or index.find_note("qa", (old, card.back)) != guid:
                return None
            match = guid
    return match


def _cloze_sentence_sides(card):
    front = card.cloze_sentence
    back = reveal_cloze(front) if card.back == reveal_cloze(card.front) else card.back
    return front, back


def _restore_known_clozes(cards, index, progress):
    """只恢复本批原文可重现、且与旧对照完整匹配的题答，不推断修订或分配标识。"""
    package = isinstance(index, PackageIndex)
    if package or index.cloze_count or any(card.cloze_sentence for card in cards):
        # 先保留当前成品的精确匹配，再核对可能来自旧卡的完整字段。
        occupied = None
        for card in _card_inputs(cards, progress, "prepare"):
            if not (card.cloze_sentence or card.automatic_blanks) or index.exact(card):
                continue
            if card.cloze_sentence:
                # 编辑器会保留末尾句号，按句提取时会切掉。只恢复与旧卡完整匹配的原句。
                prior = _cloze_sentence_sides(card)
                if not index.find_note("cloze", prior):
                    continue
            else:
                # 多种旧编号都存在时不猜哪一个已评分。核对全部空位、原文和背面。
                # 原稿中只有显式编号能证明旧分组。重新解析的下划线题仍须核对实际导入的卡包。
                layouts = set(previous_blank_fronts(card.front))
                candidates = {(front, card.back) for front in layouts
                              if index.known_blank(front, card.back)}
                if len(candidates) != 1:
                    # 只存在旧分组、另一个空或补充说明又改过时，也会因无法完整匹配而新增。
                    # 题干与历史编号吻合只用于提醒，不能据此选中旧卡或覆盖同题的另一种答案。
                    card.blank_conflict = bool(candidates) or any(
                        cloze_prompt(front) in index.by_cloze for front in layouts
                    ) or any(index.regrouped_prompts(card.front))
                    if not card.blank_conflict and index.unchecked_other_groups(card.front, single_change=True):
                        card.blank_conflict = card.blank_evidence_missing = True
                    continue
                prior = candidates.pop()
            if occupied is None:
                occupied = {c.note_key for c in cards}
            if prior not in occupied:
                card.front, card.back = prior
                if card.automatic_blanks:
                    card.prior_blank_front = card.front
                occupied.add(prior)
            elif card.automatic_blanks:
                card.blank_conflict = True


def reuse_package_ids(cards, index, bidirectional, updates, *, cloze_changes=None, choice_changes=None,
                      prompt_changes=None, progress=None):
    if (index.bidirectional != bidirectional and any(c.card_type != "cloze" for c in cards)
            and any(kind != "cloze" for kind, _ in index.by_note)):
        raise BatchReadError("新旧卡包的复习方向不同，请保持原来的双向复习设置。")
    _restore_known_clozes(cards, index, progress)
    basic = REVERSE_MODEL_ID if bidirectional else MODEL_ID
    matched = set()
    candidates = {}
    claimed = set()
    prompts = Counter(c.front for c in cards if c.card_type != "cloze") if prompt_changes is not None else None
    if updates is not None:
        updates.prepare(cards, range(len(cards)))
    for i, card in enumerate(_card_inputs(cards, progress, "match")):
        guid = index.exact(card)
        if not guid and updates is not None:
            guid = updates.match_answer(i, card, index)
        if guid:
            model = CLOZE_MODEL_ID if card.card_type == "cloze" else basic
            card.anki_identity = model, guid
            matched.add(i)
            claimed.add(guid)
            continue
        if card.blank_conflict:
            continue
        if old := _cloze_label_match(card, index):
            changes = cloze_changes
        elif old := index.prefilled_choice(card):
            changes = choice_changes
        elif prompts is not None and (old := _repaired_prompt_match(card, index, prompts)):
            changes = prompt_changes
        else:
            continue
        candidates[old] = None if old in candidates else (i, changes)
    for guid, candidate in candidates.items():
        if candidate is not None and guid not in claimed:
            i, changes = candidate
            cloze = cards[i].card_type == "cloze"
            cards[i].anki_identity = (CLOZE_MODEL_ID if cloze else basic), guid
            matched.add(i)
            if changes is not None:
                changes.add(i)
    _assign_unmatched(cards, matched, bidirectional, index.guids)
    return matched


def match_package_edits(cards, indices, matched, index, updates, *, prior_edits=None, prompt_changes=None,
                        separate=(), edited=(), progress=None):
    """先匹配成品，再保留不冲突的原题匹配。返回沿用旧标识但内容已改动的序号。"""
    # 题面交换或连续改名时，编辑前的匹配可能占用了另一条成品的标识。
    # 先看完整批次，避免结果依赖材料顺序。indices 仍是排除前的笔记序号。
    exact = {i: guid for i, card in zip(indices, cards) if (guid := index.exact(card))}
    claimed = set(exact.values())
    matched.intersection_update(indices)
    # 用户可能已将原题改名，再用改名后的包作对照。再次编辑时优先沿用已核对的版本。
    prior_edits = prior_edits or {}
    # 用户明确要求保留另一种答案时，只允许成品完整匹配。旧草稿、原题和自动修订均不可借用旧标识。
    retained = {i: guid for i, guid in prior_edits.items()
                if i not in exact and i not in separate and guid not in claimed}
    claimed.update(retained.values())
    # 只靠题面推断的修订仍须按成品重新判断。已被其他成品占用的标识不能回退借用。
    original = matched.difference(updates.revised if updates else (), prior_edits, separate)
    if prompt_changes:
        # 编辑可能更改答案、增加同题多答，或把另一题改回旧题面。筛选前再次核实完整成品。
        current = Counter(c.front for c in cards if c.card_type != "cloze")
        for card, i in zip(_card_inputs(cards, progress, "verify"), indices):
            if (i in prompt_changes and i in original
                    and _repaired_prompt_match(card, index, current) != card.anki_identity[1]):
                original.remove(i)
    retained.update((i, card.anki_identity[1]) for i, card in zip(indices, cards)
                    if i in original and i not in exact and card.anki_identity[1] not in claimed)
    if updates is not None:
        claimed.update(retained.values())
        updates.prepare(cards, indices)
    displaced = []
    for i, card in zip(indices, cards):
        guid = exact.get(i) or retained.get(i)
        if i in retained and updates is not None:
            if i in prior_edits or i in edited:
                updates.review_pdf_revision(i, card, index, guid, manual=True)
            updates.review_transcription(i, card, index, guid, manual=True)
        elif not guid and updates is not None and i not in separate:
            guid = updates.match_answer(i, card, index, claimed)
        if guid:
            card.anki_identity = card.anki_identity[0], guid
            matched.add(i)
        elif i in matched:
            matched.remove(i)
            card.anki_identity = None
            displaced.append(card)
    if displaced:
        reserved = index.guids.union(c.anki_identity[1] for c in cards if c.anki_identity)
        _assign_unmatched(displaced, set(), index.bidirectional, reserved)
    return matched.difference(exact)


def load_previous_index(previous_documents, card_types, bidirectional=False, *, max_text_chars=None,
                        previous_pages="", previous_page_texts=None, diagnostics=None, full_issues=False, check_pages=False,
                        progress=None):
    """保留到编辑完成，避免同一条成品因对照方式不同而重复导入。"""
    previous_documents = list(previous_documents)
    index = load_previous_package(previous_documents, previous_pages)
    if index:
        if previous_page_texts:
            raise BatchReadError("旧版补录只能与旧版 PDF 一起使用，请勿与 APKG 一起指定。")
        return index
    try:
        previous, stats = generate_batch(previous_documents, card_types, max_text_chars=max_text_chars, full_issues=full_issues,
                                         page_range=previous_pages, page_texts=previous_page_texts, check_pages=check_pages,
                                         progress=progress)
    except BatchReadError as exc:
        if exc.page_batches is not None:
            raise BatchReadError("旧版对照失败。旧版补录与文本合计超过 10 万字符。请使用上次实际导入的完整卡包"
                                 "或对应的累计 .ankiref，不要将部分旧材料用作完整对照。") from exc
        retry = dict(exc.page_retry, previous=True) if exc.page_retry else None
        issues = [dict(item, previous=True) for item in exc.pdf_issues or []]
        raise BatchReadError(f"旧版对照失败。{exc}", page_retry=retry, pdf_issues=issues) from exc
    if not previous:
        reasons = [f"{row['name']} · {reason}" for row in stats["files"]
                   for reason in (row["issues"] + row["warnings"])[:1]]
        raise BatchReadError("旧版材料没有匹配的笔记，请检查材料或移除旧版对照。\n" + "\n".join(reasons[:5]),
                             pdf_issues=pdf_issue_locations(stats, previous=True))
    if diagnostics is not None:
        # 保留原文件序号，避免同名旧版补错页。旧材料的跳过数和页数不计入本次生成量。
        fields = ("name", "warnings", "issues", "issue_count", "page_issues", "mixed_pages")
        problems = [dict(index=i, **{key: row[key] for key in fields if key in row})
                    for i, row in enumerate(stats["files"]) if row["warnings"] or row["issue_count"]]
        if problems:
            diagnostics["previous_issues"] = problems
            if stats.get("issue_report"):
                diagnostics["issue_report"] = (diagnostics.get("issue_report", "") +
                                               "旧版对照材料（请核对是否有遗漏）\n" + stats["issue_report"])
    identities = assign_note_ids(previous, bidirectional)
    index = NoteIndex(bidirectional)
    # 原稿单独制卡时卡面没有文件名。只在内存核对，不能写入共享包或累计对照。
    names = _pdf_names(previous_documents)
    counts = Counter(names.values())
    index.raw_pdfs = {i: name if counts[name] == 1 else None for i, name in names.items()}
    for card in previous:
        index.add(*index_entry(card, identities[card.note_key][1]), original=card)
    index.review_cloze_layouts(previous)
    index.protect_concepts(fingerprint(card.front) for card in previous if card.card_type == "concept")
    return index


def reuse_previous_ids(cards, previous_documents, card_types, bidirectional=False, *, max_text_chars=None,
                       answer_updates=None, previous_pages=""):
    """先按 Anki 模型、题面和答案匹配。显式开启时，允许两版中均唯一的问答或填空修订答案。"""
    index = load_previous_index(previous_documents, card_types, bidirectional, max_text_chars=max_text_chars,
                                previous_pages=previous_pages)
    matched = reuse_package_ids(cards, index, bidirectional, answer_updates)
    wait_for_newer_timestamp(cards, index)
    return matched
