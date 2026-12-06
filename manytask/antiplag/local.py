"""Локальный Manytask для проверки антиплагиата без GitLab OAuth и Google Sheets."""

import argparse
import os
import secrets
from pathlib import Path
from typing import cast

import yaml
from cachelib import SimpleCache
from filelock import FileLock
from flask import redirect, render_template, url_for
from flask.typing import ResponseReturnValue

from ..course import Course
from ..gdoc import GoogleDocApi
from ..glab import GitLabApi
from ..main import CustomFlask
from ..solutions import SolutionsApi
from .settings import data_root
from .storage import Storage
from .web import bp
from .web.auth import current_admin


def local_secret(folder: Path, name: str) -> Path:
    path = folder / name
    with FileLock(folder / ".local-secrets.lock", mode=0o600):
        if not path.exists():
            with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as file:
                file.write(secrets.token_urlsafe(32) + "\n")
    return path


def local_app(config_path: Path | None = None, root: Path | None = None) -> CustomFlask:
    app = CustomFlask("manytask")
    storage = Storage(root or data_root())
    app.config.update(
        ANTIPLAG_DIR=storage.root,
        ANTIPLAG_LOCAL_ADMIN=True,
        ANTIPLAG_LOCAL_KEY=local_secret(storage.root, "local-admin.key"),
        SESSION_COOKIE_NAME="manytask_local_session",
        SESSION_COOKIE_SAMESITE="Lax",
    )
    app.secret_key = local_secret(storage.root, "local-session.key").read_text().strip()
    app.course = Course(
        cast(GoogleDocApi, None),
        GitLabApi("https://gitlab.manytask.org", "", "", "", ""),
        SolutionsApi(base_folder=str(storage.root / "reported-solutions")),
        "",
        "",
        False,
        SimpleCache(default_timeout=0),
    )
    path = config_path or Path(".manytask.example.yml")
    app.course.store_config(yaml.safe_load(path.read_text()))
    app.register_blueprint(bp)
    app.add_url_rule("/", view_func=local_home)
    app.add_url_rule("/healthcheck", view_func=healthcheck)
    return app


def healthcheck() -> ResponseReturnValue:
    return {"status": "ok"}


def local_home() -> ResponseReturnValue:
    from flask import current_app

    admin = current_admin()
    if not admin:
        return redirect(url_for("antiplag.local_login"))
    app = cast(CustomFlask, current_app)
    return render_template(
        "antiplag/local_home.html",
        current_course=app.course,
        course_favicon=app.course.favicon,
        course_name=app.course.name,
        username=admin,
        show_antiplag=True,
        is_course_admin=True,
        scores={},
        approved_score=0,
        bonus_score=0,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=5050)
    parser.add_argument("--course-config", type=Path)
    args = parser.parse_args()
    local_app(args.course_config).run(host="127.0.0.1", port=args.port, debug=False, use_reloader=False)


if __name__ == "__main__":
    main()
