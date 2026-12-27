// 每份材料按 File 对象保存，避免同名、换序或移除后串页。提交前不改动已经生成的材料。
function createPageTexts(onChange) {
    const saved = new WeakMap();
    const byId = id => document.getElementById(id);
    const dialog = byId('pageTextDialog');
    const page = byId('pageTextNumber');
    const text = byId('pageTextValue');
    const list = byId('pageTextList');
    const status = byId('pageTextStatus');
    const submit = byId('applyPageText');
    const language = byId('ocrLanguage');
    const load = byId('loadOcr'), read = byId('readOcr'), stop = byId('stopOcr');
    const candidate = byId('ocrCandidate'), preview = byId('ocrPreview');
    let active, pending, controller;

    function updateActions() {
        const busy = !!controller;
        stop.hidden = !busy;
        load.hidden = language.options.length > 0 || busy;
        language.hidden = !language.options.length;
        language.disabled = busy || !candidate.hidden;
        read.hidden = language.hidden || busy || !candidate.hidden;
        read.disabled = !page.validity.valid;
        submit.disabled = busy || !candidate.hidden || !page.validity.valid;
    }

    function resetOcr() {
        controller?.abort();
        controller = null;
        candidate.hidden = true;
        preview.value = '';
        updateActions();
    }

    function useText(value) {
        text.value = value;
        text.dispatchEvent(new Event('input'));
        status.textContent = '已填入识别稿，请核对题号、换行和答案后再应用。';
        text.focus();
    }

    async function requestOcr(body) {
        const current = new AbortController();
        controller = current;
        updateActions();
        status.textContent = body ? '正在本机识别第 ' + page.value + ' 页…' : '正在读取本机识别语言…';
        try {
            const response = await fetch(body ? '/ocr/page' : '/ocr/languages', {
                method: body ? 'POST' : 'GET', body, signal: current.signal, cache: 'no-store'
            });
            const data = await response.json();
            if (controller !== current) return;
            if (!response.ok) {
                status.textContent = data.error || '识别失败，请重试或手动补录。';
            } else if (!body) {
                const options = data.languages.map(tag => new Option(tag, tag));
                language.replaceChildren(...options);
                language.value = data.languages.find(tag => /^zh-/i.test(tag)) || data.languages[0];
                status.textContent = '请选择与原文相符的识别语言。';
            } else if (text.value.trim()) {
                preview.value = data.text;
                candidate.hidden = false;
                status.textContent = '本页已有文字，请选择保留原文或用识别稿替换。';
                byId('keepPageText').focus();
            } else {
                useText(data.text);
            }
        } catch {
            if (controller === current) status.textContent = '无法读取本机识别结果，请重试或手动补录。';
        } finally {
            if (controller === current) {
                controller = null;
                updateActions();
            }
        }
    }

    load.onclick = () => requestOcr();
    read.onclick = () => {
        if (!page.reportValidity()) return;
        const body = new FormData();
        body.append('file', active.file);
        body.append('page', String(page.valueAsNumber));
        body.append('language', language.value);
        requestOcr(body);
    };
    stop.onclick = () => {
        resetOcr();
        status.textContent = '已停止等待，本页文字未变。';
    };
    byId('keepPageText').onclick = () => {
        resetOcr();
        status.textContent = '已保留本页原文。';
        text.focus();
    };
    byId('useOcr').onclick = () => useText(preview.value);

    function entries(pages) {
        return [...pages].sort(([a], [b]) => a - b);
    }

    function value(files) {
        return JSON.stringify(files.flatMap((file, i) => entries(saved.get(file) || []).map(
            ([page, text]) => ({file: i + 1, page, text}))));
    }

    function restore(files, data) {
        for (const file of files) saved.delete(file);
        for (const row of JSON.parse(data)) {
            const file = files[row.file - 1];
            if (!saved.has(file)) saved.set(file, new Map());
            saved.get(file).set(row.page, row.text);
        }
    }

    function updateLabel(button, file) {
        const count = saved.get(file)?.size;
        button.textContent = count ? '已补录 ' + count + ' 页' : '按页补录';
    }

    function renderList() {
        const index = page.valueAsNumber;
        const options = entries(pending).map(([n]) => new Option('第 ' + n + ' 页', String(n)));
        list.replaceChildren(new Option('已补录 ' + pending.size + ' 页', ''), ...options);
        list.disabled = !pending.size;
        list.value = pending.has(index) ? String(index) : '';
    }

    function showPage() {
        resetOcr();
        const number = page.valueAsNumber;
        const valid = page.validity.valid;
        text.disabled = submit.disabled = !valid;
        text.value = valid ? pending.get(number) || '' : '';
        status.textContent = valid ? '' : '请输入 1 到 9 位的正整数页码。';
        renderList();
    }

    function button(file, index, previous) {
        const open = document.createElement('button');
        const label = (previous ? '旧版' : '') + '第 ' + (index + 1) + ' 份 ' + file.name;
        open.type = 'button';
        open.className = 'editor-button page-text-open';
        open.setAttribute('aria-label', '补录' + label);
        updateLabel(open, file);
        open.onclick = () => {
            active = {file, open, previous};
            pending = new Map(saved.get(file));
            byId('pageTextSource').textContent = label;
            page.value = String(entries(pending)[0]?.[0] || 1);
            showPage();
            dialog.showModal();
            page.select();
        };
        return open;
    }

    page.oninput = showPage;
    list.onchange = () => {
        if (!list.value) return;
        page.value = list.value;
        showPage();
        text.focus();
    };
    text.oninput = () => {
        // 换页或继续打字时，迟到的识别稿不得覆盖新内容。
        resetOcr();
        const number = page.valueAsNumber;
        if (!page.validity.valid) return;
        if (text.value.trim()) pending.set(number, text.value);
        else pending.delete(number);
        status.textContent = '';
        renderList();
    };
    function changed() {
        const current = saved.get(active.file) || new Map();
        return pending.size !== current.size || [...pending].some(([n, t]) => t !== current.get(n));
    }

    function close() {
        resetOcr();
        text.value = '';
        list.replaceChildren();
        active = pending = null;
        dialog.close();
    }

    submit.onclick = () => {
        if (!page.reportValidity()) return;
        if (!changed()) return close();
        const {file, open, previous} = active;
        saved.set(file, pending);
        updateLabel(open, file);
        close();
        onChange(previous);
    };
    byId('cancelPageText').onclick = close;
    dialog.oncancel = event => {
        event.preventDefault();
        if (controller) return stop.click();
        if (!candidate.hidden) return byId('keepPageText').click();
        if (!changed()) return close();
        status.textContent = '还有未保存的补录。点击「放弃」可取消本次修改。';
    };
    return {button, value, restore};
}
