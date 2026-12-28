"""和补录窗口使用相同格式。摘要只核对 PDF 文件内容，不依赖名称或材料顺序。"""

import hashlib
import json
import os
import re
from contextlib import contextmanager
from itertools import zip_longest
from pathlib import Path
from uuid import uuid4

from .output_files import write_new_files
from .plain_text import transcript_text, would_join_digits


FORMAT = "anki-card-generator/pdf-text-v1"
PROGRESS_FORMAT = "anki-card-generator/ocr-progress-v1"
MAX_BYTES = 8 * 1024 * 1024
_ORIGIN = re.compile(r"(?:[0-9a-f]{32})?(?:\.[0-9a-f]{32})*")


def pdf_digest(pdf):
    sha = hashlib.sha256()
    with Path(pdf).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            sha.update(block)
    return sha.hexdigest()


def same_pdf_file(original, current):
    """读取期间比较文件身份、大小和修改时间。补录稿与原文匹配仍以完整摘要为准。"""
    return (os.path.samestat(original, current) and original.st_size == current.st_size
            and original.st_mtime_ns == current.st_mtime_ns)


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


def _review_settings(value):
    """与网页 readSettings 一致，只转存约定的补录选项。"""
    if not isinstance(value, dict) or type(value.get("columns")) is not int or value["columns"] not in (1, 2):
        return None
    if len(value) == 1:
        return value
    if (len(value) == 4 and type(value.get("max_edge")) is int and value["max_edge"] in (900, 1600, 3000)
            and type(value.get("join_lines")) is bool and isinstance(value.get("language"), str)
            and re.fullmatch(r"[A-Za-z]{2,8}(?:-[A-Za-z0-9]{1,8}){0,5}", value["language"])):
        return value
    return None


class PendingReview:
    """保留待补页和识别设置。仅在用户明确要求时用于命令行续录。"""

    def __init__(self):
        self.sources = []
        self.settings = None
        self._missing_plan = False

    def include(self, data, *, progress=False):
        key = "review_ranges" if progress else "review_pages"
        # 旧进度首行可能为了节省空间丢掉旋转列表，但仍有语言和版式。
        if key not in data or (progress and "review_rotation" not in data and "review_rotations" not in data):
            self._missing_plan = True
        if key in data:
            settings = _review_settings(data.get("review_settings"))
            if not self.sources:
                self.settings = settings
            elif self.settings != settings:
                self.settings = None
            pairs = data.get("review_rotations", [])
            angle = None
            if progress and "review_rotation" in data:
                angle = data["review_rotation"]
                if "review_rotations" in data or type(angle) is not int or angle not in (90, 180, 270):
                    pairs = angle = None
            self.sources.append((data[key], pairs, angle, progress))

    @staticmethod
    def _numbers(rows, progress, total):
        if not isinstance(rows, list):
            return None
        numbers = []
        last = 0
        for row in rows:
            if progress:
                if not isinstance(row, list) or len(row) != 2:
                    return None
                first, end = row
                if type(first) is not int or type(end) is not int or not last < first <= end <= total:
                    return None
                numbers.extend(range(first, end + 1))
                last = end
            else:
                if type(row) is not int or not last < row <= total:
                    return None
                numbers.append(row)
                last = row
        return numbers

    @staticmethod
    def _rotations(pairs, pages):
        if not isinstance(pairs, list):
            return None
        allowed = set(pages) if pairs else set()
        last = 0
        for item in pairs:
            if (not isinstance(item, list) or len(item) != 2 or type(item[0]) is not int
                    or item[0] <= last or item[0] not in allowed or type(item[1]) is not int
                    or item[1] not in (90, 180, 270)):
                return None
            last = item[0]
        return pairs

    def merge(self, total, selection, completed, *, use_saved=False):
        if use_saved and (self._missing_plan or not self.settings or "language" not in self.settings):
            raise ValueError("备份中的识别设置或页面方向不完整，或各份设置不一致。请去掉 --use-saved-settings，"
                             "手动指定 --language、--rotate 等选项。")
        pages = rotations = None
        for rows, pairs, angle, progress in self.sources:
            numbers = self._numbers(rows, progress, total)
            if numbers is None or (pages is not None and pages != numbers):
                if use_saved:
                    raise ValueError("上次核对列表无效或各份不一致，不能沿用识别设置。请手动指定识别选项。")
                print("上次核对列表无效或各份不一致，请手动核对待补页。本次只记录指定范围。")
                return selection, []
            directions = [[n, angle] for n in numbers] if angle else self._rotations(pairs, numbers)
            if pages is None:
                pages, rotations = numbers, directions
            elif rotations != directions:
                rotations = None
        if use_saved:
            if rotations is None:
                raise ValueError("上次旋转方向无效或各份不一致，请手动指定识别选项。")
            if outside := set(selection).difference(completed, pages):
                raise ValueError(f"第 {min(outside)} 页不在上次核对列表内。请调整 --pages 或手动指定识别选项。")
        if not pages or all(n in completed for n in pages):
            return selection, []
        # 部分续录还会把未选页的原设置写入新稿。方向存疑时不能让这些页在下次被当成正向。
        if rotations is None or self._missing_plan:
            self.settings = None
        if rotations is None:
            print("上次旋转方向无效或各份不一致，请逐页核对。")
        elif self._missing_plan:
            print("上次未完整记录待补页的旋转方向，请逐页核对。未选页不沿用上次识别设置。")
        pending = [pair for pair in rotations or [] if pair[0] not in completed]
        if not use_saved:
            print("保留上次未完成的核对列表。仍只识别本次 --pages 范围，方向以本次 --rotate 为准。")
        return sorted(set(selection).union(pages)), pending


