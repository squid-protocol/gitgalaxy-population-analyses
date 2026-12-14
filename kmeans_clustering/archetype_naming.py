"""Stable, saved names for every archetype level (function, file DNA, composition file, repo).

Why this exists: k-means cluster ids are arbitrary on every fit, and until now each trainer
either hardcoded placeholder names (``file_cluster_<i>``), re-ran a rule namer that produced
``Large Core Modules (2)``-style duplicates, or relied on a one-off hand relabel that was never
saved. Each level also read the level below's labels from a different taxonomy generation, so the
names stopped chaining (gitgalaxy#4111). This module is the one place names come from:

* ``archetype_taxonomy.json`` (next to this file) is the saved registry: per level, every
  archetype's name, a plain definition, its corpus share and its centroid in a named feature space.
* ``carry_names`` matches a fresh fit's centroids to the registry's (Hungarian assignment over the
  features both share), so a retrain keeps the names people already know. A cluster whose best match
  is far away is left unnamed, for the level's own namer to name.
* ``make_unique`` replaces ``(2)`` suffixes: twins get a qualifier from the feature that separates
  them most (e.g. ``Hub`` vs ``Leaf`` on pagerank).

To rename an archetype, edit its ``name`` (and ``definition``) in ``archetype_taxonomy.json`` and
re-run the trainer/freeze: the carry step hands the new name to the matching centroid.
"""
from __future__ import annotations

import datetime
import json
from pathlib import Path

import numpy as np

TAXONOMY_PATH = Path(__file__).resolve().parent / "archetype_taxonomy.json"

# signal_key -> recorded db column: a copy of the engine's record_keeper.SHORT_KEY_MAP (offline tool,
# so a copy rather than an import). Its inverse is each brain's DNA_SOURCES. ``feature_flags`` is
# retired (gitgalaxy#4114) and deliberately absent, so no brain can grow a feature for it.
SIGNAL_COLUMN_MAP = {
    # signal_key -> recorded db column (mirror of record_keeper.SHORT_KEY_MAP)
    "branch": "struct_branch", "structural_boundaries": "struct_linear", "args": "struct_args",
    "func_start": "struct_func_start", "class_start": "struct_class_start", "closures": "struct_closures",
    "comprehensions": "struct_comprehensions", "macros": "struct_macros", "decorators": "struct_decorators",
    "generics": "struct_generics", "core_var_decl": "struct_var_decl", "indent_tabs": "struct_tabs",
    "indent_spaces": "struct_spaces", "design_camel_case": "struct_camel_case",
    "design_snake_case": "struct_snake_case", "design_pascal_case": "struct_pascal_case",
    "design_upper_case": "struct_upper_case", "design_short_vars": "struct_short_vars",
    "design_long_vars": "struct_long_vars", "state_mutation": "state_flux",
    "high_risk_execution": "state_danger", "dead_code": "state_graveyard",
    "safety_bypasses": "state_safety_neg", "unreferenced_by_name": "state_unreferenced",
    "duplicate_logic": "state_slop_duplicates", "planned_debt": "state_planned_debt",
    "fragile_debt": "state_fragile_debt", "panics_and_aborts": "state_bailout_hits",
    "thread_sleeps": "state_halt_hits", "reflection_metaprogramming": "state_heat_triggers",
    "pointers": "state_pointers", "memory_alloc": "state_memory_alloc", "explicit_casts": "state_cast_hits",
    "debug_prints": "state_print_hits", "io": "arch_io", "api": "arch_api", "concurrency": "arch_concurrency",
    "import": "arch_import", "ui_framework": "arch_ui_framework", "globals": "arch_globals",
    "ipc_rpc_bridges": "arch_ipc", "ssr_boundaries": "arch_ssr_boundaries", "events": "arch_events",
    "scientific": "arch_scientific", "dependency_injection": "arch_dependency_injection",
    "hardware_bridge": "arch_hardware", "cryptography": "arch_crypto",
    "serialization_parsing": "arch_serialization", "regex_execution": "arch_regex",
    "time_date_logic": "arch_time", "inline_asm": "arch_inline_asm",
    "safety": "def_safety", "immutability_locks": "def_freeze_hits", "cleanup": "def_cleanup",
    "sync_locks": "def_sync_locks", "test": "def_test", "test_skip": "def_test_skip", "doc": "def_doc",
    "listeners": "def_listeners", "encapsulation": "def_encapsulation", "auth_middleware": "def_auth",
    "telemetry": "def_telemetry", "ownership": "def_ownership", "spec_exposure": "def_spec_exposure",
}
COLUMN_SIGNAL_MAP = {col: sig for sig, col in SIGNAL_COLUMN_MAP.items()}
RETIRED_COLUMNS = {"arch_feature_flags"}

