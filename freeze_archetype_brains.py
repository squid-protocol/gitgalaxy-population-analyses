#!/usr/bin/env python3
"""
Freeze the FILE and REPO archetype models into portable "brains" the engine can
apply to a single scan deterministically.

The file/repo taxonomies are population-relative (percentile-rank transforms over
the whole corpus). To classify one file/repo at scan time, the engine needs the
frozen corpus reference: the rank-transform QUANTILES per aux feature + the KMeans
centroids + names. This script re-fits the chosen models (Variant B / R-B, seeded)
and writes:
  data/file_archetype_brain.json
  data/repo_archetype_brain.json
It then self-validates: re-classifying the population through the frozen brain must
match the KMeans labels (the frozen quantile mapping is a faithful stand-in for rank).
"""
import os
os.environ["OMP_NUM_THREADS"] = "1"
import sqlite3, json, hashlib, subprocess, datetime
from pathlib import Path
import numpy as np
import pandas as pd
from sklearn.cluster import KMeans
import ast
import sys

SD = Path(__file__).resolve().parent
sys.path.insert(0, str(SD / "kmeans_clustering"))
from archetype_naming import make_unique, assert_names_ok, save_level, write_markdown  # noqa: E402
DB = SD / "data" / "gitgalaxy_master.db"
NQ = 101  # reference quantiles (0..100th percentile)

# Bump when the freeze logic or a brain's feature space changes shape. This is
# the human-readable trainer identity baked into every brain's provenance block;
# the machine-checkable identity is feature_contract_sha (see _contract_sha).
TRAINER_VERSION = "2026.12.1"  # names chain level to level + saved taxonomy (gitgalaxy#4111)


# =====================================================================
# PROVENANCE + FEATURE-CONTRACT PARITY  (#3124 / #3125)
# Every frozen brain carries a `provenance` block recording exactly what
# produced it (corpus, commits, counts, language mix, k) plus a
# `feature_contract_sha` over the ORDERED feature contract. The engine
# (gitgalaxy/metrics/archetype_parity.py) recomputes the same sha from the
# loaded brain with a byte-identical algorithm and warns on mismatch, so a
# refrozen brain whose feature space drifted from the engine is caught before
# it silently reinterprets every classification. Keep the canonicalization
# (sort_keys + compact separators, list order preserved) identical on both
# sides -- it is the whole contract.
# =====================================================================
def _contract_sha(contract: dict) -> str:
    blob = json.dumps(contract, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def _git_head(repo: Path | str | None) -> str:
    if not repo:
        return "unknown"
    try:
        out = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True, timeout=10,
        )
        return out.stdout.strip() or "unknown"
    except Exception:
        return "unknown"


def _sha256_file(path: Path, chunk: int = 8 << 20) -> str:
    try:
        h = hashlib.sha256()
        with open(path, "rb") as fh:
            for block in iter(lambda: fh.read(chunk), b""):
                h.update(block)
        return h.hexdigest()[:12]
    except Exception:
        return "unknown"


def _engine_commit() -> str:
    # Explicit override wins (e.g. CI that knows the engine ref it trained
    # against); otherwise derive from the pinned engine checkout if present.
    return os.environ.get("GITGALAXY_ENGINE_COMMIT") or _git_head(
        os.environ.get("GITGALAXY_ENGINE_ROOT")
    )


def _build_provenance(level: str, contract: dict, count: int, language_mix: dict, k: int) -> dict:
    return {
        "corpus": os.path.basename(os.path.realpath(DB)),
        "corpus_sha256": _sha256_file(Path(os.path.realpath(DB))),
        "trainer_commit": _git_head(SD),
        "trainer_version": TRAINER_VERSION,
        "engine_commit": _engine_commit(),
        "trained_at": datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat(),
        "record_count": int(count),
        "language_mix": language_mix,
        "k": int(k),
        "feature_contract": {"level": level, **contract},
        "feature_contract_sha": _contract_sha({"level": level, **contract}),
    }

# ---- shared ----
def quantile_ref(series):
    return np.percentile(np.asarray(series, float), np.linspace(0, 100, NQ)).tolist()