def write_draft(pdf, path, pages, *, expected_digest=None, split=False, review_pages=(), review_rotations=(),
                review_settings=None):
    """校对稿只包含成功页及原文件摘要，避免把失败页当作空白文字覆盖。"""
    pages = _checked_pages(list(pages), "每条补录需要页码和整页文字。")
    if not pages:
        raise ValueError("没有可保存的补录页。")
    digest = pdf_digest(pdf)
    if expected_digest is not None and digest != expected_digest:
        raise ValueError("识别期间原 PDF 发生变更，未写入补录稿。请核对原文件后重试。")
    data = {"format": FORMAT, "pdf_sha256": digest, "pages": []}
    if review_pages:
        data["review_pages"] = review_pages
        if review_rotations:
            data["review_rotations"] = review_rotations
        if review_settings:
            data["review_settings"] = review_settings
    # 先保正文和防止漏份、混版的标记。待核对范围和方向仅作提醒。
    marked = False
    while True:
        try:
            groups = list(_groups(pages, len(_encode(data)), split))
            if len(groups) == 1 or marked:
                break
            # 只有已保存的页可计入防漏份检查，待补页不能算作原稿。
            data["backup_pages"] = sorted(row["page"] for row in pages)
            data["backup_id"] = uuid4().hex
            marked = True
        except ValueError:
            if data.pop("review_settings", None):
                print("补录稿已接近 8 MB，未附识别设置，请手动核对。")
            elif data.pop("review_rotations", None):
                print("补录稿已接近 8 MB，未附旋转方向，请手动核对。")
            elif data.pop("review_pages", None):
                print("补录稿已接近 8 MB，未附核对列表，请手动指定核对页码。")
            elif data.pop("backup_id", None):
                print("单页已接近 8 MB，未记录备份批次，请手动核对分份版本。")
            elif data.pop("backup_pages", None):
                print("单页已接近 8 MB，无法记录整组补录页码。请核对所有分份均已保存及读取。")
            else:
                raise
    path = Path(path)
    paths = [path] + [path.with_name(f"{path.stem}-part{i}-of-{len(groups)}{path.suffix}")
                      for i in range(2, len(groups) + 1)]
    write_new_files(paths, (_encode(dict(data, pages=group)) for group in groups))
    return paths


def _merge_version(prior, current):
    """原组可补齐局部稿，但两个重存版本不能相互补齐。保留更完整的来源记录。"""
    if prior == current or (prior or "").startswith((current or "") + "."):
        return prior
    if (current or "").startswith((prior or "") + "."):
        return current
    if not current or not prior:
        raise ValueError("同一范围的分份稿不能混用有批次号和无批次号的版本。请核对原稿后重新选择。")
    raise ValueError("分份补录稿来自不同备份批次，请选用同一批次的分份。")


