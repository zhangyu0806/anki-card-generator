"""按实际导入顺序合并历史卡包的索引，供后续增量导出使用。"""

import argparse
from pathlib import Path

from core.console import prepare_console
from core.output_files import write_new_files
from core.package_index import recover_reference


def main(argv=None):
    parser = argparse.ArgumentParser(description="仅使用已成功导入的文件。默认首份为完整 APKG 或累计对照，"
                                     "后续按导入顺序列出每份 APKG。不会打开 Anki 或修复库内已有的重复项。")
    parser.add_argument("files", type=Path, nargs="+", help="首包或累计 .ankiref，之后为已导入的 APKG")
    parser.add_argument("--from-empty", action="store_true",
                        help="确认首批为未用旧版对照的分批包，导入前没有旧卡，并已按顺序列全导入记录")
    parser.add_argument("-o", "--output", type=Path, required=True, help="新建的 .ankiref 对照文件")
    args = parser.parse_args(argv)
    if args.output.suffix.lower() != ".ankiref":
        parser.error("输出文件名请以 .ankiref 结尾。")
    try:
        content, count = recover_reference(args.files, from_empty=args.from_empty)
        write_new_files([args.output], [content])
    except FileExistsError:
        parser.error("文件已存在，请另选对照文件名。")
    except OSError:
        parser.error("无法保存对照文件，请检查目录权限和剩余空间。")
    except ValueError as error:
        parser.error(str(error))
    print(f"已恢复 {count} 条笔记的对照，保存在 {args.output}。")
    print("请自己保管，不要导入或分享。下次用 --previous-file 或网页的「添加旧版文件」选择这份文件。")
    return 0


if __name__ == "__main__":
    prepare_console()
    raise SystemExit(main())
