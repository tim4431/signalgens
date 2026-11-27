# The other makes, and adding one

## Standard-SCPI generators

[signalgens/drivers/scpi_generic.py](../signalgens/drivers/scpi_generic.py):
one class, `ScpiGenerator`, reads and writes a channel from a table of command
templates (`CMD`), and each make is a subclass that changes the entries it says
differently. **None has been run on an instrument yet.** They were written from
the manuals and tested against an emulator (Keysight) or against the command
strings and reply formats in the manuals (Rigol, Tektronix). A command whose
existence the manuals did not make certain is left out (`None` in `CMD`) rather
than guessed, since an instrument answers a query it does not know with silence,
a timeout that drops the connection.

| Driver | Common words | Not yet |
|---|---|---|
| `Keysight33500` (`keysight_33500`): 33500B, 33600A | all shapes incl. PRBS and ARB; load (`INF` = high-Z); polarity; reference clock; arb upload (`DATA:ARB:DAC` into volatile memory, `FORM:BORD SWAP`, int16 ±32767) with `FUNC:ARB:SRAT`; errors from `SYST:ERR?` raised after the read-back | modulation, sweep, burst (read as `continuous`); `VOLT:LIM` |
| `Keysight33200`: 33210A, 33220A, 33250A | no channel suffix; `USER` arb (selecting); one transition time for both edges | uploading |
| `RigolDG` (`rigol_dg`): DG800/900/1000Z/2000/4000 | `:SOURn:` / `:OUTPn:` tree with the leading colon; `:OUTPn:IMP` (reads `9.900000E+37`, DG4000 `INFINITY`); `NORMAL`/`INVERTED` replies; `*OPC?` after each change (a command sent before a reply was read loses it, -410) | arb upload; reference clock; DG800 Pro / DG900 Pro speak a Keysight-like set: try `keysight_33500` |
| `TektronixAFG` (`tektronix_afg`): AFG1000/3000/31000 | phases sent with `DEG` and read in radians; `PRN` noise, `EMEM` arb; pulse settings under `PULS:`; AFG1000 without HIGH/LOW, polarity, `*OPC?` | square duty (none: use a pulse); arb upload; reference clock. Out-of-range values are set to the DEFAULT, not clamped: check `configure`'s read-back. |

Before relying on one: `.venv/bin/python scripts/check_generator.py <resource>
--model keysight_33500` (read only), then `--exercise N` on a channel that is
free.

## Adding a make

1. Subclass `signalgens.generator.Generator` (or `ScpiGenerator` for a
   standard tree: often a `CMD` table and a few word maps are enough).
2. Implement the primitives in the common words (see the top of
   [generator.py](../signalgens/generator.py)): `_read_channel(c)`,
   `_apply(c, changes, current)` (send the changes in the order given),
   `_write_output(c, on)`, and optionally `_read_system()`, `_errors()`,
   `_upload_arb(c, norm, name)`, `_set_arb_rate(c, rate)`. Set `n_channels`,
   `shapes` and `shape_keys` from `*IDN?` in `on_connect`.
3. Vendor commands: methods decorated with `@expose` (they lock, connect and
   reconnect like the rest). A vendor command that changes levels checks them
   with `self._check(c, target, what)` first.
4. Register it in [drivers/\_\_init\_\_.py](../signalgens/drivers/__init__.py)
   (or use `model = "package.module:Class"`), and add a table to
   `insthub-extension.toml`.
5. Test it against a fake that answers in the vendor's documented format
   (`tests/test_scpi_generic.py` shows the pattern), then on the instrument
   with `scripts/check_generator.py`.

`Generator` gives it `settings`, `configure`, `output`, `outputs_off`,
`restore`, `load_arb` and the limits with no further code, and
`signalgens.bus.SignalGenerator` puts it on insthub.
