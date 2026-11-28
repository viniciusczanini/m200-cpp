"""Native C++ execution is an independent reference, never a PLC certification."""

import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from .frontend import SDK
from .modbus_replay import DISCARD_REASONS, native_header
from .model import Program, ScanFailure, fail
from .timer_lifecycle import RETAINED_POWER_RETURN, TRACE_EVENT_CODES, first_retained_power_return_scan


NUMERIC_STATUS_READS = {
    "%S17": "plc::system(17)",
    "%S18": "plc::system(18)",
    "%S20": "plc::system(20)",
    "%SW17": "plc::detail::float_status",
}
NATIVE_CLANG_OPTIONS = ("-std=c++17", "-O0", "-I", str(SDK))


def native_source_prelude(source):
    if '"' in str(source) or "\n" in str(source):
        fail("unsupported source path")
    return """#include <cstdio>
namespace _M200NativeHarness {
extern "C" int getchar(void);
extern "C" int putchar(int);
extern "C" int printf(const char*, ...);
bool read_unsigned(unsigned& value){
  int c;
  do{c=getchar();if(c<0)return false;}while(c<=32);
  value=0;
  do{if(c<'0'||c>'9')return false;value=value*10+(unsigned)(c-'0');c=getchar();}while(c>32);
  return true;
}
}
#define PLC_NATIVE
#include "%s"
""" % source


@dataclass
class NativeTrace:
    scans: list
    requests_by_scan: list
    transport_by_scan: list
    discards_by_scan: list
    indeterminate_words_by_scan: dict = field(default_factory=dict)


class NativeScanFailure(ScanFailure):
    """Preserve the completed observations preceding an execution failure."""

    def __init__(self, trace, message, *, returncode=None):
        super().__init__(len(trace.scans) + 1, message)
        self.trace = trace
        self.returncode = returncode


def run_native(source, frames, *, tm3dq16t=False):
    return [outputs for outputs, _ in observe_native(source, frames, tm3dq16t=tm3dq16t)]


def _run_initialization(config, output_count):
    if config is None:
        return "", ""
    captures = []
    restore = []
    for channel in config["outputs"]:
        if type(channel) is not int or not 0 <= channel < output_count:
            fail("invalid native RUN initialization channel")
        restore.append(f"        plc::output({channel}, false);")
    for index, (name, kind) in enumerate(config["objects"].items()):
        if kind == "variable":
            # Capture the original C++ initializer, including each array entry,
            # instead of using values from emitted IL or the storage allocator.
            slot = f"source_startup_{index}"
            captures.append(f"  unsigned char {slot}[sizeof(::{name})];")
            captures.append(f"  __builtin_memcpy({slot}, &::{name}, sizeof({slot}));")
            restore.append(f"        __builtin_memcpy(&::{name}, {slot}, sizeof({slot}));")
        elif kind == "clock_phase":
            restore.append(f"        ::{name}.reset_run_phase();")
        elif kind == "edge_history":
            restore.append(f"        ::{name}.old = false;")
        else:
            fail("invalid native RUN initialization object")
    return "\n".join(captures), "\n".join(restore)


def observe_native(source, frames, *, tm3dq16t=False, watch_words=(), modbus_replay=None,
                   source_run_initialization=None):
    """Return output bits and watched signed memory words after each frame."""
    return observe_native_trace(
        source, frames, tm3dq16t=tm3dq16t, watch_words=watch_words, modbus_replay=modbus_replay,
        source_run_initialization=source_run_initialization,
    ).scans


