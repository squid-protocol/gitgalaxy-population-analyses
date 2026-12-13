#!/usr/bin/env bash
# Retrain the whole archetype tower, bottom up, so every level reads the labels the level below
# actually emits (gitgalaxy#4111). Order matters:
#   1. function k-means  -> names carried from kmeans_clustering/archetype_taxonomy.json
#   2. relabel function_data with that brain, roll the labels up into file_data.func_cluster_ratios
#   3. file DNA k-means  -> named, consumes the roll-up
#   4. freeze composition brains: file (inputs = function names) -> repo (inputs = file brain labels)
#   5. gate with the engine's own archetype_parity.structural_problems
# Usage: tools/retrain_tower.sh <master.db> <gitgalaxy engine checkout> [accuracy] [fn_k] [file_k]
set -euo pipefail
DB=$(realpath "$1"); ENGINE=$(realpath "$2"); ACC=${3:-standard}; FK=${4:-14}; FILEK=${5:-18}
PY=${PY:-/home/joe/venvs/galaxy_venv/bin/python}
HERE=$(cd "$(dirname "$0")/.." && pwd)
ln -sfn "$DB" "$HERE/data/gitgalaxy_master.db"
export GITGALAXY_ENGINE_ROOT="$ENGINE"
cd "$HERE/kmeans_clustering"
"$PY" cluster_functions.py --clusters "$FK" --accuracy "$ACC" --canonical
cd "$HERE"
"$PY" master_db_updater.py --update function_clusters
"$PY" master_db_updater.py --update rollup_function_clusters
cd "$HERE/kmeans_clustering"
"$PY" cluster_files.py --cluster "$FILEK" --accuracy "$ACC" --canonical
cd "$HERE"
"$PY" freeze_archetype_brains.py
"$PY" tools/check_archetype_tower.py --engine "$ENGINE"
