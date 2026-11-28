# Compiler optimization

## Translation validation

The compiler proves supported adjacent rewrites before changing the IL. The
model compares output and memory images, ordered public writes and the first
observable read fault. It covers direct contacts, signed 16-bit and 32-bit comparisons,
adjacent literal word merging and removal of dead private Boolean stores
when their reads have no effect. The direct numeric copy proof preserves
overlapping MW/MD/MF cells, raw bits, per-bit indeterminate masks and their
origins. For a double-word comparison, the proof checks both word cells in
the executor's lower-then-upper order. It also checks that a short-circuit
preserves an unread indeterminate value. The model checks signed 16-bit
and 32-bit addition by a literal, subtraction with a literal on either
side of a direct word operand, addition and subtraction between two direct
operands of the same width, and division and remainder with direct or literal
operands. The proof preserves
sticky `%S18` and the order of explicit resets relative to overflow and
reads. It preserves previously indeterminate operands, raw destination
bits on division by zero and the first subsequent read of that result. Expensive
symbolic divisors can exceed the proof budget and keep their original form.
The model also preserves the order of timer-value refreshes. In isolated master scans,
an aligned double word store is compared as two ordered word updates.
A disproved candidate leaves the original rungs in place and records its
concrete witness in the build report. The IL executor can reproduce the
recorded initial state, first read fault, writes and exit image independently.

```sh
./m200c replay-proof output/machine/report.json \
  --family numeric_copy_translation_validation --index 1
```

The command also accepts an individual counterexample object. It reports a
mismatch if the recorded observations differ from execution. It accepts
supported straight-line fragments and timer states with a reachable local
history. Unsupported or abstract states are reported as errors. Unsupported
numeric sources and indirect storage retain their original numeric copy sequence. Other
optimizations still require their existing eligibility checks and separate
evidence.

