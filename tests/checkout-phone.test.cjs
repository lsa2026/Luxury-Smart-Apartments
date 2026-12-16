const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const source = fs.readFileSync("static/js/checkout-phone.js", "utf8");
class Element extends EventTarget {
    constructor(value = "") { super(); this.value = value; this.attributes = {}; }
    setAttribute(key, value) { this.attributes[key] = value; }
    removeAttribute(key) { delete this.attributes[key]; }
    hasAttribute(key) { return Object.hasOwn(this.attributes, key); }
    setCustomValidity(message) { this.validityMessage = message; }
    focus() { this.focused = true; }
}
function setup(fetch, {saved = null, bound = false, initial = "", account = false, booking = false, preserve = false} = {}) {
    const country = new Element("SA");
    country.options = ["SA", "US", "CA", "FR", "MA", "IT"].map((value) => ({value, textContent: `${value} (+1)`}));
    const phone = new Element(initial);
    const error = new Element(); error.hidden = true;
    const storage = new Map(saved ? [["lsa-phone-country-v1", saved]] : []);
    const form = new Element(); form.dataset = {draftServerBound: String(bound)};
    form.querySelector = (selector) => selector === "#guest-phone-validation" ? error : {value: "csrf"};
    const widget = new Element();
    if (booking) widget.setAttribute("data-booking-phone", "");
    if (preserve) widget.setAttribute("data-phone-skip-unchanged", "");
    widget.dataset = {checkUrl: "/phone-check/", invalidMessage: "invalid number"};
    if (account) {
        widget.setAttribute("data-account-phone", "");
        widget.dataset.errorSelector = "#account-phone-validation";
        form.querySelector = (selector) => selector === "#account-phone-validation" ? error : {value: "csrf"};
    }
    form.submitRequests = 0;
    form.requestSubmit = () => { form.submitRequests++; form.dispatchEvent(new Event("submit", {cancelable: true})); };
    widget.closest = () => form;
    widget.querySelector = (selector) => selector === "[data-phone-country]" ? country : phone;
    const window = new EventTarget();
    const document = Object.assign(new EventTarget(), {documentElement: {lang: "en"}, querySelectorAll: () => [widget]});
    vm.runInNewContext(source, {document,
        localStorage: {getItem: (key) => storage.get(key), setItem: (key, value) => storage.set(key, value)},
        Intl, Event, URLSearchParams, AbortController, setTimeout, clearTimeout, fetch, window});
    return {form, country, phone, error, storage, window};
}
const response = (body, status = 200) => ({ok: status === 200, status, json: async () => body});
test("an unchanged legacy contact number cannot block editing another field", async () => {
    let checked = 0;
    const env = setup(async () => {
        checked++;
        return response({detail: "invalid_phone"}, 400);
    }, {initial: "legacy", booking: true, preserve: true});
    assert.equal(await env.form.validateGuestPhone(), true);
    assert.equal(checked, 0);
    env.phone.value = "different";
    env.phone.dispatchEvent(new Event("input"));
    assert.equal(await env.form.validateGuestPhone(), false);
    assert.equal(checked, 1);
});
test("defaults to Saudi without restoring an unrelated foreign preference", () => {
    assert.equal(setup().country.value, "SA");
    assert.equal(setup(null, {saved: "US"}).country.value, "SA");
    assert.equal(setup(null, {saved: "US", bound: true}).country.value, "SA");
    assert.equal(setup(null, {saved: "US", initial: "0501234567"}).country.value, "SA");
});
test("booking inputs start Saudi despite saved country and normalize after typing", async () => {
    const env = setup(async (url, options) => {
        assert.equal(options.body.get("phone"), "00966501234567");
        assert.equal(options.body.get("country"), "SA");
        return response({phone: "+966501234567", country: "SA"});
    }, {saved: "US", booking: true});
    assert.equal(env.country.value, "SA");
    env.phone.value = "00966501234567";
    env.phone.dispatchEvent(new Event("input"));
    await new Promise(resolve => setTimeout(resolve, 450));
    assert.equal(env.phone.value, "+966501234567");
    assert.equal(env.form.submitRequests, 0);
});
test("normalizes once via protected POST, updates pasted international country and reuses result", async () => {
    let calls = 0;
    const env = setup(async (url, options) => {
        calls++;
        assert.equal(url, "/phone-check/");
        assert.equal(options.method, "POST");
        assert.equal(options.headers["X-CSRFToken"], "csrf");
        assert.equal(options.body.get("phone"), "+12125551234");
        return response({phone: "+12125551234", country: "US"});
    });
    env.phone.value = "+1 212 555 1234";
    assert.equal(await env.form.validateGuestPhone(), true);
    assert.equal(env.phone.value, "+12125551234");
    assert.equal(env.country.value, "US");
    assert.equal(await env.form.validateGuestPhone(), true);
    assert.equal(calls, 1);
    assert.deepEqual([...env.storage], [["lsa-phone-country-v1", "US"]]);
});

