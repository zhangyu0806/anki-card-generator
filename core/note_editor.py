"""编辑原始生成结果，保留每条笔记的类型、来源和导入身份。"""

from dataclasses import replace

from .cloze import CLOZE_START, cloze_numbers, reveal_cloze


def editable_note(card):
    back = card.back
    if card.card_type == "cloze" and back == reveal_cloze(card.front):
        back = ""
    return {"type": card.card_type, "front": card.front, "back": back, "source": card.display_source}


def _revise(card, edit, number):
    if (not isinstance(edit, dict) or set(edit) != {"front", "back"}
            or not all(isinstance(value, str) for value in edit.values())):
        raise ValueError(f"第 {number} 条笔记的编辑格式无效。")
    front, back = edit["front"].strip(), edit["back"].strip()
    if not front or (card.card_type != "cloze" and not back):
        raise ValueError(f"第 {number} 条笔记的题面和答案不能为空。")
    if CLOZE_START.search(back) or (card.card_type != "cloze" and CLOZE_START.search(front)):
        raise ValueError(f"第 {number} 条笔记只能在填空题面使用填空标记。")
    if card.card_type == "cloze":
        if cloze_numbers(front) != cloze_numbers(card.front):
            raise ValueError(f"第 {number} 条请保留原填空编号并填写完整答案，避免重导产生空卡。")
        back = back or reveal_cloze(front)
    return replace(card, front=front, back=back, original_sides=card.original_sides or card.note_key)


def apply_edits(cards, edits):
    """按最初生成的顺序应用变更，null 代表本次不导出。"""
    if not isinstance(edits, dict) or not edits.keys() <= {str(i) for i in range(len(cards))}:
        raise ValueError("笔记序号无效，请重新生成。")
    result, seen = [], {}
    for i, card in enumerate(cards):
        key = str(i)
        if key in edits:
            if edits[key] is None:
                continue
            card = _revise(card, edits[key], i + 1)
        if card.note_key in seen:
            raise ValueError(f"第 {i + 1} 条与第 {seen[card.note_key]} 条重复，请修改或排除一条。")
        seen[card.note_key] = i + 1
        result.append(card)
    if not result:
        raise ValueError("请至少保留一条笔记。")
    return result
