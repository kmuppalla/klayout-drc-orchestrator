#!/usr/bin/env python3
"""
compare.py - run a KLayout rule file on every test GDS listed in an expected CSV
and compare actual vs expected results. Token-free.

Expected CSV columns:
  file, top_cell, cell, rule, case, expect (P/F), switches, description
  optional intent columns (copied to mismatches.csv for the measure step):
  measure, layers, intended, spec_value

Per row:
  cell set   -> case-cell test. Each marker goes to the nearest child cell of
                top_cell; only the row's rule is judged in that cell.
  cell empty -> whole-file test. The rule is judged anywhere in the file.
                rule "ALL" = nothing may fire. Rules that fire but are not
                listed for the file are reported as extra mismatches.
  Don't mix both kinds in one (file, top_cell, switches) group.
Switches: "name=value;name=value" -> -rd name=value.
The rule file must accept -rd input=, top=, report=.

Writes to --out: <gds>__<tag>.lyrdb/.log, summary.csv, result.json
Writes to --handoff (default --out): mismatches.csv, rule_errors.txt (script errors only)
Exit: 0 all OK, 1 mismatches/not covered/bad test/orphans,
      2 rule-file script error, 3 infrastructure error.

Standalone use:
  python3 compare.py --rules rules.drc --expected expected.csv --gds-dir tests --out out
"""
import argparse
import csv
import hashlib
import json
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import klayout.db as db

COORD = re.compile(r"(-?\d+(?:\.\d+)?(?:e-?\d+)?),(-?\d+(?:\.\d+)?(?:e-?\d+)?)")
MAX_ORPHAN_DIST = 2.0  # um; marker further than this from every case cell = orphan
EXIT = {"pass": 0, "mismatch": 1, "script_error": 2, "infra_error": 3}


class ScriptError(Exception):
    """Rule file failed to run: goes to the rule writer."""


class InfraError(Exception):
    """Tool or input problem: retried once by the orchestrator, not a rule bug."""


def run_drc(rules, gds, top, switches, out, timeout):
    tag = hashlib.md5(switches.encode()).hexdigest()[:6] if switches else "base"
    report = out / f"{gds.stem}__{tag}.lyrdb"
    report.unlink(missing_ok=True)
    cmd = ["klayout", "-b", "-r", str(rules),
           "-rd", f"input={gds}", "-rd", f"top={top}", "-rd", f"report={report}"]
    for s in filter(None, (s.strip() for s in switches.split(";"))):
        cmd += ["-rd", s]
    try:
        done = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        raise InfraError("klayout not found on PATH")
    except subprocess.TimeoutExpired:
        raise InfraError(f"timeout after {timeout}s on {gds.name} [{switches}]")
    text = done.stdout + done.stderr
    report.with_suffix(".log").write_text(text)
    if "Unable to open file" in text and str(report) in text:
        raise InfraError(f"cannot write report {report}")
    if done.returncode or not report.exists():
        raise ScriptError(f"{gds.name} [{switches}] exit {done.returncode}:\n{text[-3000:]}")
    return report


def read_report(path):
    """Return (rules the report knows, [(rule, center x, center y)]) in top-cell coordinates.

    Deep-mode reports store markers in the cell where they occur, in that cell's
    coordinates. Each marker is moved up through the cell's first reference to the top.
    """
    root = ET.parse(path).getroot()
    known = {c.findtext("name").strip("'") for c in root.find("categories").findall("category")}
    parent = {}
    for c in root.find("cells").findall("cell"):
        ref = c.find("references/ref")
        if ref is not None:
            parent[c.findtext("name")] = (ref.findtext("parent"), db.DCplxTrans.from_s(ref.findtext("trans")))

    def to_top(cell):
        t, seen = db.DCplxTrans(), set()
        while cell in parent and cell not in seen:
            seen.add(cell)
            cell, tr = parent[cell]
            t = tr * t
        return t

    markers = []
    for item in root.find("items").findall("item"):
        rule = item.findtext("category").strip("'")
        t = to_top(item.findtext("cell") or "")
        pts = [(p.x, p.y) for p in (t * db.DPoint(float(x), float(y))
               for v in item.find("values").findall("value")
               for x, y in COORD.findall(v.text or ""))]
        if pts:
            xs, ys = zip(*pts)
            markers.append((rule, (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2))
        else:
            markers.append((rule, None, None))
    return known, markers


def load_layout(gds, top):
    """Check the GDS and top cell exist; return {child cell name: bbox in top coords}."""
    if not gds.exists():
        raise InfraError(f"missing GDS {gds}")
    ly = db.Layout()
    ly.read(str(gds))
    t = ly.cell(top)
    if t is None:
        raise InfraError(f"top cell {top} not in {gds.name}")
    return {inst.cell.name: inst.dbbox() for inst in t.each_inst()}


def dist(box, x, y):
    dx = max(box.left - x, 0, x - box.right)
    dy = max(box.bottom - y, 0, y - box.top)
    return (dx * dx + dy * dy) ** 0.5


def assign_markers(markers, boxes):
    """Return ({case cell: rules fired there}, [orphan markers])."""
    fired, orphans = {}, []
    for rule, x, y in markers:
        name = None
        if x is not None and boxes:
            name = min(boxes, key=lambda n: dist(boxes[n], x, y))
            if dist(boxes[name], x, y) > MAX_ORPHAN_DIST:
                name = None
        if name is None:
            orphans.append((rule, x, y))
        else:
            fired.setdefault(name, set()).add(rule)
    return fired, orphans


def judge(group, known, markers, boxes):
    """Judge one DRC run; return (result rows, problems)."""
    results, problems = [], []
    fired_all = {m[0] for m in markers}
    case_rows = [r for r in group if r.get("cell")]
    file_rows = [r for r in group if not r.get("cell")]

    def rec(r, status, got):
        results.append({**r, "status": status, "got": got})

    def by_hit(r, hit):
        if r["rule"] not in known:
            rec(r, "NOT_COVERED", "rule not in rule file")
        else:
            rec(r, "OK" if hit == (r["expect"] == "F") else "MISMATCH", "fires" if hit else "quiet")

    if case_rows:
        fired, orphans = assign_markers(markers, boxes)
        problems += [f"orphan marker {o}" for o in orphans]
        for r in case_rows:
            if r["cell"] not in boxes:
                rec(r, "BAD_TEST", "cell not in top")
            else:
                by_hit(r, r["rule"] in fired.get(r["cell"], set()))
    for r in file_rows:
        if r["rule"] == "ALL":
            rec(r, "MISMATCH" if fired_all else "OK", ",".join(sorted(fired_all)) or "quiet")
        else:
            by_hit(r, r["rule"] in fired_all)
    listed = {r["rule"] for r in file_rows if r["rule"] != "ALL"}
    if listed and not case_rows:
        for rule in sorted(fired_all - listed):
            rec({**file_rows[0], "rule": rule, "case": "", "expect": "P",
                 "description": "extra: not predicted for this file"}, "MISMATCH", "fires")
    return results, problems


def write_csv(path, rows):
    fields = list(dict.fromkeys(k for r in rows for k in r))
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields or ["status"])
        w.writeheader()
        w.writerows(rows)


