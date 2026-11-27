# Siglent SDG

One driver, [signalgens/drivers/siglent_sdg.py](../signalgens/drivers/siglent_sdg.py),
for every SDG series. It reads the model from `*IDN?` on connect and picks the
series (`series_of`), which decides what it sends: an SDG answers nothing to a
query it does not know, and that silence is a timeout, which drops the
connection. `series_info()` says what the driver took an instrument for.

Sources: Siglent's *SDG Series Programming Guide* PG02_E05C, the *SDG1000X Plus
Programming Guide* EN01B, the SDG6000X and SDG7000A guides, the datasheets,
and, above all, the lab's SDG2042X.

## Measured on the SDG2042X (firmware 2.01.01.38R4), 2026-11-26

Over the raw socket, `TCPIP0::10.108.57.32::5025::SOCKET` (the unit was at
10.108.57.230 earlier that day). CH2 is cabled to the Rigol DHO814's CH2, which
measured the output; CH1 drove something else and was only read.

| What | Seen |
|---|---|
| Replies | every query echoes its header: `C2:BSWV WVTP,SINE,FRQ,1000HZ,PERI,0.001S,AMP,1V,AMPVRMS,0.3535Vrms,AMPDBM,0dBm,MAX_OUTPUT_AMP,20V,OFST,0V,HLEV,0.5V,LLEV,-0.5V,PHSE,0`. Units glued on, except a pulse's `WIDTH,0.0002` and `DLY,0`. `VOLTPRT?`, `*IDN?`, `*OPC?`, `SYST:ERR?` have no header. `CHDR?` does not exist (no reply). |
| Timing | a query 1-6 ms; a setting about 35 ms (75 ms for several in one BSWV), `BTWV STATE` 70-110 ms, `SRATE MODE,TARB` 430 ms; full `settings()` 19 ms; `configure` about 200 ms. |
| **Dropped settings** | a setting that arrives while the SDG is still carrying out the one before is lost, with no error: `BSWV WVTP,SQUARE` right after `BTWV STATE,OFF`, and `BTWV TRSR,MAN` right after `BTWV STATE,ON`. With `*OPC?` after each, nothing was lost; `*OPC?` answers once the setting before it is done (31 ms after a BSWV). The driver follows every setting with `*OPC?`. |
| Silent clamping | `FRQ,100000000` became 40 MHz, `AMP,30` 20 V, `OFST,20` 9.5 V (HLEV at the 10 V limit). No error. |
| Silently ignored | an unknown parameter (`BSWV BOGUS,1`), the shapes PRBS and IQ (not on this series), and modulation / sweep / burst parameters sent while their `STATE` is OFF (AM `DEPTH` stayed 100). Several parameters in one BTWV were partly ignored (`GATE_NCYC,NCYC,TRSR,MAN` kept `TRSR,INT`). The driver sends `STATE,ON` first, then one parameter per command. |
| Shape changes | any `BSWV WVTP`, even the shape it has, ends a modulation, a sweep or a burst; other BSWV parameters do not. `configure` never resends the shape a channel has. Leaving ARB forgets the arb selection (back to StairUp). |
| Error queue | `SYST:ERR?` works although no SDG guide lists it: `0,"No error"`, `-113,"Undefined header;C2:FOO 1"`. It reports only unknown commands. `WVDT?` leaves a spurious `-108,"Parameter not allowed"`; the driver ignores -108s. |
| Load | `C2:OUTP LOAD,50` / `LOAD,1000` / `LOAD,HZ`; reads `C2:OUTP ON,LOAD,50,POWERON_STATE,0,PLRT,NOR`. Changing it keeps the output and rescales every displayed level by R/(R+50): AMP 1 V, OFST 0.5 V at HiZ read AMP 0.5 V, OFST 0.25 V at 50 Ω. |
| AM | the output peaks at OFST ± (1 + DEPTH/100) · AMP/2: a 1 Vpp carrier measured ±1.0 V at 100 %, ±1.1 V at 120 %, 0.773 V at 50 %. DSBAM peaks at AMP/2. The limits use this. |
| MDWV? | `C2:MDWV STATE,ON,AM,MDSP,SINE,SRC,INT,FRQ,100HZ,DEPTH,50,CARR,WVTP,SINE,...` (the guide puts the type first: the parser takes either). FM `DEVI,100HZ`, PM `DEVI,90`, FSK `KFRQ,HFRQ`, PSK `PLRT,POS`. |
| SWWV? | `STATE,ON,TIME,1S,STOP,1500HZ,START,500HZ,TRSR,INT,TRMD,OFF,SWMD,LINE,DIR,UP,SYM,1.2e-47,...` (SYM is garbage unless DIR is UP_DOWN). |
| BTWV? | `STATE,ON,PRD,0.001S,STPS,0,TRSR,INT,TRMD,OFF,TIME,5,DLAY,6.76e-07S,GATE_NCYC,NCYC,CARR,...`; cycles are `TIME` (there is no `NCYC` parameter); with `TRSR,MAN` there is no PRD and `COUNTER,1` appears. |
| Arbitrary waveforms | `C2:WVDT WVNM,insthub,FREQ,1000,AMPL,1,OFST,0,PHASE,0,WAVEDATA,<int16 little-endian>` + `\n`: 2000 bytes with ten 0x0A bytes inside arrived whole and read back equal (`WVDT? USER,insthub` → `WVDT POS, /Local, WVNM, insthub, LENGTH, 2000B, TYPE, 6, WAVEDATA,...`). -32768..32767 spans -AMP/2..+AMP/2 (measured 0.507/-0.298 V for 0.5/-0.3 V). A user waveform reads `C2:ARWV NAME,insthub.bin`; in DDS mode the SDG resamples it to 16384 points. `STL? USER` → `STL WVNM,insthub`. |
| TrueArb | `C2:SRATE MODE,TARB,VALUE,1000000` → `C2:SRATE MODE,TARB,VALUE,1000000Sa/s`; then FRQ reads sample rate / points. `MODE,DDS` goes back. |
| Screenshot | `SCDP`: a 480×272 BMP, 391734 bytes in 80 ms, then one newline. |
| Other | `ROSC INT,10MOUT,OFF`, `MODE PHASE-LOCKED`, `C2:SYNC OFF,TYPE,CH2`, `COUP TRACE,OFF,FCOUP,OFF,PCOUP,OFF,ACOUP,OFF,TRDUCH,OFF`, `C2:HARM?` does not exist on this firmware. |

