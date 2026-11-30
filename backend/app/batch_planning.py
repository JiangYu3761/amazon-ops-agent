"""Daily, single-SKU shipment planning. Dates use the product's business calendar."""
from collections import defaultdict, deque
from datetime import date, timedelta
from decimal import Decimal
from fractions import Fraction
from math import ceil
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, model_validator

DEFAULT_TIMING = {
    'dispatch_interval_days': 14,
    'ship_to_receipt_days': 45,
    'normal_listing_days': 7,
    'slow_listing_days': 14,
}
DAY = timedelta(days=1)
PlanDate = Annotated[date, Field(ge=date(1900, 1, 1), le=date(9900, 12, 31))]
DailyRate = Annotated[Decimal, Field(ge=0, le=1_000_000_000, decimal_places=4)]
PositiveUnits = Annotated[int, Field(strict=True, gt=0, le=1_000_000_000)]


class PlanModel(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)


class Listing(PlanModel):
    day: PlanDate
    units: PositiveUnits
    confirmed: bool = True


class Shipment(PlanModel):
    reference: str = Field(min_length=1, max_length=100)
    units: PositiveUnits
    planned_ship_date: PlanDate
    shipped_on: PlanDate | None = None
    signed_on: PlanDate | None = None
    listings: list[Listing] = Field(default_factory=list, max_length=100)

    @model_validator(mode='after')
    def check_milestones(self):
        if self.signed_on and (not self.shipped_on or self.signed_on < self.shipped_on):
            raise ValueError('实际签收需要实际发货日期，且不能早于发货')
        earliest = self.signed_on or self.shipped_on or self.planned_ship_date
        if any(row.day < earliest for row in self.listings):
            raise ValueError('上架日期早于已登记的物流节点')
        if sum(row.units for row in self.listings) > self.units:
            raise ValueError('分次上架合计超过批次数量')
        return self


class DemandPeriod(PlanModel):
    start: PlanDate
    end: PlanDate
    daily_units: DailyRate


class BatchInputs(PlanModel):
    first_dispatch: PlanDate | None = None
    baseline_daily_units: DailyRate | None = None
    shipments: list[Shipment] = Field(default_factory=list, max_length=200)
    demand_periods: list[DemandPeriod] = Field(default_factory=list, max_length=200)

    @model_validator(mode='after')
    def check_unique_inputs(self):
        if len({s.reference for s in self.shipments}) != len(self.shipments):
            raise ValueError('同一 SKU 内批次号必须唯一')
        previous_end = None
        for row in sorted(self.demand_periods, key=lambda item: item.start):
            if row.start > row.end or (previous_end and row.start <= previous_end):
                raise ValueError('销量区间须按起止日期填写，区间不能重叠')
            previous_end = row.end
        return self

    def check_business_date(self, today):
        if self.first_dispatch and self.first_dispatch > today + 366 * DAY:
            raise ValueError('首个发货日超出未来一年的计划范围')
        for shipment in self.shipments:
            actual = [shipment.shipped_on, shipment.signed_on]
            actual.extend(row.day for row in shipment.listings if row.confirmed)
            if any(day and day > today for day in actual):
                raise ValueError('实际发货、签收和已确认上架日期不能晚于当前业务日')


def dates(start, stop):
    """The stop date belongs to the next batch."""
    for offset in range((stop - start).days):
        yield start + offset * DAY


def number(value):
    if value is None:
        return None
    return int(value) if value == int(value) else round(float(value), 6)


