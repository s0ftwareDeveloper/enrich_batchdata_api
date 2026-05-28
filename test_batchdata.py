"""
BatchData API Diagnostic Script

Spends ~$0.025 to make ONE real API call and verifies the integration
before you commit to the full ~$200 run.

Usage:
    pip install requests
    python test_batchdata.py YOUR_API_TOKEN

What it does:
    1. Tries multiple base URLs (api.batchdata.com, api.batchdata.io)
    2. Tries multiple auth styles ('<token>' and 'Bearer <token>')
    3. Tries multiple request body formats (nested {address:{}} and flat)
    4. Prints the FULL raw response of the first successful call
    5. Reports which combination worked + which extract_* paths found data
    6. Tells you exactly what to update in enrich_batchdata_gui.py if any
"""

import json
import sys
import requests


# Test address: pick one from your input file
TEST_ADDR = {
    "street": "1330 SEWARD AVE",
    "city": "SITKA",
    "state": "AK",
    "zip": "99835",
}

# Candidate API configurations to probe
ENDPOINTS = [
    "https://api.batchdata.com/api/v1/property/lookup/all-attributes",
    "https://api.batchdata.com/api/v1/property/lookup",
    "https://api.batchdata.io/v1/properties/summary",
]

AUTH_STYLES = [
    ("raw token", lambda tok: tok),
    ("Bearer", lambda tok: f"Bearer {tok}"),
]

BODY_FORMATS = [
    ("nested requests/address (camelCase street)", {
        "requests": [{
            "address": {
                "street": TEST_ADDR["street"],
                "city": TEST_ADDR["city"],
                "state": TEST_ADDR["state"],
                "zip": TEST_ADDR["zip"],
            }
        }]
    }),
    ("nested requests/address (postalCode)", {
        "requests": [{
            "address": {
                "street": TEST_ADDR["street"],
                "city": TEST_ADDR["city"],
                "state": TEST_ADDR["state"],
                "postalCode": TEST_ADDR["zip"],
            }
        }]
    }),
    ("flat streetAddress/postalCode", {
        "streetAddress": TEST_ADDR["street"],
        "city": TEST_ADDR["city"],
        "state": TEST_ADDR["state"],
        "postalCode": TEST_ADDR["zip"],
    }),
    ("flat street/zip", {
        "street": TEST_ADDR["street"],
        "city": TEST_ADDR["city"],
        "state": TEST_ADDR["state"],
        "zip": TEST_ADDR["zip"],
    }),
]





def try_call(url, auth_label, auth_value, body_label, body):
    headers = {
        "Authorization": auth_value,
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    print(f"\n  Trying: {url}")
    print(f"          auth={auth_label}, body={body_label}")
    try:
        r = requests.post(url, json=body, headers=headers, timeout=30)
        print(f"          HTTP {r.status_code}")
        if r.status_code == 200:
            return r
        # Print short error so we can interpret
        msg = (r.text or "")[:300].replace("\n", " ")
        print(f"          error: {msg}")
        return None
    except Exception as e:
        print(f"          exception: {type(e).__name__}: {e}")
        return None


def find_paths_for_value(d, target_keys, prefix=""):
    """Walk dict and report all paths whose key matches one of target_keys (case-insensitive)."""
    found = []
    if isinstance(d, dict):
        for k, v in d.items():
            path = f"{prefix}.{k}" if prefix else k
            if k.lower() in target_keys:
                found.append((path, repr(v)[:80]))
            if isinstance(v, (dict, list)):
                found.extend(find_paths_for_value(v, target_keys, path))
    elif isinstance(d, list) and d:
        # Sample first item
        found.extend(find_paths_for_value(d[0], target_keys, f"{prefix}[0]"))
    return found


def main():
    if len(sys.argv) < 2:
        sys.exit("Usage: python test_batchdata.py YOUR_API_TOKEN")
    token = sys.argv[1].strip()

    print("=" * 68)
    print("BatchData API Diagnostic")
    print("=" * 68)
    print(f"Token (first 8 chars): {token[:8]}...")
    print(f"Test address: {TEST_ADDR['street']}, {TEST_ADDR['city']}, {TEST_ADDR['state']} {TEST_ADDR['zip']}")
    print()

    success = None
    for url in ENDPOINTS:
        for auth_label, auth_fn in AUTH_STYLES:
            for body_label, body in BODY_FORMATS:
                r = try_call(url, auth_label, auth_fn(token), body_label, body)
                if r is not None:
                    success = (url, auth_label, body_label, r)
                    break
            if success:
                break
        if success:
            break

    if not success:
        print()
        print("=" * 68)
        print("FAIL: No combination returned HTTP 200.")
        print("=" * 68)
        print("Possible causes:")
        print("  - Token is invalid (regenerate a Server-Side Token in the dashboard)")
        print("  - Account has no credit / plan doesn't include property/lookup")
        print("  - All probed endpoints are wrong (contact BatchData support)")
        sys.exit(1)

    url, auth_label, body_label, response = success
    data = response.json()

    print()
    print("=" * 68)
    print("SUCCESS")
    print("=" * 68)
    print(f"  Endpoint:       {url}")
    print(f"  Auth header:    Authorization: {auth_label}")
    print(f"  Request body:   {body_label}")
    print()
    print("=" * 68)
    print("FULL RESPONSE (first 4000 chars)")
    print("=" * 68)
    pretty = json.dumps(data, indent=2)
    print(pretty[:4000] + ("\n...[truncated]" if len(pretty) > 4000 else ""))

    print()
    print("=" * 68)
    print("FIELD-PATH DETECTION")
    print("=" * 68)

    targets = {
        "bedrooms / beds": {"bedroomcount", "bedrooms", "beds"},
        "bathrooms / baths": {"bathroomcount", "bathrooms", "baths", "totalbathrooms"},
        "estimated value": {"estimatedvalue", "totalmarketvalue", "avm", "marketvalue", "totalvalue"},
        "owner occupied": {"owneroccupied", "occupied"},
        "owner name": {"owner", "ownername", "name", "lastname", "fullname"},
    }

    for label, keys in targets.items():
        paths = find_paths_for_value(data, keys)
        print(f"\n  {label}:")
        if not paths:
            print(f"    (no matching keys found — field may be missing for this address)")
        else:
            for path, sample in paths[:8]:
                print(f"    {path:45s}  =  {sample}")

    print()
    print("=" * 68)
    print("WHAT TO DO NEXT")
    print("=" * 68)
    print(f"  1. Open enrich_batchdata_gui.py")
    print(f"  2. Update BATCHDATA_URL near the top to:  {url}")
    print(f"  3. If auth was 'Bearer' (not 'raw token'), change the line")
    print(f"     in query_batchdata():  '\"Authorization\": api_key'")
    print(f"     to:                    '\"Authorization\": f\"Bearer {{api_key}}\"'")
    print(f"  4. If body format was different from default, update the payload in")
    print(f"     query_batchdata() to match: {body_label}")
    print(f"  5. Update extract_beds/extract_baths/extract_value/extract_owner_occupied")
    print(f"     with the field paths shown above (if different from defaults)")
    print()
    print(f"  Cost of this test: $0.025")
    print()


if __name__ == "__main__":
    main()
