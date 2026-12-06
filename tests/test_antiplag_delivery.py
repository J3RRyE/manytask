"""Регрессии Git-истории и фактического формата Stash."""

import hashlib
import json
import subprocess
from dataclasses import replace
from ftplib import error_perm
from pathlib import Path
from zipfile import ZipFile

import pytest

from manytask.antiplag.delivery import gitlab
from manytask.antiplag.comparison import candidates, unique_commits
from manytask.antiplag.delivery.base import Source, TaskScope
from manytask.antiplag.delivery.ftp import FtpReader
from manytask.antiplag.delivery.git_repository import GitRepository
from manytask.antiplag.delivery.gitlab import GitLabDelivery, Project
from manytask.antiplag.delivery.stash_bundle import import_bundle, stash_commits
from manytask.antiplag.run_spec import RunSpec
from manytask.antiplag.storage import Storage
from manytask.antiplag.worker import commits_for


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], stderr=subprocess.PIPE).decode().strip()


@pytest.fixture
def local_git(tmp_path):
    root = tmp_path / "work"
    root.mkdir()
    git(root, "init", "-b", "main")
    git(root, "config", "user.email", "fixture@example.test")
    git(root, "config", "user.name", "Fixture")
    (root / "README.md").write_text("template\n")
    git(root, "add", ".")
    git(root, "commit", "-m", "root")
    return root


def add_solution(repo):
    git(repo, "switch", "-c", "submit/task")
    (repo / "solution.cpp").write_text("banword\nfirst line\nsecond line\nthird line\nfourth line\n")
    git(repo, "add", "solution.cpp")
    git(repo, "commit", "-m", "solution")
    return git(repo, "rev-parse", "HEAD")


def mirror(local_git, tmp_path):
    repo = GitRepository(tmp_path / "mirror.git")
    heads = repo.refresh(str(local_git), "")
    return repo, heads


def test_task_root_commit_remains_after_merge(local_git, tmp_path):
    head = add_solution(local_git)
    git(local_git, "switch", "main")
    git(local_git, "merge", "--no-ff", "-m", "merge", "submit/task")
    repo, heads = mirror(local_git, tmp_path)
    scope = TaskScope("task")
    selections = list(
        repo.selections(
            scope,
            branch_pattern="",
            tips={key: [sha] for key, sha in heads.items()},
            default_tip=heads["main"],
        )
    )
    assert [row.sha for row in selections] == [head]
    row = repo.commit(selections[0], scope, Project(1, "students/alice", "main"), "https://gitlab.example", None)
    assert row is not None and row.added_lines[0].text == "banword"


def test_rename_does_not_count_existing_lines(local_git, tmp_path):
    first = add_solution(local_git)
    git(local_git, "mv", "solution.cpp", "answer.cpp")
    git(local_git, "commit", "-m", "rename")
    renamed = git(local_git, "rev-parse", "HEAD")
    (local_git / "answer.cpp").write_text((local_git / "answer.cpp").read_text() + "new\n")
    git(local_git, "commit", "-am", "one line")
    final = git(local_git, "rev-parse", "HEAD")
    repo, _ = mirror(local_git, tmp_path)
    assert repo.diff(first, renamed, tuple(repo.changes(first, renamed))) == ()
    lines = repo.diff(renamed, final, tuple(repo.changes(renamed, final)))
    assert [(line.path, line.text) for line in lines] == [("answer.cpp", "new")]


def test_retention_pins_sha_independent_of_branch_path(local_git, tmp_path):
    git(local_git, "branch", "prefix")
    repo, first = mirror(local_git, tmp_path)
    git(local_git, "branch", "-D", "prefix")
    git(local_git, "branch", "prefix/nested")
    next_heads = repo.refresh(str(local_git), "")
    assert first["prefix"] == next_heads["prefix/nested"]
    git(local_git, "branch", "-D", "prefix/nested")
    repo.refresh(str(local_git), "")
    assert repo.text("rev-parse", "refs/antiplag/retained/" + first["prefix"]).strip() == first["prefix"]


