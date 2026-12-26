"""按输入顺序合并多份 PDF，共用去重规则与笔记上限。"""

from pdfplumber.utils.exceptions import PdfminerException

from .anki_exporter import assign_note_ids
from .card_generator import AnkiCardGenerator
from .pdf_parser import PDFParser


class PDFReadError(ValueError):
    """读取某份文件失败，不能将不完整的批次当作成功。"""


def generate_batch(documents, card_types, limit=0, *, text=""):
    """PDF 使用 (本地路径, 展示文件名)，粘贴的文本在最后参与去重和限量。"""
    sources = list(documents)
    if text:
        sources.append((None, "粘贴文本"))
    generator = AnkiCardGenerator()
    cards, seen = [], set()
    stats = {"total_pages": 0, "text_lines": len(text.splitlines()),
             "sections": 0, "key_points": 0, "files": []}
    for index, (path, name) in enumerate(sources):
        parser = PDFParser(path)
        if path is None:
            summary = parser.parse_pages([text])
            summary["total_pages"] = 0
        else:
            try:
                summary = parser.parse()
            except (PdfminerException, OSError) as exc:
                raise PDFReadError(f"无法读取第 {index + 1} 份 PDF「{name}」，请检查文件是否损坏或受到密码保护。") from exc
        for field in ("total_pages", "sections", "key_points"):
            stats[field] += summary[field]
        # 只报告位置和修复方法，避免把未遮盖的原文放进摘要。
        issues = []
        for issue in parser.issues[:5]:
            page = f"第 {issue['page']} 页" if path is not None else ""
            issues.append(f"{page}第 {issue['line']} 行，{issue['message']}")
        row = {
            "name": name, "total_pages": summary["total_pages"], "key_points": summary["key_points"],
            "text_lines": stats["text_lines"] if path is None else 0,
            "issue_count": len(parser.issues), "issues": issues,
            "duplicate_notes": 0, "limited_notes": 0, "notes_generated": 0,
        }
        for point in parser.get_key_points():
            for card in generator.generate_from_keypoints([vars(point)], card_types):
                row["duplicate_notes"] += point.occurrences - 1
                if card.note_key in seen:
                    row["duplicate_notes"] += 1
                    continue
                seen.add(card.note_key)
                if limit and len(cards) >= limit:
                    row["limited_notes"] += 1
                    continue
                card.source_index = index
                if path is None:
                    card.source = ""
                if len(sources) > 1 or path is None:
                    card.source_file = name
                cards.append(card)
                row["notes_generated"] += 1
        stats["files"].append(row)
    return cards, stats


def reuse_previous_ids(cards, previous_documents, card_types, bidirectional=False):
    """从旧版 PDF 还原标识，仅匹配编辑前题型和正反面均一致的笔记。"""
    try:
        previous, _ = generate_batch(previous_documents, card_types)
    except PDFReadError as exc:
        raise PDFReadError(f"旧版对照失败。{exc}") from exc
    if not previous:
        raise PDFReadError("旧版 PDF 没有匹配所选题型的笔记，请检查材料或移除旧版对照。")
    identities = assign_note_ids(previous, bidirectional)
    by_note = {(c.card_type, c.note_key): identities[c.note_key] for c in previous}
    matched = set()
    for i, card in enumerate(cards):
        identity = by_note.get((card.card_type, card.note_key))
        if identity is not None:
            card.anki_identity = identity
            matched.add(i)
    return matched
