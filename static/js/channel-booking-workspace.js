(() => {
  "use strict";

  document.querySelectorAll("[data-unified-booking]").forEach((form) => {
    const startDate = form.elements.check_in;
    const endDate = form.elements.check_out;
    const startTime = form.elements.start_time;
    const endTime = form.elements.end_time;
    const output = form.querySelector("[data-booking-kind]");
    function update() {
      const sameDay = startDate.value && startDate.value === endDate.value;
      const overnight = startDate.value && endDate.value > startDate.value;
      [startTime, endTime].forEach((input) => {
        input.closest(".lsa-channel__field").hidden = Boolean(overnight);
        input.required = Boolean(sameDay);
      });
      let label = "يظهر وفق التواريخ والساعات";
      if (overnight) label = "عادي بالليالي";
      if (sameDay && endTime.value > startTime.value && startTime.value) {
        label = endTime.value <= "12:00" ? "صباحي" : "نهاري بالساعات";
      }
      output.value = label;
    }
    form.addEventListener("input", update);
    update();
  });

  const drawer = document.querySelector("[data-channel-booking-dialog]");
  if (!drawer || typeof drawer.showModal !== "function") return;
  const panel = drawer.querySelector("[data-channel-booking-content]");
  let active, opener, initial, busy = false, pendingAction;
  const editor = () => panel.querySelector("[data-quick-editor]");
  const values = form => new URLSearchParams(new FormData(form)).toString();
  const hasChanges = () => editor() && values(editor()) !== initial;
  function report(message) {
    const notice = panel.querySelector("[data-quick-notice]");
    if (!notice) return;
    notice.hidden = !message;
    notice.textContent = message;
  }
  function leave(action) {
    if (busy) return;
    if (!hasChanges()) {
      action();
      return;
    }
    pendingAction = action;
    const confirmation = panel.querySelector("[data-quick-confirm]");
    confirmation.hidden = false;
    confirmation.querySelector('[data-quick-choice="stay"]').focus();
  }
  drawer.querySelector("[data-channel-booking-close]").addEventListener("click", () => leave(() => drawer.close()));
  drawer.addEventListener("cancel", event => {
    event.preventDefault();
    leave(() => drawer.close());
  });
  window.addEventListener("beforeunload", event => {
    if (drawer.open && hasChanges()) event.preventDefault();
  });
  drawer.addEventListener("close", () => {
    active?.abort();
    panel.replaceChildren();
    pendingAction = null;
    opener?.focus();
  });
  async function openEditor(url, notice = "") {
    pendingAction = null;
    active?.abort();
    const loading = new AbortController();
    active = loading;
    const status = document.createElement("p");
    status.setAttribute("role", "status");
    status.textContent = "جارٍ قراءة تفاصيل الحجز…";
    panel.replaceChildren(status);
    if (!drawer.open) drawer.showModal();
    try {
      const response = await fetch(url, {cache: "no-store", signal: loading.signal});
      if (!response.ok || response.redirected) throw new Error("Booking details unavailable");
      const page = new DOMParser().parseFromString(await response.text(), "text/html");
      const details = page.querySelector("[data-channel-booking-detail]");
      if (!details) throw new Error("Booking details unavailable");
      if (!loading.signal.aborted) {
        panel.replaceChildren(document.importNode(details, true));
        initial = values(editor());
        panel.dispatchEvent(new Event("lsa:phone-widget-added", {bubbles: true}));
        report(notice);
        panel.querySelector("h2")?.setAttribute("tabindex", "-1");
        panel.querySelector("h2")?.focus({preventScroll: true});
      }
    } catch (_) {
      if (!loading.signal.aborted) status.textContent = notice ||
        "تعذرت قراءة الحجز. أغلق البطاقة ثم أعد فتحه.";
    }
  }
  async function save(form, continuation) {
    if (busy || !form.reportValidity()) return;
    busy = true;
    report("جارٍ حفظ التعديلات والتحقق منها…");
    try {
      const response = await fetch(form.action, {
        method: "POST", body: new FormData(form), headers: {Accept: "application/json"}, cache: "no-store",
      });
      const result = await response.json();
      if (!response.ok || !result.saved) {
        report(result.notice || "تعذّر تأكيد الحفظ. راجع الحجز قبل إعادة المحاولة.");
        return;
      }
      initial = values(form);
      if (continuation) continuation();
      else await openEditor(form.action, result.notice);
    } catch (_) {
      report("تعذّر تأكيد نتيجة الحفظ. أعد فتح الحجز للتحقق من القيم.");
    } finally {
      busy = false;
    }
  }
  drawer.addEventListener("submit", event => {
    if (event.target !== editor()) return;
    event.preventDefault();
    save(event.target);
  });
  drawer.addEventListener("input", () => {
    if (!busy) report(hasChanges() ? "لديك تعديلات غير محفوظة." : "");
  });
  drawer.addEventListener("click", event => {
    const choice = event.target.closest("[data-quick-choice]");
    if (choice) {
      const action = pendingAction;
      pendingAction = null;
      panel.querySelector("[data-quick-confirm]").hidden = true;
      if (!action) return;
      if (choice.dataset.quickChoice === "save") save(editor(), action);
      if (choice.dataset.quickChoice === "discard") action();
      return;
    }
    if (event.target.closest("[data-quick-close]")) {
      event.preventDefault();
      leave(() => drawer.close());
    }
  });
  document.addEventListener("click", (event) => {
    const link = event.target.closest("[data-channel-booking-open]");
    if (!link || event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    if (!drawer.open) opener = link;
    leave(() => openEditor(link.href));
  });
})();
