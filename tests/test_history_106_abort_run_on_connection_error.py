"""History: abort the run when the model server refuses the connection."""

import urllib.error

import homebench

_ROW_TASK = {
    "id": "task-a",
    "prompt": "prompt a",
    "check": lambda output: output == "good",
    "explain": lambda output: "PASS" if output == "good" else "FAIL",
}
_ROW_TASK_B = {
    "id": "task-b",
    "prompt": "prompt b",
    "check": lambda output: output == "good",
    "explain": lambda output: "PASS" if output == "good" else "FAIL",
}


def _two_tasks():
    return [_ROW_TASK, dict(_ROW_TASK_B)]


def test_connection_refused_aborts_the_run(monkeypatch, tmp_path):
    attempts = {"n": 0}

    def chat_or_fail(*args, **kwargs):
        attempts["n"] += 1
        if attempts["n"] == 1:
            return "good"
        raise urllib.error.URLError(
            ConnectionRefusedError(
                10061, "No connection could be made because the target machine actively refused it"
            )
        )

    monkeypatch.setattr(homebench, "TASKS", _two_tasks())
    monkeypatch.setattr(homebench, "chat", chat_or_fail)

    path = tmp_path / "results.jsonl"
    homebench.run_benchmark(
        "http://localhost:8080", "model", 1, 0.0, 8, 5, str(path),
    )

    rows = homebench.load_rows(str(path))
    assert len(rows) == 1
    assert rows[0]["task"] == "task-a"
    assert rows[0]["passed"] is True
    # chat ran once for task-a (success) and once for task-b (connection error
    # that aborts the run before task-b's row is written).
    assert attempts["n"] == 2


def test_connection_refused_aborts_before_any_row(monkeypatch, tmp_path):
    attempts = {"n": 0}

    def chat_always_fails(*args, **kwargs):
        attempts["n"] += 1
        raise urllib.error.URLError(
            ConnectionRefusedError(10061, "connection refused")
        )

    monkeypatch.setattr(homebench, "TASKS", _two_tasks())
    monkeypatch.setattr(homebench, "chat", chat_always_fails)

    path = tmp_path / "results.jsonl"
    homebench.run_benchmark(
        "http://localhost:8080", "model", 1, 0.0, 8, 5, str(path),
    )

    assert homebench.load_rows(str(path)) == []
    assert attempts["n"] == 1


def test_non_connection_error_records_fail_and_continues(monkeypatch, tmp_path):
    calls = {"n": 0}

    def chat_or_error(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ValueError("bad response from model server")
        return "good"

    monkeypatch.setattr(homebench, "TASKS", _two_tasks())
    monkeypatch.setattr(homebench, "chat", chat_or_error)

    path = tmp_path / "results.jsonl"
    homebench.run_benchmark(
        "http://localhost:8080", "model", 1, 0.0, 8, 5, str(path),
    )

    rows = homebench.load_rows(str(path))
    assert len(rows) == 2
    assert rows[0]["task"] == "task-a"
    assert rows[0]["passed"] is False
    assert rows[0]["reason"].startswith("FAIL: bad response")
    assert rows[1]["task"] == "task-b"
    assert rows[1]["passed"] is True
    assert calls["n"] == 2