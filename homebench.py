#!/usr/bin/env python3
"""
homebench.py - a tiny 15-task LLM benchmark for llama.cpp (llama-server).

Starts a web UI at http://localhost:8000. Open it in your browser, enter a
llama-server URL, and run benchmarks. Results accumulate in results.jsonl.

Usage:
    python homebench.py
    # then open http://localhost:8000

    python homebench.py --port 8001
    # custom port
"""
import argparse
import json
import os
import queue
import re
import socket
import threading
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from tasks import TASKS, weather


# --------------------------------------------------------------------------
# Timeouts (overridable via environment variables)
# --------------------------------------------------------------------------
# subprocess.run returns as soon as the child process exits — it does NOT
# wait the full timeout if the work finishes early. These are upper bounds.
CHAT_TIMEOUT = int(os.environ.get("HOMEBENCH_CHAT_TIMEOUT", "600"))  # seconds
STREAM_PREVIEW_LIMIT = 100_000


class _SkipRequested(Exception):
    pass


class _LoopDetected(Exception):
    def __init__(self, output=""):
        super().__init__("repetition loop detected")
        self.output = output


LOOP_CHECK_INTERVAL = 256
LOOP_BUFFER_LIMIT = 8000
LOOP_MIN_PATTERN = 8
LOOP_MAX_PATTERN = 400
LOOP_MIN_REPEATS = 10
LOOP_MIN_REPEATED_CHARS = 400
LOOP_LINE_MIN_CHARS = 25
LOOP_LINE_MIN_REPEATS = 4


def _has_repeated_long_line(text):
    """Return True when one normalized line appears ``LOOP_LINE_MIN_REPEATS`` times.

    Lines shorter than ``LOOP_LINE_MIN_CHARS``, lines without any word
    character (separator rules, brackets), and lines that do not end a
    sentence (generated code such as repeated audio or spawn assignments)
    are ignored.
    """
    counts = {}
    for raw_line in text.splitlines():
        line = " ".join(raw_line.split())
        if (len(line) < LOOP_LINE_MIN_CHARS
                or not re.search(r"\w", line)
                or not line.endswith((".", "!", "?"))):
            continue
        count = counts.get(line, 0) + 1
        if count >= LOOP_LINE_MIN_REPEATS:
            return True
        counts[line] = count
    return False


