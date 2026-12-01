const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const {File} = require('node:buffer');
const source = fs.readFileSync('static/js/invoice-file-share.js', 'utf8');
const api = import(`data:text/javascript;base64,${Buffer.from(source).toString('base64')}`);
const tick = () => new Promise(resolve => setImmediate(resolve));
const settled = async button => { for (let i=0; button.disabled && i<100; i++) await new Promise(r => setTimeout(r, 1)); assert.equal(button.disabled, false); };
class Button extends EventTarget { constructor() { super(); this.hidden = true; this.disabled = false; this.textContent = ''; } }
const pdf = () => new Response(new Blob(['%PDF-synthetic-private'], {type: 'application/pdf'}), {headers: {'content-type': 'application/pdf'}});
async function setup(options = {}) {
    const button = new Button(), status = {textContent: 'تنزيل PDF'};
    const calls = [], shares = [];
    const root = {dataset: {url: '/private/invoice/pdf/?download=1', filename: 'Invoice-BOOKING.pdf'},
        querySelector: selector => selector === '[data-share-pdf]' ? button : status};
    const nav = {canShare: () => true, share: async data => shares.push(data)};
    const fetcher = async (url, settings) => {calls.push({url, settings}); return pdf();};
    (await api).initInvoiceShare(root, {nav, fetcher, FileType: File, origin: 'https://site.invalid', ...options});
    const tap = () => button.dispatchEvent(new Event('click'));
    return {button, status, calls, shares, tap, click: async () => {tap(); await settled(button);}};
}
test('explicit private GET, a second user tap shares file bytes only; no public URL or send callback', async () => {
    const e = await setup(); assert.equal(e.calls.length, 0); assert.equal(e.button.hidden, false);
    await e.click(); assert.equal(e.calls.length, 1); assert.equal(e.shares.length, 0);
    assert.deepEqual(e.calls[0].settings, {method: 'GET', credentials: 'same-origin', cache: 'no-store', redirect: 'error'});
    await e.click(); assert.equal(e.calls.length, 1); assert.equal(e.shares.length, 1);
    assert.deepEqual(Object.keys(e.shares[0]), ['files']);
    assert.equal(e.shares[0].files[0].name, 'Invoice-BOOKING.pdf');
    assert.equal(await e.shares[0].files[0].text(), '%PDF-synthetic-private');
    assert.match(e.status.textContent, /لا يؤكد/);
});
test('unsupported device retains download-only fallback and makes no request', async () => {
    const e = await setup({nav: {}}); assert.equal(e.button.hidden, true);
    await e.click(); assert.equal(e.calls.length, 0);
});
test('unsupported PDF sharing hides share control without sending elsewhere', async () => {
    const e = await setup({nav: {canShare: () => false, share: () => assert.fail('no share')}});
    await e.click(); assert.equal(e.button.hidden, true); assert.match(e.status.textContent, /نزّل/);
});
test('cancellation and retry keep the same in-memory file, without a send-success assertion', async () => {
    let attempts = 0;
    const e = await setup({nav: {canShare: () => true, share: async () => {attempts++; throw new DOMException('synthetic', 'AbortError');}}});
    await e.click(); await e.click(); assert.match(e.status.textContent, /أُلغيت/);
    await e.click(); assert.equal(attempts, 2); assert.equal(e.calls.length, 1);
});
test('HTML authentication/error pages and bad PDFs are never shared', async () => {
    for (const response of [new Response('private', {status: 403}), new Response('<html>login</html>', {headers: {'content-type': 'text/html'}}), new Response('invalid', {headers: {'content-type': 'application/pdf'}})]) {
        const e = await setup({fetcher: async () => response});
        await e.click(); assert.equal(e.shares.length, 0); assert.match(e.status.textContent, /تعذرت/);
    }
});
test('concurrent taps cannot duplicate a pending fetch or native share', async () => {
    let finish, count = 0;
    const e = await setup({fetcher: () => {count++; return new Promise(resolve => {finish = resolve;});}});
    e.tap(); e.tap(); await tick(); assert.equal(count, 1);
    finish(pdf()); await settled(e.button);
    await e.click(); assert.equal(e.shares.length, 1);
});
