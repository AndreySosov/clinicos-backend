from __future__ import annotations

import hashlib
from pathlib import Path


class FileArtifactStore:
    """Content-addressed artifact store; existing objects are verified and never replaced."""

    def __init__(self, root: Path):
        self.root = root

    def put(self, content: bytes, expected_sha256: str) -> Path:
        digest = hashlib.sha256(content).hexdigest()
        if digest != expected_sha256:
            raise ValueError("artifact checksum mismatch")
        path = self.root / "sha256" / digest[:2] / digest
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
                raise RuntimeError(f"existing artifact is corrupt: {path}") from None
            return path
        try:
            with path.open("xb") as stream:
                stream.write(content)
        except FileExistsError:
            if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
                raise RuntimeError(f"existing artifact is corrupt: {path}") from None
        return path
