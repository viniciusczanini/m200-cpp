"""Export the handwritten feedback supervisor using the TM200 timer template."""

import argparse
import json
from pathlib import Path
import sys


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path.insert(0, str(ROOT))

from m200.model import Program  # noqa: E402
from m200.project import write_project  # noqa: E402


TEMPLATE = ROOT / "tests/fixtures/official_tm200ce40t_timer_10ms.smbp"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    source = json.loads((HERE / "feedback_reference.json").read_text())
    write_project(Program.from_dict(source), TEMPLATE, parser.parse_args().output)
