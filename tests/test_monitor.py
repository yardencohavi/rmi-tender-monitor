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
FAST = ["omer@example.com"]
DIGEST = ["bank1@example.com", "bank2@example.com", "omer@example.com"]
RECIPIENT_ENV = {
    "EMAIL_RECIPIENTS_FAST": ",".join(FAST),
    "EMAIL_RECIPIENTS_DIGEST": ",".join(DIGEST),
    "EMAIL_ALERT_RECIPIENT": "admin@example.com",
}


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


class StateUpgradeTest(unittest.TestCase):
    def test_version_1_state_counts_as_sent_for_every_group(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "state.json")
            old_event = {"key": "results:2", "type": "results", "detected_at": NOW.isoformat(),
                         "tender": tender(2, 5), "winners": []}
            with open(path, "w", encoding="utf-8") as f:
                json.dump({"version": 1, "tenders": {"1": 5}, "awaiting_results": {},
                           "pending_notifications": [old_event],
                           "sent": {"results:1": NOW.isoformat()}}, f)
            state = state_store.load(path)
        self.assertEqual(state["version"], 2)
        self.assertEqual(state["sent"], {"fast|results:1": NOW.isoformat(), "digest|results:1": NOW.isoformat()})
        self.assertEqual({g: [e["key"] for e in events] for g, events in state["pending_notifications"].items()},
                         {"fast": ["results:2"], "digest": ["results:2"]})
        self.assertIsNone(state["last_digest_sent_at"])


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
        mock.patch.dict(os.environ, RECIPIENT_ENV).start()

    def tearDown(self):
        mock.patch.stopall()
        self.tmp.cleanup()

    def run_with(self, tenders, now=NOW, expect_ok=True):
        self.fetch_tenders.return_value = tenders
        self.assertEqual(monitor.run(self.path, now=now), expect_ok)
        return state_store.load(self.path)

    def sent_to(self, recipients):
        """Event keys emailed to a recipient list, in order."""
        return [e["key"] for call in self.send_events.call_args_list if call.args[3] == recipients
                for e in call.args[0]]

    def pending(self, state, group):
        return [e["key"] for e in state["pending_notifications"][group]]

    def test_first_run_is_baseline_without_notifications(self):
        state = self.run_with([tender(1, 2), tender(2, 5)])
        self.assertEqual(state["baseline_at"], NOW.isoformat())
        self.assertEqual(state["tenders"], {"1": 2, "2": 5})
        self.send_events.assert_not_called()
        self.fetch_details.assert_not_called()

    def test_new_tender_is_sent_once_to_each_group_with_detection_time(self):
        self.run_with([tender(1, 2)])
        state = self.run_with([tender(1, 2), tender(2, 1)])
        self.assertEqual(self.sent_to(FAST), ["new_tender:2"])
        self.assertEqual(self.sent_to(DIGEST), ["new_tender:2"])
        self.assertEqual(self.send_events.call_args.args[0][0]["detected_at"], NOW.isoformat())
        self.assertEqual(state["sent"], {"fast|new_tender:2": NOW.isoformat(), "digest|new_tender:2": NOW.isoformat()})
        self.assertEqual(state["pending_notifications"], {"fast": [], "digest": []})

        self.run_with([tender(1, 2), tender(2, 2)], now=NOW + timedelta(hours=2))
        self.assertEqual(self.send_events.call_count, 2)

    def test_results_only_mode_tracks_new_tenders_without_emailing(self):
        monitor.NOTIFY_NEW_TENDERS = False
        self.run_with([tender(1, 2)])
        state = self.run_with([tender(1, 2), tender(2, 1)])
        self.send_events.assert_not_called()
        self.assertEqual(state["tenders"], {"1": 2, "2": 1})

        self.fetch_details.return_value = details(2, [("Winner", 100.0)])
        self.run_with([tender(1, 2), tender(2, 5)])
        self.assertEqual(self.sent_to(FAST), ["results:2"])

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
        self.assertEqual(self.sent_to(FAST), ["results:1"])
        event = self.send_events.call_args_list[0].args[0][0]
        self.assertEqual(event["winners"], [{"lot": "1", "winner": "Winner Ltd", "amount": 2824860.0}])
        self.assertEqual(state["awaiting_results"], {})

    def test_digest_waits_until_interval_passed(self):
        self.run_with([tender(1, 3), tender(2, 3), tender(3, 3)])
        self.fetch_details.side_effect = lambda i: details(i, [("W", 1.0)])

        state = self.run_with([tender(1, 5), tender(2, 3), tender(3, 3)])
        self.assertEqual(self.sent_to(FAST), ["results:1"])
        self.assertEqual(self.sent_to(DIGEST), ["results:1"])  # first digest goes out right away
        self.assertEqual(state["last_digest_sent_at"], NOW.isoformat())

        later = NOW + timedelta(minutes=15)
        state = self.run_with([tender(1, 5), tender(2, 5), tender(3, 3)], now=later)
        self.assertEqual(self.sent_to(FAST), ["results:1", "results:2"])
        self.assertEqual(self.sent_to(DIGEST), ["results:1"])
        self.assertEqual(self.pending(state, "digest"), ["results:2"])

        state = self.run_with([tender(1, 5), tender(2, 5), tender(3, 5)], now=NOW + timedelta(minutes=30))
        self.assertEqual(self.pending(state, "digest"), ["results:2", "results:3"])

        state = self.run_with([tender(1, 5), tender(2, 5), tender(3, 5)],
                              now=NOW + timedelta(minutes=monitor.DIGEST_INTERVAL_MINUTES))
        self.assertEqual(self.sent_to(DIGEST), ["results:1", "results:2", "results:3"])
        self.assertEqual(self.pending(state, "digest"), [])
        self.assertEqual(self.sent_to(FAST), ["results:1", "results:2", "results:3"])

    def test_status_change_without_winners_waits_for_winners(self):
        self.run_with([tender(1, 3)])
        self.fetch_details.return_value = details(1)
        state = self.run_with([tender(1, 5)])
        self.send_events.assert_not_called()
        self.assertIn("1", state["awaiting_results"])

        self.fetch_details.return_value = details(1, [("Winner", 100.0)])
        state = self.run_with([tender(1, 5)], now=NOW + timedelta(days=1))
        self.assertEqual(self.sent_to(FAST), ["results:1"])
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

    def test_failed_group_retries_without_affecting_the_other(self):
        self.run_with([tender(1, 2)])

        def fail_digest(events, cities, designations, recipients):
            if recipients == DIGEST:
                raise notifier.EmailError("smtp down")
        self.send_events.side_effect = fail_digest

        state = self.run_with([tender(1, 2), tender(2, 1)], expect_ok=False)
        self.assertEqual(self.pending(state, "fast"), [])
        self.assertEqual(self.pending(state, "digest"), ["new_tender:2"])
        self.assertIn("fast|new_tender:2", state["sent"])
        self.assertNotIn("digest|new_tender:2", state["sent"])
        self.assertIsNone(state["last_digest_sent_at"])

        self.send_events.side_effect = None
        self.send_events.reset_mock()
        state = self.run_with([tender(1, 2), tender(2, 1)], now=NOW + timedelta(minutes=15))
        self.assertEqual(self.sent_to(DIGEST), ["new_tender:2"])
        self.assertEqual(self.sent_to(FAST), [])
        self.assertEqual(self.send_events.call_args.args[0][0]["detected_at"], NOW.isoformat())
        self.assertEqual(self.pending(state, "digest"), [])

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
    SMTP_ENV = {"EMAIL_SENDER": "me@gmail.com", "EMAIL_PASSWORD": "x", **RECIPIENT_ENV}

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

    def test_recipients_from_env(self):
        with mock.patch.dict(os.environ, {"X": " a@example.com, ,b@example.com "}):
            self.assertEqual(notifier.recipients_from_env("X"), ["a@example.com", "b@example.com"])

    def test_sends_to_given_recipients(self):
        with mock.patch.dict(os.environ, self.SMTP_ENV), mock.patch("smtplib.SMTP_SSL") as smtp_cls:
            notifier.send_events(self.EVENTS, self.CITIES, self.DESIGNATIONS, DIGEST)
        smtp = smtp_cls.return_value.__enter__.return_value
        smtp.login.assert_called_once_with("me@gmail.com", "x")
        self.assertEqual(smtp.send_message.call_args.args[0]["To"], ", ".join(DIGEST))

    def test_failure_alert_goes_only_to_alert_recipient(self):
        with mock.patch.dict(os.environ, self.SMTP_ENV), mock.patch("smtplib.SMTP_SSL") as smtp_cls:
            notifier.send_failure_alert(3, "timeout", None)
        msg = smtp_cls.return_value.__enter__.return_value.send_message.call_args.args[0]
        self.assertEqual(msg["To"], "admin@example.com")

    def test_missing_config_raises(self):
        with mock.patch.dict(os.environ, {"EMAIL_SENDER": "", "EMAIL_PASSWORD": "", "EMAIL_ALERT_RECIPIENT": ""}):
            with self.assertRaises(notifier.EmailError):
                notifier.load_config()
            with self.assertRaises(notifier.EmailError):
                notifier.send_email("s", "t", None, [])
            with self.assertRaises(notifier.EmailError):
                notifier.send_failure_alert(3, "timeout", None)


class TestEmailRecipientsTest(unittest.TestCase):
    def test_sample_goes_once_to_each_address(self):
        decided = tender(1, 5, VaadaDate="2026-12-14T00:00:00+02:00")
        with mock.patch.dict(os.environ, RECIPIENT_ENV), \
                mock.patch.object(rmi_api, "fetch_tenders", return_value=[decided]), \
                mock.patch.object(rmi_api, "fetch_details", return_value=details(1, [("W", 1.0)])), \
                mock.patch.object(rmi_api, "fetch_lookups", return_value=({}, {})), \
                mock.patch.object(notifier, "send_email") as send_email:
            monitor.send_test_email()
        self.assertEqual(send_email.call_args.args[3], ["omer@example.com", "bank1@example.com", "bank2@example.com"])


if __name__ == "__main__":
    unittest.main()