def read_draft(pdf, path, *, digest=None, expected_pages=None, backup_ids=None, review=None):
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
            or not isinstance(data.get("pages"), list) or not data["pages"]):
        raise ValueError(invalid)
    if digest is None:
        try:
            digest = pdf_digest(pdf)
        except OSError as exc:
            raise ValueError("无法核对 PDF，请检查原文件。") from exc
    if data.get("pdf_sha256") != digest:
        raise ValueError("补录稿与当前 PDF 不匹配，请核对材料序号和原文件。")
    pages = _checked_pages(data["pages"], invalid)
    version = data.get("backup_id")
    if "backup_id" in data and ("backup_pages" not in data or not isinstance(version, str)
                                or not re.fullmatch("[0-9a-f]{32}", version)):
        raise ValueError(invalid)
    versions = data.get("backup_origins")
    if "backup_origins" in data:
        if not version or not isinstance(versions, list):
            raise ValueError(invalid)
        for origin in versions:
            if origin is not None and (not isinstance(origin, str) or not _ORIGIN.fullmatch(origin)):
                raise ValueError(invalid)
    if "backup_pages" in data:
        numbers = data["backup_pages"]
        if (not isinstance(numbers, list) or (versions is not None and len(versions) != len(numbers)) or
                any(type(n) is not int or not 1 <= n <= 999999999 for n in numbers) or
                any(a >= b for a, b in zip(numbers, numbers[1:]))):
            raise ValueError(invalid)
        expected = set(numbers)
        if any(row["page"] not in expected for row in pages):
            raise ValueError(invalid)
        if backup_ids is not None:
            # 比对整组覆盖范围，避免新旧分份实际写入的页码恰好互补。不同范围可独立备份。
            origins = {}
            for i, n in enumerate(numbers):
                origin = version if not versions or versions[i] is None else f"{versions[i]}.{version}"
                origins[n] = _merge_version(backup_ids[n], origin) if n in backup_ids else origin
            backup_ids.update(origins)
            if any(not v or v.startswith(".") for v in origins.values()):
                print("这份分份补录稿缺少备份批次，请手动核对版本。")
        if expected_pages is not None:
            expected_pages.update(expected)
    if review is not None:
        review.include(data)
    return pages


def _checked_pages(rows, invalid):
    seen = set()
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"page", "text"}:
            raise ValueError(invalid)
        n, text = row["page"], row["text"]
        if type(n) is not int or not 1 <= n <= 999999999:
            raise ValueError("补录稿需要从 1 开始的有效页码。")
        if not isinstance(text, str) or not transcript_text(text).strip():
            if isinstance(text, str) and would_join_digits(text):
                raise ValueError(f"补录稿第 {n} 页的数字间含有控制字符，请对照原页修正后重试。")
            raise ValueError(f"补录稿第 {n} 页需要有效的整页文字。")
        if n in seen:
            raise ValueError(f"补录稿第 {n} 页重复补录，请只保留一份。")
        seen.add(n)
    return rows


def _progress_review(header, ranges, rotations, settings, completed):
    """保留旧版 1 KB 首行限制。仅当所有待补页方向完全相同时才可合写。"""
    if not ranges:
        return
    header["review_ranges"] = ranges
    if rotations:
        header["review_rotations"] = rotations
        full = dict(header, review_settings=settings) if settings else header
        if len(_encode(full)) + 1 > 1024:
            angle = rotations[0][1]
            expected = ([n, angle] for first, last in ranges for n in range(first, last + 1) if n not in completed)
            if all(pair == wanted for pair, wanted in zip_longest(rotations, expected)):
                del header["review_rotations"]
                header["review_rotation"] = angle
        if len(_encode(header)) + 1 > 1024:
            header.pop("review_rotations", None)
            header.pop("review_rotation", None)
            print("旋转设置过多，进度文件未附旋转方向，请手动核对。")
    elif settings and len(_encode(dict(header, review_rotations=[], review_settings=settings))) + 1 <= 1024:
        # 明确记录正向，和首行空间不足时未能记录方向的进度文件区别开。
        header["review_rotations"] = []
    if len(_encode(header)) + 1 > 1024:
        del header["review_ranges"]
        print("选页范围过于零散，进度文件未附核对列表，请记下原页码。")
    elif settings:
        header["review_settings"] = settings
        if len(_encode(header)) + 1 > 1024:
            del header["review_settings"]
            print("进度文件首行已满，未附识别设置，请手动核对。")


