"""Регрессии админского контура, очереди и вычислений."""

import io
import json
import re
import sys
from collections.abc import Mapping
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zipfile import ZipFile

import pytest

from manytask.antiplag.comparison import candidates, unique_commits
from manytask.antiplag.delivery.archive import ArchiveDelivery, write_commit
from manytask.antiplag.delivery.base import Source, TaskScope
from manytask.antiplag.evaluation import Evaluation, public_result
from manytask.antiplag.models import AddedLine, Commit, Job
from manytask.antiplag.moss import MossComparison
from manytask.antiplag.moss.transport import MossBatchRejected, MossOptions, MossUnavailable, ReportParser
from manytask.antiplag.presets.moss import MossResult
from manytask.antiplag.presets.speed import lines_per_minute
from manytask.antiplag.python_rules import PythonRules
from manytask.antiplag.run_output import publish_output
from manytask.antiplag.run_spec import RunSpec
from manytask.antiplag.sandbox import MossRelay, calculate, decode_calculation
from manytask.antiplag.sandbox_files import FilesRelay
from manytask.antiplag.sandbox_wire import moss_fingerprint
from manytask.antiplag.storage import Storage
from manytask.antiplag.web.pages import task_paths
from manytask.antiplag.worker import execute
from manytask.config import ManytaskTaskConfig


SCRIPTS = {"function": {}, "filter": {}, "preset": {}}


@pytest.fixture
def protocol_worker(monkeypatch):
    """Run the wire protocol on test data without requiring a local isolation tool."""
    project = str(Path(__file__).resolve().parents[1])
    entry = (
        f"import runpy, sys; sys.path.insert(0, {project!r}); "
        "runpy.run_module('manytask.antiplag.sandbox_runtime', run_name='__main__')"
    )
    monkeypatch.delenv("ANTIPLAG_SANDBOX_SOCKET", raising=False)
    monkeypatch.setattr(
        "manytask.antiplag.sandbox_process._sandbox_command", lambda: [sys.executable, "-I", "-c", entry]
    )


def commit(student="alice", sha="first", text="banned banned", **kwargs):
    return Commit(
        student=student,
        sha=sha,
        repository=f"students/{student}",
        task="task_0_0",
        files={"solution.cpp": text},
        added_lines=(AddedLine("solution.cpp", 1, text),),
        **kwargs,
    )


def csrf(response):
    return re.search(rb'name="csrf" value="([^"]+)"', response.data)[1].decode()


def sign_in(client):
    assert client.get("/login").location.startswith("https://gitlab.example/oauth/authorize?")
    assert client.get("/login_finish").location == "/"
    with client.session_transaction() as session:
        assert session["gitlab"]["oauth_access_token"] == "fixture"
        assert session["gitlab"]["oauth_refresh_token"] == "fixture-refresh"
    return csrf(client.get("/admin/antiplag/section/sources"))


def execute_next(storage, expected):
    job = storage.claim()
    assert job is not None and job.kind == expected
    execute(storage, job)
    job = storage.job(job.id)
    assert job.status == "done", job.error
    return job


def test_oauth_dashboard_runs_zip_and_denies_access_after_role_revocation(
    flask_test_app, antiplag_store, monkeypatch, protocol_worker
):
    monkeypatch.setattr("manytask.antiplag.worker.protect_memory", lambda job: None)
    client = flask_test_app.test_client()
    assert client.get("/admin/antiplag").status_code == 403
    assert client.post("/admin/antiplag/sources/stash").status_code == 403
    token = sign_in(client)
    dashboard = client.get("/").data
    assert b">Antiplagiarism</a>" in dashboard and b"4/10" in dashboard
    assert client.post("/admin/antiplag/runs", data={}).status_code == 400
    data = io.BytesIO()
    with ZipFile(data, "w") as archive:
        write_commit(archive, "fixture", commit())
    response = client.post(
        "/admin/antiplag/sources/zip",
        data={
            "csrf": token,
            "name": "Solutions",
            "archive": (io.BytesIO(data.getvalue()), "upload.zip"),
        },
    )
    assert response.status_code == 302
    storage = antiplag_store
    execute_next(storage, "sync")
    source = storage.sources()[0]
    response = client.post(
        "/admin/antiplag/runs",
        data={
            "csrf": token,
            "title": "Banwords",
            "mode": "single",
            "preset": "banwords",
            "task": "task_0_0",
            "sources": source.id,
            "args": "words=[\r\n    'BANNED',\r\n    'unused',\r\n],\r\ncase_sensitive=False",
            "condition": "value == 2",
        },
    )
    job_id = response.location.rsplit("/", 1)[-1]
    assert storage.job(job_id).status == "queued"
    template_error = client.post(
        "/admin/antiplag/templates",
        data={"csrf": token, "run_id": job_id, "template_name": "x" * 121},
    )
    assert template_error.status_code == 422
    assert f'name="run_id" value="{job_id}"'.encode() in template_error.data
    assert b'value="' + b"x" * 121 + b'"' in template_error.data
    assert b'http-equiv="refresh"' not in template_error.data
    job = execute_next(storage, "run")
    assert job.id == job_id
    assert job.summary == {"checked": 1, "findings": 1, "skipped": 0, "moss_matches": 0, "moss_failed": 0}
    assert b"banned banned" in client.get(response.location).data
    exported = client.get(response.location + "/zip")
    assert exported.status_code == 200
    with ZipFile(io.BytesIO(exported.data)) as archive:
        assert "solutions/alice/task_0_0/first/files/solution.cpp" in archive.namelist()
    monkeypatch.setattr(flask_test_app.course.gitlab_api, "is_course_admin", lambda user_id: False)
    assert client.get(response.location + "/zip").status_code == 403


