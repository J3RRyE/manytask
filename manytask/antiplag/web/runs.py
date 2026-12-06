"""Создание запусков, повторное использование параметров и чтение результатов."""

import re
from dataclasses import asdict
from pathlib import Path
from typing import Any
from uuid import uuid4

from flask import abort, flash, redirect, request, send_file, url_for
from flask.typing import ResponseReturnValue

from ..catalog import MODES, PRESETS
from ..python_rules import compile_expression, compile_script
from ..run_output import read_rows
from ..run_spec import RunSpec, bound_preset, preset_arguments
from ..storage import QueueJob, ScriptSnapshot
from . import bp, store
from .pages import render, tasks


def validate_run(spec: RunSpec, scripts: ScriptSnapshot) -> None:
    preset = PRESETS.get(spec.preset)
    if preset:
        if spec.mode not in preset.modes:
            raise ValueError("Этот пресет недоступен в выбранном режиме")
        bound_preset(preset.handler, spec)
    else:
        custom = scripts["preset"].get(spec.preset)
        if custom is None:
            raise ValueError("Пресет не найден")
        compile_script(custom)
        preset_arguments(spec.args)
    for expression in (spec.condition, spec.left, spec.right):
        compile_expression(expression)


def submitted_run() -> dict[str, Any]:
    form = request.form
    spec = RunSpec.model_validate(
        {
            "title": form.get("title", "").strip(),
            "preset": form.get("preset"),
            "mode": form.get("mode"),
            "task": form.get("task", ""),
            "sources": list(dict.fromkeys(form.getlist("sources"))),
            "args": form.get("args", ""),
            "condition": form.get("condition", "").strip() or "value > 0",
            "left": form.get("left", "").strip() or "True",
            "right": form.get("right", "").strip() or "True",
            "latest": "latest" in form,
        }
    )
    sources = {}
    for source_id in spec.sources:
        source = asdict(store().source(source_id))
        source.pop("token")
        source.pop("username")
        sources[source_id] = source
    published = tasks()
    if spec.task and published and spec.task not in published:
        raise ValueError("Задача отсутствует в опубликованной конфигурации курса")
    if not spec.task and not published and any(source["kind"] != "zip" for source in sources.values()):
        raise ValueError("Для проверки всех задач из GitLab или Stash опубликуйте задачи курса или выберите одну")
    snapshot = store().script_snapshot()
    paths = published.get(spec.task, ())
    if spec.preset == "moss" and not paths:
        raise ValueError("Для MOSS выберите задачу с опубликованными масками allow_change")
    validate_run(spec, snapshot)
    return {
        "spec": spec.model_dump(),
        "scripts": snapshot,
        "paths": paths,
        "task_names": list(published) if not spec.task else [],
        "other_tasks": [name for name in published if spec.task and name != spec.task],
        "sources": sources,
    }


@bp.post("/runs")
def enqueue_run() -> ResponseReturnValue:
    try:
        job_id = store().enqueue_run(submitted_run())
    except (ValueError, SyntaxError, LookupError) as error:
        flash(str(error), "danger")
        return redirect(url_for("antiplag.section", name="runs"))
    return redirect(url_for("antiplag.run_detail", job_id=job_id))


def get_run(job_id: str) -> QueueJob:
    try:
        job = store().job(job_id)
    except LookupError:
        abort(404)
    if job.kind != "run":
        abort(404)
    return job


def output_file(job: QueueJob, name: str) -> Path:
    return store().root / "runs" / job.id / name


@bp.get("/runs/<job_id>")
def run_detail(job_id: str) -> ResponseReturnValue:
    job = get_run(job_id)
    offset = max(0, request.args.get("offset", default=0, type=int))
    report = request.args.get("view") == "moss"
    filename = "moss.jsonl" if report else "findings.jsonl"
    rows = read_rows(output_file(job, filename), offset) if job.status == "done" else []
    return render("runs", "detail", job=job, rows=rows, offset=offset, report=report)


@bp.get("/runs/<job_id>/zip")
def download_run(job_id: str) -> ResponseReturnValue:
    job = get_run(job_id)
    archive = output_file(job, "result.zip")
    if job.status != "done" or not archive.is_file():
        abort(404)
    return send_file(archive, as_attachment=True, download_name=f"antiplag-{job.id}.zip")


@bp.get("/runs/<job_id>/moss/<batch>/<filename>")
def moss_artifact(job_id: str, batch: str, filename: str) -> ResponseReturnValue:
    job = get_run(job_id)
    if (
        job.status != "done"
        or not re.fullmatch(r"[a-f0-9]{32}", batch)
        or not re.fullmatch(r"(?:submission_[0-9]+|report\.html|match[0-9]+(?:-(?:top|[01]))?\.html)\.txt", filename)
    ):
        abort(404)
    path = output_file(job, "moss-artifacts") / batch / filename
    if not path.is_file():
        abort(404)
    return send_file(path, mimetype="text/plain")


@bp.get("/runs/<job_id>/repeat")
def repeat_run(job_id: str) -> ResponseReturnValue:
    job = get_run(job_id)
    return render(
        "runs",
        "runs",
        jobs=store().jobs("run"),
        sources=store().sources(),
        presets=PRESETS,
        custom=store().scripts("preset"),
        modes=MODES,
        tasks=tasks(),
        templates=store().templates(),
        initial=job.payload["spec"],
    )


@bp.post("/templates")
def save_template() -> ResponseReturnValue:
    try:
        run_id = request.form.get("run_id")
        spec = get_run(run_id).payload["spec"] if run_id else submitted_run()["spec"]
        title = request.form.get("template_name", "").strip()
        if not 1 <= len(title) <= 120:
            raise ValueError("Введите имя шаблона до 120 символов")
        template_id = request.form.get("template_id", "")
        if template_id and template_id not in store().templates():
            abort(404)
        store().save_template(template_id or uuid4().hex, {**spec, "title": title})
        flash("Шаблон сохранён", "success")
    except (ValueError, SyntaxError, LookupError) as error:
        flash(str(error), "danger")
    return redirect(url_for("antiplag.section", name="runs"))


@bp.post("/templates/<template_id>/delete")
def delete_template(template_id: str) -> ResponseReturnValue:
    store().delete_template(template_id)
    return redirect(url_for("antiplag.section", name="runs"))
