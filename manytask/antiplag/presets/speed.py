"""Темп добавления строк по паре коммитов."""

from dataclasses import dataclass

from ..functions.commit_diff import diff
from ..models import Commit


@dataclass(frozen=True)
class SpeedResult:
    value: float | None
    added_lines: int
    elapsed_minutes: float | None


def lines_per_minute(left: Commit, right: Commit) -> SpeedResult:
    """Измерить скорость при наличии двух дат и положительного интервала."""
    if left.committed_at is None or right.committed_at is None:
        return SpeedResult(None, len(diff(left, right).added_lines), None)
    if left.committed_at.tzinfo is None or right.committed_at.tzinfo is None:
        return SpeedResult(None, len(diff(left, right).added_lines), None)
    if left.committed_at > right.committed_at:
        left, right = right, left
    added = len(diff(left, right).added_lines)
    assert left.committed_at is not None and right.committed_at is not None
    elapsed = (right.committed_at - left.committed_at).total_seconds() / 60
    return SpeedResult(added / elapsed if elapsed > 0 else None, added, elapsed)
