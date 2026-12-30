"""API 路由单元测试."""

import asyncio
import json
import threading
import time
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException, UploadFile
from fastapi.testclient import TestClient

import naumi_agent.api.routes.messages as message_routes
from naumi_agent import __version__
from naumi_agent.api.chat_runs import ChatRunStore
from naumi_agent.api.permission_broker import PermissionApprovalBroker
from naumi_agent.api.routes.commands import CommandRequest, run_command
from naumi_agent.api.routes.messages import (
    _chat_run_to_response,
    _stream_response,
    add_chat_source,
    cancel_chat_run,
    delete_session,
    get_chat_environment,
    get_git_diff,
    list_chat_runs,
    list_messages,
    send_message,
    upload_chat_source,
)
from naumi_agent.api.routes.ws import _run_streaming_to_websocket
from naumi_agent.api.schemas import HealthResponse, MessageCreate, SessionCreate
from naumi_agent.config.settings import AppConfig, MemoryConfig
from naumi_agent.harness.coordinator import ReconciliationCoordinatorOutcome
from naumi_agent.orchestrator.engine import AgentEngine
from naumi_agent.runs.models import CompletionReceipt
from naumi_agent.runs.store import ChatRunRecord, ChatRunStepRecord
from naumi_agent.runtime.ports.events import EventSink, RuntimeEvent, RuntimeEventType


def _api_runtime_event(
    event_type: RuntimeEventType,
    data: dict,
    *,
    run_id: str = "run-fake",
    sequence: int = 1,
) -> RuntimeEvent:
    return RuntimeEvent(
        id=f"event-{event_type.value}-{sequence}",
        type=event_type,
        data=data,
        timestamp="2026-07-15T08:00:00+08:00",
        session_id="sess_1",
        run_id=run_id,
        turn=1,
        sequence=sequence,
    )


class TestSchemas:
    def test_session_create(self) -> None:
        s = SessionCreate(title="test")
        assert s.title == "test"

    def test_session_create_defaults(self) -> None:
        s = SessionCreate()
        assert s.title is None

    def test_health_response(self) -> None:
        h = HealthResponse(
            status="healthy",
            version=__version__,
            uptime_seconds=0.0,
            active_sessions=0,
            retention_worker={
                "configured_enabled": False,
                "owner_id": "worker-test",
                "state": "stopped",
                "lease_held": False,
                "pass_count": 0,
                "completed_session_count": 0,
                "retry_scheduled_count": 0,
                "failure_count": 0,
                "consecutive_empty_passes": 0,
                "next_delay_seconds": 300,
                "last_pass_status": "",
                "last_error_code": "",
                "started_at": "",
                "last_pass_at": "",
            },
        )
        assert h.status == "healthy"


