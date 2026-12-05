"""Write a migration that loads the scraped NCII academic intervention chart (data/ncii/*.csv, made by
ncii_scrape.py) into tool, tool_profile, tool_dimension, tool_evidence and ncii_intervention.

    .venv/bin/python scripts/ncii_load.py db/migrations/2026-12-04-ncii-intervention-chart.sql

Rules:
  - Never overwrite. Rows that already exist keep every value they have; the load only fills columns
    that are NULL (upserts with COALESCE(existing, new)). tool_evidence rows are added for a tool and
    source only when that tool has no row from that source yet; tool and tool_dimension use OR IGNORE.
  - Mark source and date. Every row written carries as_of = AS_OF and says it came from the scrape.
  - Per-measure effect sizes (study_measures.csv) are not loaded (no table; decided 2026-12-04).
"""
import csv
import re
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent / "data" / "ncii"
AS_OF = "2026-12"
SRC_PAGE = f"NCII intervention tool page (vendor submission; scraped {AS_OF})"
SRC_CHART = f"NCII academic intervention chart (scraped {AS_OF})"
CHART_URL = "https://charts.intensiveintervention.org/aintervention"

# chart titles that are already tools here
EXISTING = {
    "Read Naturally": "read-nat",
    "Fraction Face-Off! (previously Fraction Challenge)": "ffo",
}
GRADES = {
    "Age 0-3": -2, "Age 3-5": -1, "Kindergarten": 0, "First grade": 1, "Second grade": 2,
    "Third grade": 3, "Fourth grade": 4, "Fifth grade": 5, "Sixth grade": 6, "Seventh grade": 7,
    "Eighth grade": 8, "Ninth grade": 9, "Tenth grade": 10, "Eleventh grade": 11, "Twelth grade": 12,
}
# NCII's focus-area checklists, in page order, against dimension ids (chart = 'intervention').
# NCII prints the 4th Early Literacy item as "Phonological awarenessEarly writing": a template typo
# for "Early writing" (no program checks it; agreed 2026-12-04).
DIMENSIONS = {
    "Early Literacy": ["i-el-print", "i-el-alphabet", "i-el-pa", "i-el-writing", "i-el-decoding", "i-el-other"],
    "Language": ["i-lang-vocab", "i-lang-grammar", "i-lang-syntax", "i-lang-listening", "i-lang-other"],
    "Reading": ["i-r-pa", "i-r-phonics", "i-r-comp", "i-r-fluency", "i-r-vocab", "i-r-spelling", "i-r-other"],
    "Mathematics": ["i-m-computation", "i-m-concepts", "i-m-whole", "i-m-comprehensive", "i-m-algebra",
                    "i-m-fractions", "i-m-geometry", "i-m-other"],
    "Writing": ["i-w-handwriting", "i-w-spelling", "i-w-sentence", "i-w-planning", "i-w-other"],
    "Externalizing Behavior": ["i-ext-aggression", "i-ext-threats", "i-ext-property", "i-ext-noncompliance",
                               "i-ext-disengagement", "i-ext-disruptive", "i-ext-social", "i-ext-other"],
    "Internalizing Behavior": ["i-int-depression", "i-int-anxiety", "i-int-social", "i-int-phobia", "i-int-other"],
}


def read(name):
    with (ROOT / name).open(encoding="utf-8") as f:
        return list(csv.DictReader(f))


def q(v):
    """SQL literal: NULL for None/''."""
    if v is None or v == "":
        return "NULL"
    if isinstance(v, int):
        return str(v)
    return "'" + str(v).replace("'", "''") + "'"


URL_RE = re.compile(r"(?<![@\w.-])(?:https?://|www\.)[^\s;,()<>]+"
                    r"|(?<![@\w.-])[a-z0-9-]+(?:\.[a-z0-9-]+)*\.(?:com|org|edu|net|gov|us)(?:/[^\s;,()<>]*)?", re.I)


def site_url(text):
    """The first web address in NCII's "Where to Obtain" text, as a link: a full http(s) URL if there is
    one, else www.something, else a bare domain. Email addresses are skipped. None if there is none."""
    found = [m.group(0).rstrip(".") for m in URL_RE.finditer(text or "")]
    for test in (lambda u: u.lower().startswith("http"), lambda u: u.lower().startswith("www."), lambda u: True):
        for u in found:
            if test(u):
                return u if u.lower().startswith("http") else "https://" + u
    return None


def slug(title):
    s = title.lower().replace("®", "").replace("&", "and")
    s = re.sub(r"\(previously[^)]*\)", "", s)
    return re.sub(r"[^a-z0-9]+", "-", s).strip("-")


