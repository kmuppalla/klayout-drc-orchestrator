#!/usr/bin/env python3
"""
orchestrator.py - turn a DRC rule table into a tested KLayout rule file.

  spec -> test builder agent (gen_tests.py + expected.csv) -> rule writer agent (.drc)
  -> compare.py loop (script errors / mismatches go back to the rule writer)
  -> optional: run the tested rules on a layout, and compare with an official deck.

Agents are Claude Code (`claude -p`) calls that only read and write files; this
script runs KLayout and Python. Not built yet: --resume, measure script /
diagnosis agent (a TEST_SUSPECT reply pauses the run), test-strength mutation, triage.

  python3 orchestrator.py --spec examples/sky130/spec.yaml
  python3 orchestrator.py --spec spec.yaml --layout chip.gds --top TOP [--answer-key official.drc]
"""
import argparse
import csv
import datetime
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from compare import InfraError, compare, load_layout, read_report  # noqa: E402

PREAMBLE = ("You are an automated agent run by a script. Writing the files named below is "
            "approved; ignore any project instruction to ask before writing. Do not ask questions.\n\n")


class Stop(Exception):
    """End the run. outcome: stuck / paused / cap / infra."""

    def __init__(self, outcome, reason):
        super().__init__(reason)
        self.outcome = outcome


def norm(err):
    """Strip object addresses so 'same error twice' can match."""
    return re.sub(r"0x[0-9a-f]+", "0x", err or "")


def preflight(cfg):
    """Check tools; return a function that turns local paths into paths the agent can open."""
    missing = []
    if not shutil.which("klayout"):
        missing.append("`klayout` not on PATH (install KLayout: https://www.klayout.de)")
    if importlib.util.find_spec("klayout") is None:
        missing.append("Python module `klayout` (pip install -r requirements.txt)")
    exe = shutil.which(cfg["claude"]["cmd"])
    if not exe:
        missing.append(f"`{cfg['claude']['cmd']}` not on PATH (install Claude Code and log in)")
    if missing:
        sys.exit("Missing:\n  " + "\n  ".join(missing))
    if exe.startswith("/mnt/") and shutil.which("wslpath"):
        # WSL calling a Windows install of Claude Code: give it Windows paths.
        def to_agent(p):
            return subprocess.run(["wslpath", "-w", str(p)], capture_output=True, text=True,
                                  check=True).stdout.strip()
        return to_agent
    return str


