"""Isolated browser test server, never load broker or production data."""

import os, tempfile
from pathlib import Path

if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        os.environ.update(
            DATABASE_URL="sqlite:///" + (Path(tmp) / "fixture.db").as_posix(),
            MARKET_DATA_MODE="mock",
            FRONTEND_ORIGINS="http://127.0.0.1:5181",
        )
        import db, uvicorn, main

        db.Base.metadata.create_all(db.engine)
        db.seed()
        try:
            uvicorn.run(main.app, host="127.0.0.1", port=5011, log_level="warning")
        finally:
            db.engine.dispose()
