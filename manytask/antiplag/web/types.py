"""Сохранение описания пользовательского типа."""

from flask import flash, redirect, request, url_for
from flask.typing import ResponseReturnValue

from ..catalog import PRESETS
from ..data_types import BUILTIN_TYPES, parse_fields
from ..python_rules import script_name
from . import bp, store


@bp.post("/types")
def save_type() -> ResponseReturnValue:
    name = request.form.get("name", "").strip()
    definition = request.form.get("definition", "")
    try:
        script_name(name)
        if len(name) > 80 or name in PRESETS or any(name == cls.__name__ for cls in BUILTIN_TYPES):
            raise ValueError("Укажите уникальное имя типа до 80 символов")
        parsed = parse_fields(definition)
        schema = "\n".join(f"{field}: {kind.__name__}" for field, kind in parsed.items())
        store().save_script("type", name, name, schema)
        flash("Тип сохранён", "success")
    except ValueError as error:
        flash(str(error), "danger")
    return redirect(url_for("antiplag.section", name="types"))
