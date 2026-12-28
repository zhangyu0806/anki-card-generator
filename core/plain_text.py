"""在辨识题型和去重前统一 Anki 导入时会合并的字符。"""

import re
import unicodedata


_CONTROLS = re.compile(r"[\x00-\x08\x0e-\x1b\x7f]")
# 补录稿中这类字符会被直接删除，不能让损坏的小数悄悄变成整数。
_JOINED_DIGITS = re.compile(r"(?<=\d)" + _CONTROLS.pattern + r"+(?=\d)")
_LINE_BREAKS = re.compile(r"\r\n?|[\v\f\x1c-\x1e]")
_SURROGATE = re.compile(r"[\ud800-\udfff]")


def has_surrogate(text):
    """JSON 转义可能留下未配对的 UTF-16 代理码，无法写入 UTF-8。"""
    return _SURROGATE.search(text) is not None


def normalize_newlines(text):
    """与 UTF-8 文本文件的通用换行一致，浏览器提交表单时会把 LF 改为 CRLF。"""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def material_text(text):
    # 保留制表符、换行和换页符，表格与正文对物理行的定义不同。
    clean = _CONTROLS.sub("", text).replace("\x1f", " ")
    return unicodedata.normalize("NFC", clean)


def would_join_digits(text):
    return _JOINED_DIGITS.search(text) is not None


def transcript_text(text):
    """按实际制卡口径处理 PDF 单页补录。无效编码不能当成可用的整页正文。"""
    if "\x00" in text or has_surrogate(text) or would_join_digits(text):
        return ""
    return material_text(normalize_newlines(text.removeprefix("\ufeff")))


def field_text(text):
    """已经分列的内容或编辑器单个字段。"""
    return _LINE_BREAKS.sub("\n", material_text(text))
