"""本工具 APKG 中的对照索引。只记录已导出的笔记，不附上原文、草稿或个人库信息。"""

import hashlib
import json
import re
from zipfile import BadZipFile, ZIP_STORED, ZipFile


INDEX_FILE = "anki-card-generator.index.json"
FORMAT = "anki-card-generator/index-v1"
_DIGEST = re.compile(r"[0-9a-f]{64}")


def fingerprint(value):
    raw = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def index_entry(card, guid):
    # 填空直接核对含完整编号的原题面，不能使用遮盖后的 CSV 题面。
    prompt = fingerprint(card.front) if card.card_type == "qa" else ""
    return [guid, card.card_type, fingerprint(card.note_key), prompt]


def write_index(archive, entries, bidirectional, modified, concept_prompts=()):
    index = {"format": FORMAT, "bidirectional": bidirectional, "modified": modified, "notes": entries}
    # 只标出已有问答摘要中与概念卡同题的部分。保留旧版四列索引，不写入其他概念题面。
    conflicts = set(concept_prompts).intersection(row[3] for row in entries if row[1] == "qa")
    if conflicts:
        index["concept_conflicts"] = sorted(conflicts)
    archive.writestr(INDEX_FILE, json.dumps(index, separators=(",", ":")), compress_type=ZIP_STORED)


def _read_index(path):
    # 只读取本工具写入的不压缩索引。不解包文件，也不打开导入包中的数据库。
    try:
        with ZipFile(path) as archive:
            if INDEX_FILE not in archive.namelist():
                raise ValueError("旧卡包没有本工具的重导索引，请改用首次制卡的原材料。")
            info = archive.getinfo(INDEX_FILE)
            if (archive.namelist().count(INDEX_FILE) != 1 or "collection.anki2" not in archive.namelist()
                    or info.compress_type != ZIP_STORED or info.file_size != info.compress_size
                    or info.file_size > 32 * 1024 * 1024 or info.flag_bits & 1):
                raise ValueError("旧卡包索引异常或超过 32 MB，请改用首次制卡的原材料。")
            content = archive.read(info)
    except (OSError, BadZipFile, NotImplementedError, RuntimeError) as error:
        raise ValueError("无法读取旧卡包，请选择本工具生成的完整 APKG。") from error
    try:
        return json.loads(content.decode("utf-8"))
    except (ValueError, RecursionError) as error:
        raise ValueError("无法解析旧卡包索引，请重新选择文件。") from error


def _note_key(kind, sides):
    # 两列表格把教材概念卡读成问答卡。它们使用同一个 Anki 模型，正反面完全相同时只算一条。
    return ("cloze" if kind == "cloze" else "basic", sides)


class NoteIndex:
    """用同一种规则核对旧材料和旧卡包。只有旧材料能提供原始答案。"""

    def __init__(self, bidirectional, modified=None):
        self.bidirectional = bidirectional
        self.modified = modified
        self.guids = set()
        self.by_note = {}
        self.by_question = {}
        self.originals = {}

    def add(self, guid, kind, sides, prompt, original=None):
        self.guids.add(guid)
        self.by_note[_note_key(kind, sides)] = guid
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

    def __init__(self, path):
        data = _read_index(path)
        invalid = "旧卡包索引无效或包含重复笔记，请选择本工具生成的原始 APKG。"
        if (not isinstance(data, dict) or data.get("format") != FORMAT
                or type(data.get("bidirectional")) is not bool or type(data.get("modified")) is not int
                or not isinstance(data.get("notes"), list) or not data["notes"]):
            raise ValueError(invalid)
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
        conflicts = data.get("concept_conflicts", [])
        if (not isinstance(conflicts, list) or len(conflicts) > len(self.by_question)
                or any(not isinstance(key, str) or key not in self.by_question for key in conflicts)
                or len(set(conflicts)) != len(conflicts)):
            raise ValueError(invalid)
        self.protect_concepts(conflicts)
