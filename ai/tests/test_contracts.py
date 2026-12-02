import pytest

from ai.contracts.schemas import TargetSpec, TaskSpec, ToolRequest


def test_task_spec_validation():
    task = TaskSpec.model_validate(
        {
            "id": "task-01",
            "title": "Test task",
            "objective": "Test objective",
            "priority": 1,
            "tool_hint": "sql_injection",
            "action_hint": "scan",
            "target_mode": "url",
            "target": {"url": "http://localhost"},
            "args": {},
        }
    )
    assert task.target.url == "http://localhost"


def test_tool_request_validation():
    req = ToolRequest.model_validate(
        {
            "task_id": "task-01",
            "tool_name": "nuclei_xss",
            "action": "scan",
            "target_mode": "url",
            "target": {"url": "http://localhost"},
            "args": {"tags": "xss"},
            "reasoning": "xss probe",
        }
    )
    assert req.tool_name == "nuclei_xss"


def test_sqlmap_rejects_list_options_before_adapter_execution():
    with pytest.raises(ValueError, match="object mapping CLI flags"):
        ToolRequest.model_validate({
            "task_id": "task-01", "tool_name": "sql_injection", "action": "scan",
            "target_mode": "url", "target": {"url": "http://127.0.0.1/item?id=1"},
            "args": {"options": ["-p", "id"]},
        })


def test_target_spec_requires_one_target():
    target = TargetSpec.model_validate({"request_file": "sql_injection/req"})
    assert target.request_file == "sql_injection/req"

