"use strict";

// First-party update. Click IDs are sent only with the visitor's ads consent.
(function initializeAssistedAttribution() {
    const body = document.body;
    if (body.dataset.analyticsStaffBrowser === "true") return;
    const endpoint = body.dataset.attributionConsentUrl;
    if (!endpoint) return;
    const links = () => document.querySelectorAll('[data-analytics-event="whatsapp_click"]');
    const original = body.dataset.attributionWhatsappOriginal;
    let sequence = 0;
    let pending = 0;
    let queue = Promise.resolve();
    let contextMayExist = body.dataset.attributionContextActive === "true"
        || (body.dataset.attributionPublicPage === "true" && window.LSAConsent?.parseConsent()?.analytics === true);
    function csrf() {
        const value = document.cookie.split(";").map(x => x.trim()).find(x => x.startsWith("csrftoken="));
        return value ? decodeURIComponent(value.slice(10)) : document.querySelector('[name="csrfmiddlewaretoken"]')?.value || "";
    }
    document.addEventListener("lsa:consent-updated", async () => {
        const current = ++sequence;
        const choice = window.LSAConsent?.parseConsent();
        const allowed = choice?.analytics === true;
        const adsAllowed = allowed && choice?.marketing === true && choice?.ad_storage === true
            && choice?.ad_user_data === true && choice?.whatsappClickConsentVersion === 1
            && typeof choice?.whatsappClickConsentAt === "string";
        const publicPage = body.dataset.attributionPublicPage === "true";
        if (!allowed && original) links().forEach(link => { link.href = original; });
        if (!allowed && !contextMayExist && pending === 0) return;
        if (allowed && !publicPage) return;
        const values = new URLSearchParams({page_kind: body.dataset.attributionPageKind || "unknown"});
        if (allowed && publicPage) {
            const params = new URLSearchParams(window.location.search);
            for (const key of ["utm_source", "utm_medium", "utm_id", "gad_campaignid"]) {
                if (params.has(key)) values.set(key, params.get(key).slice(0, 100));
            }
            values.set("click_id_seen", ["gclid", "gbraid", "wbraid"].some(key => params.has(key)) ? "1" : "0");
            if (adsAllowed && body.dataset.whatsappClickCaptureEnabled === "true") {
                for (const key of ["gclid", "wbraid", "gbraid"]) {
                    if (!params.has(key)) continue;
                    const matches = params.getAll(key);
                    matches.slice(0, 2).filter(value => /^[A-Za-z0-9_-]{6,512}$/.test(value))
                        .forEach(value => values.append(key, value));
                }
            }
            values.set("property_id", body.dataset.attributionPropertyId || "");
        }
        if (allowed) contextMayExist = true;
        pending++;
        // Complete an earlier capture before clearing it; no late response may re-arm the link.
        queue = queue.catch(() => {}).then(async () => { try {
            const response = await window.fetch(endpoint, {
                method: "POST", credentials: "same-origin", headers: {"X-CSRFToken": csrf()},
                body: values, cache: "no-store", referrerPolicy: "no-referrer",
            });
            if (!response.ok) return;
            const result = await response.json();
            if (result.state === "captured") contextMayExist = true;
            if (result.state === "cleared") contextMayExist = false;
            if (current !== sequence || window.LSAConsent?.parseConsent()?.analytics !== true) return;
            if (result.state === "captured" && result.whatsapp_url) {
                const url = new URL(result.whatsapp_url, window.location.origin);
                if (url.origin === window.location.origin && url.pathname === "/contact/whatsapp/") {
                    links().forEach(link => { link.href = url.href; });
                }
            }
        } catch (_) { /* The configured WhatsApp link remains usable without attribution. */ }
        finally { pending--; } });
        await queue;
    });
}());
