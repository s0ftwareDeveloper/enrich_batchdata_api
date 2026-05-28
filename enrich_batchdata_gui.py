"""
Property Data Enrichment - BatchData edition (PyQt6 desktop UI).

Enriches US residential addresses with beds/baths/estimated value/owner-occupancy
via the BatchData Property Lookup API.

BatchData returns structured, county-assessor-grade data with an explicit
ownerOccupied boolean — generally higher accuracy than LLM web search at the
cost of ~$0.01-0.025 per lookup.

Run:
    pip install requests tqdm PyQt6
    python enrich_batchdata_gui.py
"""

from __future__ import annotations

import csv
import json
import os
import sqlite3
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import requests
from PyQt6.QtCore import QObject, QSettings, Qt, QThread, QUrl, pyqtSignal, pyqtSlot
from PyQt6.QtGui import QDesktopServices, QFont
from PyQt6.QtWidgets import (
    QApplication,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSpinBox,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

# ---------- BatchData config ----------

BATCHDATA_URL = "https://api.batchdata.com/api/v1/property/lookup/all-attributes"
DEFAULT_WORKERS = 6
COST_PER_CALL = 0.16  # observed: $49.98 / 314 successful calls = $0.159 on the all-attributes endpoint


# ---------- Generic helpers ----------

def address_key(addr1: str, city: str, state: str, zip5: str) -> str:
    return f"{(addr1 or '').strip()}|{(city or '').strip()}|{(state or '').strip()}|{(zip5 or '').strip()}".lower()


def deep_get(d: dict, path: str, default=None):
    """Navigate nested dicts via dot path, e.g. 'building.bedroomCount'."""
    cur = d
    for key in path.split("."):
        if isinstance(cur, dict) and key in cur:
            cur = cur[key]
        else:
            return default
    return cur


def extract_first(d: dict, paths: list[str], default=None):
    """Return the first non-empty value from a list of candidate dot paths."""
    for p in paths:
        v = deep_get(d, p)
        if v not in (None, "", [], {}):
            return v
    return default


def find_by_key_substring(d, patterns: list[str]):
    """Recursively walk d. Return the first numeric value at a key whose
    lowercase name contains any of the given substrings. Used as a fallback
    so extraction works regardless of BatchData's exact field path."""
    if isinstance(d, dict):
        for k, v in d.items():
            kl = str(k).lower()
            if any(p in kl for p in patterns):
                if isinstance(v, bool):
                    pass  # skip booleans like hasBedrooms
                elif isinstance(v, (int, float)) and v > 0:
                    return v
                elif isinstance(v, str):
                    try:
                        n = float(v.replace(",", "").replace("$", "").strip())
                        if n > 0:
                            return n
                    except (ValueError, AttributeError):
                        pass
            if isinstance(v, (dict, list)):
                r = find_by_key_substring(v, patterns)
                if r is not None:
                    return r
    elif isinstance(d, list):
        for item in d:
            r = find_by_key_substring(item, patterns)
            if r is not None:
                return r
    return None


# ---------- BatchData API call ----------

def query_batchdata(api_key: str, addr1: str, city: str, state: str, zip5: str) -> dict:
    """Call BatchData property lookup. Returns the property dict or {'_error': '...'}."""
    payload = {
        "requests": [
            {
                "address": {
                    "street": addr1,
                    "city": city,
                    "state": state,
                    "zip": zip5,
                }
            }
        ]
    }
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    last_err = ""
    for attempt in range(3):
        try:
            r = requests.post(BATCHDATA_URL, json=payload, headers=headers, timeout=60)
            if r.status_code == 401 or r.status_code == 403:
                return {"_error": f"HTTP {r.status_code}: bad API key or insufficient permissions"}
            if r.status_code == 429:
                time.sleep(3 * (attempt + 1))
                continue
            r.raise_for_status()
            data = r.json()
            # BatchData response shape:
            #   {"status": {...}, "results": {"properties": [ {...} ]}}
            props = (
                deep_get(data, "results.properties")
                or deep_get(data, "properties")
                or []
            )
            if isinstance(props, list) and props:
                return props[0]
            return {"_error": "no property found"}
        except requests.HTTPError as e:
            last_err = f"HTTP {r.status_code}: {r.text[:200]}"
            if 500 <= r.status_code < 600:
                time.sleep(2 ** attempt)
                continue
            break
        except Exception as e:
            last_err = f"{type(e).__name__}: {e}"
            time.sleep(2 ** attempt)
    return {"_error": last_err}


# ---------- Field extraction (defensive across schema variations) ----------

def extract_beds(prop: dict):
    v = extract_first(prop, [
        "building.bedroomCount",
        "building.bedrooms",
        "building.bedRoomCount",
        "building.numBedrooms",
        "building.numberOfBedrooms",
        "assessment.bedrooms",
        "assessment.bedroomCount",
        "general.bedrooms",
        "bedrooms",
        "bedroomCount",
    ])
    if v is None:
        v = find_by_key_substring(prop, ["bedroom"])
    return v


def extract_baths(prop: dict):
    v = extract_first(prop, [
        "building.bathroomCount",
        "building.bathrooms",
        "building.totalBathrooms",
        "building.bathRoomCount",
        "building.numBathrooms",
        "building.numberOfBathrooms",
        "assessment.bathrooms",
        "assessment.bathroomCount",
        "general.bathrooms",
        "bathrooms",
        "bathroomCount",
    ])
    # Some APIs split full+half: try combining
    if v is None:
        full = extract_first(prop, ["building.fullBathrooms", "fullBathrooms"]) or 0
        half = extract_first(prop, ["building.halfBathrooms", "halfBathrooms"]) or 0
        if full or half:
            v = float(full) + 0.5 * float(half)
    if v is None:
        v = find_by_key_substring(prop, ["bathroom"])
    return v


def extract_value(prop: dict):
    v = extract_first(prop, [
        "valuation.estimatedValue",
        "valuation.equityCurrentEstimatedBalance",
        "valuation.avm",
        "valuation.value",
        "valuation.totalMarketValue",
        "assessment.totalValue",
        "assessment.marketValue",
        "assessment.totalMarketValue",
        "propertyOwnerProfile.propertiesTotalEstimatedValue",
        "estimatedValue",
        "totalMarketValue",
        "avm",
    ])
    if v is None:
        # Fuzzy fallback — look for any key containing common value-ish patterns
        v = find_by_key_substring(prop, [
            "estimatedvalue", "totalmarketvalue", "marketvalue", "avmvalue", "estimatedbalance",
        ])
    return v


def extract_owner_occupied(prop: dict, recipient_last: str | None) -> str:
    """Returns ownerocc | rental | other."""
    # 1) BatchData's `quickLists.ownerOccupied` is the canonical flag
    direct = extract_first(prop, [
        "quickLists.ownerOccupied",
        "owner.ownerOccupied",
        "ownerOccupied",
        "general.ownerOccupied",
    ])
    if direct is True:
        return "ownerocc"
    if direct is False:
        return "rental"

    # 2) BatchData also exposes `quickLists.samePropertyAndMailingAddress`
    same_addr = extract_first(prop, [
        "quickLists.samePropertyAndMailingAddress",
        "samePropertyAndMailingAddress",
    ])
    if same_addr is True:
        return "ownerocc"
    if same_addr is False:
        return "rental"

    # 3) Compare owner mailing address to property address
    owner_street = (extract_first(prop, [
        "owner.mailingAddress.street",
        "owner.address.street",
        "mailingAddress.street",
    ]) or "").lower().strip()
    prop_street = (extract_first(prop, [
        "address.street",
        "propertyAddress.street",
        "address.line1",
    ]) or "").lower().strip()
    if owner_street and prop_street:
        if owner_street == prop_street:
            return "ownerocc"
        else:
            return "rental"

    # 4) Compare owner last name to mail recipient last name
    if recipient_last:
        owner_last = (extract_first(prop, [
            "owner.names.0.last",
            "owner.lastName",
            "owner.fullName",
            "ownerLastName",
        ]) or "").lower()
        if owner_last and recipient_last.lower().strip() in owner_last:
            return "ownerocc"
        if owner_last:
            return "rental"

    return "other"


def clean_num(v):
    if v is None or v == "":
        return ""
    if isinstance(v, (int, float)):
        return v
    s = str(v).replace("$", "").replace(",", "").strip()
    try:
        f = float(s)
        return int(f) if f.is_integer() else f
    except ValueError:
        return ""


# ---------- Background worker ----------

class EnrichmentWorker(QObject):
    progress = pyqtSignal(int, int, float)
    log_msg = pyqtSignal(str)
    finished = pyqtSignal(bool, str)

    def __init__(self, api_key, file1, file2, output_dir, workers):
        super().__init__()
        self.api_key = api_key
        self.file1 = file1
        self.file2 = file2
        self.output_dir = Path(output_dir)
        self.workers = workers
        self._cancel = False
        self._lock = threading.Lock()

    def cancel(self):
        with self._lock:
            self._cancel = True

    @property
    def is_cancelled(self) -> bool:
        with self._lock:
            return self._cancel

    @pyqtSlot()
    def run(self):
        try:
            self._do_run()
        except Exception as e:
            self.log_msg.emit(f"FATAL: {type(e).__name__}: {e}")
            self.finished.emit(False, f"{type(e).__name__}: {e}")

    def _do_run(self):
        cache_path = self.output_dir / "batchdata_cache.db"
        self.log_msg.emit(f"Cache: {cache_path}")
        conn = sqlite3.connect(str(cache_path), check_same_thread=False)
        conn.execute(
            "CREATE TABLE IF NOT EXISTS lookups ("
            "address_key TEXT PRIMARY KEY, "
            "result_json TEXT NOT NULL, "
            "created_at REAL NOT NULL)"
        )
        conn.commit()

        tasks = self._load_inputs()
        unique = {}
        for row in tasks:
            if row["_key"] not in unique:
                unique[row["_key"]] = row

        cached_keys = set()
        stale_error_keys = []
        for k, payload in conn.execute("SELECT address_key, result_json FROM lookups"):
            try:
                if "_error" in json.loads(payload):
                    stale_error_keys.append(k)
                    continue
            except Exception:
                stale_error_keys.append(k)
                continue
            cached_keys.add(k)
        if stale_error_keys:
            conn.executemany("DELETE FROM lookups WHERE address_key = ?", [(k,) for k in stale_error_keys])
            conn.commit()
            self.log_msg.emit(f"Purged {len(stale_error_keys):,} cached error entries (will re-fetch).")
        to_fetch = [(k, r) for k, r in unique.items() if k not in cached_keys]

        self.log_msg.emit(f"Total rows: {len(tasks):,}   Unique: {len(unique):,}")
        self.log_msg.emit(f"Cached: {len(cached_keys):,}   To fetch: {len(to_fetch):,}")

        cost_so_far = 0.0
        cost_lock = threading.Lock()
        completed = 0
        first_logged = False
        first_logged_lock = threading.Lock()

        def fetch_one(item):
            if self.is_cancelled:
                return None
            key, row = item
            zip5 = row.get("_zip5", "")
            addr1 = row.get("_addr1", "")
            city = row.get("_city", "")
            state = row.get("_state", "")
            result = query_batchdata(self.api_key, addr1, city, state, zip5)
            return key, result

        if to_fetch:
            self.log_msg.emit(f"Starting {self.workers} workers...")
            self.progress.emit(0, len(to_fetch), 0.0)

            with ThreadPoolExecutor(max_workers=self.workers) as ex:
                futures = [ex.submit(fetch_one, item) for item in to_fetch]
                for fut in as_completed(futures):
                    if self.is_cancelled:
                        for f2 in futures:
                            f2.cancel()
                        break
                    try:
                        res_tuple = fut.result()
                    except Exception as e:
                        completed += 1
                        self.log_msg.emit(f"  err: {e}")
                        self.progress.emit(completed, len(to_fetch), cost_so_far)
                        continue
                    if res_tuple is None:
                        continue

                    key, result = res_tuple

                    # Dump the first successful response to disk so we can audit
                    # which field paths to use in the extract_* functions.
                    with first_logged_lock:
                        if not first_logged and "_error" not in result:
                            first_logged = True
                            preview = json.dumps(result, indent=2)
                            try:
                                dump_path = self.output_dir / "first_response.json"
                                dump_path.write_text(preview, encoding="utf-8")
                                self.log_msg.emit(f"Saved full first response to: {dump_path.name}")
                            except OSError as e:
                                self.log_msg.emit(f"Could not save first_response.json: {e}")
                            self.log_msg.emit("First response preview (first 1500 chars):")
                            self.log_msg.emit(preview[:1500] + (" ...[truncated — see first_response.json]" if len(preview) > 1500 else ""))

                    is_error = "_error" in result
                    with cost_lock:
                        if not is_error:
                            cost_so_far += COST_PER_CALL

                    if not is_error:
                        conn.execute(
                            "INSERT OR REPLACE INTO lookups "
                            "(address_key, result_json, created_at) VALUES (?, ?, ?)",
                            (key, json.dumps(result), time.time()),
                        )
                        conn.commit()
                    else:
                        err_preview = str(result.get("_error", ""))[:120]
                        self.log_msg.emit(f"  fail (not cached): {err_preview}")

                    completed += 1
                    self.progress.emit(completed, len(to_fetch), cost_so_far)
                    if completed % 100 == 0:
                        self.log_msg.emit(f"  {completed:,}/{len(to_fetch):,} fetched")

        self.log_msg.emit("Writing output CSVs from cache...")
        results_map = {
            k: json.loads(r) for k, r in conn.execute("SELECT address_key, result_json FROM lookups")
        }
        out1 = self.output_dir / "mail addresses to process - ENRICHED.csv"
        out2 = self.output_dir / "scratch misc - AMSA process - ENRICHED.csv"

        if self.file1 and Path(self.file1).exists():
            self._write_file1(tasks, results_map, out1)
            self.log_msg.emit(f"Wrote: {out1.name}")
        if self.file2 and Path(self.file2).exists():
            self._write_file2(tasks, results_map, out2)
            self.log_msg.emit(f"Wrote: {out2.name}")

        conn.close()

        msg = f"Made {completed:,} API calls."
        if self.is_cancelled:
            self.finished.emit(False, f"Stopped. Partial output written. {msg} Re-run to resume.")
        else:
            self.finished.emit(True, f"Complete. {msg}")

    def _load_inputs(self):
        tasks = []
        if self.file1 and Path(self.file1).exists():
            self.log_msg.emit(f"Loading File 1: {Path(self.file1).name}")
            with open(self.file1, "r", encoding="utf-8-sig", newline="") as f:
                for row in csv.DictReader(f):
                    zip5 = (row.get("ZIP") or "").split("-")[0].strip()
                    row["_source"] = "file1"
                    row["_addr1"] = (row.get("ADDRESS 1") or "").strip()
                    row["_city"] = (row.get("CITY") or "").strip()
                    row["_state"] = (row.get("STATE") or "").strip()
                    row["_zip5"] = zip5
                    row["_key"] = address_key(row["_addr1"], row["_city"], row["_state"], zip5)
                    tasks.append(row)
        if self.file2 and Path(self.file2).exists():
            self.log_msg.emit(f"Loading File 2: {Path(self.file2).name}")
            with open(self.file2, "r", encoding="utf-8-sig", newline="") as f:
                for row in csv.DictReader(f):
                    zip5 = (row.get("ZIP") or "").split("-")[0].strip()
                    row["_source"] = "file2"
                    row["_addr1"] = (row.get("ADDRESS1") or "").strip()
                    row["_city"] = (row.get("CITY") or "").strip()
                    row["_state"] = (row.get("STATE") or "").strip()
                    row["_zip5"] = zip5
                    row["_key"] = address_key(row["_addr1"], row["_city"], row["_state"], zip5)
                    tasks.append(row)
        return tasks

    def _write_file1(self, tasks, results_map, out_path):
        rows = [t for t in tasks if t["_source"] == "file1"]
        fieldnames = [
            "FIRST NAME", "LAST NAME", "ADDRESS 1", "ADDRESS 2", "CITY", "STATE",
            "ZIP", "ZIP4", "CARRIER ROUTE", "DPBC", "ZIP-ZIP+4",
            "Type (ownerocc, rental, other)", "Bed", "Bath", "Est Value",
        ]
        with open(out_path, "w", encoding="utf-8", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
            writer.writeheader()
            for row in rows:
                prop = results_map.get(row["_key"], {})
                if "_error" in prop:
                    row["Type (ownerocc, rental, other)"] = "other"
                    row["Bed"] = row["Bath"] = row["Est Value"] = ""
                else:
                    row["Type (ownerocc, rental, other)"] = extract_owner_occupied(prop, row.get("LAST NAME"))
                    row["Bed"] = clean_num(extract_beds(prop))
                    row["Bath"] = clean_num(extract_baths(prop))
                    row["Est Value"] = clean_num(extract_value(prop))
                writer.writerow(row)

    def _write_file2(self, tasks, results_map, out_path):
        rows = [t for t in tasks if t["_source"] == "file2"]
        fieldnames = [
            "ADDRESS1", "ADDRESS2", "CITY", "STATE", "ZIP", "DELIVERYPO", "CHCKDGT", "CRRT",
            "Type (ownerocc, rental, other)", "Bed", "Bath", "Est Value",
        ]
        with open(out_path, "w", encoding="utf-8", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
            writer.writeheader()
            for row in rows:
                prop = results_map.get(row["_key"], {})
                if "_error" in prop:
                    row["Type (ownerocc, rental, other)"] = "other"
                    row["Bed"] = row["Bath"] = row["Est Value"] = ""
                else:
                    row["Type (ownerocc, rental, other)"] = extract_owner_occupied(prop, None)
                    row["Bed"] = clean_num(extract_beds(prop))
                    row["Bath"] = clean_num(extract_baths(prop))
                    row["Est Value"] = clean_num(extract_value(prop))
                writer.writerow(row)


# ---------- Drag-and-drop file input ----------

class DropLineEdit(QLineEdit):
    """QLineEdit that accepts a dropped CSV file path."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.setAcceptDrops(True)

    def _dropped_csv(self, event):
        if not event.mimeData().hasUrls():
            return None
        urls = event.mimeData().urls()
        if not urls:
            return None
        path = urls[0].toLocalFile()
        if path and path.lower().endswith(".csv"):
            return path
        return None

    def dragEnterEvent(self, event):
        if self._dropped_csv(event):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event):
        if self._dropped_csv(event):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event):
        path = self._dropped_csv(event)
        if path:
            self.setText(path)
            event.acceptProposedAction()
        else:
            event.ignore()


# ---------- Main window ----------

STYLE = """
/* ---- App canvas ---- */
QMainWindow, QWidget#central { background: #f3f4f6; }

/* ---- Dialogs (QMessageBox, generic dialogs) — force light theme ---- */
QMessageBox, QDialog {
    background: #ffffff;
    color: #111827;
}
QMessageBox QLabel, QDialog QLabel {
    background: transparent;
    color: #111827;
    font-size: 10pt;
}
QMessageBox QPushButton, QDialog QPushButton {
    background: #ffffff;
    color: #111827;
    border: 1px solid #d1d5db;
    border-radius: 6px;
    padding: 6px 18px;
    min-width: 70px;
    min-height: 24px;
    max-height: 24px;
    font-weight: 500;
}
QMessageBox QPushButton:hover, QDialog QPushButton:hover {
    background: #f3f4f6;
    border-color: #9ca3af;
}
QMessageBox QPushButton:default, QDialog QPushButton:default {
    background: #4f46e5;
    color: #ffffff;
    border: 1px solid #4338ca;
}
QMessageBox QPushButton:default:hover, QDialog QPushButton:default:hover {
    background: #4338ca;
}

/* ---- Section cards ---- */
QGroupBox {
    background: #ffffff;
    border: 1px solid #e5e7eb;
    border-radius: 10px;
    margin-top: 22px;
    padding: 22px 18px 18px 18px;
    font-size: 11pt;
    font-weight: 600;
    color: #111827;
}
QGroupBox::title {
    subcontrol-origin: margin;
    subcontrol-position: top left;
    left: 14px;
    top: 2px;
    padding: 3px 12px;
    color: #4338ca;
    background: #eef2ff;
    border-radius: 6px;
    font-weight: 700;
    font-size: 8pt;
    letter-spacing: 0.6px;
}

/* ---- Labels ---- */
QLabel { color: #374151; background: transparent; }

/* ---- Text inputs ---- */
QLineEdit {
    background: #ffffff;
    border: 1px solid #d1d5db;
    border-radius: 6px;
    padding: 8px 12px;
    min-height: 22px;
    max-height: 22px;
    color: #111827;
    selection-background-color: #c7d2fe;
}
QLineEdit:focus    { border: 1px solid #6366f1; }
QLineEdit:disabled { background: #f9fafb; color: #9ca3af; }

/* ---- Secondary buttons (Browse, etc.) ---- */
QPushButton {
    background: #ffffff;
    color: #374151;
    border: 1px solid #d1d5db;
    border-radius: 6px;
    padding: 8px 16px;
    min-height: 22px;
    max-height: 22px;
    font-weight: 500;
}
QPushButton:hover    { background: #f9fafb; border-color: #9ca3af; }
QPushButton:pressed  { background: #f3f4f6; }
QPushButton:disabled { background: #f3f4f6; color: #9ca3af; border-color: #e5e7eb; }
QPushButton:checked  { background: #eef2ff; color: #4338ca; border-color: #c7d2fe; }

/* ---- Compact buttons (Show, Save) — tighter padding so short labels don't clip ---- */
QPushButton#compact {
    padding: 8px 8px;
}

/* ---- Number spin box (Workers) — same height, white bg, black text ---- */
QSpinBox {
    background: #ffffff;
    color: #000000;
    border: 1px solid #d1d5db;
    border-radius: 6px;
    padding: 6px 8px;
    min-height: 26px;
    max-height: 26px;
    font-size: 10pt;
    selection-background-color: #c7d2fe;
}
QSpinBox:focus    { border: 1px solid #6366f1; }
QSpinBox:disabled { background: #f9fafb; color: #9ca3af; }
/* +/- button cells — stacked vertically (Qt's default) so PlusMinus symbols render */
QSpinBox::up-button {
    subcontrol-origin: border;
    subcontrol-position: top right;
    width: 22px;
    background: #f3f4f6;
    border-left: 1px solid #d1d5db;
    border-top-right-radius: 5px;
}
QSpinBox::down-button {
    subcontrol-origin: border;
    subcontrol-position: bottom right;
    width: 22px;
    background: #f3f4f6;
    border-left: 1px solid #d1d5db;
    border-top: 1px solid #d1d5db;
    border-bottom-right-radius: 5px;
}
QSpinBox::up-button:hover, QSpinBox::down-button:hover { background: #e5e7eb; }
QSpinBox::up-button:pressed, QSpinBox::down-button:pressed { background: #d1d5db; }

/* Render + and − explicitly via SVG so they show regardless of Qt style */
QSpinBox::up-arrow {
    width: 10px;
    height: 10px;
    image: url('data:image/svg+xml;utf8,<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10"><line x1="5" y1="1" x2="5" y2="9" stroke="black" stroke-width="1.6" stroke-linecap="round"/><line x1="1" y1="5" x2="9" y2="5" stroke="black" stroke-width="1.6" stroke-linecap="round"/></svg>');
}
QSpinBox::down-arrow {
    width: 10px;
    height: 10px;
    image: url('data:image/svg+xml;utf8,<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10"><line x1="1" y1="5" x2="9" y2="5" stroke="black" stroke-width="1.6" stroke-linecap="round"/></svg>');
}
QSpinBox::up-arrow:disabled, QSpinBox::up-arrow:off {
    image: url('data:image/svg+xml;utf8,<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10"><line x1="5" y1="1" x2="5" y2="9" stroke="%239ca3af" stroke-width="1.6" stroke-linecap="round"/><line x1="1" y1="5" x2="9" y2="5" stroke="%239ca3af" stroke-width="1.6" stroke-linecap="round"/></svg>');
}
QSpinBox::down-arrow:disabled, QSpinBox::down-arrow:off {
    image: url('data:image/svg+xml;utf8,<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10"><line x1="1" y1="5" x2="9" y2="5" stroke="%239ca3af" stroke-width="1.6" stroke-linecap="round"/></svg>');
}

/* ---- Primary action (Start) ---- */
QPushButton#start {
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #10b981, stop:1 #059669);
    color: white;
    font-weight: 600;
    font-size: 10pt;
    border: none;
    padding: 8px 28px;
    border-radius: 6px;
    min-height: 22px;
    max-height: 22px;
}
QPushButton#start:hover    { background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #059669, stop:1 #047857); }
QPushButton#start:pressed  { background: #047857; }
QPushButton#start:disabled { background: #d1fae5; color: #ffffff; }

/* ---- Danger action (Stop) ---- */
QPushButton#stop {
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #ef4444, stop:1 #dc2626);
    color: white;
    font-weight: 600;
    font-size: 10pt;
    border: none;
    padding: 8px 28px;
    border-radius: 6px;
    min-height: 22px;
    max-height: 22px;
}
QPushButton#stop:hover    { background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #dc2626, stop:1 #b91c1c); }
QPushButton#stop:pressed  { background: #b91c1c; }
QPushButton#stop:disabled { background: #fecaca; color: #ffffff; }

/* ---- Tertiary action (Open Output Folder) ---- */
QPushButton#open {
    background: #ffffff;
    color: #4338ca;
    border: 1px solid #c7d2fe;
    padding: 8px 22px;
    border-radius: 6px;
    min-height: 22px;
    max-height: 22px;
    font-weight: 600;
    font-size: 10pt;
}
QPushButton#open:hover { background: #eef2ff; border-color: #818cf8; }

/* ---- Progress bar (modern thin) ---- */
QProgressBar {
    background: #e5e7eb;
    border: none;
    border-radius: 8px;
    text-align: center;
    min-height: 16px;
    max-height: 16px;
    color: transparent;
    font-size: 0pt;
}
QProgressBar::chunk {
    background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #6366f1, stop:1 #8b5cf6);
    border-radius: 8px;
}

/* ---- Log panel (refined dark) ---- */
QTextEdit#log {
    background: #0f172a;
    color: #e2e8f0;
    border: 1px solid #1e293b;
    border-radius: 8px;
    padding: 10px;
    selection-background-color: #334155;
}

/* ---- Scrollbars ---- */
QScrollBar:vertical {
    background: transparent;
    width: 10px;
    margin: 4px 2px;
}
QScrollBar::handle:vertical {
    background: #cbd5e1;
    border-radius: 5px;
    min-height: 30px;
}
QScrollBar::handle:vertical:hover { background: #94a3b8; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: transparent; }
"""


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Property Data Enrichment (BatchData)")
        self.resize(960, 760)

        self.settings = QSettings("UpworkTools", "PropertyEnrichmentBatchData")
        self.worker: EnrichmentWorker | None = None
        self.thread: QThread | None = None
        self.start_time = 0.0

        self._build_ui()
        self._load_settings()

    def _build_ui(self):
        central = QWidget()
        central.setObjectName("central")
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setSpacing(10)
        root.setContentsMargins(16, 16, 16, 12)

        # Title
        title = QLabel("Property Data Enrichment")
        title_font = QFont("Segoe UI", 20)
        title_font.setBold(True)
        title.setFont(title_font)
        title.setStyleSheet("color: #111827; background: transparent; padding-left: 2px;")
        subtitle = QLabel("Powered by BatchData  •  Enrich US addresses with beds, baths, value, and owner-occupancy")
        sub_font = QFont("Segoe UI", 10)
        subtitle.setFont(sub_font)
        subtitle.setStyleSheet("color: #6b7280; background: transparent; padding-left: 2px;")
        root.addWidget(title)
        root.addWidget(subtitle)
        root.addSpacing(6)

        # API group
        api_group = QGroupBox("BatchData API")
        api_form = QFormLayout(api_group)
        api_form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)

        api_row = QHBoxLayout()
        self.api_key_input = QLineEdit()
        self.api_key_input.setEchoMode(QLineEdit.EchoMode.Password)
        self.api_key_input.setPlaceholderText("server-side API token")
        self.api_key_input.setToolTip("Your BatchData server-side API token. Stored locally on Save.")
        show_btn = QPushButton("Show")
        show_btn.setObjectName("compact")
        show_btn.setCheckable(True)
        show_btn.setFixedWidth(72)
        show_btn.setToolTip("Toggle visibility of the token")
        show_btn.toggled.connect(self._toggle_key_visibility)
        save_btn = QPushButton("Save")
        save_btn.setObjectName("compact")
        save_btn.setFixedWidth(72)
        save_btn.setToolTip("Save the token to local settings so it loads on next launch")
        save_btn.clicked.connect(self._save_api_key)
        api_row.addWidget(self.api_key_input, 1)
        api_row.addWidget(show_btn)
        api_row.addWidget(save_btn)
        api_form.addRow("API Token:", api_row)

        workers_row = QHBoxLayout()
        self.workers_spin = QSpinBox()
        self.workers_spin.setRange(1, 16)
        self.workers_spin.setValue(DEFAULT_WORKERS)
        self.workers_spin.setFixedWidth(96)
        self.workers_spin.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.workers_spin.setToolTip(
            "Number of parallel API requests. Higher = faster but more risk "
            "of hitting BatchData's rate limit. 6 is a safe default."
        )
        workers_row.addWidget(self.workers_spin)
        workers_hint = QLabel("parallel requests  (1–16, default 6)")
        workers_hint.setStyleSheet("color: #666;")
        workers_row.addWidget(workers_hint)
        workers_row.addStretch()
        api_form.addRow("Workers:", workers_row)

        link = QLabel(
            '<a href="https://app.batchdata.com/login" '
            'style="color: #059669; font-size: 16px; font-weight: 600; text-decoration: underline;">'
            'Get a BatchData Server-Side Token</a>'
        )
        link.setOpenExternalLinks(True)
        api_form.addRow("", link)
        root.addWidget(api_group)

        # Files group
        files_group = QGroupBox("Input & Output")
        files_form = QFormLayout(files_group)
        files_form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)

        self.file1_input = DropLineEdit()
        self.file1_input.setPlaceholderText("CSV with FIRST NAME, LAST NAME, ADDRESS 1, CITY, STATE, ZIP  (drag-and-drop OK)")
        self.file1_input.setToolTip("CSV with names. Drag a .csv here or click Browse.")
        self.file1_badge = QLabel("")
        self.file1_badge.setMinimumWidth(180)
        b1 = QPushButton("Browse...")
        b1.clicked.connect(lambda: self._pick_file(self.file1_input, "Select File 1 (with names)"))
        files_form.addRow("File 1 (with names):", self._file_row(self.file1_input, b1, self.file1_badge))

        self.file2_input = DropLineEdit()
        self.file2_input.setPlaceholderText("CSV with ADDRESS1, CITY, STATE, ZIP  (drag-and-drop OK)")
        self.file2_input.setToolTip("CSV without names. Drag a .csv here or click Browse.")
        self.file2_badge = QLabel("")
        self.file2_badge.setMinimumWidth(180)
        b2 = QPushButton("Browse...")
        b2.clicked.connect(lambda: self._pick_file(self.file2_input, "Select File 2 (no names)"))
        files_form.addRow("File 2 (no names):", self._file_row(self.file2_input, b2, self.file2_badge))

        self.output_dir_input = QLineEdit()
        self.output_dir_input.setPlaceholderText("Folder where ENRICHED.csv files will be written")
        self.output_dir_input.setToolTip("Output folder. ENRICHED CSVs and the temporary cache live here.")
        bo = QPushButton("Browse...")
        bo.clicked.connect(self._pick_output_dir)
        files_form.addRow("Output folder:", self._row(self.output_dir_input, bo))
        root.addWidget(files_group)

        # Run summary panel
        self.summary_lbl = QLabel("")
        self.summary_lbl.setObjectName("summary")
        self.summary_lbl.setWordWrap(True)
        self.summary_lbl.setTextFormat(Qt.TextFormat.RichText)
        self.summary_lbl.setFrameShape(QFrame.Shape.StyledPanel)
        root.addWidget(self.summary_lbl)

        # Controls
        ctrl_row = QHBoxLayout()
        self.start_btn = QPushButton("Start Enrichment")
        self.start_btn.setObjectName("start")
        self.start_btn.setToolTip("Begin processing. You'll see a confirmation with the run summary.")
        self.start_btn.clicked.connect(self._on_start)
        ctrl_row.addWidget(self.start_btn)

        self.stop_btn = QPushButton("Stop")
        self.stop_btn.setObjectName("stop")
        self.stop_btn.setEnabled(False)
        self.stop_btn.setToolTip("Stop after in-flight calls finish and write partial output.")
        self.stop_btn.clicked.connect(self._on_stop)
        ctrl_row.addWidget(self.stop_btn)

        self.open_btn = QPushButton("Open Output Folder")
        self.open_btn.setObjectName("open")
        self.open_btn.setToolTip("Open the configured output folder in Explorer.")
        self.open_btn.clicked.connect(self._open_output_folder)
        ctrl_row.addWidget(self.open_btn)
        ctrl_row.addStretch()
        root.addLayout(ctrl_row)

        # Progress
        p_group = QGroupBox("Progress")
        p_box = QVBoxLayout(p_group)
        self.progress_bar = QProgressBar()
        self.progress_bar.setTextVisible(True)
        self.progress_bar.setFormat("%v / %m  (%p%)")
        p_box.addWidget(self.progress_bar)
        self.stats_lbl = QLabel("Ready.")
        self.stats_lbl.setTextFormat(Qt.TextFormat.RichText)
        p_box.addWidget(self.stats_lbl)
        root.addWidget(p_group)

        # Log
        log_group = QGroupBox("Log")
        log_box = QVBoxLayout(log_group)
        self.log_view = QTextEdit()
        self.log_view.setObjectName("log")
        self.log_view.setReadOnly(True)
        font = QFont("Consolas")
        font.setPointSize(9)
        self.log_view.setFont(font)
        log_box.addWidget(self.log_view)
        root.addWidget(log_group, 1)

        # Status bar
        self.statusBar().showMessage("Ready.")

        # Hook live updates
        self.file1_input.textChanged.connect(self._update_run_summary)
        self.file2_input.textChanged.connect(self._update_run_summary)

    def _row(self, line_edit, button):
        line_edit.setMinimumWidth(420)
        button.setFixedWidth(90)
        h = QHBoxLayout()
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(6)
        h.addWidget(line_edit, 1)
        h.addWidget(button)
        return h

    def _file_row(self, line_edit, button, badge):
        line_edit.setMinimumWidth(360)
        button.setFixedWidth(90)
        h = QHBoxLayout()
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(6)
        h.addWidget(line_edit, 1)
        h.addWidget(button)
        h.addWidget(badge)
        return h

    def _set_file_badge(self, badge: QLabel, path: str, addr_col: str) -> int:
        """Update a file-status badge. Returns row count if valid, else 0."""
        if not path:
            badge.setText("")
            return 0
        p = Path(path)
        if not p.exists():
            badge.setText("<span style='color:#c62828;'>&#10007; Not found</span>")
            return 0
        try:
            with open(path, "r", encoding="utf-8-sig", newline="") as fh:
                reader = csv.DictReader(fh)
                fields = reader.fieldnames or []
                if addr_col not in fields:
                    badge.setText(
                        f"<span style='color:#ef6c00;'>&#9888; missing column \"{addr_col}\"</span>"
                    )
                    return 0
                n = sum(1 for _ in reader)
            badge.setText(f"<span style='color:#2e7d32;'>&#10003; {n:,} rows</span>")
            return n
        except Exception as e:
            badge.setText(f"<span style='color:#c62828;'>&#10007; {type(e).__name__}</span>")
            return 0

    def _update_run_summary(self):
        f1 = self.file1_input.text().strip()
        f2 = self.file2_input.text().strip()
        n1 = self._set_file_badge(self.file1_badge, f1, "ADDRESS 1")
        n2 = self._set_file_badge(self.file2_badge, f2, "ADDRESS1")
        total = n1 + n2

        if total == 0:
            self.summary_lbl.setText(
                "<span style='color:#666;'>Pick at least one valid CSV to see "
                "the run summary.</span>"
            )
            self.statusBar().showMessage("Waiting for input files.")
            return

        _, unique = self._count_addresses(f1, f2)
        rate_per_min = 272
        minutes = unique / rate_per_min if rate_per_min else 0
        if minutes < 1:
            time_str = f"~{max(int(minutes * 60), 1)} sec"
        elif minutes < 60:
            time_str = f"~{int(round(minutes))} min"
        else:
            h = int(minutes // 60)
            m = int(round(minutes % 60))
            time_str = f"~{h}h {m:02d}m"

        self.summary_lbl.setText(
            f"<b>Rows:</b> {total:,} &nbsp;&middot;&nbsp; "
            f"<b>Unique addresses:</b> {unique:,} &nbsp;&middot;&nbsp; "
            f"<b>Est. time:</b> {time_str}"
        )
        self.statusBar().showMessage(
            f"Ready. {total:,} rows / {unique:,} unique addresses queued."
        )

    def _toggle_key_visibility(self, checked: bool):
        self.api_key_input.setEchoMode(
            QLineEdit.EchoMode.Normal if checked else QLineEdit.EchoMode.Password
        )

    def _save_api_key(self):
        key = self.api_key_input.text().strip()
        self.settings.setValue("api_key", key)
        QMessageBox.information(self, "Saved", "API token saved to local settings.")

    def _pick_file(self, line_edit: QLineEdit, caption: str):
        path, _ = QFileDialog.getOpenFileName(
            self, caption, line_edit.text() or str(Path.cwd()),
            "CSV files (*.csv);;All files (*.*)",
        )
        if path:
            line_edit.setText(path)

    def _pick_output_dir(self):
        path = QFileDialog.getExistingDirectory(
            self, "Select Output Folder",
            self.output_dir_input.text() or str(Path.cwd()),
        )
        if path:
            self.output_dir_input.setText(path)

    def _open_output_folder(self):
        out = self.output_dir_input.text().strip()
        if out and Path(out).is_dir():
            QDesktopServices.openUrl(QUrl.fromLocalFile(out))
        else:
            QMessageBox.warning(self, "Not found", "Output folder doesn't exist.")

    def _load_settings(self):
        self.api_key_input.setText(
            self.settings.value("api_key", os.environ.get("BATCHDATA_API_KEY", ""))
        )
        cwd = str(Path.cwd())
        default_f1 = Path(cwd) / "mail addresses to process.csv"
        default_f2 = Path(cwd) / "scratch misc - AMSA process.csv"
        self.file1_input.setText(self.settings.value("file1", str(default_f1)))
        self.file2_input.setText(self.settings.value("file2", str(default_f2)))
        self.output_dir_input.setText(self.settings.value("output_dir", cwd))
        try:
            workers = int(self.settings.value("workers", DEFAULT_WORKERS))
        except (TypeError, ValueError):
            workers = DEFAULT_WORKERS
        self.workers_spin.setValue(max(1, min(16, workers)))
        self._update_run_summary()

    def _save_runtime_settings(self):
        self.settings.setValue("file1", self.file1_input.text())
        self.settings.setValue("file2", self.file2_input.text())
        self.settings.setValue("output_dir", self.output_dir_input.text())
        self.settings.setValue("workers", self.workers_spin.value())

    def _count_addresses(self, f1: str, f2: str) -> tuple[int, int]:
        """Return (total_rows, unique_address_count) across the two input files."""
        total = 0
        keys: set[str] = set()
        sources = [
            (f1, "ADDRESS 1", "ZIP"),
            (f2, "ADDRESS1", "ZIP"),
        ]
        for path, addr_col, zip_col in sources:
            if not path or not Path(path).exists():
                continue
            try:
                with open(path, "r", encoding="utf-8-sig", newline="") as fh:
                    for row in csv.DictReader(fh):
                        total += 1
                        zip5 = (row.get(zip_col) or "").split("-")[0].strip()
                        keys.add(address_key(
                            (row.get(addr_col) or "").strip(),
                            (row.get("CITY") or "").strip(),
                            (row.get("STATE") or "").strip(),
                            zip5,
                        ))
            except Exception:
                pass
        return total, len(keys)

    def _on_start(self):
        api_key = self.api_key_input.text().strip()
        if not api_key:
            QMessageBox.warning(self, "Missing token", "Enter your BatchData API token first.")
            return

        f1 = self.file1_input.text().strip()
        f2 = self.file2_input.text().strip()
        out = self.output_dir_input.text().strip()

        if not f1 and not f2:
            QMessageBox.warning(self, "No input", "Provide at least one input CSV.")
            return
        if f1 and not Path(f1).exists():
            QMessageBox.warning(self, "Not found", f"File 1 not found:\n{f1}")
            return
        if f2 and not Path(f2).exists():
            QMessageBox.warning(self, "Not found", f"File 2 not found:\n{f2}")
            return
        if not out or not Path(out).is_dir():
            QMessageBox.warning(self, "Bad output", "Output folder must exist.")
            return

        self._save_runtime_settings()

        workers = self.workers_spin.value()
        total_rows, unique_count = self._count_addresses(f1, f2)
        # Baseline throughput scales roughly linearly with workers (6 → ~272 req/min).
        rate_per_min = max(1, int(round(272 * (workers / DEFAULT_WORKERS))))
        minutes = unique_count / rate_per_min if rate_per_min else 0
        if minutes < 1:
            time_str = f"~{max(int(minutes * 60), 1)} sec"
        elif minutes < 60:
            time_str = f"~{int(round(minutes))} min"
        else:
            h = int(minutes // 60)
            m = int(round(minutes % 60))
            time_str = f"~{h}h {m:02d}m"

        ans = QMessageBox.question(
            self, "Run enrichment?",
            "<b>Process all addresses in the selected files via BatchData?</b><br><br>"
            "<table cellpadding='4'>"
            f"<tr><td>Rows in input:</td><td><b>{total_rows:,}</b></td></tr>"
            f"<tr><td>Unique addresses to fetch:</td><td><b>{unique_count:,}</b></td></tr>"
            f"<tr><td>Parallel workers:</td><td><b>{workers}</b></td></tr>"
            f"<tr><td>Estimated time:</td><td><b>{time_str}</b></td></tr>"
            "</table>",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if ans != QMessageBox.StandardButton.Yes:
            return

        self.log_view.clear()
        self._log_line("Started.")
        self.start_btn.setEnabled(False)
        self.stop_btn.setEnabled(True)
        self.workers_spin.setEnabled(False)
        self.start_time = time.time()
        self.progress_bar.setValue(0)
        self.stats_lbl.setText("Initializing...")
        self.statusBar().showMessage(f"Running with {workers} parallel workers...")

        self.thread = QThread()
        self.worker = EnrichmentWorker(
            api_key=api_key,
            file1=f1,
            file2=f2,
            output_dir=out,
            workers=workers,
        )
        self.worker.moveToThread(self.thread)
        self.thread.started.connect(self.worker.run)
        self.worker.progress.connect(self._on_progress)
        self.worker.log_msg.connect(self._on_log)
        self.worker.finished.connect(self._on_finished)
        self.worker.finished.connect(self.thread.quit)
        self.thread.finished.connect(self.thread.deleteLater)
        self.thread.start()

    def _on_stop(self):
        if self.worker:
            self.worker.cancel()
            self._log_line("Stop requested. Will finish in-flight calls and write partial output...")
            self.stop_btn.setEnabled(False)

    @pyqtSlot(int, int, float)
    def _on_progress(self, done: int, total: int, cost: float):
        self.progress_bar.setMaximum(max(total, 1))
        self.progress_bar.setValue(done)
        elapsed = max(time.time() - self.start_time, 1)
        rate_per_min = (done / elapsed) * 60 if done else 0
        if done > 0:
            remaining = (total - done) * (elapsed / done)
            h = int(remaining // 3600)
            m = int((remaining % 3600) // 60)
            s = int(remaining % 60)
            eta = f"{h}h {m:02d}m" if h else (f"{m}m {s:02d}s" if m else f"{s}s")
        else:
            eta = "—"
        self.stats_lbl.setText(
            f"<b>{done:,}</b> / {total:,}  &middot;  "
            f"rate: <b>{rate_per_min:.0f}</b> req/min  &middot;  "
            f"ETA: <b>{eta}</b>"
        )

    @pyqtSlot(str)
    def _on_log(self, msg: str):
        self._log_line(msg)

    def _log_line(self, msg: str):
        ts = time.strftime("%H:%M:%S")
        self.log_view.append(f"<span style='color:#888'>[{ts}]</span> {msg}")

    @pyqtSlot(bool, str)
    def _on_finished(self, success: bool, message: str):
        self.start_btn.setEnabled(True)
        self.stop_btn.setEnabled(False)
        self.workers_spin.setEnabled(True)
        marker = "OK" if success else "STOPPED"
        self._log_line(f"<b>[{marker}]</b> {message}")
        self.statusBar().showMessage("Done. " + message if success else "Stopped. " + message)
        if success:
            QMessageBox.information(self, "Done", message)
        else:
            QMessageBox.warning(self, "Stopped", message)
        self.worker = None
        self.thread = None
        # Cache was deleted on completion — refresh badges/summary to reflect current files.
        self._update_run_summary()

    def closeEvent(self, event):
        if self.worker is not None:
            ans = QMessageBox.question(
                self, "Quit?",
                "Enrichment is still running. Stop and quit?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            if ans != QMessageBox.StandardButton.Yes:
                event.ignore()
                return
            self.worker.cancel()
            if self.thread:
                self.thread.quit()
                self.thread.wait(3000)
        event.accept()


def main():
    # Force light mode — don't inherit Windows 11 system dark theme.
    # Must be set BEFORE QApplication is constructed.
    os.environ.setdefault("QT_QPA_PLATFORM", "windows:darkmode=0")

    try:
        from PyQt6.QtCore import QCoreApplication
        QCoreApplication.setAttribute(Qt.ApplicationAttribute.AA_UseHighDpiPixmaps, True)
    except Exception:
        pass

    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    base_font = QFont("Segoe UI", 10)
    app.setFont(base_font)

    # Explicitly request light color scheme (Qt 6.5+)
    try:
        app.styleHints().setColorScheme(Qt.ColorScheme.Light)
    except (AttributeError, TypeError):
        pass

    # Apply stylesheet at the app level so dialogs (QMessageBox) inherit it too
    app.setStyleSheet(STYLE)

    w = MainWindow()
    w.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
