#!/usr/bin/env python3
"""Summarize a saved transcript with a local Ollama model. Nothing leaves this machine.

    python3 tools/summarize_local.py transcripts/20261125-0100.txt      # -> transcripts/20261125-0100-summary.md
    python3 tools/summarize_local.py transcripts/x.txt --plan           # show the plan, do not call the model

A transcript that fits the model's context window goes in one pass. A longer one is split at sentence
boundaries, every part is condensed into timestamped notes, and the notes are merged into the final summary
with the same prompt file (prompts/summarize.txt), so the section layout is defined in exactly one place.
Standard library only. ./summarize.sh wraps this script and loads config.env first.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

DEFAULT_URL = "http://127.0.0.1:11434"
DEFAULT_MODEL = "qwen3:8b"  # same fallback as live_subs.py; override with SUMMARY_MODEL or OLLAMA_MODEL
DEFAULT_NUM_CTX = 32768  # override with SUMMARY_NUM_CTX; a bigger window keeps longer transcripts in one pass
KEEP_ALIVE = "5m"

FILL = 0.85  # share of num_ctx that prompt + answer may occupy; the rest absorbs token-estimate error
ANSWER_TOKENS = 8192  # output cap for the final summary
NOTES_TOKENS = 2200  # output cap for the notes of one part
CHUNK_CAP = 20000  # never feed more than this many (estimated) transcript tokens into one part
MAX_REDUCE_ROUNDS = 4
READ_TIMEOUT = 900  # seconds without a byte from Ollama (prefill of a big prompt is silent)

TS_RE = re.compile(r"^\[(\d{1,2}:\d\d:\d\d)\]")
STATS_RE = re.compile(r"^\s+seg \d")  # "   seg 2.8s · asr 0.5s · ..." timing line under every sentence

SINGLE_TEMPLATE = """{spec}

<transcript>
{transcript}
</transcript>

（逐字稿到此結束。請依開頭指定的章節輸出摘要，只輸出摘要本身。）"""

NOTES_TEMPLATE = """【背景】我要把一份很長的逐字稿整理成摘要。最終摘要的格式要求如下（只供你判斷哪些資訊值得保留；現在不要輸出摘要）：
<format>
{spec}
</format>

【你現在的工作】下面只是整份逐字稿的第 {i}/{n} 段（時間 {span}）。請只針對這一段，整理之後寫最終摘要需要的素材筆記：
- 用繁體中文（台灣用語）條列，依上面各章節的分類歸類；沒有內容的章節直接省略。
- 每一條結尾附上來源時間戳，格式 [HH:MM:SS]，必須照抄逐字稿裡出現過的時間，不可自己編。
- 人名、數字、日期、版本號、產品名、專有名詞照原樣保留；技術名詞、縮寫保留英文。
- 語音辨識疑似有誤、數字或名稱不確定、翻譯語意不通的地方，另列一類「可疑」，附時間戳與一句話的疑點；沒有具體依據就不要列。
- 只寫逐字稿裡有的資訊，不要推測或補充；不要寫開場白或結語，不要輸出最終摘要；控制在 {limit} 字以內。

<transcript>
{transcript}
</transcript>

（這一段逐字稿到此結束。只輸出素材筆記。）"""

MERGE_NOTE = """【注意】逐字稿太長，已先分段整理成素材筆記（依時間順序，每條已附時間戳）。下面 <notes> 內的內容取代原本的逐字稿，原提示中關於逐字稿格式的描述不適用於它。請照後面的格式要求輸出最終摘要：
- 合併重複或前後呼應的項目，保留時間戳；「可疑」類只保留有具體疑點的。
- 不要把「第 i/n 段」這類筆記標記寫進摘要。
- 筆記裡沒有的資訊不要補。

"""

MERGE_TEMPLATE = """{note}{spec}

<notes>
{notes}
</notes>

（筆記到此結束。請依上面指定的章節輸出摘要，只輸出摘要本身。）"""

CONDENSE_TEMPLATE = """下面是同一份逐字稿依時間順序整理出的多段素材筆記。請合併成一份更精簡的筆記：保留所有決策、待辦（負責人、期限）、數字、人名、專有名詞與每一條的時間戳 [HH:MM:SS]，合併重複的內容，沿用原本的分類。只用繁體中文輸出筆記本身，不要開場白或結語，控制在 {limit} 字以內。

