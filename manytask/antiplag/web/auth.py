"""Проверка полномочий администратора курса и CSRF."""

import secrets

from flask import Response, abort, g, request, session

from ...web import valid_session
from ..delivery.archive import MAX_ARCHIVE_BYTES
from . import bp, course


def current_admin() -> str | None:
    identity = session.get("gitlab")
    if not isinstance(identity, dict) or identity.get("course_admin") is not True:
        return None
    user_id, username = identity.get("user_id"), identity.get("username")
    if type(user_id) is not int or not isinstance(username, str) or not username:
        return None
    if not isinstance(identity.get("version"), (int, float)) or not valid_session(session):
        return None
    return username if course().gitlab_api.is_course_admin(user_id) else None


@bp.app_template_global()
def antiplag_available() -> bool:
    return current_admin() is not None


def csrf() -> str:
    token = session.get("_antiplag_csrf")
    if not isinstance(token, str):
        token = secrets.token_urlsafe(32)
        session["_antiplag_csrf"] = token
    return token


@bp.before_request
def admin_guard() -> None:
    g.antiplag_admin = current_admin()
    if g.antiplag_admin is None:
        abort(403)
    if request.method == "POST":
        if (request.content_length or 0) > MAX_ARCHIVE_BYTES + 1024 * 1024:
            abort(413)
        actual = session.get("_antiplag_csrf")
        supplied = request.headers.get("X-CSRF-Token") or request.form.get("csrf") or ""
        if not supplied.isascii() or not isinstance(actual, str) or not secrets.compare_digest(actual, supplied):
            abort(400, "Недействительный CSRF-токен")


@bp.after_request
def protect_response(response: Response) -> Response:
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response
