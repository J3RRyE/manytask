"""Долговечный локальный воркер антиплагиата, отдельный от Flask."""

import argparse
import fcntl
import logging
import os
import resource
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import closing
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from zoneinfo import ZoneInfo

from .comparison import unique_commits
from .delivery import delivery_for
from .delivery.archive import export_commits
from .delivery.base import Source, TaskScope
from .models import Commit
from .moss.transport import StanfordMoss
from .run_output import publish_output
from .run_spec import RunSpec
from .sandbox import calculate
from .settings import data_root, gitlab_hosts, moss_accounts
from .storage import QueueJob, Storage


logger = logging.getLogger(__name__)
MOSCOW = ZoneInfo("Europe/Moscow")


def commits_for(
    storage: Storage,
    sources: list[Source],
    scope: TaskScope,
    hosts: frozenset[str],
    *,
    task_names: tuple[str, ...] = (),
) -> Iterator[Commit]:
    """Прочитать только указанные пользователем источники."""
    for source in sources:
        delivery = delivery_for(storage.source_dir(source), source, hosts)
        if scope.name or source.kind == "zip":
            yield from delivery.commits(scope)
        elif not task_names:
            raise ValueError("Для проверки всех задач из GitLab или Stash нужны опубликованные задачи курса")
        else:
            for name in task_names:
                others = tuple(other for other in task_names if other != name)
                yield from delivery.commits(TaskScope(name, other_tasks=others))


def source_revisions(storage: Storage, sources: list[Source]) -> dict[str, str]:
    """Записать поколение снимка, опубликованное к началу обработки."""
    filenames = {"gitlab": "projects.json", "ftp": "snapshots.json", "zip": "solutions.zip"}
    revisions = {}
    for source in sources:
        path = storage.source_dir(source) / filenames[source.kind]
        if path.is_file():
            with path.open("rb") as stream:
                checksum = sha256()
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    checksum.update(chunk)
            revisions[source.id] = checksum.hexdigest()
    return revisions


def process(storage: Storage, job: QueueJob, *, moss_enabled: bool = True) -> dict[str, Any]:
    hosts = gitlab_hosts(os.environ.get("GITLAB_URL", ""))
    if job.kind == "sync":
        source = storage.source(job.target)
        delivery = delivery_for(storage.source_dir(source), source, hosts)
        return {"repositories": delivery.sync()}
    if job.kind == "export":
        return export_source(storage, job, hosts)
    spec = RunSpec.model_validate(job.payload["spec"])
    accounts = moss_accounts(storage.load_moss_accounts()) if moss_enabled else ()
    if accounts:
        start = int(job.id, 16) % len(accounts)
        accounts = accounts[start:] + accounts[:start]
    frozen = job.payload.get("sources", {})
    sources = [
        Source(**frozen[source_id]) if source_id in frozen else storage.source(source_id) for source_id in spec.sources
    ]
    scope = TaskScope(spec.task, other_tasks=tuple(job.payload.get("other_tasks", ())))
    settings = {**job.payload, "source_revisions": source_revisions(storage, sources)}
    with TemporaryDirectory(dir=storage.root) as temporary:
        artifacts = Path(temporary)
        transport = StanfordMoss(accounts, artifacts) if accounts else None
        commits = unique_commits(
            commits_for(storage, sources, scope, hosts, task_names=tuple(job.payload.get("task_names", ())))
        )
        output = storage.root / "runs" / job.id
        with closing(
            calculate(spec, job.payload["scripts"], commits, transport, moss_paths=tuple(job.payload["paths"]))
        ) as rows:
            return publish_output(output, rows, settings, artifacts)


