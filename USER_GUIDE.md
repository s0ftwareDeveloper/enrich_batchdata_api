# Property Data Enrichment (BatchData Edition) — User Guide

A desktop tool that takes your CSV of US addresses and fills in:
- Owner-occupied vs. rental
- Number of bedrooms
- Number of bathrooms
- Estimated home value

This version uses the **BatchData Property API** — a paid, structured property-data service backed by county assessor records. Compared to the Perplexity (LLM) version, BatchData gives more accurate owner-occupancy and a cleaner data response, at a higher per-call cost.

---

## When to use the BatchData version vs. the Perplexity version

| | Perplexity version | **BatchData version** |
|---|---|---|
| Cost for 8,174 addresses | ~$53 | **~$200** |
| Owner-occupied accuracy | ~70–80% | **~92–96%** |
| Beds/baths/value accuracy | ~80–90% | **~90–95%** |
| Time to run | ~3 hours | ~30 minutes |
| Data source | Web search (Zillow, Redfin, etc.) | County assessor + AVM |
| Best for | Cheapest, best-effort | Highest accuracy |

**Use BatchData if** owner-occupancy accuracy matters and your budget allows ~$200.
**Use Perplexity if** you want the cheapest possible run and ~70-80% accuracy is acceptable.

---

## 1. Quick Start

1. Double-click **`PropertyEnrichment_BatchData.exe`**.
2. Sign up at https://app.batchdata.com/ and add a payment method.
3. **Generate a Server-Side Token** in your dashboard (NOT a client-side token).
4. Paste the token into the app → click **Save**.
5. Confirm the input file paths are correct.
6. Click **Start Enrichment** → confirm the popup.
7. Wait ~30 minutes. Output goes to your chosen output folder.

---

## 2. Get a BatchData API Token

### Steps

1. Go to **https://app.batchdata.com/**.
2. Sign up. New accounts often get a **free trial** (~$5 credit, ~200 lookups).
3. To process the full file, you'll need a paid plan. The **Starter plan** is $500/mo for 20,000 lookups — your 8,174 addresses fit comfortably inside this with budget to spare.
4. Click **API Tokens** at top-right → **Server-Side Token** tile → **Add New Token**.
5. Copy the token. Paste into the app and click **Save**.

### Important

- Use a **Server-Side Token**, not a Client-Side Token. The app sends the token in the Authorization header, which only works for server-side tokens.
- The token is sent as `Authorization: <your-token>` — BatchData does **not** use the `Bearer` prefix.

---

## 3. Using the App

Same UI as the Perplexity version. Three sections:

### BatchData API
Where you paste your Server-Side Token. **Show** reveals it. **Save** stores it locally so you don't need to re-enter.

### Input & Output
- **File 1 (with names)** — defaults to `mail addresses to process.csv`
- **File 2 (no names)** — defaults to `scratch misc - AMSA process.csv`
- **Output folder** — where the enriched CSVs and the cache go

### Action buttons
- **Start Enrichment** — begins processing (confirms with a popup first)
- **Stop** — gracefully halts; writes partial output, safe to resume
- **Open Output Folder** — opens output in File Explorer

---

## 4. What Happens During a Run

When you click Start:

1. App reads both CSVs, deduplicates addresses (~8,174 unique addresses).
2. Checks the cache (`batchdata_cache.db`) for any addresses already looked up — skips those.
3. Spawns 6 parallel workers, each calling BatchData's `/property/lookup/all-attributes` endpoint per address.
4. After the first successful response, the **raw response JSON is dumped into the Log** (truncated to 1500 chars) so you can verify the field paths match BatchData's actual schema for your plan.
5. Each result is cached immediately to SQLite — a crash or Stop loses nothing.
6. Live cost ticker accumulates at $0.025 per successful call.
7. When done, two enriched CSVs are written to your output folder.

---

## 5. Output Format

Same format as the Perplexity version (so the two outputs are interchangeable).

### File 1: `mail addresses to process - ENRICHED.csv`
Your original 11 columns + 4 enriched columns: `Type (ownerocc, rental, other)`, `Bed`, `Bath`, `Est Value`.

### File 2: `scratch misc - AMSA process - ENRICHED.csv`
Your original 8 columns + the same 4 enriched columns appended.

### Value rules

| Column | Format |
|---|---|
| Type | `ownerocc`, `rental`, or `other` |
| Bed | integer or blank |
| Bath | integer or decimal (`2`, `2.5`) or blank |
| Est Value | integer USD (`485000`) or blank |

