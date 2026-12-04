from __future__ import annotations

import uvicorn

from clinicos.api.app import create_app


def serve(engine, *, host: str = "127.0.0.1", port: int = 8000) -> int:
    """Run the FastAPI HTTP adapter; the frontend is served separately."""
    uvicorn.run(
        create_app(engine),
        host=host,
        port=port,
        log_level="info",
    )
    return 0
