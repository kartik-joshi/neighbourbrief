"""Cohere translation models vs Azure Translator, through NeighbourBrief's own publishing gate.

The same bulletins, the same checks that decide what gets published: every number matches the TPS
facts, numbers stay on their own line, the right alphabet, and the meaning (each line read back in
English by Azure). A translation either passes the gate or it doesn't; nothing is graded by eye.

Built to spend as few Cohere calls as possible:
  - the 3 demo bulletins in their own languages (8 translations) plus French once = 9 per model;
  - the whole bulletin goes in ONE request with numbers locked as placeholders (⟦N0⟧ ...), and is
    retried once only if the numbers or alphabet come back wrong (so 1-2 calls each);
  - Azure's side re-checks the translations already published (no calls), and its French is one
    Azure call (free tier);
  - the read-back for the meaning check is Azure, never Cohere;
  - --max-calls (default 40) stops the run before it spends more, and the app's monthly cap
    (COHERE_MONTHLY_CALLS) still applies.

    .venv/bin/python scripts/translation_benchmark.py
    .venv/bin/python scripts/translation_benchmark.py --models command-a-translate-08-2025 --max-calls 20

Writes docs/TRANSLATION_BENCHMARK.md and test_artifacts/translation_benchmark.json.
"""
from __future__ import annotations

import argparse
import copy
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import store  # noqa: E402
from app.ai import cohere, translate  # noqa: E402
from app.languages import lang_info  # noqa: E402
from app.verify import checks, meaning  # noqa: E402

BULLETINS = ["demo-thorncliffe-park-2026-10", "demo-milliken-2026-10", "demo-westminster-branson-2026-10"]
EXTRA = [("demo-thorncliffe-park-2026-10", "fr")]  # one language every engine documents, as a baseline
# Languages Cohere documents for Command A (docs.cohere.com/docs/command-a, checked Oct 24, 2026)
COMMAND_A_DOCUMENTED = {"fr", "es", "it", "pt-pt", "ko", "zh-Hant", "zh-Hans", "ar", "ru", "pl", "vi", "uk", "el", "fa"}


def gate(rec: dict, code: str, doc: dict, info: dict) -> dict:
    """The publishing gate for one translation: the record's own facts, Azure read-back for meaning."""
    r = copy.deepcopy(rec)
    back = translate.back_for(doc, code, info)
    r.setdefault("translations", {})[code] = {"doc": doc, **{k: v for k, v in info.items() if k != "memory_back"},
                                              "back": {"doc": back, "for": meaning.doc_hash(doc)} if back else None}
    v = checks.verify_language(r, code)
    flags = [f["text"] for f in (v.get("quality") or {}).get("flags") or [] if f.get("strong", True)]
    return {"ok": v["ok"] and not flags, "status": v["status"], "summary": v["summary"], "flags": flags}


def azure_side(rec: dict, code: str) -> dict:
    t0 = time.monotonic()
    entry = (rec.get("translations") or {}).get(code) or {}
    if entry.get("doc"):  # already published: re-check it, no call
        doc, info = entry["doc"], {k: v for k, v in entry.items() if k not in ("doc", "back")}
        r = copy.deepcopy(rec)
        out = checks.verify_language(r, code)
        flags = [f["text"] for f in (out.get("quality") or {}).get("flags") or [] if f.get("strong", True)]
        res = {"ok": out["ok"] and not flags, "summary": out["summary"], "flags": flags}
    else:
        doc, info = translate.translate_azure(rec["english"], code, names=[rec["facts"]["neighbourhood"]["name"]])
        res = gate(rec, code, doc, info)
    return {**res, "seconds": round(time.monotonic() - t0, 1), "doc": doc}


