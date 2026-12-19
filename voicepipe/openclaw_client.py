"""OpenClaw chat completions client (OpenAI-compatible endpoint).

Session key transport is configurable via OPENCLAW_SESSION_MODE:
  "user"   -> sent as the OpenAI `user` field in the request body
  "header" -> sent as an X-Session-Key request header
Confirm which one OpenClaw honors on first live run and set .env accordingly.

Smoke test:
  python -m voicepipe.openclaw_client "What time is it?"
  python -m voicepipe.openclaw_client --stream "What time is it?"
"""
from __future__ import annotations

import json
import logging
from typing import AsyncIterator

import aiohttp

from .config import Config

log = logging.getLogger("voicepipe.openclaw")


class OpenClawClient:
    def __init__(self, config: Config, session: aiohttp.ClientSession):
        self._cfg = config
        self._session = session

    def _request(self, user_text: str, system_suffix: str = "") -> tuple[dict, dict]:
        """Build (payload, headers) for a chat completions call."""
        system = " ".join(
            part for part in (self._cfg.openclaw_system_prompt, system_suffix) if part
        )
        messages = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": user_text})
        payload: dict = {
            "model": self._cfg.openclaw_model,
            "messages": messages,
        }
        headers = {"Content-Type": "application/json"}
        if self._cfg.openclaw_api_key:
            headers["Authorization"] = f"Bearer {self._cfg.openclaw_api_key}"
        if self._cfg.openclaw_session_mode == "user":
            payload["user"] = self._cfg.openclaw_session_key
        else:
            headers["X-Session-Key"] = self._cfg.openclaw_session_key
        return payload, headers

    async def chat(self, user_text: str) -> str:
        payload, headers = self._request(user_text)

        async with self._session.post(
            f"{self._cfg.openclaw_url}/v1/chat/completions",
            headers=headers,
            json=payload,
            timeout=aiohttp.ClientTimeout(total=self._cfg.openclaw_timeout_seconds),
        ) as resp:
            body = await resp.json(content_type=None)
            if resp.status != 200:
                raise RuntimeError(f"OpenClaw HTTP {resp.status}: {body}")

        try:
            reply = body["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise RuntimeError(f"Unexpected OpenClaw response shape: {body}") from exc

        log.info("OpenClaw: %d chars in -> %d chars out", len(user_text), len(reply))
        return reply

    async def chat_stream(self, user_text: str, system_suffix: str = "") -> AsyncIterator[str]:
        """Streaming chat: yields reply text deltas as the agent produces them
        (OpenAI-style SSE, `stream: true`). If the endpoint answers with a
        plain JSON body instead of an event stream, the whole reply is
        yielded once, so callers work either way."""
        payload, headers = self._request(user_text, system_suffix)
        payload["stream"] = True
        headers["Accept"] = "text/event-stream"
        timeout = self._cfg.openclaw_timeout_seconds
        total = 0

        async with self._session.post(
            f"{self._cfg.openclaw_url}/v1/chat/completions",
            headers=headers,
            json=payload,
            # No total cap on a stream: a long spoken answer is fine as long as
            # the agent keeps producing; sock_read bounds each silent stretch.
            timeout=aiohttp.ClientTimeout(total=None, sock_connect=30, sock_read=timeout),
        ) as resp:
            if resp.status != 200:
                raise RuntimeError(f"OpenClaw HTTP {resp.status}: {await resp.text()}")

            if "text/event-stream" not in resp.headers.get("Content-Type", ""):
                body = await resp.json(content_type=None)
                try:
                    reply = body["choices"][0]["message"]["content"] or ""
                except (KeyError, IndexError, TypeError) as exc:
                    raise RuntimeError(f"Unexpected OpenClaw response shape: {body}") from exc
                log.info("OpenClaw (not streamed): %d chars in -> %d chars out", len(user_text), len(reply))
                if reply:
                    yield reply
                return

            async for raw in resp.content:  # SSE: one `data: {...}` line per event
                line = raw.decode("utf-8", errors="replace").strip()
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                try:
                    event = json.loads(data)
                except json.JSONDecodeError:
                    continue
                if isinstance(event, dict) and event.get("error"):
                    raise RuntimeError(f"OpenClaw stream error: {event['error']}")
                try:
                    delta = event["choices"][0].get("delta", {}).get("content")
                except (KeyError, IndexError, TypeError, AttributeError):
                    continue
                if delta:
                    total += len(delta)
                    yield delta
        log.info("OpenClaw (streamed): %d chars in -> %d chars out", len(user_text), total)


async def _smoke() -> None:
    import sys

    from .config import load_config

    args = sys.argv[1:]
    stream = "--stream" in args
    args = [a for a in args if a != "--stream"]
    if not args:
        raise SystemExit('usage: python -m voicepipe.openclaw_client [--stream] "your question"')

    cfg = load_config(require_xai_key=False)
    async with aiohttp.ClientSession() as session:
        client = OpenClawClient(cfg, session)
        if stream:
            import time

            start = time.monotonic()
            async for delta in client.chat_stream(" ".join(args)):
                print(f"[{time.monotonic() - start:5.2f}s] {delta!r}")
        else:
            print(await client.chat(" ".join(args)))


if __name__ == "__main__":
    import asyncio

    asyncio.run(_smoke())