@pytest.mark.parametrize("endpoint", ["runs", "templates"])
def test_run_form_without_selected_sources_preserves_multiline_arguments(flask_test_app, antiplag_store, endpoint):
    client = flask_test_app.test_client()
    token = sign_in(client)
    antiplag_store.save_source(Source("zip", "ZIP", "zip"))
    args = "words=[\r\n    'banned',\r\n]"

    response = client.post(
        f"/admin/antiplag/{endpoint}",
        data={
            "csrf": token,
            "title": " Banwords ",
            "mode": "single",
            "preset": "banwords",
            "task": "removed-task",
            "args": args,
            "template_name": "Saved banwords",
            "condition": "",
            "left": " True ",
            "latest": "on",
        },
    )

    assert response.status_code == 422
    assert "Выберите хотя бы один источник решений.".encode() in response.data
    assert b"words=[\r\n    &#39;banned&#39;,\r\n]</textarea>" in response.data
    assert b'<option value="removed-task" selected>' in response.data
    assert b'name="template_name" value="Saved banwords"' in response.data
    assert b'name="title" value=" Banwords "' in response.data
    assert b'name="condition" value=""' in response.data
    assert b'id="left" value=" True "' in response.data
    assert b'id="latest" checked' in response.data
    assert not antiplag_store.jobs("run")
    assert not antiplag_store.templates()


@pytest.mark.parametrize(
    "role,live,expected", [(True, True, 200), (True, False, 403), (False, True, 403), (1, True, 403)]
)
def test_course_admin_status_controls_dashboard_and_antiplag(flask_test_app, monkeypatch, role, live, expected):
    with flask_test_app.test_client() as client:
        sign_in(client)
        monkeypatch.setattr(flask_test_app.course.gitlab_api, "is_course_admin", lambda user_id: live)
        with client.session_transaction() as session:
            session["gitlab"] = {**session["gitlab"], "course_admin": role}
        assert (b">Antiplagiarism</a>" in client.get("/").data) == (expected == 200)
        assert client.get("/admin/antiplag").status_code == expected


@pytest.mark.parametrize(
    "masks, expected",
    [(None, ()), ("solution.cpp", ()), (["solution.cpp", 1], ()), (["solution.cpp"], ("solution.cpp",))],
)
def test_antiplag_masks_do_not_change_course_config_validation_or_dump(masks, expected):
    task = ManytaskTaskConfig(task="example", score=10, allow_change=masks)
    assert task.model_dump() == ManytaskTaskConfig(task="example", score=10).model_dump()
    assert task_paths(task.allow_change) == expected


def test_gitlab_token_is_write_only_and_edits_enqueue_followup(flask_test_app, antiplag_store):
    client = flask_test_app.test_client()
    csrf_token = sign_in(client)
    path = "/admin/antiplag/sources/gitlab"
    token = "fixture-secret-token"
    args = {"csrf": csrf_token, "group": "https://gitlab.manytask.org/groups/students", "name": "Source"}
    assert client.post(path, data={**args, "token": token}).status_code == 302
    store = antiplag_store
    first = store.claim()
    assert first and first.kind == "sync"
    source = store.sources()[0]
    assert client.post(path, data={**args, "source_id": source.id, "branch": "submit/*"}).status_code == 302
    assert store.source(source.id).token == token
    assert [job.status for job in store.jobs("sync", target=source.id)] == ["queued", "running"]
    assert token.encode() not in client.get("/admin/antiplag/section/sources").data


def test_shared_templates_are_updated_without_task(flask_test_app, antiplag_store):
    view = flask_test_app.test_client()
    token = sign_in(view)
    storage = antiplag_store
    storage.save_source(Source("zip", "ZIP", "zip"))
    fields = {
        "csrf": token,
        "title": "Run",
        "preset": "regex",
        "mode": "single",
        "args": "pattern='banned'",
        "condition": "value > 0",
        "sources": "zip",
    }
    assert view.post("/admin/antiplag/templates", data={**fields, "template_name": "Before"}).status_code == 302
    (key,) = storage.templates()
    page = view.get(f"/admin/antiplag/section/runs?template={key}")
    assert f'name="template_id" value="{key}"'.encode() in page.data
    rejected = view.post(
        "/admin/antiplag/templates",
        data={**fields, "args": "pattern=[", "template_name": "After", "template_id": key},
    )
    assert rejected.status_code == 422
    assert f'name="template_id" value="{key}"'.encode() in rejected.data
    assert b"pattern=[</textarea>" in rejected.data
    assert b'id="source-zip" checked' in rejected.data
    assert storage.templates()[key]["title"] == "Before"
    assert (
        view.post(
            "/admin/antiplag/templates",
            data={
                **fields,
                "template_name": "After",
                "template_id": key,
            },
        ).status_code
        == 302
    )
    assert len(storage.templates()) == 1
    assert storage.templates()[key]["title"] == "After"


