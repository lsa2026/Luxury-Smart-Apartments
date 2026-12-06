/* Read-only updates: never reload, submit or overwrite a manager's typed reply. */
(() => {
  const roots = Array.from(document.querySelectorAll('[data-contact-translation]'));
  const draft = document.querySelector('[data-contact-draft]');
  const composer = document.querySelector('#id_body');
  let edited = Boolean(composer && composer.value.trim());
  if (draft && composer) composer.addEventListener('input', () => { edited = true; });
  const waiting = state => ['pending', 'processing'].includes(state);
  const pending = () => roots.some(root => waiting(root.dataset.translationState)) ||
    Boolean(draft && waiting(draft.dataset.draftState));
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
          status.textContent = item.status_message || (item.status === 'failed' ?
            'تعذر تجهيز الترجمة؛ يمكنك إعادة المحاولة من داخل الرسالة.' : 'الطلب قيد المعالجة…');
          const retry = root.querySelector('[data-translation-retry]');
          if (retry) retry.hidden = item.status !== 'failed';
          const language = document.querySelector('[data-contact-language]');
          if (ready && language) language.textContent = item.language_name_ar;
        }
        const item = data.draft;
        if (draft && item && item.id === draft.dataset.contactDraft &&
            ['pending', 'processing', 'ready', 'failed'].includes(item.status)) {
          draft.dataset.draftState = item.status;
          draft.querySelector('[data-draft-status]').textContent = item.status_message;
          const preview = draft.querySelector('[data-draft-preview]');
          preview.hidden = item.status !== 'ready';
          preview.textContent = item.status === 'ready' ? item.body : '';
          if (item.status === 'ready' && composer && !edited) composer.value = item.body;
          const language = document.querySelector('#id_language');
          if (item.status === 'ready' && !edited && language) {
            language.value = ['ar', 'fr'].includes(item.language) ? item.language : 'en';
          }
        }
      }
    } catch (_) { /* Preserve original text, notes and any typed reply. */ }
    if (pending() && ++polls < 75) setTimeout(refresh, 8000);
  }
  setTimeout(refresh, 1000);
})();
