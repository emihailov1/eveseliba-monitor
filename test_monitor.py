"""Offline checks for the parts that break silently: time zone, exclusions, notify/forget state machine.

Run: python -m unittest test_monitor.py
"""

import copy
import datetime as dt
import json
import os
import tempfile
import unittest
from unittest import mock

import monitor

INSTITUTIONS = {"list": [
    {"displayName": "Olvi, VCA veselības klīnika", "address": "Arhitektu iela 12, Daugavpils", "institutionCode": "3"},
    {"displayName": "Dinas, VCA veselības klīnika", "address": "Varšavas iela 43a, Daugavpils", "institutionCode": "14"},
    {"displayName": "Cēsu klīnika", "address": "Slimnīcas iela 9, Cēsis", "institutionCode": "99"},
    {"displayName": "VCA (visas filiāles)", "address": "", "institutionCode": "010064120"},
]}


def specialist(code, name, nxt):
    return {"key": f"3:{code}:P22", "institutionCode": "3", "specialistCode": code, "displayName": name,
            "description": "Pieņem pacientus no 16 gadu vecuma.", "nextAvailability": nxt}


BASE_CALENDARS = {
    "3": {"otherSpecialists": [
        specialist("pot", "Ozola Anna", {
            "PaidTime": {"dateFrom": "2026-12-17T10:30:00.000000Z", "type": "PaidTime"},
            "GovernmentPaidTime": {"dateFrom": "2026-12-21T07:45:00.000000Z", "type": "GovernmentPaidTime"}}),
        specialist("smi", "Bērziņš Jānis", {"PaidTime": {"dateFrom": "2026-12-19T11:15:00.000000Z", "type": "PaidTime"}}),
    ], "specialistsWithoutTimeSlots": [specialist("lip", "Kalniņa Ilze", [])]},
    "14": {"otherSpecialists": [], "specialistsWithoutTimeSlots": []},
}

BERZINS_GOV = {"GovernmentPaidTime": {"dateFrom": "2027-01-15T08:00:00.000000Z", "type": "GovernmentPaidTime"}}


class FakeSite:
    def __init__(self):
        self.calendars = copy.deepcopy(BASE_CALENDARS)
        self.fail = False

    def open_session(self, client):
        if self.fail:
            raise RuntimeError("HTTP 403")
        client.xsrf = "x"

    def post(self, client, path, body):
        if path == "ListInstitutions":
            return INSTITUTIONS
        return self.calendars[body["InstitutionCode"]]


class MonitorTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.state_path = os.path.join(self.tmp, "state.json")
        self.site = FakeSite()
        self.sent = []
        here = os.path.dirname(os.path.abspath(__file__))
        self.patches = [
            mock.patch.object(monitor, "STATE_PATH", self.state_path),
            mock.patch.object(monitor, "CONFIG_PATH", os.path.join(here, "config.json")),
            mock.patch.object(monitor.SiteClient, "open_session", lambda c: self.site.open_session(c)),
            mock.patch.object(monitor.SiteClient, "post", lambda c, p, b: self.site.post(c, p, b)),
            mock.patch.object(monitor.Telegram, "send", lambda t, text: self.sent.append(text) or True),
            mock.patch.dict(os.environ, {"EXCLUDE_SPECIALISTS": "Ozola, Nobody"}),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def state(self):
        with open(self.state_path, encoding="utf-8") as f:
            return json.load(f)

    def test_riga_time(self):
        self.assertEqual(monitor.to_riga(dt.datetime(2026, 12, 21, 7, 45)).strftime("%H:%M"), "09:45")
        self.assertEqual(monitor.to_riga(dt.datetime(2026, 7, 1, 7, 45)).strftime("%H:%M"), "10:45")
        # DST switch 2027-03-28 01:00 UTC
        self.assertEqual(monitor.to_riga(dt.datetime(2027, 3, 28, 0, 59)).hour, 2)
        self.assertEqual(monitor.to_riga(dt.datetime(2027, 3, 28, 1, 0)).hour, 4)

    def test_excluded_doctor_and_other_cities_are_ignored(self):
        monitor.run(dry_run=False, test_telegram=False)
        st = self.state()
        self.assertEqual(st["current"], [])
        self.assertEqual(len(st["watching"]), 2)  # Olvi + Dinas, not Cēsis, not "visas filiāles"
        self.assertEqual(self.sent, [])

    def test_new_slot_notifies_once_then_again_after_it_reappears(self):
        self.site.calendars["3"]["otherSpecialists"][1]["nextAvailability"] = BERZINS_GOV
        monitor.run(False, False)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("Bērziņš Jānis", self.sent[0])
        self.assertIn("15.01 (пт) 10:00", self.sent[0])
        self.assertNotIn("Ozola", self.sent[0])

        monitor.run(False, False)
        self.assertEqual(len(self.sent), 1, "same slot must not be re-sent")

        self.site.calendars["3"]["otherSpecialists"][1]["nextAvailability"] = []
        monitor.run(False, False)
        self.assertEqual(self.state()["notified"], [])

        self.site.calendars["3"]["otherSpecialists"][1]["nextAvailability"] = BERZINS_GOV
        monitor.run(False, False)
        self.assertEqual(len(self.sent), 2, "slot freed again -> notify again")

    def test_breakage_alerts_once_and_recovery_is_reported(self):
        self.site.fail = True
        for _ in range(8):
            monitor.run(False, False)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("не может проверить сайт", self.sent[0])
        self.site.fail = False
        monitor.run(False, False)
        self.assertIn("снова видит сайт", self.sent[-1])
        self.assertEqual(self.state()["fail_streak"], 0)

    def run_at(self, hour, event="schedule", day=14):
        fake_now = dt.datetime(2026, 12, day, hour, 7)
        with mock.patch.object(monitor, "now_riga", lambda: fake_now), \
                mock.patch.dict(os.environ, {"GITHUB_EVENT_NAME": event}):
            monitor.run(False, False)

    def test_heartbeat_once_a_day_only_from_schedule_after_hour(self):
        self.run_at(8)
        self.assertEqual(self.sent, [], "before 09:00 — silent")
        self.run_at(11, event="push")
        self.assertEqual(self.sent, [], "push/manual runs do not count as proof of schedule")
        self.run_at(11)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("работает", self.sent[0])
        self.assertIn("Ozola Anna — 21.12", self.sent[0], "shows it does see gov slots")
        self.run_at(11)
        self.run_at(23)
        self.assertEqual(len(self.sent), 1, "only once per day")
        self.run_at(9, day=15)
        self.assertEqual(len(self.sent), 2, "next day again")

    def test_state_file_untouched_when_nothing_changes(self):
        monitor.run(False, False)
        mtime = os.path.getmtime(self.state_path)
        with open(self.state_path, encoding="utf-8") as f:
            before = f.read()
        monitor.run(False, False)
        with open(self.state_path, encoding="utf-8") as f:
            self.assertEqual(before, f.read())
        self.assertEqual(mtime, os.path.getmtime(self.state_path))


if __name__ == "__main__":
    unittest.main()
