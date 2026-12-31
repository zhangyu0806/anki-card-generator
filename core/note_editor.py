"""编辑原始生成结果，保留每条笔记的类型、来源和导入身份。"""

from collections import Counter
from dataclasses import replace

from .anki_exporter import assign_note_ids
from .card_generator import AnkiCard
from .cloze import (CLOZE_START, cloze_answer_groups, cloze_layout, cloze_numbers, cloze_reading_front,
                    moved_cloze_answers, previous_blank_fronts, reveal_cloze, review_cloze, single_blank_change)
from .package_index import cloze_prompt, fingerprint
from .plain_text import field_text, has_surrogate
from .qa import single_cloze_prompt, split_qa


class NoteEditError(ValueError):
    """标明原始笔记下标和需要修正的输入框。"""
    def __init__(self, message, index, field="front", *, duplicate_index=None):
        super().__init__(message)
        self.index = index
        self.field = field
        self.duplicate_index = duplicate_index


class BlankBaseError(NoteEditError):
    """旧填空编号未能核实。允许用户选择先排除这些笔记，其余编辑仍需完整匹配。"""
    def __init__(self, message, indices):
        super().__init__(message, indices[0])
        self.indices = indices


def editable_note(card):
    back = card.back
    if card.card_type == "cloze" and back == reveal_cloze(card.front):
        back = ""
    note = {"type": card.card_type, "front": card.front, "back": back, "source": card.display_source}
    # 章名本身可能是填空答案，仅在明确打开答案编辑器时提供。
    note["source_index"] = card.source_index
    note["headings"] = [tag for tag in card.tags if tag and tag != "未知章节"]
    if card.card_type == "cloze":
        note["cloze_count"] = len(cloze_numbers(card.front))
    return note


def blank_alternatives(cards, matched, limit, automatic=None):
    """不占用另一条显式填空。若对照更新后只剩另一组完整匹配，还能核对之前选过的旧稿。"""
    occupied = {card.note_key for card in cards}
    for i, card in enumerate(cards):
        if limit and i >= limit:
            break
        if not card.automatic_blanks:
            continue
        current = automatic.get(i) if automatic and card.kept_blank_numbers else None
        if not current and (i in matched or card.kept_blank_numbers):
            continue
        fronts = [front for front in dict.fromkeys(previous_blank_fronts(current or card.front))
                  if (front, card.back) not in occupied]
        if fronts:
            if current and (current, card.back) not in occupied:
                fronts.append(current)
            yield i, fronts


def blank_comparisons(cards, alternatives, index, updates, choices):
    """在答案编辑器单独展示旧分组中的差异。不参与选卡、草稿、修订或下载。"""
    if not choices or not updates or not updates.cloze or not updates.verified_originals:
        return {}
    comparisons = {}
    for i, available in choices.items():
        card = cards[i]
        key = updates.questions[i]
        if (available or card.partial_page or card.has_transcript or key in index.by_cloze
                or updates.current[key] != 1 or key in updates.multiple_answers):
            continue
        # 空位、题干与某一种历史编号必须一致。同题多解或有别的分组时不展示猜测的答案。
        prompts = {cloze_prompt(front) for front in alternatives.get(i, ())} & index.by_cloze.keys()
        prompts.update(index.regrouped_prompts(card.front))
        if len(prompts) != 1:
            continue
        prompt = prompts.pop()
        guid = index.by_cloze[prompt]
        # 保留上限之外和同表其他批次的占用关系，避免只显示一条时误认是唯一的旧卡。
        if (not guid or guid in index.partial_pages or guid in index.pdf_sources
                or updates.current[prompt] or prompt in updates.multiple_answers):
            continue
        if guid in comparisons:
            comparisons[guid] = None
            continue
        comparisons[guid] = None
        old = updates.verified_originals.get(guid)
        if not old or index.exact(old) != guid:
            continue
        if editable_note(card)["back"] != editable_note(old)["back"]:
            continue
        if diff := single_blank_change(old.front, card.front):
            comparisons[guid] = (i, dict(diff, source=old.display_source))
    return dict(pair for pair in comparisons.values() if pair)


