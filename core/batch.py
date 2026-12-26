"""按输入顺序合并多份 PDF，共用去重规则与笔记上限。"""

from pdfplumber.utils.exceptions import PdfminerException

from .card_generator import AnkiCardGenerator
from .pdf_parser import PDFParser


class PDFReadError(ValueError):
    """读取某份文件失败，不能将不完整的批次当作成功。"""


def generate_batch(documents, card_types, limit=0):
    """documents 中每项为 (本地路径, 用于展示的文件名)。"""
    generator = AnkiCardGenerator()
    cards, seen = [], set()
    stats = {"total_pages": 0, "sections": 0, "key_points": 0, "files": []}
    for index, (path, name) in enumerate(documents):
        parser = PDFParser(path)
        try:
            summary = parser.parse()
        except (PdfminerException, OSError) as exc:
            raise PDFReadError(f"无法读取第 {index + 1} 份 PDF「{name}」，请检查文件是否损坏或受到密码保护。") from exc
        for field in ("total_pages", "sections", "key_points"):
            stats[field] += summary[field]
        row = {
            "name": name, "total_pages": summary["total_pages"], "key_points": summary["key_points"],
            "duplicate_notes": 0, "limited_notes": 0, "notes_generated": 0,
        }
        points = [vars(point) for point in parser.get_key_points()]
        for card in generator.generate_from_keypoints(points, card_types):
            if card.note_key in seen:
                row["duplicate_notes"] += 1
                continue
            seen.add(card.note_key)
            if limit and len(cards) >= limit:
                row["limited_notes"] += 1
                continue
            if len(documents) > 1:
                card.source_file = name
                card.source_index = index
            cards.append(card)
            row["notes_generated"] += 1
        stats["files"].append(row)
    return cards, stats
