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
    const modes = {auto: '自动识别', text: '正文', csv: 'CSV', tsv: 'TSV'};
    let submitted = '', downloaded = '';
    field.addEventListener('input', () => {
        backup.hidden = !field.value.trim();
    });
    backup.querySelector('button').onclick = () => {
        const value = field.value;
        if (!value.trim()) return;
        const link = document.createElement('a');
        link.href = URL.createObjectURL(new Blob([value], {type: 'text/plain;charset=utf-8'}));
        const mode = modes[format.value];
        link.download = '粘贴原文-' + mode + '-' + Date.now() + '.txt';
        link.click();
        setTimeout(() => URL.revokeObjectURL(link.href), 1000);
        downloaded = value;
    };
    return {
        processed(value) { submitted = value; },
        offerRestore(actions, file, restore, report) {
            // 按下载名提供入口。普通 TXT 和选作旧版的文件仍走原流程。
            const match = /^粘贴原文-([^-]+)-\d{13}(?: \(\d+\))?\.txt$/i.exec(file.name);
            const mode = match && Object.keys(modes).find(key => modes[key] === match[1]);
            if (!mode) return;
            const button = document.createElement('button');
            button.type = 'button';
            button.className = 'editor-button';
            button.textContent = '恢复到粘贴区 · ' + modes[mode];
            button.onclick = async () => {
                const previous = field.value, previousMode = format.value;
                button.disabled = true;
                let value;
                try {
                    const decoder = new TextDecoder('utf-8', {fatal: true, ignoreBOM: true});
                    value = decoder.decode(await file.arrayBuffer()).replace(/\r\n?/g, '\n');
                } catch {
                    if (button.isConnected) report('未能读取粘贴原文，请检查文件能否打开且为 UTF-8 文本。');
                    return;
                } finally {
                    button.disabled = false;
                }
                // 换文件或换序会重建列表。读完前若用户已开始修改，也不能替换新内容。
                if (!button.isConnected) return;
                if (field.value !== previous || format.value !== previousMode) {
                    return report('粘贴内容或格式已变化，未恢复原文。请确认后重试。');
                }
                if (!value.trim() || value.includes('\0')) return report('备份为空或含有无效字符，未恢复原文。');
                if (previous && previous !== value && !confirm('要替换粘贴区已有的文字吗？请先下载需要保留的原文。')) return;
                restore(value, mode);
                downloaded = value;
            };
            actions.append(button);
        },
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

// 按原文件对象保存建议，同名表格或另选文件不会串批。每批也是独立 File，
// 沿用原名生成来源和标识，编辑器按实际选中的文件判断是否能复用草稿。
function createTableBatches(container, selectFiles, changed) {
    const plans = new WeakMap();
    // 只缓存本页的原表。批次切换不替换文本框，仍按原行号定位，下载原文也保留全表。
    const texts = new WeakMap();
    let pasted = null;
    const inputs = files => pasted ? [...files, pasted] : files;

    function render(files) {
        container.replaceChildren();
        inputs(files).forEach((file, i) => {
            const plan = plans.get(file);
            if (!plan) return;
            const {source, header, groups, index} = plan;
            const label = document.createElement('label');
            label.className = 'option-label';
            const prefix = file === pasted ? '粘贴表格' : '第 ' + (i + 1) + ' 份';
            label.textContent = prefix + ' · 按表格记录分批';
            const select = document.createElement('select');
            select.className = 'option-input';
            select.add(new Option('原表 · 请选择一批', '-1'));
            groups.forEach(({line, through}, n) => {
                select.add(new Option((n + 1) + '/' + groups.length + ' 批 · ' + line + '–' + through + ' 行', String(n)));
            });
            select.value = String(index);
            select.dataset.file = String(i + 1);
            const position = container.querySelectorAll('select').length;
            select.onchange = () => {
                const next = Number(select.value);
                select.value = String(index);
                const input = files.slice();
                if (next < 0) input[i] = source;
                else {
                    const group = groups[next];
                    if (!group.file) {
                        const parts = header ? [source.slice(...header)] : [];
                        parts.push(source.slice(group.start, group.end));
                        group.file = new File(parts, source.name, {type: source.type, lastModified: source.lastModified});
                        plans.set(group.file, {...plan, index: next});
                    }
                    input[i] = group.file;
                }
                if (file === pasted) {
                    pasted = input[i];
                    render(files);
                    changed();
                } else selectFiles(input);
                container.querySelectorAll('select')[position]?.focus();
            };
            label.append(select);
            container.append(label);
            if (index >= 0) {
                const {line, through, chars, multiple_answers: conflicts} = groups[index];
                const detail = document.createElement('small');
                detail.textContent = '已选原表第 ' + line + '–' + through + ' 行，共 ' + chars + ' 字符。';
                if (conflicts === null) detail.textContent += '原表太大，未完整核对跨批同题多答。请关闭答案修订。';
                else if (conflicts?.length) detail.textContent += '本批有 ' + conflicts.length
                    + ' 个题面在原表跨批出现多个答案，不会按题面自动合并。';
                if (plan.companion_answers?.length) detail.textContent += '原表与其他材料有 '
                    + plan.companion_answers.length + ' 个题面存在不同答案，不会按题面自动合并。';
                container.append(detail);
            }
        });
        container.hidden = !container.childElementCount;
        if (!container.hidden) {
            const hint = document.createElement('small');
            hint.textContent = '保留表头和完整记录。分开提交的材料可能有同题时，请关闭答案修订。逐批保存卡包和累计对照，'
                + '确认导入成功再用这份对照继续。'
                + '变更其他材料后，请切回原表重新检查。';
            if (pasted && plans.has(pasted)) {
                hint.textContent += '文本框保留整表。修改原文会清除分批，离开网页前请先下载粘贴原文。';
            }
            container.append(hint);
        }
    }

    return {
        render,
        currentPaste: () => pasted,
        partialPaste: () => plans.get(pasted)?.index >= 0,
        original: file => texts.get(plans.get(file)?.source ?? file),
        preparePaste(text, format) {
            if (pasted) return;
            pasted = new File([text], '粘贴表格.' + format, {type: 'text/plain'});
            texts.set(pasted, text);
        },
        resetPaste(files, file = null) {
            if (pasted === file) return;
            pasted = file;
            render(files);
        },
        offer(plan, request, files, error) {
            const sent = request.getAll('file');
            if (pasted !== request.get('paste_table')) return;
            const source = inputs(files)[plan.file - 1];
            if (!source || sent.length !== files.length || sent.some((file, i) => file !== files[i])) return;
            plans.set(source, {...plan, source, index: -1});
            render(files);
            const button = document.createElement('button');
            button.type = 'button';
            button.className = 'editor-button';
            button.textContent = '查看建议的 ' + plan.groups.length + ' 批记录';
            button.onclick = () => container.querySelector('select[data-file="' + plan.file + '"]')?.focus();
            error.append(document.createElement('br'), button);
        },
        append(body, files) {
            const parts = [];
            if (pasted) body.set('paste_table', pasted);
            inputs(files).forEach((file, i) => {
                const plan = plans.get(file);
                if (plan && plan.index >= 0) {
                    const {line, multiple_answers} = plan.groups[plan.index];
                    parts.push({file: i + 1, line, header: !!plan.header, companion_key: plan.companion_key,
                        multiple_answers: multiple_answers && [...multiple_answers, ...(plan.companion_answers || [])]});
                }
            });
            if (parts.length) body.set('table_parts', JSON.stringify(parts));
        }
    };
}
