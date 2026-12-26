// 编辑器只试看当前修改。预览自测沿用打开时的筛选顺序，并按下载包中的序号读取。
function createCardReview(send) {
    const byId = id => document.getElementById(id);
    const modal = byId('review'), title = byId('reviewTitle'), progress = byId('reviewProgress');
    const question = byId('reviewQuestion'), answer = byId('reviewAnswer'), pane = byId('reviewText');
    const previous = byId('prevReview'), next = byId('nextReview'), flip = byId('showAnswer');
    const back = byId('closeReview');
    let session;

    function close() {
        session?.controller.abort();
        session = null;
        modal.close();
        progress.hidden = answer.hidden = true;
        progress.textContent = question.textContent = answer.textContent = '';
    }

    // 到达笔记边界时，前进到下一题首张卡，后退到上一题末张卡。
    function step(delta) {
        let position = session.position + delta;
        const items = session.items;
        if (items && position < 0) {
            session.cursor--;
            position = items[session.cursor].card_count - 1;
        } else if (items && position >= items[session.cursor].card_count) {
            session.cursor++;
            position = 0;
        }
        show(position);
    }

    async function show(position, reveal = false) {
        const current = session;
        const {items, cursor, controller} = current;
        const item = items?.[cursor];
        const focused = document.activeElement;
        previous.disabled = next.disabled = flip.disabled = true;
        answer.hidden = true;
        answer.textContent = '';
        try {
            const side = item ? await send('/study', {
                filename: current.filename, index: item.packageIndex, position, reveal
            }, controller.signal) : await send('/review', {...current.note, position, reveal}, controller.signal);
            if (controller.signal.aborted) return;
            current.position = position;
            progress.hidden = !items;
            progress.textContent = item ? '第 ' + (item.index + 1) + ' 条笔记 · 当前列表 '
                + (cursor + 1) + ' / ' + items.length : '';
            title.textContent = side.label + ' · ' + (position + 1) + ' / ' + side.count;
            question.textContent = side.question;
            answer.textContent = side.answer ?? '';
            answer.hidden = !reveal;
            flip.textContent = reveal ? '隐藏答案' : '显示答案';
            flip.disabled = false;
            previous.disabled = position === 0 && (!items || cursor === 0);
            next.disabled = position + 1 === side.count && (!items || cursor + 1 === items.length);
            if (!modal.open) modal.showModal();
            pane.scrollTop = reveal ? answer.offsetTop - pane.offsetTop : 0;
            // 等待时临时禁用按钮会让浏览器丢失焦点。保留用户主动移到返回按钮的焦点。
            if (document.activeElement !== back && [flip, previous, next].includes(focused)) {
                (focused.disabled ? flip : focused).focus({preventScroll: true});
            }
        } catch (err) {
            if (controller.signal.aborted) return;
            if (current.onError) {
                close();
                current.onError(err);
            } else {
                title.textContent = '无法自测';
                progress.hidden = true;
                question.textContent = err.message;
            }
        }
    }

    back.onclick = close;
    modal.oncancel = event => { event.preventDefault(); close(); };
    flip.onclick = () => show(session.position, answer.hidden);
    previous.onclick = () => step(-1);
    next.onclick = () => step(1);
    modal.onkeydown = event => {
        if (event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
        if (event.key === 'ArrowLeft' || event.key === 'ArrowRight') {
            event.preventDefault();
            (event.key === 'ArrowLeft' ? previous : next).click();
        }
    };

    function study(filename, items, cursor) {
        session = {filename, items, cursor, controller: new AbortController()};
        back.textContent = '返回预览';
        title.textContent = '正在读取卡片…';
        flip.textContent = '显示答案';
        modal.showModal();
        show(0);
    }

    function draft(note, onError) {
        session = {note, onError, controller: new AbortController()};
        back.textContent = '返回编辑';
        return show(0);
    }
    return {study, draft};
}