def _detect_repetition_loop(text):
    """Return True when ``text`` repeats one long line or a short pattern."""
    if not isinstance(text, str):
        return False
    tail = text[-LOOP_BUFFER_LIMIT:]
    if _has_repeated_long_line(tail):
        return True
    if len(text) < LOOP_MIN_REPEATED_CHARS:
        return False
    max_pattern = min(LOOP_MAX_PATTERN, len(tail) // LOOP_MIN_REPEATS)
    for period in range(LOOP_MIN_PATTERN, max_pattern + 1):
        pattern = tail[-period:]
        if len(pattern.strip()) < LOOP_MIN_PATTERN // 2:
            continue
        required = max(LOOP_MIN_REPEATS,
                       -(-LOOP_MIN_REPEATED_CHARS // period))
        repeats = 1
        index = len(tail) - period
        while repeats < required and index - period >= 0:
            if tail[index - period:index] != pattern:
                break
            repeats += 1
            index -= period
        if repeats >= required:
            return True
    return False


def _is_connection_error(exc):
    """Return True when ``exc`` means the model server cannot be reached.

    Catches ``urllib.error.URLError`` (which wraps socket-level connection
    refusals such as WinError 10061) as well as a bare ``ConnectionRefusedError``
    and any wrapped ``reason`` that is a connection error.
    """
    if isinstance(exc, urllib.error.URLError):
        return True
    if isinstance(exc, ConnectionRefusedError):
        return True
    reason = getattr(exc, "reason", None)
    if isinstance(reason, (ConnectionRefusedError, ConnectionError)):
        return True
    return False


def _urlopen_cancellable(req, timeout, should_cancel):
    if should_cancel is None:
        return urllib.request.urlopen(req, timeout=timeout)

    completed = queue.Queue(maxsize=1)
    cancelled = threading.Event()
    result_lock = threading.Lock()

    def open_request():
        try:
            response = urllib.request.urlopen(req, timeout=timeout)
        except Exception as exc:
            result = (None, exc)
        else:
            result = (response, None)
        with result_lock:
            if cancelled.is_set():
                if result[0] is not None:
                    result[0].close()
                return
            completed.put_nowait(result)

    threading.Thread(target=open_request, daemon=True).start()
    while True:
        if should_cancel():
            with result_lock:
                cancelled.set()
                try:
                    response, _ = completed.get_nowait()
                except queue.Empty:
                    pass
                else:
                    if response is not None:
                        response.close()
            raise _SkipRequested
        try:
            response, error = completed.get(timeout=0.1)
        except queue.Empty:
            continue
        if error is not None:
            raise error
        return response


# --------------------------------------------------------------------------
# Talking to llama-server (OpenAI-compatible endpoint)
# --------------------------------------------------------------------------


def _sanitize_output(text):
    if not isinstance(text, str):
        return text
    text = re.sub(r'(?is)<thinking>.*?</thinking>', '', text)
    text = re.sub(r'(?i)</?thinking>', '', text)
    return text


def _split_partial_output(text):
    """Separate captured thinking blocks from answer text, including an open block."""
    answer_parts = []
    reasoning_parts = []
    position = 0
    while True:
        opening = re.search(r"<thinking>", text[position:], re.IGNORECASE)
        if opening is None:
            answer_parts.append(text[position:])
            break
        start = position + opening.start()
        answer_parts.append(text[position:start])
        content_start = position + opening.end()
        closing = re.search(r"</thinking>", text[content_start:], re.IGNORECASE)
        if closing is None:
            reasoning_parts.append(text[start:])
            break
        end = content_start + closing.end()
        reasoning_parts.append(text[start:end])
        position = end
    return _sanitize_output("".join(answer_parts)), "".join(reasoning_parts)


def _stream_delta(payload):
    choices = payload.get("choices") or []
    if not choices or not isinstance(choices[0], dict):
        return "", ""
    choice = choices[0]
    delta = choice.get("delta") or choice.get("message") or {}
    if not isinstance(delta, dict):
        return "", ""
    content = delta.get("content") or ""
    reasoning = (delta.get("reasoning_content") or delta.get("reasoning")
                 or delta.get("thinking") or "")
    return (content if isinstance(content, str) else "",
            reasoning if isinstance(reasoning, str) else "")


def chat(base_url, prompt, temperature, max_tokens, timeout, on_token=None,
         should_skip=None, should_abort=None):
    body = json.dumps({
        "model": "local",  # llama-server ignores this; it serves one model
        "messages": [{"role": "user", "content": prompt}],
        "temperature": temperature,
        "max_tokens": max_tokens,
        "stream": True,
    }).encode()
    req = urllib.request.Request(
        base_url.rstrip("/") + "/v1/chat/completions",
        data=body,
        headers={"Content-Type": "application/json"},
    )
    content_parts = []
    reasoning_parts = []
    response_lines = []
    completion_metadata = {}
    usage = {}
    loop_buffers = {"content": "", "reasoning": ""}
    loop_totals = {"content": 0, "reasoning": 0}
    loop_next = {"content": LOOP_CHECK_INTERVAL,
                 "reasoning": LOOP_CHECK_INTERVAL}

    def track_for_loops(field, chunk):
        if not chunk:
            return
        buffer = loop_buffers[field] + chunk
        loop_buffers[field] = buffer[-LOOP_BUFFER_LIMIT:]
        loop_totals[field] += len(chunk)
        if loop_totals[field] < loop_next[field]:
            return
        loop_next[field] = loop_totals[field] + LOOP_CHECK_INTERVAL
        if _detect_repetition_loop(buffer):
            parts = reasoning_parts if field == "reasoning" else content_parts
            raise _LoopDetected("".join(parts))

    def consume(payload):
        if isinstance(payload.get("usage"), dict):
            usage.update(payload["usage"])
        content, reasoning = _stream_delta(payload)
        if content:
            content_parts.append(content)
        if reasoning:
            reasoning_parts.append(reasoning)
        choices = payload.get("choices") or []
        if choices and isinstance(choices[0], dict):
            completion_metadata.update(choices[0])
        if on_token and (content or reasoning):
            on_token({"content": content, "reasoning": reasoning})
        track_for_loops("content", content)
        track_for_loops("reasoning", reasoning)

    def should_cancel():
        return bool((should_skip and should_skip())
                    or (should_abort and should_abort()))

    with _urlopen_cancellable(
            req, timeout, should_cancel if should_skip or should_abort else None
    ) as resp:
        if not (should_skip or should_abort):
            response_iter = iter(resp.readline, b"")
        else:
            lines = queue.Queue()
            sock = getattr(getattr(getattr(resp, "fp", None), "raw", None),
                           "_sock", None)

            def read_response():
                try:
                    for response_line in iter(resp.readline, b""):
                        lines.put((response_line, None))
                    lines.put((b"", None))
                except Exception as exc:
                    lines.put((None, exc))

            reader = threading.Thread(target=read_response, daemon=True)
            reader.start()

            def interrupt_response():
                if sock is not None:
                    try:
                        sock.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
                    sock.close()

            def cancellable_lines():
                try:
                    while True:
                        if should_cancel():
                            interrupt_response()
                            raise _SkipRequested
                        try:
                            response_line, error = lines.get(timeout=0.2)
                        except queue.Empty:
                            continue
                        if error is not None:
                            raise error
                        if not response_line:
                            return
                        yield response_line
                finally:
                    if reader.is_alive():
                        interrupt_response()
                    reader.join(timeout=1)

            response_iter = cancellable_lines()

        for line in response_iter:
            if isinstance(line, bytes):
                line = line.decode("utf-8", "replace")
            stripped = line.strip()
            if not stripped:
                continue
            if stripped.startswith("data:"):
                data = stripped[5:].strip()
                if data == "[DONE]":
                    break
                try:
                    consume(json.loads(data))
                except json.JSONDecodeError as exc:
                    raise ValueError(f"invalid streamed completion data: {exc}") from exc
            else:
                response_lines.append(line)

    if not content_parts and not reasoning_parts and response_lines:
        try:
            response = json.loads("".join(response_lines))
        except json.JSONDecodeError as exc:
            raise ValueError(f"invalid model server response: {exc}") from exc
        choices = response.get("choices") or []
        if not choices or not isinstance(choices[0], dict):
            raise ValueError("model server returned no chat completion choices")
        choice = choices[0]
        message = choice.get("message") or {}
        text = message.get("content")
        reasoning = (message.get("reasoning_content") or message.get("reasoning")
                     or message.get("thinking") or "")
        if isinstance(text, str) and text:
            content_parts.append(text)
        if isinstance(reasoning, str) and reasoning:
            reasoning_parts.append(reasoning)
        completion_metadata = choice
        if on_token and (text or reasoning):
            on_token({
                "content": text if isinstance(text, str) else "",
                "reasoning": reasoning if isinstance(reasoning, str) else "",
            })
        usage.update(response.get("usage") or {})

    text = "".join(content_parts)
    if not isinstance(text, str) or not text.strip():
        details = []
        if completion_metadata.get("finish_reason"):
            details.append(f"finish_reason={completion_metadata['finish_reason']}")
        if usage.get("completion_tokens") is not None:
            details.append(f"completion_tokens={usage['completion_tokens']}")
        detail_text = f" ({', '.join(details)})" if details else ""
        raise ValueError("model server returned no final answer text" + detail_text)
    if _detect_repetition_loop(text):
        raise _LoopDetected(text)
    # Drop reasoning blocks from "thinking" models (e.g., Qwen3, DeepSeek-R1)
    return _sanitize_output(text)


# --------------------------------------------------------------------------
# Shared benchmark core
# --------------------------------------------------------------------------

def run_benchmark(url, name, runs, temperature, max_tokens, timeout,
                  out_path, note="", on_result=None, task_id=None,
                  task_ids=None, on_token=None, should_skip=None,
                  should_abort=None):
    """Run tasks `runs` times, append rows to out_path (JSONL).

    If ``task_ids`` or ``task_id`` is given, only those tasks are run;
    otherwise every task in ``TASKS`` is run.

    on_result(task_id, run_index, passed, reason) is called after each
    task-run so callers can print progress or update UI state.
    Each row records ``elapsed`` — the wall-clock seconds spent on that
    single task run (chat request plus checker).
    Returns the batch id.
    """
    if should_skip is None:
        should_skip = lambda: False
    abort_callback_provided = should_abort is not None
    if should_abort is None:
        should_abort = lambda: False

    selected_ids = task_ids if task_ids is not None else ([task_id] if task_id else None)
    tasks = ([t for t in TASKS if t["id"] in selected_ids]
             if selected_ids is not None else TASKS)
    found_ids = {t["id"] for t in tasks}
    unknown_ids = set(selected_ids or ()) - {t["id"] for t in TASKS}
    if unknown_ids:
        raise ValueError(f"unknown task id(s): {', '.join(sorted(unknown_ids))}")
    if selected_ids is not None and not tasks:
        raise ValueError("at least one task must be selected")
    if selected_ids is not None and found_ids != set(selected_ids):
        raise ValueError("invalid task selection")
    batch = int(time.time())
    with open(out_path, "a") as out:
        for task in tasks:
            for run in range(runs):
                if should_abort():
                    return batch
                started = time.perf_counter()
                skip_requested = {"value": False}
                reasoning_parts = []
                captured_content = {"parts": []}
                item_results = []
                partial_grade = None
                weather_context = None
                weather_observation = None
                weather_follow_up_answer = None

                def skip_requested_now():
                    if not skip_requested["value"]:
                        skip_requested["value"] = bool(should_skip())
                    return skip_requested["value"]

                def capture_token(chunk, task_id=task["id"], current_run=run):
                    content = chunk.get("content") if isinstance(chunk, dict) else ""
                    if isinstance(content, str) and content:
                        captured_content["parts"].append(content)
                    reasoning = chunk.get("reasoning") if isinstance(chunk, dict) else ""
                    if isinstance(reasoning, str) and reasoning:
                        reasoning_parts.append(reasoning)
                    if on_token:
                        on_token(task_id, current_run, chunk)

                prompt_for_run = task.get("prompt_for_run")
                prompt = prompt_for_run(run) if prompt_for_run else task["prompt"]
                check_for_run = task.get("check_for_run")
                explain_for_run = task.get("explain_for_run")
                items_for_run = task.get("items_for_run")
                items = items_for_run(run) if items_for_run else None
                item_prompts = (
                    [{"label": item.label, "prompt": item.prompt} for item in items]
                    if items is not None else None
                )
                if on_token:
                    on_token(task["id"], run, {"start": True, "prompt": prompt})
                try:
                    status = "run"
                    chat_kwargs = {"on_token": capture_token}
                    if abort_callback_provided:
                        chat_kwargs["should_abort"] = should_abort
                    if items is not None:
                        for index, item in enumerate(items, 1):
                            if should_abort():
                                return batch
                            if skip_requested_now():
                                raise _SkipRequested
                            if on_token:
                                on_token(task["id"], run, {
                                    "start": True,
                                    "phase": f"file {index}/{len(items)}: {item.label}",
                                    "prompt": item.prompt,
                                })
                            captured_content["parts"] = []
                            try:
                                item_output = chat(
                                    url, item.prompt, temperature, max_tokens, timeout,
                                    should_skip=skip_requested_now, **chat_kwargs)
                            except _LoopDetected as exc:
                                item_output = exc.output or "[repetition loop detected]"
                                item_passed = False
                                item_reason = "FAIL: repetition loop detected"
                            except _SkipRequested:
                                item_output, captured_reasoning = _split_partial_output(
                                    "".join(captured_content["parts"])
                                )
                                if captured_reasoning:
                                    reasoning_parts.append(captured_reasoning)
                                item_passed, item_reason = item.status(item_output)
                                item_results.append((
                                    item.label, item_output, item_passed, item_reason
                                ))
                                raise
                            else:
                                item_passed, item_reason = item.status(item_output)
                            item_results.append((item.label, item_output,
                                                 item_passed, item_reason))
                            if skip_requested_now():
                                raise _SkipRequested
                        output = task["render_output"](item_results)
                        passed, reason = task["aggregate"](item_results)
                    else:
                        captured_content["parts"] = []
                        output = chat(url, prompt, temperature,
                                      max_tokens, timeout,
                                      should_skip=skip_requested_now,
                                      **chat_kwargs)
                    if items is None and skip_requested_now():
                        raise _SkipRequested
                    if items is None and task["id"] == weather.ID:
                        tool_request = weather.parse_tool_request(output)
                        if tool_request is None:
                            passed = False
                            reason = (
                                "FAIL: no supported web_fetch request was "
                                "returned; the live weather tool was not run"
                            )
                        else:
                            try:
                                observation = weather.execute_tool_request(
                                    tool_request, timeout=min(timeout, 20))
                            except Exception as exc:
                                output = (
                                    "Weather tool request:\n"
                                    + json.dumps(tool_request, indent=2)
                                    + "\n\nWeather tool error:\n"
                                    + str(exc)
                                )
                                passed = False
                                reason = "FAIL: weather tool could not be executed: " + str(exc)
                            else:
                                weather_observation = observation
                                weather_context = (
                                    "Weather tool request:\n"
                                    + json.dumps(tool_request, indent=2)
                                    + "\n\nWeather tool result:\n"
                                    + json.dumps(observation, indent=2)
                                    + "\n\nFinal answer:\n"
                                )
                                output = weather_context
                                captured_content["parts"] = []
                                if skip_requested_now():
                                    raise _SkipRequested
                                weather_follow_up_prompt = weather.follow_up_prompt(
                                    observation
                                )
                                if on_token:
                                    on_token(task["id"], run, {
                                        "start": True,
                                        "phase": "final answer after web_fetch",
                                        "prompt": weather_follow_up_prompt,
                                    })
                                    on_token(task["id"], run, {
                                        "content": "Executed web_fetch. "
                                        f"Observed temperature: {observation['temperature_c']}°C\n",
                                        "reasoning": "",
                                    })
                                captured_content["parts"] = []
                                answer_kwargs = {"on_token": capture_token}
                                if abort_callback_provided:
                                    answer_kwargs["should_abort"] = should_abort
                                weather_follow_up_answer = chat(
                                    url, weather_follow_up_prompt,
                                    temperature, max_tokens, timeout,
                                    should_skip=skip_requested_now,
                                    **answer_kwargs)
                                output = weather_context + weather_follow_up_answer
                                passed, reason = weather._weather_status(
                                    weather_follow_up_answer,
                                    observation["temperature_c"])
                    elif items is None:
                        if check_for_run:
                            passed = bool(check_for_run(output, run))
                        else:
                            passed = bool(task["check"](output))
                        if explain_for_run:
                            reason = explain_for_run(output, run)
                        else:
                            reason = task.get("explain", lambda x: "")(output)
                    if skip_requested_now():
                        raise _SkipRequested
                except _LoopDetected as exc:
                    output = exc.output or "[repetition loop detected]"
                    passed = False
                    reason = "FAIL: repetition loop detected"
                    status = "run"
                except _SkipRequested as exc:
                    if should_abort():
                        return batch
                    if str(exc):
                        output, passed, reason, status = (
                            "", None, f"SKIP: {exc}", "skipped")
                    else:
                        output, passed, reason, status = (
                            "", None, "SKIP: skipped by user", "skipped")
                    if items is not None:
                        if item_results:
                            output = task["render_output"](item_results)
                            correct = sum(1 for item_result in item_results
                                          if item_result[2])
                            partial_reason = (
                                f"{correct}/{len(item_results)} captured texts "
                                f"fully correct; processed {len(item_results)} "
                                f"of {len(items)}"
                            )
                            last_result = item_results[-1]
                            if not last_result[2]:
                                partial_reason += (
                                    f"; latest ({last_result[0]}): {last_result[3]}"
                                )
                            partial_grade = {
                                "passed": None,
                                "reason": partial_reason,
                                "items": [
                                    {
                                        "label": item_result[0],
                                        "passed": item_result[2],
                                        "reason": item_result[3],
                                    }
                                    for item_result in item_results
                                ],
                            }
                    elif weather_context is not None:
                        if weather_follow_up_answer is None:
                            partial_answer, captured_reasoning = _split_partial_output(
                                "".join(captured_content["parts"])
                            )
                            if captured_reasoning:
                                reasoning_parts.append(captured_reasoning)
                        else:
                            partial_answer = weather_follow_up_answer
                        output = weather_context + partial_answer
                        partial_passed, partial_reason = weather._weather_status(
                            partial_answer,
                            weather_observation["temperature_c"],
                        )
                        partial_grade = {
                            "passed": partial_passed,
                            "reason": partial_reason,
                        }
                    else:
                        if not output:
                            output, captured_reasoning = _split_partial_output(
                                "".join(captured_content["parts"])
                            )
                            if captured_reasoning:
                                reasoning_parts.append(captured_reasoning)
                        if output.strip():
                            if check_for_run:
                                partial_passed = bool(check_for_run(output, run))
                            else:
                                partial_passed = bool(task["check"](output))
                            if explain_for_run:
                                partial_reason = explain_for_run(output, run)
                            else:
                                partial_reason = task.get(
                                    "explain", lambda x: ""
                                )(output)
                            partial_grade = {
                                "passed": partial_passed,
                                "reason": partial_reason,
                            }
                except Exception as e:  # server down, timeout, bad response...
                    if _is_connection_error(e):
                        # The model server is unreachable; abort the entire run
                        # instead of recording a failing row for every remaining
                        # task.
                        return batch
                    output, passed, reason = f"[ERROR] {e}", False, "FAIL: " + str(e)
                elapsed = round(time.perf_counter() - started, 3)
                row = {
                    "batch": batch, "model": name, "task": task["id"],
                    "run": run, "prompt": prompt, "passed": passed, "reason": reason,
                    "status": status,
                    "output": output, "reasoning": "".join(reasoning_parts),
                    "note": note, "temperature": temperature,
                    "elapsed": elapsed,
                }
                if item_prompts is not None:
                    row["item_prompts"] = item_prompts
                if partial_grade is not None:
                    row["partial_grade"] = partial_grade
                out.write(json.dumps(row) + "\n")
                out.flush()
                if on_result:
                    on_result(task["id"], run, passed, reason)
    return batch


# Highest number of repeats allowed for one temperature plan.
MAX_PLAN_RUNS = 50


def parse_plans(raw):
    """Validate temperature plans: ``[{"temperature": 0.6, "runs": 3}, ...]``.

    Returns a normalized list of dicts with float ``temperature`` and int
    ``runs``. Raises ValueError with a user-facing message for invalid input.
    """
    if not isinstance(raw, list) or not raw:
        raise ValueError("at least one temperature plan is required")
    plans = []
    for item in raw:
        if not isinstance(item, dict):
            raise ValueError("each temperature plan must be an object")
        try:
            temperature = float(item.get("temperature", 0.0))
            runs = int(item.get("runs", 1))
        except (TypeError, ValueError):
            raise ValueError("temperature and runs must be numbers")
        if not 0 <= temperature <= 2:
            raise ValueError("temperature must be between 0 and 2")
        if not 1 <= runs <= MAX_PLAN_RUNS:
            raise ValueError(f"runs must be between 1 and {MAX_PLAN_RUNS}")
        plans.append({"temperature": temperature, "runs": runs})
    return plans


def run_benchmark_plans(url, name, plans, max_tokens, timeout, out_path,
                        note="", task_id=None, task_ids=None, on_result=None,
                        on_plan=None, on_token=None, should_skip=None,
                        should_abort=None):
    """Execute every temperature plan in order, one model label per plan.

    Each plan runs the selected task(s) ``runs`` times at its temperature.
    Labels are made unique against the results file (and earlier plans) so a
    multi-temperature sweep does not overwrite previous results.

    on_plan(index, label, plan) is called before a plan starts so callers can
    update progress state. Returns the list of ``(label, plan)`` jobs executed.
    """
    existing = {r.get("model") for r in load_rows(out_path)}
    jobs = []
    for plan in plans:
        label = unique_model_name(name, existing)
        existing.add(label)
        jobs.append((label, plan))
    for index, (label, plan) in enumerate(jobs):
        if should_abort is not None and should_abort():
            break
        if on_plan:
            on_plan(index, label, plan)
        kwargs = {"on_result": on_result, "task_id": task_id}
        if task_ids is not None:
            kwargs["task_ids"] = task_ids
        if on_token is not None:
            kwargs["on_token"] = on_token
        if should_skip is not None:
            kwargs["should_skip"] = should_skip
        if should_abort is not None:
            kwargs["should_abort"] = should_abort
        run_benchmark(url, label, plan["runs"], plan["temperature"],
                      max_tokens, timeout, out_path,
                      note=_format_note(note, plan["temperature"]), **kwargs)
    return jobs


def load_rows(path):
    if not os.path.exists(path):
        return []
    rows = []
    with open(path) as f:
        for line in f:
            line = line.strip()
            if line:
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError:
                    pass
    return rows


def infer_model_name(base_url):
    """Try to guess the model name from llama-server /v1/models or /props."""
    base = base_url.rstrip("/")
    try:
        with urllib.request.urlopen(base + "/v1/models", timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
        for m in data.get("data", []):
            if m.get("id"):
                return m["id"]
    except Exception:
        pass
    try:
        with urllib.request.urlopen(base + "/props", timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
        for key in ("model_path", "model", "id", "name"):
            if data.get(key):
                val = str(data[key])
                return os.path.splitext(os.path.basename(val))[0] or val
    except Exception:
        pass
    return None


def _format_note(note, temperature):
    """Append temperature to the note string."""
    note = (note or "").strip()
    return f"{note} (temp={temperature})" if note else f"temp={temperature}"


def unique_model_name(name, existing):
    name = (name or "").strip()
    if not name:
        return name
    if name not in existing:
        return name
    i = 1
    while f"{name} ({i})" in existing:
        i += 1
    return f"{name} ({i})"


def delete_rows(path, filters):
    """Remove rows matching all filter criteria from the JSONL results file.

    ``filters`` is a dict whose keys correspond to row fields (e.g. ``model``,
    ``task``, ``batch``, ``run``). Only rows where every filter key matches
    are removed.

    Returns the number of rows deleted.
    """
    rows = load_rows(path)
    remaining = []
    deleted = 0
    for r in rows:
        if all(r.get(k) == v for k, v in filters.items()):
            deleted += 1
        else:
            remaining.append(r)
    if deleted:
        directory = os.path.dirname(os.path.abspath(path))
        fd, temp_path = tempfile.mkstemp(prefix=".homebench-", suffix=".tmp", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                for r in remaining:
                    f.write(json.dumps(r) + "\n")
            os.replace(temp_path, path)
        finally:
            try:
                os.remove(temp_path)
            except FileNotFoundError:
                pass
    return deleted


def delete_models(path, models):
    """Remove every row whose model label appears in ``models``.

    Returns the number of rows deleted. Raises ValueError when no valid model
    labels are supplied.
    """
    if not isinstance(models, (list, tuple)):
        models = []
    models = [m.strip() for m in models if isinstance(m, str) and m.strip()]
    if not models:
        raise ValueError("at least one model is required")
    targets = set(models)
    rows = load_rows(path)
    remaining = [r for r in rows if r.get("model") not in targets]
    deleted = len(rows) - len(remaining)
    if deleted:
        directory = os.path.dirname(os.path.abspath(path))
        fd, temp_path = tempfile.mkstemp(prefix=".homebench-", suffix=".tmp", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                for r in remaining:
                    f.write(json.dumps(r) + "\n")
            os.replace(temp_path, path)
        finally:
            try:
                os.remove(temp_path)
            except FileNotFoundError:
                pass
    return deleted


def rename_model(path, old_name, new_name):
    """Rename old_name to new_name in every row of the JSONL results file.

    Returns the final (possibly auto-incremented) name written to the rows.
    """
    old_name = (old_name or "").strip()
    new_name = (new_name or "").strip()
    if not old_name or not new_name:
        raise ValueError("old and new model name are required")
    rows = load_rows(path)
    if not any(r.get("model") == old_name for r in rows):
        raise KeyError(f"model {old_name!r} not found")
    existing = {r.get("model") for r in rows if r.get("model") != old_name}
    final = unique_model_name(new_name, existing)
    for r in rows:
        if r.get("model") == old_name:
            r["model"] = final
    directory = os.path.dirname(os.path.abspath(path))
    fd, temp_path = tempfile.mkstemp(prefix=".homebench-", suffix=".tmp",
                                     dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(r) + "\n")
        os.replace(temp_path, path)
    finally:
        try:
            os.remove(temp_path)
        except FileNotFoundError:
            pass
    return final


# --------------------------------------------------------------------------
# Web UI state + endpoints
# --------------------------------------------------------------------------

WEB_OUT = "results.jsonl"
lock = threading.Lock()
state = {"running": False, "model": "", "done": 0, "total": 0, "log": [],
         "error": None, "plan": 0, "plans": 0, "stream_task": "",
         "stream_run": 0, "stream_phase": "", "stream_prompt": "",
         "stream_output": "",
         "stream_reasoning": "", "skip": False, "tasks": [], "temperature": None,
         "abort": False}


def latest_rows():
    """Return all saved result rows for the web UI."""
    return load_rows(WEB_OUT)


class Handler(BaseHTTPRequestHandler):
    # def log_message(self, *args):  # keep the terminal quiet
    #     pass

    def send(self, payload, code=200, ctype="application/json"):
        if isinstance(payload, str):
            data = payload.encode()
        elif isinstance(payload, bytes):
            data = payload
        else:
            data = json.dumps(payload).encode()
        try:
            self.send_response(code)
            self.send_header("Content-Type", ctype + "; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except ConnectionError:
            pass

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)

        if path == "/":
            self.send(PAGE, ctype="text/html")
            return
        if path == "/style.css":
            css_path = Path(__file__).with_name("static") / "style.css"
            self.send(css_path.read_text(encoding="utf-8"), ctype="text/css")
            return
        if path in ("/favicon.ico", "/static/favicon.ico"):
            favicon_path = Path(__file__).with_name("static") / "favicon.ico"
            favicon_data = favicon_path.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "image/vnd.microsoft.icon")
            self.send_header("Content-Length", str(len(favicon_data)))
            self.end_headers()
            self.wfile.write(favicon_data)
            return
        if path == "/api/tasks":
            self.send([{"id": t["id"], "prompt": t["prompt"]} for t in TASKS])
            return
        if path == "/api/status":
            with lock:
                self.send(dict(state))
            return
        if path == "/api/results":
            self.send(latest_rows())
            return
        if path == "/api/detect_model":
            url = (query.get("url") or [""])[0]
            if not url:
                self.send({"error": "no url"}, code=400)
                return
            try:
                name = infer_model_name(url)
                if name:
                    self.send({"name": name})
                else:
                    self.send({"error": "could not infer model name"}, code=400)
            except Exception as e:
                self.send({"error": str(e)}, code=400)
            return
        if path == "/api/export":
            try:
                with open(WEB_OUT, "rb") as f:
                    data = f.read()
            except FileNotFoundError:
                data = b""
            self.send(data, ctype="application/jsonl")
            return
        self.send({"error": "not found"}, code=404)

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        length = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(length) or b"{}")

        if path == "/api/run":
            name = (body.get("name") or "").strip()
            url = (body.get("url") or "").strip()
            max_tokens = int(body.get("max_tokens", 16384))
            note = body.get("note", "")
            task_id = (body.get("task") or "").strip() or None
            known_task_ids = {t["id"] for t in TASKS}
            if "tasks" in body:
                raw_task_ids = body["tasks"]
                if (not isinstance(raw_task_ids, list)
                        or not raw_task_ids
                        or any(not isinstance(task, str) for task in raw_task_ids)):
                    self.send({"error": "tasks must be a non-empty list of task ids"}, code=400)
                    return
                unknown_ids = set(raw_task_ids) - known_task_ids
                if unknown_ids:
                    self.send({"error": f"unknown task id(s): {', '.join(sorted(unknown_ids))}"}, code=400)
                    return
                if len(set(raw_task_ids)) != len(raw_task_ids):
                    self.send({"error": "tasks must not contain duplicates"}, code=400)
                    return
                task_ids = [t["id"] for t in TASKS if t["id"] in raw_task_ids]
                task_id = None
            elif task_id and task_id not in known_task_ids:
                self.send({"error": f"unknown task id: {task_id!r}"}, code=400)
                return
            else:
                task_ids = [task_id] if task_id else [t["id"] for t in TASKS]
            # New multi-temperature requests send "plans"; the legacy single
            # temperature/runs fields are still accepted for API clients.
            raw_plans = body.get("plans")
            if raw_plans is None:
                raw_plans = [{
                    "temperature": body.get("temperature", 0.0),
                    "runs": body.get("runs", 1),
                }]
            try:
                plans = parse_plans(raw_plans)
            except ValueError as e:
                self.send({"error": str(e)}, code=400)
                return
            if not name:
                name = infer_model_name(url) or "model"
            with lock:
                if state["running"]:
                    self.send({"error": "a benchmark is already running"}, code=409)
                    return
                existing = {r["model"] for r in load_rows(WEB_OUT)}
                name = unique_model_name(name, existing)
                total_runs = sum(p["runs"] for p in plans) * len(task_ids)
                state.update({"running": True, "model": name, "done": 0,
                              "total": total_runs, "log": [], "error": None,
                              "plan": 1, "plans": len(plans),
                              "stream_task": "", "stream_run": 0,
                              "stream_phase": "", "stream_prompt": "",
                              "stream_output": "",
                              "stream_reasoning": "",
                              "tasks": list(task_ids),
                              "temperature": None, "abort": False})
                state["skip"] = False

                def should_skip():
                    with lock:
                        if state["abort"]:
                            return True
                        if state["skip"]:
                            state["skip"] = False
                            return True
                        return False

                def should_abort():
                    with lock:
                        return bool(state["abort"])

            def on_result(task_id, run, passed, reason):
                with lock:
                    state["done"] += 1
                    if passed is None:
                        state["log"].append(f"{task_id} run {run + 1}: SKIPPED")
                    else:
                        state["log"].append(
                            f"{task_id} run {run + 1}: {'PASS' if passed else 'FAIL'}")

            def on_plan(index, label, plan):
                with lock:
                    state["model"] = label
                    state["plan"] = index + 1
                    state["temperature"] = plan["temperature"]
                    state["log"].append(
                        f"queued {label} @ temp {plan['temperature']} × "
                        f"{plan['runs']} run(s)")

            def on_token(task_id, run, chunk):
                with lock:
                    if chunk.get("start"):
                        state["stream_task"] = task_id
                        state["stream_run"] = run + 1
                        state["stream_phase"] = chunk.get("phase", "starting")
                        state["stream_prompt"] = chunk.get("prompt", "")
                        state["stream_output"] = ""
                        state["stream_reasoning"] = ""
                        return
                    reasoning = chunk.get("reasoning", "")
                    if reasoning:
                        state["stream_reasoning"] = (
                            state["stream_reasoning"] + reasoning
                        )[-STREAM_PREVIEW_LIMIT:]
                        state["stream_phase"] = "reasoning"
                    content = chunk.get("content", "")
                    if content:
                        state["stream_output"] = (
                            state["stream_output"] + content
                        )[-STREAM_PREVIEW_LIMIT:]
                        state["stream_phase"] = "generating answer"

            def work():
                try:
                    run_benchmark_plans(url, name, plans, max_tokens, CHAT_TIMEOUT,
                                        WEB_OUT, note=note, task_ids=task_ids,
                                        on_result=on_result, on_plan=on_plan,
                                        on_token=on_token, should_skip=should_skip,
                                        should_abort=should_abort)
                finally:
                    with lock:
                        if state["abort"]:
                            state["log"].append("run aborted by user")
                        state["running"] = False
                        state["abort"] = False

            threading.Thread(target=work, daemon=True).start()
            self.send({"ok": True, "queued": len(plans), "total": total_runs})
            return
        if path == "/api/clear":
            if not confirm_clear():
                self.send({"error": "cancelled"}, code=400)
                return
            try:
                os.remove(WEB_OUT)
            except FileNotFoundError:
                pass
            with lock:
                state.update({"running": False, "model": "", "done": 0,
                              "total": 0, "log": [], "error": None,
                              "plan": 0, "plans": 0})
            self.send({"ok": True})
            return
        if path == "/api/rename_model":
            old_name = body.get("old_name") or ""
            new_name = body.get("new_name") or ""
            with lock:
                if state["running"]:
                    self.send({"error": "cannot rename a model while a benchmark is running"},
                              code=409)
                    return
                try:
                    final = rename_model(WEB_OUT, old_name, new_name)
                except (ValueError, KeyError) as e:
                    self.send({"error": str(e)}, code=400)
                    return
            self.send({"ok": True, "name": final})
            return
        if path == "/api/delete_rows":
            with lock:
                if state["running"]:
                    self.send({"error": "cannot delete rows while a benchmark is running"},
                              code=409)
                    return
                if "models" in body:
                    raw_models = body["models"]
                    if (not isinstance(raw_models, list)
                            or not raw_models
                            or any(not isinstance(m, str) or not m.strip()
                                   for m in raw_models)
                            or len(set(raw_models)) != len(raw_models)):
                        self.send({"error": "models must be a non-empty list of model labels"},
                                  code=400)
                        return
                    deleted = delete_models(WEB_OUT, raw_models)
                else:
                    filters = {k: v for k, v in body.items() if k in ("model", "task", "batch", "run")}
                    if not filters:
                        self.send({"error": "at least one of model, task, batch, run is required"}, code=400)
                        return
                    deleted = delete_rows(WEB_OUT, filters)
            self.send({"ok": True, "deleted": deleted})
            return
        if path == "/api/skip":
            with lock:
                if not state["running"]:
                    self.send({"error": "no benchmark is running"}, code=409)
                    return
                state["skip"] = True
            self.send({"ok": True})
            return
        if path == "/api/abort":
            with lock:
                if not state["running"]:
                    self.send({"error": "no benchmark is running"}, code=409)
                    return
                state["abort"] = True
            self.send({"ok": True})
            return
        self.send({"error": "not found"}, code=404)


PAGE_PATH = Path(__file__).with_name("static") / "index.html"
PAGE = PAGE_PATH.read_text(encoding="utf-8")


def confirm_clear():
    """No-op in headless; the web UI confirms via browser dialog before calling /api/clear."""
    return True


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(
        description="LLM benchmark for llama-server — opens a web UI at http://localhost:8000")
    ap.add_argument("--port", type=int, default=8000,
                    help="web UI port (default 8000)")
    ap.add_argument("--timeout", type=int, default=None,
                    help="LLM chat timeout in seconds "
                         "(default: HOMEBENCH_CHAT_TIMEOUT or 600)")
    args = ap.parse_args()
    if args.timeout is not None:
        global CHAT_TIMEOUT
        CHAT_TIMEOUT = args.timeout

    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    print(f"Open http://localhost:{args.port}  (Ctrl+C to stop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()