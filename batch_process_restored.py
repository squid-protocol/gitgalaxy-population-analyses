import os
import subprocess
from pathlib import Path
import sys
import re
import time
import gzip
import shutil
import argparse
from datetime import datetime

# ==============================================================================
# TEE LOGGER: Duplicates all stdout to both the Terminal and a Log File
# ==============================================================================
class TeeLogger(object):
    def __init__(self, log_filepath):
        self.terminal = sys.stdout
        self.log_file = open(log_filepath, "w", encoding="utf-8")

    def write(self, message):
        self.terminal.write(message)
        self.log_file.write(message)
        self.flush()

    def flush(self):
        self.terminal.flush()
        self.log_file.flush()

    def close(self):
        self.log_file.close()

_CONTAINER_NAME_MARKERS = ('_corpus', 'top_200', '_systems')
_GIT_CONTAINER_MIN_REPOS = 2
_GIT_CONTAINER_MIN_FRACTION = 0.5
_GIT_CONTAINER_ABSOLUTE_MIN = 5


def _is_git_repo(path):
    """Return True if path is a Git repository (directory or worktree/submodule .git file)."""
    return (path / ".git").exists()


def _visible_subdirs(path):
    """Return sorted non-hidden, non-_archives immediate subdirectories of path."""
    return [
        child for child in sorted(path.iterdir())
        if child.is_dir() and not child.name.startswith('.') and child.name != '_archives'
    ]


def _count_git_repos_in_container(path):
    """Count direct Git-repo subdirectories in path."""
    return sum(1 for d in _visible_subdirs(path) if _is_git_repo(d))


def _is_git_container(path):
    """Return True if path's immediate subdirectories look like a bundle of independent Git repos.

    Requires at least 2 direct Git-repo subdirectories AND either:
    - at least 50% of visible subdirectories are Git repos, OR
    - at least 5 visible subdirectories are Git repos (handles mixed containers of
      Git + naked repos where loose files also sit at the container root).
    """
    subdirs = _visible_subdirs(path)
    if not subdirs:
        return False
    git_count = sum(1 for d in subdirs if _is_git_repo(d))
    return (
        git_count >= _GIT_CONTAINER_MIN_REPOS
        and (
            git_count / len(subdirs) >= _GIT_CONTAINER_MIN_FRACTION
            or git_count >= _GIT_CONTAINER_ABSOLUTE_MIN
        )
    )


def _nested_git_repo_count(path, max_depth=2):
    """Return total Git repos inside nested container subdirs if path wraps Git containers, else 0.

    Catches layouts like ``python_vendoring_hunt/`` which carries a loose top-level DB file
    beside a ``repos/`` subdirectory holding 70 independently-git'd projects. Avoids
    false positives on a naked repo with a small vendored ``third_party/`` folder by
    requiring either >= 50% of visible subdirectories to be Git repos/containers or
    >= 5 Git repos inside nested container subdirectories.
    """
    if max_depth <= 0:
        return 0
    subdirs = _visible_subdirs(path)
    if not subdirs:
        return 0

    repo_or_container_dirs = 0
    nested_git_repos = 0
    for d in subdirs:
        if _is_git_repo(d):
            repo_or_container_dirs += 1
        elif _is_git_container(d):
            repo_or_container_dirs += 1
            nested_git_repos += _count_git_repos_in_container(d)
        elif max_depth > 1:
            sub_count = _nested_git_repo_count(d, max_depth=max_depth - 1)
            if sub_count > 0:
                repo_or_container_dirs += 1
                nested_git_repos += sub_count

    if nested_git_repos == 0:
        return 0
    if (
        repo_or_container_dirs / len(subdirs) >= _GIT_CONTAINER_MIN_FRACTION
        or nested_git_repos >= _GIT_CONTAINER_ABSOLUTE_MIN
    ):
        return nested_git_repos
    return 0


