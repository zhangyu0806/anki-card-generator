// 与后端 transcript_text 一致。返回原文中的选区，避免删除控制字符后拼接相邻读数。
function invalidTranscriptRange(text) {
    const joined = /(\p{Nd})([\x00-\x08\x0e-\x1b\x7f]+)\p{Nd}/u.exec(text);
    if (joined) {
        const start = joined.index + joined[1].length;
        return {start, end: start + joined[2].length, joinsDigits: true};
    }
    const start = text.search(/[\0\ud800-\udfff]/u);
    return start < 0 ? null : {start, end: start + 1};
}

// 只用于计数，保留编辑器与补录稿里的原文。
function transcriptLength(text) {
    if (invalidTranscriptRange(text)) return 0;
    const value = text.replace(/^\ufeff/, '').replace(/\r\n?/g, '\n')
        .replace(/[\x00-\x08\x0e-\x1b\x7f]/g, '').replace(/\x1f/g, ' ').normalize('NFC');
    if (!value.trim()) return 0;
    let chars = 0;
    for (const _ of value) chars++;
    return chars;
}

// 与 Python 的十进制页码保持一致，包括全角及其他文字的数字。
// Unicode 十进制数字按 0–9 成组排列，部分组彼此相邻。
function pageDigit(char) {
    if (char >= '0' && char <= '9') return char;
    const code = char.codePointAt(0);
    let first = code;
    while (/\p{Nd}/u.test(String.fromCodePoint(first - 1))) first--;
    return String((code - first) % 10);
}

function pageIntervals(spec) {
    if (!spec || spec.trim() === '*') return null;
    const spans = [];
    for (const part of spec.split(/[,，]/)) {
        const ascii = part.replace(/\p{Nd}/gu, pageDigit);
        const match = /^(\d{1,9})(?:\s*[-–—－]\s*(\d{1,9}))?$/.exec(ascii.trim());
        if (!match) return null;
        spans.push([Number(match[1]), Number(match[2] || match[1])]);
    }
    return spans;
}

// 只缩小提交给本机的副本，编辑器和恢复材料仍保留全部补录。页码合法性由服务器核对。
function selectedTranscripts(body) {
    // 超限稿只请求拆分建议，无法计数的正文交给服务端逐页检查。
    function measure(rows) {
        const sizes = [];
        let total = 0;
        for (const row of rows) {
            if (row.omitted) continue;
            const chars = transcriptLength(row.text);
            if (!chars) return false;
            sizes.push([row, chars]);
            total += chars;
        }
        if (total <= 100000) return false;
        for (const [row, chars] of sizes) {
            delete row.text;
            row.chars = chars;
        }
        return true;
    }

    let copy;
    for (const [prefix, key] of [['', 'file'], ['previous_', 'previous_pdf']]) {
        const pages = body.get(prefix + 'pages');
        const field = prefix + 'page_texts';
        const text = body.get(field);
        if (!text || text === '[]') continue;
        const sources = body.getAll(key);
        const large = text.length > 100000;
        if (!pages && !large && !text.includes('"backup_id":')) continue;
        const groups = (pages || '').split(/[|｜]/).map(pageIntervals);
        let pdf = 0;
        const files = sources.map(file =>
            /\.pdf$/i.test(file.name) ? groups[groups.length === 1 ? 0 : pdf++] : null);
        const rows = JSON.parse(text);
        let changed = false;
        for (const row of rows) {
            // 补录批次号只供本地恢复和比对，不随页码发往制卡接口。
            if (row.backup_id !== undefined) {
                delete row.backup_id;
                changed = true;
            }
            const spans = files[row.file - 1];
            if (spans && !spans.some(([a, b]) => a <= row.page && row.page <= b)) {
                delete row.text;
                row.omitted = true;
                changed = true;
            }
        }
        if ((large && measure(rows)) || changed) {
            if (!copy) {
                copy = new FormData();
                for (const [name, value] of body) copy.append(name, value);
            }
            copy.set(field, JSON.stringify(rows));
        }
    }
    return copy || body;
}

// 页码跟随原文件对象，不能按文件名或列表下标保存。同名教材也可以分别选页。
function createPageRanges(inputId, toggleId, onChange) {
    const input = document.getElementById(inputId);
    const toggle = document.getElementById(toggleId);
    const area = input.closest('.page-options');
    const list = area.querySelector('.range-groups');
    const prefix = toggle.dataset.prefix || '';
    let entries = [];
    let pages = new WeakMap();

    function render() {
        area.hidden = entries.length === 0;
        toggle.parentElement.hidden = entries.length < 2;
        input.hidden = input.labels[0].hidden = toggle.checked;
        input.disabled = area.hidden || toggle.checked;
        list.hidden = !toggle.checked;
        list.replaceChildren();
        if (!toggle.checked) return;
        for (const {file, number} of entries) {
            const label = document.createElement('label');
            const name = prefix + '第 ' + number + ' 份 ' + file.name;
            label.textContent = name;
            const field = document.createElement('input');
            field.type = 'text';
            field.className = 'option-input';
            field.placeholder = input.placeholder;
            field.autocomplete = 'off';
            field.setAttribute('aria-label', name + ' 页码');
            field.value = pages.get(file) ?? '';
            field.oninput = () => {
                pages.set(file, field.value);
                onChange();
            };
            label.append(field);
            list.append(label);
        }
    }

    function bindGroups() {
        const groups = input.value.split(/[|｜]/).map(part => part.trim());
        if (groups.length < 2 || groups.length !== entries.length || !groups.every(Boolean)) return;
        entries.forEach(({file}, i) => pages.set(file, groups[i] === '*' ? '' : groups[i]));
        input.value = '';
        toggle.checked = true;
    }

    function setFiles(files, restore) {
        // 在换序前绑定粘贴的分组页码。失焦时展开列表会挤走正在点击的按钮。
        if (!toggle.checked && restore === undefined) bindGroups();
        entries = files.flatMap((file, i) => /\.pdf$/i.test(file.name) ? [{file, number: i + 1}] : []);
        if (restore !== undefined) {
            toggle.checked = false;
            input.value = restore;
            pages = new WeakMap();
            bindGroups();
        }
        if (entries.length === 0) {
            input.value = '';
            toggle.checked = false;
            pages = new WeakMap();
        } else if (entries.length === 1 && toggle.checked) {
            input.value = pages.get(entries[0].file) ?? '';
            toggle.checked = false;
        }
        render();
    }

    function value() {
        if (!entries.length) return '';
        if (!toggle.checked) return input.value.trim();
        return entries.map(({file}) => pages.get(file)?.trim() || '*').join('|');
    }

    input.oninput = () => {
        pages = new WeakMap();
        onChange();
    };
    toggle.onchange = () => {
        if (toggle.checked) {
            bindGroups();
            for (const {file} of entries) {
                if (!pages.has(file)) pages.set(file, input.value);
            }
        }
        render();
        onChange();
    };

    function firstPage(file) {
        const index = entries.findIndex(entry => entry.file === file);
        const groups = value().split(/[|｜]/);
        if (index < 0 || (groups.length !== 1 && groups.length !== entries.length)) return;
        const spans = pageIntervals(groups[groups.length === 1 ? 0 : index]);
        if (!spans || spans.some(([a, b]) => a < 1 || a > b)) return;
        // 制卡按原页序，不能按输入顺序或把长范围展开成页码列表。
        return spans.reduce((first, [start]) => Math.min(first, start), Infinity);
    }

    return {setFiles, value, firstPage};
}
