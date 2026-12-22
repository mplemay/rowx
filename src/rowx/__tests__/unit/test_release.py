import sys
from importlib.util import module_from_spec, spec_from_file_location
from os import environ
from pathlib import Path
from shutil import copy2, which
from subprocess import run  # ruff: ignore[suspicious-subprocess-import]
from tomllib import loads as load_toml
from typing import Final, Protocol, cast

import pytest

REPO: Final[Path] = Path(__file__).resolve().parents[4]
SCRIPT: Final[Path] = REPO / "scripts" / "release.py"
RELEASE_MODULE: Final[str] = "rowx_test_release"
# the bump tests copy the real tree, so their versions follow its current one
CURRENT_VERSION: Final[str] = str(
    load_toml((REPO / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
)
NEW_VERSION: Final[str] = f"{CURRENT_VERSION.rpartition('.')[0]}.{int(CURRENT_VERSION.rpartition('.')[2]) + 1}"
HEAD_SHA: Final[str] = "abc123"
OTHER_SHA: Final[str] = "def456"
RELEASE_DAY: Final[str] = "2026-01-03"
RELEASE_INSTANT: Final[str] = "2026-01-03T12:00:00Z"
TREE_FILES: Final[tuple[str, ...]] = (
    "pyproject.toml",
    "Cargo.toml",
    "Cargo.lock",
    "uv.lock",
    "fuzz/Cargo.lock",
    "packages/rowx-core/pyproject.toml",
    "packages/rowx-postgres/pyproject.toml",
    "packages/rowx-embedded/pyproject.toml",
    "packages/rowx-sqlite/pyproject.toml",
    "packages/rowx-embedded/Cargo.toml",
    "packages/rowx-embedded/crates/rowx-embedded-host/Cargo.toml",
    "docs/changelog.md",
    "docs/packages.md",
    "docs/contributing/decisions.md",
)


class _Plan(Protocol):
    @property
    def action(self) -> str: ...

    @property
    def version(self) -> str: ...


class _Validator(Protocol):
    def __call__(self) -> int: ...


class _ChangelogPlan(Protocol):
    @property
    def tag(self) -> str | None: ...

    @property
    def rewrite_top_date(self) -> bool: ...

    @property
    def through(self) -> str | None: ...


class _Release(Protocol):
    def bump(self, root: Path, new_version: str) -> None: ...

    def tag_plan(self, *, head_version: str, parent_version: str, head_sha: str, tag_sha: str | None) -> _Plan: ...

    def changelog_plan(
        self, *, version: str, tag_commit: str | None, release_commit: str | None = None
    ) -> _ChangelogPlan: ...

    def replace_top_heading_date(self, text: str, day: str) -> str: ...

    def release_committer_date(self, day: str) -> str: ...

    def render_changelog(self, root: Path, *, top_date: str | None = None) -> str: ...


def _load_release() -> _Release:
    spec = spec_from_file_location(RELEASE_MODULE, SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = module_from_spec(spec)
    sys.modules[RELEASE_MODULE] = module
    spec.loader.exec_module(module)
    return cast("_Release", module)


RELEASE: Final[_Release] = _load_release()


def _copy_tree(destination: Path) -> None:
    for relative in TREE_FILES:
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        copy2(REPO / relative, target)


def _without_anchors(text: str, version: str) -> str:
    return text.replace(f"under one version ({version})", "VERSION").replace(f"This tree is version {version}.", "TREE")


def test_bump_updates_lockstep_versions(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _copy_tree(tmp_path)
    RELEASE.bump(tmp_path, NEW_VERSION)
    project = (tmp_path / "pyproject.toml").read_text(encoding="utf-8")
    assert f'version = "{NEW_VERSION}"' in project
    assert f"rowx-core=={NEW_VERSION}" in project
    assert f"rowx-postgres=={CURRENT_VERSION}" not in project
    assert f"rowx-embedded=={CURRENT_VERSION}" not in project
    assert f"rowx-sqlite=={CURRENT_VERSION}" not in project
    assert project.count(f"rowx-sqlite=={NEW_VERSION}") == 2
    for package in ("rowx-core", "rowx-postgres", "rowx-embedded", "rowx-sqlite"):
        text = (tmp_path / "packages" / package / "pyproject.toml").read_text(encoding="utf-8")
        assert f'version = "{NEW_VERSION}"' in text
        assert f"=={CURRENT_VERSION}" not in text
    sqlite = (tmp_path / "packages/rowx-sqlite/pyproject.toml").read_text(encoding="utf-8")
    assert f"rowx-core=={NEW_VERSION}" in sqlite
    lock = (tmp_path / "uv.lock").read_text(encoding="utf-8")
    assert f'name = "rowx-sqlite"\nversion = "{NEW_VERSION}"' in lock
    cargo_lock = (tmp_path / "Cargo.lock").read_text(encoding="utf-8")
    assert f'name = "rowx-sqlite"\nversion = "{NEW_VERSION}"' in cargo_lock
    assert f'name = "rowx-sqlite-py"\nversion = "{NEW_VERSION}"' in cargo_lock
    fuzz = (tmp_path / "fuzz/Cargo.lock").read_text(encoding="utf-8")
    assert f'name = "rowx-core"\nversion = "{NEW_VERSION}"' in fuzz
    assert f'name = "rowx-postgres"\nversion = "{NEW_VERSION}"' in fuzz
    monkeypatch.setenv("EVENT_NAME", "pull_request")
    monkeypatch.delenv("TAG_NAME", raising=False)
    validator = REPO / "scripts" / "validate-release-versions.py"
    spec = spec_from_file_location("rowx_test_release_validator", validator)
    assert spec is not None
    assert spec.loader is not None
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    main = cast("_Validator", module.__dict__["main"])
    monkeypatch.setattr(sys, "argv", [str(validator), "--root", str(tmp_path)])
    assert main() == 0


def test_bump_rejects_version_that_is_not_greater(tmp_path: Path) -> None:
    project = tmp_path / "pyproject.toml"
    project.write_text('[project]\nversion = "0.4.2"\n', encoding="utf-8")
    for version in ("0.4.2", "0.4.1", "0.0.0"):
        with pytest.raises(SystemExit, match="not greater"):
            RELEASE.bump(tmp_path, version)
    for version in ("0.4.3rc1", "v0.4.3", "1.2"):
        with pytest.raises(SystemExit, match="stable"):
            RELEASE.bump(tmp_path, version)
    assert project.read_text(encoding="utf-8") == '[project]\nversion = "0.4.2"\n'


def test_bump_leaves_the_changelog(tmp_path: Path) -> None:
    _copy_tree(tmp_path)
    original = (tmp_path / "docs/changelog.md").read_text(encoding="utf-8")
    RELEASE.bump(tmp_path, NEW_VERSION)
    assert (tmp_path / "docs/changelog.md").read_text(encoding="utf-8") == original


def test_bump_updates_only_packages_md_anchors(tmp_path: Path) -> None:
    _copy_tree(tmp_path)
    original = (tmp_path / "docs/packages.md").read_text(encoding="utf-8")
    decisions = (tmp_path / "docs/contributing/decisions.md").read_text(encoding="utf-8")
    RELEASE.bump(tmp_path, NEW_VERSION)
    updated = (tmp_path / "docs/packages.md").read_text(encoding="utf-8")
    assert _without_anchors(updated, NEW_VERSION) == _without_anchors(original, CURRENT_VERSION)
    assert f"under one version ({NEW_VERSION})" in updated
    assert f"This tree is version {NEW_VERSION}." in updated
    assert "0.4.2 added `rowx-embedded`" in updated
    assert (tmp_path / "docs/contributing/decisions.md").read_text(encoding="utf-8") == decisions


def test_tag_plan_skips_when_version_unchanged() -> None:
    plan = RELEASE.tag_plan(head_version="0.4.2", parent_version="0.4.2", head_sha=HEAD_SHA, tag_sha=OTHER_SHA)
    assert plan.action == "skip"


def test_tag_plan_emits_version_when_parent_differs() -> None:
    plan = RELEASE.tag_plan(head_version=NEW_VERSION, parent_version="0.4.2", head_sha=HEAD_SHA, tag_sha=None)
    assert plan.action == "tag"
    assert plan.version == NEW_VERSION
    already = RELEASE.tag_plan(head_version=NEW_VERSION, parent_version="0.4.2", head_sha=HEAD_SHA, tag_sha=HEAD_SHA)
    assert already.action == "skip"


def test_tag_plan_refuses_when_tag_points_elsewhere() -> None:
    with pytest.raises(SystemExit, match="already points at"):
        RELEASE.tag_plan(head_version=NEW_VERSION, parent_version="0.4.2", head_sha=HEAD_SHA, tag_sha=OTHER_SHA)


def test_changelog_plan_stops_at_the_tag_when_it_points_at_head() -> None:
    plan = RELEASE.changelog_plan(version=NEW_VERSION, tag_commit=HEAD_SHA)
    assert plan.tag is None
    assert plan.rewrite_top_date is False
    assert plan.through == HEAD_SHA


def test_changelog_plan_uses_a_virtual_tag_when_the_tag_is_missing() -> None:
    plan = RELEASE.changelog_plan(version=NEW_VERSION, tag_commit=None)
    assert plan.tag == f"v{NEW_VERSION}"
    assert plan.rewrite_top_date is True
    assert plan.through is None


def test_changelog_plan_stops_at_the_release_commit_when_the_tag_is_missing() -> None:
    plan = RELEASE.changelog_plan(version=NEW_VERSION, tag_commit=None, release_commit=OTHER_SHA)
    assert plan.tag == f"v{NEW_VERSION}"
    assert plan.rewrite_top_date is True
    assert plan.through == OTHER_SHA


def test_changelog_plan_stops_at_an_older_tag() -> None:
    plan = RELEASE.changelog_plan(version="0.4.2", tag_commit=OTHER_SHA)
    assert plan.tag is None
    assert plan.rewrite_top_date is False
    assert plan.through == OTHER_SHA


def test_replace_top_heading_date_changes_only_the_first_date() -> None:
    text = (
        "# Changelog\n\n"
        "## [0.4.3](https://example.com/compare/v0.4.2...v0.4.3) - 2026-01-01\n\n"
        "## [0.4.2](https://example.com) - 2026-11-16\n"
    )
    updated = RELEASE.replace_top_heading_date(text, RELEASE_DAY)
    assert updated.startswith("# Changelog\n\n## [0.4.3](https://example.com/compare/v0.4.2...v0.4.3) - 2026-01-03\n")
    assert "## [0.4.2](https://example.com) - 2026-11-16\n" in updated


def test_release_committer_date_is_noon_utc() -> None:
    assert RELEASE.release_committer_date(RELEASE_DAY) == RELEASE_INSTANT


def test_render_omits_commits_after_the_current_tag(tmp_path: Path) -> None:
    root = _changelog_repo(tmp_path)
    (root / "feature.txt").write_text("one\n", encoding="utf-8")
    _commit(root, "feat: add the first feature", "2026-01-01T12:00:00Z")
    _git(root, "tag", "v0.1.0")
    released = RELEASE.render_changelog(root)
    (root / "feature.txt").write_text("two\n", encoding="utf-8")
    _commit(root, "feat: add the next feature", "2026-01-02T12:00:00Z")
    assert RELEASE.render_changelog(root) == released
    assert "next feature" not in released


def _changelog_repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "docs").mkdir()
    copy2(REPO / "cliff.toml", root / "cliff.toml")
    (root / "pyproject.toml").write_text('[project]\nname = "demo"\nversion = "0.1.0"\n', encoding="utf-8")
    _git(root, "init", "-b", "main")
    return root


def test_virtual_tag_render_matches_the_tagged_commit(tmp_path: Path) -> None:
    root = _changelog_repo(tmp_path)
    (root / "feature.txt").write_text("one\n", encoding="utf-8")
    _commit(root, "feat: add the first feature", "2026-01-01T12:00:00Z")
    _git(root, "tag", "v0.1.0")
    (root / "feature.txt").write_text("two\n", encoding="utf-8")
    _commit(root, "feat: add the next feature", "2026-01-02T12:00:00Z")
    (root / "pyproject.toml").write_text('[project]\nname = "demo"\nversion = "0.1.1"\n', encoding="utf-8")
    before_commit = RELEASE.render_changelog(root, top_date=RELEASE_DAY)
    (root / "docs" / "changelog.md").write_text(before_commit, encoding="utf-8")
    _commit(root, "ci: release 0.1.1", RELEASE_INSTANT)
    before_tag = RELEASE.render_changelog(root)
    assert before_tag == before_commit
    _git(root, "tag", "v0.1.1")
    after_tag = RELEASE.render_changelog(root)
    assert after_tag == before_commit
    assert f" - {RELEASE_DAY}" in after_tag.split("## [0.1.0]", maxsplit=1)[0]


def _set_version(root: Path, version: str) -> None:
    (root / "pyproject.toml").write_text(f'[project]\nname = "demo"\nversion = "{version}"\n', encoding="utf-8")


def _untagged_release_repo(tmp_path: Path) -> tuple[Path, str]:
    # main is left at the release branch point; release/0.1.1 holds the bumped version and its changelog
    root = _changelog_repo(tmp_path)
    (root / "feature.txt").write_text("one\n", encoding="utf-8")
    _commit(root, "feat: add the first feature", "2026-01-01T12:00:00Z")
    _git(root, "tag", "v0.1.0")
    (root / "feature.txt").write_text("two\n", encoding="utf-8")
    _commit(root, "fix: mend the first feature", "2026-01-02T12:00:00Z")
    _git(root, "checkout", "-b", "release/0.1.1")
    _set_version(root, "0.1.1")
    committed = RELEASE.render_changelog(root, top_date=RELEASE_DAY)
    (root / "docs" / "changelog.md").write_text(committed, encoding="utf-8")
    _commit(root, "ci: release 0.1.1", RELEASE_INSTANT)
    return root, committed


def test_untagged_render_ignores_commits_after_the_release_commit(tmp_path: Path) -> None:
    root, committed = _untagged_release_repo(tmp_path)
    (root / "feature.txt").write_text("three\n", encoding="utf-8")
    _commit(root, "feat: add the next feature", "2026-01-10T12:00:00Z")
    (root / "feature.txt").write_text("four\n", encoding="utf-8")
    _commit(root, "fix: probe", "2026-01-11T12:00:00Z")
    assert RELEASE.render_changelog(root) == committed


def test_untagged_render_follows_a_release_pull_request_merge(tmp_path: Path) -> None:
    root, committed = _untagged_release_repo(tmp_path)
    _git(root, "checkout", "main")
    (root / "other.txt").write_text("main moved\n", encoding="utf-8")
    _commit(root, "feat: land while the release is open", "2026-01-04T12:00:00Z")
    # like the pull request ref: main is the first parent and the release branch the second
    _git(root, "merge", "--no-ff", "--no-commit", "release/0.1.1")
    _commit(root, "Merge release/0.1.1 into main", "2026-01-09T12:00:00Z")
    assert RELEASE.render_changelog(root) == committed


def test_untagged_render_matches_a_squash_merged_release(tmp_path: Path) -> None:
    root, committed = _untagged_release_repo(tmp_path)
    _git(root, "checkout", "main")
    _git(root, "merge", "--squash", "release/0.1.1")
    _commit(root, "ci: release 0.1.1", "2026-01-03T20:00:00Z")
    (root / "other.txt").write_text("later\n", encoding="utf-8")
    _commit(root, "feat: add the next feature", "2026-01-10T12:00:00Z")
    assert RELEASE.render_changelog(root) == committed


def test_untagged_render_refuses_a_shallow_clone(tmp_path: Path) -> None:
    root, _ = _untagged_release_repo(tmp_path)
    shallow = tmp_path / "shallow"
    _git(tmp_path, "clone", "--depth", "1", root.as_uri(), str(shallow))
    with pytest.raises(SystemExit, match="shallow clone"):
        RELEASE.render_changelog(shallow)


def test_render_changelog_wraps_long_entries_like_the_lint_hook(tmp_path: Path) -> None:
    root = _changelog_repo(tmp_path)
    (root / "feature.txt").write_text("one\n", encoding="utf-8")
    _commit(root, f"feat: add{' a long feature' * 10}", "2026-01-01T12:00:00Z")
    lines = RELEASE.render_changelog(root, top_date=RELEASE_DAY).splitlines()
    assert any(line.startswith("- Add a long feature") for line in lines)
    assert max(len(line) for line in lines if "long" in line) <= 120


def test_publish_jobs_attest_the_files_they_upload() -> None:
    workflow = (REPO / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    # the attest action does not look inside a bare directory, so each path must be the glob uv publish uploads
    attested = [line.split("paths: ")[1] for line in workflow.splitlines() if line.strip().startswith("paths: dist/")]
    published = [line.split('"')[1] for line in workflow.splitlines() if "run: uv publish " in line]
    assert attested == published
    assert len(published) == 5


def _git_executable() -> str:
    executable = which("git")
    if executable is None:
        message = "git is required"
        raise AssertionError(message)
    return executable


def _git(root: Path, *args: str) -> str:
    completed = run(  # ruff: ignore[subprocess-without-shell-equals-true]
        [_git_executable(), "-c", "user.email=release-test@example.com", "-c", "user.name=Release Test", *args],
        cwd=root,
        check=False,
        capture_output=True,
        text=True,
    )
    if completed.returncode != 0:
        message = completed.stderr.strip() or completed.stdout.strip()
        raise AssertionError(message)
    return completed.stdout


def _commit(root: Path, message: str, date: str) -> None:
    _git(root, "add", "--all")
    env = environ.copy()
    env["GIT_AUTHOR_DATE"] = date
    env["GIT_COMMITTER_DATE"] = date
    completed = run(  # ruff: ignore[subprocess-without-shell-equals-true]
        [
            _git_executable(),
            "-c",
            "user.email=release-test@example.com",
            "-c",
            "user.name=Release Test",
            "commit",
            "-m",
            message,
        ],
        cwd=root,
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    if completed.returncode != 0:
        detail = completed.stderr.strip() or completed.stdout.strip()
        raise AssertionError(detail)
