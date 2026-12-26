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
    let source, modified, notes, saved, draft, index;

    function reset() {
        source = modified = null;
        notes = saved = draft = null;
        front.value = back.value = '';
        index = 0;
        dialog.close();
    }

    function matchesSelection(types, limit) {
        return source && source.get('card_types') === types && source.get('card_limit') === limit;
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
        // 换文件或改原文时页面会 reset。题型和上限决定笔记顺序，必须与原来的相同。
        if (!saved || !matchesSelection(body.get('card_types'), body.get('card_limit'))) return false;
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
        return saved && Object.keys(changes(saved)).length > 0;
    }

    async function send(path, body) {
        const response = await fetch(path, { method: 'POST', body });
        const data = await response.json().catch(() => null);
        if (!response.ok || !data?.success) throw new Error(data?.error || '处理失败，请重试。');
        return data;
    }

    function refreshCount() {
        const count = draft.filter(note => note.include).length;
        byId('editorCount').textContent = `本次导出 ${count} 条笔记，排除 ${draft.length - count} 条。`;
        front.disabled = back.disabled = !include.checked;
        save.disabled = !count;
    }

    function display(position) {
        index = position;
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
            error.textContent = '';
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

    byId('previousNote').onclick = () => display(index - 1);
    byId('nextNote').onclick = () => display(index + 1);
    indexField.onchange = () => {
        const next = indexField.valueAsNumber - 1;
        display(Number.isInteger(next) && next >= 0 && next < draft.length ? next : index);
    };
    front.oninput = () => { draft[index].front = front.value; };
    back.oninput = () => { draft[index].back = back.value; };
    include.onchange = () => {
        draft[index].include = include.checked;
        refreshCount();
    };
    byId('resetNote').onclick = () => {
        draft[index] = {...notes[index]};
        display(index);
    };
    byId('cancelEdit').onclick = () => dialog.close();
    dialog.oncancel = event => { if (dialog.inert) event.preventDefault(); };
    save.onclick = async () => {
        const body = new FormData();
        for (const [key, value] of source) body.append(key, value);
        appendEdits(body, draft);
        error.textContent = '';
        save.textContent = '正在更新…';
        dialog.inert = true;
        try {
            const data = await send('/upload', body);
            modified = data.modified ?? modified;
            saved = draft;
            dialog.close();
            showResult(data, true);
            byId('downloadButtons').scrollIntoView({block: 'center'});
        } catch (err) {
            error.textContent = err.message;
        } finally {
            dialog.inert = false;
            save.textContent = '应用并更新下载';
        }
    };
    return {reset, openAt, prepare, accept, matchesSelection, hasEdits};
}
