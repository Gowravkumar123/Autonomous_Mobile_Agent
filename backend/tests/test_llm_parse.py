"""Model-output parsing: JSON, fenced JSON, XML-ish tags, and backtick key/value pairs.

    python -m tests.test_llm_parse
"""
from __future__ import annotations

from app.llm.base import LLMError, extract_json
from app.mobile.schema import AgentAction


def check(cond: bool, label: str) -> None:
    assert cond, f"FAIL: {label}"
    print(f"PASS {label}")


def main() -> None:
    check(extract_json('{"type": "tap", "ref": 3}') == {"type": "tap", "ref": 3}, "plain JSON")
    check(extract_json('ok:\n```json\n{"type": "wait"}\n```')["type"] == "wait", "fenced JSON")
    check(extract_json("<thought>x</thought><action>tap</action><ref>4</ref>")
          == {"thought": "x", "type": "tap", "ref": 4}, "XML-ish tags")

    # Seen live from Groq's vision model (no braces, backtick-quoted keys):
    raw = ('`type`: tap`ref`: 3`text`: null`direction`: null`seconds`: null`options`: null'
           '`tool`: null`args`: null`thought`: "The Wikipedia page is still loading (the '
           'reload icon shows a spinner). I should wait."`expectation`: "The Wiki')
    d = extract_json(raw)
    check(d.get("type") == "tap" and d.get("ref") == 3 and "text" not in d
          and d["thought"].startswith("The Wikipedia page") and d["expectation"] == "The Wiki",
          "backtick key/value pairs (cut-off last string kept)")
    a = AgentAction(**d)
    check(a.type.value == "tap" and a.ref == 3, "...and it validates as an AgentAction")
    d = extract_json('`type`: "type"\n`ref`: 7,\n`text`: "hello `world`"\n`options`: ["a", "b"]')
    check(d["type"] == "type" and d["ref"] == 7 and d["options"] == ["a", "b"],
          "backtick pairs: quoted values, commas, lists")

    for bad in ("I can't do that.", "`note`: just prose", "`thought`: hi`ref`: 2"):
        try:
            extract_json(bad)
            check(False, f"rejects {bad!r}")
        except LLMError:
            check(True, f"rejects {bad!r} (no action type)")
    print("\nLLM PARSE PASS")


if __name__ == "__main__":
    main()
