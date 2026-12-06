"""Выбор и дедупликация одного коммита или пары для расчёта."""

from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, replace
from datetime import datetime, timezone

from .catalog import SINGLE, WITHIN
from .models import AddedLine, Commit
from .run_spec import RunSpec


Candidate = tuple[int, ...]


def revision_order(commit: Commit) -> tuple[str, datetime, str]:
    date = commit.committed_at or datetime.min.replace(tzinfo=timezone.utc)
    if date.tzinfo is None:
        date = date.replace(tzinfo=timezone.utc)
    return commit.participant_key, date, commit.sha


def unique_commits(commits: Iterable[Commit]) -> list[Commit]:
    """Объединить одинаковые снимки, сохранив ветки, джобы и доступный diff."""
    unique: dict[tuple[str, str | None, str], Commit] = {}
    for commit in commits:
        key = (commit.participant_key, commit.task, commit.sha)
        old = unique.get(key)
        if old is None:
            unique[key] = commit
            continue
        unique[key] = merge_copies(old, commit)
    return sorted(unique.values(), key=revision_order)


def merge_copies(left: Commit, right: Commit) -> Commit:
    """Совместить полные и подтверждённо частичные представления одного SHA."""
    left_incomplete, right_incomplete = incomplete(left), incomplete(right)
    same_files = left.files == right.files
    complete = right if left_incomplete and not right_incomplete else left
    if not same_files:
        check_file_copies(left, right, complete, left_incomplete, right_incomplete)
    other = right if complete is left else left
    jobs = (
        None
        if left.jobs is None and right.jobs is None
        else tuple(dict.fromkeys((left.jobs or ()) + (right.jobs or ())))
    )
    snapshots = tuple(dict.fromkeys(snapshot_ids(left) + snapshot_ids(right)))
    metadata = {**complete.metadata, "snapshots": snapshots}
    if left_incomplete and right_incomplete:
        if left.metadata.get("partial") or right.metadata.get("partial"):
            metadata["partial"] = True
        if left.metadata.get("scope_projection") or right.metadata.get("scope_projection"):
            metadata["scope_projection"] = True
    return replace(
        complete,
        files=(
            {**left.files, **right.files} if not same_files and left_incomplete and right_incomplete else complete.files
        ),
        branches=tuple(sorted(set(left.branches + right.branches))),
        added_lines=merge_lines(complete, other),
        jobs=jobs,
        committed_at=complete.committed_at or other.committed_at,
        url=complete.url or other.url,
        metadata=metadata,
    )


def check_file_copies(
    left: Commit,
    right: Commit,
    preferred: Commit,
    left_incomplete: bool,
    right_incomplete: bool,
) -> None:
    common = left.files.keys() & right.files.keys()
    if any(left.files[path] != right.files[path] for path in common) or not (left_incomplete or right_incomplete):
        raise ValueError(f"Разное содержимое коммита {left.sha} у одного студента")
    if left_incomplete != right_incomplete:
        partial = right if preferred is left else left
        if partial.files.keys() - preferred.files.keys():
            raise ValueError(f"Архив содержит лишние файлы в коммите {left.sha}")


def incomplete(commit: Commit) -> bool:
    return commit.metadata.get("partial") is True or commit.metadata.get("scope_projection") is True


def merge_lines(preferred: Commit, other: Commit) -> tuple[AddedLine, ...] | None:
    if preferred.added_lines is None:
        return other.added_lines
    if other.added_lines is None or preferred.added_lines == other.added_lines:
        return preferred.added_lines
    if not incomplete(preferred) and incomplete(other):
        return preferred.added_lines
    if not (incomplete(preferred) or incomplete(other)):
        raise ValueError(f"Разный diff коммита {preferred.sha} у одного студента")
    lines = {(row.path, row.number): row for row in preferred.added_lines}
    for row in other.added_lines:
        key = (row.path, row.number)
        previous = lines.setdefault(key, row)
        if row.text != previous.text:
            raise ValueError(f"Разный diff коммита {preferred.sha} у одного студента")
    return tuple(lines[key] for key in sorted(lines))


def snapshot_ids(commit: Commit) -> tuple[str, ...]:
    values = commit.metadata.get("snapshots")
    return tuple(value for value in values if isinstance(value, str)) if isinstance(values, (list, tuple)) else ()


@dataclass(frozen=True)
class PairSelection:
    """Представить область пар без материализации декартова произведения."""

    students: tuple[str, ...]
    left: set[int]
    right: set[int]
    within: bool
    tasks: tuple[str | None, ...] = ()

    def orient(self, first: int, second: int) -> tuple[int, int] | None:
        if first == second or (self.students[first] == self.students[second]) != self.within:
            return None
        if self.tasks and self.tasks[first] != self.tasks[second]:
            return None
        if first in self.left and second in self.right:
            return first, second
        if second in self.left and first in self.right:
            return second, first
        return None

    def pairs(self) -> Iterator[tuple[int, int]]:
        grouped: dict[str, list[int]] = defaultdict(list)
        ordered_right = sorted(self.right)
        for index in ordered_right:
            grouped[self.students[index]].append(index)
        for first in sorted(self.left):
            student = self.students[first]
            for second in grouped[student] if self.within else ordered_right:
                if self.orient(min(first, second), max(first, second)) == (first, second):
                    yield first, second


def pair_selection(
    commits: list[Commit],
    spec: RunSpec,
    left: Callable[..., bool],
    right: Callable[..., bool],
) -> PairSelection:
    return PairSelection(
        tuple(row.participant_key for row in commits),
        selected(commits, left, spec.latest),
        selected(commits, right, spec.latest),
        spec.mode == WITHIN,
        tuple(row.task for row in commits),
    )


def candidates(
    commits: list[Commit],
    spec: RunSpec,
    left: Callable[..., bool],
    right: Callable[..., bool],
) -> Iterator[Candidate]:
    """Выбрать направленные пары и вычислить каждую неупорядоченную пару один раз."""
    if spec.mode == SINGLE:
        yield from ((index,) for index in sorted(selected(commits, left, spec.latest)))
    else:
        yield from pair_selection(commits, spec, left, right).pairs()


def selected(commits: list[Commit], predicate: Callable[..., bool], latest: bool) -> set[int]:
    matching = [index for index, commit in enumerate(commits) if predicate(commit=commit)]
    if not latest:
        return set(matching)
    parents = {(row.participant_key, row.sha): row.parents for row in commits}
    chosen: dict[tuple[str, str | None], int] = {}
    for index in matching:
        row = commits[index]
        key = (row.participant_key, row.task)
        previous = commits[chosen[key]] if key in chosen else None
        if previous is not None and revision_order(row)[1] == revision_order(previous)[1]:
            if descends_from(previous, row.sha, parents):
                continue
        chosen[key] = index
    return set(chosen.values())


def descends_from(commit: Commit, ancestor: str, parents: dict[tuple[str, str], tuple[str, ...]]) -> bool:
    pending = list(commit.parents)
    seen = set()
    while pending:
        parent = pending.pop()
        if parent == ancestor:
            return True
        if parent not in seen:
            seen.add(parent)
            pending.extend(parents.get((commit.participant_key, parent), ()))
    return False