def export_source(storage: Storage, job: QueueJob, hosts: frozenset[str]) -> dict[str, Any]:
    source = storage.source(job.target)
    delivery = delivery_for(storage.source_dir(source), source, hosts)
    folder = storage.root / "exports"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    scope = TaskScope(job.payload["task"], other_tasks=tuple(job.payload.get("other_tasks", ())))
    revisions = unique_commits(delivery.commits(scope))
    with TemporaryDirectory(dir=folder) as temp:
        path = Path(temp) / "solutions.zip"
        export_commits(path, source.id, iter(revisions))
        path.rename(folder / f"{job.id}.zip")
    return {"commits": len(revisions)}


def protect_memory(job: QueueJob) -> None:
    if job.kind == "run":
        # На macOS RLIMIT_AS может считаться неприменимым. Python и таймаут остаются отдельным процессом.
        limit = int(os.environ.get("ANTIPLAG_RUN_MEMORY_MIB", "768")) * 1024 * 1024
        try:
            resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
        except (ValueError, OSError):
            if sys.platform != "darwin":
                raise


def execute(storage: Storage, job: QueueJob, *, moss_enabled: bool = True) -> None:
    try:
        protect_memory(job)
        summary = process(storage, job, moss_enabled=moss_enabled)
    except (ValueError, LookupError, TypeError, SyntaxError) as error:
        storage.finish(job.id, error=str(error)[:1500] or type(error).__name__)
    except MemoryError:
        storage.finish(job.id, error="Запуск превысил лимит памяти")
    except Exception as error:
        logger.error("Антиплагиат: %s (%s)", job.id, type(error).__name__)
        storage.finish(job.id, error=f"Сбой воркера ({type(error).__name__})")
    else:
        storage.finish(job.id, summary=summary)


def supervise(storage: Storage, job: QueueJob, lock: int, *, moss_enabled: bool) -> None:
    duration = int(os.environ.get("ANTIPLAG_JOB_TIMEOUT", str(4 * 60 * 60)))
    command = [sys.executable, "-m", "manytask.antiplag.worker", "--job", job.id]
    if not moss_enabled:
        command.append("--no-moss")
    with subprocess.Popen(
        command,
        env={**os.environ, "ANTIPLAG_DIR": str(storage.root)},
        start_new_session=True,
        pass_fds=(lock,),
    ) as child:
        try:
            if child.wait(timeout=duration) != 0:
                storage.finish(job.id, error="Процесс воркера завершился с ошибкой")
        except (subprocess.TimeoutExpired, KeyboardInterrupt):
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            child.wait()
            storage.finish(job.id, error="Запуск прерван или превысил таймаут")
            if sys.exc_info()[0] is KeyboardInterrupt:
                raise


def loop(storage: Storage, once: bool, *, moss_enabled: bool) -> None:
    path = storage.root / "worker.lock"
    with os.fdopen(os.open(path, os.O_CREAT | os.O_RDWR, 0o600), "rb") as lockfile:
        try:
            fcntl.flock(lockfile, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("Воркера антиплагиата для этого хранилища уже запустили") from None
        storage.fail_interrupted()
        while True:
            storage.schedule(datetime.now(MOSCOW))
            job = storage.claim()
            if job:
                supervise(storage, job, lockfile.fileno(), moss_enabled=moss_enabled)
            elif once:
                return
            else:
                time.sleep(2)


def request_shutdown(_signal: int, _frame: Any) -> None:
    raise KeyboardInterrupt


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", help="Обработать очередь и выйти")
    parser.add_argument("--job", help=argparse.SUPPRESS)
    parser.add_argument("--no-moss", action="store_true", help="Запретить любые обращения к Stanford MOSS")
    options = parser.parse_args()
    storage = Storage(Path(data_root()))
    if options.job:
        job = storage.job(options.job)
        if job.status == "running":
            execute(storage, job, moss_enabled=not options.no_moss)
    else:
        signal.signal(signal.SIGTERM, request_shutdown)
        try:
            loop(storage, options.once, moss_enabled=not options.no_moss)
        except KeyboardInterrupt:
            return


if __name__ == "__main__":
    main()