def rank_via_ref(values, ref):
    # map values -> [0,1] percentile using the frozen reference quantiles
    return np.searchsorted(np.asarray(ref, float), np.asarray(values, float), side="right") / (len(ref) - 1)

def z_params(X, km, names):
    # per-cluster distance mean/std of members to their centroid, so inference can
    # report a fit z-score: z = (distance - mean) / std (how textbook vs hybrid).
    d = np.linalg.norm(X - km.cluster_centers_[km.labels_], axis=1)
    out = {}
    for c in range(km.n_clusters):
        dc = d[km.labels_ == c]
        out[names[c]] = {"mean": round(float(dc.mean()) if len(dc) else 0.0, 5),
                         "std": round(float(max(dc.std(), 1e-6)) if len(dc) else 1.0, 5)}
    return out

# =====================================================================
# FILE BRAIN  (Variant B: 14 stoich + curated structure, k=15)
# =====================================================================
def _function_brain_names():
    """The composition-file inputs ARE the function model's labels, in its cluster order (the order
    master_db_updater writes func_cluster_ratios in). Read them, never hardcode them: a hardcoded list
    went stale at the v2.9.0 retrain and two inputs read 0.0 forever (gitgalaxy#4111)."""
    p = SD / "kmeans_clustering" / "ml_inference_brain_functions_labeled.txt"
    b = ast.literal_eval(p.read_text(encoding="utf-8").split("=", 1)[1].strip())
    return list(b["cluster_names"])

FILE_STOICH = _function_brain_names()
FILE_STOICH_COL = [f"micro_{i}" for i in range(len(FILE_STOICH))]
FILE_STOICH_WEIGHT = 2.5
FILE_NONCODE = ["plaintext","json","markdown","yaml","csv","xml","text","toml","ini","html"]
FILE_MIN_LOC = 8
FILE_AUX = ["log_coding_loc","log_function_count","log_class_count","log_import_count",
            "encapsulation_ratio","doc_ratio","control_flow_ratio","log_pagerank","log_blast_radius"]
# (low word, high word) that split twin file archetypes, by aux feature (centroid percentile ranks).
FILE_QUALIFIERS = {"log_coding_loc": ("Small", "Large"), "log_pagerank": ("Leaf", "Hub"),
                   "log_class_count": ("Procedural", "Class-Based"), "doc_ratio": ("Undocumented", "Documented"),
                   "log_import_count": ("Self-Contained", "Import-Heavy"), "control_flow_ratio": ("Linear", "Branchy"),
                   "log_blast_radius": ("Contained", "High-Impact"), "encapsulation_ratio": ("Open", "Encapsulated")}
FILE_K = 15

def file_aux_frame(df):
    loc = df["coding_loc"].clip(lower=1)
    return pd.DataFrame({
        "log_coding_loc": np.log1p(df["coding_loc"]),
        "log_function_count": np.log1p(df["function_count"]),
        "log_class_count": np.log1p(df["class_count"]),
        "log_import_count": np.log1p(df["import_count"]),
        "encapsulation_ratio": df["encapsulation_ratio"].clip(0, 1),
        "doc_ratio": (df["doc_loc"] / loc).clip(0, 2),
        "control_flow_ratio": df["control_flow_ratio"].clip(0, 5),
        "log_pagerank": np.log1p(df["pagerank_score"].clip(lower=0)),
        "log_blast_radius": np.log1p(df["normalized_blast_radius"].clip(lower=0)),
    })

def file_name_cluster(sub):
    if (~sub["has_funcs"]).mean() > 0.85: return "Declarative / Non-Code"
    sm = sub[FILE_STOICH_COL].mean().to_numpy(); ti = int(np.argmax(sm))
    if sm[ti] >= 0.55: return f"{FILE_STOICH[ti]} Files"
    if sub["function_count"].median() >= 8 or sub["coding_loc"].median() >= 120: return "Large Core Modules"
    return f"{FILE_STOICH[ti]}-Leaning Mixed"

