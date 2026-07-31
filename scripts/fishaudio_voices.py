"""List the Fish Audio voice models available to your account.

Voice creation/cloning happens in the Fish Audio UI (fish.audio/app) —
this script just finds the reference_id to put in .env:

  python scripts/fishaudio_voices.py
  # then set:  FISHAUDIO_VOICE_ID=<reference_id>
"""
from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

import aiohttp

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from voicepipe.config import load_config


async def main() -> None:
    cfg = load_config(require_xai_key=False)
    api_key = cfg.fishaudio_api_key or os.environ.get("FISHAUDIO_API_KEY", "").strip()
    if not api_key:
        raise SystemExit("FISHAUDIO_API_KEY is not set in .env")

    headers = {"Authorization": f"Bearer {api_key}"}
    async with aiohttp.ClientSession(headers=headers) as session:
        async with session.get(f"{cfg.fishaudio_base_url}/model", params={"self": "true"}) as resp:
            body = await resp.json(content_type=None)
            if resp.status != 200:
                raise SystemExit(f"HTTP {resp.status}: {body}")

    models = body.get("items", [])
    if not models:
        print("No voice models found on this account.")
        return
    print(f"{'reference_id':<26} title")
    for model in models:
        print(f"{model.get('_id', ''):<26} {model.get('title', '')}")
    print(f"\n{len(models)} voice(s). Set in .env to use one:\n  FISHAUDIO_VOICE_ID=<reference_id>")


if __name__ == "__main__":
    asyncio.run(main())
