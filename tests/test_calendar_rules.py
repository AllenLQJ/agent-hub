from datetime import date, datetime, timedelta, timezone, tzinfo
import unittest
from zoneinfo import ZoneInfo

from agent_hub.calendar_rules import latest_daily_slot, latest_slot


class _NullOffsetTZ(tzinfo):
    def utcoffset(self, dt):
        return None

    def dst(self, dt):
        return None

    def tzname(self, dt):
        return "NULL"


class LatestSlotTests(unittest.TestCase):
    def test_same_day_exact_after_and_before(self):
        tz = ZoneInfo("Asia/Shanghai")
        # 2026-06-01 is Monday (ISO weekday 1)
        exact = datetime(2026, 6, 1, 9, 0, 0, tzinfo=tz)
        self.assertEqual(
            latest_slot(exact, 1, "09:00", "Asia/Shanghai"),
            datetime(2026, 6, 1, 9, 0, tzinfo=tz),
        )

        after_micro = datetime(2026, 6, 1, 9, 0, 0, 1, tzinfo=tz)
        self.assertEqual(
            latest_slot(after_micro, 1, "09:00", "Asia/Shanghai"),
            datetime(2026, 6, 1, 9, 0, tzinfo=tz),
        )

        before_micro = datetime(2026, 6, 1, 8, 59, 59, 999999, tzinfo=tz)
        self.assertEqual(
            latest_slot(before_micro, 1, "09:00", "Asia/Shanghai"),
            datetime(2026, 5, 25, 9, 0, tzinfo=tz),
        )

    def test_cross_timezone_conversion_and_result_zone(self):
        # 2026-06-01 01:30 UTC == 2026-05-31 21:30 EDT (Sunday, weekday 7)
        now = datetime(2026, 6, 1, 1, 30, tzinfo=timezone.utc)
        res = latest_slot(now, 7, "21:00", "America/New_York")
        ny = ZoneInfo("America/New_York")
        self.assertEqual(res, datetime(2026, 5, 31, 21, 0, tzinfo=ny))
        self.assertEqual(res.tzinfo, ny)

        # Fixed-offset input still returns ZoneInfo(zone)
        fixed = timezone(timedelta(hours=8))
        now_fixed = datetime(2026, 6, 1, 9, 30, tzinfo=fixed)
        res2 = latest_slot(now_fixed, 1, "00:00", "America/New_York")
        # Local time in NY is 2026-05-31 21:30 (Sunday), so latest Monday 00:00 is 2026-05-25
        self.assertEqual(res2, datetime(2026, 5, 25, 0, 0, tzinfo=ny))
        self.assertEqual(res2.tzinfo, ny)

    def test_all_iso_weekdays_and_boundaries(self):
        # 2026-06-07 is Sunday (weekday 7)
        now = datetime(2026, 6, 7, 12, 0, tzinfo=timezone.utc)
        expected_days = {1: 1, 2: 2, 3: 3, 4: 4, 5: 5, 6: 6, 7: 7}
        for wd, day in expected_days.items():
            with self.subTest(weekday=wd):
                self.assertEqual(
                    latest_slot(now, wd, "00:00", "UTC"),
                    datetime(2026, 6, day, 0, 0, tzinfo=ZoneInfo("UTC")),
                )
        self.assertEqual(
            latest_slot(now, 7, "23:59", "UTC"),
            datetime(2026, 5, 31, 23, 59, tzinfo=ZoneInfo("UTC")),
        )

    def test_dst_spring_forward_skips_nonexistent_slot(self):
        # America/New_York springs forward on Sunday 2026-03-08: 02:00 -> 03:00
        ny = ZoneInfo("America/New_York")
        # Right after the jump: 02:30 on 2026-03-08 never existed -> fall back to 2026-03-01
        now = datetime(2026, 3, 8, 3, 0, tzinfo=ny)
        res = latest_slot(now, 7, "02:30", "America/New_York")
        self.assertEqual(res, datetime(2026, 3, 1, 2, 30, tzinfo=ny))
        self.assertEqual(res.utcoffset(), timedelta(hours=-5))

        # Boundary: 02:00 itself does not exist, 03:00 does exist
        self.assertEqual(
            latest_slot(now, 7, "02:00", "America/New_York"),
            datetime(2026, 3, 1, 2, 0, tzinfo=ny),
        )
        res_0300 = latest_slot(now, 7, "03:00", "America/New_York")
        self.assertEqual(res_0300, datetime(2026, 3, 8, 3, 0, tzinfo=ny))
        self.assertEqual(res_0300.utcoffset(), timedelta(hours=-4))

        # 01:59 before the jump still exists on 2026-03-08
        res_0159 = latest_slot(now, 7, "01:59", "America/New_York")
        self.assertEqual(res_0159, datetime(2026, 3, 8, 1, 59, tzinfo=ny))
        self.assertEqual(res_0159.utcoffset(), timedelta(hours=-5))

    def test_dst_fall_back_takes_first_occurrence_only(self):
        # America/New_York falls back on Sunday 2026-11-01: 02:00 EDT -> 01:00 EST
        # 01:30 occurs twice: 05:30Z (fold=0, EDT -04:00) and 06:30Z (fold=1, EST -05:00)
        ny = ZoneInfo("America/New_York")

        # Before first 01:30 (05:15Z): must pick previous week
        before_first = datetime(2026, 11, 1, 5, 15, tzinfo=timezone.utc)
        res_prev = latest_slot(before_first, 7, "01:30", "America/New_York")
        self.assertEqual(res_prev, datetime(2026, 10, 25, 1, 30, tzinfo=ny))

        # Exactly at first 01:30 (05:30Z): picks fold=0
        at_first = datetime(2026, 11, 1, 5, 30, tzinfo=timezone.utc)
        res_first = latest_slot(at_first, 7, "01:30", "America/New_York")
        self.assertEqual(res_first.replace(tzinfo=None), datetime(2026, 11, 1, 1, 30))
        self.assertEqual(res_first.fold, 0)
        self.assertEqual(res_first.utcoffset(), timedelta(hours=-4))

        # Wall-clock earlier in fold=1 (01:15 EST == 06:15Z) is AFTER first 01:30 (05:30Z)
        in_second_before_wall = datetime(2026, 11, 1, 1, 15, tzinfo=ny, fold=1)
        res_mid = latest_slot(in_second_before_wall, 7, "01:30", "America/New_York")
        self.assertEqual(res_mid.replace(tzinfo=None), datetime(2026, 11, 1, 1, 30))
        self.assertEqual(res_mid.fold, 0)
        self.assertEqual(res_mid.utcoffset(), timedelta(hours=-4))

        # After second 01:30 (06:45Z): STILL picks first occurrence (fold=0), never fold=1
        after_second = datetime(2026, 11, 1, 6, 45, tzinfo=timezone.utc)
        res_after = latest_slot(after_second, 7, "01:30", "America/New_York")
        self.assertEqual(res_after.replace(tzinfo=None), datetime(2026, 11, 1, 1, 30))
        self.assertEqual(res_after.fold, 0)
        self.assertEqual(res_after.utcoffset(), timedelta(hours=-4))

    def test_exotic_dst_transitions(self):
        # 30-minute DST shift: Australia/Lord_Howe springs forward on 2026-10-04 (02:00 -> 02:30)
        lh = ZoneInfo("Australia/Lord_Howe")
        now_lh = datetime(2026, 10, 4, 3, 0, tzinfo=lh)
        self.assertEqual(
            latest_slot(now_lh, 7, "02:15", "Australia/Lord_Howe"),
            datetime(2026, 9, 27, 2, 15, tzinfo=lh),
        )
        self.assertEqual(
            latest_slot(now_lh, 7, "02:30", "Australia/Lord_Howe"),
            datetime(2026, 10, 4, 2, 30, tzinfo=lh),
        )

        # Midnight spring forward: America/Havana on Sunday 2026-03-08 (00:00 -> 01:00)
        hav = ZoneInfo("America/Havana")
        now_hav = datetime(2026, 3, 8, 1, 30, tzinfo=hav)
        self.assertEqual(
            latest_slot(now_hav, 7, "00:30", "America/Havana"),
            datetime(2026, 3, 1, 0, 30, tzinfo=hav),
        )

        # Whole skipped calendar day: Pacific/Apia skipped Friday 2011-12-30
        apia = ZoneInfo("Pacific/Apia")
        now_apia = datetime(2011, 12, 31, 12, 0, tzinfo=apia)
        self.assertEqual(
            latest_slot(now_apia, 5, "12:00", "Pacific/Apia"),
            datetime(2011, 12, 23, 12, 0, tzinfo=apia),
        )

    def test_date_range_extremes(self):
        # Near date.max without OverflowError
        near_max = datetime(9999, 12, 31, 23, 59, tzinfo=timezone.utc)
        res = latest_slot(near_max, 5, "23:59", "UTC")
        self.assertEqual(res, datetime(9999, 12, 31, 23, 59, tzinfo=ZoneInfo("UTC")))

        # Overflow when converting now to positive offset near date.max
        with self.assertRaises(ValueError):
            latest_slot(near_max, 5, "12:00", "Asia/Tokyo")

        # Underflow near date.min when no earlier weekly slot exists
        near_min = datetime(1, 1, 1, 0, 0, tzinfo=timezone.utc)
        with self.assertRaises(ValueError):
            latest_slot(near_min, 1, "09:00", "UTC")

    def test_invalid_arguments_raise_value_error(self):
        aware_now = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)

        # Invalid now
        for bad_now in [
            datetime(2026, 6, 1, 12, 0),
            datetime(2026, 6, 1, 12, 0, tzinfo=_NullOffsetTZ()),
            date(2026, 6, 1),
            "2026-06-01T12:00:00Z",
            None,
        ]:
            with self.subTest(bad_now=bad_now):
                with self.assertRaises(ValueError):
                    latest_slot(bad_now, 1, "09:00", "UTC")

        # Invalid weekday
        for bad_wd in [0, 8, -1, True, False, 1.0, "1", None]:
            with self.subTest(bad_wd=bad_wd):
                with self.assertRaises(ValueError):
                    latest_slot(aware_now, bad_wd, "09:00", "UTC")

        # Invalid at
        for bad_at in [
            "9:00",
            "09:0",
            "09:00:00",
            "24:00",
            "23:60",
            "-1:00",
            " 09:00",
            "09:00 ",
            "09:00\n",
            "０９:００",
            "",
            "ab:cd",
            900,
            None,
        ]:
            with self.subTest(bad_at=bad_at):
                with self.assertRaises(ValueError):
                    latest_slot(aware_now, 1, bad_at, "UTC")

        # Invalid zone
        for bad_zone in [
            "",
            "Mars/Olympus",
            "UTC+8",
            " UTC",
            "/etc/passwd",
            "../UTC",
            ZoneInfo("UTC"),
            None,
        ]:
            with self.subTest(bad_zone=bad_zone):
                with self.assertRaises(ValueError):
                    latest_slot(aware_now, 1, "09:00", bad_zone)