<notes>
{notes}
</notes>"""


class OllamaError(RuntimeError):
    """Anything that stops the summary: connection, model, HTTP error or empty output."""


@dataclass
class Segment:
    start: str  # "HH:MM:SS" of the sentence; "" when the file carries no timestamps
    text: str


@dataclass
class Plan:
    chunks: list[list[Segment]]  # a single chunk means one pass
    total: int  # estimated transcript tokens

    @property
    def single(self) -> bool:
        return len(self.chunks) == 1


def log(msg: str = "") -> None:
    print(msg, file=sys.stderr, flush=True)


def fmt_duration(seconds: float) -> str:
    seconds = int(round(seconds))
    return f"{seconds // 60} min {seconds % 60:02d} s" if seconds >= 60 else f"{seconds} s"


def est_tokens(text: str) -> int:
    """Rough token count for mixed English/CJK text; calibrated on Qwen with a ~20% safety margin."""
    ascii_chars = len(text.encode("ascii", "ignore"))
    return int(ascii_chars / 3.2 + (len(text) - ascii_chars) * 1.2) + 1


def parse_segments(raw: str) -> list[Segment]:
    """Split a saved transcript into sentences, dropping the per-sentence timing lines."""
    segments: list[Segment] = []
    lines: list[str] = []
    start = ""
    for line in raw.splitlines():
        if STATS_RE.match(line):
            continue
        m = TS_RE.match(line)
        if m:
            if lines:
                segments.append(Segment(start, "\n".join(lines).strip()))
            lines, start = [line], m.group(1)
        elif line.strip() or lines:
            lines.append(line)
    if lines:
        segments.append(Segment(start, "\n".join(lines).strip()))
    return [s for s in segments if s.text]


def split_oversized(seg: Segment, budget: int) -> list[Segment]:
    """A text without timestamps arrives as one huge segment; cut it at line boundaries."""
    if est_tokens(seg.text) <= budget:
        return [seg]
    pieces: list[Segment] = []
    lines: list[str] = []
    used = 0
    for line in seg.text.splitlines():
        t = est_tokens(line) + 1
        if lines and used + t > budget:
            pieces.append(Segment(seg.start, "\n".join(lines)))
            lines, used = [], 0
        lines.append(line)
        used += t
    if lines:
        pieces.append(Segment(seg.start, "\n".join(lines)))
    return pieces


def make_chunks(segs: list[Segment], budget: int, parts: int) -> list[list[Segment]]:
    """Greedy split into about `parts` even chunks, none above `budget` tokens."""
    items = [p for s in segs for p in split_oversized(s, budget)]
    total = sum(est_tokens(s.text) + 1 for s in items)
    limit = min(budget, int(total / parts * 1.05) + 1)
    chunks: list[list[Segment]] = []
    cur: list[Segment] = []
    used = 0
    for s in items:
        t = est_tokens(s.text) + 1
        if cur and used + t > limit:
            chunks.append(cur)
            cur, used = [], 0
        cur.append(s)
        used += t
    if cur:
        chunks.append(cur)
    return chunks


def make_plan(segs: list[Segment], spec_tokens: int, num_ctx: int, chunk_tokens: int | None) -> Plan:
    total = sum(est_tokens(s.text) + 1 for s in segs)
    window = int(num_ctx * FILL)
    single_room = window - ANSWER_TOKENS - spec_tokens - 300
    if total <= single_room and (chunk_tokens is None or total <= chunk_tokens):
        return Plan([segs], total)
    budget = min(window - NOTES_TOKENS - spec_tokens - 500, CHUNK_CAP)
    if chunk_tokens is not None:
        budget = min(budget, chunk_tokens)
    if budget < 1000:
        raise ValueError(f"num_ctx {num_ctx} leaves too little room for a transcript part; use at least 16384")
    parts = max(2, math.ceil(total / budget))
    return Plan(make_chunks(segs, budget, parts), total)


def span_of(chunk: list[Segment]) -> str:
    stamps = [s.start for s in chunk if s.start]
    return f"{stamps[0]}-{stamps[-1]}" if stamps else ""


def join_text(chunk: list[Segment]) -> str:
    return "\n".join(s.text for s in chunk)


def clean(text: str) -> str:
    """Drop a stray reasoning block and a code fence wrapped around the whole answer."""
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()
    m = re.fullmatch(r"```(?:markdown|md)?[ \t]*\n(.*)\n```", text, flags=re.S)
    return m.group(1).strip() if m else text


class Ollama:
    def __init__(self, base_url: str, model: str, num_ctx: int):
        self.base = base_url.rstrip("/")
        self.model = model
        self.num_ctx = num_ctx

    def preflight(self) -> None:
        """Fail fast, before minutes of work, when Ollama is down or the model is missing."""
        try:
            with urllib.request.urlopen(self.base + "/api/tags", timeout=10) as resp:
                tags = json.load(resp)
        except (urllib.error.URLError, OSError, ValueError) as exc:
            reason = getattr(exc, "reason", exc)
            raise OllamaError(f"Cannot reach Ollama at {self.base}: {reason}. "
                              "Is it running? (open the Ollama app or run `ollama serve`)") from exc
        names = {m.get(k) for m in tags.get("models", []) for k in ("name", "model")}
        tagged = self.model if ":" in self.model.rsplit("/", 1)[-1] else self.model + ":latest"
        if self.model not in names and tagged not in names:
            raise OllamaError(f"Model {self.model} is not installed in Ollama. Run: ollama pull {self.model}")

    def _open(self, body: dict):
        for attempt in (0, 1):
            req = urllib.request.Request(self.base + "/api/chat", data=json.dumps(body).encode(),
                                         headers={"Content-Type": "application/json"})
            try:
                return urllib.request.urlopen(req, timeout=READ_TIMEOUT)
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode("utf-8", "replace").strip()
                if attempt == 0 and "think" in body and "think" in detail.lower():
                    body = {k: v for k, v in body.items() if k != "think"}  # model without a thinking switch
                    continue
                raise OllamaError(f"Ollama returned HTTP {exc.code}: {detail[:300]}") from exc
            except (urllib.error.URLError, OSError) as exc:
                reason = getattr(exc, "reason", exc)
                raise OllamaError(f"Cannot reach Ollama at {self.base}: {reason}") from exc
        raise OllamaError("unreachable")

    def chat(self, prompt: str, answer_tokens: int, label: str) -> tuple[str, dict]:
        body = {
            "model": self.model, "stream": True, "think": False, "keep_alive": KEEP_ALIVE,
            "messages": [{"role": "user", "content": prompt}],
            "options": {"num_ctx": self.num_ctx, "num_predict": answer_tokens, "temperature": 0.3,
                        "top_p": 0.9, "top_k": 20, "repeat_penalty": 1.05},
        }
        pieces: list[str] = []
        stats: dict = {}
        began = time.time()
        first_at = began
        shown = 0.0
        tty = sys.stderr.isatty()
        try:
            with self._open(body) as resp:
                for raw in resp:
                    raw = raw.strip()
                    if not raw:
                        continue
                    rec = json.loads(raw)
                    if rec.get("error"):
                        raise OllamaError(f"Ollama error: {rec['error']}")
                    piece = (rec.get("message") or {}).get("content") or ""
                    if piece:
                        now = time.time()
                        if not pieces:
                            first_at = now
                        pieces.append(piece)
                        if tty and now - shown >= 0.5:
                            shown = now
                            sys.stderr.write(f"\r\033[K    {label}: {len(pieces)} tokens "
                                             f"({len(pieces) / max(now - first_at, 0.001):.1f}/s)")
                            sys.stderr.flush()
                    if rec.get("done"):
                        stats = rec
        except (OSError, ValueError) as exc:  # socket timeout, reset connection, malformed stream
            raise OllamaError(f"Lost the connection to Ollama during {label}: {exc}") from exc
        finally:
            if tty:
                sys.stderr.write("\r\033[K")
        if stats.get("done_reason") == "length":
            log(f"    warning: {label} reached the output limit; the text may be cut off")
        if stats.get("prompt_eval_count", 0) >= int(self.num_ctx * 0.98):
            log(f"    warning: {label} filled the whole context window ({self.num_ctx} tokens); the start of the "
                "input may have been dropped. Raise --num-ctx or lower --chunk-tokens.")
        stats["wall_s"] = time.time() - began
        return "".join(pieces), stats


def describe(stats: dict) -> str:
    prompt_n = stats.get("prompt_eval_count", 0)
    out_n = stats.get("eval_count", 0)
    gen_s = stats.get("eval_duration", 0) / 1e9
    rate = f", {out_n / gen_s:.1f}/s" if gen_s > 0 else ""
    return f"prompt {prompt_n:,} tokens, output {out_n:,} tokens{rate}, {fmt_duration(stats.get('wall_s', 0))}"


def summarize(client: Ollama, spec: str, plan: Plan) -> tuple[str, str]:
    """Return (summary text, mode description)."""
    if plan.single:
        log("[1/1] Summarizing in one pass ...")
        text, stats = client.chat(SINGLE_TEMPLATE.format(spec=spec, transcript=join_text(plan.chunks[0])),
                                  ANSWER_TOKENS, "summary")
        log(f"      {describe(stats)}")
        return text, "one pass"

    n = len(plan.chunks)
    notes: list[str] = []
    for i, chunk in enumerate(plan.chunks, 1):
        span = span_of(chunk)
        tokens = sum(est_tokens(s.text) + 1 for s in chunk)
        limit = max(400, min(1500, tokens // 8))
        log(f"[{i}/{n}] Notes for {span or 'part ' + str(i)} (~{tokens:,} tokens, {len(chunk)} segments) ...")
        text, stats = client.chat(NOTES_TEMPLATE.format(spec=spec, i=i, n=n, span=span or "unknown",
                                                         limit=limit, transcript=join_text(chunk)),
                                  NOTES_TOKENS, f"notes {i}/{n}")
        text = clean(text)
        if not text:
            raise OllamaError(f"The model returned empty notes for part {i}/{n}")
        notes.append(f"### 第 {i}/{n} 段（{span}）\n{text}" if span else f"### 第 {i}/{n} 段\n{text}")
        log(f"      {describe(stats)}")

    room = int(client.num_ctx * FILL) - ANSWER_TOKENS - est_tokens(spec) - 500
    rounds = 0
    while sum(est_tokens(x) for x in notes) > room and rounds < MAX_REDUCE_ROUNDS:
        rounds += 1
        notes = condense(client, notes, room, rounds)

    log(f"[merge] Merging {n} parts of notes (~{sum(est_tokens(x) for x in notes):,} tokens) into the summary ...")
    prompt = MERGE_TEMPLATE.format(note=MERGE_NOTE, spec=spec, notes="\n\n".join(notes))
    text, stats = client.chat(prompt, ANSWER_TOKENS, "summary")
    log(f"      {describe(stats)}")
    return text, f"{n} parts + merge"


def condense(client: Ollama, notes: list[str], room: int, round_no: int) -> list[str]:
    """Shrink the notes when even they do not fit the window: merge neighbouring notes into shorter ones."""
    cap = max(room // 2, 2000)
    groups: list[list[str]] = []
    used = 0
    for note in notes:
        t = est_tokens(note)
        if groups and used + t <= cap:
            groups[-1].append(note)
            used += t
        else:
            groups.append([note])
            used = t
    log(f"[reduce {round_no}] Notes are still too long for one window; condensing {len(groups)} groups ...")
    out: list[str] = []
    for g, group in enumerate(groups, 1):
        joined = "\n\n".join(group)
        limit = max(500, len(joined) // 2)
        text, stats = client.chat(CONDENSE_TEMPLATE.format(limit=limit, notes=joined), NOTES_TOKENS,
                                  f"condense {g}/{len(groups)}")
        text = clean(text)
        out.append(text or joined)
        log(f"      {describe(stats)}")
    return out


def write_summary(out: Path, text: str, model: str, mode: str) -> None:
    footer = (f"\n\n<!-- Generated locally by {model} via Ollama ({mode}) on {time.strftime('%Y-%m-%d %H:%M')}; "
              "the transcript did not leave this machine. -->\n")
    tmp = out.with_name(out.name + ".part")
    tmp.write_text(text + footer, encoding="utf-8")
    if out.exists():
        backup = out.with_name(out.name + ".bak")
        os.replace(out, backup)
        log(f"Previous summary kept as {backup}")
    os.replace(tmp, out)


def env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        raise SystemExit(f"error: {name} must be an integer, got {raw!r}")


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Summarize a saved transcript with a local Ollama model (nothing leaves this machine).",
        epilog="Settings from the environment (config.env): OLLAMA_URL, OLLAMA_MODEL, SUMMARY_MODEL, SUMMARY_NUM_CTX.")
    p.add_argument("transcript", help="transcripts/<stamp>.txt")
    p.add_argument("-o", "--out", help="output file (default: <transcript>-summary.md next to the transcript)")
    p.add_argument("--model", default=os.environ.get("SUMMARY_MODEL") or os.environ.get("OLLAMA_MODEL") or DEFAULT_MODEL,
                   help="Ollama model (default: SUMMARY_MODEL, else OLLAMA_MODEL, else %s)" % DEFAULT_MODEL)
    p.add_argument("--ollama-url", default=os.environ.get("OLLAMA_URL") or DEFAULT_URL)
    p.add_argument("--num-ctx", type=int, default=env_int("SUMMARY_NUM_CTX", DEFAULT_NUM_CTX),
                   help="context window to request from Ollama (default %d; bigger = more in one pass, more memory)"
                        % DEFAULT_NUM_CTX)
    p.add_argument("--chunk-tokens", type=int, default=None,
                   help="force splitting into parts of at most this many (estimated) tokens")
    p.add_argument("--prompt", default=str(ROOT / "prompts" / "summarize.txt"), help="summary prompt file")
    p.add_argument("--plan", action="store_true", help="print how the transcript would be processed, then exit")
    return p.parse_args()


def main() -> int:
    args = parse_args()
    src = Path(args.transcript)
    if not src.is_file():
        log(f"error: transcript not found: {src}")
        return 2
    prompt_file = Path(args.prompt)
    if not prompt_file.is_file():
        log(f"error: prompt file not found: {prompt_file}")
        return 2
    if args.num_ctx < 16384:
        log("error: --num-ctx must be at least 16384 (the prompt, the notes and the answer all share the window)")
        return 2
    out = Path(args.out) if args.out else src.with_name(src.stem + "-summary.md")
    if not out.parent.is_dir():
        log(f"error: output directory does not exist: {out.parent}")
        return 2

    spec = prompt_file.read_text(encoding="utf-8").strip()
    segs = parse_segments(src.read_text(encoding="utf-8", errors="replace"))
    if not segs:
        log(f"error: {src} has no text to summarize")
        return 2
    try:
        plan = make_plan(segs, est_tokens(spec), args.num_ctx, args.chunk_tokens)
    except ValueError as exc:
        log(f"error: {exc}")
        return 2

    stamps = [s.start for s in segs if s.start]
    log(f"Model: {args.model}   Ollama: {args.ollama_url}   num_ctx: {args.num_ctx}")
    log(f"Transcript: {len(segs)} segments" + (f" ({stamps[0]}-{stamps[-1]})" if stamps else "")
        + f", ~{plan.total:,} tokens")
    if plan.single:
        log("Plan: one pass")
    else:
        sizes = ", ".join(f"~{sum(est_tokens(s.text) + 1 for s in c):,}" for c in plan.chunks)
        log(f"Plan: {len(plan.chunks)} parts ({sizes} tokens), then merge")
    if args.plan:
        return 0

    client = Ollama(args.ollama_url, args.model, args.num_ctx)
    began = time.time()
    try:
        client.preflight()
        text, mode = summarize(client, spec, plan)
        text = clean(text)
        if not text:
            raise OllamaError("The model returned an empty summary")
        write_summary(out, text, args.model, mode)
    except OllamaError as exc:
        log(f"error: {exc}")
        return 1
    except KeyboardInterrupt:
        log("Interrupted; no summary written.")
        return 130
    finally:
        part = out.with_name(out.name + ".part")
        if part.exists():
            part.unlink()
    print(f"Summary written to {out}")
    log(f"Done in {fmt_duration(time.time() - began)} (local model {args.model}, {mode}).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