class TestHealthEndpoint:
    def test_health_check(self) -> None:
        from naumi_agent.api.app import create_app

        app = create_app()
        with TestClient(app) as client:
            resp = client.get("/api/v1/health")
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "healthy"
        assert data["version"] == __version__
        assert data["retention_worker"]["configured_enabled"] is False
        assert data["retention_worker"]["state"] == "stopped"

    def test_api_lifespan_starts_long_running_services_after_recovery(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import naumi_agent.api.app as api_app

        engine = SimpleNamespace(
            start_long_running_services=AsyncMock(return_value=()),
            set_permission_confirmer=lambda _callback: None,
            chat_run_store=SimpleNamespace(),
            session_retention_worker_status=lambda: {
                "configured_enabled": True,
                "owner_id": "worker-api",
                "state": "waiting",
                "lease_held": True,
                "pass_count": 1,
                "completed_session_count": 0,
                "retry_scheduled_count": 0,
                "failure_count": 0,
                "consecutive_empty_passes": 0,
                "next_delay_seconds": 300,
                "last_pass_status": "completed",
                "last_error_code": "",
                "started_at": "2026-07-18T00:00:00+00:00",
                "last_pass_at": "2026-07-18T00:00:00+00:00",
            },
            shutdown=AsyncMock(),
        )
        monkeypatch.setattr(api_app, "create_agent_engine", lambda _config: engine)
        monkeypatch.setattr(
            api_app.AppConfig,
            "from_yaml",
            lambda _path: SimpleNamespace(api=SimpleNamespace()),
        )

        with TestClient(api_app.create_app()) as client:
            response = client.get("/api/v1/health")

        assert response.status_code == 200
        assert response.json()["retention_worker"]["state"] == "waiting"
        engine.start_long_running_services.assert_awaited_once_with()
        engine.shutdown.assert_awaited_once_with()

    def test_api_lifespan_closes_engine_when_startup_recovery_fails(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import naumi_agent.api.app as api_app

        engine = SimpleNamespace(
            start_long_running_services=AsyncMock(
                side_effect=RuntimeError("recovery failed")
            ),
            shutdown=AsyncMock(),
        )
        monkeypatch.setattr(api_app, "create_agent_engine", lambda _config: engine)
        monkeypatch.setattr(
            api_app.AppConfig,
            "from_yaml",
            lambda _path: SimpleNamespace(),
        )

        with pytest.raises(RuntimeError, match="recovery failed"):
            with TestClient(api_app.create_app()):
                pass

        engine.shutdown.assert_awaited_once_with()


class _FakeSessionStore:
    def __init__(self) -> None:
        self.messages: list[dict] = []

    async def load(self, session_id: str):
        return SimpleNamespace(id=session_id, messages=self.messages)

    async def save(self, session) -> None:
        self.messages = session.messages


class _FakeEngine:
    def __init__(self) -> None:
        self.session_store = _FakeSessionStore()
        self.loaded: list[str] = []
        self.ran: list[str] = []
        self.workbench_service = SimpleNamespace(
            create_issue=self._create_issue,
            dashboard_snapshot=self._dashboard_snapshot,
        )
        self.created_issues: list[dict] = []
        self.turn_contexts: list[str] = []
        self.workspace_root = "."
        self._runtime_mode = "default"
        self.runtime_mode_transitions: list[str] = []
        self.background_runner = SimpleNamespace(
            store=SimpleNamespace(list_tasks=lambda: [])
        )
        self.deleted: list[str] = []
        self.delete_result = True

    @property
    def runtime_mode(self):
        return SimpleNamespace(value=self._runtime_mode)

    def set_runtime_mode(self, mode):
        value = getattr(mode, "value", mode)
        self._runtime_mode = str(value)
        self.runtime_mode_transitions.append(self._runtime_mode)
        return SimpleNamespace(value=self._runtime_mode)

    async def load_session(self, session_id: str) -> bool:
        self.loaded.append(session_id)
        return True

    async def delete_session(self, session_id: str) -> bool:
        self.deleted.append(session_id)
        return self.delete_result

    async def delete_session_detailed(self, session_id: str):
        self.deleted.append(session_id)
        outcome = (
            ReconciliationCoordinatorOutcome.COMPLETED
            if self.delete_result
            else ReconciliationCoordinatorOutcome.NOT_FOUND
        )
        return SimpleNamespace(
            outcome=outcome,
            request_id="request-1" if self.delete_result else "",
            session_id=session_id,
        )

    async def run(self, content: str, turn_context: str = ""):
        self.ran.append(content)
        self.turn_contexts.append(turn_context)
        usage = SimpleNamespace(turns=1, total_cost_usd=0.01)
        return SimpleNamespace(status="completed", response="ok", usage=usage)

    async def run_streaming(
        self,
        content: str,
        event_sink: EventSink,
        turn_context: str = "",
    ):
        self.ran.append(content)
        self.turn_contexts.append(turn_context)
        await event_sink.emit(
            _api_runtime_event(RuntimeEventType.TOKEN, {"content": "你"})
        )
        usage = SimpleNamespace(turns=1, total_cost_usd=0.01)
        return SimpleNamespace(status="completed", response="你", usage=usage)

    async def _create_issue(self, **kwargs):
        self.created_issues.append(
            {
                **kwargs,
                "parallel_mode": kwargs["parallel_mode"].value,
                "risk_level": kwargs["risk_level"].value,
            }
        )
        return {
            "session_id": kwargs["session_id"],
            "mission_id": kwargs["mission_id"],
            "task_id": "task-chat-1",
            "parallel_mode": kwargs["parallel_mode"].value,
            "risk_level": kwargs["risk_level"].value,
            "requires_human_approval": True,
            "acceptance_criteria": kwargs["acceptance_criteria"],
            "expected_artifacts": [],
            "related_branch": "",
            "related_worktree": "",
            "related_pr": "",
            "created_at": "2026-07-02T08:00:00",
            "updated_at": "2026-07-02T08:00:00",
        }

    async def _dashboard_snapshot(self, session_id: str):
        return {
            "session_id": session_id,
            "summary": {"current_mission_title": "日常对话联动"},
            "missions": [],
            "agent_profiles": [],
            "tasks": [],
            "issues": [],
            "leases": [],
            "failures": [],
            "events": [],
        }


def _fake_request(engine: _FakeEngine, chat_run_store=None):
    state = SimpleNamespace(
        engine=engine,
        engine_lock=asyncio.Lock(),
        chat_run_store=chat_run_store,
    )
    return SimpleNamespace(app=SimpleNamespace(state=state))


async def _async_value(value):
    return value


class TestMessageRoutes:
    @pytest.mark.asyncio
    async def test_edit_command_rejects_a_non_user_message(self) -> None:
        engine = _FakeEngine()
        engine.session_store.messages = [
            {"role": "user", "content": "/version"},
            {"role": "assistant", "content": "0.1.214"},
        ]

        with pytest.raises(Exception) as exc:
            await run_command(
                "sess_1",
                CommandRequest(command="/version", edit_message_id="msg-2"),
                _fake_request(engine),
                auth="test",
            )

        assert exc.value.status_code == 400
        assert exc.value.detail == "只能编辑自己发送的消息"

    @pytest.mark.asyncio
    async def test_edit_message_truncates_the_old_branch_before_rerunning(self) -> None:
        engine = _FakeEngine()
        engine.session_store.messages = [
            {"role": "system", "content": "system"},
            {"role": "user", "content": "旧问题"},
            {"role": "assistant", "content": "旧回答"},
            {"role": "user", "content": "后续问题"},
            {"role": "assistant", "content": "后续回答"},
        ]

        response = await send_message(
            "sess_1",
            MessageCreate(
                content="修改后的问题",
                stream=False,
                edit_message_id="msg-2",
            ),
            _fake_request(engine),
            auth="test",
        )

        assert engine.session_store.messages == [
            {"role": "system", "content": "system"}
        ]
        assert engine.ran == ["修改后的问题"]
        assert response.content == "ok"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("message_id", "content", "status_code", "detail"),
        [
            ("msg-2", "修改", 400, "只能编辑自己发送的消息"),
            ("msg-9", "修改", 404, "要编辑的消息不存在"),
            ("msg-1", "   ", 400, "编辑后的消息不能为空"),
        ],
    )
    async def test_edit_message_rejects_invalid_targets(
        self,
        message_id: str,
        content: str,
        status_code: int,
        detail: str,
    ) -> None:
        engine = _FakeEngine()
        engine.session_store.messages = [
            {"role": "user", "content": "问题"},
            {"role": "assistant", "content": "回答"},
        ]

        with pytest.raises(Exception) as exc:
            await send_message(
                "sess_1",
                MessageCreate(
                    content=content,
                    stream=False,
                    edit_message_id=message_id,
                ),
                _fake_request(engine),
                auth="test",
            )

        assert exc.value.status_code == status_code
        assert exc.value.detail == detail

    @pytest.mark.asyncio
    async def test_edit_message_rejects_an_active_session_run(self) -> None:
        engine = _FakeEngine()
        engine.session_store.messages = [{"role": "user", "content": "问题"}]
        request = _fake_request(engine)
        task = asyncio.create_task(asyncio.sleep(10))
        request.app.state.active_chat_run_tasks = {"run-1": ("sess_1", task)}
        try:
            with pytest.raises(Exception) as exc:
                await send_message(
                    "sess_1",
                    MessageCreate(
                        content="修改后的问题",
                        stream=False,
                        edit_message_id="msg-1",
                    ),
                    request,
                    auth="test",
                )
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        assert exc.value.status_code == 409
        assert exc.value.detail == "任务仍在执行，结束后才能编辑消息"

    @pytest.mark.asyncio
    async def test_delete_session_route_delegates_to_engine_lifecycle(self) -> None:
        engine = _FakeEngine()

        response = await delete_session("sess_1", _fake_request(engine), auth="test")

        assert response.status_code == 204
        assert engine.deleted == ["sess_1"]
        route = next(
            route
            for route in message_routes.router.routes
            if getattr(route, "path", "") == "/sessions/{session_id}"
            and "DELETE" in getattr(route, "methods", set())
        )
        assert route.status_code == 204

    @pytest.mark.asyncio
    async def test_delete_session_route_returns_404_when_engine_cannot_delete(self) -> None:
        engine = _FakeEngine()
        engine.delete_result = False

        with pytest.raises(Exception) as exc:
            await delete_session("missing", _fake_request(engine), auth="test")

        assert exc.value.status_code == 404
        assert exc.value.detail == "Session not found"

    @pytest.mark.asyncio
    async def test_delete_session_route_returns_202_for_durable_retry(self) -> None:
        engine = _FakeEngine()

        async def pending_result(session_id: str):
            engine.deleted.append(session_id)
            return SimpleNamespace(
                outcome=ReconciliationCoordinatorOutcome.RETRY_SCHEDULED,
                request_id="request-pending",
                session_id=session_id,
            )

        engine.delete_session_detailed = pending_result

        response = await delete_session("sess_1", _fake_request(engine), auth="test")

        assert response.status_code == 202
        assert b"request-pending" in response.body

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("outcome", "expected_status"),
        [
            (ReconciliationCoordinatorOutcome.RETRY_EXHAUSTED, 503),
            (ReconciliationCoordinatorOutcome.POLICY_BLOCKED, 409),
        ],
    )
    async def test_delete_session_route_preserves_terminal_failure_outcomes(
        self,
        outcome: ReconciliationCoordinatorOutcome,
        expected_status: int,
    ) -> None:
        engine = _FakeEngine()

        async def terminal_result(session_id: str):
            return SimpleNamespace(
                outcome=outcome,
                request_id="request-terminal",
                session_id=session_id,
            )

        engine.delete_session_detailed = terminal_result

        if outcome is ReconciliationCoordinatorOutcome.POLICY_BLOCKED:
            with pytest.raises(Exception) as exc:
                await delete_session("sess_1", _fake_request(engine), auth="test")
            assert exc.value.status_code == expected_status
        else:
            response = await delete_session(
                "sess_1",
                _fake_request(engine),
                auth="test",
            )
            assert response.status_code == expected_status
            assert b"request-terminal" in response.body

    @pytest.mark.asyncio
    async def test_delete_session_route_cleans_active_engine_grants(self, tmp_path) -> None:
        engine = AgentEngine(
            AppConfig(memory=MemoryConfig(session_db_path=str(tmp_path / "sessions.db")))
        )
        try:
            session = await engine.get_or_create_session()
            engine._permission_grant_store.create(session.id, "shell", "active-grant")

            response = await delete_session(session.id, _fake_request(engine), auth="test")

            assert response.status_code == 204
            assert engine._session is None
            assert engine._permission_grant_store.list_session(session.id) == ()
            assert await engine.session_store.load(session.id) is None
        finally:
            await engine.shutdown()

    @pytest.mark.asyncio
    async def test_permission_resolution_route_unblocks_matching_request(self) -> None:
        broker = PermissionApprovalBroker(timeout_seconds=1)
        waiting = asyncio.create_task(
            broker.confirm({"session_id": "sess_1", "call_id": "call_1"})
        )
        await asyncio.sleep(0)
        request = SimpleNamespace(
            app=SimpleNamespace(state=SimpleNamespace(permission_broker=broker))
        )
        route = getattr(message_routes, "resolve_permission", None)

        assert route is not None
        response = await route(
            "sess_1",
            "call_1",
            SimpleNamespace(decision="allow"),
            request,
            auth="test",
        )

        assert response.status == "resolved"
        assert await waiting == "allow"

    @pytest.mark.asyncio
    async def test_send_message_loads_requested_session(self) -> None:
        engine = _FakeEngine()
        request = _fake_request(engine)

        response = await send_message(
            "sess_1",
            MessageCreate(content="hello", stream=False),
            request,
            auth="test",
        )

        assert engine.loaded == ["sess_1"]
        assert engine.ran == ["hello"]
        assert response.content == "ok"

    @pytest.mark.asyncio
    async def test_send_message_scopes_runtime_mode_to_one_turn(self) -> None:
        engine = _FakeEngine()
        request = _fake_request(engine)

        await send_message(
            "sess_1",
            MessageCreate(content="inspect only", stream=False, runtime_mode="plan"),
            request,
            auth="test",
        )

        assert engine.runtime_mode_transitions == ["plan", "default"]
        assert engine.runtime_mode.value == "default"

    @pytest.mark.asyncio
    async def test_send_message_can_create_workbench_issue_from_chat(self) -> None:
        engine = _FakeEngine()
        request = _fake_request(engine)

        response = await send_message(
            "sess_1",
            MessageCreate(
                content="把登录失败问题记录成任务",
                workbench_issue={
                    "mission_id": "mission-1",
                    "title": "修复登录失败",
                    "description": "用户在输入正确密码后仍然失败。",
                    "acceptance_criteria": ["正确密码可以登录"],
                    "parallel_mode": "exclusive",
                    "risk_level": "high",
                },
            ),
            request,
            auth="test",
        )

        assert engine.loaded == ["sess_1"]
        assert engine.ran == ["把登录失败问题记录成任务"]
        assert engine.created_issues == [
            {
                "session_id": "sess_1",
                "mission_id": "mission-1",
                "title": "修复登录失败",
                "description": "用户在输入正确密码后仍然失败。",
                "blocked_by": [],
                "acceptance_criteria": ["正确密码可以登录"],
                "parallel_mode": "exclusive",
                "risk_level": "high",
            }
        ]
        assert response.metadata["workbench_issue"]["task_id"] == "task-chat-1"
        assert response.metadata["workbench_snapshot"]["session_id"] == "sess_1"

    @pytest.mark.asyncio
    async def test_explicit_streaming_message_rejects_synchronous_issue_creation(
        self,
    ) -> None:
        engine = _FakeEngine()
        request = _fake_request(engine)

        with pytest.raises(Exception) as exc:
            await send_message(
                "sess_1",
                MessageCreate(
                    content="把这句变成任务",
                    stream=True,
                    workbench_issue={
                        "mission_id": "mission-1",
                        "title": "补齐聊天联动",
                    },
                ),
                request,
                auth="test",
            )

        assert exc.value.status_code == 400
        assert exc.value.detail == "流式对话暂不支持同步创建 Issue"
        assert engine.ran == []
        assert engine.created_issues == []

    @pytest.mark.asyncio
    async def test_implicit_stream_with_issue_falls_back_to_non_streaming(self) -> None:
        # When the client does not explicitly opt into streaming but the default
        # `stream=True` is set alongside a workbench issue, the route silently
        # downgrades to non-streaming so the issue can be created synchronously.
        engine = _FakeEngine()
        request = _fake_request(engine)

        body = MessageCreate(
            content="把这句变成任务",
            workbench_issue={
                "mission_id": "mission-1",
                "title": "隐式降级",
            },
        )
        # The model default for `stream` is True; we did not set it explicitly.
        assert body.stream is True
        assert "stream" not in body.model_fields_set

        response = await send_message("sess_1", body, request, auth="test")

        # Non-streaming path ran and the linked issue metadata is present.
        assert engine.ran == ["把这句变成任务"]
        assert response.metadata["workbench_issue"]["task_id"] == "task-chat-1"

    @pytest.mark.asyncio
    async def test_stream_response_uses_run_streaming_events(self) -> None:
        engine = _FakeEngine()
        request = _fake_request(engine)

        events = []
        async for chunk in _stream_response(engine, "sess_1", "hello", request):
            events.append(json.loads(chunk.removeprefix("data: ")))

        assert engine.loaded == ["sess_1"]
        assert engine.ran == ["hello"]
        assert events[0]["type"] == "token_delta"
        assert events[0]["data"]["token"] == "你"
        assert events[-1]["type"] == "agent_end"

    @pytest.mark.asyncio
    async def test_stream_edit_truncates_history_before_loading_the_session(self) -> None:
        engine = _FakeEngine()
        engine.session_store.messages = [
            {"role": "system", "content": "system"},
            {"role": "user", "content": "旧问题"},
            {"role": "assistant", "content": "旧回答"},
        ]

        events = [
            json.loads(chunk.removeprefix("data: "))
            async for chunk in _stream_response(
                engine,
                "sess_1",
                "修改后的问题",
                _fake_request(engine),
                edit_message_id="msg-2",
            )
        ]

        assert engine.session_store.messages == [
            {"role": "system", "content": "system"}
        ]
        assert engine.loaded == ["sess_1"]
        assert engine.ran == ["修改后的问题"]
        assert events[-1]["type"] == "agent_end"

    @pytest.mark.asyncio
    async def test_stream_response_rejects_completed_result_without_content(
        self,
    ) -> None:
        class EmptyEngine(_FakeEngine):
            async def run_streaming(
                self,
                content: str,
                event_sink: EventSink,
                turn_context: str = "",
            ):
                self.ran.append(content)
                usage = SimpleNamespace(turns=1, total_cost_usd=0.0)
                return SimpleNamespace(
                    status="completed",
                    response="",
                    error=None,
                    usage=usage,
                )

        engine = EmptyEngine()
        events = [
            json.loads(chunk.removeprefix("data: "))
            async for chunk in _stream_response(
                engine,
                "sess_1",
                "hello",
                _fake_request(engine),
            )
        ]

        assert [event["type"] for event in events] == ["agent_error"]
        assert "未返回可显示结果" in events[0]["data"]["message"]

    @pytest.mark.asyncio
    async def test_non_streaming_route_rejects_result_without_content(self) -> None:
        class EmptyEngine(_FakeEngine):
            async def run(self, content: str, turn_context: str = ""):
                usage = SimpleNamespace(turns=1, total_cost_usd=0.0)
                return SimpleNamespace(
                    status="failed",
                    response="",
                    error="模型连续两次未返回可显示内容，本次任务未完成，请重试。",
                    usage=usage,
                )

        engine = EmptyEngine()

        with pytest.raises(Exception) as exc:
            await send_message(
                "sess_1",
                MessageCreate(content="hello", stream=False),
                _fake_request(engine),
                auth="test",
            )

        assert exc.value.status_code == 502
        assert "连续两次未返回可显示内容" in exc.value.detail

    @pytest.mark.asyncio
    async def test_stream_response_recovers_result_when_token_event_is_missing(
        self,
    ) -> None:
        class ResultOnlyEngine(_FakeEngine):
            async def run_streaming(
                self,
                content: str,
                event_sink: EventSink,
                turn_context: str = "",
            ):
                usage = SimpleNamespace(turns=1, total_cost_usd=0.0)
                return SimpleNamespace(
                    status="completed",
                    response="补发的最终答复",
                    error=None,
                    usage=usage,
                )

        engine = ResultOnlyEngine()
        events = [
            json.loads(chunk.removeprefix("data: "))
            async for chunk in _stream_response(
                engine,
                "sess_1",
                "hello",
                _fake_request(engine),
            )
        ]

        assert [event["type"] for event in events] == [
            "token_delta",
            "agent_end",
        ]
        assert events[0]["data"]["token"] == "补发的最终答复"

    def test_legacy_completed_run_without_response_is_presented_as_failed(self) -> None:
        receipt = CompletionReceipt.from_dict(
            {
                "schema_version": 1,
                "receipt_id": "receipt-empty",
                "run_id": "run-empty",
                "outcome": "completed",
                "summary": "本轮运行已结束。",
                "git_state": {"available": False, "dirty": False},
            }
        )
        run = ChatRunRecord(
            id="run-empty",
            session_id="sess_1",
            user_message_id="msg-user",
            status="completed",
            started_at="2026-09-11T08:00:00+08:00",
            updated_at="2026-09-11T08:01:00+08:00",
            completed_at="2026-09-11T08:01:00+08:00",
            receipt=receipt,
            steps=[
                ChatRunStepRecord(
                    sequence=1,
                    stage="request",
                    status="completed",
                    summary="生成页面",
                ),
                ChatRunStepRecord(
                    sequence=2,
                    stage="analysis",
                    status="completed",
                    summary="第 1 轮分析",
                ),
            ],
        )

        response = _chat_run_to_response(run)

        assert response.status == "failed"
        assert response.steps[-1].stage == "response"
        assert response.steps[-1].status == "failed"
        assert "未返回可显示结果" in response.steps[-1].detail

    @pytest.mark.asyncio
    async def test_sse_and_websocket_routes_pass_typed_sink_and_preserve_identity(
        self,
    ) -> None:
        runtime_event = RuntimeEvent(
            id="event-route-parity",
            type=RuntimeEventType.RUNTIME_NOTIFICATION,
            data={"message": "后台任务完成", "nested": {"items": [1, 2]}},
            timestamp="2026-07-15T08:00:00+08:00",
            session_id="sess_1",
            run_id="run-route-parity",
            turn=3,
            sequence=11,
        )

        class IdentityEngine(_FakeEngine):
            async def run_streaming(
                self,
                content: str,
                event_sink: EventSink,
                turn_context: str = "",
            ):
                assert isinstance(event_sink, EventSink)
                self.ran.append(content)
                self.turn_contexts.append(turn_context)
                await event_sink.emit(runtime_event)
                usage = SimpleNamespace(turns=1, total_cost_usd=0.01)
                return SimpleNamespace(status="completed", response="ok", usage=usage)

        class RecordingWebSocket:
            def __init__(self, engine) -> None:
                self.app = SimpleNamespace(
                    state=SimpleNamespace(engine=engine, engine_lock=asyncio.Lock())
                )
                self.frames: list[str] = []

            async def send_text(self, frame: str) -> None:
                self.frames.append(frame)

        sse_engine = IdentityEngine()
        sse_records = [
            json.loads(chunk.removeprefix("data: "))
            async for chunk in _stream_response(
                sse_engine,
                "sess_1",
                "hello",
                _fake_request(sse_engine),
            )
        ]
        websocket_engine = IdentityEngine()
        websocket = RecordingWebSocket(websocket_engine)
        await _run_streaming_to_websocket(
            websocket,
            websocket_engine,
            "sess_1",
            "hello",
        )
        websocket_record = json.loads(websocket.frames[0])

        assert sse_records[0] == websocket_record
        assert sse_records[0]["id"] == runtime_event.id
        assert sse_records[0]["event_id"] == runtime_event.id
        assert sse_records[0]["source_event"] == "runtime_notification"
        assert sse_records[0]["run_id"] == runtime_event.run_id
        assert sse_records[0]["sequence"] == 11
        assert sse_records[0]["data"]["data"]["nested"] == {"items": [1, 2]}

    @pytest.mark.asyncio
    async def test_stream_response_persists_run_and_list_endpoint(self, tmp_path) -> None:
        engine = _FakeEngine()
        store = ChatRunStore(tmp_path / "chat-runs.db")
        request = _fake_request(engine, store)

        async for _ in _stream_response(engine, "sess_1", "hello", request):
            pass

        response = await list_chat_runs("sess_1", request, limit=50, auth="test")

        assert len(response.runs) == 1
        assert response.runs[0].status == "completed"
        assert response.runs[0].steps[-1].stage == "response"

    @pytest.mark.asyncio
    async def test_stream_response_reuses_engine_managed_run_and_exposes_receipt(
        self,
        tmp_path,
    ) -> None:
        from naumi_agent.runs.models import CompletionReceipt

        store = ChatRunStore(tmp_path / "chat-runs.db")

        class ManagedRunEngine(_FakeEngine):
            def __init__(self) -> None:
                super().__init__()
                self.chat_run_store = store

            async def run_streaming(
                self,
                content: str,
                event_sink: EventSink,
                turn_context: str = "",
            ):
                run = await store.start_run(
                    session_id="sess_1",
                    user_message_id="msg-engine",
                    run_id="run-engine",
                )
                await event_sink.emit(
                    _api_runtime_event(
                        RuntimeEventType.RUN_STARTED,
                        {"task": content},
                        run_id=run.id,
                        sequence=1,
                    )
                )
                receipt = CompletionReceipt.from_dict(
                    {
                        "schema_version": 1,
                        "receipt_id": "receipt-engine",
                        "run_id": run.id,
                        "outcome": "completed",
                        "summary": "已完成。",
                        "git_state": {"available": False, "dirty": False},
                    }
                )
                await store.finish_run(run.id, status="completed", receipt=receipt)
                await event_sink.emit(
                    _api_runtime_event(
                        RuntimeEventType.COMPLETION_RECEIPT,
                        receipt.to_dict(),
                        run_id=run.id,
                        sequence=2,
                    )
                )
                usage = SimpleNamespace(turns=1, total_cost_usd=0.01)
                return SimpleNamespace(
                    status="completed",
                    response="已完成。",
                    usage=usage,
                    receipt=receipt,
                )

        engine = ManagedRunEngine()
        request = _fake_request(engine, store)
        events = [
            json.loads(chunk.removeprefix("data: "))
            async for chunk in _stream_response(engine, "sess_1", "hello", request)
        ]

        runs = await store.list_runs("sess_1")
        assert len(runs) == 1
        assert runs[0].id == "run-engine"
        receipt_events = [event for event in events if event["type"] == "completion_receipt"]
        assert receipt_events[0]["data"]["receipt_id"] == "receipt-engine"
        response = await list_chat_runs("sess_1", request, limit=50, auth="test")
        assert response.runs[0].receipt["receipt_id"] == "receipt-engine"

    @pytest.mark.asyncio
    async def test_chat_environment_requires_existing_session(self, tmp_path) -> None:
        engine = _FakeEngine()
        engine.session_store.load = lambda _session_id: _async_value(None)
        request = _fake_request(engine, ChatRunStore(tmp_path / "chat-runs.db"))

        with pytest.raises(Exception) as exc:
            await get_chat_environment("missing", request, auth="test")

        assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_workspace_git_diff_does_not_require_or_load_a_session(
        self,
        tmp_path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        engine = _FakeEngine()
        engine.session_store.load = AsyncMock(side_effect=AssertionError("session lookup"))
        request = _fake_request(engine, ChatRunStore(tmp_path / "chat-runs.db"))

        class Collector:
            def __init__(self, **_kwargs) -> None:
                pass

            async def collect_diff(self):
                return SimpleNamespace(
                    available=True,
                    branch="audit",
                    upstream="origin/audit",
                    ahead=1,
                    behind=0,
                    error="",
                    files=[
                        SimpleNamespace(
                            path="large.py",
                            status="M",
                            stage="unstaged",
                            additions=2,
                            deletions=1,
                            patch="@@ -1 +1 @@\n-old\n+new",
                            patch_truncated=True,
                            patch_notice="补丁超过 512 KiB，仅显示开头部分。",
                        )
                    ],
                )

        monkeypatch.setattr(message_routes, "ChatEnvironmentCollector", Collector)

        response = await get_git_diff(request, auth="test")

        assert response.branch == "audit"
        assert response.files[0].patch_truncated is True
        assert "512 KiB" in response.files[0].patch_notice
        engine.session_store.load.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_cancel_chat_run_stops_agent_and_persists_cancelled_state(
        self, tmp_path
    ) -> None:
        class SlowEngine(_FakeEngine):
            async def run_streaming(
                self,
                content: str,
                event_sink: EventSink,
                turn_context: str = "",
            ):
                await event_sink.emit(
                    _api_runtime_event(RuntimeEventType.TURN_START, {})
                )
                await asyncio.Event().wait()

        engine = SlowEngine()
        store = ChatRunStore(tmp_path / "chat-runs.db")
        request = _fake_request(engine, store)
        stream = _stream_response(engine, "sess_1", "hello", request)
        first = json.loads((await anext(stream)).removeprefix("data: "))
        run_id = first["data"]["run_id"]

        response = await cancel_chat_run(
            "sess_1", run_id, request, auth="test"
        )
        remaining = [chunk async for chunk in stream]

        assert response.status == "cancellation_requested"
        assert remaining == []
        run = await store.get_run("sess_1", run_id)
        assert run is not None
        assert run.status == "cancelled"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("content", [b"", "验收标记：共享工作区".encode()])
    async def test_upload_source_returns_real_persisted_reference(self, tmp_path, content):
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        engine = _FakeEngine()
        engine.workspace_root = workspace
        store = ChatRunStore(tmp_path / "chat-runs.db")
        response = await upload_chat_source(
            "sess_1",
            _fake_request(engine, store),
            file=UploadFile(filename="note.txt", file=BytesIO(content)),
            auth="test",
        )
        assert response.title == "note.txt"
        assert response.run_id == ""
        assert (workspace / response.path).read_bytes() == content
        persisted = await store.list_sources("sess_1")
        assert len(persisted) == 1
        assert persisted[0].id == response.id

    @pytest.mark.asyncio
    async def test_upload_source_keeps_same_named_references_immutable(self, tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        engine = _FakeEngine()
        engine.workspace_root = workspace
        store = ChatRunStore(tmp_path / "chat-runs.db")
        request = _fake_request(engine, store)

        first = await upload_chat_source(
            "sess_1",
            request,
            file=UploadFile(filename="note.txt", file=BytesIO(b"first")),
            auth="test",
        )
        second = await upload_chat_source(
            "sess_1",
            request,
            file=UploadFile(filename="note.txt", file=BytesIO(b"second")),
            auth="test",
        )

        assert first.title == second.title == "note.txt"
        assert first.path != second.path
        assert (workspace / first.path).read_bytes() == b"first"
        assert (workspace / second.path).read_bytes() == b"second"

    @pytest.mark.asyncio
    async def test_upload_source_rejects_oversized_file_without_partial_state(
        self, tmp_path, monkeypatch
    ) -> None:
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        engine = _FakeEngine()
        engine.workspace_root = workspace
        store = ChatRunStore(tmp_path / "chat-runs.db")
        request = _fake_request(engine, store)
        monkeypatch.setattr(message_routes, "MAX_CHAT_SOURCE_BYTES", 4)

        with pytest.raises(HTTPException) as exc:
            await upload_chat_source(
                "sess_1",
                request,
                file=UploadFile(filename="large.txt", file=BytesIO(b"12345")),
                auth="test",
            )

        assert exc.value.status_code == 413
        upload_dir = workspace / ".naumi" / "uploads" / "sess_1"
        assert list(upload_dir.iterdir()) == []
        assert await store.list_sources("sess_1") == []

    @pytest.mark.asyncio
    async def test_upload_source_accepts_exact_size_limit(
        self, tmp_path, monkeypatch
    ) -> None:
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        engine = _FakeEngine()
        engine.workspace_root = workspace
        store = ChatRunStore(tmp_path / "chat-runs.db")
        monkeypatch.setattr(message_routes, "MAX_CHAT_SOURCE_BYTES", 4)

        response = await upload_chat_source(
            "sess_1",
            _fake_request(engine, store),
            file=UploadFile(filename="folder\\note.txt", file=BytesIO(b"1234")),
            auth="test",
        )

        assert response.title == "note.txt"
        assert (workspace / response.path).read_bytes() == b"1234"

    @pytest.mark.asyncio
    async def test_upload_source_rejects_session_path_escape(self, tmp_path) -> None:
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        engine = _FakeEngine()
        engine.workspace_root = workspace
        store = ChatRunStore(tmp_path / "chat-runs.db")

        with pytest.raises(HTTPException) as exc:
            await upload_chat_source(
                "../../outside",
                _fake_request(engine, store),
                file=UploadFile(filename="note.txt", file=BytesIO(b"content")),
                auth="test",
            )

        assert exc.value.status_code == 400
        assert not (tmp_path / "outside").exists()

    @pytest.mark.asyncio
    async def test_upload_source_rejects_cross_platform_invalid_filename(
        self, tmp_path
    ) -> None:
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        engine = _FakeEngine()
        engine.workspace_root = workspace

        with pytest.raises(HTTPException) as exc:
            await upload_chat_source(
                "sess_1",
                _fake_request(engine, ChatRunStore(tmp_path / "chat-runs.db")),
                file=UploadFile(filename="bad?.txt", file=BytesIO(b"content")),
                auth="test",
            )

        assert exc.value.status_code == 400

    @pytest.mark.asyncio
    async def test_upload_source_removes_file_when_reference_persistence_fails(
        self, tmp_path
    ) -> None:
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        engine = _FakeEngine()
        engine.workspace_root = workspace
        store = ChatRunStore(tmp_path / "chat-runs.db")
        store.add_source = AsyncMock(side_effect=RuntimeError("database unavailable"))

        with pytest.raises(RuntimeError, match="database unavailable"):
            await upload_chat_source(
                "sess_1",
                _fake_request(engine, store),
                file=UploadFile(filename="note.txt", file=BytesIO(b"content")),
                auth="test",
            )

        upload_dir = workspace / ".naumi" / "uploads" / "sess_1"
        assert list(upload_dir.iterdir()) == []

    @pytest.mark.asyncio
    async def test_cancel_upload_drains_worker_and_removes_unregistered_file(
        self, tmp_path, monkeypatch
    ) -> None:
        engine = _FakeEngine()
        engine.workspace_root = tmp_path
        store = ChatRunStore(tmp_path / "chat-runs.db")
        store.add_source = AsyncMock()
        started = threading.Event()
        release = threading.Event()
        finished = threading.Event()
        persist = message_routes._persist_chat_upload

        def delayed_persist(source, target_path):
            started.set()
            try:
                assert release.wait(5)
                persist(source, target_path)
            finally:
                finished.set()

        monkeypatch.setattr(message_routes, "_persist_chat_upload", delayed_persist)
        pending = asyncio.create_task(
            upload_chat_source(
                "sess_1", _fake_request(engine, store),
                file=UploadFile(filename="note.txt", file=BytesIO(b"data")), auth="test",
            )
        )
        try:
            assert await asyncio.to_thread(started.wait, 3)
            pending.cancel()
            await asyncio.sleep(0)
            pending.cancel()
            await asyncio.sleep(0)
            assert not pending.done()
        finally:
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await pending
            assert await asyncio.to_thread(finished.wait, 3)
        store.add_source.assert_not_awaited()
        assert not list((tmp_path / ".naumi" / "uploads" / "sess_1").iterdir())

    @pytest.mark.asyncio
    async def test_cancel_during_upload_registration_preserves_commit(self, tmp_path) -> None:
        engine = _FakeEngine()
        engine.workspace_root = tmp_path
        store = ChatRunStore(tmp_path / "chat-runs.db")
        register = store.add_source
        started = asyncio.Event()
        release = asyncio.Event()

        async def delayed_registration(**kwargs):
            started.set()
            await release.wait()
            return await register(**kwargs)

        store.add_source = delayed_registration
        pending = asyncio.create_task(
            upload_chat_source(
                "sess_1", _fake_request(engine, store),
                file=UploadFile(filename="note.txt", file=BytesIO(b"data")), auth="test",
            )
        )
        await asyncio.wait_for(started.wait(), 3)
        pending.cancel()
        await asyncio.sleep(0)
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await pending
        source, = await store.list_sources("sess_1")
        assert (tmp_path / source.path).read_bytes() == b"data"

    @pytest.mark.asyncio
    async def test_upload_source_does_not_block_event_loop(
        self, tmp_path, monkeypatch
    ) -> None:
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        engine = _FakeEngine()
        engine.workspace_root = workspace
        store = ChatRunStore(tmp_path / "chat-runs.db")
        event_loop_thread = threading.get_ident()
        worker_threads: set[int] = set()

        def slow_persist(source, target_path) -> None:
            worker_threads.add(threading.get_ident())
            time.sleep(0.25)
            target_path.parent.mkdir(parents=True, exist_ok=True)
            target_path.write_bytes(source.read())

        monkeypatch.setattr(message_routes, "_persist_chat_upload", slow_persist)
        pending = asyncio.create_task(
            upload_chat_source(
                "sess_1",
                _fake_request(engine, store),
                file=UploadFile(filename="note.txt", file=BytesIO(b"content")),
                auth="test",
            )
        )
        await asyncio.sleep(0.02)

        assert not pending.done()
        response = await pending
        assert (workspace / response.path).read_bytes() == b"content"
        assert worker_threads
        assert event_loop_thread not in worker_threads

    @pytest.mark.asyncio
    async def test_add_chat_source_accepts_only_existing_workspace_file(
        self, tmp_path
    ) -> None:
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        source = workspace / "spec.md"
        source.write_text("spec", encoding="utf-8")
        engine = _FakeEngine()
        engine.workspace_root = workspace
        request = _fake_request(engine, ChatRunStore(tmp_path / "chat-runs.db"))

        response = await add_chat_source(
            "sess_1",
            SimpleNamespace(path=str(source), kind="file", title="Product spec"),
            request,
            auth="test",
        )

        assert response.path == "spec.md"
        assert response.title == "Product spec"

        with pytest.raises(Exception) as exc:
            await add_chat_source(
                "sess_1",
                SimpleNamespace(
                    path=str(tmp_path / "outside.md"),
                    kind="file",
                    title="outside",
                ),
                request,
                auth="test",
            )
        assert exc.value.status_code == 400

    @pytest.mark.asyncio
    async def test_message_sources_are_injected_without_rewriting_user_text(
        self, tmp_path
    ) -> None:
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        source_path = workspace / "spec.md"
        source_path.write_text("Acceptance: chat keeps three columns.", encoding="utf-8")
        engine = _FakeEngine()
        engine.workspace_root = workspace
        store = ChatRunStore(tmp_path / "chat-runs.db")
        source = await store.add_source(
            session_id="sess_1",
            kind="file",
            title="spec.md",
            path="spec.md",
        )
        request = _fake_request(engine, store)

        await send_message(
            "sess_1",
            MessageCreate(
                content="Check the design",
                stream=False,
                source_ids=[source.id],
            ),
            request,
            auth="test",
        )

        assert engine.ran == ["Check the design"]
        assert "Acceptance: chat keeps three columns." in engine.turn_contexts[0]

    @pytest.mark.asyncio
    async def test_message_source_preview_is_bounded(self, tmp_path, monkeypatch) -> None:
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        source_path = workspace / "spec.md"
        source_path.write_text("abcdefgh", encoding="utf-8")
        engine = _FakeEngine()
        engine.workspace_root = workspace
        store = ChatRunStore(tmp_path / "chat-runs.db")
        source = await store.add_source(
            session_id="sess_1",
            kind="file",
            title="spec.md",
            path="spec.md",
        )
        monkeypatch.setattr(message_routes, "CHAT_SOURCE_PREVIEW_CHARS", 4)

        await send_message(
            "sess_1",
            MessageCreate(content="Read it", stream=False, source_ids=[source.id]),
            _fake_request(engine, store),
            auth="test",
        )

        assert "abcd" in engine.turn_contexts[0]
        assert "efgh" not in engine.turn_contexts[0]

    @pytest.mark.asyncio
    async def test_existing_issue_is_linked_into_turn_context(self, tmp_path) -> None:
        engine = _FakeEngine()
        engine.workbench_store = SimpleNamespace(
            get_issue=lambda _session_id, _task_id: _async_value(
                SimpleNamespace(
                    task_id="task-1",
                    mission_id="mission-1",
                    risk_level="high",
                    acceptance_criteria=["tests pass"],
                )
            )
        )
        request = _fake_request(engine, ChatRunStore(tmp_path / "chat-runs.db"))

        response = await send_message(
            "sess_1",
            MessageCreate(
                content="Continue this issue",
                stream=False,
                linked_issue_id="task-1",
            ),
            request,
            auth="test",
        )

        assert "task_id: task-1" in engine.turn_contexts[0]
        assert response.metadata["linked_issue"] == {"task_id": "task-1"}

    @pytest.mark.asyncio
    async def test_list_messages_preserves_metadata_for_chat_history(self) -> None:
        engine = _FakeEngine()
        engine.session_store.messages = [
            {
                "role": "user",
                "content": "把登录失败记录成任务",
                "timestamp": "2026-07-02T08:00:00",
                "metadata": {"source": "chat"},
            },
            {
                "role": "assistant",
                "content": "已创建关联任务。",
                "timestamp": "2026-07-02T08:00:03",
                "metadata": {"workbench_issue": {"task_id": "task-chat-1"}},
            },
        ]
        request = _fake_request(engine)

        response = await list_messages("sess_1", request, page=1, page_size=50, auth="test")

        assert response.total == 2
        assert [message.id for message in response.messages] == ["msg-1", "msg-2"]
        assert response.messages[0].metadata == {"source": "chat"}
        assert response.messages[1].metadata == {
            "workbench_issue": {"task_id": "task-chat-1"}
        }

    @pytest.mark.asyncio
    async def test_list_messages_normalizes_empty_tool_call_content(self) -> None:
        engine = _FakeEngine()
        engine.session_store.messages = [
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [{"id": "call-1"}],
            }
        ]
        request = _fake_request(engine)

        response = await list_messages("sess_1", request, page=1, page_size=50, auth="test")

        assert response.total == 1
        assert response.messages[0].role == "assistant"
        assert response.messages[0].content == ""
