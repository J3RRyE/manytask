"""Изолированный read-only клиент API GitLab."""

import re
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, urlsplit

import requests

from ..models import Job


NAMESPACE_PART = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")


@dataclass(frozen=True)
class Project:
    id: int
    path: str
    default_branch: str | None

    @property
    def student(self) -> str:
        return self.path.rsplit("/", 1)[-1]


def validate_group(url: str, allowed_hosts: frozenset[str]) -> tuple[str, str]:
    """Привязать группу и её секрет к одному разрешённому HTTPS-хосту."""
    parsed = urlsplit(url.strip())
    path = parsed.path.strip("/").removeprefix("groups/").split("/-/")[0]
    if (
        parsed.scheme != "https"
        or parsed.netloc.lower() not in allowed_hosts
        or not path
        or not all(NAMESPACE_PART.fullmatch(part) for part in path.split("/"))
    ):
        raise ValueError("Укажите HTTPS-адрес группы на разрешённом GitLab")
    return f"https://{parsed.netloc.lower()}", path


def validate_project(path: str, group: str) -> None:
    pure = path.split("/")
    if not path.startswith(f"{group}/") or not all(NAMESPACE_PART.fullmatch(part) for part in pure):
        raise ValueError("Пути репозиториев должны находиться внутри выбранной группы")


class GitLabReadError(ValueError):
    def __init__(self, status: int, endpoint: str):
        self.status = status
        super().__init__(f"GitLab API: HTTP {status} ({endpoint})")


class GitLabReader:
    def __init__(self, origin: str, group: str, token: str):
        self.origin = origin
        self.group = group
        self._session = requests.Session()
        self._session.headers["PRIVATE-TOKEN"] = token

    def close(self) -> None:
        self._session.close()

    def pages(self, endpoint: str, **params: str) -> Iterator[dict[str, Any]]:
        """Читать только страницы с того же URL, не следуя редиректам."""
        page = 1
        while True:
            try:
                response = self._session.get(
                    f"{self.origin}/api/v4/{endpoint}",
                    params={**params, "page": str(page), "per_page": "100"},
                    allow_redirects=False,
                    timeout=30,
                )
            except requests.RequestException:
                raise ValueError("GitLab API недоступен") from None
            if response.status_code != 200:
                raise GitLabReadError(response.status_code, endpoint)
            rows = response.json()
            if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
                raise ValueError("Неожиданный формат GitLab API")
            yield from rows
            next_page = response.headers.get("X-Next-Page")
            if next_page == "" or (next_page is None and len(rows) < 100):
                return
            if next_page is not None and next_page != str(page + 1):
                raise ValueError("Неожиданная пагинация GitLab API")
            page += 1

    def projects(self) -> Iterator[Project]:
        endpoint = f"groups/{quote(self.group, safe='')}/projects"
        for row in self.pages(endpoint, include_subgroups="true", with_shared="false"):
            path = row["path_with_namespace"]
            if path.startswith(f"{self.group}/") and not row.get("empty_repo"):
                validate_project(path, self.group)
                yield Project(int(row["id"]), path, row["default_branch"])

    def jobs(self, project: Project) -> dict[str, tuple[Job, ...]] | None:
        """Недоступные джобы представлены как None, пустая история как пустой список."""
        jobs: dict[str, list[Job]] = defaultdict(list)
        try:
            for row in self.pages(f"projects/{project.id}/jobs", include_retried="true"):
                sha = row.get("commit", {}).get("id")
                if sha:
                    jobs[sha].append(Job(row["id"], row["name"], row["status"], row.get("ref"), row.get("web_url")))
        except GitLabReadError as error:
            if error.status in (403, 404):
                return None
            raise
        return {sha: tuple(items) for sha, items in jobs.items()}