def restore_blank_bases(cards, alternatives, edits, bases):
    """恢复编辑前的下划线编号。只接受由本次原题重算出的整条旧题面。"""
    error = "无法核对草稿中的旧填空编号，请重新检查原材料、旧版对照和草稿。"
    if not isinstance(bases, dict) or not isinstance(edits, dict) or not bases.keys() <= edits.keys():
        raise ValueError(error)
    # 本页换了对照后，原包可能已经按相同编号匹配。无需再改动原题。
    pending = set(bases)
    for i, card in enumerate(cards):
        if card.kept_blank_numbers and bases.get(str(i)) == card.front:
            pending.discard(str(i))
    originals = list(cards)
    for i, fronts in alternatives.items():
        key = str(i)
        if key not in pending:
            continue
        front = bases[key]
        if front not in fronts or edits[key] is None:
            continue
        originals[i] = replace(cards[i], front=front, prior_blank_front=front)
        pending.remove(key)
    if pending:
        indices = [i for i in range(len(cards)) if str(i) in pending]
        if len(indices) == len(pending):
            raise BlankBaseError(error, indices)
        raise ValueError(error)
    return originals


def confirmed_cloze_bases(cards, revisions, previous, *versions, corrections=()):
    """只接受同一旧标识完整匹配过的题答作为编号依据。"""
    bases = {}
    # 原稿换号后还改过答案时，整组摘要无法确认换号，仍可用完整修订稿核实。
    for i in revisions:
        if cards[i].card_type != "cloze":
            continue
        guid = cards[i].anki_identity[1]
        if i in corrections and (old := revisions[i]):
            # 旧稿明确写了编号或通过了旧包核对，且本次原题已确认换号。允许一次改回编号并订正答案。
            # 不能用这一题的旧稿帮助另一种题干、提示或分组通过校验。
            edit = versions[0].get(str(i)) if versions and isinstance(versions[0], dict) else None
            front = edit.get("front") if isinstance(edit, dict) else None
            back = edit.get("back") if isinstance(edit, dict) else None
            extra = corrections[i]
            if (isinstance(front, str) and previous.exact(old) == guid
                    and (not extra or (isinstance(back, str) and field_text(back).strip() == extra))
                    and cloze_layout(field_text(front).strip()) == cloze_layout(old.front)):
                bases[i] = old.front
                continue
        for version in versions:
            edit = version.get(str(i)) if isinstance(version, dict) else None
            if not isinstance(edit, dict) or set(edit) != {"front", "back"}:
                continue
            if not all(isinstance(value, str) and not has_surrogate(value) for value in edit.values()):
                continue
            front, back = (field_text(edit[key]).strip() for key in ("front", "back"))
            if previous.find_note("cloze", (front, back or reveal_cloze(front))) == guid:
                bases[i] = front
                break
    return bases


def check_cloze_assignment(before, after, index):
    if moved_cloze_answers(before, after):
        label = f"第 {index + 1} 条" if index is not None else "当前"
        raise NoteEditError(f"{label}笔记的填空答案换了编号，复习记录可能对应到其他答案。"
                            "请保留答案原来的编号，调整语序时连同标记一起移动。", index)


def _revise(card, edit, index=None, *, cloze_bases=None):
    label = f"第 {index + 1} 条" if index is not None else "当前"
    if (not isinstance(edit, dict) or set(edit) != {"front", "back"}
            or not all(isinstance(value, str) for value in edit.values())):
        raise NoteEditError(f"{label}笔记的编辑格式无效。", index)
    front, back = (field_text(edit[key]).strip() for key in ("front", "back"))
    if has_surrogate(front) or has_surrogate(back):
        raise NoteEditError(f"{label}笔记的字符不完整，请检查题面和答案。", index,
                            "front" if has_surrogate(front) else "back")
    if not front:
        raise NoteEditError(f"{label}笔记的题面不能为空。", index)
    if card.card_type != "cloze" and not back:
        raise NoteEditError(f"{label}笔记的答案不能为空。", index, "back")
    if card.card_type != "cloze" and CLOZE_START.search(front):
        raise NoteEditError(f"{label}笔记只能在填空题面使用填空标记。", index)
    if CLOZE_START.search(back):
        raise NoteEditError(f"{label}笔记只能在填空题面使用填空标记。", index, "back")
    if card.card_type == "cloze":
        numbers = cloze_numbers(front)
        if not numbers or numbers != cloze_numbers(card.front):
            raise NoteEditError(f"{label}笔记请保留原填空编号，检查每处是否使用半角双花括号并填写完整答案。", index)
        if len(numbers) > 1:
            before = (cloze_bases or {}).get(index, card.front)
            check_cloze_assignment(before, front, index)
        try:
            pair = split_qa(single_cloze_prompt(front))
        except ValueError as error:
            raise NoteEditError(f"{label}笔记，{error}", index) from error
        if pair and CLOZE_START.search(pair[0]):
            raise NoteEditError(f"{label}笔记请将填空后的答案或解析移至补充说明，避免出现在题面。", index)
        back = back or reveal_cloze(front)
    return replace(card, front=front, back=back, original_sides=card.original_sides or card.note_key)


