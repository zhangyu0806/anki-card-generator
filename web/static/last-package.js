// 只记住本页最近一次整批导出的位置。筛选下载不经过这里。直到主动选择才读取卡包。
function createLastPackage(attach, available) {
    const area = document.getElementById('lastPackageArea');
    const use = document.getElementById('useLastPackage');
    const cancel = document.getElementById('cancelLastPackage');
    const info = document.getElementById('lastPackageInfo');
    const message = document.getElementById('lastPackageStatus');
    const label = document.getElementById('previousLabel');
    const initialLabel = label.textContent;
    let latest, controller;

    function stop() {
        controller?.abort();
        controller = null;
        use.disabled = false;
        cancel.hidden = true;
        message.textContent = '';
    }

    function refresh() {
        area.hidden = !latest || !available();
        if (area.hidden) stop();
        if (available()) label.textContent = latest ? '重导对照 · 可使用本页上次卡包' : initialLabel;
    }

    function remember(data, direction) {
        if (!data.files.apkg) return;
        stop();
        const {notes_generated: notes, cards_generated: cards} = data.stats;
        const time = new Date().toLocaleTimeString('zh-CN', {hour12: false});
        const mode = direction ? '双向' : '单向';
        latest = {url: data.download_urls.apkg, name: '本页 ' + time.replaceAll(':', '-') + ' · ' + notes + ' 条.apkg'};
        info.textContent = time + ' 生成 · ' + notes + ' 条笔记 · ' + cards + ' 张卡 · ' + mode
            + '。请确认是上次导入的版本，只对照实际导出的笔记。';
        refresh();
    }

    cancel.onclick = stop;
    use.onclick = async () => {
        if (!latest || !available() || controller) return;
        const current = new AbortController();
        controller = current;
        use.disabled = true;
        cancel.hidden = false;
        message.textContent = '正在读取上次卡包…';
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
            message.textContent = '无法读取上次卡包。可重试或点「添加旧版文件」选择已下载的 APKG。';
        }
    };

    return {remember, refresh, reading: () => !!controller};
}
