"""말한 이의 이름 — 대화의 말머리 ``[<이름>]: <말>`` 과 화면에 설 수 있는 모양."""

import re

# 뒤의 글까지 방향을 바꾸는 보이지 않는 글자(ALM·LRM·RLM·embedding·override·isolate). ZWJ(U+200D)는 이모지가 쓴다.
_DIRECTION = re.compile(r"[\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]")
# 줄바꿈과 그 밖의 제어 글자(탭·ESC·NUL …) — 이름이 새 줄을 열면 거기에 남의 말머리를 쓸 수 있다.
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]+")
# 말머리의 끝처럼 읽히는 것
_MARK_END = re.compile(r"\]:+")


def speaker_name(raw: str) -> str:
    """``raw`` 에서 이름 밖의 글을 바꿔 놓는 것만 뺀다 — 그 밖의 이름은 글자 하나 바뀌지 않는다.

    이름이 ``a]: b`` 이면 모델은 ``a`` 가 ``b]: …`` 라고 말한 것으로 읽고, ``a`` 뒤에 줄을 바꿔 ``[bob`` 이라
    하면 다음 줄이 ``bob`` 의 말이 된다. 이름은 늘 한 줄이다."""
    return _MARK_END.sub("]", _DIRECTION.sub("", _CONTROL.sub(" ", raw)))
