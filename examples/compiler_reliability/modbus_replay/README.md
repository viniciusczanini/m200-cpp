# Modbus scan replay

The fixture qualifies a fresh request with a 20 ms TON and reads 16 discrete
inputs into `%MW100`. An operator interruption activates the Abort pin and
requires releasing and pressing START again. The 40-scan trace holds START
across interruption, timeout and a local STOP/RUN interval. It observes DONE,
BUSY, ABORTED and ERROR on `%Q0.0`–`%Q0.3`, the timer qualification on `%Q0.4`,
the communication error on `%MW101`, and the timer value on `%MW102`.

Replay the independent literal expectations in the SDK, the emitted program,
the reimported SMBP and the reconstructed C++.

```sh
python3 -m m200 check examples/compiler_reliability/modbus_replay/poller.cpp \
  --template tests/fixtures/official_tm200ce40t_modbus_bare_abort_read.smbp \
  --trace examples/compiler_reliability/modbus_replay/trace.json \
  --expect examples/compiler_reliability/modbus_replay/expected.json \
  --modbus-script examples/compiler_reliability/modbus_replay/modbus.json \
  --compare-unoptimized
```

`--modbus-script` accepts a JSON array in request-start order. Each exchange
has an expected request PDU written as hex and a `replies` array. A response
has a nonnegative `after_ms` relative to the start and a hex `pdu`. For serial
broadcast writes, `{"after_ms": 99, "kind": "broadcast"}` models the local
transport confirming the send without a response PDU. Multiple entries can
model duplicates. An empty array models a missing reply. The checker uses an
in-process transport with a distinct token per exchange.
An entry such as `{"after_ms": 99, "kind": "error", "comm_error": 255, "oper_error": 6}`
schedules a local transport failure. Provide a communication error in
`0..255` and a signed 32-bit operation error.
Arrivals use the trace clock before each scan. A reply that arrives between
scans can first be polled at a later scan.

The check compares the actual link, `Id` and start scan from each accepted
request by transaction order across routes. With `--reference` it uses the
independent SMBP as the reference, otherwise it uses the original C++. These
fields are observable even when the PDU, reply and output image match. In
the local model, `Id` identifies the serial device on SL1 or the configured
remote device index on ETH1. The comparison reports a pair as soon as both
routes have started that request. A destination difference takes precedence
when the start scans also differ. Matching destinations must start on the
same frame, including when two frames share the same trace clock. The
saved `modbus_start_scans` list follows the same order as `modbus_targets`.
Existing scripts supply the same PDU and reply data.

An optional `modbus_starts` array in an `--expect` row pins the accepted starts
to that scan and their order. With `--modbus-script`, each entry gives the
target link and ID, for example `{"link": "SL1", "id": 1}`. Use `[]` for a
scan that should issue no request. This checks the starts even when a reply
from an earlier or later start would produce the same observed outputs.

The check also observes when the local transport delivers a reply or
reports an error, confirms a broadcast send, or receives a cancellation.
It compares these events on each scan, preserving their order and count
for each scripted transaction.
Independent transactions may be canceled in either order within one STOP
scan. A delivered reply can still fail decoding in the function block.
The replay shows the transport events visible on the failing scan in each
route's `modbus_transport_events` and the origin of a reply or local send
confirmation in `modbus_reply_origins`. The check compares that origin across
routes. Two responses with the same PDU can belong to different requests.

An optional `modbus_events` field in an `--expect` row asserts those
callbacks independently of the program comparisons. With `--modbus-script`,
each entry names the 1-based exchange and the action `cancel`,
`reply delivered`, `transport error delivered` or `broadcast completed`.
For a script that replaces adapters, exchanges are numbered across the
initial array and then the replacement array.
For example, `{"mask": 0, "modbus_events": [{"transaction": 1, "action": "cancel"}]}`
asserts a cancellation with all outputs off. Use `[]` to require no callbacks
on that frame. Omitting the field keeps the usual differential comparison.
The literal applies to completed observations, including when a different
route faults on that scan.
For replies, poll errors and broadcast confirmations, the optional `reply` identifies
the entry by its position in that exchange's `replies` array. Entries become
due in delay order. The checker uses the array order for matching delays.

