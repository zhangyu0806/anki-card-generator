"""调用本机已有的 OCR 引擎。只有显式选择的单页才会被渲染和识别。"""

import argparse
from base64 import b64decode
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager, suppress
from functools import partial
from io import BytesIO
import math
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
from threading import Lock

from .console import prepare_console
from .output_files import write_new_files
from .page_draft import PendingReview, pdf_digest, read_draft, read_progress, save_progress, write_draft
from .pdf_parser import PageRangeError, page_numbers, page_ranges
from .plain_text import transcript_text
from .choices import QUESTION, QUESTION_LABEL, choice_block, option_line, scored_choice_row
from .cloze import BLANK
from .qa import (ANSWER, INDEXED_QUESTION, blank_sides, join_blank_fragments, join_page_regions,
                 measurement_blank_pair, repairable_blank_key)


class OCRError(ValueError):
    """可直接展示的提示，避免把底层错误、材料内容或临时路径传给网页。"""


# PDFium 在同一进程内不能并发调用。渲染结束后即释放锁，识别在独立进程运行。
_render_lock = Lock()
_OCR_TIMEOUT = 45
ROTATIONS = (0, 90, 180, 270)
EDGE_LIMITS = (3000, 1600, 900)
COLUMNS = (1, 2)
_LANGUAGE = re.compile(r"[a-zA-Z]{2,8}(?:-[a-zA-Z0-9]{1,8})*")
_CHINESE = r"\u3400-\u9fff\uf900-\ufaff，。！？：；、（）【】《》“”‘’…"
_BETWEEN_CHINESE = re.compile(rf"(?<=[{_CHINESE}]) +(?=[{_CHINESE}])")


_WINDOWS_SCRIPT = Path(__file__).resolve().with_name("windows_ocr.ps1")


def check_windows_files():
    """只核对本机文件。直到用户选择识别时才启动 PowerShell 或查询语言。"""
    if os.name != "nt" or not os.environ.get("SystemRoot"):
        raise OCRError("此处需要 Windows 本机文字识别。也可将校对好的文字按页补录。")
    try:
        script_text = _WINDOWS_SCRIPT.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError):
        script_text = ""
    if not script_text.strip() or "\0" in script_text:
        raise OCRError("项目识别脚本 core/windows_ocr.ps1 缺失或无法读取。"
                       "请保留原目录，将完整项目重新解压到新目录。也可手动补录。")
    exe = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    try:
        available = exe.is_file()
    except OSError:
        available = False
    if not available:
        raise OCRError("未找到 Windows PowerShell，无法使用本机识别。可手动补录或读取补录稿。")
    return exe, _WINDOWS_SCRIPT


def _windows_command():
    exe, script = check_windows_files()
    return [str(exe), "-NoProfile", "-NonInteractive", "-File", str(script)]


