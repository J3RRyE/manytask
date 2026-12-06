"""Подготовка входа для песочницы и публикация результатов через доверенный воркер."""

from collections import OrderedDict
from collections.abc import Generator, Iterator, Mapping
from dataclasses import asdict
from typing import IO, Any

from .delivery.base import TaskScope
from .evaluation import Calculation, moss_submission
from .models import Commit
from .moss import DEFAULT_SEPARATOR, MossTransport
from .moss.transport import MossBatchRejected, MossOptions, MossUnavailable
from .presets.moss import MossResult
from .run_spec import RunSpec, preset_arguments
from .sandbox_files import FilesRelay
from .sandbox_process import sandbox_process
from .sandbox_wire import encode_commit, moss_fingerprint, receive, send


MAX_MOSS_BATCH = 50
MAX_MOSS_RECEIPTS = MAX_MOSS_BATCH * (MAX_MOSS_BATCH - 1) * 2


def decode_calculation(packet: dict[str, Any], commits: list[Commit], relay: "MossRelay | None") -> Calculation:
    indices = packet.get("indices")
    if (
        not isinstance(indices, list)
        or not 1 <= len(indices) <= 2
        or not all(type(index) is int and 0 <= index < len(commits) for index in indices)
    ):
        raise ValueError("Интерпретатор вернул неизвестные коммиты")
    if any(type(packet.get(key)) is not bool for key in ("matches", "skipped")):
        raise ValueError("Интерпретатор вернул неверный тип результата")
    result = packet["result"]
    receipt = packet.get("moss_receipt")
    if relay is not None and len(indices) == 2 and isinstance(receipt, str) and len(receipt) == 64:
        verified = relay.result(indices[0], indices[1], receipt)
        if verified is not None:
            result = verified
    return Calculation(tuple(commits[index] for index in indices), result, packet["matches"], packet["skipped"])


class MossRelay:
    def __init__(self, transport: MossTransport, scope: TaskScope, files: FilesRelay, spec: RunSpec):
        self.transport = transport
        self.scope = scope
        self.files = files
        self.receipts: OrderedDict[tuple[int, int, str], MossResult] = OrderedDict()
        self.errors: OrderedDict[str, MossResult] = OrderedDict()
        positional, named = preset_arguments(spec.args)
        self.separators = {DEFAULT_SEPARATOR}
        self.separators.update(value for value in [*positional, named.get("separator")] if isinstance(value, str))

    def members(self, raw: object) -> dict[int, int]:
        if not isinstance(raw, list) or not 2 <= len(raw) <= MAX_MOSS_BATCH:
            raise ValueError("Недопустимый размер пачки MOSS")
        members = {}
        for item in raw:
            if not isinstance(item, list) or len(item) != 2:
                raise ValueError("Недопустимая посылка MOSS")
            alias, index = item
            if type(alias) is not int or not 0 <= alias < 2**31 or alias in members:
                raise ValueError("Недопустимый идентификатор посылки MOSS")
            self.files.commit(index)
            members[alias] = index
        return members

    def result(self, left: int, right: int, receipt: str) -> MossResult | None:
        return self.receipts.get((left, right, receipt)) or self.errors.get(receipt)

    def remember(self, left: int, right: int, result: MossResult) -> None:
        for first, second, comparison in ((left, right, result), (right, left, result.reversed())):
            key = (first, second, moss_fingerprint(comparison))
            self.receipts[key] = comparison
            self.receipts.move_to_end(key)
        while len(self.receipts) > MAX_MOSS_RECEIPTS:
            self.receipts.popitem(last=False)

    def failure(self, event: str, reason: str) -> dict[str, Any]:
        result = MossResult(0, 0, 0, False, reason)
        key = moss_fingerprint(result)
        self.errors[key] = result
        self.errors.move_to_end(key)
        if len(self.errors) > MAX_MOSS_BATCH:
            self.errors.popitem(last=False)
        return {"event": event, "error": reason}

    def reply(self, members: dict[int, int], results: dict[tuple[int, int], MossResult]) -> dict[str, Any]:
        rows = []
        for (left, right), result in results.items():
            if left not in members or right not in members or left == right:
                continue
            self.remember(members[left], members[right], result)
            rows.append([left, right, asdict(result)])
        return {"event": "moss_results", "rows": rows}

    def submission_format(self, packet: dict[str, Any]) -> tuple[tuple[str, ...], str]:
        globs, separator = packet.get("file_globs"), packet.get("separator")
        if not self.scope.name or not self.scope.paths:
            raise ValueError("Для MOSS нужна задача с опубликованными масками allow_change")
        if not isinstance(globs, list) or not all(isinstance(glob, str) for glob in globs):
            raise ValueError("Недопустимые маски MOSS")
        if not isinstance(separator, str) or len(separator) > 4000:
            raise ValueError("Недопустимый разделитель файлов MOSS")
        if separator.strip() and separator not in self.separators:
            raise ValueError("Укажите текстовый разделитель MOSS в аргументах запуска")
        return tuple(globs), separator

    def probe(self, packet: dict[str, Any]) -> dict[str, Any]:
        globs, separator = self.submission_format(packet)
        commit = self.files.commit(packet.get("index"))
        available = bool(moss_submission(commit, self.scope, globs, separator))
        return {"event": "moss_available", "available": available}

    def compare(self, packet: dict[str, Any]) -> dict[str, Any]:
        globs, separator = self.submission_format(packet)
        language, ignore_limit = packet.get("language"), packet.get("ignore_limit")
        if not isinstance(language, str) or type(ignore_limit) is not int:
            raise ValueError("Недопустимый язык или лимит MOSS")
        members = self.members(packet.get("members"))
        commits = {alias: self.files.commit(index) for alias, index in members.items()}
        submissions = {
            alias: moss_submission(commit, self.scope, globs, separator) for alias, commit in commits.items()
        }
        identities = {
            alias: {"repository": commit.repository, "sha": commit.sha, "student": commit.student}
            for alias, commit in commits.items()
        }
        try:
            results = self.transport.compare(submissions, MossOptions(language, ignore_limit, identities))
        except MossBatchRejected as error:
            return self.failure("moss_rejected", str(error))
        except MossUnavailable as error:
            return self.failure("moss_unavailable", str(error))
        return self.reply(members, results)


