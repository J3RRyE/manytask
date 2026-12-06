"""Разница между полными снимками двух коммитов."""

from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Protocol, runtime_checkable

from ..models import AddedLine, Commit


@dataclass(frozen=True)
class DiffResult:
    added_lines: tuple[AddedLine, ...]
    deleted_lines: int

    @property
    def changed_lines(self) -> int:
        return len(self.added_lines) + self.deleted_lines


@runtime_checkable
class HasNativeDelta(Protocol):
    def native_delta(self, other: Mapping[str, str]) -> tuple[tuple[AddedLine, ...], int] | None: ...


def diff(left: Commit, right: Commit) -> DiffResult:
    """Сравнить содержимое файлов, включая создание и удаление."""
    if isinstance(left.files, HasNativeDelta):
        native = left.files.native_delta(right.files)
        if native is not None:
            return DiffResult(*native)
    added: list[AddedLine] = []
    deleted = 0
    for path in sorted((left.files.keys() | right.files.keys()) - exact_renames(left, right)):
        old = left.files.get(path, "").splitlines()
        new = right.files.get(path, "").splitlines()
        for tag, start, end, new_start, new_end in SequenceMatcher(None, old, new, autojunk=False).get_opcodes():
            if tag != "equal":
                deleted += end - start
                added.extend(AddedLine(path, index + 1, new[index]) for index in range(new_start, new_end))
    return DiffResult(tuple(added), deleted)


def exact_renames(left: Commit, right: Commit) -> set[str]:
    """Исключить пары удалённого и нового пути с одинаковым текстом."""
    deleted: dict[str, list[str]] = defaultdict(list)
    for path in sorted(left.files.keys() - right.files.keys()):
        deleted[left.files[path]].append(path)
    renamed: set[str] = set()
    for path in sorted(right.files.keys() - left.files.keys()):
        old_paths = deleted.get(right.files[path])
        if old_paths:
            renamed.update((path, old_paths.pop()))
    return renamed