def cohere_side(rec: dict, code: str, model: str) -> dict:
    os.environ["LLM_PROVIDER"], os.environ["COHERE_CHAT_MODEL"] = "cohere", model
    before = cohere.usage()["calls"]
    t0 = time.monotonic()
    try:
        doc, info = translate.translate_llm(rec["english"], code, names=[rec["facts"]["neighbourhood"]["name"]])
    except Exception as exc:  # unavailable, quota, bad JSON twice
        return {"ok": False, "summary": f"no translation: {exc}", "flags": [], "calls": cohere.usage()["calls"] - before,
                "seconds": round(time.monotonic() - t0, 1), "doc": None, "error": True}
    res = gate(rec, code, doc, info)
    return {**res, "attempts": info.get("attempts"), "calls": cohere.usage()["calls"] - before,
            "seconds": round(time.monotonic() - t0, 1), "doc": doc}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--models", default="command-a-translate-08-2025,command-a-plus-05-2026")
    ap.add_argument("--max-calls", type=int, default=40)
    a = ap.parse_args()
    models = [m.strip() for m in a.models.split(",") if m.strip()]
    if not cohere.configured():
        print("COHERE_API_KEY is not set (or offline mode is on)."); return 1
    pairs = [(b, c) for b in BULLETINS for c in store.load(b)["languages"]] + EXTRA
    start_calls = cohere.usage()["calls"]
    rows = []
    for bid, code in pairs:
        rec = store.load(bid)
        row = {"bulletin": bid, "hood": rec["facts"]["neighbourhood"]["name"], "code": code,
               "language": lang_info(code)["name"], "documented": code in COMMAND_A_DOCUMENTED,
               "azure": azure_side(rec, code)}
        for m in models:
            if cohere.usage()["calls"] - start_calls >= a.max_calls:
                row[m] = {"ok": False, "summary": "skipped: --max-calls reached", "flags": [], "calls": 0, "skipped": True}
                continue
            row[m] = cohere_side(rec, code, m)
            if row[m].get("error") and "monthly" in row[m]["summary"]:
                print("Stopping: the key's monthly limit is used up."); rows.append(row); return write(rows, models, start_calls)
        print(f"{row['hood']:22} {code:8} azure={'✓' if row['azure']['ok'] else '✗'} "
              + " ".join(f"{m.split('-')[2]}={'✓' if row[m]['ok'] else '✗'}" for m in models))
        rows.append(row)
    return write(rows, models, start_calls)


def write(rows: list[dict], models: list[str], start_calls: int) -> int:
    used = cohere.usage()["calls"] - start_calls
    (ROOT / "test_artifacts").mkdir(exist_ok=True)
    (ROOT / "test_artifacts" / "translation_benchmark.json").write_text(json.dumps(rows, ensure_ascii=False, indent=1))

    def cell(x):
        if x.get("skipped"):
            return "skipped"
        if x["ok"]:
            return "✓ passed"
        why = x["summary"] if x["summary"] != "All numbers match TPS data" else "; ".join(x["flags"])
        return "✗ " + why.replace("|", "/")[:110]
    eng = ["Azure Translator"] + models
    lines = [f"_Run {time.strftime('%Y-%m-%d %H:%M')}: the 3 demo bulletins (October 2026) in their languages, plus French once. "
             f"Cohere calls used: {used}._", "",
             "| Neighbourhood | Language | In Command A's documented languages | " + " | ".join(eng) + " |",
             "|---|---|---|" + "---|" * len(eng)]
    for r in rows:
        lines.append(f"| {r['hood']} | {r['language']} | {'yes' if r['documented'] else '**no**'} | "
                     + " | ".join(cell(r[k]) for k in ["azure"] + models) + " |")
    lines += ["", "Passed the publishing gate: " + " · ".join(
        f"{e}: {sum(1 for r in rows if r[k]['ok'])}/{len(rows)}" for e, k in zip(eng, ["azure"] + models)) + "."]
    doc = ROOT / "docs" / "TRANSLATION_BENCHMARK.md"
    head = (doc.read_text().split("<!-- bench:start -->")[0] if doc.exists() else
            "# Translation benchmark: Cohere vs Azure, through the publishing gate\n\n"
            "A translation passes only if every number matches the TPS facts, numbers stay on their own lines, the "
            "alphabet is right and each line keeps its meaning when read back in English (Azure). This is the same gate "
            "that decides what NeighbourBrief publishes. Numbers are locked as placeholders before translation, so a model "
            "can change the words but not the numbers. Made with `scripts/translation_benchmark.py`.\n\n")
    doc.write_text(head + "<!-- bench:start -->\n" + "\n".join(lines) + "\n<!-- bench:end -->\n")
    print("\n".join(lines[-1:]), f"\nCohere calls used: {used}. Wrote docs/TRANSLATION_BENCHMARK.md")
    return 0


if __name__ == "__main__":
    sys.exit(main())