class LatestDailySlotTests(unittest.TestCase):
    def test_1829_and_1830_boundaries_and_cross_day_catchup(self):
        tz = ZoneInfo("Asia/Shanghai")

        # 18:29 is before 18:30 -> previous day's 18:30 (cross-day catch-up)
        at_1829 = datetime(2026, 6, 2, 18, 29, tzinfo=tz)
        self.assertEqual(
            latest_daily_slot(at_1829, "18:30", "Asia/Shanghai"),
            datetime(2026, 6, 1, 18, 30, tzinfo=tz),
        )

        # 18:29:59.999999 is still before 18:30
        just_before = datetime(2026, 6, 2, 18, 29, 59, 999999, tzinfo=tz)
        self.assertEqual(
            latest_daily_slot(just_before, "18:30", "Asia/Shanghai"),
            datetime(2026, 6, 1, 18, 30, tzinfo=tz),
        )

        # Exactly 18:30 -> same day's 18:30
        at_1830 = datetime(2026, 6, 2, 18, 30, tzinfo=tz)
        self.assertEqual(
            latest_daily_slot(at_1830, "18:30", "Asia/Shanghai"),
            datetime(2026, 6, 2, 18, 30, tzinfo=tz),
        )

        # Early next morning cross-day catch-up -> yesterday's 18:30
        morning_catchup = datetime(2026, 6, 3, 8, 15, tzinfo=tz)
        self.assertEqual(
            latest_daily_slot(morning_catchup, "18:30", "Asia/Shanghai"),
            datetime(2026, 6, 2, 18, 30, tzinfo=tz),
        )

    def test_cross_timezone_and_fixed_offset(self):
        # 2026-06-01 01:30 UTC == 2026-05-31 21:30 EDT
        now = datetime(2026, 6, 1, 1, 30, tzinfo=timezone.utc)
        ny = ZoneInfo("America/New_York")
        res = latest_daily_slot(now, "18:30", "America/New_York")
        self.assertEqual(res, datetime(2026, 5, 31, 18, 30, tzinfo=ny))
        self.assertEqual(res.tzinfo, ny)

        fixed = timezone(timedelta(hours=8))
        now_fixed = datetime(2026, 6, 1, 9, 30, tzinfo=fixed)
        res2 = latest_daily_slot(now_fixed, "22:00", "America/New_York")
        # Local time in NY is 2026-05-31 21:30, so latest 22:00 is 2026-05-30
        self.assertEqual(res2, datetime(2026, 5, 30, 22, 0, tzinfo=ny))
        self.assertEqual(res2.tzinfo, ny)

    def test_dst_spring_forward_and_ambiguous_fall_back(self):
        ny = ZoneInfo("America/New_York")

        # Spring forward on 2026-03-08: 02:30 skipped -> previous day 2026-03-07
        spring_now = datetime(2026, 3, 8, 3, 0, tzinfo=ny)
        self.assertEqual(
            latest_daily_slot(spring_now, "02:30", "America/New_York"),
            datetime(2026, 3, 7, 2, 30, tzinfo=ny),
        )

        # Fall back on 2026-11-01: 01:30 occurs at 05:30Z (fold=0) and 06:30Z (fold=1)
        before_first = datetime(2026, 11, 1, 5, 15, tzinfo=timezone.utc)
        self.assertEqual(
            latest_daily_slot(before_first, "01:30", "America/New_York"),
            datetime(2026, 10, 31, 1, 30, tzinfo=ny),
        )

        at_first = datetime(2026, 11, 1, 5, 30, tzinfo=timezone.utc)
        res_first = latest_daily_slot(at_first, "01:30", "America/New_York")
        self.assertEqual(res_first.replace(tzinfo=None), datetime(2026, 11, 1, 1, 30))
        self.assertEqual(res_first.fold, 0)
        self.assertEqual(res_first.utcoffset(), timedelta(hours=-4))

        in_second_fold = datetime(2026, 11, 1, 1, 15, tzinfo=ny, fold=1)
        res_mid = latest_daily_slot(in_second_fold, "01:30", "America/New_York")
        self.assertEqual(res_mid.replace(tzinfo=None), datetime(2026, 11, 1, 1, 30))
        self.assertEqual(res_mid.fold, 0)
        self.assertEqual(res_mid.utcoffset(), timedelta(hours=-4))

        after_second = datetime(2026, 11, 1, 6, 45, tzinfo=timezone.utc)
        res_after = latest_daily_slot(after_second, "01:30", "America/New_York")
        self.assertEqual(res_after.replace(tzinfo=None), datetime(2026, 11, 1, 1, 30))
        self.assertEqual(res_after.fold, 0)
        self.assertEqual(res_after.utcoffset(), timedelta(hours=-4))

        # Whole skipped calendar day: Pacific/Apia skipped Friday 2011-12-30
        apia = ZoneInfo("Pacific/Apia")
        now_apia = datetime(2011, 12, 31, 11, 0, tzinfo=apia)
        self.assertEqual(
            latest_daily_slot(now_apia, "12:00", "Pacific/Apia"),
            datetime(2011, 12, 29, 12, 0, tzinfo=apia),
        )

    def test_date_range_extremes(self):
        near_max = datetime(9999, 12, 31, 23, 59, tzinfo=timezone.utc)
        self.assertEqual(
            latest_daily_slot(near_max, "23:59", "UTC"),
            datetime(9999, 12, 31, 23, 59, tzinfo=ZoneInfo("UTC")),
        )

        with self.assertRaises(ValueError):
            latest_daily_slot(near_max, "12:00", "Asia/Tokyo")

        near_min = datetime(1, 1, 1, 0, 0, tzinfo=timezone.utc)
        with self.assertRaises(ValueError):
            latest_daily_slot(near_min, "09:00", "UTC")

    def test_invalid_arguments_raise_value_error(self):
        aware_now = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)

        for bad_now in [
            datetime(2026, 6, 1, 12, 0),
            datetime(2026, 6, 1, 12, 0, tzinfo=_NullOffsetTZ()),
            date(2026, 6, 1),
            "2026-06-01T12:00:00Z",
            None,
        ]:
            with self.subTest(bad_now=bad_now):
                with self.assertRaises(ValueError):
                    latest_daily_slot(bad_now, "18:30", "UTC")

        for bad_at in [
            "9:00",
            "18:3",
            "18:30:00",
            "24:00",
            "23:60",
            "-1:00",
            " 18:30",
            "18:30 ",
            "18:30\n",
            "１８:３０",
            "",
            "ab:cd",
            1830,
            None,
        ]:
            with self.subTest(bad_at=bad_at):
                with self.assertRaises(ValueError):
                    latest_daily_slot(aware_now, bad_at, "UTC")

        for bad_zone in [
            "",
            "Mars/Olympus",
            "UTC+8",
            " UTC",
            "/etc/passwd",
            "../UTC",
            ZoneInfo("UTC"),
            None,
        ]:
            with self.subTest(bad_zone=bad_zone):
                with self.assertRaises(ValueError):
                    latest_daily_slot(aware_now, "18:30", bad_zone)


if __name__ == "__main__":
    unittest.main()
