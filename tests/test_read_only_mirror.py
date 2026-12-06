from types import SimpleNamespace

import gitlab
import pytest
from gitlab.v4.objects import GroupManager


def test_mirror_oauth_and_live_course_role(mirror, monkeypatch):
    client = mirror.test_client()
    base = "https://manytask.example"
    assert client.get("/", base_url=base).location == "/signup"
    assert client.get("/admin/antiplag/local-login", base_url=base).status_code == 404
    assert client.post("/admin/antiplag/local-logout", base_url=base).status_code == 404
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
    assert nav_link in client.get("/", base_url=base).data
    assert client.get("/admin/antiplag/section/runs", base_url=base).status_code == 200
    no_members = SimpleNamespace(get=lambda user_id, **kwargs: None)
    monkeypatch.setattr(GroupManager, "get", lambda manager, path, **kwargs: SimpleNamespace(members_all=no_members))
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


def test_missing_course_admin_group_is_reported_as_missing(mirror, monkeypatch):
    def missing_group(manager, path, **kwargs):
        raise gitlab.GitlabGetError("Not found", response_code=404)

    monkeypatch.setattr(GroupManager, "get", missing_group)
    with pytest.raises(RuntimeError, match="Unable to find group course/teachers"):
        mirror.course.gitlab_api._get_group_by_name("course/teachers")
    assert not mirror.course.gitlab_api.is_course_admin(1)