Proofs can opt into terminal forward jumps within a single-entry fragment.
Each rung receives the paths that can reach it. Branches schedule only the
paths where the guard holds, and a fault stops only its own path. The proof
compares the same image, ordered writes and first read fault through a join.
Missing labels, backward or external jumps and unsupported effects remain
outside this proof. The recorded scope lets `m200c replay-proof` reproduce
the counterexample in the independent VM.
[Alive2 bounded translation validation](https://pldi21.sigplan.org/details/pldi-2021-papers/5/Alive2-Bounded-Translation-Validation-for-LLVM)

The Ladder comparison can also emit the proved phase-dispatch variant:

```sh
python3 examples/compiler_reliability/compare_ladder.py output/phase-dispatch --scan-dispatch
```

The exporter checks adjacent, exclusive comparisons of one direct WORD
followed by a common TON. It appends three rungs, preserves the original
source locations and compares ordered effects across the full span. Existing
labels keep their destinations. The regular compiler emission retains its
size and layout policy. The benchmark measures what the exporter actually
serialized and accepts a benchmark failure report directly in
`m200c replay-proof`. For example, select the
`interlock/native_phase_dispatch_translation_validation` family if the report
contains an interlock witness.

Compact native expression edges relate the implicit `RISING` or `FALLING`
history to its private Boolean cell. The proof compares the next history,
the public coil write, and the first read fault. It covers either incoming
history value, including the false value established by the shared RUN
initialization. The exporter keeps the history-first lowering when the
candidate fails or the proof is inconclusive. The SMBP build report includes
`native_expression_edge_translation_validation` for Master and
`native_subroutine_translation_validation/<SR>/<family>` for subroutines.
Both paths can be selected with `m200c replay-proof --family`.

A series comparison that would otherwise need a jump and a temporary can
use the existing accumulator as a coil target. The exporter proves the
new rung against the original contact, including the short-circuited path,
both operands' read faults, and the final accumulator. It retains the
jump-based lowering on a rejected or inconclusive proof. Proof results and
counterexamples appear under `native_comparison_contact_translation_validation`
in the generated project report.

For a witness from call-aware allocation, use the full metadata path as the
family, for example
`subroutine_storage_translation_validation/0/native_public_or_mask_translation_validation`.
Use `master` for the Master entry in that same group. If the report contains
more than one family with witnesses, the command lists their selectable
paths. `--index` selects a witness within its family.

On a functional-level 21 SMBP, two consecutive rungs with the same three
direct series contacts can share that predicate. The proof compares the
first read fault, both coil writes in order, and the final image. It rejects
fusion when a coil can change the next rung's predicate. The editor's saved
reset-and-set layout takes five IL instructions instead of eight. The
two-normal-coil form uses the saved accumulator and takes seven. A
generated two-normal-coil project matched the local model across all eight
input combinations in Machine Expert - Basic 1.4 build 484, including
both outputs clearing after the common predicate became false. A
single-contact reset-and-set pair stays on separate rungs because the
editor's branch form takes five instructions instead of four. The resource
counts describe decoded local instructions. [Schneider parallel-coil example](https://www.se.com/cz/cs/faqs/FA383792/)

Before reusing temporary storage, the compiler checks the chosen physical
cells against the scan and subroutine liveness constraints. An overlap
with a live value makes the compiler retry with disjoint temporary ranges.
The report records the virtual registers, physical cell and instruction
that contradicted the candidate placement. Values live at the next scan's
entry remain protected if a fault skips a later overwrite, including
memory contacts sampled before the first rung. Dead-store removal and copy
forwarding use the same entry constraint when discarding a previous value.
Liveness accounts for partial writes through word aliases and for packed
bit regions within aligned private arrays. A shift or rotate with a fully
defined operand replaces the entire destination word. Carry and overflow
resets leave that word analysis valid. If the operand can be indeterminate,
the result can still expose the destination's previous backing bits and
the allocator keeps them live. The placement check follows the
translation-validation approach of checking the allocator's result after
selection. [Rideau and Leroy, Validating Register Allocation and Spilling](https://xavierleroy.org/publi/validation-regalloc.pdf)

Several updates of one compiler-owned persistent `i16` can drop their
result temporaries together. The dataflow proof starts at the literal RUN
initialization and checks the counter at each update, including scan exits
after a fault. The local translation proof then compares the two-store form
with the direct update for every signed value with a defined word mask.
It preserves the sticky overflow flag and the ordered counter write. An
indeterminate copy into the counter defeats the premise. Indexed word
writes, opaque communication effects and possible memory-edge faults
before RUN initialization are handled by the shared dataflow eligibility
checks. The build report uses `owned_counter_translation_validation`.

A preceding comparison can also establish that a public operand is defined
on the path to an increment. The proof compares the complete bounded context,
including the comparison and the guard of every write. A short-circuit path
that can reach the increment without reading the operand keeps the temporary
when an indeterminate result could preserve different backing bits. Both
results are recorded under `contextual_numeric_copy_translation_validation`.

In an isolated master scan, the same proof checks packed RUN resets against
individual output reset coils. It compares the effective output bits and the
ordered writes for both values of `%S13`, including initially indeterminate
bits. A rejected or inconclusive packed reset retains the individual coils.

Packing consecutive output writes also checks the physical bit placement.
The selected moves must permute movable bit cells, and the resulting source
addresses must match the packed span in order. An invalid placement records
the conflicting coordinates and keeps the scalar writes.

The compiler can shorten two mutually exclusive phase requests with a shared
enable and a private phase word. It keeps the sampled edge predicates and
proves the replacement throughout the surrounding rungs, including intervening
timer and memory effects. If the second input can already be held when the
first request fires, the original requests stay in place.

Each applied copy fusion is counted by its proof family in the build report.
The interlock's arming comparison and conditional reset can become a single
series rung. The proof keeps the comparison first and includes the preceding
definition of the conflict bit when needed. Without that definition, the
shorter rung could skip a read of an indeterminate bit. The report retains
that rejected candidate for replay.

Boolean latch forwarding checks the accumulator and keeps any shared native
load or instruction sequence in its original order. A private guard consumed
by the next direct word operation can be removed when the proof preserves
its short-circuit reads, the first fault and the guarded write. The merged
rung retains the word action's source location. Register comparisons
check the same sampled I/O value before writing the result. Allocation treats
memory-edge operands as live at the next master scan's entry, including
edges read in an SR. END, ENDC and ENDCN feed the next scan's entry state
on their terminating paths. Writes behind a conditional END cannot erase
the reaching definition on the terminating path.

In an isolated MAST scan, a direct `LDR` or `LDF` on a sampled input can
replace its private snapshot at a single series consumer. The proof compares
the previous and current samples, the following contacts, and the terminal
store. The consumer keeps the source location of the moved input contact.
Alternate control-flow entries and expression edges retain their captures.
[Schneider Electric Generic Functions Library, edge detection](https://www.se.com/be/en/download/document/EIO0000003289/)

Two complementary Boolean branches can share one private result in
straight-line Ladder. The first coil assigns it and the second conditionally
sets it. A conditional set or reset can also absorb an inverted guard after
the original predicate, preserving the evaluation order of potentially
failing contacts. Both rewrites compare the result at normal and faulting
exits. Straight-line captures can be forwarded from stable inputs or from a
compiler-owned bit that stays unchanged from the capture through its last
consumer. Writes before or after that interval do not prevent forwarding.
Packed aliases, indexed storage and alternate entry paths retain the original
form. Defined Boolean contacts can be evaluated before a separate numeric
comparison when the proof preserves that comparison as the first potentially
faulting read.

A direct, statically configured TON can wire its Q pin to the sole
following coil that consumes it. For two consecutive TONs with conditional
coils writing compiler-owned state, the proof checks the same timer
identities, update order, input levels, preset faults and visible state.
A disabled TON clears Q. In particular, opposite contacts from the
stable input image allow the first coil to move when the second timer
cannot fault on its preset. The public writes and timer updates retain
their relative order. An inconclusive or disproved candidate keeps both
temporary Q copies.

A signed word comparison can also drive a native Timer IN pin directly.
The proof keeps that evaluation before the same timer update and rejects
changes to its first fault or enable value.

Complementary Boolean branches can emit one native series XOR when the
contact shape was observed in the editor and the proof preserves operand
evaluation and the first fault. If changing the contact evaluation order
can change the result or diagnostic, the previous emission remains.

A private union of two Boolean conditions can feed a common series mask
and one coil in a native rung. The proof compares the early short-circuit
reads and the final latch. The transformation discards only an intermediate
without other readers. The graph comes from an
[editor-saved fixture](../tests/fixtures/official_tm200ce40t_or_series_mask.smbp).

For a reset/rearm latch, the compiler can replace a private blocked-state
contact with a direct native OR reset and a separate series rearm condition.
The bounded proof includes the earlier conflict definition and the effects
between that definition and both coils. A stale or replaced conflict value
can change rearm behavior, so it cannot justify the rewrite.

A WORD equality can feed three parallel embedded input contacts and one
literal WORD store in a native Ladder rung. The compiler can use this
shape after eliminating a private negated-AND latch. The proof keeps the
comparison first, including when an indeterminate word would fault and
the input contacts would otherwise suppress the store.

On entry to RUN, a bounded proof can remove an output reset that is
overwritten on every path through a straight-line prefix. It compares
the first-scan images with and without the generated reset. The first
fault, source-authored writes and state at the end of that prefix must
agree. The control-flow pass nominates first-write omissions for this
proof, including a single unconditional output store. The report records
those decisions in `initial_output_reset_elision_translation_validation`.
An unsupported prefix or inconclusive comparison retains the reset.
For example, complementary set/reset rungs can eliminate their
generated reset. An intervening read of the old output image can require
the reset to stay. A proved removal is applied only when the emitted reset
prefix stays the same size or gets smaller. A full expansion clear, for
example, stays packed if removing one channel would require 15 scalar coils.

A raw i16 capture in a straight-line Master scan can be removed when every
use is covered by a single bounded proof. The proof includes intervening
word writes, overlapping double-word storage, timer input comparisons and
the first read fault. The raw copy retains its source's indeterminate reason,
so forwarding a dead private capture preserves that diagnostic.

An i16 increment followed by a raw copy can share its guard on one native
Master ladder rung, keeping both original word destinations and their
ordered writes. The arithmetic flags, raw values and indeterminate masks
are part of the proof. The native layout is pinned to an
[editor-saved fixture](../tests/fixtures/official_tm200ce40t_serial_word_increment.smbp).
The same proof can remove a private guard latch for the native series form
with a direct normally open contact followed by a normally closed contact.
The compiler can also eliminate the temporary entirely when nearby
definitions establish that the arithmetic input is defined whenever
the operation runs. The proof includes the intervening rungs and can
include an earlier complete definition when a later conditional one
does not cover all paths. The same elimination applies to a 32-bit addition
and to a 16-bit or 32-bit subtraction with a literal on either side.

For direct WORD and DWORD shifts and rotations, the proof also compares the
ordered update of %S17. It models the last original bit removed at every
admitted distance, including a full-width operation. A disabled guard or
an indeterminate operand preserves the previous %S17. The latter also
preserves the destination backing bits while marking them indeterminate.
Consequently, the compiler removes a scratch-result copy only when the proof
covers its backing value and both the word and flag effects. A dominating
definition can prove the rewrite on every enabled path. A rejected candidate
keeps its original sequence and can be replayed with `m200c replay-proof`.
[Schneider Generic Functions Library Guide](https://www.se.com/th/en/download/document/EIO0000003289/)

The checker also models WORD `AND`, `OR`, `XOR`, and `NOT` with direct
storage and signed literals where admitted. It preserves the first
indeterminate operand in source order, the raw destination backing,
the validity mask, and the arithmetic flags. Even an AND with a zero mask
can propagate an indeterminate WORD. Reordering operands can change the
indeterminate origin. Two matching immediate masks under the same guard
can share one operation when the dead intermediate and the public effects
are proved equivalent. The `word_mask_translation_validation` report entry
records this decision. Moving the final masked operation directly to its
public destination also needs proof that changing the backing word cannot
change an enabled result.
[Schneider Generic Functions Library Guide](https://www.se.com/th/en/download/document/EIO0000003289/)

Three adjacent unconditional writes from distinct timer values to distinct
words can share a rung in an isolated master task. The proof compares every
timer value visit and destination write in the original order. The source
map records the three statement locations and the native rung comment lists
them. The exact series layout comes from an
[editor-saved fixture](../tests/fixtures/official_tm200ce40t_timer_value_series.smbp).
The editor requires functional level 6.0 for an inline operation serialized
as a Comparison block. On an older template the exporter proves and restores
the separate rungs, including for the serial word increment and word selector.

The native exporter lowers an i16 transfer from a one-bit M string to a
guarded bit sample followed by a complete word assignment. The TM200CE40T
simulator preserved the 15 high bits in a direct `%MW := %M:1` test.
The lowering proof checks the full word write, short-circuit behavior and
first read fault for the source operation's zero-extension semantics.
Two complementary assignments of 1 and 0 on the same source line can
share one rung with an inline word operation and a series NOT. The proof
checks the complete word, its quality and the guarded write sequence
against the two original rungs. The exact layout comes from an
[editor-saved fixture](../tests/fixtures/official_tm200ce40t_serial_bool_word.smbp).

For an embedded, byte-aligned input string shorter than 16 bits assigned
to `%MW`, the exporter samples the contacts in address order and performs
one complete destination write. The Machine Expert Basic 1.4 build 484
simulator retained the high destination bits in direct partial transfers.
Widths one and two select literal word stores. Wider partial transfers
reuse a compiler-reserved, byte-aligned 16-bit carrier that is cleared
before each sample. The proof checks zero extension, the conditional
write and the first observable fault within its input-image model.
Full-width input transfers keep the compact native instruction.

Embedded input strings assigned to `%MD` use the same proof. A wide
capture clears both halves of a private 32-bit carrier, samples the inputs
in address order, and writes the complete double word once. Its proof and
replay compare the two adjacent word cells, including their raw bits,
definedness and write order. Local coverage includes the boundary at bit
16 and the full 24-channel CPU input image.

Consecutive false initializers for compiler-owned bits can use one
`%S13` bit-string clear when the allocated range begins on a byte boundary.
The proof covers every bit in the range and their write order.
[Schneider Generic Functions Library Guide, Bit Strings Assignment](https://www.se.com/be/en/download/document/EIO0000003289/)

## Historical benchmarks

The compiler reduces Ladder overhead automatically while preserving source order and observable scan behavior. The comparison below uses the **same C++ file**, SHA256 `37e2386fe336e4ef411ad3eb7ee468c4800083708049b5d22c6b93bf1b17cb7d`, compiled by baseline `1bfd233` and the 703-test checkpoint `13cfb9e`. Its reflection/shift algorithm and real loops are unchanged.

| Resource | Before | After |
|---|---:|---:|
| Rungs | 122 | 55 |
| IL instructions | 261 | 126 |
| Distinct M cells | 22 | 7 |
| Distinct MW cells | 7 | 7 |
| Required MW extent: highest index +1 | 4006 | 181 |

The seven used words include the diagnostic at MW180, which imposes extent 181. This is address coverage, not 181 used words or a reduction of the controller's 8000-word capacity.

Three generic changes produce the reduction:

- Ordinary inputs use the PLC input image. Scalar/packed output writes update its output image in source order; `output_state` and packed reads see the latest writes. Physical output update follows the admitted isolated Master scan. S13 initialization remains for used channels when required, including conditional writes and read-before-write; unused channels are preserved.
- CFG liveness removes dead, pure, complete private-bit stores before copy fusion. Timers, edges, numeric/indexed reads, explicit writes, partial/group writes and labels remain protected. This DSE pass skips subroutine programs until it has contextual liveness summaries.
- Storage uses the lowest available cells with the same reservations, widths, interference and contiguous-group rules. Explicit addresses, whole memory images and communication buffers remain reserved. Compiler-private physical addresses are not an ABI.

**703 tests passed in 222.366 s, zero skips**, with 746 pinned inputs unchanged. An initial run exposed three stale private-address assertions; their reviewed corrections passed targeted checks before the final run. Independent focused reviews and `make examples` passed. The [compact results](validation/OPTIMIZATION-RESULTS.json) pin the evidence.

The exact 55/126 candidate opened with Programming No error and was saved. The simulator reached Online/Run; START showed Q0 on and the user confirmed motion. Fresh reopen and a quantitative complete cycle were not performed for this optimized candidate; physical PLC validation remains separate. The officially saved project passed local reverse/recompile/native checks over 2461 sequence positions and 14 control positions. Its reconstructed 72/165 project has not been opened in the editor.

The [example's](../examples/christmas/revoada20_clock_10.cpp) sampled-S5 clock contract remains unchanged: first quantum depends on phase; missed complete periods are not inferred. Static instruction counts do not establish physical timing or broader task/immediate-I/O behavior.

## Adjacent guard checkpoint

The next compiler change removes repeated captured guards, preserving the comparison once in its original position. It only rewrites adjacent, unlabelled rungs with a private scalar guard and a private result that is dead after its consumer. Flags, shared/partial guards, live values and label entries remain protected. Final operand validation still applies after virtual addresses are allocated.

The same application now uses **51 rungs / 114 IL**, compared with 55/126 at `13cfb9e` and 122/261 at the original baseline. The nine new regression methods and independent review cover false guards, flags, virtual numeric operands, aliasing, values live into the next scan and existing indexed-contact refusals. **712 unit/regression tests passed in 214.046 s**, with 740 inputs unchanged during that run. `make examples` also passed.

Ten [frozen generic benchmarks](../tests/optimization/README.md) now enforce explicit upper bounds on rungs, IL and memory. Their 44 literal trace positions pass through IL, exported/reimported SMBP, recovered C++ and original/recovered native SDK execution. Nested numeric guards improve from 13/31 to 10/23; the other nine cases keep their costs. Run `make optimization-stress` locally. The runner also rejected a deliberately impossible zero-rung wire budget.

The sampled-clock application passes 9845 positions across four START phases plus 14 button-control positions. Its recovered-C++ rebuild is now 60/133 and passes 2461 sequence positions plus 14 controls through local VM/native checks. Overlapping traces are not added into one larger total.

The exact 51-rung CLI artifact opened as Ladder with **No error**, was officially saved with identical 51/114 instructions, then freshly reopened after another project with No error. Its saved bytes reached Online/Run in the official simulator: START lit Q0, observed outputs advanced, STOP turned them off, and held START did not rearm after STOP release. Official cleanup removed the simulator process and TCP502 listener. Reverse conversion of the official save produces exactly the already tested audit-C++ bytes.

A 75-frame read-only capture decoded 67 one-hot frames; eight were refused by the unchanged font decoder's Q4 glyph threshold. These are sampled movement/button observations, not a complete automated visual-cycle or physical timing pass. The existing untrusted-DLL banner remains unchanged. See the [new results](validation/GUARD-FUSION-RESULTS.json) and the optimization-first [completion plan](superpowers/plans/2026-11-06-compiler-finish.md).

## Private emission cleanup

The next frozen checkpoint emits **48 rungs / 108 IL lines** for the same C++: one coalesced private i16 self-copy is removed, followed by two unread label scratch stores. Labels attach to the following real statement while keeping that statement's source origin. Public stores, float copies, live scratch values, terminal/consecutive labels and unknown contexts remain protected. Indexed/shared views and SR contexts keep their earlier emission. Native M-edge contacts retain anchors because their history belongs to physical cells across scans; input-edge contacts remain eligible.

Twelve focused regression methods cover dirty storage, flags, NaN, indexed-image limits, label entry and source origins. Independent review exposed the M-edge history counterexample; its new test failed before the guard was added and passed afterwards. The final suite passed **724 tests in 214.974 s**, with 763 pinned inputs unchanged. The final examples and ten generic budget cases also passed. See the [exact result manifest](validation/EMISSION-CLEANUP-RESULTS.json).

The genuine 48/108 CLI artifact opened, was saved, and freshly reopened with No error. The saved project reached official simulator RUN, displayed Q0 and later Q5, and passed STOP plus held-START no-rearm observations; official cleanup removed its process/listener. The saved-file reverse rebuild is 55/123 and passes 2461 sequence positions plus 14 controls locally. Physical timing remains pending.

The editor's backward-jump advisory on `%L0` remains visible. [Exhaustive local checks](validation/REVOADA-LOOP-BOUND-RESULTS.json) of all 65536 signed-i16 phase values find at most nine actual cursor increments/shifts, with maxima at phases 10/11. The reflection limits position to 0..9 and cursor starts at zero. All cases pass a 190-instruction local VM budget; that count is not a physical watchdog or execution-time guarantee. Invalid phase injections prove termination under the test conditions, not an application recovery policy.

## Native literal contacts

The compiler now uses the installed editor's native `LD 1`/`LD 0` forms for ordinary series rungs, represented as `Short`/`Open` Ladder elements. This eliminates the two materialized constant bits and their initialization rungs. The unchanged clock example emits **46 rungs / 103 IL lines / five M cells**; its seven MW cells still require extent 181. The capacity regression `BitMemory{1024}` plus `write_word(0,1)` now compiles without any private M cell.

The native test exposed an operand restriction: `LDN 0/1` and `ANDN 0/1` are rejected by the installed editor. Export canonicalizes them to positive `LD`/`AND` with the inverse digit before the series fast path, retaining every preceding evaluation. Actual native saves bind start-column and subsequent-column `Short`/`Open`, including clearing coils. Forged types, descriptors, coordinates and connections are rejected.

Block pins and native SR contexts retain their separately qualified memory-contact profiles. A direct-IR Timer with a literal pin is normalized to that profile. This change does not infer additional block, subroutine or native END graph bindings. Ten new tests cover capacity, dirty retained outputs, packed-output initialization, both literal values, negation, native saved graphs, reverse/native execution and Timer profile isolation. An independent review also checked SR, indexed S20 effects, NaN short-circuiting and original-IL audit hashes.

Communication rungs retain their original pins even when another expression forces whole-program normalization. A mixed-path regression keeps unbound raw digit Execute/Abort predicates refused while a normal M-contact control still exports. This prevents constant materialization from widening native Modbus admission.

The frozen release passed **741 tests in 205.817 s, zero skips**, with 286 pinned inputs unchanged. Examples and the ten portable size budgets passed. The exact 46/103 file opened with No error, was saved and freshly reopened, then reached Online/Run with Q0→Q9 movement, STOP and held-START no-rearm. Its actual saved reverse rebuild is 51/113 and passes 2461 sequence positions plus 14 controls locally. All 65536 injected i16 phases terminate within nine shifts under a 185-instruction local VM budget. [Exact artifacts and observations](validation/NATIVE-LITERAL-CONTACT-RESULTS.json) retain the advisory and all scoped limits.

## Native Register capacity

Register calls use stable native I0 pins directly in the isolated MAST profile; mutable expressions remain captured before the update. Adjacent unconditional private i16 snapshots of a Register I/O word can feed a single immediate literal comparison directly. This narrow fusion requires exactly two references and excludes labels, SRs, indexing and word-bit shared views.

Both changes correct real capacity failures: a full 1024-bit user image can still call a Register with native I0 pins, and a full 8000-word image can still compare a Register word without a scratch MW. Captured values that survive a later Register mutation remain stored. The unchanged dual FIFO/LIFO example drops from 34 rungs/80 IL, 3 M/1 MW to **22 rungs/56 IL, 1 M/0 MW**. Its two native sixteen-word queues are separate controller resources.

## Radio 98 two-bank workload

Run the benchmark with the `fontes` directory from the Radio 98 project:

```sh
python3 tests/stress/radio98.py /path/to/98-christmas-tree/research/clp-radio-98/fontes
```

The benchmark checks all 24,020 outputs of a complete show and the start of the next cycle against the exported Unity timeline. Its JSON includes input hashes, compile timings, SMBP bytes, native resource usage, and local IL counts through the generated and reimported SMBP. `Machine.last_scan_instructions` records the IL count of the last completed local step. The value is zero for a step in which the local machine is stopped.

On the pinned Radio 98 C++ source, coalescing adjacent aligned literal word stores reduced the project from 3,528 rungs and 7,095 IL entries to **2,853 rungs and 5,745 IL entries**. Reusing validated project data in the CLI brought the median end-to-end compilation from **5.83 s to 3.76 s** on the measured Mac. Local peak instructions fell from **436 to 388** over the same timeline. Used M/MW cells remained at 2/10. The source and timeline hashes were identical in both runs.

The word-store optimization applies to adjacent stores with identical stable guards in the isolated master scan. It retains the primary source origin, word order and bit patterns. Projects with subroutines or configured communication blocks retain separate stores. The benchmark's instruction counts describe the local model. The physical scan and cycle durations still need bench measurements.

An alternating exporter A/B held the compact code generation fixed. Both paths wrote the same SMBP bytes. Over three runs each, the median end-to-end compile fell from 4.83 s to 3.36 s. The CLI selects the hardware profile and emits the project from one validated template snapshot. The writer validates a reimport of the finished project, which the CLI uses to report the actual exported resources.

In a separate C++ variant, replacing the 16 expansion writes with `plc::write_output_bits_i16(16, 16, plc::read_word(5))` brought the project to 2,809 rungs and 5,657 IL entries. Over the same output timeline, median/p95 local IL dropped from 136 to 106 instructions per scan, with a peak of 356. The variant keeps the same timing oracle.

The packed variant opened in Machine Expert Basic 1.4 build 484 and ran in its
TM200CE40T simulator with the first-slot expansion. The panel showed the 29
effects and returned to the first state after **254.085 s** and **253.867 s**
of host time in two runs. The captures matched 672 and 671 of the 674 expected
states in order, with different states missing in each run. Together they
covered all 674 expected states. The captures also contained two and one extra
masks, respectively, of undetermined cause. The full 674-state oracle matched
in the 24,020 local scans. Physical scan and cycle timing remain unmeasured.
