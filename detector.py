"""Change detection between the saved tender statuses and a fresh API response."""

# 5 = discussed by the tenders committee, 6 = awaiting lottery / plot selection.
# Entering one of these only makes a tender a results *candidate*; results count as
# published once the details endpoint lists winners.
RESULT_STATUSES = {5, 6}


def detect_changes(known_statuses, tenders):
    """Compare tenders against known_statuses ({str(MichrazID): StatusMichraz}).

    Returns (new_tenders, result_candidates), both lists of tender dicts.
    A new tender that already has a result status is only a result candidate.
    """
    new_tenders, result_candidates = [], []
    for tender in tenders:
        key = str(tender["MichrazID"])
        status = tender["StatusMichraz"]
        previous = known_statuses.get(key)
        if status in RESULT_STATUSES:
            if previous not in RESULT_STATUSES:
                result_candidates.append(tender)
        elif previous is None:
            new_tenders.append(tender)
    return new_tenders, result_candidates
