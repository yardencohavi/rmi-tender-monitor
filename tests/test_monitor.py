import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest import mock

import monitor
import notifier
import rmi_api
import state as state_store
from detector import detect_changes

NOW = datetime(2026, 12, 16, 10, 0, tzinfo=monitor.ISRAEL_TZ)


def tender(michraz_id, status, **extra):
    return {"MichrazID": michraz_id, "MichrazName": f"{michraz_id % 10000}/2026",
            "StatusMichraz": status, **extra}


def details(michraz_id, winners=()):
    lots = [{"MitchamName": str(i + 1), "ShemZoche": name, "SchumZchiya": amount}
            for i, (name, amount) in enumerate(winners)]
    return {"MichrazID": michraz_id, "Tik": lots or [{"MitchamName": "1", "ShemZoche": None, "SchumZchiya": None}]}


class DetectChangesTest(unittest.TestCase):
    def test_new_and_result_candidates(self):
        known = {"1": 2, "2": 3, "3": 5}
        tenders = [tender(1, 2), tender(2, 5), tender(3, 5), tender(4, 1), tender(5, 5)]
        new, candidates = detect_changes(known, tenders)
        self.assertEqual([t["MichrazID"] for t in new], [4])
        self.assertEqual([t["MichrazID"] for t in candidates], [2, 5])

    def test_lottery_status_is_result_candidate(self):
        _, candidates = detect_changes({"1": 3}, [tender(1, 6)])
        self.assertEqual([t["MichrazID"] for t in candidates], [1])


class ValidateTendersTest(unittest.TestCase):
    def test_rejects_invalid_responses(self):
        for bad in (None, {}, [], [tender(1, 2)] * 10):
            with self.assertRaises(rmi_api.ApiError):
                rmi_api.validate_tenders(bad)

    def test_rejects_malformed_record(self):
        data = [tender(i, 5) for i in range(rmi_api.MIN_EXPECTED_TENDERS)] + [{"MichrazID": "x"}]
        with self.assertRaises(rmi_api.ApiError):
            rmi_api.validate_tenders(data)


class MonitorRunTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "state.json")
        self.fetch_tenders = mock.patch.object(rmi_api, "fetch_tenders").start()
        self.fetch_details = mock.patch.object(rmi_api, "fetch_details").start()
        mock.patch.object(rmi_api, "fetch_lookups", return_value=({}, {})).start()
        self.send_events = mock.patch.object(notifier, "send_events").start()
        self.send_failure_alert = mock.patch.object(notifier, "send_failure_alert").start()
        mock.patch.object(monitor, "DETAILS_REQUEST_DELAY_SECONDS", 0).start()
        mock.patch.object(monitor, "NOTIFY_NEW_TENDERS", True).start()

    def tearDown(self):
        mock.patch.stopall()
        self.tmp.cleanup()

    def run_with(self, tenders, now=NOW, expect_ok=True):
        self.fetch_tenders.return_value = tenders
        self.assertEqual(monitor.run(self.path, now=now), expect_ok)
        return state_store.load(self.path)

    def sent_events(self):
        return [e for call in self.send_events.call_args_list for e in call.args[0]]

    def test_first_run_is_baseline_without_notifications(self):
        state = self.run_with([tender(1, 2), tender(2, 5)])
        self.assertEqual(state["baseline_at"], NOW.isoformat())
        self.assertEqual(state["tenders"], {"1": 2, "2": 5})
        self.send_events.assert_not_called()
        self.fetch_details.assert_not_called()

    def test_new_tender_is_sent_once_with_detection_time(self):
        self.run_with([tender(1, 2)])
        state = self.run_with([tender(1, 2), tender(2, 1)])
        self.assertEqual([e["key"] for e in self.sent_events()], ["new_tender:2"])
        self.assertEqual(self.sent_events()[0]["detected_at"], NOW.isoformat())
        self.assertEqual(state["sent"], {"new_tender:2": NOW.isoformat()})
        self.assertEqual(state["pending_notifications"], [])

        self.run_with([tender(1, 2), tender(2, 2)], now=NOW + timedelta(minutes=30))
        self.assertEqual(self.send_events.call_count, 1)

    def test_results_only_mode_tracks_new_tenders_without_emailing(self):
        monitor.NOTIFY_NEW_TENDERS = False
        self.run_with([tender(1, 2)])
        state = self.run_with([tender(1, 2), tender(2, 1)])
        self.send_events.assert_not_called()
        self.assertEqual(state["tenders"], {"1": 2, "2": 1})

        self.fetch_details.return_value = details(2, [("Winner", 100.0)])
        self.run_with([tender(1, 2), tender(2, 5)])
        self.assertEqual([e["key"] for e in self.sent_events()], ["results:2"])

    def test_no_email_when_nothing_changed(self):
        self.run_with([tender(1, 2)])
        self.run_with([tender(1, 2)])
        self.send_events.assert_not_called()

    def test_tender_reappearing_after_disappearing_is_not_new(self):
        self.run_with([tender(1, 2), tender(2, 2)])
        self.run_with([tender(1, 2)])
        self.run_with([tender(1, 2), tender(2, 2)])
        self.send_events.assert_not_called()

    def test_results_sent_when_winners_published(self):
        self.run_with([tender(1, 3)])
        self.fetch_details.return_value = details(1, [("Winner Ltd", 2824860.0)])
        state = self.run_with([tender(1, 5)])
        [event] = self.sent_events()
        self.assertEqual(event["key"], "results:1")
        self.assertEqual(event["winners"], [{"lot": "1", "winner": "Winner Ltd", "amount": 2824860.0}])
        self.assertEqual(state["awaiting_results"], {})

    def test_status_change_without_winners_waits_for_winners(self):
        self.run_with([tender(1, 3)])
        self.fetch_details.return_value = details(1)
        state = self.run_with([tender(1, 5)])
        self.send_events.assert_not_called()
        self.assertIn("1", state["awaiting_results"])

        self.fetch_details.return_value = details(1, [("Winner", 100.0)])
        state = self.run_with([tender(1, 5)], now=NOW + timedelta(days=1))
        self.assertEqual([e["key"] for e in self.sent_events()], ["results:1"])
        self.assertEqual(state["awaiting_results"], {})

    def test_awaiting_results_expires(self):
        self.run_with([tender(1, 3)])
        self.fetch_details.return_value = details(1)
        self.run_with([tender(1, 5)])
        state = self.run_with([tender(1, 5)], now=NOW + timedelta(days=monitor.AWAITING_RESULTS_MAX_DAYS + 1))
        self.assertEqual(state["awaiting_results"], {})
        self.send_events.assert_not_called()

    def test_details_failure_keeps_tender_awaiting(self):
        self.run_with([tender(1, 3)])
        self.fetch_details.side_effect = rmi_api.ApiError("boom")
        state = self.run_with([tender(1, 5)])
        self.assertIn("1", state["awaiting_results"])

    def test_email_failure_keeps_events_pending_and_retries(self):
        self.run_with([tender(1, 2)])
        self.send_events.side_effect = notifier.EmailError("smtp down")
        state = self.run_with([tender(1, 2), tender(2, 1)], expect_ok=False)
        self.assertEqual([e["key"] for e in state["pending_notifications"]], ["new_tender:2"])
        self.assertEqual(state["sent"], {})
        self.assertEqual(state["tenders"], {"1": 2, "2": 1})

        self.send_events.side_effect = None
        state = self.run_with([tender(1, 2), tender(2, 1)], now=NOW + timedelta(minutes=30))
        self.assertEqual([e["key"] for e in self.send_events.call_args.args[0]], ["new_tender:2"])
        self.assertEqual(self.send_events.call_args.args[0][0]["detected_at"], NOW.isoformat())
        self.assertEqual(state["pending_notifications"], [])
        self.assertIn("new_tender:2", state["sent"])

    def test_fetch_failure_keeps_saved_tenders_and_counts_failures(self):
        self.run_with([tender(1, 2)])
        with open(self.path, encoding="utf-8") as f:
            before = json.load(f)["tenders"]

        self.fetch_tenders.side_effect = rmi_api.ApiError("empty response")
        self.assertFalse(monitor.run(self.path, now=NOW))
        self.assertFalse(monitor.run(self.path, now=NOW))
        state = state_store.load(self.path)
        self.assertEqual(state["tenders"], before)
        self.assertEqual(state["consecutive_failures"], 2)
        self.send_failure_alert.assert_not_called()

        self.fetch_tenders.side_effect = None
        state = self.run_with([tender(1, 2)])
        self.assertEqual(state["consecutive_failures"], 0)

    def test_failure_alert_sent_once_after_three_failures(self):
        self.run_with([tender(1, 2)])
        self.fetch_tenders.side_effect = rmi_api.ApiError("timeout")
        for _ in range(5):
            monitor.run(self.path, now=NOW)
        self.send_failure_alert.assert_called_once()
        self.assertTrue(state_store.load(self.path)["failure_alert_sent"])

        self.fetch_tenders.side_effect = None
        self.assertFalse(self.run_with([tender(1, 2)])["failure_alert_sent"])

    def test_failure_alert_retried_if_email_fails(self):
        self.run_with([tender(1, 2)])
        self.fetch_tenders.side_effect = rmi_api.ApiError("timeout")
        self.send_failure_alert.side_effect = notifier.EmailError("smtp down")
        for _ in range(3):
            monitor.run(self.path, now=NOW)
        self.assertFalse(state_store.load(self.path)["failure_alert_sent"])

        self.send_failure_alert.side_effect = None
        monitor.run(self.path, now=NOW)
        self.assertEqual(self.send_failure_alert.call_count, 2)
        self.assertTrue(state_store.load(self.path)["failure_alert_sent"])


