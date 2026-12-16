"""Offline tests for the URDB timing parser + generation-overlay merge (no network,
no api_key -- a small synthetic URDB-shaped fixture stands in for a real fetch)."""
import json, os, sys, unittest
from unittest import mock
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
from solar_follower.common.urdb_plan import (
    parse_urdb_timing, apply_generation_overlay, build_rateplan_json, _collapse_hours,
    search_urdb_rates, format_search_results,
    _bulk_record_to_urdb_shape, search_bulk, fetch_bulk_rate,
)

# Two periods: 0 = on-peak ($0.50, hours 17-20), 1 = off-peak ($0.20, everywhere else).
# Winter (Nov-Apr, wraps year-end) has NO peak period at all (flat 1 all day/all week).
# Summer (May-Oct) has weekday peak 17-20 (period 0) and a distinct WEEKEND shoulder
# (period 2, $0.30) at 18-19 -- exercises the 3-way on/mid/off labeling and the day-type
# separation path (weekday and weekend schedules differ).
_OFFPEAK = [1] * 17 + [0] * 3 + [1] * 4          # summer weekday: 17-20 -> period 0
_WEEKEND_MID = [1] * 18 + [2] * 1 + [1] * 5      # summer weekend: 18-19 -> period 2
_FLAT = [1] * 24                                  # winter: all period 1

def _months(*, jun_sep_wk, jun_sep_we):
    wk = [_FLAT] * 4 + [jun_sep_wk] * 6 + [_FLAT] * 2   # Jan-Apr, May-Oct, Nov-Dec
    we = [_FLAT] * 4 + [jun_sep_we] * 6 + [_FLAT] * 2
    return wk, we

FIXTURE = {
    "name": "Test TOU Plan", "utility": "Test Utility",
    "energyratestructure": [
        [{"rate": 0.50}],                 # period 0: on-peak
        [{"rate": 0.20}],                 # period 1: off-peak
        [{"rate": 0.30}],                 # period 2: weekend mid-peak
    ],
}
FIXTURE["energyweekdayschedule"], FIXTURE["energyweekendschedule"] = _months(
    jun_sep_wk=_OFFPEAK, jun_sep_we=_WEEKEND_MID)


class TestCollapseHours(unittest.TestCase):
    def test_simple_run(self):
        self.assertEqual(_collapse_hours([1] * 17 + [0] * 3 + [1] * 4),
                         [(0, 17, 1), (17, 20, 0), (20, 24, 1)])

    def test_flat_day(self):
        self.assertEqual(_collapse_hours([1] * 24), [(0, 24, 1)])


class TestParseUrdbTiming(unittest.TestCase):
    def setUp(self):
        self.seasons = parse_urdb_timing(FIXTURE)

    def test_two_seasons_detected_with_wrap(self):
        # Jan-Apr + Nov-Dec (identical, flat) should merge into ONE wrapped winter
        # season, distinct from the May-Oct summer season.
        names = {s["name"] for s in self.seasons}
        self.assertEqual(len(self.seasons), 2)
        self.assertTrue(names)

    def test_winter_is_flat_offpeak_all_day(self):
        winter = next(s for s in self.seasons if s["from"] == "11-01")
        self.assertEqual(winter["to"], "04-30")
        self.assertEqual(len(winter["windows"]), 1)
        w = winter["windows"][0]
        self.assertEqual((w["start_h"], w["end_h"], w["days"], w["peak"]),
                         (0, 24, "all", False))

    def test_summer_weekday_peak_window(self):
        summer = next(s for s in self.seasons if s["from"] == "05-01")
        wk_peak = next(w for w in summer["windows"]
                       if w["days"] in ("weekday",) and w["start_h"] == 17)
        self.assertEqual(wk_peak["label"], "on-peak")
        self.assertTrue(wk_peak["peak"])
        self.assertAlmostEqual(wk_peak["price"], 0.50, places=4)

    def test_summer_weekend_kept_separate_and_still_peak(self):
        # the weekend shoulder window is priced between the peak and off-peak tiers, so it
        # stays a separate "weekend" window and must still be labeled peak=True
        # (it's the middle-priced tier, not the season's cheapest).
        summer = next(s for s in self.seasons if s["from"] == "05-01")
        we = next(w for w in summer["windows"]
                  if w["days"] == "weekend" and w["label"] == "mid-peak")
        self.assertEqual(we["start_h"], 18)
        self.assertEqual(we["label"], "mid-peak")
        self.assertTrue(we["peak"])
        self.assertAlmostEqual(we["price"], 0.30, places=4)

    def test_summer_offpeak_windows_are_not_peak_and_follow_the_day_type(self):
        # The weekend shoulder splits the weekend hours differently from the weekday
        # hours, so the off-peak windows stay separate per day-type instead of merging.
        summer = next(s for s in self.seasons if s["from"] == "05-01")
        offpeak_wins = [w for w in summer["windows"] if w["label"] == "off-peak"]
        self.assertTrue(all(w["days"] in ("weekday", "weekend") for w in offpeak_wins))
        self.assertTrue(all(w["peak"] is False for w in offpeak_wins))

    def test_tiered_rate_uses_tier_zero(self):
        fixture = dict(FIXTURE)
        fixture["energyratestructure"] = [
            [{"rate": 0.50}, {"rate": 0.90}],  # 2 tiers on period 0
            [{"rate": 0.20}], [{"rate": 0.30}],
        ]
        seasons = parse_urdb_timing(fixture)
        summer = next(s for s in seasons if s["from"] == "05-01")
        wk_peak = next(w for w in summer["windows"]
                       if w["days"] == "weekday" and w["label"] == "on-peak")
        self.assertAlmostEqual(wk_peak["price"], 0.50, places=4)   # tier 0, not 0.90

    def test_missing_structure_raises(self):
        with self.assertRaises(ValueError):
            parse_urdb_timing({"energyweekdayschedule": [], "energyweekendschedule": []})