The literal trace checks a duplicate while the next exchange is busy, a reply
at the local 100 ms timeout boundary, a later reply for that canceled exchange,
an explicit interruption, an exchange with no reply, and eventual recovery.
All five scripted requests must be consumed by each route. The JSON report's
`ignored_replies` counts the scripted outcomes discarded by the generated IL route.
If a route omits a scripted request and the scan comparisons agree, the
check reports which routes failed after the trace. `--save-counterexample`
retains that terminal mismatch and the complete scripted input.
Changing the second exchange's due time from 100 ms to 99 ms must produce the
first mismatch at `%Q0.0` in `one-ms-before-timeout`.

The literal trace resumes an idle controller with START already held. The
poller explicitly clears its START latch on `%S13` and requires a fresh edge
before another qualification. The generated campaign adds an active STOP
with a reply due during the interruption and a duplicate due while the
next deliberately armed request is busy.

Generate and replay the campaigns from the workspace root.

```sh
base=output/compiler-reliability/modbus-campaign
python3 examples/compiler_reliability/modbus_replay/campaign.py "$base"
for mode in deadline lifecycle abort_rearm stop_rearm warm_restart cold_restart; do
  dir="$base/$mode"
  case "$mode" in
    *_restart) poller=power_poller.cpp ;;
    *) poller=poller.cpp ;;
  esac
  ./m200c check "examples/compiler_reliability/modbus_replay/$poller" \
    --template tests/fixtures/official_tm200ce40t_modbus_bare_abort_read.smbp \
    --trace "$dir/trace.json" --expect "$dir/expected.json" \
    --modbus-script "$dir/modbus.json" --compare-unoptimized \
    --save-counterexample "$dir/counterexample"
done
```

The deadline campaign samples irregular intervals around the 20 ms TON and
the 100 ms transaction deadline. The local acceptance rule uses the scan
that observes the response. A reply ready at 99 ms succeeds if the block
polls at 99 ms. It is discarded if the next scan occurs at 104 ms. A reply
ready exactly at 100 ms is discarded, and an abort edge at that boundary
takes precedence over both completion and timeout. The known receive word
must survive every failed exchange until the fresh retry completes.

The rearm campaigns cancel the first transaction at its 100 ms deadline
using Abort or STOP and deliberate RUN. They requalify the same request to
the same slave. At 99 ms into the new request, the late duplicate and the
fresh reply arrive with identical bytes. The literal requires the packet from
the fresh request. Exchanging the two entries in the second request's
`replies` array triggers a provenance mismatch on scan 17 while the outputs,
the receive word, and the callback action still agree.

Run the serial broadcast fixture from the workspace root.

```sh
dir=examples/compiler_reliability/modbus_replay
./m200c check "$dir/broadcast.cpp" \
  --template tests/fixtures/official_tm200ce40t_modbus_bare_abort_write.smbp \
  --trace "$dir/broadcast_trace.json" --expect "$dir/broadcast_expected.json" \
  --modbus-script "$dir/broadcast_modbus.json" --compare-unoptimized
```

The fixture uses four writes with the same FC15 PDU and ID 0. STOP occurs at
the first deadline. RUN, input release, and retry occur at the same trace
time on successive scans. The old send completion leaves the retry busy.
The retry completes at 99 ms, while another send completion at 100 ms
results in timeout. A valid unicast echo supplied to a broadcast produces
`OperError=2`. These checks exercise local scheduling and transport events.

The retained-image fixture uses `retained_power_return` to observe `%S1`.
Power-off cancels the in-flight read at its 100 ms deadline. The return at the
same trace clock preserves the last completed receive word and asserts
`%S1` for one completed scan. Rearming requires a fresh ACK with START
released. The transport discards the canceled read's duplicate while the new
request is busy. The fresh response then updates the receive word.

