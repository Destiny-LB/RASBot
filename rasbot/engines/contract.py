"""The session operations an execution engine supplies to RASBot."""
from typing import Callable, Literal, Protocol, TypedDict


class PromptNotSent(RuntimeError):
    """The engine received no prompt request."""


class PromptUnconfirmed(RuntimeError):
    """The prompt may have reached the engine."""


class Tagged(TypedDict):
    type: str


class MessagePart(Tagged, total=False):
    text: str
    name: str
    state: dict


class SessionMessage(Tagged, total=False):
    """Chronological transcript. Only a trailing idle message ends the current turn."""
    id: str
    time: dict
    text: str
    content: list[MessagePart]
    outcome: Literal['succeeded', 'failed', 'interrupted', 'unknown']
    metadata: dict
    tokens: dict
    model: dict


class SessionClient(Protocol):
    engine_id: str
    url: str  # Stable instance identifier saved with the session.

    def info(self) -> dict: ...
    def models(self) -> list[dict]: ...
    def current_model(self) -> dict: ...
    def open_session(self, directory, *, on_created: Callable[[str], bool] | None = None) -> str:
        """Offer the new ID to its owner before configuration, including late replies. False releases it."""
        ...
    def recover_session(self, directory, excluded) -> str | None: ...
    def prompt_status(self, sid, prompt) -> str: ...
    def observe_turn(self, sid) -> tuple[Literal['pending', 'unknown', 'succeeded', 'interrupted', 'failed'], list[SessionMessage]]:
        """Read the latest local turn and whether its original reply can still arrive, even offline."""
        ...
    def set_tool_policy(self, sid, policy) -> None: ...
    def set_model(self, sid, model) -> None: ...
    def send_prompt(self, sid, text) -> None: ...
    def session_info(self, sid) -> dict: ...
    def session_context(self, sid) -> list[SessionMessage]: ...
    def interrupt_session(self, sid) -> None: ...
    def close_session(self, sid) -> None: ...
    def retry_releases(self) -> None: ...


def owns_session(client: SessionClient, record: dict) -> bool:
    return (bool(record.get('engine_url')) and record['engine_url'] == client.url
            and bool(record.get('engine_id')) and record['engine_id'] == client.engine_id)


class EngineBackend(Protocol):
    def client(self) -> SessionClient: ...
    def start(self) -> SessionClient: ...
    def stop(self) -> None: ...
