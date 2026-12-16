"""Single monitoring run: fetch tenders, detect changes, queue and deliver notifications."""
import logging
import os
import sys
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import notifier
import rmi_api
import state as state_store
from detector import detect_changes

ISRAEL_TZ = ZoneInfo("Asia/Jerusalem")
STATE_PATH = os.environ.get("STATE_FILE", "state/state.json")
# Stop polling a result candidate's details if no winners appear within this window.
AWAITING_RESULTS_MAX_DAYS = 45
DETAILS_REQUEST_DELAY_SECONDS = 1.5
FAILURE_ALERT_THRESHOLD = 3
# New tenders are always tracked (needed to spot their results later) but only emailed when enabled.
NOTIFY_NEW_TENDERS = os.environ.get("NOTIFY_NEW_TENDERS", "").lower() == "true"

log = logging.getLogger("monitor")


def now_israel():
    return datetime.now(ISRAEL_TZ)


def queue_event(state, event_type, tender, detected_at, winners=None):
    key = f"{event_type}:{tender['MichrazID']}"
    if key in state["sent"] or any(e["key"] == key for e in state["pending_notifications"]):
        log.info("Skipping duplicate event %s", key)
        return
    state["pending_notifications"].append({
        "key": key,
        "type": event_type,
        "detected_at": detected_at.isoformat(),
        "tender": tender,
        "winners": winners or [],
    })
    log.info("Detected %s", key)


def check_awaiting_results(state, now):
    for key, entry in list(state["awaiting_results"].items()):
        try:
            details = rmi_api.fetch_details(int(key))
        except rmi_api.ApiError as e:
            log.warning("Could not fetch details for tender %s, will retry next run: %s", key, e)
            continue
        finally:
            time.sleep(DETAILS_REQUEST_DELAY_SECONDS)

        winners = rmi_api.extract_winners(details)
        if winners:
            queue_event(state, "results", entry["tender"], now, winners)
            del state["awaiting_results"][key]
        elif now - datetime.fromisoformat(entry["since"]) > timedelta(days=AWAITING_RESULTS_MAX_DAYS):
            log.warning("Tender %s has no published winners after %d days; no longer checking",
                        key, AWAITING_RESULTS_MAX_DAYS)
            del state["awaiting_results"][key]
        else:
            log.info("Tender %s is in a result status but has no published winners yet", key)


def deliver_pending(state, now):
    """Email all pending events. Returns False if delivery failed (events stay pending)."""
    events = state["pending_notifications"]
    if not events:
        return True
    try:
        cities, designations = rmi_api.fetch_lookups()
    except rmi_api.ApiError as e:
        log.warning("Could not load city/designation names, sending without them: %s", e)
        cities, designations = {}, {}
    try:
        notifier.send_events(events, cities, designations)
    except notifier.EmailError as e:
        log.error("Email delivery failed; %d notification(s) kept pending for the next run: %s", len(events), e)
        return False
    for event in events:
        state["sent"][event["key"]] = now.isoformat()
    state["pending_notifications"] = []
    return True


def maybe_send_failure_alert(state, error):
    if state["consecutive_failures"] < FAILURE_ALERT_THRESHOLD or state["failure_alert_sent"]:
        return
    try:
        notifier.send_failure_alert(state["consecutive_failures"], error, state["last_success_at"])
        state["failure_alert_sent"] = True
    except notifier.EmailError as e:
        log.error("Could not send failure alert: %s", e)


def run(state_path=STATE_PATH, now=None):
    now = now or now_israel()
    state = state_store.load(state_path)

    try:
        tenders = rmi_api.fetch_tenders()
    except rmi_api.ApiError as e:
        state["consecutive_failures"] += 1
        log.error("Check failed (%d consecutive): %s", state["consecutive_failures"], e)
        maybe_send_failure_alert(state, str(e))
        state_store.save(state_path, state)
        return False

    if not state["tenders"]:
        state["baseline_at"] = now.isoformat()
        log.info("No saved state: recording %d tenders as the baseline without notifying", len(tenders))
    else:
        new_tenders, result_candidates = detect_changes(state["tenders"], tenders)
        log.info("Fetched %d tenders: %d new, %d entered a result status",
                 len(tenders), len(new_tenders), len(result_candidates))
        if NOTIFY_NEW_TENDERS:
            for tender in new_tenders:
                queue_event(state, "new_tender", tender, now)
        for tender in result_candidates:
            state["awaiting_results"].setdefault(str(tender["MichrazID"]),
                                                 {"since": now.isoformat(), "tender": tender})

    check_awaiting_results(state, now)

    state["tenders"].update({str(t["MichrazID"]): t["StatusMichraz"] for t in tenders})
    state["last_success_at"] = now.isoformat()
    state["consecutive_failures"] = 0
    state["failure_alert_sent"] = False

    delivered = deliver_pending(state, now)
    state_store.save(state_path, state)
    return delivered


def send_test_email():
    """Email the most recently decided live tender with its winners as a sample, without touching the state."""
    tenders = rmi_api.fetch_tenders()
    decided = sorted((t for t in tenders if t["StatusMichraz"] == 5 and t.get("VaadaDate")),
                     key=lambda t: t["VaadaDate"], reverse=True)
    for tender in decided[:10]:
        winners = rmi_api.extract_winners(rmi_api.fetch_details(tender["MichrazID"]))
        if winners:
            break
        time.sleep(DETAILS_REQUEST_DELAY_SECONDS)
    else:
        raise RuntimeError("No recent tender with published winners found for the sample email")
    event = {"key": "test", "type": "results", "detected_at": now_israel().isoformat(),
             "tender": tender, "winners": winners}
    cities, designations = rmi_api.fetch_lookups()
    text_body, html_body = notifier.build_bodies([event], cities, designations)
    notifier.send_email("[בדיקה] " + notifier.build_subject([event]), text_body, html_body)


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if "--test-email" in sys.argv:
        send_test_email()
        return 0
    return 0 if run() else 1


if __name__ == "__main__":
    sys.exit(main())
