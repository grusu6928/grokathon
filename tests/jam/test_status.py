"""Status derivation unit tests."""

from app.jam.status import derive_status, idle_if_stale


def test_tool_call():
    st, detail, _ = derive_status(
        "tool_call", {"tool": {"name": "grep", "status": "in_progress"}}
    )
    assert st == "tool"
    assert detail == "grep"


def test_user_prompt():
    st, _, head = derive_status(
        "user_message", text="fix the jam stream uplink"
    )
    assert st == "prompting"
    assert head and "jam" in head.lower()


def test_streaming():
    st, _, _ = derive_status("agent_message_chunk", text="hello")
    assert st == "streaming"


def test_idle_stale():
    assert idle_if_stale(0.0, now=100.0, status="streaming", idle_s=30) == "idle"
    assert idle_if_stale(90.0, now=100.0, status="streaming", idle_s=30) == "streaming"