class _WindowsBatch:
    """一个批次只保留一个识别进程。每次只发送一张临时图片的路径。"""

    def __init__(self, language, *, join_lines=False):
        self.language = language
        self.bounds = ["-LineBounds"] if join_lines else []
        self.process = None
        self.io = ThreadPoolExecutor(max_workers=1)

    def _stop(self, *, abort=False):
        process, self.process = self.process, None
        if process is not None:
            with suppress(BrokenPipeError), process:
                if not abort:
                    try:
                        process.stdin.close()
                        process.wait(timeout=1)
                        return
                    except (OSError, subprocess.TimeoutExpired):
                        pass
                process.kill()

    def close(self):
        try:
            self._stop()
        finally:
            self.io.shutdown()

    @staticmethod
    def _exchange(process, image):
        try:
            process.stdin.write((str(image) + "\n").encode("utf-8"))
            process.stdin.flush()
            line = process.stdout.readline()
            if not line.endswith(b"\n"):
                raise EOFError
            return b64decode(line.rstrip(b"\r\n"), validate=True).decode("utf-8")
        except (EOFError, OSError, ValueError) as exc:
            raise OCRError("Windows 文字识别中断，请重试本页或手动补录。") from exc

    def read(self, image):
        if self.process is not None and self.process.poll() is not None:
            self._stop()
        if self.process is None:
            self.process = subprocess.Popen(
                [*_windows_command(), "-Language", self.language, "-Batch", *self.bounds],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        try:
            # 管道读写也受超时限制。失败或中断时先结束进程，再清理本页图片。
            return self.io.submit(self._exchange, self.process, image).result(timeout=_OCR_TIMEOUT)
        except BaseException:
            self._stop(abort=True)
            raise


def _windows(*args, batch=None):
    try:
        if batch is not None:
            return batch.read(*args)
        result = subprocess.run(
            [*_windows_command(), *map(str, args)],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=_OCR_TIMEOUT,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    except (subprocess.TimeoutExpired, TimeoutError) as exc:
        raise OCRError("本页识别超时，请重试或手动补录。") from exc
    except OSError as exc:
        raise OCRError("无法启动本机文字识别，请检查 Windows PowerShell 是否可用。") from exc
    if result.returncode == 20:
        raise OCRError("本机没有可用的所选识别语言，请重新选择或手动补录。")
    if result.returncode:
        raise OCRError("Windows 文字识别未完成，请检查本机识别组件或手动补录。")
    try:
        return result.stdout.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise OCRError("无法读取本机识别结果，请手动补录。") from exc


def languages():
    available = [line for line in _windows().splitlines() if _LANGUAGE.fullmatch(line)]
    if not available:
        raise OCRError("本机没有可用的文字识别语言，请手动补录。")
    return available


def _save_columns(image, ink, target, top, bottom):
    """按正文中线分栏，不截断穿过中线的文字，也不把单侧空白当作完整识别。"""
    width = image.width
    middle = width // 2
    gap = max(1, round(width * 0.005))
    with ink.crop((0, top, width, bottom)) as body:
        occupied = body.getprojection()[0]
    if (not any(occupied[:middle]) or not any(occupied[middle:])
            or any(occupied[middle - gap:middle + gap])):
        raise OCRError("正文中间没有连续留白，或一栏为空。请改用整页识别或手动补录。")
    paths = []
    for name, left, right in (("left.png", 0, middle), ("right.png", middle, width)):
        path = target.with_name(name)
        with image.crop((left, top, right, bottom)) as part:
            part.save(path, format="PNG")
        paths.append(path)
    return paths


def _ink_mask(image, columns):
    """等宽双栏允许整张纸是同一种浅色。任意通道相差一个色阶也算有内容。"""
    from PIL import ImageChops

    if columns == 2 and image.mode in {"RGB", "L"}:
        paper = image.getpixel((0, 0))
        channels = paper if isinstance(paper, tuple) else (paper,)
        if (min(channels) >= 224
                and all(image.getpixel((x, y)) == paper
                        for x in (0, image.width - 1) for y in (0, image.height - 1))):
            mask = None
            for band, shade in enumerate(channels):
                with image.getchannel(band) as plane:
                    diff = plane.point(lambda value: int(value != shade), mode="1")
                if mask is None:
                    mask = diff
                else:
                    with mask, diff:
                        mask = ImageChops.logical_or(mask, diff)
            if mask.histogram()[0] >= image.width * image.height * 0.8:
                return mask
            mask.close()
    with image.convert("L") as gray:
        return gray.point(lambda value: int(value < 255), mode="1")


def _save_regions(image, target, columns=1):
    """孤立的页眉页脚可能干扰正文识别。仅在空白间隔内分区，保留所有着色内容。"""
    width, height = image.size
    with _ink_mask(image, columns) as ink:
        lines = [y for y, content in enumerate(ink.getprojection()[1]) if content]
        header = next(((a + b) // 2 for a, b in zip(lines, lines[1:])
                       if a <= height * 0.05 and b - a >= max(2, height * 0.03)), None)
        footer = next(((a + b) // 2 for a, b in zip(lines, lines[1:])
                       if b >= height * 0.9 and b - a >= max(2, height * 0.1)), None)
        if columns == 1 and header is None and footer is None:
            image.save(target, format="PNG")
            return [target]
        # 只有顶、底两行时，两个候选分隔点可能位于同一片空白。
        if header == footer:
            header = None
        regions = [(target, header or 0, footer or height)]
        if header:
            regions.insert(0, (target.with_name("header.png"), 0, header))
        if footer:
            regions.append((target.with_name("footer.png"), footer, height))
        padding = max(8, round(width * 0.03))
        paths = []
        for path, top, bottom in regions:
            if columns == 2 and path == target:
                paths.extend(_save_columns(image, ink, target, top, bottom))
                continue
            with ink.crop((0, top, width, bottom)) as mask:
                left, y1, right, y2 = mask.getbbox()
            box = (max(0, left - padding), max(top, top + y1 - padding),
                   min(width, right + padding), min(bottom, top + y2 + padding))
            with image.crop(box) as part:
                part.save(path, format="PNG")
            paths.append(path)
        return paths


@contextmanager
def _page_image(path, number, max_edge, rotation):
    import pypdfium2 as pdfium

    if type(number) is not int or not 1 <= number <= 999999999:
        raise OCRError("请输入从 1 开始的 PDF 页码，最多 9 位。")
    if type(rotation) is not int or rotation not in ROTATIONS:
        raise OCRError("顺时针旋转角度只能是 0、90、180 或 270 度。")
    try:
        with _render_lock, closing(pdfium.PdfDocument(path)) as doc:
            if number > len(doc):
                raise OCRError(f"第 {number} 页超过文件总页数 {len(doc)}。")
            with closing(doc[number - 1]) as page:
                width, height = page.get_size()
                if not all(math.isfinite(n) and n > 0 for n in (width, height)):
                    raise OCRError("页面尺寸无效，请检查原文件。")
                # PDFium 包装层按像素向上取整，除法舍入可能让长边多出一个像素。
                scale = min(3, math.nextafter(max_edge / max(width, height), 0))
                with closing(page.render(scale=scale, rotation=rotation)) as bitmap, bitmap.to_pil() as image:
                    yield image
    except OCRError:
        raise
    except (pdfium.PdfiumError, OSError, IndexError, ValueError, OverflowError) as exc:
        raise OCRError("无法读取此页图像，请检查文件、页码或密码保护。") from exc


def page_preview(path, number, rotation=0):
    """保留整页排版供人工比对。预览不启动识别进程，不写入导出目录。"""
    with _page_image(path, number, 2000, rotation) as image, BytesIO() as output:
        image.save(output, format="PNG")
        return output.getvalue()


def _render(path, number, target, rotation, max_edge, columns):
    with _page_image(path, number, max_edge, rotation) as image:
        return _save_regions(image, target, columns)


def _sloped_line(ink, bounds, height, angle):
    """轻微歪斜时，逐列验证笔画连续、等厚，且走向与文字大致一致。"""
    left, top, right, bottom = bounds
    width = right - left
    if width < 12 or bottom - top > 0.15 * height + 0.1 * width:
        return False
    with ink.crop(bounds) as stroke:
        pixels = stroke.tobytes()
    centers = []
    thickness = set()
    for x in range(width):
        column = pixels[x::width]
        start, end = column.find(255), column.rfind(255)
        depth = end + 1 - start
        if start < 0 or depth > 0.15 * height or column.count(255) != depth:
            return False
        thickness.add(depth)
        centers.append((start + end) / 2)
    if max(thickness) - min(thickness) > 1:
        return False
    span = width // 4
    slope = (sum(centers[-span:]) - sum(centers[:span])) / span / (width - span)
    if not 0.009 <= abs(slope) <= 0.09 or abs(slope - math.tan(angle)) > 0.045:
        return False
    middle = sum(centers) / width
    return all(abs(y - middle - (x - (width - 1) / 2) * slope) <= 0.75 for x, y in enumerate(centers))


def _printed_blank(get_image, angle, start, stop, center, height, before, after):
    """只认文字底部两端留白、连续且较细的横线。单凭间距不能推断填空。"""
    if abs(angle) > math.radians(5) or not 1.1 * height < stop - start <= 8 * height:
        return False
    before, after = (_BETWEEN_CHINESE.sub("", part) for part in (before, after))
    prompt = QUESTION.match(before)
    if not prompt or ANSWER.search(before):
        return False
    rest = before[prompt.end():] + " ___ " + after
    if (re.search(QUESTION_LABEL, rest, re.I) or INDEXED_QUESTION.search(rest)
            or BLANK.search(before + " " + after)):
        return False
    candidate = before + " ___ " + after
    if len(ANSWER.findall(after)) == 1:
        try:
            if not blank_sides(candidate):
                return False
        except ValueError:
            return False
    elif not repairable_blank_key(candidate):
        return False
    return _underline(get_image, angle, start, stop, center, height, after)


def _underline(get_image, angle, start, stop, center, height, after):
    """校验一处间隙的原图，单空和多空使用同样的笔画与位置要求。"""
    image = get_image()
    if image is None:
        return False
    if angle:
        # WinRT 的文字框在校正过角度的坐标中。只为核对横线将间隙中心映回原图。
        x, y = (start + stop - image.width) / 2, center - image.height / 2
        c, s = math.cos(angle), math.sin(angle)
        dx = round((c - 1) * x - s * y)
        start += dx
        stop += dx
        center += s * x + (c - 1) * y
    top = max(0, int(center - 0.6 * height))
    bottom = min(image.height, math.ceil(center + height))
    if start < 0 or stop > image.width or bottom <= top:
        return False
    with image.crop((start, top, stop, bottom)) as strip, strip.convert("L") as grey:
        with grey.point(lambda pixel: 255 if pixel < 185 else 0) as ink:
            bounds = ink.getbbox()
            if bounds is None:
                return False
            left, y, right, end = bounds
            width, depth = right - left, end - y
            level = top + (end + y) / 2 - center
            # 全角左括号的字形靠右，文字框到前一词的距离还包含半格标点留白。
            gap = strip.width
            if after.startswith("（"):
                gap -= min(gap - right, height / 2)
            if (left < 1 or right >= strip.width
                    or width < max(1.3 * height, 0.55 * gap) or not 0.30 * height <= level <= 0.88 * height):
                return False
            if depth <= max(1, 0.15 * height) and ink.histogram()[255] >= 0.85 * width * depth:
                return all(ink.getprojection()[0][left:right])
            return _sloped_line(ink, bounds, height, angle)


def _multiple_blanks(get_image, angle, gaps, groups):
    """只尝试同一行由短连接词分隔的 2 至 4 处空。须有完整答标且每一处都有横线。"""
    if not 2 <= len(gaps) <= 4 or len(groups) != len(gaps) + 1 or abs(angle) > math.radians(5):
        return None
    if any(not 1.1 * height < stop - start <= 8 * height for start, stop, _, height in gaps):
        return None
    parts = [_BETWEEN_CHINESE.sub("", group.strip()) for group in groups]
    if not (candidate := join_blank_fragments(parts)):
        return None
    if all(_underline(get_image, angle, *bounds, after) for bounds, after in zip(gaps, parts[1:])):
        return candidate
    return None


def _join_fragments(raw, image_path=None):
    with ExitStack() as stack:
        image = None

        def get_image():
            nonlocal image
            if image_path is not None and image is None:
                from PIL import Image
                image = stack.enter_context(Image.open(image_path))
            return image

        try:
            return _merge_fragments(raw, get_image)
        except OSError as exc:
            raise OCRError("无法读取原图核对填空横线，请关闭按行合并后重试。") from exc


def _split_choice(bands, index, parts):
    # 全角括号两侧的留白可能略超普通字距。只放宽同高的三个专用片段，且下一行要对齐。
    if len(parts) != 3 or index + 1 >= len(bands):
        return False
    center, _, following = bands[index + 1]
    height = max(part[2] for part in parts)
    if (len(following) != 1 or not height <= center - bands[index][0] <= 3 * height
            or abs(following[0][0] - parts[0][0]) > height or not 0.6 * height <= following[0][2] <= 1.4 * height
            or min(part[2] for part in parts) < 0.75 * height
            or any(not 0 <= b[0] - a[1] <= 1.4 * height for a, b in zip(parts, parts[1:]))):
        return False
    return scored_choice_row(*(part[3].strip() for part in parts), following[0][3].strip())


def _join_numeric_options(bands, rows):
    """只连同一组对齐的选项标号和数值，不能放宽整页的分栏间距。"""
    for first in range(1, len(rows) - 2):
        if len(rows[first]) != 2 or not re.fullmatch(r"[AＡ][.．、]", rows[first][0]) or len(rows[first - 1]) != 1:
            continue
        prompt = _BETWEEN_CHINESE.sub("", rows[first - 1][0])
        if not QUESTION.match(prompt) or not re.search(r"[?？]", prompt):
            continue
        parts = bands[first][2]
        if len(parts) != 2:
            continue
        left, column = parts[0][0], parts[1][0]
        height = max(part[2] for part in parts)
        end = first
        while end < min(first + 8, len(rows)) and len(rows[end]) == 2:
            center, _, pair = bands[end]
            if len(pair) != 2:
                break
            label, value = pair
            if (not re.fullmatch(r"[A-HＡ-Ｈ][.．、]", label[3]) or not re.fullmatch(r"[0-9０-９]{1,6}", value[3])
                    or label[3][-1] != rows[first][0][-1]
                    or not 0 <= value[0] - label[1] <= 1.6 * height
                    or abs(label[0] - left) > 0.3 * height or abs(value[0] - column) > 0.3 * height
                    or not all(0.8 * height <= item[2] <= 1.2 * height for item in pair)
                    or not height <= center - bands[end - 1][0] <= 3 * height):
                break
            end += 1
        if (not 2 <= end - first <= 8 or end == len(rows) or len(rows[end]) != 1
                or not height <= bands[end][0] - bands[end - 1][0] <= 3 * height
                or any(abs(bands[i][2][0][0] - left) > height or not 0.75 * height <= bands[i][1] <= 1.6 * height
                       for i in (first - 1, end))):
            continue
        # 复用制卡规则核对从 A 开始的连续选项、题干预填和另列的答案，保留识别出的原始文字。
        choices = [" ".join(row) for row in rows[first:end]]
        check = [prompt, *choices, _BETWEEN_CHINESE.sub("", rows[end][0])]
        if not ANSWER.match(check[-1]):
            continue
        if end + 1 < len(rows):
            check.append(_BETWEEN_CHINESE.sub("", " ".join(rows[end + 1])))
        block = choice_block(check)
        if block and block.filled and block.sides and len(block.options) == len(choices):
            for i, choice in enumerate(choices, first):
                rows[i] = [choice]


def _join_measurement_keys(bands, rows, get_image, angle):
    """核对带印刷横线的量名与单位。只接紧邻、左对齐且单独成行的数字答标。"""
    for i in range(len(rows) - 1):
        center, _, parts = bands[i]
        following, _, answers = bands[i + 1]
        if (len(parts) not in (2, 3) or len(rows[i]) != len(parts) or len(answers) != 1
                or len(rows[i + 1]) != 1):
            continue
        # 同高的独立题号不属于题干，继续保留为空行隔开的原片段。
        if len(parts) == 3 and not re.fullmatch(r"[0-9０-９]{1,4}[.．、)]?", parts[0][3].strip()):
            continue
        prompt, unit = parts[-2:]
        key = answers[0]
        height = prompt[2]
        if (not height <= following - center <= 3 * height or abs(key[0] - prompt[0]) > 0.6 * height
                or not all(0.55 * height <= box[2] <= 1.4 * height for box in (key, unit))
                or not 1.1 * height < unit[0] - prompt[1] <= 8 * height):
            continue
        left, right, value = (_BETWEEN_CHINESE.sub("", box[3].strip()) for box in (prompt, unit, key))
        if not measurement_blank_pair(left, right, value):
            continue
        if i + 2 < len(rows) and any(ANSWER.match(_BETWEEN_CHINESE.sub("", row.strip())) or option_line(row)
                                     for row in rows[i + 2]):
            continue
        if _underline(get_image, angle, prompt[1], unit[0], center, height, right):
            rows[i][-2:] = [" ___ ".join(rows[i][-2:]) + "\n" + rows[i + 1][0]]
            rows[i + 1] = []


def _merge_fragments(raw, get_image):
    """只重排当前裁剪区域。按文字框中线分组，再从左到右连接相邻、字号接近的片段。"""
    boxes = []
    angle = 0
    for i, row in enumerate(raw.splitlines()):
        if not i and re.fullmatch(r"Angle=-?\d{1,6}", row):
            angle = math.radians(int(row[6:]) / 1000)
            continue
        if not row.strip():
            continue
        match = re.fullmatch(r"(\d{1,5}),(\d{1,5}),(\d{1,5}),(\d{1,5})"
                             r"(?:,(\d{1,5}),(\d{1,5}),(\d{1,5}))?\t(.*)", row)
        if not match:
            raise OCRError("无法读取文字位置，请关闭按行合并后重试。")
        left, top, right, bottom = map(int, match.groups()[:4])
        if left >= right or top >= bottom:
            raise OCRError("无法确定文字范围，请关闭按行合并后重试。")
        center, height, text = (top + bottom) / 2, bottom - top, match[8]
        # 引擎可能把下划线左右的词合成一行。只核对能与原文逐词对齐的最宽间隔。
        if match[5]:
            start, stop, split = map(int, match.groups()[4:7])
            words = text.split(" ")
            if left < start < stop < right and 0 < split < len(words):
                before, after = " ".join(words[:split]), " ".join(words[split:])
                if _printed_blank(get_image, angle, start, stop, center, height, before, after):
                    text = before + " ___ " + after
        boxes.append((center, left, right, height, text))

    bands = []
    for center, left, right, height, text in sorted(boxes):
        # 固定本行首片段的中心，避免斜排的几行逐段串联。
        if not bands or center - bands[-1][0] > 0.3 * min(height, bands[-1][1]):
            bands.append((center, height, []))
        bands[-1][2].append((left, right, height, text))

    rows = []
    for index, (center, _, parts) in enumerate(bands):
        parts.sort()
        groups = []
        fragments = []
        gaps = []
        for left, right, height, text in parts:
            if fragments:
                gap = left - last_right
                larger = max(height, last_height)
                if larger > 2 * min(height, last_height) or not -0.15 * larger <= gap <= 1.1 * larger:
                    # 相距太远或明显重叠的内容不当作同一句。留空行，防止跨列匹配问答。
                    if min(height, last_height) >= larger * 0.65:
                        gaps.append((last_right, left, center, larger))
                    groups.append(" ".join(fragments))
                    fragments = []
            fragments.append(text)
            last_right, last_height = right, height
        groups.append(" ".join(fragments))
        if len(groups) > 1 and _split_choice(bands, index, parts):
            groups = [" ".join(groups)]
        elif len(groups) == 2 and gaps and _printed_blank(get_image, angle, *gaps[0], *groups):
            groups = [" ___ ".join(groups)]
        elif len(groups) > 2 and (line := _multiple_blanks(get_image, angle, gaps, groups)):
            groups = [line]
        rows.append(groups)

    _join_numeric_options(bands, rows)
    if abs(angle) <= math.radians(5):
        _join_measurement_keys(bands, rows, get_image, angle)
    lines = []
    for groups in rows:
        if not groups and lines and not lines[-1]:
            continue  # 题号、填空及答案已经一起输出，并留了空行。
        # 多个独立片段同高时，上一行的右栏也不能接下一行的左栏。
        if len(groups) > 1 and lines and lines[-1]:
            lines.append("")
        lines.append("\n\n".join(groups))
        if len(groups) > 1:
            lines.append("")
    return "\n".join(lines).strip()


def recognize_page(path, number, language, rotation=0, *, max_edge=EDGE_LIMITS[0], columns=1,
                   join_lines=False, _reader=None):
    if not isinstance(language, str) or not _LANGUAGE.fullmatch(language):
        raise OCRError("请选择有效的识别语言。")
    if type(max_edge) is not int or max_edge not in EDGE_LIMITS:
        raise OCRError("请选择有效的识别尺寸。")
    if type(columns) is not int or columns not in COLUMNS:
        raise OCRError("请选择整页或双栏识别。")
    with TemporaryDirectory() as folder:
        image = Path(folder) / "page.png"
        images = _render(path, number, image, rotation, max_edge, columns)
        parts = []
        bounds = ["-LineBounds"] if join_lines else []
        read = _reader or partial(_windows, "-Language", language, *bounds, "-ImagePath")
        for item in images:
            raw = read(item)
            value = (_join_fragments(raw, item) if join_lines else raw).strip()
            if not value and item.name in ("left.png", "right.png"):
                side = "左" if item.name == "left.png" else "右"
                raise OCRError(f"{side}栏没有识别出文字，请调整尺寸或改用整页识别。")
            if language.lower().split("-")[0] == "zh":
                # 先合并分词空格，再判断下一栏开头的「答 案 ：」是否需要隔行。
                value = _BETWEEN_CHINESE.sub("", value)
            parts.append(value)
        raw = "\n\n".join(parts) if join_lines else join_page_regions(parts)
    text = "\n".join(line.strip() for line in raw.splitlines()).strip()
    if not transcript_text(text).strip():
        raise OCRError("这一页未识别出文字，请核对页码、识别语言或手动补录。")
    return text


def selected_pages(path, spec):
    """只核对实际页数和选页范围，不渲染页面或加载识别引擎。"""
    import pypdfium2 as pdfium

    try:
        with _render_lock, closing(pdfium.PdfDocument(path)) as doc:
            total = len(doc)
    except (pdfium.PdfiumError, OSError, ValueError) as exc:
        raise OCRError("无法读取 PDF，请检查文件或密码保护。") from exc
    try:
        return total, sorted(page_numbers(spec, total))
    except PageRangeError as exc:
        raise OCRError(str(exc)) from exc


def recognize_pages(path, spec, language, *, completed=(), redo_selected=False, rotation=0,
                    page_rotations=None, max_edge=EDGE_LIMITS[0], columns=1, join_lines=False):
    """先核对整个范围，再逐页返回。单页无文字或读取失败不影响后续页。"""
    yield from _recognize_selection(path, selected_pages(path, spec), language, completed=completed,
                                    redo_selected=redo_selected, rotation=rotation, page_rotations=page_rotations,
                                    max_edge=max_edge, columns=columns, join_lines=join_lines)


def _recognize_selection(path, selection, language, *, completed=(), redo_selected=False, rotation=0,
                         page_rotations=None, max_edge=EDGE_LIMITS[0], columns=1, join_lines=False):
    total, numbers = selection
    if completed and max(completed) > total:
        raise OCRError(f"补录稿第 {max(completed)} 页超过文件总页数 {total}。")
    if completed and not redo_selected:
        numbers = [n for n in numbers if n not in completed]
    angles = page_rotations or {}
    if angles.keys() - set(numbers):
        raise OCRError("旋转设置含有本次未识别的页码。")
    if not numbers:
        return
    if language not in languages():
        raise OCRError("本机没有可用的所选识别语言，请重新选择或手动补录。")
    with ExitStack() as scope:
        options = dict(max_edge=max_edge, columns=columns)
        if join_lines:
            options["join_lines"] = True
        if len(numbers) > 1:
            batch = scope.enter_context(closing(_WindowsBatch(language, join_lines=join_lines)))
            options["_reader"] = partial(_windows, batch=batch)
        for number in numbers:
            try:
                text = recognize_page(path, number, language, angles.get(number, rotation), **options)
            except OCRError as exc:
                yield {"page": number, "error": str(exc)}
            else:
                yield {"page": number, "text": text}


def _report_issues(number, text, language=None):
    from .batch import TYPE_NAMES, check_page_text
    from .plain_text import transcript_text

    result = check_page_text(transcript_text(text), list(TYPE_NAMES), ocr_language=language)
    for warning in result["warnings"]:
        print(f"第 {number} 页，{warning}")
    for group in ("issues", "symbols"):
        for reason, lines in result.get(group, {}).items():
            print(f"第 {number} 页第 {','.join(map(str, lines))} 行，{reason}")


def _batch(args):
    try:
        original = args.pdf.stat()
        digest = pdf_digest(args.pdf)
    except OSError as exc:
        raise OCRError("无法核对 PDF，请检查原文件。") from exc
    prior = PendingReview()
    completed = {}
    expected = set()
    backup_ids = {}
    recovered = False
    for path in args.resume_from or ():
        if path.suffix.lower() == ".ocr-progress":
            pages = read_progress(path, digest, review=prior)
            recovered = True
        else:
            pages = read_draft(args.pdf, path, digest=digest, expected_pages=expected,
                               backup_ids=backup_ids, review=prior)
        for row in pages:
            number = row["page"]
            if number in completed:
                raise ValueError(f"多份补录稿都包含第 {number} 页，请核对后只保留一份。")
            completed[number] = row
    missing = expected.difference(completed)
    if missing:
        raise ValueError(f"分份补录稿还缺第 {min(missing)} 页等 {len(missing)} 页。"
                         "请用 --resume-from 补齐各份，避免重新识别时丢失原稿。")
    try:
        selection = selected_pages(args.pdf, args.pages)
    except KeyboardInterrupt:
        print("已停止核对页码，尚未开始识别。请继续使用原文件。")
        return 130
    review, rotations = prior.merge(*selection, completed, use_saved=args.use_saved_settings)
    selected = set(selection[1])
    directions = dict(rotations)
    if args.rotate is not None:
        for n in selected - completed.keys():
            directions[n] = args.rotate
    page_rotations = {}
    if args.use_saved_settings:
        settings = prior.settings
        args.language = settings["language"]
        page_rotations = {n: angle for n, angle in rotations if n in selected}
        join = "按行合并" if settings["join_lines"] else "不合并行"
        print(f"沿用备份设置，{args.language}，最长边 {settings['max_edge']} 像素，{settings['columns']} 栏，"
              f"{join}，本次有 {len(page_rotations)} 个待补页需要旋转。")
    else:
        settings = dict(language=args.language, max_edge=args.max_edge or EDGE_LIMITS[0],
                        columns=args.columns or 1, join_lines=args.join_lines)

    def reminders():
        # 进度首行在识别前确定范围，正式稿以本次实际剩下的页为准。
        missing = set(review) - completed.keys()
        options = settings
        if missing - selected:
            options = prior.settings
            if missing & selected and settings != options:
                options = None  # 不把本次版式套用到其他批次的待补页
        return dict(review_settings=options if missing else None,
                    review_rotations=[[n, directions[n]] for n in review if n in missing and directions.get(n)])

    recognize = partial(_recognize_selection, args.pdf, selection, completed=completed,
                        redo_selected=args.redo_selected, rotation=args.rotate or 0, page_rotations=page_rotations,
                        **settings)
    with save_progress(args.output, digest, completed, args.pdf, original,
                       review_ranges=page_ranges(review), **reminders()) as record:
        return _recognize_batch(args, digest, completed, recovered, record, recognize, review, reminders)


def _recognize_batch(args, digest, completed, recovered, record, recognize, review, reminders):
    if args.redo_selected:
        print("重新识别所选页，失败或未处理的页沿用原稿。仅写入新文件，请核对原有手工修改。")
    elif completed:
        print(f"保留原稿 {len(completed)} 页，只识别所选范围内尚未补录的页。")
    failed = []
    updated = {}
    stopped = False
    try:
        for item in recognize():
            number = item["page"]
            if "error" in item:
                failed.append(number)
                kept = " 已保留该页原稿。" if number in completed else ""
                print(f"第 {number} 页，{item['error']}{kept}", flush=True)
            else:
                if completed.get(number) != item:
                    updated[number] = item
                    record(item)
                print(f"已识别第 {number} 页", flush=True)
                _report_issues(number, item["text"], args.language)
    except KeyboardInterrupt:
        stopped = True
        print("已停止识别。")
    if updated or recovered:
        replaced = sorted(completed.keys() & updated.keys())
        completed.update(updated)
        rows = [completed[n] for n in sorted(completed)]
        # 旧稿中的页仍保留手工文字，重做失败不能把它们列为待补的空白页。
        missing = [n for n in review if n not in completed]
        hints = reminders()
        paths = write_draft(args.pdf, args.output, rows, expected_digest=digest, split=True,
                            review_pages=review if missing else (), **hints)
        if missing:
            print(f"核对列表还有 {len(missing)} 页待补，从第 {missing[0]} 页开始。")
            if not hints["review_settings"]:
                print("其他批次的待补页没有统一的识别设置，请分批核对。")
        if replaced:
            print("新稿中已更新第 " + "、".join(map(str, replaced)) + " 页。")
        if len(paths) == 1:
            print(f"已保存 {len(rows)} 页补录稿到 {args.output}，请在网页读取或核对后用 --page-draft 制卡。")
        else:
            print(f"已保存 {len(rows)} 页补录稿，超过 8 MB，按原页码分为 {len(paths)} 份。")
            for i, path in enumerate(paths, 1):
                print(f"第 {i} 份 {path}")
            print("请逐份读取。续录时每份指定一次 --resume-from，制卡时每份指定一次 --page-draft。")
    elif completed:
        print("没有新增识别结果，未写入新稿。请继续使用原补录稿。")
    else:
        print("没有识别出可用文字，未写入补录稿。")
    if failed:
        print("可单独重试的页码 " + ",".join(map(str, failed)))
    return 130 if stopped else int(bool(failed))


def main():
    parser = argparse.ArgumentParser(description="离线识别 PDF，校对后按原页码制卡。")
    parser.add_argument("pdf", nargs="?", type=Path, help="扫描件路径")
    parser.add_argument("page", nargs="?", type=int, help="原页码，从 1 开始")
    parser.add_argument("--pages", help="批量识别的原页码，如 2,4-6。将成功页保存为补录 JSON")
    parser.add_argument("--resume-from", type=Path, action="append",
                        help="保留原 JSON 补录稿或 .ocr-progress 恢复文件中的页，只识别 --pages 中缺少的页。分份时可重复指定")
    parser.add_argument("--use-saved-settings", action="store_true",
                        help="续录待补页时沿用备份中的语言、尺寸、分栏、按行合并和逐页旋转方向")
    parser.add_argument("--redo-selected", action="store_true", help="续录时也重新识别选中范围内已有文字的页，只生成新稿")
    parser.add_argument("--languages", action="store_true", help="列出本机可用的识别语言")
    parser.add_argument("--language", help="识别语言，例如 zh-Hans-CN 或 en-US")
    parser.add_argument("--rotate", type=int, choices=ROTATIONS, help="识别前将选中页顺时针旋转指定度数，不修改原 PDF")
    parser.add_argument("--max-edge", type=int, choices=EDGE_LIMITS, help="识别用图片的最长边上限（像素），默认 3000")
    parser.add_argument("--columns", type=int, choices=COLUMNS, help="默认整页。设为 2 时按左栏、右栏依次识别等宽双栏正文")
    parser.add_argument("--join-lines", action="store_true", help="按位置合并同一行片段，并尝试补回问答中的印刷下划线，请先试一页核对")
    parser.add_argument("-o", "--output", type=Path, help="新建的校对稿路径，单页为 TXT，--pages 为 JSON")
    args = parser.parse_args()
    if args.use_saved_settings:
        if not args.resume_from or args.pages is None:
            parser.error("--use-saved-settings 需要同时指定 --pages 和 --resume-from。")
        if (args.redo_selected or args.join_lines or any(v is not None for v in
                (args.language, args.max_edge, args.columns, args.rotate))):
            parser.error("--use-saved-settings 只续录待补页，不能同时重做已有页或指定其他识别设置。")
    if args.redo_selected and not args.resume_from:
        parser.error("--redo-selected 需要同时指定 --pages 和 --resume-from。")
    if args.languages:
        if args.join_lines or any(value is not None for value in (
                args.pdf, args.page, args.pages, args.language, args.output,
                args.resume_from, args.rotate, args.max_edge, args.columns)):
            parser.error("--languages 请单独使用。")
    elif args.resume_from and args.pages is None:
        parser.error("--resume-from 只能与 --pages 一起使用。")
    elif (args.pdf is None or (args.page is None) == (args.pages is None) or not args.output
          or not (args.language or args.use_saved_settings)):
        parser.error("请提供 PDF、页码、--language 和 --output，或用 --languages 查看本机语言。")
    elif args.pages is not None and args.output.suffix.lower() != ".json":
        parser.error("--pages 需要以 .json 结尾的补录稿路径。")
    try:
        if args.languages:
            print("\n".join(languages()))
            return 0
        if args.output.exists():
            raise FileExistsError
        if not args.output.parent.is_dir():
            raise ValueError("输出目录不存在，请先准备好校对稿的保存目录。")
        if args.pages is not None:
            return _batch(args)
        text = recognize_page(args.pdf, args.page, args.language, args.rotate or 0,
                              max_edge=args.max_edge or EDGE_LIMITS[0], columns=args.columns or 1,
                              join_lines=args.join_lines)
        write_new_files([args.output], [(text + "\n").replace("\n", os.linesep).encode("utf-8")])
    except FileExistsError:
        parser.error("输出文件已存在，请另选校对稿文件名。")
    except ValueError as exc:
        parser.error(str(exc))
    except OSError:
        parser.error("无法写入校对稿，请检查输出目录权限和剩余空间。若有分份残留请勿使用。"
                     "若已保存 .ocr-progress，请用 --resume-from 和新输出名续录。")
    print(f"已保存第 {args.page} 页识别稿到 {args.output}，请核对题面和答案后再制卡。")
    _report_issues(args.page, text, args.language)
    return 0


if __name__ == "__main__":
    prepare_console()
    raise SystemExit(main())
