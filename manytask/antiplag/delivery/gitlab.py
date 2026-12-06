"""Синхронизация проектов группы и чтение сохранённого состояния GitLab."""

import json
from collections import Counter
from collections.abc import Iterator
from dataclasses import asdict
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any
from uuid import uuid4

from ..models import Commit, Job
from .base import Source, TaskScope
from .git_repository import GitRepository, first_parent_root
from .gitlab_api import GitLabReader, GitLabReadError, Project, validate_group, validate_project


def write_json(path: Path, payload: object) -> None:
    with NamedTemporaryFile(mode="w", dir=path.parent, encoding="utf-8", delete=False) as file:
        temporary = Path(file.name)
        try:
            json.dump(payload, file, ensure_ascii=False)
            file.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def remember_heads(path: Path, tips: dict[str, list[str]], heads: dict[str, str]) -> None:
    for branch, sha in heads.items():
        tips[branch] = sorted(set(tips.get(branch, []) + [sha]))
    write_json(path, tips)


class GitLabDelivery:
    def __init__(self, root: Path, source: Source, allowed_hosts: frozenset[str]):
        self.root = root
        self.source = source
        self.origin, self.group = validate_group(source.group, allowed_hosts)
        self.index = self.root / "projects.json"

    def snapshot(self) -> list[dict[str, Any]]:
        return json.loads(self.index.read_text()) if self.index.is_file() else []

    def sync(self) -> int:
        """Публиковать только завершённый снимок, оставляя предыдущий при сбое."""
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        previous = {row["project"]["path"]: row for row in self.snapshot()}
        client = GitLabReader(self.origin, self.group, self.source.token)
        generation = uuid4().hex
        try:
            projects = list(self._projects(client))
            rows = [self._refresh_project(project, client, previous, generation) for project in projects]
            write_json(self.index, rows)
        finally:
            client.close()
            self._drop_unused_jobs()
        return len(projects)

    def _projects(self, client: GitLabReader) -> Iterator[Project]:
        if not self.source.projects:
            yield from client.projects()
            return
        for path in self.source.projects:
            validate_project(path, self.group)
        selected = set(self.source.projects)
        try:
            available = {project.path: project for project in client.projects() if project.path in selected}
        except GitLabReadError as error:
            if error.status not in (401, 403, 404):
                raise
            available = {}
        for path in self.source.projects:
            yield available.get(path, Project(0, path, None))

    def _refresh_project(
        self,
        project: Project,
        client: GitLabReader,
        previous: dict[str, Any],
        generation: str,
    ) -> dict[str, Any]:
        key = sha256(project.path.encode()).hexdigest()
        repo = GitRepository(self.root / f"{key}.git")
        observed = self.root / f"{key}.observed.json"
        tips = (
            json.loads(observed.read_text()) if observed.is_file() else previous.get(project.path, {}).get("tips", {})
        )
        # После сбоя между git fetch и записью журнала актуальные refs ещё лежат в зеркале.
        if (repo.path / "HEAD").exists():
            remember_heads(observed, tips, repo.heads())
        heads = repo.refresh(f"{self.origin}/{project.path}.git", self.source.token)
        remember_heads(observed, tips, heads)
        jobs = client.jobs(project) if project.id else None
        serialized = None if jobs is None else {sha: [asdict(job) for job in data] for sha, data in jobs.items()}
        jobs_name = f"{key}-{generation}.jobs.json"
        write_json(self.root / jobs_name, serialized)
        default_branch = project.default_branch or next((name for name in ("main", "master") if name in heads), None)
        return {
            "project": asdict(project),
            "tips": tips,
            "default_tip": heads.get(default_branch or ""),
            "previous_defaults": tips.get(default_branch or "", []),
            "jobs": jobs_name,
        }

    def _drop_unused_jobs(self) -> None:
        used = {row["jobs"] for row in self.snapshot()}
        for path in self.root.glob("*.jobs.json"):
            if path.name not in used:
                path.unlink(missing_ok=True)

    def commits(self, scope: TaskScope) -> Iterator[Commit]:
        if not self.index.exists():
            raise ValueError(f"Сначала обновите источник «{self.source.name}»")
        snapshot = self.snapshot()
        roots = {
            row["project"]["path"]: first_parent_root(self.repository(row["project"]["path"]).path, row["default_tip"])
            for row in snapshot
            if row["default_tip"]
        }
        counts = Counter(roots.values())
        for data in snapshot:
            root = roots.get(data["project"]["path"], "")
            yield from self._commits(data, scope, root if counts[root] > 1 else "")

    def repository(self, project_path: str) -> GitRepository:
        key = sha256(project_path.encode()).hexdigest()
        return GitRepository(self.root / f"{key}.git")

    def _commits(self, data: dict[str, Any], scope: TaskScope, shared_root: str) -> Iterator[Commit]:
        project = Project(**data["project"])
        repo = self.repository(project.path)
        raw_jobs = json.loads((self.root / data["jobs"]).read_text())
        jobs = (
            None if raw_jobs is None else {sha: tuple(Job(**item) for item in rows) for sha, rows in raw_jobs.items()}
        )
        selections = repo.selections(
            scope,
            branch_pattern=self.source.branch,
            tips=data["tips"],
            default_tip=data["default_tip"],
            previous_defaults=tuple(data.get("previous_defaults", ())),
            template_revision=self.source.template_revision,
            shared_root=shared_root,
        )
        for selection in selections:
            commit = repo.commit(selection, scope, project, self.origin, jobs)
            if commit is not None:
                yield commit
