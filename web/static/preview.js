// 搜索只使用服务端已遮住答案的题面。原始序号负责在筛选、翻页和排除后定位笔记。
function createQuestionPreview(openAt) {
    const byId = id => document.getElementById(id);
    const search = byId('questionSearch');
    const type = byId('questionType');
    const list = byId('previewCards');
    const previous = byId('prevPage');
    const next = byId('nextPage');
    const size = 5;
    let data, matches, page = 0;

    function render() {
        const pages = Math.ceil(matches.length / size);
        page = Math.max(0, Math.min(page, pages - 1));
        byId('previewTitle').textContent = `题面预览 · ${matches.length} 条笔记`;
        list.replaceChildren();
        if (!matches.length) list.textContent = '没有匹配的题面，请更换关键词或题型。';
        for (const card of matches.slice(page * size, (page + 1) * size)) {
            const row = document.createElement('article');
            row.className = 'preview-card';
            const badge = document.createElement('span');
            badge.className = 'preview-card-type';
            badge.textContent = {qa: '问答', concept: '概念', cloze: '填空'}[card.type];
            if (card.bidirectional) badge.textContent += ' · 双向';
            if (data.files.apkg) badge.textContent += ` · ${card.card_count} 张卡`;
            const question = document.createElement('div');
            question.className = 'preview-card-front';
            question.textContent = card.front;
            const footer = document.createElement('div');
            footer.className = 'preview-footer';
            const source = document.createElement('small');
            source.textContent = `第 ${card.index + 1} 条 · ${card.source}`;
            const edit = document.createElement('button');
            edit.className = 'editor-button';
            edit.textContent = '查看与编辑';
            edit.setAttribute('aria-label', `查看与编辑第 ${card.index + 1} 条笔记`);
            edit.onclick = () => openAt(card.index);
            footer.append(source, edit);
            row.append(badge, question, footer);
            list.appendChild(row);
        }
        byId('previewPages').hidden = pages < 2;
        byId('pageInfo').textContent = `第 ${page + 1} / ${pages} 页`;
        previous.disabled = page === 0;
        next.disabled = page + 1 >= pages;
    }

    function filter() {
        const term = search.value.trim().toLowerCase();
        matches = data.preview.filter(card => (!type.value || card.type === type.value)
            && (!term || card.front.toLowerCase().includes(term) || card.source.toLowerCase().includes(term)));
        render();
    }

    function update(result, edited) {
        data = result;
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
    search.oninput = type.onchange = () => {
        page = 0;
        filter();
    };
    return {update};
}
