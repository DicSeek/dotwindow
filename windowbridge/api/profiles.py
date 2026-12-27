"""Explicit startup configuration for the Dot-only Codex desktop profile.

Backend, model routing and tool authorization are independent choices. Request
headers and model-supplied text can never change this immutable configuration.
"""

from __future__ import annotations

from dataclasses import dataclass

from ..children import AUTO as CHILD_AUTO
from ..children import MODELS as CHILD_MODELS_MAP
from ..responses_protocol import MODEL
from .agent_turn import ASTRA, AgentConfig

BACKEND_DOT = "dot"
CLIENT_CODEX_DESKTOP = "codex_desktop"
SUPPORTED_CHILD_MODELS = frozenset(m for m in CHILD_MODELS_MAP if m != CHILD_AUTO)
SUPPORTED_MODELS = frozenset({MODEL}) | SUPPORTED_CHILD_MODELS


@dataclass(frozen=True)
class Profile:
    backend: str
    client: str
    models: frozenset[str]
    tools: AgentConfig
    transport: str = "child"
    allow_chat: bool = False
    allow_store: bool = False

    def __post_init__(self):
        if self.backend != BACKEND_DOT:
            raise ValueError("Only the Dot backend is enabled by this project plan.")
        if self.client != CLIENT_CODEX_DESKTOP:
            raise ValueError("Select the explicit Codex desktop profile.")
        if (
            not isinstance(self.models, frozenset)
            or not self.models
            or not self.models <= SUPPORTED_MODELS
        ):
            raise ValueError("Select supported Dot model identifiers at startup.")
        if not isinstance(self.tools, AgentConfig):
            raise ValueError("An explicit local tool policy is required.")
        if self.transport not in ("child", "project_v2"):
            raise ValueError("Unknown Dot transport.")
        if type(self.allow_chat) is not bool or type(self.allow_store) is not bool:
            raise ValueError("Profile capability flags must be booleans.")

    @classmethod
    def codex_desktop(
        cls,
        tools,
        *,
        models=(MODEL, ASTRA),
        allow_chat: bool = False,
        allow_store: bool = False,
    ):
        return cls(
            backend=BACKEND_DOT,
            client=CLIENT_CODEX_DESKTOP,
            models=frozenset(models),
            tools=tools,
            allow_chat=allow_chat,
            allow_store=allow_store,
        )

    @classmethod
    def from_env(cls, env):
        tools = AgentConfig.from_env(env)
        if tools is None:
            return None
        transport = env.get("DOTWINDOW_API_TRANSPORT", "child")
        if transport == "project_v2":
            return cls.project_v2(tools)
        if transport != "child":
            raise ValueError("DOTWINDOW_API_TRANSPORT must be child or project_v2.")
        return cls.codex_desktop(tools)

    @classmethod
    def project_v2(cls, tools):
        if tools.allowed != frozenset({"functions.exec"}) or tools.parallel_safe:
            raise ValueError("PROJECT_V2 requires only the client functions.exec transport.")
        return cls(
            backend=BACKEND_DOT, client=CLIENT_CODEX_DESKTOP,
            models=frozenset({ASTRA}), tools=tools, transport="project_v2",
        )

    def select_model(self, requested):
        if requested not in self.models:
            return None
        return requested
