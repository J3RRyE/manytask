"""HTTP-граница страницы антиплагиата."""

from pathlib import Path
from typing import cast

from flask import Blueprint, current_app, g

from ...course import Course
from ..settings import data_root
from ..storage import Storage


bp = Blueprint("antiplag", __name__, url_prefix="/admin/antiplag")


def store() -> Storage:
    if "antiplag_store" not in g:
        g.antiplag_store = Storage(Path(current_app.config.get("ANTIPLAG_DIR", data_root())))
    return cast(Storage, g.antiplag_store)


def course() -> Course:
    return cast(Course, current_app.course)  # type: ignore[attr-defined]


from . import auth, moss, pages, runs, scripts, sources, types  # noqa: E402, F401
