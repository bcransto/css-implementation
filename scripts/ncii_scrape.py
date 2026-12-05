"""Scrape NCII's Academic Intervention Tools Chart into a local cache, then parse it to CSV.

    .venv/bin/python scripts/ncii_scrape.py fetch     # download (skips files already cached)
    .venv/bin/python scripts/ncii_scrape.py parse     # cache -> data/ncii/*.csv

Needs requests and beautifulsoup4 (not in requirements.txt: the app doesn't use them):
    .venv/bin/pip install requests beautifulsoup4

What is fetched, per https://charts.intensiveintervention.org/aintervention:
  - the chart page: one HTML table, one row per study. The four tabs on the site only show or hide
    columns of that table; NCII's ratings are <img> alt text in it.
  - per study, the study page /intervention/ToolView/?id=<id>, which redirects to toolGRP (group
    design) or toolSGL (single case), plus the JSON the page loads itself:
      GRP: /aistudygrp/GetGRPMeasures, /aistudygrp/GetAIStudyGRPSampleDataPerStudy (per-measure ES)
      SGL: /aistudy/GetSGLMeasures, /aistudy/GetSGLParticipantList
The id is per study, not per tool. Nothing here writes to the database; loading is a separate step.
"""
import csv
import html
import json
import re
import sys
import time
from pathlib import Path

import requests
from bs4 import BeautifulSoup, NavigableString, Tag

BASE = "https://charts.intensiveintervention.org"
ROOT = Path(__file__).resolve().parent.parent / "data" / "ncii"
RAW = ROOT / "raw"
DELAY = 1.5  # seconds between requests
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; tools-chart-snapshot)"}

RATING = {
    "Convincing evidence": "convincing",
    "Partially convincing evidence": "partial",
    "Unconvincing evidence": "unconvincing",
    "Data unavailable": "unavailable",
}
JSON_ENDPOINTS = {
    "GRP": ["aistudygrp/GetGRPMeasures", "aistudygrp/GetAIStudyGRPSampleDataPerStudy"],
    "SGL": ["aistudy/GetSGLMeasures", "aistudy/GetSGLParticipantList"],
}


def clean(s):
    return re.sub(r"\s+", " ", s or "").strip()


# ---------------------------------------------------------------- fetch

def fetch():
    RAW.mkdir(parents=True, exist_ok=True)
    s = requests.Session()
    s.headers.update(HEADERS)

    chart = RAW / "chart.html"
    if not chart.exists():
        r = s.get(f"{BASE}/aintervention", timeout=60)
        r.raise_for_status()
        chart.write_text(r.text, encoding="utf-8")
        time.sleep(DELAY)
    ids = [row["study_id"] for row in chart_rows()]
    print(f"{len(ids)} studies on the chart")

    failed = []
    for n, sid in enumerate(ids, 1):
        d = RAW / sid
        d.mkdir(exist_ok=True)
        try:
            page = d / "page.html"
            kind_file = d / "kind.txt"
            if not page.exists() or not kind_file.exists():
                r = s.get(f"{BASE}/intervention/ToolView/?id={sid}", timeout=60)
                r.raise_for_status()
                kind = "SGL" if "/toolSGL/" in r.url else "GRP" if "/toolGRP/" in r.url else "?"
                page.write_text(r.text, encoding="utf-8")
                kind_file.write_text(f"{kind}\n{r.url}\n", encoding="utf-8")
                time.sleep(DELAY)
            kind = kind_file.read_text().split()[0]
            for ep in JSON_ENDPOINTS.get(kind, []):
                f = d / (ep.split("/")[-1] + ".json")
                if f.exists():
                    continue
                r = s.post(f"{BASE}/{ep}", data={"id": sid}, timeout=60)
                r.raise_for_status()
                json.loads(r.text)  # fail now, not at parse time
                f.write_text(r.text, encoding="utf-8")
                time.sleep(DELAY)
            print(f"[{n}/{len(ids)}] {sid} {kind}", flush=True)
        except Exception as e:  # keep going; a rerun picks up what is missing
            failed.append(sid)
            print(f"[{n}/{len(ids)}] {sid} FAILED: {e}", flush=True)
            time.sleep(DELAY * 4)
    print(f"done; {len(failed)} failed" + (f": {' '.join(failed)}" if failed else ""))


# ---------------------------------------------------------------- chart page

CHART_COLS = [  # chart columns after the checkbox, in order
    "title", "study", "study_type", "design", "avg_es", "disagg_es", "visual_analysis",
    "participants", "fidelity", "targeted_measures", "broader_measures", "n_outcome_measures",
    "group_size", "duration", "interventionist", "training", "wwc_essa", "other_research",
]


def cell_value(td):
    img = td.find("img")
    if img and img.get("alt"):
        return RATING.get(img["alt"], img["alt"])
    # keep the chart's line breaks as '; '
    parts = [clean(t) for t in td.stripped_strings]
    v = "; ".join(p for p in parts if p)
    return "na" if v == "NA" else v


