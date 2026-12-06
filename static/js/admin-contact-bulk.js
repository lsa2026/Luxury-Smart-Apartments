(() => {
  "use strict";
  const form = document.querySelector("[data-contact-bulk]");
  if (!form) return;
  const rows = Array.from(form.querySelectorAll("[data-select-contact]"));
  const scope = form.querySelector("[data-selection-scope]");
  const page = form.querySelector("[data-select-page]");
  const count = form.querySelector("[data-selection-count]");
  const apply = form.querySelector("[data-bulk-apply]");
  form.querySelector("[data-page-selector]").hidden = false;
  function update() {
    const selected = rows.filter(row => row.checked).length;
    const all = scope.value === "all";
    count.textContent = all
      ? `تم تحديد كل نتائج العرض: ${form.dataset.resultCount} رسالة، عبر جميع الصفحات`
      : `تم تحديد ${selected} رسالة`;
    page.checked = selected === rows.length;
    page.indeterminate = selected > 0 && selected < rows.length;
    apply.disabled = !all && selected === 0;
  }
  scope.addEventListener("change", () => {
    if (scope.value === "all") rows.forEach(row => { row.checked = true; });
    update();
  });
  page.addEventListener("change", () => {
    scope.value = "selected";
    rows.forEach(row => { row.checked = page.checked; });
    update();
  });
  rows.forEach(row => row.addEventListener("change", () => {
    scope.value = "selected";
    update();
  }));
  form.addEventListener("submit", event => {
    if (apply.disabled) event.preventDefault();
  });
  update();
})();