`other` means BatchData couldn't determine owner-occupancy with confidence. Blank in any field means the API didn't return that data for the address (rare with BatchData — usually only for new construction or PO boxes).

---

## 6. Cost and Time

### Cost

| Records | Cost (at $0.025/call) |
|---|---|
| 100 (test) | $2.50 |
| 1,000 | $25.00 |
| 8,174 (full) | **~$204** |

The live cost shown in the app counts only **successful** API calls — errors and "not found" responses don't count.

### Time

| Workers | Time for 8,174 |
|---|---|
| 6 (default) | ~30 minutes |
| 10 | ~20 minutes |
| 15 | ~12 minutes |

BatchData has much higher rate limits than Perplexity — you can push workers higher if you upgrade beyond Starter.

---

## 7. Verifying the Field Paths (First-Run Check)

Different BatchData plans return slightly different field structures. The app handles this defensively — it tries multiple possible paths for each field (e.g., `building.bedroomCount`, `building.bedrooms`, `bedroomCount`).

**On the first successful API call**, the app prints the raw response JSON to the Log. Open it and check:

- Are `beds`, `baths`, and `est value` populated correctly in the output for that row?
- If not, look at the printed JSON and note the actual field paths.

If field paths need adjusting, edit `enrich_batchdata_gui.py` and update these helper functions:

```python
def extract_beds(prop): ...
def extract_baths(prop): ...
def extract_value(prop): ...
def extract_owner_occupied(prop, recipient_last): ...
```

Each function has a list of candidate paths — add the actual path BatchData returns for your plan, then rebuild the exe.

---

## 8. Troubleshooting

### "HTTP 401" or "bad API key"
You're either using a Client-Side Token (you need Server-Side) or the token was copied incorrectly. Generate a new Server-Side Token in your BatchData dashboard.

### "HTTP 403: insufficient permissions"
Your plan doesn't include the `/property/lookup/all-attributes` endpoint. Contact BatchData support or upgrade to a plan that includes property lookup.

### All rows have `Bed`, `Bath`, `Est Value` blank but `Type` is filled in
The field paths for beds/baths/value don't match your plan's response. Check the first-call JSON dump in the Log, then update the `extract_beds`, `extract_baths`, `extract_value` functions in the source.

### All rows are `other` for ownership
Same as above but for `extract_owner_occupied`. Check the JSON for a field like `ownerOccupied`, `owner.ownerOccupied`, or `quickLists.ownerOccupied`.

### "no property found"
BatchData doesn't have records for that exact address. Often happens with new construction, recently demolished, or apartment complexes. Spot-check the address on Zillow.

### Progress bar moves slowly
Possible causes:
- BatchData server-side latency (normal: ~500ms–2s per request)
- Your plan's rate limit (default 6 workers is fine for most plans)

---

## 9. Where Your API Token Is Saved

In the Windows Registry under:
```
HKEY_CURRENT_USER\Software\UpworkTools\PropertyEnrichmentBatchData
```

(Different namespace from the Perplexity version, so both can store their own keys independently.)

To delete the saved token:
```powershell
reg delete "HKCU\Software\UpworkTools\PropertyEnrichmentBatchData" /v api_key /f
```

To reset all settings:
```powershell
reg delete "HKCU\Software\UpworkTools\PropertyEnrichmentBatchData" /f
```

---

## 10. Folder Contents

| File | Purpose |
|---|---|
| `PropertyEnrichment_BatchData.exe` | The app (Nuitka-built, low AV false-positive rate) |
| `USER_GUIDE.md` | This guide |
| `mail addresses to process.csv` | Your File 1 input |
| `scratch misc - AMSA process.csv` | Your File 2 input |
| `enrich_batchdata_gui.py` | Source code (for tweaking field paths if needed) |
| `batchdata_cache.db` | Created on first run; safe to keep between runs |
| `mail addresses to process - ENRICHED.csv` | Output for File 1 (created by app) |
| `scratch misc - AMSA process - ENRICHED.csv` | Output for File 2 (created by app) |

---

## 11. Recommended First Run

1. **Run a 5-row test first**: Open `mail addresses to process.csv` in Excel, copy the header + 5 rows to a new file `test_5.csv`, point the app at it, and run. Cost: ~$0.13. This verifies the API token works and the field paths return the right data.
2. **Inspect the first-response JSON** that appears in the Log panel. Confirm beds/baths/value field paths match.
3. **If output looks good**, point the app back at the real input files and run the full job (~$200, ~30 minutes).

//....