test("copied bidi marks, spaces and Arabic digits are removed before validation", async () => {
    const env = setup(async (_, options) => {
        assert.equal(options.body.get("phone"), "+966501234567");
        assert.equal(options.body.get("country"), "SA");
        return response({phone: "+966501234567", country: "SA"});
    });
    env.country.value = "";
    env.phone.value = "\u202a＋٩٦٦\u00a0٥٠\u200b١٢٣\u2069٤٥٦٧\u202c";
    env.phone.dispatchEvent(new Event("input"));
    assert.equal(env.phone.value, "+966501234567");
    assert.equal(env.country.value, "SA");
    assert.equal(await env.form.validateGuestPhone(), true);
    assert.equal(env.phone.validityMessage, "");
});

test("formatted paste is cleaned before native maxlength and replaces only selection", () => {
    const env = setup();
    env.phone.value = "12345";
    env.phone.selectionStart = 0;
    env.phone.selectionEnd = 5;
    const raw = "\u202a+966\u2066 50\u2069\u00a0(123)\u200f\u200e\u2067-4567\u202c\ufeff";
    const event = new Event("paste", {cancelable: true});
    Object.defineProperty(event, "clipboardData", {value: {getData: () => raw}});
    env.phone.dispatchEvent(event);
    assert.equal(event.defaultPrevented, true);
    assert.equal(env.phone.value, "+966501234567");
});

test("empty country defaults to Saudi while an explicit international prefix wins", async () => {
    const env = setup(async (_, options) => {
        assert.equal(options.body.get("phone"), "0033612345678");
        return response({phone: "+33612345678", country: "FR"});
    });
    env.country.value = "";
    env.country.dispatchEvent(new Event("change"));
    assert.equal(env.country.value, "SA");
    env.phone.value = "\u206600 33 6 12 34 56 78\u2069";
    assert.equal(await env.form.validateGuestPhone(), true);
    assert.equal(env.country.value, "FR");
    assert.equal(env.phone.value, "+33612345678");
});

test("normalization never drops letters or accepts a malformed plus prefix", async () => {
    for (const raw of ["050ABC1234567", "++966501234567", "+966501234567 ext 1"]) {
        const env = setup(async (_, options) => {
            assert.match(options.body.get("phone"), /ABC|\+\+|ext/);
            return response({detail: "invalid_phone"}, 400);
        });
        env.phone.value = raw;
        assert.equal(await env.form.validateGuestPhone(), false);
    }
});
test("invalid number is shown inline and prevents next step; typing clears it", async () => {
    const env = setup(async () => response({detail: "invalid_phone"}, 400));
    env.phone.value = "12345";
    assert.equal(await env.form.validateGuestPhone(), false);
    assert.equal(env.error.hidden, false);
    assert.equal(env.phone.focused, true);
    assert.equal(env.phone.attributes["aria-invalid"], "true");
    env.phone.dispatchEvent(new Event("input"));
    assert.equal(env.phone.validityMessage, "");
    assert.equal(env.error.hidden, true);
});
test("network failure and unavailable quotes leave final server validation available", async () => {
    for (const fetch of [async () => {throw Error("offline");}, async () => response({}, 409)]) {
        const env = setup(fetch); env.phone.value = "0501234567";
        assert.equal(await env.form.validateGuestPhone(), true);
        assert.equal(env.phone.value, "0501234567");
    }
});
test("stale response cannot overwrite edited phone; including edit-away-then-back", async () => {
    let release; let calls = 0;
    const env = setup(async () => {
        if (++calls === 1) await new Promise((resolve) => {release = resolve;});
        return response({phone: "+966501234567", country: "SA"});
    });
    env.phone.value = "0501234567";
    const pending = env.form.validateGuestPhone();
    env.phone.value = "0507654321"; env.phone.dispatchEvent(new Event("input"));
    env.phone.value = "0501234567"; env.phone.dispatchEvent(new Event("input"));
    release();
    assert.equal(await pending, true);
    assert.equal(calls, 2);
    assert.equal(env.phone.value, "+966501234567");
});

