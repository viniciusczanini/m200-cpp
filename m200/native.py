"""Native C++ execution is an independent reference, never a PLC certification."""

import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from .frontend import SDK
from .model import Program, fail
from .timer_lifecycle import EVENT_CODES


def run_native(source, frames, *, tm3dq16t=False):
    output_count = Program(tm3dq16t=tm3dq16t).output_count
    compiler = os.environ.get("M200_CLANG") or shutil.which("clang++")
    if not compiler:
        fail("clang++ not found")
    source = Path(source).resolve()
    if '"' in str(source) or "\n" in str(source):
        fail("unsupported source path")
    with tempfile.TemporaryDirectory(prefix="m200-native-") as d:
        root = Path(d)
        harness = root / "harness.cpp"
        binary = root / "reference"
        harness.write_text(
            """namespace _M200NativeHarness {
extern "C" int getchar(void);
extern "C" int putchar(int);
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
int main(){
  plc::detail::output_count=%d;
  unsigned dt; unsigned value; unsigned event;
  while(_M200NativeHarness::read_unsigned(dt)){
    if(!_M200NativeHarness::read_unsigned(event))return 2;
    for(int i=0;i<24;++i){if(!_M200NativeHarness::read_unsigned(value))return 2;plc::detail::inputs[i]=value!=0;}
    if(event){
      using Event=plc::detail::TimerEvent;
      const Event events[]={Event::stop,Event::run,Event::power_off,Event::warm_restart,Event::cold_restart};
      if(event>5)return 2;
      plc::detail::timer_event(events[event-1]);
    }
    if(plc::detail::timer_running){
      plc::detail::begin_scan();scan();plc::detail::first_scan=false;
    }
    for(int i=0;i<plc::detail::output_count;++i)_M200NativeHarness::putchar(plc::detail::outputs[i]?'1':'0');
    _M200NativeHarness::putchar('\\n');
    plc::detail::timer_advance_time(dt);
  }
}
"""
            % (str(source), output_count)
        )
        result = subprocess.run(
            [
                compiler,
                "-std=c++17",
                "-O0",
                "-I",
                str(SDK),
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
            if "timer_event" in frame and (type(event) is not str or event not in EVENT_CODES):
                fail("invalid timer lifecycle trace event")
            rows.append(
                " ".join(
                    [str(dt), str(EVENT_CODES.get(event, 0))]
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
        if result.returncode:
            fail("native reference execution failed")
        values = result.stdout.splitlines()
        if len(values) != len(frames) or any(
            len(v) != output_count or set(v) - {"0", "1"} for v in values
        ):
            fail("invalid native output")
        return [[x == "1" for x in v] for v in values]
