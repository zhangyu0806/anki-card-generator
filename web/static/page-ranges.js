// 页码跟随原文件对象，不能按文件名或列表下标保存。同名教材也可以分别选页。
function createPageRanges(inputId, toggleId, onChange) {
    const input = document.getElementById(inputId);
    const toggle = document.getElementById(toggleId);
    const area = input.closest('.page-options');
    const list = area.querySelector('.range-groups');
    const prefix = toggle.dataset.prefix || '';
    let entries = [];
    let pages = new WeakMap();

    function render() {
        area.hidden = entries.length === 0;
        toggle.parentElement.hidden = entries.length < 2;
        input.hidden = input.labels[0].hidden = toggle.checked;
        input.disabled = area.hidden || toggle.checked;
        list.hidden = !toggle.checked;
        list.replaceChildren();
        if (!toggle.checked) return;
        for (const {file, number} of entries) {
            const label = document.createElement('label');
            const name = prefix + '第 ' + number + ' 份 ' + file.name;
            label.textContent = name;
            const field = document.createElement('input');
            field.type = 'text';
            field.className = 'option-input';
            field.placeholder = input.placeholder;
            field.autocomplete = 'off';
            field.setAttribute('aria-label', name + ' 页码');
            field.value = pages.get(file) ?? '';
            field.oninput = () => {
                pages.set(file, field.value);
                onChange();
            };
            label.append(field);
            list.append(label);
        }
    }

    function bindGroups() {
        const groups = input.value.split(/[|｜]/).map(part => part.trim());
        if (groups.length < 2 || groups.length !== entries.length || !groups.every(Boolean)) return;
        entries.forEach(({file}, i) => pages.set(file, groups[i] === '*' ? '' : groups[i]));
        input.value = '';
        toggle.checked = true;
    }

    function setFiles(files, restore) {
        // 在换序前绑定粘贴的分组页码。失焦时展开列表会挤走正在点击的按钮。
        if (!toggle.checked && restore === undefined) bindGroups();
        entries = files.flatMap((file, i) => /\.pdf$/i.test(file.name) ? [{file, number: i + 1}] : []);
        if (restore !== undefined) {
            toggle.checked = false;
            input.value = restore;
            pages = new WeakMap();
            bindGroups();
        }
        if (entries.length === 0) {
            input.value = '';
            toggle.checked = false;
            pages = new WeakMap();
        } else if (entries.length === 1 && toggle.checked) {
            input.value = pages.get(entries[0].file) ?? '';
            toggle.checked = false;
        }
        render();
    }

    function value() {
        if (!entries.length) return '';
        if (!toggle.checked) return input.value.trim();
        return entries.map(({file}) => pages.get(file)?.trim() || '*').join('|');
    }

    input.oninput = () => {
        pages = new WeakMap();
        onChange();
    };
    toggle.onchange = () => {
        if (toggle.checked) {
            bindGroups();
            for (const {file} of entries) {
                if (!pages.has(file)) pages.set(file, input.value);
            }
        }
        render();
        onChange();
    };
    return {setFiles, value};
}