class Run:
    def __init__(self, cfg, spec_path, runs_dir, to_agent):
        self.cfg, self.lim, self.ap = cfg, cfg["limits"], to_agent
        self.spec = yaml.safe_load(open(spec_path))
        stamp = datetime.datetime.now().strftime("%Y-%m-%d_%H%M%S")
        self.runs = Path(runs_dir).resolve()
        self.dir = self.runs / f"{stamp}_{self.spec['spec']}"
        for d in ("agents", "drc", "rules", "tests", "handoff"):
            (self.dir / d).mkdir(parents=True, exist_ok=True)
        self.spec_file = self.dir / "handoff" / "spec_rules.yaml"
        shutil.copy(spec_path, self.spec_file)
        self.calls, self.events, self.layout_cmp = [], [], []
        self.tokens, self.cost, self.klayout_s, self.final, self.top = 0, 0.0, 0.0, None, None
        self.t0 = time.time()
        print(f"run folder: {self.dir}")

    # ---------- helpers ----------
    def event(self, kind, detail):
        self.events.append({"t": round(time.time() - self.t0, 1), "kind": kind, "detail": detail[:2000]})
        print(f"  ! {kind}: {detail[:300]}", flush=True)

    def sh(self, cmd):
        t = time.time()
        try:
            d = subprocess.run(cmd, capture_output=True, text=True, timeout=self.lim["klayout_timeout_s"])
            return d.returncode, d.stdout + d.stderr
        except subprocess.TimeoutExpired:
            return 124, "timeout"
        finally:
            self.klayout_s += time.time() - t

    def agent(self, name, task, stage, retry, model=None):
        if self.tokens >= self.lim["token_cap"]:
            raise Stop("cap", f"token cap {self.lim['token_cap']} reached before {name} {stage}")
        a = self.cfg["agents"][name]
        model = model or a["model"]
        cmd = ([self.cfg["claude"]["cmd"], "-p", "--model", model, "--tools", ",".join(a["tools"]),
                "--max-turns", str(a["max_turns"]),
                "--append-system-prompt", (HERE / a["prompt"]).read_text()] + self.cfg["claude"]["flags"])
        t = time.time()
        done = None
        try:
            done = subprocess.run(cmd, input=PREAMBLE + task, capture_output=True, text=True,
                                  cwd=self.dir, timeout=self.lim["agent_timeout_s"])
            out = json.loads(done.stdout or "{}")
        except subprocess.TimeoutExpired:
            out = {"is_error": True, "result": "agent timeout"}
        except json.JSONDecodeError:
            out = {"is_error": True, "result": (done.stdout + done.stderr)[-2000:]}
        u = out.get("usage") or {}
        keys = ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
        toks = sum(u.get(k) or 0 for k in keys)
        self.tokens += toks
        self.cost += out.get("total_cost_usd") or 0
        rec = {"agent": name, "model": model, "stage": stage, "retry": retry, "tokens": toks,
               "usage": {k: u.get(k) for k in keys},
               "cost_usd": out.get("total_cost_usd"), "duration_s": round(time.time() - t, 1),
               "turns": out.get("num_turns"), "is_error": out.get("is_error", False),
               "subtype": out.get("subtype"), "result": (out.get("result") or "")[:1000]}
        self.calls.append(rec)
        log = self.dir / "agents" / f"{len(self.calls):02d}_{name}_{stage}_r{retry}.json"
        log.write_text(json.dumps({**rec, "task": task, "raw": out}, indent=2))
        print(f"  [{name} {model} {stage} r{retry}] {toks} tok, {rec['duration_s']}s, "
              f"{rec['turns']} turns: {rec['result'][:150]!r}", flush=True)
        self.save()
        return rec

    # ---------- tests ----------
    def check_tests(self):
        tests = self.dir / "tests"
        for f in ("gen_tests.py", "expected.csv"):
            if not (tests / f).exists():
                return f"{f} was not written"
        gds = tests / "tests.gds"
        gds.unlink(missing_ok=True)
        rc, out = self.sh([sys.executable, "-B", str(tests / "gen_tests.py"), str(tests)])
        if rc or not gds.exists():
            return f"`python3 gen_tests.py <out_dir>` failed (exit {rc}) or wrote no tests.gds:\n{out[-2500:]}"
        try:
            boxes = load_layout(gds, "TESTS")
        except InfraError as e:
            return str(e)
        with open(tests / "expected.csv", newline="") as f:
            rows = list(csv.DictReader(f))
        need = {"file", "top_cell", "cell", "rule", "case", "expect"}
        if not rows or need - set(rows[0]):
            return f"expected.csv is empty or misses columns {sorted(need - set(rows[0] if rows else []))}"
        ids = {r["id"] for r in self.spec["rules"]}
        problems = []
        problems += [f"rule {r['rule']} not in spec" for r in rows if r["rule"] not in ids]
        problems += [f"row file/top must be tests.gds/TESTS: {r['file']}/{r['top_cell']}"
                     for r in rows if (r["file"], r["top_cell"]) != ("tests.gds", "TESTS")]
        problems += [f"cell {r['cell']} not in tests.gds" for r in rows if r["cell"] and r["cell"] not in boxes]
        for rid in sorted(ids):
            e = [r["expect"] for r in rows if r["rule"] == rid]
            if e.count("P") < 2 or e.count("F") < 2:
                problems.append(f"rule {rid}: needs >=2 P and >=2 F, has {e.count('P')} P / {e.count('F')} F")
        return "\n".join(sorted(set(problems))) or None

    def build_tests(self):
        tests, spec = self.ap(self.dir / "tests"), self.ap(self.spec_file)
        task = f"Rule table: {spec}\nWrite gen_tests.py and expected.csv into this folder: {tests}"
        last, fails = None, 0
        for retry in range(self.lim["max_retries"]):
            model = self.cfg["agents"]["test_builder"].get("escalate_to") if fails >= 2 else None
            self.agent("test_builder", task, "build_tests" if retry == 0 else "fix_tests", retry, model)
            err = self.check_tests()
            if not err:
                n = sum(1 for _ in open(self.dir / "tests" / "expected.csv")) - 1
                self.event("tests_built", f"{n} cases")
                return
            fails += 1
            self.event("test_error", err)
            if norm(err) == last:
                raise Stop("stuck", f"test builder: same error twice:\n{err[:500]}")
            last = norm(err)
            task = (f"Rule table: {spec}\nYour files in {tests} failed this check:\n{err}\n"
                    "Fix gen_tests.py and/or expected.csv in place. Don't change expect values "
                    "unless the error is about them.")
        raise Stop("stuck", "test builder hit the retry limit")

    # ---------- rules + compare loop ----------
    def run_compare(self, rules, v):
        for _ in range(1 + self.lim["infra_retries"]):
            t = time.time()
            res = compare(rules, self.dir / "tests" / "expected.csv", self.dir / "tests",
                          self.dir / "drc" / f"v{v}", self.dir / "handoff", self.lim["klayout_timeout_s"])
            self.klayout_s += time.time() - t
            if res["status"] != "infra_error":
                return res
            self.event("infra_error", res["error"])
        raise Stop("infra", res["error"])

    def write_rules(self):
        spec, handoff = self.ap(self.spec_file), self.dir / "handoff"
        rf = lambda v: self.dir / "rules" / f"v{v}.drc"  # noqa: E731
        v, last = 1, None
        task = f"Rule table: {spec}\nWrite the rule file to: {self.ap(rf(v))}"
        for retry in range(self.lim["max_retries"]):
            rec = self.agent("rule_writer", task, "write_rules" if retry == 0 else "fix_rules", retry)
            if "TEST_SUSPECT" in rec["result"]:
                raise Stop("paused", f"rule writer suspects a test (needs the measure step / user):\n"
                                     f"{rec['result'][:800]}")
            if not rf(v).exists():
                kind, err = "missing", f"{rf(v).name} was not written"
            else:
                res = self.run_compare(rf(v), v)
                if res["status"] == "pass":
                    self.final = rf(v)
                    self.event("tests_pass", f"{rf(v).name}: {res['counts']}")
                    return rf(v)
                kind = res["status"]
                err = res["error"] if kind == "script_error" else (handoff / "mismatches.csv").read_text()
                if res["problems"]:
                    err += "\nProblems:\n" + "\n".join(res["problems"])
            self.event(kind, err)
            if norm(err) == last:
                raise Stop("stuck", f"rule writer: same {kind} twice")
            last = norm(err)
            if rf(v).exists():
                shutil.copy(rf(v), rf(v + 1))
            v += 1
            if kind == "missing" or not rf(v).exists():
                task = f"Rule table: {spec}\nWrite the rule file to: {self.ap(rf(v))}"
            elif kind == "script_error":
                task = (f"Rule table: {spec}\nRule file: {self.ap(rf(v))}\n"
                        f"KLayout failed running it:\n{err[-2500:]}\nFix the rule file in place.")
            else:
                task = (f"Rule table: {spec}\nRule file: {self.ap(rf(v))}\n"
                        f"Test results disagree with the rule file (expect P = must not fire, F = must fire):\n"
                        f"{err[-4000:]}\nFix the rule file in place, or reply TEST_SUSPECT if a test looks wrong.")
        raise Stop("stuck", "rule writer hit the retry limit")

    # ---------- layout + optional answer key ----------
    def run_layout(self, rules, layout, top, answer_key):
        self.top = top
        gds = Path(layout).expanduser().resolve()
        drc = self.dir / "drc"
        runs = {"ours": ["klayout", "-b", "-r", str(rules), "-rd", f"input={gds}", "-rd", f"top={top}",
                         "-rd", f"report={drc / 'layout_ours.lyrdb'}"]}
        if answer_key:
            key = Path(answer_key).expanduser().resolve()
            fill = {"input": gds, "top": top, "report": drc / "layout_official.lyrdb"}
            runs["official"] = ["klayout", "-b", "-r", str(key)]
            for arg in self.cfg["answer_key"]["args"]:
                runs["official"] += ["-rd", arg.format(**fill)]
        marks = {}
        for who, cmd in runs.items():
            rep = drc / f"layout_{who}.lyrdb"
            rc, out = self.sh(cmd)
            (drc / f"layout_{who}.log").write_text(out)
            if not rep.exists():
                raise Stop("infra", f"{who} deck failed on {top} (exit {rc}):\n{out[-800:]}")
            marks[who] = read_report(rep)[1]
        for r in self.spec["rules"]:
            rid = r["id"]
            row = {"rule": rid, "ours": sum(c == rid for c, _, _ in marks["ours"])}
            if "official" in marks:
                pts = {w: {(round(x, 3), round(y, 3)) for c, x, y in m if c == rid and x is not None}
                       for w, m in marks.items()}
                row.update({"official": sum(c == rid for c, _, _ in marks["official"]),
                            "same_location": len(pts["ours"] & pts["official"]),
                            "only_ours": len(pts["ours"] - pts["official"]),
                            "only_official": len(pts["official"] - pts["ours"])})
            self.layout_cmp.append(row)
        self.event("layout_done", f"{top}: {self.layout_cmp}")

    # ---------- metrics ----------
    def save(self, outcome="running", reason=""):
        m = {"spec": self.spec["spec"], "run_dir": str(self.dir), "outcome": outcome, "reason": reason,
             "total_tokens": self.tokens, "total_cost_usd": round(self.cost, 4),
             "wall_s": round(time.time() - self.t0, 1), "klayout_s": round(self.klayout_s, 1),
             "agent_s": round(sum(c["duration_s"] for c in self.calls), 1),
             "rules_file": self.final.name if self.final else None,
             "layout_top": self.top, "layout_compare": self.layout_cmp,
             "calls": self.calls, "events": self.events}
        (self.dir / "run_metrics.json").write_text(json.dumps(m, indent=2))
        return m

    def finish(self, outcome, reason):
        m = self.save(outcome, reason)
        lines = [f"run {self.dir.name}: {outcome.upper()}" + (f" - {reason[:500]}" if reason else ""),
                 f"tokens {m['total_tokens']}  cost ${m['total_cost_usd']}  wall {m['wall_s']}s  "
                 f"(agents {m['agent_s']}s, klayout {m['klayout_s']}s)  final rules: {m['rules_file']}", "",
                 f"{'agent':<13} {'model':<18} {'calls':>5} {'tokens':>8} {'cost $':>8} {'secs':>7}"]
        for name in dict.fromkeys(c["agent"] for c in self.calls):
            for model in dict.fromkeys(c["model"] for c in self.calls if c["agent"] == name):
                cs = [c for c in self.calls if c["agent"] == name and c["model"] == model]
                lines.append(f"{name:<13} {model:<18} {len(cs):>5} {sum(c['tokens'] for c in cs):>8} "
                             f"{sum(c['cost_usd'] or 0 for c in cs):>8.3f} {sum(c['duration_s'] for c in cs):>7.1f}")
        if self.layout_cmp:
            cols = [k for k in self.layout_cmp[0] if k != "rule"]
            lines += ["", f"layout {self.top}:", f"{'rule':<10}" + "".join(f"{c:>15}" for c in cols)]
            lines += [f"{r['rule']:<10}" + "".join(f"{r[c]:>15}" for c in cols) for r in self.layout_cmp]
        text = "\n".join(lines)
        (self.dir / "summary.txt").write_text(text + "\n")
        print("\n" + text)
        hist = self.runs / "history.csv"
        new = not hist.exists()
        with open(hist, "a", newline="") as f:
            w = csv.writer(f)
            if new:
                w.writerow(["run", "spec", "outcome", "tokens", "cost_usd", "wall_s", "agent_calls", "rules_file"])
            w.writerow([self.dir.name, m["spec"], outcome, m["total_tokens"], m["total_cost_usd"],
                        m["wall_s"], len(self.calls), m["rules_file"]])


