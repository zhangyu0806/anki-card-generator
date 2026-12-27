// 只记住本页最近一次整批导出的位置。筛选下载不经过这里。直到主动选择才读取卡包。
function createLastPackage(attach, enabled) {
    const area = document.getElementById('lastPackageArea');
    const use = document.getElementById('useLastPackage');
    const cancel = document.getElementById('cancelLastPackage');
    const info = document.getElementById('lastPackageInfo');
    const message = document.getElementById('lastPackageStatus');
    const label = document.getElementById('previousLabel');
    let selected = [], selectedLabel = label.textContent;
    let latest, controller;

    function stop() {
        controller?.abort();
        controller = null;
        use.disabled = false;
        cancel.hidden = true;
        message.textContent = '';
    }

    function setPrevious(files, title) {
        // 即使从已选改成空列表，迟到的读取也不能重新附上文件。
        stop();
        selected = files;
        selectedLabel = title;
        refresh();
    }

    function available() {
        return enabled() && latest && (!selected.length ||
            (selected.length === 1 && selected[0] === latest.previous));
    }

    function refresh() {
        area.hidden = !available();
        if (area.hidden) {
            stop();
            label.textContent = selectedLabel;
            return;
        }
        const name = latest.reference ? '累计对照' : '卡包';
        label.textContent = selected.length ? selectedLabel + ' · 可切换到本次' + name : '重导对照 · 可使用本页上次' + name;
        use.textContent = selected.length ? '已导入整批，改用本次' + name
            : latest.reference ? '用本页上次累计对照' : '用本页上次卡包对照';
    }

    function remember(data, {bidirectional, previous}) {
        if (!data.files.apkg) return;
        stop();
        if (data.package_scope?.length && !data.reference) {
            latest = null;
            refresh();
            return;
        }
        const {notes_generated: notes, cards_generated: cards} = data.stats;
        const time = new Date().toLocaleTimeString('zh-CN', {hour12: false});
        const mode = bidirectional ? '双向' : '单向';
        latest = data.reference
            ? {url: data.reference.url, name: data.reference.filename, reference: true}
            : {url: data.download_urls.apkg, name: '本页 ' + time.replaceAll(':', '-') + ' · ' + notes + ' 条.apkg'};
        // 只允许接续生成本次整批时用过的同一个文件，不能用文件名判断。
        if (data.stats.previous_package) latest.previous = previous[0];
        info.textContent = time + ' 整批生成 · ' + notes + ' 条笔记 · ' + cards + ' 张卡 · ' + mode
            + (data.reference ? '。累计对照 ' + data.reference.count + ' 条，请确认历次对应卡包都已导入。'
                : '。请确认是上次导入的版本，只对照实际导出的笔记。')
            + '若只导入筛选包，请改选筛选结果对应的 .ankiref。';
        refresh();
    }

    cancel.onclick = stop;
    use.onclick = async () => {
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

    return {remember, refresh, setPrevious, reading: () => !!controller};
}
