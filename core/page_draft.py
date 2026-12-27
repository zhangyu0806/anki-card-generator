"""和补录窗口使用相同格式。摘要只核对 PDF 文件内容，不依赖名称或材料顺序。"""

import hashlib
import json
from pathlib import Path

from .plain_text import material_text


FORMAT = "anki-card-generator/pdf-text-v1"
MAX_BYTES = 8 * 1024 * 1024


def pdf_digest(pdf):
    sha = hashlib.sha256()
    with Path(pdf).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            sha.update(block)
    return sha.hexdigest()


def _encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _groups(pages, base, split):
    # 以写入文件的实际 UTF-8 字节计，计入 JSON 转义符、外层对象和页间的逗号。
    group = []
    used = base
    for row in pages:
        size = len(_encode(row))
        if base + size > MAX_BYTES:
            raise ValueError(f"补录稿第 {row['page']} 页单独超过 8 MB，请缩短后重试。")
        if used + size + bool(group) > MAX_BYTES:
            if not split:
                raise ValueError("补录稿超过 8 MB，请分段选择页码。")
            yield group
            group, used = [], base
        used += size + bool(group)
        group.append(row)
    yield group


def write_draft(pdf, path, pages, *, expected_digest=None, split=False):
    """校对稿只包含成功页及原文件摘要，避免把失败页当作空白文字覆盖。"""
    if not pages:
        raise ValueError("没有可保存的补录页。")
    digest = pdf_digest(pdf)
    if expected_digest is not None and digest != expected_digest:
        raise ValueError("识别期间原 PDF 发生变更，未写入补录稿。请核对原文件后重试。")
    data = {"format": FORMAT, "pdf_sha256": digest, "pages": []}
    groups = list(_groups(pages, len(_encode(data)), split))
    path = Path(path)
    paths = [path] + [path.with_name(f"{path.stem}-part{i}-of-{len(groups)}{path.suffix}")
                      for i in range(2, len(groups) + 1)]
    # 写第一份之前先核对整组目标。独占新建仍防止并发覆盖用户文件。
    if any(target.exists() for target in paths):
        raise FileExistsError
    for target, group in zip(paths, groups):
        with target.open("xb") as stream:
            stream.write(_encode(dict(data, pages=group)))
    return paths


def read_draft(pdf, path, *, digest=None):
    """校验补录稿后才可继续识别或制卡。与单页 TXT 间的冲突另在生成前检查。"""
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
    if digest is None:
        try:
            digest = pdf_digest(pdf)
        except OSError as exc:
            raise ValueError("无法核对 PDF，请检查原文件。") from exc
    if data.get("pdf_sha256") != digest:
        raise ValueError("补录稿与当前 PDF 不匹配，请核对材料序号和原文件。")
    seen = set()
    for row in data["pages"]:
        n, text = row["page"], row["text"]
        if type(n) is not int or not 1 <= n <= 999999999:
            raise ValueError("补录稿需要从 1 开始的有效页码。")
        if not isinstance(text, str) or not material_text(text.removeprefix("\ufeff")).strip() or "\x00" in text:
            raise ValueError(f"补录稿第 {n} 页需要有效的整页文字。")
        if n in seen:
            raise ValueError(f"补录稿第 {n} 页重复补录，请只保留一份。")
        seen.add(n)
    return data["pages"]
