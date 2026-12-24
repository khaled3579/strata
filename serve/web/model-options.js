/* Model discovery and load preview. Downloaded filenames are always plain text. */
window.StrataProfiles = (() => {
  const el = id => document.getElementById(id);
  const panel = document.createElement("dialog");
  panel.id="model-options";
  panel.lang="ar";
  panel.dir="rtl";
  panel.setAttribute("aria-labelledby","mo-title");
  panel.innerHTML = [
    '<header><div><h2 id="mo-title">إعدادات النموذج</h2><small>تُحفظ إعدادات كل نموذج بعد نجاح التحميل.</small></div>',
    '<button type="button" aria-label="إغلاق" id="mo-close">×</button></header>',
    '<section id="mo-body"><div class="mo-row"><select id="mo-model" dir="ltr" aria-label="النموذج"></select><button id="mo-scan">تحديث القائمة</button></div>',
    '<div id="mo-meta" dir="auto"></div><div id="mo-details"><div id="mo-limit"></div>',
    '<div class="mo-row mo-mode"><label><input type="checkbox" id="mo-auto"> الضبط الآلي عند اختيار النموذج</label><button id="mo-reset">استرجاع المحفوظ</button></div>',
    '<small id="mo-mode-note"></small><div id="mo-fields"></div></div></section>',
    '<footer><div id="mo-hw" dir="ltr"></div><div id="mo-fit" role="status" aria-live="polite"></div>',
    '<div class="mo-row mo-actions"><button id="mo-apply" disabled>حفظ وتحميل</button><button id="mo-cancel">إلغاء</button></div></footer>'
  ].join("");
  document.body.append(panel);
  const groups = [
    ["السياق والذاكرة", [
      ["context","طول السياق · Context",2048,262144],
      ["resident","KV المقيم على الكرتين",0,262144],
      ["kv","دقة KV",["int8","fp16","k8v4","q4_0"]],
      ["split","طبقات الكرت الأول / الثاني",["auto",...Array.from({length:25},(_,i)=>String(12+i))]],
      ["ram","احتياطي RAM بالجيجابايت",6,48],
      ["reserve","احتياطي كل كرت بالميجابايت",700,8192],
      ["reserve_gib","احتياطي كل كرت · GiB",.5,4,.01]
    ],"السياق يشمل السؤال والرد. في السياق الطويل يُنقل باقي KV إلى الرام. الصفر يُبقي KV بالكامل على الكرتين."],
    ["التوليد والتفكير",[
      ["thinking","مستوى التفكير · Thinking",["none","low","medium","high"]],
      ["budget","ميزانية التفكير",0,262144],["max","حد الرد بالتوكن",0,262144],
      ["temperature","Temperature",0,1.5,.01],["top_k","Top K",1,64],["top_p","Top P",.01,1,.01],
      ["min_p","Min P",0,1,.01],["seed","Seed",0,2147483647],["penalty_last_n","Penalty last N",0,32768],
      ["presence_penalty","Presence penalty",0,2,.01],["frequency_penalty","Frequency penalty",0,2,.01],
      ["repetition_penalty","Repetition penalty",.1,2,.01]
    ],"الصفر في حد الرد أو ميزانية التفكير يترك الحد للمحرك. الصفر في Seed يعني اختيارًا عشوائيًا."],
    ["التسريع والرؤية",[
      ["spec","عدد توكنات MTP",0,8],["draft","خانات مسودة MTP",0,512],["confidence","MTP min P",0,1,.01],
      ["prefill","Prefill",["auto","256","512","1024","2048","4096","8192"]],
      ["vision","الرؤية على الكرت","checkbox"],["workers","خيوط المعالج",0,64],["pcie","حصة PCIe",-1,1,.01]
    ],"الصفر يوقف MTP، ويترك عدد الخيوط تلقائيًا. حصة PCIe بين 0 و1، أو ‎-1 للاختيار التلقائي."],
    ["التخزين المؤقت والخبراء",[
      ["warm","الخبراء أثناء قراءة الطلب",0,512],["cache","الخبراء أثناء التوليد",0,28],
      ["ple","قراءة PLE",["direct","mmap","ram"]],["prompt_cache","Prompt cache",0,12],
      ["conversation","ذاكرة المحادثات بالميجابايت",0,8192],["adapt_every","Adapt every",0,256],
      ["adapt_swaps","Adapt swaps",0,512],["adapt_decay","Adapt decay",0,1,.01]
    ],"اختيار ram يزيد استهلاك الذاكرة. اترك مساحة للنظام والبرامج المفتوحة."]
  ];
  let inputs = {};
  const list=el("mo-model"), apply=el("mo-apply"), auto=el("mo-auto");
  const txt=(id,value)=>{el(id).textContent=value;};
  const create=(tag,parent,text)=>{const n=document.createElement(tag);parent.append(n);if(text)n.textContent=text;return n;};
  const fmt=n=>Number(n).toLocaleString("en-US");
  let rows=[], row=null, seq=0, timer, pending=false, valid=null, active=false, activeLoaded=false, scan=0;
  // Profiles describe their supported settings through options, bounds and
  // choices. Rebuild on selection so no controls leak from the previous row.
  function renderFields() {
    el("mo-fields").replaceChildren();
    inputs={};
    for (const [i,[title,fields,note]] of groups.entries()) {
      const visible=fields.filter(([key])=>Object.hasOwn(row.options,key));
      if(!visible.length)continue;
      const section=create("details",el("mo-fields"));
      section.open=i<2;
      create("summary",section,title);
      if (!i) create("div",section).id="mo-presets";
      const grid=create("div",section);grid.className="mo-grid";
      for(const [key,label,kind,max,step] of visible) {
        const wrap=create("label",grid);
        create("span",wrap,label);
        const choices=row.choices?.[key] || (Array.isArray(kind)?kind:null);
        const node=create(choices?"select":"input",wrap);
        node.dir="ltr"; node.id="mo-"+key; inputs[key]=node;
        if(choices) {
          for(const val of choices) node.add(new Option(row.captions?.[key]?.[val] ||
              (key==="split"&&val!=="auto"?val+" / "+(48-val):val),val));
        } else if(kind==="checkbox") node.type=kind;
        else {
          const [lo,hi]=row.bounds?.[key] || [kind,max];
          Object.assign(node,{type:"number",min:lo,max:hi,step:row.steps?.[key]||step||1,required:true});
        }
        node.oninput=()=>{
          if(key==="context" && node.valueAsNumber>=2048) adjustKV(node.valueAsNumber);
          updateControls();
          schedule(false);
        };
      }
      create("small",section,row.notes?.[i]||note);
    }
  }
  function updateControls() {
    if(inputs.confidence)inputs.confidence.disabled=!row.mtp || !Number(inputs.spec?.value);
    if(inputs.draft)inputs.draft.disabled=!row.mtp || !Number(inputs.spec?.value);
  }
  function adjustKV(c) {
    if(!inputs.resident)return;
    if(c<=32768 && +inputs.resident.value>c) inputs.resident.value=0;
    if(c>32768 && (!+inputs.resident.value || +inputs.resident.value>c)) inputs.resident.value=32768;
  }
  function fill(v){
    for(const [k,n] of Object.entries(inputs)) {
      if(n.type==="checkbox") n.checked=v[k]; else n.value=v[k];
      n.disabled=(k==="vision"&&!row.vision)||(["confidence","spec"].includes(k)&&!row.mtp);
    }
    if(inputs.context)inputs.context.max=row.limit;
    updateControls();
  }
  function read(){
    const v={};
    for(const [key,n] of Object.entries(inputs))
      v[key]=n.type==="checkbox"?n.checked:n.type==="number"?n.valueAsNumber:n.value;
    return v;
  }
  async function api(path,body) {
    const res=await fetch("web-models/"+path,{headers:headers(!!body),cache:"no-store",
       ...(body?{method:"POST",body:JSON.stringify(body)}:{})});
    const result=await res.json();
    if(!res.ok) throw new Error(result.error?.message||"HTTP "+res.status);
    return result;
  }
  function status(message,bad=false) {
    txt("mo-fit",message);el("mo-fit").classList.toggle("mo-error",bad);
  }
  function invalidate() {
    clearTimeout(timer);seq++;valid=null;apply.disabled=true;
  }
  function schedule(suggest) {
    invalidate();
    const id=seq;
    if(!suggest){
      const invalid=Object.values(inputs).find(n=>!n.disabled && (n.validity.valueMissing || n.validity.badInput || n.validity.rangeUnderflow || n.validity.rangeOverflow || n.step==="1" && n.validity.stepMismatch));
      if(invalid)return status("تحقّق من قيمة "+invalid.labels[0].querySelector("span").textContent+" ضمن المجال "+invalid.min+" إلى "+invalid.max+".",true);
    }
    status(suggest?"جارٍ فحص النموذج والجهاز لاختيار إعدادات مقترحة…":"جارٍ فحص الحدود والذاكرة…");
    timer=setTimeout(async()=>{
      try {
        const payload={model:row.name,revision:row.revision};
        const plan=await api("plan",{...payload,...(suggest?{auto:true}:{options:read()})});
        if(id!==seq)return;
        if(suggest)fill(plan.options);
        const {fit,hardware:hw}=plan;
        if(inputs.workers)inputs.workers.max=Math.min(hw.workers,row.bounds?.workers?.[1]??hw.workers);
        txt("mo-hw",["المتاح من الإجمالي   RAM "+hw.available+" / "+hw.ram+" GiB",...hw.cards.map(g=>"GPU "+g.index+"  "+(g.free/1024).toFixed(1)+" / "+(g.total/1024).toFixed(1)+" GiB")].join("    ·    "));
        if(fit.issues.length) return status(fit.issues.join(" "),true);
        const live=row.name===currentModel && activeLoaded;
        const reload= !live || !row.load_keys || row.load_keys.some(k=>plan.options[k]!==row.options[k]);
        txt("mo-apply",row.prepare?"تجهيز وتحميل النموذج":reload?"حفظ وتحميل":"حفظ وتطبيق");
        const notice=suggest?(row.auto_note||"اقتراح مبدئي لأطول سياق مناسب.")+" ":"";
        const action=!reload?"تُطبّق القيم دون إعادة التحميل.":live?"يلزم إعادة تحميل النموذج لتطبيق هذه القيم.":fit.after_unload?"سيُفرَّغ النموذج الحالي عند التحميل.":"";
        const estimate=row.load_keys ? "حجم KV نحو "+fit.kv+" GiB. " :
          "التقدير مع الاحتياطي "+fit.host+" GiB RAM، وبحد أدنى "+fit.card+" GiB لكل كرت. حجم KV نحو "+fit.kv+" GiB. ";
        status(notice+estimate+action+(row.greedy_mtp && plan.options.spec && plan.options.temperature>0?" تسريع MTP متوقف عند حرارة أعلى من صفر.":""));
        valid={request:{...payload,options:plan.options},liveApply:!reload};
        apply.disabled=false;
      }catch(err){if(id===seq) status(err.message,true);}
    },suggest?0:300);
  }
  function select(name,manual=false) {
    invalidate();
    row=rows.find(r=>r.name===name)||rows[0];
    if(!row)return;
    list.value=row.name;
    el("mo-details").hidden=!row.available;
    txt("mo-apply","حفظ وتحميل");
    txt("mo-hw","");
    txt("mo-meta",row.filename+(row.available?"  ·  "+row.size.toFixed(1)+" GiB  ·  "+row.parts+" "+(row.format||"GGUF")+"  ·  GPU "+row.gpu.join(" + "):""));
    if(!row.available && row.format)return status(row.reason||"ملفات النموذج غير مكتملة",true);
    if(!row.available)return status(row.filename.toLowerCase().endsWith(".basalt")
      ?"هذا الملف بصيغة Basalt. شغّله باستخدام Basalt أو أضف نسخة GGUF متوافقة مع Strata."
      :"لا يمكن تحميل الملف في هذه النسخة من Strata. "+row.reason,true);
    renderFields();
    txt("mo-limit","حد السياق في المشغّل "+fmt(row.limit)+" توكن"+(row.name===currentModel && activeLoaded && health.max_context?"  ·  السياق النشط "+fmt(health.max_context):"")+
      "  ·  "+(row.mtp?"يدعم MTP":"ملفات MTP غير متوفرة")+"  ·  "+(row.vision?"الرؤية متاحة":"الرؤية غير متاحة لهذا النموذج"));
    txt("mo-apply",row.prepare?"تجهيز وتحميل النموذج":"حفظ وتحميل");
    txt("mo-mode-note",(auto.checked?"ستُعرض توصية قابلة للتعديل عند كل اختيار. التحميل يحتاج تأكيدك.":"الوضع اليدوي. عدّل القيم أو استخدم الإعدادات المحفوظة.")+
        (row.prepare?" يحتاج التجهيز المحلي لأول مرة مساحة قرص إضافية وقد يستغرق دقائق.":""));
    el("mo-presets").replaceChildren();
    for(const c of new Set(row.presets||[32768,65536,131072,row.limit]))if(c<=row.limit) {
      const b=create("button",el("mo-presets"),fmt(c)+(c===row.limit?" · الحد الأقصى":""));
      b.onclick=()=>{inputs.context.value=c;adjustKV(c);schedule(false);};
    }
    fill(row.options);
    schedule(auto.checked&&!manual);
  }
  function sampling(v) {
    Object.assign(settings,{profileModel:currentModel,thinking:v.thinking,temperature:v.temperature,
      top_k:v.top_k,top_p:v.top_p,max:String(v.max||""),seed:String(v.seed||"")});
    store.set("sampling",settings);
  }
  async function refresh(force=false) {
    if(pending||modelOp||(!force&&panel.open))return active;
    const id=++scan;
    const result=await api("profiles");
    if(id!==scan||pending||modelOp)return active;
    if(!result.rows?.length) return false;
    const changed=currentModel && currentModel!==result.current;
    const was=rows.find(r=>r.name===result.current)?.revision;
    currentModel=result.current;rows=result.rows;active=true;activeLoaded=result.loaded;
    const current=rows.find(r=>r.name===currentModel);
    if(current?.available && (changed||settings.profileModel!==currentModel ||
        (settings.profileRevision && settings.profileRevision!==current.revision)))sampling(current.options);
    if(current?.revision && settings.profileRevision!==current.revision) {
      settings.profileRevision=current.revision;
      store.set("sampling", settings);
    }
    if(changed || (was && was!==current?.revision))await Promise.all([loadHealth(),loadShared()]);
    const head=el("model-select");
    const options=()=>rows.map(r=>new Option((r.available?r.prepare?"◇ ":"":"⚠ ")+r.name,r.name,false,r.name===currentModel));
    if(force||document.activeElement!==head) {
      head.replaceChildren(...options());
      head.hidden=false;
    }
    head.title=currentModel+" · "+fmt(health.max_context||current?.options?.context||0);
    el("model-options-btn").hidden=false;
    el("model-options-btn").querySelector("span").textContent="ضبط النموذج"+(activeLoaded && health.max_context?" · "+fmt(health.max_context):"");
    if(force)list.replaceChildren(...options());
    modelButton(lastMetrics?.live||{});
    return true;
  }
  async function open(name) {
    if(modelOp||pending)return;
    if(!panel.open)panel.showModal();
    invalidate();
    el("mo-details").hidden=true;
    status("جارٍ فحص المجلد…");
    try{
      auto.checked=store.get("profile-auto",false)===true;
      await refresh(true);
      if(!panel.open)return;
      select(name||currentModel);
      el("mo-body").scrollTop=0;
    }catch(e){status(e.message,true);}
  }
  el("model-options-btn").onclick=()=>open(currentModel);
  el("mo-scan").onclick=()=>open(list.value);
  list.onchange=()=>select(list.value);
  auto.onchange=()=>{
    store.set("profile-auto",auto.checked);
    if(auto.checked)return select(list.value);
    txt("mo-mode-note","الوضع اليدوي. احتفظنا بالقيم المعروضة لتعديلها قبل التحميل.");
    schedule(false);
  };
  el("mo-reset").onclick=()=>select(list.value,true);
  el("mo-close").onclick=el("mo-cancel").onclick=()=>panel.close();
  panel.oncancel=e=>{if(pending)e.preventDefault();};
  panel.onclose=invalidate;
  apply.onclick=async()=>{
    if(!valid||pending)return;
    const {request,liveApply}=valid;

    if(Object.entries(read()).some(([k,v])=>v!==request.options[k]))return schedule(false);
    pending=true;invalidate();
    el("mo-body").inert=true;el("mo-cancel").disabled=el("mo-close").disabled=true;
    status(liveApply?"جارٍ تطبيق الإعدادات…":row.prepare?"جارٍ تجهيز ملفات النموذج محليًا ثم تحميله…":"جارٍ فحص الذاكرة وتحميل النموذج على الكرتين…");
    try {
      await applyWebModel(request);
      panel.close();
      toast("success",liveApply?"تم تطبيق الإعدادات":"تم تحميل النموذج",currentModel+" · "+fmt(health.max_context)+" tokens");
    } catch(err) {
      status(err.message+" · حدّث القائمة للمحاولة مجددًا.",true);
    } finally {
      pending=false;el("mo-body").inert=false;el("mo-cancel").disabled=el("mo-close").disabled=false;
      if(!panel.open)refresh().catch(()=>{});
    }
  };
  async function discover() {
    if(document.hidden || modelOp || pending)return;
    if(!panel.open)return refresh();
    const id=scan, fresh=await api("profiles");
    if(!panel.open||pending||modelOp||id!==scan)return;
    const key=r=>[r.name,r.available,r.revision,r.reason,r.prepare];
    if(JSON.stringify(fresh.rows.map(key))===JSON.stringify(rows.map(key)))return;
    const keep=row?.name;
    rows=fresh.rows;
    list.replaceChildren(...rows.map(r=>new Option((r.available?r.prepare?"◇ ":"":"⚠ ")+r.name,r.name)));
    const selected=rows.find(r=>r.name===keep);
    if(selected && selected.revision===row.revision && selected.reason===row.reason){
      list.value=keep;
    }else{
      invalidate();
      el("mo-details").hidden=true;
      status("تغيّرت ملفات النموذج المحدد. حدّث القائمة قبل التحميل.",true);
    }
  }
  setInterval(()=>discover().catch(()=>{}),15000);
  return {open,refresh,sampling,ready:()=>active};
})();