def shipment_calendar(shipments, today, snapshot_day, timing):
    """Split dated releases from the unlisted remainder, preserving batch identity."""
    arrivals = defaultdict(list)
    actual_after_snapshot = defaultdict(int)
    tracked = []
    for shipment in shipments:
        dispatch = shipment.shipped_on or shipment.planned_ship_date
        receipt = shipment.signed_on or dispatch + timing['ship_to_receipt_days'] * DAY
        normal = receipt + timing['normal_listing_days'] * DAY
        slow = receipt + timing['slow_listing_days'] * DAY
        pending_dispatch = not shipment.shipped_on and dispatch < today
        overdue = 0
        releases = [(part.day, part.units, part.confirmed) for part in shipment.listings]
        remainder = shipment.units - sum(units for _, units, _ in releases)
        if remainder:
            releases.append((normal, remainder, False))
        for day, units, actual in releases:
            if actual and day <= today:
                if snapshot_day and snapshot_day < day < today:
                    actual_after_snapshot[day] += units
                if day == today and snapshot_day != today:
                    arrivals[day].append((shipment.reference, units, None))
            elif pending_dispatch or day < today:
                overdue += units
            else:
                arrivals[day].append((shipment.reference, units, shipment.planned_ship_date))
        tracked.append(dict(reference=shipment.reference, units=shipment.units, dispatch=dispatch,
                            receipt=receipt, shipped=bool(shipment.shipped_on), signed=bool(shipment.signed_on),
                            normal_available=normal, slow_available=slow,
                            listed_units=sum(row.units for row in shipment.listings if row.confirmed),
                            excluded_units=overdue))
    return arrivals, actual_after_snapshot, tracked


def add_gap(windows, day, units):
    if windows and windows[-1]['end'] + DAY == day:
        windows[-1]['end'] = day
        windows[-1]['units'] += units
    else:
        windows.append(dict(start=day, end=day, units=units))


def simulate(start, stop, balance, supply, demand):
    gaps = []
    for day in dates(start, stop):
        balance += supply.get(day, 0) - demand[day]
        if balance < 0:
            add_gap(gaps, day, -balance)
            balance = 0  # Unserved retail sales are lost on that day.
    return balance, gaps


def gap_summary(gaps):
    return dict(units=number(sum(g['units'] for g in gaps)),
                windows=[{**g, 'units': number(g['units'])} for g in gaps])


def order_for_window(start, stop, opening, supply, demand, safety_days, moq, pack):
    # Cover every prefix: a large late arrival cannot offset an earlier shortage.
    balance = opening
    minimum = opening
    for day in dates(start, stop):
        balance += supply.get(day, 0) - demand[day]
        minimum = min(minimum, balance)
    reserve = sum(demand[d] for d in dates(stop, stop + safety_days * DAY))
    net = max(0, -minimum, reserve - balance)
    quantity = ceil(Fraction(max(net, moq)) / pack) * pack if net else 0
    return quantity, reserve, balance + quantity


def coverage_by_lot(start, stop, opening, arrivals, recommendations, demand):
    """FIFO by availability date. Report projected use, separate from target dates."""
    lots = deque()
    coverage = {}

    def receive(key, units):
        if units:
            lots.append([key, units])
            coverage.setdefault(key, dict(first_use=None, last_use=None, supplied=0, used=0))
            coverage[key]['supplied'] += units

    receive(('opening', ''), opening)
    for day in dates(start, stop):
        for ref, quantity, _ in arrivals.get(day, []):
            receive(('shipment', ref), quantity)
        if day in recommendations:
            receive(('suggestion', day.isoformat()), recommendations[day])
        remaining = demand[day]
        while remaining and lots:
            key, quantity = lots[0]
            take = min(quantity, remaining)
            item = coverage[key]
            item['first_use'] = item['first_use'] or day
            item['last_use'] = day
            item['used'] += take
            remaining -= take
            lots[0][1] -= take
            if not lots[0][1]:
                lots.popleft()
    return [dict(kind=kind, reference=ref, first_use=item['first_use'], last_use=item['last_use'],
                 used=number(item['used']), remaining=number(item['supplied'] - item['used']))
            for (kind, ref), item in coverage.items()]


