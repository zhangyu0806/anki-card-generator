#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
PDF解析器 - 从PDF中提取文本内容
支持多种PDF格式，保留文本结构
"""

import re
from bisect import bisect_left, bisect_right
from contextlib import closing
from typing import List, Dict
from dataclasses import dataclass, field
import pdfplumber
from pdfplumber.utils.exceptions import PdfminerException

from .cloze import BLANK, CLOZE_START
from .choices import choice_block
from .plain_text import material_text
from .qa import (ANSWER, DEFINITION, QUESTION, contains_study_content, is_exercise, is_judgment,
                 join_page_regions, labelled_definition, list_statement, named_formula, numbered_entries, study_relation)

CHAPTER = re.compile(r'^(?:第[一二三四五六七八九十百零\d]+[章讲课]|Chapter\s+\d+|\d+\s+|总结$)')


class PageRangeError(ValueError):
    """页码表达式无效或超出当前材料。"""


class PageTextRangeError(PageRangeError):
    """保留每个待改的补录页码，方便回到原稿。"""

    def __init__(self, pages, total):
        self.pages = sorted(pages)
        super().__init__(f"补录的第 {_page_spec(self.pages)} 页超过文件总页数 {total}。")


def page_ranges(numbers):
    """把已排序的页码压缩为若干闭区间。"""
    ranges = []
    for number in numbers:
        if ranges and ranges[-1][1] + 1 == number:
            ranges[-1][1] = number
        else:
            ranges.append([number, number])
    return ranges


def _page_spec(numbers):
    return ",".join(str(a) if a == b else f"{a}-{b}" for a, b in page_ranges(numbers))


def page_text_batches(selected, sizes, budget):
    """按原选页顺序给出互不重叠的范围。单页都放不下时，不建议跳过该页。"""
    batches, pages, size = [], [], 0
    for page in selected:
        chars = sizes.get(page, 0)
        if chars is None or chars > budget:
            return []
        if size + chars > budget:
            batches.append({"pages": _page_spec(pages), "chars": size})
            pages, size = [], 0
        pages.append(page)
        size += chars
    if pages:
        batches.append({"pages": _page_spec(pages), "chars": size})
    return batches


def joint_page_text_batches(selections, budget):
    """按选页顺序同步分段，再把相邻的段尽量合到同一批。每份每批至少一页。"""
    if len(selections) < 2 or budget <= 0:
        return []
    steps = min(len(pages) for pages, _ in selections.values())
    if steps < 2:
        return []

    def segment(pages, start, end):
        return pages[start * len(pages) // steps:end * len(pages) // steps]

    def group(start, end, size):
        return ({i: _page_spec(segment(pages, start, end)) for i, (pages, _) in selections.items()}, size)

    batches, first, used = [], 0, 0
    for step in range(steps):
        size = sum(sizes.get(n, 0) for pages, sizes in selections.values()
                   for n in segment(pages, step, step + 1))
        if size > budget:
            # 不能只建议前几批，否则后续页可能漏掉。交给用户手动缩小范围。
            return []
        if used + size > budget:
            batches.append(group(first, step, used))
            first, used = step, 0
        used += size
    batches.append(group(first, steps, used))
    return batches


class PageTextLimitError(PageRangeError):
    def __init__(self, number, used, budget, selected, sizes):
        self.batches = page_text_batches(selected, sizes, budget)
        super().__init__(
            f"第 {number} 页补录有 {sizes[number]} 个字符，当前还可用 {budget - used} 个。"
            "选中页补录、文本文件和粘贴内容合计最多 10 万字符。请缩小页码范围或减少材料，未选页补录可保留。")


class PageExtractionError(ValueError):
    """选中的部分页面无法取文，交由调用方确认是否缩小页码范围。"""

    def __init__(self, failed, selected, details):
        self.details = details
        self.retry = _page_spec(n for n in selected if n not in failed)
        self.failed = sorted(failed)
        super().__init__(f"第 {_page_spec(self.failed)} 页提取文字失败。")


def page_numbers(spec, total):
    """先核对边界再展开，交叠范围仅处理一次。"""
    ranges = []
    for part in re.split(r"[,，]", spec):
        match = re.fullmatch(r"(\d{1,9})(?:\s*[-–—－]\s*(\d{1,9}))?", part.strip())
        if not match:
            raise PageRangeError("PDF 页码请用逗号分隔，例如 3,5-7。")
        start, end = int(match[1]), int(match[2] or match[1])
        if start < 1 or start > end or end > total:
            raise PageRangeError(f"PDF 页码应在 1 至 {total} 之间，范围起点不能大于终点。")
        ranges.append((start, end))
    selected = set()
    last = 0
    for start, end in sorted(ranges):
        selected.update(range(max(last + 1, start), end + 1))
        last = max(last, end)
    return selected


class PageTextError(ValueError):
    """读取单页供人工校对，错误说明不包含原文或系统路径。"""


def _visible_page(page):
    """限制在原图显示的范围内，排除排版时移到纸外或被裁去的文字和图像。"""
    left, top, right, bottom = page.bbox
    x0, y0, x1, y1 = page.cropbox
    # pdfplumber 0.11 已为横向页互换两轴。裁切框还需和旋转后的文字坐标同向。
    if page.rotation in (180, 270):
        x0, x1 = left + right - x1, left + right - x0
    if page.rotation in (90, 180):
        y0, y1 = top + bottom - y1, top + bottom - y0
    bounds = pdfplumber.utils.get_bbox_overlap(page.bbox, (x0, y0, x1, y1))
    if not bounds or bounds[0] >= bounds[2] or bounds[1] >= bounds[3]:
        raise ValueError("PDF 的裁切范围无效。")
    # 有些非文字对象只有类型，没有完整的坐标。保留这类对象用于区分图片页与空白页。
    def intersects(obj):
        return (obj.get("x1", bounds[2]) > bounds[0] and obj.get("x0", bounds[0]) < bounds[2]
                and obj.get("bottom", bounds[3]) > bounds[1] and obj.get("top", bounds[1]) < bounds[3])

    visible = page.filter(intersects)
    visible.bbox = bounds
    return visible


def _column_text(page):
    """只按用户指定的等宽双栏取文，保留独立的页眉和页脚。"""
    x0, top, x1, bottom = page.bbox
    middle, gap = (x0 + x1) / 2, (x1 - x0) * 0.005
    height = bottom - top
    chars = sorted(page.chars, key=lambda c: c["top"])
    if not chars:
        return ""
    # 只在整行都结束后的空白分隔页眉页脚，避免同一行不同字号被拆开。
    start, end, last = top, bottom, top
    for char in chars:
        if char["top"] - last >= height * 0.03:
            if top < last <= top + height * 0.07:
                start = char["top"]
            elif char["top"] >= bottom - height * 0.1:
                end = char["top"]
                break
        last = max(last, char["bottom"])
    header, left, right, footer = [], [], [], []
    for char in chars:
        if char["top"] < start:
            header.append(char)
        elif char["top"] >= end:
            footer.append(char)
        elif char["x1"] <= middle - gap:
            left.append(char)
        elif char["x0"] >= middle + gap:
            right.append(char)
        elif char["text"].strip():
            raise PageTextError("正文中线有文字，请改用整页载入或手动补录。")
    parts = [pdfplumber.utils.extract_text(group).strip() for group in (header, left, right, footer)]
    if not parts[1] or not parts[2]:
        raise PageTextError("有一栏没有可提取的文字，请核对原图后识别或手动补录。")
    return join_page_regions(parts)


def _page_text(page, columns, *, batch=False):
    try:
        with closing(_visible_page(page)) as visible:
            text = material_text(_column_text(visible) if columns == 2 else visible.extract_text() or "")
            sparse = batch and text.strip() and _sparse_image_text(visible, "".join(text.split()))
    except PageTextError:
        raise
    except (PdfminerException, OSError, ValueError) as exc:
        raise PageTextError("无法读取本页文字层，请核对原图后识别或手动补录。") from exc
    if not text.strip():
        raise PageTextError("本页没有可提取的文字，请核对原图后识别或手动补录。")
    if sparse:
        raise PageTextError("大图页可能缺少图内文字。请单页核对，保留原文并补齐缺题。")
    return text


def read_page_text(path, number, *, columns=1):
    """只提取指定页的原文字层，不依赖之前页的章节或补录文字。"""
    try:
        with pdfplumber.open(path, pages=[number]) as pdf:
            if not pdf.pages:
                raise PageTextError(f"文件没有第 {number} 页，请检查原页码。")
            return _page_text(pdf.pages[0], columns)
    except PageTextError:
        raise
    except (PdfminerException, OSError, ValueError) as exc:
        raise PageTextError("无法读取本页文字层，请核对原图后识别或手动补录。") from exc


def read_page_texts(path, spec, *, columns=1):
    """同一文件只打开一次。先验证完整范围，单页问题不阻止后续校对。"""
    try:
        with pdfplumber.open(path) as pdf:
            for number in sorted(page_numbers(spec, len(pdf.pages))):
                page = pdf.pages[number - 1]
                try:
                    row = {"page": number, "text": _page_text(page, columns, batch=True)}
                except PageTextError as exc:
                    row = {"page": number, "error": str(exc)}
                finally:
                    page.close()
                yield row
    except PageRangeError as exc:
        raise PageTextError(str(exc)) from exc
    except (PdfminerException, OSError, ValueError) as exc:
        raise PageTextError("无法读取 PDF，请检查文件或密码保护。") from exc


def _image_area(rectangles):
    """沿 x 轴扫描，按 y 区间累计并集。大量分块或重叠图像也不需要逐像素渲染。"""
    ys = sorted({y for _, y0, _, y1 in rectangles for y in (y0, y1)})
    index = {y: i for i, y in enumerate(ys)}
    events = sorted((x, change, index[y0], index[y1])
                    for x0, y0, x1, y1 in rectangles for x, change in ((x0, 1), (x1, -1)))
    counts = [0] * (4 * len(ys))
    lengths = [0.0] * len(counts)

    def update(node, start, end, low, high, change):
        if low <= start and end <= high:
            counts[node] += change
        else:
            mid = (start + end) // 2
            if low < mid:
                update(node * 2, start, mid, low, high, change)
            if mid < high:
                update(node * 2 + 1, mid, end, low, high, change)
        if counts[node]:
            lengths[node] = ys[end] - ys[start]
        elif end == start + 1:
            lengths[node] = 0.0
        else:
            lengths[node] = lengths[node * 2] + lengths[node * 2 + 1]

    previous, area = 0, 0.0
    for x, change, low, high in events:
        area += (x - previous) * lengths[1]
        update(1, 0, len(ys) - 1, low, high, change)
        previous = x
    return area


def _outside_body(rectangles, centers):
    """只保留没有正文字形中心落入的图。两轴必须同时命中同一个字。"""
    if not centers:
        return rectangles
    if len(rectangles) == 1:
        x0, y0, x1, y1 = next(iter(rectangles))
        return set() if any(x0 <= x <= x1 and y0 <= y <= y1 for x, y in centers) else rectangles

    # 多张拼图沿 x 扫描。用树状数组记录各高度已遇到的字数，避免逐图扫描所有字形。
    ys = sorted({y for _, y in centers})
    tree = [0] * (len(ys) + 1)

    def count(end):
        total = 0
        while end:
            total += tree[end]
            end -= end & -end
        return total

    points = iter(sorted(centers))
    point = next(points, None)
    before, empty = {}, set()
    edges = ((x, right, r) for r in rectangles for x, right in ((r[0], False), (r[2], True)))
    for x, right, rect in sorted(edges):
        # 左边界上的字算在图内，右边界同理。
        while point and (point[0] < x or right and point[0] == x):
            i = bisect_right(ys, point[1])
            while i < len(tree):
                tree[i] += 1
                i += i & -i
            point = next(points, None)
        hits = count(bisect_right(ys, rect[3])) - count(bisect_left(ys, rect[1]))
        if not right:
            before[rect] = hits
        elif hits == before.pop(rect):
            empty.add(rect)
    return empty


def _sparse_image_text(page, compact):
    """短文字页检查所有图，长文字页只检查与正文分离的图。"""
    images = page.objects.get("image")
    if not images:
        return False
    left, top, right, bottom = page.bbox
    area = (right - left) * (bottom - top)
    if area <= 0:
        return False
    rectangles = set()
    for image in images:
        if not all(k in image for k in ("x0", "x1", "top", "bottom")):
            continue
        x0, x1 = max(left, image["x0"]), min(right, image["x1"])
        y0, y1 = max(top, image["top"]), min(bottom, image["bottom"])
        if x0 < x1 and y0 < y1:
            rectangles.add((x0, y0, x1, y1))
    if sum((x1 - x0) * (y1 - y0) for x0, y0, x1, y1 in rectangles) < area / 2:
        return False
    if len(compact) >= 80:
        margin = (bottom - top) / 10
        centers = []
        for char in page.chars:
            y = (char["top"] + char["bottom"]) / 2
            if top + margin <= y <= bottom - margin and char["text"].strip():
                centers.append(((char["x0"] + char["x1"]) / 2, y))
        rectangles = _outside_body(rectangles, centers)
    return bool(rectangles) and _image_area(rectangles) >= area / 2


def _missing_glyphs(page, text):
    # pdfminer 会把单个无法映射的字形写为 (cid:数字)。区分原文逐字印出的同名术语。
    return "\ufffd" in text or ("(cid:" in text and any(
        re.fullmatch(r"\(cid:\d+\)", char["text"]) for char in page.chars))


def _non_heading(line, lines, index):
    """编号习题、页脚和目录条目不能成为后续所有笔记的标签。"""
    return (
        re.fullmatch(r"[\d\s/／\-–—]+", line)
        or re.search(r"[.．·…]\s*[.．·…]\s*\d+$", line)
        or re.search(r"[?？]|[（(]\s*[)）]", line)
        or contains_study_content(line, lines[index - 1].strip() if index else "")
        or (index + 1 < len(lines) and ANSWER.match(lines[index + 1].strip()))
        or is_judgment(line) or choice_block(lines, index)
    )


@dataclass
class Section:
    """章节结构"""
    title: str
    level: int  # 1=章, 2=节, 3=小节
    content: str
    page_start: int
    page_end: int


@dataclass
class KeyPoint:
    """知识点"""
    text: str
    context: str
    page: int
    section: str
    occurrences: int = 1
    previous_text: str = ""
    subsection: str = ""
    identity_section: str = ""
    repeated_pages: List[int] = field(default_factory=list)


def _selected_text_sizes(total, page_range, supplied):
    selected = page_numbers(page_range, total) if page_range else None
    invalid = [n for n in supplied if n > total]
    if invalid:
        raise PageTextRangeError(invalid, total)
    sizes = {n: len(value) if isinstance(value, str) else value for n, value in supplied.items()
             if selected is None or n in selected}
    return selected, sizes


def page_text_sizes(path, page_range, supplied):
    """多份材料分批时只核对原文件总页数、范围及选中补录的长度，不提取正文。"""
    with pdfplumber.open(path) as pdf:
        total = len(pdf.pages)
        selected, sizes = _selected_text_sizes(total, page_range, supplied)
        return sorted(selected) if selected is not None else range(1, total + 1), sizes


def _page_pass(pages, progress, stage):
    """版面读取完成后仍需多次遍历正文。各阶段按原页码汇报，并在下一页开始前响应停止。"""
    for number, text in enumerate(pages, 1):
        if not text and stage in ("extract", "supplement"):
            continue  # 选页范围外的章名仍提供上下文，不在这些页中找题。
        if progress:
            progress(stage=stage, page=number, through=len(pages))
        yield number, text


class PDFParser:
    """PDF解析器"""
    
    def __init__(self, pdf_path: str):
        self.pdf_path = pdf_path
        self.sections: List[Section] = []
        self.key_points: List[KeyPoint] = []
        self.issues = []
        
    def parse(self, page_range="", *, page_texts=None, max_page_text_chars=None, progress=None) -> Dict:
        """解析PDF，提取结构化内容"""
        with pdfplumber.open(self.pdf_path) as pdf:
            total = len(pdf.pages)
            supplied = page_texts or {}
            # 先校验所有页码，再按原页序计算本批用到的文字。未选补录可以留到下一批。
            selected, sizes = _selected_text_sizes(total, page_range, supplied)
            replaced = sorted(sizes)
            # 缺少文字的页无法估算分批大小。先指出漏读的分份，避免只提示超限。
            missing = next((n for n in replaced if sizes[n] is None), None)
            if missing is not None:
                raise PageRangeError(f"第 {missing} 页已选中但缺少补录文字，请读齐分份稿、补录该页或调整页码后重试。")
            used = 0
            for number in replaced:
                if max_page_text_chars is not None and used + sizes[number] > max_page_text_chars:
                    numbers = sorted(selected) if selected is not None else range(1, total + 1)
                    raise PageTextLimitError(number, used, max_page_text_chars, numbers, sizes)
                used += sizes[number]
            if any(type(value) is int for value in supplied.values()):
                raise PageRangeError("补录字数只能用于估算分批范围，请选择一批并携带补录文字重新提交。")
            last = max(selected) if selected else total
            pages = []
            no_text = {"images": [], "blank": [], "other": []}
            sparse = []
            damaged = []
            failed = set()
            for number, page in enumerate(pdf.pages[:last], 1):
                if progress:
                    progress(stage="page", page=number, through=last)
                included = selected is None or number in selected
                try:
                    if included and number in supplied:
                        # 用户已校对整页。即使原文字层解析失败，也保留该页原有位置和来源。
                        pages.append(supplied[number])
                        continue
                    with closing(_visible_page(page)) as visible:
                        text = visible.extract_text() or ""
                        if included:
                            compact = "".join(material_text(text).split())
                            if not compact:
                                objects = visible.objects
                                kind = "images" if objects.get("image") else "other" if any(objects.values()) else "blank"
                                no_text[kind].append(number)
                            elif _missing_glyphs(visible, text):
                                damaged.append(number)
                            elif _sparse_image_text(visible, compact):
                                # 扫描页上的页码或页眉也会使 extract_text 非空。保留可用题目，仅做提示。
                                sparse.append(number)
                except (PdfminerException, OSError, ValueError):
                    # 范围外的页只补充章名。即使无法读取也要保留其位置，避免后续页码错位。
                    text = ""
                    if included:
                        failed.add(number)
                finally:
                    page.close()
                pages.append(text)
            details = dict(pages_without_text=no_text, sparse_image_pages=sparse, damaged_text_pages=damaged,
                           page_numbers=sorted(selected) if selected is not None else list(range(1, total + 1)),
                           replaced_pages=replaced, replaced_chars=used,
                           ignored_page_texts=sorted(set(supplied).difference(replaced)))
            if failed:
                raise PageExtractionError(failed, details["page_numbers"], details)
        return dict(self.parse_pages(pages, selected=selected, progress=progress), total_pages=total, **details)

    def parse_pages(self, pages: List[str], *, selected=None, progress=None) -> Dict:
        """章节、知识点和补充提取共用每页的文本，避免重复解析版面。"""
        pages = [material_text(text) for _, text in _page_pass(pages, progress, "normalize")]
        self._extract_sections(pages, progress)
        if selected is not None:
            # 前面的页仍提供章节上下文。保留原有下标，不能让范围外的题参与去重或提示。
            pages = [text if i in selected else "" for i, text in enumerate(pages, 1)]
        self._extract_key_points(pages, progress)
        preview = ""
        for i, text in enumerate(pages, 1):
            if selected is not None and i not in selected:
                continue
            preview += f"\n--- 第{i}页 ---\n{text[:2001]}"
            if len(preview) > 2000:
                preview = preview[:2000] + "..."
                break
        positions = sorted(selected) if selected is not None else None
        return {
            "total_pages": len(pages),
            "selected_pages": len(selected) if selected is not None else len(pages),
            "sections": len(self.sections) if positions is None else sum(
                bisect_right(positions, s.page_end) > bisect_right(positions, s.page_start - 1) for s in self.sections),
            "key_points": len(self.key_points),
            "full_text": preview,
        }
    
    def _extract_sections(self, pages, progress) -> None:
        """提取章节结构"""
        self.sections = []
        self._heading_positions = []
        self._headings = [("未知章节", "")]
        self._legacy_chapters = {}
        
        section_pattern = re.compile(r'^(?:\d+\.\d+\s+|[一二三四五六七八九十百零]+、|第[一二三四五六七八九十百零\d]+节)')
        
        current_chapter = None
        current_section = None
        legacy_chapter = "未知章节"
        
        for i, text in _page_pass(pages, progress, "sections"):
            # 旧版将整页归入本页第一个章标题，若没有新章则沿用上页的章。
            # 只在构造导入标识时复用这一信息，不再把它当作笔记的实际出处。
            self._legacy_chapters[i] = legacy_chapter
            first_chapter = True
            lines = text.splitlines()
            if any(re.fullmatch(r"目\s*录|(?:Table of )?Contents", s.strip(), re.I)
                   for s in lines[:4]):
                continue
            continued_contents = any(re.fullmatch(r"目\s*录\s*[（(]续[)）]", s.strip()) for s in lines[:4])
            
            first = next((n for n, line in enumerate(lines, 1) if line.strip()), None)
            for number, line in enumerate(lines, 1):
                line = line.strip()
                if not line or CLOZE_START.search(line) or BLANK.search(line) or line.endswith(("。", "！", "？")):
                    continue
                
                chapter = CHAPTER.match(line)
                if chapter:
                    # OCR 将 Q: 读成「0 」时，改正问句不能改变同页及后续笔记的导入标识。
                    if chapter[0].strip() in ("0", "０") and re.search(r"[?？]", line):
                        continue
                    legacy_chapter = line
                    if first_chapter:
                        self._legacy_chapters[i] = line
                        first_chapter = False
                elif not (current_chapter and section_pattern.match(line)):
                    continue
                if continued_contents or _non_heading(line, lines, number - 1):
                    continue

                if chapter:
                    if current_chapter:
                        current_chapter.page_end = i - 1 if number == first else i
                    if current_section:
                        current_section.page_end = current_chapter.page_end
                    current_chapter = Section(
                        title=line,
                        level=1,
                        content="",
                        page_start=i,
                        page_end=len(pages)
                    )
                    self.sections.append(current_chapter)
                    current_section = None
                
                else:
                    if current_section:
                        current_section.page_end = i - 1 if number == first else i
                    current_section = Section(
                        title=line,
                        level=2,
                        content="",
                        page_start=i,
                        page_end=len(pages)
                    )
                    self.sections.append(current_section)
                self._heading_positions.append((i, number))
                self._headings.append((current_chapter.title, current_section.title if current_section else ""))

    def _point(self, text, page, line, previous=""):
        chapter, section = self._headings[bisect_right(self._heading_positions, (page, line))]
        return KeyPoint(text, text, page, chapter, previous_text=previous, subsection=section,
                        identity_section=self._legacy_chapters[page])
    
    def _extract_key_points(self, pages, progress) -> None:
        """提取知识点（基于完整句子）"""
        self.key_points = []
        self.issues = []
        
        for i, text in _page_pass(pages, progress, "extract"):
            def report(line, message):
                self.issues.append({"page": i, "line": line, "message": message})

            for sent, previous, line in numbered_entries(text, report, with_previous=True):
                if (is_exercise(sent) or labelled_definition(sent) or list_statement(sent)
                        or named_formula(sent) or study_relation(sent)):
                    self.key_points.append(self._point(sent, i, line, previous))
                    continue
                if len(sent) < 8 or len(sent) > 300:
                    continue
                # 过滤纯数字、页码等噪音
                if re.match(r'^[\d\s\-—·•]+$', sent):
                    continue
                # 过滤目录行（短且无动词）
                if len(sent) < 20 and not any(kw in sent for kw in ['是', '为', '指', '包括', '分为']):
                    continue
                
                # 匹配知识点模式（在完整句子中匹配）
                is_keypoint = (not sent.startswith(("这", "那", "它", "其", "本"))
                               and DEFINITION.match(sent) is not None)
                for pattern in [
                    r'定义[：:]',
                    r'是指',
                    r'的特点是',
                    r'包括',
                    r'分为',
                    r'的作用是',
                    r'的优点是',
                    r'的缺点是',
                    r'重要[：:]',
                    r'注意[：:]',
                    r'所谓.+?是',
                    r'称为',
                    r'叫做',
                ]:
                    if re.search(pattern, sent):
                        is_keypoint = True
                        break
                
                if is_keypoint:
                    self.key_points.append(self._point(sent, i, line))
        
        # 如果基于规则提取的知识点太少，使用句子级提取作为补充
        if len(self.key_points) < 5:
            self._extract_key_sentences(pages, progress)
        
        # 去重
        unique_points = {}
        for point in self.key_points:
            if point.text in unique_points:
                first = unique_points[point.text]
                first.occurrences += 1
                if first.page != point.page and first.repeated_pages[-1:] != [point.page]:
                    first.repeated_pages.append(point.page)
            else:
                unique_points[point.text] = point
        self.key_points = list(unique_points.values())
    
    def _extract_key_sentences(self, pages, progress) -> None:
        """基于句子的知识点提取（当规则匹配不足时的补充方案）"""
        # 同一句被两套提取规则命中，不代表原材料重复。
        primary = {point.text for point in self.key_points}
        for i, text in _page_pass(pages, progress, "supplement"):
            # 按句号、分号、换行分割
            # 已标注的整题不能再按分号拆成重复的半句。
            sentences = ((part, number) for line, _, number in numbered_entries(text)
                         if line not in primary and not QUESTION.match(line) and not CLOZE_START.search(line)
                         for part in line.split('；'))

            for sent, number in sentences:
                sent = sent.strip()
                # 过滤太短或太长的句子
                if sent in primary or len(sent) < 15 or len(sent) > 200:
                    continue
                # 过滤纯数字、页码等噪音
                if re.match(r'^[\d\s\-—]+$', sent):
                    continue
                # 保留包含关键信息的句子
                if any(kw in sent for kw in [
                    '是', '为', '指', '即', '称为', '叫做',
                    '包括', '分为', '特点', '原则', '方法',
                    '步骤', '条件', '因素', '作用', '功能',
                    '优点', '缺点', '区别', '联系', '意义',
                    '概念', '定义', '理论', '规律', '公式',
                ]):
                    self.key_points.append(self._point(sent, i, number))
    
    def get_sections(self) -> List[Section]:
        """获取所有章节"""
        return self.sections
    
    def get_key_points(self) -> List[KeyPoint]:
        """获取所有知识点"""
        return self.key_points
    
    def get_text_by_pages(self, start: int, end: int) -> str:
        """获取指定页范围的文本"""
        text = ""
        with pdfplumber.open(self.pdf_path) as pdf:
            for i in range(start-1, min(end, len(pdf.pages))):
                page_text = pdf.pages[i].extract_text() or ""
                text += page_text + "\n"
        return text


def main():
    """测试代码"""
    import sys
    
    if len(sys.argv) < 2:
        print("用法: python pdf_parser.py <pdf文件路径>")
        return
    
    pdf_path = sys.argv[1]
    parser = PDFParser(pdf_path)
    
    result = parser.parse()
    
    print("\n" + "="*50)
    print("📊 解析结果:")
    print("="*50)
    print(f"总页数: {result['total_pages']}")
    print(f"章节数: {result['sections']}")
    print(f"知识点: {result['key_points']}")
    
    print("\n📚 章节列表:")
    for section in parser.sections[:10]:
        print(f"  {section.title} (第{section.page_start}-{section.page_end}页)")
    
    print(f"\n🎯 知识点预览 (前10个):")
    for point in parser.key_points[:10]:
        print(f"  [{point.page}页] {point.text[:60]}...")


if __name__ == "__main__":
    main()
