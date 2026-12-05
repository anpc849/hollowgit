"""Regression coverage for Mentor Guide source selection and practice generation."""

import json
import subprocess
import sys
import threading
from pathlib import Path
from unittest import mock

import pytest

from hollowgit.client import session as client
from hollowgit.client.practice import create_session_practice
from hollowgit.core.classify import SOURCE_EXT
from hollowgit.core.practice import PRACTICE_FORMATS, practice_path
from hollowgit.server.app import ServerConfig, create_http_server
from hollowgit.server.llm_teaching import OpenAICompatibleEnricher, has_mentor_guide, resolve_llm_config
from hollowgit.server.practice import generate_practice


def _task(task_id="task", start=1, end=4):
    return {"id": task_id, "target": {"files": [{
        "path": "ball.py", "source_ref": {"start_line": start, "end_line": end},
    }]}}


def _reply(item):
    return {
        "id": item["id"],
        "goal": "Explore the ball.",
        "walkthrough": [{
            "start_line": item["start_line"], "end_line": item["end_line"],
            "text": "Look at the coordinates.", "path": item["path"],
        }],
    }


def test_context_error_splits_only_at_the_provider_and_keeps_all_lines():
    chat = OpenAICompatibleEnricher.from_config(resolve_llm_config(provider="codex"))
    calls = []

    def reply(_system, user):
        items = json.loads(user)["tasks"]
        calls.append([(item["id"], item["start_line"], item["end_line"]) for item in items])
        if len(items) > 1 or items[0]["end_line"] - items[0]["start_line"] > 1:
            raise ValueError("context_length_exceeded")
        return json.dumps({"tasks": [_reply(items[0])]}), 1, 1

    source = "\n".join(f"x = {line} # " + "x" * 80 for line in range(1, 431))
    with mock.patch.object(chat, "_call_chat", side_effect=reply):
        updates, stats = chat.enrich_task_batch(
            [_task("late", 421, 424), _task("next", 425, 426)],
            excerpts={"ball.py": source},
        )

    assert calls == [
        [("late", 421, 424), ("next", 425, 426)],
        [("late", 421, 424)], [("late", 421, 422)], [("late", 423, 424)],
        [("next", 425, 426)],
    ]
    assert stats.calls == len(calls)
    assert [(w["start_line"], w["end_line"]) for w in updates["late"]["teaching"]["walkthrough"]] == [
        (421, 422), (423, 424),
    ]


def test_goal_only_results_stay_pending_and_get_one_repair():
    chat = OpenAICompatibleEnricher.from_config(resolve_llm_config(provider="codex"))

    def goal_only(_system, user):
        return json.dumps({"tasks": [{"id": item["id"], "goal": "A goal only."}
                                     for item in json.loads(user)["tasks"]]}), 1, 1

    with mock.patch.object(chat, "_call_chat", side_effect=goal_only) as provider:
        updates, stats = chat.enrich_task_batch([_task("first"), _task("second")])
    assert updates == {}
    assert stats.status == "degraded"
    assert stats.calls == 2
    repair = json.loads(provider.call_args.args[1])["repair"]
    assert "walkthrough" in repair
    assert "senior_tradeoffs" not in repair
    assert not has_mentor_guide({"teaching_enriched": True, "teaching": {"goal": "Legacy partial guide."}})


@pytest.mark.parametrize("include_excerpts", [False, True])
def test_rolling_enrichment_preserves_latest_session_and_respects_excerpt_setting(tmp_path, include_excerpts):
    props = {"workspace_dir": str(tmp_path), "clone_dir": "unused", "include_excerpts": include_excerpts}
    task = _task()
    plan = {"tasks": [task], "plan_id": "p", "repo": {}}
    props["plan_id"] = plan["plan_id"]
    current = {**props, "completed_task_ids": ["task"]}
    raw = b"z" * 40_000
    with (
        mock.patch.object(client, "load_session_bundle", side_effect=[(props, plan, {}), (current, plan, {})]),
        mock.patch.object(client, "get_roadmap_state", return_value={}),
        mock.patch.object(client, "_load_target_blobs", return_value={"ball.py": raw}) as load,
        mock.patch.object(client, "_request_enrich_batch", return_value={"updates": {
            "task": {"teaching": {"walkthrough": [{"start_line": 1, "end_line": 4, "text": "Walk through the task."}]}},
        }}) as sent,
        mock.patch.object(client, "save_session_bundle") as save_session,
    ):
        result = client.enrich_next_session_window(str(tmp_path), start_task_id="task")
    assert result["enriched_count"] == 1
    assert sent.call_args.args[1]["excerpts"] == ({"ball.py": raw.decode()} if include_excerpts else {})
    assert load.called is include_excerpts
    save_session.assert_not_called()


