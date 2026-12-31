"""本工具 APKG 中的对照索引。只记录已导出的笔记，不附上原文、草稿或个人库信息。"""

import bz2
import hashlib
import json
import re
import unicodedata
from collections import Counter
from functools import lru_cache
from itertools import combinations, islice, product
from pathlib import Path
from zipfile import BadZipFile, ZIP_STORED, ZipFile

from .cloze import (cloze_answer_groups, cloze_answer_variants, cloze_layout, cloze_pair_layout_variants,
                    cloze_spacing_details, cloze_unit_layout,
                    cloze_unit_spacing_variants, distinct_layouts, layout_aliases, layout_front, legacy_code_fronts,
                    legacy_quantity_fronts, legacy_reading_fronts, mixed_decimal_forms, previous_blank_fronts,
                    printed_reading_forms, prior_layout_fronts, prior_unit_blanks, reveal_cloze,
                    single_printed_forms, single_reading_forms)
from .page_checks import (SCAN_FRAGMENTS, meter_unit, reading_variants, revision_variants, scan_fragment,
                          scan_model_codes, scan_model_prompts, scan_prompt_variant, scan_reading_candidates,
                          short_meter_prompt, short_meter_reading, tolerance_count, unit_variants)


INDEX_FILE = "anki-card-generator.index.json"
FORMAT = "anki-card-generator/index-v1"
PARTIAL_FORMAT = "anki-card-generator/partial-v1"
REFERENCE_FORMAT = "anki-card-generator/reference-v1"
SCOPES = {"changes": "增量", "limited": "限量", "selection": "筛选", "pages": "选页", "rows": "表格分批",
          "lines": "问答分批", "subset": "未覆盖全部旧笔记的"}
# 旧包没有记录是否用过旧版对照。不能从题数、文件名或范围推测是首次制卡。
_INITIAL_SCOPES = {"limited", "selection", "pages", "rows", "lines"}
MAX_INDEX_BYTES = 32 * 1024 * 1024
# 仅累计对照可压缩。限制磁盘大小和解压后的 JSON 大小，APKG 索引上限保持不变。
_MAX_REFERENCE_JSON = 64 * 1024 * 1024
_DIGEST = re.compile(r"[0-9a-f]{64}")


def fingerprint(value):
    raw = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def pdf_name_key(name):
    """只核对卡面来源中可见的文件名，忽略路径和 Unicode 组合形式。"""
    return fingerprint(unicodedata.normalize("NFC", Path(name.replace("\\", "/")).name))


def cloze_prompt(front):
    # 区别于旧包缺少摘要，空字符串表示已核对但没有固定文字。
    layout = cloze_layout(front)
    return fingerprint(layout) if layout else ""


def blank_layout_key(layout):
    """忽略编号和答案，保留所有固定文字与空位边界。下划线题不可能带提示。"""
    if layout and len(layout) >= 5 and all(not hint for _, hint in layout[1::2]):
        return fingerprint(layout[::2])
    return ""


# 5 空共有 52 种首次出现顺序合法的分组。更长的旧题只尝试一处答案变动，不枚举所有分区。
_FULL_BLANK_GROUPS = 5
_SINGLE_BLANK_GROUPS = 32
_MAX_GROUP_TEXT = 4096


def _blank_groupings(labels):
    if len(labels) <= _FULL_BLANK_GROUPS:
        def extend(group, highest):
            if len(group) == len(labels):
                if group != labels:
                    yield group
                return
            for n in range(1, highest + 2):
                yield from extend(group + [str(n)], max(highest, n))

        yield from extend(["1"], 1)
        return
    # 下划线按首次出现顺序从 1 编号。移走第一处时，后续完全没改的答案也可能连带换号。
    groups = Counter(labels)
    targets = [*groups, None]  # None 表示拆出独立一组。
    seen = {tuple(labels)}
    for i, current in enumerate(labels):
        for target in targets:
            if current == target or (target is None and groups[current] == 1):
                continue
            numbers = {}
            changed = labels.copy()
            changed[i] = target
            variant = tuple(str(numbers.setdefault(label, len(numbers) + 1)) for label in changed)
            if variant not in seen:
                seen.add(variant)
                yield variant


@lru_cache(maxsize=4)
def _blank_variants(labels):
    """仅复用编号排列，不缓存题干、答案、索引或匹配结论。"""
    if not 2 <= len(labels) <= _SINGLE_BLANK_GROUPS:
        return ()
    # 32 处独立空有 496 种两空合并。共享不可变的编号与空提示，每条题仍用自己的固定文字核对。
    items = {str(i): (str(i), "") for i in range(1, len(labels) + 1)}
    return tuple(tuple(items[n] for n in group) for group in _blank_groupings(list(labels)))


def _assignment_key(items, guid):
    return fingerprint([guid, [(a, len(labels)) for a, labels in items]])


def _assignment_labels(items, guid):
    return fingerprint([guid, [(a, sorted(labels)) for a, labels in items]])


def _assignment_pair(items, guid):
    """至少两种答案才能核对。多编号题中同号的两种答案也可能一起被移到另一张卡。"""
    if len(items) < 2:
        return None
    return [_assignment_key(items, guid), _assignment_labels(items, guid)]


def assignment_fronts(front, readings, guid, checks, subset_count, full_key):
    """只根据已有的双答案摘要识别旧稿里并列的等价写法，不推断它们的编号。"""
    slots = front.count("{{c")
    # 短题先给其他答案各预留一空。长题若每个空各有一种答案，旧版有一整组及每种答案的一对邻居，
    # 不必再尝试同一答案占多个编号。其余长题只查两种写法合计最多占三个编号的情况。
    distinct_slots = (3 <= slots <= 8 and subset_count == slots
                      or 9 <= slots <= 28 and not subset_count and len(checks) == slots + 1)
    if distinct_slots:
        limit = 2
    else:
        limit = slots - max(0, subset_count - 2) if slots <= 8 else 3
    # 一条带符号的小数可有 26 种常见旧写法，核对同题并列写法需 325 对。上限仍按空数线性增长。
    remaining = max(2048, slots * 384) if distinct_slots else 2048

    def coexist(forms):
        nonlocal remaining
        forms = sorted(forms)
        for total in range(2, limit + 1):
            for left, right in combinations(forms, 2):
                for size in range(1, total):
                    if not remaining:
                        return True  # 超限后继续按原写法比较，不再尝试旧版的其他间隔。
                    remaining -= 1
                    if fingerprint([guid, [(left, size), (right, total - size)]]) in checks:
                        return True
        return False

    # 长题只收录排序相邻的两项。旧稿中同值异写的两项未必相邻，不能因未找到该对，
    # 就把未改的一项当作另一项换号。先看原样或中间版本能否核实除一处外的全部编号。
    if distinct_slots and slots > 8 and readings == front and len(front) <= 4096:
        for candidate in prior_layout_fronts(front):
            if compare_cloze_pairs(candidate, guid, checks, literal=True) is False:
                yield candidate, True
                return

    distinct = distinct_layouts(front, coexist)

    def comparable(text):
        if distinct:
            return layout_front(text, distinct), True
        return text, False

    yield comparable(readings)
    yield comparable(front)
    yield front, True
    for old in legacy_reading_fronts(front, coexist):
        yield comparable(old)

    def complete(candidate):
        assignment = cloze_assignment(candidate, guid, literal=True)
        return assignment and assignment[0] == full_key

    for variants in (legacy_quantity_fronts, legacy_code_fronts):
        for old in variants(front, coexist, complete):
            yield old, True


def unverified_layout_hint(front, guid, checks):
    """新稿并列两种写法，旧摘要可能只记录了折叠后的写法，不能证明两种写法的编号归属。"""
    return next((hint for items, hint in layout_aliases(front) if _assignment_key(items, guid) not in checks), "")


