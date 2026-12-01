/* Persisted server checks, scoped navigation and human follow-up. */
window.salesMonitorUI = (() => {
  const labels = {inventory:'备货与库存', listing:'Listing 与流量', shop:'店铺与购物车', ads:'广告运营',
    finance:'价格与财务', calendar:'活动排期', ranking:'关键词排名', imports:'数据导入', review:'人工排查'};
  const states = {alert:'销量异常', data_gap:'日报待核对', learning:'积累基线中', normal:'正常',
    open:'待排查', investigating:'排查中', observing:'待验证', closed:'已复盘', revised:'证据已修订'};
  const metrics = {units:'销量', revenue:'订购销售额', three_day_units:'连续三日销量'};
  const s = {days:7, end:'', sku:'', tab:'alerts', module:'', key:null, previousProduct:null, data:null, error:null,
    serial:0, timer:null, drill:null};
  const fmt = v => v == null ? '—' : Number(v).toLocaleString('zh-CN',{maximumFractionDigits:2});
  const btn = (text, action, attrs='') => '<button type="button" class="btn" data-sm="'+action+'" '+attrs+'>'+e(text)+'</button>';
  const cell = value => '<td>'+value+'</td>';
  const table = (headers,rows,empty) => rows.length ? '<div class="table-wrap"><table class="task-table sm-table"><thead><tr>'+
    headers.map(h=>'<th scope="col">'+e(h)+'</th>').join('')+'</tr></thead><tbody>'+
    rows.map(r=>'<tr>'+r.map(cell).join('')+'</tr>').join('')+'</tbody></table></div>' : '<p class="sm-empty">'+e(empty)+'</p>';
  const key = () => JSON.stringify([productId,s.end,s.days,s.sku,window.processUI?.identityKey()]);
  const reviewState = item => item.review?.revised ? 'revised' : item.review?.status || 'open';
  const product = id => s.data?.products.find(p=>p.id===id) || {};
  const time = ts => ts ? new Date(ts).toLocaleString('zh-CN',{hour12:false}) : '等待首次运行';
  const scopeName = p => [p.model,p.site,p.account,p.sample?'示例产品':''].filter(Boolean).join(' · ');
  const pill = (code) => '<span class="sm-tag sm-'+code+'">'+e(states[code] || code)+'</span>';
  function titleFor(item) {
    if(item.status!=='alert')return states[item.status] || item.status;
    return item.signals.map(v=>metrics[v.metric]+(v.direction==='up'?'上升':'下降')).join('、');
  }
  function redraw(){if(view==='salesmonitor')window.render();}
  async function load(force=false) {
    if(view!=='salesmonitor'||mode!=='server')return;
    const current=key();
    if(!force && s.key===current)return;
    if(s.key!==current){s.data=null;s.error=null;}
    const serial=++s.serial;
    s.key=current;
    const params=new URLSearchParams({days:s.days});
    if(productId!=='all')params.set('product_id',productId);
    if(s.end)params.set('end_date',s.end);
    if(s.sku)params.set('sku',s.sku);
    try {
      const response=await api('/api/sales-monitor?'+params);
      if(serial===s.serial && key()===current){s.data=response;s.error=null;}
    } catch(err) {
      if(serial===s.serial && key()===current){s.data=null;s.error=err;}
    } finally {
      if(serial===s.serial){redraw();clearTimeout(s.timer);
        if(view==='salesmonitor')s.timer=setTimeout(()=>load(true),60000);}
    }
  }
  function mount(){
    if(view!=='salesmonitor'){clearTimeout(s.timer);s.timer=null;return;}
    if(s.previousProduct!==productId){s.sku='';s.previousProduct=productId;}
    if(key()!==s.key)load();
    else if(!s.timer)s.timer=setTimeout(()=>load(true),60000);
  }
  function trend() {
    const series=s.data.trend;
    const max=Math.max(1,...series.map(d=>d.units||0));
    const bar = d => {
      const day=d.dates.length===1?d.dates[0]:'窗口第 '+(d.offset+1)+' 天';
      const tip=day+' · 完整销量 '+fmt(d.units)+' 件 · '+d.incomplete+' 项缺报 · '+d.alerts+' 项异常';
      const label=s.days===7 || d.offset%7===0 || d.offset===s.days-1 ? (d.dates.length===1?day.slice(5):String(d.offset+1)):'';
      return '<div class="sm-column" tabindex="0" aria-label="'+e(tip)+'" title="'+e(tip)+'">'+
        '<div class="sm-track"><i class="'+(d.units==null?'sm-gap':d.incomplete?'sm-partial':d.alerts?'sm-hit':'')+
        '" style="height:'+(d.units==null?100:Math.max(1,(d.units||0)*100/max))+'%"></i></div><small>'+e(label)+'</small></div>';
    };
    return '<section class="panel sm-panel"><h2>每日销量走势</h2><p>按各站点业务日汇总完整 SKU 日报。橙色标记异常，斜纹标记缺报。</p>'+
      '<div class="sm-chart" aria-label="每日销量柱状图">'+series.map(bar).join('')+'</div>'+
      '<details><summary>查看逐日数值</summary>'+table(['业务日期','完整销量（件）','完整日报','缺报项','异常 SKU'],
        series.map(d=>[e(d.dates.join(' / ')),fmt(d.units),fmt(d.complete),fmt(d.incomplete),fmt(d.alerts)]),'尚无巡检')+'</details></section>';
  }
  function alerts(){
    const queue=s.data.incidents;
    const matching=queue.map((x,i)=>({x,i})).filter(({x})=>s.tab==='review'?!!x.review:x.in_period && x.status===(s.tab==='gaps'?'data_gap':'alert'))
      .filter(({x})=>!s.module || x.evidence.some(v=>v.module===s.module) || x.review?.module===s.module)
      .filter(({x})=>!query || [x.sku,product(x.product_id).model,...x.evidence.map(v=>v.label)].join(' ').toLowerCase().includes(query.toLowerCase()));
    const top=matching.map(({x,i})=>{
      const p=product(x.product_id);
      const index=s.module?Math.max(0,x.evidence.findIndex(v=>v.module===s.module)):0;
      const first=x.evidence[index];
      const delta=x.signals[0],obs=delta?fmt(delta.actual)+' / '+fmt(delta.expected):fmt(x.units);
      const review=x.review, follow=review?.verify_on?'<small>复查 '+e(review.verify_on)+' · '+e(states[review.verify_status]||'等待日报')+
        (review.verify_units!=null?' · '+fmt(review.verify_units)+' 件':'')+'</small>':'';
      const priority=first?e(first.label)+(first.module!=='review'?'<small>'+btn('去'+labels[first.module],'priority','data-index="'+i+'" data-evidence="'+index+'"')+'</small>':''):'—';
      return [e(x.day)+(x.in_period?'':'<small>往期跟进</small>'),'<b>'+e(x.sku)+'</b><small>'+e(scopeName(p))+'</small>',e(titleFor(x)),
        obs+'<small>'+e(delta?.metric==='revenue'?p.currency:delta?.metric==='three_day_units'?'三日合计件数':'件')+'</small>',
        priority,pill(reviewState(x))+follow,btn(review?'打开复盘':'查看证据','open','data-index="'+i+'"')];
    });
    const tabs=[['alerts','业务异常'],['gaps','数据待核对'],['review','复盘记录']];
    return '<section class="panel sm-panel"><div class="sm-head"><h2>异常与复盘</h2><div class="sm-tabs">'+tabs.map(([t,l])=>
      '<button type="button" data-sm="tab" data-tab="'+t+'" aria-pressed="'+(s.tab===t)+'">'+l+'</button>').join('')+'</div>'+
      '<label class="sm-module">排查板块 <select id="smModule"><option value="">全部板块</option>'+Object.entries(labels).map(([id,name])=>
        '<option value="'+id+'" '+(s.module===id?'selected':'')+'>'+e(name)+'</option>').join('')+'</select></label></div>'+
      table(['日期','SKU / 店铺','异常','实际 / 基线','优先排查','复盘状态','详情'],top,
        s.tab==='review'?'当前范围还没有复盘记录。':'当前范围没有此类记录。')+'</section>';
  }
  function recap(incidents){
    const groups=new Map();
    for(const item of incidents){
      if(!item.in_period || item.status!=='alert')continue;
      const id=JSON.stringify([item.product_id,item.sku]);
      const row=groups.get(id)||{product:item.product_id,sku:item.sku,first:item.day,days:0,open:0,loss:null,modules:new Set(),confirmed:new Set()};
      row.days++;
      if(item.day<row.first)row.first=item.day;
      if(reviewState(item)!=='closed')row.open++;
      const units=item.signals.find(signal=>signal.metric==='units' && signal.delta<0);
      if(units && (!row.loss || units.delta<row.loss.delta))row.loss={day:item.day,delta:units.delta};
      item.evidence.forEach(v=>row.modules.add(labels[v.module]));
      if(item.review?.module && !item.review.revised)row.confirmed.add(labels[item.review.module]);
      groups.set(id,row);
    }
    const rows=[...groups.values()].sort((a,b)=>b.days-a.days || (a.loss?.delta||0)-(b.loss?.delta||0))
      .map(r=>[e(r.sku)+'<small>'+e(scopeName(product(r.product)))+'</small>',e(r.first),fmt(r.days),fmt(r.open),
        r.loss?fmt(r.loss.delta)+' 件<small>'+e(r.loss.day)+'</small>':'—',e([...r.modules].join('、')),e([...r.confirmed].join('、')||'待核实')]);
    return '<section class="panel sm-panel"><h2>'+s.days+' 天异常复盘</h2>'+
      table(['SKU / 店铺','周期内首个异常日','异常天数','待跟进','最大单日件数下降','排查涉及板块','运营核实板块'],rows,'当前周期没有需要复盘的业务异常。')+'</section>';
  }
  function filters(){
    return '<form id="smFilter" class="sm-filters"><label>截至业务日<input name="end" type="date" value="'+e(s.end)+'"></label>'+
      '<label>SKU<input name="sku" maxlength="200" placeholder="全部 SKU" value="'+e(s.sku)+'"></label>'+
      '<label>复盘周期<select name="days"><option value="7">近 7 天</option><option value="28" '+(s.days===28?'selected':'')+
      '>近 28 天</option></select></label><button class="btn primary">应用</button>'+btn('最近已结束日','latest')+btn('刷新','reload')+'</form>';
  }
  function renderPage(){
    if(mode!=='server')return '<section class="panel sm-panel"><h2>每日销量巡检</h2><p>连接服务器并登录后，可读取每日巡检及其来源。</p></section>';
    if(s.key!==key() || !s.data && !s.error)return '<section class="panel sm-panel" role="status">正在读取销量看板…</section>';
    if(s.error)return '<section class="panel sm-panel" role="alert"><h2>销量看板暂未读取</h2><p>'+e(s.error.message)+'</p>'+
      (s.error.status===401?btn('登录协作账户','login'):btn('重新读取','reload'))+'</section>';
    const {latest,incidents,products}=s.data;
    const end=s.data.trend.at(-1);
    const signals=latest.filter(x=>x.status==='alert');
    const pending=incidents.filter(x=>x.in_period&&x.status==='alert'&&reviewState(x)!=='closed');
    const summaries=[['当日完整日报销量',fmt(end?.units),'件'],['当日异常 SKU', signals.length,'项'],
      ['当日缺报',end?.incomplete||0,'项'],['期间待跟进业务异常',pending.length,'项']];
    const rows=latest.filter(x=>!query || (x.sku+product(x.product_id).model).toLowerCase().includes(query.toLowerCase()))
      .sort((a,b)=>Math.abs((b.units||0)-(b.baseline?.units??b.units??0))-Math.abs((a.units||0)-(a.baseline?.units??a.units??0)))
      .map(x=>[e(scopeName(product(x.product_id)))+'<small>'+e(x.day)+'</small>',e(x.sku),fmt(x.units),
        fmt(x.baseline?.units),fmt(x.revenue)+' '+e(product(x.product_id).currency),pill(x.status)]);
    const counts={};
    for(const x of incidents.filter(i=>i.in_period && i.status==='alert'))counts[reviewState(x)]=(counts[reviewState(x)]||0)+1;
    const tally=Object.entries(counts).map(([k,v])=>e(states[k])+' '+v).join(' · ');
    const conf=productId!=='all' && products.length && window.processUI?.isAdmin()?btn('调整提醒阈值','policy'):'';
    return '<div class="sm-page">'+filters()+'<div class="sm-cards">'+summaries.map(([l,v,u])=>
      '<div class="panel"><span>'+l+'</span><strong>'+v+' <small>'+u+'</small></strong></div>').join('')+'</div>'+
      trend()+alerts()+recap(incidents)+'<section class="panel sm-panel"><h2>SKU 销量对照</h2>'+table(['店铺 / 业务日','SKU','实际件数','基线件数','订购销售额','巡检'],rows,'等待所选业务日的巡检记录。')+
      '</section><section class="panel sm-panel"><div class="sm-head"><h2>巡检与复盘进度</h2>'+conf+'</div><p>'+
      e(s.data.worker_active?'后台巡检在运行':'尚未检测到后台巡检心跳')+' · '+e(tally||'当前窗口无业务异常')+'</p>'+
      table(['产品 / 站点','数据截至','最近巡检','提醒阈值','数据状态'],products.map(p=>[e(scopeName(p)),e(p.checked_through||'—'),e(time(p.last_checked)),
        fmt(p.threshold_pct)+'% · '+fmt(p.min_units)+' 件',e(p.error||(!p.day_closed?'业务日尚未结束':!p.scheduled?'等待接入销售数据':!p.checked_through||p.checked_through<p.end?'等待巡检':'已检查'))]),'没有可监控的产品。')+'</section></div>';
  }
  function evidenceRow(v, i){
    const values=v.observed!=null?'观察 '+fmt(v.observed)+(v.unit||'')+(v.reference!=null?' / 对照 '+fmt(v.reference)+(v.unit||''):''):'';
    return '<li><div><strong>'+e(v.label)+'</strong><span>'+e(values)+'</span>'+
      (v.impact_units!=null?'<span>件数拆解 '+fmt(v.impact_units)+' 件</span>':'')+'<p>'+e(v.check)+'</p></div>'+
      (v.module!=='review'?btn('去'+labels[v.module],'drill','data-evidence="'+i+'"'):'')+'</li>';
  }
  let detail=null;
  function dialog(title, html) {
    const element=document.createElement('dialog');
    element.className='sm-dialog';element.innerHTML='<header><h2>'+e(title)+'</h2>'+btn('关闭','close')+'</header><div>'+html+'</div>';
    document.body.append(element);element.addEventListener('close',()=>element.remove(),{once:true});element.showModal();return element;
  }
  function route(item){return '/api/sales-monitor/products/'+item.product_id+'/reviews?'+new URLSearchParams({sku:item.sku,day:item.day});}
  async function openItem(index){
    const item=s.data.incidents[index], before=key(), history=await api(route(item));
    if(view!=='salesmonitor'||before!==key())return;
    detail=item;
    const old=history[0]||{}, base=item.baseline;
    const changes=item.signals.map(v=>'<li>'+e(metrics[v.metric])+' · '+fmt(v.actual)+' / 基线 '+fmt(v.expected)+
      (v.change_pct!=null?' · '+fmt(v.change_pct)+'%':' · 基线为零')+(v.reference_days?' · 对照日 '+e(v.reference_days.join('、')):'')+'</li>').join('');
    const evidence=item.evidence.map(evidenceRow).join('');
    const options=(values, selected)=>Object.entries(values).map(([k,v])=>'<option value="'+e(k)+'" '+(k===selected?'selected':'')+'>'+e(v)+'</option>').join('');
    const prior=history.map(r=>'<li><b>'+e(states[r.status])+'</b> · '+e(r.reviewer)+' · '+e(time(r.created_at))+
      '<p>'+e(r.action)+'</p>'+(r.outcome?'<p>'+e(r.outcome)+'</p>':'')+'</li>').join('');
    const html='<p>'+e(scopeName(product(item.product_id)))+' · '+e(item.day)+' · '+e(titleFor(item))+
      ' · '+e(item.source||'缺少 SKU 销售日报')+'</p>'+
      '<ul>'+changes+'</ul>'+(base?'<p>单日基线 · '+e(base.method)+' · '+e(base.days.join('、'))+
      (base.excluded_days?.length?'。剔除极端日 '+e(base.excluded_days.join('、')):'')+'</p>':'')+
      '<h3>排查证据</h3><ul class="sm-evidence">'+evidence+'</ul>'+
      (item.missing.length?'<p>待补数据 · '+e(item.missing.join('、'))+'</p>':'')+
      '<h3>复盘跟进</h3><form class="sm-review"><label>状态<select name="status">'+options({investigating:'排查中',observing:'待验证',closed:'已复盘'},old.status)+'</select></label>'+
      '<label>经核实的问题板块<select name="module">'+options({'':'待核实',...labels},old.module||'')+'</select></label>'+
      '<label>跟进行动<textarea name="action" required maxlength="2000">'+e(old.action||'')+'</textarea></label>'+
      '<label>复查日期<input name="verify_on" type="date" min="'+dateAdd(item.day,1)+'" value="'+e(old.verify_on||dateAdd(item.day,1))+'"></label>'+
      '<label>验证结果<textarea name="outcome" maxlength="2000">'+e(old.outcome||'')+'</textarea></label>'+
      '<p class="sm-error" role="alert"></p><button class="btn primary">保存复盘</button></form>'+
      (prior?'<h3>复盘历史</h3><ul>'+prior+'</ul>':'');
    const el=dialog('销量复盘 · '+item.sku,html);
    el.querySelector('form').onsubmit=async ev=>{
      ev.preventDefault();const form=ev.target, data=Object.fromEntries(new FormData(form));
      data.module=data.module||null;data.outcome=data.outcome||null;data.verify_on=data.verify_on||null;
      await submit(form,el,route(item),'POST',{...data,expected_version:old.version||0,revision:item.revision});
    };
  }
  async function submit(form,el,path,method,body){
    const button=form.querySelector('button');if(button.disabled)return;button.disabled=true;
    try {await api(path,{method,body:JSON.stringify(body)});el.close();await load(true);}
    catch(err){form.querySelector('.sm-error').textContent=err.message;button.disabled=false;}
  }
  function policy(){
    const p=product(productId);
    const el=dialog('销量提醒阈值 · '+p.model,'<form class="sm-review"><label>单日相对偏差（%）<input type="number" name="pct" required min="1" max="300" value="'+
      p.threshold_pct+'"></label><label>单日至少相差件数<input type="number" name="minimum" required min="1" max="10000" value="'+p.min_units+
      '"></label><p>同时检查相对偏差、绝对件数和历史波动。保存后重新巡检最近 28 个已结束业务日。</p><p class="sm-error" role="alert"></p><button class="btn primary">保存阈值</button></form>');
    el.querySelector('form').onsubmit=async ev=>{ev.preventDefault();const f=ev.target;await submit(f,el,'/api/sales-monitor/products/'+p.id+'/policy','PUT',
      {expected_version:p.policy_version,threshold_pct:Number(f.elements.pct.value),min_units:Number(f.elements.minimum.value)});};
  }
  function drill(item,index,el) {
    const v=item.evidence[index];
    if(!labels[v.module]||v.module==='review')return;
    s.drill={item, evidence:v, scope:productId, skuFilter:s.sku, identity:window.processUI?.identityKey(),
      restorePeriod:window.analyticsUI?.setRange(item.day,item.day)};
    el.closest('dialog')?.close();productId=item.product_id;
    if(v.module==='calendar')calendarMonth=new Date(item.day+'T12:00:00');
    if(v.module==='ranking'){
      rankType='organic';rankKeyword=v.keyword||'';
      window.competitorsUI?.selectTab('legacy');
    }
    navigate(v.module);
  }
  function contextMarkup(){
    const d=s.drill;
    if(d && d.identity!==window.processUI?.identityKey()){s.drill=null;return '';}
    if(!d || view!==d.evidence.module || productId!==d.item.product_id)return '';
    const v=d.evidence;
    const value=v.observed!=null?'观察 '+fmt(v.observed)+v.unit+(v.reference!=null?' / 对照 '+fmt(v.reference)+v.unit:'')+'。':'';
    return '<section class="panel sm-context"><div><b>'+e(d.item.sku)+' · '+e(d.item.day)+' · '+e(v.label)+'</b><p>'+
      e(value+v.check)+'</p></div>'+btn('返回销量监控','back')+'</section>';
  }
  document.addEventListener('click',async ev=>{
    const el=ev.target.closest('[data-sm]');if(!el)return;
    try {
      switch(el.dataset.sm){
        case 'tab':s.tab=el.dataset.tab;s.module='';redraw();break;
        case 'open':await openItem(Number(el.dataset.index));break;
        case 'drill':drill(detail,Number(el.dataset.evidence),el);break;
        case 'priority':drill(s.data.incidents[Number(el.dataset.index)],Number(el.dataset.evidence),el);break;
        case 'back':{
          const d=s.drill;s.drill=null;productId=d.scope;s.previousProduct=d.scope;s.sku=d.skuFilter;
          d.restorePeriod?.();
          navigate('salesmonitor');break;
        }
        case 'close':el.closest('dialog').close();break;
        case 'latest':s.end='';await load(true);break;
        case 'reload':await load(true);break;
        case 'login':await window.processUI.login();break;
        case 'policy':policy();break;
      }
    } catch(err){toast(err.message);}
  });
  document.addEventListener('change',ev=>{
    if(ev.target.id==='smModule'){s.module=ev.target.value;redraw();}
  });
  document.addEventListener('submit',ev=>{
    if(ev.target.id!=='smFilter')return;
    ev.preventDefault();const f=ev.target;s.end=f.elements.end.value;s.sku=f.elements.sku.value.trim();s.days=Number(f.elements.days.value);load(true);
  });
  return {render:renderPage,mount,contextMarkup,filters:()=>({monitor_day:s.end||null,monitor_days:s.days,monitor_sku:s.sku||null})};
})();