def num(v):
    """'38.00' -> '38', '2.50' -> '2.5', '' -> None."""
    v = (v or "").strip()
    if not v:
        return None
    try:
        f = float(v)
    except ValueError:
        return v
    return str(int(f)) if f == int(f) else str(f)


def to_int(v):
    n = num(v)
    try:
        return int(float(n)) if n is not None else None
    except ValueError:
        return None


def yes_no(v):
    v = (v or "").strip()
    return v.split(";")[0].split(" If yes")[0].strip() or None


class Study:
    """One study page's fields and checkboxes, looked up by label prefix."""

    def __init__(self, sid, fields, checks):
        self.sid = sid
        self.fields = fields
        self.checks = checks

    def get(self, prefix, part=None, nth=0):
        hits = [f["answer"] for f in self.fields if f["label"].startswith(prefix)
                and (part is None or f["part"] == part)]
        return hits[nth].strip() if len(hits) > nth else ""

    def all(self, prefix, part=None):
        return [f for f in self.fields if f["label"].startswith(prefix) and (part is None or f["part"] == part)]

    def checked(self, prefix):
        return [c["item"].strip() for c in self.checks if c["label"].startswith(prefix) and c["selected"] == "1"]


def profile(s, url):
    grades = [GRADES[g] for g in s.checked("The program is intended for use in the following age") if g in GRADES]
    groups = s.checked("The program is intended for use with the following groups")
    other = s.get("If other, please describe:", "Program Information")
    if other:
        groups.append(f"Other: {other}")
    staff = s.checked("What types or professionals are qualified")
    staff_other = [f["answer"] for f in s.all("If other, please describe:", "Program Information")
                   if f["section"] == "Training" and f["answer"]]
    staff += [f"Other: {a}" for a in staff_other]

    group_n = s.get("If group-delivered, how many students")
    nums = [int(n) for n in re.findall(r"\d+", group_n)]
    weeks_na = "N/A (implemented until effective)" in s.checked("Minimum number of weeks")

    training = []
    req = yes_no(s.get("Is training for the instructor or interventionist required"))
    if req:
        training.append(f"Required: {req}.")
    for label in ("Describe the time required for instructor", "If yes, is the necessary training free",
                  "Describe the format and content of the instructor"):
        a = s.get(label)
        if a:
            training.append(a if a.endswith(".") else a + ".")
    expertise = s.get("Does the program assume that the instructor")
    if expertise.startswith("Yes"):
        detail = expertise.split("please describe:", 1)[-1].strip(" ;")
        training.append(f"Assumes expertise: {detail or 'yes'}")

    cost = []
    for label, name in (("Initial Cost:", "Initial"), ("Replacement Cost:", "Replacement")):
        a = s.get(label, "Summary")
        if a:
            cost.append(f"{name}: {a}")
    tech = s.checked("If yes, what technology is required")
    tech_more = s.get("If your program requires additional technology")
    if tech_more:
        tech.append(tech_more)
    tech = "; ".join(tech) or yes_no(s.get("Does the program require technology?")) or s.get("Is Technology Required?", "Summary")

    return {
        "grade_lo": min(grades) if grades else None,
        "grade_hi": max(grades) if grades else None,
        "intended_for": "; ".join(groups),
        "setting": "; ".join(s.checked("Setting for which the program is designed")),
        "max_group": max(nums) if nums else None,
        "minutes": to_int(s.get("Minimum number of minutes per session", "Program Information")),
        "min_per_week": to_int(s.get("Minimum number of sessions per week", "Program Information")),
        "min_weeks": None if weeks_na else to_int(s.get("Minimum number of weeks", "Program Information")),
        "interventionist": "; ".join(staff),
        "training": " ".join(training),
        "support": s.get("Access to Technical Support:", "Summary"),
        "cost": " ".join(c if c.endswith(".") else c + "." for c in cost),
        "technology": tech,
        "manual": yes_no(s.get("Does the program include highly specified teacher manuals")),
        "fidelity_checklist": yes_no(s.get("Do you provide fidelity of implementation guidance")),
        "obtain": s.get("Where to Obtain:", "Summary"),
        "description": s.get("Please provide a description of program"),
        "source": SRC_PAGE,
        "url": url,
        "as_of": AS_OF,
    }