@pytest.mark.parametrize("version,partial", [(1, False), (2, False), (2, True)])
def test_stash_bundle_recovers_sha_and_task_scope(local_git, tmp_path, version, partial):
    on_disk = add_solution(local_git)
    original = "b" * 40 if partial else on_disk
    path = tmp_path / "repository.bundle"
    git(local_git, "bundle", "create", str(path), "--all")
    meta = {
        "format_version": version,
        "object_format": "sha1",
        "project_path": "group/students/alice",
        "bundle_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "head_ref": "refs/heads/main",
        "archived_ref": "refs/heads/submit/task",
        "history_rewritten_for_size_filter": partial,
    }
    source = tmp_path / "stash.zip"
    with ZipFile(source, "w") as archive:
        archive.write(path, "repository.bundle")
        archive.writestr("metadata.json", json.dumps(meta))
        if version == 2:
            archive.writestr("commit-map.txt", f"old new\n{original} {on_disk}\n")
    extracted = tmp_path / "extracted"
    extracted.mkdir()
    data = import_bundle(source, extracted, "alice")
    (row,) = stash_commits(extracted / "repo.git", {**data, "id": "test"}, TaskScope("task"), "")
    assert row.sha == original
    assert row.files["solution.cpp"].startswith("banword")
    assert row.jobs is None
    assert (row.added_lines is None) == partial


def test_independent_task_history_has_no_baseline(local_git, tmp_path):
    git(local_git, "switch", "--orphan", "submit/task")
    (local_git / "solution.cpp").write_text("solution\n")
    git(local_git, "add", "solution.cpp")
    git(local_git, "commit", "-m", "independent")
    repo, heads = mirror(local_git, tmp_path)
    assert repo.baseline(heads["submit/task"], heads["main"]) is None
    tip = heads["submit/task"]
    for default in (heads["main"], tip):
        (selection,) = repo.selections(
            TaskScope("task"), branch_pattern="submit/task", tips={"submit/task": [tip]}, default_tip=default
        )
        assert selection.sha == tip


def test_excludes_template_history_after_first_fast_forward(local_git, tmp_path):
    task = local_git / "task"
    task.mkdir()
    (task / "solution.cpp").write_text("teacher template\n")
    git(local_git, "add", ".")
    git(local_git, "commit", "-m", "course release")
    template = git(local_git, "rev-parse", "HEAD")
    student = add_solution(local_git)
    git(local_git, "switch", "main")
    git(local_git, "merge", "--ff-only", "submit/task")
    repo, heads = mirror(local_git, tmp_path)
    (selection,) = repo.selections(
        TaskScope("task"),
        branch_pattern="",
        tips={name: [sha] for name, sha in heads.items()},
        default_tip=heads["main"],
        template_revision=template,
    )
    assert selection.sha == student
    original = "a" * 40
    (archived,) = stash_commits(
        repo.path,
        {
            "project": "group/alice",
            "heads": heads,
            "default": heads["main"],
            "originals": {template: original},
            "partial": True,
            "captured_at": "",
            "id": "test",
        },
        TaskScope("task"),
        "",
        template_revision=original,
    )
    assert archived.sha == student


def test_unshared_first_student_commit_is_kept_on_main(local_git, tmp_path):
    task = local_git / "task"
    task.mkdir()
    (task / "solution.cpp").write_text("first student solution\n")
    git(local_git, "add", ".")
    git(local_git, "commit", "--amend", "--no-edit")
    add_solution(local_git)
    repo, heads = mirror(local_git, tmp_path)
    (selection,) = repo.selections(
        TaskScope("task"),
        branch_pattern="main",
        tips={name: [sha] for name, sha in heads.items()},
        default_tip=heads["main"],
    )
    assert selection.sha == heads["main"]


def test_shared_root_does_not_widen_unknown_fast_forward_scope(local_git, tmp_path):
    shared = git(local_git, "rev-parse", "HEAD")
    (local_git / "environment.txt").write_text("teacher setup\n")
    git(local_git, "add", ".")
    git(local_git, "commit", "-m", "course setup")
    git(local_git, "switch", "-c", "submit/task")
    task = local_git / "task"
    task.mkdir()
    (task / "solution.cpp").write_text("student work\n")
    git(local_git, "add", ".")
    git(local_git, "commit", "-m", "student solution")
    student = git(local_git, "rev-parse", "HEAD")
    git(local_git, "switch", "main")
    git(local_git, "merge", "--ff-only", "submit/task")
    repo, heads = mirror(local_git, tmp_path)
    (selection,) = repo.selections(
        TaskScope("task"),
        branch_pattern="",
        tips={name: [sha] for name, sha in heads.items()},
        default_tip=heads["main"],
        shared_root=shared,
    )
    assert selection.sha == student


