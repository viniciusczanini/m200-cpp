# Boolean logic, images and edges

Current scope is ordinary Boolean/I/O, edges, memory/constants and compact native
output. Local compilation, execution and project/reverse checks are recorded in
the [integration evidence](validation/NATAL-INTEGRATION-PROGRESS.md). Expanded
native layouts and restart history still need exact official observations.

`plc::BooleanContext{true,true}` selects native `RISINGn/FALLINGn` output while
keeping the existing isolated-MAST input-image contract. Default `{true,false}`
retains expansion. Native series output preserves per-instruction histories
without a persistent `%M` per history. Template limits: FL>=6;32 identities per
kind before10.1,255 from10.1. FallingEdgeBlock series layout remains an inference
from the observed rising shape plus the installed falling token; official batch
save/reopen/execution is pending.

`BooleanContext{false,false}` materializes input reads at evaluation points and
disables moving/coalescing/dead-store cleanup. It does not configure events,
preemption, immediate physical IO or a scheduler. Owning task integration must
choose the context explicitly and guarantee task-private memory ownership.

`plc::BooleanStack` is local to scan: `push(bool)`, `peek()`, `pop()`, depth<=32,
value snapshots and compile-time balancing across branch/loop/control contexts.
Only used slots go through liveness allocation. Actual MPS/MRD/MPP still use the
existing normalizer/reverse snapshots. G82's32 storage values and O49–51's>11
MPS reversibility error are not a claim that hardware executes32 nested pushes.

`read_bit("%M100")`, `write_bit("%MW100:X15",bool)`, `set_bit(address,enable)`
and `reset_bit(address,enable)` expose closed canonical operand identities.
S/R false preserves the target. MW bits alias numeric MW and stay on the existing
Machine/SDK word-bit path, preserving G02 indeterminate masks after integration.
Native block properties retain their existing typed APIs.

Constants are owned exclusively by G02: `ConstantWord/Dword/Real`,
`Program.constants`, `Machine.constants`, JSON/XML and SDK512 shared cells.
G01 `%KW:X` consumes that image via `Machine.constants` and G02's
`read_constant_word`, and preserves the same map during normalization. No
BooleanConstant or BooleanConfig.constant_words exists. Integrate G02's SDK
scalar_numeric.hpp before plc_boolean.hpp. Missing G02 fails explicitly.
SW17:X likewise consumes ArithmeticState.float_status / read_system_word(17)
and write_system_word(17); numeric flags and Boolean bits have one identity.

`Program.boolean` is optional `BooleanConfig`: input_image_stable,
native_expression_edges, word_objects. Old programs retain their previous
behavior. `BooleanWord{"%IW1.0"}` declares an image identity without hardware.
Active analog module SMBP binding remains gated. Other system/IO state/effects
require adapter callback `(action,address,value)` through
`Machine(...,boolean_runtime=callback)`; read_bit/write_bit/read_word/write_word,
reads bool/unsigned16. SDK hooks boolean_bit_hook/boolean_word_hook receive
(address,write,value), word address without :Xk. No adapter=>error/trap.
Grafcet X and unbound native block banks remain pending.

VM `begin_master_cycle(inputs)` samples native I/M history independently of body
execution. Subsequent `step(inputs,dt_ms=0,master_cycle=False)` uses that sample;
default step still samples once per scan. SDK: detail::begin_master_cycle().
Expression history updates per executed site, including false accumulators;
skipping preserves history. History starts false. Generated projects use short
`edge_prev_` symbols for the history bits so Machine Expert Basic can compile
the exported project.
On ordinary STOP/RUN, the TM200CE40T simulator in Machine Expert Basic 1.4
build 484 sampled the current I0 input as the first RUN scan's edge baseline.
It also asserted %S13 and ran the generated expression-history reset on that
scan. An input held high through STOP/RUN produced a new `rising()` event.
Dropping it low while stopped produced neither a native falling-contact pulse
nor a `falling()` event on resumption. Ordinary transitions during RUN still
produced both kinds of event.
The VM and native SDK apply these rules at the first master scan following
explicit `stop` and `run` events. An explicit task adapter must provide that
boundary before resuming a task body.

