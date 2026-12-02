"""In-memory conversation state for the /create_zip wizard."""
from __future__ import annotations

import enum
import secrets
import shutil
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable


class State(enum.Enum):
    IDLE = "IDLE"
    WAITING_FOR_EVENT_NAME = "WAITING_FOR_EVENT_NAME"
    WAITING_FOR_DESCRIPTION = "WAITING_FOR_DESCRIPTION"
    WAITING_FOR_DESCRIPTION_CHOICE = "WAITING_FOR_DESCRIPTION_CHOICE"
    WAITING_FOR_PARTICIPANT_NAMES = "WAITING_FOR_PARTICIPANT_NAMES"
    WAITING_FOR_CONFIRMATION = "WAITING_FOR_CONFIRMATION"
    GENERATING = "GENERATING"


class SessionActiveError(Exception):
    """A session already exists for this user."""


@dataclass
class Session:
    user_id: int
    chat_id: int
    sid: str
    state: State = State.WAITING_FOR_EVENT_NAME
    mode: str = "zip"               # "zip" (/create_zip) or "individual" (/create_individual)
    pending_mode: str | None = None  # mode asked for by a command that hit this active session
    event_name: str = ""          # as typed by the admin
    folder_name: str = ""         # sanitised (ZIP / folder name)
    description: str = ""
    description_is_new: bool = False
    names: list[str] = field(default_factory=list)
    template: object = None       # TemplateRecord chosen for this batch (None = built-in default)
    created_at: float = 0.0
    updated_at: float = 0.0
    temp_dir: Path | None = None
    progress_done: int = 0
    progress_total: int = 0
    cancel_event: threading.Event = field(default_factory=threading.Event)


