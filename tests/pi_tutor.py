"""End-to-end acceptance tests for Pi-driven study tutor migration.

Uses only local deterministic HTTP model fixtures (no paid API calls).
Covers:
1. Normal lesson Q&A proven to execute through @earendil-works/pi-agent-core
2. Multi-turn tool Q&A (search_course -> read_lesson -> answer), sources, history, call counts
3. Current-lesson video vision (JPEG bytes + subtitle + vision route)
4. Cross-lesson vision (all tool results before follow-up image, title + timestamp preserved)
   and cross-course isolation (no text or image leaked from another course)
5. Error handling: missing image, text-only vision connection, >6 tools/round, >4 rounds,
   timeout + child process cleanup, cancel + child process cleanup, no silent fallback,
   and manual legacy engine opt-in
6. Portable desktop distribution without pre-installed Node (stripped PATH)
"""
import argparse
import base64
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import tempfile
import threading
import time
import uuid
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1]


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def list_pi_worker_pids() -> list[int]:
    if os.name != "nt":
        return []
    ps = (
        "Get-CimInstance Win32_Process -Filter \"Name='node.exe'\" "
        "| Where-Object { $_.CommandLine -like '*worker.mjs*' } "
        "| Select-Object -ExpandProperty ProcessId"
    )
    res = subprocess.run(
        ["powershell", "-NoProfile", "-Command", ps],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
    )
    pids = []
    for line in res.stdout.splitlines():
        line = line.strip()
        if line.isdigit():
            pids.append(int(line))
    return pids


