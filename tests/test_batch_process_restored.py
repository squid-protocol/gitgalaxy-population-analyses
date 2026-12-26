import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from batch_process_restored import get_target_folders, resolve_output_names


def _make_git_repo(path: Path, *, worktree_file: bool = False) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    if worktree_file:
        (path / ".git").write_text("gitdir: /tmp/fake-worktree\n", encoding="utf-8")
    else:
        (path / ".git").mkdir(exist_ok=True)
    (path / "README.md").write_text("# repo\n", encoding="utf-8")
    return path


def _make_naked_repo(path: Path, *, with_root_files: bool = True) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    if with_root_files:
        (path / "README.md").write_text("# naked\n", encoding="utf-8")
        (path / "setup.py").write_text("from setuptools import setup\n", encoding="utf-8")
    (path / "src").mkdir(exist_ok=True)
    (path / "src" / "app.py").write_text("def main(): pass\n", encoding="utf-8")
    return path


def test_direct_git_repo_and_worktree_not_expanded(tmp_path):
    """A direct git repo (even with many submodules inside) stays a single target."""
    repo = _make_git_repo(tmp_path / "monorepo")
    for i in range(10):
        _make_git_repo(repo / "third_party" / f"sub_{i}")

    wt = _make_git_repo(tmp_path / "worktree_repo", worktree_file=True)

    targets = get_target_folders(tmp_path)
    assert targets == [repo, wt]


def test_naked_repo_stays_single_target(tmp_path):
    """A standard naked repo with root files and normal source subdirs is not split."""
    naked = _make_naked_repo(tmp_path / "tarball_app")
    (naked / "tests").mkdir()
    (naked / "docs").mkdir()

    targets = get_target_folders(tmp_path)
    assert targets == [naked]


def test_naked_repo_with_small_vendored_git_dir_not_split(tmp_path):
    """A naked repo with src/tests/docs plus a small vendor/ of 2 git dirs stays one target."""
    naked = _make_naked_repo(tmp_path / "app_with_vendor")
    (naked / "tests").mkdir()
    (naked / "docs").mkdir()
    _make_git_repo(naked / "vendor" / "dep_a")
    _make_git_repo(naked / "vendor" / "dep_b")

    targets = get_target_folders(tmp_path)
    assert targets == [naked]


def test_container_without_root_files_expands(tmp_path):
    """Existing behavior: a folder with no root files expands into its subdirectories."""
    container = tmp_path / "plain_bundle"
    r1 = _make_git_repo(container / "alpha")
    r2 = _make_naked_repo(container / "beta")

    targets = get_target_folders(tmp_path)
    assert targets == [r1, r2]


def test_named_container_with_root_files_expands(tmp_path):
    """Existing behavior: named containers (*_corpus, *top_200*, *_systems) expand even with loose files."""
    container = tmp_path / "pypi_top_200"
    container.mkdir()
    (container / "manifest.json").write_text("{}\n", encoding="utf-8")
    r1 = _make_naked_repo(container / "pkg_a")
    r2 = _make_naked_repo(container / "pkg_b", with_root_files=False)

    targets = get_target_folders(tmp_path)
    assert targets == [r1, r2]


def test_naked_repo_without_root_files_inside_container_not_drilled(tmp_path):
    """A naked repo inside a container that only has src/ (no root files) is kept intact."""
    container = tmp_path / "java_corpus"
    naked = _make_naked_repo(container / "legacy_java", with_root_files=False)

    targets = get_target_folders(tmp_path)
    assert targets == [naked]


def test_flat_git_container_with_loose_root_files_expands(tmp_path):
    """A multi-repo folder carrying loose output/DB files alongside git repos fans out."""
    bundle = tmp_path / "my_bundle"
    bundle.mkdir()
    (bundle / "merged_master.db").write_bytes(b"sqlite")
    (bundle / "notes.txt").write_text("summary\n", encoding="utf-8")
    r1 = _make_git_repo(bundle / "django")
    r2 = _make_git_repo(bundle / "celery")
    r3 = _make_git_repo(bundle / "flask")

    targets = get_target_folders(tmp_path)
    assert targets == [r2, r1, r3]


def test_mixed_container_with_loose_file_and_many_git_plus_naked_repos(tmp_path):
    """A container with loose files, >=5 git repos, and more naked repos still fans out."""
    bundle = tmp_path / "mixed_study"
    bundle.mkdir()
    (bundle / "index.db").write_bytes(b"sqlite")
    expected = []
    for i in range(5):
        expected.append(_make_git_repo(bundle / f"git_{i:02d}"))
    for i in range(8):
        expected.append(_make_naked_repo(bundle / f"naked_{i:02d}"))

    targets = get_target_folders(tmp_path)
    assert targets == sorted(expected)


def test_python_vendoring_hunt_layout_expands_nested_repos(tmp_path):
    """Regression test for squid-protocol/gitgalaxy#11657.

    python_vendoring_hunt/ has a loose top-level DB file (py_hunt_master.db) sitting
    beside a repos/ subdirectory containing 70 independently-git'd projects. It must
    fan out into the 70 individual repos rather than treating the bundle (or repos/)
    as a single mega-target.
    """
    hunt = tmp_path / "python_vendoring_hunt"
    hunt.mkdir()
    (hunt / "py_hunt_master.db").write_bytes(b"sqlite-db")
    repos_dir = hunt / "repos"
    expected = [
        _make_git_repo(repos_dir / name)
        for name in ("celery", "dbt-core", "django", "ipython", "langchain", "litellm", "mlflow")
    ]

    targets = get_target_folders(tmp_path)
    assert targets == expected


def test_nested_container_without_loose_files_also_expands_repos(tmp_path):
    """Even without a loose root file, wrapper/repos/<git repos> fans out to the inner repos."""
    wrapper = tmp_path / "study_wrapper"
    repos_dir = wrapper / "repos"
    r1 = _make_git_repo(repos_dir / "alpha")
    r2 = _make_git_repo(repos_dir / "beta")

    targets = get_target_folders(tmp_path)
    assert targets == [r1, r2]


def test_hidden_and_archives_dirs_ignored(tmp_path):
    """Hidden directories and _archives are ignored at both root and container levels."""
    (tmp_path / ".hidden").mkdir()
    (tmp_path / "_archives").mkdir()
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    (bundle / ".cache").mkdir()
    (bundle / "_archives").mkdir()
    r1 = _make_git_repo(bundle / "repo_a")
    r2 = _make_git_repo(bundle / "repo_b")

    targets = get_target_folders(tmp_path)
    assert targets == [r1, r2]


def test_resolve_output_names_handles_nested_collision(tmp_path):
    """Nested container repos colliding with top-level repos get unique output folder names."""
    top_django = _make_git_repo(tmp_path / "django")
    hunt = tmp_path / "python_vendoring_hunt"
    hunt.mkdir()
    (hunt / "py_hunt_master.db").write_bytes(b"sqlite")
    nested_django = _make_git_repo(hunt / "repos" / "django")
    nested_celery = _make_git_repo(hunt / "repos" / "celery")

    targets = get_target_folders(tmp_path)
    names = resolve_output_names(targets)
    assert len(set(names.values())) == 3
    assert names[nested_celery] == "celery"
    assert names[top_django] != names[nested_django]
