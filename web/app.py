#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Anki学习卡片生成器 - Web界面
上传PDF → 下载.apkg文件
"""

from base64 import b64encode
import hashlib
import json
import os
import re
import sys
import uuid
from collections import Counter
from contextlib import closing, nullcontext
from datetime import datetime
from tempfile import TemporaryDirectory

from flask import Flask, Response, jsonify, render_template, request, send_from_directory, stream_with_context, url_for
from werkzeug.exceptions import RequestEntityTooLarge

# 添加父目录到路径
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import export_cards
from core.anki_exporter import metadata_only_changes, normalize_deck_name, source_conflicts, unversioned_matches
from core.batch import (INPUT_SUFFIXES, TYPE_NAMES, AnswerUpdates, BatchReadError, check_original_files, check_page_text, export_scope,
                        generate_batch, limit_batch, load_previous_index, match_package_edits, pdf_issue_locations, reuse_package_ids,
                        wait_for_newer_timestamp)
from core.cloze import (PRINTED_UNITS, browser_reading_patterns, cloze_layout, cloze_preview, cloze_warning,
                        fill_repeated_clozes, remove_revealing_hints)
from core.console import prepare_console
from core.note_editor import (BlankBaseError, NoteEditError, apply_edits, blank_alternatives, blank_comparisons,
                              check_answer_targets, check_cloze_assignment, confirmed_cloze_bases, draft_answer_key,
                              editable_note, matched_edit_ids, original_answer_groups, original_answer_key,
                              pending_answer_reviews, restore_blank_bases, review_side, selected_old_answers)
from core.plain_text import normalize_newlines, transcript_text
from core import ocr
from core.original_notes import original_bytes, original_note_count
from core.page_checks import scan_cloze_hint, scan_fragment
from core.package_index import fingerprint, recover_reference
from core.pasted_table import HEADERS
from core.pdf_parser import PageTextError, read_page_text, read_page_texts
from web.batch_progress import batch_progress, track_batch
from web.study import study_side

app = Flask(__name__)
app.register_blueprint(batch_progress)
app.config['MAX_CONTENT_LENGTH'] = 50 * 1024 * 1024  # 50MB最大上传
# 批量编辑共用一个 JSON 表单字段，按整次请求限额校验，避免 500 KB 时误报超限。
app.config['MAX_FORM_MEMORY_SIZE'] = app.config['MAX_CONTENT_LENGTH']
app.config['UPLOAD_FOLDER'] = os.path.join(app.root_path, 'uploads')
app.config['OUTPUT_FOLDER'] = os.path.join(app.root_path, 'output')

TEXT_LIMIT = 100000


def save_materials(files, folder, prefix=''):
    documents = []
    for index, file in enumerate(files):
        path = os.path.join(folder, f'{prefix}{index}{os.path.splitext(file.filename)[1].lower()}')
        file.save(path)
        name = file.filename.replace('\\', '/').rsplit('/', 1)[-1]
        documents.append((path, name))
    return documents


def previous_answer(old):
    """只供编辑器核对。填空答案在题面内，补充说明另起一行。"""
    back = old.back
    if old.card_type == 'cloze':
        extra = editable_note(old)['back']
        back = old.front + ('\n' + extra if extra else '')
    return {'back': back, 'source': old.display_source}


def unmerged_answer(updates, index):
    """编辑器和预览使用同一份未合并原因，不提供任何候选旧答案。"""
    note = {'answer_status': 'ambiguous'}
    if index in updates.unverified_edits:
        note['unverified_edit'] = True
    if index in updates.unverified_pages:
        note['unverified_page'] = updates.unverified_pages[index]
    if index in updates.other_pdfs:
        note['other_pdf'] = True
    if index in updates.unknown_pdfs:
        note['unknown_pdf'] = True
    if index in updates.omitted_pages:
        note['omitted_page'] = True
    return note


def alternate_transcript(card):
    """仅供本批对图，重复的补录页不能取代成品原先的来源。"""
    if card.transcript_location and card.transcript_location != (card.source_index, card.partial_page):
        source, page = card.transcript_location
        return {'source_index': source, 'source_page': page}


def new_scan_fragments(cards, indices, matched, warned):
    """只核对本次要新增的补录短题。沿用旧卡或已有重导提示的笔记不再重复计数。"""
    found = {}
    for i, card in zip(indices, cards):
        if not card.has_transcript or (matched and i in matched) or i in warned:
            continue
        if card.card_type == 'qa' and (kind := scan_fragment(card.front, card.back, include_symbols=True)):
            found[i] = kind
        elif card.card_type == 'cloze' and (hint := scan_cloze_hint(card.front, include_symbols=True)):
            found[i] = {'reading_hint': hint}
    return found


def preview_note(card, bidirectional, index, full, updates=None, matched=None, changed=(), *, manual=False,
                 metadata_only=False, separate=False, prior_edit=False, linked=False):
    """先遮住整条笔记的答案再截短，避免把截断的填空标记发给浏览器。"""
    cloze = card.card_type == 'cloze'
    reverse = bidirectional and not cloze
    front, warning = cloze_preview(card.front) if cloze else (card.front, "")
    note = {
        'index': index,
        'source_index': card.source_index,
        'source': card.display_source,
        'front': front if full else front[:100],
        'type': card.card_type,
        'bidirectional': reverse,
        'card_count': card.review_count(bidirectional),
    }
    if card.kept_blank_numbers:
        note['kept_blank_numbers'] = True
    if warning:
        note['cloze_warning'] = warning
    if manual:
        note['manual_edit'] = True
    if separate:
        note['answer_status'] = 'separate'
    if matched is not None:
        note['previous_match'] = index in matched
        if index in changed:
            note['previous_changed'] = True
            if prior_edit:
                note['matched_edit'] = True
            if linked:
                note['answer_linked'] = True
        if metadata_only:
            note['metadata_only'] = True
    if updates is not None:
        if index in updates.revised:
            note['answer_status'] = 'revised'
            if updates.verified_originals:
                note['verified_original'] = updates.revised[index] is not None
            if index in updates.unverified_clozes:
                note['unverified_cloze'] = True
                if hint := updates.cloze_layout_hints.get(index):
                    note['cloze_layout_hint'] = hint
        elif index in updates.ambiguous:
            note.update(unmerged_answer(updates, index))
        if index in updates.unlocated_revisions:
            note['unlocated_revision'] = True
        if index in updates.from_pdf_revisions:
            note['old_pdf_page'] = updates.from_pdf_revisions[index]
        if index in updates.manual_source_revisions:
            note['old_pdf_page'] = updates.manual_source_revisions[index]
            note['manual_source_revision'] = True
        if index in updates.review_revisions:
            note['review_revision'] = True
            if hint := updates.reading_hints.get(index):
                note['reading_hint'] = hint
            if position := updates.tolerance_positions.get(index):
                note['tolerance_position'] = position
            if index not in updates.revised and (location := alternate_transcript(card)):
                note['transcript'] = location
            for kind, group in updates.revision_groups.items():
                if index in group:
                    note[f'{kind}_revision'] = True
    return note


@app.route('/')
def index():
    """首页"""
    scripts = {}
    for name in ("paste.js", "cloze.js", "review.js", "batch-progress.js", "edit-drafts.js", "editor.js",
                 "preview.js", "page-ranges.js", "page-image.js", "page-comparison.js", "page-text.js",
                 "last-package.js", "reference-recovery.js"):
        try:
            with app.open_resource("static/" + name) as source:
                digest = hashlib.sha256(source.read()).digest()
        except OSError:
            # 仍引用缺失文件，让启动自检报告具体文件名，浏览器也能给出重试入口。
            digest = b""
        scripts[name] = "sha256-" + b64encode(digest).decode("ascii") if digest else ""
    return render_template('index.html', scripts=scripts, table_headers=sorted(','.join(h) for h in HEADERS),
                           ocr_limits=ocr.EDGE_LIMITS, printed_units=PRINTED_UNITS, **browser_reading_patterns())


@app.get('/ocr/languages')
def ocr_languages():
    """仅在用户主动选择识别时查询本机语言。"""
    try:
        return jsonify(languages=ocr.languages())
    except ocr.OCRError as exc:
        return jsonify(error=str(exc)), 422


def _ocr_setting(name, choices):
    value = request.form.get(name, str(choices[0]))
    return int(value) if value in map(str, choices) else None


def _recognition_options(limit, columns):
    options = dict(max_edge=limit, columns=columns)
    if request.form.get('join_lines') == '1':
        options['join_lines'] = True
    return options


def _page_check(text, *, ocr_language=None):
    types = request.form.get("card_types", "qa,cloze,concept").split(",")
    if not set(types) <= TYPE_NAMES.keys():
        return {"warnings": ["请先选择有效的题型。"], "issues": {}}
    if not text.strip() or len(text) > TEXT_LIMIT:
        return {"warnings": ["请填写 1 至 10 万字符的本页文字。"], "issues": {}}
    return check_page_text(text, types, request.form.get("bidirectional") == "true", ocr_language=ocr_language)


@app.post('/pdf/check-text')
def page_check():
    response = jsonify(_page_check(transcript_text(request.form.get("text", ""))))
    response.cache_control.no_store = True
    return response


@app.post('/pdf/check-texts')
def page_checks():
    """逐页试算补录稿，不跨页配对或去重。按提交顺序返回，不保存原文。"""
    texts = request.form.getlist("text")
    texts = [transcript_text(text) for text in texts] if len(texts) <= 32 else []
    if not texts or sum(map(len, texts)) > TEXT_LIMIT:
        return jsonify(error="每组请提交 1 至 32 页，合计不超过 10 万字符。"), 422
    response = jsonify(checks=[_page_check(text) for text in texts])
    response.cache_control.no_store = True
    return response


@app.post('/pdf/selected-pages', defaults={'mode': 'range'})
@app.post('/pdf/page-image', defaults={'mode': 'image'})
@app.post('/pdf/page-text', defaults={'mode': 'text'})
@app.post('/ocr/page', defaults={'mode': 'ocr'})
def pdf_page(mode):
    """按用户操作读取 PDF 的原图、文字层或识别稿，不写入下载目录。"""
    files = request.files.getlist('file')
    if len(files) != 1 or not (files[0].filename or '').lower().endswith('.pdf'):
        return jsonify(error='请选择一份 PDF 进行识别。'), 400
    number = request.form.get('page', '')
    if mode != 'range' and (not number.isdecimal() or len(number) > 9 or not int(number)):
        return jsonify(error='请输入从 1 开始的 PDF 页码，最多 9 位。'), 400
    rotation = request.form.get('rotation', '0')
    if rotation not in map(str, ocr.ROTATIONS):
        return jsonify(error='请选择有效的原页旋转角度。'), 400
    limit = _ocr_setting("max_edge", ocr.EDGE_LIMITS)
    columns = _ocr_setting("columns", ocr.COLUMNS)
    if mode == 'ocr' and limit is None:
        return jsonify(error='请选择有效的识别尺寸。'), 400
    if mode in ('text', 'ocr') and columns is None:
        return jsonify(error='请选择整页或双栏版式。'), 400
    try:
        os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)
        with TemporaryDirectory(dir=app.config['UPLOAD_FOLDER']) as folder:
            [(path, _)] = save_materials(files, folder)
            if mode == 'range':
                total, selected = ocr.selected_pages(path, request.form.get('pages', ''))
                response = jsonify(total=total, pages=selected)
            elif mode == 'image':
                response = Response(ocr.page_preview(path, int(number), int(rotation)), mimetype='image/png')
            else:
                if mode == 'text':
                    text = read_page_text(path, int(number), columns=columns)
                else:
                    text = ocr.recognize_page(path, int(number), request.form.get('language'), int(rotation),
                                              **_recognition_options(limit, columns))
                normalized = transcript_text(text)
                if mode == 'text' and len(normalized) > TEXT_LIMIT:
                    raise PageTextError("本页文字超过 10 万字符，请按需手动补录。")
                data = {"text": text}
                if 'card_types' in request.form:
                    language = request.form.get("language") if mode == "ocr" else None
                    data["check"] = _page_check(normalized, ocr_language=language)
                response = jsonify(data)
    except (ocr.OCRError, PageTextError) as exc:
        return jsonify(error=str(exc)), 422
    except OSError:
        return jsonify(error='无法处理本页临时文件，请检查可用空间或手动补录。'), 422
    response.cache_control.no_store = True
    return response


@app.post('/pdf/page-texts', defaults={'from_layer': True})
@app.post('/ocr/pages', defaults={'from_layer': False})
def ocr_pages(from_layer):
    """整批只上传一次。逐页交付校对稿，客户端中途离开也会关闭临时目录。"""
    files = request.files.getlist('file')
    if len(files) != 1 or not (files[0].filename or '').lower().endswith('.pdf'):
        return jsonify(error='请选择一份 PDF 进行识别。'), 400
    pages = request.form.get('pages', '').strip()
    language = request.form.get('language')
    if not pages and from_layer:
        return jsonify(error='请指定要载入的原页码。'), 400
    if not from_layer and (not pages or not language):
        return jsonify(error='请指定要识别的页码和语言。'), 400
    limit = _ocr_setting("max_edge", ocr.EDGE_LIMITS)
    columns = _ocr_setting("columns", ocr.COLUMNS)
    if limit is None:
        return jsonify(error='请选择有效的识别尺寸。'), 400
    if columns is None:
        return jsonify(error='请选择整页或双栏识别。'), 400
    try:
        rotations = json.loads(request.form.get('rotations', '{}'))
        if not isinstance(rotations, dict) or not all(
                key.isascii() and key.isdecimal() and len(key) <= 9 and not key.startswith('0')
                and type(angle) is int and angle in ocr.ROTATIONS for key, angle in rotations.items()):
            raise ValueError()
        angles = {int(key): angle for key, angle in rotations.items()}
    except (ValueError, RecursionError):
        return jsonify(error='请检查各页旋转角度和页码。'), 400

    def read_source(path):
        if from_layer:
            yield from read_page_texts(path, pages, columns=columns)
        else:
            yield from ocr.recognize_pages(path, pages, language, page_rotations=angles,
                                           **_recognition_options(limit, columns))

    key = request.headers.get("X-Anki-Page-Batch")
    if key is not None and not re.fullmatch(r"[0-9a-f]{32}", key):
        return jsonify(error="页码批次无效，请刷新重试。"), 400

    def line(item):
        # 浏览器逐页确认后即可保留本页，不需要等整份 PDF 识别结束。兼容未请求校验的客户端。
        data = json.dumps(item, ensure_ascii=False)
        if key:
            digest = hashlib.sha256(data.encode()).hexdigest()
            data = json.dumps(dict(batch=key, sha256=digest, data=data), ensure_ascii=False)
        return data + '\n'

    @stream_with_context
    def results():
        try:
            os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)
            with TemporaryDirectory(dir=app.config['UPLOAD_FOLDER']) as folder:
                [(path, _)] = save_materials(files, folder)
                # 客户端中断时，先释放可能仍打开的 PDF，再清理上传目录。
                with closing(read_source(path)) as rows:
                    for item in rows:
                        normalized = transcript_text(item["text"]) if "text" in item else None
                        if normalized is not None and len(normalized) > TEXT_LIMIT:
                            item = dict(page=item["page"], error="本页文字超过 10 万字符，请按需手动补录。")
                        elif normalized is not None and "card_types" in request.form:
                            item = dict(item, check=_page_check(normalized, ocr_language=None if from_layer else language))
                        yield line(item)
            yield line({"done": True})
        except (ocr.OCRError, PageTextError) as exc:
            yield line({"error": str(exc)})
        except OSError:
            yield line({"error": "无法处理临时文件，请检查可用空间或手动补录。"})

    response = Response(results(), mimetype='application/x-ndjson')
    response.cache_control.no_store = True
    return response


def edit_error(error):
    if isinstance(error, NoteEditError):
        data = dict(error=str(error), note_index=error.index, field=error.field)
        if isinstance(error, BlankBaseError):
            data['blank_base_errors'] = error.indices
        if error.duplicate_index is not None:
            data['duplicate_index'] = error.duplicate_index
        return jsonify(data), 400
    return jsonify(error=str(error)), 400


@app.post('/editor/fill-repeats', defaults={'remove_hints': False})
@app.post('/editor/remove-hints', defaults={'remove_hints': True})
def edit_clozes(remove_hints):
    """仅处理用户选中的操作和当前题面，应用前不写入卡包。"""
    data = request.get_json(silent=True)
    text = data.get('front') if isinstance(data, dict) else None
    try:
        if remove_hints:
            front, count = remove_revealing_hints(text)
            skipped = 0
        else:
            front, count, skipped = fill_repeated_clozes(text)
    except ValueError as error:
        return edit_error(error)
    response = jsonify(success=True, front=front, count=count, skipped=skipped)
    response.cache_control.no_store = True
    return response


@app.post('/review')
def review():
    """只试看当前一条草稿，不重新解析 PDF 或写入下载目录。"""
    try:
        response = jsonify(success=True, **review_side(request.get_json(silent=True)))
    except ValueError as error:
        return edit_error(error)
    response.cache_control.no_store = True
    return response


@app.post('/study')
def study():
    """自测只返回当前卡片的指定一面。"""
    try:
        side = study_side(app.config['OUTPUT_FOLDER'], request.get_json(silent=True))
    except ValueError as error:
        return jsonify(error=str(error)), 400
    response = jsonify(success=True, **side)
    response.cache_control.no_store = True
    return response


@app.errorhandler(RequestEntityTooLarge)
def upload_too_large(_error):
    return jsonify(error='请减少文件数量，或将文件、粘贴文本和编辑内容合计控制在 50 MB 以内。'), 413


@app.post('/reference/recover')
def restore_reference():
    """仅响应明确的恢复请求，返回对照文件，不把历史摘要放进下载目录。"""
    files = request.files.getlist('history')
    if not files or any(not file.filename.lower().endswith(('.apkg', '.ankiref')) for file in files):
        return jsonify(error='请选择完整 APKG 或累计对照和后续已导入的 APKG。'), 400
    if request.form.get('confirmed') != '1':
        return jsonify(error='请先核对首份是否完整，以及所有卡包是否都已导入。'), 400
    try:
        os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)
        with TemporaryDirectory(dir=app.config['UPLOAD_FOLDER']) as folder:
            documents = save_materials(files, folder)
            content, count = recover_reference((path for path, _ in documents),
                                               from_empty=request.form.get('from_empty') == '1',
                                               compact=request.form.get('compact') == '1')
    except ValueError as error:
        return jsonify(error=str(error)), 422
    except OSError:
        return jsonify(error='无法读取历史卡包，请检查文件或临时目录。'), 422
    response = Response(content, mimetype='application/octet-stream')
    response.headers['Content-Disposition'] = 'attachment; filename="history.ankiref"'
    response.headers['X-Note-Count'] = str(count)
    response.headers['X-Reference-SHA256'] = hashlib.sha256(content).hexdigest()
    response.cache_control.no_store = True
    return response


@app.post('/editor/draft-answers', defaults={'editing': False, 'checking': True, 'reviewing': True})
@app.post('/check', defaults={'editing': False, 'checking': True})
@app.post('/editor', defaults={'editing': True})
@app.post('/upload', defaults={'editing': False})
@track_batch
def upload(editing, checking=False, progress=None, reviewing=False):
    """处理上传材料和粘贴文本，返回笔记预览和实际导出数量。"""
    selection = None
    if 'export_indices' in request.form:
        try:
            requested = json.loads(request.form['export_indices'])
        except (ValueError, RecursionError):
            requested = None
        if (editing or not isinstance(requested, list) or not requested
                or any(type(i) is not int for i in requested) or len(set(requested)) != len(requested)):
            return jsonify(error='筛选序号无效，请重新筛选。'), 400
        selection = set(requested)
    uploads = request.files.getlist('file')
    references = request.files.getlist('previous_pdf')
    # 不能把拼错或重复的增量选项当作整包授权。编辑器仍按原材料编号。
    modes = request.form.getlist('changes_only')
    mode = modes[0].strip().lower() if modes else ''
    if len(modes) > 1 or mode not in {'', 'false', '0', 'off', 'true', '1', 'on'}:
        return jsonify(error='请用 true 或 false 指定是否只导出变动内容。'), 400
    changes_only = mode in {'true', '1', 'on'}
    if changes_only and (editing or not references):
        return jsonify(error='只导出变动内容需要旧版对照。请在检查或导出时启用，编辑时使用完整原稿。'), 400
    separate = set()
    if 'separate_answers' in request.form:
        if not references:
            return jsonify(error='已选择保留旧卡，请添加上次实际导入的旧版对照，以免误用旧标识。'), 400
        try:
            requested = json.loads(request.form['separate_answers'])
        except (ValueError, RecursionError):
            requested = None
        if (editing or 'edits' not in request.form or not isinstance(requested, list) or not requested
                or any(type(i) is not int for i in requested) or len(set(requested)) != len(requested)):
            return jsonify(error='单独保留的笔记序号无效，请重新核对。'), 400
        separate = set(requested)
    text = normalize_newlines(request.form.get('text', '')).rstrip(' \n')
    if not text.strip():
        text = ''
    pasted = request.files.getlist('paste_table')
    if request.form.get('paste_questions') == '1':
        if text or len(pasted) != 1 or request.form.get('paste_format') not in {'auto', 'text'}:
            return jsonify(error='分批粘贴问答请选择自动识别或正文，不可同时提交其他粘贴文本。'), 400
    elif pasted and (text or len(pasted) != 1 or request.form.get('paste_format') not in {'csv', 'tsv'}):
        return jsonify(error='粘贴表格请选择 CSV 或 TSV，不可同时提交其他粘贴文本。'), 400
    if not uploads and not text and not pasted:
        return jsonify(error='请选择文件或粘贴文本。'), 400
    if len(text) > TEXT_LIMIT:
        return jsonify(error='一次最多粘贴 10 万个字符，请分批生成。'), 400
    package = any(os.path.splitext(file.filename)[1].lower() in {'.apkg', '.ankiref'} for file in references)
    if package and len(references) != 1:
        return jsonify(error='请单独选择一份旧 APKG 或 .ankiref 对照，先移除其他旧版文件。'), 400
    materials = uploads if package else uploads + references
    if any(os.path.splitext(file.filename)[1].lower() not in INPUT_SUFFIXES for file in materials):
        return jsonify(error='请选择 PDF、TXT、CSV 或 TSV 文件。'), 400

    deck_name = request.form.get('deck_name', '').strip() or '学习卡片'
    card_types = request.form.get('card_types', 'qa,cloze,concept').split(',')
    if not set(card_types) <= {'qa', 'cloze', 'concept'}:
        return jsonify(error='请至少选择一种有效的卡片类型。'), 400
    output_format = request.form.get('format', 'apkg')
    save_original = request.form.get('save_original', '').lower() in {'1', 'true', 'on'}
    if save_original and output_format not in {'apkg', 'all'}:
        return jsonify(error='另存核对稿需要同时导出 Anki 卡包。'), 400
    if output_format not in {'apkg', 'quizlet', 'flashcards', 'all'}:
        return jsonify(error='请选择有效的输出格式。'), 400
    if output_format in {'apkg', 'all'}:
        try:
            deck_name = normalize_deck_name(deck_name)
        except ValueError as error:
            return jsonify(error=str(error), field='deck_name'), 400
    if references and output_format not in {'apkg', 'all'}:
        return jsonify(error='旧版对照仅适用于 Anki 或全部格式。'), 400
    try:
        table_parts = json.loads(request.form.get('table_parts', '[]'))
    except (ValueError, RecursionError):
        return jsonify(error='表格分批信息无效，请重新选择原表。'), 400
    try:
        page_texts = json.loads(request.form.get('page_texts', '[]'))
        previous_page_texts = json.loads(request.form.get('previous_page_texts', '[]'))
    except (ValueError, RecursionError):
        return jsonify(error='无法读取 PDF 补录，请检查格式。'), 400
    if not isinstance(page_texts, list) or not isinstance(previous_page_texts, list):
        return jsonify(error='PDF 补录必须使用列表。'), 400
    if previous_page_texts and (not references or package):
        return jsonify(error='旧版补录需要添加旧版 PDF。'), 400
    previous_pages = request.form.get('previous_pages', '').strip()
    if previous_pages and not any(file.filename.lower().endswith('.pdf') for file in references):
        return jsonify(error='设置旧版页码前请先添加旧版 PDF。'), 400
    update_answers = request.form.get('update_answers', '').lower() in {'1', 'true', 'on'}
    if update_answers and (not references or 'qa' not in card_types):
        return jsonify(error='按原题修订答案需要添加旧版材料并选择问答卡。'), 400
    repair_prompts = request.form.get('repair_ocr_prompts', '').lower() in {'1', 'true', 'on'}
    if repair_prompts and (not package or 'qa' not in card_types):
        return jsonify(error='修正问标需要添加完整卡包或累计对照，并选择问答卡。'), 400
    update_cloze = request.form.get('update_cloze_answers', '').lower() in {'1', 'true', 'on'}
    if update_cloze and (not references or 'cloze' not in card_types):
        return jsonify(error='修订填空答案需要添加旧版材料并选择填空卡。'), 400
    supplemental = request.files.getlist('previous_original')
    if 'answer_links' in request.form and (editing or 'edits' not in request.form or not package):
        return jsonify(error='沿用手选的旧答需要开启问答修订、添加旧包和补充原稿，或在编辑器里取消沿用。'), 400
    if 'answer_checks' in request.form and (editing or 'edits' not in request.form or not package):
        return jsonify(error='草稿中的同题旧答需要添加对应的旧包或累计对照。请先备份修改，或取消导出本条。'), 400
    if reviewing and 'draft_reviews' not in request.form:
        return jsonify(error='请先在编辑器中核对草稿改答。'), 400
    if 'draft_reviews' in request.form and (
            editing or not references or not (update_answers or update_cloze) or 'edits' not in request.form):
        return jsonify(error='核实草稿改答需要旧版对照，并开启对应的答案修订。'), 400
    if supplemental:
        if not package or not (update_answers or update_cloze):
            return jsonify(error='补充原稿需要一份完整 APKG 或累计 .ankiref 对照，并开启对应的答案修订。'), 400
        try:
            check_original_files([file.filename for file in supplemental])
        except BatchReadError as error:
            return jsonify(error=str(error)), 400
    # 关闭按题面修订时，编辑原稿或继续上次匹配的修改仍可能更新已评分的旧卡。
    manual_readings = references and page_texts and 'edits' in request.form
    updates = (AnswerUpdates(qa=update_answers, cloze=update_cloze)
               if update_answers or update_cloze or manual_readings else None)
    try:
        card_limit = int(request.form.get('card_limit', '').strip() or 0)
        if card_limit < 0:
            raise ValueError
    except ValueError:
        return jsonify(error='笔记数量请填写正整数，或留空表示不限制。'), 400

    bidirectional = (
        output_format in {'apkg', 'all'}
        and any(kind in {'qa', 'concept'} for kind in card_types)
        and request.form.get('bidirectional', '').lower() in {'1', 'true', 'on'}
    )
    previous_index = None
    matched = None
    cloze_changes = set()
    choice_changes = set()
    prompt_changes = set()
    try:
        # 纯粘贴的检查、编辑和导出不需要把材料落盘。
        temporary = nullcontext()
        if uploads or references:
            os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)
            temporary = TemporaryDirectory(dir=app.config['UPLOAD_FOLDER'])
        with temporary as folder:
            documents = save_materials(uploads, folder)
            cards, stats = generate_batch(documents, card_types, text=text,
                                          paste_format=request.form.get('paste_format', 'auto'),
                                          max_text_chars=TEXT_LIMIT, full_issues=request.form.get('all_issues') == '1',
                                          answer_updates=updates, page_range=request.form.get('pages', ''),
                                          page_texts=page_texts, check_pages=checking, progress=progress,
                                          table_parts=table_parts, plan_table=True,
                                          pasted_table=pasted[0].stream if pasted else None)
            # 即使未开启按题面修订，手改原稿仍可能沿用旧卡。编辑器和导出须核对同一份对照。
            need_groups = editing or 'blank_bases' in request.form
            automatic = ({i: c.front for i, c in enumerate(cards) if c.automatic_blanks}
                         if (package and need_groups) or (references and editing) else {})
            if cards and references:
                if progress:
                    progress(stage='compare', previous=True)
                previous = save_materials(references, folder, 'previous-')
                previous_index = load_previous_index(previous, card_types, bidirectional, max_text_chars=TEXT_LIMIT,
                                                     previous_pages=previous_pages, previous_page_texts=previous_page_texts,
                                                     diagnostics=stats, full_issues=request.form.get('all_issues') == '1',
                                                     check_pages=checking, progress=progress)
                if package and previous_index.unmarked:
                    return jsonify(error=f'旧卡包共 {len(previous_index.guids)} 条，未标记导出范围。'
                                   '请先核对完整包和历次增量，再恢复对照。', recover_history=True), 422
                if supplemental:
                    proofs = save_materials(supplemental, folder, 'original-')
                    updates.verify_originals(previous_index, proofs, progress=progress)
                if progress:
                    progress(stage='compare')
                matched = reuse_package_ids(cards, previous_index, bidirectional, updates,
                                            cloze_changes=cloze_changes, choice_changes=choice_changes,
                                            prompt_changes=prompt_changes if repair_prompts else None, progress=progress)
            alternatives = {}
            initial_limit = 0 if changes_only else card_limit
            if (not references or package) and need_groups:
                # 上限外的显式题也要保留其编号归属，不能把它的旧草稿转给前面的下划线题。
                alternatives = dict(blank_alternatives(cards, matched or set(), initial_limit, automatic))
            elif need_groups and any(c.blank_conflict for c in cards):
                # 旧原稿只允许选择明确写出的、整条匹配的分组。不开放其他推算结果。
                for i, fronts in blank_alternatives(cards, matched or set(), initial_limit):
                    if cards[i].blank_conflict:
                        alternatives[i] = [f for f in fronts if previous_index.known_blank(f, cards[i].back)]
            limit_batch(cards, stats, initial_limit, bidirectional, matched=matched, updates=updates)
    except BatchReadError as error:
        if error.paste_table_line:
            return jsonify(error=str(error), paste_issue_lines=[error.paste_table_line], paste_is_table=True), 422
        details = {}
        if error.page_retry:
            details["page_retry"] = error.page_retry
        if error.table_plan:
            details["table_plan"] = error.table_plan
        if error.page_batches:
            details["page_batches"] = error.page_batches
        if error.pdf_issues:
            details["pdf_issues"] = error.pdf_issues
        return jsonify(error=str(error), **details), 422
    except OSError:
        return jsonify(error='无法处理临时材料，请检查剩余空间和 web/uploads 目录权限，确认没有同名文件占用。'
                       '本批已停止，请保留当前材料和旧版对照，解决后重试。'), 500

    if progress:
        progress(stage='prepare')
    report = stats.pop('issue_report', None)
    if not cards:
        messages = ['没有生成笔记。']
        for row in stats['files'][:5]:
            reasons = row['issues'][:1] + row['warnings']
            messages.append(f"{row['name']} · {' '.join(reasons)}")
        if len(stats['files']) > 5:
            messages.append('仅列出前 5 份材料。')
        return jsonify(error='\n'.join(messages), issue_report=report, pdf_issues=pdf_issue_locations(stats),
                       paste_issue_lines=stats.get('paste_issue_lines', []),
                       paste_issue_reasons=stats.get('paste_issue_reasons', {}),
                       paste_is_table=stats.get('paste_is_table', False)), 422

    # 旧原文明确给出编号，或补充原稿完整匹配旧包。下划线题不能凭本版推算的分组纠正旧编号。
    correctable = {}
    if previous_index and updates:
        for i in updates.reassigned_clozes:
            if (old := updates.revised[i]) and previous_index.known_blank(old.front, old.back):
                # 只有旧原文时，不能一边换回编号，一边丢掉原有的补充说明。
                correctable[i] = "" if supplemental else editable_note(old)["back"]

    # 仅在主动进入编辑器时返回完整题面与答案，不在服务器保存原 PDF 或草稿。
    if editing:
        notes = [editable_note(card) for card in cards]
        # 草稿仍按原来分句后的材料校验。换用有句末标点的旧包，不应导致整批草稿失配。
        restored_periods = [i for i, card in enumerate(cards) if card.cloze_sentence and card.cloze_sentence == card.front]
        for i in restored_periods:
            notes[i]['front'] = cards[i].front[:-1]
        # 单份 PDF 的来源只显示页码。用文件名和整批原题核对草稿，避免写入未修改的答案与章名。
        batch = [[row['name'] for row in stats['files']], notes]
        raw = json.dumps(batch, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')
        for i in restored_periods:
            notes[i].update(front=cards[i].front, restored_period=True)
        data = {'success': True, 'notes': notes, 'note_count': len(notes), 'batch_key': hashlib.sha256(raw).hexdigest()}
        if previous_index:
            marks, checks = [], {}
            for i, card in enumerate(cards):
                details = {}
                if i in matched or not (issue := previous_index.transcript_conflict(card, details=details)):
                    continue
                if details.get("spacing"):
                    data.setdefault("spacing_hints", {})[i] = details["spacing"]
                if details.get("spacing_review"):
                    data.setdefault("spacing_reviews", {})[i] = details["spacing_review"]
                if issue == 'question_mark':
                    marks.append(i)
                else:
                    checks[i] = issue
            if marks:
                data['question_mark_checks'] = marks
            if checks:
                data['transcript_checks'] = checks
        if fragments := new_scan_fragments(cards, range(len(cards)), matched, data.get('transcript_checks', {})):
            data['scan_fragments'] = fragments
        if matched:
            # 核对旧稿与实际入库是两件事。推算风险仅供编辑器显示，不改变草稿和匹配依据。
            if not package:
                inferred = {i: reason for i in matched if (reason := previous_index.inferred_match(cards[i]))}
                if inferred:
                    data['inferred_matches'] = inferred
            # 核对键随对照变化，和原题及整批草稿校验分开。只认原题答完整命中。
            original_matches = matched.difference(updates.revised) if updates else matched
            if original_matches:
                data['original_matches'] = sorted(original_matches)
                if package:
                    for i in original_matches:
                        if key := original_answer_key(cards[i], previous_index):
                            data.setdefault('original_checks', {})[i] = key
                # 仅供编辑器核对草稿原题，不允许把旧文本里没有的分组当成可切换的旧卡。
                origins = {i: automatic[i] for i in original_matches if i in automatic and cards[i].kept_blank_numbers}
                if origins:
                    data['blank_origins'] = origins
        # 原页只供编辑器按本次文件序号定位，不参与旧草稿的整批校验。
        for i, (card, note) in enumerate(zip(cards, notes)):
            if card.partial_page:
                note['source_page'] = card.partial_page
            if location := alternate_transcript(card):
                data.setdefault('transcript_pages', {})[i] = location
        # 历史分组是由当前原题推导出的匹配候选，不改变整批草稿的校验值。
        for i, fronts in alternatives.items():
            notes[i]['blank_fronts'] = fronts
        # 选择项只指向本次原题生成的备选分组，不返回旧卡标识或旧答案。
        for i, card in enumerate(cards):
            if card.blank_conflict:
                positions = [j for j, front in enumerate(alternatives.get(i, ()))
                             if previous_index.known_blank(front, card.back)]
                data.setdefault('blank_choices', {})[i] = positions
                if card.blank_evidence_missing:
                    data.setdefault('blank_proof_needed', []).append(i)
        if comparisons := blank_comparisons(cards, alternatives, previous_index, updates, data.get('blank_choices')):
            data['blank_comparisons'] = comparisons
        if package and (conflicts := source_conflicts(cards, previous_index)):
            data['source_conflicts'] = conflicts
        if updates is not None:
            answers = {}
            for i, old in updates.revised.items():
                if old is None:
                    answers[str(i)] = {'package': True}
                    continue
                answer = answers[str(i)] = previous_answer(old)
                if supplemental and updates.qa and not updates.table_batch:
                    guid = cards[i].anki_identity[1]
                    if key := draft_answer_key(cards[i], old, previous_index, guid):
                        answer.update(verified_key=key, page=previous_index.partial_pages.get(guid))
            if supplemental:
                for answer in answers.values():
                    answer.update(package=True, verified_original='back' in answer)
            data['previous_answers'] = answers
            if updates.ambiguous:
                data['unmerged_answers'] = {str(i): unmerged_answer(updates, i) for i in updates.ambiguous}
                if supplemental:
                    groups = original_answer_groups(cards, previous_index, updates, data['unmerged_answers'])
                    if groups:
                        data['original_groups'] = groups
            for i in updates.reassigned_clozes:
                answers[str(i)]['cloze_conflict'] = True
                if supplemental and (old := updates.revised[i]):
                    answers[str(i)]['cloze_base'] = old.front
                elif i in correctable:
                    answers[str(i)]['explicit_cloze'] = True
            for i in updates.unverified_clozes:
                answers[str(i)]['unverified_cloze'] = True
            for i, hint in updates.cloze_layout_hints.items():
                answers[str(i)]['cloze_layout_hint'] = hint
            for i in updates.unlocated_revisions:
                answers[str(i)]['unlocated_revision'] = True
            for i in updates.review_revisions:
                answer = answers[str(i)]
                answer['review_revision'] = True
                if hint := updates.reading_hints.get(i):
                    answer['reading_hint'] = hint
                if i in updates.revision_groups['tolerance']:
                    answer['tolerance_revision'] = True
                    if position := updates.tolerance_positions.get(i):
                        answer['tolerance_position'] = position
                if location := data.get('transcript_pages', {}).get(i):
                    answer['transcript'] = location
            for i, page in updates.from_pdf_revisions.items():
                answers[str(i)]['old_pdf_page'] = page
            if conflict := updates.cloze_conflict(range(len(notes))):
                data['cloze_conflict'] = {'index': conflict[0], 'message': conflict[1]}
        response = jsonify(data)
        response.cache_control.no_store = True
        return response

    indices = range(len(cards))
    prior_edits = {}
    linked = {}
    requested_links = {}
    draft_reviews = {}
    restored = {}
    if ('matched_edits' in request.form or 'restored_edits' in request.form) and (
            not previous_index or 'edits' not in request.form):
        return jsonify(error='请同时提供上次匹配的对照和本次编辑。'), 400
    # 手动修改与本次生成的内容比较。旧版标识和自动修订不计入。
    originals = cards
    changed = set(updates.revised) if updates else set()
    changed.update(cloze_changes.intersection(indices))
    changed.update(choice_changes.intersection(indices))
    changed.update(prompt_changes.intersection(indices))
    remember = (not checking and selection is None and 'edits' in request.form
                and request.form.get('full_preview') == '1')
    if 'edits' in request.form or selection is not None:
        try:
            edits = json.loads(request.form.get('edits', '{}'))
            switched = set()
            if 'blank_bases' in request.form:
                originals = restore_blank_bases(originals, alternatives, edits, json.loads(request.form['blank_bases']))
                switched = {i for i in alternatives if cards[i].kept_blank_numbers and cards[i] is not originals[i]}
            matched_versions = json.loads(request.form['matched_edits']) if 'matched_edits' in request.form else {}
            if previous_index and 'blank_bases' in request.form and isinstance(matched_versions, dict):
                # 再次生成和换对照时都按本次原题重算。旧分组本身不能证明应该更新哪条笔记。
                for i, card in enumerate(originals):
                    if (card.blank_conflict and card.kept_blank_numbers
                            and previous_index.known_blank(card.front, card.back)):
                        matched_versions.setdefault(str(i), dict(front=card.front, back=card.back))
            restored_versions = {}
            if package and 'restored_edits' in request.form:
                restored_versions = json.loads(request.form['restored_edits'])
            bases = {}
            if updates and updates.cloze:
                bases = confirmed_cloze_bases(originals, updates.revised, previous_index,
                                              edits, matched_versions, restored_versions,
                                              corrections=correctable)
            cards = apply_edits(originals, edits, bidirectional=bidirectional, cloze_bases=bases)
            indices = [i for i in indices if edits.get(str(i), True) is not None]
            if not separate.issubset(indices):
                raise ValueError('单独保留的笔记须已勾选导出，请重新核对。')
            if 'draft_reviews' in request.form:
                draft_reviews = json.loads(request.form['draft_reviews'])
                if (len(request.form.getlist('draft_reviews')) != 1 or not isinstance(draft_reviews, dict)
                        or not draft_reviews or not draft_reviews.keys() <= {str(i) for i in indices}
                        or any(v is not None and (not isinstance(v, str) or len(v) != 64)
                               for v in draft_reviews.values())):
                    raise ValueError('草稿改答的核对信息有误，请重新读取草稿。')
            if previous_index:
                prior_clozes = {}
                edited = {int(i) for i, value in edits.items() if value is not None}
                # 完整命中的手改旧答可能是本包里唯一的词义。下一份对照未必相同。
                checkable = (updates.answer_conflicts | edited if remember and package and updates
                             and updates.qa and not updates.table_batch else set())
                answer_bases = {} if checkable or 'answer_checks' in request.form else None
                if 'matched_edits' in request.form or matched_versions:
                    prior_edits = matched_edit_ids(originals, indices, matched_versions, previous_index,
                                                   answer_bases=answer_bases,
                                                   cloze_fronts=prior_clozes, cloze_bases=bases, separate=separate)
                if package and 'restored_edits' in request.form:
                    candidates = matched_edit_ids(originals, indices, restored_versions, previous_index,
                                                  answer_bases=answer_bases,
                                                  cloze_fronts=prior_clozes, restored=True, cloze_bases=bases,
                                                  separate=separate)
                    # 原题的完整匹配及已确认的修改优先。只靠题面推断的修订不占用标识。
                    original_matches = matched.difference(updates.revised if updates else (), switched)
                    taken = set(prior_edits.values())
                    taken.update(card.anki_identity[1] for i, card in zip(indices, cards) if i in original_matches)
                    restored = {i: guid for i, guid in candidates.items()
                                if i not in original_matches and i not in prior_edits and guid not in taken}
                    prior_edits.update(restored)
                if 'answer_links' in request.form:
                    requested_links = json.loads(request.form['answer_links'])
                    linked = selected_old_answers(originals, cards, indices, previous_index, updates,
                                                  requested_links, separate, prior_edits)
                    prior_edits.update(linked)
                # 只核对手改实际沿用的旧页。此时不再解析材料或开启按题面改答。
                if updates is None and (edited or prior_edits):
                    updates = AnswerUpdates(qa=False, documents=documents)
                changed = match_package_edits(cards, indices, matched, previous_index, updates,
                                              prior_edits=prior_edits, prompt_changes=prompt_changes,
                                              separate=separate, edited=edited, progress=progress)
                if 'answer_checks' in request.form:
                    checks = json.loads(request.form['answer_checks'])
                    check_answer_targets(originals, cards, indices, previous_index, checks, matched,
                                         prior_edits, answer_bases)
                    if remember:
                        checkable.update(map(int, checks))
                if checkable:
                    for i, card in zip(indices, cards):
                        if i not in checkable or i not in matched or i in separate or i in linked:
                            continue
                        guid = card.anki_identity[1]
                        # 一次完整命中，或沿用上次手改完整命中的那条。题面推断和被占用的旧卡都不算。
                        if i in changed and prior_edits.get(i) != guid:
                            continue
                        old = answer_bases.get(guid) if i in changed else card
                        if key := draft_answer_key(originals[i], old, previous_index, guid):
                            stats.setdefault('draft_answer_keys', {})[i] = key
                if linked:
                    for i, card in zip(indices, cards):
                        if i in linked and (i not in matched or card.anki_identity[1] != linked[i]):
                            raise NoteEditError('已有其他成品匹配旧卡，或本题完整匹配了另一张旧卡。'
                                                '请核对这条笔记的旧答选择。', i, 'answer_link')
                # 先核实实际沿用的标识。前一次编辑的答案可能与最初的原文完全不同。
                if switched:
                    # 本次原稿命中的另一旧组不能借给草稿，必须命中草稿成品或经完整核实的旧版本。
                    failed = []
                    for i, card in zip(indices, cards):
                        if i not in switched or i in separate or previous_index.exact(card):
                            continue
                        guid = card.anki_identity[1]
                        if prior_edits.get(i) != guid or guid == originals[i].anki_identity[1]:
                            failed.append(i)
                    if failed:
                        raise BlankBaseError('无法核对草稿中的旧填空编号，请使用上次导入的完整对照和对应草稿。', failed)
                if prior_clozes:
                    for i, card in zip(indices, cards):
                        if i in changed and (front := prior_clozes.get(card.anki_identity[1])):
                            check_cloze_assignment(front, card.front, i)
        except (json.JSONDecodeError, RecursionError):
            return jsonify(error='无法读取编辑内容。'), 400
        except ValueError as error:
            return edit_error(error)

        if selection is not None:
            # 整批编辑和旧版匹配先确定每条笔记的标识，再按原顺序另存筛选结果。
            if not selection.issubset(indices):
                return jsonify(error='筛选包含已排除或不存在的笔记，请重新筛选。'), 400
            cards = [card for i, card in zip(indices, cards) if i in selection]
            indices = [i for i in indices if i in selection]

    no_changes = False
    if changes_only:
        # 同预览中的「未匹配或已改动」取交集，始终保留材料原序号供换号校验和逐题核对。
        keep = []
        unchanged = 0
        # 编辑器仍可继续改整批笔记。按序号保留已核实的手改，不把跳过的题答放入预览或下载。
        for i, card in zip(indices, cards):
            row = stats['files'][card.source_index]
            if i in matched and i not in changed:
                unchanged += 1
                row['unchanged_notes'] = row.get('unchanged_notes', 0) + 1
                if (remember and i not in separate
                        and (card.note_key != originals[i].note_key or str(i) in requested_links)):
                    # 只回传完整匹配的成品。切换到已导入的累计对照时，原文未改的旧答选择也应解除。
                    stats.setdefault('unchanged_edits', []).append(i)
            elif card_limit and len(keep) >= card_limit:
                row['limited_notes'] += 1
                if (remember and i in prior_edits and i not in linked and i in changed
                        and prior_edits[i] == card.anki_identity[1]):
                    # 本次修改尚未导出，保留上次已核对的版本，不把本次答案当成已入库。
                    stats.setdefault('limited_bases', []).append(i)
            else:
                keep.append((i, card))
                continue
            row['notes_generated'] -= 1
        if not keep and not checking:
            # 校对恰好把最后一处差异改回旧答。仅在整批编辑器明确请求且勾选数吻合时保留本页编辑。
            if not (remember and unchanged and request.form.getlist('finish_unchanged') == [str(unchanged)]):
                return jsonify(error='没有新增或已改动的笔记，未生成文件。请保留上次的累计对照。'), 422
            no_changes = True
        stats['unchanged_notes'] = unchanged
        indices = [i for i, _ in keep]
        cards = [card for _, card in keep]

    if updates and (conflict := updates.cloze_conflict(indices)):
        i, message = conflict
        return edit_error(NoteEditError(message, i))

    if draft_reviews:
        pending = pending_answer_reviews(cards, indices, previous_index, updates, draft_reviews, bases)
        if reviewing:
            # 改了题面，原题的旧答不能用来确认新去向。只在编辑器中返回本次最终匹配的可核实旧答。
            # 复用预检，不生成卡包。检查、下载及错误响应中都不提供这些答案。
            targets = {key: previous_answer(old)
                       for i, key in pending.items() if (old := updates.revised[i]) is not None
                       and old.front != originals[i].front
                       and (old.card_type != 'cloze' or cloze_layout(old.front) != cloze_layout(originals[i].front))}
            response = jsonify(success=True, targets=targets)
            response.cache_control.no_store = True
            return response
        if pending:
            i = min(pending)
            return jsonify(error=f'有 {len(pending)} 条改答仅凭题面匹配旧卡。请逐条核对后确认更新，'
                                 '或取消导出以保留旧卡。', note_index=i, field='draft_answer',
                           draft_reviews=pending), 400

    metadata_only = set()
    if references:
        if restored:
            stats['restored_matches'] = [i for i, card in zip(indices, cards)
                                         if i in changed and restored.get(i) == card.anki_identity[1]]
        stats['previous_matches'] = len(matched.intersection(indices))
        if chosen := linked.keys() & indices & changed:
            stats['answer_links'] = len(chosen)
        affected = {}
        # 用户主动选择另存时，新增是预期结果。这里只跳过对应条目的误匹配提示。
        separate_positions = {i for i, idx in enumerate(indices) if idx in separate} if separate else ()
        if warning := previous_index.material_warning(cards, affected=affected, separate=separate_positions):
            stats['material_warning'] = warning
            stats['material_checks'] = {indices[i]: reason for i, reason in affected.items()}
        separate.intersection_update(indices)
        separate.difference_update(matched)
        if separate:
            stats['separate_answers'] = len(separate)
        stats['matched_changes'] = len(changed.intersection(indices))
        corrected_options = {i for i in choice_changes.intersection(indices) if originals[i].prior_option_sides}
        for key, fixes in (('cloze_labels_moved', cloze_changes), ('choices_masked', choice_changes - corrected_options),
                           ('choices_rejoined', corrected_options),
                           ('ocr_prompts_repaired', prompt_changes)):
            if fixes:
                stats[key] = sum(i in fixes and i in changed and card.note_key == originals[i].note_key
                                 for i, card in zip(indices, cards))
        if package:
            stats['previous_package'] = True
            stats['unversioned_matches'] = unversioned_matches(cards, previous_index)
            metadata_only = metadata_only_changes(cards, previous_index, indices=indices, checkpoint=progress)
            if metadata_only:
                stats['metadata_only'] = len(metadata_only)
            conflicts = source_conflicts(cards, previous_index, indices=indices, originals=originals,
                                         separate=separate)
            if conflicts:
                stats['source_conflicts'] = conflicts
            if previous_index.is_reference:
                stats['previous_reference_count'] = len(previous_index.guids)
        if previous_pages:
            stats['previous_pages'] = previous_pages
        if update_answers or update_cloze:
            stats['answers_revised'] = len(updates.revised.keys() & indices)
            stats['answers_ambiguous'] = len(updates.ambiguous.intersection(indices))
            stats['answer_conflicts'] = len(updates.answer_conflicts.intersection(indices))
            if unverified := updates.unverified_edits.intersection(indices):
                stats['unverified_edits'] = len(unverified)
            if unverified := updates.unverified_pages.keys() & indices:
                stats['unverified_page_answers'] = len(unverified)
            if other := updates.other_pdfs.intersection(indices):
                stats['other_pdf_answers'] = len(other)
            if unknown := updates.unknown_pdfs.intersection(indices):
                stats['unknown_pdf_answers'] = len(unknown)
            if omitted := updates.omitted_pages.intersection(indices):
                stats['omitted_page_answers'] = len(omitted)
        if updates is not None:
            review = updates.from_pdf_revisions.keys() & indices
            if review:
                across = sum(1 for i, card in zip(indices, cards) if i in review and card.partial_page)
                if across:
                    stats['cross_page_revisions'] = across
                if len(review) > across:
                    stats['from_pdf_revisions'] = len(review) - across
            if uncertain := updates.manual_source_revisions.keys() & indices:
                stats['manual_source_revisions'] = len(uncertain)
                review.update(uncertain)
            if supplemental:
                missing = {i for i in updates.revised.keys() & indices if updates.revised[i] is None}
                stats['verified_originals'] = stats['answers_revised'] - len(missing)
                if missing:
                    stats['missing_originals'] = len(missing)
                    review.update(missing)
            for key in ('review_revisions', 'unverified_clozes', 'unlocated_revisions'):
                if selected := getattr(updates, key).intersection(indices):
                    stats[key] = len(selected)
                    review.update(selected)
            if review:
                stats['review_required'] = len(review)
            if positions := updates.tolerance_positions.keys() & indices:
                stats['tolerance_positions'] = len(positions)
            if located := updates.reading_hints.keys() & indices:
                stats['reading_positions'] = len(located)
            for kind, group in updates.revision_groups.items():
                if selected := group.intersection(indices):
                    stats[f'{kind}_revisions'] = len(selected)
    if output_format in {'apkg', 'all'}:
        try:
            previous_mod = request.form.get('previous_mod', type=int)
            if 'session_versions' in request.form:
                try:
                    versions = json.loads(request.form['session_versions'])
                except (ValueError, RecursionError):
                    versions = None
                if not package or not previous_index.valid_versions(versions, previous_mod):
                    return jsonify(error='无法核对本页编辑记录，请重新选择上次实际导入的对照。'), 400
                previous_index.session_versions = versions
            # 仅保护本次实际导出的手改。筛选掉改动、只另存新题或仅检查时无需额外等待。
            manual_changes = not checking and 'edits' in request.form and any(
                i in changed and (edits.get(str(i)) or i in prior_edits) for i in indices)
            wait_for_newer_timestamp(cards, previous_index, updates, previous_mod, manual_changes=manual_changes,
                                     checking=checking)
        except BatchReadError as error:
            return jsonify(error=str(error)), 422
    # 整页报告包含已修改或排除的原行，下载提醒须按最终选中的笔记重新计算。
    if fragments := new_scan_fragments(cards, indices, matched, stats.get('material_checks', {})):
        stats['scan_fragments'] = fragments
    if kept := sum(card.kept_blank_numbers for card in cards):
        stats['kept_blank_numbers'] = kept
    counts = Counter(card.source_index for card in cards)
    for index, row in enumerate(stats['files']):
        row['excluded_notes'] = row['notes_generated'] - counts[index]
        row['notes_generated'] = counts[index]
    if save_original:
        stats['original_notes'] = original_note_count(cards)
    if checking or no_changes:
        # 先执行与实际导出相同的校验、去重、旧版对照和编辑流程。此处不生成卡包或预览。
        if save_original:
            try:
                original_bytes(cards)
            except ValueError as error:
                return jsonify(error=str(error)), 422
        stats['notes_generated'] = len(cards)
        if output_format in {'apkg', 'all'}:
            stats['cards_generated'] = sum(card.review_count(bidirectional) for card in cards)
            stats['cloze_warnings'] = [i + 1 for i, card in zip(indices, cards)
                                       if card.card_type == 'cloze' and cloze_warning(card.front)]
        result = dict(success=True, stats=stats, issue_report=report)
        if no_changes:
            result.update(no_changes=True, files={}, download_urls={}, preview=[], reference=None, package_scope=[])
        response = jsonify(result)
        response.cache_control.no_store = True
        return response
    anki_stats = {}
    subdecks = output_format in {'apkg', 'all'} and request.form.get('subdecks', '').lower() in {'1', 'true', 'on'}
    scope = export_scope(stats, changes_only=changes_only, selection=selection is not None)
    if progress:
        progress(stage='export')
    try:
        output_paths = export_cards(
            cards,
            deck_name=deck_name,
            output_format=output_format,
            output_dir=app.config['OUTPUT_FOLDER'],
            bidirectional=bidirectional,
            filename_prefix=f"anki-{uuid.uuid4().hex}",
            anki_stats=anki_stats,
            source_names=[row['name'] for row in stats['files']] if subdecks else None,
            package_scope=scope, previous_index=previous_index, private_reference=True,
            save_original=save_original,
            edited_keys={fingerprint(c.note_key) for i, c in zip(indices, cards)
                         if c.note_key != originals[i].note_key} if table_parts else (),
            checkpoint=progress,
            before_publish=(lambda: progress(stage='publishing')) if progress else None,
        )
        # 读取上次结果时即使返回的是有效旧文件，也不能当成本批对照。校验值只给本页。
        checksums = {}
        for kind in ('apkg', 'reference'):
            if kind in output_paths:
                with open(output_paths[kind], 'rb') as stream:
                    checksums[kind] = hashlib.file_digest(stream, 'sha256').hexdigest()
    except ValueError as error:
        return jsonify(error=str(error)), 422
    except OSError:
        return jsonify(error='无法写入导出文件，请检查剩余空间、系统临时目录和输出目录权限后重试。如有本次残留文件，请勿导入。'), 500
    reference = None
    if 'reference' in output_paths:
        ref = os.path.basename(output_paths.pop('reference'))
        stats['reference_count'] = anki_stats['reference_count']
        reference = dict(url=url_for('download', filename=ref), filename=ref.partition('-')[2],
                         count=anki_stats['reference_count'])
    for index, name in anki_stats.get('subdecks', {}).items():
        stats['files'][index]['subdeck'] = name
    files = {kind: os.path.basename(path) for kind, path in output_paths.items()}
    if save_original and 'original' not in files:
        stats['no_original_notes'] = True
    full = request.form.get('full_preview') == '1'
    preview_cards = cards if full else cards[:5]
    return jsonify(
        success=True,
        issue_report=report,
        modified=anki_stats.get('modified'),
        session_versions=anki_stats.get('session_versions', {}),
        stats=dict(stats, notes_generated=anki_stats.get('note_count', len(cards)),
                   cards_generated=anki_stats.get('card_count', len(cards))),
        files=files,
        reference=reference,
        package_scope=anki_stats.get('package_scope', []),
        download_sha256=checksums,
        download_urls={kind: url_for('download', filename=name) for kind, name in files.items()},
        preview=[preview_note(card, bidirectional, index, full, updates, matched, changed,
                              manual=card.note_key != originals[index].note_key, metadata_only=index in metadata_only,
                              separate=index in separate, linked=index in linked,
                              prior_edit=index in prior_edits and prior_edits[index] == card.anki_identity[1])
                 for index, card in zip(indices, preview_cards)],
    )


@app.route('/download/<filename>')
def download(filename):
    """下载当前输出目录中的文件。"""
    private = filename.endswith(('.ankiref', '_original.json'))
    response = send_from_directory(
        os.path.abspath(app.config['OUTPUT_FOLDER']), filename, as_attachment=True,
        download_name=filename.partition('-')[2] if private else filename)
    if private:
        response.cache_control.no_store = True
    return response


@app.route('/health')
def health():
    """健康检查"""
    return jsonify({'status': 'ok', 'timestamp': datetime.now().isoformat()})


if __name__ == '__main__':
    prepare_console()
    print("="*60)
    print("🌐 Anki学习卡片生成器 - Web服务")
    print("="*60)
    print("本机访问 http://127.0.0.1:5000")
    print("="*60)
    
    app.run(host='127.0.0.1', port=5000, debug=False, use_reloader=False)
