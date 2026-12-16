"""Recount the built site's reported-crime numbers straight from Toronto Police open data.

Deliberately separate from the app: one bulk download of the current-year layer and a plain count of
distinct events, sharing no fetch, cache or counting code with the pages it checks. Every neighbourhood's
month and year-to-date count in public_site/neighbourhoods/*.json must match exactly, or it exits 1.

    .venv/bin/python scripts/verify_site_numbers.py [public_site]
"""
from __future__ import annotations

import datetime as dt
import json
import sys
from collections import defaultdict
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

LAYER = "https://services.arcgis.com/S9th0jAJ7bqgIRjw/ArcGIS/rest/services/YTD_CRIME_WM/FeatureServer/0/query"
TORONTO = ZoneInfo("America/Toronto")
FIELDS = "EVENT_UNIQUE_ID,REPORT_DATE_AGOL,CRIME_TYPE,HOOD_158"


def download() -> list[dict]:
    with httpx.Client(timeout=60) as client:
        def ask(**params):
            r = client.get(LAYER, params={"where": "1=1", "f": "json", **params})
            r.raise_for_status()
            data = r.json()
            if data.get("error"):
                raise RuntimeError(f"TPS returned an error: {data['error']}")
            return data
        before, rows = ask(returnCountOnly="true")["count"], []
        while True:
            page = ask(outFields=FIELDS, returnGeometry="false", orderByFields="OBJECTID",
                       resultOffset=len(rows), resultRecordCount=2000).get("features", [])
            if not page:
                break
            rows += [f["attributes"] for f in page]
        after = ask(returnCountOnly="true")["count"]
    if not before == after == len(rows) or not rows:
        raise RuntimeError(f"TPS data changed while it was read ({before}, {len(rows)}, {after} records); try again shortly")
    return rows


def compare(site: Path, rows: list[dict]) -> tuple[int, list[str]]:
    """(numbers compared, differences)"""
    events = defaultdict(list)
    for r in rows:
        if r["EVENT_UNIQUE_ID"] and r["REPORT_DATE_AGOL"] and r["CRIME_TYPE"]:
            day = dt.datetime.fromtimestamp(r["REPORT_DATE_AGOL"] / 1000, TORONTO).date().isoformat()
            events[(r["HOOD_158"], r["CRIME_TYPE"].strip())].append((day, r["EVENT_UNIQUE_ID"]))
    compared, wrong = 0, []
    for path in sorted((site / "neighbourhoods").glob("*.json")):
        page = json.loads(path.read_text(encoding="utf-8"))
        hood, start, end = page["neighbourhood"], page["period"]["month_start"], page["period"]["month_end"]
        for c in page["reported_crime"]:
            first_report = {}
            for day, event in events[(hood["id"], c["key"])]:
                first_report[event] = min(day, first_report.get(event, day))
            for field, since in (("month", start), ("ytd", start[:4] + "-01-01")):
                tps = sum(since <= day <= end for day in first_report.values())
                compared += 1
                if c[field] != tps:
                    wrong.append(f"{hood['name']}: {c['label']} ({field}) is {c[field]} on the site, {tps} in TPS data")
    return compared, wrong


def main() -> int:
    site = Path(sys.argv[1] if len(sys.argv) > 1 else "public_site")
    try:
        compared, wrong = compare(site, download())
    except (httpx.HTTPError, RuntimeError, ValueError) as exc:
        print(f"Couldn't recount from TPS data: {exc}"); return 1
    print(f"Recounted {compared} numbers from TPS data: {len(wrong)} different.")
    print("\n".join(wrong[:20]))
    return 1 if wrong or not compared else 0


if __name__ == "__main__":
    sys.exit(main())
