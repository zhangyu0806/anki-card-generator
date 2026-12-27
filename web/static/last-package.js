// 记住本页最近一批及从中另存的最后一个筛选包。用户确认实际导入哪份后才读取对照。
function createLastPackage(attach, enabled) {
    const area = document.getElementById('lastPackageArea');
    const use = document.getElementById('useLastPackage');
    const cancel = document.getElementById('cancelLastPackage');
    const info = document.getElementById('lastPackageInfo');
    const choice = document.getElementById('lastPackageChoice');
    const message = document.getElementById('lastPackageStatus');
    const label = document.getElementById('previousLabel');
    let selected = [], selectedLabel = label.textContent;
    let batch, filtered, controller;

    function chosen() {
        if (!filtered || choice.value === 'batch') return batch;
        if (choice.value === 'filtered') return filtered;
    }

    function stop() {
        controller?.abort();
        controller = null;
        use.disabled = !chosen();
        cancel.hidden = true;
        message.textContent = '';
    }

    function setPrevious(files, title) {
        // 即使从已选改成空列表，迟到的读取也不能重新附上文件。
        stop();
        if (filtered) choice.value = '';
        selected = files;
        selectedLabel = title;
        refresh();
    }

    function available() {
        return enabled() && batch && (!selected.length ||
            (selected.length === 1 && selected[0] === batch.previous));
    }

    function refresh() {
        area.hidden = !available();
        if (area.hidden) {
            stop();
            label.textContent = selectedLabel;
            return;
        }
        const latest = chosen();
        use.disabled = !latest || !!controller;
        if (filtered) {
            label.textContent = selected.length ? selectedLabel + ' · 可选择新对照' : '重导对照 · 选择已导入的卡包';
            info.textContent = latest ? latest.description + '对应文件 ' + latest.filename
                : '请核对实际导入的文件。这里只列出本次整批和最后一次筛选，其他筛选请另选同名 .ankiref。';
            use.textContent = !latest ? '先选择已导入的卡包' : latest === filtered
                ? '已导入筛选包，接续累计对照' : '已导入整批，接续' + (latest.reference ? '累计对照' : '卡包');
            return;
        }
        info.textContent = latest.description + '若只导入筛选包，请改选筛选结果对应的 .ankiref。';
        const name = latest.reference ? '累计对照' : '卡包';
        label.textContent = selected.length ? selectedLabel + ' · 可切换到本次' + name : '重导对照 · 可使用本页上次' + name;
        use.textContent = selected.length ? '已导入整批，改用本次' + name
            : latest.reference ? '用本页上次累计对照' : '用本页上次卡包对照';
    }

    function describe(data, mode, kind) {
        const {notes_generated: notes, cards_generated: cards} = data.stats;
        const time = new Date().toLocaleTimeString('zh-CN', {hour12: false});
        const latest = data.reference
            ? {url: data.reference.url, name: data.reference.filename, reference: true}
            : {url: data.download_urls.apkg, name: '本页 ' + time.replaceAll(':', '-') + ' · ' + notes + ' 条.apkg'};
        latest.mode = mode;
        latest.filename = data.files.apkg;
        latest.label = kind + ' · ' + notes + ' 条笔记 · ' + cards + ' 张卡';
        latest.description = time + ' ' + latest.label + ' · ' + mode
            + (data.reference ? '。累计对照 ' + data.reference.count + ' 条，请确认历次对应卡包都已导入。'
                : '。请确认是上次导入的版本，只对照实际导出的笔记。');
        return latest;
    }

    function remember(data, {bidirectional, previous}) {
        if (!data.files.apkg) return;
        stop();
        choice.hidden = true;
        choice.replaceChildren();
        filtered = null;
        batch = data.package_scope?.length && !data.reference ? null
            : describe(data, bidirectional ? '双向' : '单向', '整批');
        // 只允许接续生成本次整批时用过的同一个文件，不能用文件名判断。
        if (batch && data.stats.previous_package) batch.previous = previous[0];
        refresh();
    }

    function rememberSelection(data) {
        if (!batch || !data.files.apkg || !data.reference) return;
        stop();
        filtered = describe(data, batch.mode, '筛选');
        choice.replaceChildren(new Option('请选择实际导入的卡包', ''),
            new Option(batch.label, 'batch'), new Option(filtered.label, 'filtered'));
        choice.value = '';
        choice.hidden = false;
        refresh();
    }

    choice.onchange = () => {
        stop();
        refresh();
    };

    cancel.onclick = stop;
    use.onclick = async () => {
        const latest = chosen();
        if (!latest || !available() || controller) return;
        const current = new AbortController();
        controller = current;
        use.disabled = true;
        cancel.hidden = false;
        message.textContent = latest.reference ? '正在读取累计对照…' : '正在读取上次卡包…';
        try {
            const response = await fetch(latest.url, {
                mode: 'same-origin', redirect: 'error', cache: 'no-store', signal: current.signal
            });
            if (!response.ok) throw new Error();
            const blob = await response.blob();
            if (controller !== current || !available()) return;
            if (!blob.size) throw new Error();
            const file = new File([blob], latest.name, {type: 'application/octet-stream'});
            stop();
            attach(file);
        } catch {
            if (controller !== current) return;
            stop();
            message.textContent = '读取失败。可重试或点「添加旧版文件」选择已下载的 '
                + (latest.reference ? '.ankiref。' : 'APKG。');
        }
    };

    return {remember, rememberSelection, refresh, setPrevious, reading: () => !!controller};
}
