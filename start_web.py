"""本机启动入口。只在项目虚拟环境中安装依赖。"""

import argparse
import contextlib
from html.parser import HTMLParser
import io
import os
from pathlib import Path
import re
import subprocess
import sys
import webbrowser


ROOT = Path(__file__).resolve().parent


def _environment_name():
    """只接受启动脚本选定的备用目录名，不接受外部传入的路径。"""
    name = os.environ.get("_ANKI_CARD_ENV", "")
    if sys.platform == "win32" and re.fullmatch(r"venv-recovery(?:-[1-9][0-9]*)?", name):
        return name
    return "venv"


ENV = ROOT / _environment_name()
RECOVERY = ENV.name != "venv"
RECOVERY_REASON = "原环境未就绪，可能缺少依赖、配置不完整、找不到旧版 Python 或版本低于 3.11。"
PYTHON = ENV / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def _in_project_env():
    return (sys.prefix != sys.base_prefix and Path(sys.prefix).resolve() == ENV.resolve()
            and (ENV / "pyvenv.cfg").is_file())


def _reuse_recovery(*, load_failed=False):
    """编号有空缺或备用环境缺包时，先自检已有的更高编号。探测进程不再向后查找。"""
    if os.environ.get("_ANKI_RECOVERY_PROBE") or (ENV.exists() and not _in_project_env()):
        return

    def number(name):
        match = re.fullmatch(r"venv-recovery(?:-([1-9][0-9]*))?", name)
        return int(match[1] or 1) if match else 0

    current = number(ENV.name)
    candidates = []
    for folder in ROOT.glob("venv-recovery*"):
        if (rank := number(folder.name)) > current:
            candidates.append((rank, folder))
    if not candidates:
        return
    if ENV.exists() and not load_failed:
        try:
            _check_packages(True)
            return  # 安装记录齐全，优先尝试当前环境。
        except RuntimeError:
            pass
    for _, folder in sorted(candidates):
        python = folder / "Scripts" / "python.exe"
        config = folder / "pyvenv.cfg"
        if not python.is_file() or not config.is_file():
            continue
        command = [str(python), "-I", "-B", "-X", "utf8", str(Path(__file__).resolve())]
        env = dict(os.environ, _ANKI_CARD_ENV=folder.name)
        try:
            if python.resolve() != python or config.resolve() != config:
                continue
            probe = subprocess.run([*command, "--check"], env=dict(env, _ANKI_RECOVERY_PROBE="1"),
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if probe.returncode == 0:
            return subprocess.call([*command, *sys.argv[1:]], env=env)


def _prepare(check):
    """首次准备独立环境，已有环境不重建。自检不安装或下载任何东西。"""
    if not PYTHON.is_file():
        if ENV.exists():
            raise RuntimeError(f"已有 {ENV.name} 目录缺少 Python，已保留原目录。请核对项目路径或在空目录重新解压。")
        if check:
            if RECOVERY:
                raise RuntimeError(f"{RECOVERY_REASON}双击「启动制卡.cmd」可在独立目录 "
                                   f"{ENV.name} 准备备用环境，保留已有环境。")
            raise RuntimeError("尚未创建项目环境，请先按快速启动指南完成首次准备。")
        if RECOVERY:
            print(f"{RECOVERY_REASON}正在单独创建 {ENV.name}，保留已有环境…", flush=True)
        else:
            print("首次启动，正在创建项目专用的 Python 环境…", flush=True)
        if subprocess.call([sys.executable, "-I", "-m", "venv", str(ENV)]):
            raise RuntimeError("创建环境失败。请确认 Python 包含 venv 和 pip，项目目录可写且空间充足。")
    if not (ENV / "pyvenv.cfg").is_file():
        raise RuntimeError("无法确认项目虚拟环境。已停止安装，请核对 venv 目录。")
    return subprocess.call([str(PYTHON), "-I", "-B", "-X", "utf8", str(Path(__file__).resolve()), *sys.argv[1:]])


def _missing_dependencies(packages):
    """检查已声明的必需依赖是否齐全。版本范围、条件依赖和可选项交给 pip。"""
    from importlib.metadata import PackageNotFoundError, requires, version

    pending = list(packages)
    seen = set()
    while pending:
        name = pending.pop()
        key = re.sub(r"[-_.]+", "-", name).lower()
        if key in seen:
            continue
        seen.add(key)
        try:
            version(name)
        except PackageNotFoundError:
            yield name
            continue
        try:
            dependencies = requires(name)
        except PackageNotFoundError:
            continue
        for item in dependencies or ():
            if ";" not in item and (match := re.match(r"[A-Za-z0-9_.-]+", item)):
                pending.append(match[0])


def _check_packages(check):
    from importlib.metadata import PackageNotFoundError, version

    missing = []
    installed = []
    for line in (ROOT / "requirements.txt").read_text(encoding="utf-8-sig").splitlines():
        pin = line.partition("#")[0].strip()
        if not pin:
            continue
        name, _, expected = pin.partition("==")
        try:
            if version(name) == expected:
                installed.append(name)
                continue
        except PackageNotFoundError:
            pass
        missing.append(pin)
    if not missing:
        missing.extend(_missing_dependencies(installed))
    if not missing:
        return
    if check:
        raise RuntimeError("缺少或版本不符的项目依赖：" + "、".join(missing))
    if not _in_project_env():
        raise RuntimeError("无法确认项目虚拟环境。已停止安装，请核对 venv 目录。")
    # 首次创建环境时关窗，可能只写入了 Python 和 pyvenv.cfg。仅在确需安装时检查 pip。
    def pip_ready():
        return subprocess.call([sys.executable, "-I", "-m", "pip", "--disable-pip-version-check", "--version"],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) == 0

    if not pip_ready():
        print("项目环境中的 pip 不可用，正在用 Python 自带的安装包恢复…", flush=True)
        if subprocess.call([sys.executable, "-I", "-m", "ensurepip", "--upgrade"]) or not pip_ready():
            raise RuntimeError("未能恢复项目环境中的 pip。请确认 Python 包含 ensurepip，"
                               "保留原目录并将完整项目解压到新的可写目录后重试。")
    print("正在为本项目安装依赖。首次安装需要可用的软件包来源…", flush=True)
    if subprocess.call([sys.executable, "-I", "-m", "pip", "--disable-pip-version-check", "--require-virtualenv",
                        "install", "--no-input", "--no-user", "--prefix", sys.prefix,
                        "-r", str(ROOT / "requirements.txt")]):
        raise RuntimeError("安装未完成。请检查软件包来源和网络后重新启动。已有材料不会被删除。")


def _listener(app, port=5000):
    from werkzeug.serving import make_server

    # Werkzeug 在端口占用时会退出。不要打开已经占用该端口的其他应用。
    try:
        with contextlib.redirect_stderr(io.StringIO()):
            return make_server("127.0.0.1", port, app, threaded=True)
    except SystemExit as exc:
        if exc.code != 1:
            raise
    print(f"端口 {port} 不可用，正在选择其他本机端口。")
    return make_server("127.0.0.1", 0, app, threaded=True)


class _HomeScripts(HTMLParser):
    def __init__(self):
        super().__init__()
        self.paths = set()

    def handle_starttag(self, tag, attrs):
        if tag == "script":
            source = dict(attrs).get("src") or ""
            if source.startswith("/static/"):
                self.paths.add(source)


def _check_home(app):
    """首页能加载时也可能漏解压了脚本。只用本机测试客户端检查页面实际引用的文件。"""
    recovery = "请保留原目录，把完整项目重新解压到空目录后启动。"
    scripts = _HomeScripts()
    with app.test_client() as client:
        with client.get("/") as page:
            if page.status_code == 200:
                scripts.feed(page.get_data(as_text=True))
                scripts.close()
        if not scripts.paths:
            raise RuntimeError("制卡首页加载失败或不完整，请检查 web/templates/index.html。" + recovery)
        missing = []
        for path in sorted(scripts.paths):
            with client.get(path) as script:
                try:
                    if script.status_code == 200 and script.get_data(as_text=True).strip():
                        continue
                except UnicodeDecodeError:
                    pass
                missing.append("web" + path)
        if missing:
            raise RuntimeError("网页脚本缺失或损坏：" + "、".join(missing) + "。" + recovery)


def _serve(app, open_browser):
    with _listener(app) as server:
        url = f"http://127.0.0.1:{server.server_port}/"
        print(f"制卡页面已就绪，请在浏览器中打开 {url}", flush=True)
        print("使用时请保留此窗口。退出前请下载卡包和草稿，然后在此窗口按 Ctrl+C。", flush=True)
        if open_browser:
            try:
                if not webbrowser.open(url):
                    print("请复制上方地址到浏览器。")
            except (OSError, webbrowser.Error):
                print("无法自动打开浏览器，请复制上方地址。")
        server.serve_forever()


def main():
    parser = argparse.ArgumentParser(description="启动本机 Anki 制卡网页。")
    parser.add_argument("--check", action="store_true", help="仅检查现有环境和首页，不安装、不联网、不启动服务")
    parser.add_argument("--no-browser", action="store_true", help="启动服务但不自动打开浏览器")
    args = parser.parse_args()
    if sys.version_info < (3, 11):
        raise RuntimeError("请使用 Python 3.11 或更新版本。")
    if RECOVERY or sys.platform == "win32":
        status = _reuse_recovery()
        if status is not None:
            return status
    if not _in_project_env():
        if Path(sys.executable).absolute() == PYTHON:
            raise RuntimeError("无法确认项目虚拟环境。请参考 QUICKSTART.md，检查 venv 目录。")
        return _prepare(args.check)
    if RECOVERY:
        print(f"{RECOVERY_REASON}已保留原环境，本次使用 {ENV.name}。", flush=True)
    _check_packages(args.check)
    sys.path.insert(0, str(ROOT))
    try:
        from web.app import app
        from PIL import Image  # noqa: F401
        import pypdfium2  # noqa: F401
    except (ImportError, OSError, SyntaxError) as error:
        # 安装记录可能仍在，实际的模块或动态库已丢失。只复用自检成功的备用环境。
        if sys.platform == "win32":
            status = _reuse_recovery(load_failed=True)
            if status is not None:
                return status
        raise RuntimeError(f"项目文件或依赖加载失败（{error}）。请保留原目录，"
                           "把完整项目重新解压到空目录后启动。首次安装需要可用的软件包来源。") from error

    _check_home(app)
    if sys.platform == "win32":
        from core import ocr
        try:
            ocr.check_windows_files()
        except ocr.OCRError as error:
            print(f"可选的 OCR 暂不可用。{error} 普通制卡可继续。", file=sys.stderr)
    if args.check:
        print("本机环境和制卡首页检查通过。")
        return 0
    _serve(app, not args.no_browser)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(0)
    except (ImportError, OSError, RuntimeError) as error:
        print(f"启动未完成。{error}", file=sys.stderr)
        sys.exit(1)
