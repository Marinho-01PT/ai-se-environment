"""Smoke test: send one prompt to OpenRouter and print the reply.

Usage:  python scripts/check_llm.py ["optional prompt"]
Exit code 0 on success, 1 on failure. Never caches (always hits the API).
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.config import get_settings  # noqa: E402
from core.llm import LLMError, make_agent, run_text_sync  # noqa: E402


def main() -> int:
    prompt = sys.argv[1] if len(sys.argv) > 1 else "Reply with exactly: OK"
    settings = get_settings()
    print(f"Endpoint: {settings.base_url}")
    print(f"Model:    {settings.model}")
    try:
        agent = make_agent("check", "You are a connectivity test. Be brief.")
        start = time.perf_counter()
        reply = run_text_sync(agent, prompt)  # no project_dir -> cache bypassed
    except LLMError as exc:
        print(f"FAILED: {exc.user_message}")
        return 1
    print(f"Reply ({time.perf_counter() - start:.1f}s): {reply}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
