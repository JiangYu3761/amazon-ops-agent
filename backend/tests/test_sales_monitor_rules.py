from datetime import date, timedelta
from decimal import Decimal as D
import unittest

from app.sales_monitor_rules import assess, sample_for


class SalesMonitorRulesTests(unittest.TestCase):
    day = date(2026, 9, 21)

    def point(self, units=20, revenue=None, **facts):
        return dict(complete=True, units=D(units), revenue=D(revenue if revenue is not None else units * 10),
                    source='CSV', **{k: D(v) if v is not None else None for k,v in facts.items()})

    def history(self, days=30, **facts):
        return {self.day-timedelta(days=i): self.point(**facts) for i in range(days)}

    def test_same_weekday_precedes_recent_days_and_ignores_partial_history(self):
        series = self.history()
        for i in (7,14,21,28):
            series[self.day-timedelta(days=i)] = self.point(35)
        series[self.day-timedelta(days=14)]['complete'] = False
        result = assess(series,self.day)
        self.assertEqual(result['baseline']['method'],'近四周同星期')
        self.assertEqual(result['baseline']['units'],35)
        self.assertEqual(result['signals'][0]['delta'],-15)
        series[self.day-timedelta(days=21)]['complete'] = False
        self.assertEqual(sample_for(series,self.day)[1],'前七天完整日报')

    def test_missing_partial_and_complete_zero_are_distinct(self):
        series = self.history()
        del series[self.day]
        self.assertIsNone(assess(series,self.day)['units'])
        series[self.day] = {**self.point(0), 'complete':False}
        partial = assess(series,self.day)
        self.assertEqual((partial['status'],partial['signals'],partial['evidence'][0]['module']),('data_gap',[],'imports'))
        series[self.day]['complete'] = True
        self.assertEqual(assess(series,self.day)['signals'][0]['change_pct'],-100)
        self.assertEqual(assess({self.day:self.point(0)},self.day)['status'],'learning')

    def test_one_historical_promotion_does_not_turn_normal_sales_into_a_drop(self):
        series = self.history()
        rare = self.day-timedelta(weeks=1)
        series[rare] = self.point(200)
        report = assess(series,self.day)
        self.assertEqual((report['status'],report['baseline']['units']),('normal',20))
        self.assertEqual(report['baseline']['excluded_days'],[rare.isoformat()])
        series[self.day] = self.point(8)
        self.assertEqual(assess(series,self.day)['signals'][0]['expected'],20)

    def test_growth_revenue_only_and_noise_thresholds(self):
        series = self.history(8)
        series[self.day] = self.point(32)
        self.assertEqual(assess(series,self.day)['signals'][0]['direction'],'up')
        self.assertEqual(assess(series,self.day,percent=100)['status'],'normal')
        series[self.day] = self.point(20,revenue=120)
        result = assess(series,self.day)
        self.assertEqual([s['metric'] for s in result['signals']],['revenue'])
        self.assertEqual(result['evidence'][0]['module'],'finance')
        low = {d:self.point(1) for d in series}
        low[self.day] = self.point(2)
        self.assertEqual(assess(low,self.day)['status'],'normal')
        for i,n in enumerate((0,40,0,40),1):
            series[self.day-timedelta(weeks=i)] = self.point(n)
        series[self.day] = self.point(30)
        self.assertEqual(assess(series,self.day)['status'],'normal')

    def test_three_day_drift_uses_distinct_full_prior_week(self):
        series = {self.day-timedelta(days=i):self.point(8 if i<3 else 10) for i in range(10)}
        result = assess(series,self.day)
        self.assertEqual([s['metric'] for s in result['signals']],['three_day_units'])
        self.assertEqual((result['signals'][0]['actual'],result['signals'][0]['expected']),(24,30))
        series[self.day-timedelta(days=5)]['complete'] = False
        self.assertEqual(assess(series,self.day)['status'],'normal')

    def test_evidence_quantifies_traffic_conversion_and_corresponding_modules(self):
        series = self.history(sessions=100,buy_box=95,ad_clicks=20)
        series[self.day] = self.point(5,sessions=50,buy_box=60,available=0,ad_clicks=4)
        result = assess(series,self.day,[{'label':'优惠排期重合'}],
                        [{'keyword':'test','previous':8,'current':20}])
        evidence = result['evidence']
        self.assertEqual(evidence[0]['module'],'inventory')
        self.assertEqual({e['module'] for e in evidence},{'inventory','shop','listing','ads','ranking','calendar'})
        impacts = {e['label']:e['impact_units'] for e in evidence if e['module']=='listing'}
        self.assertEqual(impacts,{'会话流量变化':-10,'每次会话购买件数变化':-5})
        self.assertEqual(sum(impacts.values()),result['signals'][0]['delta'])
        self.assertEqual(result['missing'],[])
        series[self.day] = self.point(5)
        result = assess(series,self.day)
        self.assertEqual([e['module'] for e in result['evidence']],['review'])
        self.assertIn('完整的 SKU 级 SP 点击报告',result['missing'])
