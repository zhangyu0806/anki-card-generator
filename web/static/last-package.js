// 只保留本页最近一批的下载信息。用户选好实际导入的包后才读取对应文件。
function createLastPackage(attach, enabled) {
    const area = document.getElementById('lastPackageArea');
    const use = document.getElementById('useLastPackage');
    const cancel = document.getElementById('cancelLastPackage');
    const info = document.getElementById('lastPackageInfo');
    const choice = document.getElementById('lastPackageChoice');
    const message = document.getElementById('lastPackageStatus');
    const label = document.getElementById('previousLabel');
    let selected = [], selectedLabel = label.textContent;
    const list = document.getElementById('filteredHistory');
    let batch, controller;
    const saved = [];

    // 只记录本页未被取消的 APKG 下载点击。浏览器不能判断是否下载或导入成功。
    document.getElementById('result').addEventListener('click', event => {
        if (!batch || event.defaultPrevented) return;
        const url = event.target.closest('a[download]')?.getAttribute('href');
        if (url && (url === batch.packageUrl || saved.some(entry => entry.packageUrl === url))) {
            batch.clicked = true;
        }
    });

    function confirmReference(files, sameMaterials) {
        if (!batch?.clicked || !available() || sameMaterials()) return true;
        // 同名 PDF 只用于提醒，绝不根据文件名切换对照。
        if (!selected.length && !files.some(file => batch.pdfNames.has(file.name))) return true;
        const state = selected.length ? '仍在使用较早的对照' : '还没有选旧版对照';
        if (confirm('材料已变动，你点过上批 APKG 的下载链接，当前' + state + '。'
                + '若已导入上批，换页或改答可能产生重复卡。\n'
                + '选「取消」核对上批并选择实际导入的版本，选「确定」按当前设置继续。')) return true;
        document.getElementById('previousTools').open = true;
        message.textContent = '已暂停生成。请核对实际导入的卡包，再继续。';
        (choice.hidden ? use : choice).focus();
        return false;
    }

    function chosen() {
        if (!saved.length || choice.value === 'batch') return batch ? [batch] : [];
        if (choice.value === 'filtered') return [saved.at(-1)];
        if (choice.value === 'history') return saved.filter(entry => entry.check.checked);
        return [];
    }

    function stop() {
        controller?.abort();
        controller = null;
        use.disabled = !chosen().length;
        cancel.hidden = true;
        message.textContent = '';
    }

    function setPrevious(files, title) {
        // 即使从已选改成空列表，迟到的读取也不能重新附上文件。
        stop();
        if (saved.length) choice.value = '';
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
        const packages = chosen(), [latest] = packages;
        use.disabled = !latest || !!controller;
        list.hidden = choice.value !== 'history';
        if (saved.length) {
            label.textContent = selected.length ? selectedLabel + ' · 可选择新对照' : '重导对照 · 选择已导入的卡包';
            if (!list.hidden) {
                info.textContent = '只勾选已成功导入的包。按另存顺序读取首份累计对照和后续 APKG，再核对顺序。';
                use.textContent = !latest ? '请先勾选已导入的包' : packages.length === 1
                    ? '接续这份累计对照' : '读取 ' + packages.length + ' 份，核对顺序';
                return;
            }
            info.textContent = latest ? latest.description + '对应文件 ' + latest.filename
                : '请按实际导入的文件选择。';
            if (saved.length > 1 && latest !== batch) {
                info.textContent += '同批筛选包的对照各自独立。导入多份请选「逐份勾选」。';
            }
            use.textContent = !latest ? '先选择已导入的卡包' : latest !== batch
                ? '已导入筛选包，接续累计对照' : '已导入' + batch.kind + '，接续' + (latest.reference ? '累计对照' : '卡包');
            return;
        }
        info.textContent = latest.description + '若只导入筛选包，请改选筛选结果对应的 .ankiref。';
        const name = latest.reference ? '累计对照' : '卡包';
        label.textContent = selected.length ? selectedLabel + ' · 可切换到本次' + name : '重导对照 · 可使用本页上次' + name;
        use.textContent = selected.length ? '已导入' + batch.kind + '，改用本次' + name
            : latest.reference ? '用本页上次累计对照' : '用本页上次卡包对照';
    }

    function describe(data, mode, kind) {
        const {notes_generated: notes, cards_generated: cards} = data.stats;
        const time = new Date().toLocaleTimeString('zh-CN', {hour12: false});
        const latest = data.reference
            ? {url: data.reference.url, name: data.reference.filename, reference: true}
            : {url: data.download_urls.apkg, name: '本页 ' + time.replaceAll(':', '-') + ' · ' + notes + ' 条.apkg'};
        latest.mode = mode;
        latest.kind = kind;
        latest.filename = data.files.apkg;
        latest.packageUrl = data.download_urls.apkg;
        latest.checksums = data.download_sha256;
        latest.label = kind + ' · ' + notes + ' 条笔记 · ' + cards + ' 张卡';
        latest.description = time + ' ' + latest.label + ' · ' + mode
            + (data.reference ? '。累计对照 ' + data.reference.count + ' 条，请确认历次对应卡包都已导入。'
                : '。请确认是上次导入的版本，只对照实际导出的笔记。');
        return latest;
    }

    function remember(data, {bidirectional, previous, files}) {
        if (!data.files.apkg && !data.no_changes) return;
        stop();
        choice.hidden = true;
        choice.replaceChildren();
        saved.length = 0;
        list.replaceChildren();
        batch = data.no_changes || (data.package_scope?.length && !data.reference) ? null
            : describe(data, bidirectional ? '双向' : '单向', data.package_scope?.includes('changes') ? '增量包' : '整批');
        // 只允许接续生成本次整批时用过的同一个文件，不能用文件名判断。
        if (batch) {
            if (data.stats.previous_package) batch.previous = previous[0];
            batch.pdfNames = new Set(files.map(file => file.name).filter(name => /\.pdf$/i.test(name)));
        }
        refresh();
    }

    function rememberSelection(data) {
        if (!batch || !data.files.apkg || !data.reference) return;
        stop();
        const filtered = describe(data, batch.mode, '筛选');
        for (const entry of saved) entry.check.checked = false;
        saved.push(filtered);
        const row = document.createElement('label');
        const check = document.createElement('input');
        filtered.check = check;
        check.type = 'checkbox';
        const text = document.createElement('small');
        text.textContent = saved.length + '. ' + filtered.label;
        const filename = document.createElement('span');
        filename.title = filename.textContent = filtered.filename;
        text.append(filename);
        row.append(check, text);
        list.append(row);
        choice.replaceChildren(new Option('请选择实际导入的卡包', ''), new Option(batch.label, 'batch'),
            new Option((saved.length > 1 ? '最后一份' : '') + filtered.label, 'filtered'));
        if (saved.length > 1) choice.add(new Option('逐份勾选已导入的筛选包', 'history'));
        choice.value = '';
        choice.hidden = false;
        refresh();
    }

    list.onchange = choice.onchange = event => {
        if (event.target === choice) {
            for (const entry of saved) entry.check.checked = false;
        }
        stop();
        refresh();
    };

    cancel.onclick = stop;
    use.onclick = async () => {
        const packages = chosen(), [latest] = packages;
        if (!latest || !available() || controller) return;
        const current = new AbortController();
        controller = current;
        use.disabled = true;
        cancel.hidden = false;
        message.textContent = latest.reference ? '正在读取累计对照…' : '正在读取上次卡包…';
        try {
            const files = [];
            let size = 0;
            for (const entry of packages) {
                // 各次另存基于同一旧版。首份之后只能补入实际卡包，不能用另一份累计对照覆盖。
                const first = !files.length;
                if (!first) message.textContent = '正在读取卡包 ' + (files.length + 1) + '/' + packages.length;
                const response = await fetch(first ? entry.url : entry.packageUrl, {
                    mode: 'same-origin', redirect: 'error', cache: 'no-store', signal: current.signal
                });
                if (controller !== current || !available()) return;
                if (!response.ok) throw new Error();
                const limit = Number(document.body.dataset.uploadLimit) || Infinity;
                const blob = size + Number(response.headers.get('Content-Length')) >= limit
                    ? null : await response.blob();
                if (controller !== current || !available()) return;
                if (!blob || size + blob.size >= limit) {
                    stop();
                    message.textContent = packages.length > 1 ? '合计太大，请先恢复较早几份的对照，再追加后续卡包。'
                        : '卡包太大，请改选上次实际导入的累计对照。';
                    return;
                }
                const key = first && entry.reference ? 'reference' : 'apkg';
                const verified = await matchesDownloadedFile(blob, entry.checksums?.[key]);
                if (controller !== current || !available()) return;
                if (!verified) {
                    stop();
                    message.textContent = '未能核对文件与本批导出是否一致，原对照未变。请在本机页面重试，或手动添加实际导入的文件。';
                    return;
                }
                size += blob.size;
                files.push(new File([blob], first ? entry.name : entry.filename, {type: 'application/octet-stream'}));
            }
            stop();
            attach(files);
            if (files.length > 1) document.getElementById('recoverHistory').focus();
        } catch {
            if (controller !== current) return;
            stop();
            message.textContent = packages.length > 1
                ? '读取失败，原对照未变。可重试或手动添加首份 .ankiref 和后续已导入的 APKG。'
                : '读取失败。可重试或点「添加旧版文件」选择已下载的 '
                + (latest.reference ? '.ankiref。' : 'APKG。');
        }
    };

    return {remember, rememberSelection, refresh, setPrevious, confirmReference, reading: () => !!controller};
}
