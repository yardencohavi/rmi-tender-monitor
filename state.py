"""Persistent monitor state stored as a single JSON file."""
import json
import os

# "fast" recipients get every check's results; "digest" recipients get a combined email at intervals.
GROUPS = ("fast", "digest")


def empty_state():
    return {
        "version": 2,
        "baseline_at": None,
        "last_success_at": None,
        "consecutive_failures": 0,
        "failure_alert_sent": False,
        # {str(MichrazID): StatusMichraz}. Entries are never removed, so a tender that
        # temporarily disappears from the API is not reported as new when it returns.
        "tenders": {},
        # {str(MichrazID): {"since": iso, "tender": {...}}}: entered a result status, winners not listed yet.
        "awaiting_results": {},
        # {group: [event, ...]}: detected events not yet delivered to that group.
        "pending_notifications": {group: [] for group in GROUPS},
        # {"<group>|<event key>": delivered_at iso}.
        "sent": {},
        "last_digest_sent_at": None,
    }


def _upgrade_v1(state):
    """Version 1 had one recipient list: its events count as pending/sent for every group."""
    pending = state["pending_notifications"]
    state["pending_notifications"] = {group: list(pending) for group in GROUPS}
    state["sent"] = {f"{group}|{key}": sent_at for key, sent_at in state["sent"].items() for group in GROUPS}
    state["version"] = 2
    return state


def load(path):
    if not os.path.exists(path):
        return empty_state()
    with open(path, encoding="utf-8") as f:
        state = json.load(f)
    if state.get("version", 1) == 1:
        state = _upgrade_v1(state)
    return {**empty_state(), **state}


def save(path, state):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp_path = f"{path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1, sort_keys=True)
        f.write("\n")
    os.replace(tmp_path, path)
