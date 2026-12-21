"""
The only file that talks to Gemini. To switch AI provider, replace this file.

Test your key:  python -m agent.gemini
"""
from __future__ import annotations

import os
import time

MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
WAIT_SECONDS = float(os.getenv("GEMINI_WAIT", "5"))   # stay under the free per-minute limit
MAX_TRIES = 4


class GeminiChat:
    """One conversation with the model, including the tools it may call."""

    def __init__(self, instructions: str, tools: list[dict]):
        from google import genai            # imported here so the tests don't need this package
        from google.genai import types

        key = os.getenv("GEMINI_API_KEY")
        if not key:
            raise SystemExit("GEMINI_API_KEY is not set. See step 3 of the guide.")
        self.types = types
        options = {"base_url": os.environ["GEMINI_BASE_URL"]} if os.getenv("GEMINI_BASE_URL") else None
        self.client = genai.Client(api_key=key, http_options=options)
        self.history = []
        self.config = types.GenerateContentConfig(
            system_instruction=instructions,
            temperature=0,
            tools=[types.Tool(function_declarations=[
                types.FunctionDeclaration(name=t["name"], description=t["description"],
                                          parameters_json_schema=t["parameters"])
                for t in tools])] if tools else None,
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
        )

    def send_text(self, text: str):
        self.history.append(self.types.Content(role="user", parts=[self.types.Part(text=text)]))
        return self._ask()

    def send_results(self, results: list[tuple[dict, dict]]):
        """Return tool results. Each item is (the call the model made, what the tool returned)."""
        parts = [self.types.Part(function_response=self.types.FunctionResponse(
            id=call["id"], name=call["name"], response=result)) for call, result in results]
        self.history.append(self.types.Content(role="user", parts=parts))
        return self._ask()

    def _ask(self):
        """Send the conversation. Returns (text, list of tool calls the model wants)."""
        from google.genai import errors

        for attempt in range(1, MAX_TRIES + 1):
            time.sleep(WAIT_SECONDS)
            try:
                reply = self.client.models.generate_content(
                    model=MODEL, contents=self.history, config=self.config)
                break
            except errors.APIError as exc:
                if exc.code not in (429, 500, 503) or attempt == MAX_TRIES:
                    raise
                print(f"    Gemini is busy or rate-limited ({exc.code}). Waiting {20 * attempt}s...")
                time.sleep(20 * attempt)
        if not reply.candidates or not reply.candidates[0].content:
            return "", []
        # Keep the reply exactly as it came; Gemini needs its own message back unchanged.
        self.history.append(reply.candidates[0].content)
        parts = reply.candidates[0].content.parts or []
        calls = [{"id": p.function_call.id, "name": p.function_call.name,
                  "args": dict(p.function_call.args or {})} for p in parts if p.function_call]
        text = " ".join(p.text for p in parts if p.text and not p.thought)
        return text, calls


if __name__ == "__main__":
    answer, _ = GeminiChat("You are a test.", []).send_text("Reply with exactly: key works")
    print(f"{MODEL} says: {answer}")
