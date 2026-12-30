"""방에서 더하는 모델 — web 🤖 의 "Add an OpenAI-compatible model" (``+pt.37``, docs/knobs/DESIGN.md §1.5).

사람이 폼에 적은 주소·키·모델을 확인해 `ModelTarget` 하나로 만든다(:func:`connect`) — 바인딩에 넣는 것은
`ModelBinding.add`. 여기서는 **아무것도 저장하지 않는다**: 능력은 `get_capabilities` 를 거치지 않고 바로 탐지한다(그 길은
결과를 models.json 의 시작 서버 칸에 쓴다). 거부 문구에는 키도 주소의 비밀도 없다 — 주소는 ``host[:port]`` 만 쓴다.
"""

from __future__ import annotations

import os
from urllib.parse import urlsplit, urlunsplit

from agent_cli.config import endpoint_host
from agent_cli.model_check import _fetch
from agent_cli.providers import create_provider
from agent_cli.providers.binding import ModelTarget
from agent_cli.providers.capabilities import (
    UnsupportedModelError,
    _detect_capabilities,
    _OpenAITransport,
)
from agent_cli.providers.credentials import Credentials

#: 폼에 적은 ``localhost`` 가 뜻하는 이름 — 컨테이너 안에서는 localhost 가 컨테이너 자신이라, 이미지의 시작
#: 프로그램(docker/start.py)이 사람의 컴퓨터를 가리키는 이름을 준다. 없으면 그대로 둔다. 폼의 주소에만 쓴다.
LOCALHOST_ENV = "AGENT_CLI_LOCALHOST_AS"


class CannotAdd(ValueError):
    """이 모델은 더할 수 없다 — 문구는 사람용. ``models`` 가 있으면 그중에서 고르면 된다."""

    def __init__(self, reason: str, models: tuple[str, ...] = ()) -> None:
        super().__init__(reason)
        self.models = models


def _address(typed: str) -> str:
    """폼의 주소 → 요청에 쓸 주소. 규칙은 docker/start.py 의 ``check_address`` 와 같다."""
    address = typed.strip().rstrip("/")
    try:
        parts = urlsplit(address)
        host, port = parts.hostname, parts.port
    except ValueError:
        raise CannotAdd(
            "The address has a wrong port or host. It must look like http://localhost:8000/v1."
        ) from None
    if parts.scheme not in ("http", "https") or not host:
        raise CannotAdd(
            "The address must begin with http:// or https://, like http://localhost:8000/v1."
        )
    if "@" in parts.netloc:
        raise CannotAdd(
            "The address must not hold a user name or password. Put the key into the field API key."
        )
    if "?" in address or "#" in address:
        raise CannotAdd("The address must end with its path, without '?' or '#'.")
    name = os.environ.get(LOCALHOST_ENV, "")
    if name and host in ("localhost", "127.0.0.1", "::1"):
        netloc = f"{name}:{port}" if port is not None else name
        address = urlunsplit(parts._replace(netloc=netloc))
    return address


def connect(base_url: str, api_key: str, model: str) -> ModelTarget:
    """서버에 물어 모델을 정하고 능력을 탐지한다 — 수십 초 걸릴 수 있다. 안 되면 :class:`CannotAdd`."""
    address = _address(base_url)
    where = endpoint_host(address)
    key, model = api_key.strip(), model.strip()
    # 헤더가 못 싣는 글자는 여기서 거른다 — HTTP 층의 오류 문구는 헤더 값(키)을 그대로 싣는다
    if not (key.isascii() and key.isprintable()) or " " in key:
        raise CannotAdd("The API key holds a space or a character that no key has.")
    credentials = Credentials(key)

    listing = _fetch(address, credentials, "openai")
    if listing.status in (401, 403):
        said = "refused the API key" if key else "asks for an API key"
        raise CannotAdd(f"The server at {where} {said} (HTTP {listing.status}).")
    if listing.unreachable:
        raise CannotAdd(
            f"Cannot reach a model server at {where}: {listing.reason}."
            + _container_hint(where)
        )
    if not model and len(listing.models) == 1:
        model = listing.models[0]
    if listing.available and not listing.has(model):
        said = f'has no model "{model}"' if model else "has several models"
        raise CannotAdd(f"The server {said}. Choose one of its models.", listing.models)
    if not model:
        raise CannotAdd(
            f"The server at {where} does not list its models ({listing.reason}). "
            "Does the address end in /v1? If it does, give the name of the model."
        )

    try:
        capabilities = _detect_capabilities(
            model, _OpenAITransport(address, model, credentials)
        )
    except UnsupportedModelError as exc:
        raise CannotAdd(str(exc)) from None
    if capabilities is None:
        raise CannotAdd(
            f'The model "{model}" at {where} did not answer a test message. '
            "Is it a chat model, and does the address end in /v1?"
        )
    return ModelTarget(
        provider=create_provider("openai", address, credentials),
        provider_name="openai",
        base_url=address,
        credentials=credentials,
        model=model,
        capabilities=capabilities,
        label=f"{model} @ {where}",
    )


def _container_hint(where: str) -> str:
    name = os.environ.get(LOCALHOST_ENV, "")
    if not name or where.partition(":")[0] != name:
        return ""
    return (
        f" This room runs in a container, where your computer is {name}: `docker run` needs "
        f"--add-host {name}:host-gateway, and on Linux the server must listen on 0.0.0.0, not only on 127.0.0.1."
    )
