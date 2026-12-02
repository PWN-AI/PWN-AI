"""The SQL adapter must pass the documented options mapping to its wrapper."""

from types import SimpleNamespace

from ai.contracts.schemas import ToolRequest
from ai.integrations.sql_injection_adapter import SqlInjectionAdapter


def test_sqlmap_receives_documented_parameter_flag_and_target(tmp_path, monkeypatch):
    import ai.integrations.sql_injection_adapter as module

    captured = {}
    def fake_sqlmap(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(command=["sqlmap"], returncode=0, stdout="fixture scan",
                               stderr="")

    monkeypatch.setattr(module, "load_module_from_file",
                        lambda *args: SimpleNamespace(run_sqlmap_tool=fake_sqlmap))
    request = ToolRequest.model_validate({
        "task_id": "task-01", "tool_name": "sql_injection", "action": "scan",
        "target_mode": "url", "target": {"url": "http://127.0.0.1/item?id=1"},
        "args": {"options": {"-p": "id", "--risk": 1}},
    })
    result = SqlInjectionAdapter(tmp_path).execute(request)
    assert result.success
    assert captured["url"] == request.target.url
    assert captured["options"] == {"-p": "id", "--risk": 1, "--batch": True}
