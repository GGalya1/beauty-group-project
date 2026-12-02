"""
Claude as the word analyser of the bridge (module 3), instead of the lexicons.

For every finished utterance the bridge sends Claude the last few utterances of the conversation (for context)
and the new one. Claude answers which words of the new utterance to show, in which style and how strongly.
The bridge then sizes, logs and shows them exactly like lexicon words.

    instructions for Claude:  claude_prompt.md   (edit, then FREEZE it for all sessions of the study)
    API key:                  environment variable ANTHROPIC_API_KEY, or the file claude_api_key.txt

Only the TEXT of what was said is sent to Anthropic (no audio). Mention this in the consent form.
Uses only the Python standard library.

Test without microphones:  python claude_analyzer.py "you are so stupid" "thank you great idea"
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from analyzer import STYLES, Candidate, tokenize

HERE = Path(__file__).resolve().parent
API_URL = "https://api.anthropic.com/v1/messages"
API_VERSION = "2026-10-21"            # this API version no longer accepts temperature / top_p / top_k
DEFAULT_MODEL = "claude-haiku-5-5"   # fastest and cheapest; "claude-sonnet-5-5" understands more but is slower
PROMPT_FILE = HERE / "claude_prompt.md"
KEY_FILE = HERE / "claude_api_key.txt"
# US dollars per million tokens (input, output) for prompts under 100,000 tokens, from Anthropic's pricing page
# (Dec 2026). Only used to print an estimate of the cost; check the Console for the real bill.
PRICES = {"claude-haiku-5-5": (0.10, 0.50), "claude-sonnet-5-5": (2.0, 10.0)}

TOOL = {
    "name": "show_words",
    "description": "The words of the LAST utterance to show on the screen behind its speaker (may be empty).",
    "input_schema": {
        "type": "object",
        "properties": {
            "words": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "phrase": {"type": "string",
                                   "description": "1-3 consecutive words copied exactly from the last utterance"},
                        "style": {"type": "string", "enum": list(STYLES)},
                        "strength": {"type": "number", "description": "0 to 4, like VADER"},
                        "addressed": {"type": "boolean", "description": "aimed at the other person"},
                        "reason": {"type": "string", "description": "a few words why"},
                    },
                    "required": ["phrase", "style", "strength", "addressed", "reason"],
                },
            },
        },
        "required": ["words"],
    },
}


class ClaudeError(Exception):
    """fatal=True: wrong key / model / request - retrying will not help."""

    def __init__(self, msg: str, fatal: bool = False):
        super().__init__(msg)
        self.fatal = fatal


def load_key() -> str | None:
    key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    if not key and KEY_FILE.exists():
        key = KEY_FILE.read_text(encoding="utf-8").strip()
    return key or None


class ClaudeAnalyzer:
    def __init__(self, key: str, model: str = DEFAULT_MODEL, prompt_file: Path = PROMPT_FILE,
                 max_words: int = 3, timeout: float = 5.0, url: str = API_URL):
        self.key, self.model, self.max_words, self.timeout, self.url = key, model, max_words, timeout, url
        self.prompt_file = Path(prompt_file)
        self.prompt = self.prompt_file.read_text(encoding="utf-8")
        self.prompt_id = hashlib.sha256(self.prompt.encode("utf-8")).hexdigest()[:12]   # logged: which version
        self.requests = self.failures = self.tokens_in = self.tokens_out = 0

    # ------------------------------------------------------------------ the request
    def ask(self, history: list[tuple[str, str]], speaker: str, text: str) -> dict:
        """Blocking HTTP request (the bridge runs it in a thread). Returns {"words": [...], "latency": s, ...}."""
        lines = [f"{s}: {t}" for s, t in history]
        msg = ("Conversation so far (oldest first):\n" + ("\n".join(lines) if lines else "(nothing yet)")
               + f"\n\nLast utterance, by {speaker}:\n\"{text}\"\n\nReturn at most {self.max_words} words or phrases.")
        body = {"model": self.model, "max_tokens": 400, "system": self.prompt,
                "messages": [{"role": "user", "content": msg}],
                "tools": [TOOL], "tool_choice": {"type": "tool", "name": TOOL["name"]}}
        req = urllib.request.Request(self.url, data=json.dumps(body).encode("utf-8"), method="POST", headers={
            "x-api-key": self.key, "anthropic-version": API_VERSION, "content-type": "application/json"})
        self.requests += 1
        t0 = time.monotonic()
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                data = json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            self.failures += 1
            detail = ""
            try:
                detail = json.loads(e.read().decode("utf-8")).get("error", {}).get("message", "")
            except Exception:  # noqa: BLE001
                pass
            if e.code == 401:
                raise ClaudeError("the API key is not valid (401)", fatal=True) from None
            if e.code in (400, 403, 404):
                raise ClaudeError(f"request refused ({e.code}): {detail}", fatal=True) from None
            raise ClaudeError(f"HTTP {e.code} {detail}".strip()) from None   # 429 rate limit, 5xx/529 overloaded
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            self.failures += 1
            reason = getattr(e, "reason", e)
            raise ClaudeError(f"no answer ({type(reason).__name__}: {reason}) - internet?") from None
        latency = time.monotonic() - t0

        usage = data.get("usage") or {}
        self.tokens_in += int(usage.get("input_tokens") or 0) + int(usage.get("cache_read_input_tokens") or 0)
        self.tokens_out += int(usage.get("output_tokens") or 0)
        block = next((b for b in data.get("content") or [] if b.get("type") == "tool_use"), None)
        if block is None:
            self.failures += 1
            raise ClaudeError(f"answer without words (stop_reason {data.get('stop_reason')})")
        words = (block.get("input") or {}).get("words")
        if not isinstance(words, list):
            self.failures += 1
            raise ClaudeError("answer in an unexpected format")
        return {"words": words, "latency": round(latency, 2), "usage": usage, "message": msg}

    # ------------------------------------------------------------------ answer -> bubbles
    def to_candidates(self, toks: list[str], words: list) -> tuple[list[Candidate], list[dict]]:
        """Check Claude's answer against what was really said. Returns (candidates, rejected items with reason)."""
        out, bad, used = [], [], set()
        for item in words:
            if not isinstance(item, dict):
                bad.append({"item": item, "why": "not an object"})
                continue
            ptoks = tokenize(str(item.get("phrase", "")))
            style = str(item.get("style", "")).upper()
            if not ptoks:
                bad.append({**item, "why": "empty"})
                continue
            if style not in STYLES:
                bad.append({**item, "why": "unknown style"})
                continue
            start = find(toks, ptoks, used)
            if start is None:        # Claude must never put a word on the screen that nobody said
                bad.append({**item, "why": "not in the utterance"})
                continue
            if len(out) >= self.max_words:
                bad.append({**item, "why": "too many"})
                continue
            end = start + len(ptoks)
            used.update(range(start, end))
            try:
                strength = max(0.0, min(4.0, float(item.get("strength", 1.0))))
            except (TypeError, ValueError):
                strength = 1.0
            word = " ".join(toks[start:end])
            out.append(Candidate(start, end, word, word, style, round(strength, 2), None, [], "claude",
                                 addressed=bool(item.get("addressed")), explanation=str(item.get("reason", ""))[:120]))
        return out, bad

    def cost(self) -> float | None:
        p = PRICES.get(self.model)
        return None if p is None else (self.tokens_in * p[0] + self.tokens_out * p[1]) / 1e6

    def summary(self) -> str:
        c = self.cost()
        return (f"{self.requests} requests ({self.failures} failed), {self.tokens_in} input + {self.tokens_out} output "
                f"tokens" + (f", about ${c:.3f}" if c is not None else ""))


