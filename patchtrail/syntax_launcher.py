"""Trusted, isolated compiler entry point. Source arrives on stdin and is never imported."""

import hashlib
import json
import sys


ERROR_TYPES = ("SyntaxError", "IndentationError", "TabError")
DETAILS = (
    "expected an indented block",
    "unexpected indent",
    "unindent does not match",
    "inconsistent use of tabs and spaces",
    "unterminated triple-quoted string",
    "unterminated string literal",
    "invalid syntax",
)
CATEGORIES = (*DETAILS, "unclosed delimiter", "invalid Python source")


def main():
    outcomes = []
    for content in json.load(sys.stdin.buffer):
        source = content.encode("utf-8")
        item = {"sha256": hashlib.sha256(source).hexdigest()}
        try:
            compile(source, "<proposal>", "exec", dont_inherit=True)
        except SyntaxError as exc:
            # Interpreter messages can quote arbitrary submitted source. Expose only fixed labels.
            detail = next((label for label in DETAILS if exc.msg.startswith(label)), None)
            if detail is None and exc.msg.endswith("was never closed"):
                detail = "unclosed delimiter"
            item.update(
                error=type(exc).__name__,
                detail=detail or "invalid Python source",
                line=exc.lineno if exc.lineno and exc.lineno > 0 else None,
            )
        outcomes.append(item)
    print(sys.argv[1] + json.dumps({"files": outcomes}), flush=True)


if __name__ == "__main__":
    main()
