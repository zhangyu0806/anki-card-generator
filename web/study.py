"""按导出顺序读取网页自己生成的卡包。无需重新上传教材或打开个人 Anki 库。"""

import re
import sqlite3
from contextlib import closing, contextmanager
from html import unescape
from pathlib import Path
from shutil import copyfileobj
from tempfile import TemporaryDirectory
from zipfile import BadZipFile, ZipFile

from core.anki_exporter import CLOZE_MODEL_ID, MODEL_ID, REVERSE_MODEL_ID
from core.card_generator import AnkiCard
from core.note_editor import card_side


MEMORY_LIMIT = 16 * 1024 * 1024
WEB_PACKAGE = re.compile(r"anki-[a-f0-9]{32}_[0-9]{8}_[0-9]{6}_[a-f0-9]{12}\.apkg")


@contextmanager
def _collection(package):
    # 小包优先在内存读取。较大的包和不支持 deserialize 的 Python 使用临时目录。
    with ZipFile(package) as archive:
        info = archive.getinfo("collection.anki2")
        if hasattr(sqlite3.Connection, "deserialize") and info.file_size <= MEMORY_LIMIT:
            with closing(sqlite3.connect(":memory:")) as db:
                db.deserialize(archive.read(info))
                yield db
        else:
            with TemporaryDirectory() as folder:
                path = Path(folder) / "collection.anki2"
                with archive.open(info) as src, path.open("wb") as dest:
                    copyfileobj(src, dest)
                with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
                    yield db


def study_side(output, data):
    if not isinstance(data, dict):
        raise ValueError("请选择要自测的笔记。")
    filename = data.get("filename")
    if not isinstance(filename, str) or not WEB_PACKAGE.fullmatch(filename):
        raise ValueError("请选择本次生成的 Anki 卡包。")
    index, position = data.get("index"), data.get("position", 0)
    if type(index) is not int or not 0 <= index < 2**63 or type(position) is not int:
        raise ValueError("请检查笔记和复习序号。")
    path = Path(output) / filename
    if path.is_symlink() or not path.is_file():
        raise ValueError("卡包已移除，请重新生成后自测。")
    try:
        with _collection(path) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA query_only=ON")
            # 批次按材料顺序写入，各子牌组中的笔记也保持原顺序。这里用排除后的序号。
            row = db.execute("SELECT mid, flds FROM notes ORDER BY id LIMIT 1 OFFSET ?", (index,)).fetchone()
    except (OSError, BadZipFile, KeyError, sqlite3.Error) as exc:
        raise ValueError("无法读取卡包，请重新生成后自测。") from exc
    if not row or row[0] not in (MODEL_ID, REVERSE_MODEL_ID, CLOZE_MODEL_ID) or not isinstance(row[1], str):
        raise ValueError("找不到对应的笔记，请重新生成。")
    model, fields = row
    values = fields.split("\x1f")
    if len(values) != 4:
        raise ValueError("卡包字段不完整，请重新生成。")
    # 仅反解本工具的 _anki_field 编码，先还原换行才能保留用户写的字面量 <br>。
    front, back = (unescape(field.replace("<br>", "\n")) for field in values[:2])
    card = AnkiCard(front, back, "cloze" if model == CLOZE_MODEL_ID else "qa", [], "")
    return card_side(card, position, model == REVERSE_MODEL_ID, data.get("reveal") is True)