class TestGenerationOverlay(unittest.TestCase):
    def setUp(self):
        self.seasons = parse_urdb_timing(FIXTURE)

    def test_no_overlay_is_noop(self):
        self.assertEqual(apply_generation_overlay(self.seasons, None), self.seasons)
        self.assertEqual(apply_generation_overlay(self.seasons, {}), self.seasons)

    def test_flat_overlay_applies_to_all_matching_labels(self):
        overlay = {"by_label": {"on-peak": 0.10, "off-peak": 0.02}}
        out = apply_generation_overlay(self.seasons, overlay)
        winter = next(s for s in out if s["from"] == "11-01")
        self.assertAlmostEqual(winter["windows"][0]["price"], 0.20 + 0.02, places=4)

    def test_weekday_weekend_split_overlay(self):
        # This is the retail-choice case: same label ("on-peak" priced window on weekdays vs the
        # cheaper "mid-peak" weekend window) gets a DIFFERENT generation adder per day-type.
        overlay = {"by_label": {"on-peak": {"weekday": 0.10, "weekend": 0.05},
                                "mid-peak": 0.05, "off-peak": 0.02}}
        out = apply_generation_overlay(self.seasons, overlay)
        summer = next(s for s in out if s["from"] == "05-01")
        wk = next(w for w in summer["windows"]
                  if w["days"] == "weekday" and w["label"] == "on-peak")
        we = next(w for w in summer["windows"]
                  if w["days"] == "weekend" and w["label"] == "mid-peak")
        self.assertAlmostEqual(wk["price"], 0.50 + 0.10, places=4)
        self.assertAlmostEqual(we["price"], 0.30 + 0.05, places=4)

    def test_unlisted_label_untouched(self):
        overlay = {"by_label": {"on-peak": 0.10}}   # off-peak/mid-peak absent
        out = apply_generation_overlay(self.seasons, overlay)
        winter = next(s for s in out if s["from"] == "11-01")
        self.assertAlmostEqual(winter["windows"][0]["price"], 0.20, places=4)


class TestBuildRateplanJson(unittest.TestCase):
    def test_meta_fields_and_defaults(self):
        seasons = parse_urdb_timing(FIXTURE)
        plan = build_rateplan_json(seasons, {"name": "My Plan", "fixed_daily": 0.5})
        self.assertEqual(plan["name"], "My Plan")
        self.assertEqual(plan["fixed_daily"], 0.5)
        self.assertEqual(plan["nbc_per_kwh"], 0.0)          # default when absent
        self.assertEqual(plan["nem"], {"version": "net_billing"})    # default when absent
        self.assertEqual(plan["seasons"], seasons)

    def test_stray_comment_keys_ignored(self):
        seasons = parse_urdb_timing(FIXTURE)
        plan = build_rateplan_json(seasons, {"_comment": "ignore me", "name": "X"})
        self.assertEqual(plan["name"], "X")
        self.assertNotIn("_comment", plan)


def _fake_urlopen(payload: dict):
    """A urllib.request.urlopen(...) context manager stand-in returning `payload` as JSON."""
    cm = mock.MagicMock()
    cm.__enter__.return_value = mock.Mock(read=lambda: json.dumps(payload).encode())
    return cm


class TestSearchUrdbRates(unittest.TestCase):
    def test_requires_utility_or_address(self):
        with self.assertRaises(ValueError):
            search_urdb_rates("KEY")

    def test_search_by_utility_returns_items(self):
        items = [{"label": "abc123", "utility": "Example Utility", "name": "Example TOU",
                 "approved": True, "enddate": None}]
        with mock.patch("solar_follower.common.urdb_plan.urllib.request.urlopen",
                       return_value=_fake_urlopen({"items": items})) as m:
            out = search_urdb_rates("KEY", utility="Example Utility")
        self.assertEqual(out, items)
        called_url = m.call_args[0][0]
        self.assertIn("ratesforutility=Example", called_url)
        self.assertIn("sector=Residential", called_url)   # default

    def test_search_by_address_passes_through(self):
        with mock.patch("solar_follower.common.urdb_plan.urllib.request.urlopen",
                       return_value=_fake_urlopen({"items": []})) as m:
            search_urdb_rates("KEY", address="00000")
        self.assertIn("address=00000", m.call_args[0][0])

    def test_no_items_returns_empty_list(self):
        with mock.patch("solar_follower.common.urdb_plan.urllib.request.urlopen",
                       return_value=_fake_urlopen({})):
            self.assertEqual(search_urdb_rates("KEY", utility="X"), [])