def test_user_functions_filters_and_preset_share_namespace():
    scripts = {
        "function": {"exceeds": "def run(value, limit):\n    return value > limit"},
        "filter": {"submitted": "def run(commit):\n    return successful(commit)"},
        "preset": {
            "custom_regex": """
import re
from dataclasses import dataclass
from functools import wraps

@dataclass
class Counts:
    value: int

def keep_signature(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        return fn(*args, **kwargs)
    return wrapped

@keep_signature
def run(commit, pattern):
    hits = 0
    for text in commit.files.values():
        hits += len(re.findall(pattern, text))
    result = Counts(hits)
    match result:
        case Counts(value=value) if submitted(commit):
            return value
        case _:
            return 0
"""
        },
    }
    row = commit(jobs=(Job(1, "grade", "success"),))
    spec = RunSpec(
        title="Custom",
        preset="custom_regex",
        mode="single",
        sources=["zip"],
        args="pattern='ban'",
        condition="exceeds(value, 1)",
        left="submitted(commit)",
    )
    (result,) = Evaluation(spec, scripts).calculate([row])
    assert result.result == 2 and result.matches


def test_sandbox_reads_snapshot_and_loads_scripts_only_when_used(protocol_worker):
    class Files(Mapping):
        accesses = 0

        def __getitem__(self, path):
            self.accesses += 1
            if path != "solution.cpp":
                raise KeyError(path)
            return "full snapshot"

        def __iter__(self):
            return iter(("solution.cpp",))

        def __len__(self):
            return 1

    files = Files()
    row = replace(commit(), files=files)
    spec = RunSpec(title="Lazy", preset="banwords", mode="single", sources=["zip"], args="words=['banned']")
    scripts = {**SCRIPTS, "filter": {"unused": "import unavailable_fixture_lib\ndef run(commit): return True"}}
    (result,) = calculate(spec, scripts, [row], None)
    assert result.matches and files.accesses == 0

    scripts["preset"] = {"copy": "def run(commit): return commit.files['solution.cpp']"}
    custom = spec.model_copy(update={"preset": "copy", "args": "", "condition": "value == 'full snapshot'"})
    (result,) = calculate(custom, scripts, [row], None)
    assert result.matches and result.result == "full snapshot" and files.accesses == 1


def test_moss_relay_uses_exact_scoped_commits_and_certifies_only_its_results():
    class Transport:
        def compare(self, submissions, options):
            assert submissions == {7: "left", 8: "right"}
            return {(7, 8): MossResult(85, 75, 12, batch="fixture")}

    rows = [
        replace(commit(), participant_id=f"{text}/alice", files={"solution.cpp": text, "hidden.cpp": "private"})
        for text in ("left", "right")
    ]
    spec = RunSpec(title="MOSS", preset="moss", mode="between", task="task_0_0", sources=["zip"])
    relay = MossRelay(Transport(), TaskScope(spec.task, ("solution.cpp",)), FilesRelay(rows), spec)
    reply = relay.compare(
        {
            "members": [[7, 0], [8, 1]],
            "language": "cc",
            "ignore_limit": 10,
            "file_globs": ["*.cpp"],
            "separator": "",
        }
    )
    assert reply["event"] == "moss_results"
    trusted = MossResult(85, 75, 12, batch="fixture")
    packet = {
        "indices": [0, 1],
        "result": {"value": "untrusted"},
        "matches": True,
        "skipped": False,
        "moss_receipt": moss_fingerprint(trusted),
    }
    assert decode_calculation(packet, rows, relay).result == trusted
    with pytest.raises(ValueError, match="вне запуска"):
        relay.members([[7, 0], [8, 2]])
    assert decode_calculation(packet, rows, None).result == {"value": "untrusted"}
    assert decode_calculation({**packet, "moss_receipt": "0" * 64}, rows, relay).result == {"value": "untrusted"}


def test_admin_custom_type_is_frozen_with_the_queued_run(flask_test_app, antiplag_store, monkeypatch, protocol_worker):
    monkeypatch.setattr("manytask.antiplag.worker.protect_memory", lambda job: None)
    monkeypatch.setenv("ANTIPLAG_PRIVATE_TEST", "parent only")
    client = flask_test_app.test_client()
    token = sign_in(client)
    storage = antiplag_store
    type_data = {"csrf": token, "name": "Score", "definition": "value: int\ncomment: str"}
    assert client.post("/admin/antiplag/types", data=type_data).status_code == 302
    page = client.get("/admin/antiplag/section/types")
    assert b"<code>Score</code>" in page.data and b"comment: str" in page.data
    preset = {
        "csrf": token,
        "name": "with_score",
        "title": "Score",
        "code": """
import os

assert "ANTIPLAG_PRIVATE_TEST" not in os.environ

def run(commit):
    print("Ordinary script output")
    return Score(value=3, comment="check")
""",
    }
    assert client.post("/admin/antiplag/scripts/preset", data=preset).status_code == 302
    source = Source("zip", "ZIP", "zip")
    storage.save_source(source, queue_refresh=False)
    folder = storage.source_dir(source)
    folder.mkdir(parents=True)
    with ZipFile(folder / "solutions.zip", "w") as archive:
        write_commit(archive, "fixture", commit())
    run = client.post(
        "/admin/antiplag/runs",
        data={
            "csrf": token,
            "title": "Typed",
            "mode": "single",
            "preset": "with_score",
            "task": "task_0_0",
            "sources": "zip",
            "condition": "value == 3 and result.comment == 'check'",
        },
    )
    assert run.status_code == 302
    type_data["definition"] = "value: int\ncomment: int"
    assert client.post("/admin/antiplag/types", data=type_data).status_code == 302
    job = execute_next(storage, "run")
    assert run.location.endswith(job.id) and job.summary["findings"] == 1
    with ZipFile(storage.root / "runs" / job.id / "result.zip") as archive:
        assert json.loads(archive.read("findings.jsonl"))["value"] == {"value": 3, "comment": "check"}


