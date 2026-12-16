"""Client for the Israel Land Authority (RMI) tenders API."""
import logging
import time

import truststore

truststore.inject_into_ssl()

import requests  # noqa: E402  (must be imported after truststore injection)

BASE_URL = "https://apps.land.gov.il/michrazimsite/api"
TENDER_PAGE_URL = "https://apps.land.gov.il/michrazimsite/#/michraz/{}"

HEADERS = {
    "Accept": "application/json, text/plain, */*",
    "Content-Type": "application/json",
    "Origin": "https://apps.land.gov.il",
    "Referer": "https://apps.land.gov.il/michrazimsite/",
}

# ActiveMichraz must be null: false returns only closed tenders, true only active ones.
SEARCH_ALL_PAYLOAD = {"Uchlusiya": [], "ActiveQuickSearch": False, "ActiveMichraz": None}

TIMEOUT = (15, 90)
MAX_ATTEMPTS = 4
BACKOFF_SECONDS = 5
# The full list held ~10,700 tenders in Dec 2026; anything far below that is a broken response.
MIN_EXPECTED_TENDERS = 5000

log = logging.getLogger(__name__)


class ApiError(Exception):
    pass


def _request(method, path, **kwargs):
    url = f"{BASE_URL}/{path}"
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            response = requests.request(method, url, headers=HEADERS, timeout=TIMEOUT, **kwargs)
            response.raise_for_status()
            return response.json()
        except (requests.RequestException, ValueError) as e:
            if attempt == MAX_ATTEMPTS:
                raise ApiError(f"{method} {path} failed after {attempt} attempts: {e}") from e
            delay = BACKOFF_SECONDS * 2 ** (attempt - 1)
            log.warning("%s %s failed (attempt %d/%d): %s. Retrying in %ds",
                        method, path, attempt, MAX_ATTEMPTS, e, delay)
            time.sleep(delay)


def validate_tenders(data):
    if not isinstance(data, list):
        raise ApiError(f"Expected a list of tenders, got {type(data).__name__}")
    if len(data) < MIN_EXPECTED_TENDERS:
        raise ApiError(f"Only {len(data)} tenders returned (expected at least {MIN_EXPECTED_TENDERS})")
    for item in data:
        if not isinstance(item, dict) or not isinstance(item.get("MichrazID"), int) \
                or not isinstance(item.get("StatusMichraz"), int):
            raise ApiError(f"Malformed tender record: {str(item)[:200]}")
    return data


def fetch_tenders():
    """Return every tender (active and historical) as a list of dicts."""
    return validate_tenders(_request("POST", "SearchApi/Search", json=SEARCH_ALL_PAYLOAD))


def fetch_details(michraz_id):
    data = _request("GET", "MichrazDetailsApi/Get", params={"michrazID": michraz_id})
    if not isinstance(data, dict) or data.get("MichrazID") != michraz_id:
        raise ApiError(f"Unexpected details response for tender {michraz_id}")
    return data


DESIGNATION_TABLE_ID = 318


def fetch_lookups():
    """Return ({city code: name}, {designation code: name}) for display purposes."""
    cities = {c["mtysvSemelYishuv"]: c["mtysvShemYishuv"].strip()
              for c in _request("GET", "YeshuvimApi/Get") if c.get("mtysvShemYishuv")}
    designations = {r["Code"]: r["Value"]
                    for r in _request("GET", "GeneralTablesApi") if r.get("TableID") == DESIGNATION_TABLE_ID}
    return cities, designations


def extract_winners(details):
    """Return one entry per lot that has a published winner or winning amount."""
    winners = []
    for lot in details.get("Tik") or []:
        name = (lot.get("ShemZoche") or "").strip()
        amount = lot.get("SchumZchiya")
        if name or amount:
            winners.append({"lot": (lot.get("MitchamName") or "").strip(), "winner": name, "amount": amount})
    return winners


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    tenders = fetch_tenders()
    log.info("Fetched %d tenders", len(tenders))
