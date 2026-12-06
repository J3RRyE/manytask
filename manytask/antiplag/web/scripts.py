"""Изменение пользовательских пресетов, функций и фильтров."""

from flask import abort, flash, redirect, request, url_for
from flask.typing import ResponseReturnValue

from ..catalog import PRESETS
from ..python_rules import PythonRules, script_name
from ..storage import ScriptSnapshot
from . import bp, store


SECTIONS = {"preset": "presets", "function": "functions", "filter": "filters"}


@bp.post("/scripts/<kind>")
def save_script(kind: str) -> ResponseReturnValue:
    if kind not in SECTIONS:
        abort(404)
    name = request.form.get("name", "").strip()
    title = request.form.get("title", "").strip()
    code = request.form.get("code", "")

    def validate(proposed: ScriptSnapshot) -> None:
        PythonRules({}, types=proposed["type"]).function(code)

    try:
        script_name(name)
        if name in PRESETS or len(name) > 80 or not title or len(title) > 120:
            raise ValueError("Укажите уникальное имя и заголовок длиной до 120 символов")
        store().save_script(kind, name, title, code, validate=validate)
        flash("Скрипт сохранён", "success")
    except (ValueError, SyntaxError) as error:
        flash(str(error), "danger")
        return {"error": str(error)}, 400
    return redirect(url_for("antiplag.section", name=SECTIONS[kind]))


@bp.post("/scripts/<kind>/<name>/delete")
def delete_script(kind: str, name: str) -> ResponseReturnValue:
    if kind not in SECTIONS:
        abort(404)
    store().delete_script(kind, name)
    return redirect(url_for("antiplag.section", name=SECTIONS[kind]))
