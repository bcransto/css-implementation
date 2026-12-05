"""NCII's Academic Progress Monitoring Tools Chart: scrape it, parse it to CSV, and write a migration.

    .venv/bin/python scripts/ncii_pm.py fetch
    .venv/bin/python scripts/ncii_pm.py parse
    .venv/bin/python scripts/ncii_pm.py load OUT.sql --db css.db

Same shape as ncii_screening.py: https://charts.intensiveintervention.org/aprogressmonitoring is one
HTML table, one row per tool x measure ("Area") x grade x measure type (End Year Goal = general
outcome, Short Term Skill = mastery). Each row links to /progressmonitoring/tool/?id=<id>, one page
per measure, data in the HTML. A <sup>d</sup> beside a bubble = "Disaggregated data available";
ncii_pm keeps it for reliability and validity (reliability_d, validity_d); the slope flags stay in chart.csv.

Load rules as before: never overwrite (fill NULL columns only); every row written carries as_of and
its source. A measure already on the screening chart is the same measure row (its screening values
are kept; the PM load fills roi_eoy and anything else still empty).
"""
import csv
import re
import sqlite3
import sys
import time
from collections import defaultdict
from pathlib import Path

import requests
from bs4 import BeautifulSoup

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ncii_scrape as base  # noqa: E402
import ncii_load  # noqa: E402
from ncii_screening import GRADE_WORDS, Page, grade_num, upsert  # noqa: E402

BASE = base.BASE
ROOT = base.ROOT / "pm"
RAW = ROOT / "raw"
AS_OF = "2026-12"
SRC_CHART = f"NCII academic progress monitoring chart (scraped {AS_OF})"
SRC_PAGE = f"NCII PM detail page (vendor submission; scraped {AS_OF})"
CHART_URL = f"{BASE}/aprogressmonitoring"

# chart (title, measure) -> existing tool id; measure None = every measure of that title.
# Titles that match an existing tool's name exactly are linked automatically.
EXISTING = {
    ("Acadience Reading K-6 (aka DIBELS Next®)", None): "acadience-reading-k-6-aka-dibels-next",
    ("Star", "Reading"): "star-r",
    ("Star", "Math"): "star-m",
    ("i-Ready Inform™ (formerly i-Ready Diagnostic) and Growth Monitoring", None): "i-ready-inform-formerly-i-ready-diagnostic",
    ("Istation's Indicators of Progress (ISIP)", None): "istation-s-indicators-of-progress-isip",
    # FastBridge sells these as FAST assessments; the measure keeps the chart's name and its
    # notes say which FAST title it came from
    ("FAST CBMmath", None): "fastbridge",
    ("FAST CBMreading", None): "fastbridge",
    ("FAST earlyMath", None): "fastbridge",
    ("FAST earlyReading", None): "fastbridge",
}
CHART_COLS = [
    "title", "measure", "grade_text", "measure_type", "reliability", "validity", "bias_analysis",
    "slope_reliability", "slope_validity", "alt_forms", "rules_goals", "rules_instruction",
    "admin_format", "admin_time", "scoring_format", "roi_eoy",
]
RATING_COLS = ["reliability", "validity", "slope_reliability", "slope_validity", "alt_forms",
               "rules_goals", "rules_instruction"]
RATINGS = ("convincing", "partial", "unconvincing", "unavailable")
DIM_GROUPS = ["Reading", "Spelling & Written Expression", "Mathematics"]  # 8 + 2 + 7 = dimension (chart='pm')


def chart_rows():
    soup = BeautifulSoup((RAW / "chart.html").read_text(encoding="utf-8"), "html.parser")
    table = soup.find("table")
    heads = [base.clean(th.get_text(" ")) for th in table.select("thead th")]
    assert heads[1:5] == ["Title", "Area", "Grade", "Measure Type"], heads
    out = []
    for tr in table.select("tbody tr"):
        tds = tr.find_all("td", recursive=False)
        row = {"measure_id": tds[1].find("a")["href"].split("id=")[1]}
        for col, td in zip(CHART_COLS, tds[1:]):
            row[col] = base.cell_value(td)
        for col, td in zip(CHART_COLS[4:12], tds[5:13]):
            if col in RATING_COLS:
                row[col + "_d"] = int(bool(td.find("sup")))
        row["grade"] = grade_num(row["grade_text"])
        out.append(row)
    return out


