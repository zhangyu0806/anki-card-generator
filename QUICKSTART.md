# 快速启动

## Windows 双击启动

已安装 Python 3.11 或更高版本时，先把项目完整解压到可写目录，双击 **启动制卡.cmd**。
第一次会在项目的 `venv` 目录准备环境并安装依赖，需要可用的软件包来源。已备好依赖时不需要联网。
若本机的 `py -3` 仍指向已卸载的版本，或版本低于 3.11，首次准备会改用命令行中可用的 `python.exe`。
启动器不会改动系统的 Python 版本或路径设置。
浏览器会自动打开本机页面。若浏览器未打开，请复制窗口里显示的完整地址。5000 端口被占用时会改用其他端口。

若创建环境时意外中断，或更换 Python 后双击启动失败，可重新双击「启动制卡.cmd」。
原目录的 Python 低于 3.11、缺少解释器、配置不完整或找不到旧解释器时（例如 Windows 错误码 103、106、107），
启动器会保留原 `venv`，使用当前可用的 Python 3.11 或更高版本在项目内准备 `venv-recovery`。首次准备仍需可用的软件包来源。
若备用环境也遇到上述情况，启动器会依次检查 `venv-recovery-2`、`venv-recovery-3` 等目录。
主环境就绪时仍优先使用它。若主环境已移走、缺少依赖或备用目录编号中断，启动器会先自检已有的备用环境。
若安装记录还在，但实际加载模块或动态库失败，也会尝试通过自检的备用环境。
例如只剩 `venv-recovery-2` 且自检通过时，可直接离线启动，无需补建 `venv-recovery`。
即使命令行找不到 `py.exe` 和 `python.exe`，只要备用环境仍能找到它原来的 Python，双击也可先自检并使用它。
后续命令行示例请以启动窗口显示的目录为准，例如 `.\venv-recovery-2\Scripts\python.exe`。
旧环境保留在原处。自检只提示下一步，不创建目录或安装依赖。

保持启动窗口开启。用完先保存卡包与草稿，然后回到启动窗口按 Ctrl+C 退出。
想检查安装情况，可在项目目录的 PowerShell 运行 `.\启动制卡.cmd --check`，检查本机环境、首页和引用的本地脚本，不会下载软件或启动服务。
在 Windows 上还会检查本机 OCR 脚本和 Windows PowerShell 文件是否可用，不会运行识别或查询语言。
若提示可选 OCR 暂不可用，仍可正常制卡、手动补录或读取补录稿。若缺少 `core/windows_ocr.ps1`，
请保留原目录，将完整项目解压到新目录。缺少项目文件时无需更改系统设置。
若网页提示「制卡工具没有完整载入」，请确认启动窗口仍在运行，使用窗口中的地址，点「重新载入」。
网页需要 JavaScript，脚本尚未载入时不会显示材料输入区。仍无法打开时，请先运行上面的自检。
若提示网页脚本缺失、空白或无法读取，请保留原目录并将完整项目重新解压到空目录。不要只复制启动脚本。
若首次安装中断，检查网络和磁盘空间后再双击。启动器也会检查主软件包声明的必需依赖。
例如已安装 Flask 但缺少 Jinja2 时，普通启动会在项目环境中补装。条件依赖和版本范围由 pip 处理。
若项目环境已创建但缺少 pip，启动器会先用 Python 自带的
`ensurepip` 尝试恢复，再继续安装项目依赖。自检和已备齐依赖的启动不会执行修复。
若提示无法恢复 pip，请保留原目录，确认安装的 Python 包含 `venv` 和 `ensurepip`，在另一个空目录重新解压项目。

已看到本机页面时，可直接从[生成并检查](#2-生成并检查)开始。

## 1. 准备项目

准备 Python 3 和 Git，建议使用 Python 3.11 或更高版本。已有本分支代码时直接进入仓库根目录。

```bash
git clone --branch codex/anki-resume https://github.com/zhangyu0806/anki-card-generator.git
cd anki-card-generator
```

首次安装依赖需要可用的 Python 软件包来源。以下命令在项目内创建虚拟环境。

### Windows PowerShell

```powershell
python -m venv venv
.\venv\Scripts\python.exe -m pip install -r requirements.txt
.\venv\Scripts\python.exe -B web/app.py
```

后续示例中的 `python` 也请替换为 `.\venv\Scripts\python.exe`，无需执行激活脚本。

### macOS 和 Linux

```bash
python3 -m venv venv
source venv/bin/activate
python -m pip install -r requirements.txt
python -B web/app.py
```

也可直接用 Bash 执行 `bash start_web.sh`。该脚本会在需要时创建项目虚拟环境和安装依赖。运行 `bash run.sh` 可选择网页、单份材料制卡或回归测试。

## 2. 生成并检查

在浏览器打开 [本机页面](http://127.0.0.1:5000/)。使用期间保持终端开启，结束后按 Ctrl+C 关闭。

1. 上传 [示例 PDF](examples/demo_ai_textbook.pdf)，也可以使用 [README 中的两道题](README.md#从一组小题开始)。
2. 使用示例 PDF 时，选中全部三种题型，将笔记数量填为 6，选择「全部格式」，开启「双向复习」。应得到 6 条笔记和 10 张 Anki 卡。
3. 检查题面，点「查看与编辑」修正内容。点「试看 Anki 卡片」按方向或编号检查正反面。修改后点「应用并更新下载」。
4. 下载 `.apkg`。在 Anki 桌面版选择「文件 → 导入」，核对导入结果。建议先在空白测试库中试用。

如果提示 PDF 有图片但没有文字，点文件旁的「按页补录」填写对应页的文字。
Windows 也可以先用[本机文字识别](USAGE.md#windows-离线文字识别)，核对识别稿并应用后重新生成。

上传材料在处理后从临时目录清除。网页生成的文件保留在本机 `web/output/`，浏览器下载和草稿另行保存。卡包、CSV、JSON 和草稿均可能包含完整答案。刷新网页会丢失未备份的编辑。

## 3. 命令行复现

以下命令可独立运行，无需保持网页开启。

```bash
python -B anki_gen.py examples/demo_ai_textbook.pdf --limit 6 --bidirectional --format all
python -B quick_demo.py
python -B anki_gen.py --help
```

第一条命令复现上面的 6 条笔记。第二条使用完整示例 PDF，按默认单向模式生成三种文件。当前示例实测为 277 条笔记、278 张 Anki 卡，其中有一条填空笔记包含两个不同编号。输出路径会显示在终端，默认目录是 `output/`。

## 后续使用

- [检查和编辑下载内容](USAGE.md#检查和编辑下载内容)介绍搜索、批量排除和保留编辑。
- [在本机保留编辑草稿](USAGE.md#在本机保留编辑草稿)介绍关闭网页后如何接着修改。
- [批量生成](USAGE.md#批量生成)介绍混合文件、去重、顺序和数量上限。
- [重复导入](USAGE.md#教材换页或材料重排后重新导入-anki)介绍如何对照旧版，避免同一题因换页而重复。