def test_group_template_roots_and_all_tasks_stay_separate(local_git, tmp_path, monkeypatch):
    task = local_git / "task"
    task.mkdir()
    (task / "solution.cpp").write_text("template\n")
    idle = local_git / "idle"
    idle.mkdir()
    (idle / "solution.cpp").write_text("unused template\n")
    git(local_git, "add", ".")
    git(local_git, "commit", "--amend", "--no-edit")
    git(local_git, "branch", "submit/idle")
    first = add_solution(local_git)
    git(local_git, "switch", "main")
    git(local_git, "switch", "-c", "submit/graph")
    (local_git / "graph.cpp").write_text("student graph\n")
    git(local_git, "add", "graph.cpp")
    git(local_git, "commit", "-m", "graph")
    second = git(local_git, "rev-parse", "HEAD")

    storage = Storage(tmp_path / "store")
    source = Source("git", "Git", "gitlab", "https://gitlab.example/group")
    hosts = frozenset({"gitlab.example"})
    adapter = GitLabDelivery(storage.source_dir(source), source, hosts)
    original = GitRepository.refresh
    monkeypatch.setattr(GitRepository, "refresh", lambda self, remote, token: original(self, str(local_git), ""))
    monkeypatch.setattr(
        adapter, "_projects", lambda *args: iter([Project(0, "group/alice", "main"), Project(0, "group/bob", "main")])
    )
    assert adapter.sync() == 2
    rows = unique_commits(commits_for(storage, [source], TaskScope(""), hosts, task_names=("task", "graph", "idle")))
    assert {(row.task, row.sha) for row in rows} == {("task", first), ("graph", second)}
    assert len(rows) == 4
    spec = RunSpec(title="All tasks", preset="speed", sources=[source.id], mode="within")
    assert list(candidates(rows, spec, lambda **_: True, lambda **_: True)) == []


def test_ftp_nlst_accepts_empty_nested_folders_and_absolute_listings():
    class Reader:
        def cwd(self, path):
            self.path = path

        def nlst(self):
            if self.path == "/root/empty":
                raise error_perm("550 No files found")
            if self.path == "/root":
                return ["/root/empty", "alice"]
            return ["archive.zip", ".", ".."]

    reader = FtpReader(Source("id", "Stash", "ftp", "ftp://ftp/root"), frozenset({"ftp"}))
    assert list(reader.files(Reader(), "/root")) == ["/root/alice/archive.zip"]


def test_failed_gitlab_sync_keeps_published_generation(tmp_path, monkeypatch):
    source = Source("id", "Source", "gitlab", "https://gitlab.example/group")
    adapter = GitLabDelivery(tmp_path, source, frozenset({"gitlab.example"}))
    adapter.root.mkdir(exist_ok=True)
    old = {"project": {"path": "group/first"}, "jobs": "old.jobs.json", "tips": {"main": ["old"]}}
    gitlab.write_json(adapter.index, [old])
    (adapter.root / "old.jobs.json").write_text("{}")
    monkeypatch.setattr(
        adapter,
        "_projects",
        lambda client: iter(
            [
                Project(1, "group/first", "main"),
                Project(2, "group/second", "main"),
            ]
        ),
    )

    def fail_second(project, client, previous, generation):
        if project.id == 2:
            raise ValueError("unavailable")
        (adapter.root / "new.jobs.json").write_text("{}")
        return {"project": {"path": project.path}, "jobs": "new.jobs.json"}

    monkeypatch.setattr(adapter, "_refresh_project", fail_second)
    with pytest.raises(ValueError, match="unavailable"):
        adapter.sync()
    assert adapter.snapshot() == [old]
    assert (adapter.root / "old.jobs.json").exists()
    assert not (adapter.root / "new.jobs.json").exists()


def test_root_moss_globs_require_task_context():
    scope = TaskScope("string", ("string.hpp", "src/*"))
    assert not scope.includes("src/other-task.cpp")
    assert scope.includes("src/string.cpp", task_branch=True)
    assert scope.includes("string/src/string.cpp")