def test_custom_types_validate_schema_and_resolve_fields_at_runtime(flask_test_app, antiplag_store):
    client = flask_test_app.test_client()
    data = {"name": "Score", "definition": "comment: str"}
    assert client.post("/admin/antiplag/types", data=data).status_code == 403
    token = sign_in(client)
    assert client.post("/admin/antiplag/types", data=data).status_code == 400
    data["csrf"] = token
    client.post("/admin/antiplag/types", data=data)
    invalid = client.post(
        "/admin/antiplag/types", data={**data, "definition": "comment: str\ncomment: int"}, follow_redirects=True
    )
    assert "Поле «comment» указано несколько раз".encode() in invalid.data
    script = {
        "csrf": token,
        "name": "with_comment",
        "title": "Commented",
        "code": "def run(commit):\n    return Score('check').comment == 'check'",
    }
    assert client.post("/admin/antiplag/scripts/filter", data=script).status_code == 302
    edit = client.post("/admin/antiplag/types", data={**data, "definition": "label: str"})
    assert edit.status_code == 302
    assert antiplag_store.script_snapshot()["type"] == {"Score": "label: str"}

    rules = PythonRules({}, types={"Score": "comment: str"})
    pred = rules.predicate("result.comment == 'check'")
    record = rules.namespace["Score"]("check")
    assert pred(result=record)
    assert public_result({"scores": [record]}) == {"scores": [{"comment": "check"}]}
    with pytest.raises(AttributeError, match="comment"):
        pred(result=commit())
    with pytest.raises(ValueError, match="ожидает тип str"):
        rules.namespace["Score"](1)


def test_missing_diff_is_skipped_for_regex():
    row = replace(commit(), added_lines=None)
    spec = RunSpec(title="Regex", preset="regex", mode="single", sources=["zip"], args="pattern='banned'")
    (result,) = Evaluation(spec, SCRIPTS).calculate([row])
    assert result.skipped


def test_partial_stash_combines_with_full_gitlab_but_does_not_hide_conflicting_code():
    row = commit(jobs=(Job(1, "grade", "success"),))
    partial = replace(row, files={}, jobs=None, added_lines=None, metadata={"partial": True, "snapshots": ("s",)})
    (merged,) = unique_commits([partial, row])
    assert merged.files == row.files and merged.jobs == row.jobs and merged.metadata["snapshots"] == ("s",)
    with pytest.raises(ValueError, match="Разное содержимое"):
        unique_commits([replace(partial, files={"solution.cpp": "different"}), row])


def test_pair_mode_selects_unique_between_and_within_pairs():
    rows = [commit("alice", "1"), commit("alice", "2"), commit("bob", "3")]

    def always(**_):
        return True

    args = {"title": "Pair", "preset": "custom_p", "sources": ["zip"]}
    within = RunSpec(**args, mode="within")
    between = RunSpec(**args, mode="between")
    assert list(candidates(rows, within, always, always)) == [(0, 1)]
    assert list(candidates(rows, between, always, always)) == [(0, 2), (1, 2)]


def test_speed_uses_chronological_order_with_directed_filters():
    ts = datetime(2026, 12, 5, tzinfo=timezone.utc)
    old = commit("alice", "1", "x", committed_at=ts)
    new = commit("alice", "2", "x\ny\nz", committed_at=ts + timedelta(minutes=2))
    assert lines_per_minute(new, old).value == 1


def test_moss_sends_one_batch_for_50_and_recovers_partial_failures():
    class Transport:
        def __init__(self):
            self.counts = []

        def compare(self, submissions, options):
            self.counts.append(len(submissions))
            if 0 in submissions and 1 in submissions:
                raise MossBatchRejected("unavailable pair")
            return {(3, 2): MossResult(55, 42, 17)} if {2, 3} <= submissions.keys() else {}

    transport = Transport()
    from itertools import combinations

    inputs = {i: str(i) for i in range(50)}
    pairs = set(combinations(inputs, 2))
    results = MossComparison(transport, MossOptions()).compare(inputs, pairs)
    assert transport.counts[0] == 50 and transport.counts.count(50) == 1
    assert results[(0, 1)].error == "unavailable pair"
    assert results[(2, 3)].left_percent == 42


def test_moss_provider_outage_stops_requests_for_the_rest_of_the_run():
    from itertools import combinations

    calls = []

    class Transport:
        def compare(self, submissions, options):
            calls.append(len(submissions))
            if len(calls) == 1:
                return {(0, 1): MossResult(95, 92, 40)}
            raise MossUnavailable("provider offline")

    inputs = dict.fromkeys(range(51), "synthetic input")
    pairs = set(combinations(inputs, 2))
    results = MossComparison(Transport(), MossOptions()).compare(inputs, pairs)
    assert calls == [25, 50]
    assert results[(0, 1)].left_percent == 95
    assert (0, 2) not in results
    assert results[(0, 50)].error == results[(49, 50)].error == "provider offline"


