"""Вход изолированного Python. Переменные окружения и хранилище воркера сюда не передаются."""

import resource
import sys
from collections.abc import Mapping
from contextlib import redirect_stdout
from typing import Any

from .evaluation import Calculation, Evaluation, public_result
from .moss.transport import MossBatchRejected, MossOptions, MossUnavailable
from .presets.moss import MossResult
from .run_spec import RunSpec
from .sandbox_files import RemoteFiles, RemoteSnapshots
from .sandbox_wire import RuntimeChannel, decode_commit, moss_fingerprint, receive


class RemoteMoss:
    def __init__(self, channel: RuntimeChannel):
        self.channel = channel

    def has_files(self, index: int, globs: tuple[str, ...], separator: str) -> bool:
        packet = {"event": "moss_probe", "index": index, "file_globs": globs, "separator": separator}
        with self.channel.request(packet) as source:
            reply = receive(source)
        if reply.get("event") != "moss_available" or not isinstance(reply.get("available"), bool):
            raise ValueError("Воркер не вернул статус посылки MOSS")
        return reply["available"]

    def compare(self, submissions: dict[int, str], options: MossOptions) -> dict[tuple[int, int], MossResult]:
        packet = {
            "event": "moss",
            "members": [[alias, options.commit_indexes[alias]] for alias in submissions],
            "language": options.language,
            "ignore_limit": options.ignore_limit,
            "file_globs": options.file_globs,
            "separator": options.separator,
        }
        with self.channel.request(packet) as source:
            reply = receive(source)
        if reply.get("event") == "moss_rejected":
            raise MossBatchRejected(reply["error"])
        if reply.get("event") == "moss_unavailable":
            raise MossUnavailable(reply["error"])
        if reply.get("event") != "moss_results":
            raise ValueError("Воркер не вернул результат MOSS")
        return {(left, right): MossResult(**result) for left, right, result in reply["rows"]}


def calculation_packet(row: Calculation, indexes: Mapping[int, int]) -> dict[str, Any]:
    return {
        "event": "calculation",
        "indices": [indexes[id(commit)] for commit in row.commits],
        "result": public_result(row.result),
        "matches": row.matches,
        "skipped": row.skipped,
        "moss_receipt": moss_fingerprint(row.result) if isinstance(row.result, MossResult) else None,
    }


def run(channel: RuntimeChannel) -> None:
    header = receive(channel.source)
    snapshots = RemoteSnapshots(channel)
    commits = [
        decode_commit(receive(channel.source)["commit"], RemoteFiles(snapshots, index))
        for index in range(header["count"])
    ]
    indexes = {id(commit): index for index, commit in enumerate(commits)}
    transport = RemoteMoss(channel) if header["with_moss"] else None
    evaluator = Evaluation(
        RunSpec.model_validate(header["spec"]),
        header["scripts"],
        transport,
        moss_paths=tuple(header["paths"]),
        moss_has_files=transport.has_files if transport is not None else None,
    )
    for row in evaluator.calculate(commits):
        channel.send(calculation_packet(row, indexes))
    channel.send({"event": "done"})


def main() -> None:
    if sys.platform == "linux":
        resource.setrlimit(resource.RLIMIT_NPROC, (1, 1))
    channel = RuntimeChannel(sys.stdin.buffer, sys.stdout.buffer)
    with redirect_stdout(sys.stderr):
        try:
            run(channel)
        except Exception as error:
            channel.send({"event": "error", "error": f"{type(error).__name__}: {error}"[:1500]})


if __name__ == "__main__":
    main()
