"""用户另存的本批问答和填空原文。只供补充核对，不作为独立的旧卡索引。"""

import json
from pathlib import Path

from .card_generator import AnkiCard
from .plain_text import has_surrogate


FORMAT = "anki-card-generator/original-v1"
MAX_BYTES = 8 * 1024 * 1024
_KINDS = ("qa", "cloze")


def original_note_count(cards):
    """核对稿按本批问答和填空笔记计数，不含概念卡和历史批次。"""
    return sum(card.card_type in _KINDS for card in cards)


def original_bytes(cards):
    """只接收最终导出范围，排除材料来源、标签和编辑前的题答。"""
    rows = [dict(type=c.card_type, front=c.front, back=c.back) for c in cards if c.card_type in _KINDS]
    if not rows:
        return None
    data = json.dumps(dict(format=FORMAT, notes=rows), ensure_ascii=False, separators=(",", ":")).encode("utf8")
    if len(data) > MAX_BYTES:
        raise ValueError("本次核对稿超过 8 MB，请分批导出，或取消另存核对稿。")
    return data


def read_originals(documents, kinds):
    """共用原有的读取上限。逐份核实格式，任何一份损坏都不能按部分结果继续。"""
    remaining = MAX_BYTES
    for number, (path, name) in enumerate(documents, 1):
        invalid = f"无法读取第 {number} 份核对稿。" if len(documents) > 1 else "无法读取核对稿。"
        invalid += "请选本工具另存的核对稿 JSON，或使用上次实际导入的 TXT、CSV 或 TSV。"
        try:
            with Path(path).open("rb") as f:
                raw = f.read(remaining + 1)
        except OSError as error:
            raise ValueError(invalid) from error
        remaining -= len(raw)
        if remaining < 0:
            raise ValueError("补充核对稿合计超过 8 MB，请选择需要核对的批次，分次修订。")
        yield from _decode_original(raw, name, kinds, invalid)


def _decode_original(raw, name, kinds, invalid):
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except (ValueError, RecursionError) as error:
        raise ValueError(invalid) from error
    if (not isinstance(data, dict) or set(data) != {"format", "notes"} or data["format"] != FORMAT
            or not isinstance(data["notes"], list) or not data["notes"]):
        raise ValueError(invalid)
    for row in data["notes"]:
        if (not isinstance(row, dict) or set(row) != {"type", "front", "back"} or row["type"] not in _KINDS
                or any(not isinstance(s, str) or not s.strip() or has_surrogate(s) for s in (row["front"], row["back"]))):
            raise ValueError(invalid)
        if row["type"] in kinds:
            yield AnkiCard(row["front"], row["back"], row["type"], [], name)
