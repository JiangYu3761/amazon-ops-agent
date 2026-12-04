const fs=require('node:fs'),vm=require('node:vm'),assert=require('node:assert/strict');
const source=fs.readFileSync('frontend/competitors.js','utf8');
const productId='product-1',runId='run-1';
const artifact=(page,kind)=>`/api/competitors/products/${productId}/runs/${runId}/pages/${page}/${kind}`;
const escape=value=>String(value??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const range=(first,last)=>Array.from({length:last-first+1},(_,i)=>first+i);
const pageRecord=(page,extra={})=>({
  page,status:'passed',captured_at:'2026-12-05T08:00:00Z',actual_page:page,
  actual_keyword:'indoor camera',location_label:'New York 10001',item_count:20,organic_count:16,sponsored_count:4,
  actual_url:`https://www.amazon.com/s?k=indoor+camera&page=${page}`,
  checks:[{code:'location',label:'配送地',status:'passed',detail:'纽约 10001'},
    {code:'page',label:'页码',status:'passed',detail:`第 ${page} 页`}],
  screenshot:{sha256:'a'.repeat(64),size_bytes:1234,mime_type:'image/png',captured_at:'2026-12-05T08:00:00Z'},
  html:{sha256:'b'.repeat(64),size_bytes:900,mime_type:'text/html'},
  screenshot_url:artifact(page,'screenshot'),html_url:artifact(page,'html'),...extra
});
function sampleRun(extra={}) {
  return {id:runId,target_id:'target-1',kind:'keyword',value:'indoor camera',marketplace:'US',postal_code:'10001',
    max_pages:3,status:'success',observed_at:'2026-12-05T08:02:00Z',
    data:{results:[],pages:3,requested_pages:3,end_reason:'depth_limit'},
    evidence:{collection_source:'local_browser',pages:[1,2,3].map(n=>pageRecord(n)),
      verification:{status:'passed',requested_pages:3,captured_pages:[1,2,3],passed_pages:[1,2,3],
        failed_pages:[],missing_pages:[],end_reason:'depth_limit'}},...extra};
}
function harness(run,{mode='server'}={}) {
  const handlers={},requests=[],messages=[];
  const holder={innerHTML:'',isConnected:true,querySelectorAll:()=>[]};
  const state={title:'',body:'',formSubmit:null};
  const saveButton={disabled:false},formError={textContent:''},searchInput={value:''};
  const form={isConnected:true,elements:{marketplace:{value:'US'},max_pages:{value:'17'},label:{value:'watch'},
    keywords:{value:'bluetooth speaker\nindoor camera\ndoorbell camera'},asins:{value:''}},
    addEventListener(event,listener){if(event==='submit') state.formSubmit=listener;},
    querySelector(selector){return selector==='[type=submit]'?saveButton:formError;}};
  const ws={products:[{id:productId,marketplace:'UK'}],competitorTargets:[],people:[]};
  const dashboard={targets:[{id:'target-1',kind:'keyword',value:'indoor camera',marketplace:'US',postal_code:'10001',max_pages:run.max_pages,active:true}],
    changes:[],runs:[{...run,verification:run.evidence?.verification,evidence:undefined,pages:run.data?.pages}],
    total_changes:0,total_runs:1,permissions:{},worker:{online:false}};
  let ids=0;
  const context=vm.createContext({window:{},document:{addEventListener:(event,listener)=>{handlers[event]=listener;}},
    URL,URLSearchParams,console,mode,productId,query:'',view:'ranking',ws,e:escape,
    product:()=>ws.products[0],current:()=>ws.products[0],icon:()=>'',render:()=>{},persist:()=>{},
    uuid:()=>`draft-${++ids}`,toast:message=>messages.push(message),closeModal:()=>{},
    empty:(title,description='',buttons='')=>`<h3>${escape(title)}</h3><p>${escape(description)}</p>${buttons}`,
    modal:(title,body)=>{state.title=title;state.body=body;},
    $:selector=>({'#cmEvidence':holder,'#modal':{open:true},'#cmForm':form,'#searchInput':searchInput})[selector],
    api:async(url,options={})=>{
      requests.push({url,...options});
      if(options.method==='POST') return {added:3,existing:0};
      if(url==='/api/competitors/markets') return {markets:[{marketplace:'US',city:'纽约',postal_code:'10001'},{marketplace:'UK',city:'伦敦',postal_code:'EC2V 7HH'}]};
      if(url.includes('/dashboard?')) return dashboard;
      if(url.endsWith('/runs/'+runId)) return run;
      throw new Error('Unexpected request '+url);
    }});
  vm.runInContext(source,context);
  const click=async(action,id)=>{
    const node={dataset:{cm:action,id},disabled:false};
    await handlers.click({target:{closest:()=>node}});
    assert.deepEqual(messages,[],'UI action must not silently fail');
  };
  return {state,holder,requests,ws,context,click,async evidence(){await click('run',runId);return holder.innerHTML;},
    async list(){context.window.competitorsUI.selectTab('runs');context.window.competitorsUI.page();await new Promise(resolve=>setImmediate(resolve));return context.window.competitorsUI.page();}};
}

(async()=>{
  const legacy=sampleRun({data:{results:[],pages:1,requested_pages:3},evidence:{pages:[{page:1,url:'https://www.amazon.com/s?k=indoor+camera'}]}});
  const legacyUi=harness(legacy),legacyHtml=await legacyUi.evidence();
  assert.match(legacyHtml,/尚无逐页验证/);
  assert.match(legacyHtml,/不能计入已验证覆盖/);
  assert.match(legacyHtml,/data-check-status="unknown"/);
  assert.doesNotMatch(legacyHtml,/data-check-status="passed"/);
  assert.doesNotMatch(legacyHtml,/href="[^"]*\/screenshot"/);
  assert.match(await legacyUi.list(),/尚无逐页验证/);

  const partial=sampleRun({max_pages:17,status:'failed',data:null,error:'第 2 页配送地不一致',evidence:{
    collection_source:'local_browser',results:[],completed_pages:1,requested_pages:17,failed_page:2,
    pages:[pageRecord(1),pageRecord(2,{status:'failed',error:{code:'location_mismatch',message:'配送地未确认 <script>alert(1)</script>',stage:'确认配送地'},
      checks:[{code:'location',label:'配送地',status:'failed',detail:'未取得 10001'}]})],
    verification:{status:'failed',requested_pages:17,captured_pages:[1,2],passed_pages:[1],failed_pages:[2],missing_pages:range(3,17),end_reason:'failed'}}});
  const partialUi=harness(partial),partialHtml=await partialUi.evidence();
  assert.match(partialHtml,/<strong>2<\/strong><span>已保存截图<\/span>/);
  assert.match(partialHtml,/<strong>1<\/strong><span>自动检查通过<\/span>/);
  assert.match(partialHtml,/data-cm-evidence-page="2" data-check-status="failed"/);
  assert.match(partialHtml,/data-cm-evidence-page="17" data-check-status="missing"/);
  assert.match(partialHtml,/本轮检查未完成/);
  assert.match(partialHtml,/配送地未确认 &lt;script&gt;/);
  assert.doesNotMatch(partialHtml,/<script>/);
  assert.match(partialHtml,/导出商品和页面检查 CSV/);
  assert.doesNotMatch(partialHtml,/\[object Object\]/);
  assert.match(partialHtml,/href="\/api\/competitors\/products\/product-1\/runs\/run-1\/export.csv"/);
  const partialList=await partialUi.list();
  assert.match(partialList,/已存截图 2 页 · 检查通过 1 页/);
  assert.match(partialList,/检查失败：第 2 页/);
  assert.match(partialList,/尚未采到：第 3、4、5/);

  const ended=sampleRun({max_pages:17});
  ended.data.requested_pages=17;ended.data.end_reason='end_of_results';
  ended.evidence.verification.requested_pages=17;ended.evidence.verification.end_reason='end_of_results';
  const endedHtml=await harness(ended).evidence();
  assert.match(endedHtml,/已确认第 3 页为结果末页/);
  assert.match(endedHtml,/不适用，不算漏采/);
  assert.doesNotMatch(endedHtml,/data-cm-evidence-page="4"/);
  assert.match(endedHtml,/<span class="pill info">自动检查通过<\/span>/);
  assert.match(endedHtml,/<strong>0<\/strong><span>需要处理<\/span>/);

  const completeHtml=await harness(sampleRun()).evidence();
  assert.equal([...completeHtml.matchAll(/data-check-status="passed"/g)].length,3);
  assert.match(completeHtml,/查看当次截图/);
  assert.match(completeHtml,/下载页面摘录/);
  assert.match(completeHtml,/打开当前网页 · 第 1 页/);
  assert.match(completeHtml,/重新打开亚马逊网页会看到当前结果/);

  const incomplete=sampleRun();
  incomplete.evidence.pages=incomplete.evidence.pages.slice(0,2);
  incomplete.evidence.verification.captured_pages=[1,2];incomplete.evidence.verification.passed_pages=[1,2];
  const incompleteHtml=await harness(incomplete).evidence();
  assert.match(incompleteHtml,/本轮检查未完成/);
  assert.match(incompleteHtml,/data-cm-evidence-page="3" data-check-status="missing"/);
  assert.match(incompleteHtml,/<strong>1<\/strong><span>需要处理<\/span>/);

  const noPages=sampleRun({status:'failed',data:null,evidence:{},error:'浏览器未就绪'});
  const noPagesHtml=await harness(noPages).evidence();
  assert.match(noPagesHtml,/这轮没有保存页面记录/);
  assert.match(noPagesHtml,/导出商品和页面检查 CSV/);
  assert.doesNotMatch(noPagesHtml,/data-check-status="passed"/);

  for(const invalid of ['https://example.org/screenshot','javascript:alert(1)',
    '/api/competitors/products/other-product/runs/run-1/pages/1/screenshot',
    '/api/competitors/products/product-1/runs/older-run/pages/1/screenshot']) {
    const malicious=sampleRun();malicious.evidence.pages[0].screenshot_url=invalid;
    malicious.evidence.pages[0].html_url='//example.org/page.html';
    const markup=await harness(malicious).evidence();
    assert.ok(!markup.includes(`href="${invalid}"`),'Unrelated or unsafe screenshot links must not be clickable');
    assert.doesNotMatch(markup,/href="\/\/example.org/);
    assert.match(markup,/data-cm-evidence-page="1" data-check-status="unknown"/);
  }

  const preset=harness(sampleRun());
  await preset.click('preset');
  assert.equal(preset.state.title,'美国站搜索监控预设');
  assert.match(preset.state.body,/<option value="US" selected>/);
  assert.match(preset.state.body,/<option value="watch" selected>/);
  assert.match(preset.state.body,/bluetooth speaker\nindoor camera\ndoorbell camera<\/textarea>/);
  assert.match(preset.state.body,/共 51 个目标页面/);
  assert.equal(preset.requests.filter(r=>r.method==='POST').length,0,'Opening the preset must not start monitoring');
  await preset.state.formSubmit({preventDefault(){}});
  const posted=preset.requests.find(r=>r.method==='POST');
  assert.equal(posted.url,'/api/competitors/products/product-1/targets');
  assert.deepEqual(JSON.parse(posted.body),{marketplace:'US',max_pages:17,label:'watch',
    keywords:['bluetooth speaker','indoor camera','doorbell camera'],asins:[]});

  const preview=harness(sampleRun(),{mode:'demo'});
  await preview.click('preset');
  assert.match(preview.state.body,/静态预览不会执行采集/);
  await preview.state.formSubmit({preventDefault(){}});
  assert.equal(preview.requests.length,0,'Static preview must not call live monitoring endpoints');
  assert.equal(preview.ws.competitorTargets.length,3);
  const previewList=await preview.list();
  assert.match(previewList,/此范围尚无采集记录/);
  assert.doesNotMatch(previewList,/data-cm-evidence-page=/);

  console.log('Competitor page evidence: legacy/partial/complete coverage, early end, safe artifact links, deliberate preset save and static preview isolation passed');
})().catch(error=>{console.error(error);process.exitCode=1;});