def test_stanford_batch_limit_retries_accounts_before_splitting(monkeypatch):
    from contextlib import contextmanager
    from unittest.mock import Mock

    from manytask.antiplag.moss import transport

    sizes = []

    @contextmanager
    def connect(*_args, **_kwargs):
        response = b"Error: too many files\n" if len(sizes) < 2 else b"http://moss.stanford.edu/results/7/123456/\n"
        connection = Mock()
        connection.makefile.return_value = io.BytesIO(b"yes\n" + response)
        try:
            yield connection
        finally:
            sizes.append(sum(call.args[0].startswith(b"file ") for call in connection.sendall.call_args_list))

    monkeypatch.setattr(transport.socket, "create_connection", connect)
    monkeypatch.setattr(transport, "report_results", lambda _: ({(0, 1): MossResult(95, 92, 40)}, ""))
    service = MossComparison(transport.StanfordMoss((123, 456)), MossOptions())
    report = service.compare({0: "left", 1: "right", 2: "control"}, {(0, 1), (0, 2), (1, 2)})
    assert sizes == [3, 3, 2, 2, 2]
    assert report[(0, 1)].left_percent == 95


def test_moss_does_not_resubmit_when_an_accepted_report_is_unavailable(monkeypatch):
    from contextlib import contextmanager
    from unittest.mock import Mock

    from manytask.antiplag.moss import transport

    submissions = []

    def send(data):
        if data.startswith(b"moss "):
            submissions.append(int(data.splitlines()[0].split()[1]))
        if data == b"end\n":
            raise OSError("the connection already closed after returning the URL")

    @contextmanager
    def connect(*_args, **_kwargs):
        connection = Mock()
        connection.sendall.side_effect = send
        connection.makefile.return_value = io.BytesIO(b"yes\nhttp://moss.stanford.edu/results/7/123456/\n")
        yield connection

    def fetch(_):
        raise MossUnavailable("report unavailable")

    monkeypatch.setattr(transport.socket, "create_connection", connect)
    monkeypatch.setattr(transport, "report_results", fetch)
    provider = transport.StanfordMoss((123, 456))
    for _ in range(2):
        with pytest.raises(MossUnavailable, match="report unavailable"):
            provider.compare({0: "left", 1: "right"}, MossOptions())
    assert submissions == [123]


def test_moss_allowlist_prevents_transport_from_receiving_other_files():
    class Transport:
        def compare(self, submissions, options):
            assert all("secret" not in text and "allowed" in text for text in submissions.values())
            return {(0, 1): MossResult(70, 64, 15)}

    rows = [replace(commit(name), files={"solution.cpp": "allowed", "test.cpp": "secret"}) for name in ("alice", "bob")]
    spec = RunSpec(title="MOSS", preset="moss", mode="between", sources=["zip"], task="task_0_0")
    with pytest.raises(ValueError, match="allow_change"):
        list(Evaluation(spec, SCRIPTS, Transport()).calculate(rows))
    (row,) = Evaluation(spec, SCRIPTS, Transport(), moss_paths=("solution.cpp",)).calculate(rows)
    assert row.matches


def test_moss_parses_real_style_unclosed_cells():
    parser = ReportParser()
    parser.feed("<table><tr><td><a>submission_5 (12%)</a><td><a>submission_7 (34%)</a><td>19</table>")
    assert parser.matches[(5, 7)] == MossResult(12, 34, 19)


def test_zip_roundtrips_reserved_file_and_missing_jobs(tmp_path):
    path = tmp_path / "commit.zip"
    original = replace(commit(), files={".commit.json": "ordinary source file"})
    with ZipFile(path, "w") as archive:
        write_commit(archive, "fixture", original)
    (row,) = list(ArchiveDelivery(path).commits(TaskScope("task_0_0")))
    assert row.files == original.files and row.repository == original.repository and row.jobs is None


def test_scoped_archive_projection_preserves_complete_copy():
    original = replace(
        commit(),
        files={"string/solution.cpp": "banned", "root.cpp": "new attempt"},
        added_lines=(AddedLine("string/solution.cpp", 1, "banned"), AddedLine("root.cpp", 1, "new attempt")),
    )
    projection = replace(
        original,
        files={"string/solution.cpp": "banned"},
        added_lines=(AddedLine("string/solution.cpp", 1, "banned"),),
        metadata={"scope_projection": True},
    )
    (merged,) = unique_commits([projection, original])
    assert merged.files == original.files
    assert set(merged.added_lines) == set(original.added_lines)
    assert not merged.metadata.get("scope_projection")


def test_result_archive_can_restore_partial_metadata_with_moss_artifacts(tmp_path):
    path = tmp_path / "result.zip"
    original = replace(commit(), metadata={"partial": True, "stash_sha": "original"})
    with ZipFile(path, "w") as archive:
        write_commit(archive, "fixture", original)
        archive.writestr("run.json", "{}")
        archive.writestr("moss-artifacts/batch/submission_0.txt", "payload")
    (imported,) = ArchiveDelivery(path).commits(TaskScope("task_0_0"))
    assert imported.files == original.files and imported.metadata == original.metadata


