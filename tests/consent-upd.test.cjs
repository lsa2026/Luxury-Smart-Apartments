const {test} = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const code = fs.readFileSync('static/js/consent.js', 'utf8');
function run(stored, session = new Map()) {
    const control = () => ({checked: false, listeners: {},
        addEventListener(n, fn) {this.listeners[n] = fn;}, focus() {}});
    const analytics = control(), marketing = control(), upd = control(), whatsapp = control();
    const clarity = control();
    const accept = control(), reject = control(), rejectSettings = control(), save = control();
    class Dialog {
        open = false;
        querySelector(s) {return {'[data-consent-analytics]': analytics,
            '[data-consent-marketing]': marketing, '[data-consent-upd]': upd,
            '[data-consent-clarity]': clarity,
            '[data-consent-whatsapp-click]': whatsapp, '[data-consent-settings-reject]': rejectSettings,
            '[data-consent-save]': save}[s] || null;}
        querySelectorAll() {return [];}
        addEventListener() {} showModal() {this.open = true;} close() {this.open = false;}
    }
    const dialog = new Dialog();
    const banner = {hidden: true, querySelector(s) {return {'[data-consent-accept]': accept,
        '[data-consent-reject]': reject}[s] || null;}};
    let cookie = stored ? 'lsa_cookie_consent=' + encodeURIComponent(JSON.stringify(stored)) : '';
    const document = {body: {dataset: {cookieConsentEnabled: 'true', consentModeEnabled: 'true',
        googleIntegrationsEnabled: 'true', cookieConsentVersion: '1'}},
        get cookie() {return cookie;}, set cookie(v) {cookie = v.split(';')[0];},
        querySelector(s) {return s === '[data-consent-banner]' ? banner : dialog;},
        querySelectorAll() {return [];},
        dispatchEvent() {}};
    const window = {dataLayer: [], sessionStorage: {
        getItem: key => session.get(key), setItem: (key, value) => session.set(key, value),
    }};
    vm.runInNewContext(code, {window, document, HTMLDialogElement: Dialog,
        CustomEvent: class {constructor(n, v) {this.type = n; this.detail = v.detail;}}});
    return {window, analytics, marketing, clarity, upd, whatsapp, accept, reject, rejectSettings,
        save, banner, choice: () => window.LSAConsent.parseConsent(),
        rawChoice: () => cookie ? JSON.parse(decodeURIComponent(cookie.split('=')[1])) : null};
}
test('legacy choices and Accept all cannot silently grant UPD', () => {
    const r = run({version: 1, analytics: true, marketing: true});
    assert.equal(r.choice().userProvidedData, false);
    r.accept.listeners.click(); assert.equal(r.choice().userProvidedData, false);
    assert.equal(r.window.LSAConsent.isUserProvidedDataAllowed(), false);
});
test('the first-visit banner uses a session marker, not a consent decision', () => {
    const session = new Map();
    const landing = run(undefined, session);
    assert.equal(landing.banner.hidden, false);
    assert.equal(landing.rawChoice(), null);
    assert.equal(run(undefined, session).banner.hidden, true);
    assert.equal(run().banner.hidden, false);
});
test('specific choice remains off without analytics and marketing', () => {
    const r = run();
    r.window.LSAConsent.openSettings();
    assert.equal(r.upd.disabled, true);
    r.upd.checked = true;
    r.save.listeners.click();
    assert.equal(r.choice().userProvidedData, false);
    assert.equal(r.choice().analytics, false); assert.equal(r.choice().marketing, false);
    assert.equal(r.window.LSAConsent.isUserProvidedDataAllowed(), false);
});
test('saved opt-in is restored on the next page and can be revoked independently', () => {
    const r = run();
    r.analytics.checked = true;
    r.marketing.checked = true;
    r.marketing.listeners.change();
    assert.equal(r.upd.disabled, false);
    r.upd.checked = true;
    r.save.listeners.click();
    assert.equal(r.window.LSAConsent.isUserProvidedDataAllowed(), true);
    const stamp = r.choice().userProvidedDataAt;
    assert.equal(new Date(stamp).toISOString(), stamp);
    const next = run(r.rawChoice());
    assert.equal(next.banner.hidden, true);
    assert.equal(next.window.LSAConsent.isUserProvidedDataAllowed(), true);
    next.window.LSAConsent.openSettings();
    assert.equal(next.upd.checked, true);
    next.save.listeners.click();
    assert.equal(next.choice().userProvidedDataAt, stamp);
    next.window.LSAConsent.openSettings();
    next.upd.checked = false;
    next.save.listeners.click();
    assert.equal(next.choice().marketing, true);
    assert.equal(next.window.LSAConsent.isUserProvidedDataAllowed(), false);
    assert.equal(run(next.rawChoice()).window.LSAConsent.isUserProvidedDataAllowed(), false);
    next.accept.listeners.click();
    assert.equal(next.choice().userProvidedData, false);
});
test('unversioned, undated and malformed purpose-specific permissions fail closed', () => {
    for (const data of [
        {userProvidedDataVersion: undefined},
        {userProvidedDataVersion: 1},
        {userProvidedDataAt: undefined},
        {userProvidedDataAt: '2026-02-30T09:05:00.000Z'},
        {userProvidedData: 'true'},
    ]) {
        const r = run({version: 1, analytics: true, marketing: true, userProvidedData: true,
            userProvidedDataVersion: 2, userProvidedDataAt: '2026-12-27T09:05:00.000Z', ...data});
        assert.equal(r.window.LSAConsent.isUserProvidedDataAllowed(), false);
    }
});
test('previous independent permission is retained without upgrading general consent', () => {
    const general = {version: 1, analytics: true, marketing: true,
        userProvidedDataVersion: 1, timestamp: '2026-12-27T09:05:00.000Z'};
    const previous = run({...general, userProvidedData: true});
    assert.equal(previous.window.LSAConsent.isUserProvidedDataAllowed(), true);
    previous.accept.listeners.click();
    assert.equal(previous.choice().userProvidedDataAt, general.timestamp);
    assert.equal(previous.choice().userProvidedDataVersion, 2);
    assert.equal(run(general).window.LSAConsent.isUserProvidedDataAllowed(), false);
    assert.equal(run({...general, userProvidedData: true, marketing: false})
        .window.LSAConsent.isUserProvidedDataAllowed(), false);
});
test('general acceptance never grants click capture and rejection in settings revokes both', () => {
    const r = run();
    r.accept.listeners.click();
    assert.equal(r.choice().ad_user_data, undefined);
    assert.equal(r.choice().userProvidedData, false);
    r.window.LSAConsent.openSettings();
    r.whatsapp.checked = true;
    r.upd.checked = true;
    r.save.listeners.click();
    assert.equal(r.choice().ad_user_data, true);
    assert.equal(r.choice().userProvidedData, true);
    r.window.LSAConsent.openSettings();
    r.upd.checked = false;
    r.save.listeners.click();
    assert.equal(r.choice().userProvidedData, false);
    assert.equal(r.choice().ad_user_data, true);
    r.rejectSettings.listeners.click();
    assert.equal(r.choice().ad_user_data, false);
    assert.equal(r.choice().userProvidedData, false);
    assert.equal(r.choice().marketing, false);
});
test('new permission changes do not modify purchase loader or cookie consent mode mapping', () => {
    const r = run(); r.analytics.checked = true; r.marketing.checked = true;
    r.save.listeners.click();
    const update = r.window.dataLayer.filter(v => v[0] === 'consent' && v[1] === 'update').at(-1)[2];
    assert.equal(update.analytics_storage, 'granted'); assert.equal(update.ad_user_data, 'granted');
    assert.equal(typeof r.window.LSAConsent.loadPurchaseTracker, 'function');
    assert.equal(r.window.LSAConsent.loadPurchaseTracker(), false);
    assert.equal(r.choice().userProvidedData, false);
});

