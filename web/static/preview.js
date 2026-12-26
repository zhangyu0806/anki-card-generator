// 搜索只使用服务端已遮住答案的题面。原始序号负责在筛选、翻页和排除后定位笔记。
function createQuestionPreview(openAt, studyAt) {
    const byId = id => document.getElementById(id);
    const search = byId('questionSearch');
    const type = byId('questionType');
    const sourceFilter = byId('questionSource');
    const sameFront = byId('sameFrontOnly');
    const revisions = byId('revisionOnly');
    const warnings = byId('clozeWarningOnly');
    const batchEdit = byId('batchEdit');
    const list = byId('previewCards');
    const previous = byId('prevPage');
    const next = byId('nextPage');
    const size = 5;
    let data, matches, filtered, page = 0;
    let repeated = [];

    function matchedIndices() {
        return new Set(matches.map(card => card.index));
    }

    function startStudy(card) {
        const items = matches;
        studyAt(data.files.apkg, items, items.indexOf(card), (cursor, edit) => {
            if (matches !== items) return;
            page = Math.floor(cursor / size);
            render(items[cursor]);
            if (edit) openAt(items[cursor].index, matchedIndices());
        });
    }

    function render(focusCard) {
        const pages = Math.ceil(matches.length / size);
        let focus;
        page = Math.max(0, Math.min(page, pages - 1));
        byId('previewTitle').textContent = `题面预览 · ${matches.length} 条笔记`;
        list.replaceChildren();
        if (!matches.length) list.textContent = '没有匹配的题面，请调整或清除筛选。';
        for (const card of matches.slice(page * size, (page + 1) * size)) {
            const row = document.createElement('article');
            row.className = 'preview-card';
            const badge = document.createElement('span');
            badge.className = 'preview-card-type';
            badge.textContent = {qa: '问答', concept: '概念', cloze: '填空'}[card.type];
            if (card.bidirectional) badge.textContent += ' · 双向';
            if (card.answer_status === 'revised') badge.textContent += ' · 修订答案';
            if (card.answer_status === 'ambiguous') badge.textContent += ' · 同题多答未合并';
            if (data.files.apkg) badge.textContent += ` · ${card.card_count} 张卡`;
            if (card.repeated) {
                badge.classList.add('repeated');
                badge.textContent += ' · 相同题面';
            }
            const question = document.createElement('div');
            question.className = 'preview-card-front';
            question.textContent = card.front;
            const footer = document.createElement('div');
            footer.className = 'preview-footer';
            const source = document.createElement('small');
            const number = sourceFilter.hidden ? '' : (card.source_index + 1) + '. ';
            source.textContent = `第 ${card.index + 1} 条 · ${number}${card.source}`;
            const edit = document.createElement('button');
            edit.className = 'editor-button';
            edit.textContent = '查看与编辑';
            edit.setAttribute('aria-label', `查看与编辑第 ${card.index + 1} 条笔记`);
            // 即使全部可见题面都命中，筛选顺序也可能跳过已排除项或按相同题面重排。
            edit.onclick = () => openAt(card.index, filtered ? matchedIndices() : null);
            const actions = document.createElement('div');
            actions.className = 'preview-actions';
            if (data.files.apkg) {
                const study = document.createElement('button');
                study.type = 'button';
                study.className = 'editor-button';
                study.textContent = '自测';
                study.setAttribute('aria-label', '从第 ' + (card.index + 1) + ' 条笔记开始自测');
                study.onclick = () => startStudy(card);
                if (card === focusCard) focus = study;
                actions.append(study);
            }
            actions.append(edit);
            footer.append(source, actions);
            row.append(badge, question);
            if (data.files.apkg && card.cloze_warning) {
                const issue = document.createElement('small');
                issue.className = 'cloze-warning';
                issue.textContent = card.cloze_warning + '请检查原文或编辑笔记。';
                row.append(issue);
            }
            row.append(footer);
            list.appendChild(row);
        }
        byId('previewPages').hidden = pages < 2;
        byId('pageInfo').textContent = `第 ${page + 1} / ${pages} 页`;
        previous.disabled = page === 0;
        next.disabled = page + 1 >= pages;
        focus?.focus({preventScroll: true});
        focus?.closest('article').scrollIntoView({block: 'nearest'});
    }

    function filter() {
        const term = search.value.trim().toLowerCase();
        const candidates = sameFront.checked ? repeated : data.preview;
        matches = candidates.filter(card => (!type.value || card.type === type.value)
            && (!sourceFilter.value || card.source_index === Number(sourceFilter.value))
            && (!revisions.checked || card.answer_status)
            && (!warnings.checked || card.cloze_warning)
            && (!term || card.front.toLowerCase().includes(term) || card.source.toLowerCase().includes(term)));
        filtered = Boolean(term || type.value || sourceFilter.value || sameFront.checked || revisions.checked || warnings.checked);
        byId('filterActions').hidden = !filtered;
        batchEdit.hidden = !matches.length || matches.length === data.preview.length;
        batchEdit.textContent = `查看答案并批量处理 ${matches.length} 条`;
        render();
    }

    function update(result, edited) {
        data = result;
        // 文件名和页码都可能相同。沿用生成时的材料序号，排除整份后也不能切到其他文件。
        const selected = edited ? sourceFilter.value : '';
        sourceFilter.replaceChildren(new Option('全部材料', ''));
        sourceFilter.hidden = data.stats.files.length < 2;
        if (!sourceFilter.hidden) {
            data.stats.files.forEach((row, i) => {
                sourceFilter.add(new Option((i + 1) + '. ' + row.name + '（' + row.notes_generated + ' 条）', String(i)));
            });
            sourceFilter.value = selected;
        }
        const groups = new Map();
        for (const [position, card] of data.preview.entries()) {
            card.packageIndex = position;  // 排除笔记后与编辑器的原始序号不同。
            const key = card.type + ':' + card.front;
            if (!groups.has(key)) groups.set(key, []);
            groups.get(key).push(card);
        }
        repeated = [...groups.values()].filter(group => group.length > 1).flat();
        for (const card of repeated) card.repeated = true;
        byId('reviewFilter').hidden = !repeated.length;
        byId('reviewCount').textContent = `只看相同题面（${repeated.length} 条，已保留供核对）`;
        if (!repeated.length || !edited) sameFront.checked = false;
        const hasRevisions = data.preview.some(card => card.answer_status);
        byId('revisionFilter').hidden = !hasRevisions;
        if (!edited || !hasRevisions) revisions.checked = false;
        const risky = data.files.apkg ? data.preview.filter(card => card.cloze_warning).length : 0;
        byId('clozeFilter').hidden = !risky;
        byId('clozeWarningCount').textContent = '只看可能提示答案的填空（' + risky + ' 条，已保留原编号）';
        if (!edited || !risky) warnings.checked = false;
        if (!edited) {
            search.value = type.value = '';
            page = 0;
        }
        filter();
    }

    function go(delta) {
        page += delta;
        render();
        byId('preview').scrollIntoView({block: 'start'});
    }
    previous.onclick = () => go(-1);
    next.onclick = () => go(1);
    batchEdit.onclick = () => openAt(matches[0].index, matchedIndices());
    byId('clearFilter').onclick = () => {
        search.value = type.value = sourceFilter.value = '';
        sameFront.checked = revisions.checked = warnings.checked = false;
        page = 0;
        filter();
        search.focus();
    };
    search.oninput = type.onchange = sourceFilter.onchange = sameFront.onchange = revisions.onchange = warnings.onchange = () => {
        page = 0;
        filter();
    };
    return {update};
}
