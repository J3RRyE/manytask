"""Атомарная публикация результата и ZIP с исходниками срабатываний."""

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from itertools import islice
from pathlib import Path
from shutil import copytree
from tempfile import TemporaryDirectory
from typing import Any
from urllib.parse import urlsplit
from zipfile import ZIP_DEFLATED, ZipFile

from .delivery.archive import archive_namespace, write_commit
from .evaluation import Calculation, public_result
from .models import Commit
from .presets.moss import MossResult
from .storage import encode


@dataclass
class RunSummary:
    checked: int = 0
    findings: int = 0
    skipped: int = 0
    moss_matches: int = 0
    moss_failed: int = 0


def safe_web_url(url: Any) -> str | None:
    if isinstance(url, str):
        try:
            link = urlsplit(url)
        except ValueError:
            return None
        if link.scheme in ("https", "http") and link.hostname and not link.username and not link.password:
            return url
    return None


def describe_commit(commit: Commit) -> dict[str, Any]:
    return {
        "sha": commit.sha,
        "student": commit.student,
        "repository": commit.repository,
        "url": safe_web_url(commit.url),
        "task": commit.task,
        "committed_at": commit.committed_at.isoformat() if isinstance(commit.committed_at, datetime) else None,
    }


def publish_output(
    folder: Path,
    calculations: Iterator[Calculation],
    settings: dict[str, Any],
    artifacts: Path | None = None,
) -> dict[str, Any]:
    """Опубликовать только завершённый комплект файлов."""
    folder.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with TemporaryDirectory(dir=folder.parent) as temp:
        staging = Path(temp) / "output"
        staging.mkdir(mode=0o700)
        summary = _write_output(staging, calculations, settings, artifacts)
        staging.rename(folder)
    return summary


def _write_output(
    folder: Path, calculations: Iterator[Calculation], settings: dict[str, Any], artifacts: Path | None
) -> dict[str, int]:
    written: set[tuple[str, str | None, str]] = set()
    owners: dict[str, str] = {}
    summary = RunSummary()
    with (
        (folder / "findings.jsonl").open("w", encoding="utf-8") as findings,
        (folder / "moss.jsonl").open("w", encoding="utf-8") as moss,
        ZipFile(folder / "result.zip", "w", ZIP_DEFLATED) as archive,
    ):
        for row in calculations:
            if row.skipped:
                summary.skipped += 1
                continue
            summary.checked += 1
            if isinstance(row.result, MossResult) and (row.result.reported or row.result.error):
                summary.moss_matches += int(row.result.reported)
                summary.moss_failed += int(bool(row.result.error))
                moss.write(result_line(row))
            if row.matches:
                summary.findings += 1
                findings.write(result_line(row))
                for commit in row.commits:
                    key = (commit.participant_key, commit.task, commit.sha)
                    if key not in written:
                        write_commit(archive, archive_namespace("solutions", commit, owners), commit)
                        written.add(key)
        findings.flush()
        moss.flush()
        archive.write(folder / "findings.jsonl", "findings.jsonl")
        archive.write(folder / "moss.jsonl", "moss.jsonl")
        totals = dict(vars(summary))
        if artifacts is not None and any(artifacts.iterdir()):
            saved = folder / "moss-artifacts"
            copytree(artifacts, saved)
            for path in sorted(saved.rglob("*")):
                if path.is_file():
                    archive.write(path, f"moss-artifacts/{path.relative_to(saved)}")
            for summary_key, pattern in (
                ("moss_archives", "*/report/index.html"),
                ("moss_archive_failed", "*/archive-error.txt"),
            ):
                if count := sum(1 for _ in saved.glob(pattern)):
                    totals[summary_key] = count
        archive.writestr("run.json", encode({"summary": totals, "settings": settings}))
    return totals


def result_line(row: Calculation) -> str:
    return (
        encode({"commits": [describe_commit(item) for item in row.commits], "value": public_result(row.result)}) + "\n"
    )


def read_rows(path: Path, offset: int, limit: int = 50) -> list[dict[str, Any]]:
    import json

    with path.open(encoding="utf-8") as stream:
        return [json.loads(line) for line in islice(stream, offset, offset + limit)]