def review_side(data):
    """按当前草稿试看一张卡片。只在主动翻面时返回答案。"""
    if not isinstance(data, dict) or data.get("type") not in ("qa", "concept", "cloze"):
        raise ValueError("请选择要试看的笔记。")
    position = data.get("position", 0)
    original = data.get("original_front")
    if type(position) is not int or not isinstance(original, str):
        raise ValueError("请检查笔记和复习序号。")
    card = _revise(AnkiCard(original, "", data["type"], [], ""), data.get("edit"))
    return card_side(card, position, data.get("bidirectional") is True, data.get("reveal") is True)


def card_side(card, position, bidirectional, reveal):
    """编辑器草稿和成品包共用同一套翻面规则。"""
    cloze = card.card_type == "cloze"
    numbers = sorted(cloze_numbers(card.front)) if cloze else []
    count = len(numbers) if cloze else (2 if bidirectional else 1)
    if not 0 <= position < count:
        raise ValueError("复习序号超出范围。")
    if cloze:
        number = numbers[position]
        label = f"填空 c{number}"
        question = review_cloze(card.front, number)
    else:
        label = "反向" if position else "正向"
        question = card.back if position else card.front
    result = {"count": count, "label": label, "question": question}
    if reveal:
        result["answer"] = card.front if position and not cloze else card.plain_sides()[1]
    return result


def _answer_key(guid, old):
    # 前半只用于识别已经导入且整条命中同一旧卡的成品。要改答仍须核对后半和补充原稿。
    return fingerprint(("qa", guid)) + fingerprint((guid, old.note_key))


def draft_answer_key(original, old, index, guid):
    """只记同题手改后完整命中的旧答。摘要随草稿恢复，不能凭它单独改写旧卡。"""
    if (old and original.card_type == old.card_type == "qa" and old.front == original.front
            and old.back != original.back and guid not in index.concept_guids and index.exact(old) == guid):
        return _answer_key(guid, old)


def original_answer_key(card, index):
    """即使本包只有一个词义，换包时也可能只剩另一个同题旧答。"""
    if card.card_type == "qa":
        guid = index.exact(card)
        if guid and guid not in index.concept_guids and card.anki_identity[1] == guid:
            return _answer_key(guid, card)


def _valid_answer_key(key):
    return isinstance(key, str) and len(key) == 128 and all(c in "0123456789abcdef" for c in key)


def check_answer_targets(originals, cards, indices, index, checks, matched, prior_edits, answer_bases):
    """在成品匹配后复核草稿的去向。核对键只能阻止错配，不参与分配标识。"""
    error = ("无法核实草稿对应的同题旧答。请重选当时的旧包或累计对照。"
             "暂不处理可取消导出本条，确需新增时请选择另存。")
    if not isinstance(checks, dict) or not checks or not checks.keys() <= {str(i) for i in indices}:
        raise ValueError(error)
    for i, card in zip(indices, cards):
        if str(i) not in checks:
            continue
        key = checks[str(i)]
        if _valid_answer_key(key) and card.card_type == "qa" and i in matched:
            guid = card.anki_identity[1]
            # 成品已经完整命中指定卡，无需再改答。修订则必须有同一标识下的完整旧题答。
            if index.exact(card) == guid and key[:64] == fingerprint(("qa", guid)):
                continue
            original = originals[i]
            if index.exact(original) == guid and _answer_key(guid, original) == key:
                continue
            if prior_edits.get(i) == guid and draft_answer_key(original, answer_bases.get(guid), index, guid) == key:
                continue
        raise NoteEditError(error, i, "back")