def freeze_file_brain():
    con = sqlite3.connect(DB)
    df = pd.read_sql_query(f"""SELECT id, language, coding_loc, doc_loc, function_count, class_count,
        import_count, encapsulation_ratio, control_flow_ratio, pagerank_score, normalized_blast_radius,
        func_cluster_ratios FROM file_data WHERE coding_loc >= {FILE_MIN_LOC}
        AND language NOT IN ({','.join('?'*len(FILE_NONCODE))})""", con, params=FILE_NONCODE)
    con.close()
    for c in ["coding_loc","doc_loc","function_count","class_count","import_count",
              "encapsulation_ratio","control_flow_ratio","pagerank_score","normalized_blast_radius"]:
        df[c] = pd.to_numeric(df[c], errors="coerce").fillna(0.0)
    K = len(FILE_STOICH)
    def parse(s):
        if not s: return [0.0]*K
        try:
            v=[float(x) for x in str(s).split(",")]; v=(v+[0.0]*K)[:K]; return [x/100 for x in v]
        except Exception: return [0.0]*K
    st = np.array([parse(s) for s in df["func_cluster_ratios"]])
    for i in range(K): df[FILE_STOICH_COL[i]] = st[:, i]
    df["has_funcs"] = df[FILE_STOICH_COL].sum(axis=1) > 0

    aux = file_aux_frame(df)
    aux_ref = {f: quantile_ref(aux[f]) for f in FILE_AUX}
    aux_ranked = np.column_stack([rank_via_ref(aux[f], aux_ref[f]) for f in FILE_AUX])
    stoich = df[FILE_STOICH_COL].to_numpy() * FILE_STOICH_WEIGHT
    X = np.hstack([stoich, aux_ranked])
    km = KMeans(n_clusters=FILE_K, random_state=42, n_init=10, max_iter=500).fit(X)
    df["_c"] = km.labels_
    base = [file_name_cluster(df[df["_c"] == c]) for c in range(FILE_K)]
    declarative = [c for c in range(FILE_K) if base[c] == "Declarative / Non-Code"]
    profiles = [dict(zip(FILE_AUX, km.cluster_centers_[c][len(FILE_STOICH):])) for c in range(FILE_K)]
    uniq = make_unique(base, profiles, FILE_QUALIFIERS)
    names = {c: uniq[c] for c in range(FILE_K)}
    # Self-describing: the brain lists which of its labels are non-code (twins get qualified names, so the
    # engine must not match one hardcoded name). The repo roll-up here and in the engine both read it.
    noncode_archetypes = sorted({names[c] for c in declarative} | {"Data / Markup / Trivial"})
    assert_names_ok("composition_file", list(names.values()) + ["Data / Markup / Trivial"])
    brain = {"k":FILE_K, "stoich_weight":FILE_STOICH_WEIGHT, "stoich_archetypes":FILE_STOICH,
             "aux_features":FILE_AUX, "aux_quantiles":aux_ref,
             "centroids":{names[c]: km.cluster_centers_[c].round(5).tolist() for c in range(FILE_K)},
             "noncode_languages":FILE_NONCODE, "min_coding_loc":FILE_MIN_LOC,
             "noncode_bucket":"Data / Markup / Trivial",
             "noncode_archetypes":noncode_archetypes,
             "z_score_params":z_params(X, km, names)}
    brain["provenance"] = _build_provenance(
        "file",
        {"k": FILE_K, "stoich_weight": FILE_STOICH_WEIGHT, "stoich_archetypes": FILE_STOICH,
         "aux_features": FILE_AUX, "noncode_languages": FILE_NONCODE, "min_coding_loc": FILE_MIN_LOC},
        count=len(df),
        language_mix={str(k): int(v) for k, v in df["language"].value_counts().items()},
        k=FILE_K,
    )
    brain["definitions"] = {names[c]: _file_definition(df[df["_c"] == c], km.cluster_centers_[c]) for c in range(FILE_K)}
    brain["definitions"]["Data / Markup / Trivial"] = (
        f"non-code languages ({', '.join(FILE_NONCODE)}) or under {FILE_MIN_LOC} coding lines")
    json.dump(brain, open(SD/"data"/"file_archetype_brain.json","w"), indent=1)
    shares = df["_c"].value_counts(normalize=True)
    save_level("composition_file", [
        {"name": names[c], "definition": brain["definitions"][names[c]], "share": round(float(shares.get(c, 0)), 4),
         "centroid": dict(zip(FILE_STOICH + FILE_AUX, km.cluster_centers_[c].round(5).tolist()))}
        for c in range(FILE_K)] + [{"name": "Data / Markup / Trivial",
                                     "definition": brain["definitions"]["Data / Markup / Trivial"], "bucket": True}],
        meta={"k": FILE_K, "inputs": "function archetype shares (x stoich_weight) + aux percentile ranks"})
    # self-validate: frozen-brain nearest-centroid vs KMeans label
    cen = np.array(list(brain["centroids"].values())); cn = list(brain["centroids"].keys())
    d = np.linalg.norm(X[:,None,:]-cen[None,:,:], axis=2); pred = d.argmin(1)
    agree = np.mean([cn[pred[i]]==names[km.labels_[i]] for i in range(len(df))])
    for c in range(FILE_K):
        print(f"   {names[c]:<45} {shares.get(c,0)*100:5.1f}%  {brain['definitions'][names[c]]}")
    print(f"FILE brain: {len(df):,} files, {FILE_K} archetypes, {len(FILE_AUX)} aux quantile refs. "
          f"self-consistency={agree*100:.1f}%")
    labels = pd.Series([names[c] for c in km.labels_], index=df["id"].to_numpy())
    return brain, labels


