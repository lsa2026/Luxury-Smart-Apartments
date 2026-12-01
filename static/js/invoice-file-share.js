// The private PDF stays in memory. The manager chooses the application and recipient.
export function initInvoiceShare(root, {
    nav = globalThis.navigator,
    fetcher = globalThis.fetch,
    FileType = globalThis.File,
    origin = globalThis.location?.origin,
} = {}) {
    const button = root.querySelector('[data-share-pdf]');
    const status = root.querySelector('[data-share-status]');
    if (!button || !status) return;
    if (!nav?.share || !nav?.canShare || !FileType) return;
    const url = new URL(root.dataset.url, origin);
    if (url.origin !== origin) return;
    button.hidden = false;
    let file = null;
    let pending = false;
    button.addEventListener('click', async () => {
        if (pending) return;
        pending = true;
        button.disabled = true;
        try {
            if (!file) {
                status.textContent = 'جارٍ تجهيز ملف الفاتورة…';
                const response = await fetcher(url.href, {
                    method: 'GET', credentials: 'same-origin', cache: 'no-store', redirect: 'error',
                });
                if (!response.ok || response.headers.get('content-type')?.split(';')[0] !== 'application/pdf') {
                    throw new Error('private_pdf_unavailable');
                }
                const blob = await response.blob();
                if (!blob.size || blob.size > 7_000_000 || await blob.slice(0, 5).text() !== '%PDF-') {
                    throw new Error('private_pdf_invalid');
                }
                const prepared = new FileType([blob], root.dataset.filename, {type: 'application/pdf'});
                if (!nav.canShare({files: [prepared]})) {
                    button.hidden = true;
                    status.textContent = 'مشاركة ملفات PDF غير متاحة على هذا الجهاز؛ نزّل الملف وأرفقه يدويًا.';
                    return;
                }
                file = prepared;
                button.textContent = 'مشاركة PDF من جهازي';
                status.textContent = 'الملف جاهز. اضغط زر المشاركة ثم اختر التطبيق والمستلم.';
                return; // A new tap preserves the browser's required user activation.
            }
            await nav.share({files: [file]});
            status.textContent = 'راجع المشاركة في التطبيق الذي اخترته؛ الموقع لا يؤكد إرسالها أو تسليمها للضيف.';
        } catch (error) {
            status.textContent = error?.name === 'AbortError'
                ? 'أُلغيت المشاركة. يمكنك اختيار التطبيق مجددًا أو تنزيل الملف.'
                : 'تعذرت المشاركة. حاول مجددًا أو نزّل PDF وأرفقه يدويًا.';
        } finally {
            pending = false;
            button.disabled = false;
        }
    });
}

if (typeof document !== 'undefined') {
    document.querySelectorAll('[data-invoice-share]').forEach(root => initInvoiceShare(root));
}
