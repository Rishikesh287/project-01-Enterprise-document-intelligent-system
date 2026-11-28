"""Per-user defaults for Analysis and Compare instructions."""

from hashlib import sha256
from pathlib import Path
from threading import Lock

from app.ai_module.schemas import DocumentWorkflow, InstructionDefaults
from app.services.session_storage import SessionStorage


class InstructionDefaultsStore:
    def __init__(self, root: Path):
        self.root = root.resolve()
        self._lock = Lock()

    def _path(self, owner: str) -> Path:
        owner_key = sha256(owner.encode("utf-8")).hexdigest()
        return self.root / f"{owner_key}.json"

    def get(self, owner: str) -> InstructionDefaults:
        with self._lock:
            values = SessionStorage.read_json(self._path(owner), fallback={})
        return InstructionDefaults.model_validate(values)

    def save(self, owner: str, workflow: DocumentWorkflow, instructions: str) -> None:
        path = self._path(owner)
        with self._lock:
            values = SessionStorage.read_json(path, fallback={})
            values[workflow] = instructions
            SessionStorage.write_json(path, values)
