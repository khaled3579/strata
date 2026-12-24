// Strata Portable for the OpenCode 1.x provider API. No model load during discovery.
import fs from "node:fs"
import os from "node:os"
import path from "node:path"
import {execFile} from "node:child_process"
import {promisify} from "node:util"
import {fileURLToPath} from "node:url"

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../../..")
const base = path.join(root,".portable")
const state = path.join(base,"state")
const opts = JSON.parse(fs.readFileSync(path.join(base,"settings.json"),"utf8"))
const providerID = "strata-portable"
const api = "http://127.0.0.1:"+opts.port
const logPath = path.join(state,"opencode.log")
const run = promisify(execFile)
const sleep = ms => new Promise(resolve=>setTimeout(resolve,ms))
const jsonFile = file => JSON.parse(fs.readFileSync(file,"utf8").replace(/^\uFEFF/,""))
const log = msg => {
  try {
    if (fs.existsSync(logPath) && fs.statSync(logPath).size > 512000) fs.renameSync(logPath,logPath+".old")
    fs.appendFileSync(logPath,new Date().toISOString()+" "+String(msg).replace(/[\r\n]+/g," ").slice(0,300)+"\n")
  } catch {}
}
const labels = {
  "qwen3.8-flash-next-iq3_s":"Qwen 3.8 Flash Next · IQ3_S",
  "datkurai-coder-uncen-iq1_m":"DatKurai Coder Uncen · IQ1_M",
  "orcarouter-qwen3.8-flash-next-uncensored-iq3_xxs":"OrcaRouter Qwen 3.8 Flash Next Uncensored · IQ3_XXS",
  "Mistral-5-Nano-95B-A7B-Uncensored-Strata":"Mistral 5 Nano 95B A7B"
}

function catalog() {
  const result=Object.create(null)
  for (const row of jsonFile(path.join(state,"web-models.local.json"))) {
    const file=path.resolve(state,row.config)
    if (path.dirname(file)!==path.resolve(state) || !/\.json$/i.test(file) || !fs.existsSync(file)) continue
    const cfg=jsonFile(file), id=cfg.model_name, args=cfg.args||[]
    if (typeof id!=="string" || !id || /[\r\n]/.test(id) || id==="__proto__") continue
    const at=args.indexOf("--max-context")
    const ctx=Number(cfg.nano_options?.context ?? (at>=0?args[at+1]:cfg.max_context))
    const context=Number.isSafeInteger(ctx)&&ctx>0?ctx:32768
    const vision=!!cfg.vision && args.includes("--vision")
    const length=context%1024===0 ? (context/1024)+"K" : String(context)
    result[id]={
      name:(labels[id]||id)+" · Strata Portable · "+length,tool_call:true,attachment:vision,
      reasoning:true,interleaved:{field:"reasoning_content"},
      modalities:{input:vision?["text","image"]:["text"],output:["text"]},
      limit:{context,output:Math.min(8192, Math.max(1,Math.floor(context/2)))},
      cost:{input:0,output:0}
    }
  }
  if (!Object.keys(result).length) throw Error("Strata Portable model catalog is empty")
  return result
}

const tui=path.join(process.env.XDG_STATE_HOME||path.join(os.homedir(),".local","state"),"opencode","model.json")
const desktop=path.join(process.env.APPDATA||path.join(os.homedir(),"AppData","Roaming"),"ai.opencode.desktop","opencode.global.dat")
function watchSelection(file,isDesktop) {
  let stamp,prev,initialized=false
  return () => {
    let curr
    try {
      const mtime=fs.statSync(file).mtimeMs
      if(mtime===stamp)return
      const data=jsonFile(file)
      const m=isDesktop?(typeof data.model==="string"?JSON.parse(data.model):data.model):data
      if (!m || !Array.isArray(m.recent)) return
      curr={top:m.recent[0],variant:m.variant||{}}
      stamp=mtime
    } catch (e) {
      if (e.code==="ENOENT") initialized=true
      return
    }
    const old=prev
    prev=curr
    if(!initialized){ initialized=true; return }
    if (curr.top?.providerID!==old?.top?.providerID || curr.top?.modelID!==old?.top?.modelID)
      return curr.top?.providerID===providerID?curr.top.modelID:""
    // Some TUI builds save the variant on explicit selection before updating recent.
    const changed=Object.keys(curr.variant).filter(k=>k.startsWith(providerID+"/") && curr.variant[k]!==old?.variant[k])
    if (changed.length===1)return changed[0].slice(providerID.length+1)
  }
}