def chart_rows():
    soup = BeautifulSoup((RAW / "chart.html").read_text(encoding="utf-8"), "html.parser")
    heads = [clean(th.get_text(" ")) for th in soup.select("table thead th")]
    assert heads[1:4] == ["Title", "Study", "Study Type"], heads
    out = []
    for tr in soup.select("table tbody tr"):
        tds = tr.find_all("td", recursive=False)
        row = {"study_id": tr.find("input")["value"]}
        for col, td in zip(CHART_COLS, tds[1:]):
            row[col] = cell_value(td)
        row["avg_es_targeted"], row["avg_es_broader"] = split_es(row["avg_es"])
        out.append(row)
    return out


def split_es(v):
    """'0.09 (T); -- (B)' -> ('0.09', '--'); 'NA' -> ('na', 'na')."""
    t = re.search(r"(\S+)\s*\(T\)", v)
    b = re.search(r"(\S+)\s*\(B\)", v)
    if not t and not b:
        return v, v
    return (t.group(1) if t else ""), (b.group(1) if b else "")


# ---------------------------------------------------------------- study page

def is_checkbox(tag):
    return tag.name == "img" and any(k in (tag.get("src") or "") for k in ("checkbox.png", "checked.png"))


def linearize(root):
    """Walk the page in document order and emit tokens:
    ('h', text, level)   heading h1-h5
    ('q', text)   a question / label (p.strong, <strong>, <dt>)
    ('a', text)   an answer (<dd>, or loose text)
    ('c', label, selected)  a checkbox and its label
    ('t', rows)   a table, as a list of row lists
    """
    toks = []
    pending_check = [None]

    def emit_text(text, kind="a", level=None):
        text = clean(text)
        if not text:
            return
        if pending_check[0] is not None:
            toks.append(("c", text, pending_check[0]))
            pending_check[0] = None
            return
        toks.append((kind, text, level) if kind == "h" else (kind, text))

    def walk(node):
        for ch in node.children:
            if isinstance(ch, NavigableString):
                if ch.__class__.__name__ in ("Comment", "Script", "Stylesheet"):
                    continue
                emit_text(str(ch))
                continue
            if not isinstance(ch, Tag) or ch.name in ("script", "style", "noscript", "button", "nav"):
                continue
            if is_checkbox(ch):
                pending_check[0] = "checked.png" in ch["src"]
                continue
            if ch.name in ("h1", "h2", "h3", "h4", "h5"):
                emit_text(ch.get_text(" "), "h", int(ch.name[1]))
            elif ch.name == "table":
                rows = [[clean(c.get_text(" ")) for c in tr.find_all(["th", "td"])] for tr in ch.find_all("tr")]
                toks.append(("t", rows))
            elif ch.name == "dt" or (ch.name in ("p", "span") and "strong" in (ch.get("class") or [])
                                     and pending_check[0] is None) or ch.name == "strong":
                emit_text(ch.get_text(" "), "q")
            elif ch.name == "dd" and not ch.find(is_checkbox):
                toks.append(("a", clean(ch.get_text(" "))))  # keep empty answers: they say 'blank'
            else:
                walk(ch)

    walk(root)
    return toks


def parse_page(html):
    """Group tokens into fields: one per question, with its answer text, checkboxes and tables.
    Each field carries where it sits: part (h2: Summary, Program Information, Study Information),
    section (h3) and sub (h4). Only the content between the page's h1 (the tool and study) and the
    'Data Collection Practices' h2 (boilerplate and footer) is kept."""
    soup = BeautifulSoup(html, "html.parser")
    toks = linearize(soup.find("main") or soup.body)
    fields, cur = [], None
    part = section = sub = ""
    started = False

    def start(label):
        nonlocal cur
        cur = {"part": part, "section": section, "sub": sub, "label": label,
               "answer": [], "checks": [], "tables": []}
        fields.append(cur)

    for tok in toks:
        if tok[0] == "h":
            text, level = tok[1], tok[2]
            if level == 1:
                started = True
            elif level == 2:
                if text == "Data Collection Practices":
                    break
                part, section, sub = text, "", ""
            elif level == 3:
                section, sub = text, ""
            else:
                sub = text
            cur = None
            continue
        if not started:
            continue
        if tok[0] == "q":
            start(tok[1])
        else:
            if cur is None:
                start("")
            if tok[0] == "a":
                cur["answer"].append(tok[1])
            elif tok[0] == "c":
                cur["checks"].append((tok[1], tok[2]))
            elif tok[0] == "t":
                cur["tables"].append(tok[1])
    return soup, fields


# ---------------------------------------------------------------- parse

def write_csv(name, rows, cols):
    path = ROOT / name
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    print(f"{path.relative_to(ROOT.parent.parent)}: {len(rows)} rows")