def fetch():
    RAW.mkdir(parents=True, exist_ok=True)
    s = requests.Session()
    s.headers.update(base.HEADERS)
    chart = RAW / "chart.html"
    if not chart.exists():
        r = s.get(CHART_URL, timeout=60)
        r.raise_for_status()
        chart.write_text(r.text, encoding="utf-8")
        time.sleep(base.DELAY)
    ids = list(dict.fromkeys(r["measure_id"] for r in chart_rows()))
    print(f"{len(ids)} measure pages")
    failed = []
    for n, mid in enumerate(ids, 1):
        f = RAW / f"{mid}.html"
        if f.exists():
            continue
        try:
            r = s.get(f"{BASE}/progressmonitoring/tool/?id={mid}", timeout=60)
            r.raise_for_status()
            f.write_text(r.text, encoding="utf-8")
            print(f"[{n}/{len(ids)}] {mid}", flush=True)
        except Exception as e:
            failed.append(mid)
            print(f"[{n}/{len(ids)}] {mid} FAILED: {e}", flush=True)
        time.sleep(base.DELAY)
    print(f"done; {len(failed)} failed" + (f": {' '.join(failed)}" if failed else ""))


def write(name, rows, cols):
    path = ROOT / name
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    print(f"{path.relative_to(ROOT.parent.parent.parent)}: {len(rows)} rows")


def parse():
    chart = chart_rows()
    first = {}
    for r in chart:
        first.setdefault(r["measure_id"], r)
    field_rows, check_rows, table_rows = [], [], []
    for mid, r0 in first.items():
        f = RAW / f"{mid}.html"
        if not f.exists():
            print(f"WARNING: {mid} not fetched")
            continue
        _, fields = base.parse_page(f.read_text(encoding="utf-8"))
        ident = {"measure_id": mid, "tool": r0["title"], "measure": r0["measure"]}
        for i, fl in enumerate(fields):
            b = {**ident, "seq": i, "section": fl["section"], "sub": fl["sub"], "label": fl["label"]}
            if fl["answer"] or not (fl["checks"] or fl["tables"]):
                field_rows.append({**b, "answer": "; ".join(a for a in fl["answer"] if a)})
            for item, sel in fl["checks"]:
                check_rows.append({**b, "item": item, "selected": int(sel)})
            for t in fl["tables"]:
                for row in t:
                    table_rows.append({**b, "cells": " | ".join(row)})
    ROOT.mkdir(parents=True, exist_ok=True)
    write("chart.csv", chart, ["measure_id"] + CHART_COLS + ["grade"] + [c + "_d" for c in RATING_COLS])
    cols = ["measure_id", "tool", "measure", "seq", "section", "sub", "label"]
    write("measure_fields.csv", field_rows, cols + ["answer"])
    write("measure_checks.csv", check_rows, cols + ["item", "selected"])
    write("measure_tables.csv", table_rows, cols + ["cells"])


def read(name):
    with (ROOT / name).open(encoding="utf-8") as f:
        return list(csv.DictReader(f))


