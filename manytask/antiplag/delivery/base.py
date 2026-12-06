"""Общий контракт источников решений."""

from collections.abc import Iterator
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from typing import Protocol

from ..models import Commit


@dataclass(frozen=True)
class Source:
    id: str
    name: str
    kind: str
    group: str = ""
    token: str = field(default="", repr=False)
    branch: str = ""
    projects: tuple[str, ...] = ()
    username: str = ""
    refresh_minutes: int | None = None
    template_revision: str = ""


@dataclass(frozen=True)
class TaskScope:
    name: str
    paths: tuple[str, ...] = ()
    other_tasks: tuple[str, ...] = ()

    def branch_matches(self, branch: str) -> bool:
        return bool(self.name and branch in (self.name, f"submit/{self.name}", "sub-" + self.name.replace("_", "-")))

    def includes(self, path: str, *, task_branch: bool = False) -> bool:
        """Маски из конфигурации относительны к каталогу задачи или корню репозитория."""
        prefix = f"{self.name}/"
        if not path.startswith(prefix) and any(path.startswith(f"{task}/") for task in self.other_tasks):
            return False
        if not self.paths:
            return not self.name or task_branch or path.startswith(prefix)
        if self.name and not task_branch and not path.startswith(prefix):
            return False
        relative = path.removeprefix(prefix)
        return any(fnmatchcase(relative, pattern) for pattern in self.paths)


class Delivery(Protocol):
    def sync(self) -> int:
        """Сохранить данные локально и вернуть количество репозиториев."""

    def commits(self, scope: TaskScope) -> Iterator[Commit]:
        """Читать сохранённые коммиты в области выбранной задачи."""
