# Pulse expiry and feedback arbitration

This local example drives a 30 ms TP with a fresh START edge. Permission loss
or unsafe feedback immediately drops the command and latches a fault. The TP
continues timing internally. An acknowledgement can clear the fault only
while feedback is healthy, START is released, and the previous pulse has
ended. The first RUN scan samples held inputs as its edge baseline.

The oracle uses a half-open interval for the pulse. It observes the command,
fault, and TP state before and after its update on `%Q0.0`–`%Q0.3`. It also
observes the timer value in `%MW70` and the fault word in `%MW80`. The trace
retains the last output image during STOP under the local host model.

```sh
dir=examples/compiler_reliability/feedback
out=output/compiler-reliability/pulse-arbitration
python3 "$dir/pulse_arbitration.py" "$out"
./m200c check "$dir/pulse_arbitration.cpp" \
  --template tests/fixtures/official_tm200ce40t_timer_10ms.smbp \
  --trace "$out/trace.json" --expect "$out/expected.json" \
  --compare-unoptimized --compare-unshared
```

Add `--matrix` to the generator and select a fresh output directory to run all
384 combinations of boundary time, preceding START/ACK levels, input mask
and STOP/RUN. Changing the ACK branch from `else if` to `if` lets it clear the
new fault when unsafe feedback and ACK arrive together at 30 ms. The short
trace reports the first mismatch at scan 4 on `%Q0.1`.