```sh
dir=examples/compiler_reliability/modbus_replay
./m200c check "$dir/retained_poller.cpp" \
  --template tests/fixtures/official_tm200ce40t_modbus_bare_abort_read.smbp \
  --trace "$dir/retained_trace.json" --expect "$dir/retained_expected.json" \
  --modbus-script "$dir/retained_modbus.json" --compare-unoptimized --compare-unshared
```

The start contract fixture holds START through STOP/RUN at the first
request's deadline. With the clock still at the same time, one frame has
START without permission, and the next frame restores the permissive. The
literal start list catches an early retry in the first frame.

```sh
dir=examples/compiler_reliability/modbus_replay
./m200c check "$dir/ordered_start.cpp" \
  --template tests/fixtures/official_tm200ce40t_modbus_bare_abort_read.smbp \
  --trace "$dir/ordered_start_trace.json" --expect "$dir/ordered_start_expected.json" \
  --modbus-script "$dir/ordered_start_modbus.json" --compare-unoptimized --compare-unshared
```

The transport-error fixture checks three outcomes. Polling at 99 ms
delivers the error and cancels once. At 100 ms the timeout cancels without
polling. An Abort edge at 100 ms selects the aborted status. A late error is
discarded after the explicit release and rearm. The final valid reply is the
only transaction that updates the initialized receive word.

```sh
dir=examples/compiler_reliability/modbus_replay
./m200c check "$dir/transport_error.cpp" \
  --template tests/fixtures/official_tm200ce40t_modbus_bare_abort_read.smbp \
  --trace "$dir/transport_error_trace.json" --expect "$dir/transport_error_expected.json" \
  --modbus-script "$dir/transport_error_modbus.json" --compare-unoptimized --compare-unshared
```

The TM3DQ16T fixture publishes the receive word to the 16 expansion outputs.
The `0x8001` image remains live through the second exchange at 99 ms and
clears on timeout at 100 ms. A fresh release and qualification start the
retry. Its valid `0x4002` and the retired `0x1234` duplicate become ready
at the same clock time, 99 ms into the retry. Only the fresh reply sets
the expansion bits. Moving the retired entry to the front of the retry
queue preserves the native `DONE` signal and changes `%Q1.1` at scan 16.

```sh
dir=examples/compiler_reliability/modbus_replay
out=output/compiler-reliability/tm3-modbus-template
mkdir -p "$out"
python3 "$dir/make_tm3_retry_template.py" "$out/template.smbp"
./m200c check "$dir/tm3_retry.cpp" --template "$out/template.smbp" \
  --trace "$dir/tm3_retry_trace.json" --expect "$dir/tm3_retry_expected.json" \
  --modbus-script "$dir/tm3_retry_modbus.json" --compare-unoptimized --compare-unshared
```

The template builder copies the expansion fixture and applies the
observed serial master addressing value from the Modbus fixture.
This composition exercises simulated transport and reimported SMBP locally.

Generate the companion interruption sweep with
`python3 "$dir/tm3_interruption.py" "$out"` and point the trace, expectation and
script arguments at the three generated JSON files. It crosses Abort before
STOP or direct STOP at 99, 100 and 101 ms with reply arrival within 1 ms of
interruption and a dwell of zero or one millisecond. The local image holds
during STOP. The first RUN starts the expansion clear and retains the known
receive word. Only a fresh response after deliberate requalification can
republish the expansion. A mutation that publishes the retained word on
`%S13` with the qualification held fails on the first RUN scan.

In the local host, STOP holds the last output image, retires the active
communication token and resets the block's edge baseline. On RUN, a held
command cannot complete the retired token or start another request. The
native SDK's deprecated synchronous status hook has no cancellation
contract, so a lifecycle reset with a busy request from that hook traps
explicitly.