class PiFixtureServer:
    def __init__(self):
        self.calls: list[dict] = []
        self.mode = "normal"
        self.target_lesson_id = ""
        self.other_course_lesson_id = ""
        self.expected_a = b""
        self.expected_b = b""
        self.block_event = threading.Event()
        self.request_started = threading.Event()
        self.errors: list[str] = []

        fixture = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, code: int, payload: dict):
                raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                try:
                    self.send_response(code)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
                    pass

            def do_POST(self):
                try:
                    body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                    fixture.calls.append(body)
                    messages = body["messages"]
                    mode = fixture.mode

                    if mode == "normal":
                        assert body["model"] == "chat-fixture"
                        self.reply(
                            200,
                            {
                                "choices": [
                                    {
                                        "finish_reason": "stop",
                                        "message": {
                                            "role": "assistant",
                                            "content": "普通章节回答：梯度下降沿着负梯度方向更新参数。",
                                        },
                                    }
                                ]
                            },
                        )
                        return

                    if mode == "multi_tool":
                        tool_msgs = [m for m in messages if m["role"] == "tool"]
                        if len(tool_msgs) == 0:
                            self.reply(
                                200,
                                {
                                    "choices": [
                                        {
                                            "finish_reason": "tool_calls",
                                            "message": {
                                                "role": "assistant",
                                                "content": None,
                                                "tool_calls": [
                                                    {
                                                        "id": "call-search-1",
                                                        "type": "function",
                                                        "function": {
                                                            "name": "search_course",
                                                            "arguments": json.dumps(
                                                                {"query": "反向传播链式法则"},
                                                                ensure_ascii=False,
                                                            ),
                                                        },
                                                    }
                                                ],
                                            },
                                        }
                                    ]
                                },
                            )
                            return
                        if len(tool_msgs) == 1:
                            search_out = json.loads(tool_msgs[0]["content"])
                            hit_id = search_out["matches"][0]["lesson_id"]
                            self.reply(
                                200,
                                {
                                    "choices": [
                                        {
                                            "finish_reason": "tool_calls",
                                            "message": {
                                                "role": "assistant",
                                                "content": None,
                                                "tool_calls": [
                                                    {
                                                        "id": "call-read-2",
                                                        "type": "function",
                                                        "function": {
                                                            "name": "read_lesson",
                                                            "arguments": json.dumps(
                                                                {"lesson_id": hit_id},
                                                                ensure_ascii=False,
                                                            ),
                                                        },
                                                    }
                                                ],
                                            },
                                        }
                                    ]
                                },
                            )
                            return
                        read_out = json.loads(tool_msgs[1]["content"])
                        assert "反向传播链式法则" in read_out["content"]
                        self.reply(
                            200,
                            {
                                "choices": [
                                    {
                                        "finish_reason": "stop",
                                        "message": {
                                            "role": "assistant",
                                            "content": f"根据《{read_out['title']}》，反向传播链式法则用于逐层求梯度。",
                                        },
                                    }
                                ]
                            },
                        )
                        return

                    if mode == "vision_cross_lesson":
                        assert body["model"] == "vision-fixture"
                        tool_msgs = [m for m in messages if m["role"] == "tool"]
                        if len(tool_msgs) == 0:
                            user_img_msg = next(
                                m
                                for m in messages
                                if m["role"] == "user" and isinstance(m["content"], list)
                            )
                            assert "当前节点字幕内容" in user_img_msg["content"][0]["text"]
                            assert any(
                                p.get("type") == "text" and "00:01" in p.get("text", "")
                                for p in user_img_msg["content"]
                            )
                            img_part = next(
                                p for p in user_img_msg["content"] if p.get("type") == "image_url"
                            )
                            raw_a = base64.b64decode(img_part["image_url"]["url"].split(",", 1)[1])
                            assert raw_a == fixture.expected_a
                            self.reply(
                                200,
                                {
                                    "choices": [
                                        {
                                            "finish_reason": "tool_calls",
                                            "message": {
                                                "role": "assistant",
                                                "content": None,
                                                "tool_calls": [
                                                    {
                                                        "id": "call-img-b",
                                                        "type": "function",
                                                        "function": {
                                                            "name": "read_lesson_images",
                                                            "arguments": json.dumps(
                                                                {"lesson_id": fixture.target_lesson_id}
                                                            ),
                                                        },
                                                    },
                                                    {
                                                        "id": "call-prog-b",
                                                        "type": "function",
                                                        "function": {
                                                            "name": "get_learning_progress",
                                                            "arguments": "{}",
                                                        },
                                                    },
                                                ],
                                            },
                                        }
                                    ]
                                },
                            )
                            return
                        # Verify ALL tool results of the round precede the attached image user message
                        tool_indices = [i for i, m in enumerate(messages) if m["role"] == "tool"]
                        assert len(tool_indices) == 2
                        assert messages[-1]["role"] == "user" and isinstance(messages[-1]["content"], list)
                        assert max(tool_indices) < len(messages) - 1
                        followup = messages[-1]["content"]
                        assert "节点乙 00:02" in followup[0]["text"]
                        assert any(
                            p.get("type") == "text" and "00:02" in p.get("text", "")
                            for p in followup
                        )
                        img_part = next(p for p in followup if p.get("type") == "image_url")
                        raw_b = base64.b64decode(img_part["image_url"]["url"].split(",", 1)[1])
                        assert raw_b == fixture.expected_b
                        self.reply(
                            200,
                            {
                                "choices": [
                                    {
                                        "finish_reason": "stop",
                                        "message": {
                                            "role": "assistant",
                                            "content": "已对比节点甲 00:01 与节点乙 00:02 的截图。",
                                        },
                                    }
                                ]
                            },
                        )
                        return

                    if mode == "cross_course_isolation":
                        tool_msgs = [m for m in messages if m["role"] == "tool"]
                        if len(tool_msgs) == 0:
                            self.reply(
                                200,
                                {
                                    "choices": [
                                        {
                                            "finish_reason": "tool_calls",
                                            "message": {
                                                "role": "assistant",
                                                "content": None,
                                                "tool_calls": [
                                                    {
                                                        "id": "call-other-text",
                                                        "type": "function",
                                                        "function": {
                                                            "name": "read_lesson",
                                                            "arguments": json.dumps(
                                                                {"lesson_id": fixture.other_course_lesson_id}
                                                            ),
                                                        },
                                                    },
                                                    {
                                                        "id": "call-other-img",
                                                        "type": "function",
                                                        "function": {
                                                            "name": "read_lesson_images",
                                                            "arguments": json.dumps(
                                                                {"lesson_id": fixture.other_course_lesson_id}
                                                            ),
                                                        },
                                                    },
                                                ],
                                            },
                                        }
                                    ]
                                },
                            )
                            return
                        assert len(tool_msgs) == 2
                        assert "OTHER_COURSE_SECRET" not in json.dumps(messages, ensure_ascii=False)
                        assert "image_url" not in json.dumps(messages, ensure_ascii=False)
                        assert json.loads(tool_msgs[0]["content"])["error"] == "只能读取当前课程的章节"
                        assert json.loads(tool_msgs[1]["content"])["error"] == "只能读取当前课程章节的截图"
                        self.reply(
                            200,
                            {
                                "choices": [
                                    {
                                        "finish_reason": "stop",
                                        "message": {
                                            "role": "assistant",
                                            "content": "跨课程访问已被拒绝，无法查看其他课程的文字或截图。",
                                        },
                                    }
                                ]
                            },
                        )
                        return

                    if mode == "missing_image":
                        raw = json.dumps(messages, ensure_ascii=False)
                        assert "image_url" not in raw
                        assert "本地截图文件缺失" in raw
                        self.reply(
                            200,
                            {
                                "choices": [
                                    {
                                        "finish_reason": "stop",
                                        "message": {
                                            "role": "assistant",
                                            "content": "当前章节本地截图文件缺失，未收到图片，仅依据字幕文字回答。",
                                        },
                                    }
                                ]
                            },
                        )
                        return

                    if mode == "too_many_tools_per_turn":
                        calls = [
                            {
                                "id": f"call-{i}",
                                "type": "function",
                                "function": {"name": "get_learning_progress", "arguments": "{}"},
                            }
                            for i in range(7)
                        ]
                        self.reply(
                            200,
                            {
                                "choices": [
                                    {
                                        "finish_reason": "tool_calls",
                                        "message": {
                                            "role": "assistant",
                                            "content": None,
                                            "tool_calls": calls,
                                        },
                                    }
                                ]
                            },
                        )
                        return

                    if mode == "infinite_tool_loop":
                        n = len(fixture.calls)
                        self.reply(
                            200,
                            {
                                "choices": [
                                    {
                                        "finish_reason": "tool_calls",
                                        "message": {
                                            "role": "assistant",
                                            "content": None,
                                            "tool_calls": [
                                                {
                                                    "id": f"loop-{n}",
                                                    "type": "function",
                                                    "function": {
                                                        "name": "get_learning_progress",
                                                        "arguments": "{}",
                                                    },
                                                }
                                            ],
                                        },
                                    }
                                ]
                            },
                        )
                        return

                    if mode == "slow_block":
                        fixture.request_started.set()
                        fixture.block_event.wait(timeout=15)
                        self.reply(
                            200,
                            {
                                "choices": [
                                    {
                                        "finish_reason": "stop",
                                        "message": {
                                            "role": "assistant",
                                            "content": "迟到的回答",
                                        },
                                    }
                                ]
                            },
                        )
                        return

                    if mode == "fail_503":
                        self.reply(503, {"error": {"message": "fixture 503 failure"}})
                        return

                    raise AssertionError(f"Unknown mode: {mode}")
                except Exception as exc:
                    fixture.errors.append(repr(exc))
                    self.reply(500, {"error": {"message": str(exc)}})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_port
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def reset(self, mode: str):
        self.calls.clear()
        self.errors.clear()
        self.mode = mode
        self.block_event.clear()
        self.request_started.clear()

    def close(self):
        self.block_event.set()
        self.server.shutdown()
        self.server.server_close()


