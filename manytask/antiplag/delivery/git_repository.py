"""Чтение локального bare-репозитория без checkout и исполнения hooks."""

import base64
import os
import re
import subprocess
from collections import defaultdict
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit

from ..models import AddedLine, Commit, Job
from .base import TaskScope
from .gitlab_api import Project


HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
MAX_BLOB = 4 * 1024 * 1024


def git_environment(token: str = "") -> dict[str, str]:
    """Не передавать секрет в аргументах, URL, логах или конфиге на диске."""
    env = {
        "PATH": os.environ.get("PATH", os.defpath),
        "LANG": "C.UTF-8",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_COUNT": "2",
        "GIT_CONFIG_KEY_0": "http.followRedirects",
        "GIT_CONFIG_VALUE_0": "false",
        "GIT_CONFIG_KEY_1": "core.hooksPath",
        "GIT_CONFIG_VALUE_1": os.devnull,
    }
    if token:
        authorization = base64.b64encode(f"oauth2:{token}".encode()).decode()
        env.update(
            {
                "GIT_CONFIG_COUNT": "3",
                "GIT_CONFIG_KEY_2": "http.extraHeader",
                "GIT_CONFIG_VALUE_2": f"Authorization: Basic {authorization}",
            }
        )
    return env


def added_lines(path: str, patch: str) -> Iterator[AddedLine]:
    """Получить номера и тексты добавлений из zero-context Git diff."""
    number = None
    for line in patch.split("\n"):
        if match := HUNK.match(line):
            number = int(match[1])
        elif number is not None and line.startswith("+"):
            yield AddedLine(path, number, line[1:])
            number += 1


@dataclass(frozen=True)
class RevisionSelection:
    sha: str
    branches: tuple[str, ...]


