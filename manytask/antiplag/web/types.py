"""Сохранение описания пользовательского типа."""

from flask import flash, redirect, request, url_for
from flask.typing import ResponseReturnValue

from ..catalog import PRESETS
from ..data_types import BUILTIN_TYPES, parse_fields
from ..python_rules import PythonRules, script_name
from ..storage import ScriptSnapshot
from . import bp, store


def validate_existing_rules(proposed: ScriptSnapshot) -> None:
    rules = PythonRules({}, types=proposed["type"])
    for kind in ("function", "filter", "preset"):
        for name, code in proposed[kind].items():
            try:
                rules.function(code)
            except (ValueError, SyntaxError) as error:
                raise ValueError(f"Изменение типа несовместимо со скриптом «{name}»: {error}") from None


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
        store().save_script("type", name, name, schema, validate=validate_existing_rules)
        flash("Тип сохранён", "success")
    except ValueError as error:
        flash(str(error), "danger")
    return redirect(url_for("antiplag.section", name="types"))
