// 编辑始终使用生成当前结果时选定的文件和参数，草稿仅保留在此页面。
function createNoteEditor(showResult, readyToEdit, showError, rotationFor) {
    const byId = id => document.getElementById(id);
    const dialog = byId('editor');
    const open = byId('openEditor');
    const stopReading = byId('stopReading');
    const front = byId('noteFront');
    const clozeDiff = createClozeDiff(front, byId('clozeDiff'));
    const noteImage = createNoteImage(dialog, rotationFor);
    let checking = false;
    const clozeTools = attachClozeTools(front, byId('noteCloze'), {send, canCorrect, onChecking(active) {
        // 生成请求一旦提交就使用固定的草稿内容，不能让迟到的补挖只改写编辑器。
        checking = active;
        byId('exportDraft').disabled = byId('importDraft').disabled = active;
        if (dialog.open && draft) refreshCount();
    }});
    const back = byId('noteBack');
    const comparison = byId('originalNote');
    const originalSides = byId('originalSides');
    const spacingPanel = byId('spacingReview');
    const applySpacing = byId('applyOldSpacing');
    let spacingReview;
    const include = byId('includeNote');
    const separate = byId('separateAnswer');
    const confirmDraftAnswer = byId('confirmDraftAnswer');
    const draftTargets = new Map();
    const draftHint = byId('draftAnswerHint').textContent;
    const blankChoice = byId('blankChoice');
    const undoSelection = byId('undoSelection');
    let previousSelection = new Map();
    const draftCopies = new Map();
    const indexField = byId('noteIndex');
    const matchesOnly = byId('matchesOnly');
    const scope = byId('materialScope');
    const save = byId('saveNotes');
    const error = byId('editorError');
    const duplicate = byId('duplicateNote');
    const status = byId('draftStatus');
    const review = createCardReview(send);
    const tryNote = byId('tryNote');
    let source, modified, notes, batchKey, saved, draft, index, group;
    let previewMatches, order, previousIndex, nextIndex;
    // 对照数据独立于笔记和草稿，只在主动打开编辑器后展示。
    let previousAnswers = {};
    function scanReview(data = {}) {
        return {pages: data.transcript_pages ?? {}, fragments: data.scan_fragments ?? {}};
    }
    let scans = scanReview();
    function initialNotes(data) {
        return data.notes.map((note, i) => ({...note, include: true,
            original_check: data.original_checks?.[i] ?? note.original_check}));
    }

    // 原稿核对状态只供查看，不能据此指定手改后要沿用的旧卡。
    function priorStatus(data) {
        const result = {...data.previous_answers, ...data.unmerged_answers};
        for (const row of Object.values(data.unmerged_answers ?? {})) {
            if (row.original_group !== undefined) row.group = data.original_groups[row.original_group];
        }
        for (const [i, risk] of Object.entries(data.source_conflicts ?? {})) {
            result[i] = {...result[i], source_conflict: risk};
        }
        for (const i of data.question_mark_checks ?? []) result[i] = {...result[i], question_mark: true};
        for (const [i, kind] of Object.entries(data.transcript_checks ?? {})) {
            result[i] = {...result[i], transcript_check: kind, spacing_hint: data.spacing_hints?.[i],
                         spacing_review: data.spacing_reviews?.[i]};
        }
        for (const i of data.original_matches ?? []) {
            result[i] ??= {original_match: true};
            result[i].original_check = data.original_checks?.[i] ?? data.notes?.[i]?.original_check;
        }
        for (const [i, kind] of Object.entries(data.inferred_matches ?? {})) {
            result[i] = {...result[i], inferred: kind};
        }
        for (const [i, front] of Object.entries(data.blank_origins ?? {})) {
            if (result[i]?.original_match) result[i].blank_origin = front;
        }
        const needsProof = new Set(data.blank_proof_needed);
        for (const [i, positions] of Object.entries(data.blank_choices ?? {})) {
            result[i] = {...result[i], blank_choices: positions, blank_comparison: data.blank_comparisons?.[i],
                blank_proof_needed: needsProof.has(Number(i))};
        }
        return result;
    }
    let refreshBlankGroups = false;
    let matchedEdits = new Map();
    const manualReviews = new Map();
    // 同一组材料和对照下已导出的修订。只用于修改时间，不代替用户确认的导入历史。
    const sessionVersions = new Map();
    const restoredEdits = new Map();
    // 上次排除项未能按原题和原答案恢复。同题面只用于提示，不能自动排除。
    const reviewExclusions = new Set();
    let reviewSeparate = false;
    let reviewLinks = false;
    // 部分恢复时能准确定位但暂未采用的决定。只记录决定，不复制题答。
    const pendingDecisions = new Map();
    let edited = false;
    const appliedCopies = new Map();
    const unbackedEdits = new Set();
    const downloadCoverage = new Map();
    let pendingRead = null;
    // 新一批的原题与下载分开保留，核对后成功导出才替换上次结果。
    let candidate = null;
    const originals = () => candidate?.notes ?? notes;
    const baseline = () => candidate?.initialDraft ?? saved;
    const activeSource = () => candidate?.source ?? source;
    const activeBatchKey = () => candidate?.batchKey ?? batchKey;

    function cancelRead() {
        if (!pendingRead) return;
        pendingRead.abort();
        pendingRead = null;
        stopReading.hidden = true;
        stopReading.onclick = null;
        open.after(stopReading);
        open.disabled = false;
        open.textContent = '查看答案与编辑笔记';
    }

    function reset() {
        cancelRead();
        noteImage.reset();
        source = modified = candidate = batchKey = null;
        notes = saved = draft = group = order = previewMatches = null;
        previousAnswers = {};
        draftTargets.clear();
        scans = scanReview();
        refreshBlankGroups = false;
        matchedEdits.clear();
        manualReviews.clear();
        sessionVersions.clear();
        edited = false;
        appliedCopies.clear();
        downloadCoverage.clear();
        unbackedEdits.clear();
        updateBackupHint();
        front.value = back.value = '';
        index = 0;
        dialog.close();
    }

    function matchesSelection(types, limit) {
        return source && source.get('card_types') === types && editorLimit(source) === limit;
    }

    function matchesOptions(options, previous) {
        if (!source) return false;
        function sameFiles(key, selected) {
            const files = source.getAll(key);
            return files.length === selected.length && files.every((file, i) => file === selected[i]);
        }
        return sameFiles('previous_pdf', previous) && Object.entries(options).every(([key, value]) =>
            Array.isArray(value) ? sameFiles(key, value) : source.get(key) === value);
    }

    function materials() {
        return {files: source.getAll('file'), previous: source.getAll('previous_pdf'),
            bidirectional: source.get('bidirectional') === 'true',
            text: source.get('text') || '', pasteTable: source.get('paste_table'), pages: source.get('pages') || '',
            pageTexts: source.get('page_texts') || '[]', pasteFormat: source.get('paste_format') || 'auto'};
    }

    function matchesMaterials(files, text, pages, pasteFormat, pageTexts, pasteTable) {
        if (!source) return false;
        const previous = materials();
        // 只信任原文件对象及其顺序，文件名相同也可能是另一份 PDF。
        return previous.pasteTable === pasteTable && previous.text === text && (!text || previous.pasteFormat === pasteFormat)
            && previous.pages === pages && previous.pageTexts === pageTexts && previous.files.length === files.length
            && previous.files.every((file, i) => file === files[i]);
    }

    function changes(items) {
        const edits = {};
        const initial = originals();
        items.forEach(({front, back, include}, i) => {
            if (!include) edits[i] = null;
            else if (front !== initial[i].front || back !== initial[i].back) edits[i] = {front, back};
        });
        return edits;
    }

    function sameReference(body) {
        return matchesOptions({previous_pages: body.get('previous_pages'),
            previous_page_texts: body.get('previous_page_texts')}, body.getAll('previous_pdf'));
    }

    function hasPackage(body) {
        return /\.(apkg|ankiref)$/i.test(body.get('previous_pdf')?.name);
    }

    function originalAnswerLink(note, i, exact, backup = false) {
        if (note.answer_link) return note.answer_link;
        if (!exact || note.separate || note.front !== originals()[i].front
            || note.front !== exact.front) return;
        // 暂时排除时不会提交旧题答。把已有的核对键留作重新勾选后须复核的选择。
        if (note.back === exact.back) return backup && !note.include ? exact.draftKey ?? exact.backupKey : undefined;
        const prior = candidate?.previousAnswers ?? previousAnswers;
        const key = prior?.[i]?.group?.choices.find(v => v.back === exact.back)?.key;
        // 本页仍可用完整手改版本核实。离开本页只带核对键，须重新附上旧稿，不能凭摘要更新。
        return key ?? (backup ? exact.draftKey ?? exact.backupKey : undefined);
    }

    // 「还原本条」只还原题答。若仍沿用手动匹配的旧卡，即使题答与本批原文相同也须保留选择。
    function savedAnswerLink(note, i) {
        if (note.answer_link) return note.answer_link;
        const exact = matchedEdits.get(i);
        if (exact?.draftKey && !note.separate && note.front === exact.front && note.back !== exact.back) {
            return exact.draftKey;
        }
    }

    // 只在本页、同一批原题和同一对照内保留完整匹配过的手动版本。推断的修订不算。
    function rememberMatches(data) {
        for (const [guid, version] of Object.entries(data.session_versions || {})) sessionVersions.set(guid, version);
        manualReviews.clear();
        const next = new Map();
        if (!saved) return matchedEdits.clear();
        // 临时排除不会删除已经导入的笔记。仍在本页保留其匹配依据，排除期间不提交。
        for (const [i, before] of matchedEdits) {
            if (!saved[i].include) next.set(i, before);
        }
        // 增量预览不含跳过和超限项。只记住服务端核实的手改，继续编辑时仍须用同一对照复核。
        for (const i of data.stats.unchanged_edits || []) {
            if (!saved[i]?.include || saved[i].separate) continue;
            delete saved[i].answer_link;
            const {front, back} = saved[i];
            if (front !== notes[i].front || back !== notes[i].back) next.set(i, {front, back});
        }
        for (const i of data.stats.limited_bases || []) {
            if (matchedEdits.has(i)) next.set(i, matchedEdits.get(i));
        }
        for (const note of data.preview) {
            if (!note.previous_match || note.answer_status) continue;
            const i = note.index;
            if (!note.previous_changed) delete saved[i].answer_link;
            if (note.review_revision || note.old_pdf_page || note.unlocated_revision) {
                manualReviews.set(i, {reading: note.review_revision, transcript: note.transcript,
                    tolerance: note.tolerance_revision, tolerance_position: note.tolerance_position,
                    reading_hint: note.reading_hint,
                    oldPage: note.old_pdf_page, unlocated: note.unlocated_revision,
                    uncertainSource: note.manual_source_revision});
            }
            if (!note.previous_changed && note.manual_edit) {
                const {front, back} = saved[i];
                next.set(i, {front, back});
            } else if (note.matched_edit && matchedEdits.has(i)) {
                // 再次生成时会清空编辑器里的旧答案。趁本次逐题核对仍在，留下能由旧包复核的选择。
                const key = originalAnswerLink(saved[i], i, matchedEdits.get(i));
                if (key) saved[i].answer_link = key;
                else next.set(i, matchedEdits.get(i));
            }
        }
        for (const [i, exact] of next) {
            const key = data.stats.draft_answer_keys?.[i];
            if (key) {
                exact.draftKey = key;
                // 新对照已经完整命中上次修订的成品，后续改答应核对这版，不能再用起初原答的键。
                delete saved[i].original_check;
            }
        }
        matchedEdits = next;
        // 先编辑、后选择对照或开启修订时，相当于读取没有旧卡依据的草稿。
        // 状态随这次编辑保留，不能因一次限量导出或暂时排除就认为已核对。
        saved.forEach((note, i) => {
            if (note.type === 'concept' || note.answer_link || note.original_check || next.has(i)) return;
            if (note.front === notes[i].front && note.back === notes[i].back) delete note.unbound_edit;
            else if (!source.has('previous_pdf') || !updatesEnabled(source, note.type)) note.unbound_edit = true;
        });
        edited = hasAnswerLinks() || saved.some(note => note.separate) || Object.keys(changes(saved)).length > 0;
        // 整批请求返回完整预览，序号仍对应原稿。实际生成了一部分不代表排除、超限或增量跳过的修改也能找回。
        unbackedEdits.clear();
        for (const [i, entry] of downloadCoverage) {
            if (!sameNote(saved[i], entry.note)) downloadCoverage.delete(i);
        }
        if (edited && (data.preview.length < saved.length || downloadCoverage.size)) {
            const exported = new Set(data.preview.map(item => item.index));
            saved.forEach((note, i) => {
                if (sameNote(note, notes[i]) || hasAppliedCopy(i)) return;
                // 曾点过同版下载，或另存时漏掉这版修改，以该记录为准。尚无记录时按当前整批范围判断。
                if (!(downloadCoverage.get(i)?.clicked ?? exported.has(i))) unbackedEdits.add(i);
            });
        }
        updateBackupHint();
    }

    function appendBases(body, field, versions, items) {
        const bases = {};
        for (const [i, before] of versions) {
            const item = items[i];
            if (item.answer_link) continue;
            // 换了分组或还原到自动编号时，不得沿用先前选中的那组复习记录。
            if (field === 'matched_edits' && item.blank_base !== saved[i].blank_base) continue;
            if (item.include && (before.front !== item.front || before.back !== item.back)) {
                bases[i] = {front: before.front, back: before.back};
            }
        }
        if (Object.keys(bases).length) body.set(field, JSON.stringify(bases));
    }

    function verifiedGroups(i) {
        const positions = (candidate?.previousAnswers ?? previousAnswers)?.[i]?.blank_choices;
        return positions?.map(p => originals()[i].blank_fronts?.[p]).filter(Boolean);
    }

    function updatesEnabled(body, type) {
        return body.get(type === 'cloze' ? 'update_cloze_answers' : 'update_answers') === 'true';
    }

    // 仅在同一页签、同一个旧文件对象下识别刚刚亲手改答的副本。既不写入草稿，也不记住勾选的确认。
    const manualCopies = new WeakMap();
    function singleMaterial(body) {
        const files = body.getAll('previous_pdf');
        return files.length === 1 && !hasPackage(body) ? files[0] : null;
    }

    function rememberManualCopy(file) {
        const body = activeSource(), material = singleMaterial(body);
        if (!material || !updatesEnabled(body, 'qa')) return;
        const prior = candidate?.previousAnswers ?? previousAnswers;
        const edits = new Map();
        for (const {index: i, original, front, back, include, separate} of file.entries) {
            const old = prior?.[i];
            if (include && !separate && original.type === 'qa' && front === original.front && back !== original.back
                && draft[i].draft_review === undefined && old?.back && !old.package) {
                edits.set(i, {front, back, previous: old.back, source: old.source});
            }
        }
        manualCopies.set(material, {batch: file.batch_key, direction: body.get('bidirectional'), edits});
    }

    function appendEdits(body, items) {
        if (items) {
            const edits = changes(items);
            body.set('edits', JSON.stringify(edits));
            if (body.get('changes_only') === 'true' && body.get('full_preview') === '1') {
                body.set('finish_unchanged', String(items.filter(note => note.include).length));
            }
            const independent = [];
            const bases = {};
            const links = {};
            const checks = {};
            const reviews = {};
            const switched = items === saved && !sameReference(body);
            const switching = switched && matchedEdits.size;
            const prior = candidate?.previousAnswers ?? previousAnswers;
            const comparing = body.has('previous_pdf');
            const copy = !switched && manualCopies.get(singleMaterial(body));
            const manual = copy && copy.batch === activeBatchKey() && copy.direction === body.get('bidirectional')
                ? copy.edits : null;
            items.forEach((note, i) => {
                if (note.include && note.separate) independent.push(i);
                if (edits[i] && note.blank_base) bases[i] = note.blank_base;
                const key = switching ? savedAnswerLink(note, i) : note.answer_link;
                if (note.include && key) links[i] = key;
                // 旧答本身的草稿不能按另一份对照里的唯一同题答案改写。只核对最终去向，不指定旧卡。
                let check;
                if (items !== saved) check = restoredEdits.get(i)?.backupKey;
                else if (switching) check = matchedEdits.get(i)?.draftKey;
                // 恢复排除项再勾选时，题答与原文相同，edits 中没有这项。对照可能只剩另一词义。
                // 同一对照里未变的原题已经完整核实，不要把整批核对键都发回去。
                if (!check && note.original_check && (edits[i] || comparing
                    && (switched || note.original_check !== prior?.[i]?.original_check))) check = note.original_check;
                if (!note.include || note.separate || key) return;
                if (check) checks[i] = check;
                else if (comparing && updatesEnabled(body, note.type)) {
                    // 直接改题也可能把修订转向另一张旧卡。只有真正按题面推断的改答才需确认。
                    // 换对照时仅凭题面匹配的旧答可能已经是另一个词义。
                    if (note.unbound_edit || (switched && edits[i]) || promptChanged(note, originals()[i])) {
                        reviews[i] = note.draft_review ?? null;
                    } else if (note.draft_review !== undefined) {
                        const typed = manual?.get(i);
                        if (typed && typed.front === note.front && typed.back === note.back
                            && typed.previous === prior?.[i]?.back && typed.source === prior[i].source) return;
                        reviews[i] = note.draft_review;
                    }
                }
            });
            if (Object.keys(reviews).length) body.set('draft_reviews', JSON.stringify(reviews));
            if (Object.keys(links).length) body.set('answer_links', JSON.stringify(links));
            if (Object.keys(checks).length) body.set('answer_checks', JSON.stringify(checks));
            if (independent.length) body.set('separate_answers', JSON.stringify(independent));
            if (Object.keys(bases).length) body.set('blank_bases', JSON.stringify(bases));
        }
        if (items && !candidate && matchedEdits.size && sameReference(body)) {
            appendBases(body, 'matched_edits', matchedEdits, items);
        }
        if (modified) body.set('previous_mod', modified);
        if (!candidate && sessionVersions.size && sameReference(body)) {
            body.set('session_versions', JSON.stringify(Object.fromEntries(sessionVersions)));
        }
    }

    function copySource(material) {
        const body = new FormData();
        for (const [key, value] of material) body.append(key, value);
        // 另存会写出明文答案。应用编辑、另存筛选时都重新读取当前选项。
        const saveOriginal = byId('saveOriginal');
        body.set('save_original', String(saveOriginal.checked && !saveOriginal.disabled
            && ['apkg', 'all'].includes(body.get('format'))));
        return body;
    }

    async function exportSelection(indices, signal) {
        const body = copySource(source);
        if (saved || sessionVersions.size) appendEdits(body, saved);
        if (!body.has('session_versions')) body.delete('previous_mod');
        body.delete('all_issues');
        body.delete('full_preview');
        body.delete('finish_unchanged');
        body.set('export_indices', JSON.stringify(indices));
        const data = await send('/upload', body, signal);
        // 随后的整批修订也要比用户刚下载的筛选包更新。
        if (!signal.aborted) modified = data.modified ?? modified;
        return data;
    }

    // 增量按整批原序号编辑，最后才限制实际变动的条数。导出请求仍保留增量和限量。
    function editorLimit(body) {
        return body.get('changes_only') === 'true' ? '' : body.get('card_limit');
    }

    function forEditing(body) {
        if (body.get('changes_only') !== 'true') return body;
        const request = copySource(body);
        request.delete('changes_only');
        request.delete('card_limit');
        return request;
    }

    function matchesBatch(body) {
        return matchesMaterials(body.getAll('file'), body.get('text') || '', body.get('pages') || '',
                                body.get('paste_format'), body.get('page_texts') || '[]', body.get('paste_table'))
            && matchesSelection(body.get('card_types'), editorLimit(body));
    }

    function prepare(body) {
        // 是否沿用预览范围只取决于本批笔记，不依赖用户是否打开过编辑器。
        if (!matchesBatch(body)) return false;
        if (saved || sessionVersions.size) appendEdits(body, saved);
        return true;
    }

    function accept(body, timestamp, reuse) {
        if (!reuse) reset();
        else if (!sameReference(body)) {
            // 换用旧包后下划线的编号可能变化，必须重新读取原题，同时保留已应用的编辑。
            refreshBlankGroups = notes?.some(note => note.type === 'cloze');
            // 本次超限、排除或选择另存的手改尚未核实去向。下次纳入旧卡修订时仍须核对。
            saved?.forEach((note, i) => {
                if (note.type !== 'concept' && (note.front !== notes[i].front || note.back !== notes[i].back)) {
                    note.unbound_edit = true;
                }
            });
            // 仅在新对照成功处理后转成需复核的旧卡选择。失败或取消时原页仍能用完整手改继续。
            for (const i of matchedEdits.keys()) {
                const key = savedAnswerLink(saved[i], i);
                if (key) saved[i].answer_link = key;
            }
            matchedEdits.clear();
            sessionVersions.clear();
        }
        body.delete('session_versions');
        body.delete('edits');
        body.delete('finish_unchanged');
        body.delete('separate_answers');
        body.delete('answer_links');
        body.delete('answer_checks');
        body.delete('draft_reviews');
        body.delete('matched_edits');
        body.delete('blank_bases');
        body.delete('previous_mod');
        source = body;
        // 重选同名旧文件也必须重读，保留已应用的手工编辑。
        previousAnswers = body.has('previous_pdf') ? null : {};
        modified = timestamp ?? modified;
    }

    function hasEdits() {
        return edited;
    }

    function hasAnswerLinks() {
        // 换对照后即使还未改动已核实的旧答，也可能要回到编辑器排除这条。
        return saved?.some((note, i) => note.answer_link || note.draft_review !== undefined || matchedEdits.get(i)?.draftKey
            || note.unbound_edit || note.original_check && note.original_check !== notes[i].original_check
            || note.type !== 'concept' && (note.front !== notes[i].front || note.back !== notes[i].back));
    }

    async function send(path, body, signal, onProgress) {
        const options = body instanceof FormData ? {body} : {
            headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)
        };
        return requestCardData(path, {method: 'POST', signal, ...options}, onProgress);
    }

    function clearError() {
        error.textContent = '';
        duplicate.hidden = true;
        duplicate.onclick = null;
        front.removeAttribute('aria-invalid');
        back.removeAttribute('aria-invalid');
        separate.removeAttribute('aria-invalid');
        answerLink.removeAttribute('aria-invalid');
        confirmDraftAnswer.removeAttribute('aria-invalid');
        include.removeAttribute('aria-invalid');
    }

    function offerDuplicate(other, message, followGroup, sharedMatch) {
        const outside = group && !group.has(other);
        duplicate.textContent = (sharedMatch ? '查看匹配同一旧卡的第 ' : '查看重复的第 ')
            + (other + 1) + ' 条' + (outside ? '（筛选外）' : '');
        duplicate.hidden = false;
        duplicate.onclick = () => {
            const from = index;
            matchesOnly.checked = followGroup && !outside;
            display(other);
            error.textContent = message;
            offerDuplicate(from, message, followGroup, sharedMatch);
            duplicate.focus();
        };
    }

    function promptChanged(note, original) {
        if (!note || !original || note.type === 'concept' || note.front === original.front) return false;
        // 只改空内答案可继续看已读取的旧稿。题干、编号或提示变了须按成品再查一次。
        const prompt = text => note.type !== 'cloze' ? text : text.replace(clozeMarkers(),
            (_, number, content) => '{{c' + number + '::' + content.slice(content.split('::', 1)[0].length) + '}}');
        return prompt(note.front.trim()) !== prompt(original.front);
    }

    async function inspectDraftTargets(err, body, signal) {
        const requests = err.locations.draft_reviews;
        for (const key of Object.values(requests)) draftTargets.delete(key);
        if (!Object.keys(requests).some(i => promptChanged(draft[i], originals()[i]))) return;
        if (hasPackage(body) && !body.has('previous_original')) return;
        byId('savingTitle').textContent = '正在核对改题后的旧答…';
        try {
            const {targets} = await send('/editor/draft-answers', body, signal);
            if (signal.aborted) return;
            // 只认服务器再次核实的相同去向和题答，不按恢复前的行号显示原题的旧答。
            for (const key of Object.values(requests)) {
                const old = targets?.[key];
                if (typeof old?.back === 'string' && typeof old.source === 'string') draftTargets.set(key, old);
            }
        } catch {
            // 读取中断仍停在核对处。此时清空旧答，不能回退到改题前的内容。
        }
    }

    function showEditError(err) {
        if (err.field === 'draft_answer' && err.locations?.draft_reviews) {
            // 完整匹配、尚未导出的条目不需要确认。按本次实际要覆盖的旧卡定位。
            for (const [i, key] of Object.entries(err.locations.draft_reviews)) {
                if (!draft[i] || typeof key !== 'string' || !/^[a-f0-9]{64}$/.test(key)) continue;
                draft[i].pending_review = key;
                draft[i].draft_review = null;
            }
            prepareScopes(draftCopies.size ? new Set(draftCopies.keys()) : null, 'draft-answers');
        }
        const followGroup = matchesOnly.checked;
        if (Number.isInteger(err.noteIndex) && draft[err.noteIndex]) display(err.noteIndex);
        error.textContent = err.message;
        if (err.batchSize || (err.interrupted && hasPendingEdits())) {
            error.textContent = (err.batchSize ? '编辑仍在，请先下载草稿再调整材料。'
                : '编辑仍在，可先下载草稿备份。') + err.message;
            byId('draftTools').open = true;
            queueMicrotask(() => byId('exportDraft').focus());
        }
        if (Number.isInteger(err.duplicateIndex) && draft[err.duplicateIndex]) {
            offerDuplicate(err.duplicateIndex, err.message, followGroup, ['separate', 'answer_link'].includes(err.field));
        }
        const field = err.field === 'front' ? front : err.field === 'back' ? back
            : err.field === 'answer_link' ? answerLink
            : err.field === 'draft_answer' ? confirmDraftAnswer
            : err.field === 'separate' ? (byId('separateAnswerBlock').hidden ? include : separate) : null;
        if (field) {
            field.setAttribute('aria-invalid', 'true');
            // 在请求结束、对话框解除 inert 后把光标放回出错的输入框。
            queueMicrotask(() => field.focus());
        }
    }

    function originalForReview() {
        const original = originals()[index];
        const base = draft[index].blank_base;
        return base ? {...original, front: base} : original;
    }

    // 对照本次材料生成的原题，和「旧版材料的答案」分开展示。
    function compareOriginal() {
        originalSides.replaceChildren();
        if (!dialog.open || !comparison.open) return;
        const original = originalForReview();
        const backLabel = original.type === 'cloze' ? '补充说明' : '答案';
        for (const [key, field, label] of [['front', front, '题面'], ['back', back, backLabel]]) {
            if (draft[index][key] === original[key]) continue;
            const heading = document.createElement('small');
            heading.textContent = '原' + label;
            const content = document.createElement('div');
            content.className = 'original-text';
            content.tabIndex = 0;
            content.setAttribute('aria-label', heading.textContent);
            content.textContent = original[key] || '（原来为空）';
            const reset = document.createElement('button');
            reset.type = 'button';
            reset.className = 'editor-button';
            reset.textContent = '只还原' + label;
            reset.disabled = !include.checked;
            reset.onclick = () => {
                field.value = original[key];
                field.dispatchEvent(new Event('input', {bubbles: true}));
                field.focus();
            };
            originalSides.append(heading, content, reset);
        }
    }
    comparison.ontoggle = compareOriginal;

    function showSpacingReview(review) {
        spacingReview = review;
        spacingPanel.hidden = !review;
        spacingPanel.open = false;
        const list = spacingPanel.querySelector('ul');
        list.replaceChildren();
        if (!review) return;
        const {more = [], units, period} = review;
        spacingPanel.querySelector('summary').textContent = more.length
            ? '查看其余 ' + more.length + ' 处间距' : '对照旧稿调整间距';
        for (const change of more) {
            const row = document.createElement('li');
            row.textContent = change;
            list.append(row);
        }
        list.hidden = !more.length;
        applySpacing.hidden = spacingPanel.querySelector('small').hidden = !units;
        applySpacing.textContent = units ? '采用旧稿的 ' + units.length + ' 处间距' + (period ? '并补回句末「。」' : '') : '';
    }

    function canApplySpacing() {
        const note = draft[index], original = originals()[index];
        return !!spacingReview?.units && !checking && note.include && !note.separate && !note.blank_base
            && note.type === 'cloze' && front.value === original.front && back.value === original.back;
    }

    applySpacing.onclick = () => {
        if (!canApplySpacing()) return;
        // 下标按 Unicode 字符计。倒序调整空外的空格，保留每一个原字符和填空编号。
        const chars = Array.from(front.value);
        for (const [start, size, spaces] of spacingReview.units.slice().reverse()) {
            const unit = chars.slice(start, start + size).filter(c => c !== ' ');
            if (chars[start - 2] !== '}' || chars[start - 1] !== '}' || !unit.length || unit.some(c => /[{}\n]/.test(c))) return;
            for (const pos of spaces) {
                if (pos < 0 || pos > unit.length) return;
                unit.splice(pos, 0, ' ');
            }
            chars.splice(start, size, ...unit);
        }
        front.value = chars.join('') + (spacingReview.period ? '。' : '');
        front.dispatchEvent(new Event('input', {bubbles: true}));
        front.focus();
    };

    function refreshComparison() {
        const original = originalForReview();
        const current = draft[index];
        byId('rematchHint').hidden = original.type === 'concept' || current.front === original.front
            || !updatesEnabled(activeSource(), original.type);
        comparison.hidden = original.front === current.front && original.back === current.back;
        applySpacing.disabled = !canApplySpacing();
        if (comparison.hidden) comparison.open = false;
        if (comparison.open) compareOriginal();
    }

    function refreshBlankChoice() {
        if (byId('blankChoiceBlock').hidden) return;
        const note = draft[index], base = originalForReview();
        const changed = note.front !== base.front || note.back !== base.back;
        blankChoice.disabled = checking || !note.include || changed;
        byId('blankChoiceHint').textContent = !note.include ? '本次已排除，旧卡保持不变。'
            : note.separate ? '已选择另存。相同题答仍会匹配旧卡，改答后会新增。'
            : changed ? '已有手工修改。要换组，请先备份草稿并还原本条。'
            : note.blank_base ? '已按所选分组显示编号，修改会沿用这组旧卡的复习记录。请逐张试看，检查其他编号是否露出答案。'
            : '旧材料有不同分组。请按空位顺序对照原编号，选择后可逐张试看。直接导出会新增，不确定时请取消勾选。';
    }

    const answerLink = byId('answerLink');
    const answerComparison = byId('answerComparison');
    const answerList = answerComparison.querySelector('dl');

    function resetAnswerComparison() {
        answerComparison.ontoggle = null;
        answerComparison.open = false;
        answerComparison.hidden = true;
        answerList.replaceChildren();
    }

    function showDraftAnswerReview() {
        const note = draft[index];
        byId('draftAnswerReview').hidden = !note.pending_review || note.separate || !note.include || !!note.answer_link;
        if (note.pending_review) {
            byId('draftAnswerHint').textContent = draftHint + (hasPackage(activeSource()) ? ''
                : '旧材料只能推算卡片标识，不能确认上次导入的实际版本。');
        }
        confirmDraftAnswer.checked = !!note.pending_review && note.pending_review === note.draft_review;
    }
    confirmDraftAnswer.onchange = () => {
        clearError();
        const note = draft[index];
        note.draft_review = confirmDraftAnswer.checked ? note.pending_review : null;
    };

    function showAnswerLink(prior) {
        resetAnswerComparison();
        const note = draft[index];
        const single = note.answer_link && prior?.verified_key === note.answer_link;
        const choices = single ? [{key: prior.verified_key, back: prior.back, page: prior.page}]
            : prior?.group?.choices ?? [];
        const selected = choices.find(v => v.key === note.answer_link);
        byId('answerLinkBlock').hidden = !choices.length && !note.answer_link;
        answerLink.replaceChildren();
        byId('linkedAnswer').textContent = selected?.back ?? '';
        if (byId('answerLinkBlock').hidden) return;
        answerLink.add(new Option('不指定旧卡，按正常规则处理', ''));
        // 手机可能只显示选项开头。相近长答案先按本次列表序号对照，实际选择仍用旧卡和完整题答的核对值。
        const compare = choices.some(item => item.back.length > 8 || /\s{2}|[^\S ]/.test(item.back));
        const labels = choices.map((item, i) => (compare ? '旧答 ' + (i + 1) + ' · ' : '')
            + (item.page ? '旧第 ' + item.page + ' 页' : '缺少旧页码'));
        choices.forEach((item, i) => {
            const text = Array.from(item.back.replace(/\s+/g, ' '));
            answerLink.add(new Option(labels[i] + ' · ' + text.slice(0, 50).join('') + (text.length > 50 ? '…' : ''), item.key));
        });
        if (compare) {
            answerComparison.hidden = false;
            answerComparison.ontoggle = () => {
                answerList.replaceChildren();
                if (!answerComparison.open) return;
                choices.forEach((item, i) => {
                    const title = document.createElement('dt');
                    title.textContent = labels[i];
                    const value = document.createElement('dd');
                    value.textContent = item.back;
                    answerList.append(title, value);
                });
            };
        }
        if (note.answer_link && !selected) {
            const stale = new Option('上次选择的旧答未核实', note.answer_link);
            stale.disabled = true;
            answerLink.add(stale);
        }
        answerLink.value = note.answer_link ?? '';
        const count = single ? '补充原稿已核实草稿对应的旧答。'
            : choices.length ? '补充原稿核实了 ' + choices.length + ' / ' + prior.group.count + ' 条同题旧答。' : '';
        byId('answerLinkHint').textContent = count + (selected
            ? '请对照原页与下方旧答。导入会更新所选旧卡并沿用复习记录，其他旧卡保留。'
            : note.answer_link ? '请重新添加对应旧包和补充原稿，或取消指定。未核实的选择无法导出。'
            : '原稿会单独保留。仅在确认含义一致时选择要更新的旧卡。');
    }
    answerLink.onchange = () => {
        clearError();
        invalidateParts();
        const note = draft[index];
        note.answer_link = answerLink.value || undefined;
        display(index);
        if (byId('answerLinkBlock').hidden) back.focus();
        else answerLink.focus();
    };

    function showBlankComparison(item = null) {
        const panel = byId('blankComparison');
        panel.hidden = !item;
        panel.open = false;
        const [oldLabel, newLabel] = panel.querySelectorAll('dt');
        const [before, after] = panel.querySelectorAll('dd');
        panel.querySelector('summary').textContent = item
            ? '对照旧分组 · 第 ' + item.position + ' 处答案不同' : '';
        oldLabel.textContent = item ? '旧稿 c' + item.old_number + ' · 共 ' + item.old_cards + ' 张' : '';
        newLabel.textContent = item ? '本次 c' + item.new_number + ' · 共 ' + item.new_cards + ' 张' : '';
        before.textContent = item?.old_answer ?? '';
        after.textContent = item?.new_answer ?? '';
        panel.querySelector('small').textContent = item
            ? '旧稿「' + item.source + '」已与旧对照核实。按读入时的空位顺序比较，未选择旧卡。'
                + '如需保留评分，请用旧稿作为制卡材料，核实原编号后再改答。' : '';
    }

    function showBlankChoice() {
        const groups = verifiedGroups(index);
        byId('blankChoiceBlock').hidden = !groups?.length;
        blankChoice.replaceChildren();
        if (!groups?.length) return;
        blankChoice.add(new Option('用本次自动编号，另存新笔记', ''));
        groups.forEach((text, i) => {
            const numbers = Array.from(text.matchAll(clozeMarkers()), m => m[1]);
            const sequence = numbers.slice(0, 12).join('、') + (numbers.length > 12 ? '…' : '');
            blankChoice.add(new Option('旧分组 ' + (i + 1) + '（' + new Set(numbers).size + ' 张）' + sequence, String(i)));
            if (draft[index].blank_base === text) blankChoice.value = String(i);
        });
    }

    blankChoice.onchange = () => {
        if (blankChoice.disabled) return;
        const base = blankChoice.value === '' ? undefined : verifiedGroups(index)[Number(blankChoice.value)];
        const original = originals()[index];
        invalidateParts();
        restoredEdits.delete(index);
        Object.assign(draft[index], {blank_base: base, front: base ?? original.front,
            cloze_count: base ? new Set(Array.from(base.matchAll(clozeMarkers()), m => m[1])).size : original.cloze_count});
        display(index);
    };

    function refreshCount() {
        const basicCount = activeSource().get('bidirectional') === 'true' ? 2 : 1;
        let count = 0, cards = 0;
        let selected = 0, selectedCards = 0, groupCards = 0;
        for (const [i, note] of draft.entries()) {
            const size = note.cloze_count ?? basicCount;
            if (group?.has(i)) {
                groupCards += size;
                if (note.include) {
                    selected++;
                    selectedCards += size;
                }
            }
            if (!note.include) continue;
            count++;
            cards += size;
        }
        front.disabled = back.disabled = !include.checked;
        clozeDiff.refresh();
        separate.disabled = !include.checked;
        answerLink.disabled = !include.checked;
        refreshBlankChoice();
        refreshComparison();
        byId('noteCloze').hidden = !include.checked || draft[index].type !== 'cloze';
        tryNote.disabled = checking || !include.checked;
        tryNote.hidden = !['apkg', 'all'].includes(activeSource().get('format'));
        if (group) {
            const estimate = tryNote.hidden ? '' : `，预计 ${selectedCards} / ${groupCards} 张卡`;
            byId('bulkCount').textContent = `范围内已选 ${selected} / ${group.size} 条${estimate}`;
        }
        const estimate = tryNote.hidden ? '' : `，预计 ${cards} 张 Anki 卡`;
        byId('editorCount').textContent = count
            ? `导出 ${count} 条笔记${estimate}，排除 ${draft.length - count} 条。`
            : '请至少保留一条笔记。';
        if (count && activeSource().get('changes_only') === 'true') {
            const limit = Number(activeSource().get('card_limit'));
            byId('editorCount').textContent = `整批已勾选 ${count} 条，排除 ${draft.length - count} 条。仅导出新增或有改动的笔记`
                + (limit ? `，最多 ${limit} 条。` : '。');
        }
        byId('includeAll').hidden = count === draft.length;
        undoSelection.hidden = !previousSelection.size;
        undoSelection.textContent = '撤销批量勾选（' + previousSelection.size + ' 条）';
        save.disabled = checking || !count;
    }

    function toleranceHint(row) {
        return row.tolerance_position ? '请从 ' + row.tolerance_position + ' 开始核对，留意 ± 后的容差和单位是否漏读或移位。'
            : '请核对是否漏读了 ± 后的容差和单位。';
    }

    function display(position, followImage = false) {
        clearError();
        comparison.open = false;
        index = position;
        byId('editorBody').scrollTop = 0;
        const note = draft[index];
        const originalStatus = (candidate?.previousAnswers ?? previousAnswers)?.[index];
        showBlankChoice();
        showBlankComparison(originalStatus?.blank_comparison);
        const applied = !candidate && manualReviews.get(index);
        const checkReading = applied?.reading;
        const {pages, fragments} = candidate?.scans ?? scans;
        noteImage.select(activeSource(), originals()[index],
            pages[index] ?? (checkReading ? applied.transcript : originalStatus?.transcript));
        indexField.max = draft.length;
        indexField.value = index + 1;
        byId('noteTotal').textContent = draft.length;
        const positionInGroup = order.indexOf(index);
        // 手动跳转、恢复草稿或校验报错都可能需要查看筛选范围外的原题。
        if (positionInGroup < 0) matchesOnly.checked = false;
        previousIndex = matchesOnly.checked ? order[positionInGroup - 1] : index - 1;
        nextIndex = matchesOnly.checked ? order[positionInGroup + 1] : index + 1;
        byId('previousNote').disabled = !draft[previousIndex];
        byId('nextNote').disabled = !draft[nextIndex];
        if (group) {
            byId('bulkInfo').textContent = positionInGroup < 0
                ? '筛选结果共 ' + group.size + ' 条' : '匹配项 ' + (positionInGroup + 1) + ' / ' + group.size;
        }
        const type = {qa: '问答', concept: '概念', cloze: '填空'}[note.type];
        const match = group ? (group.has(index) ? ' · 匹配筛选' : ' · 筛选范围外') : '';
        byId('noteInfo').textContent = [type, note.source, ...(note.headings ?? [])].join(' · ') + match;
        if (fragments[index]) byId('noteInfo').textContent += ' · 补录原稿读数可能残缺。'
            + transcriptDifference(fragments[index]) + '。点「查看原页」对照，无法确认时可排除本条。';
        if (checkReading) byId('noteInfo').textContent += ' · 上次应用的读数有疑点，请对照原页和旧答案。';
        if (applied?.tolerance) byId('noteInfo').textContent += toleranceHint(applied);
        if (applied?.reading_hint) byId('noteInfo').textContent += '请' + readingReviewText(applied.reading_hint) + '。';
        if (applied?.oldPage) byId('noteInfo').textContent += ' · 上次应用的编辑会修订旧 PDF 第 '
            + applied.oldPage + ' 页的卡片。请核对题意，若含义不同可另存为新笔记。';
        if (applied?.uncertainSource) byId('noteInfo').textContent += '无法确认来自同一份 PDF，请核对文件名。';
        if (applied?.unlocated) byId('noteInfo').textContent += ' · 上次应用的编辑会修订缺少页码的旧卡，请对照旧答案。';
        byId('clozeHint').hidden = note.type !== 'cloze';
        // 已应用的完整匹配优先于编辑前的判断。刚恢复的草稿还要等服务端核实。
        const renamed = note.draft_review !== undefined && !note.answer_link
            && (note.pending_review || (!originalStatus?.original_match && !matchedEdits.has(index)))
            && updatesEnabled(activeSource(), note.type) && promptChanged(note, originals()[index]);
        const verified = !renamed && !candidate && matchedEdits.has(index) && !originalStatus?.blank_choices;
        const selectedGroup = verifiedGroups(index)?.includes(note.blank_base);
        const prior = renamed ? draftTargets.get(note.pending_review) : verified ? null : originalStatus;
        const originalMatch = prior?.original_match;
        const inferred = originalStatus?.inferred;
        if (originalStatus?.blank_proof_needed) {
            byId('noteInfo').textContent += ' · 旧对照缺少其他填空的分组依据。直接导出会新增，可排除本条，'
                + '补充上次导入的完整核对稿，或用原题核实编号后再改。';
        } else if (originalStatus?.blank_comparison) {
            byId('noteInfo').textContent += ' · 本次原题与旧稿的分组不同。直接导出会新增，可先排除本条。';
        } else if (originalStatus?.blank_choices?.length === 0) {
            byId('noteInfo').textContent += ' · 旧填空分组无法完整核对或已由同批其他题沿用。直接导出会新增。可先排除本条，另用原题和当时的旧答核实编号后再改。';
        }
        if (inferred) {
            const page = inferred === 'page' || inferred === 'both';
            const blank = inferred === 'blank' || inferred === 'both';
            byId('noteInfo').textContent += ' · 请核对旧版来源。'
                + (page ? '旧文本或表格缺少原页码。若最初用 PDF 制卡，重导可能重复新增。' : '')
                + (blank ? '无法确认上次的填空分组，旧编号不同可能重复新增。' : '')
                + '可改用上次导入的完整 APKG 或累计对照，无法确认时排除本条。';
        } else if (originalMatch) {
            byId('noteInfo').textContent += ' · 原稿已匹配旧卡，手工修改可能更新旧卡并沿用复习记录。';
        }
        const pending = !verified && !originalMatch && !note.answer_link && restoredEdits.has(index) && hasPackage(activeSource());
        const unmerged = prior?.answer_status === 'ambiguous';
        const old = prior?.package || prior?.back !== undefined ? prior : null;
        byId('oldAnswerBlock').hidden = (!prior || !!originalMatch || (!!prior?.blank_choices && !prior.source_conflict))
            && !verified && !pending;
        byId('oldAnswerSource').textContent = verified && inferred
            ? '上次编辑与旧材料相符，仍须核对实际导入的卡包。'
            : verified
            ? '上次编辑已完整匹配旧卡。继续修改或还原本条都可能更新这张旧卡，沿用它的复习记录。请在应用后核对匹配结果。'
            : old?.verified_original ? '补充原稿与旧对照的完整题答一致 · ' + old.source + '。请核对题意和来源。'
            : old?.verified_original === false ? '补充原稿未能核实这条旧题答。请对照上次导入的版本，无法确认时取消「导出这条笔记」。'
            : old?.package ? '原始题面在旧版卡包中有匹配，索引不含旧答案。请在应用后核对匹配结果。'
            : old ? (note.type === 'cloze' ? '旧版编号填空 · ' : '原始题面对应的旧答案 · ') + old.source : '';
        if (unmerged && !pending) {
            const action = prior.unverified_edit ? '请在原材料改好后重新分批。'
                : prior.other_pdf ? '请核对文件名，若只是改名，请恢复原名后重试。'
                : prior.unknown_pdf ? '请选齐并补录漏页，若只修订文本，请单独核对该材料。'
                : prior.unverified_page || prior.omitted_page ? '请选齐新旧页并对照原图，补齐漏题后再试。'
                : '请对照旧题核实是否应同时保留两种答案。';
            byId('oldAnswerSource').textContent = '原稿核对 · ' + unmergedReason(prior)
                + '。原样导出会单独保留，复习记录留在旧卡。' + action
                + '不想新增时，取消「导出这条笔记」。修改后请核对应用结果。';
        }
        if (old?.explicit_cloze) {
            byId('oldAnswerSource').textContent += '。请按旧稿原编号逐空纠正，可同时订正其余答案。请保留题干、空位、提示和已有补充说明，应用后再试看。';
        } else if (old?.cloze_conflict && !old.cloze_base) {
            byId('oldAnswerSource').textContent += (old.package
                ? '可补充与旧对照一致的核对稿，或将题面和补充说明逐字改回旧版，先应用再修订。'
                : '。旧稿的下划线分组由本版推算。请改用已导入的完整卡包或累计对照核实编号。');
        }
        if (old?.cloze_layout_hint) byId('oldAnswerSource').textContent += old.cloze_layout_hint;
        if (old?.unverified_cloze) {
            byId('oldAnswerSource').textContent += '原稿的填空编号未能全部核实。请对照旧原文逐空检查，无法确认时取消「导出这条笔记」以保留旧卡。';
        }
        if (old?.review_revision) {
            byId('oldAnswerSource').textContent += (old.transcript ? '同题的补录页' : '这条补录的原稿')
                + '有字符疑点。请点「查看原页」对照读数，再核对应用结果。';
            if (old.tolerance_revision) byId('oldAnswerSource').textContent += toleranceHint(old);
            if (old.reading_hint) byId('oldAnswerSource').textContent += '请' + readingReviewText(old.reading_hint) + '。';
        }
        if (old?.unlocated_revision) {
            byId('oldAnswerSource').textContent += '旧题没有页码。请点「查看原页」与旧答案核对。若是另一种含义，可以另存为新笔记。';
        }
        if (old?.old_pdf_page) {
            byId('oldAnswerSource').textContent += '本条会修订旧 PDF 第 ' + old.old_pdf_page
                + ' 页的卡片。请对照原 PDF 核对题意，若是不同答案，可以另存为新笔记。';
        }
        if (prior?.question_mark) {
            byId('oldAnswerSource').textContent += '补录题面与旧题仅末尾问号写法或间距不同。原样导入会新增笔记。'
                + '请对照原页和旧稿。若同题有多种旧答，请先修正逐页补录再重新检查。';
        }
        if (prior?.transcript_check) {
            byId('oldAnswerSource').textContent += '补录原稿与旧题对照 · ' + transcriptDifference(prior.transcript_check)
                + '。原样导入会新增笔记。请查看原页和旧稿，核对后修改或排除本条。';
            if (prior.spacing_hint) byId('oldAnswerSource').textContent += '对照稿中，' + prior.spacing_hint + '。';
            else if (['unit_spacing', 'unit_spacing_period'].includes(prior.transcript_check)) {
                byId('oldAnswerSource').textContent += '整题摘要无法定位哪一空。请在「补充旧稿核对答案」加入核对稿，或逐空核对单位前和斜线两侧的空格。';
            }
        }
        showSpacingReview(prior?.spacing_review);
        if (prior?.source_conflict) {
            const risk = prior.source_conflict === 'overwrite' ? '可能覆盖旧答案' : '可能重复新增';
            byId('oldAnswerSource').textContent += '原稿需核对旧改动，直接导出' + risk
                + '。请先读取上次的编辑草稿，或取消「导出这条笔记」保留旧卡。修改后请核对应用结果。';
        }
        if (renamed) {
            byId('oldAnswerBlock').hidden = false;
            byId('oldAnswerSource').textContent = !note.pending_review
                ? '题面已改，应用时将重新核对旧答。'
                : old ? '改题后将更新的旧答案 · ' + old.source + '。请核对修改后的题面及词义。'
                : '题面已改，未能读取新题面对应的旧答案。请核对上次导入的材料，无法确认时排除本条或另存。';
        } else if ((restoredEdits.get(index)?.backupKey || note.original_check && !originalMatch) && !note.answer_link) {
            byId('oldAnswerBlock').hidden = false;
            byId('oldAnswerSource').textContent += '草稿曾匹配同题旧答。应用时将核实是否仍是这张卡，无法核实时请重选当时的对照或排除本条。';
        } else if (pending) {
            byId('oldAnswerSource').textContent += '恢复的编辑尚待核对。若与旧卡完整匹配，继续修改可能更新旧卡。请在应用后核对匹配结果。';
        }
        byId('separateAnswerBlock').hidden = !note.separate && !note.pending_review
            && ((!old && !originalMatch && !verified && !pending && !selectedGroup) || !!old?.cloze_conflict);
        separate.checked = !!note.separate;
        byId('oldAnswer').textContent = old?.back ?? '';
        showAnswerLink(prior);
        showDraftAnswerReview();
        if (note.answer_link) {
            byId('oldAnswerBlock').hidden = true;
            byId('separateAnswerBlock').hidden = true;
        }
        byId('noteBackLabel').textContent = note.type === 'cloze' ? '补充说明（选填）' : old ? '本次导出的答案' : '答案';
        front.value = note.front;
        clozeDiff.reset(note.type === 'cloze' ? old?.back : null, old?.cloze_conflict);
        clozeTools.show(originalForReview());
        back.value = note.back;
        include.checked = note.include;
        refreshCount();
        // 仅继续翻看已打开的同一原页。换页、定位错误和恢复草稿仍从提示开始。
        if (followImage) noteImage.reveal('start');
    }

    function setGroup(matches) {
        group = matches;
        order = group ? [...group] : [];
        byId('bulkTools').hidden = !group;
        matchesOnly.checked = !!group;
    }

    // 材料与章节只缩小当前筛选范围。「本次恢复」还包括用户同意恢复的范围外笔记。
    function prepareScopes(restored, preferred) {
        const matches = previewMatches;
        setGroup(matches);
        scope.replaceChildren();
        scope.hidden = true;
        scope.onchange = null;
        // 打开或成功读取草稿时固定范围，核对中重新勾选不会改变上下条的位置。
        const body = activeSource();
        const files = body.getAll('file');
        const multiple = files.length + Number(body.has('text') || body.has('paste_table')) > 1;
        const initial = originals();
        const scopes = new Map();
        if (restored) scopes.set('restored', {label: '本次恢复', items: restored});
        draft.forEach((note, i) => {
            if (note.pending_review) add('draft-answers', '需核对改答', i);
        });
        const review = draftReview(true);
        if (review.reviewItems.length) scopes.set('review-exclusions', {
            label: '需核对旧' + decisionLabel(review.skippedLinks, review.skippedSeparate), items: new Set(review.reviewItems)});
        function add(key, label, i) {
            if (!scopes.has(key)) scopes.set(key, {label, items: new Set()});
            scopes.get(key).items.add(i);
        }
        let included = 0;
        const previous = candidate?.previousAnswers ?? previousAnswers;
        const {fragments} = candidate?.scans ?? scans;
        for (const i of matches ?? draft.keys()) {
            const note = draft[i];
            if (fragments[i]) add('scan-fragment', '原稿读数可能残缺', i);
            const prior = previous[i];
            if (prior?.inferred) add('inferred', '需核对旧版来源', i);
            if (prior?.blank_choices) add('blank-groups', '核对旧填空分组', i);
            if (!candidate && matchedEdits.has(i) && !prior?.inferred) add('verified', '上次编辑已匹配旧卡', i);
            else if (prior) {
                if (prior.answer_status === 'ambiguous') add('unmerged', '原稿未合并', i);
                if (prior.group) add('original-choices', '可对照的同题旧答', i);
                if (prior.cloze_conflict) add('cloze-conflict', '原稿填空换号', i);
                if (prior.unverified_cloze) add('cloze-uncertain', '原稿编号未核实', i);
                if (prior.verified_original === false) add('missing-original', '原稿未核实旧答', i);
                if (prior.unlocated_revision) add('missing-page', '原稿缺少旧题页码', i);
                if (prior.old_pdf_page) add('old-page', '原稿涉及旧 PDF 页', i);
                if (prior.review_revision) add('review-transcript', '原稿补录有疑点', i);
                if (prior.question_mark) add('question-mark', '补录问号不同', i);
                if (prior.transcript_check) add('transcript-check', '补录题首或读数不同', i);
                if (prior.source_conflict) add('source-conflict', '原稿需核对旧改动', i);
            }
            if (note.answer_link) add('answer-links', '手选旧卡', i);
            if (note.separate || note.answer_link || note.front !== initial[i].front || note.back !== initial[i].back) {
                add('edited', '已修改内容', i);
            }
            if (note.include) included++;
            else add('excluded', '已排除', i);
            const file = note.source_index;
            const names = multiple ? [(file + 1) + '. ' + (files[file]?.name ?? note.source)] : [];
            const path = names.concat(note.headings ?? []);
            for (let depth = 1; depth <= path.length; depth++) {
                const parts = path.slice(0, depth);
                const prefix = note.include ? 'included:' : 'excluded:';
                add(prefix + JSON.stringify(parts), (note.include ? '' : '已排除 · ') + parts.join(' · '), i);
            }
        }
        scope.add(new Option(matches ? '全部筛选结果' : '按材料、章节或编辑状态核对', ''));
        for (const [key, {label, items}] of scopes) {
            if (key.startsWith('included:') && items.size === included) continue;
            scope.add(new Option(label + '（' + items.size + ' 条）', key));
        }
        scope.hidden = scope.options.length < 2;
        if (preferred && scopes.has(preferred)) {
            scope.value = preferred;
            setGroup(scopes.get(preferred).items);
        } else if (restored) {
            scope.value = 'restored';
            setGroup(restored);
        }
        scope.onchange = () => {
            setGroup(scopes.get(scope.value)?.items ?? matches);
            display(order[0] ?? index);
        };
    }

    function rememberRestored(i) {
        const {front, back, include, answer_check: backupKey} = draft[i];
        // 保留核对线索。应用时只能核对匹配结果，不凭草稿指定旧标识。
        delete draft[i].answer_check;
        const original = originals()[i];
        if (include && (front !== original.front || back !== original.back)) restoredEdits.set(i, {front, back, backupKey});
        else restoredEdits.delete(i);
    }

    function showDraft(position, matches, {message = '', beforeExport = false, reviewItems = [],
                                           skippedSeparate = false, skippedLinks = false} = {}) {
        reviewSeparate = skippedSeparate;
        reviewLinks = skippedLinks;
        reviewExclusions.clear();
        pendingDecisions.clear();
        for (const i of reviewItems) reviewExclusions.add(i);
        restoredEdits.clear();
        if (candidate) draft.forEach((_, i) => rememberRestored(i));
        previousSelection.clear();
        draftCopies.clear();
        previewMatches = matches;
        prepareScopes();
        byId('editorTitle').textContent = beforeExport ? '导出前编辑' : candidate ? '核对新一批笔记' : '编辑笔记';
        status.textContent = message;
        const tools = byId('draftTools');
        tools.open = false;
        if (beforeExport) byId('editorBody').prepend(tools);
        else byId('editorBody').append(tools);
        byId('matchDraft').checked = false;
        display(position);
        dialog.showModal();
    }

    async function openAt(position, matches = null, trigger = open) {
        if (!source) return;
        cancelRead();
        // 笔记序号、修订依据和旧包必须来自同一版结果，避免用过期标识保存到新牌组。
        if (!readyToEdit()) return;
        const controller = new AbortController();
        pendingRead = controller;
        open.disabled = true;
        open.textContent = '正在读取笔记…';
        try {
            if (!notes || !previousAnswers || refreshBlankGroups) {
                trigger.after(stopReading);
                stopReading.hidden = false;
                stopReading.onclick = () => {
                    cancelRead();
                    trigger.focus({preventScroll: true});
                };
                const data = await send('/editor', forEditing(source), controller.signal);
                if (controller.signal.aborted || !readyToEdit()) return;
                previousAnswers = priorStatus(data);
                scans = scanReview(data);
                if (!notes || refreshBlankGroups) {
                    const fresh = initialNotes(data);
                    saved = !notes ? fresh : fresh.map((note, i) => {
                        const {front, back, include, blank_base, cloze_count, separate, original_check, answer_link} = saved[i];
                        // 混合批次换对照后重读填空编号，不要丢掉被排除问答的旧卡选择。
                        if (saved[i].draft_review !== undefined) note = {...note, draft_review: saved[i].draft_review};
                        if (saved[i].unbound_edit) note = {...note, unbound_edit: true};
                        if (note.type === 'qa' && (original_check || answer_link)) {
                            note = {...note, original_check, answer_link};
                        }
                        if (front === notes[i].front && back === notes[i].back) return {...note, include, separate};
                        const edit = {...note, front, back, include, separate};
                        if (blank_base && note.blank_fronts?.includes(blank_base)) {
                            Object.assign(edit, {blank_base, cloze_count});
                        }
                        return edit;
                    });
                    notes = fresh;
                    batchKey = data.batch_key;
                    refreshBlankGroups = false;
                }
            }
            draft = saved.map(note => ({...note}));
            showDraft(position, matches);
        } catch (err) {
            if (!controller.signal.aborted) showError(err.message);
        } finally {
            if (pendingRead === controller) cancelRead();
        }
    }
    // 比对已过期时不能打开旧题答。核对请求被拦截后，从结果区也可以直接重读当前对照。
    function setReviewAction(action) {
        open.onclick = action ?? (() => openAt(index));
        if (!pendingRead) open.textContent = action ? '按当前对照核对改答' : '查看答案与编辑笔记';
    }
    setReviewAction(null);

    function setIncluded(action) {
        const changed = new Map();
        draft.forEach((note, i) => {
            const before = note.include;
            if (action === 'all') note.include = true;
            else if (action === 'only') note.include = group.has(i);
            else if (group.has(i)) note.include = action === 'include';
            if (before !== note.include) changed.set(i, before);
        });
        if (changed.size) {
            previousSelection = changed;
            invalidateParts();
        }
        display(index);
    }
    // 只回退本次批量操作改动的勾选，保留题面、答案和后续逐条决定。
    undoSelection.onclick = () => {
        invalidateParts();
        for (const [i, before] of previousSelection) draft[i].include = before;
        previousSelection.clear();
        display(index);
        (group ? matchesOnly : include).focus({preventScroll: true});
    };
    byId('excludeMatches').onclick = () => setIncluded('exclude');
    byId('includeMatches').onclick = () => setIncluded('include');
    byId('keepMatches').onclick = () => setIncluded('only');
    byId('includeAll').onclick = () => setIncluded('all');

    function studyAt(filename, items, cursor, onReturn) {
        cancelRead();
        review.study(filename, items, cursor, onReturn);
    }

    function canCheckClozeBase(i) {
        const old = (candidate?.previousAnswers ?? previousAnswers)?.[i];
        return old?.cloze_conflict || old?.package;
    }

    function verifiedClozeBase(i) {
        const old = (candidate?.previousAnswers ?? previousAnswers)?.[i];
        if (old?.cloze_base && (candidate || !matchedEdits.has(i))) return old.cloze_base;
    }

    function movedAppliedCloze(i, applying = false) {
        const prior = baseline()[i], note = draft[i];
        if (note.type !== 'cloze' || !note.include) return false;
        const verified = prior.front === originals()[i].front && verifiedClozeBase(i);
        if (!verified && prior.front === note.front) return false;
        const groups = verifiedGroups(i);
        const selected = groups?.includes(note.blank_base) && note.blank_base !== prior.blank_base;
        if (groups && !note.blank_base && note.front === originals()[i].front) return false;
        const before = selected || (prior.front === originals()[i].front && note.blank_base)
            ? note.blank_base : verified || prior.front;
        if (!movedClozeAnswers(before, note.front)) return false;
        if (!verified && canCheckClozeBase(i) && prior.front === originals()[i].front) {
            // 原稿本身换错号时，由服务端核对完整旧题。未经核对不能把改动当作正确的试看基准。
            if (applying) return false;
            const explicit = (candidate?.previousAnswers ?? previousAnswers)?.[i]?.explicit_cloze;
            showEditError({noteIndex: i, field: 'front', message: explicit
                ? '原稿的填空答案换了编号。请保留旧稿的题干、空位、提示和已有补充说明，按原编号核对，应用后再试看。'
                : '填空答案换了编号。请先将题面和补充说明完整改回旧版，应用后再试看。'});
            return true;
        }
        showEditError({noteIndex: i, field: 'front', message: '第 ' + (i + 1)
            + ' 条笔记的填空答案换了编号，复习记录可能对应到其他答案。请连同原编号一起移动。'});
        return true;
    }

    // 有些控制字符会在写入 Anki 前被删除，损坏的“3␀7”可能被拼成“37”。
    const invalidCharacter = /[\x00-\x08\x0e-\x1b\x7f\ud800-\udfff]/u;
    function invalidField(note) {
        return ['front', 'back'].find(key => invalidCharacter.test(note[key]));
    }

    function damagedEdit(note, i) {
        const key = invalidField(note);
        if (!key) return false;
        const label = key === 'front' ? '题面' : note.type === 'cloze' ? '补充说明' : '答案';
        const hint = note.include ? '请对照原文修正后重试。' : '草稿也包含排除项，请暂时勾选修正后再排除。';
        showEditError({noteIndex: i, field: key, message: '第 ' + (i + 1) + ' 条的' + label + '含有无效字符。' + hint});
        if (note.include) {
            const field = key === 'front' ? front : back;
            const start = field.value.search(invalidCharacter);
            field.setSelectionRange(start, start + 1);
        } else include.focus();
        return true;
    }

    function canCorrect() {
        return !damagedEdit(draft[index], index);
    }

    function reviewFront() {
        if (!candidate && canCheckClozeBase(index) && matchedEdits.has(index)) {
            return matchedEdits.get(index).front;
        }
        // 纠正原稿换号并改答后，试看以本页已应用的题面为准。不能用载入的草稿或排除项证明旧卡身份。
        if (!candidate && previousAnswers?.[index]?.explicit_cloze && saved[index].include
                && !saved[index].separate && saved[index].front !== originals()[index].front) {
            return saved[index].front;
        }
        return verifiedClozeBase(index) ?? originalForReview().front;
    }

    tryNote.onclick = () => {
        clearError();
        if (!canCorrect() || movedAppliedCloze(index)) return;
        review.draft({
            type: originals()[index].type,
            original_front: reviewFront(),
            edit: {front: front.value, back: back.value},
            bidirectional: activeSource().get('bidirectional') === 'true'
        }, showEditError);
    };

    matchesOnly.onchange = () => display(matchesOnly.checked && !group.has(index) ? order[0] : index);
    byId('previousNote').onclick = () => display(previousIndex, true);
    byId('nextNote').onclick = () => display(nextIndex, true);
    indexField.onchange = () => {
        const next = indexField.valueAsNumber - 1;
        display(Number.isInteger(next) && next >= 0 && next < draft.length ? next : index);
    };
    function updateField(key, value) {
        clearError();
        invalidateParts();
        const original = originalForReview()[key];
        const wasChanged = draft[index][key] !== original;
        draft[index][key] = value;
        if (draft[index].pending_review) {
            draftTargets.delete(draft[index].pending_review);
            if (key === 'front' || promptChanged(draft[index], originals()[index])) {
                byId('oldAnswer').textContent = '';
                clozeDiff.reset(null);
                byId('oldAnswerSource').textContent = '题面已改，应用时将重新核对旧答。';
            }
            delete draft[index].pending_review;
            draft[index].draft_review = null;
            showDraftAnswerReview();
        }
        if (key === 'front') clozeDiff.refresh();
        refreshBlankChoice();
        // 只有进入或退出改动状态时才重画原文，保留长答案的阅读位置。
        if (wasChanged !== (value !== original)) refreshComparison();
    }
    front.oninput = () => updateField('front', front.value);
    back.oninput = () => updateField('back', back.value);
    separate.onchange = () => {
        clearError();
        invalidateParts();
        draft[index].separate = separate.checked;
        showDraftAnswerReview();
        refreshBlankChoice();
        applySpacing.disabled = !canApplySpacing();
    };
    include.onchange = () => {
        clearError();
        invalidateParts();
        clozeTools.cancel();
        previousSelection.delete(index);
        draft[index].include = include.checked;
        showDraftAnswerReview();
        refreshCount();
    };
    byId('resetNote').onclick = () => {
        invalidateParts();
        previousSelection.delete(index);
        restoredEdits.delete(index);
        const {original_check, draft_review} = draft[index];
        draft[index] = {...originals()[index]};
        if (original_check) draft[index].original_check = original_check;
        if (draft_review !== undefined) draft[index].draft_review = null;
        display(index);
    };

    // 草稿只在用户点击下载时生成，不把题库写入浏览器存储。
    const draftFormat = 'anki-card-generator/edits-v2';
    // 旧版本不理解另存决定，不能把这样的草稿当作普通修订。
    const separateFormat = 'anki-card-generator/edits-v3';
    // 旧版无法识别指定旧卡的决定，不能静默退回按题面猜测或作为新增。
    const linkFormat = 'anki-card-generator/edits-v4';
    // 暂未采用的决定只能提示核对。旧版不能在看不到提醒时直接应用这份草稿。
    const reviewFormat = 'anki-card-generator/edits-v5';
    // 旧版会忽略核对键，换了对照后可能把另一个词义当成唯一旧答。
    const checkedFormat = 'anki-card-generator/edits-v6';
    const draftFiles = createEditDraftFiles();
    const parts = byId('editParts');
    function invalidateParts() {
        if (!parts.childElementCount) return;
        parts.replaceChildren();
        status.textContent = '草稿已有改动，请重新下载整组。';
    }
    function draftData(items) {
        const initial = originals();
        const before = baseline();
        const entries = [];
        items.forEach((note, index) => {
            // 先应用完整旧答、再手动订正的路径也有明确对应关系。只保存核对键，不抄入旧稿答案。
            const exact = (!candidate && matchedEdits.get(index)) || restoredEdits.get(index);
            const link = originalAnswerLink(note, index, exact, true);
            // 还原到原题或重新勾选，也可能是在撤销本轮打开前已应用的修改。
            if (!link && sameNote(note, initial[index]) && sameNote(note, before[index])) return;
            const {front, back, include, blank_base} = note;
            const {headings, source_index, source_page, blank_fronts, original_check, ...original} = draftOriginal(initial[index]);
            const entry = {index, original, front, back, include, blank_base, answer_link: link};
            // 旧答本身正是要保存的修改。首份草稿无需指定旧卡，再改答案并下载时才转为待核对的选择。
            if (!link && include && !note.separate && exact && front === exact.front && back === exact.back
                && original.type === 'qa' && front === original.front && back !== original.back) {
                entry.answer_check = exact.draftKey ?? exact.backupKey;
            }
            if (!link && !entry.answer_check && !note.separate) entry.original_check = note.original_check;
            entries.push(entry);
        });
        const checked = entries.some(entry => entry.answer_check || entry.original_check);
        const linked = checked || entries.some(entry => entry.answer_link);
        if (linked) for (const entry of entries) {
            if (!entry.answer_check && !entry.original_check) entry.answer_link ??= null;
        }
        const guarded = entries.some(entry => items[entry.index].separate);
        if (guarded || linked) for (const entry of entries) entry.separate = !!items[entry.index].separate;
        const format = checked ? checkedFormat : linked ? linkFormat : guarded ? separateFormat : draftFormat;
        return {format, batch_key: activeBatchKey(), count: initial.length, entries};
    }
    function draftAnswerHint(file) {
        if (file.entries.some(entry => entry.answer_check || entry.original_check) && !file.entries.some(entry => entry.answer_link)) {
            return '含已核实的同题旧答，恢复时请选当时的旧包或累计对照。';
        }
        if (!file.entries.some(entry => entry.answer_link)) return '';
        return '恢复旧卡选择时，请同时添加对应旧包和补充原稿。可用只含该题完整旧问答的 TXT。';
    }
    function hasAppliedCopy(i) {
        return appliedCopies.has(i) && sameNote(saved[i], appliedCopies.get(i));
    }

    // 另存不改变上方整批下载。勾选题用完整的原序号集合核对，不能只看另存响应里的前五条。
    function trackDownloads(indices, clicked) {
        if (!edited) return;
        if (clicked) {
            for (const i of indices) {
                if (sameNote(saved[i], notes[i])) continue;
                downloadCoverage.set(i, {note: {...saved[i]}, clicked: true});
                unbackedEdits.delete(i);
            }
        } else {
            saved.forEach((note, i) => {
                if (indices.has(i) || sameNote(note, notes[i]) || hasAppliedCopy(i)
                    || downloadCoverage.get(i)?.clicked) return;
                downloadCoverage.set(i, {note: {...note}, clicked: false});
                unbackedEdits.add(i);
            });
        }
        updateBackupHint();
    }

    function updateBackupHint() {
        const count = unbackedEdits.size;
        byId('pendingApplied').textContent = count
            ? count + ' 条修改或排除项未写入本次下载，离开前请备份编辑草稿。' : '';
    }

    // 分份下载期间仍能改题，记录生成文件时的状态。只有完全相同的版本才可解除离开提醒。
    function draftSnapshots(file, items) {
        return new Map(file.entries.map(({index}) => [index, {...items[index]}]));
    }

    function rememberAppliedCopies(copies) {
        for (const [i, copy] of copies) {
            if (!sameNote(saved[i], copy)) continue;
            appliedCopies.set(i, copy);
            unbackedEdits.delete(i);
        }
        updateBackupHint();
    }

    byId('backupApplied').onclick = () => {
        if (!edited || !saved || candidate) return;
        const result = byId('backupAppliedStatus');
        const file = draftData(saved);
        const invalid = file.entries.find(invalidField);
        if (invalid) {
            result.textContent = '第 ' + (invalid.index + 1) + ' 条含有无效字符，请在编辑器中修正后再备份。';
            return;
        }
        const message = document.createElement('small');
        const copies = draftSnapshots(file, saved);
        draftFiles.download(file, result, () => {
            rememberAppliedCopies(copies);
            message.textContent = '请确认保留了 ' + file.entries.length + ' 条修改的草稿。' + draftAnswerHint(file);
            result.append(message);
        });
    };

    byId('exportDraft').onclick = async () => {
        clearError();
        status.textContent = '';
        parts.replaceChildren();
        if (draft.some(damagedEdit)) return;
        const file = draftData(draft);
        const review = draftReview();
        // 早期草稿缺少核对键。再次修改同题旧答并备份时留下提醒，不能让下一次恢复默认为新增。
        if (restoredEdits.size && hasPackage(activeSource())) {
            const prior = candidate?.previousAnswers ?? previousAnswers;
            const pending = new Set(review.reviewItems);
            for (const entry of file.entries) {
                const i = entry.index, base = restoredEdits.get(i);
                if (!base || !entry.include || entry.separate || entry.answer_link || entry.original.type !== 'qa'
                    || entry.back === base.back || entry.front !== base.front || base.front !== entry.original.front
                    || prior?.[i]?.answer_status !== 'ambiguous') continue;
                pending.add(i);
                review.skippedLinks = true;
            }
            review.reviewItems = [...pending];
        }
        const indices = review.reviewItems;
        if (!file.entries.length && !indices.length) {
            status.textContent = '暂时没有要保存的修改。';
            return;
        }
        if (indices.length) {
            dialog.inert = true;
            try {
                file.review = {format: file.format, indices, prompts: await reviewPrompts(indices),
                    separate: review.skippedSeparate, links: review.skippedLinks};
                file.format = reviewFormat;
            } catch {
                error.textContent = '待核对记录未能备份。请保留原草稿，核对后重新下载。';
                return;
            } finally {
                dialog.inert = false;
            }
        }
        const copies = draftSnapshots(file, draft);
        draftFiles.download(file, parts, () => {
            rememberManualCopy(file);
            for (const [i, copy] of copies) draftCopies.set(i, copy);
            if (!candidate) rememberAppliedCopies(copies);
            status.textContent = `草稿包含 ${file.entries.length} 条修改，尚未更新牌组下载。`;
            status.textContent += draftAnswerHint(file);
            if (indices.length) status.textContent += '另保留 ' + indices.length + ' 条待核对提醒，未自动套用旧决定。';
        });
    };

    // 不使用遮盖后的题面匹配。同题不同答案、不同填空编号应当是不同的笔记。
    function originalKey(note) {
        return JSON.stringify([note.type, note.front, note.back]);
    }

    // 只有本次从原句和旧卡共同核实的句号才可以还原为分句时的原题。不改用户编辑的字段。
    function draftOriginal(note) {
        if (!note?.restored_period) return note;
        const {restored_period, ...original} = note;
        return {...original, front: note.front.slice(0, -1)};
    }

    // 仅提示核对旧排除项。更换填空答案、提示或编号后，仍可能是同一道私有题。
    function exclusionPrompt({type, front}) {
        const cloze = type === 'cloze';
        const prompt = cloze ? front.replace(clozeMarkers(), '［…］') : front;
        return (cloze ? 'cloze:' : 'plain:') + prompt.normalize('NFC').trim();
    }

    // 同批可核对原序号。重排后只用遮挡过的题面摘要找出需要复核的题，绝不据此应用编辑或旧卡选择。
    async function reviewPrompts(indices) {
        if (!globalThis.crypto?.subtle) return null;
        const encoder = new TextEncoder(), initial = originals(), keys = [];
        for (let start = 0; start < indices.length; start += 64) {
            const batch = indices.slice(start, start + 64).map(i => {
                const prompt = exclusionPrompt(draftOriginal(initial[i]));
                return sha256Hex(encoder.encode(prompt));
            });
            keys.push(...await Promise.all(batch));
        }
        return keys;
    }

    async function restoreReview(file, match) {
        const invalid = '草稿中的待核对记录不完整，本次未恢复。';
        if (file?.format !== reviewFormat) {
            if (file?.review !== undefined) throw new Error(invalid);
            return null;
        }
        const review = file.review;
        if (![draftFormat, separateFormat, linkFormat, checkedFormat].includes(review?.format)
            || typeof review.separate !== 'boolean' || typeof review.links !== 'boolean'
            || !Array.isArray(review.indices) || !review.indices.length
            || new Set(review.indices).size !== review.indices.length
            || review.indices.some(i => !Number.isSafeInteger(i) || i < 0 || i >= file.count)
            || (review.prompts !== null && (!Array.isArray(review.prompts)
                || review.prompts.length !== review.indices.length
                || review.prompts.some(k => typeof k !== 'string' || !/^[0-9a-f]{64}$/.test(k))))) throw new Error(invalid);
        const same = file.batch_key === activeBatchKey() && file.count === originals().length;
        if (same) {
            const keys = review.prompts && await reviewPrompts(review.indices);
            if (keys && keys.some((key, i) => key !== review.prompts[i])) throw new Error(invalid);
            return review;
        }
        if (!match) return review; // 交给整批校验报告不匹配。
        const all = originals().map((_, i) => i);
        const keys = review.prompts && await reviewPrompts(all);
        if (!keys) return {...review, indices: all, unlocated: true};
        const wanted = new Set(review.prompts);
        return {...review, indices: all.filter(i => wanted.has(keys[i])), reordered: true};
    }

    function mergeDraft(file, initial, currentDraft, match, prior, review = null) {
        const invalid = '草稿格式无效，请选择通过「下载草稿」保存的 JSON 文件。';
        const format = review?.format ?? file?.format;
        const legacy = format === 'anki-card-generator/edits-v1';
        const checked = format === checkedFormat;
        const linked = checked || format === linkFormat;
        const guarded = linked || format === separateFormat;
        const current = (guarded || format === draftFormat) && typeof file.batch_key === 'string'
            && /^[a-f0-9]{64}$/.test(file.batch_key);
        if ((!legacy && !current) || !Number.isSafeInteger(file.count)
            || !Array.isArray(file.entries) || (!file.entries.length && !review) || file.entries.length > file.count) {
            throw new Error(invalid);
        }
        const mismatch = '草稿与当前笔记不匹配。请核对文件名、顺序、原题、题型和上限。';
        if (!match && legacy) throw new Error('旧版草稿无法核对整批材料，请勾选「换页或重排后按原题恢复」并逐条核对。');
        if (!match && (file.batch_key !== activeBatchKey() || file.count !== initial.length)) throw new Error(mismatch);
        const positions = new Map(), alternatives = new Map();
        if (match) {
            initial.forEach((note, i) => {
                const key = originalKey(draftOriginal(note));
                positions.set(key, positions.has(key) ? null : i);
                for (const front of note.blank_fronts ?? []) {
                    const prior = originalKey({...note, front});
                    alternatives.set(prior, alternatives.has(prior) ? null : i);
                }
            });
        }
        const seen = new Set();
        const restored = new Set();
        const skipped = [];
        const skippedExclusions = new Set();
        let skippedSeparate = !!review?.separate;
        let skippedLinks = !!review?.links;
        const next = currentDraft.slice();
        for (const entry of file.entries) {
            if (!entry || !Number.isSafeInteger(entry.index) || seen.has(entry.index)
                || entry.index < 0 || entry.index >= file.count
                || ['front', 'back', 'type', 'source'].some(key => typeof entry.original?.[key] !== 'string')
                || typeof entry.front !== 'string' || typeof entry.back !== 'string'
                || typeof entry.include !== 'boolean'
                || (guarded ? typeof entry.separate !== 'boolean' : entry.separate !== undefined)) throw new Error(invalid);
            if (entry.answer_check !== undefined || entry.original_check !== undefined) {
                const manual = entry.answer_check !== undefined;
                const check = manual ? entry.answer_check : entry.original_check;
                if (!checked || entry.separate || entry.answer_link !== undefined || entry.original.type !== 'qa'
                    || (manual && (!entry.include || entry.original_check !== undefined
                        || entry.front !== entry.original.front || entry.back === entry.original.back))
                    || typeof check !== 'string' || !/^[0-9a-f]{128}$/.test(check)) throw new Error(invalid);
            } else if (linked ? entry.answer_link !== null && (entry.separate || entry.original.type !== 'qa'
                || typeof entry.answer_link !== 'string' || !/^[0-9a-f]{128}$/.test(entry.answer_link))
                : entry.answer_link !== undefined) throw new Error(invalid);
            if (invalidField(entry) || invalidField(entry.original)) {
                throw new Error('草稿中的字符不完整，本次未恢复。请重新选择完好的 JSON 文件。');
            }
            seen.add(entry.index);
            const key = originalKey(entry.original);
            // 精确匹配优先。只用当前原题推导出的完整旧编号，绝不按遮挡后的题面猜测。
            let target = match ? positions.get(key) : entry.index;
            let base = entry.blank_base;
            if (match && !positions.has(key)) {
                target = alternatives.get(key);
                if (base === undefined) base = entry.original.front;
                else if (entry.original.type === 'cloze' && typeof base === 'string') {
                    // 若手选分组已是唯一匹配，须核实分组前的原题和选定后的整条题答。
                    const selected = positions.get(originalKey({...entry.original, front: base}));
                    if (selected != null && prior?.[selected]?.blank_origin === entry.original.front) {
                        target = selected;
                        base = undefined;
                    }
                }
            }
            const original = initial[target];
            const unknown = base !== undefined && !original?.blank_fronts?.includes(base);
            if (match) {
                const current = currentDraft[target];
                if (!original || unknown || !current.include || current.separate || current.answer_link
                    || originalKey(current) !== originalKey(original)) {
                    skipped.push(entry.index + 1);
                    if (decision(entry) && (!original || current.include)) {
                        if (entry.separate) skippedSeparate = true;
                        if (entry.answer_link || entry.answer_check || entry.original_check) skippedLinks = true;
                        skippedExclusions.add(exclusionPrompt(entry.original));
                        skippedExclusions.add(exclusionPrompt({type: entry.original.type, front: entry.front}));
                    }
                    continue;
                }
            } else if (unknown || originalKey(draftOriginal(original)) !== key || original.source !== entry.original.source) {
                throw new Error(mismatch);
            }
            if (restored.has(target)) throw new Error(invalid);
            restored.add(target);
            next[target] = {...original, front: entry.front, back: entry.back, include: entry.include};
            if (entry.separate) next[target].separate = true;
            if (entry.answer_link) next[target].answer_link = entry.answer_link;
            if (entry.answer_check) next[target].answer_check = entry.answer_check;
            if (entry.original_check) next[target].original_check = entry.original_check;
            // 旧版草稿和未选对照时的修改可能没有匹配证据。每次恢复重新核对，不从文件读取确认。
            if (original.type === 'cloze' || (original.type === 'qa' && !next[target].original_check)) {
                next[target].draft_review = null;
            }
            if (base) {
                next[target].blank_base = base;
                next[target].cloze_count = new Set(Array.from(base.matchAll(clozeMarkers()), m => m[1])).size;
            }
        }
        const items = new Set(review?.indices);
        if (skippedExclusions.size) {
            initial.forEach((note, i) => {
                if (next[i].include && (skippedExclusions.has(exclusionPrompt(note))
                        || skippedExclusions.has(exclusionPrompt(next[i])))) items.add(i);
            });
        }
        const reviewItems = [...items];
        if (!restored.size && !reviewItems.length) throw new Error('没有可恢复的原题。请核对题型、原答案和已有修改。');
        return {next, restored, skipped, reviewItems, skippedSeparate, skippedLinks};
    }

    function decisionLabel(links, separate) {
        if (links && separate) return '排除项、另存决定或旧卡选择';
        return links ? '排除项或旧卡选择' : separate ? '排除项或另存决定' : '排除项';
    }

    function decision(note) {
        return !note.include ? 'exclude' : note.separate ? 'separate'
            : note.answer_link ?? note.answer_check ?? note.original_check;
    }

    function draftReview(keepScope = false) {
        const items = new Set(reviewExclusions);
        let skippedSeparate = reviewSeparate, skippedLinks = reviewLinks;
        for (const [i, keys] of pendingDecisions) {
            for (const key of keys) {
                // 保持逐条核对的范围，保存时再以当前选择为准。
                if (!keepScope && decision(draft[i]) === key) continue;
                items.add(i);
                if (key === 'separate') skippedSeparate = true;
                else if (key !== 'exclude') skippedLinks = true;
            }
        }
        const reviewItems = [...items].filter(i => keepScope || draft[i].include);
        return {reviewItems, skippedSeparate, skippedLinks};
    }

    function restoreMessage({restored, skipped, reviewItems, next, skippedSeparate, skippedLinks}, selected = restored) {
        const detail = skipped.length ? `跳过 ${skipped.length} 条（原序号 ${skipped.slice(0, 5).join('、')}${skipped.length > 5 ? '…' : ''}）。` : '';
        const retained = restored.size - selected.size;
        const kept = retained ? `范围外或冲突的 ${retained} 条保持原样。` : '';
        const reason = decisionLabel(skippedLinks, skippedSeparate);
        const warning = reviewItems.length ? `有 ${reviewItems.length} 条与未恢复的${reason}同题面，请选择「需核对旧${reason}」。` : '';
        const count = [...selected].filter(i => next[i].separate).length;
        const keptOld = count ? `其中 ${count} 条选择保留旧卡，另存不同答案。请确认已添加上次导入的对照。` : '';
        const numbered = [...selected].filter(i => next[i].blank_base).length;
        const numbering = numbered ? `其中 ${numbered} 条沿用草稿中的旧填空编号，请逐张试看。` : '';
        const links = [...selected].filter(i => next[i].answer_link).length;
        const choices = links ? `其中 ${links} 条已指定旧卡，请逐条核对所选旧答和原页。` : '';
        return `已恢复 ${selected.size} 条修改。${detail}${kept}${warning}${keptOld}${numbering}${choices}核对后请点击「应用并更新下载」。`;
    }

    function sameNote(a, b) {
        return a.include === b.include && a.front === b.front && a.back === b.back && !!a.separate === !!b.separate
            && a.answer_link === b.answer_link
            && (!!a.separate || !!a.answer_link || a.original_check === b.original_check);
    }

    function hasPendingEdits() {
        if (!dialog.open || !draft) return unbackedEdits.size > 0;
        for (const i of unbackedEdits) {
            // 明确恢复了已勾选的草稿时，可替换单纯的排除决定。取消编辑后仍保留原提醒。
            // 上次应用过的手改内容始终单独保护，不能被新读入的版本遮住。
            if (!candidate && restoredEdits.has(i) && draft[i].include && !saved[i].include
                && sameNote({...saved[i], include: true}, notes[i])) continue;
            return true;
        }
        const before = baseline();
        return draft.some((note, i) => !sameNote(note, before[i])
            && (!draftCopies.has(i) || !sameNote(note, draftCopies.get(i))));
    }

    // 同批草稿可能比当前编辑旧。缩小范围或已有修改时，先说明整批恢复的影响。
    async function selectRestored({restored, next}) {
        const safe = new Set();
        const pending = new Map();
        let outside = 0, conflicts = 0;
        const initial = originals();
        for (const i of restored) {
            const out = group && !group.has(i);
            const current = draft[i];
            // 手动还原到原题也可能是对上次应用结果的未保存修改。
            const changed = !sameNote(current, initial[i]) || !sameNote(current, baseline()[i]);
            const conflict = changed && !sameNote(current, next[i]);
            const key = decision(next[i]);
            if (out) outside++;
            if (conflict) conflicts++;
            if (!out && !conflict) safe.add(i);
            else if (current.include && key && key !== decision(current)) pending.set(i, key);
        }
        if (!outside && !conflicts) return restored;
        const review = byId('restoreReview');
        const impact = ['草稿可恢复 ' + restored.size + ' 条。'];
        if (outside) impact.push('其中 ' + outside + ' 条在当前筛选范围外。');
        if (conflicts) impact.push('全部恢复会覆盖 ' + conflicts + ' 条已有修改或排除决定。');
        if (safe.size && pending.size) {
            const keys = [...pending.values()];
            const excluded = keys.filter(key => key === 'exclude').length;
            const separate = keys.filter(key => key === 'separate').length;
            const links = keys.length - excluded - separate;
            const skipped = [excluded && excluded + ' 条排除决定', separate && separate + ' 条另存决定',
                links && links + ' 条旧卡选择'].filter(Boolean);
            impact.push('只恢复范围内无冲突的笔记会跳过' + skipped.join('、') + '，这些题仍勾选，导出前请核对。');
        }
        byId('restoreImpact').textContent = impact.join('');
        byId('restoreSafe').hidden = !safe.size;
        byId('restoreSafe').textContent = '只恢复范围内无冲突的 ' + safe.size + ' 条';
        byId('restoreAll').textContent = '恢复全部 ' + restored.size + ' 条';
        review.returnValue = '';
        const closed = new Promise(resolve => review.addEventListener('close', resolve, {once: true}));
        review.showModal();
        await closed;
        if (review.returnValue === 'safe') {
            for (const [i, key] of pending) {
                if (!pendingDecisions.has(i)) pendingDecisions.set(i, new Set());
                pendingDecisions.get(i).add(key);
            }
            return safe;
        }
        if (review.returnValue === 'all') return restored;
        return null;
    }

    function blankRows(rows) {
        const numbers = rows.slice(0, 6).map(i => i + 1).join('、');
        return '第 ' + numbers + (rows.length > 6 ? ' 等 ' + rows.length : '') + ' 条';
    }

    function editBatch(body, data, match, failedBlanks) {
        const initial = initialNotes(data);
        const file = match ? draftData(saved) : null;
        const failed = new Set(failedBlanks);
        const mismatch = '无法完整核对其余编辑。请先备份上次的草稿并检查材料、题型和旧版对照。';
        if (failed.size) {
            // 换对照可能改变编号。只暂时排除用户确认的同批原题，保留答案与提示逐字核实。
            if (!matchesBatch(body) || initial.length !== saved.length) throw new Error(mismatch);
            const withoutNumbers = note => note.front.replace(clozeMarkers(), '{{c::$2}}');
            for (const i of failed) {
                const original = notes[i];
                if (!saved[i]?.blank_base || initial[i]?.type !== 'cloze' || original.type !== 'cloze'
                    || original.source !== initial[i].source || original.back !== initial[i].back
                    || withoutNumbers(original) !== withoutNumbers(initial[i])) throw new Error(mismatch);
            }
            file.entries = file.entries.filter(e => !failed.has(e.index));
            // 原材料未变，新对照可能已把另一条手选分组确认为原题。只接受整条旧题与所选分组完全相同的情况。
            const matches = new Set(data.original_matches);
            for (const entry of file.entries) {
                const i = entry.index;
                if (entry.blank_base && matches.has(i) && initial[i].front === entry.blank_base
                    && notes[i].blank_fronts?.includes(entry.blank_base) && entry.original.back === initial[i].back
                    && entry.original.source === initial[i].source && initial[i].type === 'cloze') {
                    entry.original = initial[i];
                    delete entry.blank_base;
                }
            }
        }
        const prior = priorStatus(data);
        const merged = file && (!failed.size || file.entries.length)
            ? mergeDraft(file, initial, initial, true, prior) : null;
        const initialDraft = merged?.next ?? initial.slice();
        if (failed.size) {
            if (merged?.skipped.length) throw new Error(mismatch);
            for (const i of failed) {
                if (merged?.restored.has(i)) throw new Error(mismatch);
                initialDraft[i] = {...initial[i], include: false};
            }
        }
        candidate = {source: body, notes: initial, initialDraft, batchKey: data.batch_key,
                     scans: scanReview(data),
                     previousIndex: index, previousAnswers: prior};
        // 未匹配到旧修改的条目也要与原题分开，避免继续编辑时直接改写比较基准。
        draft = candidate.initialDraft.map(note => ({...note}));
        if (failed.size) {
            showDraft(failedBlanks[0], null, {
                message: '其余编辑和排除项已带入。应用将替换暂时排除题的原有修改，取消可返回备份上次草稿。'
            });
            error.textContent = '旧编号未能核实，已按新对照显示原题并暂时排除' + blankRows(failedBlanks) + '。';
        } else if (merged) {
            const first = merged.restored.values().next().value ?? merged.reviewItems[0];
            showDraft(first, null, {message: restoreMessage(merged), reviewItems: merged.reviewItems,
                                    skippedSeparate: merged.skippedSeparate, skippedLinks: merged.skippedLinks});
        } else if (data.cloze_conflict) {
            showDraft(data.cloze_conflict.index, null, {beforeExport: true});
            error.textContent = data.cloze_conflict.message;
        } else showDraft(0, null, {message: '确认前不会生成文件。', beforeExport: true});
    }

    const draftFile = byId('draftFile');
    byId('importDraft').onclick = () => draftFile.click();
    draftFile.onchange = async () => {
        const files = [...draftFile.files];
        draftFile.value = '';
        if (!files.length) return;
        clearError();
        status.textContent = '';
        dialog.inert = true;
        try {
            const file = await draftFiles.read(files);
            const match = byId('matchDraft').checked;
            const review = await restoreReview(file, match);
            const merged = mergeDraft(file, originals(), draft, match,
                                      candidate?.previousAnswers ?? previousAnswers, review);
            const selected = await selectRestored(merged);
            if (!selected) return;
            parts.replaceChildren();
            previousSelection.clear();
            for (const i of selected) {
                draft[i] = merged.next[i];
                const pending = pendingDecisions.get(i);
                if (pending?.delete(decision(draft[i])) && !pending.size) pendingDecisions.delete(i);
                rememberRestored(i);
                draftCopies.set(i, {...draft[i]});
            }
            for (const i of merged.reviewItems) reviewExclusions.add(i);
            if (merged.skippedSeparate && merged.reviewItems.length) reviewSeparate = true;
            if (merged.skippedLinks && merged.reviewItems.length) reviewLinks = true;
            prepareScopes(selected.size ? selected : null);
            display(selected.size ? order[0] : merged.reviewItems[0]);
            status.textContent = restoreMessage({...merged, ...draftReview()}, selected);
            if (review?.unlocated) status.textContent = '缺少题面摘要，重排后请核对整批笔记。' +
                restoreMessage({...merged, reviewItems: []}, selected);
            if (review?.reordered) status.textContent += '原草稿有 ' + file.review.indices.length +
                ' 条待核对提醒，重排后按题面定位到 ' + review.indices.length + ' 条。改过题面的请回看原草稿。';
        } catch (err) {
            error.textContent = err instanceof SyntaxError ? '无法解析草稿，请检查 JSON 文件。' : err.message;
        } finally {
            dialog.inert = false;
        }
    };
    function cancelEdit() {
        if (dialog.inert) return;
        dialog.close();
        if (candidate) index = candidate.previousIndex;
        candidate = draft = null;
    }
    byId('cancelEdit').onclick = cancelEdit;
    const discard = byId('discardReview');
    byId('discardEdits').onclick = () => {
        discard.close();
        cancelEdit();
    };
    dialog.oncancel = event => {
        event.preventDefault();
        if (dialog.inert) return;
        if (checking) return clozeTools.cancel();
        const before = baseline();
        const count = draft.reduce((total, note, i) => total + Number(!sameNote(note, before[i])), 0);
        if (!count) return cancelEdit();
        byId('discardImpact').textContent = '有 ' + count + ' 条笔记的修改尚未应用。放弃后，原下载保持不变。';
        discard.showModal();
    };
    dialog.onclose = () => {
        if (dialog.open) return;
        parts.replaceChildren();
        reviewExclusions.clear();
        pendingDecisions.clear();
        restoredEdits.clear();
        draftCopies.clear();
        clozeTools.cancel();
        previousSelection.clear();
        scope.replaceChildren();
        scope.onchange = null;
        noteImage.reset();
        front.value = back.value = '';
        byId('noteInfo').textContent = '';
        comparison.open = false;
        originalSides.replaceChildren();
        byId('oldAnswerBlock').hidden = true;
        showBlankComparison();
        byId('oldAnswer').replaceChildren();
        clozeDiff.reset();
        byId('oldAnswerSource').replaceChildren();
        showSpacingReview();
        byId('linkedAnswer').replaceChildren();
        resetAnswerComparison();
        answerLink.replaceChildren();
    };
    const saving = byId('savingNotes');
    async function confirmExclusions(count, {skippedSeparate, skippedLinks}) {
        const review = byId('exclusionReview');
        byId('exclusionTitle').textContent = '核对未恢复的' + decisionLabel(skippedLinks, skippedSeparate);
        byId('exclusionImpact').textContent = '仍勾选 ' + count +
            ' 条相关笔记，题目和答案可能写入下载。' + (skippedLinks ? '未匹配的旧卡选择不会套用。' : '') +
            (skippedSeparate || skippedLinks ? '请确认是否会新增笔记或覆盖旧答案。' : '');
        review.returnValue = '';
        const closed = new Promise(resolve => review.addEventListener('close', resolve, {once: true}));
        review.showModal();
        await closed;
        if (review.returnValue === 'include') return true;
        if (review.returnValue === 'review') {
            scope.value = 'review-exclusions';
            scope.onchange();
            scope.focus();
        }
        return false;
    }
    save.onclick = async () => {
        if (draft.some((note, i) => note.include && damagedEdit(note, i))) return;
        if (draft.some((_, i) => movedAppliedCloze(i, true))) return;
        const review = draftReview();
        const included = review.reviewItems.length;
        if (included && !(await confirmExclusions(included, review))) return;
        const body = copySource(activeSource());
        appendEdits(body, draft);
        // 刚恢复就继续改题时，旧稿仅用于向已导入的包核对。排除项和未改动项无需附带。
        if (restoredEdits.size && hasPackage(body)) {
            appendBases(body, 'restored_edits', restoredEdits, draft);
        }
        clearError();
        const controller = new AbortController();
        byId('stopSaving').onclick = () => controller.abort();
        saving.oncancel = event => { event.preventDefault(); controller.abort(); };
        byId('savingTitle').textContent = '正在更新下载…';
        saving.showModal();
        let data;
        try {
            data = await send('/upload', body, controller.signal, message => {
                byId('savingTitle').textContent = message;
            });
        } catch (err) {
            if (!controller.signal.aborted && err.field === 'draft_answer' && err.locations?.draft_reviews) {
                await inspectDraftTargets(err, body, controller.signal);
            }
            if (!controller.signal.aborted) showEditError(err);
            return;
        } finally {
            saving.close();
            byId('stopSaving').onclick = saving.oncancel = null;
        }
        if (controller.signal.aborted) return;
        const replacing = !!candidate;
        // 应用其他题后会清空本次恢复的完整题答。排除项重新勾选时仍需核对原先那张旧卡。
        for (const [i, note] of draft.entries()) {
            if (note.include || note.answer_link) continue;
            const exact = (!candidate && matchedEdits.get(i)) || restoredEdits.get(i);
            if (exact?.draftKey || exact?.backupKey) note.answer_link = originalAnswerLink(note, i, exact, true);
        }
        if (candidate) {
            appliedCopies.clear();
            downloadCoverage.clear();
            matchedEdits.clear();
            sessionVersions.clear();
            source = candidate.source;
            notes = candidate.notes;
            batchKey = candidate.batchKey;
            previousAnswers = candidate.previousAnswers;
            scans = candidate.scans;
            refreshBlankGroups = false;
            candidate = null;
        }
        for (const i of data.stats.restored_matches || []) matchedEdits.set(i, restoredEdits.get(i));
        for (const i of data.stats.limited_bases || []) {
            if (!matchedEdits.has(i) && restoredEdits.has(i)) matchedEdits.set(i, restoredEdits.get(i));
        }
        modified = data.modified ?? modified;
        for (const note of draft) delete note.pending_review;
        draftTargets.clear();
        saved = draft;
        rememberAppliedCopies(draftCopies);
        dialog.close();
        showResult(data, true, replacing);
        byId(data.no_changes ? 'previousSummary' : 'downloadButtons').scrollIntoView({block: 'center'});
    };
    return {reset, cancelRead, setReviewAction, openAt, studyAt, exportSelection, prepare, accept, editBatch, blankRows, forEditing,
        matchesSelection, matchesOptions, matchesMaterials, materials, hasEdits, hasAnswerLinks, hasPendingEdits, rememberMatches, trackDownloads};
}
