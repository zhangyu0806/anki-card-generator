function scanWarning(stats) {
    const findings = Object.values(stats.scan_fragments ?? {});
    if (!findings.length) return '';
    const checks = new Set();
    for (const kind of findings) {
        // 空号只在单题内有意义。多题合并提醒时，引导回到各题上查看具体位置。
        const hint = kind?.reading_hint && findings.length > 1 ? '请逐题核对填空中标出的读数' : transcriptDifference(kind);
        if (hint) checks.add(hint);
    }
    const detail = [...checks].slice(0, 3).map(hint => hint + '。').join('');
    const more = checks.size > 3 ? '另有 ' + (checks.size - 3) + ' 类疑点，请逐条核对。' : '';
    return findings.length + ' 条新增笔记的补录读数可能残缺，请查看原页。' + detail + more;
}

function renderDownloads(container, data, onDownload, prefix = '下载 ') {
    container.replaceChildren();
    const formats = {apkg: 'Anki (.apkg)', flashcards: 'Flashcards JSON', quizlet: 'Quizlet CSV',
        original: '核对稿 JSON（' + data.stats.original_notes + ' 条，含明文答案）'};
    for (const [format, filename] of Object.entries(data.files)) {
        const link = document.createElement('a');
        link.className = 'download-btn';
        link.href = data.download_urls[format];
        link.download = format === 'original' ? filename.slice(filename.indexOf('-') + 1) : filename;
        link.textContent = prefix + formats[format];
        if (format === 'apkg' && (data.stats.material_warning || data.stats.review_required
                || data.stats.source_conflicts || data.stats.scan_fragments)) {
            link.onclick = event => {
                const warnings = [scanWarning(data.stats), data.stats.material_warning, sourceConflictWarning(data.stats),
                    revisionWarning(data.stats)].filter(Boolean);
                const question = data.stats.scan_fragments ? '已核对原页和本次内容，继续下载？'
                    : data.stats.material_warning ? '已核对首次制卡材料和本次内容，继续下载？'
                    : data.stats.source_conflicts ? '已核对上次编辑与本次内容，继续下载？' : '已核对这些修订，继续下载？';
                if (!confirm([...warnings, question].join('\n'))) event.preventDefault();
            };
        }
        // 未通过下载前核对，或仅取走核对稿，都不能解除未下载编辑的提醒。
        if (format !== 'original') link.addEventListener('click', event => {
            if (!event.defaultPrevented) onDownload();
        });
        container.append(link);
    }
    if (data.stats.no_original_notes) container.append('本次没有导出问答或填空，未生成核对稿。');
    if (data.files.original && data.stats.original_notes < data.stats.notes_generated) {
        container.append('核对稿只含本批问答和填空，未写入 ' + (data.stats.notes_generated - data.stats.original_notes)
            + ' 条概念卡。');
    }
}

function renderReference(container, {reference, package_scope: scope, stats}) {
    container.replaceChildren();
    if (!reference) {
        if (scope?.length) container.textContent = '这是部分卡包。旧材料无法确认过去的导出范围，未生成累计对照。'
            + '若已导入，请在「从历史卡包恢复对照」中，从已导入的完整 APKG 或累计对照按顺序补入本包。';
        return;
    }
    const link = document.createElement('a');
    link.href = reference.url;
    link.download = reference.filename;
    link.textContent = '保存累计对照（' + reference.count + ' 条 · .ankiref）';
    const labels = {changes: '增量', selection: '筛选', limited: '限量', pages: '选页', rows: '表格分批', lines: '问答分批'};
    const label = (scope || []).map(key => labels[key]).filter(Boolean).join('、');
    let note = scope?.includes('subset') ? '本包未覆盖全部旧笔记。' : label ? '这是' + label + '卡包。' : '';
    if (label && !stats.previous_package) note += '未提供旧版对照，累计对照仅含本批已导出的笔记。';
    const follow = scope?.includes('selection')
        ? '在「重导对照」选择已导入的筛选包，同批导入多份请逐份勾选。'
        : '在「添加旧版文件」选择同名 .ankiref。';
    container.append(link, document.createElement('br'), note + '只把 APKG 导入 Anki。确认历次导入成功后，'
        + follow + '对照文件含历史摘要，请勿分享。');
}

