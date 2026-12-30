"""방에서 모델 더하기 (``+pt.37``, 실브라우저) — 진짜 ``agent-cli web`` 프로세스에서.

방은 환경변수로 시작한다(저장된 서버 없음). 사람이 🤖 칩의 폼에 다른 서버의 주소와 키를 적고, 모델이 여럿이라 하나를
고르고, 말을 보내면 그 모델이 답한다. 다른 화면의 칩도 함께 바뀌고, 시작 모델로 돌아갈 수 있다. 두 서버는
`tests.fake_openai` 다.
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
import urllib.request

import pytest

from tests.fake_openai import FakeOpenAI

KEY = "sk-browser-4e1d"


@pytest.fixture
def home():
    with FakeOpenAI("home-key", {"start-model": 65536}) as server:
        yield server


@pytest.fixture
def other():
    with FakeOpenAI(KEY, {"big": 65536, "bigger": 131072}) as server:
        yield server


@pytest.fixture
def room(tmp_path, home):
    """환경변수로 시작한 방의 주소. HOME 과 작업 폴더는 임시 폴더다."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    work = tmp_path / "work"
    work.mkdir()
    env = {k: v for k, v in os.environ.items() if not k.startswith("AGENT_CLI_")}
    env |= {
        "HOME": str(tmp_path / "home"),
        "PYTHONPATH": os.getcwd(),
        "AGENT_CLI_PROVIDER": "openai",
        "AGENT_CLI_BASE_URL": home.url,
        "AGENT_CLI_API_KEY": "home-key",
        "AGENT_CLI_MODEL": "start-model",
    }
    line = [sys.executable, "-m", "agent_cli", "web", "--host", "127.0.0.1"]
    line += ["--port", str(port), "--no-browser", "--token", "t"]
    line += ["--dialect", "json_fc", "--concurrency-contract", "parallel"]
    with open(tmp_path / "log", "wb") as log:
        proc = subprocess.Popen(line, cwd=work, env=env, stdout=log, stderr=log)
    url = f"http://127.0.0.1:{port}/?token=t"
    try:
        deadline = time.time() + 60
        while True:
            try:
                urllib.request.urlopen(url, timeout=2).close()
                break
            except OSError:
                assert proc.poll() is None and time.time() < deadline, (
                    tmp_path / "log"
                ).read_text()
                time.sleep(0.2)
        yield url
    finally:
        proc.terminate()
        proc.wait(20)


def _open(page, url: str) -> None:
    page.goto(url)
    page.wait_for_selector("#knob-model-wrap:not([hidden])", timeout=15000)


def _says(page, selector: str, text: str) -> None:
    page.locator(selector, has_text=text).first.wait_for(timeout=30000)


def _ask(page, text: str) -> None:
    page.fill("#input", text)
    page.click("#send")


def test_add_a_model_and_go_on_in_the_same_room(room, home, other, page, tmp_path):
    second = page.context.new_page()
    for p in (page, second):
        _open(p, room)
        _says(p, "#knob-model-chip", "start-model")
    _ask(page, "first question")
    _says(page, "#messages", "Answer of start-model.")

    page.click("#knob-model-chip")
    page.fill("#add-model-address", other.url)
    page.fill("#add-model-key", "wrong")
    page.click("#add-model-go")
    _says(page, "#add-model-said", "refused the API key (HTTP 401)")

    page.fill("#add-model-key", KEY)
    page.click("#add-model-go")
    _says(page, "#add-model-said", "Choose one of its models.")
    names = "els => els.map(e => e.value)"
    assert page.eval_on_selector_all("#add-model-names option", names) == [
        "big",
        "bigger",
    ]
    page.fill("#add-model-name", "bigger")
    page.click("#add-model-go")
    label = f"bigger @ {other.host}"
    _says(page, "#add-model-said", f"Added. The next request goes to {label}.")
    assert page.input_value("#add-model-key") == ""
    for p in (page, second):  # 모두의 칩이 바뀐다
        _says(p, "#knob-model-chip", "bigger")
        assert p.input_value("#knob-model") == label
    page.click("#knob-model-chip")

    _ask(page, "second question")
    _says(page, "#messages", "Answer of bigger.")

    second.click("#knob-model-chip")
    second.select_option("#knob-model", "start-model")
    _says(page, "#knob-model-chip", "start-model")

    assert {key for _, key, _ in home.asked} == {"Bearer home-key"}
    assert {model for _, _, model in home.asked} <= {"", "start-model"}
    assert {model for _, _, model in other.asked} == {"", "bigger"}
    kept = [p for p in tmp_path.rglob("*") if p.is_file()]
    assert kept and not [p for p in kept if KEY.encode() in p.read_bytes()]


def test_the_button_says_that_it_is_checking(room, other, page):
    _open(page, room)
    page.click("#knob-model-chip")
    held = []
    page.route("**/api/models", lambda route: held.append(route))
    page.fill("#add-model-address", other.url)
    page.click("#add-model-go")
    _says(page, "#add-model-go", "Checking...")
    assert page.is_disabled("#add-model-go")
    held[0].abort()
    _says(page, "#add-model-said", "Could not reach the server.")
    assert page.inner_text("#add-model-go") == "Add and use"


def test_a_long_model_name_stays_inside_the_popup(room, page):
    _open(page, room)
    page.click("#knob-model-chip")
    long = "s => { s.options[0].text = 'm'.repeat(60) + ' @ ' + 'h'.repeat(40) }"
    page.eval_on_selector("#knob-model", long)
    inner = page.locator("#knob-model").bounding_box()
    outer = page.locator(".knob-pop:visible").bounding_box()
    assert inner["x"] + inner["width"] <= outer["x"] + outer["width"]
