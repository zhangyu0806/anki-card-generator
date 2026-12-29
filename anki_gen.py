#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Anki学习卡片生成器 - 主入口
把 PDF、文本和表格变成 Anki 卡片

Usage:
    python anki_gen.py <文件路径> [更多文件路径 ...] [选项]
    
Options:
    --output-dir DIR     输出目录 (默认: output)
    --deck-name NAME     牌组名称 (单文件默认使用文件名，多文件默认使用「学习卡片」)
    --types TYPES        卡片类型 (qa,cloze,concept，默认: all)
    --format FORMAT      输出格式 (apkg,quizlet,flashcards,all，默认: apkg)
    --limit NUM          全部文件去重后的笔记数上限 (0 或省略表示不限制)
    --pages PAGES        选择当前 PDF 的原页码，例如 3,5-7
    --page-text N P TXT  用 UTF-8 文本替换第 N 份材料第 P 页的文字
    --page-draft N JSON  读取第 N 份材料的网页补录稿
    --bidirectional      为 Anki 问答卡和概念卡同时生成反向卡
    --subdecks           在一个 Anki 包内按文件创建子牌组
    --previous-file FILE 对照本工具的完整 APKG、累计 .ankiref 或首次导入的材料
    --previous-original FILE 与旧包或累计对照一起核实旧稿，可重复指定核对稿 JSON
    --save-original      另存本批问答和填空的明文核对稿，仅供自己留存
    --confirm-legacy-full 确认旧工具生成的无范围标记 APKG 是已导入的完整包
    --previous-pages N   原先导入旧版 PDF 时的页码范围，默认对照全部页
    --update-answers     修订新旧版中均唯一的同题问答
    --update-cloze-answers  修订新旧版中题干、空位、编号和提示相同的唯一填空
    --repair-ocr-prompts 核对已修正中英文问标、答案不变的旧问答
    --changes-only       只导出未匹配旧版或内容有修订的笔记，再应用数量上限
    --all-issues         列出全部跳过位置和提示
    --check              只检查材料和预计数量，不导出文件
    --help               显示帮助
