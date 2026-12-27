// 只在浏览器内对照待替换的整页文字。行号用于定位，不假定题目顺序或答案正确。
function createPageComparison(select, output) {
    function reset() {
        select.hidden = true;
        select.onchange = null;
        select.replaceChildren();
        output.replaceChildren();
    }

    function changes(old, next) {
        // 用相同行分段。重复行只在两侧次数一致时按出现顺序对应，避免增删一行后整页错位。
        const positions = new Map();
        next.forEach((line, n) => {
            if (!line.trim()) return;
            if (!positions.has(line)) positions.set(line, {count: 0, used: 0, lines: []});
            positions.get(line).lines.push(n);
        });
        for (const line of old) {
            const match = positions.get(line);
            if (match) match.count++;
        }
        const ranges = [];
        function add(a, b, c, d) {
            // 长页最多建 200 个选项，余下的范围合并展示。
            if (ranges.length < 200) ranges.push([a, b, c, d]);
            else {
                const last = ranges[ranges.length - 1];
                last[1] = b;
                last[3] = d;
            }
        }
        let i = 0, j = 0;
        function gap(end, otherEnd) {
            while (i < end && j < otherEnd && old[i] === next[j]) { i++; j++; }
            while (i < end && j < otherEnd && old[end - 1] === next[otherEnd - 1]) { end--; otherEnd--; }
            if (end - i !== otherEnd - j) add(i, end, j, otherEnd);
            else for (; i < end; i++, j++) {
                if (old[i] !== next[j]) add(i, i + 1, j, j + 1);
            }
        }
        old.forEach((line, n) => {
            const match = positions.get(line);
            if (!match || match.count !== match.lines.length) return;
            const m = match.lines[match.used++];
            if (m < j) return;
            gap(n, m);
            i = n + 1;
            j = m + 1;
        });
        gap(old.length, next.length);
        return ranges;
    }

    function label(start, end) {
        if (start === end) return '无对应行';
        return '第 ' + (start + 1) + (end > start + 1 ? '–' + end : '') + ' 行';
    }

    function show(before, after) {
        reset();
        if (before === after) return;
        const old = before.split('\n'), next = after.split('\n');
        const ranges = changes(old, next);
        select.replaceChildren(new Option('按行查看差异（' + ranges.length + ' 处）', ''),
            ...ranges.map(([a, b, c, d], n) => new Option('本页' + label(a, b) + ' · 新稿' + label(c, d), n)));
        select.hidden = false;
        select.onchange = () => {
            output.replaceChildren();
            if (!select.value) return;
            const [a, b, c, d] = ranges[Number(select.value)];
            // 按码点找共同前后缀，避免把生僻字拆成两个损坏字符。
            const x = [...old.slice(a, b).join('\n')], y = [...next.slice(c, d).join('\n')];
            let head = 0, tail = 0;
            const limit = Math.min(x.length, y.length);
            while (head < limit && x[head] === y[head]) head++;
            while (head + tail < limit && x[x.length - tail - 1] === y[y.length - tail - 1]) tail++;
            function render(title, chars, start, end) {
                const heading = document.createElement('small');
                heading.textContent = title + label(start, end);
                const line = document.createElement('div');
                const mark = document.createElement('mark');
                mark.textContent = chars.slice(head, chars.length - tail).join('');
                line.append(chars.slice(0, head).join(''), mark, chars.slice(chars.length - tail).join(''));
                if (!chars.length && end > start) line.textContent = '（空行）';
                output.append(heading, line);
            }
            render('本页', x, a, b);
            render('新稿', y, c, d);
        };
    }
    return {show, reset};
}