function originalSummary(stats) {
    if (stats.verified_originals === undefined || !stats.answers_revised) return '';
    return '其中 ' + stats.verified_originals + ' 条修订的旧题答与补充原稿完全一致。';
}

function revisionWarning(stats, checking = false) {
    if (!stats.review_required) return '';
    const missing = stats.missing_originals ? stats.missing_originals
        + ' 条修订的旧题答未能用补充原稿核实，仍按旧对照处理。请核对上次导入的版本。' : '';
    const blanks = stats.unverified_clozes ? stats.unverified_clozes
        + ' 条填空修订无法核实全部编号。换号会让复习记录对应到其他答案，请对照旧原文逐空核对。'
        + (stats.verified_originals === undefined ? '可在旧版对照里补充旧稿核对答案。' : '') : '';
    const source = stats.previous_reference_count ? '累计对照' : stats.previous_package ? '旧卡包' : '原材料';
    const pages = (stats.unlocated_revisions ? stats.unlocated_revisions
        + ' 条修订缺少旧题页码。同题可能另有含义，导入会沿用旧卡和复习记录，请核对原页和旧答案。' : '')
        + (stats.manual_source_revisions ? stats.manual_source_revisions
            + ' 条手改会沿用旧卡的复习记录，无法确认来自同一份 PDF。请核对文件名和旧页，含义不同时另存新笔记。' : '')
        + (stats.cross_page_revisions ? stats.cross_page_revisions
            + ' 条按' + source + '跨页改答，导入会沿用旧卡的复习记录。若题目含义不同，请点该题下的「查看与编辑」，保留旧卡、另存新笔记。' : '')
        + (stats.from_pdf_revisions ? stats.from_pdf_revisions
            + ' 条将用文本或表格修订旧 PDF 卡片。导入会沿用旧卡和复习记录，请对照原 PDF 核对词义。' : '');
    const action = checking ? '' : '请在题面预览中筛选「待核对的修订」，逐条核对或排除。';
    if (!stats.review_revisions) return pages + blanks + missing + action;
    const readings = stats.reading_revisions ? '其中 ' + stats.reading_revisions + (stats.reading_positions
        ? ' 条需核对读数的正负号、指数符号或单位前缀。' : ' 条与旧题只差正负号、指数符号或单位前缀。') : '';
    const powers = stats.power_revisions ? stats.power_revisions + ' 条需对照旧题核对 10 的上标和指数正负号。' : '';
    const decimals = stats.decimal_revisions ? stats.decimal_revisions + ' 条需对照旧题核对小数点位置。' : '';
    const units = stats.unit_revisions ? stats.unit_revisions + ' 条需对照旧题核对读数和单位。' : '';
    const models = stats.model_revisions ? stats.model_revisions + ' 条需核对型号中的字母 I、l、O 与数字 1、0。' : '';
    const tolerances = stats.tolerance_revisions ? stats.tolerance_revisions + (stats.tolerance_positions
        ? ' 条修订可能漏读了 ±，请核对容差位置和单位。' : ' 条比旧读数少了 ±，请核对容差和单位。') : '';
    const temperatures = stats.temperature_revisions ? stats.temperature_revisions + ' 条需对照旧题核对温度单位和度数符号，并留意负号是否漏读。' : '';
    return stats.review_revisions + ' 条来自补录页的答案修订仍有字符疑点，导入可能覆盖正确的旧答案。'
        + readings + powers + temperatures + decimals + units + tolerances + models
        + (checking ? '请先对照原页校对。' : '') + pages + blanks + missing + action;
}

function keptBlankNumbers(stats) {
    return stats.kept_blank_numbers ? stats.kept_blank_numbers
        + ' 条下划线填空沿用旧编号以保留复习记录，请逐张核对遮盖范围。' : '';
}

