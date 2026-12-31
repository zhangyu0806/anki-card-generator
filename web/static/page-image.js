// 只按用户要求载入一页。补录和笔记编辑各自管理原图、缩放和未完成的请求。
function createPageImage(dialog, target, rotation, prefix = '') {
    const byId = id => document.getElementById(prefix + id);
    const toggle = byId('showPageImage'), panel = byId('pageImagePanel');
    const image = byId('pageImage'), zoom = byId('zoomPageImage');
    const viewport = byId('pageImageViewport'), zoomTools = byId('pageScaleControls');
    const scale = byId('pageScale'), percent = byId('pageScalePercent');
    const status = byId('pageImageStatus');
    let controller, url;

    function reset() {
        controller?.abort();
        controller = null;
        if (url) URL.revokeObjectURL(url);
        url = null;
        image.removeAttribute('src');
        image.alt = '';
        image.style.removeProperty('width');
        zoomTools.hidden = true;
        scale.value = scale.defaultValue;
        zoom.setAttribute('aria-pressed', 'false');
        zoom.textContent = '放大';
        toggle.textContent = '查看原页';
        toggle.setAttribute('aria-expanded', 'false');
        panel.hidden = true;
        dialog.classList.remove('with-image');
        status.textContent = '';
    }

    function resize() {
        // 保持已滚动到的阅读位置；从页首放大时继续显示开头。
        function center(offset, visible, length) {
            return offset && length ? (offset + visible / 2) / length : 0;
        }
        const x = center(viewport.scrollLeft, viewport.clientWidth, image.offsetWidth);
        const y = center(viewport.scrollTop, viewport.clientHeight, image.offsetHeight);
        const size = scale.value + '%';
        percent.textContent = size;
        scale.setAttribute('aria-valuetext', size);
        image.style.width = zoomTools.hidden ? '' : size;
        viewport.scrollTo(Math.max(0, x * image.offsetWidth - viewport.clientWidth / 2),
            Math.max(0, y * image.offsetHeight - viewport.clientHeight / 2));
    }

    function reveal(block = 'nearest') {
        if (!prefix || panel.hidden || dialog.querySelector('textarea:focus')) return;
        if (matchMedia('(max-width: 819px)').matches) viewport.scrollIntoView({block});
    }

    scale.oninput = resize;
    zoom.onclick = () => {
        const expanded = zoomTools.hidden;
        zoomTools.hidden = !expanded;
        zoom.setAttribute('aria-pressed', String(expanded));
        zoom.textContent = expanded ? '适合宽度' : '放大';
        resize();
        reveal();
    };

    toggle.onclick = async () => {
        if (controller || url) return reset();
        const page = target();
        if (!page) return;
        const current = new AbortController();
        controller = current;
        toggle.textContent = '取消读图';
        status.textContent = '正在读取本页…';
        const body = new FormData();
        body.append('file', page.file);
        body.append('page', String(page.number));
        body.append('rotation', rotation.value);
        try {
            const key = globalThis.crypto?.getRandomValues ? newBatchKey() : null;
            const response = await fetch('/pdf/page-image', {
                method: 'POST', body, signal: current.signal, cache: 'no-store', redirect: 'error',
                headers: key ? {'X-Anki-Batch': key} : {}
            });
            if (!response.ok) {
                const data = await response.json();
                if (controller === current) {
                    reset();
                    status.textContent = data.error || '原页读取失败，请重试。';
                }
                return;
            }
            // 能正常解码的 PNG 也可能来自上一页或上一次旋转。
            if (response.headers.get('Content-Type')?.split(';')[0].trim() !== 'image/png') throw new Error();
            const bytes = await readBatchBytes(response, key);
            if (controller !== current) return;
            url = URL.createObjectURL(new Blob([bytes], {type: 'image/png'}));
            image.src = url;
            await image.decode();
            if (controller !== current) return;
            controller = null;
            status.textContent = '';
            toggle.textContent = '收起原页';
            toggle.setAttribute('aria-expanded', 'true');
            image.alt = 'PDF 第 ' + page.number + ' 页原图';
            panel.hidden = false;
            dialog.classList.add('with-image');
            // 隐藏时浏览器可能忽略滚动，换页后必须从新页开头开始核对。
            viewport.scrollTo(0, 0);
            reveal();
        } catch {
            if (controller !== current) return;
            reset();
            status.textContent = '无法显示原页图像，请重试或打开原 PDF 核对。';
        }
    };
    function rotate() {
        // 仅在用户已打开或正在载入原页时重绘。撤销旧请求，避免迟到的原图覆盖新方向。
        if (!controller && !url) return;
        reset();
        toggle.click();
    }
    return {reset, rotate, reveal};
}

function createNoteImage(dialog, rotationFor) {
    const box = document.getElementById('notePage');
    const rotation = document.getElementById('noteRotation');
    const label = document.getElementById('notePageLabel');
    const choice = document.getElementById('notePageChoice');
    let current, pages = [];
    const viewer = createPageImage(dialog, () => current, rotation, 'note-');
    rotation.onchange = viewer.rotate;
    function viewPage(page) {
        current = page;
        rotation.value = String(rotationFor(page.file, page.number));
    }
    choice.onchange = () => {
        viewPage(pages[choice.selectedIndex]);
        viewer.rotate();
    };

    function reset() {
        current = null;
        pages = [];
        choice.hidden = true;
        choice.replaceChildren();
        viewer.reset();
        box.hidden = true;
        label.textContent = '';
        rotation.value = '0';
    }

    function select(source, note, transcript) {
        // 只使用本批原题的文件对象和原页码，同名文件不能互相代替。连续核对同一页时保留阅读位置。
        const files = source.getAll('file');
        const next = [];
        for (const row of [transcript, note]) {
            const number = row?.source_page;
            if (!Number.isInteger(number) || number < 1) continue;
            const file = files[row.source_index];
            if (!file || !/\.pdf$/i.test(file.name)) continue;
            const prefix = files.length > 1 ? '第 ' + (row.source_index + 1) + ' 份 · ' : '';
            const kind = row === transcript ? '补录页 · ' : transcript ? '来源页 · ' : '';
            next.push({file, number, text: kind + prefix + '第 ' + number + ' 页'});
        }
        if (next.length === pages.length && next.every((p, i) => p.file === pages[i].file && p.text === pages[i].text)) return;
        reset();
        if (!next.length) return;
        pages = next;
        viewPage(pages[0]);
        if (pages.length > 1) {
            pages.forEach((p, i) => choice.add(new Option(p.text, String(i))));
            choice.hidden = false;
        } else if (transcript || files.length > 1) label.textContent = current.text;
        box.hidden = false;
    }
    return {select, reset, reveal: viewer.reveal};
}