@pytest.fixture
def moss_report_pages():
    root = "http://moss.stanford.edu/results/7/123456/"
    bitmap = "http://moss.stanford.edu/bitmaps/tm_0_99.gif"
    return root, {
        root: (
            b"<a href='https://example.org'>external</a><script>alert(1)</script>"
            b"<table><tr><td><a href='match0.html'>submission_2 (12%)</a><td>submission_0 (34%)<td>19</table>"
        ),
        root
        + "match0.html": (
            b"<frameset><frame src='match0-top.html'><frame src='match0-0.html'><frame src='match0-1.html'></frameset>"
        ),
        root + "match0-top.html": b"<a href='match0-0.html#hit' target='left'>match</a>",
        root + "match0-0.html": f"<pre id='hit'>left code</pre><img src='{bitmap}'>".encode(),
        root + "match0-1.html": b"<pre>right code</pre>",
        bitmap: b"GIF89afixture",
    }


def test_moss_archive_links_pair_and_exact_payloads(tmp_path, monkeypatch, moss_report_pages):
    from manytask.antiplag.moss import transport

    root, pages = moss_report_pages
    monkeypatch.setattr(transport.StanfordMoss, "send", staticmethod(lambda *args: root.rstrip("/")))
    monkeypatch.setattr(transport, "fetch_resource", lambda url, limit: (pages[url], "utf-8"))
    artifacts = tmp_path / "batches"
    provider = transport.StanfordMoss((123,), artifacts)
    identities = {0: {"sha": "sha-0"}, 2: {"sha": "sha-2"}}
    results = MossComparison(provider, MossOptions(identities=identities)).compare({0: "left", 2: "right"}, {(0, 2)})
    result = results[0, 2]
    assert (result.left_alias, result.right_alias, result.left_percent) == (0, 2, 34)
    output = tmp_path / "output"
    summary = publish_output(output, iter(()), {}, artifacts)
    assert summary["moss_archives"] == 1 and not summary.get("moss_archive_failed")
    batch = f"moss-artifacts/{result.batch}/"
    report = batch + "report/"
    with ZipFile(output / "result.zip") as archive:
        assert archive.read(batch + "submission_0.txt") == b"left"
        assert b'"0": {"sha": "sha-0"}' in archive.read(batch + "options.json")
        index = archive.read(report + "index.html")
        assert b'href="match0.html"' in index and b"example.org" not in index and b"alert(1)" not in index
        frames = archive.read(report + "match0.html")
        assert all(f'src="match0-{part}.html"'.encode() in frames for part in ("top", "0", "1"))
        assert b'href="match0-0.html#hit"' in archive.read(report + "match0-top.html")
        assert b'src="tm_0_99.gif"' in archive.read(report + "match0-0.html")
        assert b"right code" in archive.read(report + "match0-1.html")
        assert archive.read(report + "tm_0_99.gif") == b"GIF89afixture"


@pytest.mark.parametrize(
    "failure, message",
    [("unreachable", "match0-1.html"), ("foreign", "вне каталога"), ("missing", "не содержит ссылку")],
)
def test_moss_unavailable_detail_keeps_scores_and_marks_zip_incomplete(
    tmp_path, monkeypatch, moss_report_pages, failure, message
):
    from manytask.antiplag.moss import transport

    root, pages = moss_report_pages
    calls = []
    if failure == "foreign":
        pages[root] = pages[root].replace(b"'match0.html'", b"'https://example.org/match0.html'")
    if failure == "missing":
        pages[root] = pages[root].replace(b"<a href='match0.html'>", b"").replace(b"(12%)</a>", b"(12%)")

    def send(account_id, *_):
        calls.append(account_id)
        return root

    def fetch(url, _limit):
        if failure == "unreachable" and url.endswith("/match0-1.html"):
            raise MossUnavailable("unavailable")
        return pages[url], "utf-8"

    monkeypatch.setattr(transport.StanfordMoss, "send", staticmethod(send))
    monkeypatch.setattr(transport, "fetch_resource", fetch)
    artifacts = tmp_path / "batches"
    provider = transport.StanfordMoss((123, 456), artifacts)
    result = provider.compare({0: "left", 2: "right"}, MossOptions())[2, 0]
    assert result.left_percent == 12 and calls == [123]
    output = tmp_path / "output"
    assert publish_output(output, iter(()), {}, artifacts)["moss_archive_failed"] == 1
    with ZipFile(output / "result.zip") as archive:
        batch = f"moss-artifacts/{result.batch}/"
        assert batch + "report/index.html" not in archive.namelist()
        assert message in archive.read(batch + "archive-error.txt").decode()


@pytest.mark.parametrize("archive_stats", [{}, {"moss_archives": 1}, {"moss_archive_failed": 1}])
def test_moss_run_shows_instructions_for_its_report_format(flask_test_app, antiplag_store, archive_stats):
    client = flask_test_app.test_client()
    sign_in(client)
    storage = antiplag_store
    run_id = storage.enqueue_run({"spec": {"title": "MOSS", "preset": "moss"}})
    storage.claim()
    storage.finish(run_id, summary={"moss_matches": 1, **archive_stats})
    batch = "a" * 32
    folder = storage.root / "runs" / run_id
    legacy = folder / "moss-artifacts" / batch / "report.html.txt"
    legacy.parent.mkdir(parents=True)
    legacy.write_text("<table></table>")
    (folder / "moss.jsonl").write_text(
        json.dumps(
            {
                "commits": [],
                "value": {"batch": batch, "left_alias": 0, "right_alias": 1},
            }
        )
        + "\n"
    )
    response = client.get(f"/admin/antiplag/runs/{run_id}?view=moss")
    assert response.status_code == 200
    assert (b"report/index.html" in response.data) == bool(archive_stats.get("moss_archives"))
    assert (b"report.html.txt" in response.data) == (not archive_stats)
    saved = client.get(f"/admin/antiplag/runs/{run_id}/moss/{batch}/report.html.txt")
    assert saved.status_code == 200 and saved.mimetype == "text/plain"


