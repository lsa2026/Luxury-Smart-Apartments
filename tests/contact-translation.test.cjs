const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync('static/js/admin-contact-draft.js', 'utf8');

function page(result, preview=false) {
  const timers=[], calls=[], language={textContent:'غير محددة'};
  const composer={value:'رد بدأ المدير كتابته'}, notes={value:'توجيه عربي محفوظ'};
  const elements=Object.fromEntries(['subject','body','status','retry'].map(k=>[k,{hidden:true,textContent:''}]));
  const root={dataset:{contactTranslation:'7',translationState:'pending'},querySelector:s=>elements[s.match(/data-translation-(.*)\]/)[1]]};
  if (preview) root.dataset.translationPreview='';
  vm.runInNewContext(source, {
    URL, document:{querySelector:s=>s==='[data-contact-language]'?language:s==='#id_body'?composer:s==='#draft-instructions'?notes:null,
      querySelectorAll:()=>[root]},
    window:{location:{href:'https://example.invalid/admin/contact/?page=2#composer',reload:()=>assert.fail('must not reload')}},
    setTimeout:callback=>timers.push(callback),
    fetch:async (url,options)=>{calls.push({url,options}); if(result instanceof Error) throw result;return result;},
  });
  return {timers,calls,language,composer,notes,elements,root};
}
function response(status='ready',body='<script>unsafe()</script> العربية') {
  return {status:200,ok:true,json:async()=>({translations:[{contact_id:7,status,subject:'سؤال مترجم',body,language_name_ar:'الكرواتية'}]})};
}
test('translation updates safely without reloading, submitting or losing typed reply/notes',async()=>{
  const p=page(response()); await p.timers.shift()();
  assert.equal(p.composer.value,'رد بدأ المدير كتابته');assert.equal(p.notes.value,'توجيه عربي محفوظ');
  assert.equal(p.elements.body.textContent,'<script>unsafe()</script> العربية');
  assert.equal(p.language.textContent,'الكرواتية'); assert.equal(p.elements.body.hidden,false);
  assert.equal(p.root.dataset.translationState,'ready');assert.equal(p.timers.length,0);
  assert.equal(p.calls[0].url,'https://example.invalid/admin/contact/?page=2&translation_status=1');
  assert.equal(p.calls[0].options.method,undefined);assert.equal(p.calls[0].options.cache,'no-store');
  assert.equal(p.calls[0].options.credentials,'same-origin');
});
test('preview preserves Unicode codepoints',async()=>{
  const p=page(response('ready','🌍'.repeat(250)),true);await p.timers.shift()();
  assert.equal(p.elements.body.textContent,'🌍'.repeat(220));
});
test('failed translation offers retry and keeps owner content',async()=>{
  const p=page(response('failed'));await p.timers.shift()();assert.equal(p.elements.retry.hidden,false);
  assert.equal(p.elements.body.hidden,true);assert.equal(p.composer.value,'رد بدأ المدير كتابته');
});
test('network failure preserves content and permits a bounded later read',async()=>{
  const p=page(new Error('offline'));await p.timers.shift()();assert.equal(p.timers.length,1);
  assert.equal(p.composer.value,'رد بدأ المدير كتابته');assert.equal(p.root.dataset.translationState,'pending');
});
test('lost owner session stops polling',async()=>{
  const p=page({status:403,ok:false});await p.timers.shift()();assert.equal(p.timers.length,0);
});

test('reply fills untouched composer despite manager notes, without submitting',async()=>{
  const timers=[], body={value:'',addEventListener:()=>{}}, language={value:'ar'};
  const state={textContent:''}, preview={hidden:true,textContent:''};
  const draft={dataset:{contactDraft:'same-id',draftState:'pending'},querySelector:s=>s==='[data-draft-status]'?state:preview};
  vm.runInNewContext(source, {
    URL,document:{querySelectorAll:()=>[],querySelector:s=>s==='[data-contact-draft]'?draft:s==='#id_body'?body:s==='#id_language'?language:null},
    window:{location:{href:'https://example.invalid/contact/7/',reload:()=>assert.fail('no reload')}},
    setTimeout:f=>timers.push(f),
    fetch:async()=>({status:200,ok:true,json:async()=>({translations:[],draft:{id:'same-id',status:'ready',status_message:'جاهزة',body:'Please specify your dates.',language:'en'}})}),
  });
  await timers.shift()();
  assert.equal(body.value,'Please specify your dates.');assert.equal(language.value,'en');
  assert.equal(preview.hidden,false);assert.equal(state.textContent,'جاهزة');assert.equal(timers.length,0);
});

test('arriving reply never overwrites typed manager text and always exposes separate draft',async()=>{
  const timers=[], body={value:'بدأ المدير ردًا',addEventListener:()=>{}};
  const preview={hidden:true,textContent:''}, state={textContent:''};
  const draft={dataset:{contactDraft:'same-id',draftState:'processing'},querySelector:s=>s==='[data-draft-status]'?state:preview};
  vm.runInNewContext(source, {
    URL,document:{querySelectorAll:()=>[],querySelector:s=>s==='[data-contact-draft]'?draft:s==='#id_body'?body:null},
    window:{location:{href:'https://example.invalid/contact/7/'}},setTimeout:f=>timers.push(f),
    fetch:async()=>({status:200,ok:true,json:async()=>({draft:{id:'same-id',status:'ready',status_message:'جاهزة',body:'<script>untrusted text</script>',language:'en'}})}),
  });
  await timers.shift()();assert.equal(body.value,'بدأ المدير ردًا');
  assert.equal(preview.textContent,'<script>untrusted text</script>');assert.equal(preview.hidden,false);
});