def test_ftp_recovers_completed_receipt_after_remote_archive_disappears(tmp_path, monkeypatch):
    from contextlib import contextmanager

    from manytask.antiplag.delivery.ftp import FtpDelivery

    source = Source("id", "Stash", "ftp", "ftp://ftp/root")
    adapter = FtpDelivery(tmp_path, source, frozenset({"ftp"}))
    destination = tmp_path / "snapshot"
    destination.mkdir()
    data = {"remote": "/root/alice/original.zip", "project": "group/alice", "id": "snapshot"}
    (destination / "receipt.json").write_text(json.dumps(data))

    @contextmanager
    def offline():
        raise ValueError("FTP offline")
        yield

    monkeypatch.setattr(adapter.reader, "connect", offline)
    with pytest.raises(ValueError, match="FTP offline"):
        adapter.sync()
    assert adapter.snapshot() == {data["remote"]: data}


def test_gitlab_observation_survives_failed_jobs_import_and_later_force_push(local_git, tmp_path, monkeypatch):
    known = add_solution(local_git)
    project = Project(1, "group/alice", "main")
    adapter = GitLabDelivery(
        tmp_path / "data", Source("git", "Git", "gitlab", "https://gitlab.example/group"), frozenset({"gitlab.example"})
    )
    original = GitRepository.refresh
    monkeypatch.setattr(GitRepository, "refresh", lambda self, remote, token: original(self, str(local_git), ""))
    monkeypatch.setattr(adapter, "_projects", lambda client: iter([project]))
    broken = False

    def jobs(_client, _project):
        if broken:
            raise ValueError("CI offline")
        return {}

    monkeypatch.setattr(gitlab.GitLabReader, "jobs", jobs)
    assert adapter.sync() == 1
    (local_git / "solution.cpp").write_text("revision before failure\n")
    git(local_git, "commit", "-am", "second")
    observed = git(local_git, "rev-parse", "HEAD")
    broken = True
    with pytest.raises(ValueError, match="CI offline"):
        adapter.sync()
    assert adapter.snapshot()[0]["tips"]["submit/task"] == [known]
    git(local_git, "reset", "--hard", known)
    (local_git / "solution.cpp").write_text("revision after rewrite\n")
    git(local_git, "commit", "-am", "third")
    rewritten = git(local_git, "rev-parse", "HEAD")
    broken = False
    assert adapter.sync() == 1
    assert set(adapter.snapshot()[0]["tips"]["submit/task"]) == {known, observed, rewritten}


def test_fast_forward_preserves_known_branch_base_but_excludes_unknown_template(local_git, tmp_path):
    base = git(local_git, "rev-parse", "HEAD")
    head = add_solution(local_git)
    git(local_git, "switch", "main")
    git(local_git, "merge", "--ff-only", "submit/task")
    repo, _ = mirror(local_git, tmp_path)
    assert repo.task_revisions(head, head, (base,), TaskScope("task")) == [head]
    assert repo.task_revisions(head, head, (), TaskScope("task")) == []


def test_rename_to_another_task_does_not_report_new_lines(local_git, tmp_path):
    folder = local_git / "task"
    folder.mkdir()
    content = "original\n" * 20
    (folder / "solution.cpp").write_text(content)
    git(local_git, "add", ".")
    git(local_git, "commit", "-m", "original file")
    git(local_git, "switch", "-c", "submit/task")
    (local_git / "other").mkdir()
    git(local_git, "mv", "task/solution.cpp", "other/solution.cpp")
    (local_git / "other/solution.cpp").write_text(content + "banned\n")
    git(local_git, "commit", "-am", "transfer")
    repo, heads = mirror(local_git, tmp_path)
    scope = TaskScope("task", other_tasks=("other",))
    (selection,) = repo.selections(
        scope, branch_pattern="submit/task", tips={"submit/task": [heads["submit/task"]]}, default_tip=heads["main"]
    )
    result = repo.commit(selection, scope, Project(1, "group/alice", "main"), "https://gitlab.example", None)
    assert result is not None
    assert result.added_lines == () and "other/solution.cpp" not in result.files
