"""在辨识题型和去重前统一 Anki 导入时会合并的字符。"""

import re
import unicodedata


_CONTROLS = re.compile(r"[\x00-\x08\x0e-\x1b\x7f]")
_LINE_BREAKS = re.compile(r"\r\n?|[\v\f\x1c-\x1e]")


def material_text(text):
    # 保留制表符、换行和换页符，表格与正文对物理行的定义不同。
    clean = _CONTROLS.sub("", text).replace("\x1f", " ")
    return unicodedata.normalize("NFC", clean)


def field_text(text):
    """已经分列的内容或编辑器单个字段。"""
    return _LINE_BREAKS.sub("\n", material_text(text))
