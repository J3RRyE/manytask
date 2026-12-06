import logging.config
from pathlib import Path
from types import SimpleNamespace

import pytest
from flask import Flask
from flask.testing import FlaskClient
from gitlab.const import AccessLevel
from gitlab.v4.objects import GroupManager

from manytask.antiplag.storage import Storage
from manytask.glab import GitLabApi, Student
from manytask.main import create_app


@pytest.fixture()
def flask_test_app() -> FlaskClient:
    app = create_app(test=True)
    yield app


@pytest.fixture()
def flask_test_client(flask_test_app: Flask) -> FlaskClient:
    with flask_test_app.test_client() as client:
        yield client


@pytest.fixture
def mirror(monkeypatch, tmp_path):
    settings = {
        "MANYTASK_READ_ONLY_COURSE": str(Path(__file__).with_name(".manytask.test.yml")),
        "MANYTASK_STUDENTS_URL": "https://course-gitlab.example/students",
        "FLASK_SECRET_KEY": "test-key",
        "REGISTRATION_SECRET": "registration",
        "ADMIN_REGISTRATION_SECRET": "admin-registration",
        "TESTER_TOKEN": "tester",
        "CACHE_DIR": str(tmp_path / "cache"),
        "SOLUTIONS_DIR": str(tmp_path / "solutions"),
        "ANTIPLAG_DIR": str(tmp_path / "antiplag"),
        "GITLAB_URL": "https://gitlab.example",
        "GITLAB_ADMIN_TOKEN": "read-api",
        "GITLAB_COURSE_GROUP": "course/teachers",
        "GITLAB_COURSE_PUBLIC_REPO": "",
        "GITLAB_COURSE_STUDENTS_GROUP": "",
        "GITLAB_CLIENT_ID": "mirror-client",
        "GITLAB_CLIENT_SECRET": "mirror-secret",
        "GDOC_ACCOUNT_CREDENTIALS_BASE64": "unused-in-mirror",
    }
    for key, value in settings.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(logging.config, "dictConfig", lambda config: None)

    def find_course_group(manager, path, **kwargs):
        assert path == "course/teachers"
        def find_member(user_id, *, timeout, obey_rate_limit):
            assert timeout == 5 and not obey_rate_limit
            return SimpleNamespace(access_level=AccessLevel.DEVELOPER) if user_id == 1 else None

        return SimpleNamespace(
            name="Course administrators", members_all=SimpleNamespace(get=find_member)
        )

    monkeypatch.setattr(GroupManager, "get", find_course_group)
    app = create_app()
    app.config.update(
        TESTING=True,
        SERVER_NAME="manytask.example",
        PREFERRED_URL_SCHEME="https",
        ANTIPLAG_DIR=settings["ANTIPLAG_DIR"],
    )
    monkeypatch.setattr(app.oauth.gitlab, "authorize_access_token", lambda: {"access_token": "fixture"})
    monkeypatch.setattr(
        GitLabApi,
        "get_authenticated_student",
        lambda api, token: Student(1, "teacher", "Test Teacher", course_admin=True),
    )
    return app


@pytest.fixture
def mirror_store(mirror) -> Storage:
    return Storage(Path(mirror.config["ANTIPLAG_DIR"]))