LEVELS = ("function", "file", "composition_file", "composition_repo")

# A carried name is kept only when its match is no worse than this multiple of the median match
# cost of the fit (relative, so it works in any feature scale).
CARRY_COST_FACTOR = 2.5


def load_taxonomy(path: Path = TAXONOMY_PATH) -> dict:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"levels": {}}


def save_level(level: str, archetypes: list[dict], meta: dict | None = None, path: Path = TAXONOMY_PATH) -> None:
    """Replace one level's entry in the registry (other levels are kept)."""
    assert level in LEVELS, level
    tax = load_taxonomy(path)
    tax.setdefault("levels", {})[level] = {
        "updated_at": datetime.datetime.now(datetime.UTC).replace(microsecond=0).isoformat(),
        **(meta or {}),
        "archetypes": archetypes,
    }
    Path(path).write_text(json.dumps(tax, indent=1, sort_keys=False) + "\n", encoding="utf-8")


def registry_centroids(level: str, path: Path = TAXONOMY_PATH) -> tuple[list[str], list[dict]]:
    """(names, centroid dicts {feature: value}) saved for a level, or ([], [])."""
    lvl = load_taxonomy(path).get("levels", {}).get(level) or {}
    arch = [a for a in lvl.get("archetypes", []) if a.get("centroid")]
    return [a["name"] for a in arch], [a["centroid"] for a in arch]


def carry_names(
    new_centroids: list[dict],
    prev_names: list[str],
    prev_centroids: list[dict],
    scale: dict | None = None,
    cost_factor: float = CARRY_COST_FACTOR,
) -> list[str | None]:
    """Hungarian-match new centroids to saved ones over the features both define.

    ``new_centroids``/``prev_centroids`` are ``{feature: value}`` dicts in the same (raw) units.
    ``scale`` optionally divides each feature (e.g. the new fit's IQR) so no single feature's units
    dominate. Returns one name (or None when unmatched / too far) per new centroid.
    """
    from scipy.optimize import linear_sum_assignment

    out: list[str | None] = [None] * len(new_centroids)
    if not new_centroids or not prev_centroids:
        return out
    shared = sorted(set(new_centroids[0]).intersection(*[set(c) for c in new_centroids[1:]]).intersection(
        *[set(c) for c in prev_centroids]))
    if not shared:
        return out
    s = np.array([float((scale or {}).get(f, 1.0) or 1.0) for f in shared])
    N = np.array([[float(c[f]) for f in shared] for c in new_centroids]) / s
    P = np.array([[float(c[f]) for f in shared] for c in prev_centroids]) / s
    cost = np.linalg.norm(N[:, None, :] - P[None, :, :], axis=2)
    rows, cols = linear_sum_assignment(cost)
    matched = cost[rows, cols]
    limit = float(np.median(matched)) * cost_factor if len(matched) else 0.0
    for r, c in zip(rows, cols):
        if cost[r, c] <= limit:
            out[r] = prev_names[c]
    return out