def calculations(
    source: IO[bytes], destination: IO[bytes], files: FilesRelay, relay: MossRelay | None
) -> Iterator[Calculation]:
    while True:
        packet = receive(source)
        event = packet.get("event")
        if event == "done":
            return
        if event == "error":
            raise ValueError(str(packet.get("error", ""))[:1500] or "Ошибка скрипта антиплагиата")
        if event == "moss" and relay is not None:
            send(destination, relay.compare(packet))
        elif event == "moss_probe" and relay is not None:
            send(destination, relay.probe(packet))
        elif event == "files":
            files.files(packet.get("index"), destination)
        elif event == "delta":
            files.delta(packet.get("left"), packet.get("right"), destination)
        elif event == "calculation":
            yield decode_calculation(packet, files.commits, relay)
        else:
            raise ValueError("Недопустимый ответ интерпретатора антиплагиата")


def calculate(
    spec: RunSpec,
    scripts: Mapping[str, Mapping[str, str]],
    commits: list[Commit],
    transport: MossTransport | None,
    *,
    moss_paths: tuple[str, ...] = (),
) -> Generator[Calculation, None, None]:
    files = FilesRelay(commits)
    relay = MossRelay(transport, TaskScope(spec.task, moss_paths), files, spec) if transport is not None else None
    try:
        with sandbox_process() as child:
            assert child.stdin is not None and child.stdout is not None
            send(
                child.stdin,
                {
                    "spec": spec.model_dump(),
                    "scripts": scripts,
                    "count": len(commits),
                    "paths": moss_paths,
                    "with_moss": relay is not None,
                },
            )
            for commit in commits:
                send(child.stdin, {"commit": encode_commit(commit)})
            yield from calculations(child.stdout, child.stdin, files, relay)
    except (BrokenPipeError, RuntimeError) as error:
        raise ValueError(f"Не удалось выполнить расчёт в песочнице: {error}") from error
