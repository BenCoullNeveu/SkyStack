# TODO

## StDr 36 for Christopher Diffley: banding from empty flats (found 2026-12-11)
- The 6 Dec master flats `masterFlat_G_1s_0gain_131degrees__06122026.xisf` and
  `masterFlat_O_1s_100gain_131degrees__06122026.xisf` are empty (~84 ADU, the bias level); so are their
  60 raw flats in `Calibration/FLAT/2026-12-06_ID$$TSSESSIONID$$/{G,O}/USED`.
- Calibration picked them for the 26 lights from 6 Dec (8 G, 18 O) because they're a day closer than the
  good `__07122026` G/O flats at 131 deg.
- To do: remove the two empty masters, move their raw flats to `EMPTY/`, recalibrate the 6 Dec lights
  (they then get the 07122026 flats), re-register and restack.
- Optional: scan the existing master flat library for other empty flats (reads every master; slow).

## Output pedestal in light calibration
- Light calibration adds no output pedestal, so sky pixels that go negative after dark subtraction are
  clipped to 0 (0.5-4.3% of each calibrated 9 Dec O frame of StDr 36): the faint background ends up slightly too bright.
- To do: add an output pedestal setting (WBPP uses ~100 ADU). It changes every calibrated frame from then
  on (recalibrate to apply), and makes `stacking.range_low` much safer.
