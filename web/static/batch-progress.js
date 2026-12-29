// 每次请求只持有自己的临时编号。短任务不轮询，状态请求失败不影响制卡或下载。
function batchStatus({stage, previous, file, files, page, through, item, items}) {
    const source = (previous ? '旧版' : '') + '材料 ' + file + '/' + files;
    switch (stage) {
        case 'page': return source + ' · 正在读取 PDF 第 ' + page + ' 页，本次读至第 ' + through + ' 页';
        case 'reading': return '正在读取' + source + '…';
        case 'table': return source + ' · 正在按记录分批，读至第 ' + item + ' 行';
        case 'normalize': return source + ' · 正在整理 PDF 第 ' + page + ' 页的文字';
        case 'sections': return source + ' · 正在核对 PDF 第 ' + page + ' 页的章节';
        case 'extract': return source + ' · 正在提取 PDF 第 ' + page + ' 页的题目';
        case 'supplement': return source + ' · 正在复查 PDF 第 ' + page + ' 页的段落';
        case 'cards': return source + ' · 正在按题型筛选 ' + item + '/' + items;
        case 'types': return source + ' · 正在检查其他题型 ' + item + '/' + items;
        case 'compare': return '正在匹配旧版笔记…';
        case 'match': return '正在匹配旧版笔记 ' + item + '/' + items;
        case 'verify': return '正在复核编辑后的题目 ' + item + '/' + items;
        case 'prepare': return '正在核对编辑和导出数量…';
        case 'export': return '正在生成下载文件…';
        case 'publishing': return '正在保存下载文件…';
    }
}

async function checkBatchSize(body) {
    const limit = Number(document.body.dataset.uploadLimit);
    if (!limit) return;
    let files = 0, chars = 0, headers = 256;
    for (const [key, field] of body) {
        headers += 512 + key.length * 6;
        if (typeof field === 'string') chars += field.length;
        else {
            files += field.size;
            headers += field.name.length * 6 + field.type.length;
        }
    }
    if (files + chars * 3 + headers <= limit) return;

    // 接近上限时由浏览器按实际 multipart 规则计算中文、换行和表单头。无需读取或复制 PDF。
    if (files + chars < limit) {
        const fields = new FormData();
        for (const [key, field] of body) {
            if (typeof field === 'string') fields.append(key, field);
            else fields.append(key, new Blob([], {type: field.type}), field.name);
        }
        if (files + (await new Response(fields).blob()).size <= limit) return;
    }
    const size = limit % 1048576 ? Math.ceil(limit / 1024) + ' KB' : limit / 1048576 + ' MB';
    const sources = [...body.getAll('file'), ...body.getAll('previous_pdf')];
    const pdf = sources.some(f => /\.pdf$/i.test(f.name)) ? '选页仍需上传完整 PDF。' : '';
    const hint = sources.some(f => /\.apkg$/i.test(f.name)) ? '请减少材料，或改用对应的累计对照。' : '请减少材料或分批处理。';
    const error = new Error('材料、补录和编辑等合计超过 ' + size + '，本次未发送。' + pdf + hint);
    error.batchSize = true;
    const previous = body.getAll('previous_pdf');
    const ref = previous[0];
    if (previous.length === 1 && /\.ankiref$/i.test(ref.name) && ref.size >= 65536
        && ref.size < limit && files + chars - ref.size < limit) {
        // 只看文件开头，不重发材料。已压缩的对照不能再靠同一步缩小。
        try { error.compactReference = (await ref.slice(0, 1).text()) === '{'; } catch { /* 文件可能已移走。 */ }
    }
    throw error;
}

async function sha256Hex(bytes) {
    const hash = await crypto.subtle.digest('SHA-256', bytes);
    return Array.from(new Uint8Array(hash), n => n.toString(16).padStart(2, '0')).join('');
}

async function matchesDownloadedFile(blob, expected) {
    if (!blob.size || !expected || !globalThis.crypto?.subtle) return false;
    try {
        return await sha256Hex(await blob.arrayBuffer()) === expected;
    } catch {
        return false;
    }
}

