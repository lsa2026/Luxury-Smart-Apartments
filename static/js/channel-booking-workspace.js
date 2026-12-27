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
  let active, opener, initial, busy = false, pendingAction, navigationRequest;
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
    navigationRequest?.abort();
    panel.replaceChildren();
    pendingAction = null;
    opener?.focus();
  });
  async function openEditor(url, notice = "") {
    pendingAction = null;
    active?.abort();
    navigationRequest?.abort();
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
  async function navigateByCreation(direction) {
    if (navigationRequest) return;
    const form = editor();
    const filters = document.getElementById("channel-navigation-filters");
    if (!form || !filters) return;
    const controller = new AbortController();
    navigationRequest = controller;
    const before = values(form);
    report("جارٍ ترتيب نتائج البحث حسب تاريخ إنشاء الحجز…");
    try {
      const data = new FormData();
      for (const [key, value] of Object.entries(JSON.parse(filters.textContent) || {})) {
        if (value !== null) data.set(key, value);
      }
      data.set("csrfmiddlewaretoken", form.elements.csrfmiddlewaretoken.value);
      data.set("action", "navigation");
      const response = await fetch(form.action, {
        method: "POST", body: data, signal: controller.signal, cache: "no-store",
        headers: {Accept: "application/json"},
      });
      const result = await response.json();
      if (controller.signal.aborted || editor() !== form) return;
      if (!response.ok) {
        report(result.notice || "تعذّر ترتيب النتائج.");
        return;
      }
      const target = result[direction + "_url"];
      const boundary = direction === "next" ? "هذا آخر حجز في النتائج." : "هذا أول حجز في النتائج.";
      const go = () => openEditor(target || result.current_url, target ? "" : boundary);
      if (values(form) === before) go();
      else leave(go);
    } catch (_) {
      if (!controller.signal.aborted) report("تعذّر ترتيب النتائج. حاول مرة أخرى.");
    } finally {
      if (navigationRequest === controller) navigationRequest = null;
    }
  }
  drawer.addEventListener("submit", event => {
    if (event.target.matches("[data-booking-reference-form]")) {
      event.preventDefault();
      linkReference(event.target);
      return;
    }
    if (event.target !== editor()) return;
    event.preventDefault();
    save(event.target);
  });
  async function linkReference(form) {
    if (busy || !form.reportValidity()) return;
    const notice = form.parentElement.querySelector("[data-booking-reference-notice]");
    busy = true;
    notice.hidden = false;
    notice.textContent = "جارٍ التحقق من المرجع…";
    try {
      const response = await fetch(form.action, {
        method: "POST", body: new FormData(form), headers: {Accept: "application/json"}, cache: "no-store",
      });
      const result = await response.json();
      notice.textContent = result.notice;
      if (response.ok && result.saved) {
        form.reset();
        form.hidden = true;
      }
    } catch (_) {
      notice.textContent = "تعذّر تأكيد الربط. أعد فتح الحجز للتحقق من المصدر.";
    } finally {
      busy = false;
    }
  }
  drawer.addEventListener("input", () => {
    if (!busy) report(hasChanges() ? "لديك تعديلات غير محفوظة." : "");
  });
  drawer.addEventListener("click", event => {
    const navigation = event.target.closest("[data-quick-build]");
    if (navigation) {
      leave(() => navigateByCreation(navigation.dataset.quickBuild));
      return;
    }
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
