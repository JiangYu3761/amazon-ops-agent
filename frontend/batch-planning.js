/* Business dates and quantities come from the same server projection used by the Agent. */
window.batchPlanningUI = (() => {
  const esc = value => String(value ?? '').replace(/[&<>"']/g, c => (
    {'&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;'}[c]
  ));
  const units = value => value == null ? '—' : Number(value).toLocaleString('zh-CN', {maximumFractionDigits: 2});
  const span = (a, b) => a === b ? esc(a) : esc(a) + ' 至 ' + esc(b);
  const rangeList = gap => (gap?.windows || []).map(w => span(w.start, w.end) + ' 缺 ' + units(w.units) + ' 件').join('，');
  const td = value => '<td>' + value + '</td>';
  function table(headings, rows) {
    return '<div class="table-wrap"><table class="task-table batch-table"><thead><tr>' +
      headings.map(h => '<th scope="col">' + h + '</th>').join('') +
      '</tr></thead><tbody>' + rows.map(row => '<tr>' + row.map(td).join('') + '</tr>').join('') +
      '</tbody></table></div>';
  }

  function skuPlan(plan, editable) {
    const knownRows = plan.shipments.map(s => [esc(s.reference), units(s.units), esc(s.dispatch) + (s.shipped ? ' · 实际' : ' · 计划'),
      esc(s.receipt) + (s.signed ? ' · 已签收' : ' · 预计'),
      esc(s.normal_available) + '<small>偏慢 ' + esc(s.slow_available) + '</small>', units(s.listed_units), units(s.excluded_units)]);
    const fifoRows = (plan.lot_coverage || []).map(lot => [
      lot.kind === 'opening' ? '期初可售' : (lot.kind === 'suggestion' ? '建议批 · 可售日 ' : '') + esc(lot.reference),
      esc(lot.first_use || '—'), esc(lot.last_use || '—'), units(lot.used), units(lot.remaining)
    ]);
    const batches = plan.batches.map(b => [
      esc(b.dispatch), esc(b.receipt), esc(b.available) + '<small>偏慢 ' + esc(b.slow_available) + '</small>',
      span(b.coverage_start, b.coverage_end), units(b.opening), units(b.demand), units(b.suggested_units),
      units(b.next_delay_gap?.units) + (b.next_delay_gap?.units ? '<small>' + rangeList(b.next_delay_gap) + '</small>' : '')
    ]);
    const timing = plan.timing;
    return '<article class="batch-sku"><header><div><h4>' + esc(plan.sku) + '</h4><p>' +
      esc(plan.demand_source) + ' ' + units(plan.daily_units) + ' 件/天 · 库存快照 ' +
      esc(plan.snapshot_date || '待补') + '</p></div><button type="button" class="btn" data-an="batch-plan" data-sku="' +
      esc(plan.sku) + '">' + (editable ? '编辑批次与销量' : '查看批次与销量') + '</button></header>' +
      (!plan.anchored ? '<p>当前从今天试算。保存首个计划发货日后，后续批次按固定节奏滚动。</p>' : '') +
      (plan.missing.length ? '<p role="status" class="batch-warning">' + plan.missing.map(esc).join('。') + '</p>' : '') +
      (plan.before_first ? '<p class="' + (plan.before_first.units ? 'batch-warning' : '') + '">首批可售前缺口 ' +
        units(plan.before_first.units) + ' 件' + (plan.before_first.units ? ' · ' + rangeList(plan.before_first) : '') + '</p>' : '') +
      table(['发货日','预计签收','预计可售','计划覆盖','期初余货（件）','需求（件）','建议新增发货（件）','下批偏慢缺口（件）'], batches) +
      '<p>每 ' + timing.dispatch_interval_days + ' 天发货，运输 ' + timing.ship_to_receipt_days + ' 天；签收后正常 ' +
      timing.normal_listing_days + ' 天、偏慢 ' + timing.slow_listing_days + ' 天上架。快照在途 ' +
      units(plan.snapshot_inbound) + ' 件。预计新增可售量取自已登记批次，快照在途总量单列。</p>' +
      (knownRows.length ? '<details><summary>已登记批次（' + knownRows.length + '）</summary>' +
        table(['批次','总件数','发货日','签收日（实绩优先）','常规预计可售','已确认上架','逾期未确认、暂不计入（件）'], knownRows) + '</details>' : '') +
      (fifoRows.length ? '<details><summary>各批预计从哪天开始销售</summary>' +
        table(['库存来源','首次供销','末次供销（本预测期内）','覆盖销量（件）','期末余量（件）'], fifoRows) +
        '<p>按先可售先用分配；同日先使用已登记批次，再使用建议新增的货。</p></details>' : '') + '</article>';
  }

  function render(plans, editable) {
    let content;
    if (!plans) content = '<p>将业务截止日设为今天，可按最新库存查看批次计划。</p>';
    else if (!plans.length) content = '<p>先为产品关联 SKU 或导入该 SKU 的库存快照。</p>';
    else content = plans.map(p => skuPlan(p, editable)).join('');
    return '<section class="batch-plans"><h3>分批备货计划</h3>' + content + '</section>';
  }

  const add = (action, text) => '<button type="button" class="btn" data-batch-edit="' + action + '">' + text + '</button>';
  const remove = label => add('remove', '移除' + label);
  function field(label, name, type, value, attrs = '') {
    return '<label class="field">' + label + '<input name="' + name + '" type="' + type + '" value="' +
      esc(value) + '" ' + attrs + '></label>';
  }
  function listingRow(row = {}) {
    return '<div class="batch-line" data-row="listing">' + field('上架日', 'day', 'date', row.day, 'required') +
      field('件数', 'units', 'number', row.units, 'min="1" step="1" required') +
      '<label class="field">上架状态<select name="confirmed"><option value="false">预计</option><option value="true"' +
      (row.confirmed ? ' selected' : '') + '>已确认</option></select></label>' + remove('上架记录') + '</div>';
  }
  function shipmentRow(row = {}) {
    return '<section class="batch-block" data-row="shipment"><div class="an-form-grid">' +
      field('批次号', 'reference', 'text', row.reference, 'maxlength="100" required') +
      field('整批件数', 'units', 'number', row.units, 'min="1" step="1" required') +
      field('计划发货日', 'planned_ship_date', 'date', row.planned_ship_date, 'required') +
      field('实际发货日', 'shipped_on', 'date', row.shipped_on) +
      field('实际签收日', 'signed_on', 'date', row.signed_on) + '</div>' +
      '<div data-list="listing">' + (row.listings || []).map(listingRow).join('') + '</div>' +
      '<div class="batch-controls">' + add('listing', '登记分次上架') + remove('批次') + '</div></section>';
  }
  function demandRow(row = {}) {
    return '<div class="batch-line" data-row="demand">' + field('开始日', 'start', 'date', row.start, 'required') +
      field('结束日（含）', 'end', 'date', row.end, 'required') +
      field('预计件数/天', 'daily_units', 'number', row.daily_units, 'min="0" step="0.0001" required') + remove('区间') + '</div>';
  }

  function readValue(row, name) {
    const input = row.querySelector('[name="' + name + '"]');
    if (input.value === '') return null;
    return input.type === 'number' ? Number(input.value) : input.value;
  }
  function readFields(row, names) {
    return Object.fromEntries(names.map(name => [name, readValue(row, name)]));
  }

  async function edit(product, sku, currentDay, editable, dialog, refresh, notify) {
    const path = '/api/products/' + encodeURIComponent(product) + '/analytics/batch-plan?sku=' + encodeURIComponent(sku);
    const {inputs, version} = await api(path);
    const id = 'batchPlanForm';
    const body = '<form id="' + id + '"><fieldset ' + (editable ? '' : 'disabled') + '><div class="an-form-grid">' +
      field('首个计划发货日', 'first_dispatch', 'date', inputs.first_dispatch || currentDay, 'required') +
      field('手工基准日销量（留空用历史均速）', 'baseline_daily_units', 'number', inputs.baseline_daily_units, 'min="0" step="0.0001"') +
      '</div><h3>已排货批次</h3><p>录入已确定数量的货。实际发货和签收优先；可逐次登记上架日期和数量，剩余件数按签收及上架时效估算。与库存快照同日已确认上架的件数视为已包含在快照内。</p>' +
      '<div data-list="shipment">' + inputs.shipments.map(shipmentRow).join('') + '</div>' + add('shipment', '添加批次') +
      '<h3>指定日期的销量预测</h3><p>活动或旺季可单独填写每日件数，覆盖所选区间的基准日销量。</p><div data-list="demand">' +
      inputs.demand_periods.map(demandRow).join('') + '</div>' + add('demand', '添加销量区间') +
      '</fieldset><div class="an-form-error" role="alert"></div></form>';
    const element = dialog('batchPlanDialog', '批次与销量 · ' + sku, body, '<button class="btn" data-an="close-dialog">关闭</button>' +
      (editable ? '<button class="btn primary" type="submit" form="' + id + '">保存并重算</button>' : ''));
    const form = element.querySelector('form');
    if (!editable) return;
    form.addEventListener('click', event => {
      const button = event.target.closest('[data-batch-edit]');
      if (!button) return;
      const action = button.dataset.batchEdit;
      if (action === 'remove') { button.closest('[data-row]').remove(); return; }
      const scope = action === 'listing' ? button.closest('[data-row="shipment"]') : form;
      const target = scope.querySelector('[data-list="' + action + '"]');
      target.insertAdjacentHTML('beforeend', {shipment: shipmentRow, listing: listingRow, demand: demandRow}[action]());
      target.lastElementChild.querySelector('input').focus();
    });
    form.addEventListener('submit', async event => {
      event.preventDefault();
      if (!form.reportValidity()) return;
      const values = readFields(form, ['first_dispatch', 'baseline_daily_units']);
      values.shipments = Array.from(form.querySelectorAll('[data-row="shipment"]'), row => ({
        ...readFields(row, ['reference', 'units', 'planned_ship_date', 'shipped_on', 'signed_on']),
        listings: Array.from(row.querySelectorAll('[data-row="listing"]'), part => ({
          ...readFields(part, ['day', 'units']), confirmed: readValue(part, 'confirmed') === 'true'
        }))
      }));
      values.demand_periods = Array.from(form.querySelectorAll('[data-row="demand"]'), row => readFields(row, ['start', 'end', 'daily_units']));
      const submit = element.querySelector('[type="submit"]');
      if (submit.disabled) return;
      submit.disabled = true;
      try {
        await api(path, {method: 'PUT', body: JSON.stringify({expected_version: version, inputs: values})});
        element.close();
        await refresh();
        notify('批次与销量计划已保存');
      } catch (error) {
        form.querySelector('.an-form-error').textContent = error.message;
        submit.disabled = false;
      }
    });
  }

  return {render, edit};
})();