async function request(route, body, timeout=8000) {
  const r=await fetch(api+route,{redirect:"error",signal:AbortSignal.timeout(timeout),
    ...(body?{method:"POST",headers:{"Content-Type":"application/json",Origin:api},body:JSON.stringify(body)}:{})})
  if (!r.ok){
    const info=await r.json().catch(()=>null)
    const reason=String(info?.error?.message||info?.status||"").slice(0,360)
    if (body && r.status===409 && (info?.error?.type==="model_busy" || [
        "Another model switch is already in progress.",
        "Finish the current request before switching models.",
        "The local server is switching models.", "busy"
    ].includes(reason)))return null
    throw Error("Strata "+route+" HTTP "+r.status+" "+reason)
  }
  return r.json()
}
async function health() {
  const h=await request("/health")
  if(h?.service!=="strata" || h.portable_id!==opts.id || typeof h.model!=="string")
    throw Error("المنفذ لا يخص هذه النسخة من Strata Portable.")
  return h
}
async function memoryPlan(id) {
  const profiles=await request("/web-models/profiles",null,15000)
  const row=profiles.rows?.find(r=>r.name===id)
  if(!row?.available)throw Error(row?.reason||"لا يوجد إعداد تشغيل متاح لـ "+id)
  return request("/web-models/plan",{model:id,revision:row.revision,options:row.options},15000)
}
let starting
async function boot() {
  // The command is constant. No project path, model id, or request enters the shell.
  if (!starting) starting=(async()=>{
    log("Starting Strata Portable in the background")
    try {
      const bundled = path.join(base,"py","python.exe")
      await run(fs.existsSync(bundled)?bundled:path.join(base,"py","Scripts","python.exe"),
        ["-I","-B","-X","utf8","-u",path.join(root,"tools","portable.py"),"--no-browser","--offline"],
        {cwd:root,windowsHide:true,timeout:160000,maxBuffer:512000})
    } catch {
      // Another project may have won the launcher's Windows lock.
      for(let i=0;i<18;i++){
        try { return await health() } catch {}
        await sleep(750)
      }
      throw Error("تعذر تشغيل Strata Portable. راجع "+path.join(state,"server.log"))
    }
    return health()
  })().finally(()=>{starting=undefined})
  return starting
}
async function ensureModel(id,obsolete){
  const until=Date.now()+1800000
  let waiting=false,resourceWait=0
  while(Date.now()<until){
    if(obsolete())return
    let h
    try{h=await health()}
    catch(e){
      if(e?.cause?.code!=="ECONNREFUSED" && e.code!=="ECONNREFUSED" && !/Unable to connect|ConnectionRefused/i.test(String(e)))throw e
      h=await boot()
    }
    if(h.loaded && h.model===id)return
    const list=await request("/web-models")
    if (!list.models?.includes(id))throw Error("النموذج غير موجود في قائمة Strata Portable: "+id)
    const [status,activity]=await Promise.all([request("/status"),request("/v1/status")])
    if(status.busy || status.queued || activity.activity?.in_flight){
      if(!waiting){log("Waiting for the active Strata request before loading "+id);waiting=true}
      await sleep(1500)
      continue
    }
    if(obsolete())return
    // Windows can still be releasing the old engine's memory when Strata
    // checks the next model. Check the saved profile, never guess a lower
    // context or change the user's reserve. Unload only the named idle model.
    const plan=await memoryPlan(id)
    if(obsolete())return
    if(!plan){await sleep(1500);continue}
    if(h.loaded && plan.fit.after_unload && plan.hardware.available<plan.fit.host){
      if(plan.fit.issues.length)throw Error(plan.fit.issues.join(" "))
      log("Releasing idle model "+h.model+" before loading "+id)
      const released=await request("/v1/unload",{model:h.model},120000)
      if(!released)await sleep(1500)
      continue
    }
    if(!h.loaded && plan.fit.after_unload)continue
    if(plan.fit.issues.length){
      if(!resourceWait){
        resourceWait=Date.now()
        log("Waiting for free memory for "+id+" ("+plan.hardware.available+" GiB free). "+plan.fit.issues.join(" "))
      }
      if(Date.now()-resourceWait>120000)throw Error(plan.fit.issues.join(" ")+" Available RAM: "+plan.hardware.available+" GiB.")
      await sleep(2500)
      continue
    }
    const route=h.model===id?"/v1/load":"/web-models/switch"
    log("Loading "+id)
    const result=await request(route,{model:id},1200000)
    if(result===null){await sleep(1500);continue}
    const ready=await health()
    if(ready.loaded && ready.model===id){log("Ready "+id);return}
    throw Error("لم يؤكد Strata جاهزية النموذج المطلوب. أعد المحاولة بعد انتهاء التبديل.")
  }
  throw Error("ما زال Strata مشغولًا. أعد المحاولة عند خمول المحرك.")
}
export const StrataModels=async ({client,directory})=>{
  let models={},active="",sequence=0,timer,closed=false,chain=Promise.resolve(),pending
  let sig,changedAt=0,reading=false,configured=false
  const watches=[watchSelection(tui,false),watchSelection(desktop,true)]
  function ensure(id,background=false) {
    if(!configured || !Object.hasOwn(models,id))return Promise.reject(Error("نموذج Strata غير مسجل محليًا: "+id))
    active=id
    const ticket=++sequence
    if(pending?.id===id){
      pending.ticket=ticket
      if(!background)pending.required=true
      return pending.promise
    }
    const item={id,ticket,required:!background}
    const obsolete=()=>!item.required && (closed || item.ticket!==sequence)
    const job=chain.then(async()=>{
      await ensureModel(id,obsolete)
      if(item.required){
        const h=await health()
        if(!h.loaded || h.model!==id)throw Error("تغيّر النموذج في Strata. أعد المحاولة.")
      }
    })
    item.promise=job.finally(()=>{if(pending===item)pending=undefined})
    pending=item
    chain=item.promise.catch(()=>{})
    return item.promise
  }
  async function poll(){
    if(closed||reading)return
    reading=true
    try{
      for(const pick of watches){
        const chosen=pick()
        if(chosen===undefined)continue
        if(!chosen){sequence++;active="";continue}
        if(!Object.hasOwn(models,chosen))continue
        log("Selected "+chosen)
        ensure(chosen,true).catch(async e=>{
          log("Failed "+chosen+" "+e.message)
          if(active===chosen && !closed)try{
            await client?.tui?.showToast?.({body:{title:"Strata",message:e.message,variant:"error",duration:9000}})
          }catch{}
        })
      }
      const next=JSON.stringify(catalog())
      if(next!==sig){sig=next;changedAt=Date.now()}
      if(!changedAt || Date.now()-changedAt<5000 || pending || !client?.instance?.dispose)return
      if(JSON.stringify(models)===next){changedAt=0;return}
      const s=await client.session.status({query:{directory}})
      if(!s.data||Object.values(s.data).some(v=>v.type!=="idle"))return
      changedAt=0
      await client.instance.dispose({query:{directory}})
    }catch(e){if(!changedAt)log(e.message);changedAt=Date.now()}
    finally{reading=false}
  }
  return {
    async config(c){
      clearInterval(timer)
      configured=false
      const p=c.provider?.[providerID]
      if(!p || p.options?.baseURL?.replace(/\/$/,"")!==api+"/v1")return
      try{models=catalog()}catch(e){log(e.message);models=p.models||{}}
      p.models=models
      sig=JSON.stringify(models)
      configured=true
      for(const pick of watches)pick()
      timer=setInterval(poll,1100)
      timer.unref?.()
    },
    async "chat.message"({model}){
      if(model?.providerID===providerID)await ensure(model.modelID)
    },
    async "chat.params"({model},out){
      if(model?.providerID!==providerID)return
      const id=model.modelID??model.id
      await ensure(id)
      if(id==="Mistral-5-Nano-95B-A7B-Uncensored-Strata")out.temperature=0
    },
    async "experimental.provider.small_model"({provider},out){
      if(provider.id!==providerID)return
      const id=active || (await health().catch(()=>null))?.model
      if(id && provider.models?.[id])out.model=provider.models[id]
    },
    async dispose(){closed=true;clearInterval(timer)}
  }
}

