// 与 parse_pasted_table 共用表头。双引号内的换行和分隔符属于同一单元格。
function pasteClozeScope(text, start, end, headers, format) {
    let offset = text.match(/^\ufeff*/)[0].length;
    const lines = text.slice(offset).split('\n');
    const first = lines.find(row => row.trim()) || '';
    const isHeader = (row, separator) => headers.has(row.split(separator)
        .map(s => s.trim().replace(/^"+|"+$/g, '').toLowerCase()).join(','));
    if (format === 'auto') {
        const questionFirst = /^(?:问题?|Q(?:uestion)?)\s*[:：]/i.test(first.trim()) && !first.includes('\t');
        // CSV 表头前可能有只含分隔符、空白和引号的行，跨行单元格仍要共用填空编号。
        const csvFirst = lines.find(row => /[^\s",]/.test(row)) || '';
        if (!csvFirst.includes('\t') && isHeader(csvFirst, ',')) format = 'csv';
        else if (first.trim().includes('\t') || (text.includes('\t') && (first.startsWith('"') || questionFirst
            || lines.some(row => row.includes('\t') && isHeader(row, '\t'))))) format = 'tsv';
    }
    if (format !== 'csv' && format !== 'tsv') {
        offset = start;
        while (offset > 0 && !plainLineBreak.test(text[offset - 1])) offset--;
        return {offset, line: text.slice(offset).split(plainLineBreak, 1)[0]};
    }

    const separator = format === 'csv' ? ',' : '\t';
    let quoted = false;
    for (let i = offset; i <= text.length; i++) {
        if (text[i] === '"' && (quoted || i === offset)) {
            if (quoted && text[i + 1] === '"') {
                if (start === i + 1 || end === i + 1) return null;
                i++;
            } else quoted = !quoted;
            continue;
        }
        if (i < text.length && (quoted || (text[i] !== separator && text[i] !== '\n'))) continue;
        if (start < i) {
            const wrapped = text[offset] === '"';
            if (wrapped) offset++;
            const limit = wrapped ? i - 1 : i;
            if (quoted || start < offset || end > limit) return null;
            return {offset, line: text.slice(offset, limit)};
        }
        offset = i + 1;
    }
    return null;
}

function clozeMarkers() {
    return /\{\{c([1-9]\d{0,2})::((?:(?!\{\{|\}\})[\s\S])+?)\}\}/g;
}

// 只比较编辑器已展示的旧稿原文，不推断评分归属，也不改动题面。
function createClozeDiff(field, panel) {
    const summary = panel.querySelector('summary');
    const [group, occurrence] = panel.querySelectorAll('select');
    const [before, after] = panel.querySelectorAll('dd');
    const locate = panel.querySelector('button');
    let old, current;

    function collect(text) {
        const groups = new Map();
        for (const match of text.matchAll(clozeMarkers())) {
            const number = match[1];
            if (!groups.has(number)) groups.set(number, []);
            const answer = match[2].split('::', 1)[0];
            groups.get(number).push({answer, start: match.index + ('{{c' + number + '::').length});
        }
        return groups;
    }
    function reset(text, open = false) {
        old = text ? collect(text) : null;
        current = null;
        panel.hidden = true;
        panel.open = open;
        group.replaceChildren();
        occurrence.replaceChildren();
        before.textContent = after.textContent = summary.textContent = '';
    }
    function display() {
        const i = occurrence.selectedIndex;
        const item = current.get(group.value)?.[i];
        before.textContent = old.get(group.value)?.[i]?.answer ?? '（无此空）';
        after.textContent = item?.answer ?? '（无此空）';
        locate.disabled = field.disabled || !item;
    }
    // 输入时通常只有答案文字变化，不为每个按键重建长列表。
    function updateOptions(select, rows) {
        const options = select.options;
        if (options.length === rows.length && rows.every(([label, value], i) =>
            options[i].value === value && options[i].label === label)) return;
        select.replaceChildren(...rows.map(([label, value]) => new Option(label, value)));
    }
    function showGroup(keep = -1) {
        const a = old.get(group.value) ?? [], b = current.get(group.value) ?? [];
        const count = Math.max(a.length, b.length);
        occurrence.hidden = count === 1;
        const options = [];
        let first = -1;
        for (let i = 0; i < count; i++) {
            const changed = a[i]?.answer !== b[i]?.answer;
            if (changed && first < 0) first = i;
            options.push(['第 ' + (i + 1) + ' 处' + (changed ? ' · 有变化' : ''), String(i)]);
        }
        updateOptions(occurrence, options);
        occurrence.selectedIndex = keep >= 0 && keep < count ? keep : Math.max(0, first);
        display();
    }
    function refresh() {
        if (!old?.size) return;
        current = collect(field.value);
        const numbers = new Set([...old.keys(), ...current.keys()]);
        const first = old.keys().next().value;
        panel.hidden = numbers.size === 1 && old.get(first).length === 1 && current.get(first)?.length === 1;
        if (panel.hidden) return;
        const selected = group.value;
        const changed = [], same = [];
        for (const n of [...numbers].sort((a, b) => a - b)) {
            const a = old.get(n) ?? [], b = current.get(n) ?? [];
            const diff = a.length !== b.length || a.some((item, i) => item.answer !== b[i].answer);
            const count = Math.max(a.length, b.length);
            const label = 'c' + n + (count > 1 ? ' · ' + count + ' 处' : '') + (diff ? ' · 有变化' : ' · 相同');
            (diff ? changed : same).push([label, n]);
        }
        summary.textContent = '逐空核对 · ' + changed.length + ' / ' + numbers.size + ' 组有变化';
        updateOptions(group, changed.concat(same));
        if (numbers.has(selected) && group.value !== selected) group.value = selected;
        showGroup(group.value === selected ? occurrence.selectedIndex : -1);
    }
    group.onchange = () => showGroup();
    occurrence.onchange = display;
    locate.onclick = () => {
        const item = current?.get(group.value)?.[occurrence.selectedIndex];
        if (!item || field.disabled) return;
        field.focus();
        field.setSelectionRange(item.start, item.start + item.answer.length);
        field.scrollIntoView({block: 'center'});
    };
    return {refresh, reset};
}

// 选词和编号核对共用读数规则，只有选词时会忽略多字母单词的大小写。
const clozeAnswerKey = (() => {
    const field = document.getElementById('sourceText');
    const printedUnits = JSON.parse(field.dataset.printedUnits || '{}');
    const measurement = field.dataset.measurement && new RegExp('^' + field.dataset.measurement + '$', 'i');
    const scientific = field.dataset.scientific && new RegExp('^' + field.dataset.scientific + '$', 'i');
    const compoundPower = field.dataset.compoundPower && new RegExp('^' + field.dataset.compoundPower + '$');
    const compoundMeasurement = field.dataset.extraUnit
        && new RegExp('^(' + field.dataset.reading + ') ?(' + field.dataset.extraUnit + ')$');
    const unit = field.dataset.unit && new RegExp('^(?:' + field.dataset.unit + ')$', 'i');
    const numeric = field.dataset.reading && new RegExp('^' + field.dataset.reading + '$');
    const strict = new RegExp('^(?:' + field.dataset.strictUnit + ')$');
    const similar = new RegExp(strict.source, 'i');
    const modelCode = field.dataset.modelCode && new RegExp('^' + field.dataset.modelCode + '$', 'i');
    const compoundUnit = field.dataset.extraUnit
        && new RegExp('^(?:(' + field.dataset.reading + ') ?)?(' + field.dataset.extraUnit + ')$', 'i');
    // 与服务端保持一致。pC 是电荷单位，PC 和 pc 仍按普通文字处理。
    function match(pattern, plain, group) {
        const hit = pattern && pattern.exec(plain);
        return hit && (!hit[group] || !similar.test(hit[group]) || strict.test(hit[group])) ? hit : null;
    }
    return function (value, readingOnly = false, paired = false) {
        // 与补挖重复词共用行内空白规则。原文和大小写不同的单字母保持不变。
        const plain = value.replace(/[\u00ad\u061c\u200b\u200e\u200f\u202a-\u202e\u2060\u2066-\u2069\ufeff]/g, '').trim().normalize('NFC')
            .replace(/[\uff01-\uff5e\ufb00-\ufb06]/g, c => c.normalize('NFKC'))
            .replace(/([A-Za-z])([’‐‑])(?=[A-Za-z])/g, (_, letter, mark) => letter + (mark === '’' ? "'" : '-'))
            .replace(/[\u3380-\u33ff]/g, c => printedUnits[c] || c)
            .replace(/[∕⁄]/g, '/')
            .replace(/[ \t\u00a0\u1680\u2000-\u200a\u202f\u205f\u3000]+/g, ' ');
        // 选词和核对编号时都比较完整的标称值和容差。右边必须是无符号且有单位的读数。
        if (plain.indexOf('±') > 0) {
            const [left, right, extra] = plain.split('±');
            const margin = right.trimStart();
            if (extra === undefined && /^[0-9]/.test(margin)
                    && (match(measurement, margin, 2) || match(scientific, margin, 3)?.[3]
                        || (readingOnly && (compoundMeasurement?.test(margin) || compoundPower?.test(margin))))) {
                const nominal = clozeAnswerKey(left, true, readingOnly);
                if (nominal) return nominal + '±' + clozeAnswerKey(margin, true, readingOnly);
            }
        }
        const reading = match(measurement, plain, 2) || (paired && compoundMeasurement?.exec(plain));
        const power = match(scientific, plain, 3) || (readingOnly && compoundPower?.exec(plain));
        if (power || reading || (!readingOnly && match(unit, plain, 0))) {
            const symbol = (power ? power[3] || '' : reading ? reading[2] : plain).replaceAll(' ', '').replaceAll('µ', 'μ')
                .replace('℃', '°C').replace('℉', '°F').replace(/([WA])[·⋅∙](h)$/i, '$1$2').replace(/[⋅∙]/g, '·');
            if (power) {
                const base = power[1].replaceAll(' ', '').replace('−', '-').replace(/[xX]/, '×');
                const exponent = power[2].normalize('NFKC').replace('^', '').replaceAll(' ', '').replace('−', '-');
                return base + '^' + exponent + symbol;
            }
            return reading ? reading[1].replaceAll(' ', '').replace('−', '-') + symbol : symbol;
        }
        if (numeric?.test(plain)) return plain.replaceAll(' ', '').replace('−', '-');
        if (readingOnly) return null;
        if (compoundUnit?.test(plain)) return plain.replaceAll(' ', '').replace('−', '-').replace(/[⋅∙]/g, '·');
        const code = modelCode?.exec(plain);
        if (code) return code[1] + '-' + code[2];
        return Array.from(plain).length > 1 ? plain.toLowerCase() : plain;
    };
})();

// 比较答案的编号归属，整空移动和单独增减重复空不算换号。与 moved_cloze_answers 同步。
function movedClozeAnswers(before, after) {
    function groups(text) {
        const numbers = new Set(), answers = new Map();
        for (const [, number, content] of text.matchAll(clozeMarkers())) {
            // 与 Python 的 strip 一致，U+FEFF 只在核对排版差异时忽略。
            const text = content.split('::', 1)[0];
            const space = /[\p{White_Space}\x1c-\x1f]/u;
            let start = 0, end = text.length;
            while (start < end && space.test(text[start])) start++;
            while (start < end && space.test(text[end - 1])) end--;
            const answer = text.slice(start, end);
            numbers.add(number);
            if (!answers.has(answer)) answers.set(answer, new Set());
            answers.get(answer).add(number);
        }
        return {numbers, answers};
    }
    function comparable(answers, other, readings = false) {
        // 与 Python 的 _unique_forms 一致。只有能唯一还原原写法的词或读数才用统一写法。
        const keys = new Map(), counts = new Map();
        for (const answer of answers.keys()) {
            let key;
            if (readings) {
                const reading = clozeAnswerKey(answer, true);
                if (!reading) continue;
                key = '\0' + reading;
            } else {
                key = answer.replace(/[\u00ad\u200b\u2060\ufeff\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]/gu, '')
                    .replace(/[\s\x1c-\x1f\x85]+/gu, ' ').trim()
                    .replace(/[\uff10-\uff19\uff21-\uff3a\uff41-\uff5a\ufb00-\ufb06]/gu, c => c.normalize('NFKC'))
                    .replace(/([A-Za-z])([’‐‑])(?=[A-Za-z])/g, (_, c, mark) => c + (mark === '’' ? "'" : '-'))
                    .normalize('NFC');
                // 只在完整的大写短型号中核对连接符。数学负号和数字、字母的区别保留。
                key = key.replace(/^([A-Z]{2,6})[‐‑－–]((?=[A-Z0-9]{3})[A-Z]{0,4}[0-9]{2,6}[A-Z]{0,2})$/, '$1-$2');
                // 与 _LAYOUT_QUANTITY 对齐，仅在完整读数中核对符号和间距。
                const quantity = key.replace(/[−－]/g, '-').replace(/＋/g, '+').replace(/／/g, '/').replace(/[⋅∙]/g, '·').replace(/．/g, '.');
                if (/^(?:[+±-] ?)?[0-9]+(?:[.,][0-9]+)? ?(?:°|mmol ?\/ ?L|mL ?\/ ?min|V ?\/ ?s|mWb|N ?· ?m)$/.test(quantity)) {
                    key = quantity.replace(/ /g, '');
                }
            }
            keys.set(answer, key);
            counts.set(key, (counts.get(key) || 0) + 1);
        }
        const result = new Map();
        for (const [answer, numbers] of answers) {
            const key = keys.get(answer);
            const distinct = other.has(answer) && other.has(key);
            result.set(key && counts.get(key) === 1 && !distinct ? key : answer, numbers);
        }
        return result;
    }
    const old = groups(before), next = groups(after);
    const lost = (a, b) => Array.from(a).some(n => !b.has(n));
    // 缺号或多出编号仍由服务端给出完整标记的校验提示。
    if (old.numbers.size !== next.numbers.size || lost(old.numbers, next.numbers)) return false;
    function moved(a, b) {
        for (const [answer, numbers] of a) {
            const current = b.get(answer);
            if (current && lost(numbers, current) && lost(current, numbers)) return true;
        }
        return false;
    }
    const a = old.answers, b = next.answers;
    return moved(a, b) || moved(comparable(a, b), comparable(b, a))
        || moved(comparable(a, b, true), comparable(b, a, true));
}

// 选区和替换都在本地完成。生成和保存时仍由后端校验完整题面。
function attachClozeTools(field, tools, {send, pasteFormat, onChecking, canCorrect}) {
    const select = tools.querySelector('select');
    const headers = new Set(JSON.parse(field.dataset.tableHeaders || '[]'));
    const same = tools.querySelector('[data-same]');
    const undo = tools.querySelector('[data-undo]');
    const fill = tools.querySelector('[data-fill]');
    const hints = tools.querySelector('[data-hints]');
    const stop = tools.querySelector('[data-stop]');
    const status = tools.querySelector('[role=status]');
    let pending;
    const marker = clozeMarkers();

    function setPending(controller) {
        pending = controller;
        fill.disabled = hints.disabled = !!controller;
        stop.hidden = !controller;
        onChecking(!!controller);
    }

    function cancel() {
        if (!pending) return;
        pending.abort();
        setPending(null);
        status.textContent = '';
    }

    function reset() {
        cancel();
        if (fill) {
            hints.hidden = !Array.from(field.value.matchAll(marker)).some(m => m[2].includes('::'));
        }
        status.textContent = '';
        undo.hidden = true;
        undo.textContent = '撤销挖空';
        undo.onclick = null;
    }
    field.addEventListener('input', reset);

    function replace(start, end, text, mode) {
        field.focus();
        field.setRangeText(text, start, end, mode);
        field.dispatchEvent(new Event('input', {bubbles: true}));
    }

    function mark(reuse) {
        // 把焦点还给输入框，这样编号选错后仍可沿用同一个选区。
        const left = field.selectionStart, right = field.selectionEnd;
        field.focus();
        field.setSelectionRange(left, right);
        const text = field.value;
        const selected = text.slice(left, right);
        const word = selected.trim();
        if (!/[^\s\u00ad\u061c\u200b-\u200f\u202a-\u202e\u2060\u2066-\u2069\ufeff]/.test(word)) {
            return '请先在上方选中要隐藏的词。';
        }
        if (plainLineBreak.test(selected) || /[\t{}｛｝]|::/.test(selected)) {
            return '请选同一行内的文字，避开括号标记和双冒号。';
        }
        const start = left + selected.indexOf(word);
        const end = start + word.length;
        const scope = select ? {offset: 0, line: text} : pasteClozeScope(text, start, end, headers, pasteFormat.value);
        if (!scope) return '请选同一单元格内的文字，避开表格两端的引号。';
        const {offset, line} = scope;
        const blanks = Array.from(line.matchAll(marker));
        if (blanks.some(m => start < offset + m.index + m[0].length && end > offset + m.index)) {
            return '选区已在填空内，不能嵌套挖空。';
        }
        if (/\{\{|\}\}/.test(line.replace(marker, '')) || text[start - 1] === '{' || text[end] === '}') {
            return '请先检查本行已有的填空括号。';
        }

        let number = select?.value;
        if (reuse) {
            number = blanks.filter(m => offset + m.index < start).pop()?.[1];
            if (!number) return '请先在本行前面挖一个空。';
        } else if (!select) {
            // 同一个答案一起隐藏，避免另一处把答案提示出来。
            const key = clozeAnswerKey(word);
            const matching = new Set(blanks.filter(m => clozeAnswerKey(m[2].split('::', 1)[0]) === key).map(m => m[1]));
            if (matching.size > 1) return '相同答案已有多个编号，请先统一编号或点「与前一空同号」。';
            [number] = matching;
            if (!number) {
                const used = new Set(blanks.map(m => Number(m[1])));
                number = 1;
                while (used.has(number)) number++;
            }
        }
        if (!number || number > 500) return '填空编号范围为 1 到 500，请检查已有编号。';
        const marked = '{{c' + number + '::' + word + '}}';
        replace(start, end, marked, 'end');
        undo.hidden = false;
        undo.onclick = () => replace(start, start + marked.length, word, 'select');
        return '已标记 c' + number + '，同号一起隐藏。';
    }

    tools.querySelector('[data-mark]').onclick = () => { status.textContent = mark(false); };
    if (same) same.onclick = () => { status.textContent = mark(true); };
    async function correct(removeHints) {
        if (canCorrect && !canCorrect()) return;
        const original = field.value;
        const controller = new AbortController();
        setPending(controller);
        status.textContent = removeHints ? '正在检查提示…' : '正在检查重复词…';
        try {
            const url = removeHints ? '/editor/remove-hints' : '/editor/fill-repeats';
            const result = await send(url, {front: original}, controller.signal);
            const dialog = field.closest('dialog');
            if (controller.signal.aborted) return;
            if (!dialog.open || dialog.inert || field.disabled) {
                status.textContent = '';
                return;
            }
            let message = removeHints ? '没有包含同号答案的提示。' : '没有需要补挖的重复词。';
            if (result.count) {
                replace(0, original.length, result.front, 'start');
                undo.hidden = false;
                if (removeHints) undo.textContent = '撤销移除提示';
                undo.onclick = () => replace(0, result.front.length, original, 'start');
                message = (removeHints ? '已移除泄题提示 ' : '已按原编号补挖 ') + result.count + ' 处，请核对后应用。';
            }
            if (result.skipped) {
                message = (result.count ? message : '') + result.skipped + ' 处编号不明确，请手动选词挖空。';
            }
            status.textContent = message;
        } catch (error) {
            if (!controller.signal.aborted) status.textContent = error.message;
        } finally {
            if (pending === controller) setPending(null);
        }
    }
    if (fill) fill.onclick = () => correct(false);
    if (hints) hints.onclick = () => correct(true);
    if (stop) stop.onclick = () => { cancel(); field.focus(); };
    // 切换笔记后，撤销不能修改下一条。编辑已有笔记只可沿用原始编号。
    function show(note) {
        reset();
        select.replaceChildren();
        if (note.type !== 'cloze') return;
        const numbers = new Set(Array.from(note.front.matchAll(marker), m => Number(m[1])));
        for (const n of [...numbers].sort((a, b) => a - b)) select.add(new Option('c' + n, n));
    }
    return {show, cancel};
}
