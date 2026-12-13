#!/usr/bin/env python3
"""Gate: do the freshly trained brains chain name-to-name, level to level, in the ENGINE's own eyes?

Runs gitgalaxy's ``archetype_parity.structural_problems`` (the same check the engine runs at scan
time and that ``archetype-validation.yml`` reports on #4111) over the four brains this repo produces:

  function          kmeans_clustering/ml_inference_brain_functions_labeled.txt
  file              kmeans_clustering/ml_inference_brain_files.txt
  composition_file  data/file_archetype_brain.json
  composition_repo  data/repo_archetype_brain.json

Exit 1 on any INVALID/DEGRADED/NOTE problem (NOTE = unnamed ``file_cluster_<i>`` labels), so a brain set
whose names do not chain can never be handed to the engine again.

    python tools/check_archetype_tower.py --engine /path/to/gitgalaxy-checkout
"""
import argparse
import ast
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _txt_brain(path: Path) -> dict:
    return ast.literal_eval(path.read_text(encoding="utf-8").split("=", 1)[1].strip())


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--engine", required=True, help="gitgalaxy checkout whose archetype_parity to apply")
    a = ap.parse_args()
    sys.path.insert(0, str(Path(a.engine).resolve()))
    from gitgalaxy.metrics import archetype_parity

    brains = {
        "function": _txt_brain(ROOT / "kmeans_clustering" / "ml_inference_brain_functions_labeled.txt"),
        "file": _txt_brain(ROOT / "kmeans_clustering" / "ml_inference_brain_files.txt"),
        "composition_file": json.loads((ROOT / "data" / "file_archetype_brain.json").read_text()),
        "composition_repo": json.loads((ROOT / "data" / "repo_archetype_brain.json").read_text()),
    }
    problems = archetype_parity.structural_problems(brains)
    bad = 0
    for level in archetype_parity.LEVELS:
        names = archetype_parity._labels(level, brains[level])
        found = problems.get(level) or []
        state = "OK" if not found else ", ".join(sorted({s for s, _ in found}))
        print(f"{level:<17} {len(names):>3} labels  {state}")
        for sev, msg in found:
            print(f"    {sev}: {msg}")
        bad += len(found)
    fd = brains["file"]
    dims = {len(fd["FEATURE_NAMES"]), len(fd["SCALER_MEDIANS"]), len(fd["FEATURE_WEIGHTS"]),
            *[len(c) for k, v in fd.items() if k.startswith("ARCHETYPES_K") for c in v.values()]}
    if len(dims) != 1:
        print(f"file brain dimensions disagree: {sorted(dims)}")
        bad += 1
    print("PASS: every level chains" if not bad else f"FAIL: {bad} problem(s)")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
