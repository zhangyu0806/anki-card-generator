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

// 提示区只展示位置。用户主动查看时才打开原文，选中问题所在的物理行。
function offerPasteLocations(container, locations, area, field) {
    const lines = locations?.paste_issue_lines;
    if (!lines?.length) return;
    const nav = document.createElement('div');
    nav.className = 'paste-locations';
    nav.append('查看粘贴原文');
    for (const line of lines) {
        const button = document.createElement('button');
        button.type = 'button';
        button.className = 'editor-button';
        button.textContent = '第 ' + line + ' 行';
        button.setAttribute('aria-label', '查看粘贴原文' + button.textContent);
        button.onclick = () => {
            const rows = field.value.split(locations.paste_is_table ? '\n' : plainLineBreak);
            if (line < 1 || line > rows.length) return;
            let start = 0;
            for (let i = 0; i < line - 1; i++) start += rows[i].length + 1;
            area.open = true;
            field.setSelectionRange(start, start + rows[line - 1].length);
            field.focus({preventScroll: true});
            scrollToPasteLine(field, start);
            field.scrollIntoView({block: 'center'});
        };
        nav.appendChild(button);
    }
    container.appendChild(nav);
}

// Chromium 在文本框逐行插入数千行时可能长时间卡住。仅接管可取消的大段纯文本输入。
function attachBatchPaste(field, undo) {
    field.addEventListener('input', () => {
        undo.hidden = true;
        undo.onclick = null;
    });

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

        // setRangeText 不会生成浏览器的撤销记录。只保留最近一次替换的选区。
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
}
