import logging.config
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock

import pytest
import yaml
from flask import Flask
from flask.testing import FlaskClient

from manytask.antiplag.storage import Storage
from manytask.gdoc import GoogleDocApi, RatingTable
from manytask.glab import GitLabApi, Student
from manytask.main import CustomFlask, create_app


@pytest.fixture()
def flask_test_app(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> CustomFlask:
    settings = {
        "FLASK_DEBUG": "0",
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
        "GITLAB_CLIENT_ID": "test-client",
        "GITLAB_CLIENT_SECRET": "test-secret",
        "GDOC_ACCOUNT_CREDENTIALS_BASE64": "e30=",
        "GDOC_SPREADSHEET_ID": "test-sheet",
        "GDOC_SCOREBOARD_SHEET": "0",
    }
    for key, value in settings.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(logging.config, "dictConfig", lambda config: None)

    rating_table = Mock(spec=RatingTable)
    rating_table.get_scores_update_timestamp.return_value = datetime.now(timezone.utc).isoformat()
    rating_table.get_scores.return_value = {"task_0_0": 4}
    rating_table.get_reviews.return_value = {}
    rating_table.get_stats.return_value = {}
    rating_table.get_bonus_score.return_value = 0
    sheets = Mock(spec=GoogleDocApi)
    sheets.fetch_rating_table.return_value = rating_table
    sheets.get_spreadsheet_url.return_value = "https://docs.example/test-sheet"
    monkeypatch.setattr("manytask.gdoc.GoogleDocApi", lambda **config: sheets)

    monkeypatch.setattr(GitLabApi, "get_project", lambda api, student: object())
    monkeypatch.setattr(GitLabApi, "is_course_admin", lambda api, user_id: user_id == 1)
    student = Student(1, "teacher", "Test Teacher", course_admin=True, repo="https://gitlab.example/students/teacher")
    monkeypatch.setattr(GitLabApi, "get_authenticated_student", lambda api, token: student)
    app = create_app()
    app.config.update(TESTING=True, SERVER_NAME="manytask.example", PREFERRED_URL_SCHEME="https")
    app.config["ANTIPLAG_DIR"] = settings["ANTIPLAG_DIR"]
    app.course.store_config(yaml.safe_load(Path(__file__).with_name(".manytask.test.yml").read_text()))
    monkeypatch.setattr(
        app.oauth.gitlab,
        "authorize_access_token",
        lambda: {"access_token": "fixture", "refresh_token": "fixture-refresh"},
    )
    return app


@pytest.fixture()
def flask_test_client(flask_test_app: Flask) -> FlaskClient:
    with flask_test_app.test_client() as client:
        yield client


@pytest.fixture
def antiplag_store(flask_test_app: Flask) -> Storage:
    return Storage(Path(flask_test_app.config["ANTIPLAG_DIR"]))