function readingReviewText(hint) {
    return (/^c\d+/.test(hint) ? '核对 ' : '核对') + hint;
}

function transcriptDifference(kind) {
    if (kind?.reading_hint) return '请' + readingReviewText(kind.reading_hint);
    switch (kind) {
        case 'prompt_label': return '题首可能混入问标，请核对题面和答案';
        case 'split_prompt': return '题面可能把汉字拆成偏旁，请核对量名和读数';
        case 'split_measurement': return '请核对题面中可能拆成偏旁的字及对应读数';
        case 'initial': return '首字母大小写不同';
        case 'initial_reading': return '首字母和读数符号不同';
        case 'tolerance_form': return '旧答带容差，请核对';
        case 'reading_change': return '读数符号不同';
        case 'power_change': return '旧答带指数，请核对上标和指数正负号';
        case 'missing_factor': return '请核对乘号与单位之间是否漏了数字或指数';
        case 'truncated_factor': return '请核对乘号后是否漏了数字、指数或单位';
        case 'unclear_length': return '请核对长度单位中形似的字母';
        case 'missing_exponent': return '请核对指数符号后是否漏了上标数字';
        case 'unclear_unit': return '请核对单位字母和上标';
        case 'unclear_power': return '请核对数字 10、上标和指数的正负号';
        case 'unclear_degree': return '请核对温度读数中的度数符号';
        case 'broken_model': return '请核对型号中的字母、连接符和数字是否连贯';
        case 'unclear_ohm': return '请核对电阻数值和 Ω，若有容差也请检查百分号';
        case 'unclear_tolerance': return '请核对容差中的数字、单位和百分号';
        case 'unclear_angle': return '请核对角度的正负号和 °，留意数字 0、字母 O 和句号';
        case 'reading_format': return '读数写法不同';
        case 'unit_spacing': return '填空后的单位间距不同';
        case 'unit_spacing_period': return '单位间距和句末的中文句号不同';
        case 'cloze_period': return '句末的中文句号不同';
        case 'reading_comma': return '两处读数间的逗号写法或间距不同';
        case 'multiple_spacing': return '单位间距、逗号或句号有多种旧写法';
        case 'merged_readings': return '旧卡多个读数在同一空，评分不会拆分';
        case 'blank_qa': return '旧卡为普通问答，复习记录留在原卡';
        case 'model_code': return '型号题的形似字符需核对';
        default: return '';
    }
}

function unmergedReason(card) {
    if (card.unverified_edit) return '分批改题未合并';
    if (card.other_pdf) return 'PDF 文件名不同或重名，未合并';
    if (card.unknown_pdf) return '旧题 PDF 来源不明，未合并';
    if (card.unverified_page) return '旧题第 ' + card.unverified_page + ' 页待核对，未合并';
    return card.omitted_page ? '旧题所在页未选，未合并' : '同题多答未合并';
}

function omittedPageWarning(stats) {
    const omitted = stats.omitted_page_answers ? stats.omitted_page_answers
        + ' 条旧题所在页未选，已单独保留。若确实移页改答，请在导入前选齐新旧页重新检查。' : '';
    const unverified = stats.unverified_page_answers ? stats.unverified_page_answers
        + ' 条跨页改答无法核实旧页，已单独保留。请在导入前对照旧页，补齐漏题或检查题型。' : '';
    const other = stats.other_pdf_answers ? stats.other_pdf_answers
        + ' 条与旧题的 PDF 文件名不同或有重名，已单独保留。若只是改名，请在导入前恢复原文件名并重新检查。' : '';
    const unknown = stats.unknown_pdf_answers ? stats.unknown_pdf_answers
        + ' 条旧题缺少可核对的 PDF 来源，已单独保留。请选齐并补录漏页，若只修订文本，请单独核对该材料。' : '';
    return omitted + unverified + other + unknown;
}

function metadataWarning(stats) {
    if (!stats.metadata_only) return '';
    return stats.metadata_only + ' 条旧笔记题答相同，但来源或标签有变化。重导可能覆盖 Anki 内的手工修改。'
        + '请先备份。只需新增和改题时，筛选「未匹配或已改动」后另存。';
}

