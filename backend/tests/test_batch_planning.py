"""Business-day boundaries and inventory conservation in the batch projection."""
from datetime import date, timedelta
from fractions import Fraction
import unittest

from pydantic import ValidationError

from app.batch_planning import BatchInputs, calculate_batch_plan


TODAY = date(2026, 11, 30)


def day(offset):
    return TODAY + timedelta(days=offset)


def shipment(ref, quantity, sellable_offset):
    dispatch = day(sellable_offset - 52)
    return dict(reference=ref, units=quantity, planned_ship_date=dispatch,
                shipped_on=dispatch if dispatch <= TODAY else None)


def project(opening=520, inputs=None, rate=10, **policy):
    return calculate_batch_plan('SKU', TODAY, BatchInputs.model_validate(inputs or {}),
                                {'safety_days': 0, 'moq': 1, 'pack_size': 1, **policy},
                                {'_day': TODAY, 'fulfillable': opening, 'inbound': 999}, {}, set(), rate)


class BatchPlanningTests(unittest.TestCase):
    def test_dispatch_receipt_availability_and_isolated_next_delay(self):
        plan = project()
        a, b, c = plan['batches']
        self.assertEqual([r['dispatch'] for r in (a, b, c)], [day(0), day(14), day(28)])
        self.assertEqual((a['receipt'], a['available'], a['slow_available'], a['coverage_end']),
                         (day(45), day(52), day(59), day(65)))
        self.assertEqual((b['available'], a['next_slow_available']), (day(66), day(73)))
        self.assertEqual([r['suggested_units'] for r in (a, b, c)], [140, 140, 140])
        self.assertEqual(a['next_delay_gap'], {'units': 70, 'windows': [
            {'start': day(66), 'end': day(72), 'units': 70}]})
        self.assertEqual(plan['before_first']['units'], 0)

    def test_campaign_override_consumes_carry_then_rounds_once(self):
        row = project(560, {'demand_periods': [dict(start=day(62), end=day(65), daily_units=20)]})['batches'][0]
        self.assertEqual((row['opening'], row['demand'], row['suggested_units']), (40, 180, 140))
        row = project(560, moq=101, pack_size=24, safety_days=2)['batches'][0]
        self.assertEqual((row['safety_units'], row['suggested_units'], row['closing']), (20, 120, 20))
        self.assertEqual(row['next_delay_gap']['units'], 50)

    def test_early_stockout_and_fifo_with_overlapping_batches(self):
        plan = project(90, {'shipments': [shipment('A', 50, 7), shipment('B', 350, 17)]})
        self.assertEqual(plan['before_first'], {'units': 30, 'windows': [
            {'start': day(14), 'end': day(16), 'units': 30}]})
        a = next(lot for lot in plan['lot_coverage'] if lot['reference'] == 'A')
        self.assertEqual((a['first_use'], a['last_use'], a['used']), (day(9), day(13), 50))
        self.assertEqual(plan['batches'][0]['suggested_units'], 140)

    def test_later_supply_cannot_pay_an_earlier_shortage(self):
        row = project(inputs={'shipments': [shipment('bulk', 1000, 60)]})['batches'][0]
        self.assertEqual(row['suggested_units'], 80)
        self.assertEqual(row['closing'], 940)
        self.assertEqual(row['next_delay_gap']['units'], 0)

    def test_registered_next_shipment_is_delayed_only_in_stress(self):
        plan = project(inputs={'shipments': [shipment('B', 140, 66)]})
        a, b, c = plan['batches']
        self.assertEqual([r['suggested_units'] for r in (a, b, c)], [140, 0, 140])
        self.assertEqual(a['next_delay_gap']['units'], 70)
        self.assertEqual(b['next_delay_gap']['units'], 70)

    def test_actual_dates_replace_plans_and_partial_listing_counts_once(self):
        historical = dict(reference='A', units=100, planned_ship_date=day(-62), shipped_on=day(-60),
                          signed_on=day(-10), listings=[
                              dict(day=day(-2), units=12), dict(day=day(-1), units=7),
                              dict(day=TODAY, units=3), dict(day=day(10), units=20, confirmed=False)])
        inputs = BatchInputs(shipments=[historical])
        plan = calculate_batch_plan('A', TODAY, inputs, {'safety_days': 0, 'moq': 1, 'pack_size': 1},
                                    {'_day': day(-2), 'fulfillable': 20, 'inbound': 100},
                                    {day(-1): 10}, {day(-1)}, 10)
        tracked = plan['shipments'][0]
        self.assertEqual((tracked['dispatch'], tracked['receipt'], tracked['normal_available']),
                         (day(-60), day(-10), day(-3)))
        self.assertEqual((tracked['listed_units'], tracked['excluded_units']), (22, 58))
        self.assertEqual(plan['before_first']['units'], 480)  # 520 less 20 opening incl. new receipts and 20 on day 10.
        self.assertEqual(plan['before_first']['windows'][0], dict(start=day(2), end=day(9), units=80))
        # Today's fresh snapshot already contains today's three confirmed units.
        today_plan = project(20, {'shipments': [historical]})
        self.assertEqual(today_plan['before_first'], plan['before_first'])

    def test_overdue_unshipped_and_unsigned_without_confirmed_listing(self):
        unshipped = dict(reference='unshipped', planned_ship_date=day(-1), units=500)
        late = dict(reference='late', planned_ship_date=day(-10), shipped_on=day(-7), units=20)
        plan = project(0, {'shipments': [unshipped, late]})
        self.assertEqual(plan['shipments'][0]['excluded_units'], 500)
        self.assertEqual(plan['shipments'][1]['normal_available'], day(45))
        self.assertEqual(plan['before_first']['units'], 500)

    def test_zero_and_fractional_rates_and_stable_dispatch_phase(self):
        plan = project(0, {'baseline_daily_units': 0, 'first_dispatch': day(-17)}, rate=None)
        self.assertEqual(plan['first_dispatch'], day(11))
        self.assertEqual(plan['batches'][0]['suggested_units'], 0)
        self.assertEqual(project(0, rate=Fraction(1, 7))['batches'][0]['suggested_units'], 2)
        self.assertEqual(project(0, {'baseline_daily_units': '0.5'})['batches'][0]['suggested_units'], 7)
        self.assertEqual(project(5200, moq=1000)['batches'][0]['suggested_units'], 0)

    def test_missing_inputs_keep_dates_and_early_gap_when_computable(self):
        missing = project(rate=None)
        self.assertTrue(missing['missing'])
        self.assertNotIn('suggested_units', missing['batches'][0])
        missing = project(0, safety_days=None)
        self.assertEqual(missing['before_first']['units'], 520)
        self.assertNotIn('suggested_units', missing['batches'][0])

    def test_plan_input_validation(self):
        row = shipment('A', 5, 52)
        invalid = [
            {'shipments': [row, row]},
            {'shipments': [{**row, 'listings': [dict(day=TODAY, units=6)]}]},
            {'shipments': [{**row, 'signed_on': day(-1)}]},
            {'demand_periods': [dict(start=day(1), end=day(5), daily_units=1),
                                dict(start=day(5), end=day(7), daily_units=0)]},
            {'baseline_daily_units': -1}]
        for bad in invalid:
            with self.subTest(bad=bad), self.assertRaises(ValidationError):
                BatchInputs.model_validate(bad)
        with self.assertRaises(ValueError):
            BatchInputs(shipments=[{**row, 'shipped_on': day(1)}]).check_business_date(TODAY)
