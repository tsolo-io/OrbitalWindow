# SPDX-FileCopyrightText: 2026 Tsolo.io
#
# SPDX-License-Identifier: Apache-2.0

"""Test an option of an autotune run (runs inside the ow-bench image, #122, ADR 0053).

Three tests, as agents use the model:
1. **First word:** one request alone with a prompt of ``FIRST_WORD_TOKENS``; seconds until the
   first token comes back (streamed).
2. **Load:** every session at the same time sends a prompt that fills ``LOAD_SHARE`` of its tokens,
   as two coding agents with long conversations do (#120). Each failed request counts.
3. **Speed:** every session at the same time asks for a long answer; tokens/s of each session and of
   all together.

Each prompt is different, so no session reuses the cache of another. Thinking is switched off
(``enable_thinking``), so the speed counts the answer. The tokens of a prompt are measured with a
small prompt first: the model's own tokenizer decides.

Usage: python load.py <model> <base_url> <sessions> <tokens> <out_dir>   (OPENAI_API_KEY set)
Writes ``results.json``: errors, error, first_word_seconds, session_tokens_per_second,
total_tokens_per_second, prompt_tokens.
"""

import json
import os
import random
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import openai

FIRST_WORD_TOKENS = 32_768
LOAD_SHARE = 0.9
ANSWER_TOKENS = 512
TIMEOUT = 1800.0
NO_THINKING = {"chat_template_kwargs": {"enable_thinking": False}}


def text(seed: int, lines: int) -> str:
    """Return a log of ``lines`` lines and a question about it, different for each seed."""
    rng = random.Random(seed)
    rows = [f"Session {seed}. Read the log, then answer the question at the end."]
    rows += [
        f"log {n}: sensor {rng.randint(1000, 9999)} read {rng.randint(0, 99999)}"
        for n in range(lines)
    ]
    rows.append("Question: what is the sensor number on log line 7? Answer with the number only.")
    return "\n".join(rows)


def ask(client: openai.OpenAI, model: str, prompt: str, max_tokens: int) -> dict:
    """Send one chat request; return its tokens and time, or the error."""
    start = time.monotonic()
    try:
        answer = client.chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": prompt}],
            max_tokens=max_tokens,
            temperature=0,
            extra_body=NO_THINKING,
        )
    except openai.OpenAIError as exc:
        return {"error": str(exc)[:300], "seconds": time.monotonic() - start}
    usage = answer.usage
    return {
        "error": "",
        "seconds": time.monotonic() - start,
        "prompt_tokens": usage.prompt_tokens if usage else 0,
        "completion_tokens": usage.completion_tokens if usage else 0,
    }


def first_word(client: openai.OpenAI, model: str, prompt: str) -> float:
    """Return the seconds until the first token of a streamed answer."""
    start = time.monotonic()
    stream = client.chat.completions.create(
        model=model,
        messages=[{"role": "user", "content": prompt}],
        max_tokens=16,
        temperature=0,
        stream=True,
        extra_body=NO_THINKING,
    )
    for chunk in stream:
        if chunk.choices and (chunk.choices[0].delta.content or "").strip():
            seconds = time.monotonic() - start
            stream.close()
            return seconds
    return time.monotonic() - start


def main(model: str, base_url: str, sessions: int, tokens: int, out_dir: str) -> None:
    """Run the three tests and write results.json."""
    client = openai.OpenAI(base_url=base_url, api_key=os.environ["OPENAI_API_KEY"], timeout=TIMEOUT)
    results: dict = {"errors": 0, "error": ""}
    probe = ask(client, model, text(0, 500), 8)
    if probe["error"]:
        raise SystemExit(f"The model did not answer: {probe['error']}")
    per_line = max(probe["prompt_tokens"] / 500, 1.0)

    def lines(count: int) -> int:
        return int(count / per_line)

    results["first_word_seconds"] = first_word(
        client, model, text(1, lines(min(FIRST_WORD_TOKENS, tokens * LOAD_SHARE)))
    )
    with ThreadPoolExecutor(sessions) as pool:
        loads = list(
            pool.map(
                lambda n: ask(client, model, text(100 + n, lines(tokens * LOAD_SHARE)), 64),
                range(sessions),
            )
        )
    failed = [entry for entry in loads if entry["error"]]
    results["errors"] = len(failed)
    results["error"] = failed[0]["error"] if failed else ""
    results["prompt_tokens"] = max((entry.get("prompt_tokens", 0) for entry in loads), default=0)
    story = "Write a long, detailed story about a geologist who maps a new valley. Story {}."
    start = time.monotonic()
    with ThreadPoolExecutor(sessions) as pool:
        speeds = list(
            pool.map(lambda n: ask(client, model, story.format(n), ANSWER_TOKENS), range(sessions))
        )
    wall = time.monotonic() - start
    done = [entry for entry in speeds if not entry["error"]]
    results["errors"] += len(speeds) - len(done)
    if done:
        results["session_tokens_per_second"] = sum(
            entry["completion_tokens"] / entry["seconds"] for entry in done
        ) / len(done)
        results["total_tokens_per_second"] = sum(e["completion_tokens"] for e in done) / wall
    with open(os.path.join(out_dir, "results.json"), "w") as out:
        json.dump(results, out)


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2], int(sys.argv[3]), int(sys.argv[4]), sys.argv[5])
