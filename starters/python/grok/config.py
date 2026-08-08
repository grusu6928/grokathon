import os
import sys

API_KEY = os.environ.get("XAI_API_KEY")
BASE_URL = os.environ.get("XAI_BASE_URL", "https://api.x.ai/v1")
MODEL = os.environ.get("XAI_MODEL", "grok-4.5")

if not API_KEY:
    sys.exit(
        "XAI_API_KEY is not set — copy .env.example to .env at the repo "
        "root, fill it in, then `source scripts/env.sh`."
    )
