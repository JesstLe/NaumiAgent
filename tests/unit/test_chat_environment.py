"""Real workspace environment collection for the Workbench chat inspector."""

from __future__ import annotations

import asyncio
import subprocess
import threading
import time
from pathlib import Path

import pytest

import naumi_agent.api.chat_environment as chat_environment
from naumi_agent.api.chat_environment import ChatEnvironmentCollector
from naumi_agent.api.chat_runs import ChatRunStore
from naumi_agent.background.models import BackgroundStatus, BackgroundTask
from naumi_agent.background.store import BackgroundTaskStore


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )


@pytest.mark.asyncio
async def test_collects_real_git_process_and_source_state(tmp_path: Path) -> None:
    repo = tmp_path / "workspace"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    source = repo / "src" / "app.py"
    source.parent.mkdir()
    source.write_text("print('one')\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")
    source.write_text("print('one')\nprint('two')\n", encoding="utf-8")
    (repo / "notes.md").write_text("new\n", encoding="utf-8")

    background = BackgroundTaskStore(tmp_path / "background")
    background.save(
        BackgroundTask(
            id="bg_0001",
            command="python -m http.server 8765 --api-key super-secret",
            cwd=str(repo),
            status=BackgroundStatus.RUNNING,
            output_path=str(tmp_path / "background" / "server.log"),
            pid=4321,
            started_at="2026-07-12T10:00:00+00:00",
        )
    )
    background.save(
        BackgroundTask(
            id="bg_0002",
            command="sleep 30",
            cwd=str(tmp_path / "outside"),
            status=BackgroundStatus.RUNNING,
            output_path=str(tmp_path / "background" / "outside.log"),
            pid=4322,
        )
    )

    runs = ChatRunStore(tmp_path / "runs.db")
    run = await runs.start_run(session_id="sess_1", user_message_id="msg_1")
    await runs.append_artifact(
        run.id,
        kind="source",
        title="app.py",
        summary={"path": str(source)},
        status="ready",
        artifact_id="source-1",
    )
    await runs.append_artifact(
        run.id,
        kind="source",
        title="outside.txt",
        summary={"path": str(tmp_path / "outside.txt")},
        status="ready",
        artifact_id="source-2",
    )

    snapshot = await ChatEnvironmentCollector(
        workspace_root=repo,
        background_store=background,
        chat_run_store=runs,
    ).collect(session_id="sess_1")

    assert snapshot.workspace_root == str(repo.resolve())
    assert snapshot.git.branch == "main"
    assert snapshot.git.changed_files == 2
    assert snapshot.git.additions == 1
    assert snapshot.git.deletions == 0
    assert snapshot.git.dirty is True
    assert [process.id for process in snapshot.processes] == ["bg_0001"]
    assert snapshot.processes[0].command == "python -m http.server 8765 --api-key <redacted>"
    assert [source.path for source in snapshot.sources] == ["src/app.py"]


