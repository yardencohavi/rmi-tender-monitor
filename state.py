"""Persistent monitor state stored as a single JSON file."""
import json
import os


def empty_state():
    return {
        "version": 1,
        "baseline_at": None,
        "last_success_at": None,
        "consecutive_failures": 0,
        "failure_alert_sent": False,
        # {str(MichrazID): StatusMichraz}. Entries are never removed, so a tender that
        # temporarily disappears from the API is not reported as new when it returns.
        "tenders": {},
        # {str(MichrazID): {"since": iso, "tender": {...}}}: entered a result status, winners not listed yet.
        "awaiting_results": {},
        # Detected events not yet delivered by email.
        "pending_notifications": [],
        # {event key: delivered_at iso}.
        "sent": {},
    }


def load(path):
    if not os.path.exists(path):
        return empty_state()
    with open(path, encoding="utf-8") as f:
        state = json.load(f)
    return {**empty_state(), **state}


def save(path, state):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp_path = f"{path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1, sort_keys=True)
        f.write("\n")
    os.replace(tmp_path, path)