def _expand_container(container_dir, max_depth=2):
    """Expand a container directory into its constituent repo targets.

    Accepts each visible subdirectory as a repo (even if it lacks ``.git``), except
    that any non-Git subdirectory which is itself a Git-repo container (e.g.
    ``python_vendoring_hunt/repos/``) is expanded recursively instead of being
    returned as a single multi-repo target.
    """
    repos = []
    for sub_item in _visible_subdirs(container_dir):
        if _is_git_repo(sub_item):
            repos.append(sub_item)
        elif max_depth > 0 and (
            _is_git_container(sub_item)
            or _nested_git_repo_count(sub_item, max_depth=max_depth - 1) > 0
        ):
            repos.extend(_expand_container(sub_item, max_depth=max_depth - 1))
        else:
            repos.append(sub_item)
    return repos


def get_target_folders(data_dir):
    """
    Intelligently resolves target folders using Git tracking, naming conventions, 
    nested Git-repo detection, and root-file heuristics to natively support
    tarball/zip 'Naked Repos' without misclassifying multi-repo bundles that
    carry loose top-level files (e.g. a merged SQLite DB beside a repos/ dir).
    """
    targets = []
    
    if not data_dir.exists():
        print(f"❌ Error: Directory {data_dir} not found.")
        sys.exit(1)
        
    for item in _visible_subdirs(data_dir):
        # 1. Direct Git Repo
        if _is_git_repo(item):
            print(f"🎯 Direct Repo Detected : {item.name}")
            targets.append(item)
            continue
            
        # 2. Container Heuristics (Named corpus/lists, lacks root files, or
        #    contains multiple independent Git repos directly or one level deeper)
        is_container_by_name = any(x in item.name.lower() for x in _CONTAINER_NAME_MARKERS)
        has_root_files = any(child.is_file() for child in item.iterdir())
        is_git_container = _is_git_container(item) or _nested_git_repo_count(item) > 0
        
        if is_container_by_name or not has_root_files or is_git_container:
            container_repos = _expand_container(item)
            
            if container_repos:
                print(f"📦 Container Detected   : {item.name} (Found {len(container_repos)} repos inside)")
                targets.extend(container_repos)
        else:
            # 3. Direct Naked Repo (No .git, but has files like README.md, setup.py, etc.)
            print(f"🎯 Naked Repo Detected  : {item.name} (No .git folder)")
            targets.append(item)
                    
    return targets

def resolve_output_names(target_folders):
    """Map each target folder to a UNIQUE flat output-dir name.

    A repo keeps its bare basename when that name is unique across the whole scan
    set. When two targets share a basename -- a top-level `redis` (the C server)
    and `pypi_top_200/redis` (the redis-py client), or two unrelated projects both
    named `core` -- writing both to `output/<basename>` collides: with the
    resume/skip logic one silently overwrites or shadows the other (this dropped
    the real redis behind a tutorial stub in the v2.7.0 batch). Colliding names are
    disambiguated by their parent directory (`<parent>__<name>`), with a full-path
    slug fallback, so every repo lands in its own folder and none is ever dropped.
    """
    from collections import Counter

    counts = Counter(f.name for f in target_folders)
    names, used = {}, set()
    for f in target_folders:
        name = f.name if counts[f.name] == 1 else f"{f.parent.name}__{f.name}"
        if name in used:  # residual collision -> fuller relative-path slug
            name = "__".join(p for p in f.parts[-3:])
        base, n = name, 2
        while name in used:  # final uniqueness guarantee
            name, n = f"{base}__{n}", n + 1
        used.add(name)
        names[f] = name
    return names


