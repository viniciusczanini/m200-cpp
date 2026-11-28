"""Export a direct IL reference that can inject an indeterminate TOF preset."""

import argparse
from pathlib import Path

from m200.model import Program, Timer
from m200.project import write_project


def reference_program():
    return Program([
        ["LD %I0.3", "[%TM0.P:=1 / 0]"],
        ["LD %I0.4", "[%TM0.P:=3]"],
        ["LDN %I0.2", "JMPC %L0"],
        ["BLK %TM0", "LD %I0.0", "IN", "END_BLK"],
        ["%L0:", "LD 1", "[%MW70:=%TM0.V]"],
        ["LD %TM0.Q", "ST %Q0.0"],
    ], {0: Timer("TOF", 30, 10)})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("template", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    write_project(reference_program(), args.template, args.destination)