// 先确认本机返回的批次可用，再替换旧下载或已打开的编辑草稿。
function completeBatch(path, data, body) {
    if (path === '/editor') {
        return !!data.batch_key && Array.isArray(data.notes) && data.notes.length > 0
            && data.notes.length === data.note_count
            && data.notes.every(note => typeof note?.front === 'string' && typeof note.back === 'string');
    }
    if (path !== '/check' && path !== '/upload') return true;
    const count = data.stats?.notes_generated, rows = data.stats?.files;
    const delta = body.get('changes_only') === 'true';
    // 增量预检允许零变动。旧服务若忽略增量选项，不得把整包当成可下载的增量。
    if (delta && (!body.has('previous_pdf') || !Number.isSafeInteger(data.stats?.unchanged_notes)
        || data.stats.unchanged_notes < 0 || !Number.isSafeInteger(data.stats.previous_matches)
        || data.stats.previous_matches < 0 || data.stats.previous_matches > count
        || data.stats.previous_matches !== data.stats.matched_changes)) return false;
    const empty = delta && count === 0 && data.stats.unchanged_notes > 0 && data.stats.cards_generated === 0;
    // 只有整批编辑器明确允许，且跳过的笔记数与本地勾选数相同，才接受零条的校对结果。
    if (path === '/upload' && (empty || data.no_changes !== undefined)) {
        if (!empty || data.no_changes !== true || !body.has('edits') || body.get('full_preview') !== '1'
            || body.has('export_indices') || body.get('finish_unchanged') !== String(data.stats.unchanged_notes)
            || !data.files || Object.keys(data.files).length || !data.download_urls || Object.keys(data.download_urls).length
            || data.reference !== null || !Array.isArray(data.package_scope) || data.package_scope.length) return false;
    }
    if (!Number.isSafeInteger(count) || (!empty && count < 1) || !Array.isArray(rows) || !rows.length
        || !rows.every(row => Number.isSafeInteger(row?.notes_generated) && row.notes_generated >= 0)
        || rows.reduce((total, row) => total + row.notes_generated, 0) !== count) return false;
    const format = body.get('format') || 'apkg';
    const anki = format === 'apkg' || format === 'all';
    if (anki && (!Number.isSafeInteger(data.stats.cards_generated) || data.stats.cards_generated < count)) return false;
    const saveOriginal = anki && body.get('save_original') === 'true';
    const originals = data.stats.original_notes;
    if (saveOriginal && (!Number.isSafeInteger(originals) || originals < 0 || originals > count)) return false;
    if (path === '/check') return true;

    const expected = format === 'all' ? ['apkg', 'flashcards', 'quizlet'] : [format];
    if (saveOriginal && !empty) {
        if ((originals === 0) !== (data.stats.no_original_notes === true)) return false;
        if (originals) expected.push('original');
    }
    const named = value => typeof value === 'string' && value.trim().length > 0;
    if (!empty && (Object.keys(data.files || {}).length !== expected.length
        || !expected.every(key => named(data.files[key]) && named(data.download_urls?.[key])))) return false;

    // 旧版原材料不能证明导入范围，允许该类部分包明确返回空对照。
    const {package_scope: scope, reference, preview} = data;
    if (!Array.isArray(scope) || (delta && !empty && (!scope.includes('changes') || !reference))) return false;
    if (reference === null) {
        if (data.stats.reference_count || (anki && scope.length
            && (!body.has('previous_pdf') || data.stats.previous_package))) return false;
    } else if (!named(reference?.url) || !named(reference.filename)
        || !Number.isSafeInteger(reference.count) || reference.count < count
        || reference.count !== data.stats.reference_count) return false;

    if (!Array.isArray(preview) || preview.length !== (body.has('full_preview') ? count : Math.min(count, 5))) return false;
    const seen = new Set();
    let cards = 0;
    for (const row of preview) {
        if (delta && row?.previous_match !== false && !(row?.previous_match === true && row.previous_changed === true)) return false;
        if (!Number.isSafeInteger(row?.index) || row.index < 0 || seen.has(row.index)
            || typeof row.front !== 'string' || !Number.isSafeInteger(row.card_count) || row.card_count < 1) return false;
        seen.add(row.index);
        cards += row.card_count;
    }
    for (const field of ['unchanged_edits', 'limited_bases']) {
        const positions = data.stats[field];
        if (positions === undefined) continue;
        if (!delta || !body.has('edits') || !body.has('full_preview') || body.has('export_indices')
            || !Array.isArray(positions)) return false;
        const limit = field === 'unchanged_edits' ? data.stats.unchanged_notes
            : rows.reduce((total, row) => total + row.limited_notes, 0);
        if (!Number.isSafeInteger(limit) || positions.length > limit) return false;
        for (const i of positions) {
            if (!Number.isSafeInteger(i) || i < 0 || seen.has(i)) return false;
            seen.add(i);
        }
    }
    // 另存筛选包只返回前几条预览，JSON、CSV 则按笔记而非复习卡计数。
    if (saveOriginal) {
        const visible = preview.filter(row => row.type === 'qa' || row.type === 'cloze').length;
        if (originals < visible || originals > visible + count - preview.length) return false;
    }
    return !anki || preview.length !== count || cards === data.stats.cards_generated;
}