def incompatible_repeats(front, guid, checks, subset_count, *, literal=False, pair_keys=None):
    """已按空位匹配。两种答案若只增减重复空，旧编号应是现有编号的子集或超集。"""
    slots = front.count("{{c")
    if not 3 <= slots <= 28 or len(front) > 4096:
        return False
    groups = cloze_answer_groups(front, literal=literal)
    numbers = set().union(*groups.values())

    def compatible(labels, size):
        # 固定遍历顺序，避免长题在核对上限附近因集合的迭代顺序而得出不同结果。
        if size <= len(labels):
            yield from combinations(sorted(labels), size)
        else:
            for extra in combinations(sorted(numbers - labels), size - len(labels)):
                yield labels.union(extra)

    # 只比对本题已有的两种答案。先核对旧版的编号个数，再核对所有未换号的可能。
    # 例如 甲2、乙5、甲9 改为 甲2、乙5、丙9 可通过，改为 乙2、甲5、丙9 则不能。
    # 每个略去一种答案的旧组合至少对应一种不同答案，其他答案也各占一空。
    budget = slots - max(0, subset_count - 2)
    limit = min(budget - 1, len(numbers))

    def sizes(labels):
        if slots <= 8:
            return range(1, limit + 1)
        # 长题只核对每种答案增减一个编号的情况，单侧至多 27 种可能。
        return range(max(1, len(labels) - 1), min(limit, len(labels) + 1) + 1)

    remaining = 2048
    for (a, left), (b, right) in combinations(sorted(groups.items()), 2):
        for m, n in product(sizes(left), sizes(right)):
            if m + n > budget:
                continue
            if slots <= 8 and m == len(left) and n == len(right) and len(left | right) > 1:
                continue  # 短题编号数不变的多编号组合已核对，长题只核对了近邻。
            # 只缓存答案和次数的查找键。编号归属、兼容性和剩余核对次数仍须逐一重算。
            key = (guid, a, m, b, n)
            digest = pair_keys.get(key) if pair_keys is not None else None
            if digest is None:
                digest = fingerprint([guid, [(a, m), (b, n)]])
                if pair_keys is not None and len(pair_keys) < 4096:
                    pair_keys[key] = digest
            expected = checks.get(digest)
            if expected:
                for x, y in product(compatible(left, m), compatible(right, n)):
                    if slots > 8:
                        # 不能把未核完当作换号。耗尽预算时保留原来的待核对提示。
                        if not remaining:
                            return False
                        remaining -= 1
                    if _assignment_labels(((a, x), (b, y)), guid) == expected:
                        break
                else:
                    return True
                break
    return False


def _assignment_groups(front, literal=False):
    groups = cloze_answer_groups(front, literal=literal)
    # 整题只有一个编号时不需要换号检查，也不为它写入任何分组摘要。
    if len({n for labels in groups.values() for n in labels}) < 2:
        return {}
    return groups


def cloze_assignment(front, guid, *, literal=False):
    return _assignment_pair(sorted(_assignment_groups(front, literal).items()), guid)


def cloze_subsets(front, guid, *, literal=False):
    """每次略去一种答案。其余答案若仍能整组核对，可识别换号与改答同时发生的情况。"""
    groups = _assignment_groups(front, literal)
    if not 3 <= len(groups) <= 8:
        return {}
    items = sorted(groups.items())
    return dict(pair for i in range(len(items))
                if (pair := _assignment_pair(items[:i] + items[i + 1:], guid)))


def cloze_pairs(front, guid, *, literal=False):
    """同时修改多空时，剩下任意两种答案也可核对。三种答案的两两组合已在 cloze_subsets。"""
    groups = _assignment_groups(front, literal)
    if not 4 <= len(groups) <= 8:
        return {}
    return dict(pair for items in combinations(sorted(groups.items()), 2)
                if (pair := _assignment_pair(items, guid)))


def _neighbors(groups, *, checking=False):
    """按答案排序并首尾相接。单独改答后，原来相邻的两项之间最多插入一个新答案。"""
    items = sorted(groups.items())
    for i, item in enumerate(items):
        for distance in ((1, 2) if checking else (1,)):
            yield sorted((item, items[(i + distance) % len(items)]))


def cloze_neighbors(front, guid):
    """长题沿用最多 28 对的索引。每种答案与左右邻居核对，无需保存所有两两组合。"""
    groups = _assignment_groups(front)
    if not 9 <= len(groups) <= 28:
        return {}
    return dict(pair for items in _neighbors(groups) if (pair := _assignment_pair(items, guid)))


def _reading_pairs(front, forms, printed):
    for (left, a), (right, b) in combinations(forms.items(), 2):
        # 常规写法每两空最多 64 对，长题每两空最多 16 对。
        yield left, right, product(a, b)
    if not printed:
        return
    # 仅在整题排版无法核实时检查混排小数。每题最多追加核对 2048 对，不枚举整道题的写法。
    remaining = 2048
    for variants in mixed_decimal_forms(front):
        for (left, a), (right, b) in combinations(variants.items(), 2):
            if left not in forms or right not in forms:
                continue
            yield left, right, islice(product(a, b), remaining)
            remaining -= len(a) * len(b)
            if remaining <= 0:
                return


def compare_legacy_readings(front, guid, checks, *, neighbors=None, printed=False):
    """只认能逐对核实的换号循环。所有空都能确认原编号才可单独解除提醒。"""
    slots = front.count("{{c")
    long_note = slots > 8
    if long_note:
        # 长题只看完整的相邻组合，且每空须有自己的答案和编号。
        if not neighbors or len(neighbors) != slots:
            return None
        checks = neighbors
    forms = dict(single_reading_forms(front))
    if printed:
        words = dict(single_printed_forms(front))
        if any(len(variants) > 1 for variants in words.values()):
            forms.update(words)
    if len(forms) < 2 or (long_note and len(forms) != slots):
        return None
    previous = {label: set() for label in forms}
    spellings = {}
    pending = []
    for left, right, pairs in _reading_pairs(front, forms, printed):
        for x, y in pairs:
            if x == y:
                continue
            group = _assignment_key(sorted(((x, {left}), (y, {right}))), guid)
            expected = checks.get(group)
            if not expected:
                continue
            if long_note and (spellings.setdefault(left, x) != x or spellings.setdefault(right, y) != y):
                return None
            if _assignment_labels(sorted(((x, {right}), (y, {left}))), guid) == expected:
                return True
            if _assignment_labels(sorted(((x, {left}), (y, {right}))), guid) == expected:
                previous[left].add(left)
                previous[right].add(right)
                continue
            pending.append((left, right, x, y, expected))

    # 优先从已核实的一端沿相邻组合继续查，避免材料乱序时每对都从头尝试所有编号。
    remaining = 2048
    while pending:
        pos = next((i for i, (a, b, *_) in enumerate(pending) if previous[a] or previous[b]), 0)
        left, right, x, y, expected = pending.pop(pos)
        first = previous[left] if long_note and previous[left] else forms
        second = previous[right] if long_note and previous[right] else forms
        for i, j in product(first, second):
            if i == j:
                continue
            if not remaining:
                return None
            remaining -= 1
            if _assignment_labels(sorted(((x, {i}), (y, {j}))), guid) == expected:
                previous[left].add(i)
                previous[right].add(j)
                break
        else:
            if long_note:
                return None
    if len(forms) == slots and all(old == {label} for label, old in previous.items()):
        return False
    # 甲→乙→丙→甲能确认换号。只有甲→乙→丙或某处有多种可能时，仍提示人工核对。
    moves = {label: next(iter(old)) for label, old in previous.items() if len(old) == 1 and label not in old}
    for start in moves:
        label = start
        seen = set()
        while label in moves:
            if label in seen:
                return True
            seen.add(label)
            label = moves[label]
    return None


