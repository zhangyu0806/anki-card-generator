// 复用旧版文件列表的排序和移除操作。只在用户核对历史并确认后才合并。
function createReferenceRecovery(attach) {
    const panel = document.getElementById('historyRecovery');
    const button = document.getElementById('recoverHistory');
    const result = document.getElementById('historyResult');
    const fromEmpty = document.getElementById('fromEmpty');
    const standard = button.textContent;
    let compact = false;
    fromEmpty.onchange = updateMode;

    function updateMode() {
        button.textContent = fromEmpty.checked ? '确认从首批开始且均已导入，恢复对照' : standard;
        result.textContent = invalidOrder;
        button.disabled = fromEmpty.disabled = !!invalidOrder;
    }
    let files = [], controller, url, invalidOrder = '';

    function orderProblem(items) {
        const references = items.filter(file => /\.ankiref$/i.test(file.name));
        if (references.length > 1) {
            return '多份累计对照不能直接合并。逐批接续时，请移除旧对照，只保留覆盖已导入历史的那一份。'
                + '同批另存了多个筛选包时，保留首个已导入包的对照，再按导入顺序追加后续 APKG。';
        }
        if (references.length && references[0] !== items[0]) {
            return '第 ' + (items.indexOf(references[0]) + 1) + ' 份是累计对照，只能放在首位。'
                + '核对导入记录后，用「上移」调整顺序，后面只放尚未计入的已导入 APKG。';
        }
        return '';
    }

    function reset(items) {
        controller?.abort();
        controller = null;
        if (url) URL.revokeObjectURL(url);
        url = null;
        files = items;
        panel.hidden = !files.length;
        panel.open = files.length > 1;
        compact = false;
        invalidOrder = orderProblem(files);
        fromEmpty.checked = false;
        fromEmpty.parentElement.hidden = !/\.apkg$/i.test(files[0]?.name || '');
        updateMode();
    }

    function label() {
        if (invalidOrder) return '请核对累计对照 · ' + files.length + ' 份历史文件';
        if (files.length > 1) return '待恢复对照 · ' + files.length + ' 份历史文件';
        return /\.ankiref$/i.test(files[0].name) ? '重导时使用累计对照' : '重导时对照上一版卡包';
    }

    function explain(message, offerCompression = false) {
        if (offerCompression) {
            compact = true;
            button.textContent = '确认已导入，压缩累计对照';
        }
        document.getElementById('previousTools').open = true;
        panel.open = true;
        result.textContent = message;
        if (invalidOrder) result.focus();
        else if (!button.disabled) button.focus();
    }

    function blocked() {
        if (controller) return true;
        if (files.length < 2 && !fromEmpty.checked) return false;
        explain(invalidOrder || '请先核对文件顺序并恢复对照，再继续生成。');
        return true;
    }

    button.onclick = async () => {
        if (controller || !files.length || invalidOrder) return;
        const current = new AbortController();
        controller = current;
        button.disabled = fromEmpty.disabled = true;
        result.textContent = '正在核对历史卡包…';
        const body = new FormData();
        body.append('confirmed', '1');
        if (compact) body.append('compact', '1');
        if (fromEmpty.checked) body.append('from_empty', '1');
        for (const file of files) body.append('history', file);
        try {
            await checkBatchSize(body);
            if (controller !== current) return;
            const response = await fetch('/reference/recover', {method: 'POST', body, signal: current.signal});
            if (!response.ok) throw new Error((await response.json()).error);
            const count = Number(response.headers.get('X-Note-Count'));
            const blob = await response.blob();
            if (current !== controller) return;
            const verified = await matchesDownloadedFile(blob, response.headers.get('X-Reference-SHA256'));
            if (current !== controller) return;
            if (!Number.isSafeInteger(count) || count < 1 || !verified) {
                throw new Error('未能核对恢复结果，原文件列表未变。请在本机页面重试。');
            }
            const file = new File([blob], '历史对照-' + Date.now() + '.ankiref', {type: blob.type});
            const saving = compact ? '已节省 ' + Math.max(0, Math.floor((files[0].size - blob.size) / 1024)) + ' KB。' : '';
            attach(file, compact);
            const link = document.createElement('a');
            url = URL.createObjectURL(file);
            link.href = url;
            link.download = file.name;
            link.textContent = '保存恢复的对照文件';
            result.replaceChildren('已使用恢复的 ' + count + ' 条对照。' + saving + '文件含历史摘要，请勿分享。 ', link);
            link.focus();
        } catch (error) {
            if (current === controller) result.textContent = error.batchSize
                ? '历史文件合计超限，本次未发送。请先恢复较早几份的对照，再追加后续卡包。'
                : error.message || '恢复失败，请检查文件后重试。';
        } finally {
            if (current === controller) {
                controller = null;
                button.disabled = fromEmpty.disabled = false;
            }
        }
    };
    return {reset, label, blocked, explain};
}
