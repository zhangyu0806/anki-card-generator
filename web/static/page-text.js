// 每份材料按 File 对象保存，避免同名、换序或移除后串页。提交前不改动已经生成的材料。
function createPageTexts(onChange, options, firstPage) {
    const saved = new WeakMap();
    // 已核对的方向随对应补录副本和本地 PDF 补录稿保存，不写入正文、卡包或编辑草稿。
    const appliedAngles = new WeakMap();

    function rotationFor(file, number) {
        return appliedAngles.get(saved.get(file))?.get(number) || 0;
    }
    // 跟随每一版补录副本，避免同名 PDF、取消编辑或恢复上次材料时串用缺页清单。
    const missingParts = new WeakMap();
    const serialized = new WeakMap();
    const backed = new WeakMap();
    const unfinished = new WeakMap();
    // 只挂在同一份 PDF 已应用的正文副本上。导出、制卡、恢复材料都不会读取候选文字。
    const comparisons = new WeakMap();
    const openers = new WeakMap();
    const byId = id => document.getElementById(id);
    const dialog = byId('pageTextDialog');
    const page = byId('pageTextNumber');
    const text = byId('pageTextValue');
    const list = byId('pageTextList');
    const targets = byId('pageTextTargets');
    const problems = byId('pageProblems');
    const movePanel = byId('movePageText'), moveTo = byId('moveToPage'), move = byId('movePage');
    const reviewPages = byId('reviewPages'), range = byId('reviewRange');
    const setRange = byId('setReviewRange'), resetRange = byId('resetReviewRange');
    const resumeReview = byId('resumeReview');
    const status = byId('pageTextStatus');
    const submit = byId('applyPageText'), advance = byId('nextPageText');
    const language = byId('ocrLanguage');
    const size = byId('ocrSize');
    const joinLines = byId('ocrJoinLines');
    const columns = byId('ocrColumns');
    const load = byId('loadOcr'), read = byId('readOcr'), stop = byId('stopOcr');
    const batch = byId('batchOcr'), layer = byId('loadPageText');
    const batchLayer = byId('batchPageText'), compareOcr = byId('compareOcr');
    const candidate = byId('ocrCandidate'), preview = byId('ocrPreview'), append = byId('appendOcr');
    const lineComparison = createPageComparison(byId('candidateLines'), byId('candidateDifference'));
    const backup = byId('exportPageText'), restoreFile = byId('importPageText');
    const fileInput = byId('pageTextFile');
    const draftParts = byId('pageDraftParts');
    let splitDraft;
    const differences = byId('draftDifferences');
    const finishReminder = byId('finishPageReminder');
    const check = byId('checkPageText'), result = byId('pageCheckResult');
    const checkPending = byId('checkPendingPages');
    const line = byId('pageCheckLine'), locate = byId('gotoPageLine');
    const fixMark = byId('fixAnswerMark'), undo = byId('undoAnswerMark');
    let needsLocation;
    let active, pending, controller, candidateInfo, excerpt;
    const rotation = byId('pageRotation');
    const original = createPageImage(dialog, () =>
        page.reportValidity() && {file: active.file, number: page.valueAsNumber}, rotation);

    // 窄屏上只滚动到另一处，不重新载图，也不改变图片内部的缩放、滚动和文字选区。
    byId('toPageText').onclick = () => {
        text.focus({preventScroll: true});
        byId('pageTextHeading').scrollIntoView({block: 'start'});
    };
    byId('toPageImage').onclick = () => {
        byId('pageImageViewport').focus({preventScroll: true});
        byId('pageImagePanel').scrollIntoView({block: 'start'});
    };

    function addOptions(body) {
        for (const [name, value] of Object.entries(options())) body.append(name, value);
    }

    async function requestPageJSON(url, body, signal) {
        // 页码和统计都正确时，页内的一个数字仍可能已经变了。沿用制卡请求的批次和字节校验。
        const key = body && globalThis.crypto?.getRandomValues ? newBatchKey() : null;
        const response = await fetch(url, {
            method: body ? 'POST' : 'GET', body, signal, cache: 'no-store', redirect: 'error',
            headers: key ? {'X-Anki-Batch': key} : {}
        });
        return {response, data: await readBatchJSON(response, key)};
    }

    function intactReadingPair(block) {
        // 损坏的检查结果不能把只供定位的 mA0、WO 或残缺小数变成补线操作。
        if (block.length !== 7 || block.some((row, i) => row.includes('\t') || (i % 2 ? row.trim() : !row.trim()))) return false;
        const [, , middle, , last, , key] = block;
        const unit = /^(?:[pnumkµμ]?C|[pnumkMµμ]?[AVW]|[pnumµμ]?F|[pnumkµμ]?H|[kmMG]?Hz|[mcduknµμ]?m[²³23]?)$/;
        const pair = middle.trim().split(/[、,，和与及或至]/);
        return pair.length === 2 && unit.test(pair[0].trim()) && unit.test(last.trim().replace(/[。．.]$/, ''))
            && /[:：]\s*[+−-]?[0-9]+(?:\.[0-9]+)? *[、;；] *[+−-]?[0-9]+(?:\.[0-9]+)?$/.test(key.trim());
    }

    function validCheck(report, value) {
        // 先核对整组再记入进度。缺少统计或行号越界时不能把漏题标为已通过。
        const dictionary = obj => !!obj && typeof obj === 'object' && !Array.isArray(obj);
        if (!Array.isArray(report?.warnings) || !report.warnings.every(s => typeof s === 'string' && s.trim())) return false;
        const {notes, cards, issues, symbols = {}, score_gaps: gaps = {}, split_blanks: blanks = {},
            measurement_gaps: measurements = {}, fragment_ranges: fragments = {}} = report;
        const rows = value.replace(/\r\n?/g, '\n').split(plainLineBreak);
        const total = rows.length;
        const line = n => Number.isSafeInteger(n) && n > 0 && n <= total;
        const lines = rows => Array.isArray(rows) && rows.length && rows.every(line);
        const valid = group => dictionary(group) && Object.entries(group).every(([label, rows]) => label.trim() && lines(rows));
        if (!valid(issues) || !valid(symbols) || !dictionary(gaps)
            || !Object.entries(gaps).every(([n, end]) => line(Number(n)) && line(end) && end > Number(n))
            || !dictionary(measurements) || !Object.entries(measurements).every(([n, end]) =>
                line(Number(n)) && line(end) && end === Number(n) + 4)
            || !dictionary(fragments) || !Object.entries(fragments).every(([n, end]) =>
                line(Number(n)) && line(end) && end >= Number(n) && end <= Number(n) + 2)
            || !dictionary(blanks) || !Object.entries(blanks).every(([n, group]) => line(Number(n))
                && line(group?.first) && [4, 6, 8].includes(Number(n) - group.first) && typeof group.fillable === 'boolean'
                && (group.readings === undefined || (group.readings === true
                    && (!group.fillable || intactReadingPair(rows.slice(group.first - 1, Number(n)))))))
            || ![report.choice_marks, report.blank_marks, report.word_marks].every(rows => rows === undefined || lines(rows))
            || report.word_marks?.some(n => n >= total)
            || (report.model_marks !== undefined && (!lines(report.model_marks)
                || report.model_marks.some(n => n + 2 > total || !partialModel(rows, n))))) return false;
        // 当前题型无效或单页超长时，服务端只返回警告，不作题量试算。
        if (notes === undefined && cards === undefined) return report.warnings.length > 0;
        return Number.isSafeInteger(notes) && notes >= 0 && Number.isSafeInteger(cards)
            && cards >= notes && (notes > 0 || cards === 0);
    }

    function needsReview(report) {
        return report && (report.warnings.length || Object.keys(report.issues).length || Object.keys(report.symbols || {}).length);
    }

    function issueState(n) {
        if (active.invalid.has(n)) return pending.has(n) ? '页码越界' : '';
        if (active.errors.has(n)) return '待重试';
        const report = active.checks.get(n);
        // 从整批报告返回时，已有文字也可能正是待校对的那一版。
        if (report === undefined && pending.has(n) && active.reported.has(n)) {
            return saved.get(active.file)?.get(n) === pending.get(n) ? active.reported.get(n) : '待复查';
        }
        // null 表示问题页已手改，原检查结果过期，尚未复查。
        if (report === null) return pending.has(n) ? '待复查' : '待补录';
        return needsReview(report) ? '待校对' : '';
    }

    function countText(report) {
        return report?.notes === undefined ? '' : report.notes + ' 条笔记 · ' + report.cards + ' 张 Anki 卡片';
    }

    function checkLines(report) {
        const messages = new Map();
        const issues = new Set(), symbols = new Set();
        for (const [group, rows] of [[report.issues, issues], [report.symbols || {}, symbols]]) {
            for (const [reason, numbers] of Object.entries(group)) {
                for (const n of numbers) {
                    rows.add(n);
                    messages.set(n, [...(messages.get(n) || []), reason]);
                }
            }
        }
        // 先定位会漏题的格式问题，再核对不影响题量的字符。
        const numbers = [...messages.keys()].sort((a, b) => Number(issues.has(b)) - Number(issues.has(a)) || a - b);
        return {messages, issues, symbols, numbers};
    }

    function renderCheck(followLine) {
        const report = active.checks.get(page.valueAsNumber);
        needsLocation = null;
        fixMark.hidden = true;
        result.hidden = !report;
        if (!report) return;
        const {messages, issues, symbols, numbers} = checkLines(report);
        result.classList.toggle('needs-review', !!needsReview(report));
        const count = report.notes === undefined ? '' : '本页 ' + countText(report);
        byId('pageCheckSummary').textContent = count + (issues.size ? ' · ' + issues.size + ' 行待核对' : '')
            + (symbols.size ? ' · ' + symbols.size + ' 行需核对字符' : '');
        line.replaceChildren(...numbers.map(n => new Option('第 ' + n + ' 行', String(n))));
        if (issues.has(followLine)) line.value = String(followLine);
        line.hidden = locate.hidden = !messages.size;
        line.onchange = () => {
            const reasons = messages.get(Number(line.value)) || [];
            byId('pageCheckMessage').textContent = [...report.warnings, ...reasons].join(' ');
            const candidate = answerMark();
            const symbolOnly = (candidate?.units || candidate?.fragment) && !issues.has(candidate.number);
            const rows = candidate?.prompt || symbolOnly ? symbols : issues;
            const mark = rows.has(Number(line.value)) && candidate;
            needsLocation = mark?.insert || mark?.gap ? mark : null;
            fixMark.hidden = !mark || !!needsLocation;
            if (mark?.fragment) {
                const range = mark.fragment === mark.end ? '本行' : '第 ' + mark.fragment + ' 至 ' + mark.end + ' 行';
                if (mark.fragment !== mark.number) {
                    for (const [reason, numbers] of Object.entries(report.symbols || {})) {
                        if (numbers.includes(mark.fragment)) byId('pageCheckMessage').textContent += ' ' + reason;
                    }
                }
                byId('pageCheckMessage').textContent += ' 点「定位原文」查看' + range
                    + '，对照原图手动补录。' + (mark.dot ? 'A. 也可能是选项，请先核对答标。' : '请确认题答是否对应。');
                return;
            }
            if (mark?.units) {
                byId('pageCheckMessage').textContent += ' 点「定位原文」对照原图，核实空位和答案。';
                fixMark.textContent = '确认是填空，补入 ' + mark.units + ' 处单位前的空格';
                return;
            }
            if (mark?.measurement) {
                const first = mark.measurement;
                byId('pageCheckMessage').textContent += ' 第 ' + first + ' 至 ' + (first + 4)
                    + ' 行可能是同一题。点「定位原文」对照原图上的横线、单位和数字。'
                    + (mark.dot ? 'A. 也可能是选项，请先确认它是答标。' : '');
                fixMark.textContent = mark.dot ? '确认有横线且 A. 是答标，补回横线并改为 A:' : '确认是同一道题，补回横线';
                return;
            }
            if (mark?.blankStart) {
                const range = '第 ' + mark.blankStart + ' 至 ' + mark.blankEnd + ' 行';
                if (mark.readings) {
                    if (!mark.locateOnly) {
                        byId('pageCheckMessage').textContent += ' ' + range + ' 可能是同一道读数题。'
                            + '点「定位原文」，对照原图确认两处横线、单位和答案顺序。';
                        fixMark.textContent = '确认同一道题有两处横线，补入下划线';
                        return;
                    }
                    byId('pageCheckMessage').textContent += ' ' + range + ' 可能是拆开的读数题。'
                        + '点「定位原文」查看整段，对照原图手动核对横线、单位末尾的 O 或 0、小数点和指数。';
                    return;
                }
                byId('pageCheckMessage').textContent = [...report.warnings, ...reasons,
                    range + ' 可能是拆开的填空题。点「定位原文」对照原图，' + (mark.locateOnly
                        ? '请手动核对空位、答标和答案个数。' : '核对空位、读数和分栏。')].join(' ');
                fixMark.textContent = '确认是同一道题，补入 ' + mark.count + ' 处下划线';
                return;
            }
            if (mark?.scoreEnd) {
                byId('pageCheckMessage').textContent += ' 点「定位原文」核对预填字母和选项，谨防串栏。';
                fixMark.textContent = '确认第 ' + mark.number + ' 至 ' + mark.scoreEnd + ' 行是同一题，合并分值并去掉空行';
                return;
            }
            if (mark?.model) {
                byId('pageCheckMessage').textContent += ' 点「定位原文」核实原图、型号和分栏。'
                    + '仅在两行属于同一题且标点原为答标时确认，型号内容不会改动。';
                fixMark.textContent = '确认第 ' + mark.number + '、' + (mark.number + 2)
                    + ' 行是同一题，去掉空行并补「' + mark.model + '」';
                return;
            }
            if (mark?.gap) {
                if (mark.selectedLine) {
                    for (const [reason, numbers] of Object.entries(report.symbols || {})) {
                        if (numbers.includes(mark.number)) byId('pageCheckMessage').textContent += ' ' + reason;
                    }
                }
                if (mark.footer) byId('pageCheckMessage').textContent += ' 请确认末行是页码，去掉空行会保留末行。';
                byId('pageCheckMessage').textContent += ' 点「定位原文」对照原图，确认两行属于同一题，谨防串栏。';
                fixMark.textContent = '确认第 ' + mark.number + '、' + (mark.number + 2) + ' 行是同一题，去掉空行';
                return;
            }
            if (mark?.word) {
                byId('pageCheckMessage').textContent += ' 点「定位原文」对照原图，先核对单词和标点。';
                fixMark.textContent = '确认第 ' + mark.number + '、' + (mark.number + 1) + ' 行是同一题，给下一行补「答：」';
                return;
            }
            if (mark?.insert) {
                byId('pageCheckMessage').textContent += ' 点「定位原文」核对问号后的文字。如果是答案，可补上「答：」。';
                fixMark.textContent = '确认第 ' + mark.number + ' 行问号后是答案，'
                    + (mark.before ? '将「' + mark.before.trim() + '」改为' : '补') + '「答：」';
                return;
            }
            if (mark) fixMark.textContent = (mark.missing ? '确认是答案后，将第 ' : '第 ') + mark.number + ' 行「' + mark.before.trim()
                + '」改为「' + mark.after + '」';
        };
        line.onchange();
    }

    // 只处理待核对的问答。数字开头的内容可能是小数，不主动改动。
    function damagedMark(tail, number, offset) {
        const match = /^(\s*)((?:参考|正确|标准)?答案|答)\s*[·．，,]\s*(?=[A-Za-z\u3400-\u9fff])/.exec(tail);
        if (match) return {number, start: offset + match[1].length, before: match[0].slice(match[1].length),
            after: match[2] + '：', label: '答标'};
    }

    function numberMark(question, following, n, offset) {
        const end = question.search(/[?？]/) + 1;
        if (!end || question.includes('___')) return;
        const tail = question.slice(end);
        const inline = !!tail.trim();
        const answer = inline ? tail : following;
        const zero = /^(\s*)([0０]([1-9１-９][0-9０-９]{0,3}))\s*[:：](?![0-9０-９]{2}(?![0-9０-９]))\s*\S/.exec(question);
        if (zero) {
            // 有相同的答号才提供修正。两个标记都可疑时只提示手工核对。
            const key = /^\s*A([0-9０-９]{1,4})\s*[:：]\s*\S/i.exec(answer);
            if (key && key[1].normalize('NFKC') === zero[3].normalize('NFKC')) {
                return {number: n, start: offset + zero[1].length, before: zero[2],
                    after: 'Q' + zero[3], label: '问标'};
            }
            return;
        }
        const q = /^(\s*)(Q[1Il|])\s*[:：]\s*\S/i.exec(question);
        const a = /^(\s*)(A[1Il|])\s*[:：]\s*\S/i.exec(answer);
        if (q && a && (q[2][1] === '1') !== (a[2][1] === '1')) {
            const first = q[2][1] !== '1';
            const item = first ? q : a;
            const start = first ? offset : offset + (inline ? end : question.length + 1);
            return {number: first || inline ? n : n + 1, start: start + item[1].length,
                before: item[2], after: item[2][0] + '1', label: '编号'};
        }
    }

    const damagedPrompt = /^(\s*)(问题?)\s*[·.．，,]\s*(?=[^\s0-9０-９?？:：.,．，])/;

    function shortChineseAnswer(value) {
        return /^[\u3400-\u9fff]{1,16}$/.test(value)
            && !/^(?:答|问|参考|正确|标准|解析|说明|选项|请选择|请判断)/.test(value);
    }

    // 仅在明确的英文问句旁提示。A. 可能是选择题，缺少答标字母的数字也留给人工核对。
    function englishAnswerMark(rows, n, offset) {
        const question = rows[n - 1];
        const prefix = /^\s*Q(?:uestion)?\s*[:：]\s*/i;
        const end = question.search(/[?？]/) + 1;
        if (!end || !prefix.test(question) || /[_＿]{3}/.test(question)
            || !question.slice(0, end - 1).replace(prefix, '').trim()) return;
        const tail = question.slice(end);
        const inline = !!tail.trim();
        if (inline && !/^\s/.test(tail)) return;  // 保留代码里的 ?:。
        const answer = inline ? tail : rows[n] || '';
        const mark = /^(\s*)((Ans(?:wers?)?)\s*[.．·•,，、]|[AＡ]•|[：:·])\s+(\S.*)$/i.exec(answer);
        if (!mark) return;
        const content = mark[4].trimEnd();
        // 只有明确的 A• 后面跟完整的小数与单位，才允许核对后只改标记。保留数字、小数点及间距。
        const reading = /^[AＡ]•$/.test(mark[2])
            && /^[+−-]?\d+\.\d+[ \t]*[pµμmMk]?(?:[AVFCΩWmg]|Hz|m\/s|°[CF])$/.test(content);
        if (!reading && !/^[a-z]{2,}(?:[ \t'-]+[a-z]{2,}){0,5}$/i.test(content)) return;
        const after = rows.slice(n + (inline ? 0 : 1)).find(row => row.trim());
        if (after && !prefix.test(after) && !/^\s*问题?\s*[:：]/.test(after)) return;
        if (n > 1 && /[?？]\s*$/.test(rows[n - 2])) return;
        return {number: inline ? n : n + 1, start: offset + (inline ? end : question.length + 1) + mark[1].length,
            before: mark[2], after: (mark[3] || 'A') + ':', label: '答标', missing: true};
    }

    // 中文答标后只剩空格，或短中文词义前出现顿号。只修正确认过的分隔符，不猜测数字或选项。
    function chineseAnswerMark(rows, n, offset) {
        const question = rows[n - 1];
        const prompt = /^\s*问题?\s*[:：]\s*/;
        const end = question.search(/[?？]/) + 1;
        if (!end || !prompt.test(question) || /[_＿]{3}/.test(question)
            || !question.slice(0, end - 1).replace(prompt, '').trim()) return;
        const tail = question.slice(end), inline = !!tail.trim();
        const answer = inline ? tail : rows[n] || '';
        const comma = /^(\s*)((?:(?:参考|正确|标准)?答案|答)\s*、)\s*(\S+)\s*$/.exec(answer);
        const mark = comma || /^(\s*)((?:参考|正确|标准)?答案|答)[ \t\u3000]+([A-Za-z0-9Ａ-Ｚａ-ｚ０-９]{1,32})\s*$/.exec(answer);
        if (!mark || (comma ? !shortChineseAnswer(mark[3]) : /^[A-H]+$/i.test(mark[3].normalize('NFKC')))) return;
        if (n > 1 && /[?？]\s*$/.test(rows[n - 2])) return;
        const after = rows.slice(n + (inline ? 0 : 1)).find(row => row.trim());
        if (after && !prompt.test(after) && !damagedPrompt.test(after)) return;
        return {number: inline ? n : n + 1, start: offset + (inline ? end : question.length + 1) + mark[1].length,
            before: mark[2], after: mark[2].replace(/\s*、$/, '') + '：', label: '答标', missing: true};
    }

    // 只接受本页已核实的页号和 PDF 总页数，不把分数、后续选项和附注当成页脚。
    function pageFooter(row) {
        if (!active.total || row.length > 48 || row.includes('\t')) return false;
        const label = row.trim().replace(/[０-９／　]/g, ch => ch.normalize('NFKC'));
        const match = /^(\d{1,9}) *\/ *(\d{1,9})$/.exec(label)
            || /^Page +(\d{1,9}) +of +(\d{1,9})$/i.exec(label)
            || /^第 *(\d{1,9}) *页 *共 *(\d{1,9}) *页$/.exec(label);
        return !!match && Number(match[1]) === page.valueAsNumber && Number(match[2]) === active.total;
    }

    // 按行识别用空行隔开可能的分栏。仅在定位后允许手动去掉单个空行，不越过分页或猜测配对顺序。
    function questionGap(rows, n, offset) {
        const question = rows[n - 1], answer = rows[n + 1];
        if (!answer || rows[n].trim() || /[_＿]{3}|\t|\{\{/.test(question)) return;
        const prompt = /^\s*(问题?|Q(?:uestion)?)\s*[:：]([^:：?？]+)[?？]\s*$/i.exec(question);
        if (!prompt || !prompt[2].trim()) return;
        const pattern = prompt[1].startsWith('问')
            ? /^\s*(?:(?:参考|正确|标准)?答案|答)\s*(?:[:：]|[·．，,](?=\s*[A-Za-z\u3400-\u9fff]))\s*(.+?)\s*$/
            : /^\s*A(?:nswer)?\s*[:：]\s*(.+?)\s*$/i;
        const value = pattern.exec(answer)?.[1];
        if (!value?.trim() || value.length > 64 || /[?？:：\t]|\{\{|[_＿]{3}/.test(value)
            || /^(?:[A-H][A-H、,， ]*$|[a-h][a-h、,， ]*$|[A-Ha-h][.．、)）])/.test(value.normalize('NFKC'))) return;
        const before = rows.slice(0, n - 1).reverse().find(row => row.trim());
        const following = rows.slice(n + 2);
        const after = following.find(row => row.trim());
        if (before && /[?？]\s*$/.test(before)) return;
        const footer = after && pageFooter(after) && following.filter(row => row.trim()).length === 1;
        if (after && !footer && !/^\s*(?:问题?|Q(?:uestion)?)\s*[:：]/i.test(after)) return;
        const end = offset + question.length;
        const gap = text.value.slice(end, end + rows[n].length + 2);
        if (!/^[\n\u2028][ \t　]*[\n\u2028]$/.test(gap)) return;
        return {number: n, start: end + 1, before: gap.slice(1), after: '', label: '空行',
            gap: true, footer, selectionStart: offset, selectionEnd: end + gap.length + answer.length};
    }

    // 服务器已试算，仍检查当前文字。只替换空行和残留的标点，不抄写或修正型号本身。
    function partialModel(rows, n) {
        const q = /^(问题?|Q(?:uestion)?) *[:：] *(?:(?:设备|产品|机器|仪器)?型号(?:是什么|是多少|为何)?|(?:what is (?:the )?)?model(?: number)?)[?？]$/i;
        const label = q.exec(rows[n - 1].trim());
        if (!label || !/^[ 　]*$/.test(rows[n])) return;
        const answer = /^([ 　]*)[:：.．·] +([A-Za-z0-9×.·。．一刁卜丨|型 -]{1,24})$/.exec(rows[n + 1]?.trimEnd());
        if (!answer || !/\d/.test(answer[2]) || /^[A-H] *[.．·]/i.test(answer[2])) return;
        return {indent: answer[1], label: label[1].startsWith('问') ? '答：' : 'A:'};
    }

    function modelGap(rows, n, offset) {
        const pair = partialModel(rows, n);
        if (!pair || !/[\n\u2028]/.test(text.value[offset + rows[n - 1].length])) return;
        const start = offset + rows[n - 1].length + 1;
        const answer = start + rows[n].length + 1;
        const before = text.value.slice(start, answer + pair.indent.length + 1);
        if (!/^[ 　]*[\n\u2028][ 　]*[:：.．·]$/.test(before)) return;
        return {number: n, start, before, after: pair.indent + pair.label, label: '答标', model: pair.label,
            gap: true, selectionStart: offset, selectionEnd: answer + rows[n + 1].length};
    }

    function scoreGap(rows, n, offset, end) {
        // 只改两处空行和题干末尾的换行。选中整道题供核对，撤销时还原间距。
        if (!Number.isInteger(end) || end < n + 4 || end > rows.length) return;
        const start = offset + rows[n - 1].length;
        const before = text.value.slice(start, start + rows[n].length + rows[n + 1].length + rows[n + 2].length + 4);
        if (!/^[\n\u2028][ \t　]*[\n\u2028][^\n\u2028]+[\n\u2028][ \t　]*[\n\u2028]$/.test(before)) return;
        return {number: n, start, before, after: ' ' + rows[n + 1] + before.slice(-1), label: '分值位置',
            gap: true, scoreEnd: end, selectionEnd: offset + rows.slice(n - 1, end).join('\n').length};
    }

    function splitBlanks(rows, n) {
        const groups = active.checks.get(page.valueAsNumber)?.split_blanks;
        if (!groups) return;
        for (const [key, group] of Object.entries(groups)) {
            const end = Number(key), first = group.first;
            if (n !== first && n !== end) continue;
            const block = rows.slice(first - 1, end);
            if (block.length !== end - first + 1 || block.some((row, i) => i % 2 && row.trim())) return;
            const parts = block.filter((_, i) => !(i % 2)).map(s => s.trim());
            if (parts.some(s => !s)) return;
            const start = rows.slice(0, first - 1).reduce((sum, row) => sum + row.length + 1, 0);
            const selectionEnd = start + block.join('\n').length;
            const selection = {number: n, selectionStart: start, selectionEnd, gap: true, blankStart: first, blankEnd: end};
            if (group.readings) {
                if (!group.fillable || !intactReadingPair(block)) return {...selection, locateOnly: true, readings: true};
                // 仅在两段单位前补入空位，整行答标与数字原样保留。
                const after = block[0].trimEnd() + ' ___ ' + parts[1] + ' ___ ' + parts[2] + '\n' + block[6];
                return {...selection, start, before: text.value.slice(start, selectionEnd), after,
                    label: '填空', readings: true};
            }
            if (!parts.slice(1, -1).every(s => /^(?:and|or|to|[、,，和与及或至])$/i.test(s))) return;
            const before = text.value.slice(start, selectionEnd);
            // 只在逐行核对后由用户确认。修改和撤销均使用输入框内的原始片段。
            const after = parts.reduce((s, part) => s + (/^[.。?？,，、]/.test(part) ? ' ___' : ' ___ ') + part);
            return {...selection, start, before, after, label: '填空', count: parts.length - 1, locateOnly: !group.fillable};
        }
    }

    function measurementGap(rows, n) {
        const gaps = active.checks.get(page.valueAsNumber)?.measurement_gaps;
        if (!gaps) return;
        const first = gaps[n] ? n : n - 4;
        if (first < 1 || gaps[first] !== first + 4) return;
        const block = rows.slice(first - 1, first + 4);
        if (block.length !== 5 || block[1].trim() || block[3].trim()) return;
        const start = rows.slice(0, first - 1).reduce((sum, row) => sum + row.length + 1, 0);
        const selectionEnd = start + block.join('\n').length;
        const before = text.value.slice(start, selectionEnd);
        // 先框出整题。除空位和明示确认的答标外，保留原始数值、单位及相邻题号。
        const answer = block[4].replace(/^(\s*A)[.．](?= )/, '$1:');
        const after = block[0].trimEnd() + ' ___ ' + block[2].trim() + '\n' + answer;
        return {number: n, start, selectionStart: start, selectionEnd, before, after, gap: true,
            label: '填空', measurement: first, dot: answer !== block[4]};
    }

    function answerMark() {
        const n = Number(line.value);
        if (!n || line.hidden) return;
        const rows = text.value.split(plainLineBreak);
        const question = rows[n - 1] || '', following = rows[n] || '';
        if (question.includes('{{')) return;
        const blanks = splitBlanks(rows, n) || measurementGap(rows, n);
        if (blanks) return blanks;
        const offset = rows.slice(0, n - 1).reduce((sum, row) => sum + row.length + 1, 0);
        // 从孤立答行定位时仍按对应问句核查前后文，撤销也回到同一处。
        if (n >= 3 && !rows[n - 2].trim() && /^\s*(?:答案?|A(?:nswer)?)\s*[:：]/i.test(question)) {
            const gap = questionGap(rows, n - 2, offset - rows[n - 3].length - rows[n - 2].length - 2);
            if (gap) return {...gap, selectedLine: n};
        }
        if (active.checks.get(page.valueAsNumber)?.model_marks?.includes(n)) return modelGap(rows, n, offset);
        const fragments = active.checks.get(page.valueAsNumber)?.fragment_ranges;
        if (fragments) {
            const first = fragments[n] ? n : [n - 1, n - 2].find(i => fragments[i] === n);
            if (first) {
                const end = fragments[first];
                // 仍有明确冒号时可保留原有的去空行操作。疑似 A. 选项只定位，不代改。
                if (first === n && end === n + 2) {
                    const gap = questionGap(rows, n, offset);
                    if (gap) return gap;
                }
                const start = rows.slice(0, first - 1).reduce((sum, row) => sum + row.length + 1, 0);
                return {number: n, fragment: first, end, selectionStart: start, gap: true, locateOnly: true,
                    dot: /(?:^|[?？])\s*A[.．]/.test(rows[end - 1]),
                    selectionEnd: start + rows.slice(first - 1, end).join('\n').length};
            }
        }
        const end = active.checks.get(page.valueAsNumber)?.score_gaps?.[n];
        if (end) return scoreGap(rows, n, offset, end);
        const units = active.checks.get(page.valueAsNumber)?.unit_spaces?.[n];
        if (units) {
            // 只在原行下划线后插入空格。服务端仅返回核实过的数量，不传回答案。
            const after = question.replace(/[_＿]{3,}(?=[A-Za-z])/g, '$& ');
            if (after.length - question.length !== units) return;
            return {number: n, start: offset, before: question, after, label: '单位间距', insert: true, units};
        }
        if (active.checks.get(page.valueAsNumber)?.word_marks?.includes(n)) {
            // 只在试算通过且原行仍是英文问句和短中文词义时，允许定位后手动补标。
            if (!/^[A-Za-z][A-Za-z'’ \t-]+[?？]$/.test(question.trim())
                || !/^[\u3400-\u9fff]{1,16}$/.test(following.trim())) return;
            const next = offset + question.length + 1;
            return {number: n, start: next + following.length - following.trimStart().length,
                before: '', after: '答：', label: '答标', insert: true, word: true, selectionEnd: next + following.length};
        }
        if (active.checks.get(page.valueAsNumber)?.blank_marks?.includes(n)) {
            // 只在试算通过后提示确认冒号，数字、单位和其余符号一律留给原页核对。
            const key = /((?:参考|正确|标准)?答案|答) *· */.exec(question);
            if (!key || !/[_＿]{3}/.test(question.slice(0, key.index))) return;
            return {number: n, start: offset + key.index, before: key[0], after: key[1] + '：',
                label: '答标', missing: true};
        }
        if (active.checks.get(page.valueAsNumber)?.choice_marks?.includes(n)) {
            // 仅针对整题试算已通过的行。不改动答案字母、选项或题干里的其他标点。
            const key = /((?:参考|正确|标准)?答案|答)\s*[·．，,]\s*(?=[A-HＡ-Ｈ][A-HＡ-Ｈ \t,，、]*[。.]?\s*$)/i.exec(question);
            if (key) return {number: n, start: offset + key.index, before: key[0], after: key[1] + '：', label: '答标'};
            const bare = /((?:参考|正确|标准)?答案)\s*(?=[A-HＡ-Ｈ][A-HＡ-Ｈ \t,，、]*[。.]?\s*$)/.exec(question);
            if (bare) return {number: n, start: offset + bare.index, before: bare[0], after: bare[1] + '：',
                label: '答标', missing: true};
            return;
        }
        const marked = numberMark(question, following, n, offset) || englishAnswerMark(rows, n, offset)
            || chineseAnswerMark(rows, n, offset) || questionGap(rows, n, offset);
        if (marked) return marked;
        const english = /^(\s*)(Q(?: ?[.．·]|['’]\.)) [A-Za-z]{2}/.exec(question);
        if (english && !/[_＿]{3}/.test(question) && question.match(/[?？]/g)?.length === 1) {
            const answer = question.split(/[?？]/)[1].trim() || following.trim();
            if (/^A(?:nswer)?\s*[:：]\s*\S/i.test(answer) && !answer.includes('{{')) {
                return {number: n, start: offset + english[1].length, before: english[2],
                    after: 'Q:', label: '问标', prompt: true};
            }
        }
        const prompt = /^\s*问题?\s*[:：]/;
        const prefix = damagedPrompt.exec(question);
        if (prefix && !question.includes('___') && question.match(/[?？]/g)?.length === 1) {
            const answer = question.split(/[?？]/)[1].trim() || following.trim();
            if (/^(?:(?:参考|正确|标准)?答案|答|[:：·])\s*\S/.test(answer)) {
                return {number: n, start: offset + prefix[1].length, before: prefix[0].slice(prefix[1].length),
                    after: prefix[2] + '：', label: '问标', prompt: true};
            }
        }
        if (!/[?？]\s*$/.test(question)) {
            const end = question.search(/[?？]/) + 1;
            const tail = question.slice(end);
            if (!end || question.includes('___') || /[?？]/.test(tail)) return;
            const missing = /^\s*([·:：]\s*)/.exec(tail)?.[1] || '';
            if (/[：:]/.test(tail) && !missing) return;
            const damaged = damagedMark(tail, n, offset + end);
            if (damaged) return damaged;
            // OCR 有时把整段答标漏掉。只允许定位后确认简短中文，不推断数字、选项和续行。
            const answer = tail.trimStart().slice(missing.length).trimEnd();
            if (!prompt.test(question) || !question.slice(0, end - 1).replace(prompt, '').trim()
                || !shortChineseAnswer(answer)) return;
            const after = rows.slice(n).find(row => row.trim());
            if (after && !prompt.test(after) && !damagedPrompt.test(after)) return;
            return {number: n, start: offset + end + tail.indexOf(answer) - missing.length, before: missing, after: '答：',
                label: '答标', insert: true};
        }
        const next = offset + question.length + 1;
        const match = damagedMark(following, n + 1, next);
        if (match) return match;

        // 识别可能只剩「· H20」「： 北京」。必须紧跟显式问句，且不处在选项或项目列表中。
        if (!prompt.test(question) || question.includes('___') || /[?？]|\{\{/.test(following)) return;
        const missing = /^(\s*)(?:[·:：]|答\s*['’])\s+(?![A-H](?:[\s.．、:：)）]|$))(?=[A-Za-z\u3400-\u9fff])/.exec(following)
            || /^(\s*)[·:：](?=\S)/.exec(following);
        if (!missing || question.match(/[?？]/g)?.length !== 1) return;
        // 中文识别会把残留冒号与文字连写，例如「：北京」。仅对短中文答案提供逐行确认。
        if (!/\s$/.test(missing[0]) && !shortChineseAnswer(following.slice(missing[0].length).trimEnd())) return;
        const after = rows.slice(n + 1).find(row => row.trim());
        if (after && !prompt.test(after) && !damagedPrompt.test(after)) return;
        return {number: n + 1, start: next + missing[1].length, before: missing[0].slice(missing[1].length),
            after: '答：', label: '答标', missing: true};
    }

    function changeMark(start, before, after, followLine) {
        text.setRangeText(after, start, start + before.length, 'select');
        text.dispatchEvent(new Event('input'));
        scrollToPasteLine(text, start);
        if (!check.disabled) runChecks(false, followLine);
    }

    fixMark.onclick = () => {
        const mark = answerMark();
        if (!mark || mark.locateOnly || result.hidden || fixMark.hidden) return;
        // 同一行的问标和答标都可能读错。修正问标后先完成这一行，撤销仍按默认顺序检查。
        const changed = mark.blankStart || mark.measurement || mark.number;
        changeMark(mark.start, mark.before, mark.after, mark.prompt || mark.gap ? changed : undefined);
        offerUndo('撤销第 ' + (mark.word ? mark.number + 1 : changed) + ' 行' + mark.label + '修正',
            () => changeMark(mark.start, mark.after, mark.before));
    };

    locate.onclick = () => {
        const rows = text.value.split(plainLineBreak);
        const i = Number(line.value) - 1;
        if (i < 0 || i >= rows.length) return;
        const start = rows.slice(0, i).reduce((n, row) => n + row.length + 1, 0);
        text.focus();
        const target = (needsLocation?.selectedLine ?? needsLocation?.number) === i + 1 ? needsLocation : null;
        const first = target?.selectionStart ?? start;
        text.setSelectionRange(first, target?.selectionEnd ?? start + rows[i].length);
        scrollToPasteLine(text, first);
        if (target) fixMark.hidden = !!target.locateOnly;
    };

    function uncheckedPages() {
        if (!active) return [];
        const numbers = active.pages.length ? active.pages.map(([n]) => n) : [...pending.keys()].sort((a, b) => a - b);
        return numbers.filter(n => pending.has(n) && !active.checks.get(n));
    }

    check.onclick = () => runChecks(false);
    checkPending.onclick = () => runChecks(true);

    async function runChecks(multiple, followLine) {
        const numbers = multiple ? uncheckedPages() : [page.valueAsNumber];
        if (!checkPendingText(numbers)) return;
        const current = new AbortController();
        controller = current;
        updateActions();
        let checked = 0, flagged = 0, invalidPage;
        // 少量手改保留逐页进度。长稿分组，但仍按页独立检查，整组返回后才记录完成。
        const groupSize = numbers.length < 8 ? 1 : 32;
        try {
            while (checked < numbers.length) {
                const body = new FormData();
                addOptions(body);
                let end = checked, chars = 0;
                while (end < numbers.length && end - checked < groupSize) {
                    const value = multiple ? pending.get(numbers[end]) : text.value;
                    // 单页超限仍由单页检查给出提示。
                    const size = transcriptLength(value);
                    if (end > checked && chars + size > 100000) break;
                    body.append('text', value);
                    chars += size;
                    end++;
                }
                status.textContent = multiple ? '正在检查第 ' + numbers[checked] + ' 页，已完成 ' + checked + ' / ' + numbers.length
                    : '正在检查本页…';
                const grouped = end - checked > 1;
                const {response, data} = await requestPageJSON(grouped ? '/pdf/check-texts' : '/pdf/check-text',
                    body, current.signal);
                if (!response.ok) throw new Error();
                if (controller !== current) return;
                const reports = grouped ? data.checks : [data];
                if (!Array.isArray(reports) || reports.length !== end - checked) throw new Error();
                const invalid = reports.findIndex((r, i) =>
                    !validCheck(r, multiple ? pending.get(numbers[checked + i]) : text.value));
                if (invalid >= 0) {
                    invalidPage = numbers[checked + invalid];
                    throw new Error();
                }
                for (const report of reports) {
                    active.checks.set(numbers[checked], report);
                    if (needsReview(report)) flagged++;
                    checked++;
                }
                renderList(followLine);
            }
            status.textContent = multiple
                ? '本次检查 ' + checked + ' 页，其中 ' + flagged + ' 页待校对。请核对实际题面和答案。'
                : flagged ? '请核对本页提示。' : '检查完成，请核对实际题面和答案。';
        } catch {
            if (controller === current) status.textContent = multiple
                ? '第 ' + (invalidPage ?? numbers[checked]) + ' 页检查失败，已保留完成的检查，可继续检查剩余页。'
                : '本页检查失败，请重试。';
        } finally {
            if (controller === current) {
                controller = null;
                updateActions();
            }
        }
    }

    function remaining(fromLayer = false) {
        if (!active) return [];
        return active.pages.filter(([n, , kind]) => {
            if (pending.has(n) || kind === 'out_of_range' || kind === 'mixed') return false;
            // 不让扫描页上的页码或页眉抢先占用本该识别的位置。
            return kind === 'manual' || ['questions', 'unmatched'].includes(kind) === fromLayer;
        }).map(([n]) => n);
    }

    function recognitionSettings() {
        return [language.value || active?.pendingLanguage, size.value, columns.value, joinLines.checked].join('|');
    }

    // 仅对照明确列出的已填页。中止后用相同设置只补未完成的页，不覆盖其他稿件的待选差异。
    function comparisonPages(pages = active?.pages, settings = recognitionSettings()) {
        if (!language.value || !pages || pages.length < 2) return [];
        const pass = active.comparison;
        const same = pass?.settings === settings;
        if (active.differences.size && !same) return [];
        return pages.filter(([n]) => {
            if (!pending.has(n) || active.invalid.has(n) || active.differences.has(n)) return false;
            const prior = same && pass.done.get(n);
            return !prior || prior.text !== pending.get(n) || prior.angle !== (active.rotations.get(n) || 0);
        }).map(([n]) => n);
    }

    language.onchange = size.onchange = columns.onchange = joinLines.onchange = () => {
        active.manualSettings = true;
        updateActions();
    };

    function updateActions() {
        const busy = !!controller;
        stop.hidden = !busy;
        byId('cancelPageText').disabled = busy;
        layer.disabled = busy || !candidate.hidden || !page.validity.valid;
        range.disabled = setRange.disabled = resetRange.disabled = busy || !candidate.hidden;
        move.disabled = moveTo.disabled = busy || !candidate.hidden;
        rotation.disabled = layer.disabled;
        load.hidden = language.options.length > 0 || busy || !candidate.hidden;
        size.hidden = byId('ocrSizeHint').hidden = language.hidden = !language.options.length;
        joinLines.parentElement.hidden = language.hidden;
        joinLines.disabled = columns.disabled = size.disabled = language.disabled = busy || !candidate.hidden;
        if (excerpt && (excerpt.settings !== recognitionSettings() || excerpt.angle !== rotation.value)) {
            excerpt = null;
        }
        read.textContent = excerpt ? '继续从识别稿补题' : '识别此页';
        read.hidden = language.hidden || busy || !candidate.hidden;
        read.disabled = !page.validity.valid || !language.value;
        const next = otherReview();
        resumeReview.hidden = !next || busy || !candidate.hidden;
        if (next) resumeReview.textContent = next.label;
        const count = remaining().length;
        batch.hidden = read.hidden || !count || active.pages.length < 2;
        const changedRange = range.value.trim() !== (active?.listedRange || '');
        batch.disabled = read.disabled || changedRange;
        batch.textContent = '批量识别 ' + count + ' 页';
        byId('batchOcrHint').hidden = batch.hidden;
        byId('rotationWarning').hidden = !active?.run?.checkDirections;
        const filled = comparisonPages().length;
        compareOcr.hidden = byId('compareOcrHint').hidden = read.hidden || !filled;
        compareOcr.disabled = batch.disabled;
        const restarting = next && next.target === active.comparison;
        compareOcr.textContent = restarting ? '改为对照 ' + filled + ' 页（当前列表）'
            : '重新识别并对照 ' + filled + ' 页';
        const nativeCount = remaining(true).length;
        batchLayer.hidden = byId('batchPageHint').hidden = !nativeCount || active.pages.length < 2;
        batchLayer.disabled = layer.disabled || changedRange;
        batchLayer.textContent = '批量载入原文 ' + nativeCount + ' 页';
        backup.disabled = restoreFile.disabled = busy || !candidate.hidden;
        differences.disabled = busy || !candidate.hidden;
        finishReminder.hidden = busy || !candidate.hidden || !active?.reminders.has(page.valueAsNumber);
        fixMark.disabled = undo.disabled = busy || !candidate.hidden;
        check.disabled = busy || !candidate.hidden || !text.value.trim();
        const unchecked = uncheckedPages().length;
        checkPending.hidden = !unchecked || (active?.pages.length || pending?.size || 0) < 2;
        checkPending.disabled = busy || !candidate.hidden || range.value.trim() !== (active?.listedRange || '');
        checkPending.textContent = '检查' + (active?.pages.length ? '列表内' : '') + '剩余补录 ' + unchecked + ' 页';
        advance.disabled = submit.disabled = busy || !candidate.hidden || !page.validity.valid;
    }

    function resetOcr() {
        controller?.abort();
        controller = null;
        candidate.hidden = true;
        lineComparison.reset();
        candidateInfo = excerpt = null;
        byId('candidateCheck').textContent = '';
        preview.value = '';
        updateActions();
    }

    function offerUndo(label, action) {
        undo.textContent = label;
        undo.onclick = action;
        undo.hidden = false;
    }

    function resetUndo() {
        excerpt = null;
        undo.hidden = true;
        undo.onclick = null;
    }

    function useText(value, {report, source}) {
        text.value = value;
        text.dispatchEvent(new Event('input'));
        if (report) {
            active.checks.set(page.valueAsNumber, report);
            renderList();
            updateActions();
        }
        status.textContent = needsReview(report) ? source + '有待核对的内容，请检查下方提示。'
            : '已填入' + source + '，请核对题号、换行和答案后再应用。';
        text.focus();
    }

    function showCandidate(value, source, report, {fromList = false, fromOcr = false, resume}) {
        preview.value = value;
        const current = active.checks.get(page.valueAsNumber);
        const checks = report && checkLines(report);
        lineComparison.show(text.value, preview.value, checks);
        candidateInfo = {source, report, fromList, tracked: resume?.tracked};
        byId('useOcr').hidden = !!resume;
        append.hidden = !fromOcr || !text.value.trim();
        candidate.querySelector('label').textContent = source + '，尚未替换本页文字';
        const count = countText(report);
        const fewer = current?.notes > report?.notes ? '比本页少 ' + (current.notes - report.notes) + ' 条笔记'
            : current?.cards > report?.cards ? '比本页少 ' + (current.cards - report.cards) + ' 张卡片' : '';
        byId('candidateCheck').textContent = [count && '新稿试算 ' + count,
            fewer && fewer + '，请核对是否漏题',
            checks?.issues.size && checks.issues.size + ' 行待核对',
            checks?.symbols.size && checks.symbols.size + ' 行需核对字符',
            report?.warnings?.join(' ')].filter(Boolean).join(' · ');
        const empty = fromList && !pending.has(page.valueAsNumber);
        byId('keepPageText').textContent = empty ? '保留空白' : '保留原文';
        byId('useOcr').textContent = empty ? '填入' + source : '用' + source + '替换';
        candidate.hidden = false;
        status.textContent = empty ? '本页目前没有补录。请核对原页，确认要填入这份' + source + '，或保留空白。'
            : append.hidden ? '请选择保留原文或用' + source + '替换本页文字。'
            : '可在识别稿中选中漏题补到页末，也可保留原文或整页替换。';
        updateActions();
        if (resume) {
            status.textContent = '请选中下一段要补入的题目和答案。已补入的内容会保留。';
            preview.setSelectionRange(resume.end, resume.end);
            preview.focus();
        } else {
            byId('keepPageText').focus();
        }
    }

    async function requestPage(body, fromLayer = false) {
        const current = new AbortController();
        controller = current;
        updateActions();
        const source = fromLayer ? '原页文字' : '识别稿';
        const url = fromLayer ? '/pdf/page-text' : body ? '/ocr/page' : '/ocr/languages';
        status.textContent = fromLayer ? '正在读取第 ' + page.value + ' 页文字层…'
            : body ? '正在本机识别第 ' + page.value + ' 页…' : '正在读取本机识别语言…';
        try {
            const {response, data} = await requestPageJSON(url, body, current.signal);
            if (controller !== current) return;
            if (!response.ok) {
                status.textContent = data.error || '读取失败，请重试或手动补录。';
            } else if (!body) {
                const options = data.languages.map(tag => new Option(tag, tag));
                language.replaceChildren(...options);
                const preferred = active.pendingLanguage;
                active.pendingLanguage = null;
                language.value = preferred || data.languages.find(tag => /^zh-/i.test(tag)) || data.languages[0];
                status.textContent = preferred ? languageHint(preferred) : '请选择与原文相符的识别语言。';
            } else if (!validPage({page: page.valueAsNumber, text: data.text})) {
                status.textContent = '没有读到有效的整页文字，已保留原稿。请重试或手动补录。';
            } else if (data.check !== undefined && !validCheck(data.check, data.text)) {
                status.textContent = '本页检查结果不完整，已保留原稿。请重试或手动补录。';
            } else if (text.value.trim() || (!fromLayer && active.mixed.has(page.valueAsNumber))) {
                showCandidate(data.text, source, data.check, {fromOcr: !fromLayer});
            } else {
                useText(data.text, {source, report: data.check});
                if (!fromLayer && data.check?.notes === 0) {
                    status.textContent = '本页试算 0 条笔记。请核对题型和标点，也可换个识别尺寸再点「识别此页」，保留原文对照新稿。';
                }
            }
        } catch {
            if (controller === current) status.textContent = '无法读取' + source + '，未收到可核对的结果。原稿已保留，请重试或手动补录。';
        } finally {
            if (controller === current) {
                controller = null;
                updateActions();
            }
        }
    }

    load.onclick = () => requestPage();
    function addRecognitionOptions(body) {
        body.append('language', language.value);
        body.append('max_edge', size.value);
        if (joinLines.checked) body.append('join_lines', '1');
    }

    layer.onclick = read.onclick = event => {
        if (!page.reportValidity()) return;
        const fromLayer = event.currentTarget === layer;
        if (!fromLayer && excerpt) {
            showCandidate(excerpt.value, '识别稿', excerpt.report, {fromOcr: true, resume: excerpt});
            return;
        }
        excerpt = null;
        const body = new FormData();
        body.append('file', active.file);
        body.append('page', String(page.valueAsNumber));
        body.append('columns', columns.value);
        if (!fromLayer) {
            addRecognitionOptions(body);
            body.append('rotation', rotation.value);
        }
        addOptions(body);
        requestPage(body, fromLayer);
    };
    stop.onclick = () => {
        resetOcr();
        status.textContent = '已停止等待，已保留 ' + pending.size + ' 页补录。';
    };
    byId('keepPageText').onclick = () => {
        if (candidateInfo?.fromList) finishComparison();
        resetOcr();
        status.textContent = pending.has(page.valueAsNumber) ? '已保留本页原文。' : '本页仍未补录。';
        text.focus();
    };
    byId('useOcr').onclick = append.onclick = event => {
        const adding = event.currentTarget === append;
        const n = page.valueAsNumber;
        const before = pending.get(n), report = active.checks.get(n);
        let replacement = preview.value;
        if (adding) {
            const part = preview.value.slice(preview.selectionStart, preview.selectionEnd);
            if (!transcriptLength(part)) {
                status.textContent = '请在识别稿中选中要补入的完整题目和答案。';
                preview.focus();
                return;
            }
            replacement = before + (before.endsWith('\n') || part.startsWith('\n') ? '' : '\n') + part;
            if (transcriptLength(replacement) > 100000) {
                status.textContent = '补入后本页超过 10 万字符，已保留原文。请缩小选区。';
                return;
            }
        }
        const comparison = candidateInfo.fromList && active.differences.get(n);
        const tracked = comparison?.ocr ? active.comparison.done.get(n) : candidateInfo.tracked;
        // 同一页分段补题只留一份临时识别稿。沿用批量稿时，核对它实际使用的设置。
        const more = adding && (preview.selectionStart > 0 || preview.selectionEnd < preview.value.length)
            && (!tracked || (active.comparison.settings === recognitionSettings()
                && tracked.angle === Number(rotation.value)));
        const next = more && {value: preview.value, report: candidateInfo.report, end: preview.selectionEnd,
            settings: recognitionSettings(), angle: rotation.value, tracked};
        const priorBackup = backed.get(active.file)?.get(n);
        if (tracked) tracked.text = replacement;
        if (comparison) {
            if (comparison.saved) markBackup(backed.get(active.file), n, {text: replacement, angle: comparison.angle});
            finishComparison();
        }
        // 两份单页试算都不能代表合并结果。追加后让用户按实际题型重新检查。
        useText(replacement, adding ? {source: '选中内容'} : candidateInfo);
        if (next) {
            excerpt = next;
            updateActions();
        }
        if (adding) status.textContent = next
            ? '已补到页末。可继续从识别稿补题，完成后请「检查本页」。'
            : '已补到页末。请核对位置和答案，再点「检查本页」。';
        // 程序写入 textarea 不会保留浏览器的撤销记录。只保留本页最近一次替换。
        if ((!before && !comparison) || before === replacement) return;
        const operation = !before ? ' 页填入' : adding ? ' 页追加' : ' 页整页替换';
        offerUndo('撤销第 ' + n + operation, () => {
            if (n !== page.valueAsNumber || pending.get(n) !== replacement) return resetUndo();
            resetUndo();
            if (before) pending.set(n, before);
            else pending.delete(n);
            text.value = before || '';
            if (report === undefined) active.checks.delete(n);
            else active.checks.set(n, report);
            if (tracked) tracked.text = before;
            if (comparison) {
                active.differences.set(n, comparison);
                renderDifferences();
            }
            if (priorBackup && priorBackup.text === before) markBackup(backed.get(active.file), n, priorBackup);
            renderList();
            updateActions();
            status.textContent = !before ? '已撤销第 ' + n + ' 页填入，待选稿仍在。'
                : '已恢复第 ' + n + (adding ? ' 页追加前的补录。' : ' 页替换前的补录。');
            text.focus();
        });
    };

    // 一份 PDF 只发送一次。网络分块可能落在 UTF-8 字符或某一页 JSON 的中间。
    async function* readPages(response, key) {
        if (!response.ok) {
            yield await readBatchJSON(response);
            return;
        }
        async function readRow(line) {
            const entry = JSON.parse(line);
            if (!key) return entry;
            if (entry?.batch !== key || typeof entry.data !== 'string') throw new Error();
            if (globalThis.crypto?.subtle && await sha256Hex(new TextEncoder().encode(entry.data)) !== entry.sha256) {
                throw new Error();
            }
            return JSON.parse(entry.data);
        }
        const reader = response.body.getReader();
        const decoder = new TextDecoder('utf-8', {fatal: true});
        let buffer = '';
        try {
            while (true) {
                const {value, done} = await reader.read();
                if (done) {
                    buffer += decoder.decode();
                    if (buffer.trim()) yield await readRow(buffer);
                    break;
                }
                // 先切分换行再解码，同一块中后页坏掉时，前面已收齐的页仍可保留。
                let start = 0;
                for (let end = value.indexOf(10); end >= 0; end = value.indexOf(10, start)) {
                    buffer += decoder.decode(value.subarray(start, end));
                    if (buffer.trim()) yield await readRow(buffer);
                    buffer = '';
                    start = end + 1;
                }
                buffer += decoder.decode(value.subarray(start), {stream: true});
            }
        } finally {
            reader.releaseLock();
        }
    }

    batch.onclick = batchLayer.onclick = compareOcr.onclick = async event => {
        const fromLayer = event.currentTarget === batchLayer;
        const comparing = event.currentTarget === compareOcr;
        const action = comparing ? '对照' : fromLayer ? '载入' : '识别';
        const numbers = comparing ? comparisonPages() : remaining(fromLayer);
        if (!numbers.length || controller) return;
        if (comparing) {
            resetUndo();
            const settings = recognitionSettings();
            if (active.comparison?.settings !== settings) active.comparison = {settings, done: new Map()};
            active.comparison.pages = active.pages;
            active.comparison.spec = active.listedRange || pageSpec(active.pages.map(([n]) => n));
        } else {
            // 手动列表沿用原范围。从整批报告开始时，只记下这次实际要求处理的页。
            const requested = new Set(numbers);
            active.run = active.listedRange ? {pages: active.pages, spec: active.listedRange}
                : {pages: active.pages.filter(([n]) => requested.has(n)), spec: pageSpec(numbers)};
            if (fromLayer) active.run.layout = columns.value;
            else active.run.settings = recognitionSettings();
        }
        const body = new FormData();
        body.append('file', active.file);
        body.append('pages', numbers.join(','));
        if (!fromLayer) {
            body.append('rotations', JSON.stringify(Object.fromEntries(numbers.filter(n => active.rotations.has(n))
                .map(n => [n, active.rotations.get(n)]))));
            addRecognitionOptions(body);
        }
        body.append('columns', columns.value);
        addOptions(body);
        const current = new AbortController();
        controller = current;
        updateActions();
        let count = 0;
        let flagged = 0;
        let showDifferences = false;
        const failed = [];
        // 每页立即保留。大量结果连续返回时，合并刷新整份页码列表，停止或结束时同步最后一批。
        let listTimer;
        function refreshList() {
            if (listTimer === undefined) return;
            clearTimeout(listTimer);
            listTimer = undefined;
            if (controller === current) renderList();
        }
        current.signal.addEventListener('abort', comparing ? renderDifferences : refreshList, {once: true});
        status.textContent = '正在本机' + action + ' ' + numbers.length + ' 页…';
        try {
            const url = fromLayer ? '/pdf/page-texts' : '/ocr/pages';
            const key = globalThis.crypto?.getRandomValues ? newBatchKey() : null;
            const response = await fetch(url, {
                method: 'POST', body, signal: current.signal, redirect: 'error', cache: 'no-store',
                headers: key ? {'X-Anki-Page-Batch': key} : {}
            });
            for await (const row of readPages(response, key)) {
                if (controller !== current) return;
                if (row.done && count === numbers.length) {
                    const retry = failed.length ? '未' + action + '第 ' + failed.join('、') + ' 页，可重试或手动补录。' : '';
                    if (comparing) {
                        showDifferences = !!active.differences.size;
                        const result = showDifferences ? '请在「' + differenceLabel() + '」逐页核对差异。'
                            : count > failed.length ? '已对照的页面未发现差异。' : '';
                        status.textContent = '已对照 ' + (count - failed.length) + ' 页，原文未改动。' + retry + result;
                        return;
                    }
                    const review = flagged ? '，其中 ' + flagged + ' 页待校对' : '';
                    status.textContent = '已填入 ' + (count - failed.length) + ' 页' + review + '，请逐页核对。' + retry;
                    return;
                }
                if (row.error && !row.page) {
                    status.textContent = row.error;
                    return;
                }
                if (row.page !== numbers[count] || !row.page) throw new Error();
                if (row.error) {
                    if (!comparing) active.errors.set(row.page, row.error);
                    failed.push(row.page);
                } else {
                    if (!validPage(row) || (row.check !== undefined && !validCheck(row.check, row.text))) throw new Error();
                    if (comparing) {
                        const before = pending.get(row.page);
                        active.comparison.done.set(row.page, {text: before, angle: active.rotations.get(row.page) || 0});
                        if (row.text !== before) {
                            active.reminders.delete(row.page);
                            active.differences.set(row.page, {text: row.text, check: row.check, ocr: true});
                        }
                    } else {
                        active.errors.delete(row.page);
                        if (row.check) active.checks.set(row.page, row.check);
                        if (needsReview(row.check)) flagged++;
                        pending.set(row.page, row.text);
                        if (page.valueAsNumber === row.page) text.value = row.text;
                    }
                }
                if (!comparing && listTimer === undefined) listTimer = setTimeout(refreshList, 100);
                status.textContent = '已处理 ' + (++count) + ' / ' + numbers.length + ' 页，未' + action + ' ' + failed.length + ' 页。';
            }
            throw new Error();
        } catch {
            if (controller === current) {
                current.abort();
                status.textContent = action + '中断，已保留成功的页，可再次' + action + '剩余页。';
            }
        } finally {
            refreshList();
            current.signal.removeEventListener('abort', comparing ? renderDifferences : refreshList);
            if (controller === current) {
                if (comparing) renderDifferences();
                controller = null;
                updateActions();
                if (showDifferences) differences.focus();
            }
        }
    };

    const draftFormat = 'anki-card-generator/pdf-text-v1';
    const maxDraft = 8 * 1024 * 1024;

    function validPage(row) {
        return Number.isInteger(row?.page) && row.page >= 1 && row.page <= 999999999 &&
            typeof row.text === 'string' && !invalidTranscriptRange(row.text) && /[^\s\x00-\x1f\x7f\x85]/u.test(row.text);
    }

    function invalidPageReason(row) {
        if (!Number.isSafeInteger(row?.page) || row.page < 1 || row.page > 999999999) throw new Error();
        const joined = typeof row.text === 'string' && invalidTranscriptRange(row.text)?.joinsDigits;
        const reason = joined ? '的数字间含有控制字符' : '没有有效的 UTF-8 正文';
        return '第 ' + row.page + ' 页' + reason + '。';
    }

    function checkPendingText(numbers = pending.keys()) {
        // 任一页损坏都会使整份稿无法重新读取。保留手工文字和未备份状态，定位后由用户修正。
        for (const n of numbers) {
            if (validPage({page: n, text: pending.get(n)})) continue;
            if (page.valueAsNumber !== n) {
                page.value = String(n);
                showPage();
            }
            const invalid = invalidTranscriptRange(text.value);
            text.focus();
            if (!invalid) {
                text.select();
                status.textContent = '第 ' + n + ' 页没有有效正文。请补全或清空这一页后重试。';
            } else {
                const {start, end} = invalid;
                const line = text.value.slice(0, start).split(plainLineBreak).length;
                text.setSelectionRange(start, end);
                scrollToPasteLine(text, start);
                status.textContent = '第 ' + n + ' 页第 ' + line
                    + ' 行含无法保存的字符。已选中该字符，请对照原文修正后重试。';
            }
            return false;
        }
        return true;
    }

    // 与 core.page_draft.read_progress 同步。完整行才解码，关窗时可能恰好写到汉字中间。
    async function readProgress(file, digest, current) {
        const decoder = new TextDecoder('utf-8', {fatal: true});
        const additions = new Map(), changed = new Set();
        let prior, reviewRanges, rotations, settings, tail = new Uint8Array();
        const block = 512 * 1024;
        for (let offset = 0; offset < file.size; offset += block) {
            const bytes = new Uint8Array(await file.slice(offset, offset + block).arrayBuffer());
            if (controller !== current) return;
            const data = new Uint8Array(tail.length + bytes.length);
            data.set(tail);
            data.set(bytes, tail.length);
            let start = 0;
            for (let end; (end = data.indexOf(10, start)) !== -1; start = end + 1) {
                if (end - start + 1 > (prior === undefined ? 1024 : maxDraft)) throw new Error();
                const row = JSON.parse(decoder.decode(data.subarray(start, end)));
                if (prior === undefined) {
                    if (row?.format !== 'anki-card-generator/ocr-progress-v1' ||
                        !Number.isSafeInteger(row.prior) || row.prior < 0) throw new Error();
                    if (row.pdf_sha256 !== digest) return {error: '识别进度与当前 PDF 不匹配，请选择原文件。'};
                    prior = row.prior;
                    reviewRanges = row.review_ranges;
                    // 进度首行可能放不下方向。只有显式的空数组才能确认整批正向。
                    if ('review_rotations' in row) rotations = sharedRotations(undefined, row.review_rotations);
                    if ('review_rotation' in row) {
                        rotations = !('review_rotations' in row) && [90, 180, 270].includes(row.review_rotation)
                            ? row.review_rotation : null;
                    }
                    settings = readSettings(row.review_settings);
                    continue;
                }
                // 一次重识别可替换原稿中的同一页，原稿或新增页内部不能有重复。
                if (!validPage(row)) return {error: '无法读取识别进度，' + invalidPageReason(row)};
                if (Object.keys(row).length !== 2 || (prior ? additions : changed).has(row.page)) throw new Error();
                if (prior) prior--;
                else changed.add(row.page);
                additions.set(row.page, row.text);
            }
            tail = data.subarray(start);
            if (tail.length > (prior === undefined ? 1024 : maxDraft)) throw new Error();
        }
        if (!changed.size) return {error: '进度中没有完整的新增页，请使用原稿。'};
        // 首行先于逐页识别写入，已经完成的页不再恢复旋转设置。
        if (Array.isArray(rotations)) rotations = rotations.filter(([n]) => !additions.has(n));
        return {additions, reviewRanges, rotations, settings, incomplete: !!tail.length};
    }

    function differenceLabel() {
        let ocr = false, draft = false;
        for (const row of active.differences.values()) {
            if (row.ocr) ocr = true;
            else draft = true;
        }
        return ocr && draft ? '对照待选稿' : ocr ? '对照识别稿' : '对照补录稿';
    }

    function renderDifferences() {
        const pages = entries(active.differences);
        if (splitDraft && !splitDraft.current()) clearParts();
        differences.hidden = !pages.length;
        const label = differenceLabel();
        differences.setAttribute('aria-label', label);
        differences.replaceChildren(new Option(label + ' · ' + pages.length + ' 页不同', ''),
            ...pages.map(([n, row]) => new Option('对照第 ' + n + ' 页 · ' + candidateSource(row), String(n))));
        showBackupHint();
    }

    function candidateSource(row) {
        return row.ocr ? '识别稿' : row.saved ? '补录稿' : '识别进度';
    }

    function finishComparison() {
        active.differences.delete(page.valueAsNumber);
        renderDifferences();
    }

    finishReminder.onclick = () => {
        if (!active.reminders.delete(page.valueAsNumber)) return;
        renderList();
        updateActions();
        status.textContent = '已移除本页的核对提醒，文字未改。';
    };

    differences.onchange = () => {
        const n = Number(differences.value);
        if (!active.differences.has(n)) return;
        differences.value = '';
        page.value = String(n);
        showPage();
        const row = active.differences.get(n);
        showCandidate(row.text, candidateSource(row), row.check, {fromList: true, fromOcr: !!row.ocr});
    };

    // 窗口里的文字和上次应用的文字都可以找回。新备份只能证明对应页的文字和方向已经保存。
    function matchesCopy(row, value, angle) {
        return row && row.text === value && row.angle === angle;
    }

    function markBackup(copies, n, row) {
        const file = active.file;
        const prior = copies.get(n);
        if (matchesCopy(prior, saved.get(file)?.get(n), rotationFor(file, n))) {
            active.appliedCopies.set(n, prior);
        }
        copies.set(n, row);
    }

    function hasBackup(file, copies, n, value, angle) {
        return matchesCopy(copies?.get(n), value, angle) ||
            (active?.file === file && matchesCopy(active.appliedCopies.get(n), value, angle));
    }

    // 统计仍可用「放弃」找回的其他未备份版本。当前窗口同一份文字和方向只统计一次。
    function otherUnbacked(file) {
        if (active?.file !== file) return 0;
        const applied = saved.get(file), copies = backed.get(file);
        let count = 0;
        for (const [n, value] of applied || []) {
            const angle = rotationFor(file, n);
            if (pending.get(n) === value && (active.rotations.get(n) || 0) === angle) continue;
            if (!hasBackup(file, copies, n, value, angle)) count++;
        }
        return count;
    }

    function unbacked(file) {
        return currentUnbacked(file) || otherUnbacked(file);
    }

    function currentUnbacked(file) {
        const pages = active?.file === file ? pending : saved.get(file);
        if (!pages?.size) return 0;
        const copy = backed.get(file);
        const angles = active?.file === file ? active.rotations : appliedAngles.get(pages);
        let count = 0;
        for (const [n, value] of pages) {
            if (!hasBackup(file, copy, n, value, angles?.get(n) || 0)) count++;
        }
        // 只有同一批次的分份才能一起恢复。未下载齐时不能用另一次备份里的页补足。
        if (count && active?.file === file && splitDraft?.sent && splitDraft.sent < pages.size && splitDraft.current()) {
            return pages.size - splitDraft.sent;
        }
        return count;
    }

    function missingEntries(pages) {
        return [...(missingParts.get(pages) || [])].filter(([n]) => !pages.has(n));
    }

    // 同一份 PDF 可以分章备份。保留每组已读页的批次，直至该组的缺页全部补齐。
    function openVersions(pages, known = missingParts.get(pages)) {
        if (!known?.size) return new Map();
        const open = new Set([...known].filter(([n]) => !pages.has(n)).map(([, id]) => id));
        if (!open.size) return new Map();
        return new Map(entries(known).filter(([, id]) => open.has(id)));
    }

    function gaps(pages) {
        return missingEntries(pages).map(([n]) => n);
    }

    function missingHint(pages) {
        const missing = gaps(pages);
        if (!missing.length) return '';
        const label = missing.slice(0, 5).join('、') + (missing.length > 5 ? '等 ' + missing.length : '');
        return '分份稿还缺第 ' + label + ' 页。请读取其余分份，或手动补齐后再选这些页制卡。';
    }

    function showBackupHint() {
        const count = currentUnbacked(active.file), prior = otherUnbacked(active.file);
        const hint = byId('pageBackupHint');
        hint.textContent = missingHint(pending) + (count ? '本文件有 ' + count + ' 页补录尚未备份，刷新或关闭网页前请下载补录稿。' : '');
        if (count && splitDraft) hint.textContent += '请下载同一批次的全部分份。';
        if (prior) {
            hint.textContent += '上次应用的补录另有 ' + prior + ' 页尚未备份。下载只保存当前稿。'
                + '若要保留上次的版本，请先备份本次修改，再点「放弃」并重新打开补录窗口下载。';
        }
        if (active.differences.size) {
            hint.textContent += '还有 ' + active.differences.size + ' 页待选稿。备份只记页码，待选文字不参与制卡或备份。';
        }
        if (active.reminders.size) {
            hint.textContent += '还有 ' + active.reminders.size + ' 页待核对。请从「待处理」选择仅存页码的页，重读另一份稿或查看原页。';
        }
        hint.hidden = !hint.textContent;
    }

    function matchesSelection(spec, {total, pages}) {
        const spans = pageIntervals(spec);
        if (!spans || !Number.isSafeInteger(total) || total < 1 || !Array.isArray(pages) || !pages.length) return false;
        // 核对原文件顺序并去重。只遍历实际返回的页，不展开用户输入的超大范围。
        let i = 0, last = 0;
        for (const [start, end] of spans.sort(([a], [b]) => a - b)) {
            if (start < 1 || start > end || end > total) return false;
            for (let n = Math.max(start, last + 1); n <= end; n++) {
                if (pages[i++] !== n) return false;
            }
            last = Math.max(last, end);
        }
        return i === pages.length;
    }

    async function selectPages(spec, current) {
        const body = new FormData();
        body.append('file', active.file);
        body.append('pages', spec);
        const {response, data} = await requestPageJSON('/pdf/selected-pages', body, current.signal);
        if (!response.ok) return {error: data.error || '无法核对页码，请重试。'};
        if (controller !== current) throw new Error();
        if (!matchesSelection(spec, data) || (active.total && active.total !== data.total)) throw new Error();
        active.total = data.total;
        return data;
    }

    function clearParts() {
        splitDraft = null;
        draftParts.replaceChildren();
        draftParts.hidden = true;
    }

    function pageSpec(numbers) {
        const ranges = [];
        for (let start = 0; start < numbers.length;) {
            let end = start;
            while (numbers[end + 1] === numbers[end] + 1) end++;
            ranges.push(start === end ? numbers[start] : numbers[start] + '-' + numbers[end]);
            start = end + 1;
        }
        return ranges.join(',');
    }

    function downloadDraft(digest, options = {}) {
        const {omitReview, omitChoices, recordPages = gaps(pending).length ? true : undefined,
            recordVersion = true, resplit, omitAngles, omitSettings} = options;
        // 只为中断的批次附带核对页码。未完成页不能写成空的补录，旧版和命令行仍只读 pages。
        const run = active.run;
        const review = !omitReview && run?.pages.some(([n]) => !pending.has(n))
            ? run.pages.map(([n]) => n) : undefined;
        const angles = review?.filter(n => !pending.has(n) && active.rotations.has(n))
            .map(n => [n, active.rotations.get(n)]);
        const rotations = !omitAngles && angles?.length ? angles : undefined;
        const settings = review && !omitSettings ? draftSettings(run) : undefined;
        const coverage = recordPages ? [...pending.keys(), ...gaps(pending)].sort((a, b) => a - b) : undefined;
        // 完整分份每次另发批次号。重新保存未读齐的部分时，要能继续读取原来的其余分份。
        let version, versions;
        if (coverage && recordVersion) {
            const origins = openVersions(pending);
            const sources = new Set(origins.values());
            const [single] = sources;
            if (!resplit && sources.size === 1 && !single?.includes('.')) {
                version = single;
            } else {
                version = Array.from(crypto.getRandomValues(new Uint8Array(16)), n => n.toString(16).padStart(2, '0')).join('');
                // 多章未读齐或再次分份时保留各页的来源。null 表示新页，空字符串表示无号旧稿。
                if (sources.size) versions = coverage.map(n => origins.has(n) ? origins.get(n) ?? '' : null);
            }
        }
        // 未解决的差异只记原页码，不保存候选文字、来源或识别结果。
        const choices = [...active.differences.keys(), ...active.reminders].sort((a, b) => a - b);
        const reminders = !omitChoices && choices.length ? choices : undefined;
        // 已填页的方向只附在该页所在分份，不混入待识别页的设置。保留原有的 page/text 两列。
        const encode = (pages, turns) => new Blob([JSON.stringify({format: draftFormat, pdf_sha256: digest,
            pages, page_rotations: turns?.length ? turns : undefined, compare_pages: reminders,
            review_pages: review, review_rotations: rotations, review_settings: settings,
            backup_pages: coverage, backup_id: version, backup_origins: versions})],
            {type: 'application/json'});
        const prefix = 'anki-pages-' + digest.slice(0, 8) + '-' + Date.now();
        const save = ({pages, turns, omitted}, suffix = '', button) => {
            const link = document.createElement('a');
            link.href = URL.createObjectURL(encode(pages, turns));
            link.download = prefix + suffix + '.json';
            link.click();
            setTimeout(() => URL.revokeObjectURL(link.href), 1000);
            if (button && !button.dataset.requested) {
                splitDraft.sent += pages.length;
                button.dataset.requested = 'true';
            }
            // 分份只在整组都请求下载后计入文件备份。保留此前整组或读入的记录，供撤销后核对。
            if (groups.length === 1 || splitDraft.sent === pending.size) {
                const copy = backed.get(active.file) || new Map();
                const savedAngles = new Map(groups.flatMap(group => group.turns));
                for (const [n, value] of pending) markBackup(copy, n, {text: value, angle: savedAngles.get(n) || 0});
                backed.set(active.file, copy);
            }
            showBackupHint();
            const hint = review ? '已附上批核对页码。' : omitReview ? '空间不足以附带上批核对页码，请另行记下。' : '';
            const direction = rotations ? '已记录 ' + rotations.length + ' 个待补页的旋转方向。'
                : omitAngles ? '空间不足以记录旋转方向，请另行记下。' : '';
            const views = (turns.length ? '已记录 ' + turns.length + ' 个已填页的旋转方向。' : '')
                + (omitted ? '单页接近 8 MB，已保留文字，请另行记下本页方向。' : '');
            const recognition = settings ? (settings.language ? '已记录上批识别设置。' : '已记录上批分栏。')
                : omitSettings ? '空间不足以记录上批设置，请另行记下。' : '';
            const warning = recordPages === false ? '空间不足以记录整组页码，请手动核对分份。'
                : coverage && !version ? '未记录备份批次，请手动核对分份版本。' : '';
            const compare = reminders ? '待选稿只记了页码，请另存各份原稿。' : omitChoices ? '空间不足，待选页码请另行记下。' : '';
            status.textContent = '已请求下载 ' + pages.length + ' 页补录。' + hint + direction + views
                + recognition + compare + warning + '请确认文件已保存并妥善保管。';
        };
        // 按实际 UTF-8 字节数分份，计入外层对象、JSON 转义和逗号，每份都能单独恢复。
        const encoder = new TextEncoder();
        const base = encode([]).size;
        const viewHeader = ',"page_rotations":[]'.length;
        let group = {pages: [], turns: []};
        const groups = [group];
        let bytes = base;
        for (const [page, text] of entries(pending)) {
            const row = {page, text};
            const size = encoder.encode(JSON.stringify(row)).length;
            if (base + size > maxDraft) {
                if (reminders) return downloadDraft(digest, {...options, omitChoices: true});
                if (settings) return downloadDraft(digest, {...options, omitSettings: true});
                if (rotations) return downloadDraft(digest, {...options, omitAngles: true});
                // 优先保留整组页码和批次号，防止不同修订互相补齐。
                if (review) return downloadDraft(digest, {...options, omitReview: true});
                if (version) return downloadDraft(digest, {...options, recordVersion: false});
                if (recordPages) return downloadDraft(digest, {...options, recordPages: false});
                status.textContent = '第 ' + page + ' 页单独超过 8 MB，请先另存本页文字并缩短后重试。';
                return;
            }
            const angle = active.rotations.get(page);
            const turn = angle && [page, angle];
            const pairSize = turn ? JSON.stringify(turn).length : 0;  // 页码与角度均为 ASCII 数字
            const extra = turn ? pairSize + (group.turns.length ? 1 : viewHeader) : 0;
            if (group.pages.length && bytes + size + 1 + extra > maxDraft) {
                group = {pages: [], turns: []};
                groups.push(group);
                bytes = base;
            }
            bytes += size + (group.pages.length ? 1 : 0);
            group.pages.push(row);
            if (turn) {
                const cost = pairSize + (group.turns.length ? 1 : viewHeader);
                if (bytes + cost > maxDraft) group.omitted = true;
                else {
                    group.turns.push(turn);
                    bytes += cost;
                }
            }
        }
        if (groups.length === 1) return save(groups[0]);
        if (recordPages === undefined) return downloadDraft(digest, {...options, recordPages: true});
        if (recordPages && recordVersion && !versions && gaps(pending).length) {
            return downloadDraft(digest, {...options, resplit: true});
        }
        const snapshot = new Map(pending), origins = openVersions(pending), directions = new Map(active.rotations);
        const draft = {
            sent: 0,
            current: () => active.run === run && sameEntries(snapshot, pending)
                && choices.length === active.differences.size + active.reminders.size
                && choices.every(n => active.differences.has(n) || active.reminders.has(n))
                && sameEntries(origins, openVersions(pending)) && sameEntries(directions, active.rotations)
        };
        splitDraft = draft;
        groups.forEach((group, i) => {
            const button = document.createElement('button');
            button.type = 'button';
            button.className = 'editor-button';
            const label = '第 ' + (i + 1) + ' 份（' + group.pages.length + ' 页）';
            button.textContent = '下载' + label;
            button.onclick = () => {
                if (controller || !candidate.hidden || splitDraft !== draft || !draft.current()) return;
                save(group, '-part' + (i + 1) + '-of-' + groups.length, button);
                button.textContent = '已请求' + label;
            };
            draftParts.appendChild(button);
        });
        draftParts.hidden = false;
        showBackupHint();
        draftParts.firstElementChild.focus();
        status.textContent = '补录稿超过 8 MB，已按原页码分为 ' + groups.length + ' 份，请逐份下载。';
    }

    // 进度文件首行最多 1 KB。先核对原文件的真实页数，再展开其中的闭区间。
    function progressReview(ranges, total) {
        if (!Array.isArray(ranges)) return null;
        const pages = [];
        for (const pair of ranges) {
            if (!Array.isArray(pair) || pair.length !== 2) return null;
            const [start, end] = pair;
            if (!Number.isSafeInteger(start) || !Number.isSafeInteger(end) ||
                start <= (pages.at(-1) ?? 0) || end < start || end > total) return null;
            for (let n = start; n <= end; n++) pages.push(n);
        }
        return pages;
    }

    // 页码清单无效或各份不一致时仍可救回正文，但不能据此改变待校对的范围。
    function sharedReview(previous, numbers = []) {
        if (previous === null || !Array.isArray(numbers)) return null;
        if (previous && previous.length !== numbers.length) return null;
        for (const [i, n] of numbers.entries()) {
            if (!Number.isSafeInteger(n) || n > 999999999 || n <= (numbers[i - 1] ?? 0)) return null;
            if (previous && previous[i] !== n) return null;
        }
        return numbers;
    }

    // 方向按页码递增。损坏或混用的元数据不能影响正文与核对列表的恢复。
    function sharedRotations(previous, pairs = []) {
        if (previous === null || !Array.isArray(pairs) || (previous && pairs.length !== previous.length)) return null;
        let last = 0;
        for (const [i, pair] of pairs.entries()) {
            if (!Array.isArray(pair) || pair.length !== 2) return null;
            const [n, angle] = pair;
            if (!Number.isSafeInteger(n) || n <= last || ![90, 180, 270].includes(angle)) return null;
            if (previous && (previous[i][0] !== n || previous[i][1] !== angle)) return null;
            last = n;
        }
        return pairs;
    }

    function draftSettings(run) {
        if (run.layout) return {columns: Number(run.layout)};
        if (!run.settings) return;
        const [language, edge, layout, join] = run.settings.split('|');
        return {language, max_edge: Number(edge), columns: Number(layout), join_lines: join === 'true'};
    }

    // 各分份的上批设置必须一致。只允许界面支持的尺寸和分栏，语言须在本机列表中再次核实。
    function readSettings(value) {
        if (value === undefined) return '';
        if (!value || typeof value !== 'object' || Array.isArray(value)) return null;
        const supported = (select, n) => Number.isSafeInteger(n) && [...select.options].some(o => o.value === String(n));
        if (!supported(columns, value.columns)) return null;
        if (Object.keys(value).length === 1) return String(value.columns);
        if (Object.keys(value).length !== 4 || !supported(size, value.max_edge)
            || typeof value.join_lines !== 'boolean' || typeof value.language !== 'string'
            || !/^[A-Za-z]{2,8}(?:-[A-Za-z0-9]{1,8}){0,5}$/.test(value.language)) return null;
        return [value.language, value.max_edge, value.columns, value.join_lines].join('|');
    }

    function validVersion(id) {
        return typeof id === 'string' && /^[0-9a-f]{32}$/.test(id);
    }

    function validOrigin(id) {
        return typeof id === 'string' && /^(?:[0-9a-f]{32})?(?:\.[0-9a-f]{32})*$/.test(id);
    }

    async function transfer(files = []) {
        if (!active || controller || !candidate.hidden) return;
        if (!files.length && !checkPendingText()) return;
        if (!files.length && !pending.size) {
            status.textContent = '还没有要保存的补录。';
            return;
        }
        const progress = files.find(file => /\.ocr-progress$/i.test(file.name));
        if (progress && files.length > 1) {
            status.textContent = '识别进度已含原稿，请单独选择一份 .ocr-progress 文件。本次未合并。';
            return;
        }
        const oversized = files.findIndex(file => file !== progress && file.size > maxDraft);
        if (oversized !== -1) {
            status.textContent = '第 ' + (oversized + 1) + ' 份补录稿超过 8 MB，请检查文件。本次未合并。';
            return;
        }
        if (!files.length && splitDraft?.current() && splitDraft.sent < pending.size) {
            draftParts.querySelector('button:not([data-requested])').focus();
            status.textContent = '请继续下载同一批次的剩余分份。';
            return;
        }
        const current = new AbortController();
        controller = current;
        updateActions();
        status.textContent = '正在本机核对原 PDF…';
        let part = '';
        try {
            const bytes = await active.file.arrayBuffer();
            const hash = await crypto.subtle.digest('SHA-256', bytes);
            const digest = Array.from(new Uint8Array(hash), n => n.toString(16).padStart(2, '0')).join('');
            if (controller !== current) return;
            if (!files.length) {
                clearParts();
                return downloadDraft(digest);
            }
            // 逐份解码，整组核对通过才触碰已有补录与差异列表。
            let additions = new Map(), progressHint = '';
            const views = new Map();
            const reminders = new Set(), blankChoices = new Set();
            let invalidViews = false, invalidChoices = false;
            let review, reviewRanges, rotations, settings;
            const expected = openVersions(pending);
            let versionHint = '';
            const decoder = new TextDecoder('utf-8', {fatal: true});
            for (const [i, file] of files.entries()) {
                if (file === progress) {
                    status.textContent = '正在本机读取识别进度…';
                    const result = await readProgress(progress, digest, current);
                    if (controller !== current) return;
                    if (result.error) {
                        status.textContent = result.error + '本次未合并。';
                        return;
                    }
                    additions = result.additions;
                    reviewRanges = result.reviewRanges;
                    rotations = result.rotations;
                    settings = result.settings;
                    progressHint = (result.incomplete ? '已忽略末尾未写完的一页。' : '') +
                        '请核对缺页和重做页，下载补录稿保存进度。';
                    continue;
                }
                part = files.length > 1 ? '第 ' + (i + 1) + '/' + files.length + ' 份' : '';
                status.textContent = '正在读取' + part + '补录稿…';
                const raw = await file.arrayBuffer();
                if (controller !== current) return;
                const data = JSON.parse(decoder.decode(raw));
                if (data?.format !== draftFormat || !Array.isArray(data.pages) || !data.pages.length) {
                    throw new Error();
                }
                if (data.pdf_sha256 !== digest) {
                    status.textContent = part + '补录稿与当前 PDF 不匹配，请选择原文件。本次未合并。';
                    return;
                }
                if (data.page_rotations !== undefined) {
                    const numbers = new Set(data.pages.map(row => row?.page));
                    const pairs = sharedRotations(undefined, data.page_rotations);
                    if (!pairs || pairs.some(([n]) => !numbers.has(n))) invalidViews = true;
                    else for (const [n, angle] of pairs) views.set(n, angle);
                }
                review = sharedReview(review, data.review_pages);
                rotations = sharedRotations(rotations, data.review_rotations);
                const currentSettings = readSettings(data.review_settings);
                settings = !i || settings === currentSettings ? currentSettings : null;
                const versions = data.backup_origins;
                if (data.backup_id !== undefined &&
                    (data.backup_pages === undefined || !validVersion(data.backup_id))) throw new Error();
                if (versions !== undefined && (!data.backup_id || !Array.isArray(versions)
                    || versions.length !== data.backup_pages.length
                    || versions.some(id => id !== null && !validOrigin(id)))) throw new Error();
                if (data.backup_pages !== undefined) {
                    const numbers = sharedReview(undefined, data.backup_pages);
                    if (!numbers) throw new Error();
                    const covered = new Set(numbers);
                    if (data.pages.some(row => !covered.has(row?.page))) throw new Error();
                    for (const [index, n] of numbers.entries()) {
                        const id = versions?.[index] == null ? data.backup_id : versions[index] + '.' + data.backup_id;
                        if (!id || id.startsWith('.')) versionHint = '有分份稿缺少备份批次，请手动核对版本。';
                        const prior = expected.get(n);
                        // 可和原组的剩余分份接续，但从同一组另存的两个版本不能混用。
                        if (expected.has(n) && prior !== id) {
                            if (prior?.startsWith((id ?? '') + '.')) continue;
                            if (id?.startsWith((prior ?? '') + '.')) {
                                expected.set(n, id);
                                continue;
                            }
                            const reason = id && prior ? '分份补录稿来自不同备份批次'
                                : '同一范围的分份稿不能混用有批次号和无批次号的版本';
                            status.textContent = reason + '，本次未合并。请选同一批次的分份，或在空白页面读取另一组。';
                            return;
                        }
                        expected.set(n, id);
                    }
                }
                // 分份中的已填页只随该份恢复提醒。空白页没有正文，另读候选时先让用户选择。
                if (data.compare_pages !== undefined) {
                    const numbers = sharedReview(undefined, data.compare_pages);
                    if (!numbers) invalidChoices = true;
                    else {
                        const filled = new Set(data.pages.map(row => row?.page));
                        const covered = new Set(data.backup_pages);
                        for (const n of numbers) {
                            if (filled.has(n)) reminders.add(n);
                            else if (!covered.has(n)) blankChoices.add(n);
                        }
                    }
                }
                for (const row of data.pages) {
                    if (!validPage(row)) {
                        status.textContent = part + '补录稿' + invalidPageReason(row) + '本次未合并，请核对原稿。';
                        return;
                    }
                    if (additions.has(row.page)) {
                        status.textContent = '无法读取' + part + '补录稿，第 ' + row.page + ' 页重复。请只保留一份。本次未合并。';
                        return;
                    }
                    additions.set(row.page, row.text);
                }
            }
            // 只向本机发送原 PDF 和固定的选页参数，核对页数时不传补录稿。
            const bounds = await selectPages('1', current).catch(() => null);
            if (controller !== current) return;
            if (!bounds || bounds.error) {
                status.textContent = (bounds?.error || '无法核对 PDF 页数，请重试。') + '本次未合并补录稿。';
                return;
            }
            const outside = [];
            if ([...expected.keys()].some(n => n > bounds.total)) {
                status.textContent = '分份稿的整组页码超过原文件页数，本次未合并。请核对补录稿。';
                return;
            }
            const fresh = !active.pages.length && !pending.size && !range.value.trim();
            // 不同页可以继续合并。遇到同一页第三个版本，先保留本轮所有文字和原来的待选稿。
            const before = active.differences.size;
            for (const [n, value] of additions) {
                const other = active.differences.get(n);
                if (n <= bounds.total && other && value !== pending.get(n) && value !== other.text) {
                    status.textContent = '第 ' + n + ' 页还有另一份待选稿，本次未合并。请先在「'
                        + differenceLabel() + '」核对该页，选择保留或替换后再读取。';
                    return;
                }
            }
            for (const n of blankChoices) {
                if (n > bounds.total) invalidChoices = true;
                else if (!active.differences.has(n)) active.reminders.add(n);
            }
            let skipped = 0, restored = 0, waiting = 0;
            const applied = new Map();
            const known = backed.get(active.file) || new Map();
            for (const [n, value] of entries(additions)) {
                if (n > bounds.total) outside.push(n);
                else if (pending.has(n) || active.differences.has(n) || active.reminders.has(n)) {
                    if (pending.has(n)) skipped++;
                    else waiting++;
                    if (pending.get(n) !== value) {
                        if (!active.differences.has(n)) {
                            active.reminders.delete(n);
                            active.differences.set(n, {text: value, saved: !progress, angle: views.get(n) || 0});
                        }
                    } else if (known.get(n)?.text === value && known.get(n).angle === (active.rotations.get(n) || 0)) {
                        continue;  // 同文但不同方向的备份不能抹掉已有的有效备份记录。
                    }
                } else {
                    if (!restored) page.value = String(n);
                    restored++;
                    pending.set(n, value);
                    if (views.has(n) && !active.rotations.has(n) && !active.manualDirections.has(n)) {
                        applied.set(n, views.get(n));
                    }
                    active.errors.delete(n);
                }
                // 进度文件可能在命令行成功退出时被清理，不能视为已下载的正式稿。
                if (!progress && n <= bounds.total && pending.get(n) === value) {
                    markBackup(known, n, {text: value, angle: views.get(n) || 0});
                }
            }
            for (const n of reminders) {
                if (n <= bounds.total && !active.differences.has(n)) active.reminders.add(n);
            }
            backed.set(active.file, known);
            missingParts.set(pending, openVersions(pending, expected));
            renderDifferences();
            if (reviewRanges !== undefined) review = progressReview(reviewRanges, bounds.total);
            let resume, reviewHint = '';
            if (review === null || review?.at(-1) > bounds.total) {
                reviewHint = '上批核对页码无效或各份不一致，请手动指定核对页码。';
            } else if (review?.length && !fresh) {
                reviewHint = '已保留当前核对范围，未切换到稿内的上批列表。';
            } else if (review?.length && !outside.length) {
                const missing = review.filter(n => !pending.has(n));
                if (missing.length) {
                    resume = {pages: review.map(n => [n, '上批核对', 'manual']), spec: pageSpec(review)};
                    reviewHint = '已恢复上批核对列表，还有 ' + missing.length + ' 页待补。';
                    const targets = new Set(missing);
                    // 先与原 PDF 页数比对，再将整批统一角度展开到尚未补录的页。
                    if (typeof rotations === 'number') rotations = missing.map(n => [n, rotations]);
                    if (progress && rotations === undefined) {
                        resume.checkDirections = true;
                        reviewHint += '进度未记录旋转方向，请逐页核对。';
                    } else if (rotations === null || rotations?.some(([n]) => !targets.has(n))) {
                        resume.checkDirections = true;
                        reviewHint += '稿内旋转方向无效或各份不一致，请逐页核对。';
                    } else if (rotations?.length) {
                        if (active.rotations.size || active.manualDirections.size) {
                            reviewHint += '已保留手动设置的旋转方向，未套用稿内方向。';
                        } else {
                            active.rotations = new Map(rotations);
                            reviewHint += '已恢复 ' + rotations.length + ' 页的旋转方向。';
                        }
                    }
                    if (settings === null) reviewHint += '稿内设置无效或各份不一致，请手动核对。';
                    else if (settings && active.manualSettings) reviewHint += '已保留手动选择的设置，未套用稿内设置。';
                    else if (settings?.includes('|')) {
                        // 避免另存时把丢失的角度写成可直接沿用的整批正向设置。
                        if (resume.checkDirections) reviewHint += '未沿用上批识别设置。';
                        else {
                            resume.settings = settings;
                            reviewHint += '已恢复上批尺寸、分栏与按行合并选项。';
                        }
                    } else if (settings) {
                        resume.layout = settings;
                        reviewHint += '已恢复上批分栏。';
                    }
                    reviewHint += '请确认各份已读齐，再核对识别设置。';
                }
            }
            // 先恢复待补页，再合并已填页。已填页的方向不能使待补页被误判为手动设置。
            for (const [n, angle] of applied) active.rotations.set(n, angle);
            if (applied.size) reviewHint += '已恢复 ' + applied.size + ' 个已填页的旋转方向。';
            if (invalidViews) reviewHint += '部分已填页方向无效，已忽略该份方向，请对照原图。';
            if (invalidChoices) reviewHint += '部分待核对页码无效，请手动核对原稿。';
            if (active.reminders.size) reviewHint += '还有 ' + active.reminders.size + ' 页待核对，请查看「待处理」。';
            if (resume) {
                active.run = resume;
                showRun(resume);
                if (resume.settings) reviewHint += languageHint(resume.settings.split('|')[0]);
            } else showPage();
            outside.sort((a, b) => a - b);
            const warning = outside.length
                ? `第 ${outside.join('、')} 页超过文件总页数 ${bounds.total}，未读取，请核对原稿。` : '';
            const compare = active.differences.size
                ? (before ? '目前共 ' : '其中 ') + active.differences.size + ' 页不同，可在上方「'
                    + differenceLabel() + '」逐页选择。' : '';
            const total = files.length > 1 ? '共 ' + files.length + ' 份，' : '';
            status.textContent = warning + total + `已读取 ${restored} 页，跳过已有补录 ${skipped} 页。`
                + (waiting ? '另有 ' + waiting + ' 页暂留空，未自动填入待选稿。' : '') + compare +
                (missingHint(pending) + reviewHint + versionHint + progressHint || '请核对后应用。');
        } catch {
            if (controller !== current) return;
            status.textContent = progress ? '无法读取识别进度，请检查文件格式与 UTF-8 编码。本次未合并。' : files.length
                ? '无法读取' + part + '补录稿，请检查 JSON 格式与 UTF-8 编码。本次未合并。'
                : '备份失败，请在本机页面重试或另存文字。';
        } finally {
            if (controller === current) {
                controller = null;
                updateActions();
            }
        }
    }

    backup.onclick = () => transfer();
    restoreFile.onclick = () => fileInput.click();
    fileInput.onchange = () => {
        const files = [...fileInput.files];
        fileInput.value = '';
        if (files.length) transfer(files);
    };

    function entries(pages) {
        return [...pages].sort(([a], [b]) => a - b);
    }

    function value(files) {
        // 输入牌组名等选项时也要比对材料。补录只在副本中编辑，应用或恢复时整份换新。
        const versions = files.map(file => saved.get(file));
        const cached = serialized.get(files);
        if (cached && cached.versions.length === versions.length
            && versions.every((version, i) => version === cached.versions[i])) return cached.data;
        const data = JSON.stringify(versions.flatMap((pages, i) => {
            const origins = openVersions(pages);
            return [
                ...entries(pages || []).map(([page, text]) => ({file: i + 1, page, text,
                    backup_id: origins.has(page) ? origins.get(page) ?? null : undefined})),
                ...missingEntries(pages).map(([page, id]) => ({file: i + 1, page, omitted: true, backup_id: id}))
            ];
        }));
        serialized.set(files, {versions, data});
        return data;
    }

    function decode(files, data) {
        const snapshot = new Map();
        for (const row of JSON.parse(data)) {
            const file = files[row.file - 1];
            if (!snapshot.has(file)) snapshot.set(file, new Map());
            const pages = snapshot.get(file);
            if (row.omitted || row.backup_id !== undefined) {
                if (!missingParts.has(pages)) missingParts.set(pages, new Map());
                missingParts.get(pages).set(row.page, row.backup_id ?? undefined);
            }
            if (!row.omitted) pages.set(row.page, row.text);
        }
        return snapshot;
    }

    function sameEntries(a, b) {
        if ((a?.size || 0) !== (b?.size || 0)) return false;
        for (const [n, value] of a || []) {
            if (!b.has(n) || b.get(n) !== value) return false;
        }
        return true;
    }

    function samePages(a, b) {
        return sameEntries(a, b) && sameEntries(openVersions(a), openVersions(b));
    }

    function restore(files, data) {
        const snapshot = decode(files, data);
        for (const file of files) {
            const pages = snapshot.get(file);
            // 仅恢复制卡页码、附件顺序等选项时，保留同一文件同一版补录的待补页、方向及待对照稿。
            if (samePages(saved.get(file), pages)) continue;
            if (pages) saved.set(file, pages);
            else saved.delete(file);
            unfinished.delete(file);
        }
    }

    function beforeChange(current, next, data, apply) {
        // 文件换序和追加不会丢失补录。恢复上次材料时还要逐页比较同一份 PDF 的旧稿。
        const replacement = data === undefined ? null : decode(next, data);
        const retained = new Set(next);
        const affected = [];
        let count = 0;
        for (const file of current) {
            const pages = saved.get(file);
            if (!pages?.size || (!replacement && retained.has(file))) continue;
            const after = replacement?.get(file);
            const lost = entries(pages).filter(([n, value]) => after?.get(n) !== value).map(([n]) => n);
            if (lost.length) {
                count += lost.length;
                affected.push({...openers.get(file), pages: lost.map(n => [n, '待备份', 'manual'])});
            }
        }
        if (!affected.length) return apply();
        const warning = byId('pageLoss');
        const first = affected[0];
        byId('pageLossImpact').textContent = affected.length + ' 份 PDF 中有 ' + count + ' 页补录会被移除或替换。'
            + '请先核对' + first.label + ' 的第 ' + first.pages[0][0] + ' 页。';
        byId('discardPageTexts').textContent = replacement ? '仍恢复上次材料'
            : next.every(file => current.includes(file)) ? '仍然移除' : '仍更换材料';
        // close 事件延迟派发。取消后立即重开时，不能让上一次的事件清空本次操作。
        const form = warning.querySelector('form');
        warning.oncancel = form.onsubmit = event => {
            event.preventDefault();
            form.onsubmit = warning.oncancel = null;
            warning.close();
            if (event.submitter?.value === 'discard') apply();
            if (event.submitter?.value === 'review') first.start(first.pages, affected.slice(1));
        };
        warning.showModal();
    }

    function rememberComparison(file) {
        const current = saved.get(file);
        if (!current) return;
        const pass = active.comparison;
        const remaining = pass ? comparisonPages(pass.pages, pass.settings).length : 0;
        // 待选稿对应原 PDF 的页码，不跟随当前文字移动，原页暂时留空也应能继续核对。
        const differences = new Map(active.differences);
        const reminders = new Set(active.reminders);
        if (!remaining && !differences.size && !reminders.size) return comparisons.delete(current);
        const done = pass && new Map([...pass.done].filter(([n, row]) => row.text === current.get(n)));
        comparisons.set(current, {pass: pass && {...pass, done}, differences, reminders, remaining,
            rotations: active.rotations, options: JSON.stringify(options())});
    }

    function resumeComparison(last) {
        // 采用新稿会更新该页的比较基准。另开副本，放弃本轮修改时不影响上次应用的进度。
        if (last.pass) {
            const done = new Map([...last.pass.done].map(([n, entry]) => [n, {...entry}]));
            active.comparison = {...last.pass, done};
        }
        const same = last.options === JSON.stringify(options());
        active.reminders = new Set(last.reminders);
        for (const [n, entry] of last.differences) {
            active.differences.set(n, same ? entry : {...entry, check: undefined});
        }
        for (const [n, angle] of last.rotations) active.rotations.set(n, angle);
    }

    function languageHint(lang) {
        if (!language.options.length) return '点「本机文字识别（OCR）」核对上批语言 ' + lang + '。';
        return language.value === lang ? '已恢复上批语言 ' + lang + '，请核对后继续。'
            : '本机没有上批语言 ' + lang + '，请手动选择识别语言。';
    }

    function applySettings(settings) {
        if (!settings) return;
        const [lang, edge, layout, join] = settings.split('|');
        if (lang && !language.options.length) active.pendingLanguage = lang;
        else if (lang) language.value = lang;
        size.value = edge;
        columns.value = layout;
        joinLines.checked = join === 'true';
    }

    function updateLabel(button, file) {
        const count = saved.get(file)?.size;
        button.textContent = count ? '已补录 ' + count + ' 页' : '按页补录';
        const absent = gaps(saved.get(file)).length;
        if (absent) button.textContent += ' · 分份缺 ' + absent + ' 页';
        const retry = unfinished.get(file);
        const review = comparisons.get(saved.get(file));
        const hints = [];
        if (retry) hints.push('上批待补 ' + retry.count + ' 页');
        if (review?.differences.size) hints.push('待选稿 ' + review.differences.size + ' 页');
        if (review?.reminders.size) hints.push('待核对 ' + review.reminders.size + ' 页');
        if (review?.remaining) hints.push('待对照 ' + review.remaining + ' 页');
        if (hints.length) {
            const hint = hints.join(' · ');
            button.textContent += ' · ' + hint;
            button.setAttribute('aria-description', hint);
        } else button.removeAttribute('aria-description');
    }

    function rememberRun(file) {
        const {run, errors, rotations} = active;
        const missing = run?.pages.filter(([n]) => !pending.has(n)) || [];
        if (!missing.length) return unfinished.delete(file);
        // 只保存待补页的状态，检查结论可能随题型和已填文字变化，重新打开后另行检查。
        const keep = map => missing.filter(([n]) => map.has(n)).map(([n]) => [n, map.get(n)]);
        unfinished.set(file, {run, count: missing.length, errors: keep(errors), rotations: keep(rotations)});
    }

    // 流式识别每返回一页、手工补录每输入一字都会更新。复用页码选项，避免重建整张列表。
    function setPageOptions(select, rows) {
        const options = select.options;
        rows.forEach(([value, label], i) => {
            const option = options[i];
            if (!option) select.add(new Option(label, value));
            else {
                if (option.value !== value) option.value = value;
                if (option.textContent !== label) option.textContent = label;
            }
        });
        if (options.length > rows.length) select.length = rows.length;
    }

    function renderList(followLine) {
        if (splitDraft && !splitDraft.current()) clearParts();
        const index = page.valueAsNumber;
        movePanel.hidden = !pending.has(index);
        const length = transcriptLength(text.value);
        byId('checkPageText').textContent = length ? '检查本页（' + length + ' 字符）' : '检查本页';
        const options = entries(pending).map(([n]) => [String(n), '第 ' + n + ' 页']);
        setPageOptions(list, [['', '已补录 ' + pending.size + ' 页'], ...options]);
        list.disabled = !pending.size;
        list.value = pending.has(index) ? String(index) : '';
        let unresolved = [];
        active.pages.forEach(([n, reason], i) => {
            const issue = issueState(n);
            const state = issue || (active.invalid.has(n) ? '已处理' : pending.has(n) ? '已填' : reason);
            const angle = active.rotations.get(n);
            const direction = angle ? ' · ' + rotation.querySelector('[value="' + angle + '"]').textContent : '';
            const label = '第 ' + n + ' 页 · ' + state + direction;
            const option = targets.options[i + 1];
            if (option.textContent !== label) option.textContent = label;
            if (issue) unresolved.push([String(n), label]);
        });
        if (!active.pages.length) {
            for (const [n] of entries(pending)) {
                const issue = issueState(n);
                if (issue) unresolved.push([String(n), '第 ' + n + ' 页 · ' + issue]);
            }
        }
        if (active.reminders.size) {
            const present = new Map(unresolved);
            for (const n of active.reminders) {
                const label = present.get(String(n)) || '第 ' + n + ' 页';
                present.set(String(n), label + ' · 待选稿仅存页码');
            }
            unresolved = [...present].sort(([a], [b]) => Number(a) - Number(b));
        }
        problems.hidden = !active.reminders.size && (!unresolved.length || (active.pages.length || pending.size) < 2);
        setPageOptions(problems, [['', '待处理 ' + unresolved.length + ' 页'], ...unresolved]);
        problems.selectedIndex = 0;
        renderCheck(followLine);
        showBackupHint();
    }

    function showPage() {
        original.reset();
        resetUndo();
        resetOcr();
        const number = page.valueAsNumber;
        const valid = page.validity.valid;
        moveTo.value = '';
        movePanel.open = active.invalid.has(number);
        rotation.value = String(active.rotations.get(number) || 0);
        text.disabled = submit.disabled = !valid;
        text.value = valid ? pending.get(number) || '' : '';
        status.textContent = valid ? active.errors.get(number) || '' : '请输入 1 到 9 位的正整数页码。';
        byId('mixedPageHint').hidden = !active.mixed.has(number);
        targets.value = String(number);
        if (targets.selectedIndex < 0) targets.selectedIndex = 0;
        renderList();
        updateActions();
    }

    function showTargets(pages, spec = '') {
        active.pages = pages;
        active.listedRange = spec;
        targets.hidden = !pages.length;
        targets.replaceChildren(new Option('待核对 ' + pages.length + ' 页', ''),
            ...pages.map(([n, reason]) => new Option('第 ' + n + ' 页 · ' + reason, String(n))));
        const first = spec && pages.find(([n]) => !pending.has(n));
        page.value = String(first?.[0] || pages[0]?.[0] || active.firstPage || entries(pending)[0]?.[0] || 1);
        showPage();
    }

    // 待补和待对照可能来自两批不同的页。切换只还原列表与参数，不会启动识别。
    function otherReview() {
        const pass = active?.comparison, run = active?.run;
        const elsewhere = job => (job.pages !== active.pages && job.spec !== active.listedRange)
            || (job.layout && job.layout !== columns.value)
            || (job.settings && job.settings !== recognitionSettings());
        if (pass && elsewhere(pass)) {
            const count = comparisonPages(pass.pages, pass.settings).length;
            if (count) return {target: pass, label: '回到上次对照 · 剩 ' + count + ' 页'};
        }
        if (run && elsewhere(run)) {
            const count = run.pages.filter(([n]) => !pending.has(n)).length;
            if (count) return {target: run, label: '回到上批补录 · 剩 ' + count + ' 页'};
        }
    }

    resumeReview.onclick = () => {
        const next = otherReview();
        if (!next) return;
        showRun(next.target);
        status.textContent = '已切换核对列表，未开始识别。' + status.textContent;
    };

    function showRun(run) {
        if (run.layout) columns.value = run.layout;
        else applySettings(run.settings);
        reviewPages.open = true;
        range.value = run.spec;
        resetRange.hidden = false;
        showTargets(run.pages, run.spec);
    }

    move.onclick = async () => {
        if (!moveTo.reportValidity()) return;
        const from = page.valueAsNumber, to = moveTo.valueAsNumber;
        if (!pending.has(from)) return;
        if (pending.has(to)) {
            status.textContent = from === to ? '请输入不同的页码。' : '第 ' + to + ' 页已有补录，未移动。';
            return;
        }
        const current = new AbortController();
        controller = current;
        updateActions();
        status.textContent = '正在核对目标页码…';
        try {
            const data = await selectPages(String(to), current);
            if (controller !== current) return;
            if (data.error) {
                status.textContent = data.error;
                return;
            }
            pending.set(to, pending.get(from));
            pending.delete(from);
            for (const n of [from, to]) {
                active.checks.delete(n);
                active.errors.delete(n);
            }
            const next = [...active.invalid].find(n => pending.has(n));
            page.value = String(next || to);
            showPage();
            status.textContent = '已将第 ' + from + ' 页补录移到第 ' + to + ' 页。'
                + (active.differences.has(from) ? '第 ' + from + ' 页的待选稿仍在原页。' : '')
                + (next ? '请继续更正第 ' + next + ' 页。' : '请核对后应用。');
        } catch {
            if (controller === current) status.textContent = '无法核对页码，原补录已保留。';
        } finally {
            if (controller === current) resetOcr();
        }
    };

    range.oninput = () => {
        const changed = range.value.trim() !== active.listedRange;
        status.textContent = changed ? '核对范围已改变，请先列出页码或恢复原列表。' : '';
        resetRange.hidden = !changed && !active.listedRange;
        updateActions();
    };
    range.onkeydown = event => {
        if (event.key !== 'Enter' || event.isComposing) return;
        event.preventDefault();
        setRange.click();
    };
    resetRange.onclick = () => {
        range.value = '';
        active.run = null;
        showTargets(active.originalPages);
        resetRange.hidden = true;
        status.textContent = '已恢复原核对列表，保留所有补录。';
    };
    setRange.onclick = async () => {
        if (!range.value.trim()) {
            status.textContent = '请输入需要核对的原页码，例如 2,4-6。';
            range.focus();
            return;
        }
        const current = new AbortController();
        controller = current;
        updateActions();
        status.textContent = '正在核对原文件页码…';
        try {
            const data = await selectPages(range.value.trim(), current);
            if (controller !== current) return;
            if (data.error) {
                status.textContent = data.error;
                return;
            }
            showTargets(data.pages.map(n => [n, '手动指定', 'manual']), range.value.trim());
            resetRange.hidden = false;
            status.textContent = '已列出 ' + data.pages.length + ' 页，其中 ' + remaining().length
                + ' 页尚未补录。未启动文字识别。';
        } catch {
            if (controller === current) status.textContent = '无法核对页码，原列表已保留。';
        } finally {
            if (controller === current) resetOcr();
        }
    };

    function issueLinks(container) {
        const group = [];
        return (file, row, valid) => offer(container, group, file, row, valid);
    }

    function offer(container, group, file, {page_issues: issues, mixed_pages: mixedPages}, valid) {
        if (!file || !issues || !openers.has(file)) return;
        const labels = {out_of_range: '页码越界', failed: '提取失败', images: '图片页', sparse: '核对正文', damaged: '疑似乱码',
            other: '无文字', questions: '题目待校对', unmatched: '未匹配题型', symbols: '核对补录字符'};
        const mixed = new Set(mixedPages);
        // 同份 PDF 部分页提取失败时没有题目统计，先保留大图页和乱码页上的文字层。
        const pages = Object.entries(labels).flatMap(([kind, label]) =>
            (issues[kind] || []).map(n => mixed.has(n) || (issues.failed && ['sparse', 'damaged'].includes(kind))
                ? [n, label + ' · 单页核对', 'mixed'] : [n, label, kind])).sort(([a], [b]) => a - b);
        if (!pages.length) return;
        const item = {file, pages, valid};
        group.push(item);
        const button = document.createElement('button');
        button.type = 'button';
        button.className = 'editor-button pdf-issue-link';
        button.textContent = '核对' + openers.get(file).label + '（' + pages.length + ' 页）';
        button.onclick = () => {
            if (!valid()) {
                button.textContent = '材料或选页已改变，请重新生成';
                button.disabled = true;
                return;
            }
            // 先核对整组是否仍对应本次结果。应用第一份后原结果会失效，后续只跟随同一批原文件。
            const opener = openers.get(file);
            const i = group.indexOf(item);
            const rest = [...group.slice(i + 1), ...group.slice(0, i)]
                .filter(other => openers.get(other.file)?.previous === opener.previous && other.valid())
                .map(other => ({...openers.get(other.file), pages: other.pages}));
            opener.start(pages, rest);
        };
        container.appendChild(button);
    }

    function button(file, index, previous) {
        const open = document.createElement('button');
        const label = (previous ? '旧版' : '') + '第 ' + (index + 1) + ' 份 ' + file.name;
        open.type = 'button';
        open.className = 'editor-button page-text-open';
        open.setAttribute('aria-label', '补录' + label);
        updateLabel(open, file);
        const start = (pages = [], rest = []) => {
            const last = unfinished.get(file);
            const resume = pages.length ? null : last?.run;
            active = {file, open, previous, originalPages: pages, rest, run: last?.run, appliedCopies: new Map(),
                firstPage: firstPage(file, previous),
                errors: new Map(last?.errors), checks: new Map(),
                mixed: new Set(pages.filter(([, , kind]) => kind === 'mixed').map(([n]) => n)),
                reported: new Map(pages.filter(([, , kind]) => ['symbols', 'questions', 'unmatched'].includes(kind))
                    .map(([n, reason]) => [n, reason])),
                invalid: new Set(pages.filter(([, , kind]) => kind === 'out_of_range').map(([n]) => n)),
                rotations: new Map(appliedAngles.get(saved.get(file))), manualDirections: new Set(),
                differences: new Map(), reminders: new Set()};
            for (const [n, angle] of last?.rotations ?? []) active.rotations.set(n, angle);
            advance.hidden = !rest.length;
            advance.title = rest.length ? '应用本份补录，继续核对' + rest[0].label : '';
            pending = new Map(saved.get(file));
            missingParts.set(pending, openVersions(saved.get(file)));
            byId('pageTextSource').textContent = label;
            columns.selectedIndex = size.selectedIndex = 0;
            if (language.options.length && !language.value) language.selectedIndex = 0;
            joinLines.checked = false;
            const review = comparisons.get(saved.get(file));
            if (review) resumeComparison(review);
            renderDifferences();
            if (resume) {
                showRun(resume);
                status.textContent = '已恢复上批核对列表，还有 ' + last.count + ' 页待补。'
                    + (status.textContent ? status.textContent + ' ' : '请核对识别设置后继续。');
            } else if (review?.pass && !pages.length) {
                showRun(active.comparison);
            } else {
                reviewPages.open = false;
                range.value = '';
                resetRange.hidden = true;
                showTargets(pages);
            }
            if (review) status.textContent += review.reminders.size ? '已恢复待核对页码，请重读另一份稿或对照原页。'
                : review.pass ? '上次识别对照已保留。' : '已恢复上次应用时的待选稿。';
            dialog.showModal();
            page.select();
        };
        openers.set(file, {label, start, open, previous});
        open.onclick = () => start();
        return open;
    }

    page.oninput = showPage;
    rotation.onchange = () => {
        const n = page.valueAsNumber;
        const angle = Number(rotation.value);
        active.manualDirections.add(n);
        if (angle) active.rotations.set(n, angle);
        else active.rotations.delete(n);
        original.rotate();
        renderList();
        updateActions();
        status.textContent = '已调整本页预览和识别方向。现有文字不会改变。';
    };
    targets.onchange = problems.onchange = list.onchange = event => {
        if (!event.target.value) return;
        page.value = event.target.value;
        showPage();
        if (active.reminders.has(page.valueAsNumber)) {
            status.textContent = '第 ' + page.value + ' 页上次还有待选稿，备份只记了页码。请重新读取另一份稿，或查看原页后点「本页已核对」。';
        }
        text.focus();
    };
    text.oninput = () => {
        // 换页或继续打字时，迟到的识别稿不得覆盖新内容。
        resetUndo();
        resetOcr();
        const number = page.valueAsNumber;
        if (!page.validity.valid) return;
        if (issueState(number)) active.checks.set(number, null);
        else active.checks.delete(number);
        active.errors.delete(number);
        if (text.value.trim()) pending.set(number, text.value);
        else pending.delete(number);
        status.textContent = '';
        renderList();
        updateActions();
    };
    function changed() {
        return !samePages(pending, saved.get(active.file));
    }

    function close() {
        // 放弃窗口内的新稿或应用原文时，还原仍与已应用版本吻合的备份记录。
        const {file, appliedCopies} = active;
        for (const [n, row] of appliedCopies) {
            if (matchesCopy(row, saved.get(file)?.get(n), rotationFor(file, n))) backed.get(file).set(n, row);
        }
        clearParts();
        original.reset();
        resetUndo();
        resetOcr();
        text.value = '';
        list.replaceChildren();
        targets.replaceChildren();
        problems.replaceChildren();
        differences.replaceChildren();
        active = pending = null;
        dialog.close();
    }

    submit.onclick = advance.onclick = event => {
        if (!page.reportValidity() || !checkPendingText()) return;
        const {file, open, previous, rest} = active;
        const next = event.currentTarget === advance && rest[0];
        if (next && !next.open.isConnected) {
            advance.hidden = true;
            status.textContent = '下一份材料有变化，请应用本份补录后重新生成。';
            return;
        }
        const modified = changed();
        if (modified || (!saved.has(file) && (active.differences.size || active.reminders.size))) saved.set(file, pending);
        const current = saved.get(file);
        if (current) appliedAngles.set(current, new Map([...active.rotations].filter(([n]) => current.has(n))));
        rememberRun(file);
        rememberComparison(file);
        updateLabel(open, file);
        close();
        if (modified) onChange(previous);
        if (next) next.start(next.pages, rest.slice(1));
    };
    byId('cancelPageText').onclick = close;
    dialog.oncancel = event => {
        event.preventDefault();
        if (controller) return stop.click();
        if (!candidate.hidden && !candidateInfo?.fromList) return byId('keepPageText').click();
        if (active.differences.size) {
            resetOcr();
            status.textContent = '还有 ' + active.differences.size + ' 页差异。'
                + '应用补录可留到下次打开核对。点击「放弃」可取消本次修改。';
            differences.focus();
            return;
        }
        if (!changed()) return close();
        status.textContent = '还有未保存的补录。点击「放弃」可取消本次修改。';
    };
    return {button, value, restore, beforeChange, unbacked, issueLinks, rotationFor};
}
