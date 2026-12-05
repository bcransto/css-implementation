"""NCII's Academic Screening Tools Chart: scrape it, parse it to CSV, and write a migration.

    .venv/bin/python scripts/ncii_screening.py fetch          # download (skips files already cached)
    .venv/bin/python scripts/ncii_screening.py parse          # cache -> data/ncii/screening/*.csv
    .venv/bin/python scripts/ncii_screening.py load OUT.sql [--db css.db]   # CSV -> migration

https://charts.intensiveintervention.org/ascreening is one HTML table, one row per tool x measure x
grade ("Area" on the chart is the measure). Ratings are <img> alt text; a <sup>d</sup> beside a
bubble means "Disaggregated data available" (the chart's legend); on this chart it appears beside
reliability and validity, never beside classification accuracy. Each row's
title links to /screening/tool/?id=<id>; that id is per measure, not per tool, and the page renders
its data in the HTML (one GET each). Page parsing reuses ncii_scrape.parse_page.

Load rules (same as ncii_load.py): never overwrite (upserts fill NULL columns only; the *_d flags of
an existing row are left alone); every row written carries as_of and its source. Reliability,
validity and classification-accuracy statistics tables are cached and parsed but not loaded.
--db names a copy of the database to check new tool ids against (warns on a silent merge).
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

BASE = base.BASE
ROOT = base.ROOT / "screening"
RAW = ROOT / "raw"
AS_OF = "2026-12"
SRC_CHART = f"NCII academic screening chart (scraped {AS_OF})"
SRC_PAGE = f"NCII screening detail page (vendor submission; scraped {AS_OF})"
CHART_URL = f"{BASE}/ascreening"

# chart (title, measure) -> existing tool id. A title alone maps every measure of that title.
EXISTING = {
    ("DIBELS 8th Edition", None): "dibels",
    ("Star", "Reading"): "star-r",
    ("Star", "Math"): "star-m",
    ("SpringMath", None): "springmath",      # same product as the intervention-chart tool
    ("Reading Plus", None): "reading-plus",  # InSight is Reading Plus's own screener
}
CHART_COLS = [
    "title", "measure", "grade_text", "ca_fall", "ca_winter", "ca_spring", "reliability", "validity",
    "sample_rep", "bias_analysis", "admin_format", "admin_time", "scoring_format", "decision_rules",
    "multi_rules_evidence",
]
RATING_COLS = ["ca_fall", "ca_winter", "ca_spring", "reliability", "validity"]


def grade_num(text):
    t = text.replace("Grade", "").strip()
    if t.startswith("Pre"):
        return -1
    if t in ("K", "Kindergarten"):
        return 0
    return int(t)


# ---------------------------------------------------------------- fetch

def chart_rows():
    soup = BeautifulSoup((RAW / "chart.html").read_text(encoding="utf-8"), "html.parser")
    table = soup.find("table")
    heads = [base.clean(th.get_text(" ")) for th in table.select("thead th")]
    assert heads[1:4] == ["Title", "Area", "Grade"], heads
    out = []
    for tr in table.select("tbody tr"):
        tds = tr.find_all("td", recursive=False)
        row = {"measure_id": tds[1].find("a")["href"].split("id=")[1]}
        for col, td in zip(CHART_COLS, tds[1:]):
            row[col] = base.cell_value(td)
        # 'd' (disaggregated data available) can follow any rating bubble; on the 2026-12 chart it
        # appears only beside reliability and validity
        for col, td in zip(RATING_COLS, tds[4:9]):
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
            r = s.get(f"{BASE}/screening/tool/?id={mid}", timeout=60)
            r.raise_for_status()
            f.write_text(r.text, encoding="utf-8")
            print(f"[{n}/{len(ids)}] {mid}", flush=True)
        except Exception as e:
            failed.append(mid)
            print(f"[{n}/{len(ids)}] {mid} FAILED: {e}", flush=True)
        time.sleep(base.DELAY)
    print(f"done; {len(failed)} failed" + (f": {' '.join(failed)}" if failed else ""))


# ---------------------------------------------------------------- parse

def parse():
    chart = chart_rows()
    ids = list(dict.fromkeys(r["measure_id"] for r in chart))
    first = {}
    for r in chart:
        first.setdefault(r["measure_id"], r)
    field_rows, check_rows, table_rows, missing = [], [], [], []
    for mid in ids:
        f = RAW / f"{mid}.html"
        if not f.exists():
            missing.append(mid)
            continue
        _, fields = base.parse_page(f.read_text(encoding="utf-8"))
        ident = {"measure_id": mid, "tool": first[mid]["title"], "measure": first[mid]["measure"]}
        for i, fl in enumerate(fields):
            b = {**ident, "seq": i, "section": fl["section"], "sub": fl["sub"], "label": fl["label"]}
            if fl["answer"] or not (fl["checks"] or fl["tables"]):
                field_rows.append({**b, "answer": "; ".join(a for a in fl["answer"] if a)})
            for item, sel in fl["checks"]:
                check_rows.append({**b, "item": item, "selected": int(sel)})
            for t in fl["tables"]:
                for row in t:
                    table_rows.append({**b, "cells": " | ".join(row)})
    if missing:
        print(f"WARNING: {len(missing)} pages not fetched yet")
    ROOT.mkdir(parents=True, exist_ok=True)
    write("chart.csv", chart, ["measure_id"] + CHART_COLS + ["grade"] + [c + "_d" for c in RATING_COLS])
    cols = ["measure_id", "tool", "measure", "seq", "section", "sub", "label"]
    write("measure_fields.csv", field_rows, cols + ["answer"])
    write("measure_checks.csv", check_rows, cols + ["item", "selected"])
    write("measure_tables.csv", table_rows, cols + ["cells"])


def write(name, rows, cols):
    path = ROOT / name
    with path.open("w", newline="", encoding="utf-8") as f:
        wr = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        wr.writeheader()
        wr.writerows(rows)
    print(f"{path.relative_to(ROOT.parent.parent.parent)}: {len(rows)} rows")


# ---------------------------------------------------------------- load

def read(name):
    with (ROOT / name).open(encoding="utf-8") as f:
        return list(csv.DictReader(f))


class Page:
    def __init__(self, fields, checks):
        self.fields, self.checks = fields, checks

    def get(self, prefix, section=None):
        for f in self.fields:
            if f["label"].startswith(prefix) and (section is None or f["section"] == section):
                return f["answer"].strip()
        return ""

    def checked(self, prefix):
        return [c["item"].strip() for c in self.checks if c["label"].startswith(prefix) and c["selected"] == "1"]

    def skill_flags(self):
        return [c["selected"] == "1" for c in self.checks if c["label"].startswith("ACADEMIC ONLY: What skills")]


GRADE_WORDS = {"Kindergarten": 0, "First grade": 1, "Second grade": 2, "Third grade": 3, "Fourth grade": 4,
               "Fifth grade": 5, "Sixth grade": 6, "Seventh grade": 7, "Eighth grade": 8, "Ninth grade": 9,
               "Tenth grade": 10, "Eleventh grade": 11, "Twelfth grade": 12, "Twelth grade": 12}


D_COLS = ("ca_fall_d", "ca_winter_d", "ca_spring_d", "reliability_d", "validity_d")


def tool_id_for(title, measure, slugs):
    return EXISTING.get((title, measure)) or EXISTING.get((title, None)) or slugs[title]


def load(out, db=None):
    q, slug, yes_no = base_load()
    chart = read("chart.csv")
    fields, checks = defaultdict(list), defaultdict(list)
    for r in read("measure_fields.csv"):
        fields[r["measure_id"]].append(r)
    for r in read("measure_checks.csv"):
        checks[r["measure_id"]].append(r)

    titles = list(dict.fromkeys(r["title"] for r in chart))
    slugs = {t: slug(t) for t in titles}
    by_measure = defaultdict(list)  # (tool_id, measure) -> chart rows
    for r in chart:
        by_measure[(tool_id_for(r["title"], r["measure"], slugs), r["measure"])].append(r)
    tools = defaultdict(list)  # tool_id -> [(measure, rows)]
    for (tid, m), rows in by_measure.items():
        tools[tid].append((m, rows))

    if db:
        con = sqlite3.connect(db)
        existing_ids = {r[0] for r in con.execute("SELECT id FROM tool")}
        dims = [r[0] for r in con.execute("SELECT id FROM dimension WHERE chart='screening' ORDER BY sort")]
        mapped = set(EXISTING.values())
        for tid in tools:
            if tid in existing_ids and tid not in mapped:
                print(f"WARNING: new tool id {tid!r} already exists in {db}; rows would merge into it")
    else:
        sys.exit("load needs --db (to read the screening dimension order)")

    sql = [f"""-- Content: NCII's whole Academic Screening Tools Chart ({len(titles)} tools on the chart, {len(by_measure)} measures,
