#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Anki导出器
生成Anki .apkg文件
"""

import json
import re
import sqlite3
import unicodedata
from contextlib import closing
from datetime import datetime
from html import escape
from itertools import count
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from time import time
from typing import Iterable, List, Dict, Optional
from uuid import uuid4
from zipfile import ZipFile

import genanki

from .card_generator import AnkiCard, unique_cards
from .cloze import cloze_layout, cloze_numbers, cloze_reading_front, previous_blank_fronts, reveal_cloze
from .original_notes import original_bytes
from .output_files import publish_files
from .package_index import (PackageIndex, blank_layout_key, cloze_assignment, cloze_neighbors, cloze_pairs, cloze_prompt,
                            cloze_subsets, fingerprint, index_entry, pdf_name_key, unit_layout_digest, write_index,
                            write_reference)
from .page_checks import tolerance_count
from .plain_text import field_text


# Anki模型ID (固定值，保证每次导入不会创建重复模型)
MODEL_ID = 1607392319
CLOZE_MODEL_ID = MODEL_ID + 1
REVERSE_MODEL_ID = MODEL_ID + 2
DECK_ID = 2059400110


def normalize_deck_name(name: str) -> str:
    """显式处理 Anki 的层级分隔，避免导入时生成 blank 子牌组或截掉冒号。"""
    parts = [part.strip() for part in name.split("::")]
    if re.search(r"[\x00-\x1f\x7f]", name):
        raise ValueError("牌组名称不能包含换行、制表符或其他控制字符。")
    if any(not part or part.startswith(":") or part.endswith(":") for part in parts):
        raise ValueError("请填写每一级牌组名称。层级之间使用两个半角冒号，例如「语言::法语」。")
    return "::".join(parts)


def _source_decks(parent, names):
    """依原始来源顺序命名。限量、排除和去重不改变同名来源的序号。"""
    used = set()
    suffixes = {}
    for index, name in enumerate(names):
        stem = PurePosixPath(name.replace("\\", "/")).stem
        stem = unicodedata.normalize("NFC", re.sub(r"[:\x00-\x1f\x7f]+", "_", stem)).strip()
        stem = stem or f"材料 {index + 1}"
        key = stem.casefold()
        leaf = stem
        while leaf.casefold() in used:
            suffixes[key] = suffixes.get(key, 1) + 1
            leaf = f"{stem} ({suffixes[key]})"
        used.add(leaf.casefold())
        yield genanki.Deck(DECK_ID + index + 1, f"{parent}::{leaf}")


def _identity_fields(card, model_id, *, sides=None):
    """生成原材料标识使用的字段，不含后续匹配或编辑继承的标识。"""
    chapter = card.identity_section or ", ".join(card.tags)
    fields = [*(sides or card.original_sides or card.note_key), chapter, card.source]
    if model_id != MODEL_ID:
        fields.insert(0, str(model_id))
    return fields


def unversioned_matches(cards, previous):
    """旧索引无法验证上次导出的完整字段和标签，仅提示本次会重导的旧题。"""
    if not isinstance(previous, PackageIndex):
        return 0
    return sum(card.anki_identity[1] in previous.guids and card.anki_identity[1] not in previous.note_versions
               for card in cards if card.anki_identity)


def _source_seen(card, model, previous):
    if genanki.guid_for(*_identity_fields(card, model)) in previous.guids:
        return True
    if card.automatic_blanks and not card.kept_blank_numbers:
        # 上次手工改过题或补充时，旧原题本身不会完整命中。只用历史编号提示风险，不借用标识。
        for front in previous_blank_fronts(card.front):
            sides = (front, card.back)
            if (not previous.find_note("cloze", sides)
                    and genanki.guid_for(*_identity_fields(card, model, sides=sides)) in previous.guids):
                return True
    return False


def source_conflicts(cards, previous, *, indices=None, originals=None, separate=()):
    """原材料的标识曾以其他内容导出。只提示本次可能重复或回退的笔记，不据此推断匹配。"""
    conflicts = {}
    if not isinstance(previous, PackageIndex):
        return conflicts
    if indices is None:
        indices = range(len(cards))
    for i, card in zip(indices, cards):
        original = originals[i] if originals is not None else card
        model, guid = card.anki_identity
        if i in separate and guid not in previous.guids and previous.exact(original):
            # 原稿本身已完整匹配，另存是主动保留两条。原稿曾被改过却未恢复时仍须提示。
            continue
        if guid in previous.guids:
            # 跳过完整匹配、旧填空格式迁移和用户已主动编辑的内容。
            if card.note_key != original.note_key or previous.exact(card):
                continue
            if card.card_type == "cloze":
                # 同空位修订可能把上次改过的答案或背面说明退回原稿。整理旧填空格式不属于这种修订。
                if previous.by_cloze.get(cloze_prompt(card.front)) != guid:
                    continue
            elif card.card_type != "qa" or previous.prefilled_choice(card) == guid:
                continue
        if _source_seen(original, model, previous):
            conflicts[i] = "overwrite" if guid in previous.guids else "duplicate"
    return conflicts


def _checked(items, checkpoint):
    """分批检查本次请求是否停止，不改变遍历顺序或写入的标识。"""
    if checkpoint is None:
        yield from items
        return
    for i, item in enumerate(items):
        if i % 100 == 0:
            checkpoint()
        yield item
    checkpoint()


def assign_note_ids(cards, bidirectional=False, reserved=(), *, checkpoint=None):
    """在编辑和排除前确定每条笔记的身份，兼容既有牌组的 GUID。"""
    assigned = {}
    used = set(reserved)
    basic_id = REVERSE_MODEL_ID if bidirectional else MODEL_ID
    # 旧版生成过的题优先沿用原标识。相同材料换序后仍由同一条笔记沿用。
    def priority(card):
        return (not getattr(card, "anki_identity", None), card.original_sides is None, card.note_key)

    for card in _checked(sorted(cards, key=priority), checkpoint):
        model_id = CLOZE_MODEL_ID if card.card_type == "cloze" else basic_id
        identity = _identity_fields(card, model_id)
        saved = getattr(card, "anki_identity", None)
        if saved and saved[0] == model_id:
            guid = saved[1]
        else:
            guid = genanki.guid_for(*identity)
        # 兼容旧题面时可能与另一条显式问答同名。genanki 以双下划线拼字段，
        # 题面或答案本身含双下划线时也可能同名。仅为冲突项编码完整字段边界。
        if guid in used:
            fields = [model_id, identity, card.note_key]
            guid = genanki.guid_for(json.dumps(fields, ensure_ascii=False))
            # 同一原题被多次改名并保留后，前几版可能已经分别占用了原标识和备用标识。
            for revision in count(2):
                if guid not in used:
                    break
                guid = genanki.guid_for(json.dumps([*fields, revision], ensure_ascii=False))
        used.add(guid)
        assigned[card.note_key] = (model_id, guid)
    return assigned


def _anki_field(text: str) -> str:
    """输入是纯文本。保留填空花括号，避免 HTML 和 Anki 字段分隔符改变原文。"""
    text = escape(field_text(text), quote=False).replace("\n", "<br>")
    # Anki 在浏览器显示前会将这些标记转换为音频、朗读或图片。
    return re.sub(r"\[(?=/?(?:sound:|anki:|latex\]|\${1,2}\]))", "&#91;", text, flags=re.IGNORECASE)


# 同一套纯文本排版要同时用于提问和显示答案，不能只把样式写在背面模板里。
_REVIEW_CSS = """
.card {
    font-family: Arial, sans-serif;
    font-size: 20px;
    line-height: 1.5;
    text-align: start;
    overflow-wrap: anywhere;
}
.card-meta { opacity: 0.75; margin-top: 20px; text-align: center; white-space: normal; }
"""


class _ReviewModel(genanki.Model):
    """只给笔记标记导出时间，避免 Anki 默认把内置模板当成用户刚修改的新版。"""

    def to_json(self, timestamp, deck_id):
        data = super().to_json(timestamp, deck_id)
        data["mod"] = 0
        return data


class AnkiModel:
    """Anki卡片模型"""
    
    @staticmethod
    def get_basic_model(bidirectional: bool = False):
        """基础问答模型"""
        model = _ReviewModel(
            REVERSE_MODEL_ID if bidirectional else MODEL_ID,
            "AnkiCardGenerator Reversed" if bidirectional else "AnkiCardGenerator Model",
            fields=[
                {"name": "Front"},
                {"name": "Back"},
                {"name": "Tags"},
                {"name": "Source"},
            ],
            templates=[
                {
                    "name": "Card 1",
                    "qfmt": "<div class='card-front'>{{Front}}</div>",
                    "afmt": """
{{FrontSide}}