test("account widget localizes countries and updates US from a double-zero number on blur", async () => {
    const env = setup(async (url, options) => {
        assert.equal(options.body.get("phone"), "0012125551234");
        return response({phone: "+12125551234", country: "US"});
    }, {account: true});
    assert.match(env.country.options.find(o => o.value === "US").textContent, /United States/);
    env.phone.value = "0012125551234";
    env.phone.dispatchEvent(new Event("blur"));
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(env.country.value, "US");
    assert.equal(env.phone.value, "+12125551234");
    assert.equal(env.form.submitRequests, 0); // Formatting never sends an OTP.
});

test("shared calling code does not force a Canadian number to US", async () => {
    const env = setup(async () => response({phone: "+14165551234", country: "CA"}), {account: true});
    env.phone.value = "+14165551234";
    assert.equal(await env.form.validateGuestPhone(), true);
    assert.equal(env.country.value, "CA");
});

test("account native submit never waits for an in-flight formatting request", async () => {
    let release; let calls = 0;
    const env = setup(async () => {
        calls++;
        await new Promise(resolve => {release = resolve;});
        return response({phone: "+12125551234", country: "US"});
    }, {account: true});
    env.phone.value = "0012125551234";
    env.phone.dispatchEvent(new Event("blur"));
    const first = new Event("submit", {cancelable: true});
    env.form.dispatchEvent(first);
    assert.equal(first.defaultPrevented, false); // Native POST proceeds immediately.
    assert.equal(env.form.submitRequests, 0);
    assert.equal(env.phone.value, "0012125551234"); // Server normalizes the final POST.
    const duplicate = new Event("submit", {cancelable: true});
    env.form.dispatchEvent(duplicate);
    assert.equal(duplicate.defaultPrevented, true);
    await new Promise(resolve => setImmediate(resolve));
    release();
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(calls, 1);
    assert.equal(env.form.submitRequests, 0); // No asynchronous requestSubmit replay.
    assert.equal(env.country.value, "US");
    env.window.dispatchEvent(new Event("pageshow"));
    const afterBack = new Event("submit", {cancelable: true});
    env.form.dispatchEvent(afterBack);
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(afterBack.defaultPrevented, false); // Browser-back remains usable.
});

test("account submit unlocks if another validator cancels the native submit", async () => {
    const env = setup(async () => response({phone: "+12125551234", country: "US"}), {account: true});
    env.phone.value = "0012125551234";
    let prevent = true;
    env.form.addEventListener("submit", event => { if (prevent) event.preventDefault(); });
    for (let attempt = 0; attempt < 2; attempt++) {
        env.form.dispatchEvent(new Event("submit", {cancelable: true}));
        await new Promise(resolve => setImmediate(resolve));
    }
    prevent = false;
    const valid = new Event("submit", {cancelable: true});
    env.form.dispatchEvent(valid);
    assert.equal(valid.defaultPrevented, false);
    assert.equal(env.form.submitRequests, 0);
});

test("profile email verification bypasses unrelated phone formatting", async () => {
    const env = setup(async () => {throw Error("must not format");}, {account: true});
    env.phone.value = "12345";
    const event = new Event("submit", {cancelable: true});
    Object.defineProperty(event, "submitter", {value: {formNoValidate: true}});
    env.form.dispatchEvent(event);
    assert.equal(event.defaultPrevented, false);
    assert.equal(env.form.submitRequests, 0);
});

test("account submit uses authoritative server validation without an extra formatting request", () => {
    const env = setup(async () => {throw Error("submit must not call formatting");}, {account: true});
    env.phone.value = "0012125551234";
    const event = new Event("submit", {cancelable: true});
    env.form.dispatchEvent(event);
    assert.equal(event.defaultPrevented, false);
    assert.equal(env.form.submitRequests, 0);
});