def compare(rules, expected, gds_dir, out, handoff=None, timeout=600):
    """Run all tests; write outputs; return the result.json dict."""
    rules, expected, gds_dir, out = (Path(p).resolve() for p in (rules, expected, gds_dir, out))
    handoff = Path(handoff).resolve() if handoff else out
    out.mkdir(parents=True, exist_ok=True)
    handoff.mkdir(parents=True, exist_ok=True)
    (handoff / "rule_errors.txt").unlink(missing_ok=True)
    with open(expected, newline="") as f:
        rows = list(csv.DictReader(f))

    runs = {}
    for r in rows:
        runs.setdefault((r["file"], r["top_cell"], r.get("switches") or ""), []).append(r)

    results, problems, layouts, status, error = [], [], {}, None, ""
    try:
        for (name, top, sw), group in runs.items():
            gds = gds_dir / name
            if (name, top) not in layouts:
                layouts[(name, top)] = load_layout(gds, top)
            known, markers = read_report(run_drc(rules, gds, top, sw, out, timeout))
            print(f"ran {name} [{sw}]: {len(markers)} markers", file=sys.stderr)
            res, prob = judge(group, known, markers, layouts[(name, top)])
            results += res
            problems += [f"{name} [{sw}]: {p}" for p in prob]
    except ScriptError as e:
        status, error = "script_error", str(e)
        (handoff / "rule_errors.txt").write_text(error)
    except InfraError as e:
        status, error = "infra_error", str(e)

    counts = {s: sum(r["status"] == s for r in results)
              for s in ("OK", "MISMATCH", "NOT_COVERED", "BAD_TEST")}
    if status is None:
        status = "pass" if counts["OK"] == len(results) == len(rows) and not problems else "mismatch"

    write_csv(out / "summary.csv", results)
    write_csv(handoff / "mismatches.csv", [r for r in results if r["status"] != "OK"])
    result = {"status": status, "exit": EXIT[status], "counts": counts, "rows": len(rows),
              "problems": problems, "error": error[-500:]}
    (out / "result.json").write_text(json.dumps(result, indent=2))

    print(f"\n{status.upper()}  " + "  ".join(f"{k} {v}" for k, v in counts.items()))
    for r in results:
        if r["status"] != "OK":
            print(f"  {r['status']:<11} {r['file']:<28} {r['rule']:<9} {r.get('case', ''):<6} "
                  f"expect {r['expect']} got {r['got']:<8} {r.get('description', '')}")
    for p in problems:
        print(f"  PROBLEM: {p}")
    if error:
        print(f"\n{error[-1500:]}")
    return result


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    p.add_argument("--rules", required=True)
    p.add_argument("--expected", required=True)
    p.add_argument("--gds-dir", required=True)
    p.add_argument("--out", required=True)
    p.add_argument("--handoff")
    p.add_argument("--timeout", type=int, default=600)
    a = p.parse_args()
    sys.exit(compare(a.rules, a.expected, a.gds_dir, a.out, a.handoff, a.timeout)["exit"])


if __name__ == "__main__":
    main()
