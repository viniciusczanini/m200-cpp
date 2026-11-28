# TM3DQ16T local coverage

The admitted profile is the TM200CE40T with one mandatory TM3DQ16T/G in the
first expansion slot, in normal digital output mode. The native bank is
`%Q0.0`–`%Q0.15`, and the expansion bank is `%Q1.0`–`%Q1.15`. In the C++ API
these map to channels 0–15 and 16–31. The tests use the
[editor-acquired hardware fixture](../../tests/fixtures/official_tm200ce40t_tm3dq16t.smbp)
and keep its [acquisition record](../../tests/fixtures/official_tm200ce40t_tm3dq16t.provenance.json).

| Case | Observable contract |
| --- | --- |
| 39 individual and mixed-bank scans | Independently select each of the 16 expansion channels, each of the 16 native channels, and seven mixed patterns. The native pattern is rotated by one bit to expose a bank or bit-order swap. |
| 64 packed-order scans | Exercise every combination of the pattern selectors and the edits before and after the packed write. Check signed patterns, the last write to each bank endpoint, and native outputs mirroring expansion state at the exact point where it was read. |
| 16 STOP/RUN scans | Exercise implicit and explicit RUN initialization independently. Check that a held native input does not rearm either bank on the first RUN scan, a fresh edge reactivates both banks, and a later scalar clear affects only the named expansion bit and its mirror. |
| 6 scans with mixed RUN initialization | Prove that complementary writes to `%Q1.0` overwrite its previous state on every path. Keep the reset for a separately latched `%Q0.15`. An intervening current-image read can reject removal. |
| 8 local lifecycle state scans | Project mutable Boolean, i16 and fixed-array state onto both output banks. Check retained host state during the timer-only cold/warm events and restoration to the declared source values on ordinary STOP/RUN with `%S13`. |
| Packed RUN reset proof and fallback | Compare a full expansion reset against 16 scalar coils for both values of `%S13`, any initial channel values and indeterminate bits, and the order of public writes. An inconclusive proof retains the scalar resets in the exported project. |
| Packed reset cost guard | Keep the one-rung packed clear when removing one redundant channel would require 15 reset coils. Verify the dirty neighboring bank and STOP/RUN behavior in the reimported project. |
| 2 fault scans | A division-by-zero result written to `%Q1.0:16` marks expansion channels indeterminate. A later defined scalar write recovers its channel. A read of the remaining indeterminate last bit terminates the scan. Verify known native output quality, raw expansion values and the skipped suffix across four VM routes. |
| Coherence of both output banks | Reject an expansion template with the wrong CPU hardware ID, a CPU capability other than 16 transistor outputs, a missing native output or bank, or a noncanonical native index. Check that both CLI entry points diagnose the profile and leave the current build's generation and bytes intact. |
| Complete CPU input bank | Validate all 24 descriptors from `%I0.0` through `%I0.23` when the module is installed. Missing or malformed input descriptors fail `validate`, `compile`, and native import. With the official template, `%I0.0` and `%I0.23` drive `%Q0.15` and `%Q1.15` independently. |
| Profile and range rejection | Without an expansion profile, 16–31 are unavailable. Channel 32, `%Q1.16`, unsupported packed ranges and noncanonical raw IL aliases are refused. The C++ diagnostics locate the invalid call, and rejection preserves an existing native build. |

The positive scan cases compare independent expected masks against the native
C++ harness, the generated IL, exported and reimported `.smbp`, reconstructed
C++, and the compilation with optional frontend optimizations disabled. The
fault case records both raw bits and value quality in each VM route. A native
trap leaves that route's failing scan image unavailable.

The exhaustive packed-bank case steps through all 65,536 word patterns on
each bank, with a cross-bank scalar override on 32,768 scans per route. All
nine local routes match the independently calculated masks. These routes
include generated IL and reimported SMBP with separate memory ranges for
every frontend temporary. In the RUN reset benchmark, the full expansion
clear takes one rung instead of 16 scalar rungs.

EcoStruxure Machine Expert - Basic 1.4 build 484 accepted the exported
walking-one project for this profile. The simulator panel showed each Q1
output individually, retained the expansion selection while native outputs
changed, and showed both banks at zero in STOP. After RUN, the two selected
native outputs returned and the expansion bank stayed at zero. Re-exporting
the same source and fixture under the same filename produced identical bytes.
In the mixed-reset project, the panel showed both banks at zero in STOP.
With `%I0.0` held before RUN, `%Q1.0` followed the input and the separate
`%Q0.15` latch stayed cleared on resumption.

A separate packed-write project tested all 32 combinations of five input
selectors locally and 13 settled states in the Schneider simulator. Its
expansion image includes alternating bit patterns, every channel set, and
scalar overrides of the first and last channel. Native outputs sample those
two bits before and after the overrides, which exposes changes in instruction
order or an accidental write to the neighboring output bank. The simulator
showed both banks at zero in STOP. With `%I0.3` held through RUN, it restored
the commanded `%Q0` mask `0xDA5B` and `%Q1` mask `0xFFFF`.

The [TON deadline witness](../../examples/compiler_reliability/tm3_timer_rearm/README.md)
passed all ten settled panel states in Machine Expert - Basic 1.4 build 484.
A captured READY and fault on the same scan latched the fault witness and
left the two expansion-pulse witnesses clear. A fresh acknowledgement and
a fresh START then latched both expansion-pulse witnesses. The 999 ms and
1000 ms comparisons use the local literal trace. The simulator panel
observes the latched results.

```sh
python3 -m unittest discover -s tests -p test_tm3dq16t.py -v
```

The local VM retains its logical output image during a suspended scan.
Configurable per-channel fallback requires another functional mode on the
module and is outside this profile. Physical fallback and electrical timing
require separate observations on the controller.
[Schneider TM3 Programming Guide, p. 32](https://download.se.com/files?p_Doc_Ref=EIO0000003345&p_File_name=TM3-Programming-Guide-BASIC-EN-EIO0000003345-05.pdf)
· [Schneider TM200CE40T I/O specifications](https://eshop.se.com/sg/controller-modicon-easy-m200-40-io-transistor-source-ethernet-tm200ce40t.html)