def test_full_diff_is_authoritative_when_scope_projection_claims_extra_additions():
    full = replace(commit(), added_lines=())
    projection = replace(
        full, metadata={"scope_projection": True}, added_lines=(AddedLine("solution.cpp", 1, "banned banned"),)
    )
    (merged,) = unique_commits([projection, full])
    assert merged.added_lines == ()


def test_per_source_refresh_intervals_and_manual_mode(tmp_path):
    from datetime import timedelta
    from zoneinfo import ZoneInfo

    storage = Storage(tmp_path)
    for name, period in (("daily", None), ("hourly", 60), ("manual", 0)):
        storage.save_source(Source(name, name, "gitlab", refresh_minutes=period), queue_refresh=False)

    moscow = ZoneInfo("Europe/Moscow")
    before_daily = datetime(2026, 12, 5, 4, 5, tzinfo=moscow)
    first = storage.sync("hourly")
    storage.claim()
    storage.finish(first, summary={"repositories": 1})
    with storage.connect() as db:
        db.execute("UPDATE jobs SET created=? WHERE id=?", (before_daily.isoformat(), first))
    storage.schedule(before_daily + timedelta(minutes=54))
    assert not storage.jobs("sync", target="daily")
    assert len(storage.jobs("sync", target="hourly")) == 1

    storage.schedule(before_daily + timedelta(hours=1))
    storage.schedule(before_daily + timedelta(hours=1, minutes=1))
    assert len(storage.jobs("sync", target="daily")) == 1
    assert len(storage.jobs("sync", target="hourly")) == 2
    assert not storage.jobs("sync", target="manual")
    assert storage.job(storage.sync("manual")).status == "queued"


def test_gitlab_admin_can_change_frequency_without_enqueuing_refresh(flask_test_app, antiplag_store):
    client = flask_test_app.test_client()
    token = sign_in(client)
    storage = antiplag_store
    group = "https://gitlab.manytask.org/students"
    source = Source("live", "Live", "gitlab", group, "fixture-token")
    storage.save_source(source, queue_refresh=False)
    response = client.post(
        "/admin/antiplag/sources/gitlab",
        data={
            "csrf": token,
            "source_id": source.id,
            "name": source.name,
            "group": group,
            "refresh_mode": "interval",
            "refresh_minutes": "75",
        },
        follow_redirects=True,
    )
    assert response.status_code == 200 and b'value="75"' in response.data
    assert storage.source(source.id).refresh_minutes == 75
    assert not storage.jobs("sync", target=source.id)
    client.post(
        "/admin/antiplag/sources/gitlab",
        data={
            "csrf": token,
            "source_id": source.id,
            "name": source.name,
            "group": group,
            "refresh_mode": "manual",
        },
    )
    assert storage.source(source.id).refresh_minutes == 0


def test_all_tasks_keeps_two_zip_views_of_the_same_sha(tmp_path):
    path = tmp_path / "source.zip"
    first = commit(sha="shared")
    second = replace(first, task="geometry", files={"geometry.hpp": "other banned"})
    with ZipFile(path, "w") as archive:
        write_commit(archive, "fixture", first)
        write_commit(archive, "fixture", second)
    views = unique_commits(ArchiveDelivery(path).commits(TaskScope("")))
    assert {view.task for view in views} == {"task_0_0", "geometry"}
    spec = RunSpec(title="Pair", preset="speed", mode="within", sources=["zip"])
    assert not list(candidates(views, spec, lambda **_: True, lambda **_: True))


def test_pairing_keeps_same_login_from_different_gitlab_origins_distinct():
    alice = commit(sha="shared", participant_id="gitlab.one/students/alice")
    other = replace(alice, participant_id="gitlab.two/students/alice")
    rows = unique_commits([alice, other])
    spec = RunSpec(title="Pair", preset="moss", mode="between", sources=["git"])
    assert list(candidates(rows, spec, lambda **_: True, lambda **_: True)) == [(0, 1)]


def test_latest_prefers_descendant_when_git_timestamps_are_equal():
    timestamp = datetime(2026, 12, 5, tzinfo=timezone.utc)
    parent = commit(sha="f", committed_at=timestamp)
    child = commit(sha="a", committed_at=timestamp, parents=("f",))
    rows = unique_commits([parent, child])
    spec = RunSpec(title="Single", preset="banwords", mode="single", sources=["git"], latest=True)
    (chosen,) = candidates(rows, spec, lambda **_: True, lambda **_: True)
    assert rows[chosen[0]].sha == "a"


def test_exact_rename_does_not_inflate_speed_for_zip_snapshots():
    timestamp = datetime(2026, 12, 5, tzinfo=timezone.utc)
    left = commit(sha="a", committed_at=timestamp)
    right = replace(
        left, sha="b", files={"renamed.cpp": left.files["solution.cpp"]}, committed_at=timestamp + timedelta(minutes=1)
    )
    assert lines_per_minute(left, right).added_lines == 0


