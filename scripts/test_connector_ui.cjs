// Exercise the actual onboarding script in a small DOM harness.
const fs=require('fs'),vm=require('vm'),assert=require('assert');
const nodes=new Map(),intervals=[],requests=[];
class Node {
  constructor(){this.hidden=false;this.value="";this.style={};this.dataset={};this.listeners={};this.lastChild={textContent:''};this.elements={company:new NodeControl(),godown:new NodeControl(),purchase_ledger:new NodeControl(),sales_ledger:new NodeControl(),test_company:{checked:false},code:{value:'',focus(){}},replace:{checked:false}};this.elements.namedItem=key=>this.elements[key];this.classList={contains:()=>true,add(){},remove(){}};}
  addEventListener(name,fn){this.listeners[name]=fn;}
  setAttribute(name,value){this[name]=value;}
  scrollIntoView(){}
  append(...children){this.children=(this.children||[]).concat(children);}
  remove(){this.removed=true;}
  querySelector(){return this.submitButton||(this.submitButton={disabled:false});} replaceChildren(...children){this.children=children;} reset(){} close(){} showModal(){this.open=true;} click(){return this.listeners.click?.();}
}
class NodeControl {constructor(){this.value='';this.children=[];this.listeners={};}addEventListener(name,fn){this.listeners[name]=fn;}replaceChildren(){this.children=[];this.value='';}append(child){this.children.push(child);if(this.children.length===1)this.value=child.value;} }
const node=id=>{if(!nodes.has(id))nodes.set(id,new Node());return nodes.get(id);};
let status={paired:true,online:false,connection_state:'connector_offline',can_configure:true,companies:[],installer_url:'/api/v1/integrations/tally/helper/download'};
const document={hidden:false,body:new Node(),getElementById:node,addEventListener(){},createElement:()=>new Node()};
const window={fetchWithAuth:async(url,opts)=>{
  requests.push([url,opts]);return {ok:true,json:async()=>url.endsWith('/helper/status')?structuredClone(status):url.endsWith('/setup/check')?{...status,connection_state:'live_available'}:{configured:false,can_configure:true}};
}};
const context={window,document,MutationObserver:class{observe(){}},setInterval:fn=>intervals.push(fn),setTimeout(){},URL,Date,FormData:class{}};
vm.runInNewContext(fs.readFileSync('app/web/business-tally.js','utf8'),context);
async function flush(){for(let i=0;i<12;i++)await Promise.resolve();}
(async()=>{
  await flush();node('businessConnections').open=true;await window.openBusinessTally();
  assert.equal(node('tallyDownload').hidden,false,'paired offline PC must retain download');
  assert.match(node('tallyReadStatus').textContent,/Windows Start/);
  status={...status,online:true,connection_state:'tally_closed'};await intervals[0]();await flush();
  assert.match(node('businessConnectionTop').lastChild.textContent,/Tally closed/,'open dialog must refresh badge');
  assert.match(node('tallyReadStatus').textContent,/automatically/);
  await node('tallyVerifySetup').listeners.click();await flush();
  assert.match(node('tallyReadStatus').textContent,/Live stock access verified/);
  status={...status,connection_state:'checking'};node('tallyPairForm').hidden=false;node('tallyPairForm').elements.code.value='KEEP-MY-DRAFT';
  await intervals[0]();await flush();assert.equal(node('tallyPairForm').elements.code.value,'KEEP-MY-DRAFT','refresh must not reset code form');
  const fetchBeforeDownload=window.fetchWithAuth;
  let finishHead,downloadChecks=0;
  window.fetchWithAuth=async(url,options)=>{
    assert.equal(url,'/api/v1/integrations/tally/helper/download');assert.equal(options.method,'HEAD');downloadChecks++;
    return await new Promise(resolve=>finishHead=resolve);
  };
  const downloading=node('tallyDownload').listeners.click();
  await node('tallyDownload').listeners.click();
  assert.equal(downloadChecks,1,'repeated clicks must not start parallel installer requests');
  assert.equal(node('tallyDownload').disabled,true);
  assert.match(node('tallyReadStatus').textContent,/download check/);
  finishHead({ok:true});await downloading;
  const downloadLink=document.body.children.at(-1);
  assert.equal(downloadLink.href,status.installer_url,'browser streams authenticated same-origin URL directly');
  assert.equal(downloadLink.download,'PhilixaTallyConnectorSetup.exe');assert.equal(downloadLink.removed,true);
  assert.equal(node('tallyDownload').disabled,false);assert.match(node('tallyReadStatus').textContent,/Download requested/);
  const linksBefore=document.body.children.length;
  window.fetchWithAuth=async()=>({ok:false,status:403});await node('tallyDownload').listeners.click();
  assert.equal(document.body.children.length,linksBefore,'forbidden access must not launch download');
  assert.match(node('tallyReadStatus').textContent,/owner\/admin/);
  window.fetchWithAuth=fetchBeforeDownload;
  status={...status,distribution:{channel:'store',url:'https://apps.microsoft.com/detail/9ABCDEFGHIJK'},
    diagnostics:{package_kind:'msix',startup_configured:false,startup_state:'disabled_by_user'}};
  await intervals[0]();await flush();
  assert.match(node('tallyDownload').textContent,/Microsoft Store/);
  assert.match(node('tallyReadStatus').textContent,/Windows Startup Apps/);
  await node('tallyDownload').listeners.click();
  assert.equal(document.body.children.at(-1).href,status.distribution.url);
  assert.match(node('tallyReadStatus').textContent,/Microsoft Store opened/);
  assert(!node('tallyReadStatus').textContent.includes('Setup.exe'));
  status={...status,distribution:{channel:'unavailable',url:null},diagnostics:null};
  await intervals[0]();await flush();
  assert.equal(node('tallyDownload').dataset.channel,'legacy');
  status={...status,connection_state:'live_available',alter_sync_update_required:true};
  await intervals[0]();await flush();
  assert.equal(node('tallyDownload').hidden,false,'paired live PC needing v13 must show download button');
  assert.equal(node('tallyDownload').textContent,'Download updated Tally Connector');
  assert.match(node('tallyReadStatus').textContent,/Auto-sync/);
  status={...status,alter_sync_update_required:false};
  status={...status,companies:[{name:'Remote Practice'}]};
  const beforeSetup=window.fetchWithAuth;
  window.fetchWithAuth=async(url,opts)=>{
    if(url.endsWith('/test'))return {ok:true,json:async()=>JSON.parse(opts.body).company?{non_gst:true,godowns:['Main Location'],purchase_ledgers:['Purchase','Purchase Return'],sales_ledgers:['Sales']}:{companies:['Remote Practice']}};
    return beforeSetup(url,opts);
  };
  await window.openBusinessPurchaseSetup('Remote Practice');
  assert.equal(node('tallyAdvanced').open,true,'guided setup exposes the existing mappings form');
  assert.equal(node('tallyConnectionForm').elements.company.value,'Remote Practice');
  assert.equal(node('tallyConnectionForm').elements.test_company.checked,false,'must not silently authorise a company as a test company');
  assert.equal(node('tallyConnectionForm').elements.purchase_ledger.value,'Purchase','standard Purchase ledger pre-fills when matched unambiguously');
  assert.equal(node('tallyPurchaseSetup').hidden,false);
  window.fetchWithAuth=async(url,opts)=>{
    if(url.endsWith('/test'))return {ok:true,json:async()=>JSON.parse(opts.body).company?{non_gst:true,godowns:['Main Location'],purchase_ledgers:['Local Purchase','Import Purchase'],sales_ledgers:['Sales']}:{companies:['Remote Practice']}};
    return beforeSetup(url,opts);
  };
  await window.openBusinessPurchaseSetup('Remote Practice');
  assert.equal(node('tallyConnectionForm').elements.purchase_ledger.value,'','ambiguous multiple purchase ledgers require explicit selection');
  node('tallyAdvanced').open=false;
  window.fetchWithAuth=async()=>{throw new Error('Network unavailable');};
  const failedSetup=window.openBusinessPurchaseSetup();
  assert.equal(node('tallyAdvanced').open,true,'expand before waiting for network');
  assert.equal(node('tallyPurchaseSetup').disabled,true,'show busy state immediately');
  await failedSetup;
  assert.match(node('tallyReadStatus').textContent,/Purchase setup nahi khul saka: Network unavailable/,'configuration failure must be visible outside collapsed details');
  assert.equal(node('tallyPurchaseSetup').disabled,false);
  window.fetchWithAuth=async(url,opts)=>{
    if(url.endsWith('/test'))return {ok:true,json:async()=>JSON.parse(opts.body).company?{non_gst:true,godowns:['Main Location'],purchase_ledgers:['Purchase','Purchase Return'],sales_ledgers:['Sales']}:{companies:['Remote Practice']}};
    return beforeSetup(url,opts);
  };
  await window.openBusinessPurchaseSetup('Unapproved Company');
  assert.match(node('tallyConnectionStatus').textContent,/Company access badal/);
  let guidedClick;
  window.renderBusinessTally(new Node(),{purchase_setup:{company:'Remote Practice'},connect_tally:true},{submit(){},connect(){throw new Error('must not ask to pair again');},toolButton(parent,label,fn){assert.equal(label,'Purchase entry setup');guidedClick=fn;}});
  assert.equal(typeof guidedClick,'function');
  let gstClick,openedGST;
  window.openDraftWithDoc=async id=>{openedGST=id;};
  window.renderBusinessTally(new Node(),{gst_purchase_draft:{id:'gst-working-copy'}},{submit(){},connect(){throw new Error('must not re-pair GST');},toolButton(parent,label,fn){assert.equal(label,'GST purchase review');gstClick=fn;}});
  await gstClick();assert.equal(openedGST,'gst-working-copy','chat GST opens the existing validated Bills form');
  window.fetchWithAuth=beforeSetup;
  let recursivePreviews=0;
  const callbacks={submit(){},toolButton(){},connect(){},renderResult(){recursivePreviews++;}};
  window.renderBusinessTally(new Node(),{tally_action:'draft',preview:{can_confirm:false}},callbacks);
  assert.equal(recursivePreviews,0,'preview action must not recursively render another preview/status panel');
  let statusClick;
  const actionTools=new Node();
  window.renderBusinessTally(actionTools,{tally_action:'queued',sync_status:'queued',response:'Still queued'},
    {...callbacks,toolButton(panel,label,fn){if(label==='Status check (no resend)')statusClick=fn;}});
  const panel=actionTools.children[0],message=panel.children[0];
  assert.equal(message.textContent,'Still queued','initial action status must be visible');
  window.fetchWithAuth=async()=>{throw new Error('Network unavailable');};
  await statusClick();
  assert.equal(message.textContent,'Network unavailable','status errors must be attached to the visible panel');
  const chatMessage=new Node(),controls=new Node();
  const buttonCallbacks={...callbacks,updateMessage(text){chatMessage.textContent=text;return chatMessage;},
    toolButton(parent,label,fn){const button=new Node();button.textContent=label;button.click=fn;parent.append(button);}};
  window.renderBusinessTally(controls,{tally_action:'approved',sync_status:'queued',response:'Sync pending'},buttonCallbacks);
  const actionPanel=controls.children[0];
  assert.equal(chatMessage.textContent,'Sync pending');
  assert.equal(actionPanel.children.length,2,'status must not be duplicated below the chat message');
  const check=actionPanel.children.find(n=>n.textContent==='Status check (no resend)');
  window.fetchWithAuth=async()=>({ok:true,json:async()=>({response:'Voucher 4 verified',sync_status:'verified'})});
  await check.click();
  assert.equal(chatMessage.textContent,'Voucher 4 verified','pending text must be replaced in the original chat message');
  assert.equal(actionPanel.children.length,0,'verified action must remove cancel and status controls');
  await check.click();
  assert.equal(chatMessage.textContent,'Voucher 4 verified');
  assert.equal(controls.children.length,1,'repeated checks must not append messages or status panels');
  const reportTools=new Node();
  window.renderBusinessTally(reportTools,{mcp_report:{title:'Purchase register — monthly summary',company:'Philixa Test',read_at:'2026-10-11T10:00:00Z',total_rows:1,columns:['Month','Debit amount'],rows:[['October','₹5,950.00']],arguments:{from:'01-10-2026',to:'02-10-2026'},note:'Monthly summary'}},callbacks);
  const reportPanel=reportTools.children[0];
  assert.equal(reportPanel.children[1].textContent,'Purchase register — monthly summary');
  assert.equal(reportPanel.children[2].textContent,'Date range: 01-10-2026 to 02-10-2026');
  const truncTools=new Node();
  const truncRows=Array.from({length:20},(_,i)=>['Vendor '+(i+1),'B-'+(i+1),'₹1,000.00']);
  window.renderBusinessTally(truncTools,{analytics_report:{title:'Bills & Receivables/Payables',company:'Philixa Test',synced_at:'2026-12-28T09:00:00Z',alter_id:38,total_rows:25,truncated:true,period:'As of 2026-12-28 (IST)',columns:['Party','Bill Ref','Total Amount'],rows:truncRows,note:'Showing 20 of 25 matching rows.'}},callbacks);
  const truncText=n=>[n.textContent||'',...(n.children||[]).map(truncText)].join(' ');
  const truncFlat=truncText(truncTools);
  assert.match(truncFlat,/Showing 20 of 25 rows — truncated/);
  assert.doesNotMatch(truncFlat,/Showing 20 of 20 rows/);
  assert.match(truncFlat,/Date range: As of 2026-12-28 \(IST\)/);
  // CL-2 B-09: polling resilience on 503/network vs 401 stop + recovery on business-auth-ready
  {
    const pNodes=new Map(),pIntervals=[],winEvents={};
    const pNode=id=>{if(!pNodes.has(id))pNodes.set(id,new Node());return pNodes.get(id);};
    const pDoc={hidden:false,body:new Node(),getElementById:pNode,addEventListener(){},createElement:()=>new Node()};
    let pollResp=async()=>({ok:true,status:200,json:async()=>({paired:true,online:true,connection_state:'live_available',can_configure:true,companies:[]})});
    const pWin={addEventListener:(k,fn)=>winEvents[k]=fn,fetchWithAuth:(...a)=>pollResp(...a)};
    vm.runInNewContext(fs.readFileSync('app/web/business-tally.js','utf8'),{window:pWin,document:pDoc,MutationObserver:class{observe(){}},setInterval:fn=>pIntervals.push(fn),setTimeout(){},URL,Date,FormData:class{}});
    await flush();
    assert.match(pNode('businessConnectionTop').lastChild.textContent,/Live available/);
    // First transient 503 keeps Live available (anti-flap) and does NOT stop polling
    pollResp=async()=>({ok:false,status:503,json:async()=>({detail:'Service unavailable'})});
    await pIntervals[0]();await flush();
    assert.match(pNode('businessConnectionTop').lastChild.textContent,/Live available/);
    // Second consecutive 503 degrades badge, still does NOT stop polling
    await pIntervals[0]();await flush();
    assert.match(pNode('businessConnectionTop').lastChild.textContent,/Connection status unavailable/);
    // Recovery on next tick
    pollResp=async()=>({ok:true,status:200,json:async()=>({paired:true,online:true,connection_state:'live_available',can_configure:true,companies:[]})});
    await pIntervals[0]();await flush();
    assert.match(pNode('businessConnectionTop').lastChild.textContent,/Live available/);
    // Authoritative 401 stops background polling until business-auth-ready fires
    let callsAfter401=0;
    pollResp=async()=>({ok:false,status:401,json:async()=>({detail:'Unauthorized'})});
    await pIntervals[0]();await flush();
    assert.match(pNode('businessConnectionTop').lastChild.textContent,/Sign in required/);
    pollResp=async()=>{callsAfter401++;return {ok:true,status:200,json:async()=>({paired:true,online:true,connection_state:'live_available',can_configure:true,companies:[]})};};
    await pIntervals[0]();await flush();
    assert.equal(callsAfter401,0,'401 must pause background polling');
    winEvents['business-auth-ready']();await flush();
    assert.equal(callsAfter401,1,'business-auth-ready resumes polling');
  }
  // CL-2 B-09: real fetchWithAuth slice from app/web/app.js
  {
    const appSrc=fs.readFileSync('app/web/app.js','utf8');
    const start=appSrc.indexOf('// --- Single-Flight Refresh Queue ---');
    const end=appSrc.indexOf('// Expose globally for other modules');
    assert(start>0&&end>start,'app.js fetchWithAuth slice markers must exist');
    const slice=appSrc.slice(start,end);
    const runAuthHarness=({initialStorage={},hasLocks=true,fetchImpl})=>{
      const store=new Map(Object.entries(initialStorage));
      let expired=0,lockCalls=0;
      const ctx={
        authState:{csrfToken:'csrf-1',status:'authenticated'},
        document:{cookie:'csrf_token=csrf-1'},
        localStorage:{getItem:k=>store.get(k)??null,setItem:(k,v)=>store.set(k,String(v)),removeItem:k=>store.delete(k)},
        navigator:hasLocks?{locks:{request:async(_name,fn)=>{lockCalls++;return fn();}}}:{},
        Headers,Date,console,
        handleSessionExpired:()=>{expired++;},
        fetch:fetchImpl,
      };
      vm.runInNewContext(slice,ctx);
      return {ctx,store,getExpired:()=>expired,getLockCalls:()=>lockCalls};
    };
    // 1. Transient network error on /auth/refresh does NOT log user out
    const net=runAuthHarness({fetchImpl:async url=>{if(url.includes('/auth/refresh'))throw new TypeError('Failed to fetch');return {status:401,ok:false,clone:()=>({json:async()=>({})})};}});
    await assert.rejects(()=>net.ctx.fetchWithAuth('/api/v1/integrations/tally/helper/status'),/Failed to fetch/);
    assert.equal(net.getExpired(),0,'network blip must not expire session');
    // 2. Transient 503 on /auth/refresh does NOT log user out
    const srv=runAuthHarness({fetchImpl:async url=>({status:url.includes('/auth/refresh')?503:401,ok:false,clone:()=>({json:async()=>({})})})});
    await assert.rejects(()=>srv.ctx.fetchWithAuth('/api/v1/integrations/tally/helper/status'),/Temporary auth service error \(503\)/);
    assert.equal(srv.getExpired(),0,'503 refresh must not expire session');
    // 3. Authoritative 401 on /auth/refresh calls handleSessionExpired exactly once
    const exp=runAuthHarness({fetchImpl:async url=>({status:401,ok:false,clone:()=>({json:async()=>({})})})});
    await assert.rejects(()=>exp.ctx.fetchWithAuth('/api/v1/integrations/tally/helper/status'),err=>err.status===401&&/Session expired/.test(err.message));
    assert.equal(exp.getExpired(),1,'401 refresh must expire session once');
    // 4. Cross-tab recent refresh (<5s) skips duplicate /auth/refresh POST under navigator.locks
    let refreshPosts=0,statusHits=0;
    const dedup=runAuthHarness({
      initialStorage:{'philixa:auth:refreshed_at':String(Date.now())},
      fetchImpl:async url=>{
        if(url.includes('/auth/refresh')){refreshPosts++;return {status:200,ok:true,json:async()=>({})};}
        statusHits++;return {status:statusHits===1?401:200,ok:statusHits>1,clone:()=>({json:async()=>({})})};
      },
    });
    const replayRes=await dedup.ctx.fetchWithAuth('/api/v1/integrations/tally/helper/status');
    assert.equal(replayRes.status,200);
    assert.equal(dedup.getLockCalls(),1);
    assert.equal(refreshPosts,0,'recent cross-tab refresh must skip duplicate POST');
    assert.equal(statusHits,2);
  }
  const proposalTools=new Node(),proposalButtons=[];
  const proposalData={draft_id:'draft-test',evidence_version:'evidence-test',purchase_assistant:{draft_id:'draft-test',revision:4,choices:[]},
    proposal:{company:'Test company',content:{party_name:'Supplier',lines:[{item_name:'Cement',quantity:'50',unit:'bags',rate:null}]},totals:{},provenance:{},can_prepare_preview:false},
    suggestions:[{field:'0:rate',value:'350',entry_date:'2026-10-02'}],issues:[],purchase_context:{status:'error',reason:'Connector update required'}};
  let proposalSubmission;
  window.renderBusinessTally(proposalTools,proposalData,{...callbacks,submit(...args){proposalSubmission=args;},toolButton(panel,label,fn){proposalButtons.push({label,fn});}});
  const proposalText=n=>[n.textContent||'',...(n.children||[]).map(proposalText)].join(' ');
  assert.match(proposalText(proposalTools),/Suggested ₹350/);
  assert.match(proposalText(proposalTools),/Connector update required/);
  assert(!proposalButtons.some(b=>b.label==='Validate & show final preview'),'incomplete proposals cannot offer confirmation');
  proposalButtons.find(b=>b.label==='Suggested rates sahi hain').fn();
  assert.equal(proposalSubmission[2].purchase_reply.evidence_version,'evidence-test');
  assert.equal(proposalSubmission[2].purchase_reply.accept_suggestions,true);
  const singleTools=new Node(),singleButtons=[];
  const singleData={...proposalData,task_id:'a'.repeat(32),status:'needs_input',
    purchase_assistant:{draft_id:'draft-test',revision:4,field:'party_name',choices:['Supplier']},
    purchase_context:{status:'ready',native_history_status:'ready'},suggestions:[]};
  window.renderBusinessTally(singleTools,singleData,{...callbacks,toolButton(panel,label,fn){singleButtons.push({panel,label,fn});}});
  assert.equal(singleTools.children.length,1,'one task panel contains summary and all controls');
  assert.equal(singleTools.children[0].className,'purchase-task-panel');
  assert(singleTools.children[0].children.some(n=>n.className==='purchase-inline-reply'),'grouped answer stays within the task card');
  assert(!singleButtons.some(b=>/Status dekhein|Check context status|Refresh Tally context/.test(b.label)),'no manual status steps in the task card');
  const grouped=new Node();let combined;
  window.renderBusinessTally(grouped,{task_id:'grouped-task',status:'needs_input',draft_id:'draft',
    proposal:{company:'Practice',totals:{total:'1750'},content:{party_name:'Sharma Traders',lines:[{item_name:'Cement',quantity:'5',unit:'bags',rate:'350'}]}},
    purchase_assistant:{field:'message'},situation_choices:['Bill mil gaya','Bill baad mein']},
    {...buttonCallbacks,submit(message){combined=message;}});
  const walk=n=>n&&typeof n==='object'?[n,...(n.children||[]).flatMap(walk)]:[];
  const form=walk(grouped).find(n=>n.className==='purchase-inline-reply');
  const selections=form.children.filter(n=>n.children?.some(c=>c.children?.some(o=>o.textContent==='Chunein…'))).map(n=>n.children[0]);
  assert.equal(selections.length,3,'bill, delivery and tax basis appear together');
  assert(selections.every(n=>n.value===''),'no transaction facts preselected');
  selections[0].value='Bill baad mein';selections[1].value='Maal aa gaya';selections[2].value='GST alag lagega';
  const date=walk(form).find(n=>n.type==='date');assert(!date.value,'received date must never default to today');date.value='2026-10-02';
  form.listeners.submit({preventDefault(){}});
  assert.match(combined,/Bill baad mein\. Maal aa gaya\. Received date: 2026-10-02\. GST alag lagega/,'one submit carries all selected facts');
  assert(!walk(form).some(n=>n.type==='number'),'known rate is not asked again');
  const masterTools=new Node();let masterClick,masterResult,masterState,masterRequests=0;
  window.fetchWithAuth=async(url,options)=>{
    assert.equal(url,'/api/v1/business/purchase-drafts/draft/masters-preview');
    assert.equal(JSON.parse(options.body).revision,4);masterRequests++;
    return {ok:true,json:async()=>({draft_id:'draft',response:'Master preview ready; no write',preview:{token:'master-action',can_confirm:true,lines:[],blockers:[]}})};
  };
  window.renderBusinessTally(masterTools,{task_id:'purchase-task',draft_id:'draft',proposal:{revision:4,content:{lines:[]},totals:{}},
    purchase_assistant:{field:'party_name',revision:4,choices:[]},issues:[{kind:'identity',field:'party_name'}]},
    {...callbacks,submit(){throw new Error('Master preview must not require a language-model command');},
      toolButton(parent,label,fn){if(label==='Supplier ka preview')masterClick=fn;},
      renderResult(parent,result){masterResult=result;},updateState(result){masterState=result;}});
  const first=masterClick();await masterClick();await first;
  assert.equal(masterRequests,1,'parallel clicks share one preparation');
  assert.equal(masterResult.preview.token,'master-action');assert.equal(masterState.task_id,null,'master approval cannot inherit the purchase task identity');
  assert.equal(masterState.proposal,null);
  const unitTools=new Node();let itemPreviewClick,unitRequests=[],unitResult;
  window.fetchWithAuth=async(url,options)=>{
    assert.equal(url,'/api/v1/business/purchase-drafts/draft/masters-preview');
    unitRequests.push(JSON.parse(options.body));
    return {ok:true,json:async()=>({draft_id:'draft',response:'Master preview ready; no write',preview:{token:'item-action',can_confirm:true,lines:[],blockers:[]}})};
  };
  window.renderBusinessTally(unitTools,{task_id:'unit-task',draft_id:'draft',
    proposal:{revision:4,content:{party_name:'Sharma Traders',lines:[{item_name:'laptop',quantity:5,rate:35000,unit:''}]},totals:{}},
    purchase_assistant:{field:'0:item_name',revision:4,choices:[],available_units:['Nos','Kg']},
    issues:[{kind:'identity',field:'0:item_name'}]},
    {...callbacks,
      toolButton(parent,label,fn){if(label==='1 naye items ka preview')itemPreviewClick=fn;},
      renderResult(parent,result){unitResult=result;}});
  await itemPreviewClick();await flush();
  assert.equal(unitRequests.length,0,'missing-unit preview must open unit picker before calling API');
  const picker=walk(unitTools).find(n=>n.className==='master-unit-picker');
  assert(picker,'unit picker renders inline for blank-unit item');
  const nosBtn=walk(picker).find(n=>n.textContent==='Nos');
  assert(nosBtn,'synced Tally unit button appears in picker');
  await nosBtn.click();await flush();
  assert.equal(unitRequests.length,1);
  assert.deepEqual(unitRequests[0].item_units,{'0':'Nos'});
  assert.equal(unitResult.preview.token,'item-action');
  // CL-3 B-11: store_migration_optional keeps Live available + legacy note; MCP cached pill; warehouse_rls stock pill/summary
  {
    window.fetchWithAuth=beforeSetup;
    status={...status,online:true,connection_state:'live_available',store_migration_optional:true,
      distribution:{channel:'store',url:'https://apps.microsoft.com/detail/9ABCDEFGHIJK'},
      diagnostics:{package_kind:'legacy',startup_configured:true,tally_state:'available'}};
    node('businessConnections').open=true;
    await intervals[0]();await flush();
    assert.match(node('businessConnectionTop').lastChild.textContent,/Live available/);
    assert.doesNotMatch(node('businessConnectionTop').lastChild.textContent,/Update required/);
    assert.match(node('businessConnectionTop').title,/Legacy installer — Microsoft Store update optional/);
    assert.match(node('tallyReadStatus').textContent,/Legacy installer — Store update optional/);
    const cachedTools=new Node();
    window.renderBusinessTally(cachedTools,{cache_hit:true,mcp_report:{title:'Funds flow',company:'Philixa Test',read_at:'2026-12-28T09:00:00Z',total_rows:1,columns:['Month','Net flow'],rows:[['November','₹1.00 Dr']]}},callbacks);
    assert.match(walk(cachedTools).map(n=>n.textContent||'').join(' '),/Live read \(cached\)/);
    const whTools=new Node(),whMsg=new Node();
    window.renderBusinessTally(whTools,{stock_results:[{company:'Philixa Test',status:'all',data_source:'warehouse_rls',synced_at:'2026-12-28T09:00:00Z',items:[{item:'Cement',quantity:'25',unit:'bags',raw_quantity:'25 bags'}]}]},{...callbacks,renderMessageText:t=>{whMsg.textContent=t;}});
    const whFlat=walk(whTools).map(n=>n.textContent||'').join(' ');
    assert.match(whFlat,/Warehouse/);
    assert.match(whFlat,/Warehouse synced/);
    assert.doesNotMatch(whFlat,/Live read/);
    assert.match(whMsg.textContent,/synced Tally warehouse/);
    assert.doesNotMatch(whMsg.textContent,/live Tally/);
    // PERF-CL-3: stale warehouse stock pill/timestamp/summary and stale analytics_report header
    const staleTools=new Node(),staleMsg=new Node();
    window.renderBusinessTally(staleTools,{stock_results:[{company:'Philixa Test',status:'all',data_source:'warehouse_rls',stale:true,synced_at:'2026-12-28T09:00:00Z',items:[{item:'Cement',quantity:'25',unit:'bags',raw_quantity:'25 bags'}]}]},{...callbacks,renderMessageText:t=>{staleMsg.textContent=t;}});
    const staleFlat=walk(staleTools).map(n=>n.textContent||'').join(' ');
    assert.match(staleFlat,/Warehouse \(stale\)/);
    assert.match(staleFlat,/Warehouse synced \(stale\)/);
    assert.doesNotMatch(staleFlat,/Live read|Live Tally/);
    assert.match(staleMsg.textContent,/last synced Tally warehouse/i);
    assert.match(staleMsg.textContent,/stale/i);
    assert.doesNotMatch(staleMsg.textContent,/live Tally/);
    const staleRepTools=new Node();
    window.renderBusinessTally(staleRepTools,{data_source:'warehouse_rls',stale:true,analytics_report:{title:'Stock summary',company:'Philixa Test',stale:true,synced_at:'2026-12-28T09:00:00Z',alter_id:263,total_rows:1,columns:['Stock Item','Closing Qty','Closing Value'],rows:[['Cement','25 bags','₹8,750']],note:'Stale warehouse stock (last synced 2026-12-28T09:00:00Z); background refresh queued.'}},callbacks);
    const staleRepFlat=walk(staleRepTools).map(n=>n.textContent||'').join(' ');
    assert.match(staleRepFlat,/Warehouse \(stale · .*AlterID #263\)/);
    assert.match(staleRepFlat,/Stale warehouse stock/);
    assert.doesNotMatch(staleRepFlat,/Live read/);
  }
  // CL-3 B-12: hide Ref GUID in UI table (retained in CSV), apply .is-num to currency cells, render summary_rows in tfoot
  {
    const lvTools=new Node();
    const origCreate=URL.createObjectURL,origRevoke=URL.revokeObjectURL;
    let capturedBlobText='';
    const OrigBlob=global.Blob;
    class FakeBlob{constructor(parts){this.parts=parts;capturedBlobText=parts.join('');}}
    URL.createObjectURL=()=>'blob:test';URL.revokeObjectURL=()=>{};
    const gsiCtx={window:{fetchWithAuth:beforeSetup},document,MutationObserver:class{observe(){}},setInterval(){},setTimeout(){},URL,Date,FormData:class{},Blob:FakeBlob};
    vm.runInNewContext(fs.readFileSync('app/web/business-tally.js','utf8'),gsiCtx);
    let csvBtn=null;
    gsiCtx.window.renderBusinessTally(lvTools,{mcp_report:{title:'Ledger transactions',company:'Philixa Test',read_at:'2026-12-28T09:00:00Z',total_rows:1,columns:['Date','Particulars','Amount (Dr/Cr)','Ref GUID'],rows:[['02-11-2026','Purchases','₹3,84,798.00 Cr','guid-secret-1']],summary_rows:[['','Closing Balance','₹3,84,798.00 Cr','']]}},{...callbacks,toolButton:(parent,label,fn)=>{const b=new Node();b.textContent=label;b.click=fn;parent.append(b);if(label==='Download CSV')csvBtn=fn;}});
    const allNodes=walk(lvTools);
    const headers=allNodes.filter(n=>n.scope==='col').map(n=>n.textContent);
    assert.deepEqual(headers,['Date','Particulars','Amount (Dr/Cr)'],'Ref GUID hidden on screen');
    const amtCell=allNodes.find(n=>n.textContent==='₹3,84,798.00 Cr');
    assert.equal(amtCell.className,'is-num','currency cell gets is-num nowrap class');
    assert.ok(allNodes.some(n=>n.textContent==='Closing Balance'),'summary_rows rendered in tfoot');
    csvBtn();
    assert.match(capturedBlobText,/Ref GUID/,'Ref GUID retained in CSV export');
    assert.match(capturedBlobText,/guid-secret-1/);
    assert.match(capturedBlobText,/Closing Balance/);
    URL.createObjectURL=origCreate;URL.revokeObjectURL=origRevoke;
    if(OrigBlob)global.Blob=OrigBlob;
  }
  // CL-3 B-14: real guarded initGoogleSignIn slice from app/web/app.js
  {
    const appSrc=fs.readFileSync('app/web/app.js','utf8');
    const start=appSrc.indexOf('// --- Guarded Google GSI Init ---');
    const end=appSrc.indexOf('// --- End Guarded Google GSI Init ---');
    assert(start>0&&end>start,'app.js initGoogleSignIn slice markers must exist');
    const slice=appSrc.slice(start,end);
    const makeGsiCtx=({hidden=false,googleObj=undefined})=>{
      const container={dataset:{clientId:'cid-123'}};
      const ctx={
        els:{authModal:{classList:{contains:()=>hidden}}},
        document:{getElementById:id=>id==='googleSignInContainer'?container:null,querySelector:()=>null},
        window:{google:googleObj},
        handleGoogleCredentialResponse(){},
      };
      vm.runInNewContext(slice,ctx);
      return {ctx,container};
    };
    // Missing window.google -> no throw, returns false
    const missing=makeGsiCtx({googleObj:undefined});
    assert.equal(missing.ctx.initGoogleSignIn(),false);
    // Auth modal hidden -> skips GSI even when loaded
    let initCalls=0,renderCalls=0;
    const loadedG={accounts:{id:{initialize(){initCalls++;},renderButton(){renderCalls++;}}}};
    const hiddenCtx=makeGsiCtx({hidden:true,googleObj:loadedG});
    assert.equal(hiddenCtx.ctx.initGoogleSignIn(),false);
    assert.equal(initCalls,0);
    // Google GSI throwing TypeError ("reading 'P'") -> swallowed safely
    const throwing=makeGsiCtx({googleObj:{accounts:{id:{initialize(){throw new TypeError("Cannot read properties of undefined (reading 'P')");},renderButton(){}}}}});
    assert.equal(throwing.ctx.initGoogleSignIn(),false);
    // Valid GSI renders exactly once
    const ok=makeGsiCtx({googleObj:loadedG});
    assert.equal(ok.ctx.initGoogleSignIn(),true);
    assert.equal(ok.ctx.initGoogleSignIn(),true);
    assert.equal(initCalls,1);
    assert.equal(renderCalls,1);
    assert.equal(ok.container.dataset.gsiRendered,'1');
  }
  console.log('PASS: setup, scoped master preview without AI/approval, reports, grouped facts and evidence-bound acceptance');
})().catch(error=>{console.error(error);process.exitCode=1;});


