import logging.config
from pathlib import Path

import pytest

from manytask.glab import GitLabApi, Student
from manytask.main import create_app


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
        "GITLAB_COURSE_GROUP": "",
        "GITLAB_COURSE_PUBLIC_REPO": "",
        "GITLAB_COURSE_STUDENTS_GROUP": "",
        "GITLAB_CLIENT_ID": "mirror-client",
        "GITLAB_CLIENT_SECRET": "mirror-secret",
        "GDOC_ACCOUNT_CREDENTIALS_BASE64": "unused-in-mirror",
    }
    for key, value in settings.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(logging.config, "dictConfig", lambda config: None)
    app = create_app()
    app.testing = True
    monkeypatch.setattr(app.oauth.gitlab, "authorize_access_token", lambda: {"access_token": "fixture"})
    monkeypatch.setattr(
        GitLabApi,
        "get_authenticated_student",
        lambda api, token: Student(1, "teacher", "Test Teacher", course_admin=True),
    )
    return app


def test_mirror_oauth_and_live_course_role(mirror, monkeypatch):
    client = mirror.test_client()
    base = "https://manytask.example"
    assert client.get("/", base_url=base).location == "/signup"
    assert client.get("/admin/antiplag/local-login", base_url=base).status_code == 404
    login = client.get("/login", base_url=base)
    assert login.location.startswith("https://gitlab.example/oauth/authorize?")
    assert "https%3A%2F%2Fmanytask.example%2Flogin_finish" in login.location
    callback = client.get("/login_finish", base_url=base)
    assert callback.location == "/"
    assert "Secure" in callback.headers["Set-Cookie"]
    with client.session_transaction(base_url=base) as session:
        assert session["gitlab"]["repo"] == "https://course-gitlab.example/students/teacher"
        assert "oauth_access_token" not in session["gitlab"]

    nav_link = ">Антиплагиат</a>".encode()
    monkeypatch.setattr(GitLabApi, "is_antiplag_admin", lambda api, user_id: True)
    assert nav_link in client.get("/", base_url=base).data
    assert client.get("/admin/antiplag/section/runs", base_url=base).status_code == 200
    monkeypatch.setattr(GitLabApi, "is_antiplag_admin", lambda api, user_id: False)
    assert nav_link not in client.get("/", base_url=base).data
    assert client.get("/admin/antiplag/section/runs", base_url=base).status_code == 403


def test_mirror_disables_writes_but_preserves_course(mirror):
    client = mirror.test_client()
    for path in ("/signup", "/create_project", "/api/report", "/api/update_config", "/api/update_cache"):
        assert client.post(path, headers={"Authorization": "tester"}).status_code == 403
    assert client.get("/api/healthcheck").status_code == 200
    assert client.get("/api/score", headers={"Authorization": "tester"}).status_code == 503
    assert mirror.course.config is not None
    assert mirror.course.googledoc_api is None
