"""Export the handwritten sorter reference into the official TM200 template."""

import argparse
import json
from pathlib import Path
import sys


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT))

from m200.model import Program  # noqa: E402
from m200.project import write_project  # noqa: E402


TEMPLATE = ROOT / "tests/fixtures/official_tm200ce40t_timer_10ms.smbp"


def export_reference(destination):
    source = json.loads((HERE / "sorter_reference.json").read_text())
    return write_project(Program.from_dict(source), TEMPLATE, destination)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    export_reference(parser.parse_args().output)