def _repaired_cloze(card, old, base):
    # 已核实旧稿且确实把错位答案放回原编号，才沿用纠错流程。未动的其他空不能作证。
    if not old or base != old.front or not card.original_sides:
        return False
    before, source, after = (cloze_answer_groups(cloze_reading_front(front))
                             for front in (base, card.original_sides[0], card.front))
    return any(len(numbers) == 1 and numbers == after.get(key)
               and len(source.get(key, ())) == 1 and source[key] != numbers
               for key, numbers in before.items())


def pending_answer_reviews(cards, indices, index, updates, reviews, cloze_bases):
    """只复核当前要导出的草稿中，仅凭同题或同一填空布局匹配的修订。"""
    requested = [(i, card) for i, card in zip(indices, cards)
                 if i in updates.revised and str(i) in reviews and card.card_type in {"qa", "cloze"}]
    if not requested:
        return {}
    # 同一标识可能已经修订过。确认只对当前旧内容和本次成品有效，不能据此指定匹配。
    # 旧文本、表格和 PDF 也有同一套题答摘要，只有卡包另带 entries 记录。
    previous = {guid: sides for (_, sides), guid in index.by_note.items()}
    pending = {}
    for i, card in requested:
        if card.card_type == "cloze" and _repaired_cloze(card, updates.revised[i], cloze_bases.get(i)):
            continue
        guid = card.anki_identity[1]
        check = fingerprint(("draft_review", guid, previous[guid], card.note_key))
        if reviews[str(i)] != check:
            pending[i] = check
    return pending


def _verified_answers(index, updates):
    """只认用户补充、完整命中旧包的问答。草稿中的摘要不能独立确定旧卡。"""
    if not updates or not updates.qa or updates.table_batch:
        return
    for guid, old in updates.verified_originals.items():
        if old.card_type == "qa" and guid not in index.concept_guids:
            yield _answer_key(guid, old), guid, old


def original_answer_groups(cards, index, updates, unmerged):
    """同题多答只在编辑器里列一次，不能按旧页码或材料顺序替用户选择。"""
    rows = {i: cards[i].front for i in sorted(updates.answer_conflicts) if cards[i].card_type == "qa"}
    groups = {front: [] for front in rows.values()}
    if not groups:
        return []
    for key, guid, old in _verified_answers(index, updates):
        if old.front in groups:
            groups[old.front].append(dict(back=old.back, key=key, page=index.partial_pages.get(guid)))
    totals = Counter(prompt for _, kind, _, prompt in index.entries if kind == "qa")
    positions = {}
    result = []
    for front, choices in groups.items():
        if choices:
            positions[front] = len(result)
            result.append(dict(count=totals[fingerprint(front)], choices=choices))
    for i, front in rows.items():
        if front in positions:
            unmerged[str(i)]["original_group"] = positions[front]
    return result


