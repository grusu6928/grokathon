#!/usr/bin/env python3
"""Smoke-test every xAI surface with the live key.

Run at 9am when the key arrives, and again after anything auth- or
endpoint-shaped changes. Cheap by default (one chat call, one image).
Video generation costs real money per second, so it's opt-in: --video.
"""
import argparse
import asyncio
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "starters", "python"))

import requests

from grok import config, imagine, voice


def smoke_chat() -> None:
    resp = requests.post(
        f"{config.BASE_URL}/chat/completions",
        headers={"Authorization": f"Bearer {config.API_KEY}"},
        json={
            "model": config.MODEL,
            "messages": [{"role": "user", "content": "Reply with the single word: ok"}],
        },
        timeout=60,
    )
    resp.raise_for_status()
    content = resp.json()["choices"][0]["message"]["content"]
    print(f"chat        OK   {config.MODEL} -> {content!r}")
    limits = {k: v for k, v in resp.headers.items() if "ratelimit" in k.lower()}
    if limits:
        print(f"rate limits      {limits}")
    else:
        print("rate limits      (no x-ratelimit headers — check console.x.ai)")


def smoke_image() -> None:
    out = imagine.generate_image("a single red apple on a white table, studio photo")
    print(f"imagine img OK   {out['data'][0]['url'][:60]}...")


async def smoke_voice() -> None:
    session = await voice.VoiceSession.connect(
        "You are a smoke test. Answer with one short word."
    )
    await session.send_text("Say: ok")
    reached = None
    try:
        async with asyncio.timeout(20):
            async for ev in session.events():
                ev_type = ev.get("type", "")
                if reached is None and ev_type:
                    reached = ev_type
                if ev_type == "response.done":
                    reached = ev_type
                    break
    except TimeoutError:
        pass
    await session.close()
    if not reached:
        raise RuntimeError("no server events within 20s")
    print(f"voice       OK   reached {reached}")


def smoke_video() -> None:
    request_id = imagine.generate_video("a paper boat drifting across a pond", duration=5)
    print(f"video       ...  job {request_id} submitted, polling")
    result = imagine.wait_for_video(request_id, timeout=180)
    url = result.get("video", {}).get("url", "")
    print(f"video       {result['status'].upper():4} {url[:60]}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--video", action="store_true", help="also run one real video job (costs ~$0.40)")
    args = parser.parse_args()

    checks = [("chat", smoke_chat), ("image", smoke_image)]
    if args.video:
        checks.append(("video", smoke_video))

    failed = False
    for name, fn in checks:
        try:
            fn()
        except requests.HTTPError as e:
            body = e.response.text[:200] if e.response is not None else ""
            print(f"{name:11} FAIL {e} — {body}")
            failed = True
        except Exception as e:
            print(f"{name:11} FAIL {type(e).__name__}: {e}")
            failed = True
    try:
        asyncio.run(smoke_voice())
    except Exception as e:
        print(f"{'voice':11} FAIL {type(e).__name__}: {e}")
        failed = True

    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