function sourceConflictWarning({source_conflicts: conflicts}) {
    if (!conflicts) return '';
    const rows = Object.keys(conflicts);
    const revised = rows.filter(i => conflicts[i] === 'overwrite').length;
    const risks = [rows.length > revised && (rows.length - revised) + ' 条可能重复新增',
        revised && revised + ' 条可能覆盖旧答案'].filter(Boolean);
    const numbers = rows.slice(0, 5).map(i => Number(i) + 1).join('、') + (rows.length > 5 ? '…' : '');
    return '第 ' + numbers + ' 条的原始标识曾用于不同内容，' + risks.join('，') +
        '。请核对上次的改题和排除项，必要时先读取编辑草稿。';
}

// 搜索只使用服务端已遮住答案的题面。原始序号负责在筛选、翻页和排除后定位笔记。
function createQuestionPreview({openAt, studyAt, exportSelection, cancelRead, trackDownloads}, rememberSelection) {
    const byId = id => document.getElementById(id);
    const search = byId('questionSearch');
    const type = byId('questionType');
    const sourceFilter = byId('questionSource');
    const comparison = byId('previousMatchFilter');
    const sameFront = byId('sameFrontOnly');
    const revisions = byId('revisionOnly');
    const warnings = byId('clozeWarningOnly');
    const fragments = byId('scanFragmentOnly');
    const markedOnly = byId('markedOnly');
    const editedOnly = byId('editedOnly');
    const menus = [sourceFilter, comparison, type];
    const toggles = [sameFront, revisions, warnings, fragments, markedOnly, editedOnly];
    const batchEdit = byId('batchEdit');
    const saveSelection = byId('saveSelection');
    const status = byId('selectionStatus');
    const links = byId('selectionDownloads');
    const reference = byId('selectionReference');
    const list = byId('previewCards');
    const previous = byId('prevPage');
    const next = byId('nextPage');
    const size = 5;
    let data, matches, filtered, hasRevisions, risky, fragmentCount, editCount, matchingCards, page = 0;
    let repeated = [];
    let pending;

    function clearSelection() {
        pending?.abort();
        pending = null;
        status.textContent = '';
        links.replaceChildren();
        reference.replaceChildren();
        saveSelection.textContent = '另存筛选结果';
        saveSelection.hidden = batchEdit.hidden;
    }

    function setComparisonCurrent(current) {
        // 另存沿用已生成的笔记序号和对照。换过对照后须重新匹配，不能只换请求里的文件。
        const stale = !!data?.files.apkg && !current;
        if (stale && pending) clearSelection();
        // 已导入的筛选包仍需要保存其累计对照。匹配失效期间不提供旧筛选包下载。
        links.hidden = stale;
        saveSelection.disabled = stale;
        byId('selectionOutdated').hidden = !stale;
        return stale;
    }

    saveSelection.onclick = async () => {
        if (pending) return clearSelection();
        pending = new AbortController();
        const {signal} = pending;
        saveSelection.textContent = '停止等待';
        status.textContent = '正在按原顺序生成筛选结果…';
        try {
            const indices = matchedIndices();
            const result = await exportSelection([...indices], signal);
            if (signal.aborted) return;
            const {notes_generated, cards_generated} = result.stats;
            const cards = result.files.apkg ? ' · ' + cards_generated + ' 张 Anki 卡片' : '';
            status.textContent = '已另存 ' + notes_generated + ' 条笔记' + cards + '。整批下载保持不变。';
            if (result.stats.answer_links) status.textContent += result.stats.answer_links + ' 条将更新手选的旧卡。';
            status.textContent += scanWarning(result.stats) + (result.stats.material_warning || '')
                + sourceConflictWarning(result.stats) + metadataWarning(result.stats) + originalSummary(result.stats)
                + revisionWarning(result.stats) + keptBlankNumbers(result.stats);
            trackDownloads(indices, false);
            renderDownloads(links, result, () => trackDownloads(indices, true), '下载筛选结果 · ');
            renderReference(reference, result);
            rememberSelection(result);
            saveSelection.hidden = true;
        } catch (error) {
            if (signal.aborted) return;
            status.textContent = error.message;
            saveSelection.textContent = '重试另存';
        } finally {
            if (!signal.aborted) pending = null;
        }
    };

    function matchedIndices(items = matches) {
        return new Set(items.map(card => card.index));
    }

    function updateToggles() {
        const count = data.preview.filter(card => card.marked).length;
        byId('markedCount').textContent = '只看待复习（' + count + ' 条）';
        // 组合筛选有一项归零时，不能放宽范围后让用户另存或批量编辑其他题。
        // 已经是空列表时，清空再重输搜索词也不应取消勾选。
        const active = Number(!!search.value.trim()) + menus.filter(menu => menu.value).length
            + toggles.filter(toggle => toggle.checked).length;
        const keepEmpty = active > 1 || matches?.length === 0;
        const states = [
            [markedOnly, 'markedFilter', count],
            [editedOnly, 'editedFilter', editCount],
            [sameFront, 'reviewFilter', repeated.length],
            [revisions, 'revisionFilter', hasRevisions],
            [fragments, 'scanFragmentFilter', fragmentCount],
            [warnings, 'clozeFilter', risky && (data.files.apkg || warnings.checked)]
        ];
        for (const [toggle, id, available] of states) {
            if (!available && !keepEmpty) toggle.checked = false;
            byId(id).hidden = !available && !toggle.checked;
        }
    }

    function startStudy(card) {
        const items = matches;
        studyAt(data.files.apkg, items, items.indexOf(card), (cursor, edit, marksChanged) => {
            if (matches !== items) return;
            if (marksChanged && markedOnly.checked) {
                filter(items[cursor], cursor);
            } else {
                if (marksChanged) updateToggles();
                page = Math.floor(cursor / size);
                render(items[cursor]);
            }
            if (edit) openAt(items[cursor].index, matchedIndices(items));
        });
    }

    function render(focusCard, focusMark = false) {
        // 换页、筛选后不能再弹出旧范围的答案和批量操作。
        cancelRead();
        const pages = Math.ceil(matches.length / size);
        let focus;
        page = Math.max(0, Math.min(page, pages - 1));
        const count = data.files.apkg ? ` · ${matchingCards} 张 Anki 卡片` : '';
        byId('previewTitle').textContent = `题面预览 · ${matches.length} 条笔记` + count;
        list.replaceChildren();
        if (!matches.length) list.textContent = '没有匹配的题面，请调整或清除筛选。';
        for (const card of matches.slice(page * size, (page + 1) * size)) {
            const row = document.createElement('article');
            row.className = 'preview-card';
            const badge = document.createElement('span');
            badge.className = 'preview-card-type';
            badge.textContent = {qa: '问答', concept: '概念', cloze: '填空'}[card.type];
            if (card.bidirectional) badge.textContent += ' · 双向';
            if (card.answer_status === 'revised') badge.textContent += ' · 修订答案';
            if (card.verified_original !== undefined) {
                badge.textContent += card.verified_original ? ' · 旧题答与原稿一致' : ' · 原稿未核实旧答';
            }
            if (card.answer_status === 'separate') badge.textContent += ' · 保留旧卡，另存新答案';
            if (card.unverified_cloze) badge.textContent += ' · 需核对旧编号';
            if (card.cloze_layout_hint) badge.textContent += ' · ' + card.cloze_layout_hint;
            if (card.unlocated_revision) badge.textContent += ' · 缺少旧题页码';
            if (card.old_pdf_page) badge.textContent += ' · 修订旧 PDF 第 ' + card.old_pdf_page + ' 页';
            if (card.manual_source_revision) badge.textContent += ' · 请核对文件名';
            if (card.reading_hint) badge.textContent += ' · ' + readingReviewText(card.reading_hint);
            else if (card.reading_revision) badge.textContent += ' · 核对正负号、指数或单位';
            else if (card.power_revision) badge.textContent += ' · 核对 10 的上标和正负号';
            else if (card.temperature_revision) badge.textContent += ' · 核对温度单位、度数符号和负号';
            else if (card.decimal_revision) badge.textContent += ' · 核对小数点位置';
            else if (card.unit_revision) badge.textContent += ' · 核对读数和单位';
            else if (card.review_revision && !card.tolerance_revision) badge.textContent += ' · 需核对字符';
            if (card.tolerance_position) badge.textContent += ' · 核对容差和单位，从 ' + card.tolerance_position + ' 开始';
            else if (card.tolerance_revision) badge.textContent += ' · 核对容差和单位';
            if (card.kept_blank_numbers) badge.textContent += ' · 沿用旧编号';
            const material = data.stats.material_checks?.[card.index];
            const fragment = data.stats.scan_fragments?.[card.index];
            if (fragment) badge.textContent += ' · ' + transcriptDifference(fragment);
            if (material === 'page' || material === 'both') badge.textContent += ' · 核对原 PDF 页码';
            if (material === 'blank' || material === 'both') badge.textContent += ' · 核对旧填空分组';
            if (material === 'conflict') badge.textContent += ' · 旧填空分组冲突，将新增';
            if (material === 'question_mark') badge.textContent += ' · 末尾问号写法或间距不同，将新增';
            const difference = transcriptDifference(material);
            if (difference) badge.textContent += ' · ' + difference + (material === 'tolerance_form' ? '，原样将新增' : '，将新增');
            if (card.manual_edit) badge.textContent += ' · 手动修改';
            if (card.answer_status === 'ambiguous') badge.textContent += ' · ' + unmergedReason(card);
            if (data.files.apkg) badge.textContent += ` · ${card.card_count} 张卡`;
            if (card.repeated) {
                badge.classList.add('repeated');
                badge.textContent += ' · 相同题面';
            }
            const heading = document.createElement('div');
            heading.className = 'preview-heading';
            const label = document.createElement('label');
            label.className = 'mark-note';
            const mark = document.createElement('input');
            mark.type = 'checkbox';
            mark.checked = !!card.marked;
            mark.setAttribute('aria-label', '第 ' + (card.index + 1) + ' 条笔记待复习');
            mark.onchange = () => {
                card.marked = mark.checked;
                if (markedOnly.checked) filter(card, matches.indexOf(card), true);
                else updateToggles();
            };
            if (card === focusCard) focus = mark;
            label.append(mark, '待复习');
            heading.append(badge, label);
            const question = document.createElement('div');
            question.className = 'preview-card-front';
            question.textContent = card.front;
            const footer = document.createElement('div');
            footer.className = 'preview-footer';
            const source = document.createElement('small');
            const number = sourceFilter.hidden ? '' : (card.source_index + 1) + '. ';
            source.textContent = `第 ${card.index + 1} 条 · ${number}${card.source}`;
            if (card.previous_match !== undefined) {
                source.textContent += card.previous_match ? ' · 已匹配旧版' : ' · 未匹配旧版';
                if (card.previous_changed && card.answer_status !== 'revised') source.textContent += ' · 内容已改动';
                if (card.answer_linked) source.textContent += ' · 将更新手选的旧卡';
                else if (card.matched_edit) source.textContent += ' · 将更新上次编辑匹配的旧卡';
                else if (card.manual_edit && card.previous_changed && !card.answer_status)
                    source.textContent += ' · 手工修改将更新旧卡';
                if (card.metadata_only) source.textContent += ' · 仅来源或标签变化';
                const conflict = data.stats.source_conflicts?.[card.index];
                if (conflict) source.textContent += conflict === 'overwrite' ? ' · 可能覆盖旧答案' : ' · 可能重复新增';
            }
            const edit = document.createElement('button');
            edit.className = 'editor-button';
            edit.textContent = '查看与编辑';
            edit.setAttribute('aria-label', `查看与编辑第 ${card.index + 1} 条笔记`);
            // 即使全部可见题面都命中，筛选顺序也可能跳过已排除项或按相同题面重排。
            edit.onclick = () => openAt(card.index, filtered ? matchedIndices() : null, edit);
            const actions = document.createElement('div');
            actions.className = 'preview-actions';
            if (data.files.apkg) {
                const study = document.createElement('button');
                study.type = 'button';
                study.className = 'editor-button';
                study.textContent = '自测';
                study.setAttribute('aria-label', '从第 ' + (card.index + 1) + ' 条笔记开始自测');
                study.onclick = () => startStudy(card);
                if (card === focusCard && !focusMark) focus = study;
                actions.append(study);
            }
            actions.append(edit);
            footer.append(source, actions);
            row.append(heading, question);
            if (data.files.apkg && card.cloze_warning) {
                const issue = document.createElement('small');
                issue.className = 'cloze-warning';
                issue.textContent = card.cloze_warning + '请检查原文或编辑笔记。';
                row.append(issue);
            }
            row.append(footer);
            list.appendChild(row);
        }
        byId('previewPages').hidden = pages < 2;
        byId('pageInfo').textContent = `第 ${page + 1} / ${pages} 页`;
        previous.disabled = page === 0;
        next.disabled = page + 1 >= pages;
        focus?.focus({preventScroll: true});
        focus?.closest('article').scrollIntoView({block: 'nearest'});
    }

    function matchesPrevious(card, mode) {
        if (mode === 'review') return !!(card.review_revision || card.unverified_cloze || card.unlocated_revision
            || card.old_pdf_page || card.verified_original === false);
        if (mode === 'metadata') return !!card.metadata_only;
        if (mode === 'conflicts') return !!data.stats.source_conflicts?.[card.index];
        if (mode === 'material') return !!data.stats.material_checks?.[card.index];
        if (mode === 'changes') return !card.previous_match || card.previous_changed;
        return !mode || card.previous_match === (mode === 'matched');
    }

    function filter(focusCard, cursor, focusMark = false) {
        updateToggles();
        const term = search.value.trim().normalize('NFC').toLowerCase();
        const file = sourceFilter.value;
        const matchStatus = comparison.value;
        const candidates = sameFront.checked ? repeated : data.preview;
        matches = candidates.filter(card => (!type.value || card.type === type.value)
            && (!file || card.source_index === Number(file))
            && matchesPrevious(card, matchStatus)
            && (!revisions.checked || card.answer_status)
            && (!warnings.checked || card.cloze_warning)
            && (!fragments.checked || data.stats.scan_fragments?.[card.index])
            && (!markedOnly.checked || card.marked)
            && (!editedOnly.checked || card.manual_edit)
            && (!term || card.front.toLowerCase().includes(term) || card.source.normalize('NFC').toLowerCase().includes(term)));
        matchingCards = matches.reduce((total, card) => total + card.card_count, 0);
        filtered = Boolean(term || menus.some(menu => menu.value) || toggles.some(toggle => toggle.checked));
        byId('filterActions').hidden = !filtered;
        batchEdit.hidden = !matches.length || matches.length === data.preview.length;
        clearSelection();
        batchEdit.textContent = `查看答案并批量处理 ${matches.length} 条`;
        if (focusCard) {
            // 取消当前标记后，把焦点移到下一条仍在列表中的笔记。
            if (!matches.includes(focusCard)) focusCard = matches[Math.min(cursor, matches.length - 1)];
            if (focusCard) page = Math.floor(matches.indexOf(focusCard) / size);
            else markedOnly.focus();
        }
        render(focusCard, focusMark);
    }

    function update(result, edited) {
        const marks = edited ? matchedIndices(data.preview.filter(card => card.marked)) : new Set();
        if (!edited) for (const toggle of toggles) toggle.checked = false;
        data = result;
        // 文件名和页码都可能相同。沿用生成时的材料序号，排除整份后也不能切到其他文件。
        const selected = edited ? sourceFilter.value : '';
        sourceFilter.replaceChildren(new Option('全部材料', ''));
        sourceFilter.hidden = data.stats.files.length < 2;
        if (!sourceFilter.hidden) {
            data.stats.files.forEach((row, i) => {
                sourceFilter.add(new Option((i + 1) + '. ' + row.name + '（' + row.notes_generated + ' 条）', String(i)));
            });
            sourceFilter.value = selected;
        }
        const count = data.stats.previous_matches;
        comparison.hidden = count === undefined;
        if (!edited || comparison.hidden) comparison.value = '';
        if (!comparison.hidden) {
            const unmatched = data.stats.notes_generated - count;
            comparison.options[1].text = '已匹配旧版（' + count + ' 条）';
            comparison.options[2].text = '未匹配旧版（' + unmatched + ' 条）';
            comparison.options[3].text = '未匹配或已改动（' + (unmatched + data.stats.matched_changes) + ' 条）';
            const conflicts = Object.keys(data.stats.source_conflicts || {}).length;
            const option = comparison.querySelector('[value="conflicts"]');
            option.text = '需核对旧改动（' + conflicts + ' 条）';
            option.hidden = !conflicts && comparison.value !== 'conflicts';
            const review = comparison.querySelector('[value="review"]');
            const pending = data.stats.review_required || 0;
            review.text = '待核对的修订（' + pending + ' 条）';
            review.hidden = !pending && comparison.value !== 'review';
            const material = comparison.querySelector('[value="material"]');
            const affected = Object.keys(data.stats.material_checks || {}).length;
            material.text = '需核对旧材料（' + affected + ' 条）';
            material.hidden = !affected && comparison.value !== 'material';
            const metadata = comparison.querySelector('[value="metadata"]');
            metadata.text = '仅来源或标签变化（' + (data.stats.metadata_only || 0) + ' 条）';
            metadata.hidden = !data.stats.metadata_only && comparison.value !== 'metadata';
        }
        const groups = new Map();
        for (const [position, card] of data.preview.entries()) {
            card.packageIndex = position;  // 排除笔记后与编辑器的原始序号不同。
            card.marked = marks.has(card.index);
            // 与重导时的模型分组一致。填空遮盖后的文字可能恰好等于普通题面。
            const key = (card.type === 'cloze' ? 'cloze:' : 'basic:') + card.front;
            if (!groups.has(key)) groups.set(key, []);
            groups.get(key).push(card);
        }
        repeated = [...groups.values()].filter(group => group.length > 1).flat();
        for (const card of repeated) card.repeated = true;
        byId('reviewCount').textContent = `只看相同题面（${repeated.length} 条，已保留供核对）`;
        if (data.stats.answers_revised === undefined) revisions.checked = false;
        hasRevisions = data.preview.some(card => card.answer_status);
        editCount = data.preview.filter(card => card.manual_edit).length;
        byId('editedCount').textContent = '只看手动修改（' + editCount + ' 条）';
        risky = data.preview.filter(card => card.cloze_warning).length;
        fragmentCount = Object.keys(data.stats.scan_fragments ?? {}).length;
        byId('scanFragmentCount').textContent = '只看补录读数可能残缺的题（' + fragmentCount + ' 条）';
        byId('clozeWarningCount').textContent = '只看可能提示答案的填空（' + risky + ' 条，已保留原编号）';
        if (!edited) {
            search.value = type.value = '';
            page = 0;
        }
        filter();
    }

    function go(delta) {
        page += delta;
        render();
        byId('preview').scrollIntoView({block: 'start'});
    }
    previous.onclick = () => go(-1);
    next.onclick = () => go(1);
    batchEdit.onclick = () => openAt(matches[0].index, matchedIndices(), batchEdit);
    byId('clearFilter').onclick = () => {
        search.value = '';
        for (const menu of menus) menu.value = '';
        for (const toggle of toggles) toggle.checked = false;
        page = 0;
        filter();
        search.focus();
    };
    function refilter() {
        page = 0;
        filter();
    }
    search.oninput = refilter;
    for (const control of [...menus, ...toggles]) control.onchange = refilter;
    function clearComparison() {
        comparison.value = '';
        revisions.checked = false;
    }
    return {update, clearSelection, clearComparison, setComparisonCurrent};
}
