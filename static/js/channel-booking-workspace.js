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
  let active, opener;
  drawer.querySelector("[data-channel-booking-close]").addEventListener("click", () => drawer.close());
  drawer.addEventListener("close", () => {
    active?.abort();
    panel.replaceChildren();
    opener?.focus();
  });
  document.addEventListener("click", async (event) => {
    const link = event.target.closest("[data-channel-booking-open]");
    if (!link || event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    active?.abort();
    const loading = new AbortController();
    active = loading;
    opener = link;
    const status = document.createElement("p");
    status.setAttribute("role", "status");
    status.textContent = "جارٍ قراءة تفاصيل الحجز…";
    panel.replaceChildren(status);
    if (!drawer.open) drawer.showModal();
    try {
      const response = await fetch(link.href, {cache: "no-store", signal: loading.signal});
      if (!response.ok) throw new Error("Booking details unavailable");
      const page = new DOMParser().parseFromString(await response.text(), "text/html");
      const details = page.querySelector("[data-channel-booking-detail]");
      if (!details) throw new Error("Booking details unavailable");
      if (!loading.signal.aborted) panel.replaceChildren(details);
    } catch (error) {
      if (!loading.signal.aborted) window.location.assign(link.href);
    }
  });
})();