def study_row(s, chart, tables, participants):
    kind = chart["page_kind"]
    # grades: the Grade Level comparability table (GRP) or the participant list (SGL)
    grades = []
    if kind == "GRP":
        for t in tables:
            if t["section"] == "Grade Level":
                cells = [c.strip() for c in t["cells"].split("|")]
                if len(cells) >= 3 and cells[0].startswith(("Grade", "Kindergarten", "Age")) and (cells[1] or cells[2]):
                    grades.append(cells[0].replace("Grade ", "").replace("Kindergarten", "K"))
    else:
        grades = sorted({p["age_grade"] for p in participants if p["age_grade"]})

    delivered = s.checked("How was the program delivered")
    avg, lo, hi = (num(s.get(x)) for x in ("Average group size", "Minimum group size", "Maximum group size"))
    size = ", ".join(delivered)
    if lo or hi or avg:
        rng = f"{lo}-{hi}" if lo and hi and lo != hi else (lo or hi or "")
        size += f" ({rng}{', ' if rng and avg else ''}{'mean ' + avg if avg else ''})"

    # duration: one value per condition (single-case pages list Condition A, B, C...)
    def per(label):
        vals = [num(f["answer"]) for f in s.all(label) if num(f["answer"])]
        return "; ".join(vals) if vals else None

    if kind == "GRP":
        assignment = s.get("What method was used to determine students' placement")
        analysis = s.get("Describe the analyses used to determine")
    else:
        assignment = "Single-case design"
        analysis = s.get("Describe the method of analyses")
    notes = f"From {SRC_PAGE}."
    if analysis:
        notes += f" Analysis: {analysis}"

    return {
        "study_type": chart["study_type"],
        "design": chart["design"] or None,
        "es_targeted": chart["avg_es_targeted"],
        "es_broader": chart["avg_es_broader"],
        "disagg_es": chart["disagg_es"],
        "visual_analysis": chart["visual_analysis"] or None,
        "participants": chart["participants"] or None,
        "fidelity": chart["fidelity"] or None,
        "targeted_measures": chart["targeted_measures"] or None,
        "broader_measures": chart["broader_measures"] or None,
        "n_outcome_measures": chart["n_outcome_measures"],
        "sample": s.get("Describe how students were selected to participate"),
        "grades": ", ".join(grades),
        "assignment": assignment,
        "group_size": size,
        "weeks": per("Weeks"),
        "per_week": per("Sessions per week"),
        "minutes": per("Duration of sessions in minutes"),
        "deliverer": s.get("What were the background, experience, training"),
        "notes": notes,
        "url": chart["url"],
        "as_of": AS_OF,
    }


def wwc_essa(text):
    """Split NCII's 'Summary of WWC / E-ESSA Findings' blob into (wwc, essa) findings."""
    text = re.sub(r"\s*Full Report\s*", " ", text or "").strip(" ;")
    m = re.search(r"Evidence for ESSA", text)
    wwc = text[:m.start()] if m else text
    essa = text[m.end():] if m else ""
    wwc = re.sub(r"^\s*What Works Clearinghouse Review\s*", "", wwc).strip(" ;")
    return wwc, essa.strip(" ;")


def upsert(table, key_cols, row):
    cols = key_cols + [c for c in row if c not in key_cols]
    vals = ", ".join(q(row[c]) for c in cols)
    sets = []
    for c in cols:
        if c in key_cols:
            continue
        if c == "source":
            # a row that already existed keeps its source; if it had none, say what filled it
            sets.append(f"source = CASE WHEN {table}.source IS NULL THEN excluded.source || "
                        f"'; columns set before this load were kept' ELSE {table}.source END")
        else:
            sets.append(f"{c} = COALESCE({table}.{c}, excluded.{c})")
    return (f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({vals})\n"
            f"  ON CONFLICT ({', '.join(key_cols)}) DO UPDATE SET {', '.join(sets)};")


