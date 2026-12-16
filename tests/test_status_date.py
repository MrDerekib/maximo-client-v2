"""T0: pure normalisation of the mx74-tb attributes (no browser)."""
import tests
from datetime import datetime, timedelta, timezone
import unittest

from maximo_client import parse_status_change_time

NOW = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)


def local_iso(*moment):
    return datetime(*moment).astimezone(timezone.utc).isoformat()


class StatusDateTests(unittest.TestCase):
    def parse(self, **attributes):
        return parse_status_change_time(attributes, now=NOW)

    def test_epoch_milliseconds_are_absolute(self):
        self.assertEqual(self.parse(dojovalue="1700000000000"),
                         datetime.fromtimestamp(1700000000, timezone.utc).isoformat())

    def test_text_formats_are_read_as_local_time(self):
        cases = {
            "07/02/2025 11:12:13": (2025, 2, 7, 11, 12, 13),
            "07/02/25 11:12:13": (2025, 2, 7, 11, 12, 13),
            "7/02/25 11:12:13": (2025, 2, 7, 11, 12, 13),
            "07/02/2025 11:12": (2025, 2, 7, 11, 12, 0),
            "07/02/25 11:12": (2025, 2, 7, 11, 12, 0),
            "07-02-2025 11:12:13": (2025, 2, 7, 11, 12, 13),
            "07.02.2025 11:12:13": (2025, 2, 7, 11, 12, 13),
            "  07/02/2025\u00a011:12:13 ": (2025, 2, 7, 11, 12, 13),
        }
        for text, moment in cases.items():
            for attribute in ("title", "prekeyvalue", "value"):
                with self.subTest(text=text, attribute=attribute):
                    self.assertEqual(self.parse(**{attribute: text}), local_iso(*moment))

    def test_attribute_priority_dojovalue_then_title_prekeyvalue_value(self):
        self.assertEqual(self.parse(dojovalue="1700000000000", title="07/02/25 11:12:13"),
                         datetime.fromtimestamp(1700000000, timezone.utc).isoformat())
        self.assertEqual(self.parse(dojovalue="12345", title="07/02/25 11:12:13"), local_iso(2025, 2, 7, 11, 12, 13))
        self.assertEqual(self.parse(title="basura", value="08/02/25 10:00:00"), local_iso(2025, 2, 8, 10, 0, 0))

    def test_empty_missing_and_garbage_are_none(self):
        for attributes in ({}, {"dojovalue": None, "title": None}, {"dojovalue": "", "value": ""},
                           {"title": "bad-date"}, {"title": "31/02/2025 10:00:00"}, {"title": "07/02/2025"},
                           {"title": "07/02/2025 25:00:00"}, {"dojovalue": "abcdefghijklmn"},
                           {"dojovalue": "17000000000"}, {"value": "12:30"}, {"title": 12345}):
            with self.subTest(attributes=attributes):
                self.assertIsNone(parse_status_change_time(attributes, now=NOW))

    def test_implausible_dates_are_ignored(self):
        self.assertIsNone(self.parse(dojovalue="9999999999999"))            # year 2286
        self.assertIsNone(self.parse(dojovalue="0000000000000"))
        self.assertIsNone(self.parse(title="01/01/1999 10:00:00"))
        self.assertIsNone(self.parse(title="01/01/2030 10:00:00"))
        future_ms = str(int((NOW + timedelta(days=3)).timestamp() * 1000))
        self.assertIsNone(self.parse(dojovalue=future_ms))
        # Same rule as shared_history.usable: nothing in the future is ever a business date.
        near = str(int((NOW + timedelta(minutes=5)).timestamp() * 1000))
        self.assertIsNone(self.parse(dojovalue=near))
        self.assertIsNone(self.parse(title="16/12/2027 12:00:00"))
        past = str(int((NOW - timedelta(minutes=5)).timestamp() * 1000))
        self.assertIsNotNone(self.parse(dojovalue=past))
        # An implausible epoch still lets a valid text attribute decide.
        self.assertEqual(self.parse(dojovalue="9999999999999", title="07/02/25 11:12:13"),
                         local_iso(2025, 2, 7, 11, 12, 13))