def compare_cloze_pairs(front, guid, checks, *, literal=False):
    """返回已证实的换号、已排除的换号或证据不足（None）。不能用组合推断笔记身份。"""
    groups = _assignment_groups(front, literal)
    if not 2 <= len(groups) <= 28:
        return None
    candidates = (combinations(sorted(groups.items()), 2) if len(groups) <= 8
                  else _neighbors(groups, checking=True))
    confirmed = set()
    for items in candidates:
        pair = _assignment_pair(items, guid)
        if pair and pair[0] in checks:
            if checks[pair[0]] != pair[1]:
                return True
            confirmed.update(answer for answer, _ in items)
    # 每个已核实的「答案、编号」至少占用一处空。仅剩一空时不可能再跨号挪动。
    if front.count("{{c") - sum(len(groups[a]) for a in confirmed) <= 1:
        return False
    return None


def index_entry(card, guid):
    # 填空直接核对含完整编号的原题面，不能使用遮盖后的 CSV 题面。
    prompt = fingerprint(card.front) if card.card_type == "qa" else ""
    return [guid, card.card_type, fingerprint(card.note_key), prompt]


def unit_layout_digest(card):
    """多处空外读数只保存整题摘要，供重导时查重。不保存单空读数、单位或每处的间距。"""
    if card.card_type == "cloze" and len(card.front) + len(card.back) <= 1024:
        if layout := cloze_unit_layout(card.front, multiple=True):
            return fingerprint((layout, "" if card.back == reveal_cloze(card.front) else card.back))


def _encode_index(fmt, entries, bidirectional, modified, concept_prompts, scope=(), legacy_conflicts=(),
                  note_versions=None, no_previous=False, cloze_prompts=None, batch_edits=(), compact=False,
                  partial_pages=None, pdf_sources=None, cloze_assignments=None, cloze_subsets=None, cloze_pairs=None,
                  tolerance_counts=None, unit_layouts=None, blank_layouts=None):
    index = {"format": fmt, "bidirectional": bidirectional, "modified": modified, "notes": entries}
    # 空列表表示完整导出。旧工具的部分包和整包都没有这个字段。
    if fmt != REFERENCE_FORMAT:
        index["scope"] = list(scope)
        if no_previous and scope and set(scope) <= _INITIAL_SCOPES:
            index["no_previous"] = True
    # 新问答可能在后续批次出现。保留四列记录和旧版冲突标记，另存实际导出的概念题面摘要。
    if concept_prompts:
        index["concept_prompts"] = concept_prompts
    if cloze_prompts:
        # 累计对照重新打开时也按笔记顺序读取。修订后再追加一批，结果应与从历史包恢复一致。
        index["cloze_prompts"] = {row[0]: cloze_prompts[row[0]] for row in entries if row[0] in cloze_prompts}
    if blank_layouts:
        # 只写本包收录的分组核对依据。空串表示单空、有提示等不会与下划线多空相同的题。
        index["blank_layouts"] = {g: blank_layouts[g] for g, kind, *_ in entries
                                  if kind == "cloze" and g in blank_layouts}
    if cloze_assignments:
        index["cloze_assignments"] = {g: cloze_assignments[g] for g, kind, *_ in entries
                                      if kind == "cloze" and g in cloze_assignments}
    # 旧版的 cloze_subsets 最多八组，额外的两两核对单列，避免旧版拒读整个卡包。
    for key, checks in (("cloze_subsets", cloze_subsets), ("cloze_pairs", cloze_pairs)):
        if checks:
            index[key] = {g: checks[g] for g in index.get("cloze_assignments", {}) if g in checks}
    if tolerance_counts:
        # 仅限本索引收录的成品。只标明有几处读数带容差，不写入答案、单位或具体数值。
        index["tolerance_counts"] = {g: tolerance_counts[g] for g, *_ in entries if g in tolerance_counts}
    if unit_layouts:
        index["unit_layouts"] = {g: unit_layouts[g] for g, kind, *_ in entries if kind == "cloze" and g in unit_layouts}
    if partial_pages:
        # 只记录本索引中实际收录的题目页码，不保存原文件摘要或未选页内容。
        index["partial_pages"] = {row[0]: partial_pages[row[0]] for row in entries if row[0] in partial_pages}
    if pdf_sources:
        # 按收录顺序分组，每个可见文件名只写一份摘要，恢复的累计对照也能保持相同顺序。
        grouped = {}
        for guid, *_ in entries:
            if guid in pdf_sources:
                grouped.setdefault(pdf_sources[guid], []).append(guid)
        if grouped:
            index["pdf_sources"] = grouped
    if batch_edits:
        # 只标记本索引中的笔记。分批编辑时被排除的内容和旧标识不随分享包带出。
        index["batch_edits"] = [row[0] for row in entries if row[0] in batch_edits]
    if note_versions:
        index["note_versions"] = note_versions
    protected = set(legacy_conflicts).union(concept_prompts.values())
    conflicts = protected.intersection(row[3] for row in entries if row[1] == "qa")
    if conflicts:
        index["concept_conflicts"] = sorted(conflicts)
    content = json.dumps(index, separators=(",", ":")).encode("utf-8")
    if fmt == REFERENCE_FORMAT and (compact or len(content) > MAX_INDEX_BYTES):
        if len(content) <= _MAX_REFERENCE_JSON:
            packed = bz2.compress(content, compresslevel=2)
            if len(packed) < len(content):
                content = packed
        if len(content) > MAX_INDEX_BYTES:
            raise ValueError("累计对照超过容量（文件 32 MB、展开后 64 MB）。请保留原对照，"
                             "将新题另建独立牌组并单独保存对照。")
    elif len(content) > MAX_INDEX_BYTES:
        raise ValueError("对照索引超过 32 MB，请按牌组分批处理。")
    return content


def write_index(archive, entries, bidirectional, modified, concept_prompts=None, scope=(), *,
                note_versions=None, no_previous=False, cloze_prompts=None, batch_edits=(), partial_pages=None,
                pdf_sources=None, cloze_assignments=None, cloze_subsets=None, cloze_pairs=None,
                tolerance_counts=None, unit_layouts=None, blank_layouts=None):
    # 部分卡包使用独立格式标记，让旧版读取器也不会把它当成完整对照。
    content = _encode_index(PARTIAL_FORMAT if scope else FORMAT, entries, bidirectional,
                            modified, concept_prompts or {}, scope, note_versions=note_versions,
                            no_previous=no_previous, cloze_prompts=cloze_prompts, batch_edits=batch_edits,
                            partial_pages=partial_pages, pdf_sources=pdf_sources, cloze_assignments=cloze_assignments,
                            cloze_subsets=cloze_subsets, cloze_pairs=cloze_pairs, tolerance_counts=tolerance_counts,
                            unit_layouts=unit_layouts, blank_layouts=blank_layouts)
    archive.writestr(INDEX_FILE, content, compress_type=ZIP_STORED)


def _update_pdf_location(guid, pages, sources, new_pages, new_sources):
    """仅更新私用对照。单份 PDF 的共享包没有文件名，不能抹去历史中已知的来源。"""
    if not new_pages or guid not in new_pages:
        pages.pop(guid, None)
        sources.pop(guid, None)
        return
    pages[guid] = new_pages[guid]
    if new_sources and guid in new_sources:
        sources[guid] = new_sources[guid]