def main(out):
    chart = read("chart.csv")
    fields, checks, tables, parts = defaultdict(list), defaultdict(list), defaultdict(list), defaultdict(list)
    for r in read("study_fields.csv"):
        fields[r["study_id"]].append(r)
    for r in read("study_checks.csv"):
        checks[r["study_id"]].append(r)
    for r in read("study_tables.csv"):
        tables[r["study_id"]].append(r)
    for r in read("sgl_participants.csv"):
        parts[r["study_id"]].append(r)

    by_tool = defaultdict(list)
    for r in chart:
        by_tool[r["title"]].append(r)

    ids = {t: EXISTING.get(t, slug(t)) for t in by_tool}
    assert len(set(ids.values())) == len(ids), "slug collision"

    sql = [f"""-- Content: NCII's whole Academic Intervention Tools Chart ({len(by_tool)} programs, {len(chart)} studies),
-- scraped {AS_OF} with scripts/ncii_scrape.py and written by scripts/ncii_load.py. Brad's call (2026-12-04):
-- load every program, used here or not, so the chart can be searched and sliced here.
-- Rules: nothing that exists is overwritten (upserts fill NULL columns only; evidence is added only for
-- a tool/source pair with no row yet); every row written carries as_of = '{AS_OF}' and its source.
-- Existing tools linked, not duplicated: Read Naturally -> read-nat, Fraction Face-Off -> ffo.
-- tool_profile.grade_lo: Age 3-5 = -1 (pre-K), Age 0-3 = -2. Per-measure effect sizes are not loaded.
-- NCII's focus-area item "Phonological awarenessEarly writing" is taken as Early writing (i-el-writing).
-- Apply to the LIVE database:
--   ssh bcransto@pinto 'sqlite3 -bail ~/css-implementation/css.db' < db/migrations/{Path(out).name}
BEGIN;
"""]
    stats = defaultdict(int)
    for title, studies in by_tool.items():
        tid = ids[title]
        first = Study(studies[0]["study_id"], fields[studies[0]["study_id"]], checks[studies[0]["study_id"]])
        obtain = first.get("Where to Obtain:", "Summary").split(";")
        vendor = obtain[0].strip() or None
        site = site_url("; ".join(obtain))
        sql.append(f"\n-- {title} ({len(studies)} {'study' if len(studies) == 1 else 'studies'})")
        sql.append(f"INSERT OR IGNORE INTO tool (id, name, vendor, notes, url) VALUES "
                   f"({q(tid)}, {q(title)}, {q(vendor)}, {q('On the ' + SRC_CHART)}, {q(site)});")

        prof = profile(first, studies[0]["url"])
        variants = {tuple(sorted((f["label"], f["answer"]) for f in fields[s["study_id"]]
                                 if f["part"] in ("Summary", "Program Information"))) for s in studies}
        if len(variants) > 1:
            prof["source"] += (f"; the vendor answers differ across this tool's {len(studies)} study pages, "
                               f"taken from {studies[0]['study']}")
            stats["profile variants"] += 1
        sql.append(upsert("tool_profile", ["tool_id"], {"tool_id": tid, **prof}))

        for grp, dims in DIMENSIONS.items():
            items = [c for c in first.checks if c["label"] == grp]
            if len(items) != len(dims):
                raise SystemExit(f"{title}: {grp} has {len(items)} items, expected {len(dims)}")
            for c, dim in zip(items, dims):
                if c["selected"] == "1":
                    sql.append(f"INSERT OR IGNORE INTO tool_dimension (tool_id, measure, dimension_id, source, as_of) "
                               f"VALUES ({q(tid)}, '-', {q(dim)}, {q(SRC_PAGE)}, {q(AS_OF)});")
                    stats["dimensions"] += 1

        # evidence: NCII (studies on the chart), WWC and Evidence for ESSA as NCII quotes them
        names = "; ".join(s["study"] for s in studies)
        eligible = first.get("How many additional research studies are potentially eligible")
        cites = first.get("Citations for Additional Research Studies")
        note = f"Studies on the chart: {names}."
        if eligible:
            note += f" NCII counts {eligible} other {'study' if eligible == '1' else 'studies'} potentially eligible for review"
            note += f": {cites}" if cites else "."
        wwc, essa = wwc_essa(first.get("Summary of WWC / E-ESSA Findings"))
        n = len(studies)
        ev = [("ncii", f"{n} {'study' if n == 1 else 'studies'} reviewed", CHART_URL, note)]
        if wwc:
            ev.append(("wwc", wwc, None, f"As quoted on the NCII study page; {SRC_CHART}"))
        if essa:
            ev.append(("essa", essa, None, f"As quoted on the NCII study page; {SRC_CHART}"))
        for src, finding, url, notes in ev:
            sql.append(f"INSERT INTO tool_evidence (tool_id, source, finding, url, notes, as_of) "
                       f"SELECT {q(tid)}, {q(src)}, {q(finding)}, {q(url)}, {q(notes)}, {q(AS_OF)} "
                       f"WHERE NOT EXISTS (SELECT 1 FROM tool_evidence WHERE tool_id = {q(tid)} AND source = {q(src)});")
            stats["evidence"] += 1

        for c in studies:
            sid = c["study_id"]
            row = study_row(Study(sid, fields[sid], checks[sid]), c, tables[sid], parts[sid])
            sql.append(upsert("ncii_intervention", ["tool_id", "study"], {"tool_id": tid, "study": c["study"], **row}))
            stats["studies"] += 1

    sql.append("\nCOMMIT;\n")
    Path(out).write_text("\n".join(sql), encoding="utf-8")
    print(f"wrote {out}: {len(by_tool)} tools, {dict(stats)}")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    main(sys.argv[1])