def calculate_batch_plan(sku, today, inputs, policy, snapshot, sales_by_day, complete_days,
                         historical_rate, stock_problem=''):
    timing = {key: policy.get(key, default) for key, default in DEFAULT_TIMING.items()}
    interval = timing['dispatch_interval_days']
    anchor = inputs.first_dispatch or today
    first = anchor if anchor >= today else today + ((anchor - today).days % interval) * DAY
    lead = timing['ship_to_receipt_days']
    normal = timing['normal_listing_days']
    delay = timing['slow_listing_days'] - normal
    rows = []
    for i in range(3):
        dispatch = first + i * interval * DAY
        receipt = dispatch + lead * DAY
        available = receipt + normal * DAY
        stop = available + interval * DAY
        rows.append(dict(dispatch=dispatch, receipt=receipt, available=available,
                         slow_available=available + delay * DAY, coverage_start=available,
                         coverage_end=stop - DAY, next_slow_available=stop + delay * DAY))

    snapshot_day = snapshot['_day'] if snapshot else None
    arrivals, recent_listings, tracked = shipment_calendar(inputs.shipments, today, snapshot_day, timing)
    rate = Fraction(inputs.baseline_daily_units) if inputs.baseline_daily_units is not None else historical_rate
    missing = []
    if rate is None:
        missing.append('需要完整销售日或手工填写的基准日销量')
    if stock_problem:
        missing.append(stock_problem)
    elif not snapshot:
        missing.append('缺少当前 SKU 的库存快照')
    safety = policy.get('safety_days')
    if snapshot_day and not stock_problem and any(day not in complete_days for day in dates(snapshot_day + DAY, today)):
        missing.append('快照之后的销售日未确认完整，请更新库存快照或销售数据')
    result = dict(sku=sku, timing=timing, as_of=today, snapshot_date=snapshot_day, first_dispatch=first,
                  anchored=bool(inputs.first_dispatch), daily_units=number(rate),
                  demand_source='手工预测' if inputs.baseline_daily_units is not None else '完整销售日均速',
                  snapshot_inbound=int(snapshot['inbound']) if snapshot else None,
                  missing=missing, batches=rows, shipments=tracked)
    if rate is None:
        return result
    horizon = rows[-1]['coverage_end'] + DAY
    demand_stop = horizon + max(safety or 0, delay) * DAY
    demand = dict.fromkeys(dates(today, demand_stop), rate)
    for period in inputs.demand_periods:
        for day in dates(max(today, period.start), min(demand_stop, period.end + DAY)):
            demand[day] = Fraction(period.daily_units)
    for row in rows:
        row['demand'] = number(sum(demand[d] for d in dates(row['available'], row['coverage_end'] + DAY)))
    if missing:
        return result

    # A historical snapshot is the last known closing balance. A current-day
    # snapshot already includes confirmed listings through its business date.
    opening = int(snapshot['fulfillable'])
    for day in dates(snapshot_day + DAY, today):
        opening = max(0, opening + recent_listings[day] - sales_by_day.get(day, 0))
    supply = {day: sum(units for _, units, _ in lots) for day, lots in arrivals.items()}
    balance, early_gaps = simulate(today, rows[0]['available'], opening, supply, demand)
    result['before_first'] = gap_summary(early_gaps)
    rows[0]['opening'] = number(balance)
    if safety is None:
        missing.append('请在计算参数中设置安全库存天数，无需预留时填 0')
        return result
    recommendations = {}
    for row in rows:
        start, stop = row['available'], row['coverage_end'] + DAY
        qty, reserve, closing = order_for_window(start, stop, balance, supply, demand, safety,
                                                 policy['moq'], policy['pack_size'])
        row.update(opening=number(balance), safety_units=number(reserve), suggested_units=qty, closing=number(closing))
        recommendations[start] = qty
        balance = closing

        # Hold earlier recommendations fixed. Stress ONLY the next dispatch,
        # including any registered portions of that dispatch still awaiting listing.
        stressed = dict(supply)
        next_dispatch = row['dispatch'] + interval * DAY
        for day, lots in arrivals.items():
            moved = sum(units for _, units, slot in lots if slot == next_dispatch)
            if moved:
                stressed[day] -= moved
                stressed[day + delay * DAY] = stressed.get(day + delay * DAY, 0) + moved
        for day, planned in recommendations.items():
            stressed[day] = stressed.get(day, 0) + planned
        at_stop, _ = simulate(today, stop, opening, stressed, demand)
        _, late_gaps = simulate(stop, stop + delay * DAY, at_stop, stressed, demand)
        row['next_delay_gap'] = gap_summary(late_gaps)
    result['lot_coverage'] = coverage_by_lot(today, horizon, opening, arrivals, recommendations, demand)
    return result