class GitRepository:
    def __init__(self, path: Path):
        self.path = path

    def command(
        self, *args: str, token: str = "", empty_on_no_match: bool = False, payload: bytes | None = None
    ) -> bytes:
        try:
            completed = subprocess.run(
                ["git", "--literal-pathspecs", "--git-dir", str(self.path), *args],
                env=git_environment(token),
                input=payload,
                capture_output=True,
                check=True,
                timeout=600,
            )
        except subprocess.CalledProcessError as error:
            if empty_on_no_match and error.returncode == 1:
                return b""
            raise ValueError(f"Git: ошибка операции {args[0]}") from None
        except (OSError, subprocess.SubprocessError):
            raise ValueError(f"Git: ошибка операции {args[0]}") from None
        return completed.stdout

    def text(self, *args: str) -> str:
        return self.command(*args).decode("utf-8", errors="replace")

    def refresh(self, remote: str, token: str) -> dict[str, str]:
        if not (self.path / "HEAD").exists():
            self.path.mkdir(mode=0o700, parents=True, exist_ok=True)
            self.command("init", "--bare", "--quiet")
        self.retain(self.heads())
        self.command(
            "fetch",
            "--quiet",
            "--prune",
            "--no-tags",
            "--no-auto-gc",
            remote,
            "+refs/heads/*:refs/heads/*",
            token=token,
        )
        heads = self.heads()
        self.retain(heads)
        return heads

    def retain(self, heads: dict[str, str]) -> None:
        for sha in set(heads.values()):
            self.command("update-ref", f"refs/antiplag/retained/{sha}", sha)

    def heads(self) -> dict[str, str]:
        refs = self.text("for-each-ref", "--format=%(objectname) %(refname:strip=2)", "refs/heads")
        return {branch: sha for sha, branch in (line.split(" ", 1) for line in refs.splitlines())}

    def baseline(self, tip: str, default_tip: str) -> str | None:
        """Отделить старт ветки задачи, включая ветку после обычного merge."""
        shared = self.command("merge-base", tip, default_tip, empty_on_no_match=True).decode().strip()
        if not shared:
            return None
        if shared != tip:
            return shared
        merges = self.text("rev-list", "--first-parent", "--merges", "--reverse", f"{tip}..{default_tip}")
        for merge in merges.splitlines():
            parents = self.text("show", "-s", "--format=%P", merge).split()
            previous = self.command("merge-base", tip, parents[0], empty_on_no_match=True).decode().strip()
            if previous and previous != tip:
                return previous
        return None

    def selections(
        self,
        scope: TaskScope,
        *,
        branch_pattern: str,
        tips: dict[str, list[str]],
        default_tip: str | None,
        previous_defaults: tuple[str, ...] = (),
        template_revision: str = "",
        shared_root: str = "",
    ) -> Iterator[RevisionSelection]:
        """Собрать историю выбранных веток и сохранить принадлежность коммитов к веткам."""
        from fnmatch import fnmatchcase

        membership: dict[str, set[str]] = defaultdict(set)
        template = template_revision if template_revision and self.contains(f"{template_revision}^{{commit}}") else ""
        projection_base = template or shared_root
        excluded = (f"^{projection_base}",) if projection_base else ()
        for branch, versions in sorted(tips.items()):
            if branch_pattern and not fnmatchcase(branch, branch_pattern):
                continue
            if scope.name and scope.branch_matches(branch):
                for tip in versions:
                    revisions = self.task_revisions(
                        tip, default_tip, previous_defaults, scope, template=projection_base
                    )
                    for sha in revisions:
                        membership[sha].add(branch)
            else:
                paths = ["--", scope.name] if scope.name else []
                for sha in self.text("rev-list", "--full-history", *versions, *excluded, *paths).splitlines():
                    membership[sha].add(branch)
        for sha, branches in membership.items():
            yield RevisionSelection(sha, tuple(sorted(branches)))

    def task_revisions(
        self,
        tip: str,
        default_tip: str | None,
        previous_defaults: tuple[str, ...],
        scope: TaskScope,
        *,
        template: str = "",
    ) -> list[str]:
        baseline = self.baseline(tip, default_tip) if default_tip else None
        if not baseline:
            observed = {
                base for default in previous_defaults if default != tip if (base := self.baseline(tip, default))
            }
            if observed:
                baseline = max(observed, key=lambda sha: int(self.text("rev-list", "--count", sha)))
        excluded = [f"^{sha}" for sha in (baseline, template) if sha]
        if excluded:
            return self.text("rev-list", "--full-history", tip, *excluded).splitlines()
        shared = (
            self.command("merge-base", tip, default_tip, empty_on_no_match=True).decode().strip() if default_tip else ""
        )
        if shared == tip:
            # При первом импорте уже слитой ветки граница корневых файлов неизвестна.
            roots = self.text("rev-list", "--max-parents=0", tip).splitlines()
            if roots == [tip]:
                return roots
            return self.text(
                "rev-list", "--full-history", tip, *(f"^{root}" for root in roots), "--", scope.name
            ).splitlines()
        return self.text("rev-list", "--full-history", tip).splitlines()

    def files(self, sha: str, scope: TaskScope, task_branch: bool) -> dict[str, str]:
        tree = self.text("ls-tree", "-rlz", sha)
        files = {}
        selected: list[tuple[str, str, int]] = []
        size_total = 0
        for entry in tree.strip("\0").split("\0") if tree else ():
            header, path = entry.split("\t", 1)
            mode, kind, oid, size = header.split()
            if kind != "blob" or mode not in ("100644", "100755") or int(size) > MAX_BLOB:
                continue
            if scope.includes(path, task_branch=task_branch):
                selected.append((path, oid, int(size)))
                size_total += int(size)
                if size_total >= 8 * MAX_BLOB or len(selected) >= 128:
                    files.update(self.blobs(selected))
                    selected.clear()
                    size_total = 0
        files.update(self.blobs(selected))
        return files

    def blobs(self, selected: list[tuple[str, str, int]]) -> dict[str, str]:
        """Читать подходящие blobs пачкой, без отдельного процесса на файл."""
        if not selected:
            return {}
        queries = "".join(f"{oid}\n" for _, oid, _ in selected).encode("ascii")
        content = self.command("cat-file", "--batch", payload=queries)
        cursor = 0
        files = {}
        for path, oid, size in selected:
            boundary = content.find(b"\n", cursor)
            if content[cursor:boundary] != f"{oid} blob {size}".encode("ascii"):
                raise ValueError("Git вернул неожиданные данные файла")
            start = boundary + 1
            buffer = content[start : start + size]
            if b"\0" not in buffer:
                files[path] = buffer.decode("utf-8", errors="replace")
            cursor = start + size + 1
        return files

    def changes(self, base: str, head: str) -> Iterator[tuple[str, ...]]:
        raw = self.text("diff", "--no-ext-diff", "--name-status", "-z", "-M", base, head, "--")
        fields = iter(raw.rstrip("\0").split("\0") if raw else ())
        for status in fields:
            old = next(fields)
            yield (old, next(fields)) if status.startswith(("R", "C")) else (old,)

    def diff(self, base: str, head: str, changed: tuple[tuple[str, ...], ...]) -> tuple[AddedLine, ...]:
        """Получить добавления через Git, сохранив пути и номера строк."""
        return self.delta(base, head, changed)[0]

    def delta(
        self,
        base: str,
        head: str,
        changed: tuple[tuple[str, ...], ...],
    ) -> tuple[tuple[AddedLine, ...], int]:
        lines: list[AddedLine] = []
        deleted = 0
        for paths in changed:
            patch = self.text(
                "diff",
                "-M",
                "--no-ext-diff",
                "--no-color",
                "--no-textconv",
                "--unified=0",
                base,
                head,
                "--",
                *paths,
            )
            lines.extend(added_lines(paths[-1], patch))
            in_hunk = False
            for line in patch.split("\n"):
                if HUNK.match(line):
                    in_hunk = True
                elif in_hunk and line.startswith("-"):
                    deleted += 1
        return tuple(lines), deleted

    def contains(self, sha: str) -> bool:
        try:
            self.command("cat-file", "-e", sha)
        except ValueError:
            return False
        return True

    def commit(
        self,
        selection: RevisionSelection,
        scope: TaskScope,
        project: Project,
        origin: str,
        jobs: dict[str, tuple[Job, ...]] | None,
    ) -> Commit | None:
        sha, branches = selection.sha, selection.branches
        parents_raw, timestamp = self.text("show", "-s", "--format=%P%n%cI", sha).splitlines()
        parents = tuple(parents_raw.split())
        task_branch = any(scope.branch_matches(branch) for branch in branches)
        base = parents[0] if parents else EMPTY_TREE
        changed = tuple(
            paths
            for paths in self.changes(base, sha)
            if any(scope.includes(path, task_branch=task_branch) for path in paths)
        )
        if scope.name and not changed:
            return None
        lines = tuple(
            line for line in self.diff(base, sha, changed) if scope.includes(line.path, task_branch=task_branch)
        )
        return Commit(
            sha=sha,
            repository=project.path,
            student=project.student,
            branches=branches,
            task=scope.name or None,
            committed_at=datetime.fromisoformat(timestamp),
            url=f"{origin}/{project.path}/-/commit/{sha}",
            parents=parents,
            files=GitFiles(self, sha, scope, task_branch),
            added_lines=lines,
            jobs=None if jobs is None else jobs.get(sha, ()),
            metadata={"scope_projection": True} if scope.name and not task_branch else {},
            participant_id=f"{urlsplit(origin).netloc}/{project.path}",
        )