def selected_old_answers(originals, cards, indices, index, updates, links, separate, prior_edits):
    """用当前旧包和补充稿重新核实每项手选，再由整批成品匹配检查是否重复占用。"""
    invalid = "无法核对所选旧答案。请重选对应的旧包和补充原稿，或在编辑器里取消沿用。"
    if not isinstance(links, dict) or not links or not links.keys() <= {str(i) for i in indices}:
        raise ValueError(invalid)
    choices = {key: (guid, old) for key, guid, old in _verified_answers(index, updates)}
    available = updates.answer_conflicts if updates else set()
    taken = {guid: i for i, guid in prior_edits.items()}
    selected = {}
    for i, card in zip(indices, cards):
        if str(i) not in links:
            continue
        key = links[str(i)]
        if not _valid_answer_key(key) or i in separate or card.card_type != "qa" or card.front != originals[i].front:
            raise NoteEditError(invalid, i, "answer_link")
        if (exact := index.exact(card)) and key[:64] == fingerprint(("qa", exact)):
            # 已切换为刚导入的成品包。无需再持有旧稿，不能凭这一项更新任何答案。
            continue
        if key not in choices:
            raise NoteEditError(invalid, i, "answer_link")
        guid, old = choices[key]
        # 单一旧答只可沿用本次已经核实的目标，不用草稿键跨题另选旧卡。
        if i not in available and updates.revised.get(i) is not old:
            raise NoteEditError(invalid, i, "answer_link")
        if card.front != old.front or prior_edits.get(i, guid) != guid:
            raise NoteEditError("所选旧答与本次原题、题面或已核对的旧卡不符。请重新选择。", i, "answer_link")
        if not updates.can_revise_page(i, card, index, guid):
            page = index.partial_pages.get(guid)
            reason = f"旧第 {page} 页或文件名" if page else "旧题来源"
            raise NoteEditError(f"无法核实所选旧答的{reason}。请核对文件、选齐并补录漏页，或先排除本题。",
                                i, "answer_link")
        if guid in taken and taken[guid] != i:
            other = taken[guid]
            raise NoteEditError(f"第 {other + 1} 条和第 {i + 1} 条选中了同一张旧卡。请核对两条笔记。",
                                i, "answer_link", duplicate_index=other)
        taken[guid] = i
        selected[i] = guid
    return selected


def matched_edit_ids(originals, indices, edits, index, *, cloze_fronts=None, answer_bases=None, restored=False,
                     cloze_bases=None, separate=()):
    """已应用的版本必须完整匹配。刚恢复的草稿可能尚未导入，只采用唯一的完整匹配。"""
    error = "上次编辑的内容与当前对照不符，请重新生成后再修改。"
    if not isinstance(edits, dict) or not edits.keys() <= {str(i) for i in indices}:
        raise ValueError(error)
    matched, used = {}, {}
    for key, edit in edits.items():
        i = int(key)
        try:
            prior = _revise(originals[i], edit, i, cloze_bases=cloze_bases)
            guid = index.exact(prior)
        except NoteEditError:
            if restored:  # 恢复后才改对的旧稿不能作为匹配依据。
                continue
            raise
        if not guid:
            if not restored:
                raise ValueError(error)
            continue
        # 另存仍须核对旧稿，但不占用旧标识。若成品又与旧卡完全一致，后续会优先匹配成品。
        if i in separate:
            continue
        if guid in used:
            other = used[guid]
            if not restored:
                raise NoteEditError(f"第 {other + 1} 条和第 {i + 1} 条曾匹配同一张旧卡，"
                                    "不能同时沿用它的复习记录。请将需要独立保留的笔记勾选为另存，或取消其中一条的导出。",
                                    i, "separate", duplicate_index=other)
            matched.pop(other, None)
            continue
        used[guid] = i
        matched[i] = guid
        if cloze_fronts is not None and prior.card_type == "cloze":
            cloze_fronts[guid] = prior.front
        if answer_bases is not None and prior.card_type == "qa":
            answer_bases[guid] = prior
    return matched


def apply_edits(cards, edits, *, bidirectional=False, cloze_bases=None):
    """按最初生成的顺序应用变更，null 代表本次不导出。"""
    if not isinstance(edits, dict) or not edits.keys() <= {str(i) for i in range(len(cards))}:
        raise ValueError("笔记序号无效，请重新生成。")
    result, seen = [], {}
    identities = assign_note_ids(cards, bidirectional)
    for i, card in enumerate(cards):
        identity = identities[card.note_key]
        key = str(i)
        if key in edits:
            if edits[key] is None:
                continue
            card = _revise(card, edits[key], i, cloze_bases=cloze_bases)
        if card.note_key in seen:
            first = seen[card.note_key]
            # 若较早的一条被改成了原本就有的题，回到被修改的那一条。
            target = i if key in edits else first
            other = first if target == i else i
            field = "back" if cards[target].front == card.front else "front"
            raise NoteEditError(f"第 {i + 1} 条与第 {first + 1} 条重复，请修改或排除一条。",
                                target, field, duplicate_index=other)
        seen[card.note_key] = i
        result.append(replace(card, anki_identity=identity))
    if not result:
        raise ValueError("请至少保留一条笔记。")
    return result
