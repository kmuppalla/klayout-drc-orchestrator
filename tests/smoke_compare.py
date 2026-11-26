#!/usr/bin/env python3
"""
smoke_compare.py - token-free install check. Builds a tiny test layout, then runs
compare.py three ways: correct rule (pass), wrong value (mismatch), typo (script error).

  python3 tests/smoke_compare.py
"""
import sys
import tempfile
from pathlib import Path

import klayout.db as db

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from compare import compare  # noqa: E402

EXPECTED = """file,top_cell,cell,rule,case,expect,switches,description
units.gds,SMOKE,P1_c1_P,poly.1a,c1,P,,width 0.20
units.gds,SMOKE,P1_c2_F,poly.1a,c2,F,,width 0.10
full.gds,FULL,,poly.1a,c3,F,,whole-file width 0.10
"""
RULE = 'source($input, $top)\nreport("smoke", $report)\ndeep\npoly = input(66, 20)\npoly.{call}.output("poly.1a", "min width")\n'
CASES = {"good": ("width(0.15.um)", "pass"),
         "wrong_value": ("width(0.05.um)", "mismatch"),
         "typo": ("widthh(0.15.um)", "script_error")}


def make_gds(d):
    ly = db.Layout()
    ly.dbu = 0.001
    top = ly.create_cell("SMOKE")
    for i, (name, w) in enumerate([("P1_c1_P", 0.20), ("P1_c2_F", 0.10)]):
        c = ly.create_cell(name)
        c.shapes(ly.layer(66, 20)).insert(db.DBox(0, 0, w, 1.0))
        top.insert(db.DCellInstArray(c.cell_index(), db.DTrans(i * 5.0, 0)))
    ly.write(str(d / "units.gds"))
    ly2 = db.Layout()
    ly2.dbu = 0.001
    ly2.create_cell("FULL").shapes(ly2.layer(66, 20)).insert(db.DBox(0, 0, 0.10, 1.0))
    ly2.write(str(d / "full.gds"))


def main():
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp)
        make_gds(d)
        (d / "expected.csv").write_text(EXPECTED)
        failed = []
        for name, (call, want) in CASES.items():
            rules = d / f"{name}.drc"
            rules.write_text(RULE.format(call=call))
            got = compare(rules, d / "expected.csv", d, d / f"out_{name}")["status"]
            print(f"--> {name}: expected {want}, got {got}\n")
            if got != want:
                failed.append(name)
        print("SMOKE TEST " + ("FAILED: " + ", ".join(failed) if failed else "PASSED"))
        sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
