"""The session operations an execution engine supplies to RASBot."""
from typing import Literal, Protocol, TypedDict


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
    transport_name: str
    url: str  # Stable instance identifier saved with the session.

    def info(self) -> dict: ...
    def models(self) -> list[dict]: ...
    def current_model(self) -> dict: ...
    def open_session(self, directory, title) -> str:
        """Open a RASBot-owned session with automatic approval of tool requests."""
        ...
    def set_model(self, sid, model) -> None: ...
    def send_prompt(self, sid, text) -> dict: ...
    def session_info(self, sid) -> dict: ...
    def session_context(self, sid) -> list[SessionMessage]: ...
    def permissions_for(self, sid) -> list[dict]: ...
    def reply_permission(self, sid, key, reply) -> None: ...
    def interrupt_session(self, sid) -> dict: ...
    def close_session(self, sid) -> None: ...


def owns_session(client: SessionClient, record: dict) -> bool:
    return (bool(record.get('engine_url')) and record['engine_url'] == client.url
            and bool(record.get('engine_id')) and record['engine_id'] == client.engine_id)


class EngineBackend(Protocol):
    def client(self) -> SessionClient: ...
    def start(self) -> SessionClient: ...
    def stop(self) -> None: ...
