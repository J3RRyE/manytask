"""Чтение версий 1 и 2 формата архива Stash."""

import hashlib
import json
import re
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any
from zipfile import BadZipFile, ZipFile

from ..models import Commit
from .archive import MAX_ARCHIVE_BYTES
from .base import TaskScope
from .git_repository import GitRepository
from .gitlab_api import NAMESPACE_PART, Project


OID = re.compile(r"[0-9a-f]{40}")


def unpack_bundle(path: Path, folder: Path) -> dict[str, Any]:
    """Распаковать только известные элементы и проверить digest bundle."""
    with ZipFile(path) as archive:
        for name in ("repository.bundle", "metadata.json", "commit-map.txt"):
            if name in archive.namelist():
                item = archive.getinfo(name)
                if item.file_size > MAX_ARCHIVE_BYTES or archive.namelist().count(name) != 1:
                    raise ValueError(f"Недопустимый элемент Stash: {name}")
        metadata = json.loads(archive.read("metadata.json"))
        if metadata.get("format_version") not in (1, 2) or metadata.get("object_format") != "sha1":
            raise ValueError("Неподдерживаемый формат Stash")
        digest = hashlib.sha256()
        with archive.open("repository.bundle") as stream, (folder / "repository.bundle").open("wb") as file:
            while chunk := stream.read(1024 * 1024):
                digest.update(chunk)
                file.write(chunk)
        if digest.hexdigest() != metadata.get("bundle_sha256"):
            raise ValueError("Контрольная сумма Stash bundle не совпадает")
        if "commit-map.txt" in archive.namelist():
            metadata["originals"] = read_commit_map(archive.read("commit-map.txt"))
        return metadata


def read_commit_map(content: bytes) -> dict[str, str]:
    """Преобразовать карту old → new для восстановления известных исходных SHA."""
    mapping: dict[str, str] = {}
    ambiguous: set[str] = set()
    for line in content.decode("ascii").splitlines()[1:]:
        parts = line.split()
        if len(parts) != 2 or not all(OID.fullmatch(item) for item in parts):
            raise ValueError("Некорректная карта коммитов Stash")
        original, snapshot = parts
        if original != "0" * 40 and snapshot != "0" * 40:
            if snapshot in mapping and mapping[snapshot] != original:
                ambiguous.add(snapshot)
            mapping[snapshot] = original
    return {snapshot: original for snapshot, original in mapping.items() if snapshot not in ambiguous}


def import_bundle(path: Path, folder: Path, student: str) -> dict[str, Any]:
    try:
        meta = unpack_bundle(path, folder)
        project = meta["project_path"]
        if not isinstance(project, str) or not all(NAMESPACE_PART.fullmatch(part) for part in project.split("/")):
            raise ValueError("Некорректный путь проекта в Stash")
        identities = (project.rsplit("/", 1)[-1], meta.get("username", ""))
        if student.casefold() not in {name.casefold() for name in identities if isinstance(name, str)}:
            raise ValueError("Папка Stash не соответствует проекту или автору force-push")
        repo = GitRepository(folder / "repo.git")
        heads = repo.refresh(str(folder / "repository.bundle"), "")
        default = heads.get(meta.get("head_ref", "").removeprefix("refs/heads/"))
        archived = meta.get("archived_ref", "").removeprefix("refs/heads/")
        if meta["format_version"] == 2:
            if archived not in heads:
                raise ValueError("Архивная ветка отсутствует в Stash bundle")
            heads = {archived: heads[archived]}
        if not heads:
            raise ValueError("Stash bundle не содержит веток")
        (folder / "repository.bundle").unlink()
        return {
            "project": project,
            "heads": heads,
            "default": default,
            "originals": meta.get("originals", {}),
            "partial": bool(meta.get("history_rewritten_for_size_filter")),
            "captured_at": meta.get("created_at"),
            "actor": meta.get("username"),
        }
    except (BadZipFile, KeyError, TypeError, UnicodeError) as error:
        raise ValueError("Некорректная структура Stash ZIP") from error


def stash_commits(
    folder: Path, data: dict[str, Any], scope: TaskScope, pattern: str, *, template_revision: str = ""
) -> Iterator[Commit]:
    """Вернуть архивные ревизии без CI-данных и со ссылкой на происхождение."""
    repo = GitRepository(folder)
    project = Project(0, data["project"], None)
    originals = data["originals"]
    template = next((raw for raw, original in originals.items() if original == template_revision), template_revision)
    selections = repo.selections(
        scope,
        branch_pattern=pattern,
        tips={name: [sha] for name, sha in data["heads"].items()},
        default_tip=data["default"],
        template_revision=template,
    )
    for selection in selections:
        commit = repo.commit(selection, scope, project, "https://gitlab.manytask.org", None)
        if commit is not None:
            sha = originals.get(commit.sha, commit.sha)
            yield replace(
                commit,
                sha=sha,
                parents=tuple(originals.get(oid, oid) for oid in commit.parents),
                added_lines=None if data["partial"] and sha != commit.sha else commit.added_lines,
                url=f"https://gitlab.manytask.org/{project.path}/-/commit/{sha}",
                metadata={
                    **commit.metadata,
                    "stash_sha": commit.sha,
                    "captured_at": data["captured_at"],
                    "partial": data["partial"] and sha != commit.sha,
                    "actor": data.get("actor"),
                    "snapshots": (data["id"],),
                },
            )
