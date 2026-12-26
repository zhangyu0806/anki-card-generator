// 编辑始终使用生成当前结果时选定的文件和参数，草稿仅保留在此页面。
function createNoteEditor(showResult) {
    const byId = id => document.getElementById(id);
    const dialog = byId('editor');
    const open = byId('openEditor');
    const front = byId('noteFront');
    const back = byId('noteBack');
    const include = byId('includeNote');
    const indexField = byId('noteIndex');
    const save = byId('saveNotes');
    const error = byId('editorError');
    const status = byId('draftStatus');
    const review = byId('review');
    const tryNote = byId('tryNote');
    let reviewPosition = 0;
    let source, modified, notes, saved, draft, index;
    let edited = false;

    function reset() {
        source = modified = null;
        notes = saved = draft = null;
        edited = false;
        front.value = back.value = '';
        index = 0;
        dialog.close();
    }

    function matchesSelection(types, limit) {
        return source && source.get('card_types') === types && source.get('card_limit') === limit;
    }

    function matchesOptions(options, previous) {
        if (!source || !Object.entries(options).every(([key, value]) => source.get(key) === value)) return false;
        const reference = source.getAll('previous_pdf');
        return reference.length === previous.length && reference.every((file, i) => file === previous[i]);
    }

    function materials() {
        return {files: source.getAll('file'), text: source.get('text') || ''};
    }

    function matchesMaterials(files, text) {
        if (!source) return false;
        const previous = materials();
        // 只信任原文件对象及其顺序，文件名相同也可能是另一份 PDF。
        return previous.text === text && previous.files.length === files.length
            && previous.files.every((file, i) => file === files[i]);
    }

    function changes(items) {
        const edits = {};
        items.forEach(({front, back, include}, i) => {
            if (!include) edits[i] = null;
            else if (front !== notes[i].front || back !== notes[i].back) edits[i] = {front, back};
        });
        return edits;
    }

    function appendEdits(body, items) {
        body.set('edits', JSON.stringify(changes(items)));
        if (modified) body.set('previous_mod', modified);
    }

    function prepare(body) {
        if (!saved || !matchesMaterials(body.getAll('file'), body.get('text') || '')
            || !matchesSelection(body.get('card_types'), body.get('card_limit'))) return false;
        appendEdits(body, saved);
        return true;
    }

    function accept(body, timestamp, reuse) {
        if (!reuse) reset();
        body.delete('edits');
        body.delete('previous_mod');
        source = body;
        modified = timestamp ?? modified;
    }

    function hasEdits() {
        return edited;
    }

    async function send(path, body) {
        const options = body instanceof FormData ? {body} : {
            headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)
        };
        const response = await fetch(path, { method: 'POST', ...options });
        const data = await response.json().catch(() => null);
        if (!response.ok || !data?.success) {
            const failure = new Error(data?.error || '处理失败，请重试。');
            failure.noteIndex = data?.note_index;
            failure.field = data?.field;
            throw failure;
        }
        return data;
    }

    function clearError() {
        error.textContent = '';
        front.removeAttribute('aria-invalid');
        back.removeAttribute('aria-invalid');
    }

    function showEditError(err) {
        if (Number.isInteger(err.noteIndex) && draft[err.noteIndex]) display(err.noteIndex);
        error.textContent = err.message;
        const field = err.field === 'front' ? front : err.field === 'back' ? back : null;
        if (field) {
            field.setAttribute('aria-invalid', 'true');
            // 在请求结束、对话框解除 inert 后把光标放回出错的输入框。
            queueMicrotask(() => field.focus());
        }
    }

    function refreshCount() {
        const count = draft.filter(note => note.include).length;
        byId('editorCount').textContent = `本次导出 ${count} 条笔记，排除 ${draft.length - count} 条。`;
        front.disabled = back.disabled = !include.checked;
        tryNote.disabled = !include.checked;
        tryNote.hidden = !['apkg', 'all'].includes(source.get('format'));
        save.disabled = !count;
    }

    function display(position) {
        clearError();
        index = position;
        byId('editorBody').scrollTop = 0;
        const note = draft[index];
        indexField.max = draft.length;
        indexField.value = index + 1;
        byId('noteTotal').textContent = draft.length;
        byId('previousNote').disabled = index === 0;
        byId('nextNote').disabled = index === draft.length - 1;
        const type = {qa: '问答', concept: '概念', cloze: '填空'}[note.type];
        byId('noteInfo').textContent = type + ' · ' + note.source;
        byId('clozeHint').hidden = note.type !== 'cloze';
        byId('noteBackLabel').textContent = note.type === 'cloze' ? '补充说明（选填）' : '答案';
        front.value = note.front;
        back.value = note.back;
        include.checked = note.include;
        refreshCount();
    }

    async function openAt(position) {
        if (open.disabled) return;
        const current = source;
        open.disabled = true;
        open.textContent = '正在读取笔记…';
        try {
            if (!notes) {
                const data = await send('/editor', current);
                if (source !== current) return;
                notes = data.notes.map(note => ({...note, include: true}));
                saved = notes;
            }
            draft = saved.map(note => ({...note}));
            status.textContent = '';
            byId('draftTools').open = false;
            display(position);
            dialog.showModal();
        } catch (err) {
            if (current === source) showError(err.message);
        } finally {
            open.disabled = false;
            open.textContent = '查看答案与编辑笔记';
        }
    }
    open.onclick = () => openAt(index);

    async function showReview(position, reveal = false) {
        const active = review.open ? review : dialog;
        active.inert = true;
        clearError();
        try {
            const side = await send('/review', {
                type: notes[index].type,
                original_front: notes[index].front,
                edit: {front: front.value, back: back.value},
                bidirectional: source.get('bidirectional') === 'true',
                position, reveal
            });
            reviewPosition = position;
            byId('reviewTitle').textContent = `${side.label} · ${position + 1} / ${side.count}`;
            byId('reviewQuestion').textContent = side.question;
            byId('reviewAnswer').textContent = side.answer ?? '';
            byId('reviewAnswer').hidden = !reveal;
            byId('showAnswer').textContent = reveal ? '隐藏答案' : '显示答案';
            byId('prevReview').disabled = position === 0;
            byId('nextReview').disabled = position + 1 === side.count;
            if (!review.open) review.showModal();
            byId('reviewText').scrollTop = reveal ? byId('reviewText').scrollHeight : 0;
        } catch (err) {
            review.close();
            showEditError(err);
        } finally {
            active.inert = false;
        }
    }
    tryNote.onclick = () => showReview(0);
    byId('showAnswer').onclick = () => showReview(reviewPosition, byId('reviewAnswer').hidden);
    byId('prevReview').onclick = () => showReview(reviewPosition - 1);
    byId('nextReview').onclick = () => showReview(reviewPosition + 1);
    byId('closeReview').onclick = () => review.close();
    review.oncancel = event => { if (review.inert) event.preventDefault(); };
    review.onclose = () => {
        byId('reviewAnswer').textContent = '';
        byId('reviewQuestion').textContent = '';
    };

    byId('previousNote').onclick = () => display(index - 1);
    byId('nextNote').onclick = () => display(index + 1);
    indexField.onchange = () => {
        const next = indexField.valueAsNumber - 1;
        display(Number.isInteger(next) && next >= 0 && next < draft.length ? next : index);
    };
    front.oninput = () => { clearError(); draft[index].front = front.value; };
    back.oninput = () => { clearError(); draft[index].back = back.value; };
    include.onchange = () => {
        clearError();
        draft[index].include = include.checked;
        refreshCount();
    };
    byId('resetNote').onclick = () => {
        draft[index] = {...notes[index]};
        display(index);
    };

    // 草稿只在用户点击下载时生成，不把题库写入浏览器存储。
    const draftFormat = 'anki-card-generator/edits-v1';
    const maxDraftBytes = 8 * 1024 * 1024;
    byId('exportDraft').onclick = () => {
        clearError();
        status.textContent = '';
        const entries = Object.keys(changes(draft)).map(key => {
            const {front, back, include} = draft[key];
            return {index: Number(key), original: notes[key], front, back, include};
        });
        if (!entries.length) {
            status.textContent = '暂时没有要保存的修改。';
            return;
        }
        const content = JSON.stringify({format: draftFormat, count: notes.length, entries});
        const blob = new Blob([content], {type: 'application/json'});
        if (blob.size > maxDraftBytes) {
            error.textContent = '草稿超过 8 MB，请减少单批笔记数量。';
            return;
        }
        const link = document.createElement('a');
        link.href = URL.createObjectURL(blob);
        link.download = 'anki-edits-' + Date.now() + '.json';
        link.click();
        setTimeout(() => URL.revokeObjectURL(link.href), 1000);
        status.textContent = `草稿包含 ${entries.length} 条修改，尚未更新牌组下载。`;
    };

    function restoreDraft(file) {
        const invalid = '草稿格式无效，请选择通过「下载草稿」保存的 JSON 文件。';
        if (file?.format !== draftFormat || !Array.isArray(file.entries) || !file.entries.length) {
            throw new Error(invalid);
        }
        const mismatch = '草稿与当前笔记不匹配。请核对材料顺序、题型和上限。';
        if (file.count !== notes.length) throw new Error(mismatch);
        const seen = new Set();
        const next = draft.slice();
        for (const entry of file.entries) {
            if (!entry || !Number.isInteger(entry.index) || seen.has(entry.index)
                || typeof entry.front !== 'string' || typeof entry.back !== 'string'
                || typeof entry.include !== 'boolean') throw new Error(invalid);
            const original = notes[entry.index];
            if (!original || ['front', 'back', 'type', 'source'].some(key => original[key] !== entry.original?.[key])) {
                throw new Error(mismatch);
            }
            seen.add(entry.index);
            next[entry.index] = {...original, front: entry.front, back: entry.back, include: entry.include};
        }
        // 全部校对成功后才更新编辑器。取消对话框会放弃本次恢复。
        draft = next;
        display(file.entries[0].index);
        status.textContent = `已恢复 ${seen.size} 条修改。核对后请点击「应用并更新下载」。`;
    }

    const draftFile = byId('draftFile');
    byId('importDraft').onclick = () => draftFile.click();
    draftFile.onchange = async () => {
        const [file] = draftFile.files;
        draftFile.value = '';
        if (!file) return;
        clearError();
        status.textContent = '';
        dialog.inert = true;
        try {
            if (file.size > maxDraftBytes) throw new Error('请选择小于 8 MB 的草稿。');
            restoreDraft(JSON.parse(await file.text()));
        } catch (err) {
            error.textContent = err instanceof SyntaxError ? '无法解析草稿，请检查 JSON 文件。' : err.message;
        } finally {
            dialog.inert = false;
        }
    };
    byId('cancelEdit').onclick = () => dialog.close();
    dialog.oncancel = event => { if (dialog.inert) event.preventDefault(); };
    save.onclick = async () => {
        const body = new FormData();
        for (const [key, value] of source) body.append(key, value);
        appendEdits(body, draft);
        clearError();
        save.textContent = '正在更新…';
        dialog.inert = true;
        try {
            const data = await send('/upload', body);
            modified = data.modified ?? modified;
            saved = draft;
            edited = Object.keys(changes(saved)).length > 0;
            dialog.close();
            showResult(data, true);
            byId('downloadButtons').scrollIntoView({block: 'center'});
        } catch (err) {
            showEditError(err);
        } finally {
            dialog.inert = false;
            save.textContent = '应用并更新下载';
        }
    };
    return {reset, openAt, prepare, accept, matchesSelection, matchesOptions, matchesMaterials, materials, hasEdits};
}
