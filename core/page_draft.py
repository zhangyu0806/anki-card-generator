"""和补录窗口使用相同格式。摘要只核对 PDF 文件内容，不依赖名称或材料顺序。"""

import hashlib
import json
from pathlib import Path


FORMAT = "anki-card-generator/pdf-text-v1"
MAX_BYTES = 8 * 1024 * 1024


def pdf_digest(pdf):
    sha = hashlib.sha256()
    with Path(pdf).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            sha.update(block)
    return sha.hexdigest()


def write_draft(pdf, path, pages):
    """校对稿只包含成功页及原文件摘要，避免把失败页当作空白文字覆盖。"""
    if not pages:
        raise ValueError("没有可保存的补录页。")
    data = {"format": FORMAT, "pdf_sha256": pdf_digest(pdf), "pages": pages}
    raw = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
    if len(raw) > MAX_BYTES:
        raise ValueError("补录稿超过 8 MB，请分段选择页码。")
    with Path(path).open("xb") as stream:
        stream.write(raw)


def read_draft(pdf, path):
    """返回逐页补录。页号、重复和文字校验与单页 TXT 一起在生成前执行。"""
    try:
        with Path(path).open("rb") as stream:
            raw = stream.read(MAX_BYTES + 1)
    except OSError as exc:
        raise ValueError("无法读取补录稿，请检查文件路径。") from exc
    if len(raw) > MAX_BYTES:
        raise ValueError("补录稿超过 8 MB，请检查文件。")
    invalid = "请使用「下载补录稿」保存的 JSON 文件。"
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except (ValueError, RecursionError) as exc:
        raise ValueError(invalid) from exc
    if (not isinstance(data, dict) or data.get("format") != FORMAT
            or not isinstance(data.get("pages"), list) or not data["pages"]
            or not all(isinstance(row, dict) and set(row) == {"page", "text"} for row in data["pages"])):
        raise ValueError(invalid)
    try:
        digest = pdf_digest(pdf)
    except OSError as exc:
        raise ValueError("无法核对 PDF，请检查原文件。") from exc
    if data.get("pdf_sha256") != digest:
        raise ValueError("补录稿与当前 PDF 不匹配，请核对材料序号和原文件。")
    return data["pages"]
