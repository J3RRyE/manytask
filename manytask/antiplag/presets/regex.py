"""Поиск регулярного выражения в добавленных строках."""

import re
from dataclasses import dataclass

from ..models import AddedLine, Commit


@dataclass(frozen=True)
class RegexResult:
    value: int
    matches: tuple[AddedLine, ...]


def count_regex(commit: Commit, pattern: str, case_sensitive: bool = True) -> RegexResult:
    """Вернуть число совпадений и строки, на которых они встретились."""
    if commit.added_lines is None:
        raise ValueError(f"Diff is unavailable for commit {commit.sha}")
    regex = re.compile(pattern, 0 if case_sensitive else re.IGNORECASE)
    matches = []
    count = 0
    for line in commit.added_lines:
        occurrences = sum(1 for _ in regex.finditer(line.text))
        if occurrences:
            matches.append(line)
            count += occurrences
    return RegexResult(count, tuple(matches))