class AppInstance:
    def __init__(self, exe: Path, cwd: Path, env_overrides: dict | None = None, strip_path: bool = False):
        self.tmp = Path(tempfile.mkdtemp(prefix="study-agent-pi-"))
        self.port = free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        if strip_path:
            # Keep only System32 so Windows cmd/dll lookup works, NO Node.js on PATH!
            sys_root = os.environ.get("SystemRoot", r"C:\Windows")
            env = {
                "SystemRoot": sys_root,
                "COMSPEC": os.environ.get("COMSPEC", rf"{sys_root}\System32\cmd.exe"),
                "TEMP": str(self.tmp),
                "TMP": str(self.tmp),
                "PATH": rf"{sys_root}\System32;{sys_root}",
            }
        else:
            env = dict(os.environ)
        env.update(
            {
                "STUDY_DATA_DIR": str(self.tmp / "data"),
                "STUDY_PORT": str(self.port),
                "STUDY_SEED": "0",
            }
        )
        if env_overrides:
            env.update(env_overrides)
        self.log = open(self.tmp / "server.log", "wb")
        self.proc = subprocess.Popen(
            [str(exe)],
            cwd=cwd,
            env=env,
            stdout=self.log,
            stderr=self.log,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        for _ in range(100):
            if self.proc.poll() is not None:
                self.log.close()
                raise AssertionError(
                    "Server exited early: "
                    + (self.tmp / "server.log").read_text(encoding="utf-8", errors="replace")
                )
            try:
                if self.api("/health")["ok"]:
                    return
            except OSError:
                time.sleep(0.1)
        self.close()
        raise AssertionError("Server startup timeout")

    def api(self, path: str, method: str = "GET", body=None, expected: int = 200):
        data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = Request(
            self.base + "/api" + path,
            data=data,
            headers={"Content-Type": "application/json"},
            method=method,
        )
        try:
            r = urlopen(req, timeout=30)
        except HTTPError as err:
            r = err
        with r:
            raw = r.read().decode("utf-8")
            assert r.status == expected, (path, r.status, expected, raw)
            return json.loads(raw)

    def wait_job(self, job_id: str, timeout_s: float = 25.0) -> dict:
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            job = next(j for j in self.api("/jobs") if j["id"] == job_id)
            if job["status"] not in ("queued", "running"):
                return job
            time.sleep(0.1)
        raise AssertionError(f"Job {job_id} did not finish in time")

    def close(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
        try:
            self.log.close()
        except Exception:
            pass
        shutil.rmtree(self.tmp, ignore_errors=True)


def make_jpeg(path: Path, color: str) -> bytes:
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", (320, 180), "white")
    ImageDraw.Draw(img).rectangle((20, 20, 300, 160), fill=color)
    img.save(path, format="JPEG")
    return path.read_bytes()


def register_video_task(db_path: Path, task_id: str, out_dir: Path, course_id: str):
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO video_tasks(id,title,source,options,status,stage,percent,error,out_dir,course_id,cancel_requested,created_at,updated_at) "
            "VALUES(?,?,?,?,'done','done',100,'',?,?,0,1,1)",
            (task_id, "截图任务", "fixture", "{}", str(out_dir), course_id),
        )
        conn.commit()


def run_all(exe: Path, zip_path: Path | None):
    fixture = PiFixtureServer()
    checks: list[str] = []
    app = AppInstance(exe, ROOT)
    try:
        # Configure default chat model and vision route
        chat_conn = app.api(
            "/connections",
            "POST",
            {
                "name": "Chat Fixture",
                "provider": "custom",
                "protocol": "chat_completions",
                "base_url": f"http://127.0.0.1:{fixture.port}/v1",
                "model": "chat-fixture",
                "api_key": "",
                "options": {"supports_images": True},
                "activate": True,
            },
        )["id"]
        vision_conn = app.api(
            "/connections",
            "POST",
            {
                "name": "Vision Fixture",
                "provider": "custom",
                "protocol": "chat_completions",
                "base_url": f"http://127.0.0.1:{fixture.port}/v1",
                "model": "vision-fixture",
                "api_key": "",
                "options": {"supports_images": True},
            },
        )["id"]
        routes = app.api("/model-routes")
        app.api(
            "/model-routes",
            "PUT",
            {"revision": routes["revision"], "assignments": {"chat": chat_conn, "vision": vision_conn}},
        )

        # 1. Normal lesson Q&A proven through Pi
        course = app.api(
            "/courses",
            "POST",
            {
                "title": "机器学习基础",
                "format": "markdown",
                "content": "# 课程\n## 第一节 梯度下降\n梯度下降用于最小化损失函数。\n## 第二节 反向传播\n反向传播链式法则用于高效计算每一层参数的梯度。",
            },
        )
        lessons = app.api(f"/courses/{course['id']}")["lessons"]
        lesson1, lesson2 = lessons[0]["id"], lessons[1]["id"]

        fixture.reset("normal")
        jid = app.api(f"/lessons/{lesson1}/chat", "POST", {"question": "什么是梯度下降？"})["id"]
        job = app.wait_job(jid)
        assert job["status"] == "done", job
        res = json.loads(job["result"])
        assert res["engine"] == "pi", res
        assert res["route"] == "chat", res
        assert res["pi"]["package"] == "@earendil-works/pi-agent-core", res
        assert res["pi"]["version"] == "1.6.1", res
        assert res["pi"]["turns"] == 1 and res["pi"]["tool_calls"] == 0, res
        assert "agent_start" in res["pi"]["events"] and "agent_end" in res["pi"]["events"], res
        events = app.api(f"/jobs/{jid}/events")
        assert len(events) == 1 and events[0]["tool"] == "pi_agent", events
        msgs = app.api(f"/lessons/{lesson1}/messages")
        assert len(msgs) == 2 and "梯度下降" in msgs[1]["content"]
        assert len(fixture.calls) == 1 and not fixture.errors
        checks.append("normal lesson Q&A succeeds via Pi (@earendil-works/pi-agent-core@1.6.1) with persisted history and event proof")

        # 2. Multi-turn tool Q&A driven by Pi
        fixture.reset("multi_tool")
        jid = app.api(f"/lessons/{lesson1}/chat", "POST", {"question": "课程里哪里讲了反向传播链式法则？"})["id"]
        job = app.wait_job(jid)
        assert job["status"] == "done", job
        res = json.loads(job["result"])
        assert res["engine"] == "pi" and res["pi"]["turns"] == 3 and res["pi"]["tool_calls"] == 2, res
        assert len(fixture.calls) == 3 and not fixture.errors
        events = app.api(f"/jobs/{jid}/events")
        assert [e["tool"] for e in events] == ["search_course", "read_lesson", "pi_agent"], events
        source_ids = [s["lesson_id"] for s in res["sources"]]
        assert lesson1 in source_ids and lesson2 in source_ids, res["sources"]
        checks.append("Pi autonomously executes search_course -> read_lesson -> final answer with accurate citations, events, and 3 model calls")

        # 3 & 4. Current node vision + cross-lesson vision (all tool results before follow-up image)
        tid_a, tid_b = uuid.uuid4().hex, uuid.uuid4().hex
        vcourse = app.api(
            "/courses",
            "POST",
            {
                "title": "视频视觉课程",
                "format": "markdown",
                "content": (
                    f"# 视频课程\n"
                    f"## 节点甲 00:01\n![截图 00:01](/api/video/assets/{tid_a}/frames/a.jpg)\n当前节点字幕内容。\n"
                    f"## 节点乙 00:02\n![截图 00:02](/api/video/assets/{tid_b}/frames/b.jpg)\n第二节点字幕内容。"
                ),
            },
        )
        vlessons = app.api(f"/courses/{vcourse['id']}")["lessons"]
        out_a = app.tmp / "data/video" / tid_a / "notes"
        out_b = app.tmp / "data/video" / tid_b / "notes"
        fixture.expected_a = make_jpeg(out_a / "frames/a.jpg", "#2255cc")
        fixture.expected_b = make_jpeg(out_b / "frames/b.jpg", "#22aa55")
        register_video_task(app.tmp / "data/study.db", tid_a, out_a, vcourse["id"])
        register_video_task(app.tmp / "data/study.db", tid_b, out_b, vcourse["id"])
        fixture.target_lesson_id = vlessons[1]["id"]

        fixture.reset("vision_cross_lesson")
        jid = app.api(f"/lessons/{vlessons[0]['id']}/chat", "POST", {"question": "对比节点甲和节点乙截图"})["id"]
        job = app.wait_job(jid)
        assert job["status"] == "done", (job, fixture.errors)
        res = json.loads(job["result"])
        assert res["engine"] == "pi" and res["route"] == "vision" and res["pi"]["turns"] == 2, res
        assert len(fixture.calls) == 2 and not fixture.errors
        events = app.api(f"/jobs/{jid}/events")
        assert [e["tool"] for e in events] == ["read_lesson_images", "get_learning_progress", "pi_agent"], events
        checks.append("current-node JPEG+subtitle on vision route and cross-lesson image attachment after all tool results pass")

        # 4b. Cross-course isolation (neither text nor image leaked)
        tid_other = uuid.uuid4().hex
        other_course = app.api(
            "/courses",
            "POST",
            {
                "title": "隐私课程",
                "format": "markdown",
                "content": f"# 隐私\n## 机密章节\n![截图 00:09](/api/video/assets/{tid_other}/frames/secret.jpg)\nOTHER_COURSE_SECRET",
            },
        )
        other_lesson = app.api(f"/courses/{other_course['id']}")["lessons"][0]["id"]
        out_other = app.tmp / "data/video" / tid_other / "notes"
        make_jpeg(out_other / "frames/secret.jpg", "#aa2222")
        register_video_task(app.tmp / "data/study.db", tid_other, out_other, other_course["id"])
        fixture.other_course_lesson_id = other_lesson

        fixture.reset("cross_course_isolation")
        jid = app.api(f"/lessons/{lesson1}/chat", "POST", {"question": "读取其他课程内容和图片"})["id"]
        job = app.wait_job(jid)
        assert job["status"] == "done", (job, fixture.errors)
        assert not fixture.errors and len(fixture.calls) == 2
        checks.append("cross-course read_lesson and read_lesson_images return zero text and zero images")

        # 5a. Missing image handling
        tid_miss = uuid.uuid4().hex
        miss_course = app.api(
            "/courses",
            "POST",
            {
                "title": "缺图课程",
                "format": "markdown",
                "content": f"# 缺图\n## 缺图章节\n![截图 00:05](/api/video/assets/{tid_miss}/frames/missing.jpg)\n字幕仍在，图已删。",
            },
        )
        miss_lesson = app.api(f"/courses/{miss_course['id']}")["lessons"][0]["id"]
        fixture.reset("missing_image")
        jid = app.api(f"/lessons/{miss_lesson}/chat", "POST", {"question": "画面里有什么？"})["id"]
        job = app.wait_job(jid)
        assert job["status"] == "done", (job, fixture.errors)
        res = json.loads(job["result"])
        assert res["pi"]["missing_images"] == 1 and res["pi"]["initial_images"] == 0, res
        assert not fixture.errors
        checks.append("missing image sends explicit missing-image notice without fake image bytes")

        # 5b. Vision connection does not support images (via default fallback connection)
        text_only_conn = app.api(
            "/connections",
            "POST",
            {
                "name": "Text Only Default",
                "provider": "custom",
                "protocol": "chat_completions",
                "base_url": f"http://127.0.0.1:{fixture.port}/v1",
                "model": "text-only-fixture",
                "api_key": "",
                "options": {"supports_images": False},
                "activate": True,
            },
        )["id"]
        routes = app.api("/model-routes")
        app.api("/model-routes", "PUT", {"revision": routes["revision"], "assignments": {}})
        fixture.reset("normal")
        jid = app.api(f"/lessons/{vlessons[0]['id']}/chat", "POST", {"question": "看图说话"})["id"]
        job = app.wait_job(jid)
        assert job["status"] == "failed" and "仅文字" in job["error"], job
        assert len(fixture.calls) == 0, "text-only connection must never receive image HTTP request"
        # Restore routes
        routes = app.api("/model-routes")
        app.api(
            "/model-routes",
            "PUT",
            {"revision": routes["revision"], "assignments": {"chat": chat_conn, "vision": vision_conn}},
        )
        checks.append("supports_images=false rejects image transmission before HTTP request without silent retry")

        # 5c. >6 tool calls per round rejected cleanly
        fixture.reset("too_many_tools_per_turn")
        jid = app.api(f"/lessons/{lesson1}/chat", "POST", {"question": "触发单轮超限"})["id"]
        job = app.wait_job(jid)
        assert job["status"] == "failed" and "单轮工具调用过多" in job["error"], job
        assert len(fixture.calls) == 1
        assert app.api(f"/jobs/{jid}/events") == []
        checks.append("more than 6 tool calls in a single turn fails cleanly with zero tool execution")

        # 5d. >4 model call rounds capped at 4
        fixture.reset("infinite_tool_loop")
        jid = app.api(f"/lessons/{lesson1}/chat", "POST", {"question": "触发轮次上限"})["id"]
        job = app.wait_job(jid)
        assert job["status"] == "failed" and "轮次上限" in job["error"], job
        assert len(fixture.calls) == 4, f"expected 4 model calls, got {len(fixture.calls)}"
        checks.append("tool loop terminates at max 4 model calls with explicit limit error")

        # 5e. Single-engine failure does NOT silently retry or fallback to legacy
        fixture.reset("fail_503")
        jid = app.api(f"/lessons/{lesson1}/chat", "POST", {"question": "测试503不重试"})["id"]
        job = app.wait_job(jid)
        assert job["status"] == "failed" and "503" in job["error"], job
        assert len(fixture.calls) == 1, f"expected exactly 1 call (no silent fallback), got {len(fixture.calls)}"
        checks.append("failed Pi chat does not silently retry or fall back to legacy engine")

        # 5f. Cancellation stops active Pi worker cleanly
        before_pids = set(list_pi_worker_pids())
        fixture.reset("slow_block")
        jid = app.api(f"/lessons/{lesson1}/chat", "POST", {"question": "测试取消"})["id"]
        assert fixture.request_started.wait(timeout=10), "model request never started"
        app.api(f"/jobs/{jid}/cancel", "POST", {})
        job = app.wait_job(jid, timeout_s=10)
        assert job["status"] == "interrupted" and "取消" in job["error"], job
        fixture.block_event.set()
        time.sleep(0.5)
        after_pids = set(list_pi_worker_pids()) - before_pids
        assert not after_pids, f"orphaned Pi worker processes after cancel: {after_pids}"
        checks.append("cancelling a running chat job marks it interrupted and terminates the Pi worker process")
    finally:
        app.close()

    # 5g. Timeout stops Pi worker cleanly
    before_pids = set(list_pi_worker_pids())
    timeout_app = AppInstance(exe, ROOT, env_overrides={"STUDY_JOB_TIMEOUT_SECS": "2"})
    try:
        timeout_app.api(
            "/settings",
            "PUT",
            {"base_url": f"http://127.0.0.1:{fixture.port}/v1", "model": "chat-fixture", "api_key": "", "clear_key": True},
        )
        c = timeout_app.api("/courses", "POST", {"title": "超时测试", "format": "text", "content": "超时课程正文"})
        lid = timeout_app.api(f"/courses/{c['id']}")["lessons"][0]["id"]
        fixture.reset("slow_block")
        jid = timeout_app.api(f"/lessons/{lid}/chat", "POST", {"question": "测试超时"})["id"]
        job = timeout_app.wait_job(jid, timeout_s=10)
        assert job["status"] == "failed" and "超过" in job["error"], job
        fixture.block_event.set()
        time.sleep(0.5)
        after_pids = set(list_pi_worker_pids()) - before_pids
        assert not after_pids, f"orphaned Pi worker processes after timeout: {after_pids}"
        checks.append("job timeout fails cleanly and terminates the Pi worker process")
    finally:
        timeout_app.close()

    # 5h. App exit terminates active Pi worker via Windows JobObject
    before_pids = set(list_pi_worker_pids())
    exit_app = AppInstance(exe, ROOT)
    try:
        exit_app.api(
            "/settings",
            "PUT",
            {"base_url": f"http://127.0.0.1:{fixture.port}/v1", "model": "chat-fixture", "api_key": "", "clear_key": True},
        )
        c = exit_app.api("/courses", "POST", {"title": "退出测试", "format": "text", "content": "退出课程正文"})
        lid = exit_app.api(f"/courses/{c['id']}")["lessons"][0]["id"]
        fixture.reset("slow_block")
        exit_app.api(f"/lessons/{lid}/chat", "POST", {"question": "测试进程退出"})
        assert fixture.request_started.wait(timeout=10), "model request never started"
    finally:
        exit_app.close()
        fixture.block_event.set()
    time.sleep(0.5)
    after_pids = set(list_pi_worker_pids()) - before_pids
    assert not after_pids, f"orphaned Pi worker processes after app exit: {after_pids}"
    checks.append("app termination immediately cleans up Pi worker child processes via JobObject")

    # 5i. Manual legacy fallback opt-in still works
    legacy_app = AppInstance(exe, ROOT, env_overrides={"STUDY_CHAT_ENGINE": "legacy"})
    try:
        legacy_app.api(
            "/settings",
            "PUT",
            {"base_url": f"http://127.0.0.1:{fixture.port}/v1", "model": "chat-fixture", "api_key": "", "clear_key": True},
        )
        c = legacy_app.api("/courses", "POST", {"title": "回退测试", "format": "text", "content": "旧引擎回退正文"})
        lid = legacy_app.api(f"/courses/{c['id']}")["lessons"][0]["id"]
        fixture.reset("normal")
        jid = legacy_app.api(f"/lessons/{lid}/chat", "POST", {"question": "测试旧引擎"})["id"]
        job = legacy_app.wait_job(jid)
        assert job["status"] == "done" and json.loads(job["result"])["engine"] == "legacy", job
        checks.append("manual STUDY_CHAT_ENGINE=legacy opt-in works cleanly")
    finally:
        legacy_app.close()

    # 6. Portable desktop distribution without pre-installed Node (stripped PATH)
    if zip_path is not None:
        extract_dir = Path(tempfile.mkdtemp(prefix="study-agent-portable-"))
        try:
            with zipfile.ZipFile(zip_path) as zf:
                zf.extractall(extract_dir)
            roots = [p for p in extract_dir.iterdir() if p.is_dir()]
            assert len(roots) == 1, roots
            pkg_root = roots[0]
            assert (pkg_root / "runtime/pi/node/node.exe").is_file()
            assert (pkg_root / "runtime/pi/worker.mjs").is_file()
            portable_app = AppInstance(
                pkg_root / "bin/study-agent.exe",
                pkg_root,
                strip_path=True,
            )
            try:
                portable_app.api(
                    "/settings",
                    "PUT",
                    {"base_url": f"http://127.0.0.1:{fixture.port}/v1", "model": "chat-fixture", "api_key": "", "clear_key": True},
                )
                c = portable_app.api(
                    "/courses",
                    "POST",
                    {
                        "title": "无 Node 环境课程",
                        "format": "markdown",
                        "content": "# 课程\n## 第一节\n简介\n## 第二节\n反向传播链式法则详细推导。",
                    },
                )
                lid = portable_app.api(f"/courses/{c['id']}")["lessons"][0]["id"]
                fixture.reset("multi_tool")
                jid = portable_app.api(f"/lessons/{lid}/chat", "POST", {"question": "查一下反向传播链式法则"})["id"]
                job = portable_app.wait_job(jid)
                assert job["status"] == "done", job
                res = json.loads(job["result"])
                assert res["engine"] == "pi" and res["pi"]["turns"] == 3 and res["pi"]["tool_calls"] == 2, res
                # Also verify video engine status is ready inside portable package
                vstatus = portable_app.api("/video/status")
                assert vstatus["ready"], vstatus
                checks.append("portable ZIP runs Pi multi-turn tool Q&A with PATH stripped (no pre-installed Node) and bundled video runtime ready")
            finally:
                portable_app.close()
        finally:
            shutil.rmtree(extract_dir, ignore_errors=True)

    fixture.close()
    return {"ok": True, "checks": checks, "mode": "isolated local fixtures; no paid API calls"}


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--exe", type=Path, default=ROOT / "target/release/study-agent.exe")
    ap.add_argument("--zip", type=Path, default=None)
    args = ap.parse_args()
    report = run_all(args.exe.resolve(), args.zip.resolve() if args.zip else None)
    (ROOT / "verification/pi-tutor-tests.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
