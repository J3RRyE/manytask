"""Настройка источников и передача ZIP локальному воркеру."""

import re
from dataclasses import replace
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4

from flask import abort, flash, redirect, request, send_file, url_for
from flask.typing import ResponseReturnValue

from ..delivery.archive import MAX_ARCHIVE_BYTES
from ..delivery.base import Source
from ..delivery.ftp import ftp_location
from ..delivery.gitlab_api import validate_group, validate_project
from ..settings import gitlab_hosts, stash_hosts
from . import bp, course, store
from .pages import tasks


def redirect_sources() -> ResponseReturnValue:
    return redirect(url_for("antiplag.section", name="sources"))


def form_name() -> str:
    name = request.form.get("name", "").strip()
    if not 1 <= len(name) <= 120:
        raise ValueError("Введите название источника до 120 символов")
    return name


def update_interval(old: Source | None) -> int | None:
    mode = request.form.get("refresh_mode")
    if mode is None:
        return old.refresh_minutes if old else None
    if mode == "daily":
        return None
    if mode == "manual":
        return 0
    interval = request.form.get("refresh_minutes", type=int)
    if mode != "interval" or interval is None or not 1 <= interval <= 525600:
        raise ValueError("Укажите интервал обновления в минутах от 1 до 525600")
    return interval


def template_revision(old: Source | None = None) -> str:
    value = request.form.get("template_revision", old.template_revision if old else "").strip().lower()
    if value and not re.fullmatch(r"[a-f0-9]{40}", value):
        raise ValueError("Введите полный SHA коммита шаблона курса")
    return value


@bp.post("/sources/gitlab")
def save_gitlab() -> ResponseReturnValue:
    try:
        name = form_name()
        source_id = request.form.get("source_id", "")
        old = store().source(source_id) if source_id else None
        if old is not None and old.kind != "gitlab":
            abort(404)
        origin, path = validate_group(request.form.get("group", ""), gitlab_hosts(course().gitlab_api.base_url))
        group = f"{origin}/{path}"
        token = request.form.get("token", "").strip()
        if not token and old and group == old.group:
            token = old.token
        if not token or len(token) > 1024 or any(not 33 <= ord(char) <= 126 for char in token):
            raise ValueError("Введите read-only токен GitLab для этой группы")
        branch = request.form.get("branch", "").strip()
        if len(branch) > 255:
            raise ValueError("Слишком длинная маска ветки")
        if old is not None and group != old.group:
            raise ValueError("Для другой группы добавьте новый источник")
        projects = tuple(dict.fromkeys(request.form.get("projects", "").split()))
        if len(projects) > 500:
            raise ValueError("Укажите до 500 путей репозиториев")
        for project in projects:
            validate_project(project, path)
        source = Source(
            old.id if old else uuid4().hex,
            name,
            "gitlab",
            group,
            token,
            branch,
            projects,
            refresh_minutes=update_interval(old),
            template_revision=template_revision(old),
        )
        refresh = old is None or (token, branch, projects) != (old.token, old.branch, tuple(old.projects))
        store().save_source(source, queue_refresh=refresh)
        flash("Источник сохранён. Обновление в очереди." if refresh else "Источник сохранён.", "success")
    except (ValueError, LookupError) as error:
        flash(str(error), "danger")
    return redirect_sources()


@bp.post("/sources/zip")
def upload_zip() -> ResponseReturnValue:
    try:
        source = Source(uuid4().hex, form_name(), "zip")
        _store_upload(store().source_dir(source))
        store().save_source(source)
        flash("Архив добавлен. Проверка поставлена в очередь.", "success")
    except ValueError as error:
        flash(str(error), "danger")
    return redirect_sources()


def _store_upload(folder: Path) -> None:
    upload = request.files.get("archive")
    if upload is None:
        raise ValueError("Выберите ZIP с решениями")
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    total = 0
    with NamedTemporaryFile(dir=folder, delete=False) as file:
        temporary = Path(file.name)
        try:
            while chunk := upload.stream.read(1024 * 1024):
                total += len(chunk)
                if total > MAX_ARCHIVE_BYTES:
                    raise ValueError("Архив превышает 256 МБ")
                file.write(chunk)
            file.close()
            temporary.rename(folder / "solutions.zip")
        finally:
            temporary.unlink(missing_ok=True)


@bp.post("/sources/<source_id>/sync")
def sync_source(source_id: str) -> ResponseReturnValue:
    try:
        store().sync(source_id)
    except LookupError:
        abort(404)
    return redirect_sources()


@bp.post("/sources/stash")
def save_stash() -> ResponseReturnValue:
    try:
        name = form_name()
        address = request.form.get("address", "").strip()
        _, _, _, tls = ftp_location(address, stash_hosts())
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        if (username or password) and not tls:
            raise ValueError("Для FTP с логином и паролем используйте FTPS")
        if len(username) > 200 or len(password) > 1024 or any(char in username + password for char in "\r\n\0"):
            raise ValueError("Недопустимые параметры доступа к Stash")
        source = Source(
            uuid4().hex, name, "ftp", address, password, username=username, template_revision=template_revision()
        )
        store().save_source(source)
        flash("Stash добавлен. Обновление поставлено в очередь.", "success")
    except ValueError as error:
        flash(str(error), "danger")
    return redirect_sources()


@bp.post("/sources/<source_id>/stash-template")
def save_stash_template(source_id: str) -> ResponseReturnValue:
    try:
        source = store().source(source_id)
        if source.kind != "ftp":
            abort(404)
        store().save_source(replace(source, template_revision=template_revision(source)), queue_refresh=False)
        flash("Граница шаблона сохранена.", "success")
    except LookupError:
        abort(404)
    except ValueError as error:
        flash(str(error), "danger")
    return redirect_sources()


@bp.post("/sources/<source_id>/export")
def queue_export(source_id: str) -> ResponseReturnValue:
    task = request.form.get("task", "").strip()
    published = tasks()
    if not task or (published and task not in published) or len(task) > 160:
        flash("Выберите одну задачу для выгрузки", "danger")
        return redirect_sources()
    try:
        store().enqueue_export(source_id, task, tuple(name for name in published if name != task))
    except LookupError:
        abort(404)
    return redirect_sources()


@bp.get("/exports/<job_id>")
def download_export(job_id: str) -> ResponseReturnValue:
    try:
        job = store().job(job_id)
    except LookupError:
        abort(404)
    path = store().root / "exports" / f"{job.id}.zip"
    if job.kind != "export" or job.status != "done" or not path.is_file():
        abort(404)
    return send_file(path, as_attachment=True, download_name=f"solutions-{job.id}.zip")