class SessionManager:
    def __init__(self, timeout: int, temp_root: Path, clock: Callable[[], float] = time.time):
        self.timeout = timeout
        self.temp_root = Path(temp_root) / "sessions"
        self.clock = clock
        self._sessions: dict[int, Session] = {}
        self._expired: set[int] = set()
        self._lock = threading.RLock()

    # ------------------------------------------------------------- lifecycle
    def start(self, user_id: int, chat_id: int, mode: str = "zip") -> Session:
        with self._lock:
            if self.get(user_id) is not None:
                raise SessionActiveError()
            now = self.clock()
            s = Session(user_id=user_id, chat_id=chat_id, sid=secrets.token_hex(4), mode=mode,
                        created_at=now, updated_at=now)
            if mode == "individual":
                s.state = State.WAITING_FOR_DESCRIPTION
            self._sessions[user_id] = s
            self._expired.discard(user_id)
            return s

    def get(self, user_id: int) -> Session | None:
        """Active session or None. Expired idle sessions are removed (and remembered)."""
        with self._lock:
            s = self._sessions.get(user_id)
            if s is None:
                return None
            if s.state != State.GENERATING and self.clock() - s.updated_at > self.timeout:
                self._drop(user_id)
                self._expired.add(user_id)
                return None
            return s

    def pop_expired_notice(self, user_id: int) -> bool:
        with self._lock:
            if user_id in self._expired:
                self._expired.discard(user_id)
                return True
            return False

    def touch(self, session: Session) -> None:
        session.updated_at = self.clock()

    def _drop(self, user_id: int) -> None:
        s = self._sessions.pop(user_id, None)
        if s and s.temp_dir:
            shutil.rmtree(s.temp_dir, ignore_errors=True)

    def cancel(self, user_id: int) -> str:
        """'none' | 'cancelled' | 'stopping' (generation is asked to stop and cleans up itself)."""
        with self._lock:
            s = self.get(user_id)
            if s is None:
                return "none"
            if s.state == State.GENERATING:
                s.cancel_event.set()
                return "stopping"
            self._drop(user_id)
            return "cancelled"

    def finish(self, user_id: int) -> None:
        with self._lock:
            self._drop(user_id)

    # ----------------------------------------------------------- transitions
    def valid_callback(self, user_id: int, sid: str) -> Session | None:
        s = self.get(user_id)
        if s is None or s.sid != sid:
            return None
        return s

    def set_event(self, s: Session, raw: str, folder: str, has_saved_description: bool) -> None:
        with self._lock:
            s.event_name, s.folder_name = raw, folder
            s.state = State.WAITING_FOR_DESCRIPTION_CHOICE if has_saved_description else State.WAITING_FOR_DESCRIPTION
            self.touch(s)

    def set_description(self, s: Session, text: str, is_new: bool) -> None:
        with self._lock:
            s.description, s.description_is_new = text, is_new
            s.state = State.WAITING_FOR_PARTICIPANT_NAMES
            self.touch(s)

    def ask_new_description(self, s: Session) -> None:
        with self._lock:
            s.state = State.WAITING_FOR_DESCRIPTION
            self.touch(s)

    # ---- /create_individual ------------------------------------------------
    def begin_individual(self, s: Session, has_saved_description: bool) -> None:
        with self._lock:
            s.state = State.WAITING_FOR_DESCRIPTION_CHOICE if has_saved_description else State.WAITING_FOR_DESCRIPTION
            self.touch(s)

    def skip(self, s: Session) -> str | None:
        """/skip in an individual session. Returns what was skipped ('description'/'name') or None."""
        with self._lock:
            if s.mode != "individual":
                return None
            if s.state in (State.WAITING_FOR_DESCRIPTION, State.WAITING_FOR_DESCRIPTION_CHOICE):
                s.description, s.description_is_new = "", False
                s.state = State.WAITING_FOR_PARTICIPANT_NAMES
                self.touch(s)
                return "description"
            if s.state == State.WAITING_FOR_PARTICIPANT_NAMES:
                s.names = [""]
                self.touch(s)
                return "name"
            return None

    def start_generating(self, s: Session, names: list[str]) -> bool:
        """Atomic WAITING_FOR_PARTICIPANT_NAMES -> GENERATING (individual mode); False if already claimed."""
        with self._lock:
            if self._sessions.get(s.user_id) is not s or s.state != State.WAITING_FOR_PARTICIPANT_NAMES:
                return False
            s.names, s.state = names, State.GENERATING
            s.progress_total, s.progress_done = len(names), 0
            self.touch(s)
            return True

    def set_names(self, s: Session, names: list[str]) -> None:
        with self._lock:
            s.names = names
            s.state = State.WAITING_FOR_CONFIRMATION
            self.touch(s)

    def claim_confirmation(self, user_id: int, sid: str) -> Session | None:
        """Atomically move WAITING_FOR_CONFIRMATION -> GENERATING (once only).

        A second press of CONFIRM (double tap, replayed callback) gets None.
        """
        with self._lock:
            s = self.valid_callback(user_id, sid)
            if s is None or s.state != State.WAITING_FOR_CONFIRMATION:
                return None
            s.state = State.GENERATING
            s.progress_total, s.progress_done = len(s.names), 0
            self.temp_root.mkdir(parents=True, exist_ok=True)
            s.temp_dir = Path(tempfile.mkdtemp(prefix=f"u{user_id}_", dir=self.temp_root))
            self.touch(s)
            return s

    # ------------------------------------------------------------- start-up
    def purge_stale_temp(self) -> None:
        """Sessions do not survive a restart, so every leftover temp dir is stale."""
        shutil.rmtree(self.temp_root, ignore_errors=True)
        self.temp_root.mkdir(parents=True, exist_ok=True)


def format_review(s: Session, max_chars: int = 3900) -> str:
    """The confirmation text. The participant list is truncated to fit Telegram's limit."""
    seen: dict[str, int] = {}
    dupes = 0
    for n in s.names:
        k = n.casefold()
        seen[k] = seen.get(k, 0) + 1
    dupes = sum(1 for v in seen.values() if v > 1)

    head = (
        "PLEASE REVIEW YOUR CERTIFICATE DETAILS\n\n"
        f"Event: {s.event_name}\n\n"
        + (f"Template: {s.template.name}\n\n" if s.template is not None else "")
        + f"Description:\n{s.description}\n\n"
        f"Total participants: {len(s.names)}\n\n"
        "Participants:\n\n"
    )
    tail = f"\nOutput file:\n{s.folder_name}.zip\n\n"
    if dupes:
        tail += f"Note: {dupes} duplicate name(s) detected; files will get numeric suffixes (_2, _3, ...).\n\n"
    tail += "Proceed with certificate generation?"

    lines: list[str] = []
    budget = max_chars - len(head) - len(tail) - 40
    used = 0
    for i, n in enumerate(s.names, start=1):
        line = f"{i}. {n}"
        if used + len(line) + 1 > budget:
            lines.append(f"... and {len(s.names) - i + 1} more")
            break
        lines.append(line)
        used += len(line) + 1
    return head + "\n".join(lines) + "\n" + tail
