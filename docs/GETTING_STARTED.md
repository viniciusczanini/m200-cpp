# Getting started

m200-cpp runs its compiler and local execution tools without a PLC. Generating an `.smbp` project is a separate, template-based step; accepting that project in the official editor and validating it on hardware are separate milestones.

## 1. Prepare the local tools

Use Python 3.9 or newer and a `clang++` executable with C++17 support. `make` is used by the repository's validation recipes. The Python code has no third-party runtime dependencies.

```sh
python3 --version
clang++ --version
./m200c --version
./m200c --help
```

Run commands from the repository root. The executable wrapper resolves its bundled Python module and SDK automatically. You can also use `python3 -m m200` from that directory.

If Clang is installed under a different name or location, select it explicitly:

```sh
export M200_CLANG=/path/to/clang++
```

The recorded local environment uses macOS and Apple Clang 21. This does not establish a tested Python/Clang/platform matrix for other systems. Windows is not a dependency of local compilation; official-editor validation has its own environment requirements.

## 2. Write scan logic

A program includes the bundled `<plc.hpp>` and defines `void scan()`:

```cpp
#include <plc.hpp>

plc::Clock blink{500};

void scan() {
    bool on = blink.update(true);
    plc::output(0, on);
}
```

Global application state persists between scans and is initialized by generated first-RUN logic. Local declarations execute when control reaches them. I/O calls use literal embedded indices: inputs `0..23`, outputs `0..15`. `output_state()` reads the current logical output image, including earlier writes within the same scan.

This is a restricted source language. Use `plc::i16`, `plc::i32`, and `plc::f32` for numeric state, and operations such as `plc::add_i16()` instead of ordinary C++ arithmetic. Use an `f` suffix for REAL literals. The [architecture guide](ARCHITECTURE.md) describes the accepted constructs and their limits.

The clock starts off; `update(false)` resets its timers and phase. It consumes two timers plus state and does not sleep or block the scan. Each half-period includes timer quantization and scan latency. Do not interpret the local model as a measured 500 ms waveform on hardware.

## 3. Compile without a template

```sh
./m200c compile examples/blink.cpp -o output/blink
```

The output directory contains:

| Artifact | Purpose |
|---|---|
| `program.m200.json` | Validated instruction model, configuration, symbols, and metadata; accepted by the local CLI |
| `program.il` | Human-readable IL listing for inspection |
| `program.audit.cpp` | C++ reconstructed from the instruction model |
| `source-map.json` | Source identity, rung origins, and allocated symbols |
| `report.json` | Resource counts, allocation metadata, hashes, and pending validation |

With an SMBP template, the `smbp` section of `source-map.json` follows the
exact exported file. Use `section_number`, the rung's zero-based `rung`
number, its `name` and any `label` to locate it in the editor. Each entry
records the available source origins, including multiple statements when the
export combines them. Master and Free POUs have independent rung numbering.
The top-level `rungs` or `master` and `subroutines` still map the local IL.

There is **no `program.smbp` without a template**. The standalone `.il` listing is not a CLI input format: use `program.m200.json` or a supported `.smbp` file with `inspect`, `simulate`, and `decompile`.

Compilation verifies each artifact against the manifest and activates the
complete build in one atomic filesystem operation. The output path is a
directory symlink on supported POSIX filesystems. Its target and previous
generations live in the sibling `.m200-builds` directory. During concurrent
rebuilds, resolve the symlink once and read every artifact from that generation.
Copy the files from a generation when moving a build independently of its storage.

An unknown file in the destination, an invalid previous manifest, or an
edited generated artifact blocks overwrite. Switching an existing managed
output requires an atomic rename exchange. If the filesystem refuses that
operation, the active generation remains usable and a fresh output path can
receive the new build. Previous generations are retained for readers.
If another writer replaces the destination at the activation boundary, the
compiler tries to restore the displaced entry. An interrupted restoration can
leave that entry in the sibling `.m200-builds` storage for recovery.
The next successful build lists retained entries under
`retained_output_entries` in its report and prints their paths to stderr.
When a legacy output is still a real directory, open that directory once and
read the artifacts relative to its open directory descriptor so a concurrent
migration cannot switch the files being read.
If a process stops at the first activation boundary, recovery can leave a
complete generation in storage for a reader that already resolved its link.
A successful compile creates the next active link. After a process is killed
while creating compiler-owned storage under a restrictive file-creation mask,
the next invocation can recover owner access to its internal metadata and
resume publication.