def compress_artifacts(repo_output_dir):
    """
    Compresses large scan artifacts (_audit.json, _master.db, _graph.sqlite, _sarif.json, _sbom.json)
    with gzip to comply with GitHub's 100MB per-file limit and reduce overall archive size.
    """
    compressible_extensions = [
        "_galaxy_audit.json",
        "_galaxy_master.db",
        "_galaxy_graph.sqlite",
        "_galaxy_sarif.json",
        "_galaxy_sbom.json",
        "_galaxy_scanlog.txt",  # fleet timing telemetry sidecar (full engine stdout)
    ]
    for file_path in repo_output_dir.iterdir():
        if file_path.is_file() and not file_path.name.endswith(".gz"):
            if any(file_path.name.endswith(ext) for ext in compressible_extensions):
                gz_path = file_path.with_name(file_path.name + ".gz")
                try:
                    with open(file_path, "rb") as f_in:
                        with gzip.open(gz_path, "wb", compresslevel=6) as f_out:
                            shutil.copyfileobj(f_in, f_out)
                    file_path.unlink()
                    print(f"   📦 Compressed {file_path.name} -> {gz_path.name}")
                except Exception as e:
                    print(f"   ⚠️ Failed to compress {file_path.name}: {e}")

def _mem_available_bytes():
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) * 1024
    except OSError:
        pass
    return 8 << 30  # conservative fallback


def prewarm_repo(folder):
    """Fault the repo's bytes into the page cache with ONE sequential pass
    before the 16-worker pool goes to work.

    Why: the corpus lives on a spinning disk, and the v2.9.0 fleet telemetry
    showed cold mega-repos paying ~one full seek PER FILE under concurrent
    random reads (illumos-gate: 37k files -> 11.43 ms/file -> 425 cumulative
    worker-seconds blocked in 2_Disk_IO, exceeding its Optical Detector CPU).
    Sequential streaming turns those seeks into ~200MB/s reads; the workers
    then hit RAM. Byte-identical to an unwarmed scan by construction -- only
    page-cache state changes.

    Capped at 70% of MemAvailable so a corpus bigger than RAM doesn't evict
    its own head (LRU) while warming its tail.
    """
    cap = int(_mem_available_bytes() * 0.7)
    read = 0
    t0 = time.perf_counter()
    buf = bytearray(1 << 20)
    capped = False
    for root, _dirs, files in os.walk(folder):
        for name in files:
            if read >= cap:
                capped = True
                break
            try:
                with open(os.path.join(root, name), "rb", buffering=0) as f:
                    while True:
                        n = f.readinto(buf)
                        if not n:
                            break
                        read += n
                        if read >= cap:
                            capped = True
                            break
            except OSError:
                continue
        if capped:
            break
    dt = time.perf_counter() - t0
    note = " (capped at 70% MemAvailable)" if capped else ""
    print(f"   ♨️  PRE-WARM: {read / (1 << 20):,.0f} MB in {dt:.1f}s{note}")


