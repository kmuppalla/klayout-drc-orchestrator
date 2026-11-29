# sky130 example

`spec.yaml` holds 2 rules from the SkyWater 130 nm PDK: poly width (poly.1a) and poly spacing (poly.2, with an areaid_ce exemption). The values match the official KLayout deck.

An earlier version also had met1 spacing (m1.2, with a huge-metal exemption). Its text left the huge-to-small met1 gap open: the test builder expected a marker, and the rule writer replied `TEST_SUSPECT`, which pauses the run. The official deck agrees with the rule writer (huge-metal gaps belong to m1.3ab). m1.2 was dropped from the trial rather than patched.

## Get the PDK

Install the sky130A PDK with [ciel](https://github.com/fossi-foundation/ciel) (successor of the archived volare) or open_pdks. The paths below assume `~/pdk/sky130A`. You need:

- layout: `libs.ref/sky130_fd_sc_hd/gds/sky130_fd_sc_hd.gds` (standard cells, 437 top cells)
- block: `libs.ref/sky130_sram_macros/gds/sky130_sram_1kbyte_1rw1r_32x256_8.gds` (SRAM macro)
- official deck: `libs.tech/klayout/drc/sky130A_mr.drc`

## Run

```bash
P=~/pdk/sky130A
python3 orchestrator.py --spec examples/sky130/spec.yaml \
    --layout $P/libs.ref/sky130_fd_sc_hd/gds/sky130_fd_sc_hd.gds \
    --top sky130_fd_sc_hd__inv_1 \
    --answer-key $P/libs.tech/klayout/drc/sky130A_mr.drc
```

Result on `inv_1`: tests passed on the first try, and both our rules and the official deck report 0 markers. That's expected for a foundry cell: it proves the flow works, not that the rules match.

Block run on the SRAM macro (480 x 398 um, 8840 areaid_ce shapes):

```bash
python3 orchestrator.py --spec examples/sky130/spec.yaml \
    --layout $P/libs.ref/sky130_sram_macros/gds/sky130_sram_1kbyte_1rw1r_32x256_8.gds \
    --top sky130_sram_1kbyte_1rw1r_32x256_8 \
    --answer-key $P/libs.tech/klayout/drc/sky130A_mr.drc
```

Result: 27 tests passed on the first try; 55k tokens, $0.16, 112 s (KLayout 45 s). Both decks report 0 markers for poly.1a and poly.2, so the macro is clean on these rules. The rule writer's poly.2 is `(poly - areaid_ce).space(0.21.um)`, the same operation as the official `poly.not(areaid_ce).space(0.21, euclidian)`.

Lesson: the first poly.2 text ("Not checked inside areaid_ce") was read differently on every run (drop markers fully inside; clip markers at the boundary), and neither matched the deck. Tests built from that text can't tell the readings apart. Stating the operation ("first remove all poly inside areaid_ce, then check spacing") fixed it.

The agents never see the official deck. It is used only to compare markers at the end.
