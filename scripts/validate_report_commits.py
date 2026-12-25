#!/usr/bin/env python3
"""Verify evaluation commits and current behavioral evidence freshness."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = Path(__file__).resolve().parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from validate_skills import parse_frontmatter


def load_json(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("report must be a JSON object")
    return value


def commit_error(commit: str, root: Path) -> str | None:
    exists = subprocess.run(
        ["git", "cat-file", "-e", f"{commit}^{{commit}}"],
        cwd=root,
        check=False,
        capture_output=True,
    )
    if exists.returncode:
        return "commit is not available in the repository"
    ancestor = subprocess.run(
        ["git", "merge-base", "--is-ancestor", commit, "HEAD"],
        cwd=root,
        check=False,
        capture_output=True,
    )
    if ancestor.returncode:
        return "commit is not an ancestor of HEAD"
    return None


def commit_errors(commits: list[str], root: Path) -> dict[str, str | None]:
    """commit_error() for many commits with two Git calls instead of two per commit."""
    unique = list(dict.fromkeys(commits))
    if not unique:
        return {}
    resolved = subprocess.run(
        ["git", "cat-file", "--batch-check=%(objectname) %(objecttype)"],
        cwd=root,
        check=False,
        capture_output=True,
        text=True,
        input="".join(f"{commit}^{{commit}}\n" for commit in unique),
    )
    history = subprocess.run(
        ["git", "rev-list", "HEAD"], cwd=root, check=False, capture_output=True, text=True
    )
    lines = resolved.stdout.splitlines()
    if resolved.returncode or history.returncode or len(lines) != len(unique):
        return {commit: commit_error(commit, root) for commit in unique}
    ancestors = set(history.stdout.split())
    results: dict[str, str | None] = {}
    for commit, line in zip(unique, lines):
        name, _, kind = line.partition(" ")
        if kind != "commit":
            results[commit] = "commit is not available in the repository"
        elif name not in ancestors:
            results[commit] = "commit is not an ancestor of HEAD"
        else:
            results[commit] = None
    return results


def report_paths(root: Path) -> list[Path]:
    paths = sorted((root / "evals" / "results").rglob("*.json"))
    routing = sorted((root / "evals" / "routing" / "results").glob("*.json"))
    paths.extend(path for path in routing if not path.name.endswith(".response.json"))
    return paths


def current_behavioral_reports(root: Path) -> list[tuple[Path, dict[str, Any]]]:
    """Return the unsuperseded behavioral report in every case/lineage chain."""
    reports: list[tuple[Path, dict[str, Any]]] = []
    for path in sorted((root / "evals" / "results").rglob("*.json")):
        reports.append((path.resolve(), load_json(path)))
    superseded = {
        (root / report["supersedes"]).resolve()
        for _, report in reports
        if report.get("supersedes")
    }
    return [(path, report) for path, report in reports if path not in superseded]


def report_skills(report: dict[str, Any], root: Path) -> list[str]:
    case_path = root / report["case_path"]
    definition = load_json(case_path)
    if report.get("case_type") == "case":
        skill = definition["skill"]
        if not isinstance(skill, str):
            raise ValueError("case skill must be a string")
        return [skill]
    skills = definition["skills"]
    if not isinstance(skills, list) or not all(isinstance(item, str) for item in skills):
        raise ValueError("journey skills must be a string list")
    return skills


class WorkingTreeDiff:
    """Answer "did this path change since commit X?" with one Git call per commit.

    The checks below compare many paths against a few commits. Asking Git once
    per commit for every changed path, and once for every untracked path, gives
    the same answers as one `git diff --quiet` and `git ls-files` per path at a
    fraction of the process starts.
    """

    def __init__(self, root: Path) -> None:
        self.root = root
        self._changed: dict[str, tuple[frozenset[str], str | None]] = {}
        self._untracked: tuple[frozenset[str], str | None] | None = None

    def _git_paths(self, args: list[str], failure: str) -> tuple[frozenset[str], str | None]:
        result = subprocess.run(
            ["git", *args], cwd=self.root, check=False, capture_output=True
        )
        if result.returncode:
            return frozenset(), result.stderr.decode(errors="replace").strip() or failure
        return frozenset(item.decode() for item in result.stdout.split(b"\0") if item), None

    def changed(self, commit: str) -> tuple[frozenset[str], str | None]:
        if commit not in self._changed:
            self._changed[commit] = self._git_paths(
                ["diff", "--name-only", "--no-renames", "-z", commit, "--"],
                "git diff failed",
            )
        return self._changed[commit]

    def untracked(self) -> tuple[frozenset[str], str | None]:
        if self._untracked is None:
            self._untracked = self._git_paths(
                ["ls-files", "--others", "--exclude-standard", "-z"],
                "git ls-files failed",
            )
        return self._untracked


def _covers(paths: frozenset[str], relative: str) -> bool:
    prefix = relative.rstrip("/")
    return any(path == prefix or path.startswith(prefix + "/") for path in paths)


def repository_path_changed(
    commit: str, relative: str, root: Path, tree: WorkingTreeDiff | None = None
) -> tuple[bool, str | None]:
    """Compare a tested path with the current tracked and untracked tree."""
    tree = tree or WorkingTreeDiff(root)
    changed, error = tree.changed(commit)
    if error:
        return False, error
    untracked, error = tree.untracked()
    if error:
        return False, error
    return _covers(changed, relative) or _covers(untracked, relative), None


def skill_content_changed(
    commit: str, skill: str, root: Path, tree: WorkingTreeDiff | None = None
) -> tuple[bool, str | None]:
    return repository_path_changed(commit, f"skills/{skill}", root, tree)


def validate_current_behavioral_freshness(root: Path = ROOT) -> tuple[int, list[str]]:
    """Require each current report to test the present contents of every target skill."""
    root = root.resolve()
    errors: list[str] = []
    tree = WorkingTreeDiff(root)
    current = current_behavioral_reports(root)
    for path, report in current:
        try:
            commit = report["run"]["repository_commit"]
            case_path = report["case_path"]
            skills = report_skills(report, root)
        except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError) as error:
            errors.append(f"{path.relative_to(root)} cannot resolve tested skills: {error}")
            continue
        definition_changed, definition_error = repository_path_changed(
            commit, case_path, root, tree
        )
        if definition_error:
            errors.append(
                f"{path.relative_to(root)} cannot compare {case_path} at {commit}: "
                f"{definition_error}"
            )
        elif definition_changed:
            errors.append(
                f"{path.relative_to(root)} is stale: {case_path} differs from tested "
                f"commit {commit}"
            )
        for skill in skills:
            changed, comparison_error = skill_content_changed(commit, skill, root, tree)
            if comparison_error:
                errors.append(
                    f"{path.relative_to(root)} cannot compare skills/{skill} at {commit}: "
                    f"{comparison_error}"
                )
            elif changed:
                errors.append(
                    f"{path.relative_to(root)} is stale: skills/{skill} differs from "
                    f"tested commit {commit}"
                )
    return len(current), errors


def current_routing_reports(root: Path) -> list[tuple[Path, dict[str, Any]]]:
    paths = sorted((root / "evals" / "routing" / "results").glob("*.json"))
    reports = [
        (path.resolve(), load_json(path))
        for path in paths
        if not path.name.endswith(".response.json")
    ]
    superseded = {
        (root / report["supersedes"]).resolve()
        for _, report in reports
        if report.get("supersedes")
    }
    return [(path, report) for path, report in reports if path not in superseded]


def current_routing_metadata(root: Path) -> list[tuple[str, str]]:
    metadata: list[tuple[str, str]] = []
    for path in sorted((root / "skills").glob("*/SKILL.md")):
        frontmatter, _body, errors = parse_frontmatter(path.read_text(encoding="utf-8"))
        if errors:
            raise ValueError(f"{path.relative_to(root)}: {'; '.join(errors)}")
        metadata.append((frontmatter["name"], frontmatter["description"]))
    return metadata


def blobs_at_commit(commit: str, paths: list[str], root: Path) -> list[str]:
    """Read several files at one commit with a single `git cat-file --batch`."""
    if not paths:
        return []
    result = subprocess.run(
        ["git", "cat-file", "--batch"],
        cwd=root,
        check=False,
        capture_output=True,
        input="".join(f"{commit}:{path}\n" for path in paths).encode(),
    )
    if result.returncode:
        raise OSError(result.stderr.decode(errors="replace").strip() or "git cat-file failed")
    out, texts, offset = result.stdout, [], 0
    for path in paths:
        end = out.index(b"\n", offset)
        header = out[offset:end].decode(errors="replace").split()
        offset = end + 1
        if len(header) != 3 or header[1] != "blob":
            raise OSError(f"git show failed for {path}")
        size = int(header[2])
        texts.append(out[offset : offset + size].decode("utf-8"))
        offset += size + 1
    return texts


def routing_metadata_at_commit(commit: str, root: Path) -> list[tuple[str, str]]:
    listed = subprocess.run(
        ["git", "ls-tree", "-r", "--name-only", commit, "--", "skills"],
        cwd=root,
        check=False,
        capture_output=True,
        text=True,
    )
    if listed.returncode:
        raise OSError(listed.stderr.strip() or "git ls-tree failed")
    paths = sorted(
        item
        for item in listed.stdout.splitlines()
        if item.startswith("skills/") and item.count("/") == 2 and item.endswith("/SKILL.md")
    )
    metadata: list[tuple[str, str]] = []
    for path, text in zip(paths, blobs_at_commit(commit, paths, root)):
        frontmatter, _body, errors = parse_frontmatter(text)
        if errors:
            raise ValueError(f"{path} at {commit}: {'; '.join(errors)}")
        metadata.append((frontmatter["name"], frontmatter["description"]))
    return metadata


def validate_current_routing_freshness(root: Path = ROOT) -> tuple[int, list[str]]:
    """Bind each current routing report to its corpus and installed routing metadata."""
    root = root.resolve()
    errors: list[str] = []
    current = current_routing_reports(root)
    try:
        present_metadata = current_routing_metadata(root)
    except (OSError, ValueError, KeyError) as error:
        return len(current), [f"cannot read current routing metadata: {error}"]
    metadata_cache: dict[str, list[tuple[str, str]]] = {}
    tree = WorkingTreeDiff(root)
    for path, report in current:
        try:
            commit = report["run"]["repository_commit"]
            corpus_path = report["corpus_path"]
            if commit not in metadata_cache:
                metadata_cache[commit] = routing_metadata_at_commit(commit, root)
        except (OSError, ValueError, KeyError, TypeError) as error:
            errors.append(f"{path.relative_to(root)} cannot resolve routing inputs: {error}")
            continue
        corpus_changed, corpus_error = repository_path_changed(
            commit, corpus_path, root, tree
        )
        if corpus_error:
            errors.append(
                f"{path.relative_to(root)} cannot compare {corpus_path} at {commit}: "
                f"{corpus_error}"
            )
        elif corpus_changed:
            errors.append(
                f"{path.relative_to(root)} is stale: {corpus_path} differs from tested "
                f"commit {commit}"
            )
        if metadata_cache[commit] != present_metadata:
            errors.append(
                f"{path.relative_to(root)} is stale: installed skill names or descriptions "
                f"differ from tested commit {commit}"
            )
    return len(current), errors


def validate_report_commits(root: Path = ROOT) -> tuple[int, list[str]]:
    errors: list[str] = []
    references: list[tuple[Path, str]] = []
    for path in report_paths(root):
        try:
            report = load_json(path)
            commit = report["run"]["repository_commit"]
            if not isinstance(commit, str):
                raise ValueError("run.repository_commit must be a string")
        except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError) as error:
            errors.append(f"{path.relative_to(root)} cannot resolve commit: {error}")
            continue
        references.append((path, commit))
    checked = commit_errors([commit for _, commit in references], root)
    for path, commit in references:
        if checked[commit]:
            errors.append(
                f"{path.relative_to(root)} references {commit}: {checked[commit]}"
            )
    return len(checked), errors


def main() -> int:
    try:
        count, errors = validate_report_commits()
        current_count, freshness_errors = validate_current_behavioral_freshness()
        routing_count, routing_freshness_errors = validate_current_routing_freshness()
    except OSError as error:
        print(f"FAIL cannot inspect Git history: {error}")
        return 1
    for error in errors + freshness_errors + routing_freshness_errors:
        print(f"FAIL {error}")
    print(f"\nVerified {count} unique evaluation commits; {len(errors)} invalid references.")
    print(
        f"Verified {current_count} current behavioral reports against present definitions "
        f"and skill content; "
        f"{len(freshness_errors)} stale."
    )
    print(
        f"Verified {routing_count} current routing reports against frozen corpora and "
        f"installed metadata; {len(routing_freshness_errors)} stale."
    )
    return 1 if errors or freshness_errors or routing_freshness_errors else 0


if __name__ == "__main__":
    sys.exit(main())