def _file_definition(sub, centroid):
    k = len(FILE_STOICH)
    st = np.asarray(centroid[:k]) / FILE_STOICH_WEIGHT
    ranks = dict(zip(FILE_AUX, centroid[k:]))
    top = np.argsort(st)[::-1][:2]
    mix = ", ".join(f"{FILE_STOICH[i]} {st[i]*100:.0f}%" for i in top if st[i] >= 0.1) or "no function majority"
    traits = [w for f, (lo, hi) in FILE_QUALIFIERS.items() for w in ([hi] if ranks[f] >= 0.75 else
              [lo] if ranks[f] <= 0.25 else [])]
    return (f"function mix: {mix}; median {sub['coding_loc'].median():.0f} coding LOC"
            + (f"; {', '.join(traits).lower()}" if traits else ""))

# =====================================================================
# REPO BRAIN  (R-B: code-file composition + scale + pagerank_gini, k=7)
# =====================================================================
REPO_MIN_FILES = 30
REPO_COMP_WEIGHT = 1.5
REPO_NONCODE = {"Declarative / Non-Code", "Data / Markup / Trivial"}
# Owner 2026-12-13: "Mainframe" is a per-repo language rule carried in the brain, not a cluster name (the old rule keyed
# on the "I/O & Config Routines Files" cluster and went dormant when a retrain dropped it). The engine's classify_repo
# applies it before the nearest-centroid step; the rule lives here once and ships inside the brain.
REPO_LANGUAGE_OVERRIDES = [
    {"label": "Mainframe / COBOL & Config",
     "languages": ["cobol", "jcl", "pli", "abap", "hlasm", "rexx", "easytrieve"],
     "min_code_loc_share": 0.5},
]

def gini(x):
    x=np.sort(np.asarray(x,float)); n=len(x)
    return 0.0 if n==0 or x.sum()==0 else float(np.sum((2*np.arange(1,n+1)-n-1)*x)/(n*x.sum()))

REPO_QUALIFIERS = {"log_file_count": ("Compact", "Sprawling"), "non_code_fraction": ("Code-Dense", "Config-Heavy"),
                   "log_total_loc": ("Lean", "Heavyweight")}


def _comp_like(comp, needle):
    """Share of code files whose composition archetype is led by a function archetype named ``needle``."""
    return sum(v for a, v in comp.items() if needle in a)


def repo_name_cluster(sub, archs):
    comp={a: sub[f"c_{a}"].mean() for a in archs}; mf=sub["file_count"].median(); gi=sub["pagerank_gini"].mean()
    if _comp_like(comp, "Generic / Templated")>0.4: return "Typed Library"
    if _comp_like(comp, "Defensive Guards")>0.5: return "Guard/Validation-Heavy"
    if mf>=1000: return "Hub-Coupled Monorepo" if gi>=0.35 else "Flat Modular Platform"
    if mf>=150: return "Hub-Coupled App" if gi>=0.35 else "Mid Flat Project"
    return "Small Flat Repo"