Left on the instrument: a user waveform named `insthub` (2 kB) in its user
memory, which was empty before.

## Reported by others, handled without having been seen here

* **The LAN hung after about three uploads of 170-210 kB** in one power cycle
  (SDG2122X on firmware 38R4/39R7, the same as this one): TCP still accepted,
  nothing answered, the output kept playing; only a power cycle helped. Larger
  uploads in the same cycle survived; the count matters. The driver waits 1 s
  per 100 kB after an upload (`upload_settle_s_per_100kB`) before the next
  command. Keep big uploads few.
* **An empty or tiny upload reportedly bricked a unit** at its next boot: the
  driver refuses uploads under 16 bytes.
* **pyvisa-py over VXI-11 splits writes** so that an upload over about 1 kB
  makes the SDG take the next command for wave data (pyvisa-py #311): the
  driver refuses such uploads on a `::INSTR` resource with pyvisa-py.
* **The SDG1000X** ends a `WVDT` command at a 0x0A byte even inside the data:
  on that series the driver moves such codes by the least amount (at most 128
  of 65536 steps) so that no byte is 0x0A. Whether the SDG1000X (14-bit) takes
  the full 16-bit range or ±8192 is not settled: the driver uses the full range,
  as Siglent's PG02_E05C says.
* Selecting a user waveform that does not exist is ignored without an error:
  the driver looks the name up first and raises.

## Series differences (from the guides; not run)

| Series | What differs for the driver |
|---|---|
| SDG800, SDG1000, SDG5000 (legacy) | `*IDN SDG, SDG5162, ...` format; `CHDR`; `CMR?` instead of `SYST:ERR?`; SDG800 has one channel and no `C1:` prefix; SDG1000 calls a noise's deviation `VAR`; user waveforms go to numbered slots (`WVDT M50,...`): uploading is not written for them. USB only. |
| SDG1000X (1032X, 1062X) | the 0x0A bug above; 16 kpts; no `SRATE` per the guide (TrueArb came with firmware 1.01.01.33R1, unconfirmed); asked once whether `SYST:ERR?` answers. |
| SDG1000X Plus (1022X/1032X/1062X Plus) | model with a space (`SDG1062X Plus`); PRBS, sequence, multi-pulse; 16-bit, 8 Mpts; `OUTP?` adds `POWERON_STATE`; TrueArb in the datasheet but `SRATE` not in its guide, so not used; asked once whether `SYST:ERR?` answers. |
| SDG2000X | as measured above. |
| SDG6000X / X-E | PRBS, IQ; `SRATE` with `INTER,LINE/HOLD/SINC`; 20 Mpts. |
| SDG7000A | no `SWWV` (a `:C1:SWEep` tree instead: sweep reading is skipped); `SRATE MODE,AFG/AWG` (not used); DSBSC instead of DSBAM; 14-bit stored as 16. |

## Specifications used (datasheets)

| Model | Sine | Square | Pulse | Ramp | Arb points |
|---|---|---|---|---|---|
| SDG805 / 810 / 830 | 5 / 10 / 30 MHz | 5 / 10 / 10 | 5 | 0.3 | 16 k |
| SDG1010 / 1025 / 1050 | 10 / 25 / 50 MHz | 10 / 25 / 25 | 5 | 0.3 | 16 k |
| SDG5082 / 5122 / 5162 | 80 / 120 / 160 MHz | 30 / 40 / 50 | 20 / 30 / 40 | 2 / 3 / 4 | 16 k / 512 k |
| SDG1032X / 1062X | 30 / 60 MHz | 30 / 60 | 12.5 | 0.5 | 16 k |
| SDG1022X / 1032X / 1062X Plus | 25 / 30 / 60 MHz | 20 | 20 | 2 | 8 M |
| SDG2042X / 2082X / 2122X | 40 / 80 / 120 MHz | 25 | 25 | 1 | 8 M |
| SDG6022X / 6032X / 6052X | 200 / 350 / 500 MHz | 80 / 120 / 120 | 80 / 150 / 150 | 5 | 20 M |
| SDG7032A / 7052A / 7102A | 350 / 500 / 1000 MHz | 100 / 150 / 240 | 100 / 150 / 312.5 | 10 | 512 M (AWG) |

X series: up to 20 Vpp into high-Z (10 Vpp into 50 Ω) up to 10-20 MHz,
|offset| + amplitude/2 ≤ 10 V into high-Z. The top sine frequency becomes the
`max` of `configure`'s `frequency` on the bus.

## Checking another SDG

```bash
.venv/bin/python scripts/check_generator.py TCPIP0::<address>::5025::SOCKET                 # read only
.venv/bin/python scripts/check_generator.py TCPIP0::<address>::5025::SOCKET --exercise 2     # works CH2 only
```

For the SDG1022X Plus, the read-only run shows whether it answers `SYST:ERR?`
(`series_info()["error_queue"]`) and what its replies look like; send the output
along with any failure.