@contextmanager
def save_progress(output, digest, completed, pdf, original, *, review_ranges=(), review_rotations=(),
                  review_settings=None):
    """收到新增页才新建恢复文件。追加完整行，避免每页重写数 MB 的已识别文字。"""
    path = output.with_suffix(".ocr-progress")
    if path.exists() or path.is_symlink():
        raise ValueError(f"恢复文件已存在。请用 --resume-from 读取 {path.name}，并另选输出名。")
    stream = identity = None
    size = 0

    def record(row):
        nonlocal stream, identity, size
        # 写入前做轻量检查，避免将换过文件后的新页追加到旧进度。最终稿仍核对整个 PDF。
        if not same_pdf_file(original, pdf.stat()):
            raise ValueError("识别期间原 PDF 发生变更，已停止保存识别结果。请核对原文件后重试。")
        if stream is None:
            stream = path.open("xb")
            identity = os.fstat(stream.fileno())
            print(f"正在保存识别进度到 {path}。如意外退出，可用 --resume-from 续录。", flush=True)
            header = {"format": PROGRESS_FORMAT, "pdf_sha256": digest, "prior": len(completed)}
            _progress_review(header, review_ranges, review_rotations, review_settings, completed)
            stream.write(_encode(header) + b"\n")
            for prior in completed.values():
                stream.write(_encode(prior) + b"\n")
        stream.write(_encode(row) + b"\n")
        stream.flush()
        size = stream.tell()

    try:
        yield record
    finally:
        if stream is not None:
            stream.close()
    # 仅成功写完正式稿后移除本次创建的进度文件。中途报错时仍可单独续录。
    if stream is not None:
        try:
            current = path.lstat()
            if identity and os.path.samestat(identity, current) and current.st_size == size:
                path.unlink()
            else:
                print(f"恢复文件 {path} 已有变化，已保留。请核对后妥善保管。")
        except OSError:
            print(f"未能清理本次恢复文件 {path}，其中含有识别文字，请妥善保管。")


def read_progress(path, digest, *, review=None):
    """先校验原稿，再应用本次已经完整写入的页。末行写到一半时只重试该页。"""
    invalid = "识别恢复文件不完整或格式无效，请核对原稿。"
    try:
        with path.open("rb") as stream:
            first = stream.readline(1024)
            if not first.endswith(b"\n"):
                raise ValueError(invalid)
            header = json.loads(first.decode("utf-8"))
            if (not isinstance(header, dict) or header.get("format") != PROGRESS_FORMAT
                    or type(header.get("prior")) is not int or header["prior"] < 0):
                raise ValueError(invalid)
            if header.get("pdf_sha256") != digest:
                raise ValueError("识别恢复文件与当前 PDF 不匹配，请核对原文件。")
            prior, changes = [], []
            while raw := stream.readline(MAX_BYTES + 1):
                if len(raw) > MAX_BYTES:
                    raise ValueError(invalid)
                if not raw.endswith(b"\n"):
                    print("已忽略恢复文件末尾未写完的一页，请核对识别范围。")
                    break
                rows = prior if len(prior) < header["prior"] else changes
                rows.append(json.loads(raw.decode("utf-8")))
    except (OSError, UnicodeError, json.JSONDecodeError, RecursionError) as exc:
        raise ValueError(invalid) from exc
    if not changes:
        raise ValueError("恢复文件没有完整的新增页，请使用原材料和原稿重新识别。")
    completed = {row["page"]: row for row in _checked_pages(prior, invalid)}
    completed.update((row["page"], row) for row in _checked_pages(changes, invalid))
    if review is not None:
        review.include(header, progress=True)
    return list(completed.values())
