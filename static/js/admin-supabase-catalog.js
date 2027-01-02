(() => {
    const catalog = document.querySelector('[data-catalog]');
    const filter = catalog?.querySelector('[data-catalog-filter]');
    if (!filter) return;
    const input = filter.querySelector('input');
    const empty = catalog.querySelector('[data-catalog-empty]');
    const groups = Array.from(catalog.querySelectorAll('[data-catalog-group]'), (group) => ({
        element: group,
        name: group.querySelector('h3').textContent.toLowerCase(),
        items: Array.from(group.querySelectorAll('[data-catalog-item]'), (item) => ({
            element: item,
            name: item.querySelector('code').textContent.toLowerCase(),
        })),
    }));
    input.addEventListener('input', () => {
        const term = input.value.trim().toLowerCase();
        let visible = 0;
        for (const group of groups) {
            let count = 0;
            for (const item of group.items) {
                const match = `${group.name}.${item.name}`.includes(term);
                item.element.hidden = !match;
                if (match) count += 1;
            }
            group.element.hidden = count === 0;
            visible += count;
        }
        empty.hidden = visible !== 0;
    });
    filter.hidden = false;
})();

(() => {
    const form = document.querySelector('#supabase-row-form');
    if (!form) return;

    const column = form.querySelector('#row-column');
    const operator = form.querySelector('#row-operator');
    const entry = form.querySelector('[data-value-entry]');
    const input = form.querySelector('#row-value');
    const suggestions = form.querySelector('#row-suggestions');
    const status = form.querySelector('#row-value-status');
    const token = form.querySelector('[name=csrfmiddlewaretoken]').value;
    const stats = document.querySelector('[data-row-stats]');

    async function request(fields, signal) {
        const response = await fetch(form.action, {
            method: 'POST',
            credentials: 'same-origin',
            mode: 'same-origin',
            cache: 'no-store',
            signal,
            headers: { Accept: 'application/json' },
            body: new URLSearchParams({ csrfmiddlewaretoken: token, ...fields }),
        });
        if (!response.ok) throw new Error('Request unavailable');
        return response.json();
    }

    let activeRequest;
    async function updateChoices() {
        activeRequest?.abort();
        const pending = new AbortController();
        activeRequest = pending;
        suggestions.replaceChildren(new Option('اختر من القيم الموجودة', ''));
        suggestions.hidden = true;
        entry.hidden = !column.value || operator.value !== 'exact';
        status.textContent = '';
        if (entry.hidden) return;
        status.textContent = 'جارٍ تحميل القيم الموجودة…';
        try {
            const result = await request({ intent: 'values', column: column.value }, pending.signal);
            if (pending.signal.aborted) return;
            for (const [index, value] of result.values.entries()) {
                const label = value === '' ? '(قيمة فارغة)' : value;
                const option = new Option(label, String(index));
                option.dataset.filterValue = value;
                suggestions.add(option);
            }
            suggestions.hidden = result.values.length === 0;
            status.textContent = result.more ? 'تُعرض أول ٥٠ قيمة. يمكنك إدخال قيمة أخرى.' : '';
        } catch {
            if (!pending.signal.aborted) status.textContent = 'يمكنك إدخال القيمة يدويًا.';
        }
    }

    column.addEventListener('change', () => {
        input.value = '';
        updateChoices();
    });
    operator.addEventListener('change', updateChoices);
    suggestions.addEventListener('change', () => {
        const chosen = suggestions.selectedOptions[0].dataset.filterValue;
        if (chosen !== undefined) input.value = chosen;
    });

    if (stats) {
        const formatter = new Intl.NumberFormat('ar-SA');
        function display(selector, count) {
            const element = stats.querySelector(selector);
            if (!element) return;
            if (!count) {
                element.textContent = 'غير متاح';
                return;
            }
            const number = formatter.format(count.value);
            element.textContent = count.kind === 'estimate'
                ? number + ' تقريبًا'
                : count.kind === 'at_least' ? number + ' فأكثر' : number;
        }
        request({
            intent: 'stats',
            q: form.elements.q.value,
            column: column.value,
            operator: operator.value,
            value: input.value,
        }).then((result) => {
            display('[data-stat-total]', result.total);
            display('[data-stat-matches]', result.matches);
        }).catch(() => {
            display('[data-stat-total]', null);
            display('[data-stat-matches]', null);
        });
    }

    updateChoices();
})();
