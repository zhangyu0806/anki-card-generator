// textarea 已将 CR 和 CRLF 统一为 LF，其余正文换行符与 Python splitlines() 对齐。
const plainLineBreak = /[\n\v\f\x1c-\x1e\x85\u2028\u2029]/;

function pastedLength(value) {
    // textarea 已统一为 LF。与服务端一致，按码点计数，只忽略末尾空格和换行。
    let count = 0, used = 0;
    for (const char of value) {
        count++;
        if (char !== ' ' && char !== '\n') used = count;
    }
    return used;
}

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
            return true;
        },
        pending() {
            const value = field.value;
            return value !== submitted && value !== downloaded && !!value.trim();
        }
    };
}

// 只有用户主动分列才改动原文。先核对所有行，避免改到半途发现正文、缺答或填空。
function attachGlossary(field, format, replaceText) {
    const tools = document.getElementById('glossaryTools');
    const status = tools.querySelector('small');
    const hint = status.textContent;
    const label = /^(?:问题?|答|(?:参考|正确|标准)?答案|回答|Q(?:uestion)?|A(?:ns(?:wers?)?)?)\s*(?:\d+\s*)?[:：]/i;
    const extraLabel = /(?:问题?|答案?|回答|\b(?:Q(?:uestion)?|A(?:ns(?:wers?)?)?))\s*(?:\d+\s*)?[:：]/i;
    function pair(line, file) {
        if (/[\t{}｛｝]|[_＿]{3}/.test(line)) return;
        if (label.test(line)) {
            // 只接受明确的单行问答，防止把「问」当作正面，整道题当作答案。
            const parts = line.match(/^((?:问题?|Q(?:uestion)?)\s*[:：]([^?？]+[?？]))\s*((?:答|(?:参考|正确|标准)?答案|回答|A(?:ns(?:wers?)?)?)\s*[:：]\s*(\S.*))$/i);
            if (parts && !extraLabel.test(parts[2]) && !extraLabel.test(parts[4])) {
                // 原 TXT 中已能识别的问答按实际两面写入，保留既有标识。
                if (file) return {front: parts[2].trim(), back: parts[4], question: true};
                return {front: parts[1], back: parts[3], question: true};
            }
            return;
        }
        const at = line.search(/[:：]/);
        if (at <= 0) return;
        const front = line.slice(0, at).trim(), back = line.slice(at + 1).trim();
        if (!/\p{L}/u.test(front) || /[?？]/.test(front) || !back || /^[:：/\\]/.test(back)) return;
        return {front, back};
    }
    function likely(text) {
        const rows = text.slice(0, 4096).split(plainLineBreak, 12);
        const pairs = rows.map(row => pair(row.trim())).filter(Boolean);
        return pairs.length > 1 && pairs.some(item => !item.question);
    }
    const cell = value => value.includes('"') ? '"' + value.replaceAll('"', '""') + '"' : value;
    function tooLong(line) {
        return line.length > 100000 && (line.length > 200000 || pastedLength(line) > 100000);
    }
    function convert(rows, file = false) {
        let start = 0;
        for (const [i, raw] of rows.entries()) {
            if (file && tooLong(raw)) return {i, tooLong: true};
            const line = raw.trim();
            if (line) {
                const item = !raw.includes('\t') && !raw.includes('\0') && pair(line, file);
                if (!item) return {i, start};
                rows[i] = cell(item.front) + '\t' + cell(item.back);
            } else rows[i] = '';
            start += raw.length + 1;
        }
    }

    function update() {
        status.textContent = hint;
        tools.hidden = !['auto', 'text'].includes(format.value) || !likely(field.value);
    }
    field.addEventListener('input', update);
    format.addEventListener('change', update);
    tools.querySelector('button').onclick = () => {
        const rows = field.value.split(plainLineBreak);
        const bad = convert(rows);
        if (bad) {
            const {i, start} = bad;
            status.textContent = '第 ' + (i + 1) + ' 行无法分列，原文未改动。' + hint;
            field.focus();
            field.setSelectionRange(start, start + rows[i].length);
            scrollToPasteLine(field, start);
            return;
        }
        replaceText(rows.join('\n'), 'tsv', '撤销词表分列');
        field.focus();
    };

    // 普通附件只探测一次开头。未点击前不改输入，分批后仍能撤销整份词表。
    const probes = new WeakMap(), originals = new WeakMap();
    async function probe(file) {
        try {
            const bytes = await file.slice(0, 16384).arrayBuffer();
            const text = new TextDecoder('utf-8', {fatal: true}).decode(bytes, {stream: bytes.byteLength < file.size});
            return !text.includes('\t') && likely(text.replace(/\r\n?/g, '\n'));
        } catch { return false; }
    }

    // 分块解码，保留跨块的 UTF-8 字符、CRLF 和半行。完成整份校验后才替换附件。
    async function convertFile(file, button) {
        const decoder = new TextDecoder('utf-8', {fatal: true});
        const parts = [], size = 256 * 1024;
        let carry = '', lines = 0;
        for (let offset = 0; offset < file.size; offset += size) {
            const bytes = await file.slice(offset, offset + size).arrayBuffer();
            if (!button.isConnected) return;
            const more = offset + size < file.size;
            const text = carry + decoder.decode(bytes, {stream: more});
            const cr = more && text.endsWith('\r');
            const rows = (cr ? text.slice(0, -1) : text).replace(/\r\n?/g, '\n').split(plainLineBreak);
            carry = more ? rows.pop() + (cr ? '\r' : '') : '';
            const bad = convert(rows, true);
            if (bad || tooLong(carry)) {
                const row = lines + (bad?.i ?? rows.length) + 1;
                const reason = (!bad || bad.tooLong) ? '行超过 10 万字符，请拆开后重试。' : '行无法分列，原文件未改动。' + hint;
                return {error: '第 ' + row + ' ' + reason};
            }
            lines += rows.length;
            if (rows.length) parts.push(rows.join('\n') + (more ? '\n' : ''));
        }
        return {table: new File(parts, file.name.replace(/\.txt$/i, '.tsv'), {type: 'text/tab-separated-values'})};
    }

    async function offerFile(actions, file, replace, report) {
        const original = originals.get(file);
        if (!original) {
            if (!/\.txt$/i.test(file.name)) return;
            if (!probes.has(file)) probes.set(file, probe(file));
            if (!await probes.get(file) || !actions.isConnected) return;
        }
        const button = document.createElement('button');
        button.type = 'button';
        button.className = 'editor-button';
        button.textContent = original ? '撤销词表分列' : '按首个冒号分列';
        button.title = original ? '恢复整份原始 TXT' : hint;
        button.onclick = async () => {
            if (original) return replace(original);
            button.disabled = true;
            button.textContent = '分列中…';
            try {
                const result = await convertFile(file, button);
                if (!button.isConnected) return;
                if (result.error) return report('「' + file.name + '」' + result.error);
                originals.set(result.table, file);
                replace(result.table);
            } catch {
                if (button.isConnected) report('未能读取「' + file.name + '」，请确认文件可访问且为 UTF-8 文本。');
            } finally {
                button.disabled = false;
                button.textContent = '按首个冒号分列';
            }
        };
        actions.insertBefore(button, actions.querySelector('.file-remove'));
    }
    return {offerFile};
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
    // 多表按材料顺序依次取记录。用空文件保留其余位置，让同名子牌组仍按原顺序编号。
    const originals = new WeakMap();
    function jointFiles(plan, index) {
        if (index < 0) return plan.sources;
        const group = plan.groups[index];
        const files = plan.empty.slice();
        files[group.source - 1] = group.file;
        return files;
    }

    function current(plan, files) {
        if (!plan.joint) return true;
        const group = jointFiles(plan, plan.index);
        return group.length === files.length && group.every((file, i) => file === files[i]);
    }

    function normalizeFiles(files) {
        if (!files.some(file => originals.has(file))) return files;
        if (files.some(file => {
            const plan = plans.get(file);
            return plan?.joint && current(plan, files);
        })) return files;
        // 移除、增添或重排后只还原仍在列表的文件，不把移除的材料带回来。
        return files.map(file => originals.get(file) || file);
    }
    let pasted = null;
    const inputs = files => pasted ? [...files, pasted] : files;

    function render(files) {
        container.replaceChildren();
        inputs(files).forEach((file, i) => {
            const plan = plans.get(file);
            if (!plan || !current(plan, files)) return;
            const {groups, index} = plan;
            const label = document.createElement('label');
            label.className = 'option-label';
            const prefix = plan.joint ? '共 ' + plan.members.size + ' 份材料'
                : file === pasted ? (plan.questions ? '粘贴文本' : '粘贴表格') : '第 ' + (i + 1) + ' 份';
            const origin = plan.joint ? '原文件' : plan.questions ? '原文' : '原表';
            label.textContent = prefix + (plan.joint ? ' · 按文件和原行分批' : plan.questions ? ' · 按问答行分批' : ' · 按表格记录分批');
            const select = document.createElement('select');
            select.className = 'option-input';
            select.add(new Option(origin + ' · 请选择一批', '-1'));
            groups.forEach(({source, line, through}, n) => {
                const which = plan.joint ? '第 ' + source + ' 份 · ' : '';
                select.add(new Option((n + 1) + '/' + groups.length + ' 批 · ' + which + line + '–' + through + ' 行', String(n)));
            });
            select.value = String(index);
            select.dataset.file = String(i + 1);
            const position = container.querySelectorAll('select').length;
            select.onchange = () => {
                const next = Number(select.value);
                select.value = String(index);
                const input = files.slice();
                if (next < 0) input[i] = plan.source;
                else {
                    const group = groups[next];
                    if (!group.file) {
                        const source = plan.joint ? plan.sources[group.source - 1] : plan.source;
                        const header = plan.joint ? group.header : plan.header;
                        const parts = header ? [source.slice(...header)] : [];
                        parts.push(source.slice(group.start, group.end));
                        group.file = new File(parts, source.name, {type: source.type, lastModified: source.lastModified});
                        plans.set(group.file, {...plan, index: next});
                        if (plan.joint) originals.set(group.file, source);
                    }
                    input[i] = group.file;
                }
                if (file === pasted) {
                    pasted = input[i];
                    render(files);
                    changed();
                } else selectFiles(plan.joint ? jointFiles(plan, next) : input);
                container.querySelectorAll('select')[position]?.focus();
            };
            label.append(select);
            container.append(label);
            if (index >= 0) {
                const {line, through, chars, multiple_answers: conflicts} = groups[index];
                const detail = document.createElement('small');
                const which = plan.joint ? '本批取自第 ' + (i + 1) + ' 份「' + file.name + '」' : '已选' + origin;
                detail.textContent = which + '第 ' + line + '–' + through + ' 行，共 ' + chars + ' 字符。';
                if (conflicts === null) detail.textContent += origin + '太大，未完整核对跨批同题多答。请关闭答案修订。';
                else if (conflicts?.length) detail.textContent += '本批有 ' + conflicts.length
                    + ' 个题面跨批出现多个答案，不会按题面自动合并。';
                if (plan.companion_answers?.length) detail.textContent += origin + '与其他材料有 '
                    + plan.companion_answers.length + ' 个题面存在不同答案，不会按题面自动合并。';
                container.append(detail);
            }
        });
        container.hidden = !container.childElementCount;
        if (!container.hidden) {
            const hint = document.createElement('small');
            const plain = inputs(files).some(file => plans.get(file)?.questions);
            const joint = files.some(file => plans.get(file)?.joint && current(plans.get(file), files));
            hint.textContent = (joint ? '按完整问答行或表格记录拆分。' : plain ? '每行保留完整问答。' : '保留表头和完整记录。')
                + '分开提交的材料可能有同题时，请关闭答案修订。逐批保存卡包和累计对照，'
                + '确认导入成功再用这份对照继续。'
                + '变更其他材料后，请切回' + (joint ? '原文件' : plain ? '原文' : '原表') + '重新检查。';
            if (joint) {
                hint.textContent += '请按文件顺序取题，其他附件和粘贴内容每批都参与。增删或重排文件会切回保留的原文件。';
            }
            if (pasted && plans.has(pasted)) {
                hint.textContent += '文本框保留' + (plain ? '全文' : '整表') + '。修改原文会清除分批，离开网页前请先下载粘贴原文。';
            }
            container.append(hint);
        }
    }

    return {
        render, normalizeFiles,
        originalFile: file => originals.get(file) ?? plans.get(file)?.source ?? file,
        currentPaste: () => pasted,
        partialPaste: () => plans.get(pasted)?.index >= 0,
        original: file => texts.get(plans.get(file)?.source ?? file),
        preparePaste(text, format) {
            if (pasted) return;
            const name = format === 'txt' ? '粘贴文本.txt' : '粘贴表格.' + format;
            pasted = new File([text], name, {type: 'text/plain'});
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
            if (plan.joint) {
                plan.sources = sent;
                plan.members = new Set(plan.groups.map(group => group.source - 1));
                plan.empty = sent.map((file, i) => {
                    if (!plan.members.has(i)) return file;
                    plans.delete(file);
                    const blank = new File([], file.name, {type: file.type, lastModified: file.lastModified});
                    originals.set(blank, file);
                    return blank;
                });
            }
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
                    const group = plan.groups[plan.index];
                    const {line, multiple_answers, shared_prompts} = group;
                    if (plan.joint) {
                        plan.members.forEach(j => {
                            if (j !== i) parts.push({file: j + 1, line: 1, header: false,
                                inactive: true, multiple_answers: []});
                        });
                    }
                    parts.push({file: i + 1, line, header: !!(plan.joint ? group.header : plan.header), companion_key: plan.companion_key,
                        shared_prompts: shared_prompts && [...shared_prompts, ...(plan.companion_shared || [])],
                        multiple_answers: multiple_answers && [...multiple_answers, ...(plan.companion_answers || [])]});
                }
            });
            if (parts.length) body.set('table_parts', JSON.stringify(parts));
        }
    };
}