@pytest.mark.parametrize("suffix,language", sorted(SOURCE_EXT.items()))
def test_practice_generator_accepts_each_supported_source_format(suffix, language):
    source = "demo/source" + suffix
    destination = Path(practice_path(source, language))
    reference = "../../../" + source
    if destination.suffix == ".html":
        output = f'<!doctype html><html><body><a href="{reference}">Open source</a></body></html>'
    elif language == "python":
        output = f'SOURCE = "{reference}"\nassert SOURCE'
    elif language in {"c", "cpp"}:
        output = f'// Compile against {reference}\nint main(void) {{ return 0; }}'
    elif language in {"jsx", "tsx"}:
        output = f'import Example from "{reference}";\nexport const sample = <Example />;'
    else:
        output = f'import {{ demo }} from "{reference}";\nconsole.log(demo);'

    enricher = mock.Mock(configured=True)
    enricher._call_chat.return_value = (json.dumps({"content": output}), 1, 1)
    code, body = generate_practice(enricher, {
        "language": language, "path": source, "artifact_suffix": destination.suffix,
        "source_import": reference, "source": "source body", "language_llm": "vi",
    })
    assert destination.suffix in PRACTICE_FORMATS[language]
    assert code == 200 and body["content"].strip() == output
    assert enricher._call_chat.call_count == 1


BALL = """from turtle import Turtle

class Ball(Turtle):
    def __init__(self):
        super().__init__()
        self.x_step = 10
        self.y_step = 10
        self.delay = 0.1

    def move(self):
        self.goto(self.xcor() + self.x_step, self.ycor() + self.y_step)

    def bounce_y(self):
        self.y_step *= -1

    def bounce_x(self):
        self.x_step *= -1
        self.delay *= 0.9

    def reset(self):
        self.goto(0, 0)
        self.delay = 0.1
        self.bounce_x()
"""

BALL_EXERCISE = """from pathlib import Path
import runpy
import sys
import types
from math import isclose

class Turtle:
    pos = (0, 0)

    def goto(self, x, y):
        self.pos = (x, y)

    def xcor(self):
        return self.pos[0]

    def ycor(self):
        return self.pos[1]

sys.modules["turtle"] = types.SimpleNamespace(Turtle=Turtle)
source = Path(__file__).parent / "../../ball.py"
ball = runpy.run_path(str(source))["Ball"]()
ball.move()
assert ball.pos == (10, 10)
ball.bounce_y()
ball.move()
assert ball.pos == (20, 0)
ball.bounce_x()
assert ball.x_step == -10 and isclose(ball.delay, 0.09)
ball.reset()
assert ball.pos == (0, 0) and ball.x_step == 10 and isclose(ball.delay, 0.09)
"""


def test_completed_pong_practice_runs_headless_and_keeps_learner_edits(tmp_path, monkeypatch):
    source = tmp_path / "ball.py"
    source.write_text(BALL, encoding="utf-8")
    task = _task()
    task.update(order=1, title="Ball", kind="file-group", phase={}, **{"pass": {"tier": "task", "checks": []}})
    task["target"]["files"][0]["mode"] = "create"
    session = {"workspace_dir": str(tmp_path), "clone_dir": "unused", "completed_task_ids": [], "language_llm": "vi"}
    manifest = {"files": [{"path": "ball.py", "language": "python", "class": "source"}]}
    service = mock.Mock()
    service.create_practice.side_effect = lambda payload: generate_practice(enricher, payload)
    enricher = mock.Mock(configured=True)
    enricher._call_chat.return_value = json.dumps({"content": BALL_EXERCISE}), 1, 1
    monkeypatch.setattr("hollowgit.client.practice.load_session_bundle", lambda _: (session, {"tasks": [task]}, manifest))
    monkeypatch.setattr("hollowgit.client.practice._open_local_aicore_service", lambda **_: service)
    monkeypatch.setattr("hollowgit.client.practice._load_target_blobs", lambda *_: {"ball.py": BALL.encode()})

    assert create_session_practice(str(tmp_path), "ball.py")["skipped"]
    session["completed_task_ids"].append("task")
    assert create_session_practice(str(tmp_path), "ball.py", include_excerpts=False)["skipped"]
    result = create_session_practice(str(tmp_path), "ball.py")
    assert result == {"ok": True, "path": ".hollowgit/practice/ball_playground.py", "created": True}
    script = tmp_path / result["path"]
    subprocess.run([sys.executable, str(script)], check=True, timeout=10)
    script.write_text("# learner changes\n", encoding="utf-8")
    assert not create_session_practice(str(tmp_path), "ball.py")["created"]
    assert script.read_text(encoding="utf-8") == "# learner changes\n"
    assert source.read_text(encoding="utf-8") == BALL
    assert enricher._call_chat.call_count == 1


def test_self_hosted_provider_returns_practice_without_writing_a_file(tmp_path, monkeypatch):
    server, service = create_http_server(ServerConfig(
        host="127.0.0.1", port=0, cache_path=str(tmp_path / "cache.sqlite3"), openrouter_api_key="test",
    ))
    output = '<!doctype html><html><head><link rel="stylesheet" href="../../base.css"></head><body>Practice</body></html>'
    reply = mock.Mock(return_value=(json.dumps({"content": output}), 1, 1))
    monkeypatch.setattr(service.enricher, "_call_chat", reply)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        result = client._post_gzip_json(f"http://127.0.0.1:{server.server_address[1]}/v1/practice", {
            "language": "css", "path": "base.css", "artifact_suffix": ".html",
            "source_import": "../../base.css", "source": "body { color: blue; }",
        })
        assert result["content"].strip() == output
        assert reply.call_count == 1
        assert not list(tmp_path.rglob("*.html"))
    finally:
        server.shutdown()
        worker.join()
        server.server_close()
        service.close()