def run_batch_scan(target_path=None, output_path=None, halt_on_error=False, compress=True, timing=True, prewarm=True):
    project_root = Path("/srv/storage_16tb/projects/gitgalaxy/v6")
    data_dir = Path(target_path) if target_path else Path("/srv/storage_16tb/projects/gitgalaxy/data") 
    output_dir = Path(output_path) if output_path else Path("/srv/storage_16tb/projects/gitgalaxy-raw-output/v2.4.6")

    output_dir.mkdir(parents=True, exist_ok=True)
    
    # 1. Initialize the Master Log File
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    master_log_path = output_dir / f"batch_scan_master_{timestamp}.log"
    
    # Redirect stdout to our TeeLogger
    tee = TeeLogger(master_log_path)
    sys.stdout = tee
    
    print(f"Output directory established at: {output_dir}")
    print(f"📜 Master Log File active at: {master_log_path}")

    target_folders = get_target_folders(data_dir)
    output_names = resolve_output_names(target_folders)  # collision-safe per-repo dirs
    total_folders = len(target_folders)

    print(f"\n🎯 Found {total_folders} total repositories/packages to scan.")
    
    if total_folders == 0:
        print("✅ No target folders found. Exiting.")
        sys.stdout = tee.terminal # Restore normal stdout
        tee.close()
        return
        
    print(f"🚀 Starting BATCH SCAN for all {total_folders} targets...\n")

    # ==========================================================================
    # ANOMALY INTERCEPTOR PATTERNS & STATE
    # ==========================================================================
    telemetry_pattern = re.compile(r"Processed\s+([\d,]+)\s+lines of code at\s+([\d,]+)\s+LOC/s")
    
    # regexes to catch specific log signatures emitted by GalaxyScope
    p_redos = re.compile(r"TIMEOUT GUILLOTINE: '([^']+)' exceeded")
    p_starvation = re.compile(r"TIMEOUT: (.+)") # Catches the worker starvation list
    p_slow = re.compile(r"SLOW PARSE DETECTED: '([^']+)' took ([\d\.]+) seconds")
    p_xray = re.compile(r"X-RAY TRIGGERED: Weaponized binary detected at '([^']+)'")
    p_typosquat = re.compile(r"TYPOSQUATTING DETECTED: (.+)")
    
    anomaly_report = {
        "failed_repos": [],
        "redos_timeouts": [],
        "slow_files": [],
        "xray_hits": [],
        "typosquat_hits": []
    }
    
    scan_results = []
    global_start_time = time.perf_counter()
    total_loc = 0
    halt_batch = False  # <--- The kill switch

    for index, folder in enumerate(target_folders, start=1):
        
        # Output folder per repo: collision-safe name (bare basename when unique,
        # <parent>__<name> when it would collide with another target -- see
        # resolve_output_names).
        repo_output_dir = output_dir / output_names[folder]
        repo_output_dir.mkdir(parents=True, exist_ok=True)
        
        # --- RESUME / SKIP LOGIC ---
        # Look for the GPU payload in the per-repo folder as final pipeline artifact indicator
        expected_output = repo_output_dir / f"{folder.name}_galaxy_gpu.json"
        if expected_output.exists():
            # Ensure any leftover uncompressed files get zipped
            if compress:
                compress_artifacts(repo_output_dir)
            print(f"\n⏭️  [{index}/{total_folders}] SKIPPING: '{folder.name}' (Already scanned at {repo_output_dir.name})")
            continue
            
        print("\n" + "="*60)
        if prewarm:
            prewarm_repo(folder)
        print(f"[{index}/{total_folders}] 🚀 IGNITING GALAXYOSCOPE FOR: {folder.name}")
        print(f"               Target Path: {folder.absolute()}")
        print(f"               Output Path: {repo_output_dir.absolute()}")
        print("="*60)
        
        repo_loc = 0
        repo_rate = 0
        scanlog = None  # closed in the finally below; survives engine-crash paths

        try:
            custom_env = os.environ.copy()
            custom_env["GITGALAXY_DATA_DIR"] = str(repo_output_dir)
            custom_env["GITGALAXY_LICENSE_KEY"] = "COMMUNITY_FREE_TIER"

            # FLEET TIMING TELEMETRY (default ON): --file-speed / --splicing-speed
            # print the per-phase and per-rule timing charts to stdout. Verified
            # zero-cost (+0.5% wall, within noise) and artifact-identical (charts
            # go to stdout only, never into audit/sarif/gpu/sbom). Each repo's
            # full engine stdout is persisted as <name>_galaxy_scanlog.txt so
            # aggregate_fleet_timing.py can build the fleet-wide timing corpus
            # offline; the raw log is the source of truth, parsing happens later.
            engine_argv = [sys.executable, "-m", "gitgalaxy.galaxyscope", str(folder.absolute()), "--output", str(repo_output_dir)]
            if timing:
                engine_argv += ["--file-speed", "--splicing-speed"]

            scanlog_path = repo_output_dir / f"{folder.name}_galaxy_scanlog.txt"
            scanlog = open(scanlog_path, "w", encoding="utf-8") if timing else None

            repo_start_time = time.perf_counter()
            process = subprocess.Popen(
                engine_argv,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                cwd=str(project_root),
                env=custom_env
            )

            # Stream output live, logging it and scanning it for errors
            for line in process.stdout:
                sys.stdout.write(line)
                if scanlog is not None:
                    scanlog.write(line)

                # Check for standard telemetry
                match = telemetry_pattern.search(line)
                if match:
                    repo_loc = int(match.group(1).replace(',', ''))
                    repo_rate = int(match.group(2).replace(',', ''))
                    continue
                
                # Check for anomalies
                if "TIMEOUT GUILLOTINE" in line:
                    m = p_redos.search(line)
                    if m: anomaly_report["redos_timeouts"].append((folder.name, m.group(1)))
                elif "TIMEOUT:" in line and "Worker Thread Starvation" not in line:
                    m = p_starvation.search(line)
                    if m: anomaly_report["redos_timeouts"].append((folder.name, m.group(1).strip()))
                elif "SLOW PARSE DETECTED" in line:
                    m = p_slow.search(line)
                    if m: anomaly_report["slow_files"].append((folder.name, m.group(1), m.group(2)))
                elif "X-RAY TRIGGERED" in line:
                    m = p_xray.search(line)
                    if m: anomaly_report["xray_hits"].append((folder.name, m.group(1)))
                elif "TYPOSQUATTING DETECTED" in line:
                    m = p_typosquat.search(line)
                    if m: anomaly_report["typosquat_hits"].append((folder.name, m.group(1)))

            process.wait()
            repo_wall_seconds = time.perf_counter() - repo_start_time
            if scanlog is not None:
                scanlog.close()
                scanlog = None

            if process.returncode == 0:
                print(f"\n✅ SUCCESS: {folder.name} completed.\n")
                if compress:
                    compress_artifacts(repo_output_dir)
                if repo_loc > 0 and repo_rate > 0:
                    engine_time = repo_loc / repo_rate
                    scan_results.append({
                        'name': folder.name,
                        'loc': repo_loc,
                        'rate': repo_rate,
                        'time': engine_time,
                        'wall': repo_wall_seconds  # harness-side wall (incl. process startup), for the fleet line-fit
                    })
                    total_loc += repo_loc
            else:
                print(f"\n❌ FAILURE: Error scanning {folder.name}. Engine crashed or aborted.\n")
                anomaly_report["failed_repos"].append(folder.name)
                if halt_on_error:
                    halt_batch = True
            
        except FileNotFoundError:
            print("\n❌ CRITICAL: Python executable not found. Are you in your galaxy_venv?\n")
            anomaly_report["failed_repos"].append(folder.name)
            if halt_on_error:
                halt_batch = True
        except Exception as e:
            print(f"\n❌ UNEXPECTED ERROR on {folder.name}: {e}\n")
            anomaly_report["failed_repos"].append(folder.name)
            if halt_on_error:
                halt_batch = True
        finally:
            if scanlog is not None:
                scanlog.close()  # keep the partial log -- crash tails are telemetry too

        if halt_batch:
            print(f"\n🛑 BATCH HALTED: Critical exception detected in '{folder.name}'. Stopping further scans.")
            break

    global_end_time = time.perf_counter()
    total_wall_clock_seconds = global_end_time - global_start_time

    # ==============================================================================
    # FINAL CLI REPORT & ANOMALY SUMMARY
    # ==============================================================================
    print("\n" + "="*80)
    if halt_batch:
        print("🛑 MISSION ABORTED: GALAXYOSCOPE BATCH TELEMETRY REPORT (INCOMPLETE)")
    else:
        print("MISSION COMPLETE: GALAXYOSCOPE BATCH TELEMETRY REPORT")
    print("="*80)
    
    if scan_results:
        scan_results.sort(key=lambda x: x['rate'], reverse=True)
        print(f"{'Rank':<5} | {'Repository':<30} | {'LOC Scanned':<12} | {'Rate (LOC/s)':<12} | {'Engine Time'}")
        print("-" * 80)
        for i, res in enumerate(scan_results, 1):
            name = res['name'] if len(res['name']) <= 28 else res['name'][:25] + "..." 
            print(f"{i:<5} | {name:<30} | {res['loc']:<12,} | {res['rate']:<12,} | {res['time']:.2f}s")
        print("-" * 80)
        
        global_avg_rate = total_loc / total_wall_clock_seconds if total_wall_clock_seconds > 0 else 0
        print(f"Total Repositories Scanned : {len(scan_results)}")
        print(f"Total LOC Scanned          : {total_loc:,}")
        print(f"Total Clock Time Taken     : {total_wall_clock_seconds:.2f} seconds")
        print(f"Global Average Scan Rate   : {global_avg_rate:,.0f} LOC/s")
    else:
        print("No telemetry data was collected. Check engine output for errors.")

    # --- THE ANOMALY AUDIT REPORT ---
    print("\n" + "="*80)
    print(" 🚨 BATCH ANOMALY & ERROR REPORT")
    print("="*80)
    
    if anomaly_report["failed_repos"]:
        print(f"❌ Failed Repositories ({len(anomaly_report['failed_repos'])}):")
        for repo in anomaly_report["failed_repos"]:
            print(f"   - {repo}")
    else:
        print("❌ Failed Repositories: 0")
        
    if anomaly_report["redos_timeouts"]:
        print(f"\n⏳ ReDoS / Saturation Timeouts ({len(anomaly_report['redos_timeouts'])} files):")
        for repo, file in anomaly_report["redos_timeouts"]:
            print(f"   - [{repo}] : {file}")
            
    if anomaly_report["slow_files"]:
        print(f"\n🐌 Slow Files > 10s ({len(anomaly_report['slow_files'])} files):")
        for repo, file, time_sec in anomaly_report["slow_files"]:
            print(f"   - [{repo}] : {file} ({time_sec}s)")
            
    if anomaly_report["xray_hits"]:
        print(f"\n☢️ X-Ray Weaponized Binaries ({len(anomaly_report['xray_hits'])} hits):")
        for repo, file in anomaly_report["xray_hits"]:
            print(f"   - [{repo}] : {file}")
            
    if anomaly_report["typosquat_hits"]:
        print(f"\n⚠️ Typosquatting Attempts ({len(anomaly_report['typosquat_hits'])} hits):")
        for repo, details in anomaly_report["typosquat_hits"]:
            print(f"   - [{repo}] : {details}")

    if not any(anomaly_report.values()):
        print("\n✅ Clean sweep! No timeouts, failures, or critical anomalies detected.")

    print("="*80)
    print(f"💾 Report saved to: {master_log_path}\n")

    # Restore normal stdout before exiting
    sys.stdout = tee.terminal
    tee.close()

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="GitGalaxy Batch Scanner")
    parser.add_argument("target", nargs="?", default="/srv/storage_16tb/projects/gitgalaxy/data", help="Folder containing repos to scan")
    parser.add_argument("--output", default="/srv/storage_16tb/projects/gitgalaxy-raw-output/v2.4.6", help="Output destination folder")
    parser.add_argument("--halt-on-error", action="store_true", help="Halt batch scan immediately if a repo scan fails")
    parser.add_argument("--no-compress", action="store_true", help="Disable automatic gzip compression of large artifacts")
    parser.add_argument("--no-timing", action="store_true", help="Disable fleet timing telemetry (--file-speed/--splicing-speed charts + per-repo scanlog sidecar)")
    parser.add_argument("--no-prewarm", action="store_true", help="Disable the sequential page-cache pre-warm before each scan (HDD seek-storm mitigation)")
    args = parser.parse_args()

    run_batch_scan(
        target_path=args.target,
        output_path=args.output,
        halt_on_error=args.halt_on_error,
        compress=not args.no_compress,
        timing=not args.no_timing,
        prewarm=not args.no_prewarm
    )