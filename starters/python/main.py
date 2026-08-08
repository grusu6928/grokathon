"""Grok is OpenAI-API-compatible, so the official `openai` SDK works as-is —
just point base_url at api.x.ai. No xAI-specific package needed.
"""
import os
import sys

from openai import OpenAI

api_key = os.environ.get("XAI_API_KEY")
if not api_key:
    sys.exit(
        "XAI_API_KEY is not set — copy ../../.env.example to ../../.env and "
        "fill it in, then `source ../../scripts/env.sh`."
    )

client = OpenAI(api_key=api_key, base_url=os.environ.get("XAI_BASE_URL", "https://api.x.ai/v1"))
MODEL = os.environ.get("XAI_MODEL", "grok-4.5")


def streaming_chat():
    print("--- streaming chat ---")
    stream = client.chat.completions.create(
        model=MODEL,
        messages=[{"role": "user", "content": "Say hello in five words, then stop."}],
        stream=True,
    )
    for chunk in stream:
        delta = chunk.choices[0].delta.content or ""
        print(delta, end="", flush=True)
    print()


def tool_call_chat():
    print("--- non-streaming chat + tool call example ---")
    tools = [
        {
            "type": "function",
            "function": {
                "name": "get_weather",
                "description": "Get current weather for a city",
                "parameters": {
                    "type": "object",
                    "properties": {"city": {"type": "string"}},
                    "required": ["city"],
                },
            },
        }
    ]
    resp = client.chat.completions.create(
        model=MODEL,
        messages=[{"role": "user", "content": "What's the weather in San Francisco?"}],
        tools=tools,
    )
    msg = resp.choices[0].message
    if msg.tool_calls:
        tc = msg.tool_calls[0]
        print(f"model wants to call {tc.function.name}({tc.function.arguments})")
    else:
        print(msg.content)


if __name__ == "__main__":
    streaming_chat()
    tool_call_chat()