The power-return campaigns interrupt an active request. The local host
holds the output image during the interruption and discards both the
response and its duplicate, including when the duplicate arrives while a
new request is busy. The last completed receive word stays intact until
that new request completes. Warm restart keeps the changed block
parameters and resumes the diagnostic TON from its frozen value. Cold
restart restores the configured block parameters and timer preset, and
its first enabled scan starts a new timing interval. A fresh Execute edge
starts a request against the retained address after warm return and the
declared address after cold return.

## Expansion image on retained return and ordinary RUN

The 17-scan replay powers off with a pending request just as its reply
reaches the 100 ms deadline. Power loss cancels the transaction. The
held process image contains the old expansion value and its on-board
mirror. On retained return, the program's `%S1` branch clears the
expansion. The mirror reads the cleared `%Q1.0` in that same scan.
The receive word stays intact until a new qualified request completes.
A later STOP and RUN exercise the compiler's separate packed `%S13`
reset against the freshly populated expansion image.

```sh
dir=examples/compiler_reliability/modbus_replay
out=output/compiler-reliability/tm3-warm-template
mkdir -p "$out"
python3 "$dir/make_tm3_retry_template.py" "$out/template.smbp"
./m200c check "$dir/tm3_warm_image.cpp" --template "$out/template.smbp" \
  --trace "$dir/tm3_warm_image_trace.json" --expect "$dir/tm3_warm_image_expected.json" \
  --modbus-script "$dir/tm3_warm_image_modbus.json" --compare-unoptimized --compare-unshared
```

The regression also exports a reference with 16 scalar resets in place
of the packed `%S13` reset. A deliberately early mirror read fails at
scan 9 with `%Q0.0` still on even though the expansion is already clear.

## Cold return at the Modbus deadline with a TM3 expansion

This 17-scan replay powers off with a ready reply exactly 100 ms after
the second request starts and returns cold at that same clock value.
The cancellation leaves the adapter's last expansion image and its
on-board mirror in place. The cold scan reports an idle reader, a reset
TON and no warm flag. Holding START high for another 25 ms does not
issue a request. Releasing and pressing START again acquires the link.

Two retired replies have the same PDU as the fresh reply. One arrives
while the fresh request is busy and the other arrives with the fresh
reply. The expected trace checks which transaction delivered its reply,
which replies were discarded and whether the accepted word reached the
expansion and CPU mirror in the same scan. A final retained return
exercises the warm flag and the program's explicit expansion clear.

```sh
dir=examples/compiler_reliability/modbus_replay
out=output/compiler-reliability/tm3-cold-template
mkdir -p "$out"
python3 "$dir/make_tm3_retry_template.py" "$out/template.smbp"
./m200c check "$dir/tm3_cold_deadline.cpp" --template "$out/template.smbp" \
  --trace "$dir/tm3_cold_deadline_trace.json" --expect "$dir/tm3_cold_deadline_expected.json" \
  --modbus-script "$dir/tm3_cold_deadline_modbus.json" --compare-unoptimized --compare-unshared
```

The regression introduces an early clear when START is high and the
reader is idle. The saved replay reproduces the first mismatch on
scan 8 at `%Q0.0` after the original inputs are removed.

## Recovery of a word with an indeterminate value

The 13-scan word recovery replay starts with `%MW100` and `%MW101` marked
indeterminate by division by zero. An expired token, its late duplicate, and a
malformed reply leave the receive word indeterminate. The validated retry on
scan 11 makes `%MW100` known with value `4660`. `%MW101` remains indeterminate,
and `%S18` remains set until explicitly cleared. The VM and SDK also reject an
indeterminate transmit word before the transport starts.

```sh
dir=examples/compiler_reliability/modbus_replay
./m200c check "$dir/word_recovery.cpp" \
  --template tests/fixtures/official_tm200ce40t_modbus_bare_abort_read.smbp \
  --trace "$dir/word_recovery_trace.json" \
  --expect "$dir/word_recovery_expected.json" \
  --modbus-script "$dir/word_recovery_modbus.json" \
  --compare-unoptimized
```

