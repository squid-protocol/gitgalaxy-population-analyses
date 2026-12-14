import os
# MUST BE SET BEFORE IMPORTING NUMPY/SKLEARN TO PREVENT C-LEVEL CRASHES
os.environ["OMP_NUM_THREADS"] = "1"
os.environ["OPENBLAS_NUM_THREADS"] = "1"
os.environ["MKL_NUM_THREADS"] = "1"
os.environ["VECLIB_MAXIMUM_THREADS"] = "1"
os.environ["NUMEXPR_NUM_THREADS"] = "1"

import sqlite3
import pandas as pd
import numpy as np
from sklearn.cluster import KMeans
from sklearn.preprocessing import RobustScaler
import time
from sklearn.metrics import silhouette_score
from pathlib import Path
import warnings
import argparse
import concurrent.futures
import multiprocessing
from archetype_naming import (SIGNAL_COLUMN_MAP, COLUMN_SIGNAL_MAP, RETIRED_COLUMNS, carry_names,
                              registry_centroids, save_level, assert_names_ok)

warnings.filterwarnings('ignore')

# --- CONFIGURATION ---
SCRIPT_DIR = Path(__file__).parent.resolve()
DB_PATH = SCRIPT_DIR.parent / "data" / "gitgalaxy_master.db"


# =========================================================================
# HELPER FUNCTIONS FOR FUNCTION GEOMETRY
# =========================================================================
def calculate_gini(array):
    if not array: return 0.0
    array = np.array(array, dtype=np.float64)
    if np.sum(array) == 0: return 0.0
    array = np.sort(array)
    index = np.arange(1, array.shape[0] + 1)
    n = array.shape[0]
    return ((np.sum((2 * index - n  - 1) * array)) / (n * np.sum(array)))

def parse_concat_vector(val):
    if not val or pd.isna(val): return []
    try: return [float(x) for x in str(val).split(',')]
    except Exception: return []

# =========================================================================
# MULTIPROCESSING WORKER
# =========================================================================

def _labelled_brain_centroids(path):
    """(names, raw centroid dicts) from a hand-labelled function brain .txt (registry bootstrap)."""
    import ast
    if not Path(path).exists():
        return [], []
    b = ast.literal_eval(Path(path).read_text(encoding="utf-8").split("=", 1)[1].strip())
    key = next(k for k in b if k.startswith("ARCHETYPES_K"))
    feats, med, iqr = b["FEATURE_NAMES"], b["SCALER_MEDIANS"], b["SCALER_IQRS"]
    w = [x if x else 1.0 for x in b.get("FEATURE_WEIGHTS", [1.0] * len(feats))]
    cents = []
    for c in b[key].values():
        cents.append({f: (c[j] / w[j]) * iqr[j] + med[j] for j, f in enumerate(feats)})
    return list(b["cluster_names"]), cents


def _registry_definitions(level):
    from archetype_naming import load_taxonomy
    lv = load_taxonomy().get("levels", {}).get(level) or {}
    return {a["name"]: a.get("definition", "") for a in lv.get("archetypes", [])}


def _pretty_feature(f):
    return (f.replace("log_density_", "").replace("log_", "").replace("arch_", "").replace("def_", "")
             .replace("state_", "").replace("struct_", "").replace("_hits", "").replace("_", " ").title())


def _evaluate_single_k(args):
    # Cleanly unpack all 6 arguments passed from the main process
    test_k, X_data, X_sample, sample_idx, n_init_val, max_iter_val = args
    
    # Use the dynamically passed n_init and max_iter values from the accuracy profile
    kmeans_test = KMeans(n_clusters=test_k, random_state=42, n_init=n_init_val, max_iter=max_iter_val)
    labels = kmeans_test.fit_predict(X_data)
    wcss = kmeans_test.inertia_
    sample_labels = labels[sample_idx]
    sil_score = silhouette_score(X_sample, sample_labels)
    return test_k, wcss, sil_score

