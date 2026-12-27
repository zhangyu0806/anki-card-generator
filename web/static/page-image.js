// 只有补录窗口明确请求才加载一页原图。切换文件或页码后不能显示旧图。
function createPageImage(dialog, page, currentFile, rotation) {
    const byId = id => document.getElementById(id);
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

    scale.oninput = resize;
    zoom.onclick = () => {
        const expanded = zoomTools.hidden;
        zoomTools.hidden = !expanded;
        zoom.setAttribute('aria-pressed', String(expanded));
        zoom.textContent = expanded ? '适合宽度' : '放大';
        resize();
    };

    // 窄屏上只滚动到另一处，不重新载图，也不改变图片内部的缩放、滚动和文字选区。
    byId('toPageText').onclick = () => {
        byId('pageTextValue').focus({preventScroll: true});
        byId('pageTextHeading').scrollIntoView({block: 'start'});
    };
    byId('toPageImage').onclick = () => {
        viewport.focus({preventScroll: true});
        panel.scrollIntoView({block: 'start'});
    };

    toggle.onclick = async () => {
        if (controller || url) return reset();
        if (!page.reportValidity()) return;
        const current = new AbortController();
        controller = current;
        toggle.textContent = '取消读图';
        status.textContent = '正在读取本页…';
        const body = new FormData();
        body.append('file', currentFile());
        body.append('page', String(page.valueAsNumber));
        body.append('rotation', rotation.value);
        try {
            const response = await fetch('/pdf/page-image', {
                method: 'POST', body, signal: current.signal, cache: 'no-store'
            });
            if (!response.ok) {
                const data = await response.json();
                if (controller === current) {
                    reset();
                    status.textContent = data.error || '原页读取失败，请重试。';
                }
                return;
            }
            const blob = await response.blob();
            if (controller !== current) return;
            url = URL.createObjectURL(blob);
            image.src = url;
            await image.decode();
            if (controller !== current) return;
            controller = null;
            status.textContent = '';
            toggle.textContent = '收起原页';
            toggle.setAttribute('aria-expanded', 'true');
            image.alt = 'PDF 第 ' + page.valueAsNumber + ' 页原图';
            panel.hidden = false;
            dialog.classList.add('with-image');
            // 隐藏时浏览器可能忽略滚动，换页后必须从新页开头开始核对。
            viewport.scrollTo(0, 0);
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
    return {reset, rotate};
}