function newBatchKey() {
    const bytes = crypto.getRandomValues(new Uint8Array(16));
    return Array.from(bytes, n => n.toString(16).padStart(2, '0')).join('');
}

async function readBatchBytes(response, key) {
    const bytes = await response.arrayBuffer();
    // 旧批次或内容有损的结果不能成为修改答案、恢复草稿或下载的依据。
    if (key && response.ok) {
        if (response.headers.get('X-Anki-Batch') !== key) throw new Error();
        if (globalThis.crypto?.subtle &&
            await sha256Hex(bytes) !== response.headers.get('X-Anki-Result-SHA256')) throw new Error();
    }
    return bytes;
}

async function readBatchJSON(response, key) {
    const bytes = await readBatchBytes(response, key);
    return JSON.parse(new TextDecoder('utf-8', {fatal: true}).decode(bytes));
}

async function requestCardData(path, options, onProgress, onStopped) {
    let response, key, data;
    try {
        ({response, key} = await fetchBatch(path, options, onProgress, onStopped));
        data = await readBatchJSON(response, key);
    } catch (err) {
        if (options.signal?.aborted || err.batchSize || (!response && !(err instanceof TypeError))) throw err;
        // 本机服务中断，或响应只读到一部分。保留原结果，不能自动重发可能已完成的导出。
    }
    if (response?.ok && data?.success === true && completeBatch(path, data, options.body)) return data;
    const tooLarge = response?.status === 413;
    const message = tooLarge ? '超出本机服务大小限制，请减少材料或分批处理。'
        : '未收到完整结果。请保留此页，确认本机制卡窗口仍在运行、地址与此页相同后重试。'
            + (path === '/upload' ? '后台可能已写出文件。' : '');
    const failure = new Error(data?.error || message);
    if (!tooLarge && !data?.error) {
        failure.interrupted = true;
        throw failure;
    }
    failure.batchSize = tooLarge;
    failure.noteIndex = data?.note_index;
    failure.duplicateIndex = data?.duplicate_index;
    failure.field = data?.field;
    failure.report = data?.issue_report;
    failure.locations = data;
    throw failure;
}

async function fetchBatch(path, options, onProgress, onStopped) {
    const batch = options.body instanceof FormData;
    if (batch) {
        options = {...options, body: selectedTranscripts(options.body)};
        await checkBatchSize(options.body);
    }
    const {signal} = options;
    if (!signal || !globalThis.crypto?.getRandomValues) return {response: await fetch(path, options)};
    const key = newBatchKey();
    const headers = {'X-Anki-Batch': key};
    async function send() {
        const response = await fetch(path, {...options, headers: {...options.headers, ...headers}});
        return {response, key};
    }
    if (!batch) return send();
    let finished = false, timer, polling;
    async function stop() {
        let accepted = false;
        try {
            const response = await fetch('/batch/stop', {method: 'POST', headers});
            accepted = response.ok && (await response.json()).stopped;
        } catch { /* 停止请求失败时仍允许用户返回原结果。 */ }
        onStopped?.(accepted);
    }
    async function poll() {
        if (finished || signal.aborted) return;
        // 进度请求单独超时。查询失败只能重试查询，不能重发整份材料。
        polling = new AbortController();
        const timeout = setTimeout(() => polling.abort(), 3000);
        const retry = '暂时无法读取进度，正在重新查询…';
        let message;
        try {
            const response = await fetch('/batch/progress', {
                method: 'POST', headers, signal: polling.signal, cache: 'no-store'
            });
            message = response.ok ? batchStatus(await response.json()) : retry;
        } catch {
            message = retry;
        } finally {
            clearTimeout(timeout);
            polling = null;
        }
        if (finished || signal.aborted) return;
        if (message) onProgress(message);
        timer = setTimeout(poll, 900);
    }
    signal.addEventListener('abort', stop, {once: true});
    if (onProgress) timer = setTimeout(poll, 800);
    try {
        return await send();
    } finally {
        finished = true;
        clearTimeout(timer);
        polling?.abort();
        signal.removeEventListener('abort', stop);
    }
}