<hr class='answer-separator'>

<div class='card-back'>{{Back}}</div>

<div class='card-meta'>
<small>{{Tags}}<br>{{Source}}</small>
</div>
""",
                },
            ],
            css=_REVIEW_CSS + """
.card-front, .card-back { white-space: pre-wrap; padding: 12px; }
.card-front { font-size: 24px; }
.card-back { font-size: 18px; }
.answer-separator { margin: 20px 0; }
"""
        )
        if bidirectional:
            forward = model.templates[0]
            model.templates.append({
                "name": "Reverse",
                "qfmt": forward["qfmt"].replace("{{Front}}", "{{Back}}"),
                "afmt": forward["afmt"].replace("{{Back}}", "{{Front}}"),
            })
        return model
    
    @staticmethod
    def get_cloze_model():
        """填空题模型"""
        return _ReviewModel(
            CLOZE_MODEL_ID,
            "Cloze Model",
            fields=[
                {"name": "Text"},
                {"name": "Back Extra"},
                {"name": "Tags"},
                {"name": "Source"},
            ],
            templates=[
                {
                    "name": "Cloze Card",
                    "qfmt": "{{cloze:Text}}",
                    "afmt": ("{{cloze:Text}}{{#Back Extra}}<br>{{Back Extra}}{{/Back Extra}}"
                             "<div class='card-meta'><small>{{Tags}}<br>{{Source}}</small></div>"),
                },
            ],
            css=_REVIEW_CSS + """
