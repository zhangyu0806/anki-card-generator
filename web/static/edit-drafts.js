// 小草稿仍直接下载一份 JSON。大草稿分份保存同一份原文，凑齐全部文件后才交给编辑器。
function createEditDraftFiles() {
    const maxBytes = 8 * 1024 * 1024;
    const format = 'anki-card-generator/edits-part-v1';
    const json = value => new Blob([value], {type: 'application/json'});

    function save(blob, name) {
        const link = document.createElement('a');
        link.href = URL.createObjectURL(blob);
        link.download = name + '.json';
        link.click();
        setTimeout(() => URL.revokeObjectURL(link.href), 1000);
    }

    function download(file, container, complete) {
        container.replaceChildren();
        const content = JSON.stringify(file);
        const blob = json(content);
        const name = 'anki-edits-' + Date.now();
        if (blob.size <= maxBytes) {
            save(blob, name);
            complete();
            return;
        }

        // JSON 原文中的控制字符已经转义。每个 UTF-16 单元至多占 3 个 UTF-8 字节，
        // 再次转义引号和反斜杠也只需 2 字节。留出外层字段，并避免拆开代理对。
        const length = Math.floor((maxBytes - 1024) / 3);
        const parts = [];
        for (let start = 0; start < content.length;) {
            let end = Math.min(start + length, content.length);
            if (/[\ud800-\udbff]/.test(content[end - 1])) end--;
            parts.push(content.slice(start, end));
            start = end;
        }
        const group = [...crypto.getRandomValues(new Uint32Array(4))].join('-');
        const total = parts.length, sent = new Set();
        const message = document.createElement('small');
        message.textContent = '草稿超过 8 MB，请逐份下载。恢复时需一次选齐这组文件。继续编辑后请重新备份整组。';
        container.append(message);
        parts.forEach((text, i) => {
            const number = i + 1;
            const button = document.createElement('button');
            button.type = 'button';
            button.className = 'editor-button';
            const label = '第 ' + number + ' / ' + total + ' 份';
            button.textContent = '下载' + label;
            button.onclick = () => {
                save(json(JSON.stringify({format, group, number, total, text})), name + '-' + number + '-of-' + total);
                button.textContent = '重新下载' + label;
                sent.add(number);
                if (sent.size === total) complete();
            };
            container.append(button);
        });
    }

    async function read(files) {
        const mismatch = '请一次选齐同一组编辑草稿的所有分份，不要混入其他草稿或重复文件。本次未恢复。';
        const parts = new Map();
        let group;
        for (const file of files) {
            if (file.size > maxBytes) throw new Error('每份编辑草稿不能超过 8 MB。');
            const raw = await file.arrayBuffer();
            let content;
            try {
                content = new TextDecoder('utf-8', {fatal: true}).decode(raw);
            } catch {
                throw new Error('草稿不是有效的 UTF-8 文件，本次未恢复。请重新选择完好的 JSON 文件。');
            }
            const part = JSON.parse(content);
            if (files.length === 1 && part?.format !== format) return part;
            if (part?.format !== format || typeof part.group !== 'string' || !part.group
                || (parts.size && part.group !== group) || part.total !== files.length || part.total < 2
                || !Number.isInteger(part.number) || part.number < 1 || part.number > part.total
                || parts.has(part.number) || typeof part.text !== 'string' || !part.text) throw new Error(mismatch);
            group = part.group;
            parts.set(part.number, part.text);
        }
        return JSON.parse(Array.from({length: files.length}, (_, i) => parts.get(i + 1)).join(''));
    }
    return {download, read};
}
