"""Встроенные фильтры по репозиторию, ветке и результату CI."""

from fnmatch import fnmatchcase

from .models import Commit


def repository(commit: Commit, pattern: str) -> bool:
    """Проверить glob полного пути репозитория."""
    return fnmatchcase(commit.repository, pattern)


def branch(commit: Commit, pattern: str) -> bool:
    """Проверить glob хотя бы одной ветки коммита."""
    return any(fnmatchcase(name, pattern) for name in commit.branches)


def successful(commit: Commit, job_pattern: str = "*") -> bool:
    """Проверить, что известная CI-джоба завершилась успешно."""
    return any(job.status == "success" and fnmatchcase(job.name, job_pattern) for job in commit.jobs or ())