def test_daily_mode_does_not_repeat_a_refresh_that_already_ran_today(tmp_path):
    from zoneinfo import ZoneInfo

    storage = Storage(tmp_path)
    source = Source("git", "GitLab", "gitlab", refresh_minutes=0)
    storage.save_source(source)
    job = storage.claim()
    storage.finish(job.id, summary={"repositories": 1})
    morning = datetime(2026, 12, 5, 7, tzinfo=ZoneInfo("Europe/Moscow"))
    with storage.connect() as db:
        db.execute("UPDATE jobs SET created=? WHERE id=?", (morning.isoformat(), job.id))
    storage.save_source(replace(source, refresh_minutes=None), queue_refresh=False)
    storage.schedule(morning + timedelta(minutes=1))
    assert len(storage.jobs("sync", target=source.id)) == 1
    storage.schedule(morning + timedelta(days=1))
    assert len(storage.jobs("sync", target=source.id)) == 2


def test_moss_account_tab_requires_admin_and_csrf(flask_test_app, antiplag_store):
    client = flask_test_app.test_client()
    page = "/admin/antiplag/section/moss"
    action = "/admin/antiplag/moss/accounts"
    assert client.get(page).status_code == 403
    assert client.post(action, data={"accounts": "45678901"}).status_code == 403

    key = sign_in(client)
    assert client.post(action, data={"accounts": "45678901"}).status_code == 400
    assert antiplag_store.load_moss_accounts() is None

    response = client.post(
        action, data={"csrf": key, "accounts": "45678901,\n 56789012, 45678901"}, follow_redirects=True
    )
    assert response.status_code == 200 and response.headers["Cache-Control"] == "no-store"
    assert b"45678901" not in response.data and b"56789012" not in response.data
    assert antiplag_store.load_moss_accounts() == (45678901, 56789012)

    response = client.post(action, data={"csrf": key, "accounts": "67890123, invalid"}, follow_redirects=True)
    assert "Укажите положительные числовые ID".encode() in response.data
    assert b"67890123" not in response.data and b"invalid" not in response.data
    assert antiplag_store.load_moss_accounts() == (45678901, 56789012)

    assert client.post(action, data={"csrf": key, "action": "clear"}).status_code == 302
    assert antiplag_store.load_moss_accounts() == ()


def test_moss_worker_prefers_saved_accounts_and_honors_no_moss(tmp_path, monkeypatch, protocol_worker):
    from manytask.antiplag import worker

    store = Storage(tmp_path)
    source = Source("zip", "ZIP", "zip")
    store.save_source(source)
    folder = store.source_dir(source)
    folder.mkdir(parents=True)
    with ZipFile(folder / "solutions.zip", "w") as archive:
        write_commit(archive, "fixture", commit("alice"))
        write_commit(archive, "fixture", commit("bob"))
    execute_next(store, "sync")
    spec = RunSpec(
        title="MOSS", preset="moss", mode="between", task="task_0_0", sources=[source.id], condition="value > 0"
    )
    payload = {"spec": spec.model_dump(), "paths": ["solution.cpp"], "scripts": SCRIPTS}
    seen = []

    class MockTransport:
        def __init__(self, account_ids, artifacts):
            seen.append(account_ids)

        def compare(self, submissions, options):
            assert submissions and all("banned banned" in text for text in submissions.values())
            return {(0, 1): MossResult(70, 65, 20)}

    monkeypatch.setattr(worker, "StanfordMoss", MockTransport)
    monkeypatch.setenv("ANTIPLAG_MOSS_ACCOUNTS", "42424242")

    first_id = store.enqueue_run(payload)
    assert worker.process(store, store.job(first_id))["findings"] == 1
    assert seen == [(42424242,)]
    accounts = (45678901, 56789012)
    Storage(tmp_path).save_moss_accounts(accounts)
    configured = store.enqueue_run(payload)
    assert worker.process(store, store.job(configured))["findings"] == 1
    offset = int(configured, 16) % len(accounts)
    assert seen[-1] == accounts[offset:] + accounts[:offset]
    with ZipFile(store.root / "runs" / configured / "result.zip") as archive:
        assert all(str(account).encode() not in archive.read("run.json") for account in accounts)
    with pytest.raises(ValueError, match="MOSS требует настроенного аккаунта"):
        worker.process(store, store.job(store.enqueue_run(payload)), moss_enabled=False)
    store.save_moss_accounts(())
    with pytest.raises(ValueError, match="MOSS требует настроенного аккаунта"):
        worker.process(store, store.job(store.enqueue_run(payload)))
    assert len(seen) == 2


def test_moss_rotates_first_account_and_retries_with_the_next(monkeypatch):
    from manytask.antiplag.moss import transport

    seen = []

    def send(account_id, submissions, options):
        seen.append(account_id)
        if len(seen) == 1:
            raise OSError("fixture: first account unavailable")
        return "http://moss.stanford.edu/results/7/123456/"

    monkeypatch.setattr(transport.StanfordMoss, "send", staticmethod(send))
    monkeypatch.setattr(transport, "report_results", lambda url: ({}, "<table></table>"))
    provider = transport.StanfordMoss((100, 200, 300))
    for _ in range(4):
        provider.compare({0: "left", 1: "right"}, MossOptions())
    assert seen == [100, 200, 200, 300, 100]
