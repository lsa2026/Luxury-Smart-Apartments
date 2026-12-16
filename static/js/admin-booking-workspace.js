(() => {
    const panel = document.querySelector("[data-booking-contact-dialog]");
    if (!panel || typeof panel.showModal !== "function") return;
    const content = panel.querySelector("[data-booking-contact-content]");
    let pending;
    panel.querySelector("[data-booking-contact-close]").addEventListener("click", () => panel.close());
    panel.addEventListener("click", (event) => {
        if (event.target.closest?.("[data-booking-contact-cancel]")) {
            event.preventDefault();
            panel.close();
        }
    });
    panel.addEventListener("close", () => {
        pending?.abort();
        content.replaceChildren();
    });
    document.addEventListener("click", async (event) => {
        const link = event.target.closest?.("[data-booking-contact-link]");
        if (!link || event.defaultPrevented || event.button || event.ctrlKey || event.metaKey ||
            event.shiftKey || event.altKey || !matchMedia("(min-width: 900px)").matches) return;
        const url = new URL(link.href, location.origin);
        if (url.origin !== location.origin) return;
        event.preventDefault();
        pending?.abort();
        const controller = new AbortController();
        pending = controller;
        const loading = document.createElement("p");
        loading.setAttribute("role", "status");
        loading.textContent = "جارٍ تحميل بيانات الضيف";
        content.replaceChildren(loading);
        if (!panel.open) panel.showModal();
        try {
            const response = await fetch(url, {cache: "no-store", signal: controller.signal});
            if (!response.ok || response.redirected) throw new Error("contact_unavailable");
            const doc = new DOMParser().parseFromString(await response.text(), "text/html");
            const editor = doc.querySelector("[data-booking-contact-editor]");
            if (!editor) throw new Error("editor_unavailable");
            if (panel.open && !controller.signal.aborted) {
                content.replaceChildren(document.importNode(editor, true));
                content.dispatchEvent(new Event("lsa:phone-widget-added", {bubbles: true}));
            }
        } catch (_) {
            if (!controller.signal.aborted) location.assign(url.href);
        }
    });
})();
