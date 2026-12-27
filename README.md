# Anki Card Generator

把 PDF 教材、文本笔记和两列题库转成 Anki 卡包。安装依赖后，在本机按规则提取题目和答案，可离线使用，无需 API 密钥。扫描页可[按页补录](USAGE.md#按页补录-pdf-文字)，Windows 还可使用[本机文字识别](USAGE.md#windows-离线文字识别)。

## 从一组小题开始

按[快速启动指南](QUICKSTART.md)打开本机网页，将以下内容粘贴到「粘贴文本制卡」。

```text
问：谁写了《背影》？答：朱自清
四季包括{{c1::春}}、{{c1::夏}}、{{c2::秋}}和{{c2::冬}}
```

勾选问答卡、填空卡和「双向复习」，选择「全部格式」并生成。结果应有 **2 条笔记、4 张 Anki 卡**。问答正反各一张，填空按编号各一张。CSV 和 JSON 各有两条记录。

- 普通预览遮住所有填空。点「自测」可按筛选顺序逐张翻面。打开「查看与编辑」后可修改答案、排除笔记、按编号试看卡片。
- 点击「应用并更新下载」，将新的 `.apkg` 导入 Anki。需要以后继续编辑时，另存本地草稿。
- 同一批材料反复生成时，保持题型和复习方向一致。多次换页或改版后，可用本工具上次导出的带索引卡包[核对笔记标识](USAGE.md#教材换页或材料重排后重新导入-anki)。

## 批量制卡

使用已安装项目依赖的 Python，在仓库根目录运行。

```bash
python anki_gen.py examples/demo_ai_textbook.pdf --limit 6 --bidirectional
python anki_gen.py chapter1.pdf notes.txt questions.csv --types qa,cloze --format all --limit 100
```

第一条命令使用随仓库提供的示例。第二条命令中的文件请替换为自己的材料。文件按给定顺序合并去重，上限按笔记条数计算。默认输出到当前目录下的 `output/`。

需要按来源分别复习时，可在网页勾选「按来源分子牌组」，或在命令行添加 `--subdecks`。
所有材料仍打包成一个 APKG。首次导入前请先选好分组方式，重导不会移动已有卡片。

| 输入 | 支持的内容 |
| --- | --- |
| 带文字层的 PDF、UTF-8 TXT、粘贴文本 | 现成问答、编号填空、带答案的选择题、判断题和下划线填空 |
| 教材中的陈述句 | 定义、分类、组成、用途、优缺点、因果、对比、工作原理和带名称的公式 |
| UTF-8 CSV、TSV、粘贴的两列表格 | 左列题面和右列答案，支持含引号的多行字段 |

规则只依据材料生成，建议先检查题面和答案。网页和命令行都支持列出跳过的行和原因。详见[输入示例、编辑和导入指南](USAGE.md)。

## 本地开发

- `core/` 处理材料、生成笔记、匹配旧版和导出文件。命令行入口为 `anki_gen.py`，网页入口为 `web/app.py`。
- 运行 `python -B -m unittest discover -s tests` 进行回归测试。临时库导入测试需额外安装 Python 包 `anki`。
- 本机已有 Playwright 和 Chromium 时，将环境变量 `ANKI_BROWSER_TESTS` 设为 `1` 可一并运行浏览器测试。测试期间只需本机回环连接。

[反馈问题](https://github.com/zhangyu0806/anki-card-generator/issues)时请使用可复现的脱敏样例，避免附上私人教材或含答案的草稿。

## License

MIT License
