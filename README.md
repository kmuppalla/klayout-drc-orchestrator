# KLayout DRC Orchestrator

Turns a DRC rule table into a **tested** KLayout rule file, using two Claude Code agents and a script that checks their work.

1. A **test builder** agent reads the rule table and writes test layouts: at least 2 pass and 2 fail cases per rule, plus edge cases (exactly at the minimum, one grid step below, each exemption on both sides).
2. A **rule writer** agent reads the same table and writes a KLayout DRC rule file (`.drc`). It never sees the tests.
3. The script runs the rule file on the tests. KLayout errors and test mismatches go back to the rule writer, which fixes the file. Every loop is limited to 8 tries.
4. Optional: the tested rules run on your layout, and their markers can be compared with an official deck's markers.

The agents only read and write files. The script runs KLayout and decides pass or fail, so an agent can't grade its own work.

## Requirements

- [KLayout](https://www.klayout.de) with `klayout` on PATH (tested with 0.30.9)
- Python 3.8+, plus `pip install -r requirements.txt` (`klayout`, `pyyaml`)
- [Claude Code](https://claude.com/claude-code) installed and logged in (`claude` on PATH)

Linux and macOS use `claude` directly. Under WSL, a Windows install of Claude Code also works: the script detects it and passes Windows paths to the agents.

Check the install (no tokens used):

```bash
python3 tests/smoke_compare.py      # should print SMOKE TEST PASSED
```

## Quickstart

```bash
# rules + tests only
python3 orchestrator.py --spec examples/sky130/spec.yaml

# then run the tested rules on a layout, and compare with an official deck
python3 orchestrator.py --spec examples/sky130/spec.yaml \
    --layout path/to/layout.gds --top TOP_CELL \
    --answer-key path/to/official.drc
```

See [examples/sky130/README.md](examples/sky130/README.md) for a full run on the open-source SkyWater 130 nm PDK.

## Rule table format

```yaml
spec: my_rules            # names the run folder and the report
units: um
layers:                   # name: layer/datatype
  poly: 66/20
  areaid_ce: 81/2
rules:
  - id: poly.2            # becomes the report category name
    layer: poly
    check: space          # width, space, ...
    min: 0.21
    text: >
      Minimum poly to poly spacing is 0.21 um. First remove all poly inside
      areaid_ce; check spacing on the remaining poly only.
```

The `text` field matters most. State the operation, not just the intent: "Not checked inside areaid_ce" was read three different ways across runs. Both agents read it, so every exemption and condition must be stated there. Where the text leaves a case open, the agents mark it: the test builder starts the case description with `UNCLEAR:`, and the rule writer adds `# ASSUMPTION:` comments to the rule file. Make the text precise to remove those marks.

## Output

Each run gets a folder under `runs/` (change it with `--runs-dir`):

```
runs/<date>_<time>_<spec>/
  summary.txt           result, tokens, cost, time per agent, layout comparison
  run_metrics.json      every agent call (tokens, cost, turns, duration) and every event
  rules/v1.drc, v2...   rule file versions; the last passing one is the result
  tests/                gen_tests.py, expected.csv, tests.gds
  drc/                  KLayout reports (.lyrdb) and logs
  agents/               full log of each agent call
  handoff/              spec copy, mismatches.csv, rule_errors.txt
runs/history.csv        one line per run
```

Open the `.lyrdb` reports in KLayout's marker browser to see the violations.

Exit code: 0 = tests passed (and the layout ran if one was given). 1 = the run stopped: `stuck` (retry limit reached, or the same error twice), `paused` (the rule writer thinks a test is wrong), `cap` (token cap reached) or `infra` (tool or input problem).

## Configuration

`orchestrator.yaml` sets the models, retry limits, token cap (500k per run), timeouts, and how the `--answer-key` deck is called. Official decks name their variables differently, so set `answer_key.args` for your deck. The default is for the sky130 KLayout deck.

Defaults: the rule writer uses Opus and the test builder uses Sonnet. The test builder moves to Opus after failing twice.

## Cost

From the sky130 example: 3 rules, 41 test cases, passed on the first try. It used about 81k tokens and cost about $0.27, in under 2 minutes (KLayout took 9 s of that). With 2 rules on the SRAM macro: 27 test cases, 55k tokens, $0.16, 112 s (KLayout 45 s). Tokens grow with the number of rules and fix rounds, not with layout size.

## Limits

- One test cell per case. A marker counts for the nearest case cell, within 2 um.
- Not built yet: `--resume`; a measure step that decides whether a mismatch is a wrong rule or a wrong test (for now a `TEST_SUSPECT` reply pauses the run); test-strength checks (deliberately breaking a rule to see whether a test catches it); triage of violations found on large layouts.
- A `CLAUDE.md` in a folder above the run folder is loaded by the agents. The task message tells them to write without asking for approval, but other instructions in it may still affect them.

## License

MIT. See [LICENSE](LICENSE).