def write_reference(path, previous, entries, bidirectional, modified, concept_prompts, *,
                    note_versions=None, cloze_prompts=None, batch_edits=(), partial_pages=None, pdf_sources=None,
                    cloze_assignments=None, cloze_subsets=None, cloze_pairs=None, tolerance_counts=None,
                    unit_layouts=None, blank_layouts=None):
    """按标识替换已修订记录。只从旧索引和本次实际打包的笔记生成，单独保存。"""
    merged = {}
    prompts = {}
    clozes = {}
    assignments = {}
    checks = {}
    pairs = {}
    versions = {}
    legacy = set()
    edited = set()
    pages = {}
    sources = {}
    counts = {}
    layouts = {}
    shapes = {}
    if previous is not None:
        counts.update(previous.tolerance_counts)
        layouts.update(previous.unit_layouts)
        shapes.update(previous.blank_layouts)
        pages.update(previous.partial_pages)
        sources.update(previous.pdf_sources)
        edited.update(previous.batch_edits)
        merged.update((row[0], row) for row in previous.entries)
        prompts.update(previous.concept_prompts)
        clozes.update(previous.cloze_prompts)
        assignments.update(previous.cloze_assignments)
        checks.update(previous.cloze_subsets)
        pairs.update(previous.cloze_pairs)
        versions.update(previous.note_versions)
        legacy = previous.conflicts.difference(prompts.values())
        modified = max(previous.modified, modified)
        if all(row[1] == "cloze" for row in entries):
            bidirectional = previous.bidirectional
    for row in entries:
        if row[0] in merged and merged[row[0]][2] != row[2]:
            counts.pop(row[0], None)
            layouts.pop(row[0], None)
            shapes.pop(row[0], None)
            clozes.pop(row[0], None)
            assignments.pop(row[0], None)
            checks.pop(row[0], None)
            pairs.pop(row[0], None)
            edited.discard(row[0])
        merged[row[0]] = row
    edited.update(batch_edits)
    clozes.update(cloze_prompts or {})
    assignments.update(cloze_assignments or {})
    checks.update(cloze_subsets or {})
    pairs.update(cloze_pairs or {})
    counts.update(tolerance_counts or {})
    layouts.update(unit_layouts or {})
    shapes.update(blank_layouts or {})
    prompts.update(concept_prompts)
    for row in entries:
        versions.pop(row[0], None)
        _update_pdf_location(row[0], pages, sources, partial_pages, pdf_sources)
    versions.update(note_versions or {})
    content = _encode_index(REFERENCE_FORMAT, list(merged.values()), bidirectional, modified, prompts,
                            legacy_conflicts=legacy, note_versions=versions, cloze_prompts=clozes,
                            batch_edits=edited, compact=previous is not None and previous.compact,
                            partial_pages=pages, pdf_sources=sources, cloze_assignments=assignments,
                            cloze_subsets=checks, cloze_pairs=pairs, tolerance_counts=counts, unit_layouts=layouts,
                            blank_layouts=shapes)
    Path(path).write_bytes(content)
    return len(merged)


def _read_index(path):
    # 只读取本工具写入的不压缩索引。不解包文件，也不打开导入包中的数据库。
    try:
        with ZipFile(path) as archive:
            if INDEX_FILE not in archive.namelist():
                raise ValueError("旧卡包没有本工具的重导索引，请改用首次制卡的原材料。")
            info = archive.getinfo(INDEX_FILE)
            if (archive.namelist().count(INDEX_FILE) != 1 or "collection.anki2" not in archive.namelist()
                    or info.compress_type != ZIP_STORED or info.file_size != info.compress_size
                    or info.file_size > MAX_INDEX_BYTES or info.flag_bits & 1):
                raise ValueError("旧卡包索引异常或超过 32 MB，请改用首次制卡的原材料。")
            content = archive.read(info)
    except (OSError, BadZipFile, NotImplementedError, RuntimeError) as error:
        raise ValueError("无法读取旧卡包，请选择本工具生成的完整 APKG。") from error
    try:
        return json.loads(content.decode("utf-8"))
    except (ValueError, RecursionError) as error:
        raise ValueError("无法解析旧卡包索引，请重新选择文件。") from error


def _read_reference(path):
    try:
        with open(path, "rb") as stream:
            content = stream.read(MAX_INDEX_BYTES + 1)
        if len(content) > MAX_INDEX_BYTES:
            raise ValueError
        compact = content.startswith(b"BZh")
        if compact:
            reader = bz2.BZ2Decompressor()
            content = reader.decompress(content, max_length=_MAX_REFERENCE_JSON + 1)
            if len(content) > _MAX_REFERENCE_JSON or not reader.eof or reader.unused_data:
                raise ValueError
        return json.loads(content.decode("utf-8")), compact
    except (OSError, ValueError, RecursionError) as error:
        raise ValueError("无法读取对照文件或超过限制（文件 32 MB、展开后 64 MB），请选择原始 .ankiref 文件。") from error


def _note_key(kind, sides):
    # 两列表格把教材概念卡读成问答卡。它们使用同一个 Anki 模型，正反面完全相同时只算一条。
    return ("cloze" if kind == "cloze" else "basic", sides)