The simulator's Initialize Controller command discarded the probe's user
edge-counter words. After the explicit RUN command with I0.0 already high,
%S13 and the first `rising()` event were observed. The native rising contact
waited for a transition during RUN. The %S0 witness stayed clear in this probe.
Stopping and relaunching the simulator also discarded the counters. Local
tests represent Initialize Controller by creating a fresh VM or SDK process,
followed by STOP and the first RUN scan.

### Explicit retained power return

The editor compiled a read-only `%S1` contact for TM200CE40T. The default VM
and native SDK read `%S1` through the external Boolean provider. Schneider
defines the flag as high after backed power return and cleared at the end of
the first complete scan. The programming guide documents automatic saving of
`%MW0` through `%MW2999` and `%M0` through `%M499` on the TM200, and describes
how saved values can reappear even after a cold start. A retained word is
therefore insufficient evidence that a warm start happened.
[Schneider FA374315](https://www.se.com/in/en/faqs/FA374315/) ·
[M100/M200 Programming Guide EIO0000002019.06, p. 34](https://www.se.com/mk/en/download/document/EIO0000002019/)

A local host that already holds the retained image can construct
`Machine(program, warm_start_model=True)`, apply `timer_event("power_off")`,
then call `retained_power_return()`. The `PLC_NATIVE` equivalents are
`plc::detail::enable_warm_start_model()`,
`plc::detail::timer_event(plc::detail::TimerEvent::power_off)`, and
`plc::detail::retained_power_return()`. The flag is available throughout the
first completed master scan. `Machine.step()` completes a master scan by
default. Explicit task adapters call `Machine.complete_master_cycle()` or
`plc::detail::complete_scan()` after successful completion. Stopped or aborted
scans leave the pulse armed. A subsequent power-off or timer cold restart clears
an unconsumed pulse. Existing timer-only `warm_restart` calls keep their timer
scope.

The local VM and SDK tests verify this flag and the supplied M/MW image with
the explicit host event. A physical warm return still needs observation of
the first `%S1` scan and its native I/M and expression-edge history. Native
M-edge history across STOP/RUN and physical output fallback also remain open.

Reverse uses actual opcodes/addresses/configuration, never an embedded C++ copy.
Sources: local G=EIO0000003289.04 pp20,27,37–48,82–83;
P=EIO0000002019.06 pp22–26,321–340; O=EIO0000003281.04 pp49–51.
NATIVE-EDGES-RESEARCH.md fixes a public RisingEdgeBlock descriptor/index layout.
Static strings of the installed Entities.dll exposed exact RisingEdgeBlock and
FallingEdgeBlock tokens. No assemblies were loaded or executed. Existing gates,
validation evidence and documentary capability catalogues were not promoted.


## Integration candidate G01 with G02/G06/G07/G09/G11 (unexecuted)

Program retains constants, rtcs, schedules and boolean together. Scalar SW17
and RTC-owned SW18/19/49..60/114/118 word-bit access uses the same read/write
providers as numeric access, including read-only and RTC staging/range rules.
There is no external adapter requirement or duplicate image for those objects.
RTC system bits S50/S51/S52/S59 likewise use the existing RTC state. Other
unowned system/extra hardware operands retain explicit adapters.

Machine accepts both rtc and boolean_runtime. step retains timer_event and adds
the keyword-only master_cycle. Timer lifecycle/advance_time hooks are retained.
Only a master boundary calls RTC.begin_scan, before native I/M sampling;
non-master calls require dt_ms=0 and do not reapply schedule outputs or history.
The SDK scalar header remains before plc_boolean.hpp. Native expression-mode
inference includes Master and SR IL. No test/build/import/editor execution was
performed while resolving this candidate.
