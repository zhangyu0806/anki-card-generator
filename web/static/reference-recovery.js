// 复用旧版文件列表的排序和移除操作。只在用户核对历史并确认后才合并。
function createReferenceRecovery(attach) {
    const panel = document.getElementById('historyRecovery');
    const button = document.getElementById('recoverHistory');
    const result = document.getElementById('historyResult');
    const fromEmpty = document.getElementById('fromEmpty');
    const standard = button.textContent;
    fromEmpty.onchange = updateMode;

    function updateMode() {
        button.textContent = fromEmpty.checked ? '确认从首批开始且均已导入，恢复对照' : standard;
        result.replaceChildren();
    }
    let files = [], controller, url;

    function reset(items) {
        controller?.abort();
        controller = null;
        if (url) URL.revokeObjectURL(url);
        url = null;
        files = items;
        panel.hidden = !files.length;
        panel.open = files.length > 1;
        button.disabled = fromEmpty.disabled = false;
        fromEmpty.checked = false;
        fromEmpty.parentElement.hidden = !/\.apkg$/i.test(files[0]?.name || '');
        updateMode();
    }

    function label() {
        if (files.length > 1) return '待恢复对照 · ' + files.length + ' 份历史文件';
        return /\.ankiref$/i.test(files[0].name) ? '重导时使用累计对照' : '重导时对照上一版卡包';
    }

    function explain(message) {
        document.getElementById('previousTools').open = true;
        panel.open = true;
        result.textContent = message;
        if (!button.disabled) button.focus();
    }

    function blocked() {
        if (controller) return true;
        if (files.length < 2 && !fromEmpty.checked) return false;
        explain('请先核对文件顺序并恢复对照，再继续生成。');
        return true;
    }

    button.onclick = async () => {
        if (controller || !files.length) return;
        const current = new AbortController();
        controller = current;
        button.disabled = fromEmpty.disabled = true;
        result.textContent = '正在核对历史卡包…';
        const body = new FormData();
        body.append('confirmed', '1');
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
            if (!Number.isSafeInteger(count) || count < 1 || !blob.size) throw new Error('恢复失败，请重新选择文件。');
            const file = new File([blob], '历史对照-' + Date.now() + '.ankiref', {type: blob.type});
            attach(file);
            const link = document.createElement('a');
            url = URL.createObjectURL(file);
            link.href = url;
            link.download = file.name;
            link.textContent = '保存恢复的对照文件';
            result.replaceChildren('已使用恢复的 ' + count + ' 条对照。文件含历史摘要，请勿分享。 ', link);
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