class GitFiles(Mapping[str, str]):
    """Снимок файлов читается по запросу, а очередь хранит ссылки на Git-объекты."""

    def __init__(self, repo: GitRepository, sha: str, scope: TaskScope, task_branch: bool):
        self.repo = repo
        self.sha = sha
        self.scope = scope
        self.task_branch = task_branch

    def __getitem__(self, path: str) -> str:
        return git_file_snapshot(self.repo, self.sha, self.scope, self.task_branch)[path]

    def __iter__(self) -> Iterator[str]:
        return iter(git_file_snapshot(self.repo, self.sha, self.scope, self.task_branch))

    def __len__(self) -> int:
        return len(git_file_snapshot(self.repo, self.sha, self.scope, self.task_branch))

    def __eq__(self, other: object) -> bool:
        if isinstance(other, GitFiles) and (self.sha, self.scope, self.task_branch) == (
            other.sha,
            other.scope,
            other.task_branch,
        ):
            return True
        return super().__eq__(other)

    def native_delta(self, other: Mapping[str, str]) -> tuple[tuple[AddedLine, ...], int] | None:
        """Использовать diff Git, когда оба снимка доступны в одном зеркале."""
        if not isinstance(other, GitFiles) or (self.scope, self.task_branch) != (other.scope, other.task_branch):
            return None
        if self.repo.path == other.repo.path or other.repo.contains(self.sha):
            repo = other.repo
        elif self.repo.contains(other.sha):
            repo = self.repo
        else:
            return None
        relevant: list[tuple[str, ...]] = []
        for paths in repo.changes(self.sha, other.sha):
            if len(paths) == 1:
                if paths[0] in self or paths[0] in other:
                    relevant.append(paths)
            else:
                included = tuple(path for path, snapshot in zip(paths, (self, other)) if path in snapshot)
                if included:
                    relevant.append(included)
        return repo.delta(self.sha, other.sha, tuple(relevant))


@lru_cache(maxsize=2)
def git_file_snapshot(repo: GitRepository, sha: str, scope: TaskScope, task_branch: bool) -> dict[str, str]:
    return repo.files(sha, scope, task_branch)


@lru_cache(maxsize=4096)
def first_parent_root(path: Path, tip: str) -> str:
    return GitRepository(path).text("rev-list", "--first-parent", "--max-parents=0", tip).strip()
