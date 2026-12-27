#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
PDF解析器 - 从PDF中提取文本内容
支持多种PDF格式，保留文本结构
"""

import re
from bisect import bisect_right
from typing import List, Dict
from dataclasses import dataclass
import pdfplumber
from pdfplumber.utils.exceptions import PdfminerException

from .cloze import BLANK, CLOZE_START
from .choices import choice_block
from .plain_text import material_text
from .qa import (ANSWER, DEFINITION, QUESTION, is_exercise, is_judgment, labelled_definition,
                 list_statement, named_formula, numbered_entries, study_relation)

CHAPTER = re.compile(r'^(?:第[一二三四五六七八九十百零\d]+[章讲课]|Chapter\s+\d+|\d+\s+|总结$)')


class PageRangeError(ValueError):
    """页码表达式无效或超出当前材料。"""


def _page_spec(numbers):
    """按原文件的顺序将页码合并成可直接重试的范围。"""
    ranges = []
    for number in numbers:
        if ranges and ranges[-1][1] + 1 == number:
            ranges[-1][1] = number
        else:
            ranges.append([number, number])
    return ",".join(str(start) if start == end else f"{start}-{end}" for start, end in ranges)


class PageExtractionError(ValueError):
    """选中的部分页面无法取文，交由调用方确认是否缩小页码范围。"""

    def __init__(self, failed, selected):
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


def _large_image(page):
    """只看图像在页内实际覆盖的部分，排除页眉图标和小插图。"""
    left, top, right, bottom = page.bbox
    area = (right - left) * (bottom - top)
    if area <= 0:
        return False
    for image in page.objects.get("image", []):
        width = min(right, image["x1"]) - max(left, image["x0"])
        height = min(bottom, image["bottom"]) - max(top, image["top"])
        if width > 0 and height > 0 and width * height >= area / 2:
            return True
    return False


def _non_heading(line, lines, index):
    """编号习题、页脚和目录条目不能成为后续所有笔记的标签。"""
    return (
        re.fullmatch(r"[\d\s/／\-–—]+", line)
        or re.search(r"[.．·…]\s*[.．·…]\s*\d+$", line)
        or re.search(r"[?？]|[（(]\s*[)）]", line)
        or (re.match(r"^\d+\s+", line) and DEFINITION.match(line)) or list_statement(line)
        or (index + 1 < len(lines) and ANSWER.match(lines[index + 1].strip()))
        or ANSWER.search(line) or is_judgment(line) or choice_block(lines, index)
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


class PDFParser:
    """PDF解析器"""
    
    def __init__(self, pdf_path: str):
        self.pdf_path = pdf_path
        self.sections: List[Section] = []
        self.key_points: List[KeyPoint] = []
        self.issues = []
        
    def parse(self, page_range="", *, page_texts=None) -> Dict:
        """解析PDF，提取结构化内容"""
        print(f"📖 开始解析PDF: {self.pdf_path}")
        
        with pdfplumber.open(self.pdf_path) as pdf:
            total = len(pdf.pages)
            selected = page_numbers(page_range, total) if page_range else None
            supplied = page_texts or {}
            if supplied and max(supplied) > total:
                raise PageRangeError(f"补录的第 {max(supplied)} 页超过文件总页数 {total}。")
            replaced = sorted(n for n in supplied if selected is None or n in selected)
            last = max(selected) if selected else total
            pages = []
            no_text = {"images": [], "blank": [], "other": []}
            sparse = []
            failed = set()
            for number, page in enumerate(pdf.pages[:last], 1):
                included = selected is None or number in selected
                try:
                    if included and number in supplied:
                        # 用户已校对整页。即使原文字层解析失败，也保留该页原有位置和来源。
                        pages.append(supplied[number])
                        continue
                    text = page.extract_text() or ""
                    if included:
                        compact = "".join(material_text(text).split())
                        if not compact:
                            objects = page.objects
                            kind = "images" if objects.get("image") else "other" if any(objects.values()) else "blank"
                            no_text[kind].append(number)
                        elif len(compact) < 80 and _large_image(page):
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
            if failed:
                raise PageExtractionError(failed, sorted(selected) if selected else range(1, total + 1))
        print(f"   总页数: {total}")
        return dict(self.parse_pages(pages, selected=selected), total_pages=total,
                    pages_without_text=no_text, sparse_image_pages=sparse, replaced_pages=replaced,
                    ignored_page_texts=sorted(set(supplied).difference(replaced)))

    def parse_pages(self, pages: List[str], *, selected=None) -> Dict:
        """章节、知识点和补充提取共用每页的文本，避免重复解析版面。"""
        pages = [material_text(text) for text in pages]
        self._extract_sections(pages)
        if selected is not None:
            # 前面的页仍提供章节上下文。保留原有下标，不能让范围外的题参与去重或提示。
            pages = [text if i in selected else "" for i, text in enumerate(pages, 1)]
        self._extract_key_points(pages)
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
    
    def _extract_sections(self, pages) -> None:
        """提取章节结构"""
        self.sections = []
        self._heading_positions = []
        self._headings = [("未知章节", "")]
        self._legacy_chapters = {}
        
        section_pattern = re.compile(r'^(?:\d+\.\d+\s+|[一二三四五六七八九十百零]+、|第[一二三四五六七八九十百零\d]+节)')
        
        current_chapter = None
        current_section = None
        legacy_chapter = "未知章节"
        
        for i, text in enumerate(pages, 1):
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
    
    def _extract_key_points(self, pages) -> None:
        """提取知识点（基于完整句子）"""
        self.key_points = []
        self.issues = []
        
        for i, text in enumerate(pages, 1):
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
            self._extract_key_sentences(pages)
        
        # 去重
        unique_points = {}
        for point in self.key_points:
            if point.text in unique_points:
                unique_points[point.text].occurrences += 1
            else:
                unique_points[point.text] = point
        self.key_points = list(unique_points.values())
    
    def _extract_key_sentences(self, pages) -> None:
        """基于句子的知识点提取（当规则匹配不足时的补充方案）"""
        # 同一句被两套提取规则命中，不代表原材料重复。
        primary = {point.text for point in self.key_points}
        for i, text in enumerate(pages, 1):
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
