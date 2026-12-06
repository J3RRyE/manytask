"""Проверка роли администратора, локальной сессии и CSRF."""

import hashlib
import secrets
import time
from pathlib import Path
from urllib.parse import urlsplit

from flask import Response, abort, current_app, g, redirect, render_template, request, session, url_for
from flask.typing import ResponseReturnValue

from ..delivery.archive import MAX_ARCHIVE_BYTES
from . import bp, course, store


def csrf() -> str:
    token = session.get("_antiplag_csrf")
    if not isinstance(token, str):
        token = secrets.token_urlsafe(32)
        session["_antiplag_csrf"] = token
    return token


def local_enabled() -> bool:
    host = urlsplit(f"//{request.host}").hostname
    return (
        current_app.config.get("ANTIPLAG_LOCAL_ADMIN") is True
        and request.remote_addr in ("127.0.0.1", "::1")
        and host in ("127.0.0.1", "::1", "localhost")
    )


def session_key(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def current_admin() -> str | None:
    if local_enabled():
        token = session.get("_antiplag_local")
        if isinstance(token, str) and store().valid_session(session_key(token), int(time.time())):
            return "local-admin"
    gitlab = session.get("gitlab")
    if not isinstance(gitlab, dict):
        return None
    if not current_app.config.get("MANYTASK_READ_ONLY") and gitlab.get("course_admin") is not True:
        return None
    user_id, username = gitlab.get("user_id"), gitlab.get("username")
    if type(user_id) is not int or not isinstance(username, str) or not username:
        return None
    return username if course().gitlab_api.is_antiplag_admin(user_id) else None


@bp.before_request
def admin_guard() -> None:
    if request.endpoint == "antiplag.local_login":
        if not local_enabled():
            abort(404)
    else:
        g.antiplag_admin = current_admin()
        if not g.antiplag_admin:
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


@bp.route("/local-login", methods=["GET", "POST"])
def local_login() -> ResponseReturnValue:
    """Принять случайный локальный ключ только для процесса на loopback."""
    if request.method == "GET":
        return render_template("antiplag/login.html", csrf=csrf())
    path = Path(current_app.config["ANTIPLAG_LOCAL_KEY"])
    supplied = request.form.get("password", "")
    if not supplied.isascii() or not secrets.compare_digest(path.read_text().strip(), supplied):
        return render_template("antiplag/login.html", csrf=csrf(), error="Неверный ключ"), 403
    previous = session.pop("_antiplag_local", None)
    if isinstance(previous, str):
        store().revoke_session(session_key(previous))
    session.pop("_antiplag_csrf", None)
    token = secrets.token_urlsafe(32)
    store().add_session(session_key(token), int(time.time()) + 8 * 60 * 60)
    session["_antiplag_local"] = token
    return redirect(url_for("antiplag.section", name="runs"))


@bp.post("/local-logout")
def local_logout() -> ResponseReturnValue:
    if not local_enabled():
        abort(404)
    token = session.pop("_antiplag_local", None)
    if isinstance(token, str):
        store().revoke_session(session_key(token))
    session.pop("_antiplag_csrf", None)
    return redirect(url_for("antiplag.local_login"))
