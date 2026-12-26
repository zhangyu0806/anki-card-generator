#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
PDF解析器 - 从PDF中提取文本内容
支持多种PDF格式，保留文本结构
"""

import re
from typing import List, Dict
from dataclasses import dataclass
import pdfplumber

from .cloze import BLANK, CLOZE_START
from .choices import choice_block
from .qa import DEFINITION, QUESTION, is_judgment, named_formula, page_entries, study_relation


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


class PDFParser:
    """PDF解析器"""
    
    def __init__(self, pdf_path: str):
        self.pdf_path = pdf_path
        self.sections: List[Section] = []
        self.key_points: List[KeyPoint] = []
        self.issues = []
        
    def parse(self) -> Dict:
        """解析PDF，提取结构化内容"""
        print(f"📖 开始解析PDF: {self.pdf_path}")
        
        with pdfplumber.open(self.pdf_path) as pdf:
            pages = []
            no_text = {"images": [], "blank": [], "other": []}
            for number, page in enumerate(pdf.pages, 1):
                text = page.extract_text() or ""
                pages.append(text)
                if not text.strip():
                    objects = page.objects
                    kind = "images" if objects.get("image") else "other" if any(objects.values()) else "blank"
                    no_text[kind].append(number)
                page.close()
        print(f"   总页数: {len(pages)}")
        return dict(self.parse_pages(pages), pages_without_text=no_text)

    def parse_pages(self, pages: List[str]) -> Dict:
        """章节、知识点和补充提取共用每页的文本，避免重复解析版面。"""
        self._extract_sections(pages)
        self._extract_key_points(pages)
        preview = ""
        for i, text in enumerate(pages, 1):
            preview += f"\n--- 第{i}页 ---\n{text[:2001]}"
            if len(preview) > 2000:
                preview = preview[:2000] + "..."
                break
        return {
            "total_pages": len(pages),
            "sections": len(self.sections),
            "key_points": len(self.key_points),
            "full_text": preview,
        }
    
    def _extract_sections(self, pages) -> None:
        """提取章节结构"""
        self.sections = []
        
        chapter_pattern = re.compile(r'^(?:第[一二三四五六七八九十百零\d]+[章讲课]|Chapter\s+\d+|\d+\s+|总结$)')
        section_pattern = re.compile(r'^(?:\d+\.\d+\s+|[一二三四五六七八九十百零]+、)')
        
        current_chapter = None
        current_section = None
        
        for i, text in enumerate(pages, 1):
            lines = text.split('\n')
            if any(re.fullmatch(r"目\s*录|(?:Table of )?Contents", s.strip(), re.I)
                   for s in lines[:4]):
                continue
            
            for line in lines:
                line = line.strip()
                if not line or CLOZE_START.search(line) or BLANK.search(line) or line.endswith(("。", "！", "？")):
                    continue
                
                # 检测章标题
                if chapter_pattern.match(line):
                    if current_chapter:
                        current_chapter.page_end = max(current_chapter.page_start, i - 1)
                    if current_section:
                        current_section.page_end = max(current_section.page_start, i - 1)
                    current_chapter = Section(
                        title=line,
                        level=1,
                        content="",
                        page_start=i,
                        page_end=len(pages)
                    )
                    self.sections.append(current_chapter)
                    current_section = None
                
                # 检测节标题
                elif section_pattern.match(line) and current_chapter:
                    if current_section:
                        current_section.page_end = max(current_section.page_start, i - 1)
                    current_section = Section(
                        title=line,
                        level=2,
                        content="",
                        page_start=i,
                        page_end=len(pages)
                    )
                    self.sections.append(current_section)
    
    def _extract_key_points(self, pages) -> None:
        """提取知识点（基于完整句子）"""
        self.key_points = []
        self.issues = []
        
        for i, text in enumerate(pages, 1):
            section_name = self._find_section_for_page(i)
            
            def report(line, message):
                self.issues.append({"page": i, "line": line, "message": message})

            for sent, previous in page_entries(text, report, with_previous=True):
                if (QUESTION.match(sent) or CLOZE_START.search(sent) or BLANK.search(sent) or is_judgment(sent)
                        or named_formula(sent) or study_relation(sent) or choice_block(sent.splitlines())):
                    self.key_points.append(KeyPoint(sent, sent, i, section_name, previous_text=previous))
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
                    self.key_points.append(KeyPoint(
                        text=sent,
                        context=sent,
                        page=i,
                        section=section_name
                    ))
        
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
            sentences = (part for line in page_entries(text)
                         if line not in primary and not QUESTION.match(line) and not CLOZE_START.search(line)
                         for part in line.split('；'))
            section_name = self._find_section_for_page(i)
            
            for sent in sentences:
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
                    self.key_points.append(KeyPoint(
                        text=sent,
                        context=sent,
                        page=i,
                        section=section_name
                    ))
    
    def _find_section_for_page(self, page_num: int) -> str:
        """找到页面对应的章节"""
        for section in self.sections:
            if section.page_start <= page_num <= section.page_end:
                return section.title
        return "未知章节"
    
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
