import truststore
truststore.inject_into_ssl()

import sys
import requests
import json

URL = "https://apps.land.gov.il/michrazimsite/api/SearchApi/Search"

payload = {
    "Uchlusiya": [],
    "ActiveQuickSearch": False,
    "ActiveMichraz": False
}

headers = {
    "Accept": "application/json, text/plain, */*",
    "Content-Type": "application/json",
    "Origin": "https://apps.land.gov.il",
    "Referer": "https://apps.land.gov.il/michrazimsite/"
}

try:
    response = requests.post(
        URL,
        json=payload,
        headers=headers,
        timeout=60
    )

    print("Status:", response.status_code)
    print("Content-Type:", response.headers.get("Content-Type"))
    print("Response size:", len(response.content), "bytes")

    response.raise_for_status()
    data = response.json()

    print("Response type:", type(data).__name__)

    if not isinstance(data, list) or not data:
        raise ValueError("Expected a non-empty list of tenders")

    print("Total tenders:", len(data))
    print("First tender:")
    print(json.dumps(data[0], indent=2, ensure_ascii=False))

    with open("rami_data.json", "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

    print("Data saved successfully")

except Exception as e:
    print("Error:", str(e))
    sys.exit(1)
