"""JSON-сообщения между воркером и изолированным интерпретатором."""

import json
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import asdict, replace
from datetime import datetime
from hashlib import sha256
from threading import RLock
from typing import IO, Any

from .models import AddedLine, Commit, Job
from .presets.moss import MossResult


MAX_FRAME = 128 * 1024 * 1024


def send(stream: IO[bytes], packet: dict[str, Any]) -> None:
    wire = json.dumps(packet, ensure_ascii=True, allow_nan=False, separators=(",", ":")).encode("ascii")
    if len(wire) >= MAX_FRAME:
        raise ValueError("Сообщение песочницы слишком большое")
    stream.write(wire + b"\n")
    stream.flush()


def receive(stream: IO[bytes]) -> dict[str, Any]:
    line = stream.readline(MAX_FRAME + 1)
    if not line:
        raise ValueError("Интерпретатор завершился без ответа")
    if len(line) > MAX_FRAME or not line.endswith(b"\n"):
        raise ValueError("Сообщение песочницы слишком большое или не завершено")
    packet = json.loads(line)
    if not isinstance(packet, dict):
        raise ValueError("Недопустимый ответ интерпретатора")
    return packet


def encode_commit(commit: Commit) -> dict[str, Any]:
    data = asdict(replace(commit, files={}))
    if commit.committed_at is not None:
        data["committed_at"] = commit.committed_at.isoformat()
    return data


def decode_commit(data: dict[str, Any], files: Mapping[str, str]) -> Commit:
    data = dict(data)
    data["files"] = files
    if data["committed_at"] is not None:
        data["committed_at"] = datetime.fromisoformat(data["committed_at"])
    data["branches"] = tuple(data["branches"])
    data["parents"] = tuple(data["parents"])
    if data["added_lines"] is not None:
        data["added_lines"] = tuple(AddedLine(**line) for line in data["added_lines"])
    if data["jobs"] is not None:
        data["jobs"] = tuple(Job(**job) for job in data["jobs"])
    if "snapshots" in data["metadata"]:
        data["metadata"]["snapshots"] = tuple(data["metadata"]["snapshots"])
    return Commit(**data)


def moss_fingerprint(result: MossResult) -> str:
    wire = json.dumps(asdict(result), sort_keys=True).encode("ascii")
    return sha256(wire).hexdigest()


class RuntimeChannel:
    def __init__(self, source: IO[bytes], destination: IO[bytes]):
        self.source = source
        self.destination = destination
        self.lock = RLock()

    @contextmanager
    def request(self, packet: dict[str, Any]) -> Iterator[IO[bytes]]:
        with self.lock:
            send(self.destination, packet)
            yield self.source

    def send(self, packet: dict[str, Any]) -> None:
        with self.lock:
            send(self.destination, packet)
