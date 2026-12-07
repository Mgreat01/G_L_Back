import os
from pathlib import Path

from dotenv import load_dotenv


backend_dir = Path(__file__).resolve().parents[2]
project_root = backend_dir.parent

load_dotenv(project_root / ".env")
load_dotenv(backend_dir / ".env", override=True)

class Settings:
    DATABASE_URL = os.getenv("DATABASE_URL")
    # Comma-separated browser origins; explicit origins are required with credentials.
    CORS_ORIGINS = tuple(
        origin.strip()
        for origin in os.getenv(
            "CORS_ORIGINS", "http://localhost:4200,http://127.0.0.1:4200"
        ).split(",")
        if origin.strip()
    )

settings = Settings()