.card { white-space: pre-wrap; }
.cloze { font-weight: bold; text-decoration: underline; text-underline-offset: 0.15em; }
""",
            model_type=genanki.Model.CLOZE
        )


def _note_fields(card):
    fields = [card.front, card.back, ", ".join(card.tags), card.display_source]
    if card.card_type == "cloze":
        # Anki 会在背面自动揭示原句，额外字段只保留不同的补充说明。
        if not cloze_numbers(card.front):
            raise ValueError("填空卡正面需要有效的填空标记，例如 {{c1::答案}}")
        if reveal_cloze(card.front) == card.back:
            fields[1] = ""
    return [_anki_field(value) for value in fields], ["_".join(t.split()) for t in card.tags if t.strip()]


def metadata_only_changes(cards, previous, *, indices=None, checkpoint=None):
    """题答仍完整匹配，但来源或标签等字段有变化，Anki 可能整条替换。"""
    changed = set()
    if not isinstance(previous, PackageIndex) or not previous.note_versions:
        return changed
    if indices is None:
        indices = range(len(cards))
    for i, card in _checked(zip(indices, cards), checkpoint):
        guid = card.anki_identity[1] if card.anki_identity else None
        version = previous.note_versions.get(guid)
        if not version or previous.exact(card) != guid:
            continue
        # 与 genanki 0.13 写入 notes 表的 flds、tags 一致，预检不创建数据库。
        fields, tags = _note_fields(card)
        if fingerprint(["\x1f".join(fields), " " + " ".join(tags) + " "]) != version[0]:
            changed.add(i)
    return changed


def _note_versions(conn, previous, modified, checkpoint):
    """仅处理本次新建的暂存库。实际导出字段和标签均未变时保留笔记时间。"""
    previous = previous if isinstance(previous, PackageIndex) else None
    versions = {}
    unchanged = []
    rows = conn.execute("SELECT id, guid, flds, tags FROM notes")
    for nid, guid, fields, tags in _checked(rows, checkpoint):
        digest = fingerprint([fields, tags])
        # 同页连续编辑可能仍在对照第一版。主动还原也要比中间版新。
        prior = previous and previous.session_versions.get(guid, previous.note_versions.get(guid))
        if prior and prior[0] == digest:
            if prior[1] > modified:
                raise ValueError("旧笔记修改时间晚于本次导出，请核对本机时间。")
            unchanged.append((prior[1], nid))
            versions[guid] = prior
        else:
            versions[guid] = [digest, modified]
    conn.executemany("UPDATE notes SET mod=? WHERE id=?", _checked(unchanged, checkpoint))
    return versions


class AnkiExporter:
    """Anki导出器"""
    
    def __init__(self, deck_name: str = "Anki学习卡片", bidirectional: bool = False, *,
                 source_names: Optional[List[str]] = None, checkpoint=None):
        self._checkpoint = checkpoint
        self.deck_name = normalize_deck_name(deck_name)
        self.bidirectional = bidirectional
        self.model = AnkiModel.get_basic_model(bidirectional)
        self.cloze_model = AnkiModel.get_cloze_model()
        self.deck = genanki.Deck(DECK_ID, self.deck_name)
        self.subdecks = list(_source_decks(self.deck_name, source_names or []))
        self._seen = set()
        self._index = []
        self.reference_count = 0
        self.session_versions = {}
        self._concept_prompts = {}
        self._cloze_prompts = {}
        self._blank_layouts = {}
        self._cloze_assignments = {}
        self._cloze_subsets = {}
        self._cloze_pairs = {}
        self._partial_pages = {}
        self._pdf_sources = {}
        self._tolerance_counts = {}
        self._unit_layouts = {}
        self.export_timestamp = None
        
    def _decks(self):
        return [deck for deck in self.subdecks if deck.notes] or [self.deck]

    def covers(self, previous):
        return previous.guids.issubset(row[0] for row in self._index)

    def needs_pdf_reference(self, previous):
        # 完整包也可能不再展示旧文件名。历史来源只保留在单独的累计对照中。
        return any(guid in self._partial_pages and guid not in self._pdf_sources
                   for guid in previous.pdf_sources)

    def add_cards(self, cards: List[AnkiCard]) -> None:
        """添加卡片到牌组"""
        pending = [c for c in unique_cards(cards) if c.note_key not in self._seen]
        if self.subdecks and any(not 0 <= c.source_index < len(self.subdecks) for c in pending):
            raise ValueError("笔记来源与子牌组列表不一致。")
        reserved = (n.guid for deck in self._decks() for n in deck.notes)
        identities = assign_note_ids(pending, self.bidirectional, reserved, checkpoint=self._checkpoint)
        for card in _checked(pending, self._checkpoint):
            model = self.cloze_model if card.card_type == "cloze" else self.model
            # 单独导出与合并导出的同一页使用相同 GUID，文件名只用于展示。
            fields, tags = _note_fields(card)
            note = genanki.Note(
                model=model,
                fields=fields,
                tags=tags,
                guid=identities[card.note_key][1],
            )
            target = self.subdecks[card.source_index] if self.subdecks else self.deck
            target.add_note(note)
            self._index.append(index_entry(card, note.guid))
            if count := tolerance_count(card):
                self._tolerance_counts[note.guid] = count
            if card.partial_page:
                self._partial_pages[note.guid] = card.partial_page
                if card.source_file:
                    self._pdf_sources[note.guid] = pdf_name_key(card.source_file)
            if card.card_type == "concept":
                self._concept_prompts[note.guid] = fingerprint(card.front)
            elif card.card_type == "cloze":
                layout = cloze_layout(card.front)
                self._cloze_prompts[note.guid] = fingerprint(layout) if layout else ""
                self._blank_layouts[note.guid] = blank_layout_key(layout)
                if digest := unit_layout_digest(card):
                    self._unit_layouts[note.guid] = digest
                checked = cloze_reading_front(card.front)
                if self._cloze_prompts[note.guid] and (pair := cloze_assignment(checked, note.guid)):
                    self._cloze_assignments[note.guid] = pair
                    if subsets := cloze_subsets(checked, note.guid):
                        self._cloze_subsets[note.guid] = subsets
                    if pairs := cloze_pairs(checked, note.guid) or cloze_neighbors(checked, note.guid):
                        self._cloze_pairs[note.guid] = pairs
            self._seen.add(card.note_key)

    def _index_for_export(self, previous_index):
        # 概念和问答共用模型。把概念原样抄进表格后仍须阻止下一版按同题自动改答。
        if not previous_index or not previous_index.concept_guids:
            return self._index, self._concept_prompts
        entries, concepts = [], self._concept_prompts.copy()
        for row in self._index:
            guid, kind, sides, prompt = row
            if kind == "qa" and guid in previous_index.concept_guids:
                concepts[guid] = prompt
                row = [guid, "concept", sides, ""]
            entries.append(row)
        return entries, concepts
    
    def export(self, output_path: str, *, scope=(), reference_path=None, previous_index=None,
               edited_keys=()) -> str:
        """导出为.apkg文件"""
        self.export_timestamp = time()
        entries, concepts = self._index_for_export(previous_index)
        # 延续未变的手改内容。完整重导明确改答后，旧版保护不再跟随该标识。
        protected = previous_index.batch_edits if previous_index else {}
        edited = set()
        if edited_keys or protected:
            edited = {guid for guid, _, sides, _ in entries if sides in edited_keys or protected.get(guid) == sides}
        # genanki 0.13.0 的 write_to_file 会遗留包含答案的 SQLite 文件。
        # 仍由 genanki 创建数据表和记录，文本牌组在受管目录中完成打包。
        with TemporaryDirectory() as folder:
            database = Path(folder) / "collection.anki2"
            # genanki 每写入一条笔记或一张复习卡都会从这里取一次编号。
            ids = _checked(count(int(self.export_timestamp * 1000)), self._checkpoint)
            try:
                with closing(sqlite3.connect(database)) as conn:
                    # 仅这份从零创建、关闭后立即打包的临时库。避免逐条建表都等待磁盘同步。
                    # 失败时整个暂存区会丢弃，不会打开或更改用户的 Anki 库。
                    conn.execute("PRAGMA journal_mode=MEMORY")
                    conn.execute("PRAGMA synchronous=OFF")
                    genanki.Package(self._decks()).write_to_db(conn.cursor(), self.export_timestamp, ids)
                    versions = _note_versions(conn, previous_index, int(self.export_timestamp), self._checkpoint)
                    conn.commit()
                # 只返回对照中已有且本次实际写入的变化。网页状态不参与合并累计对照。
                self.session_versions = {}
                if isinstance(previous_index, PackageIndex):
                    self.session_versions = {g: v for g, v in versions.items()
                                             if g in previous_index.guids and previous_index.note_versions.get(g) != v}
            except sqlite3.OperationalError as error:
                # 扩展错误码的低八位是主错误码。只将存储问题转换为和其他格式相同的写入失败。
                code = getattr(error, "sqlite_errorcode", 0) & 0xff
                if code not in (sqlite3.SQLITE_FULL, sqlite3.SQLITE_IOERR, sqlite3.SQLITE_CANTOPEN,
                                sqlite3.SQLITE_READONLY, sqlite3.SQLITE_PERM):
                    raise
                raise OSError("无法写入临时制卡数据库，请检查系统临时目录的可用空间和权限。") from error
            with ZipFile(output_path, "w") as package:
                package.write(database, database.name)
                package.writestr("media", "{}")
                write_index(package, entries, self.bidirectional, int(self.export_timestamp), concepts, scope,
                            note_versions=versions, no_previous=previous_index is None,
                            cloze_prompts=self._cloze_prompts, batch_edits=edited,
                            cloze_assignments=self._cloze_assignments, cloze_subsets=self._cloze_subsets,
                            cloze_pairs=self._cloze_pairs, partial_pages=self._partial_pages,
                            pdf_sources=self._pdf_sources, tolerance_counts=self._tolerance_counts,
                            unit_layouts=self._unit_layouts, blank_layouts=self._blank_layouts)
            if reference_path is not None:
                if self._checkpoint:
                    self._checkpoint()
                self.reference_count = write_reference(
                    reference_path, previous_index, entries, self.bidirectional,
                    int(self.export_timestamp), concepts, note_versions=versions,
                    cloze_prompts=self._cloze_prompts, batch_edits=edited,
                    cloze_assignments=self._cloze_assignments, cloze_subsets=self._cloze_subsets,
                    cloze_pairs=self._cloze_pairs, partial_pages=self._partial_pages, pdf_sources=self._pdf_sources,
                    tolerance_counts=self._tolerance_counts, unit_layouts=self._unit_layouts,
                    blank_layouts=self._blank_layouts)
        return output_path
    
    def get_stats(self) -> Dict:
        """获取统计信息"""
        decks = self._decks()
        stats = {
            "deck_name": self.deck_name,
            "note_count": sum(len(deck.notes) for deck in decks),
            "card_count": sum(len(note.cards) for deck in decks for note in deck.notes),
            "modified": int(self.export_timestamp) if self.export_timestamp else None,
            "export_time": datetime.now().isoformat()
        }
        if self.subdecks:
            stats["subdecks"] = {i: deck.name for i, deck in enumerate(self.subdecks) if deck.notes}
        return stats


class QuizletExporter:
    """Quizlet格式导出器"""
    
    @staticmethod
    def export(cards: Iterable[AnkiCard], output_path: str) -> str:
        """导出为Quizlet兼容的CSV格式"""
        import csv
        
        with open(output_path, 'w', encoding='utf-8-sig', newline='') as f:
            writer = csv.writer(f)
            writer.writerow(["Term", "Definition"])  # Quizlet格式
            
            for card in cards:
                writer.writerow(card.plain_sides())
        
        return output_path


class FlashcardsExporter:
    """Flashcards格式导出器"""
    
    @staticmethod
    def export(cards: Iterable[AnkiCard], output_path: str) -> str:
        """导出为通用JSON格式"""
        data = []
        for card in cards:
            front, back = card.plain_sides()
            record = {"front": front, "back": back, "tags": card.tags}
            if card.display_source:
                record["source"] = card.display_source
            data.append(record)
        
        with open(output_path, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        
        return output_path


def export_cards(
    cards: List[AnkiCard],
    deck_name: str = "Anki学习卡片",
    output_format: str = "apkg",
    output_dir: str = "output",
    bidirectional: bool = False,
    *,
    filename_prefix: Optional[str] = None,
    anki_stats: Optional[Dict] = None,
    source_names: Optional[List[str]] = None,
    package_scope=(),
    previous_index=None,
    edited_keys=(),
    private_reference=False,
    save_original=False,
    checkpoint=None,
    before_publish=None,
) -> Dict[str, str]:
    """
    导出卡片
    
    Args:
        cards: 卡片列表
        deck_name: 牌组名称
        output_format: 输出格式 (apkg, quizlet, flashcards, all)
        output_dir: 输出目录
        bidirectional: 为 Anki 问答卡和概念卡增加反向模板
        filename_prefix: 文件名前缀，与导入 Anki 后的牌组名分开
        anki_stats: 如提供，写入实际导出的 Anki 复习卡统计
        source_names: 如提供，按原始材料顺序为有笔记的来源创建 Anki 子牌组
        package_scope: 部分导出的范围，仅作用于 APKG 及其对照文件
        previous_index: 旧文件的索引。原始材料无法证明哪些笔记曾导出
        edited_keys: 分批手改后实际导出的题答摘要
        private_reference: 为网页的对照文件分配独立下载地址
        save_original: 用户明确选择另存本批问答和填空全文，便于以后核对
        checkpoint: 分批写入时检查取消请求，取消时抛出异常并丢弃暂存文件
        before_publish: 从暂存区移出文件前最后一次检查取消请求
    
    Returns:
        导出文件路径字典
    """
    output = Path(output_dir)
    if save_original and output_format not in ("apkg", "all"):
        raise ValueError("另存核对稿需要同时导出 Anki 卡包。")
    output.mkdir(parents=True, exist_ok=True)
    cards = unique_cards(cards)

    # 层级牌组名保留在 Anki 中，不能当作路径或 Windows 设备名使用。
    prefix = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", filename_prefix or deck_name)
    prefix = prefix.strip(" .")[:48] or "anki"
    if re.match(r"^(?:con|prn|aux|nul|com\d|lpt\d)\.", prefix, re.I):
        prefix = "_" + prefix
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    stem = f"{prefix}_{timestamp}_{uuid4().hex[:12]}"
    with TemporaryDirectory(dir=output) as folder:
        staged = {}
        if output_format in ("apkg", "all"):
            staged["apkg"] = Path(folder) / f"{stem}.apkg"
            if save_original and (raw := original_bytes(_checked(cards, checkpoint))):
                # 核对稿含明文答案，不放入 APKG 或累计对照，也不能从它们的下载地址推算。
                token = f"{uuid4().hex}-" if private_reference else ""
                staged["original"] = Path(folder) / f"{token}{stem}_original.json"
                staged["original"].write_bytes(raw)
            exporter = AnkiExporter(deck_name, bidirectional=bidirectional, source_names=source_names,
                                    checkpoint=checkpoint)
            exporter.add_cards(cards)
            prior = isinstance(previous_index, PackageIndex)
            # 编辑器排除、改选章节或换材料都可能移除旧标识，即使操作名是“整批下载”。
            # 旧材料不能证明哪些题已入库，但可以发现本次缺少的旧标识。
            if previous_index is not None and not package_scope and not exporter.covers(previous_index):
                package_scope = ("subset",)
            keep_history = prior and (previous_index.is_reference or exporter.needs_pdf_reference(previous_index))
            if (package_scope and (prior or previous_index is None)) or keep_history:
                token = f"{uuid4().hex}-" if private_reference else ""
                staged["reference"] = Path(folder) / f"{token}{stem}.ankiref"
            exporter.export(str(staged["apkg"]), scope=package_scope,
                            reference_path=staged.get("reference"), previous_index=previous_index, edited_keys=edited_keys)
        if output_format in ("quizlet", "all"):
            staged["quizlet"] = Path(folder) / f"{stem}_quizlet.csv"
            QuizletExporter.export(_checked(cards, checkpoint), str(staged["quizlet"]))
        if output_format in ("flashcards", "all"):
            staged["flashcards"] = Path(folder) / f"{stem}_flashcards.json"
            FlashcardsExporter.export(_checked(cards, checkpoint), str(staged["flashcards"]))

        # 所选格式全部生成成功后才放入下载目录。
        if before_publish:
            before_publish()
        # 卡包最后发布，避免新卡包先于累计对照出现。
        publish_files(sorted(staged.values(), key=lambda file: file.suffix == ".apkg"), output, place=Path.rename)
        if anki_stats is not None and "apkg" in staged:
            anki_stats.update(exporter.get_stats())
            if private_reference and exporter.session_versions:
                anki_stats["session_versions"] = exporter.session_versions
            if package_scope:
                anki_stats["package_scope"] = list(package_scope)
            if exporter.reference_count:
                anki_stats["reference_count"] = exporter.reference_count
        return {kind: str(output / path.name) for kind, path in staged.items()}


def main():
    """测试代码"""
    from .card_generator import AnkiCard
    
    # 测试卡片
    test_cards = [
        AnkiCard(
            front="什么是机器学习？",
            back="机器学习是人工智能的一个分支，它使计算机能够从数据中学习。",
            card_type="qa",
            tags=["AI", "第一章"],
            source="第10页"
        ),
        AnkiCard(
            front="深度学习",
            back="深度学习是机器学习的一个子集，使用神经网络模拟人脑。",
            card_type="concept",
            tags=["AI", "第二章"],
            source="第15页"
        ),
    ]
    
    # 导出测试
    results = export_cards(test_cards, deck_name="测试牌组", output_format="all")
    
    print("✅ 导出完成:")
    for format_type, path in results.items():
        print(f"  {format_type}: {path}")


if __name__ == "__main__":
    main()
