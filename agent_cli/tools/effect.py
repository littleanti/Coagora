"""도구 부수효과 인텐트 — 도구 호출 하나가 작업공간에 무엇을 하는지의 어휘.

모든 도구는 :meth:`Tool.effect_intent` 로 자기 인텐트를 선언하고, 부수효과 락
(:mod:`agent_cli.tools.effect_lock`, ``--lock-scope``)이 그 값을 읽어 충돌하는 효과만
직렬화한다. 여기는 어휘와 "작업공간 배타인가" 술어뿐이다 — 경로 단위 모드(읽기·쓰기),
충돌 관계, 입장 순서는 락의 것이다(그 모듈 머리말).

왜 도구가 자기 인텐트를 아는가: :meth:`Tool.touched_paths` 와 같은 소유권
원칙이다 — 도구만이 자기 ``action_input`` 의 모양을 안다. 분류를 중앙 표에 두면
도구를 더할 때 두 곳을 고쳐야 한다.

``is_exclusive`` 의 뜻:

    FILE_WRITE/READ(비어 있지 않은 경로)                   : 경로 단위(락이 쓰기·읽기로 나눈다)
    WORKSPACE_READ                                        : 경로 없는 읽기(락이 아무것과도 맞물리지 않게 둔다)
    그 밖(SHELL/PACKAGE/FILE_DELETE/UNKNOWN_WORKSPACE_EFFECT): 작업공간 배타
    NON_WORKSPACE_OR_COMPOSITE                            : 락 대상 아님

``FILE_DELETE`` 가 배타인 이유: 삭제는 디렉터리째 지울 수 있어 ``rm -r src/`` 와
``write src/x.py`` 가 경로 키가 달라도 부딪친다(ENOENT 경합). 삭제는 드물어 배타
비용이 거의 없다.

경로 정규화는 **여기서 하지 않는다** — 락 키가 같은지는 락이 판정한다. 인텐트는
도구가 받은 경로를 그대로 싣는다(``touched_paths`` 와 같은 규율).
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class EffectKind(str, Enum):
    """부수효과 종류. ``str`` 혼합이라 JSON·로그에 값 그대로 나간다.

    ``FILE_DELETE``·``PACKAGE`` 는 행렬의 어휘로만 있다 — 지금 내장 도구 중 이
    둘을 내는 것은 없다. 파일 삭제와 패키지 설치는 ``shell`` 을 지나가고
    ``shell`` 은 이미 ``SHELL``(배타)이다. 명령 문자열을 파싱해 ``PACKAGE`` 를
    추측하지 않는다(그 추측이 오분류의 근원이다).
    """

    FILE_READ = "FILE_READ"
    FILE_WRITE = "FILE_WRITE"
    #: 작업공간을 통째로 읽는다 — 어떤 경로를 읽을지 미리 모른다(``code_index``). 작업공간을
    #: 바꾸지 않으므로 배타가 아니다: 락에서 아무것도 기다리지 않고 아무것도 이것을 기다리지
    #: 않으며, 배타 효과와 겹치면 경로 읽기처럼 결과에 표시가 붙는다.
    WORKSPACE_READ = "WORKSPACE_READ"
    FILE_DELETE = "FILE_DELETE"
    SHELL = "SHELL"
    PACKAGE = "PACKAGE"
    #: 작업공간 효과를 분류하지 않은 잎 도구. 새 도구·MCP 도구의 기본값이고
    #: 작업공간 배타다(fail-closed) — 더 좁은 인텐트를 선언하기 전까지.
    UNKNOWN_WORKSPACE_EFFECT = "UNKNOWN_WORKSPACE_EFFECT"
    #: 작업공간 잎 효과가 없다고 밝힌 도구, 또는 자식 도구가 스스로 락을 잡는
    #: 합성 도구. 기본값(배타)과 따로 두어야 조용한 경합과 부모·자식 교착을
    #: 둘 다 피한다.
    NON_WORKSPACE_OR_COMPOSITE = "NON_WORKSPACE_OR_COMPOSITE"


@dataclass(frozen=True)
class EffectIntent:
    """도구 호출 하나가 일으키는 부수효과의 선언.

    ``path`` 는 ``FILE_*`` 에서만 뜻이 있고 나머지는 빈 문자열이다 — ``SHELL``·
    ``PACKAGE`` 는 파이프·변수 전개·하위 셸 때문에 어떤 파일을 만질지 알 수 없다.
    """

    kind: EffectKind
    path: str = ""

    @property
    def is_exclusive(self) -> bool:
        """작업공간 전체 배타가 필요한가 — 위 표의 술어.

        경로 단위 병렬은 ``FILE_READ``·``FILE_WRITE`` 가 **비어 있지 않은** 경로를
        가질 때만이다. 빈 경로는 락 키로 믿을 수 없어 배타로 떨어진다.
        ``WORKSPACE_READ`` 는 처음부터 경로가 없는 읽기라 배타가 아니다.
        """
        if self.kind in (EffectKind.FILE_READ, EffectKind.FILE_WRITE):
            return not self.path.strip()
        return self.kind not in (
            EffectKind.NON_WORKSPACE_OR_COMPOSITE,
            EffectKind.WORKSPACE_READ,
        )
