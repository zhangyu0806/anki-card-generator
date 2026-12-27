// textarea 已将 CR 和 CRLF 统一为 LF，其余正文换行符与 Python splitlines() 对齐。
const plainLineBreak = /[\n\v\f\x1c-\x1e\x85\u2028\u2029]/;

// setSelectionRange 不保证滚到选区。用同宽文本框测量前文软换行后的高度，
// 不改动原文，也不清除原输入框的撤销记录。
function scrollToPasteLine(field, start) {
    if (field.scrollHeight <= field.clientHeight) return;
    const measure = field.cloneNode(false);
    measure.removeAttribute('id');
    measure.style.cssText = 'position:absolute;visibility:hidden;height:0;min-height:0;overflow-y:scroll';
    measure.style.width = field.offsetWidth + 'px';
    measure.value = field.value.slice(0, start) + ' ';
    field.after(measure);
    const top = measure.scrollHeight - field.clientHeight / 2;
    measure.remove();
    field.scrollTop = top;
}

// 结果中只列前几个位置。进入原文后复用一组控件，避免成千上万个行号按钮。
function createPasteIssues(area, field) {
    const byId = id => document.getElementById(id);
    const panel = byId('pasteReview');
    const input = byId('issueIndex');
    const reason = byId('issueReason');
    const previous = byId('prevIssue');
    const next = byId('nextIssue');
    let review;

    function clear() {
        review = null;
        panel.hidden = true;
        reason.textContent = '';
    }

    function describe() {
        const {lines, position, messages, changed} = review;
        const line = lines[position];
        const message = changed.has(line) ? '已修改，重新生成后复查。' : [...(messages.get(line) ?? [])].join(' ');
        reason.textContent = '第 ' + line + ' 行 · ' + message;
    }

    function jump(position) {
        const {lines, separator} = review;
        const line = lines[position];
        const text = field.value;
        const rows = text.split(separator);
        if (!line || line > rows.length) return clear();
        let start = 0;
        for (let i = 0; i < line - 1; i++) start += rows[i].length + 1;
        const end = start + rows[line - 1].length;
        Object.assign(review, {position, prefix: text.slice(0, start), suffix: text.slice(end)});
        area.open = true;
        panel.hidden = lines.length < 2;
        previous.disabled = position === 0;
        next.disabled = position === lines.length - 1;
        input.value = position + 1;
        input.max = lines.length;
        byId('issueTotal').textContent = lines.length;
        describe();
        field.setSelectionRange(start, end);
        field.focus({preventScroll: true});
        scrollToPasteLine(field, start);
        field.scrollIntoView({block: 'center'});
        if (panel.hidden) clear();
    }

    // 只在编辑局限于当前物理行时继续使用原行号，不能拿失效的位置选中别的内容。
    field.addEventListener('input', () => {
        if (!review) return;
        const {prefix, suffix, separator, lines, position} = review;
        const text = field.value;
        const end = text.length - suffix.length;
        if (end < prefix.length || !text.startsWith(prefix) || !text.endsWith(suffix)
            || separator.test(text.slice(prefix.length, end))) return clear();
        review.changed.add(lines[position]);
        describe();
    });
    previous.onclick = () => jump(review.position - 1);
    next.onclick = () => jump(review.position + 1);
    byId('closeIssues').onclick = clear;
    byId('goIssue').onclick = () => {
        if (input.reportValidity()) jump(input.valueAsNumber - 1);
    };
    input.onkeydown = event => {
        if (event.key !== 'Enter' || event.isComposing) return;
        // 跳转会把焦点交给文本框，不能让同一次回车替换刚选中的原文。
        event.preventDefault();
        byId('goIssue').click();
    };

    function offer(container, locations) {
        const lines = locations?.paste_issue_lines;
        if (!lines?.length) return;
        const nav = document.createElement('div');
        nav.className = 'paste-locations';
        nav.append('查看粘贴原文');
        function add(label, position) {
            const button = document.createElement('button');
            button.type = 'button';
            button.className = 'editor-button';
            button.textContent = label;
            button.setAttribute('aria-label', '查看粘贴原文' + label);
            button.onclick = () => {
                const messages = new Map();
                for (const [message, numbers] of Object.entries(locations.paste_issue_reasons ?? {})) {
                    for (const line of numbers) {
                        if (!messages.has(line)) messages.set(line, new Set());
                        messages.get(line).add(message);
                    }
                }
                const separator = locations.paste_is_table ? /\n/ : plainLineBreak;
                review = {lines, messages, separator, changed: new Set()};
                jump(position);
            };
            nav.appendChild(button);
        }
        lines.slice(0, 5).forEach((line, i) => add('第 ' + line + ' 行', i));
        if (lines.length > 5) add('其余 ' + (lines.length - 5) + ' 行', 5);
        container.appendChild(nav);
    }
    return {offer, clear};
}

