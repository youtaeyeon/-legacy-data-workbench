import json
import os
import subprocess
from types import SimpleNamespace
from pathlib import Path

import pytest

from hospital_marketing.ai.adapters.local_cli_provider import LocalCLIProvider
from hospital_marketing.domain import ContentItem
from hospital_marketing.ai.models import RECOMMENDED_MODELS, model_id_error
from hospital_marketing.ai.registry import ProviderRegistry
from hospital_marketing.providers import ProviderConfigurationError, ProviderRequestError


def _completed(stdout, returncode=0, stderr=""):
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


def test_local_cli_is_registered_and_has_only_recommended_commands():
    registry = ProviderRegistry()
    assert "local-cli" in registry.available()
    assert RECOMMENDED_MODELS["local-cli"] == ("claude", "codex", "gemini")
    assert model_id_error("local-cli", "gemini") is None
    assert model_id_error("local-cli", "bash")
    with pytest.raises(ProviderConfigurationError):
        registry.create("local-cli", cli="bash")


def test_claude_invocation_disables_tools_and_extracts_json_result(tmp_path, monkeypatch):
    calls = []

    def fake_run(args, **kwargs):
        calls.append((args, kwargs))
        return _completed(json.dumps({"result": "hello", "is_error": False}))

    monkeypatch.setattr("hospital_marketing.ai.adapters.local_cli_provider.shutil.which", lambda name: "/bin/claude")
    monkeypatch.setattr("hospital_marketing.ai.adapters.local_cli_provider.subprocess.run", fake_run)
    provider = LocalCLIProvider("claude", timeout=19, temp_dir=tmp_path)

    assert provider._complete("prompt") == "hello"
    args, options = calls[0]
    assert args == ["/bin/claude", "-p", "prompt", "--output-format", "json", "--tools", ""]
    assert options["shell"] is False
    assert options["encoding"] == "utf-8"
    assert options["timeout"] == 19
    assert Path(options["cwd"]).is_relative_to(tmp_path)


