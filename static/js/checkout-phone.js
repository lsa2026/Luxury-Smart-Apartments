/* Shared booking/account enhancement. The same server parser validates the final POST,
 * so blocked JavaScript or an unavailable formatting check never loses a booking.
 * Only the country preference is remembered, never the phone number. */
function initCheckoutPhone(widget) {
    const form = widget.closest("form");
    const country = widget.querySelector("[data-phone-country]");
    const phone = widget.querySelector("[data-guest-phone]");
    const error = form?.querySelector(widget.dataset.errorSelector || "#guest-phone-validation");
    if (!form || !country || !phone || !error) return;
    const preferenceKey = "lsa-phone-country-v1";
    const validCountries = new Set(Array.from(country.options, (option) => option.value));
    let revision = 0;
    let checked = null;
    let pending = null;
    function cleanPhoneInput(value) {
        return value.normalize("NFKC")
            .replace(/[\p{Cf}\p{Pd}\s().\u2212]/gu, "")
            .replace(/[\u0660-\u0669\u06f0-\u06f9]/g, (digit) =>
                String(digit.charCodeAt(0) - (digit <= "\u0669" ? 0x0660 : 0x06f0)));
    }
    function normalizeInput() {
        const cleaned = cleanPhoneInput(phone.value);
        if (phone.value !== cleaned) {
            const start = phone.selectionStart;
            const end = phone.selectionEnd;
            const old = phone.value;
            phone.value = cleaned;
            if (typeof start === "number" && typeof end === "number") {
                phone.setSelectionRange?.(cleanPhoneInput(old.slice(0, start)).length,
                    cleanPhoneInput(old.slice(0, end)).length);
            }
        }
        if (!validCountries.has(country.value)) country.value = "SA";
    }
    const remember = () => {
        try { localStorage.setItem(preferenceKey, country.value); } catch (_) { /* Optional. */ }
    };
    try {
        const names = new Intl.DisplayNames([document.documentElement.lang || "en"], {type: "region"});
        Array.from(country.options).forEach((option) => {
            const callingCode = option.textContent.match(/\(\+\d+\)/)?.[0] || "";
            option.textContent = `${names.of(option.value)} \u2066${callingCode}\u2069`;
        });
    } catch (_) { /* ISO names and calling codes remain available. */ }
    // A fresh form starts with its server country (Saudi by default), not a
    // foreign country remembered by an unrelated earlier form.
    normalizeInput();
    const initial = `${country.value}:${phone.value}`;
    function clearError() {
        revision += 1;
        checked = null;
        phone.setCustomValidity("");
        phone.removeAttribute("aria-invalid");
        error.hidden = true;
        error.textContent = "";
    }
    async function validate() {
        normalizeInput();
        const key = `${country.value}:${phone.value}`;
        if (!phone.value.trim()) return true; // Native required-field validation.
        if (widget.hasAttribute("data-phone-skip-unchanged") && key === initial) return true;
        if (checked?.key === key) return checked.valid;
        if (pending?.key === key && pending.revision === revision) return pending.promise;
        const currentRevision = revision;
        const controller = new AbortController();
        const timeout = setTimeout(() => controller.abort(), 4000);
        const promise = (async () => {
            try {
                const response = await fetch(widget.dataset.checkUrl, {
                    method: "POST",
                    credentials: "same-origin",
                    headers: {"X-CSRFToken": form.querySelector("[name=csrfmiddlewaretoken]").value},
                    body: new URLSearchParams({phone: phone.value, country: country.value}),
                    signal: controller.signal,
                });
                const data = await response.json();
                if (revision !== currentRevision) return validate();
                if (response.ok && typeof data.phone === "string") {
                    phone.value = data.phone;
                    if (validCountries.has(data.country)) country.value = data.country;
                    remember();
                    phone.setCustomValidity("");
                    phone.removeAttribute("aria-invalid");
                    error.hidden = true;
                    checked = {key: `${country.value}:${phone.value}`, valid: true};
                    phone.dispatchEvent(new Event("change", {bubbles: true}));
                    return true;
                }
                if (response.status === 400 && data.detail === "invalid_phone") {
                    error.textContent = widget.dataset.invalidMessage;
                    error.hidden = false;
                    phone.setCustomValidity(error.textContent);
                    phone.setAttribute("aria-invalid", "true");
                    checked = {key, valid: false};
                    return false;
                }
            } catch (_) { /* Final server form validation remains authoritative. */ }
            finally { clearTimeout(timeout); }
            return true;
        })();
        pending = {key, promise, revision: currentRevision};
        const valid = await promise;
        if (pending?.promise === promise) pending = null;
        return valid;
    }
    form.validateGuestPhone = async () => {
        const valid = await validate();
        if (!valid) phone.focus();
        return valid;
    };
    phone.addEventListener("input", () => { normalizeInput(); clearError(); });
    phone.addEventListener("paste", (event) => {
        const pasted = event.clipboardData?.getData("text");
        if (typeof pasted !== "string" || pasted.length > 256 || cleanPhoneInput(pasted) === pasted) return;
        // Clean before the native maxlength can truncate a formatted copied number.
        event.preventDefault();
        const start = phone.selectionStart ?? phone.value.length;
        const end = phone.selectionEnd ?? start;
        phone.value = cleanPhoneInput(phone.value.slice(0, start) + pasted + phone.value.slice(end));
        phone.dispatchEvent(new Event("input", {bubbles: true}));
    });
    phone.addEventListener("blur", validate);
    if (widget.hasAttribute("data-morning-phone") || widget.hasAttribute("data-booking-phone")) {
        let typingTimer;
        phone.addEventListener("input", () => {
            clearTimeout(typingTimer);
            typingTimer = setTimeout(validate, 350);
        });
    }
    country.addEventListener("change", () => {
        if (!validCountries.has(country.value)) country.value = "SA";
        clearError();
        remember();
        if (phone.value.trim()) validate();
    });
    if (widget.hasAttribute("data-booking-phone") && phone.value.trim()) validate();
    // Account forms keep the browser's native POST. The authoritative server
    // parser accepts local/international input even while blur formatting is
    // pending, unavailable or unsupported. Never cancel then asynchronously
    // replay an authentication submit; checkout retains its step handler.
    if (widget.hasAttribute("data-account-phone")) {
        let submitStarted = false;
        window.addEventListener("pageshow", () => { submitStarted = false; });
        form.addEventListener("submit", (event) => {
            // Profile email-verification buttons have a different action and
            // must not be blocked by an unrelated optional contact number.
            if (event.submitter?.formNoValidate) return;
            if (event.defaultPrevented) return;
            if (submitStarted) { event.preventDefault(); return; }
            submitStarted = true;
            // A later validator may cancel the same event. Do not leave that
            // form locked; otherwise hold the lock until navigation/pageshow.
            Promise.resolve().then(() => {
                if (event.defaultPrevented) submitStarted = false;
            });
        });
    }
}
function initCheckoutPhones(root) {
    root.querySelectorAll("[data-checkout-phone]").forEach(initCheckoutPhone);
}
initCheckoutPhones(document);
document.addEventListener("lsa:phone-widget-added", (event) => initCheckoutPhones(event.target));