def observe_native_trace(source, frames, *, tm3dq16t=False, watch_words=(), watch_status=(), modbus_replay=None,
                         source_run_initialization=None):
    """Return completed scans and observable events from the native adapter."""
    watch_words = tuple(watch_words)
    if any(type(word) is not int or not 0 <= word < 8000 for word in watch_words):
        fail("watched word address must be in 0..7999")
    watch_status = tuple(watch_status)
    if any(address not in NUMERIC_STATUS_READS for address in watch_status):
        fail("unsupported native numeric status observation")
    status_probes = "\n".join(
        f'    _M200NativeHarness::printf(" %u",static_cast<unsigned>({NUMERIC_STATUS_READS[address]}));'
        for address in watch_status
    )
    output_count = Program(tm3dq16t=tm3dq16t).output_count
    retained_power_model = bool(first_retained_power_return_scan(frames))
    capture, restore = _run_initialization(source_run_initialization, output_count)
    compiler = os.environ.get("M200_CLANG") or shutil.which("clang++")
    if not compiler:
        fail("clang++ not found")
    source = Path(source).resolve()
    prelude = native_source_prelude(source)
    with tempfile.TemporaryDirectory(prefix="m200-native-") as d:
        root = Path(d)
        harness = root / "harness.cpp"
        binary = root / "reference"
        replay_include = ""
        if modbus_replay is not None:
            (root / "modbus-replay.hpp").write_text(native_header(modbus_replay))
            replay_include = '#define M200_LOCAL_MODBUS_REPLAY\n#include "modbus-replay.hpp"'
        harness.write_text(
            prelude + """%s
int main(){
  plc::detail::output_count=%d;
  if (%s) plc::detail::enable_warm_start_model();
  constexpr unsigned retained_power_event=%d;
#ifdef M200_LOCAL_MODBUS_REPLAY
  _M200ModbusReplay::install();
#endif
  constexpr int watched_words[]={%s};
  constexpr int watched_count=%d;
%s
  unsigned dt; unsigned value; unsigned event;
  while(_M200NativeHarness::read_unsigned(dt)){
    if(!_M200NativeHarness::read_unsigned(event))return 2;
    for(int i=0;i<24;++i){if(!_M200NativeHarness::read_unsigned(value))return 2;plc::detail::inputs[i]=value!=0;}
#ifdef M200_LOCAL_MODBUS_REPLAY
    _M200ModbusReplay::before_scan(plc::detail::now_ms);
#endif
    if(event==retained_power_event){
      plc::detail::retained_power_return();
    }else if(event){
      using Event=plc::detail::TimerEvent;
      const Event events[]={Event::stop,Event::run,Event::power_off,Event::warm_restart,Event::cold_restart};
      if(event>5)return 2;
      plc::detail::timer_event(events[event-1]);
    }
    if(plc::detail::timer_running){
      plc::detail::begin_scan();
      if(plc::detail::first_scan){
%s
      }
      scan();plc::detail::complete_scan();
    }
    plc::detail::timer_advance_time(dt);
    for(int i=0;i<plc::detail::output_count;++i)_M200NativeHarness::putchar(plc::detail::outputs[i]?'1':'0');
    for(int i=0;i<watched_count;++i){
      int word=watched_words[i];
      if(unsigned unknown=plc::detail::indeterminate_words[word])
        _M200NativeHarness::printf(" ?%%u:%%u",static_cast<unsigned>(plc::detail::words[word]),unknown);
      else _M200NativeHarness::printf(" %%d",static_cast<int>(plc::read_word(word)));
    }
%s
#ifdef M200_LOCAL_MODBUS_REPLAY
    _M200ModbusReplay::report_scan_events();
#endif
    _M200NativeHarness::putchar('\\n');
    std::fflush(stdout);
  }
#ifdef M200_LOCAL_MODBUS_REPLAY
  _M200ModbusReplay::finish();
#endif
}
"""
            % (replay_include, output_count, "true" if retained_power_model else "false",
               TRACE_EVENT_CODES[RETAINED_POWER_RETURN], ",".join(map(str, watch_words or (0,))),
               len(watch_words), capture, restore, status_probes)
        )
        result = subprocess.run(
            [
                compiler,
                *NATIVE_CLANG_OPTIONS,
                str(harness),
                "-o",
                str(binary),
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
        if result.returncode:
            fail("native reference compile failed:\n" + result.stderr)
        rows = []
        for frame in frames:
            dt = frame.get("dt_ms", 10)
            inputs = frame.get("inputs", {})
            if type(dt) is not int or not 0 <= dt <= 3600000:
                fail("invalid dt_ms")
            event = frame.get("timer_event")
            if "timer_event" in frame and (type(event) is not str or event not in TRACE_EVENT_CODES):
                fail("invalid timer lifecycle trace event")
            rows.append(
                " ".join(
                    [str(dt), str(TRACE_EVENT_CODES.get(event, 0))]
                    + [
                        "1" if inputs.get(i, inputs.get(str(i), False)) else "0"
                        for i in range(24)
                    ]
                )
            )
        result = subprocess.run(
            [str(binary)],
            input="\n".join(rows) + "\n",
            capture_output=True,
            text=True,
            timeout=30,
        )
        values = result.stdout.splitlines()
        if len(values) > len(frames) or (not result.returncode and len(values) != len(frames)):
            fail("invalid native output")
        observed, requests_by_scan, transport_by_scan, discards_by_scan = [], [], [], []
        indeterminate_words_by_scan = {}
        word_end = 1 + len(watch_words)
        observation_end = word_end + len(watch_status)
        native_link_names = {"1": "SL1", "2": "ETH1"}
        observed_deliveries = {"B": "broadcast completed", "E": "transport error delivered", "R": "reply delivered"}
        for scan, row in enumerate(values, 1):
            fields = row.split()
            if (
                len(fields) < observation_end
                or (modbus_replay is None and len(fields) != observation_end)
                or len(fields[0]) != output_count
                or set(fields[0]) - {"0", "1"}
            ):
                fail("invalid native output")
            words = []
            for word, field in zip(watch_words, fields[1:word_end]):
                try:
                    if not field.startswith("?"):
                        words.append(int(field))
                        continue
                    raw, unknown = map(int, field[1:].split(":"))
                except ValueError:
                    fail("invalid native word observation")
                if not 0 <= raw <= 65535 or not 1 <= unknown <= 65535:
                    fail("invalid native indeterminate word observation")
                indeterminate_words_by_scan.setdefault(scan, {})[word] = (raw, unknown)
                words.append(None)
            for address, field in zip(watch_status, fields[word_end:observation_end]):
                if address == "%SW17" and field.isascii() and field.isdecimal() and len(field) <= 5:
                    value = int(field)
                    if value <= 65535:
                        words.append(value)
                        continue
                elif address != "%SW17" and field in ("0", "1"):
                    words.append(field == "1")
                    continue
                fail("invalid native numeric status observation")
            observed.append(([bit == "1" for bit in fields[0]], words))
            if modbus_replay is not None:
                targets, events, discards = [], [], []
                for field in fields[observation_end:]:
                    try:
                        kind, *parts = field.split(":")
                        if kind == "X":
                            transaction, reply, reason = parts
                            discards.append((int(transaction), int(reply), DISCARD_REASONS[reason]))
                            continue
                        if kind in observed_deliveries:
                            transaction, origin, reply = map(int, parts)
                            events.append((transaction, observed_deliveries[kind], (origin, reply)))
                            continue
                        number, = map(int, parts)
                        if kind == "C":
                            events.append((number, "cancel", None))
                        else:
                            targets.append((native_link_names[kind], number))
                    except (KeyError, ValueError):
                        fail("invalid native Modbus trace event")
                requests_by_scan.append(targets)
                transport_by_scan.append(events)
                discards_by_scan.append(discards)
        trace = NativeTrace(observed, requests_by_scan, transport_by_scan, discards_by_scan,
                            indeterminate_words_by_scan)
        if result.returncode:
            scan = len(observed) + 1
            detail = result.stderr.strip() if modbus_replay is not None else ""
            failure = f"native reference execution failed at scan {scan} (exit {result.returncode})"
            raise NativeScanFailure(trace, f"{failure}: {detail}" if detail else failure,
                                    returncode=result.returncode)
        return trace
