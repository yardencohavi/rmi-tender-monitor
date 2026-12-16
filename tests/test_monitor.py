import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest import mock

import monitor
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
        mock.patch.object(monitor, "DETAILS_REQUEST_DELAY_SECONDS", 0).start()

    def tearDown(self):
        mock.patch.stopall()
        self.tmp.cleanup()

    def run_with(self, tenders, now=NOW):
        self.fetch_tenders.return_value = tenders
        self.assertTrue(monitor.run(self.path, now=now))
        return state_store.load(self.path)

    def pending_keys(self, state):
        return [e["key"] for e in state["pending_notifications"]]

    def test_first_run_is_baseline_without_notifications(self):
        state = self.run_with([tender(1, 2), tender(2, 5)])
        self.assertEqual(state["baseline_at"], NOW.isoformat())
        self.assertEqual(state["tenders"], {"1": 2, "2": 5})
        self.assertEqual(state["pending_notifications"], [])
        self.fetch_details.assert_not_called()

    def test_new_tender_is_queued_once_with_detection_time(self):
        self.run_with([tender(1, 2)])
        state = self.run_with([tender(1, 2), tender(2, 1)])
        self.assertEqual(self.pending_keys(state), ["new_tender:2"])
        self.assertEqual(state["pending_notifications"][0]["detected_at"], NOW.isoformat())

        state = self.run_with([tender(1, 2), tender(2, 2)], now=NOW + timedelta(minutes=30))
        self.assertEqual(self.pending_keys(state), ["new_tender:2"])

    def test_already_sent_event_is_not_queued_again(self):
        self.run_with([tender(1, 2)])
        state = state_store.load(self.path)
        state["sent"]["new_tender:2"] = NOW.isoformat()
        state_store.save(self.path, state)
        state = self.run_with([tender(1, 2), tender(2, 1)])
        self.assertEqual(state["pending_notifications"], [])

    def test_tender_reappearing_after_disappearing_is_not_new(self):
        self.run_with([tender(1, 2), tender(2, 2)])
        self.run_with([tender(1, 2)])
        state = self.run_with([tender(1, 2), tender(2, 2)])
        self.assertEqual(state["pending_notifications"], [])

    def test_results_queued_when_winners_published(self):
        self.run_with([tender(1, 3)])
        self.fetch_details.return_value = details(1, [("Winner Ltd", 2824860.0)])
        state = self.run_with([tender(1, 5)])
        self.assertEqual(self.pending_keys(state), ["results:1"])
        self.assertEqual(state["pending_notifications"][0]["winners"],
                         [{"lot": "1", "winner": "Winner Ltd", "amount": 2824860.0}])
        self.assertEqual(state["awaiting_results"], {})

    def test_status_change_without_winners_waits_for_winners(self):
        self.run_with([tender(1, 3)])
        self.fetch_details.return_value = details(1)
        state = self.run_with([tender(1, 5)])
        self.assertEqual(state["pending_notifications"], [])
        self.assertIn("1", state["awaiting_results"])

        self.fetch_details.return_value = details(1, [("Winner", 100.0)])
        state = self.run_with([tender(1, 5)], now=NOW + timedelta(days=1))
        self.assertEqual(self.pending_keys(state), ["results:1"])
        self.assertEqual(state["awaiting_results"], {})

    def test_awaiting_results_expires(self):
        self.run_with([tender(1, 3)])
        self.fetch_details.return_value = details(1)
        self.run_with([tender(1, 5)])
        state = self.run_with([tender(1, 5)], now=NOW + timedelta(days=monitor.AWAITING_RESULTS_MAX_DAYS + 1))
        self.assertEqual(state["awaiting_results"], {})
        self.assertEqual(state["pending_notifications"], [])

    def test_details_failure_keeps_tender_awaiting(self):
        self.run_with([tender(1, 3)])
        self.fetch_details.side_effect = rmi_api.ApiError("boom")
        state = self.run_with([tender(1, 5)])
        self.assertIn("1", state["awaiting_results"])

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

        self.fetch_tenders.side_effect = None
        state = self.run_with([tender(1, 2)])
        self.assertEqual(state["consecutive_failures"], 0)


if __name__ == "__main__":
    unittest.main()
