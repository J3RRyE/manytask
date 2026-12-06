"""Read-only адаптер FTP для неизменяемых снимков Stash."""

import json
import re
import ssl
from collections.abc import Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from ftplib import FTP, FTP_TLS, all_errors, error_perm
from hashlib import sha256
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from typing import Any
from urllib.parse import urlsplit

from ..models import Commit
from .archive import MAX_ARCHIVE_BYTES
from .base import Source, TaskScope
from .gitlab import write_json
from .stash_bundle import import_bundle, stash_commits


SAFE_NAME = re.compile(r"[A-Za-z0-9_.-]{1,240}")
MAX_DEPTH = 12


def ftp_location(url: str, allowed: frozenset[str]) -> tuple[str, int, str, bool]:
    """Принимать известные Stash-хосты с явным каталогом."""
    parsed = urlsplit(url.strip())
    components = parsed.path.strip("/").split("/")
    if (
        parsed.scheme not in ("ftp", "ftps")
        or parsed.netloc.lower() not in allowed
        or parsed.query
        or parsed.fragment
        or not parsed.hostname
        or not all(SAFE_NAME.fullmatch(part) and part not in (".", "..") for part in components)
    ):
        raise ValueError("Укажите разрешённый адрес FTP/FTPS с каталогом Stash")
    return parsed.hostname, parsed.port or 21, "/" + "/".join(components), parsed.scheme == "ftps"


class FtpReader:
    def __init__(self, source: Source, allowed: frozenset[str]):
        self.host, self.port, self.path, self.tls = ftp_location(source.group, allowed)
        self.username = source.username or "anonymous"
        self.password = source.token or "anonymous@"

    @contextmanager
    def connect(self) -> Iterator[FTP]:
        client = FTP_TLS(context=ssl.create_default_context(), timeout=20) if self.tls else FTP(timeout=20)
        try:
            client.connect(self.host, self.port)
            client.login(self.username, self.password)
            if isinstance(client, FTP_TLS):
                client.prot_p()
            yield client
        except all_errors as error:
            code = str(error)[:3]
            suffix = f" ({code})" if code.isdigit() else ""
            raise ValueError(f"Ошибка чтения Stash по FTP{suffix}") from None
        finally:
            client.close()

    def entries(self, client: FTP, path: str, *, optional: bool) -> Iterator[str]:
        try:
            client.cwd(path)
        except error_perm as error:
            if optional and str(error).startswith("550"):
                return
            raise
        try:
            entries = client.nlst()
        except error_perm as error:
            if "no files found" not in str(error).lower():
                raise
            entries = []
        for line in sorted(entries):
            name = PurePosixPath(line).name
            if not name.startswith(".") and SAFE_NAME.fullmatch(name):
                yield f"{path}/{name}"

    def files(self, client: FTP, path: str, depth: int = 0) -> Iterator[str]:
        """Рекурсивный NLST для vsftpd без MLSD."""
        if depth > MAX_DEPTH:
            raise ValueError("Слишком глубокий каталог Stash")
        for entry in self.entries(client, path, optional=depth > 0):
            if entry.lower().endswith(".zip"):
                yield entry
            else:
                yield from self.files(client, entry, depth + 1)

    def download(self, client: FTP, remote: str, path: Path) -> None:
        count = 0
        with path.open("wb") as file:

            def save(block: bytes) -> None:
                nonlocal count
                count += len(block)
                if count > MAX_ARCHIVE_BYTES:
                    raise ValueError("Архив Stash превышает 256 МБ")
                file.write(block)

            client.retrbinary(f"RETR {remote}", save, blocksize=64 * 1024)


class FtpDelivery:
    def __init__(self, root: Path, source: Source, allowed: frozenset[str]):
        self.root = root
        self.reader = FtpReader(source, allowed)
        self.branch = source.branch
        self.template_revision = source.template_revision
        self.index = root / "snapshots.json"

    def snapshot(self) -> dict[str, Any]:
        return json.loads(self.index.read_text()) if self.index.is_file() else {}

    def sync(self) -> int:
        """Забрать новые архивы, сохраняя уже импортированную историю."""
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        snapshots = self.snapshot()
        published_count = len(snapshots)
        for receipt in self.root.glob("*/receipt.json"):
            saved = json.loads(receipt.read_text())
            if saved.get("remote"):
                snapshots.setdefault(saved["remote"], saved)
        if len(snapshots) > published_count:
            write_json(self.index, snapshots)
        with self.reader.connect() as client:
            roots = list(self.reader.entries(client, self.reader.path, optional=False))
        with ThreadPoolExecutor(max_workers=4) as executor:
            groups = [roots[index::4] for index in range(min(4, len(roots)))]
            futures = [executor.submit(self._fetch, group, snapshots) for group in groups]
            updates = [result.result() for result in futures]
        for update in updates:
            snapshots.update(update)
        write_json(self.index, snapshots)
        return len({item["project"] for item in snapshots.values()})

    def _fetch(self, roots: list[str], snapshots: Mapping[str, Any]) -> dict[str, Any]:
        updates = {}
        with self.reader.connect() as client:
            for root in roots:
                files = (root,) if root.lower().endswith(".zip") else self.reader.files(client, root, depth=1)
                for remote in files:
                    if remote not in snapshots:
                        updates[remote] = self._import(client, remote)
        return updates

    def _import(self, client: FTP, remote: str) -> dict[str, Any]:
        identifier = sha256(remote.encode()).hexdigest()
        destination = self.root / identifier
        receipt = destination / "receipt.json"
        if receipt.is_file():
            return json.loads(receipt.read_text())
        with TemporaryDirectory(dir=self.root) as temporary:
            folder = Path(temporary) / "snapshot"
            folder.mkdir(mode=0o700)
            source = folder / "stash.zip"
            self.reader.download(client, remote, source)
            relative = remote.removeprefix(self.reader.path).lstrip("/")
            parts = relative.split("/")
            student = parts[0] if len(parts) > 1 else ""
            payload = {**import_bundle(source, folder, student), "id": identifier, "remote": remote}
            source.unlink()
            write_json(folder / "receipt.json", payload)
            folder.rename(destination)
        return payload

    def commits(self, scope: TaskScope) -> Iterator[Commit]:
        if not self.index.is_file():
            raise ValueError("Сначала обновите источник Stash")
        for record in self.snapshot().values():
            folder = self.root / record["id"] / "repo.git"
            yield from stash_commits(folder, record, scope, self.branch, template_revision=self.template_revision)