def run_dna_clustering(target_language=None, force_k=None, accuracy='standard', encapsulation_weight=1.0,
                       canonical=False):
    if not DB_PATH.exists():
        print(f"❌ Error: Master Database not found at {DB_PATH}")
        return None, 0.0, 0.0

    # Define the mathematical rigorousness profiles
    profiles = {
        'micro':    {'limit': 25000,  'sil_sample': 5000,  'n_init': 2,  'max_iter': 150,  'use': 'Sanity Check'},
        'low':      {'limit': 50000,  'sil_sample': 10000, 'n_init': 3,  'max_iter': 300,  'use': 'Fast Prototyping'},
        'standard': {'limit': 125000, 'sil_sample': 20000, 'n_init': 8,  'max_iter': 450,  'use': 'Balanced Baseline'},
        'medium':   {'limit': 250000, 'sil_sample': 30000, 'n_init': 15, 'max_iter': 600,  'use': 'Nightly Builds'},
        'high':     {'limit': 500000, 'sil_sample': 45000, 'n_init': 20, 'max_iter': 1500, 'use': 'Scientific Ground Truth'}
    }
    prof = profiles.get(accuracy, profiles['standard'])

    print(f"📡 Connecting to Galactic Census Database at: {DB_PATH}...")
    
    print("\n" + "="*80)
    print(" 🎛️  MLOPS RIGOR PROFILES (Compute vs. Confidence)")
    print("="*80)
    for p_name, p_data in profiles.items():
        print(f"   [{p_name.upper():<8}] | N: {p_data['limit']:>7,} | n_init: {p_data['n_init']:>2} | max_iter: {p_data['max_iter']:>4} | Use: {p_data['use']}")
    print("-" * 80)
    print(f"⚙️  ACTIVE SETTING: You are running the [{accuracy.upper()}] profile.\n")
    
    # --- DYNAMIC QUERY FOR FUNCTION GEOMETRY ---
    print("🌌 Running Global Function Clustering...\n")
    # Note: We filter out tiny functions (< 3 LOC) to prevent divide-by-zero density explosions
    # and exclude tests to focus on architectural execution logic.
    #
    # Sampling is a DETERMINISTIC pseudo-random order keyed on the immutable function id
    # (multiplicative hash) rather than ORDER BY RANDOM(): runs are now reproducible, and
    # each larger profile's sample is a strict SUPERSET of the smaller one (so the
    # controller's convergence check reflects real stability, not resampling noise).
    lang_clause = ""
    params = []
    if target_language:
        lang_clause = "AND LOWER(c.language) = LOWER(?)"
        params.append(target_language)
        print(f"🗣️  Language filter active: {target_language}")

    query = f"""
        SELECT f.*, c.language, c.repo_name
        FROM function_data f
        JOIN file_data c ON f.file_id = c.id
        WHERE f.loc >= 3
        AND f.func_name NOT LIKE '%test%'
        AND f.func_name NOT LIKE '%mock%'
        {lang_clause}
        ORDER BY (f.id * 2654435761) % 2147483647
        LIMIT {prof['limit']}
    """
    # Tag outputs when running a non-default variant so it doesn't clobber the
    # canonical result (e.g. the encapsulation-downweighted alternate taxonomy).
    variant_suffix = "" if encapsulation_weight == 1.0 else f"_encap{encapsulation_weight:g}"
    output_csv = SCRIPT_DIR / f"kmeans_function_micro_species{variant_suffix}.csv"
    brain_output_path = SCRIPT_DIR / f"ml_inference_brain_functions{variant_suffix}.txt"

    conn = sqlite3.connect(DB_PATH)
    df = pd.read_sql_query(query, conn, params=params)
    conn.close()
    
    if len(df) == 0:
        print("❌ Error: No files found matching that criteria.")
        return None, 0.0, 0.0

    # =========================================================================
    # 1. ENGINEER FUNCTION GEOMETRIES & LOG TRANSFORMS
    # =========================================================================
    print("⚙️ Engineering function geometries (Internal Density & Log Transforms)...")
    
    # Fill nulls for safe math
    for col in ['complexity', 'loc', 'args', 'keyword_density']:
        if col in df.columns:
            df[col] = df[col].fillna(0.0)

    # Core Geometry Log Transforms
    df['log_loc'] = np.log1p(df['loc'])
    df['log_complexity'] = np.log1p(df['complexity'])
    df['log_args'] = np.log1p(df['args'])
    
    # Internal Logic Density (Decision points per line of code)
    df['func_internal_density'] = df['complexity'] / df['loc'].replace(0, 1)

    # =========================================================================
    # 2. THE PURE DNA MATRIX & DENSITY CONVERSION
    # =========================================================================
    excluded_cols = {
        'id', 'file_id', 'func_name', 'complexity', 'loc', 'args', 
        'usage_status', 'keyword_density', 'func_archetype', 'func_z_score',
        'def_ownership', 'language', 'repo_name',
        'struct_camel_case', 'struct_snake_case', 'struct_pascal_case', 'struct_upper_case',
        'struct_short_vars', 'struct_long_vars', 'struct_tabs', 'struct_spaces', 'def_doc'
    }

    dna_hit_cols = [
        c for c in df.columns
        if c not in excluded_cols
        and not c.startswith('log_')
        and c != 'func_internal_density'
        and not c.startswith('total_')
        and not c.endswith('_total')
        and not c.startswith('summary_')
        and not c.startswith('func_cluster_')
        and not c.startswith('threat_')       # <--- NEW: Exclude threat vectors
        and not c.startswith('sec_')          # <--- NEW: Exclude sec_graveyard, etc.
    ]

    # The list above is a DENYLIST, so any column the scan engine adds later silently
    # becomes a clustering feature. Two failure modes that actually bit us:
    #   1. TEXT columns (docstring, calls_out_to) -> crash in the per-LOC density math
    #      ('str' / 'int'); the engine added these after this tool last ran.
    #   2. Numeric columns that are NOT architectural "hit" counts -- foreign keys
    #      (parent_class_id), line numbers (start_line), booleans (is_public,
    #      is_documented) -- get log-density-transformed as if they were code DNA,
    #      polluting the distance metric (FKs even scale with DB size).
    # Guard both: drop known non-count numerics, then keep only numeric-dtype columns.
    NON_FEATURE_NUMERICS = {
        'parent_class_id', 'start_line', 'is_public', 'is_documented',
        # Call-graph metrics, a size metric and a flag the engine added after v2.9 (gitgalaxy#4111 retrain on
        # v2.13): not hit counts, so "per 100 LOC" is meaningless. func_pagerank's IQR is ~0, so a few dozen
        # outliers scaled to ~+15 IQR took 6 of 14 clusters and left one cluster holding 94% of functions.
        'func_pagerank', 'func_fan_in', 'func_fan_out', 'impact', 'token_mass', 'has_header_comment',
    }
    dna_hit_cols = [
        c for c in dna_hit_cols
        if c not in NON_FEATURE_NUMERICS
        and pd.api.types.is_numeric_dtype(df[c])
        # #ENGINE-PARITY (same rule as cluster_files.py): a density feature must map to a real engine signal,
        # or DNA_SOURCES falls back to the column name, a key no hit_vector carries, and the engine reads 0.
        and (c in COLUMN_SIGNAL_MAP or c in SIGNAL_COLUMN_MAP)
    ]

    # -------------------------------------------------------------------------
    # ROSETTA-INFORMED FEATURE GOVERNANCE (keyword-rosetta docs/bias_data.json)
    # rosetta plants ONE identical program in 46 languages, so a metric that fires
    # consistently there measures architecture; one that varies measures language.
    #
    # (a) HARD DROP: inert on the 46-language control corpus (0 in every language)
    #     and <1% non-zero here -- they carry no cross-language signal at all, just
    #     pad the vector and seed spurious micro-clusters.
    # -------------------------------------------------------------------------
    ROSETTA_INERT_DROP = {
        'llm_api', 'llm_orchestrator', 'llm_vector_store', 'llm_local_compute',
        'ml_traditional', 'dl_frameworks', 'vectorized_math', 'lazy_evaluation',
        'state_slop_duplicates', 'arch_crypto', 'arch_regex', 'arch_time',
        'lit_code_blocks', 'lit_diagrams', 'lit_headers', 'lit_links',
        'prompt_injection', 'agentic_rce',
    }
    n_inert_dropped = sum(1 for c in dna_hit_cols if c in ROSETTA_INERT_DROP)
    dna_hit_cols = [c for c in dna_hit_cols if c not in ROSETTA_INERT_DROP and c not in RETIRED_COLUMNS]

    # (b) DATA-DRIVEN PREVALENCE PRUNE: corpus-adaptively drop any remaining density
    #     column that is <1% non-zero in this sample (catches the rest of the
    #     near-dead arch_*/state_* markers this corpus doesn't exercise). This is
    #     what stops the denylist from silently absorbing every new all-zero
    #     detector the scan engine ships.
    PREVALENCE_MIN = 0.01
    prevalence = {c: float((df[c].fillna(0) != 0).mean()) for c in dna_hit_cols}
    pruned_dead = [c for c in dna_hit_cols if prevalence[c] < PREVALENCE_MIN]
    dna_hit_cols = [c for c in dna_hit_cols if prevalence[c] >= PREVALENCE_MIN]
    print(f"🧹 Rosetta governance: dropped {n_inert_dropped} inert + "
          f"{len(pruned_dead)} low-prevalence (<{PREVALENCE_MIN:.0%}) columns; "
          f"{len(dna_hit_cols)} DNA features survive.")

    # (d) LOG-CAP (winsorize) features with a genuine heavy right tail that survives
    #     the log transform and drags a cluster centroid past the health threshold.
    #     def_encapsulation is rosetta-robust (96% cross-language) -- NOT bias -- but
    #     a small sub-population of accessor/property functions is so encapsulation-
    #     dense it pulled a centroid to ~5 IQR. Clipping the raw density at a high
    #     percentile keeps the archetype while stopping a handful of extremes from
    #     dominating the Euclidean distance. Cap point is data-driven per run.
    CAP_FEATURES = {'def_encapsulation'}
    CAP_PERCENTILE = 99.0

    log_density_hit_cols = []
    cap_values = {}  # exported in the brain so inference (updater/engine) clips identically
    safe_denom = df['loc'].replace(0, 1)

    for col in dna_hit_cols:
        raw_density_name = f"raw_density_{col}"
        raw_density = (df[col].fillna(0) / safe_denom) * 100.0

        if col in CAP_FEATURES:
            cap = float(np.percentile(raw_density, CAP_PERCENTILE))
            cap_values[col] = cap
            n_capped = int((raw_density > cap).sum())
            raw_density = raw_density.clip(upper=cap)
            print(f"   ✂️  Log-cap: winsorized '{col}' at p{CAP_PERCENTILE:g} "
                  f"(density {cap:.2f}, {n_capped:,} functions clipped).")

        df[raw_density_name] = raw_density
        log_density_name = f"log_density_{col}"
        df[log_density_name] = np.log1p(df[raw_density_name])
        log_density_hit_cols.append(log_density_name)

    # =========================================================================
    # 3. THE MULTI-MODAL FEATURE VECTOR
    # =========================================================================
    telemetry_features = [
        'log_loc', 
        'log_complexity', 
        'log_args', 
        'keyword_density', 
        'func_internal_density'
    ]
    
    cluster_features = telemetry_features + log_density_hit_cols

    # (c) DOWNWEIGHT (not drop): features rosetta shows track LANGUAGE more than
    #     architecture -- low cross-language in-band %, or the `unplanted_inputs`
    #     set that fires only on mandatory language idiom (e.g. JS `const` ->
    #     immutability_locks). Halving their post-scaling pull stops the global
    #     k-means from re-encoding language while still letting them break ties.
    #     Debt/human-intent markers (cluster_files.py drops these outright) are
    #     softened here too. keyword_density/token_mass are ungated length/vocab.
    ROSETTA_BIASED_WEIGHTS = {
        # language-biased / mandatory-idiom hit densities  (raw name -> weight)
        'arch_api': 0.5, 'arch_ipc': 0.5, 'state_memory_alloc': 0.5,
        'arch_concurrency': 0.5, 'state_print_hits': 0.5, 'def_freeze_hits': 0.5,
        'def_spec_exposure': 0.5, 'def_sync_locks': 0.5,
        'state_planned_debt': 0.5, 'state_fragile_debt': 0.5, 'state_graveyard': 0.5,
        'token_mass': 0.5,
    }
    TELEMETRY_WEIGHTS = {'keyword_density': 0.5, 'log_complexity': 0.75}

    # Optional alternate taxonomy: encapsulation is a real, dominant signal (it
    # defines ~22% of functions across 3 clusters), so at weight 1.0 it crowds out
    # secondary semantic themes. Downweighting it lets I/O, concurrency, cleanup,
    # etc. define their own clusters -- a breadth-first cut rather than a
    # fidelity-first one. Not bias correction; a deliberate lens change.
    if encapsulation_weight != 1.0:
        ROSETTA_BIASED_WEIGHTS['def_encapsulation'] = encapsulation_weight
        print(f"🔬 ALTERNATE LENS: def_encapsulation down-weighted to {encapsulation_weight:g}× "
              f"to surface secondary archetypes.")

    def _feature_weight(f):
        if f in TELEMETRY_WEIGHTS:
            return TELEMETRY_WEIGHTS[f]
        if f.startswith('log_density_'):
            return ROSETTA_BIASED_WEIGHTS.get(f[len('log_density_'):], 1.0)
        return 1.0
    feature_weights = np.array([_feature_weight(f) for f in cluster_features], dtype=np.float64)
    n_down = int((feature_weights != 1.0).sum())
    print(f"⚖️  Rosetta down-weighting {n_down} language-biased feature(s) "
          f"(weights {sorted(set(feature_weights[feature_weights != 1.0].tolist()))}).")

    df = df.dropna(subset=cluster_features).copy()
    X_raw = df[cluster_features]

    print(f"🧠 Preparing Unsupervised ML on {len(df):,} functions across {len(cluster_features)} dimensions...")
    
    math_start_time = time.time()

    # =========================================================================
    # 4. ROBUST SCALING
    # =========================================================================
    scaler = RobustScaler()
    X_scaled = scaler.fit_transform(X_raw)

    # Apply the rosetta down-weights to the SCALED matrix so they scale each
    # feature's contribution to the Euclidean distance k-means minimizes. Stored
    # in the exported brain so inference reproduces the same geometry.
    X_scaled = X_scaled * feature_weights

    # =========================================================================
    # 4.5 MATHEMATICAL DIAGNOSTICS (Elbow & Silhouette)
    # =========================================================================
    print("\n" + "="*80)
    print(" 📐 RUNNING MATHEMATICAL DIAGNOSTICS (Finding Optimal 'k')")
    print("="*80)
    
    sample_size = min(40000, len(X_scaled))
    np.random.seed(42)
    sample_indices = np.random.choice(len(X_scaled), sample_size, replace=False)
    X_sample = X_scaled[sample_indices]

    best_k = 7
    max_sil = 0.0

    if force_k is not None:
        print(f"🚀 OVERRIDE: Forcing K-Means to explicitly build {force_k} clusters...")
        best_k = force_k
    else:
        test_k_values = list(range(10, 25))
        
        print(f"{'k-Clusters':<12} | {'WCSS (Elbow / Lower is Better)':<35} | {'Silhouette Score (Peak is Better)'}")
        print("-" * 80)
        
        tasks = [(k, X_scaled, X_sample, sample_indices, prof['n_init'], prof['max_iter']) for k in test_k_values]
        
        max_workers = max(1, multiprocessing.cpu_count() - 2)
        print(f"🚀 Firing up {max_workers} CPU cores for parallel K-evaluation...\n")

        results = []
        ctx = multiprocessing.get_context('spawn')
        
        with concurrent.futures.ProcessPoolExecutor(max_workers=max_workers, mp_context=ctx) as executor:
            for result in executor.map(_evaluate_single_k, tasks):
                results.append(result)
                
        sorted_results = sorted(results, key=lambda x: x[0])
        max_sil = max(r[2] for r in sorted_results)
        
        best_k = max(sorted_results, key=lambda x: x[2])[0]
                        
        for test_k, wcss, sil_score in sorted_results:
            markers = []
            if sil_score == max_sil:
                markers.append("🏔️ PEAK")
            if test_k == best_k:
                markers.append("⭐ HEURISTIC WINNER")
                
            marker_str = " + ".join(markers) if markers else ""
            print(f" k={test_k:<9} | {wcss:,.0f} {' ' * (32 - len(f'{wcss:,.0f}'))} | {sil_score:.4f} {marker_str}")

    k_values = [best_k]
    
    print("\n" + "="*80)
    print(f" 🧬 K-MEANS ARCHITECTURAL MICRO-SPECIES PROFILING (k={k_values[0]})")
    print("="*80)

    for k in k_values:
        kmeans = KMeans(n_clusters=k, random_state=42, n_init=prof['n_init'], max_iter=prof['max_iter'])
        cluster_labels = kmeans.fit_predict(X_scaled)
        
        cluster_col_name = f'Cluster_k{k}'
        df[cluster_col_name] = cluster_labels
        
        for cluster_id in range(k):
            cluster_data = df[df[cluster_col_name] == cluster_id]
            size = len(cluster_data)
            pct = (size / len(df)) * 100
            
            scaled_centroid = kmeans.cluster_centers_[cluster_id]
            scaled_series = pd.Series(scaled_centroid, index=cluster_features)
            
            # Extract the strongest architectural pulls (+ IQR) and weakest pulls (- IQR)
            top_drivers = scaled_series[scaled_series > 0].sort_values(ascending=False).head(15)
            bottom_drivers = scaled_series[scaled_series < 0].sort_values(ascending=True).head(5)
            
            lang_counts = cluster_data['language'].value_counts()
            top_langs = lang_counts.head(5)
            langs_str = ", ".join([f"{l} ({count/size*100:.1f}%)" for l, count in top_langs.items()])
            if len(lang_counts) > 5:
                other_pct = 100.0 - sum((count/size)*100 for count in top_langs)
                langs_str += f", Other ({other_pct:.1f}%)"

            # ---> NEW: Extract Top Repositories forming this Micro-Species <---
            repo_counts = cluster_data['repo_name'].value_counts()
            top_repos = repo_counts.head(5)
            repos_str = ", ".join([f"{r} ({count/size*100:.1f}%)" for r, count in top_repos.items()])
            if len(repo_counts) > 5:
                other_repo_pct = 100.0 - sum((count/size)*100 for count in top_repos)
                repos_str += f", Other ({other_repo_pct:.1f}%)"

            cluster_points = X_scaled[cluster_labels == cluster_id]
            centroid = kmeans.cluster_centers_[cluster_id]
            distances = np.linalg.norm(cluster_points - centroid, axis=1)
            dispersion = np.mean(distances)

            print(f"\n🧪 FUNCTION CLUSTER {cluster_id} | Size: {size:,} functions ({pct:.1f}%)")
            print(f"   📐 Spatial Dispersion: {dispersion:.2f}")
            print(f"   🧬 Language Make-up: {langs_str}")
            print(f"   🌌 Repo Origins: {repos_str}")
            
            print(f"   🔥 Defining Signatures (Over-represented DNA):")
            for f_name, iqr_score in top_drivers.items():
                clean_name = f_name.replace('log_density_hit_sec_', 'SECURITY: ')\
                                   .replace('log_density_hit_', 'DNA: ')\
                                   .replace('log_density_', 'DNA: ')\
                                   .replace('log_', 'Log ')\
                                   .replace('_', ' ').title()
                print(f"      - {clean_name}: +{iqr_score:.2f} IQR")

            print(f"   🧊 Anti-Signatures (Actively Missing DNA):")
            for f_name, iqr_score in bottom_drivers.items():
                clean_name = f_name.replace('log_density_hit_sec_', 'SECURITY: ')\
                                   .replace('log_density_hit_', 'DNA: ')\
                                   .replace('log_density_', 'DNA: ')\
                                   .replace('log_', 'Log ')\
                                   .replace('_', ' ').title()
                print(f"      - {clean_name}: {iqr_score:.2f} IQR")

    # =========================================================================
    # 4.75 SYSTEM HEALTH DIAGNOSTICS
    # =========================================================================
    print("\n" + "="*80)
    print(" 🩺 CLUSTERING HEALTH DIAGNOSTIC REPORT")
    print("="*80)

    # Check for extreme gravitational pull (IQR > 5 or 10)
    max_iqr_pull = np.max(np.abs(kmeans.cluster_centers_))
    cluster_idx, feature_idx = np.unravel_index(np.argmax(np.abs(kmeans.cluster_centers_)), kmeans.cluster_centers_.shape)
    worst_feature = cluster_features[feature_idx]
    worst_feature_val = kmeans.cluster_centers_[cluster_idx, feature_idx]

    # Check for quarantine micro-clusters (< 0.5% size)
    cluster_sizes_pct = pd.Series(cluster_labels).value_counts(normalize=True) * 100
    smallest_cluster_pct = cluster_sizes_pct.min()

    print(f"   - Maximum Feature Pull: {max_iqr_pull:.2f} IQR (Feature: '{worst_feature}' in Cluster {cluster_idx})")
    print(f"   - Smallest Cluster Size: {smallest_cluster_pct:.2f}% of ecosystem")

    if max_iqr_pull > 10.0 or smallest_cluster_pct < 0.5:
        print("\n   🚨 STATUS: UNHEALTHY (CRITICAL REVISION NEEDED)")
        if max_iqr_pull > 10.0:
            print(f"      * Feature '{worst_feature}' has an extreme tail ({worst_feature_val:+.2f} IQR). It is destroying the distance matrix.")
        if smallest_cluster_pct < 0.5:
            print(f"      * Micro-cluster detected ({smallest_cluster_pct:.2f}%). K-Means is quarantining broken outliers instead of finding true architectural patterns.")
    elif max_iqr_pull > 5.0:
        print("\n   ⚠️ STATUS: WARNING (HEAVY TAILS DETECTED)")
        print(f"      * Feature '{worst_feature}' is pulling very hard ({worst_feature_val:+.2f} IQR). This is acceptable if it defines a rare, known architecture, but monitor closely.")
    else:
        print("\n   ✅ STATUS: HEALTHY")
        print("      * All variables are perfectly balanced. No single metric is artificially dominating the Euclidean distance. Clusters represent true structural architecture.")

    math_end_time = time.time()
    elapsed_minutes = (math_end_time - math_start_time) / 60.0
    
    # =========================================================================
    # 5. EXPORT THE ML INFERENCE BRAIN
    # =========================================================================
    best_k = k_values[0]
    
    medians = [round(x, 3) for x in scaler.center_.tolist()]
    iqrs = [round(x, 3) for x in scaler.scale_.tolist()]

    # ---- NAMES: carried from the saved taxonomy, never placeholders (gitgalaxy#4111) ----
    # Centroids go back to raw feature units (undo weights + RobustScaler) so they can be compared
    # with the registry's saved centroids, which were fitted with a different scaler.
    w_safe = np.where(feature_weights == 0, 1.0, feature_weights)
    raw_centroids = (kmeans.cluster_centers_ / w_safe) * scaler.scale_ + scaler.center_
    new_cents = [dict(zip(cluster_features, map(float, c))) for c in raw_centroids]
    prev_names, prev_cents = registry_centroids("function")
    if not prev_names:  # first run with the registry: bootstrap from the last hand-labelled brain
        prev_names, prev_cents = _labelled_brain_centroids(SCRIPT_DIR / "ml_inference_brain_functions_labeled.txt")
    carried = carry_names(new_cents, prev_names, prev_cents, scale=dict(zip(cluster_features, scaler.scale_)))
    prev_defs = _registry_definitions("function")
    professional_names, definitions = [], {}
    for i, nm in enumerate(carried):
        drivers = pd.Series(kmeans.cluster_centers_[i], index=cluster_features).sort_values(ascending=False)
        top = [_pretty_feature(f) for f in drivers.index[:3]]
        if nm is None or nm in professional_names:
            nm = f"{top[0]} / {top[1]} Functions"
            definitions[nm] = f"NEW in this fit (no saved match): high {', '.join(top).lower()}"
        else:
            definitions[nm] = prev_defs.get(nm) or f"high {', '.join(top).lower()}"
        professional_names.append(nm)
    assert_names_ok("function", professional_names)
    dna_sources = {f[len("log_density_"):]: COLUMN_SIGNAL_MAP.get(f[len("log_density_"):], f[len("log_density_"):])
                   for f in cluster_features if f.startswith("log_density_")}
    shares = pd.Series(cluster_labels).value_counts(normalize=True)
    if canonical:
      save_level("function", [
        {"name": n, "definition": definitions[n], "share": round(float(shares.get(i, 0.0)), 4),
         "centroid": {f: round(v, 5) for f, v in new_cents[i].items()}}
        for i, n in enumerate(professional_names)],
        meta={"k": int(best_k), "encapsulation_weight": encapsulation_weight, "feature_space": "raw (pre-scaler)"})
    print("\n🏷️  Function archetype names (carried from the saved taxonomy where matched):")
    for i, n in enumerate(professional_names):
        print(f"   {i:>2}: {n}  [{'carried' if carried[i] == n else 'NEW'}]  {shares.get(i, 0)*100:.1f}%")

    py_string = "ML_INFERENCE_BRAIN = {\n"
    py_string += f"    'SCALER_MEDIANS': {medians},\n"
    py_string += f"    'SCALER_IQRS': {iqrs},\n"
    py_string += f"    'FEATURE_NAMES': {cluster_features},\n"
    py_string += f"    'FEATURE_WEIGHTS': {[round(w, 3) for w in feature_weights.tolist()]},\n"
    py_string += f"    'CAP_VALUES': {cap_values},\n"
    py_string += f"    'DNA_SOURCES': {dna_sources},\n"
    py_string += f"    'cluster_names': {professional_names},\n"
    py_string += f"    'ARCHETYPES_K{k_values[0]}': {{\n"

    for i, name in enumerate(professional_names):
        if i < len(kmeans.cluster_centers_):
            centroid = [round(x, 3) for x in kmeans.cluster_centers_[i].tolist()]
            py_string += f"        {f'{i}: {name}'!r}: {centroid},\n"

    py_string += "    }\n"
    py_string += "}\n"

    with open(brain_output_path, 'w', encoding='utf-8') as f:
        f.write(py_string)
    if canonical:
        # master_db_updater + the engine bake read the labelled brain; keep it the same file.
        with open(SCRIPT_DIR / "ml_inference_brain_functions_labeled.txt", 'w', encoding='utf-8') as f:
            f.write(py_string)
        
    print(f"\n🧠 ML Inference Brain exported to: {brain_output_path}")
    
    output_csv.parent.mkdir(parents=True, exist_ok=True)
    cluster_result_cols = [f'Cluster_k{k}' for k in k_values]
    
    export_cols = ['file_id', 'func_name', 'loc', 'complexity'] + cluster_result_cols + cluster_features
    df[export_cols].to_csv(output_csv, index=False)
    
    print(f"✅ Full Matrix exported to: {output_csv}")
    
    return best_k, max_sil, elapsed_minutes