def make_unique(names: list[str], profiles: list[dict], qualifiers: dict[str, tuple[str, str]]) -> list[str]:
    """Give duplicate names a distinguishing qualifier instead of a ``(2)`` suffix.

    ``profiles[i]`` maps feature -> value for cluster i; ``qualifiers`` maps a feature to its
    (low_word, high_word). Within each group of twins the feature with the widest spread (relative to
    its range across ALL clusters) is used: the highest member gets the high word, the lowest the low
    word, middles get both features' next-best split. Falls back to ordinal words only if no qualifier
    separates them.
    """
    names = list(names)
    feats = [f for f in qualifiers if all(f in p for p in profiles)]
    if not feats:
        return _ordinal_fallback(names)
    allv = {f: np.array([float(p[f]) for p in profiles]) for f in feats}
    rng = {f: (float(allv[f].max() - allv[f].min()) or 1.0) for f in feats}
    for _ in range(3):  # a qualified name can itself collide; repeat a few times
        groups: dict[str, list[int]] = {}
        for i, n in enumerate(names):
            groups.setdefault(n, []).append(i)
        dup = {n: ix for n, ix in groups.items() if len(ix) > 1}
        if not dup:
            return names
        for base, ix in dup.items():
            ranked = sorted(feats, key=lambda f: -(np.ptp(allv[f][ix]) / rng[f]))
            used_words: set[str] = set()
            for f in ranked:
                vals = allv[f][ix]
                lo_w, hi_w = qualifiers[f]
                order = np.argsort(vals)
                if len(ix) == 2:
                    assign = {ix[order[0]]: lo_w, ix[order[1]]: hi_w}
                else:
                    assign = {ix[order[0]]: lo_w, ix[order[-1]]: hi_w}
                for i, w in assign.items():
                    if w in used_words:
                        continue
                    names[i] = f"{w} {base}"
                    used_words.add(w)
                ix = [i for i in ix if names[i] == base]
                if len(ix) <= 1:
                    break
    return _ordinal_fallback(names)


def _ordinal_fallback(names: list[str]) -> list[str]:
    words = ["Primary", "Secondary", "Tertiary", "Quaternary", "Quinary"]
    seen: dict[str, int] = {}
    out = []
    for n in names:
        k = seen.get(n, 0)
        seen[n] = k + 1
        out.append(n if k == 0 else f"{n} — {words[min(k, len(words) - 1)]}")
    return out


def assert_names_ok(level: str, names: list[str]) -> None:
    """A brain must never ship placeholder or suffixed names, or duplicates."""
    import re

    bad = [n for n in names if re.fullmatch(r"(fxn|file)_cluster_\d+", str(n)) or re.search(r"\(\d+\)$", str(n))]
    if bad:
        raise SystemExit(f"{level}: placeholder/suffixed archetype names would ship: {bad}")
    if len(set(names)) != len(names):
        raise SystemExit(f"{level}: duplicate archetype names: {names}")


def write_markdown(path: Path | None = None, tax_path: Path = TAXONOMY_PATH) -> Path:
    """Render the registry as a readable table per level (kmeans_clustering/ARCHETYPE_TAXONOMY.md)."""
    path = Path(path or Path(tax_path).with_name("ARCHETYPE_TAXONOMY.md"))
    tax = load_taxonomy(tax_path)
    titles = {"function": "Function archetypes", "file": "File archetypes (DNA model: `file_archetype`)",
              "composition_file": "File composition archetypes (`composition_file_archetype`)",
              "composition_repo": "Repository archetypes (`repo_composition_archetype`)"}
    out = ["# Archetype taxonomy", "",
           ("Generated from `archetype_taxonomy.json` by the trainers; do not edit this file. To rename an "
            "archetype, edit its `name`/`definition` in the JSON and re-run the trainer or freeze (names are "
            "carried to the matching centroid)."), ""]
    for level in LEVELS:
        lv = tax.get("levels", {}).get(level)
        if not lv:
            continue
        out += [f"## {titles[level]}", "", f"_updated {lv.get('updated_at', '?')}, k={lv.get('k', '?')}_", "",
                "| Archetype | Share | Definition |", "|---|---:|---|"]
        for a in sorted(lv["archetypes"], key=lambda a: -(a.get("share") or 0)):
            share = "bucket" if a.get("bucket") else f"{(a.get('share') or 0) * 100:.1f}%"
            ex = f" (e.g. {', '.join(a['examples'][:4])})" if a.get("examples") else ""
            out.append(f"| {a['name']} | {share} | {a.get('definition', '')}{ex} |")
        out.append("")
    path.write_text("\n".join(out), encoding="utf-8")
    return path
