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
    let active, pending;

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
        if (!changed()) return close();
        status.textContent = '还有未保存的补录。点击「放弃」可取消本次修改。';
    };
    return {button, value, restore};
}