@pytest.mark.asyncio
async def test_non_git_workspace_returns_explicit_empty_git_state(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    snapshot = await ChatEnvironmentCollector(
        workspace_root=workspace,
        background_store=BackgroundTaskStore(tmp_path / "background"),
        chat_run_store=ChatRunStore(tmp_path / "runs.db"),
    ).collect(session_id="sess_1")

    assert snapshot.git.available is False
    assert snapshot.git.changed_files == 0
    assert snapshot.processes == []
    assert snapshot.sources == []


@pytest.mark.asyncio
async def test_collect_diff_returns_staged_and_unstaged_files(tmp_path: Path) -> None:
    repo = tmp_path / "workspace"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    source = repo / "src" / "app.py"
    source.parent.mkdir()
    source.write_text("print('one')\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")

    source.write_text("print('one')\nprint('two')\n", encoding="utf-8")
    (repo / "notes.md").write_text("new\n", encoding="utf-8")
    staged = repo / "staged.txt"
    staged.write_text("staged\n", encoding="utf-8")
    _git(repo, "add", "staged.txt")

    diff = await ChatEnvironmentCollector(
        workspace_root=repo,
        background_store=BackgroundTaskStore(tmp_path / "background"),
        chat_run_store=ChatRunStore(tmp_path / "runs.db"),
    ).collect_diff()

    assert diff.available is True
    assert diff.branch == "main"
    assert any(
        f.path == "src/app.py" and f.stage == "unstaged" for f in diff.files
    )
    assert any(
        f.path == "notes.md" and f.stage == "untracked" for f in diff.files
    )
    assert any(
        f.path == "staged.txt" and f.stage == "staged" for f in diff.files
    )


@pytest.mark.asyncio
async def test_collect_diff_handles_renames_unicode_and_nested_untracked_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "workspace"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    original = repo / "old name.txt"
    original.write_text("one\ntwo\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")

    renamed = repo / "新 name.txt"
    _git(repo, "mv", original.name, renamed.name)
    renamed.write_text("one\ntwo\nthree\n", encoding="utf-8")
    nested = repo / "notes" / "新 file.md"
    nested.parent.mkdir()
    nested.write_text("alpha\nbeta\n", encoding="utf-8")

    collector = ChatEnvironmentCollector(
        workspace_root=repo,
        background_store=BackgroundTaskStore(tmp_path / "background"),
        chat_run_store=ChatRunStore(tmp_path / "runs.db"),
    )
    git_calls: list[tuple[str, ...]] = []
    original_git = collector._git

    async def recording_git(*args: str) -> str:
        git_calls.append(args)
        return await original_git(*args)

    monkeypatch.setattr(collector, "_git", recording_git)
    diff = await collector.collect_diff()

    renamed_entries = [item for item in diff.files if item.path == renamed.name]
    assert {item.stage for item in renamed_entries} == {"staged", "unstaged"}
    unstaged = next(item for item in renamed_entries if item.stage == "unstaged")
    assert (unstaged.additions, unstaged.deletions) == (1, 0)
    untracked = next(item for item in diff.files if item.path == "notes/新 file.md")
    assert untracked.stage == "untracked"
    assert (untracked.additions, untracked.deletions) == (2, 0)
    assert untracked.patch == "+alpha\n+beta\n\n"
    assert sum("--numstat" in call for call in git_calls) == 2


@pytest.mark.asyncio
async def test_collect_diff_bounds_large_tracked_patch_with_explicit_notice(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "workspace"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    source = repo / "large.txt"
    source.write_text("", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")
    source.write_text("line\n" * 180_000, encoding="utf-8")

    diff = await ChatEnvironmentCollector(
        workspace_root=repo,
        background_store=BackgroundTaskStore(tmp_path / "background"),
        chat_run_store=ChatRunStore(tmp_path / "runs.db"),
    ).collect_diff()

    changed = next(item for item in diff.files if item.path == "large.txt")
    assert changed.patch_truncated is True
    assert "512 KiB" in changed.patch_notice
    assert len(changed.patch.encode("utf-8")) <= chat_environment._GIT_PATCH_MAX_BYTES
    assert changed.patch.startswith("diff --git")


@pytest.mark.asyncio
async def test_collect_diff_bounds_total_patch_payload(tmp_path: Path) -> None:
    repo = tmp_path / "workspace"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    tracked = repo / "tracked.txt"
    tracked.write_text("tracked\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")
    for index in range(9):
        (repo / f"large-{index}.txt").write_text("x" * 1_200_000, encoding="utf-8")

    diff = await ChatEnvironmentCollector(
        workspace_root=repo,
        background_store=BackgroundTaskStore(tmp_path / "background"),
        chat_run_store=ChatRunStore(tmp_path / "runs.db"),
    ).collect_diff()

    total_bytes = sum(len(item.patch.encode("utf-8")) for item in diff.files)
    omitted = [item for item in diff.files if not item.patch and item.patch_truncated]
    assert total_bytes <= chat_environment._GIT_PATCH_TOTAL_BYTES
    assert omitted
    assert "4 MiB" in omitted[0].patch_notice
    assert omitted[0].additions == 1


@pytest.mark.asyncio
async def test_untracked_large_text_counts_lines_past_utf8_prefix(tmp_path: Path) -> None:
    text = "测" * 400_000 + "\r\nsecond\nlast"
    (tmp_path / "notes.txt").write_bytes(text.encode())
    collector = ChatEnvironmentCollector(
        workspace_root=tmp_path,
        background_store=BackgroundTaskStore(tmp_path / "background"),
        chat_run_store=ChatRunStore(tmp_path / "runs.db"),
    )
    item = await collector._collect_file_diff("notes.txt", "A", "untracked", untracked=True)
    assert item.patch_truncated and "512 KiB" in item.patch_notice
    assert item.additions == 3 and item.deletions == 0
    assert item.patch == "+" + "测" * ((chat_environment._GIT_PATCH_MAX_BYTES - 1) // 3)


@pytest.mark.parametrize("content", [b"first\n\0second", b"x" * 600_000 + b"\0"])
def test_untracked_binary_does_not_leak_a_text_prefix(tmp_path: Path, content: bytes) -> None:
    target = tmp_path / "binary.dat"
    target.write_bytes(content)
    assert chat_environment._read_untracked_patch_and_stats(target) == ("", 0, 0, False)


@pytest.mark.asyncio
async def test_untracked_patch_read_does_not_block_event_loop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = threading.Event()
    release = threading.Event()
    worker_threads: list[int] = []

    def slow_read(target: Path) -> tuple[str, int, int, bool]:
        worker_threads.append(threading.get_ident())
        started.set()
        release.wait(timeout=2)
        return "+ready\n\n", 1, 0, False

    monkeypatch.setattr(chat_environment, "_read_untracked_patch_and_stats", slow_read)
    collector = ChatEnvironmentCollector(
        workspace_root=tmp_path,
        background_store=BackgroundTaskStore(tmp_path / "background"),
        chat_run_store=ChatRunStore(tmp_path / "runs.db"),
    )
    task = asyncio.create_task(collector._untracked_patch_and_stats("notes.txt"))
    deadline = time.monotonic() + 2
    while not started.is_set() and time.monotonic() < deadline:
        await asyncio.sleep(0.001)
    assert started.is_set()

    event_loop_progressed = False

    async def tick() -> None:
        nonlocal event_loop_progressed
        await asyncio.sleep(0)
        event_loop_progressed = True

    await tick()
    release.set()
    assert await task == ("+ready\n\n", 1, 0, False)
    assert event_loop_progressed is True
    assert len(worker_threads) == 1
    assert worker_threads[0] != threading.get_ident()