class TestFormatSearchResults(unittest.TestCase):
    def test_empty_gives_actionable_hint(self):
        msg = format_search_results([])
        self.assertIn("utility name", msg)
        self.assertIn("--rate-name", msg)

    def test_lists_rate_id_and_status(self):
        items = [{"label": "abc123", "utility": "Example Utility", "name": "Example TOU",
                 "approved": True, "enddate": None, "is_default": False},
                 {"label": "old456", "utility": "Example Utility", "name": "Old Plan",
                 "enddate": "2020-01-01"}]
        msg = format_search_results(items)
        self.assertIn("--rate-id abc123", msg)
        self.assertIn("current", msg)
        self.assertIn("--rate-id old456", msg)
        self.assertIn("ended 2020-01-01", msg)

    def test_flags_utility_default_rate(self):
        items = [{"label": "d1", "utility": "Example Utility", "name": "Default Residential",
                 "is_default": True}]
        self.assertIn("default", format_search_results(items).lower())


BULK_RECORD = {  # shape of a record in the bulk usurdb.json.gz export
    "_id": {"$oid": "000000000000000000000001"},
    "rateName": "Example TOU", "utilityName": "Example Utility Co",
    "sector": "Residential", "approved": False,
    "energyRateStrux": [
        {"energyRateTiers": [{"unit": "kWh", "rate": 0.50}]},
        {"energyRateTiers": [{"unit": "kWh", "rate": 0.20}]},
    ],
    "energyWeekdaySched": [[1] * 16 + [0] * 5 + [1] * 3] * 12,
    "energyWeekendSched": [[1] * 24] * 12,
}


class TestBulkRecordNormalization(unittest.TestCase):
    def test_normalizes_id_and_field_names(self):
        norm = _bulk_record_to_urdb_shape(BULK_RECORD)
        self.assertEqual(norm["label"], "000000000000000000000001")
        self.assertEqual(norm["name"], "Example TOU")
        self.assertEqual(norm["utility"], "Example Utility Co")

    def test_unwraps_energy_rate_tiers(self):
        norm = _bulk_record_to_urdb_shape(BULK_RECORD)
        self.assertEqual(norm["energyratestructure"],
                         [[{"unit": "kWh", "rate": 0.50}],
                          [{"unit": "kWh", "rate": 0.20}]])

    def test_result_is_directly_parseable(self):
        # the whole point: a bulk record, once normalized, works with the SAME
        # parse_urdb_timing() used for the live API -- no separate parser needed.
        norm = _bulk_record_to_urdb_shape(BULK_RECORD)
        seasons = parse_urdb_timing(norm)
        wk_peak = next(w for w in seasons[0]["windows"] if w["label"] == "on-peak")
        self.assertAlmostEqual(wk_peak["price"], 0.50, places=4)

    def test_missing_oid_falls_back_to_plain_value(self):
        rec = dict(BULK_RECORD, _id="plainstringid")
        self.assertEqual(_bulk_record_to_urdb_shape(rec)["label"], "plainstringid")


class TestSearchAndFetchBulk(unittest.TestCase):
    def setUp(self):
        other = dict(BULK_RECORD, _id={"$oid": "other111"}, rateName="Example Flat",
                    utilityName="Example Utility Co")
        commercial = dict(BULK_RECORD, _id={"$oid": "comm222"}, sector="Commercial")
        self.records = [_bulk_record_to_urdb_shape(r)
                        for r in (BULK_RECORD, other, commercial)]

    def test_filters_by_utility_substring_case_insensitive(self):
        out = search_bulk(self.records, utility="example utility")
        self.assertEqual(len(out), 2)   # excludes the Commercial-sector one

    def test_filters_by_sector(self):
        out = search_bulk(self.records, utility="Example", sector="Commercial")
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["label"], "comm222")

    def test_narrows_by_rate_name(self):
        out = search_bulk(self.records, utility="Example", name_contains="TOU")
        self.assertEqual([r["label"] for r in out], ["000000000000000000000001"])

    def test_respects_limit(self):
        out = search_bulk(self.records, utility="Example", sector=None, limit=1)
        self.assertEqual(len(out), 1)

    def test_fetch_bulk_rate_found(self):
        r = fetch_bulk_rate(self.records, "comm222")
        self.assertEqual(r["label"], "comm222")

    def test_fetch_bulk_rate_missing_raises(self):
        with self.assertRaises(RuntimeError):
            fetch_bulk_rate(self.records, "does-not-exist")


if __name__ == "__main__":
    unittest.main()