"""

import os
import sys
import argparse
from contextlib import contextmanager
from pathlib import Path

# 添加当前目录到路径
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from core import export_cards
from core.anki_exporter import metadata_only_changes, normalize_deck_name, source_conflicts, unversioned_matches
from core.batch import (AnswerUpdates, BatchReadError, export_scope, generate_batch, limit_batch,
                        load_previous_index, reuse_package_ids, wait_for_newer_timestamp)
from core.cloze import cloze_warning
from core.console import prepare_console
from core.original_notes import original_bytes, original_note_count
from core.package_index import PackageIndex
from core.page_draft import pdf_digest, read_draft, same_pdf_file


def parse_args():
    """解析命令行参数"""
    parser = argparse.ArgumentParser(
        description="Anki学习卡片生成器 - 把 PDF、文本和表格变成 Anki 卡片"
    )
    
    parser.add_argument(
        "files", nargs="+", type=Path, metavar="FILE",
        help="按顺序合并 PDF、UTF-8 TXT 或两列 CSV、TSV 文件"
    )
    
    parser.add_argument(
        "--output-dir", "-o",
        default="output",
        help="输出目录 (默认: output)"
    )
    
    parser.add_argument(
        "--deck-name", "-d",
        default=None,
        help="牌组名称 (单文件默认使用文件名，多文件默认使用「学习卡片」)"
    )
    
    parser.add_argument(
        "--types", "-t",
        default="all",
        help="卡片类型: qa,cloze,concept,all (默认: all)"
    )
    
    parser.add_argument(
        "--format", "-f",
        default="apkg",
        choices=["apkg", "quizlet", "flashcards", "all"],
        help="输出格式 (默认: apkg)"
    )
    
    parser.add_argument(
        "--limit", "-l",
        type=int,
        default=0,
        help="全部文件去重后的笔记数上限 (0 或省略表示不限制)"
    )

    parser.add_argument(
        "--pages", default="", metavar="PAGES",
        help='按 PDF 原页码选取，如 3,5-7。多份 PDF 可依次填写 "2-4|*|7"，* 表示整份'
    )
    for option, label in (("--page-text", "本次"), ("--previous-page-text", "旧版")):
        parser.add_argument(
            option, nargs=3, metavar=("N", "P", "TXT"), action="append", default=[],
            help=f"用 UTF-8 文本替换{label}第 N 份材料第 P 页的文字，文件号和页码从 1 起算，可重复指定"
        )
    for option, label in (("--page-draft", "本次"), ("--previous-page-draft", "旧版")):
        parser.add_argument(
            option, nargs=2, metavar=("N", "JSON"), action="append", default=[],
            help=f"读取{label}第 N 份材料的 PDF 补录 JSON 文件，核对原文件后应用，可重复指定"
        )
    parser.add_argument(
        "--bidirectional",
        action="store_true",
        help="为 Anki 问答卡和概念卡同时生成反向卡，填空卡保持原方向"
    )
    
    parser.add_argument(
        "--subdecks", action="store_true",
        help="在一个 Anki 包内按文件创建子牌组，默认父牌组为「学习卡片」"
    )
    parser.add_argument(
        "--all-issues", action="store_true", help="列出每份材料全部跳过位置和提示，不省略行号或页码"
    )
    parser.add_argument(
        "--check", action="store_true", help="仅检查缺字、跳过项和预计导出数量，不打印题面或写入文件"
    )
    parser.add_argument(
        "--update-answers", action="store_true",
        help="配合 --previous-file，复用新旧材料中题面完全相同、各只有一个答案的问答笔记标识"
    )
    parser.add_argument(
        "--update-cloze-answers", action="store_true",
        help="配合 --previous-file，按唯一的固定题干、空位、编号和提示修订填空答案及背面补充"
    )
    parser.add_argument(
        "--repair-ocr-prompts", action="store_true",
        help="配合旧 APKG 或累计 .ankiref，修正中英文问标后沿用答案不变且唯一的旧问答标识"
    )
    parser.add_argument(
        "--changes-only", action="store_true",
        help="配合 --previous-file，只导出未匹配旧版或内容有修订的笔记，再应用 --limit"
    )
    parser.add_argument(
        "--previous-pages", default="", metavar="PAGES",
        help='首次导入的旧版 PDF 页码，如 2,4-6。多份可用 "3|*|1-4"，默认对照全部页'
    )
    parser.add_argument(
        "--previous-file", "--previous-pdf", type=Path, action="append", default=[], metavar="FILE",
        help="单独指定本工具生成的完整 APKG 或累计 .ankiref，或按原顺序多次指定旧版 PDF、TXT、CSV、TSV"
    )
    parser.add_argument(
        "--previous-original", type=Path, action="append", default=[], metavar="FILE",
        help="修订旧 APKG 或累计 .ankiref 时，补充一份 TXT、CSV、TSV 或多次指定核对稿 JSON（合计最多 8 MB）"
    )
    parser.add_argument("--save-original", action="store_true",
                        help="另存本次实际导出的问答与填空，核对稿 JSON 含明文答案，请勿分享")
    parser.add_argument("--confirm-legacy-full", action="store_true",
                        help="确认无范围标记的旧 APKG 是完整包。旧增量包请先用 recover_reference.py 恢复对照")
    args = parser.parse_args()
    if args.save_original and args.format not in ("apkg", "all"):
        parser.error("--save-original 需要同时导出 Anki 卡包")
    if args.limit < 0:
        parser.error("--limit 不能为负数")
    if args.confirm_legacy_full and (len(args.previous_file) != 1 or args.previous_file[0].suffix.lower() != ".apkg"):
        parser.error("--confirm-legacy-full 仅适用于单独指定一份旧 APKG 对照")
    if args.repair_ocr_prompts and (len(args.previous_file) != 1
                                    or args.previous_file[0].suffix.lower() not in {".apkg", ".ankiref"}):
        parser.error("--repair-ocr-prompts 需要 --previous-file 指定完整 APKG 或累计 .ankiref")
    if args.previous_original:
        if len(args.previous_file) != 1 or args.previous_file[0].suffix.lower() not in {".apkg", ".ankiref"}:
            parser.error("--previous-original 需要 --previous-file 指定完整 APKG 或累计 .ankiref")
        if not (args.update_answers or args.update_cloze_answers):
            parser.error("--previous-original 需要开启 --update-answers 或 --update-cloze-answers")
    if args.update_cloze_answers and not args.previous_file:
        parser.error("--update-cloze-answers 需要 --previous-file 指定旧版材料")
    if args.update_answers and not args.previous_file:
        parser.error("--update-answers 需要 --previous-file 指定旧版材料")
    if args.changes_only and not args.previous_file:
        parser.error("--changes-only 需要 --previous-file 指定旧版卡包或材料")
    if args.previous_pages.strip() and not any(p.suffix.lower() == ".pdf" for p in args.previous_file):
        parser.error("--previous-pages 需要用 --previous-file 指定旧版 PDF")
    if args.previous_page_text and not any(p.suffix.lower() == ".pdf" for p in args.previous_file):
        parser.error("--previous-page-text 需要用 --previous-file 指定旧版 PDF")
    if args.previous_page_draft and not any(p.suffix.lower() == ".pdf" for p in args.previous_file):
        parser.error("--previous-page-draft 需要用 --previous-file 指定旧版 PDF")
    if args.previous_file and args.format not in ("apkg", "all"):
        parser.error("--previous-file 和 --previous-pdf 仅适用于 apkg 或 all 格式")
    if args.subdecks and args.format not in ("apkg", "all"):
        parser.error("--subdecks 仅适用于 apkg 或 all 格式")
    return args


@contextmanager
def _read_page_texts(entries, drafts, files, *, previous=False):
    """每份材料的所有补录稿须对应同一份原文，解析结束前检查原文件有无变化。"""
    rows = []
    sources = {}
    label = "旧版" if previous else "当前"
    expected = {}
    backup_ids = {}
    for number, path in drafts:
        if (not number.isdecimal() or len(number) > 9 or not 1 <= int(number) <= len(files)
                or files[int(number) - 1].suffix.lower() != ".pdf"):
            raise BatchReadError("补录稿的材料序号必须对应一份 PDF，从 1 开始计数。")
        index = int(number)
        pdf = files[index - 1]
        try:
            if index not in sources:
                sources[index] = pdf.stat(), pdf_digest(pdf)
            pages = read_draft(pdf, path, digest=sources[index][1], expected_pages=expected.setdefault(index, set()),
                               backup_ids=backup_ids.setdefault(index, {}))
        except OSError as exc:
            raise BatchReadError(f"{label}第 {index} 份材料无法核对 PDF，请检查原文件。") from exc
        except ValueError as exc:
            raise BatchReadError(f"{label}第 {index} 份材料「{Path(path).name}」{exc}") from exc
        rows.extend({"file": index, **row} for row in pages)
    for number, page, path in entries:
        if not all(value.isdecimal() and len(value) <= 9 for value in (number, page)):
            raise BatchReadError("PDF 补录需要文件序号、页码和 UTF-8 文本文件路径，序号与页码从 1 开始。")
        try:
            content = Path(path).read_text(encoding="utf-8-sig")
        except (OSError, UnicodeError) as exc:
            raise BatchReadError(f"无法读取补录文件「{Path(path).name}」，请检查路径和 UTF-8 编码。") from exc
        rows.append({"file": int(number), "page": int(page), "text": content})
    # 允许按页分批和用 TXT 单独补齐。只要本次选中了缺失页，就不能悄悄退回原文字层。
    for row in rows:
        if row["file"] in expected:
            expected[row["file"]].discard(row["page"])
    for number, missing in expected.items():
        rows.extend({"file": number, "page": n, "omitted": True} for n in sorted(missing))
    yield rows
    for index, (original, _) in sources.items():
        try:
            current = files[index - 1].stat()
        except OSError as exc:
            raise BatchReadError(f"{label}第 {index} 份材料无法核对 PDF，请检查原文件。") from exc
        if not same_pdf_file(original, current):
            raise BatchReadError(f"读取{label}第 {index} 份材料时原 PDF 发生变更，请核对原文件和补录稿后重试。")


def _select_changes(cards, files, matched, updates, limit, changes):
    """整批去重并分配标识后再筛选。旧题不占用本次增量上限。"""
    revised = updates.revised if updates else {}
    selected = []
    corrections = 0
    included = set()
    for item in files:
        item["unchanged"] = 0
    for i, card in enumerate(cards):
        item = files[card.source_index]
        if i in matched and i not in revised and i not in changes:
            item["unchanged"] += 1
        elif limit and len(selected) >= limit:
            item["limited_notes"] += 1
        else:
            selected.append(card)
            corrections += i in revised
            included.add(i)
            continue
        item["notes_generated"] -= 1
    print(f"   增量收录 {len(selected)} 条，其中修订答案 {corrections} 条")
    return selected, included


def main():
    """主函数"""
    args = parse_args()
    
    paths = args.files
    for path in paths + args.previous_file + args.previous_original:
        if not path.is_file():
            print(f"❌ 找不到输入文件 {path}")
            return 1

    card_types = (["qa", "cloze", "concept"] if args.types == "all"
                  else [kind.strip() for kind in args.types.split(",")])
    if not set(card_types) <= {"qa", "cloze", "concept"}:
        print("❌ --types 请选择 qa、cloze、concept 或 all")
        return 1
    if args.repair_ocr_prompts and "qa" not in card_types:
        print("❌ --repair-ocr-prompts 需要选择问答卡")
        return 1
    if args.update_cloze_answers and "cloze" not in card_types:
        print("❌ --update-cloze-answers 需要选择填空卡")
        return 1
    if args.update_answers and "qa" not in card_types:
        print("❌ --update-answers 需要选择问答卡")
        return 1
    deck_name = args.deck_name or (paths[0].stem if len(paths) == 1 and not args.subdecks else "学习卡片")
    if args.format in ("apkg", "all"):
        try:
            deck_name = normalize_deck_name(deck_name)
        except ValueError as error:
            print(f"❌ {error}")
            return 1
    
    print("="*60)
    print("📚 Anki学习卡片生成器")
    print("="*60)
    print(f"共 {len(paths)} 份材料")
    print(f"牌组名称: {deck_name}")
    print(f"输出目录: {args.output_dir}")
    print(f"卡片类型: {args.types}")
    print(f"输出格式: {args.format}")
    print("="*60)
    
    print("\n📖 检查材料（不导出文件）..." if args.check else "\n📖 [1/2] 解析材料并生成笔记...")
    try:
        updates = None
        if args.update_answers or args.update_cloze_answers:
            updates = AnswerUpdates(qa=args.update_answers, cloze=args.update_cloze_answers)
        matched = None
        cloze_changes = set()
        choice_changes = set()
        prompt_changes = set()
        previous_index = None
        with _read_page_texts(args.page_text, args.page_draft, paths) as page_texts:
            cards, stats = generate_batch([(str(path), path.name) for path in paths], card_types,
                                          full_issues=args.all_issues, answer_updates=updates, page_range=args.pages,
                                          page_texts=page_texts, check_pages=args.check)
        if cards and args.previous_file:
            previous = [(str(path), path.name) for path in args.previous_file]
            with _read_page_texts(args.previous_page_text, args.previous_page_draft,
                                  args.previous_file, previous=True) as old_texts:
                previous_index = load_previous_index(previous, card_types, args.bidirectional,
                                                     previous_pages=args.previous_pages, previous_page_texts=old_texts,
                                                     diagnostics=stats, full_issues=args.all_issues, check_pages=args.check)
            if getattr(previous_index, "unmarked", False) and not args.confirm_legacy_full:
                warning = (f"旧卡包没有范围标记，含 {len(previous_index.guids)} 条笔记。"
                           "仅当它是已导入的完整包时加 --confirm-legacy-full。"
                           "若后来还导入过部分包，请用 recover_reference.py 从完整包恢复累计对照。")
                if not args.check:
                    raise BatchReadError(warning)
                print(f"   ⚠️ {warning} 以下匹配数量仅供核对。")
            if args.previous_original:
                updates.verify_originals(previous_index, [(str(p), p.name) for p in args.previous_original])
            matched = reuse_package_ids(cards, previous_index, args.bidirectional, updates,
                                        cloze_changes=cloze_changes, choice_changes=choice_changes,
                                        prompt_changes=prompt_changes if args.repair_ocr_prompts else None)
        if not args.changes_only:
            limit_batch(cards, stats, args.limit, args.bidirectional, matched=matched, updates=updates)
        if matched is not None:
            if stats.get("previous_issues"):
                print("   旧版材料有提示，匹配和修订结果可能不完整。请核对旧版或改用上次完整卡包。")
                if not args.all_issues:
                    for row in stats["previous_issues"]:
                        for reason in row["warnings"] + row["issues"]:
                            print(f"   · 旧版第 {row['index'] + 1} 份 {row['name']} · {reason}")
            if args.previous_pages.strip():
                print(f"   旧版 PDF 对照页码 {args.previous_pages.strip()}")
            print(f"   旧版对照匹配 {len(matched)} 条，其余 {len(cards) - len(matched)} 条使用当前材料的标识")
            if updates is not None:
                print(f"   其中修订答案 {len(updates.revised)} 条，另有 {len(updates.answer_conflicts)} 条同题多答未合并")
            rejoined = {i for i in choice_changes & matched if cards[i].prior_option_sides}
            included = matched
            if args.changes_only:
                changes = cloze_changes | choice_changes | prompt_changes
                cards, included = _select_changes(cards, stats["files"], matched, updates, args.limit, changes)
            if args.previous_original:
                revisions = updates.revised.keys() & included
                positions = sorted(included) if args.changes_only else range(len(cards))
                missing = [n for n, i in enumerate(positions, 1) if i in revisions and updates.revised[i] is None]
                print(f"   本次收录的 {len(revisions)} 条修订中，{len(revisions) - len(missing)} 条旧题答与补充原稿完全一致。"
                      "请另行确认题意和来源。")
                if missing:
                    numbers = "、".join(map(str, missing[:10])) + ("…" if len(missing) > 10 else "")
                    print(f"   ⚠️ 本次收录序号 {numbers} 的旧题答未能用补充原稿核实，仍只按旧对照核对。")
            if updates and (conflict := updates.cloze_conflict(included)):
                raise BatchReadError(conflict[1])
            affected = {}
            if warning := previous_index.material_warning(cards, affected=affected):
                numbers = "、".join(str(i + 1) for i in list(affected)[:10])
                print(f"   ⚠️ {warning}本次收录序号 {numbers}{'…' if len(affected) > 10 else ''}。")
            if moved := len(cloze_changes & included):
                print(f"   其中 {moved} 条填空已整理问答编号、分开连写题目或将答案、解析移至背面")
            if count := len(rejoined & included):
                print(f"   其中 {count} 条选择题已还原被拆开的缩写，请核对选项和答案")
            if masked := len((choice_changes - rejoined) & included):
                print(f"   其中 {masked} 条选择题已隐藏题干预填答案")
            if repaired := len(prompt_changes & included):
                print(f"   其中 {repaired} 条问答已修正问标，沿用旧卡标识")
            if updates and (updates.review_revisions or updates.unverified_clozes or updates.unlocated_revisions
                            or updates.from_pdf_revisions
                            or updates.omitted_pages or updates.unverified_pages
                            or updates.other_pdfs or updates.unknown_pdfs):
                positions = sorted(included) if args.changes_only else range(len(cards))
                moved, across = [], []
                for n, (i, card) in enumerate(zip(positions, cards), 1):
                    if old_page := updates.from_pdf_revisions.get(i):
                        if card.partial_page:
                            across.append((n, old_page, card.partial_page))
                        else:
                            moved.append((n, old_page))
                if across:
                    numbers = "、".join(f"{n}（旧第 {old} 页，本次第 {new} 页）" for n, old, new in across[:10])
                    source = "原材料"
                    if isinstance(previous_index, PackageIndex):
                        source = "累计对照" if previous_index.is_reference else "旧卡包"
                    print(f"   ⚠️ {len(across)} 条按{source}跨页改答，本次收录序号 "
                          f"{numbers}{'…' if len(across) > 10 else ''}。导入会沿用旧卡的复习记录。"
                          "若题目含义不同，请关闭相应的答案修订再导出。")
                if moved:
                    numbers = "、".join(f"{n}（旧第 {page} 页）" for n, page in moved[:10])
                    print(f"   ⚠️ {len(moved)} 条将用文本或表格修订旧 PDF 卡片，本次收录序号 "
                          f"{numbers}{'…' if len(moved) > 10 else ''}。请对照原 PDF 核对题意和旧答案，"
                          "要分别保留请关闭相应的答案修订再导出。")
                unlocated = [n for n, i in enumerate(positions, 1) if i in updates.unlocated_revisions]
                if unlocated:
                    numbers = "、".join(map(str, unlocated[:10])) + ("…" if len(unlocated) > 10 else "")
                    print(f"   ⚠️ {len(unlocated)} 条修订缺少旧题页码，本次收录序号 {numbers}。"
                          "同题可能另有含义，导入会沿用旧卡和复习记录。请先核对原页和旧答案，"
                          "要分别保留请关闭相应的答案修订再导出。")
                unchecked = [n for n, i in enumerate(positions, 1) if i in updates.unverified_clozes]
                if unchecked:
                    numbers = "、".join(map(str, unchecked[:10])) + ("…" if len(unchecked) > 10 else "")
                    print(f"   ⚠️ {len(unchecked)} 条填空修订无法核实全部编号，本次收录序号 {numbers}。"
                          "换号会让复习记录对应到其他答案。请先对照旧原文逐空核对，无法确认时请勿导入。")
                    print("      可用 --previous-original 指定上次导入的旧题答 TXT、CSV、TSV 或核对稿 JSON 重新检查。")
                    for n in unchecked[:10]:
                        if hint := updates.cloze_layout_hints.get(positions[n - 1]):
                            print(f"      第 {n} 条中，{hint}")
                unknown = [n for n, i in enumerate(positions, 1) if i in updates.unknown_pdfs]
                if unknown:
                    numbers = "、".join(map(str, unknown[:10])) + ("…" if len(unknown) > 10 else "")
                    print(f"   ⚠️ {len(unknown)} 条旧题缺少可核对的 PDF 来源，已单独保留，本次收录序号 {numbers}。"
                          "请选齐并补录漏页，若只修订文本，请单独核对该材料。")
                other = [n for n, i in enumerate(positions, 1) if i in updates.other_pdfs]
                if other:
                    numbers = "、".join(map(str, other[:10])) + ("…" if len(other) > 10 else "")
                    print(f"   ⚠️ {len(other)} 条与旧题的 PDF 文件名不同或有重名，已单独保留，本次收录序号 {numbers}。"
                          "若只是改名，请在导入前恢复原文件名并重新检查。")
                omitted = [n for n, i in enumerate(positions, 1) if i in updates.omitted_pages]
                if omitted:
                    numbers = "、".join(map(str, omitted[:10])) + ("…" if len(omitted) > 10 else "")
                    print(f"   ⚠️ {len(omitted)} 条旧题所在页未选，已单独保留，本次收录序号 {numbers}。"
                          "若确实移页改答，请在导入前选齐新旧页重新检查。")
                uncertain = [(n, updates.unverified_pages[i]) for n, i in enumerate(positions, 1)
                             if i in updates.unverified_pages]
                if uncertain:
                    numbers = "、".join(f"{n}（旧第 {page} 页）" for n, page in uncertain[:10])
                    print(f"   ⚠️ {len(uncertain)} 条跨页改答无法核实旧页，已单独保留，本次收录序号 "
                          f"{numbers}{'…' if len(uncertain) > 10 else ''}。请在导入前对照旧页，补齐漏题或检查题型。")
                review = [n for n, i in enumerate(positions, 1) if i in updates.review_revisions]
                if review:
                    numbers = "、".join(map(str, review[:10])) + ("…" if len(review) > 10 else "")
                    print(f"   ⚠️ {len(review)} 条来自补录页的答案修订仍有字符疑点，本次收录序号 {numbers}。"
                          "导入可能覆盖正确的旧答案，请先对照原页校对。")
                    messages = {
                        "reading": "其中 {} 条与旧题只差正负号、指数符号或单位前缀。",
                        "power": "{} 条需对照旧题核对 10 的上标和指数正负号。",
                        "temperature": "{} 条需对照旧题核对温度单位和度数符号，并留意负号是否漏读。",
                        "decimal": "{} 条需对照旧题核对小数点位置。",
                        "unit": "{} 条需对照旧题核对读数和单位。",
                        "model": "{} 条需核对型号中的字母 I、l、O 与数字 1、0。",
                        "tolerance": "{} 条比旧读数少了 ±，请核对容差和单位。",
                    }
                    missing_at = [f"第 {n} 条 {updates.tolerance_positions[i]}" for n, i in enumerate(positions, 1)
                                  if i in updates.tolerance_positions]
                    if missing_at:
                        messages["tolerance"] = "{} 条修订可能漏读了 ±，请核对容差位置和单位。"
                    readings = [f"第 {n} 条 {updates.reading_hints[i]}" for n, i in enumerate(positions, 1)
                                if i in updates.reading_hints]
                    if readings:
                        messages["reading"] = "其中 {} 条需核对读数的正负号、指数符号或单位前缀。"
                    for kind, group in updates.revision_groups.items():
                        if selected := group.intersection(positions):
                            print("   " + messages[kind].format(len(selected)))
                    if missing_at:
                        print("   首个需核对的位置见" + "、".join(missing_at[:10]) + ("…" if len(missing_at) > 10 else "。"))
                    if readings:
                        print("   各类读数疑点的首个位置见" + "、".join(readings[:10]) + ("…" if len(readings) > 10 else "。"))
            missing = unversioned_matches(cards, previous_index)
            if missing:
                advice = "请先备份并核对变动。" if args.changes_only else "请先备份，或用 --changes-only 缩小范围。"
                print(f"   ⚠️ 本次有 {missing} 条旧笔记缺少逐题版本，重导可能覆盖 Anki 内的手工修改。{advice}")
            metadata_only = metadata_only_changes(cards, previous_index)
            if metadata_only:
                numbers = "、".join(str(i + 1) for i in sorted(metadata_only)[:10]) + ("…" if len(metadata_only) > 10 else "")
                print(f"   ⚠️ {len(metadata_only)} 条旧笔记题答相同，但来源或标签有变化，本次收录序号 {numbers}。"
                      "重导可能覆盖 Anki 内的手工修改。请先备份，仅导入新增和改题可用 --changes-only。")
            conflicts = source_conflicts(cards, previous_index)
            if conflicts:
                print("   ⚠️ 原材料的标识曾用于不同内容。请核对上次的改题和排除项，必要时在网页读取编辑草稿。")
                for risk, label in (("duplicate", "可能重复新增"), ("overwrite", "可能覆盖旧答案")):
                    rows = [str(i + 1) for i, value in conflicts.items() if value == risk]
                    if rows:
                        print(f"   {label} {len(rows)} 条，本次收录序号 " + "、".join(rows[:10])
                              + ("…" if len(rows) > 10 else ""))
        wait_for_newer_timestamp(cards, previous_index, updates, checking=args.check)
    except BatchReadError as error:
        print(f"❌ {error}")
        if error.page_retry:
            option = "--previous-pages" if error.page_retry["previous"] else "--pages"
            print(f'   核对后可用 {option} "{error.page_retry["pages"]}" 重试。')
        return 1
    for item in stats["files"]:
        if "matched_pages" in item:
            print(f"   {item['name']}  匹配所选题型 {item['matched_pages']} / "
                  f"{item.get('selected_pages', item['total_pages'])} 页（去重和限量前）")
        if "replaced_pages" in item:
            print(f"   {item['name']}  已使用 {len(item['replaced_pages'])} 页补录文字")
        if "selected_pages" in item:
            print(f"   {item['name']}  选中 {item['selected_pages']} / {item['total_pages']} 页（{item['page_range']}）")
        skipped = f"跳过未变 {item['unchanged']} 条，" if "unchanged" in item else ""
        print(f"   {item['name']}  收录 {item['notes_generated']} 条，{skipped}"
              f"跳过重复 {item['duplicate_notes']} 条，超出上限 {item['limited_notes']} 条")
        if args.all_issues:
            continue
        for warning in item["warnings"]:
            print(f"   · {warning}")
        if item["issue_count"]:
            print(f"   跳过 {item['issue_count']} 处未能制卡的内容（最多显示 5 处，使用 --all-issues 查看全部）")
            for issue in item["issues"]:
                print(f"   · {issue}")
    if "issue_report" in stats:
        print(stats["issue_report"])
    print(f"   共 {stats['total_pages']} 页，{stats['text_lines']} 行文本，{stats['sections']} 个章节，"
          f"{stats['key_points']} 个知识点")
    if not cards and any(item.get("unchanged") for item in stats["files"]):
        print("与旧版对照后没有需要导出的笔记，本次未写入文件。")
        return 0
    if not cards:
        print("❌ 没有生成笔记，请检查题型和文本格式，或使用可复制文字的 PDF。")
        return 1

    if not args.check:
        print(f"   ✅ 生成笔记 {len(cards)} 条")
    if args.format in ("apkg", "all"):
        if kept := sum(card.kept_blank_numbers for card in cards):
            print(f"   {kept} 条下划线填空沿用旧编号以保留复习记录，请逐张核对遮盖范围。")
        warnings = [(i, reason) for i, card in enumerate(cards, 1)
                    if card.card_type == "cloze" and (reason := cloze_warning(card.front))]
        if warnings:
            print(f"   ⚠️ {len(warnings)} 条填空可能直接提示答案，已保留原编号，请核对。")
            for i, reason in (warnings if args.all_issues else warnings[:5]):
                print(f"      第 {i} 条笔记，{reason}")
            if not args.all_issues and len(warnings) > 5:
                print("      仅列出前 5 条，使用 --all-issues 查看全部。")
    if args.check:
        if args.save_original:
            try:
                original_bytes(cards)
            except ValueError as exc:
                print(f"❌ {exc}")
                return 1
        total = f"预计导出 {len(cards)} 条笔记"
        if args.format in ("apkg", "all"):
            total += f"，Anki 卡片 {sum(card.review_count(args.bidirectional) for card in cards)} 张"
        print(f"   {total}。本次仅检查，未写入文件。")
        if args.save_original:
            count = original_note_count(cards)
            print(f"   核对稿预计含本批 {count} 条问答和填空，不含概念卡。" if count else
                  "   本次没有问答或填空，不会生成核对稿。")
        return 0

    print("\n   📋 题面预览（最多 3 条）")
    for i, card in enumerate(cards[:3], 1):
        front, _ = card.plain_sides()
        print(f"      [{i}] {card.card_type.upper()}  {front[:50]}{'…' if len(front) > 50 else ''}")

    print(f"\n📦 [2/2] 导出卡片 ({args.format})...")
    anki_stats = {}
    scope = export_scope(stats, changes_only=args.changes_only)
    try:
        output_paths = export_cards(
            cards,
            deck_name=deck_name,
            output_format=args.format,
            output_dir=args.output_dir,
            bidirectional=args.bidirectional,
            anki_stats=anki_stats,
            source_names=[item["name"] for item in stats["files"]] if args.subdecks else None,
            package_scope=scope, previous_index=previous_index,
            save_original=args.save_original,
        )
    except (ValueError, OSError) as error:
        print(f"❌ 无法导出卡片，{error}")
        if isinstance(error, OSError):
            print("如有本次残留文件，请勿导入或用作对照。请检查剩余空间和输出目录权限后重试。")
        return 1
    if anki_stats:
        print(f"   ✅ Anki 卡片 {anki_stats['card_count']} 张")
        for index, name in anki_stats.get("subdecks", {}).items():
            print(f"   子牌组 {name} · {stats['files'][index]['notes_generated']} 条")
    print("   ✅ 导出完成:")
    for format_type, path in output_paths.items():
        file_size = os.path.getsize(path) / 1024  # KB
        print(f"      {format_type.upper()}: {path} ({file_size:.1f} KB)")
    
    print("\n" + "="*60)
    print("🎉 完成！")
    print("="*60)
    print(f"\n💡 提示:")
    print(f"   - 将.apkg文件导入到Anki桌面版或AnkiMobile")
    if "original" in output_paths:
        print(f"   - 核对稿 _original.json 含本批 {original_note_count(cards)} 条问答和填空，不含概念卡。"
              "内有明文答案，请单独保管。"
              "导入后可和完整 APKG 或累计对照一起通过 --previous-original 核对。")
    elif args.save_original:
        print("   - 本次没有导出问答或填空，未生成核对稿。")
    if "reference" in output_paths:
        if "pages" in scope:
            print("   - 此为选页卡包。" + ("未提供旧版对照，累计对照仅含本批已导出的笔记。" if previous_index is None else ""))
        if "subset" in anki_stats.get("package_scope", []):
            print("   - 此卡包未覆盖全部旧笔记，未收录的旧题仍保留在累计对照中。")
        print("   - 确认历次卡包都已导入后，下次用 --previous-file 指定同名 .ankiref 继续对照。"
              "该文件含历史笔记摘要，仅供自己保管，请勿导入或分享。")
    elif anki_stats.get("package_scope") and "apkg" in output_paths:
        print("   - 此为部分卡包，不能单独作为完整对照。旧材料无法确认历史导出范围，未生成累计对照。"
              "若已导入，请用 recover_reference.py 从已导入的完整 APKG 或累计对照按顺序补入本包。")
    print(f"   - Quizlet CSV可直接导入到Quizlet网站")
    print(f"   - JSON格式可用于其他记忆卡片应用")
    
    return 0


if __name__ == "__main__":
    prepare_console()
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\n\n❌ 用户中断")
        sys.exit(1)
    except Exception as e:
        print(f"\n❌ 错误: {e}")
        import traceback
        traceback.print_exc()
        sys.exit(1)
