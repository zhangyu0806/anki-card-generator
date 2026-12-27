// 每次请求只持有自己的临时编号。短任务不轮询，状态请求失败不影响制卡或下载。
function batchStatus({stage, previous, file, files, page, through}) {
    const source = (previous ? '旧版' : '') + '材料 ' + file + '/' + files;
    switch (stage) {
        case 'page': return source + ' · 正在读取 PDF 第 ' + page + ' 页，本次读至第 ' + through + ' 页';
        case 'reading': return '正在读取' + source + '…';
        case 'extract': return source + ' · 正在提取题目…';
        case 'cards': return source + ' · 正在整理笔记…';
        case 'compare': return '正在匹配旧版笔记…';
        case 'prepare': return '正在核对编辑和导出数量…';
        case 'export': return '正在生成下载文件…';
        case 'publishing': return '正在保存下载文件…';
    }
}

async function fetchBatch(path, options, onProgress, onStopped) {
    if (options.body instanceof FormData) options = {...options, body: selectedTranscripts(options.body)};
    const {signal} = options;
    if (!signal || !globalThis.crypto?.getRandomValues) return fetch(path, options);
    const bytes = crypto.getRandomValues(new Uint8Array(16));
    const key = Array.from(bytes, n => n.toString(16).padStart(2, '0')).join('');
    const headers = {'X-Anki-Batch': key};
    let finished = false, timer;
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
        try {
            const response = await fetch('/batch/progress', {method: 'POST', headers, signal, cache: 'no-store'});
            const message = response.ok && batchStatus(await response.json());
            if (!finished && !signal.aborted && message) onProgress(message);
        } catch { return; }
        if (!finished && !signal.aborted) timer = setTimeout(poll, 900);
    }
    signal.addEventListener('abort', stop, {once: true});
    if (onProgress) timer = setTimeout(poll, 800);
    try {
        return await fetch(path, {...options, headers: {...options.headers, ...headers}});
    } finally {
        finished = true;
        clearTimeout(timer);
        signal.removeEventListener('abort', stop);
    }
}
