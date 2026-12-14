#!/usr/bin/env python3
"""Bake this repo's trained brains into a gitgalaxy checkout (the train-archetypes "pump" step).

Writes, in the engine checkout given by --engine:
  gitgalaxy/standards/analysis_lens.py
      GENERAL_FUNCTION_INFERENCE_MODEL  <- kmeans_clustering/ml_inference_brain_functions_labeled.txt
      GENERAL_FILE_INFERENCE_MODEL      <- kmeans_clustering/ml_inference_brain_files.txt
      FUNCTION_ARCHETYPE_DEFINITIONS    <- the function level of kmeans_clustering/archetype_taxonomy.json
  gitgalaxy/standards/archetype_brains/{file,repo}_archetype_brain.json <- data/

Then prints the composition brains' feature-contract shas, which the engine pins in
tests/core_engine/test_archetype_parity.py::EXPECTED_CONTRACT_SHA. Those pins are NOT edited here on
purpose: a contract change needs a deliberate engine review (see that test's comment).

Run tools/check_archetype_tower.py first; this script refuses to bake a tower that does not chain.
"""
import argparse
import ast
import json
import pprint
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _txt_brain(path: Path) -> dict:
    return ast.literal_eval(path.read_text(encoding="utf-8").split("=", 1)[1].strip())


def _literal_span(src: str, const: str) -> tuple[int, int]:
    """(start, end) of the dict literal assigned to ``const`` at module level."""
    i = src.index(f"\n{const} = ") + 1
    j = src.index("{", i)
    depth, k, in_str, q = 0, j, False, ""
    while k < len(src):
        ch = src[k]
        if in_str:
            if ch == "\\":
                k += 2
                continue
            if ch == q:
                in_str = False
        elif ch in "'\"":
            in_str, q = True, ch
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return j, k + 1
        k += 1
    raise ValueError(f"unterminated literal for {const}")


def _replace(src: str, const: str, value) -> str:
    a, b = _literal_span(src, const)
    return src[:a] + pprint.pformat(value, width=118, sort_dicts=False) + src[b:]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--engine", required=True)
    args = ap.parse_args()
    eng = Path(args.engine).resolve()

    gate = subprocess.run([sys.executable, str(ROOT / "tools" / "check_archetype_tower.py"), "--engine", str(eng)], check=False)
    if gate.returncode:
        print("refusing to bake: the tower gate failed")
        return 1

    fn = _txt_brain(ROOT / "kmeans_clustering" / "ml_inference_brain_functions_labeled.txt")
    fl = _txt_brain(ROOT / "kmeans_clustering" / "ml_inference_brain_files.txt")
    tax = json.loads((ROOT / "kmeans_clustering" / "archetype_taxonomy.json").read_text(encoding="utf-8"))
    defs = {a["name"]: a["definition"] for a in tax["levels"]["function"]["archetypes"]}
    defs["Unclassified"] = "no dominant structural signature (too small or ambiguous)"

    lens = eng / "gitgalaxy" / "standards" / "analysis_lens.py"
    src = lens.read_text(encoding="utf-8")
    src = _replace(src, "GENERAL_FUNCTION_INFERENCE_MODEL", fn)
    src = _replace(src, "GENERAL_FILE_INFERENCE_MODEL", fl)
    src = _replace(src, "FUNCTION_ARCHETYPE_DEFINITIONS", defs)
    lens.write_text(src, encoding="utf-8")

    dst = eng / "gitgalaxy" / "standards" / "archetype_brains"
    for name in ("file_archetype_brain.json", "repo_archetype_brain.json"):
        shutil.copyfile(ROOT / "data" / name, dst / name)

    sys.path.insert(0, str(eng))
    from gitgalaxy.metrics import archetype_parity

    for level, name in (("file", "file_archetype_brain.json"), ("repo", "repo_archetype_brain.json")):
        b = json.loads((dst / name).read_text(encoding="utf-8"))
        print(f"{level} feature_contract_sha = {archetype_parity.feature_contract_sha(b, level)}  "
              f"(baked provenance: {b['provenance']['feature_contract_sha']})")
    print(f"baked into {eng}. Next: ruff format analysis_lens.py, update EXPECTED_CONTRACT_SHA after review, "
          "run the archetype + core_engine tests, re-bless goldens, rebaseline archetype drift.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
