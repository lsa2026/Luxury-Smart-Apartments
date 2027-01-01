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