-- {len(chart)} tool x measure x grade rows), scraped {AS_OF} with scripts/ncii_screening.py. Brad's call (2026-12-04):
-- load every tool, used here or not, as for the intervention chart.
-- Rules: nothing that exists is overwritten (upserts fill NULL columns only; an existing ncii_screening
-- row keeps its *_d flags); every row written carries as_of = '{AS_OF}' and its source.
-- Existing tools linked, not duplicated: DIBELS 8th Edition -> dibels; Star Reading -> star-r and Star Math
-- -> star-m (one 'Star' title on the chart); SpringMath -> springmath and Reading Plus (InSight) -> reading-plus
-- (both already here from the intervention chart).
-- grade: Pre-K = -1. *_d = the chart's 'd', "Disaggregated data available". The 63 checkboxes of
-- "What skills does the tool screen?" map by position to dimension (chart = 'screening'), per measure.
-- Reliability, validity and classification-accuracy statistics are not loaded (they stay in the CSVs).
-- Apply to the LIVE database:
--   ssh bcransto@pinto 'sqlite3 -bail ~/css-implementation/css.db' < db/migrations/{Path(out).name}
BEGIN;
"""]
    stats = defaultdict(int)
    for tid, measures in tools.items():
        title = measures[0][1][0]["title"]
        mids = [rows[0]["measure_id"] for _, rows in measures]
        pg = Page(fields[mids[0]], checks[mids[0]])
        obtain = pg.get("Where to Obtain:")
        parts = [p.strip() for p in obtain.split(";")]
        vendor = parts[0] or None
        site = pg.get("Website") or next((p for p in parts if re.search(r"www\.|https?://", p)), "")
        site = site.split(";")[0].strip()
        if site and not site.startswith("http"):
            site = "https://" + site
        sql.append(f"\n-- {title}: {', '.join(m for m, _ in measures)}")
        sql.append(f"INSERT OR IGNORE INTO tool (id, name, vendor, notes, url) VALUES ({q(tid)}, {q(title)}, "
                   f"{q(vendor)}, {q('On the ' + SRC_CHART)}, {q(site or None)});")

        grades = [GRADE_WORDS[g] for g in pg.checked("The tool is intended for use with the following grade") if g in GRADE_WORDS]
        ages = pg.checked("The tool is intended for use with the following age")
        if ages and not grades:
            grades = [-1]
        pops = pg.checked("The tool is intended for use with the following student popu")
        context = pg.checked("What is the administration context")
        # the technology checkboxes sit under "Does the tool require technology?"
        tech = pg.checked("Does the tool require technology") or pg.checked("If yes, what technology is required")
        tech_req = yes_no(pg.get("Does the tool require technology"))
        cost = []
        for label, name in (("Initial Cost:", "Initial"), ("Replacement Cost:", "Replacement")):
            a = pg.get(label, "Acquisition & Cost")
            if a:
                cost.append(f"{name}: {a}" + ("" if a.endswith(".") else "."))
        # the summary's "Included in Cost" answer runs on into the next answers; keep its first part
        incl = pg.get("Included in Cost:", "Acquisition & Cost").split(";")[0].replace("Included in Cost:", "").strip()
        if incl:
            cost.append(f"Included: {incl}")
        training = []
        req = yes_no(pg.get("Is training for the administrator required"))
        if req:
            training.append(f"Required: {req}.")
        t = pg.get("Training Requirements:", "Training & Technical Support")
        if t:
            training.append(t)
        prof = {
            "tool_id": tid,
            "grade_lo": min(grades) if grades else None,
            "grade_hi": max(grades) if grades else None,
            "intended_for": "; ".join(pops),
            "setting": "; ".join(context),
            "interventionist": pg.get("Qualified Administrators:"),
            "training": " ".join(training),
            "support": pg.get("Access to Technical Support:"),
            "cost": " ".join(cost),
            "technology": "; ".join(tech) or tech_req,
            "manual": yes_no(pg.get("Are training manuals and materials available")),
            "obtain": obtain,
            "description": pg.get("Please provide a description of your tool"),
            "source": SRC_PAGE + (f"; tool-level answers taken from the {measures[0][0]} page" if len(measures) > 1 else ""),
            "url": f"{BASE}/screening/tool/?id={mids[0]}",
            "as_of": AS_OF,
        }
        sql.append(upsert("tool_profile", ["tool_id"], prof, q))

        for m, rows in measures:
            mid = rows[0]["measure_id"]
            mp = Page(fields[mid], checks[mid])
            gs = [int(r["grade"]) for r in rows]
            sql.append(upsert("measure", ["tool_id", "measure"], {
                "tool_id": tid, "measure": m, "grade_lo": min(gs), "grade_hi": max(gs),
                "admin_format": rows[0]["admin_format"], "admin_time": rows[0]["admin_time"],
                "scoring_format": rows[0]["scoring_format"], "decision_rules": rows[0]["decision_rules"],
                "multi_rules_evidence": rows[0]["multi_rules_evidence"],
                "description": mp.get("Please provide a description of your tool"),
                "url": f"{BASE}/screening/tool/?id={mid}", "source": f"{SRC_CHART} and detail page",
                "as_of": AS_OF,
            }, q))
            stats["measures"] += 1
            for r in rows:
                row = {"tool_id": tid, "measure": m, "grade": int(r["grade"])}
                for c in RATING_COLS:
                    v = r[c]
                    row[c] = v if v in ("convincing", "partial", "unconvincing", "unavailable") else None
                for c in D_COLS:
                    row[c] = int(r[c])
                row["sample_rep"] = r["sample_rep"] or None
                row["bias_analysis"] = r["bias_analysis"] or None
                row["as_of"] = AS_OF
                sql.append(upsert("ncii_screening", ["tool_id", "measure", "grade"], row, q,
                                  keep=D_COLS))
                stats["chart rows"] += 1
            flags = mp.skill_flags()
            if len(flags) != len(dims):
                raise SystemExit(f"{title} / {m}: {len(flags)} skill checkboxes, expected {len(dims)}")
            for flag, dim in zip(flags, dims):
                if flag:
                    sql.append(f"INSERT OR IGNORE INTO tool_dimension (tool_id, measure, dimension_id, source, as_of) "
                               f"VALUES ({q(tid)}, {q(m)}, {q(dim)}, {q(SRC_PAGE)}, {q(AS_OF)});")
                    stats["skills"] += 1

        mlist = "; ".join(f"{m} (grades {fmt_grades([int(r['grade']) for r in rows])})" for m, rows in measures)
        sql.append(f"INSERT OR IGNORE INTO tool_evidence (tool_id, source, finding, url, notes, as_of) VALUES "
                   f"({q(tid)}, 'ncii', 'reviewed: academic screening chart', {q(CHART_URL)}, "
                   f"{q('Measures on the chart: ' + mlist + '. ' + SRC_CHART)}, {q(AS_OF)});")

    sql.append("\nCOMMIT;\n")
    Path(out).write_text("\n".join(sql), encoding="utf-8")
    print(f"wrote {out}: {len(tools)} tools, {dict(stats)}")


def fmt_grades(gs):
    names = ["Pre-K" if g == -1 else "K" if g == 0 else str(g) for g in sorted(set(gs))]
    return f"{names[0]}-{names[-1]}" if len(names) > 1 else names[0]


def upsert(table, key_cols, row, q, keep=()):
    cols = list(row)
    vals = ", ".join(q(row[c]) for c in cols)
    sets = []
    for c in cols:
        if c in key_cols or c in keep:
            continue
        if c == "source":
            sets.append(f"source = CASE WHEN {table}.source IS NULL THEN excluded.source || "
                        f"'; columns set before this load were kept' ELSE {table}.source END")
        else:
            sets.append(f"{c} = COALESCE({table}.{c}, excluded.{c})")
    return (f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({vals})\n"
            f"  ON CONFLICT ({', '.join(key_cols)}) DO UPDATE SET {', '.join(sets)};")


def base_load():
    import ncii_load
    return ncii_load.q, ncii_load.slug, ncii_load.yes_no


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "fetch":
        fetch()
    elif cmd == "parse":
        parse()
    elif cmd == "load" and len(sys.argv) >= 3:
        db = sys.argv[sys.argv.index("--db") + 1] if "--db" in sys.argv else None
        load(sys.argv[2], db)
    else:
        sys.exit(__doc__)