// 只在内存里比较最近提交和下载的原文。失败或中止的请求不能解除离开提醒。
function trackPaste(field, format, backup) {
    let submitted = '', downloaded = '';
    field.addEventListener('input', () => {
        backup.hidden = !field.value.trim();
    });
    backup.querySelector('button').onclick = () => {
        const value = field.value;
        if (!value.trim()) return;
        const link = document.createElement('a');
        link.href = URL.createObjectURL(new Blob([value], {type: 'text/plain;charset=utf-8'}));
        const mode = {auto: '自动识别', text: '正文', csv: 'CSV', tsv: 'TSV'}[format.value];
        link.download = '粘贴原文-' + mode + '-' + Date.now() + '.txt';
        link.click();
        setTimeout(() => URL.revokeObjectURL(link.href), 1000);
        downloaded = value;
    };
    return {
        processed(value) { submitted = value; },
        pending() {
            const value = field.value;
            return value !== submitted && value !== downloaded && !!value.trim();
        }
    };
}

// 批量粘贴、清空和恢复材料都会绕过文本框的原生撤销记录。仅在本页保留最近一次替换。
function attachBatchPaste(field, undo, format, hint) {
    function reset() {
        undo.hidden = true;
        undo.onclick = null;
        hint.textContent = '';
    }
    field.addEventListener('input', reset);
    format.addEventListener('change', reset);

    // Chromium 逐行插入数千行时可能长时间卡住。仅接管可取消的大段纯文本输入。
    field.addEventListener('beforeinput', event => {
        if (!event.cancelable || event.defaultPrevented || event.isComposing) return;
        if (!['insertFromPaste', 'insertText'].includes(event.inputType)) return;
        const data = event.data ?? event.dataTransfer?.getData('text/plain');
        if (!data || data.length < 200) return;
        const text = data.replace(/\r\n?/g, '\n');
        if (text.split(plainLineBreak, 201).length <= 200) return;

        event.preventDefault();
        const start = field.selectionStart;
        const end = field.selectionEnd;
        const previous = field.value.slice(start, end);
        const top = field.scrollTop;
        field.setRangeText(text, start, end, 'end');
        field.dispatchEvent(new Event('input', {bubbles: true}));

        undo.textContent = '撤销批量粘贴';
        undo.hidden = false;
        undo.onclick = () => {
            field.focus();
            field.setRangeText(previous, start, start + text.length, 'select');
            field.scrollTop = top;
            field.dispatchEvent(new Event('input', {bubbles: true}));
        };
    });

    field.addEventListener('keydown', event => {
        if (undo.hidden || event.isComposing || event.shiftKey || event.altKey) return;
        if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'z') {
            event.preventDefault();
            undo.click();
        }
    });

    return function replaceText(value, mode, label) {
        const previous = field.value, priorMode = format.value;
        const start = field.selectionStart, end = field.selectionEnd;
        const direction = field.selectionDirection, top = field.scrollTop;
        format.value = mode;
        field.value = value;
        field.dispatchEvent(new Event('input'));
        if (!previous || (value === previous && priorMode === mode)) return;
        undo.textContent = label;
        undo.hidden = false;
        hint.textContent = '可' + label;
        undo.onclick = () => {
            format.value = priorMode;
            field.value = previous;
            field.dispatchEvent(new Event('input'));
            field.focus();
            field.setSelectionRange(start, end, direction);
            field.scrollTop = top;
        };
    };
}