def parse():
    chart = chart_rows()
    by_id = {r["study_id"]: r for r in chart}
    field_rows, check_rows, measure_rows, participant_rows, demo_rows = [], [], [], [], []
    missing = []

    for r in chart:
        sid = r["study_id"]
        d = RAW / sid
        if not (d / "page.html").exists():
            missing.append(sid)
            continue
        kind, url = (d / "kind.txt").read_text().split()[:2]
        r["page_kind"], r["url"] = kind, url
        soup, fields = parse_page((d / "page.html").read_text(encoding="utf-8"))
        for i, f in enumerate(fields):
            base = {"study_id": sid, "tool": r["title"], "study": r["study"], "seq": i,
                    "part": f["part"], "section": f["section"], "sub": f["sub"], "label": f["label"]}
            if f["answer"] or not (f["checks"] or f["tables"]):
                field_rows.append({**base, "answer": "; ".join(a for a in f["answer"] if a)})
            for item, sel in f["checks"]:
                check_rows.append({**base, "item": item, "selected": int(sel)})
            for t in f["tables"]:
                for row in t:
                    demo_rows.append({**base, "cells": " | ".join(row)})

        if kind == "GRP":
            measures = json.loads((d / "GetGRPMeasures.json").read_text(encoding="utf-8"))
            samples = json.loads((d / "GetAIStudyGRPSampleDataPerStudy.json").read_text(encoding="utf-8"))
            info = {}
            for grp in measures:
                for m in grp["GRPMeasureList"]:
                    info[m["AIStudyGRPMeasureID"]] = (grp["MeasureType"], m)
            seen = set()
            for smp in samples:
                mtype, m = info.get(smp["AIStudyGRPMeasureID"], (smp.get("MeasureType"), {}))
                seen.add(smp["AIStudyGRPMeasureID"])
                measure_rows.append({
                    "study_id": sid, "tool": r["title"], "study": r["study"],
                    "measure": smp["MeasureName"], "type": smp.get("MeasureType") or mtype,
                    "sample": html.unescape(smp.get("SampleTypeOther") or smp.get("SampleType") or ""),
                    "es": smp.get("PostES"), "p": smp.get("PostP"),
                    "symbol": html.unescape((smp.get("KeySymbol") or "") + (smp.get("NULLSymbol") or "")),
                    "n_program": smp.get("PostProgram_n"), "n_control": smp.get("PostControl_n"),
                    "reverse_coded": m.get("ReverseCoded"), "reliability": clean(m.get("Reliability")),
                    "relevance": clean(m.get("Relevance")), "exposure": clean(m.get("Exposure")),
                })
            for mid, (mtype, m) in info.items():  # measures with no effect-size row
                if mid not in seen:
                    measure_rows.append({
                        "study_id": sid, "tool": r["title"], "study": r["study"],
                        "measure": m["MeasureName"], "type": mtype,
                        "reverse_coded": m.get("ReverseCoded"), "reliability": clean(m.get("Reliability")),
                        "relevance": clean(m.get("Relevance")), "exposure": clean(m.get("Exposure")),
                    })
        elif kind == "SGL":
            for m in json.loads((d / "GetSGLMeasures.json").read_text(encoding="utf-8")):
                measure_rows.append({
                    "study_id": sid, "tool": r["title"], "study": r["study"],
                    "measure": m["MeasureName"], "type": m.get("MeasureType"),
                    "reverse_coded": m.get("ReverseCoded"), "reliability": clean(m.get("Reliability")),
                    "relevance": clean(m.get("Relevance")),
                })
            for p in json.loads((d / "GetSGLParticipantList.json").read_text(encoding="utf-8")):
                participant_rows.append({
                    "study_id": sid, "tool": r["title"], "study": r["study"],
                    "case": p.get("ParticipantCase"), "age_grade": p.get("AgeGrade"),
                    "gender": p.get("Gender"), "race": p.get("Race"), "ses": p.get("SocioStatus"),
                    "disability": p.get("DisabilityStatus"), "ell": p.get("EllStatus"),
                    "other": p.get("OtherDesc"),
                })

    if missing:
        print(f"WARNING: {len(missing)} studies not fetched yet: {' '.join(missing)}")
    base_cols = ["study_id", "tool", "study"]
    write_csv("chart.csv", chart, ["study_id"] + CHART_COLS[:4] + ["avg_es_targeted", "avg_es_broader"]
              + CHART_COLS[5:] + ["page_kind", "url"])
    write_csv("study_fields.csv", field_rows, base_cols + ["seq", "part", "section", "sub", "label", "answer"])
    write_csv("study_checks.csv", check_rows, base_cols + ["seq", "part", "section", "sub", "label", "item", "selected"])
    write_csv("study_tables.csv", demo_rows, base_cols + ["seq", "part", "section", "sub", "label", "cells"])
    write_csv("study_measures.csv", measure_rows, base_cols + [
        "measure", "type", "sample", "es", "p", "symbol", "n_program", "n_control",
        "reverse_coded", "reliability", "relevance", "exposure"])
    write_csv("sgl_participants.csv", participant_rows, base_cols + [
        "case", "age_grade", "gender", "race", "ses", "disability", "ell", "other"])


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "fetch":
        fetch()
    elif cmd == "parse":
        parse()
    else:
        sys.exit(__doc__)
