"""Read-only course configuration for a Manytask test mirror."""

from pathlib import Path

import yaml
from flask import abort, request

from .course import Course


DISABLED_ENDPOINTS = frozenset({
    "api.report_score",
    "api.update_cache",
    "api.update_config",
    "web.create_project",
})


def load_course(course: Course, path: str) -> None:
    config = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    course.store_config(config)


def prevent_course_writes() -> None:
    if request.endpoint in DISABLED_ENDPOINTS or (request.endpoint == "web.signup" and request.method == "POST"):
        abort(403)
