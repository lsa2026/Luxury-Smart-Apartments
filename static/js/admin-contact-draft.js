/* Refresh only an untouched composer while a requested SMA draft is pending. */
if (document.querySelector('[data-contact-draft-pending]')) {
  let edited = false;
  document.addEventListener("input", () => { edited = true; }, {once:true});
  document.addEventListener("change", () => { edited = true; }, {once:true});
  setTimeout(() => {
    const body = document.querySelector('#id_body');
    const notes = document.querySelector('#draft-instructions');
    if (!edited && (!body || !body.value.trim()) && (!notes || !notes.value.trim())) window.location.reload();
  }, 8000);
}

/* Translation updates never reload or alter the owner's reply/instructions. */
(() => {
  const roots = Array.from(document.querySelectorAll('[data-contact-translation]'));
  const pending = () => roots.some(root => ['pending', 'processing'].includes(root.dataset.translationState));
  if (!pending()) return;
  const url = new URL(window.location.href);
  url.hash = '';
  url.searchParams.set('translation_status', '1');
  let polls = 0;
  async function refresh() {
    try {
      const response = await fetch(url.toString(), {credentials: 'same-origin', cache: 'no-store'});
      if (response.status === 401 || response.status === 403) return;
      if (response.ok) {
        const data = await response.json();
        for (const item of data.translations || []) {
          const root = roots.find(node => node.dataset.contactTranslation === String(item.contact_id));
          if (!root || !['pending', 'processing', 'ready', 'failed'].includes(item.status)) continue;
          root.dataset.translationState = item.status;
          const ready = item.status === 'ready';
          const subject = root.querySelector('[data-translation-subject]');
          const body = root.querySelector('[data-translation-body]');
          const status = root.querySelector('[data-translation-status]');
          subject.hidden = body.hidden = !ready;
          subject.textContent = ready ? item.subject : '';
          body.textContent = ready ? ('translationPreview' in root.dataset ? Array.from(item.body).slice(0, 220).join('') : item.body) : '';
          status.hidden = ready;
          status.textContent = item.status === 'failed' ? 'تعذر تجهيز الترجمة؛ يمكنك إعادة المحاولة من داخل الرسالة.' : 'سما تترجم السؤال إلى العربية…';
          const retry = root.querySelector('[data-translation-retry]');
          if (retry) retry.hidden = item.status !== 'failed';
          const language = document.querySelector('[data-contact-language]');
          if (ready && language) language.textContent = item.language_name_ar;
        }
      }
    } catch (_) { /* Preserve the original and any typed owner content. */ }
    if (pending() && ++polls < 75) setTimeout(refresh, 8000);
  }
  setTimeout(refresh, 3000);
})();
