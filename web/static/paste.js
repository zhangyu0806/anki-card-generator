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
        if (text.split('\n', 201).length <= 200) return;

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