class NoteIndex:
    """用同一种规则核对旧材料和旧卡包。只有旧材料能提供原始答案。"""

    def __init__(self, bidirectional, modified=None):
        self.bidirectional = bidirectional
        self.modified = modified
        self.guids = set()
        self.concept_guids = set()
        self.by_note = {}
        self.by_question = {}
        self.by_cloze = {}
        self.cloze_prompts = {}
        self.batch_edits = {}  # 已导入的分批手改笔记。标识对应当时的成品摘要。
        self.pdf_sources = {}  # 标识 -> 多材料制卡时已印在卡片上的 PDF 文件名摘要。
        self.raw_pdfs = {}  # 仅本次原稿对照使用，原文件序号 -> 唯一文件名摘要，重名为 None。
        self.partial_pages = {}  # 仅来自带页码的包或累计对照。旧版完整包可能没有此字段。
        self.tolerance_counts = {}  # 仅供补录后校对，不用于分配旧卡标识。
        self.unit_layouts = {}
        self._unit_owners = {}  # 多空排版摘要 -> 最多两条旧笔记，仅用于提示重复风险。
        self.cloze_count = 0
        self.originals = {}
        self._reviewed_fronts = {}  # 仅本次核对的旧题面。不会写入索引或用于匹配标识。
        self._all_clozes_reviewed = False
        self.blank_layouts = {}  # 已写入包的空位摘要。补充原稿只参与本次核对，不能写进累计对照。
        self._blank_complete = False
        self._unchecked_prompts = set()
        self._blank_prompts = {}  # 不含编号的题干摘要 -> 已核对的各组题干摘要，仅用于提示冲突。
        self._text_guids = set()  # 只在本次用旧文本或表格推算标识时记录，不写进卡包。

    def add(self, guid, kind, sides, prompt, original=None):
        self.guids.add(guid)
        self.by_note[_note_key(kind, sides)] = guid
        if original is not None and not original.partial_page:
            self._text_guids.add(guid)
        if kind == "concept":
            self.concept_guids.add(guid)
        if kind == "cloze":
            self.cloze_count += 1
            if original is not None:
                self._add_cloze(guid, cloze_prompt(original.front))
                self.originals[guid] = original
        if kind == "qa":
            self.by_question[prompt] = None if prompt in self.by_question else guid
            if original is not None:
                self.originals[guid] = original

    def _other_reading_form(self, card):
        """只核对完整旧题答。即使找到了另一种排版，也不能据此沿用标识。"""
        if card.card_type == "qa" and fingerprint(card.front) in self.by_question:
            return any((guid := self.find_note("qa", (card.front, back))) and guid not in self.concept_guids
                       for back in printed_reading_forms(card.back))
        if (card.card_type != "cloze" or len(card.front) + len(card.back) > 1024
                or card.front.count("{{c") > 16 or cloze_prompt(card.front) not in self.by_cloze):
            return False
        # 只改填空里的读数写法。题干、编号、提示和手写说明都要与旧题一致。
        repeat = reveal_cloze(card.front) == card.back
        return any(self.find_note("cloze", (front, reveal_cloze(front) if repeat else card.back))
                   for front in cloze_answer_variants(card.front, printed_reading_forms, shared_style=True))

    def _index_blank_layouts(self, layouts):
        self._blank_prompts.clear()
        self._blank_complete = len(layouts) == self.cloze_count
        self._unchecked_prompts = {p for g, p in self.cloze_prompts.items() if p and g not in layouts}
        for guid, shape in layouts.items():
            if not shape or not (prompt := self.cloze_prompts.get(guid)):
                continue
            # 当前分组外只需区分不存在、唯一或多种。避免同题多解时逐条反复扫描旧库。
            prompts = self._blank_prompts.setdefault(shape, set())
            if len(prompts) < 3:
                prompts.add(prompt)

    def review_cloze_layouts(self, notes):
        """只接受完整匹配的原稿。先核对分组，空外间距和标点的比较另限短题。"""
        self._reviewed_fronts.clear()
        shapes = self.blank_layouts.copy()
        reviewed = set()
        for note in notes:
            if note.card_type != "cloze" or not (guid := self.exact(note)):
                continue
            reviewed.add(guid)
            parts = cloze_layout(note.front)
            if self.cloze_prompts.get(guid) == (fingerprint(parts) if parts else ""):
                shapes[guid] = blank_layout_key(parts)
            if len(note.front) + len(note.back) > 1024:
                continue
            layout = cloze_unit_layout(note.front)
            if layout:
                extra = "" if note.back == reveal_cloze(note.front) else note.back
                examples = self._reviewed_fronts.setdefault((layout, extra), [])
                if len(examples) < 2 and note.front not in examples:
                    examples.append(note.front)
        # 部分核对稿可能漏掉同题另一种已评分的排版。仍列差异，但不提供直接采用。
        self._all_clozes_reviewed = len(reviewed) == self.cloze_count
        self._index_blank_layouts(shapes)

    def _matching_cloze_spacings(self, card):
        """只提示完整匹配的空外间距和标点差异，不据此沿用标识。"""
        if len(card.front) + len(card.back) > 1024 or card.front.count("{{c") > 16:
            return
        repeat = reveal_cloze(card.front) == card.back

        def known(front):
            return self.find_note("cloze", (front, reveal_cloze(front) if repeat else card.back))

        if known(card.front):
            return
        # 手改空格后不能替用户恢复标点，但仍要提示与旧题的最后一处差异。
        period = card.cloze_sentence and not card.front.endswith("。")
        if period and (guid := known(card.front + "。")):
            yield guid, "cloze_period", card.front + "。", False
        indexed = []
        if (self._reviewed_fronts or self._unit_owners) and (layout := cloze_unit_layout(card.front)):
            extra = "" if repeat else card.back
            for suffix in (("", "。") if period else ("",)):
                key = (layout + suffix, extra)
                kind = "unit_spacing_period" if suffix else "unit_spacing"
                for front in self._reviewed_fronts.get(key, ()):
                    if front != card.front + suffix and (guid := known(front)):
                        yield guid, kind, front, self._all_clozes_reviewed
                if self._unit_owners:
                    indexed.extend((g, kind, None, False) for g in self._unit_owners.get(fingerprint(key), ()))
        for front in cloze_unit_spacing_variants(card.front):
            if guid := known(front):
                yield guid, "unit_spacing", front, False
            if period and (guid := known(front + "。")):
                yield guid, "unit_spacing_period", front + "。", False
        for front, kind in cloze_pair_layout_variants(card.front):
            if guid := known(front):
                yield guid, kind, front, False
            if period and kind == "reading_comma" and (guid := known(front + "。")):
                yield guid, kind, front + "。", False
        # 先列能核实原排版的候选。只有摘要时不推测位置，也不能漏掉另一个旧版本。
        yield from indexed

    def previous_tolerances(self, guid):
        original = self.originals.get(guid)
        return tolerance_count(original) if original else self.tolerance_counts.get(guid, 0)

    def other_question_mark(self, card):
        """仅提醒补录题的末尾问号差异。旧题可能有多个答案，不能据此分配标识。"""
        front = card.front
        if not card.has_transcript or card.card_type != "qa" or not front.endswith(("?", "？")):
            return False
        stem = front[:-1].rstrip(" 　")
        if not stem or stem.endswith(("?", "？")) or fingerprint(front) in self.by_question:
            return False
        return any(fingerprint(stem + gap + mark) in self.by_question
                   for gap in ("", " ", "　") for mark in ("?", "？") if gap + mark != front[len(stem):])

    def model_code_difference(self, card, guid=None):
        """只比较已知旧题和完整型号。修订时必须正是实际沿用的旧卡。"""
        for prompt in scan_model_prompts(card.front):
            if fingerprint(prompt) not in self.by_question:
                continue
            for code in scan_model_codes(card.back):
                if prompt == card.front and code == card.back:
                    continue
                prior = self.find_note("qa", (prompt, code))
                if prior and prior not in self.concept_guids and (guid is None or guid == prior):
                    return True
        return False

    def transcript_conflict(self, card, *, details=None):
        """仅供未匹配的补录原稿和最终成品核对，不能据此决定沿用哪张旧卡。"""
        if not card.has_transcript or card.blank_conflict or card.prior_blank_front:
            return
        if self._other_reading_form(card):
            return "reading_format"
        if card.card_type == "cloze":
            matches = self._matching_cloze_spacings(card)
            if first := next(matches, None):
                guid, kind, front, verified = first
                if any(other != guid for other, *_ in matches):
                    return "multiple_spacing"
                if details is not None and front is not None:
                    details.update(cloze_spacing_details(card.front, front, verified=verified))
                return kind
            if card.automatic_blanks:
                risks = set()
                for kind, sides in prior_unit_blanks(card.front, card.back):
                    if (guid := self.find_note(kind, sides)) and guid not in self.concept_guids:
                        risks.add(kind)
                if risks:
                    return "merged_readings" if "cloze" in risks else "blank_qa"
            return
        if card.card_type != "qa":
            return
        if self.other_question_mark(card):
            return "question_mark"
        if self.model_code_difference(card):
            return "model_code"
        if (variant := scan_prompt_variant(card.front)) and fingerprint(card.front) not in self.by_question:
            issue, prompt = variant
            # 只标出确实有对应旧题的扫描行。同题多答也可能重复，不能凭题面推断旧答。
            for mark in ("?", "？"):
                key = fingerprint(prompt[:-1] + mark)
                if key in self.by_question and self.by_question[key] not in self.concept_guids:
                    return issue

        def known(front, back):
            guid = self.find_note("qa", (front, back))
            return guid and guid not in self.concept_guids

        def changed_reading(front):
            unit = meter_unit(front) if self.by_question.get(fingerprint(front)) else None
            return any(known(front, value) for variants in (reading_variants, unit_variants)
                       for value in revision_variants(card.back, variants, expected_unit=unit))

        # 只改回题首后，未选按题修订时仍有可能把另一种读数作为新笔记导入。
        meter = short_meter_prompt(card.front)
        reading = meter and short_meter_reading(card.back)
        if len(card.back) <= 64:
            question = fingerprint(card.front)
            prior = self.by_question.get(question)
            if prior and prior not in self.concept_guids:
                if fragment := scan_fragment(card.front, card.back):
                    return fragment
                if (meter and self.previous_tolerances(prior) and not tolerance_count(card)
                        and re.match(r"[+−–—-]?\s*\d", card.back)):
                    return "tolerance_form"
                for issue, old in scan_reading_candidates(card.front, card.back, meter=meter):
                    if self.find_note("qa", (card.front, old)) == prior:
                        return issue
            if reading and question in self.by_question and changed_reading(card.front):
                return "reading_change"
        if (" " in card.front or reading) and re.fullmatch(r"[A-Za-z][a-z]{2,}(?: [^\r\n]+)?[?？]", card.front):
            other = card.front[0].swapcase() + card.front[1:]
            if fingerprint(other) not in self.by_question:
                return
            if known(other, card.back):
                return "initial"
            # 同页可能同时把 Capacitance 读成小写、把 μF 读成 pF。只提示完整旧题答能证实的差异。
            if reading and changed_reading(other):
                return "initial_reading"

    def inferred_match(self, card):
        """原材料能重现题答，仍可能缺少上次实际导入的页码或下划线填空分组。"""
        guid = card.anki_identity[1]
        page = card.partial_page and guid in self._text_guids
        old = self.originals.get(guid)
        blank = old and old.automatic_blanks and next(previous_blank_fronts(old.front), None)
        if page:
            return "both" if blank else "page"
        if blank:
            return "blank"

    def material_warning(self, cards, *, affected=None, separate=()):
        """只提示成品中可能因来源、分组或补录差异而重复的笔记。"""
        if not self.guids:
            return ""
        pages = blanks = conflicts = unverified = 0
        transcripts = Counter()
        for i, card in enumerate(cards):
            if not card.anki_identity:
                continue
            guid = card.anki_identity[1]
            if guid not in self.guids and i not in separate and (issue := self.transcript_conflict(card)):
                transcripts[issue] += 1
                if affected is not None:
                    affected[i] = issue
                continue
            if (card.blank_conflict or card.prior_blank_front) and guid not in self.guids and i not in separate:
                conflicts += 1
                unverified += int(card.blank_evidence_missing)
                if affected is not None:
                    affected[i] = "conflict"
                continue
            if reason := self.inferred_match(card):
                if reason in ("page", "both"):
                    pages += 1
                if reason in ("blank", "both"):
                    blanks += 1
                if affected is not None:
                    affected[i] = reason
        warnings = []
        if pages:
            warnings.append(f"{pages} 条 PDF 笔记的标识按旧文本或表格推算。若最初用 PDF 制卡，"
                            "转存的文字缺少原页码，重导可能重复新增。请选原 PDF 和当时的页码，"
                            "或改用已导入的完整 APKG 或累计对照 .ankiref。")
        if blanks:
            warnings.append(f"{blanks} 条下划线题按当前规则推算旧编号。只用原稿不能确认当时的填空分组，"
                            "旧版编号不同时重导可能重复新增。请优先使用已导入的完整 APKG 或累计对照 .ankiref。")
        if conflicts:
            warnings.append(f"{conflicts} 条下划线题的旧填空分组无法完整核对、存在多个候选或已由同批其他题沿用。"
                            "本次不自动更新旧卡，导入可能重复新增。请核对原编号，不想新增时排除该题。")
        if unverified:
            warnings.append(f"其中 {unverified} 条的旧对照缺少其他填空的分组依据。请补充上次导入的完整核对稿，"
                            "或用原题核实编号后再改。")
        if marks := transcripts["question_mark"]:
            warnings.append(f"{marks} 条补录问答的题面与旧题仅末尾问号写法或间距不同，原样导入会新增笔记。"
                            "请对照原页和旧稿核对题意、全角或半角问号及答案。若是同一道题，请先修正补录或排除本条。")
        if labels := transcripts["prompt_label"]:
            warnings.append(f"{labels} 条补录问答的题首可能混入问标，与已有题面相似。原样导入会新增笔记。"
                            "请看原页，核实题首和答案后手动修改或排除。")
        if splits := transcripts["split_prompt"]:
            warnings.append(f"{splits} 条补录问答的题面可能把汉字拆成偏旁，与已有题面相似。原样导入会新增笔记。"
                            "请对照原页核对量名、读数和单位，确认后手动修改或排除。")
        if initials := transcripts["initial"]:
            warnings.append(f"{initials} 条补录问答与旧题只差首字母大小写，答案相同。原样导入会新增笔记。"
                            "请查看原页，若是同一道题，请把题面改回旧写法或排除本条。")
        if changed_initials := transcripts["initial_reading"]:
            warnings.append(f"{changed_initials} 条补录问答与旧题的首字母大小写和读数符号均不同。原样导入会新增笔记。"
                            "请对照原页核对题首、正负号和单位前缀，再决定是否修改或排除。")
        if margins := transcripts["tolerance_form"]:
            warnings.append(f"{margins} 条补录问答的同题旧答带容差，本次未识别到完整容差。原样导入会新增笔记。"
                            "请对照原页核对 ± 两侧的读数和单位。")
        if changed := transcripts["reading_change"]:
            warnings.append(f"{changed} 条补录问答与旧题同题面，读数符号不同。原样导入会新增笔记。"
                            "请核对原页中的正负号、度数符号和单位前缀，确认是否需要保留两种读数。")
        if powers := transcripts["power_change"]:
            warnings.append(f"{powers} 条补录问答的同题旧答带指数。原样导入会新增笔记。"
                            "请对照原页核对 10 的上标和指数正负号。")
        for kind, hint in SCAN_FRAGMENTS.items():
            if count := transcripts[kind]:
                warnings.append(f"{count} 条补录问答与旧题同题面，本次读数可能残缺。原样导入会新增笔记。"
                                f"请对照原页核对{hint}，无法确认时可排除本条。")
        if readings := transcripts["reading_format"]:
            warnings.append(f"{readings} 条补录笔记与旧题同题面，读数写法不同。原样导入会新增笔记。"
                            "请核对负号、单位和间距，若是同一读数，请改回旧写法或排除本条。")
        if spaced := transcripts["unit_spacing"]:
            warnings.append(f"{spaced} 条补录填空与旧题的单位间距不同。原样导入会新增笔记。"
                            "请核对空位与单位之间、斜线两侧的空格。同一题可改回旧写法或排除。")
        if count := transcripts["reading_comma"]:
            warnings.append(f"{count} 条补录填空与旧题的两个读数之间逗号写法或间距不同。原样导入会新增笔记。"
                            "请查看原页和旧稿，核对全角或半角逗号、单位间距和末尾句号，再修改或排除。")
        for reason, part in (("unit_spacing_period", "单位间距和句末的中文句号"), ("cloze_period", "句末的中文句号")):
            if count := transcripts[reason]:
                warnings.append(f"{count} 条补录填空与旧题的{part}不同。原样导入会新增笔记。"
                                "请对照旧稿，核实分句前的句号，再修改或排除。")
        if count := transcripts["multiple_spacing"]:
            warnings.append(f"{count} 条补录填空有多种旧写法，可能对应不同旧卡。原样导入会新增笔记。"
                            "请核对间距、逗号、句号与各卡的来源，无法确认时排除本条。")
        if count := transcripts["merged_readings"]:
            warnings.append(f"{count} 条补录填空的多个读数在旧卡中挤进了同一空。导入会新增笔记，"
                            "旧卡的评分不会拆给新空。请查看原页和旧卡，不想新增可排除本条。")
        if count := transcripts["blank_qa"]:
            warnings.append(f"{count} 条补录填空的旧卡是普通问答，下划线紧接单位。导入会新增笔记，"
                            "旧复习记录仍在原问答上。请核对原页和旧卡，不想新增可排除本条。")
        if count := transcripts["model_code"]:
            warnings.append(f"{count} 条补录型号题与旧卡有形似字符差异。原样导入会新增笔记。"
                            "请查看原页，核对题面和型号中的字母 I、l、O 与数字 1、0。")
        return "".join(warnings)

    def _add_cloze(self, guid, key):
        self.cloze_prompts[guid] = key
        if key:
            self.by_cloze[key] = None if key in self.by_cloze else guid

    def regrouped_prompts(self, front):
        """只找可能冲突的旧分组，绝不用推算的编号更新卡。"""
        if not self.by_cloze or front.count("{{c") < 2:
            return
        layout = cloze_layout(front)
        if not layout:
            return
        if self._blank_prompts:
            prompts = self._blank_prompts.get(blank_layout_key(layout))
            if prompts:
                yield from prompts.difference((fingerprint(layout),))
        # 部分旧稿可能没包含其他版本，仍需核对未提供原文的旧分组。
        if self._blank_complete or len(front) > _MAX_GROUP_TEXT or len(layout) // 2 > _SINGLE_BLANK_GROUPS:
            return
        for variant in _blank_variants(tuple(label for label, _ in layout[1::2])):
            layout[1::2] = variant
            key = fingerprint(layout)
            if key in self.by_cloze:
                yield key

    def unchecked_other_groups(self, front, *, single_change=False):
        """有其他填空缺少旧分组依据，且超出当前能逐一核对的范围。"""
        if not self._unchecked_prompts:
            return False
        count = front.count("{{c")
        limit = _SINGLE_BLANK_GROUPS if single_change else _FULL_BLANK_GROUPS
        if count < 2 or (count <= limit and len(front) <= _MAX_GROUP_TEXT):
            return False
        return len(self._unchecked_prompts) > 1 or cloze_prompt(front) not in self._unchecked_prompts

    def known_blank(self, front, back):
        """核对旧包的成品或原稿明确写出的填空编号，不能从自动划分的旧稿反推历史编号。"""
        guid = self.find_note("cloze", (front, back))
        if not guid:
            return False
        old = self.originals.get(guid)
        return isinstance(self, PackageIndex) or (old is not None and not old.automatic_blanks)

    def exact(self, card):
        return self.find_note(card.card_type, card.note_key)

    def find_note(self, kind, sides):
        return self.by_note.get(_note_key(kind, fingerprint(sides)))

    def prefilled_choice(self, card):
        """只接受已知旧解析的完整选择题及答案。不能从旧标识或题干猜测。"""
        if card.card_type == "qa" and (card.prefilled_sides or card.prior_option_sides):
            # 表格旧版可能保留了两列原文，也可能已去掉问标和答标。两版同时在库时不猜。
            candidates = {self.find_note("qa", sides)
                          for sides in (card.prefilled_sides, card.parsed_prefill, card.prior_option_sides) if sides}
            candidates.discard(None)
            if len(candidates) == 1:
                guid = candidates.pop()
                if guid not in self.concept_guids:
                    return guid
        return None

    def protect_concepts(self, prompts):
        # 完整匹配仍可用，只有依赖题面推断的答案修订需要暂停。
        for prompt in prompts:
            if prompt in self.by_question:
                self.by_question[prompt] = None