test('generic acceptance does not grant Meta without its description in settings', () => {
    const r = run({version: 1, analytics: true, marketing: true});
    assert.equal(r.choice().metaMeasurement, false);
    r.accept.listeners.click();
    assert.equal(r.choice().metaMeasurement, false);
    assert.equal(r.window.LSAConsent.isUserProvidedDataAllowed(), false);
});

test('fresh marketing choice grants Meta separately from Google UPD; rejection clears it', () => {
    const r = run(); r.marketing.checked = true; r.save.listeners.click();
    assert.equal(r.choice().metaMeasurement, true);
    assert.equal(r.choice().analytics, false);
    assert.equal(r.choice().userProvidedData, false);
    r.reject.listeners.click(); assert.equal(r.choice().metaMeasurement, false);
    r.accept.listeners.click(); assert.equal(r.choice().metaMeasurement, false);
    assert.equal(r.choice().userProvidedData, false);
});

test('generic acceptance does not grant Clarity without its description in settings', () => {
    const r = run({version: 1, analytics: true, marketing: true});
    assert.equal(r.choice().clarityMeasurement, false);
    r.accept.listeners.click();
    assert.equal(r.choice().clarityMeasurement, false);
});

test('Clarity requires its checkbox and analytics, not marketing or email matching', () => {
    const r = run(); r.clarity.checked = true; r.save.listeners.click();
    assert.equal(r.choice().clarityMeasurement, false);
    r.analytics.checked = true; r.clarity.checked = true; r.save.listeners.click();
    assert.equal(r.choice().clarityMeasurement, true);
    assert.equal(r.choice().marketing, false);
    assert.equal(r.choice().userProvidedData, false);
    r.reject.listeners.click(); assert.equal(r.choice().clarityMeasurement, false);
    r.accept.listeners.click(); assert.equal(r.choice().clarityMeasurement, false);
    assert.equal(r.choice().userProvidedData, false);
});
