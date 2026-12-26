// 编辑器只试看当前修改。预览自测沿用打开时的筛选顺序，并按下载包中的序号读取。
function createCardReview(send) {
    const byId = id => document.getElementById(id);
    const modal = byId('review'), title = byId('reviewTitle'), progress = byId('reviewProgress');
    const question = byId('reviewQuestion'), answer = byId('reviewAnswer'), pane = byId('reviewText');
    const previous = byId('prevReview'), next = byId('nextReview'), flip = byId('showAnswer');
    const back = byId('closeReview'), edit = byId('editReview');
    const meta = byId('reviewMeta'), mark = byId('markReview');
    let session;

    function close(editNote = false) {
        const current = session;
        current?.controller.abort();
        session = null;
        modal.close();
        meta.hidden = answer.hidden = true;
        mark.checked = false;
        progress.textContent = question.textContent = answer.textContent = '';
        current?.onReturn?.(current.cursor, editNote, current.marksChanged);
    }

    // 到达笔记边界时，前进到下一题首张卡，后退到上一题末张卡。
    function step(delta) {
        let position = session.position + delta;
        let {cursor, items} = session;
        if (items && position < 0) {
            cursor--;
            position = items[cursor].card_count - 1;
        } else if (items && position >= items[cursor].card_count) {
            cursor++;
            position = 0;
        }
        show(position, false, cursor);
    }

    function hideAnswer() {
        answer.hidden = true;
        answer.textContent = '';
        flip.textContent = '显示答案';
        pane.scrollTop = 0;
    }

    async function show(position, reveal = false, cursor = session.cursor) {
        const current = session;
        const {items, controller} = current;
        const item = items?.[cursor];
        const focused = document.activeElement;
        previous.disabled = next.disabled = flip.disabled = edit.disabled = mark.disabled = true;
        if (!reveal || current.retry) {
            title.textContent = '正在读取卡片…';
            progress.textContent = question.textContent = '';
            hideAnswer();
        }
        current.retry = null;
        try {
            const side = item ? await send('/study', {
                filename: current.filename, index: item.packageIndex, position, reveal
            }, controller.signal) : await send('/review', {...current.note, position, reveal}, controller.signal);
            if (controller.signal.aborted) return;
            // 下一张仍在读取时退出，返回最后真正看到的笔记。
            current.cursor = cursor;
            current.position = position;
            meta.hidden = !items;
            mark.checked = !!item?.marked;
            edit.disabled = mark.disabled = false;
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
            pane.scrollTop = reveal ? answer.offsetTop - pane.offsetTop : 0;
            // 等待时临时禁用按钮会让浏览器丢失焦点。保留用户主动移到返回按钮的焦点。
            if (![back, edit].includes(document.activeElement) && [flip, previous, next].includes(focused)) {
                (focused.disabled ? flip : focused).focus({preventScroll: true});
            }
        } catch (err) {
            if (controller.signal.aborted) return;
            if (current.onError) {
                close();
                current.onError(err);
            } else {
                title.textContent = '无法自测';
                meta.hidden = true;
                progress.textContent = '';
                question.textContent = err.message;
                // 重试目标与最后成功展示的笔记分开，退出时仍返回后者。
                current.retry = {position, reveal, cursor};
                flip.textContent = reveal ? '重试翻面' : '重试读题';
                flip.disabled = false;
                if (document.activeElement !== back) flip.focus({preventScroll: true});
            }
        }
    }

    back.onclick = () => close();
    edit.onclick = () => close(true);
    mark.onchange = () => {
        // 一条笔记的正反向或多个填空编号一起标记。关闭自测后再刷新筛选列表。
        session.items[session.cursor].marked = mark.checked;
        session.marksChanged = true;
    };
    modal.oncancel = event => { event.preventDefault(); close(); };
    flip.onclick = () => {
        const retry = session.retry;
        if (retry) show(retry.position, retry.reveal, retry.cursor);
        else if (answer.hidden) show(session.position, true);
        else hideAnswer();
    };
    previous.onclick = () => step(-1);
    next.onclick = () => step(1);
    modal.onkeydown = event => {
        if (event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
        if (event.key === 'ArrowLeft' || event.key === 'ArrowRight') {
            event.preventDefault();
            (event.key === 'ArrowLeft' ? previous : next).click();
        }
    };

    function start(options) {
        session = {...options, controller: new AbortController()};
        back.textContent = options.note ? '返回编辑' : '返回预览';
        // 先打开可取消的模态框。浏览器会暂停下层编辑，关闭后自动恢复焦点。
        modal.showModal();
        show(0);
    }

    function study(filename, items, cursor, onReturn) {
        start({filename, items, cursor, onReturn});
    }

    function draft(note, onError) {
        start({note, onError});
    }
    return {study, draft};
}