class PackageIndex(NoteIndex):
    """完整题目和可选的唯一问答匹配分开处理。拒绝重复标识和重复记录。"""

    def cloze_checks(self, guid):
        prior = self.cloze_assignments.get(guid)
        if not prior:
            return {}
        return {prior[0]: prior[1], **self.cloze_subsets.get(guid, {}), **self.cloze_pairs.get(guid, {})}

    def __init__(self, path, *, reference=None):
        self.is_reference = Path(path).suffix.lower() == ".ankiref" if reference is None else reference
        data, self.compact = _read_reference(path) if self.is_reference else (_read_index(path), False)
        invalid = ("对照文件无效或包含重复笔记，请选择本工具生成的原始 .ankiref。" if self.is_reference
                   else "旧卡包索引无效或包含重复笔记，请选择本工具生成的原始 APKG。")
        if (not isinstance(data, dict)
                or type(data.get("bidirectional")) is not bool or type(data.get("modified")) is not int
                or not isinstance(data.get("notes"), list) or not data["notes"]):
            raise ValueError(invalid)
        scope = data.get("scope", [])
        expected = REFERENCE_FORMAT if self.is_reference else (PARTIAL_FORMAT if scope else FORMAT)
        if (data.get("format") != expected or not isinstance(scope, list) or (scope and self.is_reference)
                or any(not isinstance(s, str) or s not in SCOPES for s in scope)
                or len(set(scope)) != len(scope)):
            raise ValueError(invalid)
        self.scope = tuple(scope)
        self.no_previous = data.get("no_previous", False)
        if (type(self.no_previous) is not bool
                or self.no_previous and (not scope or not set(scope) <= _INITIAL_SCOPES)):
            raise ValueError(invalid)
        self.unmarked = not self.is_reference and "scope" not in data
        self.entries = data["notes"]
        super().__init__(data["bidirectional"], data["modified"])
        for row in data["notes"]:
            if not isinstance(row, list) or len(row) != 4 or not all(isinstance(v, str) for v in row):
                raise ValueError(invalid)
            guid, kind, sides, prompt = row
            if (kind not in ("qa", "concept", "cloze") or not _DIGEST.fullmatch(sides)
                    or not re.fullmatch(r"[!-~]{1,10}", guid) or guid in self.guids
                    or _note_key(kind, sides) in self.by_note
                    or (not _DIGEST.fullmatch(prompt) if kind == "qa" else prompt != "")):
                raise ValueError(invalid)
            self.add(guid, kind, sides, prompt)
        edited = data.get("batch_edits", [])
        if (not isinstance(edited, list) or not all(isinstance(g, str) and g in self.guids for g in edited)
                or len(set(edited)) != len(edited)):
            raise ValueError(invalid)
        if edited:
            edited = set(edited)
            self.batch_edits = {guid: sides for guid, _, sides, _ in self.entries if guid in edited}
        clozes = data.get("cloze_prompts", {})
        if not isinstance(clozes, dict):
            raise ValueError(invalid)
        for guid, kind, _, _ in self.entries:
            if kind == "cloze" and guid in clozes:
                key = clozes[guid]
                if not isinstance(key, str) or (key and not _DIGEST.fullmatch(key)):
                    raise ValueError(invalid)
                self._add_cloze(guid, key)
        if len(clozes) != len(self.cloze_prompts):
            raise ValueError(invalid)
        shapes = data.get("blank_layouts", {})
        blanks = {guid for guid, kind, *_ in self.entries if kind == "cloze"}
        if (not isinstance(shapes, dict)
                or any(g not in blanks or not isinstance(s, str) or (s and not _DIGEST.fullmatch(s))
                       for g, s in shapes.items())):
            raise ValueError(invalid)
        self.blank_layouts = shapes
        self._index_blank_layouts(shapes)
        assignments = data.get("cloze_assignments", {})
        if not isinstance(assignments, dict):
            raise ValueError(invalid)
        if assignments:
            if any(g not in blanks or not isinstance(pair, list) or len(pair) != 2
                   or not all(isinstance(v, str) and _DIGEST.fullmatch(v) for v in pair)
                   for g, pair in assignments.items()):
                raise ValueError(invalid)
        self.cloze_assignments = assignments

        def grouped_checks(key, limit):
            records = data.get(key, {})
            if not isinstance(records, dict):
                raise ValueError(invalid)
            for guid, checks in records.items():
                if (guid not in assignments or not isinstance(checks, dict) or not 1 <= len(checks) <= limit
                        or not all(_DIGEST.fullmatch(k) and isinstance(v, str) and _DIGEST.fullmatch(v)
                                   for k, v in checks.items())):
                    raise ValueError(invalid)
            return records

        self.cloze_subsets = grouped_checks("cloze_subsets", 8)
        self.cloze_pairs = grouped_checks("cloze_pairs", 28)  # 8 种答案两两核对，长题最多 28 对相邻项。
        counts = data.get("tolerance_counts", {})
        if (not isinstance(counts, dict)
                or any(g not in self.guids or type(n) is not int or not 1 <= n <= 999999999
                       for g, n in counts.items())
                or (counts and any(kind != "cloze" and counts.get(g, 0) > 1 for g, kind, *_ in self.entries))):
            raise ValueError(invalid)
        self.tolerance_counts = counts
        layouts = data.get("unit_layouts", {})
        if not isinstance(layouts, dict):
            raise ValueError(invalid)
        if layouts:
            for guid, digest in layouts.items():
                if guid not in blanks or not isinstance(digest, str) or not _DIGEST.fullmatch(digest):
                    raise ValueError(invalid)
                owners = self._unit_owners.setdefault(digest, [])
                if len(owners) < 2:
                    owners.append(guid)
        self.unit_layouts = layouts
        pages = data.get("partial_pages", {})
        if (not isinstance(pages, dict) or any(guid not in self.guids or type(page) is not int
                                               or not 1 <= page <= 999999999 for guid, page in pages.items())):
            raise ValueError(invalid)
        self.partial_pages = pages
        sources = data.get("pdf_sources", {})
        if not isinstance(sources, dict):
            raise ValueError(invalid)
        for digest, group in sources.items():
            if not _DIGEST.fullmatch(digest) or not isinstance(group, list) or not group:
                raise ValueError(invalid)
            for guid in group:
                if not isinstance(guid, str) or guid not in pages or guid in self.pdf_sources:
                    raise ValueError(invalid)
                self.pdf_sources[guid] = digest
        # 老卡包只提供整包时间。不能假定此前的章节、来源或标签与这次相同。
        self.note_versions = data.get("note_versions", {})
        if not self.valid_versions(self.note_versions, self.modified):
            raise ValueError(invalid)
        self.session_versions = {}
        self.concept_prompts = data.get("concept_prompts", {})
        if (not isinstance(self.concept_prompts, dict)
                or any(guid not in self.concept_guids or not isinstance(key, str) or not _DIGEST.fullmatch(key)
                       for guid, key in self.concept_prompts.items())):
            raise ValueError(invalid)
        conflicts = data.get("concept_conflicts", [])
        if (not isinstance(conflicts, list) or len(conflicts) > len(self.by_question)
                or any(not isinstance(key, str) or key not in self.by_question for key in conflicts)
                or len(set(conflicts)) != len(conflicts)):
            raise ValueError(invalid)
        self.conflicts = set(conflicts)
        self.protect_concepts(conflicts)
        self.protect_concepts(self.concept_prompts.values())

    def valid_versions(self, versions, latest):
        return (isinstance(versions, dict) and type(latest) is int
                and all(guid in self.guids and isinstance(pair, list) and len(pair) == 2
                        and isinstance(pair[0], str) and _DIGEST.fullmatch(pair[0])
                        and type(pair[1]) is int and 0 <= pair[1] <= latest
                        for guid, pair in versions.items()))