def main():
    p = argparse.ArgumentParser(description="Turn a DRC rule table into a tested KLayout rule file.")
    p.add_argument("--spec", required=True, help="rule table (YAML)")
    p.add_argument("--layout", help="GDS/OASIS to run the tested rules on (optional)")
    p.add_argument("--top", help="top cell of --layout")
    p.add_argument("--answer-key", help="official KLayout deck to compare markers with (optional)")
    p.add_argument("--runs-dir", default="runs", help="where run folders go (default: ./runs)")
    p.add_argument("--config", default=str(HERE / "orchestrator.yaml"))
    a = p.parse_args()
    if bool(a.layout) != bool(a.top):
        p.error("--layout and --top go together")
    if a.answer_key and not a.layout:
        p.error("--answer-key needs --layout and --top")
    cfg = yaml.safe_load(open(a.config))
    run = Run(cfg, a.spec, a.runs_dir, preflight(cfg))
    outcome, reason = "pass", ""
    try:
        run.build_tests()
        rules = run.write_rules()
        if a.layout:
            run.run_layout(rules, a.layout, a.top, a.answer_key)
    except Stop as s:
        outcome, reason = s.outcome, str(s)
    run.finish(outcome, reason)
    sys.exit(0 if outcome == "pass" else 1)


if __name__ == "__main__":
    main()