When the output needs a new parent directory, a restrictive file-creation
mask is checked before publishing that directory name. If a permission
probe would be inaccessible, the compiler stops and the same destination
can be retried with usable permissions. The permissions of existing public
directories are preserved.

### Validate before saving build artifacts

```sh
./m200c validate machine.cpp --template controller.smbp --strict
./m200c compile machine.cpp --template controller.smbp -o output/machine --strict
```

`validate` checks C++ syntax, the compiler's supported subset, selected
hardware addresses and resources, IL, and reverse generation. With a
template, it verifies a temporary `.smbp` through the same writer and
readback used by `compile`. Invalid startup mode, RAM autosave flag and
watchdog outside 10–500 ms are reported before export. The command removes
the temporary file when done and prints the results as JSON. Fatal errors
report their reason on stderr. Ordinary compilation uses the same resource
and export checks.
[Schneider Electric Operating Guide, Application Behavior](https://www.se.com/hk/en/download/document/EIO0000003281/)

The static PLC report warns about paths that can write a physical output
more than once or execute one timer instance repeatedly in a scan. The
output warning counts source-authored writes. Generated RUN initialization
still updates the analyzed output image. The warnings follow PLCopen CP12
and CP20. The analyzer flags reachable integer division or remainder by
zero and integer square root of a negative operand. It checks literals and
the current direct word image, so a guard on the same unchanged word can
exclude an invalid operand.
The analysis follows each reachable subroutine call and its local returns.
The caller sees the writes made on that invocation, and callee diagnostics
include the subroutine number alongside the available source location.
Within the analyzed scan, a copy can carry an indeterminate result into
another word or into packed bits. A direct read of an affected bit or a
comparison using an affected word ends that path before later writes.
Contacts skipped by short-circuit evaluation preserve the path. Writing
a defined bit repairs just that bit. Use trace checks to exercise faults
and recovery across scan boundaries.
With a native template, division and remainder with a literal zero divisor
are rejected for signed words and double words, including in guarded rungs
and subroutines. The Machine Expert - Basic editor rejects these instructions
before RUN. The JSON diagnostic identifies the source location, and
`compile` preserves the active build.
`validate --strict` exits with an error for warnings or incomplete
analysis. Its JSON includes the coverage limits, and identifies incomplete
analysis with `status: analysis_incomplete`. `compile --strict` applies the
same checks before writing any artifacts and prints the failure reasons and
available source locations to stderr. A rejected candidate leaves the active
build intact. For a native template, validation also reports when a 32-bit
ADD or SUB may affect a later `%S18` read in the Schneider simulator.
Ordinary native compilation records this under `native_compatibility_diagnostics`
in `report.json`. The [numeric guide](NUMERIC.md) describes the affected simulator.
The scan model uses the normal
input and output images and preserves instructions that read an image
after a write in the same scan.
[PLCopen Coding Guidelines](https://plcopen.org/system/files/downloads/plcopen_coding_guidelines_version_1.0.pdf) ·
[Hugh Jack, Automating Manufacturing Systems with PLCs, §8.2](https://pages.up.pt/~up236882/sind/acetat/plcbook4_7_claymore_engineer_gvsu_edu.pdf)

In isolated master scans, signed 16-bit and 32-bit guards use the current
word image. They support literals and same-width direct operands, including
copies and overlapping word and double-word assignments.
For a fixed non-retentive TON, Q is false after a disabled update and may
already be true after an enabled update. The checker allows either elapsed
state on the enabled path. Capture Q once before using it in several guards.
Repeated direct samples and indexed writes that obscure the word image can
leave the analysis incomplete.
[Schneider Generic Functions Library Guide, TON special cases](https://www.se.com/be/en/download/document/EIO0000003289/)

## 4. Check and simulate a trace

```sh
./m200c check examples/blink.cpp --trace examples/trace.json
./m200c simulate output/blink/program.m200.json --trace examples/trace.json
./m200c inspect output/blink/program.m200.json
```

`check` runs the original and reconstructed C++ as local native code and
compares their outputs against the IL executor. Use source files you trust.
With `--template`, it also exports a temporary SMBP, compares the program
reimported from that file, and runs the C++ reconstructed from the SMBP.

Use `--reference` with an independently authored SMBP to make that program
the local comparison reference. With no `--template`, the reference also
supplies the template. Repeat `--watch-word` for each public signed `%MW`
address you want to compare after every scan. Choose addresses explicitly
used by the application for those public values. Compiler scratch addresses
may vary between builds. `--compare-unoptimized` compares an additional
build with the optional frontend storage optimizations disabled. Required
allocation and native project normalization still apply to both builds.
`--compare-unshared` adds a build with a separate address range for each
frontend temporary. This checks whether sharing a memory cell changes public
observations. It also checks the reimported SMBP when a template is available.
The extra layout needs more controller memory and can exceed the target limits.
Use both flags to check the two configurations in the same run.

```sh
./m200c check machine.cpp --trace trace.json --reference reference.smbp \
  --expect expected.json --compare-unoptimized --compare-unshared
```

Use `--expect` to check literal results independently of both programs.
The expected JSON array has one row per input frame. Each row supplies an
output `mask` as a nonnegative integer. Bit 0 corresponds to `%Q0.0`, and
bit 16 to `%Q1.0` on the expansion profile. An optional `words` object
maps decimal `%MW` indices to signed 16-bit values for that frame. An
optional `label` names the scenario in a mismatch. For example, a row can
be `{"mask": 0, "words": {"40": 2}, "label": "waiting after stop"}`.

An optional `status` object asserts CPU status on that completed scan.
`%S17`, `%S18` and `%S20` accept Booleans. `%SW17` accepts a raw unsigned
16-bit mask in `0..65535`. The checker compares only the status addresses
listed on that row and reports their union in `watched_status` on success.

A mismatch reports the first differing trace frame (numbered from 1), address,
route, and values. The checker compares completed observations even if another
route aborts on the same scan. If the preferred reference fails, it can still
compare a completed route against the expected trace and other completed routes.
The replay records partial VM effects and the diagnostic. A native abort
leaves that route's failing scan image unavailable. When the local IL and
SMBP routes complete that scan, the checker can still compare their raw
output bits and watched words, including the backing bits of indeterminate values.
An indeterminate output fails an expected
ON/OFF assertion, and a saved replay records its quality and raw bit.
Success reports `local_differential_checks_passed` and
the comparisons performed. Editor, official simulator, and physical PLC
observations require running the exact artifacts in those environments.
See the [composed compiler test](../examples/compiler_reliability/README.md)
for a reproducible reference and expected trace.

Use `--modbus-script` to replay dropped, late and duplicate replies under the
trace clock. The [Modbus replay example](../examples/compiler_reliability/modbus_replay/README.md)
includes the script, a literal scan oracle, and the exact local command.
The local routes also compare each transaction's link, Id, start scan,
transport cancellations, response deliveries, and discarded outcomes.

Use the optional `modbus_discards` array in an expected row to assert the
exact discarded outcomes for that scan. Each entry gives the 1-based
`transaction`, the 1-based `reply` position in that transaction's script, and a
`reason`. Use `duplicate` for an outcome that arrived while another was
ready for the same token, `canceled-ready` for an unconsumed outcome
discarded by cancellation, or `retired` for an outcome that arrived after
its token was retired. Use `[]` to assert that no outcome was discarded.
Discard assertions use the local replay clock with `--modbus-script`.
The saved replay records each available execution route's discards on the
failing scan.

A scripted request that was never sent is recorded as a failure after the
last scan.
For failed scans the replay includes observed VM arithmetic and index
status, including `%S17`, `%S18`, `%S20` and `%SW17`.

To check recovery after an intentional failure, add a `fault` string with
the exact VM diagnostic to its expected row. The row asserts the partial
process image at the failure. Use `indeterminate_outputs` to specify a mask
of unknown output bits, and `indeterminate_words` to specify nonzero 16-bit
unknown masks by decimal word index. On these rows, `mask` gives the raw
output bits and unmarked outputs are expected to be known. Listed `words`
still assert known signed values. These quality fields can also be used on
later completed rows to check retained state in STOP or partially repaired
state after RUN.
For each listed indeterminate word on a completed row, the native and VM
routes compare the exact unknown mask and the bits that are still known.
A replay records the native raw word and mask when that route completed
the scan.

The native C++ routes must trap on the first declared fault. They report
completed observations only through `native_comparisons_through_scan`.
All local VM routes must match the declared fault and continue with the
remaining frames. The failed scan preserves the clock and all effects up to
the failure. A fault on any undeclared scan still fails the check. The result
lists the matched `expected_fault_scans`.

Add `--save-counterexample path/to/replay` to retain the first failing scan.
The saved directory includes the source, the project headers used by either
C++ compilation route, the selected trace inputs, and their hashes and
command arguments in `replay.json`. It preserves relative paths under the
source directory. For a project with separate source and include directories,
pass `--replay-source-root DIR` with their common project root. The checker
verifies the dependency graph after relocating it. A project include that
still resolves outside the copied tree is diagnosed before a bundle is saved.
The package keeps traversed directories for relative includes. Aliased
project headers that depend on shared file identity are diagnosed during
capture.
The installed Clang, system headers, and compiler SDK are supplied by the
replay environment.

From the saved directory, run `m200c` with the `argv` entries in
`replay.json`. Ordinary traces are cut after the failing scan. Scripted
Modbus checks retain the original trace so later request expectations remain
valid. Successful checks leave no replay directory.

For a local compiler stress run, use `python3 tests/stress/compiler_differential.py`.
The seeded generator combines input edges, jumps, timers, same-scan output
writes, and overlapping `%MW`/`%MD` addresses. It compares the SDK and both
compiler configurations against an independent scan model. Its failure report
retains the source, failing trace prefix, seed, and first differing address.

`simulate` returns 16 boolean outputs per frame for an unexpanded controller and 32 when the [TM3DQ16T profile](#tm3dq16t-expansion) is active. `inspect` reports resources, configuration, and limitations without executing the program.

A trace is a JSON array of scan frames:

```json
[
  {"dt_ms": 100, "inputs": {"0": false}},
  {"dt_ms": 100, "inputs": {"0": true}},
  {"dt_ms": 100, "inputs": {"0": false}}
]
```

Each frame supplies the input image and advances the local clock by `dt_ms`
after execution. The first scan starts at time zero. Omitted inputs are false,
including inputs that were true in an earlier frame. The defaults are an empty
input image and `dt_ms: 10`. Traces allow `1..100000` frames, input keys
`0..23` with boolean values, and integer elapsed times `0..3600000` ms.
An optional `timer_event` applies the local lifecycle event before execution.
The accepted events are `stop`, `run`, `power_off`, `warm_restart`,
`cold_restart`, and `retained_power_return`. Stopped frames advance time
without executing the program. `retained_power_return` requires a previous
`power_off`. A trace that includes it enables the local retained-image
model of `%S1` from its first frame. The flag stays high through the first
completed scan after that return. Use `warm_restart` to resume local timers.

Local timing is deterministic. It does not reproduce measured scan jitter, electrical input timing, or all native timer lifecycle behavior.

## 5. Generate a candidate SMBP project

Use an authentic **TM200CE40T** project created in EcoStruxure Machine Expert Basic. Preserve its target, functional level, and required hardware/channel configuration. A project created for M221 or another M200 model is not a substitute.

The repository includes an [editor-created memory baseline](../tests/fixtures/official_tm200ce40t_memory.provenance.json), with a minimal `LD %M0` / `ST %M1` program. It was reopened in Machine Expert Basic 1.4 build 484 in a Wine-hosted local lab. That observation applies to the exact baseline, not every program generated from it.

```sh
./m200c compile examples/blink.cpp \
  --template tests/fixtures/official_tm200ce40t_memory.smbp \
  -o output/blink-project
```

For your own configuration, substitute `--template path/to/your-tm200ce40t.smbp`. The exporter preserves the template's hardware configuration and replaces its supported program and allocations. The original template is not modified. It adds `program.smbp` to the normal artifacts and records the generated project's resource counts in `report.json`.

`tests/fixtures/synthetic.smbp` exists solely to exercise parser and serialization tests. It was not created or validated by Schneider software and must not be used as a deployment template.

The parser is conservative: even an authentic blank template may contain defaults the tool does not yet recognize. Unknown active objects, tasks, execution attributes, ambiguous duplicate fields, and unsupported format variants are refused rather than silently discarded. Such a refusal may be an importer gap, not an invalid official project.

Some locally implemented operations intentionally cannot be exported yet. Examples include indexed-bit functional-level mapping, timer-option contexts beyond separate retentive TON/TOF or dynamic TON at a one-second base and actual Man21 profile, and several Modbus graphical variants. Ordinary 10 ms timer serialization is supported. See the [export gates](ARCHITECTURE.md#project-format-and-export-gates).

### TM3DQ16T expansion

Add the TM3DQ16T in the first local expansion position in Machine Expert Basic, with the module required, normal digital mode and default fallback. Save the project and use it as the template. The editor records the screw/spring variants as `TM3DQ16T/G`. A [project saved by the editor](../tests/fixtures/official_tm200ce40t_tm3dq16t.smbp) is available for local tests.

The template must identify the TM200CE40T CPU and contain all 16 native and
all 16 expansion output descriptors. `validate` and `compile` check both
banks before compiling the source. [TM3DQ16T validation coverage](validation/TM3DQ16T-LOCAL-COVERAGE.md)

| C++ channel in `plc::output` and `plc::output_state` | Native address |
| --- | --- |
| 0–15 | `%Q0.0`–`%Q0.15`, built into the controller |
| 16–31 | `%Q1.0`–`%Q1.15`, on the expansion |

The Boolean address APIs accept individual Q1 channels under this profile. To write all 16 expansion outputs at once, use `plc::write_output_bits_i16(16, 16, mask)`. This emits a single `%Q1.0:16` assignment for the bank. Bit 0 of the mask drives `%Q1.0` and bit 15 drives `%Q1.15`. Use `plc::output_state` to read individual expansion outputs. Use canonical channel addresses such as `%Q1.0`. The compiler rejects packed regions that cross a bank boundary and the use of Q1 channels without the module.

```sh
./m200c compile show.cpp --template m200-with-tm3dq16t.smbp -o output/show
./m200c check show.cpp --template m200-with-tm3dq16t.smbp --trace show-trace.json
./m200c simulate output/show/program.m200.json --trace show-trace.json
```

Treat the first sixteen booleans in each trace as the controller bank and the next sixteen as the module bank. When recompiling audit C++ from a decompiled expansion project, pass the saved configuration sidecar as `--template`.

The compiler can reset the whole expansion bank in one `%S13` rung when all
16 channels need initialization. A partial reset touches only the channels
that need it. With a STOP/RUN trace, `check` compares the logical output
image, including the first scan after returning to RUN. Physical outputs
during STOP or an exception depend on the controller's fallback configuration.
[Schneider TM3 expansion programming guide](https://www.se.com/ca/en/download/document/EIO0000003345/)

## 6. Reverse the actual program

For the template-free local path:

```sh
./m200c decompile output/blink/program.m200.json -o output/blink-audit.cpp
```

For a supported project:

```sh
./m200c decompile output/blink-project/program.smbp -o output/project-audit.cpp
./m200c inspect output/blink-project/program.smbp
```

The reverse compiler reads actual IL operands, instructions, and recognized configuration. It produces equivalent audit C++ with explicit addresses and native block identities where needed. Original variable names, array syntax, structured control flow, and formatting are not generally recoverable. The result is not a source backup embedded in project metadata.

Decompiling an `.smbp` also creates `project-audit.cpp.configuration.smbp`: an exact copy of the input for configuration outside the reconstructed code. Keep it with the audit source. The CLI does not automatically use that sidecar during a later compilation.

Choose a new destination each time. Existing output or sidecar files are refused, and input/output/sidecar paths must remain distinct, including resolved symlink aliases.

The reconstructed C++ may run correctly as a native audit reference while recompilation for the PLC exceeds the tool's instruction or memory budget. Compiler overhead is not proof that the original native program cannot fit.

## 7. Validate through the official software

The intended next steps for a generated candidate are:

1. Preserve the exact candidate and its SHA-256, editor version/build, target, and functional level.
2. Open it in Machine Expert Basic and record errors, warnings, repairs, or migrations.
3. Inspect the Ladder rungs, symbols, configuration, and instruction order; compile in the editor.
4. Save a separate copy, close, reopen, and compare the real instructions and configuration again.
5. Exercise the supported behavior in the official simulator, documenting what that simulator does not implement.
6. Validate physical timing, I/O, communications, RUN/STOP, and restart behavior separately on the actual controller.

Project loading, Ladder display, compilation, simulation, and hardware behavior are distinct results. None can be inferred solely from local XML consistency or round-trip tests. Transfer to a PLC belongs to the official software and an explicitly authorized hardware test session. The CLI provides no automatic PLC upload or firmware update.

The detailed [official validation plan](validation/WINDOWS.md) records the acceptance procedure. A Wine-hosted editor is another environment to document explicitly; it does not establish Windows driver or physical-controller compatibility.

## CLI reference

| Command | Input and result |
|---|---|
| `compile SOURCE -o DIR [--template PROJECT] [--strict]` | Restricted C++ → artifacts; optional SMBP candidate |
| `validate SOURCE [--template PROJECT] [--strict]` | Validate the source and profile, with PLC diagnostics in JSON and no saved build artifacts |
| `check SOURCE --trace TRACE [--template PROJECT] [--reference PROJECT] [--expect EXPECTED] [--watch-word ADDRESS] [--compare-unoptimized] [--compare-unshared]` | Compare each scan across local execution routes and report the first divergent observation, including asserted CPU status |
| `simulate PROGRAM --trace TRACE` | Local execution of program JSON or supported SMBP |
| `inspect PROGRAM` | Resource/configuration report for program JSON or supported SMBP |
| `decompile PROGRAM -o SOURCE` | Reconstruct audit C++; preserve SMBP configuration in a sidecar |
| `capabilities [ID] [--all]` | Source-backed inventory and the implemented library subset |
| `certify` | Always fails while official validation is pending |

Use `./m200c COMMAND --help` for exact arguments. Rejected input returns a nonzero exit status, normally with an `M200-E` diagnostic. A successful local command is not a compatibility certificate.

## Local development checks

```sh
make check
make examples
make stress
```

Focused stress targets include `digital-io-stress`, `expression-edge-stress`, `counter-stress`, `counter-graph-stress`, `integer-flag-stress`, and `conversion-stress`. Stress scripts write reports and reproductions to new temporary directories outside the repository; they fail on unexpected differences.

Public-source fixtures are fetched explicitly from pinned manifests. `make public-check` and `make public-flow-check` perform local checks after their corresponding fetch targets. Additional indexed/counter fetch targets are listed in the Makefile. Fetched third-party projects are research inputs, not distributed deployment templates, and their full import may be unsupported.

Keep all tests and builds local. Do not introduce CI or remote runner workflows; GitHub Actions must remain disabled.
