"""本工具 APKG 中的对照索引。只记录已导出的笔记，不附上原文、草稿或个人库信息。"""

import hashlib
import json
import re
from pathlib import Path
from zipfile import BadZipFile, ZIP_STORED, ZipFile


INDEX_FILE = "anki-card-generator.index.json"
FORMAT = "anki-card-generator/index-v1"
PARTIAL_FORMAT = "anki-card-generator/partial-v1"
REFERENCE_FORMAT = "anki-card-generator/reference-v1"
SCOPES = {"changes": "增量", "limited": "限量", "selection": "筛选", "subset": "未覆盖全部旧笔记的"}
MAX_INDEX_BYTES = 32 * 1024 * 1024
_DIGEST = re.compile(r"[0-9a-f]{64}")


def fingerprint(value):
    raw = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def index_entry(card, guid):
    # 填空直接核对含完整编号的原题面，不能使用遮盖后的 CSV 题面。
    prompt = fingerprint(card.front) if card.card_type == "qa" else ""
    return [guid, card.card_type, fingerprint(card.note_key), prompt]


def _encode_index(fmt, entries, bidirectional, modified, concept_prompts, scope=(), legacy_conflicts=()):
    index = {"format": fmt, "bidirectional": bidirectional, "modified": modified, "notes": entries}
    if scope:
        index["scope"] = list(scope)
    # 新问答可能在后续批次出现。保留四列记录和旧版冲突标记，另存实际导出的概念题面摘要。
    if concept_prompts:
        index["concept_prompts"] = concept_prompts
    protected = set(legacy_conflicts).union(concept_prompts.values())
    conflicts = protected.intersection(row[3] for row in entries if row[1] == "qa")
    if conflicts:
        index["concept_conflicts"] = sorted(conflicts)
    content = json.dumps(index, separators=(",", ":")).encode("utf-8")
    if len(content) > MAX_INDEX_BYTES:
        raise ValueError("对照索引超过 32 MB，请按牌组分批处理。")
    return content


def write_index(archive, entries, bidirectional, modified, concept_prompts=None, scope=()):
    # 部分卡包使用独立格式标记，让旧版读取器也不会把它当成完整对照。
    content = _encode_index(PARTIAL_FORMAT if scope else FORMAT, entries, bidirectional,
                            modified, concept_prompts or {}, scope)
    archive.writestr(INDEX_FILE, content, compress_type=ZIP_STORED)


def write_reference(path, previous, entries, bidirectional, modified, concept_prompts):
    """按标识替换已修订记录。只从旧索引和本次实际打包的笔记生成，单独保存。"""
    merged = {}
    prompts = {}
    legacy = set()
    if previous is not None:
        merged.update((row[0], row) for row in previous.entries)
        prompts.update(previous.concept_prompts)
        legacy = previous.conflicts.difference(prompts.values())
        modified = max(previous.modified, modified)
        if all(row[1] == "cloze" for row in entries):
            bidirectional = previous.bidirectional
    merged.update((row[0], row) for row in entries)
    prompts.update(concept_prompts)
    content = _encode_index(REFERENCE_FORMAT, list(merged.values()), bidirectional, modified, prompts,
                            legacy_conflicts=legacy)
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
        return json.loads(content.decode("utf-8"))
    except (OSError, ValueError, RecursionError) as error:
        raise ValueError("无法读取对照文件或超过 32 MB，请选择原始 .ankiref 文件。") from error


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
        self.originals = {}

    def add(self, guid, kind, sides, prompt, original=None):
        self.guids.add(guid)
        self.by_note[_note_key(kind, sides)] = guid
        if kind == "concept":
            self.concept_guids.add(guid)
        if kind == "qa":
            self.by_question[prompt] = None if prompt in self.by_question else guid
            if original is not None:
                self.originals[guid] = original

    def exact(self, card):
        return self.by_note.get(_note_key(card.card_type, fingerprint(card.note_key)))

    def protect_concepts(self, prompts):
        # 完整匹配仍可用，只有依赖题面推断的答案修订需要暂停。
        for prompt in prompts:
            if prompt in self.by_question:
                self.by_question[prompt] = None


class PackageIndex(NoteIndex):
    """完整题目和可选的唯一问答匹配分开处理。拒绝重复标识和重复记录。"""

    def __init__(self, path, *, reference=None):
        self.is_reference = Path(path).suffix.lower() == ".ankiref" if reference is None else reference
        data = _read_reference(path) if self.is_reference else _read_index(path)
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
