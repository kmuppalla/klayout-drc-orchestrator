# sky130 example

`spec.yaml` holds 3 rules from the SkyWater 130 nm PDK: poly width (poly.1a), poly spacing (poly.2, with an areaid_ce exemption), and met1 spacing (m1.2, with a huge-metal exemption). The values match the official KLayout deck.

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

Result on `inv_1`: tests passed on the first try, and both our rules and the official deck report 0 markers. That's expected for a foundry cell: it proves the flow works, not that the rules match. A block with an SRAM bitcell array (which uses areaid_ce) tests the exemptions.

The agents never see the official deck. It is used only to compare markers at the end.