def find(toks: list[str], ptoks: list[str], used: set[int]) -> int | None:
    """First position where the phrase occurs in the utterance, not overlapping words already taken."""
    n = len(ptoks)
    for i in range(len(toks) - n + 1):
        if toks[i:i + n] == ptoks and not used.intersection(range(i, i + n)):
            return i
    return None


def missing_key_message() -> str:
    return ("No Claude API key found.\n"
            "  1. Create a key at https://console.anthropic.com  (API usage is paid separately from a Claude.ai plan)\n"
            f"  2. Put it into the file  {KEY_FILE}  (one line, nothing else)\n"
            "     or set the environment variable ANTHROPIC_API_KEY.\n"
            "  The key file is in .gitignore: never commit it, never send it to anyone.")


if __name__ == "__main__":
    key = load_key()
    if not key:
        sys.exit(missing_key_message())
    ca = ClaudeAnalyzer(key)
    history: list[tuple[str, str]] = []
    for i, sentence in enumerate(sys.argv[1:] or ["you are so stupid", "thank you that is a really great idea"]):
        speaker = "AB"[i % 2]
        res = ca.ask(history[-6:], speaker, sentence)
        cands, bad = ca.to_candidates(tokenize(sentence), res["words"])
        print(f"{speaker}: {sentence}   ({res['latency']} s)")
        for c in cands:
            print(f"   {c.word!r:<20} {c.style:<10} strength {c.strength:<4} "
                  f"{'to the other person ' if c.addressed else ''}- {c.explanation}")
        for b in bad:
            print(f"   (ignored {b.get('phrase')!r}: {b['why']})")
        history.append((speaker, sentence))
    print(ca.summary())
