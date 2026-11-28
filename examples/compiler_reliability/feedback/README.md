# Feedback supervision regression

The virtual actuator combines two 20 ms feedback debounce timers, a 50 ms
command/feedback disagreement timer, rising-edge operator commands, and a
latched fault. The timers use a 10 ms base in the TM200 profile.
[feedback_reference.json](feedback_reference.json) contains independently written
IL rungs for comparison with [feedback.cpp](feedback.cpp).

| Address | Meaning |
| --- | --- |
| `%I0.0` | START on a rising edge |
| `%I0.1` | STOP while held |
| `%I0.2` | Acknowledge a fault on a rising edge |
| `%I0.3` | Raw actuator feedback |
| `%Q0.0` | Accepted actuator command |
| `%Q0.1` | Debounced feedback |
| `%Q0.2` | Latched fault |
| `%Q0.3` | Timeout observed during the current scan |
| `%MW70`–`%MW72` | High debounce, low debounce, and disagreement timer ticks |
| `%MW73`–`%MW74` | Fault episodes and accepted starts |

Debounced feedback is evaluated before disagreement. Feedback confirmed on the
deadline scan cancels the timeout. A new timeout latches a fault and drops the
command in the same scan, including a simultaneous acknowledgement. A fresh
acknowledgement clears the latch only with the command off and both feedback
signals low. Acknowledging or releasing STOP with START held requires a new
START edge before a command is accepted.

[The literal trace](feedback_trace.json) contains 48 scan boundaries with
[hand-checked expectations](feedback_expected.json). The test also explores
all 256 ordered pairs of the four-bit input image in 1,792 scans. Its independent
Python model derives due times from contiguous condition intervals. The checks
compare the SDK, handwritten IL and generated IL before and after SMBP export,
with frontend optimization enabled and disabled. Deliberate feedback-order
and held-acknowledgement mutations must diverge on their named scan boundaries.

```sh
python3 -m unittest discover -s tests -p test_compiler_feedback.py -v
```

The CLI can use both the literal trace and the independent IL exported to SMBP.

```sh
python3 examples/compiler_reliability/feedback/build_reference.py output/feedback-reference.smbp
python3 -m m200 check examples/compiler_reliability/feedback/feedback.cpp \
  --trace examples/compiler_reliability/feedback/feedback_trace.json \
  --expect examples/compiler_reliability/feedback/feedback_expected.json \
  --reference output/feedback-reference.smbp \
  --compare-unoptimized
```

The results describe local scan behavior at the timestamps in the trace.

The [deadline interruption trace](stop_at_deadline_trace.json) enters STOP
exactly when the 50 ms discrepancy timer would expire. Returning to RUN with
START held leaves the command off. A fresh START can time out, and a subsequent
ACK clears the fault while the held command remains blocked. The
[independent expected values](stop_at_deadline_expected.json) include the
logical output image, timer ticks and both counters.

```sh
dir=examples/compiler_reliability/feedback
./m200c check "$dir/feedback.cpp" \
  --template tests/fixtures/official_tm200ce40t_timer_10ms.smbp \
  --trace "$dir/stop_at_deadline_trace.json" \
  --expect "$dir/stop_at_deadline_expected.json" \
  --compare-unoptimized
```
