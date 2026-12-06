"""Импорт и экспорт ZIP без извлечения путей на диск."""

import json
import re
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import asdict, replace
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from zipfile import ZIP_DEFLATED, BadZipFile, ZipFile, ZipInfo

from ..models import AddedLine, Commit, Job
from .base import TaskScope


MAX_ARCHIVE_BYTES = 256 * 1024 * 1024
MAX_FILE_BYTES = 4 * 1024 * 1024
MAX_ENTRIES = 100_000
SAFE_SHA = re.compile(r"[A-Za-z0-9._-]{1,128}")


def archive_entries(bundle: ZipFile) -> dict[tuple[str, str, str, str], list[ZipInfo]]:
    """Проверить структуру source/student/task/commit/file и ограничения."""
    grouped: dict[tuple[str, str, str, str], list[ZipInfo]] = defaultdict(list)
    entries = bundle.infolist()
    if len(entries) > MAX_ENTRIES or sum(entry.file_size for entry in entries) > MAX_ARCHIVE_BYTES:
        raise ValueError("Архив слишком большой")
    names = set()
    result_archive = "run.json" in bundle.namelist()
    for entry in entries:
        name = entry.filename.rstrip("/") if entry.is_dir() else entry.filename
        parts = name.split("/")
        if any(part in ("", ".", "..") for part in parts) or "\\" in name:
            raise ValueError("Недопустимый путь в архиве")
        if entry.is_dir() or (
            result_archive and (name in {"findings.jsonl", "moss.jsonl", "run.json"} or parts[0] == "moss-artifacts")
        ):
            continue
        if (
            len(parts) < 5
            or not SAFE_SHA.fullmatch(parts[3])
            or name in names
            or entry.file_size > MAX_FILE_BYTES
            or entry.flag_bits & 1
        ):
            raise ValueError("Недопустимый файл или структура архива")
        names.add(name)
        grouped[(parts[0], parts[1], parts[2], parts[3])].append(entry)
    if not grouped:
        raise ValueError("Архив пуст")
    return grouped


def archive_provenance(data: object) -> dict[str, object]:
    """Хранить только известные признаки происхождения снимка."""
    if not isinstance(data, dict):
        return {}
    result: dict[str, object] = {key: data[key] for key in ("partial", "scope_projection") if data.get(key) is True}
    for key in ("stash_sha", "captured_at", "actor"):
        if isinstance(data.get(key), str):
            result[key] = data[key]
    snapshots = data.get("snapshots")
    if isinstance(snapshots, (list, tuple)) and all(isinstance(item, str) for item in snapshots):
        result["snapshots"] = tuple(snapshots)
    return result


def read_commit(bundle: ZipFile, key: tuple[str, str, str, str], entries: list[ZipInfo]) -> Commit:
    """Прочитать тексты и необязательные метаданные коммита."""
    source, student, task, sha = key
    files, metadata = {}, {}
    for entry in entries:
        name = entry.filename.split("/", 4)[4]
        if name == ".commit.json":
            metadata = json.loads(bundle.read(entry))
        else:
            content = bundle.read(entry)
            if b"\0" not in content:
                files[name] = content.decode("utf-8", errors="replace")
    if not isinstance(metadata, dict):
        raise ValueError("Ожидается объект .commit.json")
    if metadata.get("layout") == "v1":
        if any(not name.startswith("files/") for name in files):
            raise ValueError("Файлы коммита v1 должны находиться в files/")
        files = {name.removeprefix("files/"): data for name, data in files.items()}
    added = metadata.get("added_lines")
    jobs = metadata.get("jobs")
    date = metadata.get("committed_at")
    unscoped = metadata.get("layout") == "v1" and task == "_all" and metadata.get("task") != "_all"
    return Commit(
        sha=sha,
        repository=metadata.get("repository") or f"{source}/{student}",
        student=student,
        task=None if unscoped else task,
        files=files,
        branches=tuple(metadata.get("branches", ())),
        url=metadata.get("url"),
        committed_at=datetime.fromisoformat(date) if date else None,
        parents=tuple(metadata.get("parents", ())),
        added_lines=None if added is None else tuple(AddedLine(**line) for line in added),
        jobs=None if jobs is None else tuple(Job(**job) for job in jobs),
        metadata=archive_provenance(metadata.get("metadata")),
        participant_id=metadata.get("participant_id"),
    )


def write_commit(bundle: ZipFile, source_id: str, commit: Commit) -> None:
    """Записать коммит с метаданными, сохраняя различие пустого и неизвестного diff."""
    root = f"{source_id}/{commit.student}/{commit.task or '_all'}/{commit.sha}/"
    data = asdict(replace(commit, files={}))
    for name in ("sha", "student", "task", "files", "metadata"):
        del data[name]
    data["layout"] = "v1"
    data["task"] = commit.task
    data["metadata"] = archive_provenance(dict(commit.metadata))
    if commit.committed_at:
        data["committed_at"] = commit.committed_at.isoformat()
    bundle.writestr(root + ".commit.json", json.dumps(data, ensure_ascii=False))
    for path, content in commit.files.items():
        bundle.writestr(root + "files/" + path, content)


class ArchiveDelivery:
    def __init__(self, path: Path):
        self.path = path

    def sync(self) -> int:
        with ZipFile(self.path) as bundle:
            entries = archive_entries(bundle)
            for key, items in entries.items():
                read_commit(bundle, key, items)
            return len({key[:2] for key in entries})

    def commits(self, scope: TaskScope) -> Iterator[Commit]:
        with ZipFile(self.path) as bundle:
            for key, entries in archive_entries(bundle).items():
                if scope.name and key[2] != scope.name:
                    continue
                commit = read_commit(bundle, key, entries)
                files = {path: text for path, text in commit.files.items() if scope.includes(path, task_branch=True)}
                lines = commit.added_lines
                if lines is not None:
                    lines = tuple(line for line in lines if scope.includes(line.path, task_branch=True))
                yield replace(commit, files=files, added_lines=lines)

    @staticmethod
    def validate(path: Path) -> int:
        try:
            return ArchiveDelivery(path).sync()
        except (BadZipFile, TypeError, UnicodeError, KeyError) as error:
            raise ValueError("Некорректный архив решений") from error


def archive_namespace(source_id: str, commit: Commit, owners: dict[str, str]) -> str:
    """Сохранить оба репозитория одноимённых участников в ZIP."""
    owner = owners.setdefault(commit.student.casefold(), commit.participant_key)
    if owner == commit.participant_key:
        return source_id
    suffix = sha256(commit.participant_key.encode()).hexdigest()[:16]
    return f"{source_id}-{suffix}"


def export_commits(path: Path, source_id: str, commits: Iterator[Commit]) -> None:
    owners: dict[str, str] = {}
    with ZipFile(path, "w", ZIP_DEFLATED) as bundle:
        for commit in commits:
            write_commit(bundle, archive_namespace(source_id, commit, owners), commit)
