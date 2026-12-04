/* The live dashboard reads durable observations. Static preview keeps only a draft watchlist. */
window.competitorsUI = (() => {
  const tabs = {review: '老板复盘', targets: '监控清单', runs: '采集记录', legacy: '历史排名'};
  const kinds = {keyword: '搜索词', asin: 'ASIN'};
  const labels = {watch: '关注', own: '自家商品', competitor: '重点竞品'};
  const reviews = {open: '待处理', following: '跟进中', closed: '已复核'};
  const reviewStates={all:'全部',...reviews,due:'到复核日'};
  const statuses = {success: '成功', succeeded: '成功', failed: '采集失败', running: '采集中', skipped: '已跳过', queued: '待采集'};
  const fields = {
    title:'标题', price:'售价', currency:'币种', coupon:'优惠券', coupon_observed:'本轮首次观察到优惠券', availability:'可售状态', rating:'评分',
    review_count:'评价数', seller:'购物车卖家', delivery:'配送承诺', bsr:'分类 BSR', image:'主图', bullets:'五点描述',
    organic_first_page:'首页自然位', sponsored_first_page:'首页广告位', watched_rank:'已关注商品排名',
    asin:'ASIN', organic_rank:'自然位', sponsored_rank:'广告位', position:'展示顺序', page:'页码'
  };
  const sourceNames = {server:'服务端采集器', local_browser:'本地浏览器采集器'};
  const marketNames = {US:'美国', CA:'加拿大', UK:'英国', DE:'德国', JP:'日本'};
  const previewLocations = {US:['纽约 · 曼哈顿','10001'],CA:['多伦多 · 金融区','M5X 1A9'],UK:['伦敦 · 伦敦金融城','EC2V 7HH'],DE:['莱茵－鲁尔 · 杜塞尔多夫','40213'],JP:['东京 · 千代田区丸之内','100-0005']};
  const hostByMarket = {US:'amazon.com',CA:'amazon.ca',UK:'amazon.co.uk',DE:'amazon.de',JP:'amazon.co.jp'};
  const state = {product:null, tab:'review', reviewState:'all', days:7, target:'', offset:0, key:'', request:0, data:null, error:null, markets:null};
  const trend={key:'',request:0,data:null,error:null,asin:null,target:''};
  const btn = (text, action, attrs='', primary=false) => `<button type="button" class="btn ${primary?'primary':''}" data-cm="${action}" ${attrs}>${text}</button>`;
  const endpoint = (id, path) => `/api/competitors/products/${encodeURIComponent(id)}/${path}`;
  const date = value => value ? new Date(value).toLocaleString('zh-CN',{year:'numeric',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',hour12:false}) : '—';
  const marketText = r => [marketNames[r.marketplace] || r.marketplace, r.postal_code].filter(Boolean).join(' · ');
  const depthText = row => row.kind==='keyword'?`前 ${row.max_pages??3} 页`:'商品页';
  const scopeText = row => marketText(row)+' · '+depthText(row);
  const queue = () => state.tab==='review'?state.reviewState:'all';
  const filters = () => ({monitor_review_state:queue(),monitor_tab:state.tab, monitor_days:state.days, monitor_target:state.target, monitor_offset:state.offset, monitor_asin:state.tab==='runs'&&state.target===trend.target?trend.asin||'':''});
  const key = () => [mode, productId, state.days, state.target, state.offset, queue()].join('|');

  function invalidate() {
    state.key=''; state.data=null; state.error=null; state.request++;
    trend.key='';trend.data=null;trend.error=null;trend.request++;
  }
  function align() {
    if (state.product===productId) return;
    state.product=productId; state.target=''; state.offset=0;trend.target='';trend.asin=null;
    invalidate();
  }
  async function load() {
    const wanted=key();
    if (wanted===state.key) return;
    const request=++state.request;
    state.key=wanted; state.data=null; state.error=null;
    const params=new URLSearchParams({days:String(state.days),offset:String(state.offset),review_state:queue()});
    if(state.target) params.set('target_id',state.target);
    try {
      const data=await api(endpoint(productId,'dashboard?'+params));
      if(request===state.request && key()===wanted) {
        const count=state.tab==='review'?data.total_changes:data.total_runs;
        if(state.offset>0 && state.offset>=count) state.offset=Math.max(0,Math.floor((count-1)/100)*100);
        else state.data=data;
      }
    } catch(error) {
      if(request===state.request && key()===wanted) state.error=error;
    } finally {
      if(request===state.request && view==='ranking') render();
    }
  }
  function draftData() {
    const targets=(ws.competitorTargets || []).filter(t=>t.product_id===productId);
    return {targets,changes:[],runs:[],total_changes:0,total_runs:0,permissions:{}};
  }
  function visible(rows) {
    const q=query.trim().toLocaleLowerCase();
    return rows.filter(r=>[r.value,r.marketplace,marketText(r),r.field,fields[r.field],r.label,labels[r.label],JSON.stringify(r.before),JSON.stringify(r.after),r.review?.note].some(v=>String(v||'').toLocaleLowerCase().includes(q)));
  }
  function actions() {
    align();
    const settings=btn('本地浏览器设置','browser-setup');
    if(!product(productId) || (mode!=='demo' && !state.data)) return settings;
    return `<div class="cm-actions">${settings}${btn('美国站搜索预设','preset')}${btn(icon('plus')+'添加监控对象','add','',true)}</div>`;
  }
  function workerStatus(worker) {
    if(mode==='demo') return '本机清单草稿';
    if(!worker?.online) return '采集服务离线';
    const sources=(worker.sources || []).map(source=>sourceNames[source]).filter(Boolean);
    return sources.length?'在线 · '+sources.join(' / '):'采集服务在线';
  }
  function sourceName(run) {
    const source=run.evidence?.collection_source ?? run.collection_source;
    return sourceNames[source] || '历史记录（来源未标注）';
  }
  function openBrowserSetup() {
    const chosen=marketNames[current()?.marketplace]?current().marketplace:'US';
    const options=Object.entries(marketNames).map(([k,v])=>`<option value="${k}" ${k===chosen?'selected':''}>${e(v)} · ${k}</option>`).join('');
    const guide='guides/competitor-local-browser.md';
    modal('本地浏览器设置',`<section class="cm-browser-setup">
      <p>在用于采集的电脑上，从项目根目录运行下列命令。先安装 Chrome 或 Chromium 和项目后端 Python 依赖。</p>
      <label class="field">准备的站点<select id="cmBrowserMarket">${options}</select></label>
      <ol>
        <li><strong>准备浏览器</strong><p>设置命令会打开专用浏览器窗口。手动选好目标配送邮编，返回终端按回车保存。站点配置保存在本机用户数据目录 <code>HOMA/CompetitorMonitor</code>，终端会显示专用浏览器目录。Cookie 留在采集电脑上，无需上传 Cookie 或开放远程调试端口。</p><pre><code data-cm-command="setup"></code></pre></li>
        <li><strong>检查配送地</strong><p>核对终端报告的站点、配送地与验证结果。每个要采集的站点均需准备并检查。</p><pre><code data-cm-command="check"></code></pre><p>验证通过后试采两页。试采 JSON 保存在本机 <code>samples/</code> 目录。</p><pre><code data-cm-command="sample"></code></pre></li>
        <li><strong>启动四小时采集</strong><p>部署管理员先在部署机的 <code>.env</code> 中设 <code>COMPETITOR_WORKER_ENABLED=false</code>，通过下列附加配置重建服务，使数据库端口仅监听回环地址。</p><pre><code>docker compose -f docker-compose.yml -f docker-compose.competitor-local.yml up -d --build</code></pre><p>远端部署请按下方指南连接 SSH 隧道。在采集电脑上设置 <code>DATABASE_URL</code> 指向同一个工作台数据库，再运行下列命令并保持进程运行。观测和页面证据保存在该数据库。</p><pre><code>python scripts/competitor_local_browser.py run</code></pre></li>
      </ol>
      <p>启动后刷新竞品监控页，检查服务心跳和最新快照的采集来源。</p>
      <a id="cmSetupGuide" href="${guide}" target="_blank" rel="noopener noreferrer">查看安装与数据库连接说明</a>
    </section>`,button('关闭','close-modal'),true);
    const guideLink=$('#cmSetupGuide');
    // A source-only preview serves frontend/ without the packaged guides.
    if(mode!=='server') {
      const fallback='https://github.com/JiangYu3761/amazon-ops-agent/blob/feature/competitor-monitor/docs/competitor-local-browser.md';
      fetch(guide,{method:'HEAD'}).then(res=>{
        if(!res.ok || res.headers.get('content-type')?.includes('text/html')) guideLink.href=fallback;
      }).catch(()=>{guideLink.href=fallback;});
    }
    const select=$('#cmBrowserMarket');
    function updateCommands() {
      for(const code of document.querySelectorAll('[data-cm-command]')) {
        const sample=code.dataset.cmCommand==='sample'?' --keyword "bluetooth speaker" --pages 2':'';
        code.textContent=`python scripts/competitor_local_browser.py ${code.dataset.cmCommand} --market ${select.value}`+sample;
      }
    }
    select.addEventListener('change',updateCommands);
    updateCommands();
  }
  const pill = (text, good=false) => `<span class="pill ${good?'info':'warning'}">${e(text)}</span>`;
  function tabsHtml() {
    return `<nav class="cm-tabs" aria-label="竞品监控视图">${Object.entries(tabs).map(([id,name])=>`<button type="button" data-cm="tab" data-tab="${id}" aria-current="${state.tab===id?'page':'false'}">${name}</button>`).join('')}</nav>`;
  }
  function selectTab(tab) {
    if (!Object.hasOwn(tabs,tab)) return;
    state.tab=tab;
    state.offset=0;
    if(tab==='targets') state.target='';
  }
  function summary() {
    if(mode==='demo') return `当前型号的本机监控清单有 ${draftData().targets.length} 个草稿目标。静态预览尚无真实采集证据。`;
    return '竞品监控按选定型号、周期与对象查询页面证据。请在具体型号下查看复盘。';
  }
  function page() {
    align();
    if(!product(productId)) return empty('先建立产品型号','关键词、竞品 ASIN 和跟进事项都按型号保存。');
    const nav=tabsHtml();
    if(state.tab==='legacy') return nav+renderRanking();
    if(mode==='server') void load();
    if(state.error) {
      const login=state.error.status===401;
      return nav+empty(login?'登录后查看竞品监控':'竞品监控读取失败',login?'使用工作台现有的协作账户。':state.error.message,btn(login?'登录协作账户':'重新读取',login?'login':'refresh'));
    }
    const data=mode==='demo'?draftData():state.data;
    if(!data) return nav+'<div class="loading-state">正在读取监控清单与采集记录…</div>';
    const active=data.targets.filter(t=>t.active).length;
    const last=data.targets.map(t=>t.last_success_at).filter(Boolean).sort().at(-1);
    const failed=data.targets.filter(t=>t.active && t.last_status==='failed').length;
    const stats=`<div class="cm-status"><strong>${e(workerStatus(data.worker))}</strong><span>${active} 个启用目标 · 每 4 小时一轮</span><span>${mode==='demo'?'静态预览不会执行采集':'最近成功 '+date(last)+'（本机时间）'}</span>${failed?`<span class="pill warning">最近一轮失败 ${failed} 项</span>`:''}${mode==='server'?btn('刷新','refresh'):''}</div>`;
    const options=data.targets.map(t=>`<option value="${e(t.id)}" ${state.target===t.id?'selected':''}>${e(t.value+' · '+scopeText(t))}</option>`).join('');
    const queueFilter=state.tab==='review'?`<label>跟进队列 <select data-cm-filter="queue" title="到复核日包含按产品业务日期已到期且仍待复核的变化">${Object.entries(reviewStates).map(([code,name])=>`<option value="${code}" ${state.reviewState===code?'selected':''}>${name}</option>`).join('')}</select></label>`:'';
    const bar=state.tab==='targets'?'':`<div class="cm-filters"><label>回顾周期 <select data-cm-filter="days">${[7,30,90].map(n=>`<option value="${n}" ${n===state.days?'selected':''}>近 ${n} 天</option>`).join('')}</select></label><label>监控对象 <select data-cm-filter="target"><option value="">全部</option>${options}</select></label>${queueFilter}</div>`;
    const body=state.tab==='targets'?targetList(data):state.tab==='runs'?runList(data):changeList(data);
    return nav+stats+bar+body;
  }
  function targetList(data) {
    const rows=visible(data.targets);
    if(!rows.length) return empty(query?'没有匹配的目标':'还没有监控对象',query?'调整顶部搜索条件。':'添加关键词可追踪搜索结果，添加 ASIN 可跟踪价格和页面内容。',query?'':btn('添加监控对象','add','',true));
    return `<section class="panel"><div class="panel-head"><h2>监控清单</h2><span class="label">${rows.length} 个目标</span></div><div class="table-wrap"><table class="task-table"><thead><tr><th>监控对象</th><th>站点 / 邮编</th><th>最近一轮</th><th>最近成功</th><th>下次计划</th><th>操作</th></tr></thead><tbody>${rows.map(t=>`<tr><td><strong>${e(t.value)}</strong><small class="cm-meta">${e(kinds[t.kind])} · ${e(labels[t.label]||t.label)} · ${e(depthText(t))}</small></td><td>${e(marketText(t))}</td><td>${e(statuses[t.last_status]||t.last_status||'尚无记录')}</td><td>${date(t.last_success_at)}${t.kind==='keyword'&&t.last_success_pages!=null?`<small class="cm-meta">实际采集 ${e(t.last_success_pages)} 页</small>`:''}</td><td>${t.active?(mode==='demo'?'草稿':date(t.next_run_at)):'已暂停'}</td><td><div class="cm-row-actions">${btn('历史','history',`data-id="${e(t.id)}"`)}${btn(t.active?'暂停':'恢复','toggle',`data-id="${e(t.id)}"`)}</div></td></tr>`).join('')}</tbody></table></div></section>`;
  }
  function pager(total) {
    if(total<=100 && !state.offset) return '';
    return `<div class="cm-pager"><span>第 ${Math.floor(state.offset/100)+1} 页 · 共 ${total} 条</span>${btn('上一页','prev',state.offset?'':'disabled')}${btn('下一页','next',state.offset+100<total?'':'disabled')}</div>`;
  }
  async function loadTrend(target) {
    const params=new URLSearchParams({days:String(state.days)});
    if(target.kind==='keyword') params.set('asin',trend.asin);
    const route=endpoint(productId,`targets/${encodeURIComponent(target.id)}/trend?${params}`);
    if(route===trend.key) return;
    const n=++trend.request;
    trend.key=route;trend.data=null;trend.error=null;
    try {
      const data=await api(route);
      if(n===trend.request) trend.data=data;
    } catch(error) {if(n===trend.request) trend.error=error.message;}
    finally {if(n===trend.request && view==='ranking' && state.tab==='runs' && state.target===target.id) render();}
  }
  function plotTrend(series) {
    const points=series.points,rank=series.kind==='keyword';
    const dimensions=rank?[['organic_rank','自然位','#674ea5'],['sponsored_rank','广告位','#1a7778']]:[['price',series.currency+' 售价','#674ea5']];
    const numeric=(pt,k)=>pt.status==='success' && Number.isFinite(pt[k]) && (rank || pt.currency===series.currency);
    const values=points.flatMap(p=>dimensions.filter(([k])=>numeric(p,k)).map(([k])=>p[k]));
    const hasValue=values.length>0;
    const low=Math.min(...values),high=Math.max(...values);
    const timestamps=points.map(p=>Date.parse(p.observed_at));
    const x=i=>timestamps.at(-1)===timestamps[0]?360:55+630*(timestamps[i]-timestamps[0])/(timestamps.at(-1)-timestamps[0]);
    const y=v=>low===high?63:rank?18+90*(v-low)/(high-low):108-90*(v-low)/(high-low);
    const timeLabel=t=>new Date(t).toLocaleDateString('zh-CN',{month:'2-digit',day:'2-digit'})+' '+new Date(t).toLocaleTimeString('zh-CN',{hour:'2-digit',minute:'2-digit',hour12:false});
    let marks='';
    if(hasValue) {
      for(const v of new Set([low,high])) marks+=`<line x1="55" x2="685" y1="${y(v)}" y2="${y(v)}" stroke="#e1e4ed"/><text x="48" y="${y(v)+4}" text-anchor="end">${v}</text>`;
      marks+=dimensions.map(([k,label,color])=>{
        let prev=null;
        return points.map((p,i)=>{
          if(!numeric(p,k)) {prev=null;return '';}
          const a=x(i),b=y(p[k]),current=Date.parse(p.scheduled_at);
          const line=prev && current-prev.time<=4*3600000 ? `<line x1="${prev.x}" y1="${prev.y}" x2="${a}" y2="${b}" stroke="${color}" stroke-width="2"/>`:'';
          prev={x:a,y:b,time:current};
          return line+`<circle cx="${a}" cy="${b}" r="3" fill="${color}"><title>${e(date(p.observed_at)+' · '+label+' '+p[k])}</title></circle>`;
        }).join('');
      }).join('');
      marks+=`<text x="55" y="132">${e(timeLabel(timestamps[0]))}</text>`;
      if(timestamps.at(-1)!==timestamps[0]) marks+=`<text x="685" y="132" text-anchor="end">${e(timeLabel(timestamps.at(-1)))}</text>`;
    }
    const chart=hasValue?`<div class="cm-legend">${dimensions.map(([,label,color])=>`<span style="color:${color}">● ${e(label)}</span>`).join('')}</div><svg class="cm-chart" role="img" aria-label="${rank?'分时自然位与广告位':'分时售价走势'}" viewBox="0 0 710 142">${marks}</svg>`:'<p>本周期尚无可绘制的观测值。</p>';
    const rows=points.map(p=>{
      let status=statuses[p.status]||p.status;
      if(p.status==='success' && rank && p.found===false) status=p.pages==null?'采集范围内未见':`采集的 ${p.pages} 页内未见`;
      if(p.status==='success' && !rank && !numeric(p,'price')) status=p.currency && p.currency!==series.currency?'币种不一致':'未取得可比价格';
      return `<tr><td>${date(p.observed_at)}</td><td>${e(status)}</td>${dimensions.map(([k])=>`<td>${numeric(p,k)?e(p[k]):'—'}</td>`).join('')}<td>${btn('证据','run',`data-id="${e(p.id)}"`)}</td></tr>`;
    }).reverse().join('');
    return chart+`<details><summary>${points.length} 次观测 · 查看数值与缺口</summary><div class="table-wrap"><table class="task-table"><thead><tr><th>观测时间</th><th>结果</th>${dimensions.map(([,name])=>`<th>${e(name)}</th>`).join('')}<th>快照</th></tr></thead><tbody>${rows}</tbody></table></div></details>`;
  }
  function trendPanel(data) {
    const target=data.targets.find(t=>t.id===state.target);
    if(!target || mode!=='server') return '';
    const choices=data.targets.filter(t=>t.kind==='asin' && t.marketplace===target.marketplace);
    if(trend.target!==target.id) {
      trend.target=target.id;trend.asin=(target.kind==='keyword' ? choices.find(t=>t.label==='own')?.value || choices[0]?.value : target.value) || '';
    }
    const form=target.kind==='keyword'?`<form id="cmTrendForm"><label>定位 ASIN <input name="asin" list="cmTrendSuggestions" pattern="[A-Za-z0-9]{10}" maxlength="10" value="${e(trend.asin)}" required></label><datalist id="cmTrendSuggestions">${choices.map(t=>`<option value="${e(t.value)}">${e(labels[t.label])}</option>`).join('')}</datalist><button class="btn" type="submit">查看走势</button></form>`:'';
    let body;
    if(!trend.asin) body='<p>输入一个 ASIN，查看它在这个搜索词下的自然位和广告位。</p>';
    else {
      void loadTrend(target);
      body=trend.error?`<p role="alert">${e(trend.error)} ${btn('重试','trend-retry')}</p>`:trend.data?plotTrend(trend.data):'<p>正在读取历史观测…</p>';
    }
    return `<section class="panel cm-trend"><div class="panel-head"><div><h2>${target.kind==='asin'?'价格走势':'搜索排名走势'}</h2><p>${e(target.value+' · '+scopeText(target))} · 近 ${state.days} 天 · 缺失和跨轮间断处断线</p></div>${form}</div><div class="cm-plot">${body}</div></section>`;
  }
  function runList(data) {
    const targets=new Map(data.targets.map(t=>[t.id,t]));
    const rows=visible(data.runs.map(r=>({...targets.get(r.target_id),...r})));
    return trendPanel(data)+`<section class="panel"><div class="panel-head"><h2>采集记录</h2><span class="label">${Number(data.total_runs)} 轮</span></div>${rows.length?`<div class="table-wrap"><table class="task-table"><thead><tr><th>采集时间</th><th>对象 / 配送地</th><th>采集 / 检查结果</th><th>覆盖与失败说明</th><th>页面证据</th></tr></thead><tbody>${rows.map(r=>`<tr><td>${date(r.observed_at)}</td><td>${e(r.value)}<small class="cm-meta">${e(scopeText(r))}</small><small class="cm-meta">${e(sourceName(r))}</small></td><td>${pill(statuses[r.status]||r.status,['success','succeeded'].includes(r.status))}<small class="cm-meta">${e(verificationLabel(r))}</small></td><td>${e(r.error||'')}${verificationSummary(r)}</td><td>${btn('逐页查看','run',`data-id="${e(r.id)}"`)}</td></tr>`).join('')}</tbody></table></div>`:empty(query?'本页没有匹配的记录':'此范围尚无采集记录','可调整周期或监控对象。')}${pager(data.total_runs)}</section>`;
  }
  function readable(value) {
    if(value===null || value===undefined) return '未取得';
    if(Array.isArray(value)) return value.map(readable).join('、') || '无';
    if(typeof value==='object') return Object.entries(value).map(([k,v])=>`${fields[k]||k} ${readable(v)}`).join(' · ');
    return String(value);
  }
  function changeValue(c,value) {
    if(c.field==='price' && c.currency && value!=null) return c.currency+' '+readable(value);
    if(c.field==='watched_rank' && value?.asin) {
      const organic=value.organic_rank,sponsored=value.sponsored_rank;
      if(organic==null && sponsored==null) return value.asin+' · 采集范围内未见';
      return value.asin+' · 自然位 '+(organic??'未见')+' · 广告位 '+(sponsored??'未见');
    }
    return readable(value);
  }
  function changeList(data) {
    const rows=visible(data.changes);
    const events=rows.map(c=>{
      const rev=c.review||{}, firstPage=c.field.endsWith('_first_page');
      const canEdit=data.permissions.admin || !rev.owner_id || rev.owner_id===data.permissions.person_id;
      const owner=person(rev.owner_id)?.display_name||'未分配';
      return `<article class="cm-event"><div class="cm-event-head"><div><small>${e(scopeText(c))} · ${date(c.observed_at)}</small><h3>${e(fields[c.field]||c.field)}<span>${e(c.value)}</span></h3></div>${pill(reviews[rev.status||'open'],rev.status==='closed')}</div><div class="cm-diff"><div><small>${firstPage?'离开首页':'上次观测'}</small><p>${e(changeValue(c,c.before))}</p></div><div><small>${firstPage?'进入首页':'本次观测'}</small><p>${e(changeValue(c,c.after))}</p></div></div><div class="cm-foot"><span>${e(owner)}${rev.review_on?' · '+e(rev.review_on)+' 复核':''}${rev.note?' · '+e(rev.note):''}</span><div>${btn('查看前后证据','compare',`data-id="${e(c.id)}"`)}${rev.task_id?btn('关联任务','task',`data-id="${e(rev.task_id)}"`):''}${btn('跟进历史','audit',`data-id="${e(c.id)}"`)}${canEdit?btn('跟进','review',`data-id="${e(c.id)}"`):''}</div></div></article>`;
    }).join('');
    return `<section class="panel"><div class="panel-head"><h2>变化与跟进</h2><span class="label">近 ${state.days} 天 · ${Number(data.total_changes)} 条</span></div>${events||empty(query?'本页没有匹配的变化':queue()!=='all'?'当前队列没有事项':'此范围尚无变化记录',queue()!=='all'?'可调整跟进队列或回顾周期。':data.targets.length?'首轮成功采集会建立基线，后续成功记录可用于比较。':'添加监控对象后可在这里回看变化。',!data.targets.length?btn('添加监控对象','add','',true):'')}${pager(data.total_changes)}</section>`;
  }
  function openForm(title, body, saveLabel) {
    modal(title, `<form id="cmForm">${body}<p class="cm-error" role="alert"></p><div class="cm-form-foot">${btn('取消','cancel')}<button type="submit" class="btn primary">${saveLabel}</button></div></form>`);
  }
  const lines = text => text.split(/\r?\n/).map(s=>s.trim()).filter(Boolean);
  function draftAsin(value, market) {
    if(/^[a-z\d]{10}$/i.test(value)) return value.toUpperCase();
    let url;
    try { url=new URL(value); } catch {}
    const host=hostByMarket[market];
    const match=url?.pathname.match(/\/(?:dp|gp\/product|gp\/aw\/d)\/([a-z\d]{10})(?:\/|$)/i);
    if(url?.protocol!=='https:' || url.port || url.username || url.password || ![host,'www.'+host].includes(url?.hostname)||!match) throw new Error('请检查 ASIN 或对应站点的商品链接：'+value);
    return match[1].toUpperCase();
  }
  function updateDraft(body, market) {
    const rows=[...body.keywords.map(value=>({kind:'keyword',value})),...body.asins.map(a=>({kind:'asin',value:draftAsin(a,body.marketplace)}))];
    const all=ws.competitorTargets || (ws.competitorTargets=[]);
    for(const row of rows) {
      const existing=all.find(r=>r.product_id===productId && r.marketplace===body.marketplace && r.kind===row.kind && (row.kind!=='keyword' || (r.max_pages??3)===body.max_pages) && r.value.toLowerCase()===row.value.toLowerCase());
      if(!existing) all.push({...row,id:uuid(),product_id:productId,marketplace:body.marketplace,postal_code:market.postal_code,max_pages:row.kind==='keyword'?body.max_pages:1,label:row.kind==='asin'?body.label:'watch',active:true});
    }
    persist();
  }
  async function add(preset=false) {
    const pid=productId;
    const markets=mode==='server'?(state.markets ||= (await api('/api/competitors/markets')).markets):Object.entries(previewLocations).map(([marketplace,[city,postal_code]])=>({marketplace,city,postal_code}));
    if(view!=='ranking'||productId!==pid) return;
    const chosenMarket=preset?'US':current().marketplace;
    const marketOptions=markets.map(m=>`<option value="${e(m.marketplace)}" ${chosenMarket===m.marketplace?'selected':''}>${e([marketNames[m.marketplace]||m.marketplace,m.city,m.postal_code].filter(Boolean).join(' · '))}</option>`).join('');
    const keywords=preset?'bluetooth speaker\nindoor camera\ndoorbell camera':'';
    const introduction=preset?'<p class="cm-preset-note">已预填美国站（纽约 10001）的 3 个搜索词，各看前 17 页，共 51 个目标页面。可在下方调整；点击保存后加入当前型号的监控清单。</p>':'';
    openForm(preset?'美国站搜索监控预设':'添加监控对象',`${introduction}<div class="form-row"><label class="field">站点与固定配送地<select name="marketplace">${marketOptions}</select></label><label class="field">ASIN 标签<select name="label"><option value="competitor">重点竞品</option><option value="own">自家商品</option><option value="watch" ${preset?'selected':''}>关注</option></select></label></div><label class="field">关键词搜索范围<select name="max_pages"><option value="17" selected>前 17 页</option><option value="3">前 3 页</option></select><small>相同关键词可分别保存两种范围，搜索结果提前结束时记录实际页数。</small></label><label class="field">搜索词，每行一个<textarea name="keywords" rows="3" placeholder="indoor security camera">${e(keywords)}</textarea></label><label class="field">ASIN 或商品链接，每行一个<textarea name="asins" rows="3" placeholder="B0…"></textarea></label><small>${mode==='demo'?'草稿保存在当前浏览器，静态预览不会执行采集。':'监控首次成功后建立基线，此后每 4 小时采集一次。'}</small>`,mode==='demo'?'保存草稿':'保存监控');
    submit(async form=>{
      const body={marketplace:form.marketplace.value,max_pages:Number(form.max_pages.value),label:form.label.value,keywords:lines(form.keywords.value).map(k=>k.replace(/\s+/g,' ').toLowerCase()),asins:lines(form.asins.value)};
      if(!body.keywords.length && !body.asins.length) throw new Error('请至少输入一个搜索词或 ASIN。');
      if(body.keywords.length+body.asins.length>100 || body.keywords.some(k=>k.length>200)) throw new Error('每批最多 100 个对象，单个关键词限 200 个字符。');
      let message='监控清单已保存';
      if(mode==='server') {
        const counts=await api(endpoint(pid,'targets'),{method:'POST',body:JSON.stringify(body)});
        message=`已新增 ${counts.added} 项，已有 ${counts.existing} 项`;
      } else {
        updateDraft(body,markets.find(m=>m.marketplace===body.marketplace));
      }
      state.tab='targets'; state.target=''; state.offset=0;query='';$('#searchInput').value='';return message;
    });
  }
  function submit(save) {
    const form=$('#cmForm'), pid=productId;
    form.addEventListener('submit',async ev=>{
      ev.preventDefault();
      const b=form.querySelector('[type=submit]');
      if(b.disabled) return;
      b.disabled=true;
      try {
        if(view!=='ranking'||productId!==pid) throw new Error('产品范围已变化，请重新打开表单。');
        const message=await save(form.elements);
        if(form.isConnected && $('#modal').open) closeModal();
        invalidate(); render(); toast(message||'已保存');
      } catch(error) {
        form.querySelector('[role=alert]').textContent=error.message; b.disabled=false;
      }
    });
  }
  function review(c) {
    const rev=c.review||{}, perm=state.data.permissions, pid=productId;
    const people=ws.people.filter(p=>p.active!==false && (perm.admin||p.id===perm.person_id||p.id===rev.owner_id));
    openForm('跟进变化',`<p>${e(c.value)} · ${e(fields[c.field]||c.field)} · ${date(c.observed_at)}</p><div class="form-row"><label class="field">跟进状态<select name="status">${Object.entries(reviews).map(([k,v])=>`<option value="${k}" ${rev.status===k?'selected':''}>${v}</option>`).join('')}</select></label><label class="field">负责人<select name="owner_id"><option value="">待分配</option>${people.map(p=>`<option value="${e(p.id)}" ${rev.owner_id===p.id?'selected':''}>${e(p.display_name)}</option>`).join('')}</select></label></div><label class="field">复核日期<input type="date" name="review_on" value="${e(rev.review_on||'')}"></label><label class="field">行动与复核结果<textarea rows="3" name="note" maxlength="2000">${e(rev.note)}</textarea></label>${perm.admin&&!rev.task_id?'<label><input type="checkbox" name="create_task"> 同时创建工作台任务</label>':''}`,'保存跟进');
    submit(async form=>{
      await api(endpoint(pid,`changes/${encodeURIComponent(c.id)}/review`),{method:'PUT',body:JSON.stringify({status:form.status.value,note:form.note.value.trim(),owner_id:form.owner_id.value||null,review_on:form.review_on.value||null,create_task:!!form.create_task?.checked})});
      if(form.create_task?.checked) await refreshWorkspace(false);
    });
  }
  async function audit(id) {
    modal('跟进历史','<div id="cmAudit">正在读取操作记录…</div>');
    const holder=$('#cmAudit');
    try {
      const {history}=await api(endpoint(productId,`changes/${encodeURIComponent(id)}/history`));
      holder.innerHTML=history.length?history.map(row=>{
        const after=row.after||{};
        return `<article class="cm-run"><strong>${e(row.actor_name||'协作成员')} · ${date(row.created_at)}</strong><p>${e(reviews[after.status]||after.status)} · ${e(person(after.owner_id)?.display_name||'未分配')}${after.review_at?' · '+e(after.review_at)+' 复核':''}</p><p>${e(after.notes)}</p></article>`;
      }).join(''):'尚无跟进操作。';
    } catch(error) {holder.textContent=error.message;}
  }
  function safeUrl(input, hostAllowed) {
    let url;
    try {url=new URL(input);} catch {return null;}
    return url.protocol==='https:' && !url.port && !url.username && !url.password && hostAllowed(url.hostname) ? url.href : null;
  }
  const marketUrl=(input,market)=>safeUrl(input,host=>[hostByMarket[market],'www.'+hostByMarket[market]].includes(host));
  const link=(href,text)=>href?`<a href="${e(href)}" target="_blank" rel="noopener noreferrer">${e(text)}</a>`:'';
  const evidencePages=run=>Array.isArray(run.evidence?.pages)?run.evidence.pages.filter(p=>p && typeof p==='object'):[];
  function savedPageUrl(input,run,page,artifact) {
    if(!Number.isInteger(page) || page<1 || !['screenshot','html'].includes(artifact)) return null;
    const expected=endpoint(productId,`runs/${encodeURIComponent(run.id)}/pages/${page}/${artifact}`);
    return input===expected?expected:null;
  }
  function verificationOf(run) {
    const raw=run.verification??run.evidence?.verification;
    if(!raw || !['passed','failed'].includes(raw.status)) return null;
    const requested=raw.requested_pages;
    if(!Number.isInteger(requested) || requested<1 || requested>100) return null;
    const numbers=values=>Array.isArray(values)?[...new Set(values.filter(n=>Number.isInteger(n) && n>0 && n<=requested))].sort((a,b)=>a-b):[];
    const captured=numbers(raw.captured_pages),passed=numbers(raw.passed_pages),failed=numbers(raw.failed_pages);
    let missing=numbers(raw.missing_pages);
    let notApplicable=[];
    if(raw.status==='passed' && raw.end_reason==='end_of_results' && passed.length) {
      const last=Math.max(...passed);
      notApplicable=numbers(raw.not_applicable_pages);
      if(!notApplicable.length) notApplicable=Array.from({length:requested-last},(_,i)=>last+i+1);
    }
    const planned=Array.from({length:requested},(_,i)=>i+1);
    missing=numbers([...missing,...planned.filter(n=>!captured.includes(n) && !failed.includes(n) && !notApplicable.includes(n))]);
    const unknown=planned.filter(n=>!passed.includes(n) && !failed.includes(n) && !missing.includes(n) && !notApplicable.includes(n));
    const complete=['success','succeeded'].includes(run.status) && raw.status==='passed' && !failed.length && !missing.length &&
      passed.length===requested-notApplicable.length && passed.every(n=>captured.includes(n));
    return {requested,captured,passed,failed,missing,unknown,notApplicable,complete,endReason:raw.end_reason};
  }
  const pageList=numbers=>numbers.length?'第 '+numbers.join('、')+' 页':'无';
  function verificationLabel(run) {
    const check=verificationOf(run);
    return !check?'尚无逐页验证':check.complete?'自动检查通过':'本轮检查未完成';
  }
  function verificationSummary(run) {
    const check=verificationOf(run);
    if(!check) return run.pages!=null?`<small class="cm-meta">实际采集 ${e(run.pages)} 页</small>`:'';
    const gaps=[check.failed.length?'检查失败：'+pageList(check.failed):'',check.missing.length?'尚未采到：'+pageList(check.missing):'',check.unknown.length?'待核验：'+pageList(check.unknown):''].filter(Boolean);
    return `<small class="cm-meta">计划 ${check.requested} 页 · 已存截图 ${check.captured.length} 页 · 检查通过 ${check.passed.length} 页</small>${gaps.length?`<small class="cm-meta cm-gap-text">${e(gaps.join('；'))}</small>`:''}${check.notApplicable.length?'<small class="cm-meta">已确认结果末页，后续 '+check.notApplicable.length+' 页不适用</small>':''}`;
  }
  function pageChecks(record) {
    const checks=Array.isArray(record?.checks)?record.checks:[];
    if(!checks.length) return '<small class="cm-meta">未保存检查明细</small>';
    const labels={passed:'通过',failed:'未通过',unknown:'待确认'};
    return `<details class="cm-page-checks"><summary>查看 ${checks.length} 项检查</summary><ul>${checks.map(check=>`<li><div><strong>${e(check.label||check.code||'页面检查')}</strong><span class="cm-check-state ${check.status==='passed'?'passed':check.status==='failed'?'failed':'unknown'}">${e(labels[check.status]||labels.unknown)}</span></div>${check.detail?`<p>${e(check.detail)}</p>`:''}</li>`).join('')}</ul></details>`;
  }
  function verificationHtml(run) {
    const check=verificationOf(run),records=new Map(evidencePages(run).map((p,i)=>[Number.isInteger(p.page)?p.page:i+1,p]));
    const numbers=check?Array.from({length:check.requested},(_,i)=>i+1).filter(n=>!check.notApplicable.includes(n)):[...records.keys()].sort((a,b)=>a-b);
    const rows=numbers.map(number=>{
      const record=records.get(number);
      const screenshot=savedPageUrl(record?.screenshot_url,run,number,'screenshot');
      const html=savedPageUrl(record?.html_url,run,number,'html');
      const failed=check?.failed.includes(number) || record?.status==='failed' || (Array.isArray(record?.checks) && record.checks.some(c=>c.status==='failed'));
      const missing=check?.missing.includes(number) || (!record && !!check);
      const status=failed?'failed':missing?'missing':check?.passed.includes(number) && screenshot && html?'passed':'unknown';
      const names={passed:'自动检查通过',failed:'检查未通过',missing:'尚未采到',unknown:'待验证'};
      const counts=record?.item_count!=null?`${record.item_count} 个商品`:record?'商品数未记录':'—';
      const split=record?.organic_count!=null || record?.sponsored_count!=null?`自然 ${record.organic_count??'未确认'} · 广告 ${record.sponsored_count??'未确认'}`:'';
      const capturedAt=record?.captured_at??record?.screenshot?.captured_at;
      const location=record?.location_label??record?.delivery_location;
      const currentPage=record?.actual_page;
      const explanation=(typeof record?.error==='string'?record.error:record?.error?.message||record?.error?.code) || (missing?'本轮没有这页的采集记录。':'');
      const artifacts=`${screenshot?`<a class="btn" href="${e(screenshot)}" target="_blank" rel="noopener noreferrer">查看当次截图</a>`:'<span class="cm-meta">未保存当次截图</span>'}${html?`<a href="${e(html)}" download>下载页面摘录</a>`:''}`;
      return `<tr data-cm-evidence-page="${number}" data-check-status="${status}"><th scope="row">第 ${number} 页${currentPage!=null?`<small class="cm-meta">页面显示：第 ${e(currentPage)} 页</small>`:''}</th><td><span class="cm-check-state ${status}">${names[status]}</span>${explanation?`<small class="cm-meta cm-gap-text">${e(explanation)}</small>`:''}${record?pageChecks(record):''}</td><td>${capturedAt?date(capturedAt):'未记录'}${location?`<small class="cm-meta">${e(location)}</small>`:''}${record?.actual_keyword?`<small class="cm-meta">搜索词：${e(record.actual_keyword)}</small>`:''}</td><td>${e(counts)}${split?`<small class="cm-meta">${e(split)}</small>`:''}</td><td><div class="cm-page-artifacts">${artifacts}</div></td></tr>`;
    }).join('');
    const metrics=check?`<div class="cm-coverage" aria-label="本次页面覆盖"><div><strong>${check.requested}</strong><span>计划页数</span></div><div><strong>${check.captured.length}</strong><span>已保存截图</span></div><div><strong>${check.passed.length}</strong><span>自动检查通过</span></div><div><strong>${check.failed.length+check.missing.length+check.unknown.length}</strong><span>需要处理</span></div></div>`:'<p class="cm-verification-note">此记录没有完整的逐页检查结果，不能计入已验证覆盖。下方仅展示实际保存的页面记录。</p>';
    const gaps=check?[check.failed.length?`<p class="cm-gap-text"><strong>检查未通过：</strong>${e(pageList(check.failed))}。请查看对应页面的原因和证据。</p>`:'',check.missing.length?`<p class="cm-gap-text"><strong>尚未采到：</strong>${e(pageList(check.missing))}。这些页没有用上次数据补齐。</p>`:'',check.unknown.length?`<p class="cm-gap-text"><strong>待核验：</strong>${e(pageList(check.unknown))}。已存截图，检查结果尚不完整。</p>`:'',check.notApplicable.length?`<p class="cm-verification-note">已确认第 ${Math.max(...check.passed)} 页为结果末页，${e(pageList(check.notApplicable))}不适用，不算漏采。</p>`:''].join(''):'';
    return `<section class="cm-verification"><div class="cm-verification-head"><h3>本次逐页检查</h3>${pill(verificationLabel(run),check?.complete)}</div>${metrics}${gaps}<p class="cm-verification-note">自动检查核对页面、配送地和保存证据。你可以打开当次截图抽查商品；重新打开亚马逊网页会看到当前结果。</p>${rows?`<p class="cm-mobile-hint">左右滑动表格，可查看当次截图和页面摘录。</p><div class="table-wrap"><table class="task-table cm-page-table"><thead><tr><th>目标页</th><th>检查结果</th><th>采集时间 / 页面信息</th><th>商品 / 广告</th><th>当次证据</th></tr></thead><tbody>${rows}</tbody></table></div>`:'<p class="cm-verification-note">这轮没有保存页面记录。</p>'}</section>`;
  }
  function sourceLinks(run) {
    const pages=evidencePages(run);
    if(!hostByMarket[run.marketplace]) return '';
    return pages.map((p,i)=>link(marketUrl(p.actual_url||p.url||p.requested_url,run.marketplace),pages.length===1?'打开亚马逊当前网页':`打开当前网页 · 第 ${p.page??i+1} 页`)).join(' ');
  }
  function resultRow(row,market) {
    const amount=row.display_price??[row.currency,row.price].filter(v=>v!=null).join(' ');
    const tags=[...(row.badges||[]),row.prime===true?'Prime':null,row.bought_past_month].filter(Boolean).join(' · ');
    const image=safeUrl(row.image,h=>/(^|\.)(media-amazon|ssl-images-amazon|images-amazon)\.com$/.test(h));
    const name=link(marketUrl(row.url,market),row.asin)||e(row.asin);
    const small=v=>v==null||v===''?'':`<small class="cm-meta">${e(v)}</small>`;
    return `<tr data-asin="${e(row.asin)}"><td>${e(row.page)} / ${e(row.position??'—')}</td><td>${name}${small(row.title)}${link(image,'查看主图')}</td><td>${e(row.organic_rank??'—')} / ${e(row.sponsored_rank??'—')}</td><td>${e(amount||'—')}${small(row.list_price_text?'划线价 '+row.list_price_text:null)}${small(row.coupon)}</td><td>${e(row.rating_text??row.rating??'—')}${small(row.review_count_text??(row.review_count==null?null:row.review_count+' 条评价'))}</td><td>${e(row.delivery||'—')}${small(tags)}</td></tr>`;
  }
  function snapshotData(run) {
    if(run.status==='failed' && Array.isArray(run.evidence?.results)) {
      const ev=run.evidence;
      return {results:ev.results,pages:ev.completed_pages,requested_pages:ev.requested_pages,failed_page:ev.failed_page};
    }
    return run.data || {};
  }
  function downloadRun(run) {
    const file=new Blob([JSON.stringify(run,null,2)],{type:'application/json;charset=utf-8'});
    const url=URL.createObjectURL(file);
    const a=document.createElement('a');
    a.href=url;a.download=`amazon-${run.marketplace}-${run.id}.json`;
    document.body.append(a);a.click();a.remove();
    setTimeout(()=>URL.revokeObjectURL(url),1000);
  }
  function snapshotTable(data) {
    const pages=Array.from({length:data.pages},(_,i)=>i+1);
    return `<div class="cm-search-results" data-pages="${e(data.pages)}"><div class="cm-snapshot-filters"><label>查看结果页 <select data-cm-result-page><option value="">全部页</option>${pages.map(n=>`<option value="${n}" ${n===1?'selected':''}>第 ${n} 页</option>`).join('')}</select></label><label>查找 ASIN <input type="search" data-cm-asin maxlength="10" placeholder="搜索已采集的全部页"></label></div><span role="status"></span><div class="table-wrap"><table class="task-table"><thead><tr><th>页 / 页内位置</th><th>商品</th><th>自然位 / 广告位</th><th>售价 / 优惠</th><th>评分 / 评价数</th><th>配送 / 商品标签</th></tr></thead><tbody></tbody></table></div></div>`;
  }
  function runHtml(run) {
    const data=snapshotData(run), search=Array.isArray(data.results);
    const facts=search?snapshotTable(data):`<dl class="cm-facts">${Object.entries(data).map(([k,v])=>`<div><dt>${e(fields[k]||k)}</dt><dd>${e(readable(v))}</dd></div>`).join('')}</dl>`;
    const coverage=search?`<p>计划前 ${e(data.requested_pages??run.max_pages??3)} 页 · 实采 ${e(data.pages)} 页 · ${data.results.length} 个结果${run.status==='failed'?' · 部分证据，采集中断':(data.end_reason==='end_of_results'?' · 已到结果末页':'')}</p>`:'';
    const csv=endpoint(productId,`runs/${encodeURIComponent(run.id)}/export.csv`);
    return `<p>${date(run.observed_at)} · ${e(statuses[run.status]||run.status||'')} · ${e([run.value,marketText(run)].filter(Boolean).join(' · '))} · 采集来源 ${e(sourceName(run))}</p>${run.error?`<div class="alert">${e(run.error)}</div>`:''}${coverage}${verificationHtml(run)}<div class="cm-exports"><a class="btn" href="${e(csv)}" download>导出商品和页面检查 CSV</a><button type="button" class="btn" data-export="json">下载快照 JSON</button></div>${facts}<div class="cm-source-links">${sourceLinks(run)}</div>${run.evidence?`<details class="cm-evidence"><summary>查看原始页面记录</summary><div></div></details>`:''}`;
  }
  function bindSnapshot(section,run) {
    section.querySelectorAll('[data-export]').forEach(b=>b.onclick=()=>downloadRun(run));
    const box=section.querySelector('.cm-search-results'), data=snapshotData(run);
    if(box) {
      const select=box.querySelector('[data-cm-result-page]'), input=box.querySelector('[data-cm-asin]');
      function show() {
        const term=input.value.trim().toUpperCase();
        const rows=data.results.filter(x=>(!select.value || x.page===Number(select.value)) && x.asin.includes(term));
        const area=select.value?'第 '+select.value+' 页':`已采集的 ${data.pages} 页`;
        box.querySelector('tbody').innerHTML=rows.map(row=>resultRow(row,run.marketplace)).join('');
        box.querySelector('[role=status]').textContent=rows.length || term.length!==10 ? `${area} · ${rows.length} 个结果` : `${area}内未见该 ASIN`;
      }
      select.onchange=show;
      input.oninput=()=>{if(input.value.trim()) select.value='';show();};
      show();
    }
    const details=section.querySelector('.cm-evidence');
    if(details) details.addEventListener('toggle',()=>{
      if(!details.open || details.querySelector('pre')) return;
      const out=details.querySelector('div'), pages=run.evidence.pages;
      const choice=document.createElement('select'),pre=document.createElement('pre');
      if(Array.isArray(pages) && pages.length>1) {
        choice.setAttribute('aria-label','证据页码');
        pages.forEach((p,i)=>choice.add(new Option(`第 ${i+1} 页记录`,String(i))));
        out.append(choice);
      }
      function display(){pre.textContent=JSON.stringify(Array.isArray(pages)&&pages.length?pages[Number(choice.value)||0]:run.evidence,null,2);}
      out.append(pre);choice.onchange=display;display();
    });
  }
  async function evidence(ids) {
    const pid=productId;
    modal('采集证据','<div id="cmEvidence" class="loading-state">正在读取已保存的证据…</div>','',true);
    const holder=$('#cmEvidence');
    try {
      const entries=await Promise.all(ids.map(id=>api(endpoint(pid,'runs/'+encodeURIComponent(id)))));
      if(!holder.isConnected||!$('#modal').open||productId!==pid) return;
      holder.className='';
      holder.innerHTML=entries.map((r,i)=>`<section class="cm-run">${entries.length>1?`<h3>${i?'本次观测':'上次观测'}</h3>`:''}${runHtml(r)}</section>`).join('');
      holder.querySelectorAll('.cm-run').forEach((section,i)=>bindSnapshot(section,entries[i]));
    } catch(error) {holder.textContent=error.message;}
  }
  document.addEventListener('submit',ev=>{
    if(ev.target.id!=='cmTrendForm') return;
    ev.preventDefault();trend.asin=ev.target.elements.asin.value.trim().toUpperCase();render();
  });
  document.addEventListener('change', ev=>{
    const el=ev.target.closest('[data-cm-filter]');
    if(!el) return;
    if(el.dataset.cmFilter==='days') state.days=Number(el.value);
    else if(el.dataset.cmFilter==='queue') state.reviewState=el.value;
    else state.target=el.value;
    state.offset=0; render();
  });
  document.addEventListener('click', async ev=>{
    const el=ev.target.closest('[data-cm]');
    if(!el) return;
    const action=el.dataset.cm, id=el.dataset.id;
    try {
      switch(action) {
        case 'tab': selectTab(el.dataset.tab);render();break;
        case 'trend-retry': trend.key='';render();break;
        case 'refresh': invalidate();render();break;
        case 'login': await window.processUI.login();break;
        case 'browser-setup': openBrowserSetup();break;
        case 'add': await add();break;
        case 'preset': await add(true);break;
        case 'cancel': closeModal();break;
        case 'prev': state.offset=Math.max(0,state.offset-100);render();break;
        case 'next': state.offset+=100;render();break;
        case 'history': state.target=id;state.tab='runs';state.offset=0;render();break;
        case 'toggle': {
          const data=mode==='demo'?draftData():state.data;
          const target=data.targets.find(t=>t.id===id);
          if(!target) return;
          el.disabled=true;
          if(mode==='demo'){target.active=!target.active;persist();}
          else await api(endpoint(productId,`targets/${encodeURIComponent(id)}`),{method:'PATCH',body:JSON.stringify({active:!target.active})});
          invalidate();render();break;
        }
        case 'audit': await audit(id);break;
        case 'run': await evidence([id]);break;
        case 'compare': {
          const change=state.data.changes.find(c=>c.id===id);
          await evidence([change.previous_run_id,change.run_id].filter(Boolean));break;
        }
        case 'review': review(state.data.changes.find(c=>c.id===id));break;
        case 'task': await openTask(id);break;
      }
    } catch(error) {el.disabled=false;toast(error.message);}
  });
  return {actions,page,invalidate,filters,summary,selectTab};
})();