class NotifierTest(unittest.TestCase):
    EVENTS = [
        {"key": "new_tender:20260805", "type": "new_tender", "detected_at": "2026-12-16T10:00:00+02:00",
         "tender": {"MichrazID": 20260805, "MichrazName": "805/2026", "KodYeshuv": 7600, "Shchuna": "העיר העתיקה",
                    "KodYeudMichraz": 1, "YechidotDiur": 12, "PirsumDate": "2026-11-16T00:00:00+02:00",
                    "SgiraDate": "2026-12-30T12:00:00+02:00"},
         "winners": []},
        {"key": "results:20250200", "type": "results", "detected_at": "2026-12-16T10:30:00+02:00",
         "tender": {"MichrazID": 20250200, "MichrazName": "200/2025", "KodYeshuv": 7600, "Shchuna": "עכו",
                    "KodYeudMichraz": 99, "YechidotDiur": 0},
         "winners": [{"lot": "א", "winner": "ישראל ישראלי", "amount": 2824860.0}]},
    ]
    CITIES = {7600: "עכו"}
    DESIGNATIONS = {1: "בנייה רוויה"}

    def test_body_contains_requested_fields(self):
        text, html_body = notifier.build_bodies(self.EVENTS, self.CITIES, self.DESIGNATIONS)
        for expected in ["סוג האירוע: מכרז חדש", "מספר מכרז: 805/2026", "יישוב: עכו", "שכונה: העיר העתיקה",
                         "ייעוד: בנייה רוויה", "יחידות דיור: 12", "תאריך פרסום: 16/11/2026",
                         "מועד אחרון להגשת הצעות: 30/12/2026 12:00", "זמן זיהוי: 16/12/2026 10:00",
                         "https://apps.land.gov.il/michrazimsite/#/michraz/20260805",
                         "סוג האירוע: פורסמו תוצאות", "מתחם א – ישראל ישראלי – 2,824,860 ₪"]:
            self.assertIn(expected, text)
        self.assertIn("dir='rtl'", html_body)
        self.assertIn("ישראל ישראלי", html_body)

    def test_missing_values_are_omitted(self):
        text, _ = notifier.build_bodies(self.EVENTS[1:], self.CITIES, self.DESIGNATIONS)
        self.assertNotIn("שכונה:", text)  # same as the city name
        self.assertNotIn("ייעוד:", text)  # unknown code
        self.assertNotIn("יחידות דיור:", text)  # zero
        self.assertNotIn("תאריך פרסום:", text)

    def test_subject(self):
        self.assertEqual(notifier.build_subject(self.EVENTS), "רמ\"י: מכרז חדש, פורסמו תוצאות")
        self.assertEqual(notifier.build_subject([self.EVENTS[0]] * 3), "רמ\"י: 3 מכרזים חדשים")

    def test_multiple_recipients(self):
        env = {"EMAIL_SENDER": "me@gmail.com", "EMAIL_PASSWORD": "x",
               "EMAIL_RECIPIENT": "a@example.com, b@example.com"}
        with mock.patch.dict(os.environ, env), mock.patch("smtplib.SMTP_SSL") as smtp_cls:
            notifier.send_events(self.EVENTS, self.CITIES, self.DESIGNATIONS)
        smtp = smtp_cls.return_value.__enter__.return_value
        smtp.login.assert_called_once_with("me@gmail.com", "x")
        msg = smtp.send_message.call_args.args[0]
        self.assertEqual(msg["To"], "a@example.com, b@example.com")

    def test_missing_config_raises(self):
        with mock.patch.dict(os.environ, {"EMAIL_SENDER": "", "EMAIL_PASSWORD": "", "EMAIL_RECIPIENT": ""}):
            with self.assertRaises(notifier.EmailError):
                notifier.load_config()


if __name__ == "__main__":
    unittest.main()
