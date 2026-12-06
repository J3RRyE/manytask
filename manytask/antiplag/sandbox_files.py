"""Ленивый доступ интерпретатора только к файлам текущего запуска."""

from collections.abc import Iterator, Mapping
from dataclasses import asdict
from functools import lru_cache
from typing import IO

from .models import AddedLine, Commit
from .sandbox_wire import RuntimeChannel, receive, send


class FilesRelay:
    def __init__(self, commits: list[Commit]):
        self.commits = commits

    def commit(self, index: object) -> Commit:
        if type(index) is not int or not 0 <= index < len(self.commits):
            raise ValueError("Интерпретатор запросил коммит вне запуска")
        return self.commits[index]

    def files(self, index: object, destination: IO[bytes]) -> None:
        for path, content in self.commit(index).files.items():
            send(destination, {"event": "file", "path": path, "text": content})
        send(destination, {"event": "files_done"})

    def delta(self, left: object, right: object, destination: IO[bytes]) -> None:
        left_files, right_files = self.commit(left).files, self.commit(right).files
        native_delta = getattr(left_files, "native_delta", None)
        result = native_delta(right_files) if callable(native_delta) else None
        rows = None if result is None else ([asdict(line) for line in result[0]], result[1])
        send(destination, {"event": "delta_result", "rows": rows})


class RemoteSnapshots:
    def __init__(self, channel: RuntimeChannel):
        self.channel = channel
        self.files = lru_cache(maxsize=2)(self.read_files)

    def read_files(self, index: int) -> dict[str, str]:
        files: dict[str, str] = {}
        with self.channel.request({"event": "files", "index": index}) as source:
            while True:
                packet = receive(source)
                if packet.get("event") == "files_done":
                    return files
                if packet.get("event") != "file":
                    raise ValueError("Воркер не вернул файлы коммита")
                files[packet["path"]] = packet["text"]

    def delta(self, left: int, right: int) -> tuple[tuple[AddedLine, ...], int] | None:
        with self.channel.request({"event": "delta", "left": left, "right": right}) as source:
            packet = receive(source)
        if packet.get("event") != "delta_result":
            raise ValueError("Воркер не вернул diff коммитов")
        if packet["rows"] is None:
            return None
        rows, deleted = packet["rows"]
        return tuple(AddedLine(**line) for line in rows), deleted


class RemoteFiles(Mapping[str, str]):
    def __init__(self, snapshots: RemoteSnapshots, index: int):
        self.snapshots = snapshots
        self.index = index

    def __getitem__(self, path: str) -> str:
        return self.snapshots.files(self.index)[path]

    def __iter__(self) -> Iterator[str]:
        return iter(self.snapshots.files(self.index))

    def __len__(self) -> int:
        return len(self.snapshots.files(self.index))

    def native_delta(self, other: Mapping[str, str]) -> tuple[tuple[AddedLine, ...], int] | None:
        if isinstance(other, RemoteFiles) and other.snapshots is self.snapshots:
            return self.snapshots.delta(self.index, other.index)
        return None