## Transport replacement during an active request

The replay also accepts an object containing `initial` and `replacement`
exchange arrays and a nonnegative `rebind_at_ms`. On the first trace frame
at or after that clock, future requests use the replacement adapter. Pending
requests retain ownership of their original adapters. The token numbers
start at 1 on each adapter. Replies scheduled by either adapter continue to
arrive, including on STOP frames.

The 21-scan example starts a serial request, replaces the adapter while
changing the serial address selector, and starts an Ethernet request. Both
adapters issue token 1. Each reply must reach only its own receive word.
The original serial reply completes at 99 ms. The next request uses the
changed address and expires at 100 ms. A late duplicate arrives during
recovery, and a final request is stopped with its reply ready at the
deadline. The expected trace requires the known serial value to survive
both failures and requires a fresh command edge after RUN.

```sh
dir=examples/compiler_reliability/modbus_replay
./m200c check "$dir/adapter_poller.cpp" \
  --trace "$dir/adapter_trace.json" --expect "$dir/adapter_expected.json" \
  --modbus-script "$dir/adapter_modbus.json" --compare-unoptimized
```

The two-link fixture uses the local SDK and IL routes. The single-link
rebind regression also compares the exported and reimported SMBP using the
existing serial template.

## Serial timeout and Ethernet completion on the same TM3 scan

The ten-scan replay starts the serial read at 1 ms and the Ethernet read
at 2 ms. Each adapter issues token 1. At 101 ms, the serial transaction
reaches its 100 ms deadline and is canceled with a response ready.
The Ethernet transaction polls at 99 ms and writes its response to
`%MW110`. The serial fault latches the inhibit, so the TM3 outputs and
their on-board mirror clear in that same scan.

The next two scans share the clock at 102 ms. Releasing serial START
clears the block error while the inhibit stays latched. Pressing START again
starts a serial exchange on the replacement adapter. Retired replies
on either adapter leave the outstanding exchange and its receive word
intact. On scan 9, the fresh serial reply clears the inhibit and
publishes its expansion word with Ethernet DONE still held. The literal
trace verifies both receive words, the entire process image, request starts,
transport events and retired reply origins.

```sh
dir=examples/compiler_reliability/modbus_replay
out=output/compiler-reliability/tm3-dual-deadline
mkdir -p "$out"
python3 "$dir/make_tm3_retry_template.py" "$out/template.smbp" --ethernet
./m200c check "$dir/tm3_dual_deadline.cpp" --template "$out/template.smbp" \
  --trace "$dir/tm3_dual_deadline_trace.json" --expect "$dir/tm3_dual_deadline_expected.json" \
  --modbus-script "$dir/tm3_dual_deadline_modbus.json" --compare-unoptimized --compare-unshared
```

The composed template configures remote index 1 for the local scripted
peer. The regression lets Ethernet DONE bypass the inhibit and reproduces
the first mismatch on scan 5 at `%Q0.0` with both transport callbacks intact.

## Application freshness deadline

The `tm3_freshness` case arms a 50 ms watchdog when a serial reply publishes
the TM3 image. A fresh reply at 49 ms renews it. A valid reply at the next
deadline updates the receive word while the watchdog clears the expansion
and CPU mirror on that scan. A held ACK leaves the inhibit set through START
release. An idle ACK followed by a fresh response restores the image.
Use the serial template from `make_tm3_retry_template.py` with
`tm3_freshness.cpp` and its matching trace, expected image, and Modbus script.
The regression replays the first incorrect output at scan 12 when the fresh
response is allowed to override expiry.

These tests exercise the local VM and native SDK with scripted PDUs. The
local lifecycle leaves RAM in place. Physical retention, serial behavior
and output fallback require separate observations on the controller.

[Modbus application protocol, §6.2](https://www.modbus.org/docs/Modbus_Application_Protocol_V1_1b3.pdf) ·
[Schneider communication function-block guide](https://www.se.com/be/en/download/document/EIO0000003289/)