def freeze_repo_brain(file_brain, file_labels):
    """Repo features roll up the COMPOSITION-FILE labels exactly as the engine does
    (archetype_classifier.classify_repo): non-code languages / tiny files are the noncode bucket, every
    other file carries the file brain's own label. Reading file_data.file_archetype instead (the old way)
    trained the repo brain on the k-means file model's labels, which the engine never feeds it."""
    con=sqlite3.connect(DB)
    df=pd.read_sql_query("SELECT id, repo_name, language, coding_loc, pagerank_score FROM file_data", con); con.close()
    for c in ["coding_loc","pagerank_score"]: df[c]=pd.to_numeric(df[c],errors="coerce").fillna(0.0)
    bucket = file_brain["noncode_bucket"]
    noncode = set(file_brain.get("noncode_archetypes") or REPO_NONCODE)
    lab = df["id"].map(file_labels)
    small = df["language"].str.lower().isin(FILE_NONCODE) | (df["coding_loc"] < FILE_MIN_LOC)
    df["file_archetype"] = np.where(small, bucket, lab.fillna(bucket))
    archs=[a for a in file_brain["centroids"] if a not in noncode]
    rows=[]
    for repo,g in df.groupby("repo_name"):
        if len(g)<REPO_MIN_FILES: continue
        code=g[~g["file_archetype"].isin(noncode)]
        vc=code["file_archetype"].value_counts(normalize=True) if len(code) else pd.Series(dtype=float)
        rec={f"c_{a}":float(vc.get(a,0.0)) for a in archs}
        rec.update(repo_name=repo, file_count=len(g), total_loc=float(g["coding_loc"].sum()),
                   non_code_fraction=float(g["file_archetype"].isin(noncode).mean()),
                   pagerank_gini=gini(g["pagerank_score"].values))
        rows.append(rec)
    r=pd.DataFrame(rows)
    aux_raw={"log_file_count":np.log1p(r["file_count"]),"log_total_loc":np.log1p(r["total_loc"]),
             "pagerank_gini":r["pagerank_gini"]}
    aux_ref={f:quantile_ref(v) for f,v in aux_raw.items()}
    comp=r[[f"c_{a}" for a in archs]].to_numpy()*REPO_COMP_WEIGHT
    scale=np.column_stack([rank_via_ref(aux_raw["log_file_count"],aux_ref["log_file_count"]),
                           rank_via_ref(aux_raw["log_total_loc"],aux_ref["log_total_loc"])])
    ncf=r["non_code_fraction"].to_numpy().reshape(-1,1)
    coup=rank_via_ref(aux_raw["pagerank_gini"],aux_ref["pagerank_gini"]).reshape(-1,1)
    X=np.hstack([comp,scale,ncf,coup])
    km=KMeans(n_clusters=7,random_state=42,n_init=25,max_iter=800).fit(X)
    r["_c"]=km.labels_
    base=[repo_name_cluster(r[r["_c"]==c],archs) for c in range(7)]
    prof=[{"log_file_count": float(km.cluster_centers_[c][len(archs)]),
           "log_total_loc": float(km.cluster_centers_[c][len(archs)+1]),
           "non_code_fraction": float(km.cluster_centers_[c][len(archs)+2])} for c in range(7)]
    uniq=make_unique(base, prof, REPO_QUALIFIERS)
    names={c: uniq[c] for c in range(7)}
    assert_names_ok("composition_repo", list(names.values()))
    brain={"k":7,"comp_weight":REPO_COMP_WEIGHT,"comp_archetypes":archs,"min_files":REPO_MIN_FILES,
           "scale_features":["log_file_count","log_total_loc"],"coupling_feature":"pagerank_gini",
           "aux_quantiles":aux_ref,"feature_order":["comp*w..","scale_rank..","non_code_fraction","coupling_rank"],
           "centroids":{names[c]:km.cluster_centers_[c].round(5).tolist() for c in range(7)},
           "micro_bucket":"Micro Repo (<30 files)",
           "language_overrides":REPO_LANGUAGE_OVERRIDES,
           "z_score_params":z_params(X, km, names)}
    brain["provenance"] = _build_provenance(
        "repo",
        {"k": 7, "comp_weight": REPO_COMP_WEIGHT, "comp_archetypes": archs,
         "scale_features": ["log_file_count", "log_total_loc"], "coupling_feature": "pagerank_gini",
         "feature_order": ["comp*w..", "scale_rank..", "non_code_fraction", "coupling_rank"],
         "min_files": REPO_MIN_FILES},
        count=len(r),
        language_mix={str(k): int(v) for k, v in df["language"].value_counts().items()},
        k=7,
    )
    brain["definitions"] = {names[c]: _repo_definition(r[r["_c"]==c], archs) for c in range(7)}
    brain["definitions"][brain["micro_bucket"]] = f"fewer than {REPO_MIN_FILES} files: too small to profile"
    for rule in REPO_LANGUAGE_OVERRIDES:
        brain["definitions"][rule["label"]] = (f"at least {rule['min_code_loc_share']:.0%} of coding lines in "
                                               + ", ".join(rule["languages"]) + " (language rule, any cluster)")
        loc = df.groupby("repo_name")["coding_loc"].sum()
        fam = df[df["language"].str.lower().isin(rule["languages"])].groupby("repo_name")["coding_loc"].sum()
        hit = sorted((fam / loc).reindex(loc.index).fillna(0.0).loc[lambda x: x >= rule["min_code_loc_share"]].index)
        print(f"language rule {rule['label']!r}: {len(hit)} repo(s): {', '.join(hit[:40])}")
    json.dump(brain, open(SD/"data"/"repo_archetype_brain.json","w"), indent=1)
    shares=r["_c"].value_counts(normalize=True)
    save_level("composition_repo", [
        {"name": names[c], "definition": brain["definitions"][names[c]], "share": round(float(shares.get(c,0)),4),
         "examples": sorted(r[r["_c"]==c].nlargest(6, "file_count")["repo_name"].tolist()),
         "centroid": dict(zip([f"c_{a}" for a in archs]+["scale_file_count","scale_total_loc","non_code_fraction",
                                                          "coupling_rank"], km.cluster_centers_[c].round(5).tolist()))}
        for c in range(7)] + [{"name": brain["micro_bucket"], "definition": brain["definitions"][brain["micro_bucket"]],
                               "bucket": True}],
        meta={"k": 7, "inputs": "composition_file label shares over code files + scale + pagerank_gini"})
    for c in range(7):
        ex=", ".join(r[r["_c"]==c].nlargest(4,"file_count")["repo_name"])
        print(f"   {names[c]:<40} {shares.get(c,0)*100:5.1f}%  e.g. {ex}  -- {brain['definitions'][names[c]]}")
    cen=np.array(list(brain["centroids"].values())); cn=list(brain["centroids"].keys())
    d=np.linalg.norm(X[:,None,:]-cen[None,:,:],axis=2); pred=d.argmin(1)
    agree=np.mean([cn[pred[i]]==names[km.labels_[i]] for i in range(len(r))])
    print(f"REPO brain: {len(r)} repos, 7 archetypes. self-consistency={agree*100:.1f}%")
    return brain


def _repo_definition(sub, archs):
    comp = sorted(((sub[f"c_{a}"].mean(), a) for a in archs), reverse=True)[:2]
    lead = ", ".join(f"{a} {v*100:.0f}%" for v, a in comp if v >= 0.1) or "no dominant file archetype"
    return (f"code files mostly {lead}; median {sub['file_count'].median():.0f} files, "
            f"pagerank gini {sub['pagerank_gini'].mean():.2f}, non-code {sub['non_code_fraction'].mean()*100:.0f}%")

if __name__ == "__main__":
    fb, labels = freeze_file_brain()
    freeze_repo_brain(fb, labels)
    print(f"wrote data/file_archetype_brain.json + data/repo_archetype_brain.json + {write_markdown().name}")