def test_windows_cli_invocation_hides_console_but_install_login_keeps_new_console(monkeypatch):
    import subprocess
    from hospital_marketing.ai.cli_status import check_cli_status
    import hospital_marketing.ai.cli_status as cli_status
    calls = []
    import subprocess as subprocess_module
    class StartupInfo:
        dwFlags = 0
        wShowWindow = 0
    monkeypatch.setattr(subprocess_module, "STARTUPINFO", StartupInfo, raising=False)
    monkeypatch.setattr(subprocess_module, "STARTF_USESHOWWINDOW", 1, raising=False)
    monkeypatch.setattr(subprocess_module, "SW_HIDE", 0, raising=False)
    monkeypatch.setattr(subprocess_module, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    monkeypatch.setattr(subprocess_module, "CREATE_NEW_CONSOLE", 0x00000010, raising=False)

    monkeypatch.setattr("hospital_marketing.ai.adapters.local_cli_provider.os", SimpleNamespace(name="nt", environ=dict(os.environ)))
    monkeypatch.setattr("hospital_marketing.ai.adapters.local_cli_provider.shutil.which", lambda _name: "C:\\tools\\claude.exe")
    def fake_run(args, **kwargs):
        calls.append(kwargs)
        return _completed("1.0" if "--version" in args else json.dumps({"result": "ok"}))
    monkeypatch.setattr("hospital_marketing.ai.adapters.local_cli_provider.subprocess.run", fake_run)
    monkeypatch.setattr("hospital_marketing.ai.cli_status.os", SimpleNamespace(name="nt", environ=dict(os.environ)))
    monkeypatch.setattr("hospital_marketing.ai.cli_status.find_executable", lambda _cli: "C:\\tools\\claude.exe")
    terminal_calls = []
    monkeypatch.setattr(cli_status, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(cli_status.subprocess, "Popen", lambda args, **kwargs: terminal_calls.append((args, kwargs)))

    LocalCLIProvider("claude")._complete("prompt")
    check_cli_status("claude")
    cli_status.start_cli_terminal("claude")
    cli_status.start_cli_terminal("claude", install=True)
    assert all(call["creationflags"] == subprocess.CREATE_NO_WINDOW for call in calls)
    assert all(call["startupinfo"].dwFlags & subprocess_module.STARTF_USESHOWWINDOW for call in calls)
    assert len(terminal_calls) == 2
    assert all(call[1]["creationflags"] == getattr(subprocess_module, "CREATE_NEW_CONSOLE", 0x00000010) for call in terminal_calls)
    assert all("startupinfo" not in call[1] for call in terminal_calls)


def test_local_cli_batch_classification_marks_missing_or_malformed_results_for_review(monkeypatch):
    items = [ContentItem("MOCK-001", "YouTube", f"제목{i}", "https://example.test", "", None, None, "pending", None) for i in range(3)]
    responses = [json.dumps({"results":[{"index":0,"relevance_status":"irrelevant","matched_product":None,"evidence":"없음"},{"index":1,"relevance_status":"relevant","matched_product":"제품","evidence":"확인"}]})]
    provider = LocalCLIProvider("claude")
    monkeypatch.setattr(provider, "_complete", lambda _prompt: responses[0])
    results = provider.classify_contents(items, ("제품",))
    assert [r.relevance_status for r in results] == ["irrelevant", "relevant", "needs_review"]


@pytest.mark.parametrize("response", [
    "not json",
    json.dumps({"results": {"index": 0}}),
    json.dumps({"results": [{"index": 99, "relevance_status": "relevant", "matched_product": "제품", "evidence": "근거"}]}),
    json.dumps({"results": [{"index": "0", "relevance_status": "relevant", "matched_product": "제품", "evidence": "근거"}]}),
    json.dumps({"results": [{"index": 0, "relevance_status": "relevant", "matched_product": "다른 제품", "evidence": "근거"}]}),
])
def test_local_cli_batch_classification_invalid_responses_need_review(monkeypatch, response):
    items = [ContentItem("MOCK-001", "YouTube", "제목", "https://example.test", "", None, None, "pending", None)]
    provider = LocalCLIProvider("claude")
    monkeypatch.setattr(provider, "_complete", lambda _prompt: response)

    result = provider.classify_contents(items, ("제품",))[0]

    assert result.relevance_status == "needs_review"


def test_local_cli_batch_classification_splits_at_twenty_and_offsets_indexes(monkeypatch):
    items = [ContentItem("MOCK-001", "YouTube", f"제목{i}", "https://example.test", "", None, None, "pending", None) for i in range(25)]
    prompts = []
    provider = LocalCLIProvider("claude")

    def complete(prompt):
        prompts.append(json.loads(prompt))
        return json.dumps({"results": [{"index": i, "relevance_status": "relevant", "matched_product": "제품", "evidence": f"근거{i}"} for i in range(len(prompts[-1]["items"]))]})

    monkeypatch.setattr(provider, "_complete", complete)
    results = provider.classify_contents(items, ("제품",))

    assert [len(prompt["items"]) for prompt in prompts] == [20, 5]
    assert prompts[1]["items"][0]["index"] == 0
    assert results[20].evidence == "근거0"
    assert all(result.relevance_status == "relevant" for result in results)


def test_local_cli_batch_request_error_marks_entire_batch_for_review(monkeypatch):
    items = [ContentItem("MOCK-001", "YouTube", f"제목{i}", "https://example.test", "", None, None, "pending", None) for i in range(2)]
    provider = LocalCLIProvider("claude")
    monkeypatch.setattr(provider, "_complete", lambda _prompt: (_ for _ in ()).throw(ProviderRequestError("실패")))

    results = provider.classify_contents(items, ("제품",))

    assert [result.relevance_status for result in results] == ["needs_review", "needs_review"]


def test_codex_and_gemini_receive_prompt_as_single_argument(tmp_path, monkeypatch):
    calls = []

    def fake_run(args, **kwargs):
        calls.append(args)
        return _completed("plain output")

    monkeypatch.setattr("hospital_marketing.ai.adapters.local_cli_provider.shutil.which", lambda name: f"/bin/{name}")
    monkeypatch.setattr("hospital_marketing.ai.adapters.local_cli_provider.subprocess.run", fake_run)
    for cli, prefix in (("codex", ["/bin/codex", "exec"]), ("gemini", ["/bin/gemini", "-p"])):
        assert LocalCLIProvider(cli, temp_dir=tmp_path)._complete("hello; do not split") == "plain output"
        assert calls[-1] == prefix + ["hello; do not split"]


def test_long_prompt_is_passed_through_utf8_stdin(tmp_path, monkeypatch):
    calls = []

    def fake_run(args, **kwargs):
        calls.append((args, kwargs))
        return _completed("ok")

    monkeypatch.setattr("hospital_marketing.ai.adapters.local_cli_provider.shutil.which", lambda _name: "/bin/gemini")
    monkeypatch.setattr("hospital_marketing.ai.adapters.local_cli_provider.subprocess.run", fake_run)
    prompt = "x" * 20_000
    LocalCLIProvider("gemini", temp_dir=tmp_path)._complete(prompt)

    args, options = calls[0]
    assert "x" * 100 not in " ".join(args)
    assert options["input"] == prompt


@pytest.mark.parametrize(
    ("cli", "expected_command"),
    [
        ("claude", ["cmd.exe", "/d", "/s", "/c", 'C:\\tools\\claude.cmd -p --output-format json --tools ""']),
        ("codex", ["cmd.exe", "/d", "/s", "/c", "C:\\tools\\codex.cmd exec -"]),
        ("gemini", ["cmd.exe", "/d", "/s", "/c", "C:\\tools\\gemini.cmd -p"]),
    ],
)
def test_windows_cmd_receives_untrusted_prompt_only_via_stdin(
    tmp_path, monkeypatch, cli, expected_command
):
    calls = []
    prompt = '{"title": "a & b | %PATH% > x ^ \\\"quoted\\\""}'

    def fake_run(args, **kwargs):
        calls.append((args, kwargs))
        return _completed(json.dumps({"result": "ok"}) if cli == "claude" else "ok")

    import subprocess as subprocess_module
    class StartupInfo:
        dwFlags = 0
        wShowWindow = 0
    monkeypatch.setattr(subprocess_module, "STARTUPINFO", StartupInfo, raising=False)
    monkeypatch.setattr(subprocess_module, "STARTF_USESHOWWINDOW", 1, raising=False)
    monkeypatch.setattr(subprocess_module, "SW_HIDE", 0, raising=False)
    monkeypatch.setattr(subprocess_module, "CREATE_NO_WINDOW", 0x08000000, raising=False)

    monkeypatch.setattr(
        "hospital_marketing.ai.adapters.local_cli_provider.os",
        SimpleNamespace(name="nt", environ={**os.environ, "COMSPEC": "cmd.exe"}),
    )
    monkeypatch.setattr(
        "hospital_marketing.ai.adapters.local_cli_provider.shutil.which",
        lambda _name: f"C:\\tools\\{cli}.cmd",
    )
    monkeypatch.setattr("hospital_marketing.ai.adapters.local_cli_provider.subprocess.run", fake_run)

    assert LocalCLIProvider(cli, temp_dir=tmp_path)._complete(prompt) == "ok"

    command, options = calls[0]
    assert command == expected_command
    assert options["input"] == prompt
    assert prompt not in " ".join(command)


def test_missing_cli_timeout_nonzero_and_invalid_claude_json_are_translated(tmp_path, monkeypatch):
    monkeypatch.setattr("hospital_marketing.ai.adapters.local_cli_provider.shutil.which", lambda _name: None)
    monkeypatch.setattr("hospital_marketing.ai.cli_status._known_windows_paths", lambda _cli: ())
    with pytest.raises(ProviderRequestError, match="설치"):
        LocalCLIProvider("gemini", temp_dir=tmp_path)._complete("prompt")

    monkeypatch.setattr("hospital_marketing.ai.adapters.local_cli_provider.shutil.which", lambda name: f"/bin/{name}")
    monkeypatch.setattr("hospital_marketing.ai.adapters.local_cli_provider.subprocess.run", lambda *_a, **_k: (_ for _ in ()).throw(subprocess.TimeoutExpired("gemini", 120)))
    with pytest.raises(ProviderRequestError, match="시간"):
        LocalCLIProvider("gemini", temp_dir=tmp_path)._complete("prompt")

    monkeypatch.setattr("hospital_marketing.ai.adapters.local_cli_provider.subprocess.run", lambda *_a, **_k: _completed("", 1, "not logged in"))
    with pytest.raises(ProviderRequestError, match="로그인"):
        LocalCLIProvider("gemini", temp_dir=tmp_path)._complete("prompt")

    monkeypatch.setattr("hospital_marketing.ai.adapters.local_cli_provider.subprocess.run", lambda *_a, **_k: _completed("", 1, "quota exceeded"))
    with pytest.raises(ProviderRequestError, match="사용량 한도"):
        LocalCLIProvider("gemini", temp_dir=tmp_path)._complete("prompt")

    monkeypatch.setattr("hospital_marketing.ai.adapters.local_cli_provider.subprocess.run", lambda *_a, **_k: _completed("not-json"))
    with pytest.raises(ProviderRequestError, match="응답"):
        LocalCLIProvider("claude", temp_dir=tmp_path)._complete("prompt")


def test_claude_json_error_prefers_result_and_shows_five_hour_reset_without_prompt_data(tmp_path, monkeypatch):
    source_text = "병원 내부 원본 자료와 담당자 연락처"
    prompt = json.dumps({"content": {"title": source_text}, "task": "summarize"}, ensure_ascii=False)
    result_message = "You've hit your 5-hour limit · resets at 3:00 PM (America/Los_Angeles)"
    output = json.dumps(
        {
            "type": "result",
            "subtype": "error_during_execution",
            "is_error": True,
            "result": result_message,
            "error": {"message": "metadata error that must not replace the result"},
        }
    )

    monkeypatch.setattr("hospital_marketing.ai.adapters.local_cli_provider.shutil.which", lambda _name: "/bin/claude")
    monkeypatch.setattr(
        "hospital_marketing.ai.adapters.local_cli_provider.subprocess.run",
        lambda *_args, **_kwargs: _completed(output, returncode=1),
    )

    with pytest.raises(ProviderRequestError) as exc:
        LocalCLIProvider("claude", temp_dir=tmp_path)._complete(prompt)

    message = str(exc.value)
    assert "5시간 사용량 한도" in message
    assert "초기화 시각: 3:00 PM (America/Los_Angeles)" in message
    assert result_message in message
    assert "metadata error" not in message
    assert source_text not in message


def test_local_cli_does_not_pass_app_api_key_environment_variables(tmp_path, monkeypatch):
    calls = []

    def fake_run(args, **kwargs):
        calls.append(kwargs["env"])
        return _completed("ok")

    monkeypatch.setenv("OPENAI_API_KEY", "test-openai-key")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-anthropic-key")
    monkeypatch.setenv("GEMINI_API_KEY", "test-gemini-key")
    monkeypatch.setenv("GOOGLE_API_KEY", "test-google-key")
    monkeypatch.setattr("hospital_marketing.ai.adapters.local_cli_provider.shutil.which", lambda _name: "/bin/gemini")
    monkeypatch.setattr("hospital_marketing.ai.adapters.local_cli_provider.subprocess.run", fake_run)

    LocalCLIProvider("gemini", temp_dir=tmp_path)._complete("prompt")

    assert all(name not in calls[0] for name in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"))


def test_local_cli_observes_pre_cancelled_connection_event(tmp_path, monkeypatch):
    from threading import Event

    event = Event()
    event.set()
    monkeypatch.setattr(
        "hospital_marketing.ai.adapters.local_cli_provider.subprocess.run",
        lambda *_args, **_kwargs: pytest.fail("cancelled CLI must not start"),
    )

    with pytest.raises(ProviderRequestError, match="취소"):
        LocalCLIProvider("claude", cancel_event=event, temp_dir=tmp_path).test_connection()


def test_local_cli_connection_and_provider_operations_reuse_prompt_contract(tmp_path, monkeypatch):
    prompts = []

    def fake_run(args, **_kwargs):
        prompt = args[2] if args[1] in {"-p", "exec"} else args[1]
        prompts.append(prompt)
        if '"ok"' in prompt:
            return _completed(json.dumps({"result": '{"ok": true}'}))
        return _completed(json.dumps({"result": json.dumps({"relevance_status": "relevant", "matched_product": "제품", "evidence": "근거"}, ensure_ascii=False)}))

    monkeypatch.setattr("hospital_marketing.ai.adapters.local_cli_provider.shutil.which", lambda name: f"/bin/{name}")
    monkeypatch.setattr("hospital_marketing.ai.adapters.local_cli_provider.subprocess.run", fake_run)
    provider = LocalCLIProvider("claude", temp_dir=tmp_path)
    provider.test_connection()
    result = provider.classify_content(
        ContentItem("MOCK-001", "YouTube", "제목", "https://example.test/video", "설명", None, None, "pending", None),
        ("제품",),
    )
    assert result.relevance_status == "relevant"
    assert result.matched_product == "제품"
    assert len(prompts) == 2
