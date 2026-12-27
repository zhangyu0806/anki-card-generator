"""调用本机已有的 OCR 引擎。只有显式选择的单页才会被渲染和识别。"""

import argparse
from contextlib import closing
import math
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
from threading import Lock


class OCRError(ValueError):
    """可直接展示的提示，避免把底层错误、材料内容或临时路径传给网页。"""


# PDFium 在同一进程内不能并发调用。渲染结束后即释放锁，识别在独立进程运行。
_render_lock = Lock()
_LANGUAGE = re.compile(r"[a-zA-Z]{2,8}(?:-[a-zA-Z0-9]{1,8})*")
_CHINESE = r"\u3400-\u9fff\uf900-\ufaff，。！？：；、（）【】《》“”‘’…"
_BETWEEN_CHINESE = re.compile(rf"(?<=[{_CHINESE}]) +(?=[{_CHINESE}])")


def _windows(*args):
    if os.name != "nt" or not os.environ.get("SystemRoot"):
        raise OCRError("此处需要 Windows 本机文字识别。也可将校对好的文字按页补录。")
    exe = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    script = Path(__file__).resolve().with_name("windows_ocr.ps1")
    try:
        result = subprocess.run(
            [str(exe), "-NoProfile", "-NonInteractive", "-File", str(script), *map(str, args)],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=45,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    except subprocess.TimeoutExpired as exc:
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


def _render(path, number, target):
    import pypdfium2 as pdfium

    try:
        with _render_lock, closing(pdfium.PdfDocument(path)) as doc:
            if number > len(doc):
                raise OCRError(f"第 {number} 页超过文件总页数 {len(doc)}。")
            with closing(doc[number - 1]) as page:
                width, height = page.get_size()
                if not all(math.isfinite(n) and n > 0 for n in (width, height)):
                    raise OCRError("页面尺寸无效，请检查原文件。")
                scale = min(3, 3000 / max(width, height))
                with closing(page.render(scale=scale)) as bitmap, bitmap.to_pil() as image:
                    image.save(target, format="PNG")
    except OCRError:
        raise
    except (pdfium.PdfiumError, OSError, IndexError, ValueError, OverflowError) as exc:
        raise OCRError("无法读取此页图像，请检查文件、页码或密码保护。") from exc


def recognize_page(path, number, language):
    if type(number) is not int or not 1 <= number <= 999999999:
        raise OCRError("请输入从 1 开始的 PDF 页码，最多 9 位。")
    if not isinstance(language, str) or not _LANGUAGE.fullmatch(language):
        raise OCRError("请选择有效的识别语言。")
    with TemporaryDirectory() as folder:
        image = Path(folder) / "page.png"
        _render(path, number, image)
        raw = _windows("-Language", language, "-ImagePath", image)
    text = "\n".join(line.strip() for line in raw.splitlines()).strip()
    if not text:
        raise OCRError("这一页未识别出文字，请核对页码、识别语言或手动补录。")
    if language.lower().split("-")[0] == "zh":
        # Windows 将中文逐字分词。只合并相邻汉字及中文标点，保留英文单词间空格和换行。
        text = _BETWEEN_CHINESE.sub("", text)
    return text


def main():
    parser = argparse.ArgumentParser(description="离线识别 PDF 的一页，校对后用 --page-text 按原页码制卡。")
    parser.add_argument("pdf", nargs="?", type=Path, help="扫描件路径")
    parser.add_argument("page", nargs="?", type=int, help="原页码，从 1 开始")
    parser.add_argument("--languages", action="store_true", help="列出本机可用的识别语言")
    parser.add_argument("--language", help="识别语言，例如 zh-Hans-CN 或 en-US")
    parser.add_argument("-o", "--output", type=Path, help="新建的 UTF-8 校对稿路径")
    args = parser.parse_args()
    if args.languages:
        if any(value is not None for value in (args.pdf, args.page, args.language, args.output)):
            parser.error("--languages 请单独使用。")
    elif args.pdf is None or args.page is None or not args.language or not args.output:
        parser.error("请提供 PDF、页码、--language 和 --output，或用 --languages 查看本机语言。")
    try:
        if args.languages:
            print("\n".join(languages()))
            return 0
        if args.output.exists():
            raise FileExistsError
        text = recognize_page(args.pdf, args.page, args.language)
        with args.output.open("x", encoding="utf-8") as stream:
            stream.write(text + "\n")
    except FileExistsError:
        parser.error("输出文件已存在，请另选校对稿文件名。")
    except OCRError as exc:
        parser.error(str(exc))
    except OSError:
        parser.error("无法写入校对稿，请检查输出目录。")
    print(f"已保存第 {args.page} 页识别稿到 {args.output}，请核对题面和答案后再制卡。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