if __name__ == "__main__":
    multiprocessing.freeze_support()
    
    parser = argparse.ArgumentParser(description="Run DNA Clustering on GitGalaxy Database")
    parser.add_argument('--language', type=str, default=None, help="Filter by specific language (e.g., python)")
    parser.add_argument('--clusters', type=int, default=None, help="Force a specific number of clusters")
    parser.add_argument('--accuracy', type=str, choices=['micro', 'low', 'standard', 'medium', 'high'], default='standard', help="Set the rigorousness of the math engine")
    parser.add_argument('--canonical', action='store_true',
                        help="This fit is the shipping taxonomy: also write ml_inference_brain_functions_labeled.txt "
                             "(read by master_db_updater + the engine bake) and save the names to archetype_taxonomy.json.")
    parser.add_argument('--encapsulation-weight', type=float, default=1.0,
                         help="Down-weight def_encapsulation (e.g. 0.3) to surface secondary "
                              "archetypes; outputs are tagged _encap<W> so they don't clobber the default.")
    
    args = parser.parse_args()
    
    # ---> THE MLOPS STABILITY OVERRIDE <---
    # If the user forces a specific cluster count, automatically bump the rigor to HIGH
    # to prevent SQL random sampling from shifting the K-Means center of gravity!
    if args.clusters is not None and args.accuracy != 'high':
        print("\n🛡️  FORCED CLUSTER DETECTED: Automatically upgrading to HIGH accuracy for deterministic stability.")
        args.accuracy = 'high'
        
    run_dna_clustering(target_language=args.language, force_k=args.clusters, accuracy=args.accuracy,
                       encapsulation_weight=args.encapsulation_weight, canonical=args.canonical)