def load(out, db):
    q, slug, yes_no = ncii_load.q, ncii_load.slug, ncii_load.yes_no
    con = sqlite3.connect(db)
    by_name = {name: tid for tid, name in con.execute("SELECT id, name FROM tool")}
    existing_ids = set(by_name.values())
    dims = [r[0] for r in con.execute("SELECT id FROM dimension WHERE chart='pm' ORDER BY sort")]

    chart = read("chart.csv")
    fields, checks = defaultdict(list), defaultdict(list)
    for r in read("measure_fields.csv"):
        fields[r["measure_id"]].append(r)
    for r in read("measure_checks.csv"):
        checks[r["measure_id"]].append(r)

    def tool_id(r):
        return (EXISTING.get((r["title"], r["measure"])) or EXISTING.get((r["title"], None))
                or by_name.get(r["title"]) or slug(r["title"]))

    by_measure = defaultdict(list)
    for r in chart:
        by_measure[(tool_id(r), r["measure"])].append(r)
    tools = defaultdict(list)
    for (tid, m), rows in by_measure.items():
        tools[tid].append((m, rows))
    linked = {tid for tid in tools if tid in existing_ids}
    for tid in tools:
        if tid in existing_ids and tid not in set(EXISTING.values()) and tid not in by_name.values():
            print(f"WARNING: {tid} collides with an existing id")

    sql = [f"""-- Content: NCII's whole Academic Progress Monitoring Tools Chart ({len({r['title'] for r in chart})} titles on the chart,
-- {len(by_measure)} measures, {len(chart)} tool x measure x grade x measure-type rows), scraped {AS_OF} with
-- scripts/ncii_pm.py. Brad's call (2026-12-04): load the whole chart, as for screening and intervention.
-- Rules: nothing that exists is overwritten (upserts fill NULL columns only); every row written carries
-- as_of = '{AS_OF}' and its source. A measure already loaded from the screening chart is the same row.
-- Existing tools linked ({len(linked)}): {', '.join(sorted(linked))}.
-- Name matches are automatic; by hand: Acadience Reading K-6 (aka DIBELS Next(R)), Star Reading/Math,
-- i-Ready Inform ... and Growth Monitoring, Istation's ISIP (apostrophe variant), FAST CBMmath / CBMreading /
-- earlyMath / earlyReading -> fastbridge (measure.notes names the FAST title).
-- grade: Pre-K = -1. The PM checklist ("What dimensions does the tool assess?", 17 boxes) maps by
-- position to dimension (chart = 'pm'), per measure. reliability_d / validity_d = the chart's 'd'
-- (disaggregated data available); an existing row keeps its flags. The 'd' beside the slope bubbles
-- has no column and stays in data/ncii/pm/chart.csv.
-- Apply to the LIVE database:
--   ssh bcransto@pinto 'sqlite3 -bail ~/css-implementation/css.db' < db/migrations/{Path(out).name}
BEGIN;
"""]
    stats = defaultdict(int)
    for tid, measures in tools.items():
        titles = sorted({r["title"] for _, rows in measures for r in rows})
        mids = [rows[0]["measure_id"] for _, rows in measures]
        pg = Page(fields[mids[0]], checks[mids[0]])
        obtain = pg.get("Where to Obtain:")
        parts = [p.strip() for p in obtain.split(";")]
        site = (pg.get("Website") or "").split(";")[0].strip() or next(
            (p for p in parts if re.search(r"www\.|https?://", p)), "")
        if site and not site.startswith("http"):
            site = "https://" + site
        sql.append(f"\n-- {' / '.join(titles)} -> {tid}: {', '.join(m for m, _ in measures)}")
        sql.append(f"INSERT OR IGNORE INTO tool (id, name, vendor, notes, url) VALUES ({q(tid)}, {q(titles[0])}, "
                   f"{q(parts[0] or None)}, {q('On the ' + SRC_CHART)}, {q(site or None)});")

        grades = [GRADE_WORDS[g] for g in pg.checked("The tool is intended for use with the following grade") if g in GRADE_WORDS]
        if pg.checked("The tool is intended for use with the following age") and not grades:
            grades = [-1]
        cost = []
        for label, name in (("Initial Cost:", "Initial"), ("Replacement Cost:", "Replacement")):
            a = pg.get(label, "Acquisition & Cost")
            if a:
                cost.append(f"{name}: {a}" + ("" if a.endswith(".") else "."))
        incl = pg.get("Included in Cost:", "Acquisition & Cost").split(";")[0].strip()
        if incl:
            cost.append(f"Included: {incl}")
        training = []
        req = yes_no(pg.get("Is training for the administrator required"))
        if req:
            training.append(f"Required: {req}.")
        t = pg.get("Training Requirements:", "Training & Technical Support")
        if t:
            training.append(t)
        tech = pg.checked("Does the program require technology") or pg.checked("Does the tool require technology")
        tech_req = yes_no(pg.get("Does the program require technology") or pg.get("Does the tool require technology"))
        sql.append(upsert("tool_profile", ["tool_id"], {
            "tool_id": tid,
            "grade_lo": min(grades) if grades else None,
            "grade_hi": max(grades) if grades else None,
            "intended_for": "; ".join(pg.checked("The tool is intended for use with the following student popu")),
            "setting": "; ".join(pg.checked("What is the administration context")),
            "interventionist": pg.get("Qualified Administrators:"),
            "training": " ".join(training),
            "support": pg.get("Access to Technical Support:"),
            "cost": " ".join(cost),
            "technology": "; ".join(tech) or tech_req,
            "manual": yes_no(pg.get("Are training manuals and materials available")),
            "obtain": obtain,
            "description": pg.get("Please provide a description of your tool"),
            "source": SRC_PAGE + (f"; tool-level answers taken from the {measures[0][0]} page" if len(measures) > 1 else ""),
            "url": f"{BASE}/progressmonitoring/tool/?id={mids[0]}",
            "as_of": AS_OF,
        }, q))

        for m, rows in measures:
            mid = rows[0]["measure_id"]
            mp = Page(fields[mid], checks[mid])
            gs = [int(r["grade"]) for r in rows]
            fast = rows[0]["title"] if rows[0]["title"].startswith("FAST ") else None
            sql.append(upsert("measure", ["tool_id", "measure"], {
                "tool_id": tid, "measure": m, "grade_lo": min(gs), "grade_hi": max(gs),
                "admin_format": rows[0]["admin_format"], "admin_time": rows[0]["admin_time"],
                "scoring_format": rows[0]["scoring_format"], "roi_eoy": rows[0]["roi_eoy"],
                "description": mp.get("Please provide a description of your tool"),
                "url": f"{BASE}/progressmonitoring/tool/?id={mid}", "source": f"{SRC_CHART} and detail page",
                "as_of": AS_OF, "notes": f"On the PM chart under {fast}" if fast else None,
            }, q))
            stats["measures"] += 1
            for r in rows:
                row = {"tool_id": tid, "measure": m, "grade": int(r["grade"]), "measure_type": r["measure_type"]}
                for c in RATING_COLS:
                    row[c] = r[c] if r[c] in RATINGS else None
                row["reliability_d"] = int(r["reliability_d"])
                row["validity_d"] = int(r["validity_d"])
                row["bias_analysis"] = r["bias_analysis"] or None
                row["as_of"] = AS_OF
                sql.append(upsert("ncii_pm", ["tool_id", "measure", "grade", "measure_type"], row, q,
                                  keep=("reliability_d", "validity_d")))
                stats["chart rows"] += 1
            flags = [c["selected"] == "1" for g in DIM_GROUPS for c in mp.checks if c["label"] == g]
            if len(flags) != len(dims):
                raise SystemExit(f"{titles} / {m}: {len(flags)} PM dimension boxes, expected {len(dims)}")
            for flag, dim in zip(flags, dims):
                if flag:
                    sql.append(f"INSERT OR IGNORE INTO tool_dimension (tool_id, measure, dimension_id, source, as_of) "
                               f"VALUES ({q(tid)}, {q(m)}, {q(dim)}, {q(SRC_PAGE)}, {q(AS_OF)});")
                    stats["dimensions"] += 1

        mlist = "; ".join(f"{m} ({'/'.join(sorted({r['measure_type'] for r in rows}))})" for m, rows in measures)
        sql.append(f"INSERT OR IGNORE INTO tool_evidence (tool_id, source, finding, url, notes, as_of) VALUES "
                   f"({q(tid)}, 'ncii', 'reviewed: academic progress monitoring chart', {q(CHART_URL)}, "
                   f"{q('Measures on the chart: ' + mlist + '. ' + SRC_CHART)}, {q(AS_OF)});")

    sql.append("\nCOMMIT;\n")
    Path(out).write_text("\n".join(sql), encoding="utf-8")
    print(f"wrote {out}: {len(tools)} tools ({len(linked)} existing), {dict(stats)}")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "fetch":
        fetch()
    elif cmd == "parse":
        parse()
    elif cmd == "load" and len(sys.argv) >= 3 and "--db" in sys.argv:
        load(sys.argv[2], sys.argv[sys.argv.index("--db") + 1])
    else:
        sys.exit(__doc__)