def recover_reference(paths, *, from_empty=False, compact=False):
    """从用户确认已入库的历史包按顺序恢复对照。绝不打开包内数据库或读取个人库。"""
    paths = list(paths)
    references = [i for i, path in enumerate(paths, 1) if Path(path).suffix.lower() == ".ankiref"]
    if len(references) > 1:
        raise ValueError("多份累计对照不能直接合并。请保留一份覆盖已导入历史的 .ankiref，"
                         "后续仅按导入顺序追加尚未计入的 APKG。")
    if references and references[0] != 1:
        raise ValueError(f"第 {references[0]} 份是累计对照，只能放在首位。请核对顺序，后续仅追加已导入的 APKG。")
    rows, timestamps, owners, concepts = {}, {}, {}, {}
    pages = {}
    sources = {}
    counts = {}
    layouts = {}
    shapes = {}
    clozes = {}
    assignments = {}
    checks = {}
    pairs = {}
    edited = set()
    conflicts = set()
    versions = {}
    direction = None
    latest = 0
    for number, path in enumerate(paths, 1):
        suffix = Path(path).suffix.lower()
        if suffix != ".apkg" and not (number == 1 and suffix == ".ankiref"):
            raise ValueError("首份请选择完整 APKG 或 .ankiref，后续请按导入顺序选择 APKG。")
        package = PackageIndex(path)
        if number == 1:
            compact = compact or package.compact
            if from_empty and not package.no_previous:
                raise ValueError("从空白开始时，首批分批包须明确记录「未用旧版对照」。请核对导入历史或改用原累计对照。")
            if package.scope and not from_empty:
                hint = "若确实从该批开始且没有旧卡，请确认从空白开始（命令行加 --from-empty）。" if package.no_previous else ""
                raise ValueError("首份是部分卡包，请从已导入的完整 APKG 或累计 .ankiref 开始。" + hint)
        if package.modified < latest:
            raise ValueError(f"第 {number} 份比前一份更早，请核对导出时间和导入顺序。")
        latest = package.modified
        if any(kind != "cloze" for kind, _ in package.by_note):
            if direction is not None and direction != package.bidirectional:
                raise ValueError(f"第 {number} 份的复习方向不同，请分别恢复对照。")
            direction = package.bidirectional

        # 先释放本批被修订的记录，避免题面互换时把另一条尚未更新的记录误判成重复。
        for guid in package.guids:
            if guid in rows:
                old = rows[guid]
                del owners[_note_key(old[1], old[2])]
        for row in package.entries:
            guid, kind, sides, prompt = row
            old = rows.get(guid)
            version = package.note_versions.get(guid)
            modified = version[1] if version else package.modified
            if old:
                if (kind == "cloze") != (old[1] == "cloze"):
                    raise ValueError(f"第 {number} 份的笔记类型与旧标识冲突，请核对原包。")
                changed = sides != old[2] or (version and guid in versions and version[0] != versions[guid][0])
                if sides != old[2]:
                    counts.pop(guid, None)
                    layouts.pop(guid, None)
                    shapes.pop(guid, None)
                if changed and timestamps[guid] > modified:
                    raise ValueError(f"第 {number} 份含有更早的笔记版本，请核对导入顺序和当时的对照文件。")
                if changed and timestamps[guid] == modified:
                    raise ValueError(f"第 {number} 份在同一秒改写了同一笔记，无法确定导入结果，请核对原包。")
                if old[1] == "concept" and kind == "qa":
                    concepts[guid] = prompt
                    row = [guid, "concept", sides, ""]
                elif sides != old[2]:
                    concepts.pop(guid, None)
                    clozes.pop(guid, None)
                    assignments.pop(guid, None)
                    checks.pop(guid, None)
                    pairs.pop(guid, None)
                    edited.discard(guid)
            key = _note_key(kind, sides)
            if key in owners:
                raise ValueError(f"第 {number} 份含有相同题目和答案但标识不同的笔记，请先核对重复项。")
            owners[key] = guid
            # 新包可能带有未改动的旧笔记。相同内容不应让时间倒退。
            if guid not in timestamps or modified >= timestamps[guid]:
                # 字段摘要包括卡片上显示的来源。原样重打包而旧索引缺页码时，保留已核实的定位。
                same_fields = version and guid in versions and version[0] == versions[guid][0]
                if guid in package.partial_pages or not same_fields:
                    _update_pdf_location(guid, pages, sources, package.partial_pages, package.pdf_sources)
                timestamps[guid] = modified
                # 与 write_reference 一样，已重导的版本按本批顺序排在旧版之后。
                versions.pop(guid, None)
                if version:
                    versions[guid] = version
            rows[guid] = row
        edited.update(package.batch_edits)
        conflicts.update(package.conflicts.difference(package.concept_prompts.values()))
        concepts.update(package.concept_prompts)
        clozes.update(package.cloze_prompts)
        assignments.update(package.cloze_assignments)
        checks.update(package.cloze_subsets)
        pairs.update(package.cloze_pairs)
        counts.update(package.tolerance_counts)
        layouts.update(package.unit_layouts)
        shapes.update(package.blank_layouts)
    if not rows:
        raise ValueError("请选择已导入的完整卡包。")
    if direction is None:
        direction = package.bidirectional
    content = _encode_index(REFERENCE_FORMAT, list(rows.values()), direction, latest, concepts,
                            legacy_conflicts=conflicts, note_versions=versions, cloze_prompts=clozes,
                            batch_edits=edited, compact=compact, partial_pages=pages, pdf_sources=sources,
                            cloze_assignments=assignments, cloze_subsets=checks, cloze_pairs=pairs,
                            tolerance_counts=counts, unit_layouts=layouts,
                            blank_layouts=shapes)
    return content, len(rows)
