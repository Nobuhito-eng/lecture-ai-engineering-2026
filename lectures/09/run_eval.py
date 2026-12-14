"""Run the open-quri demo API with an identical set of single-turn questions.

The trace logs include course material excerpts. Keep the output directory private.
"""

import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import sqlite3
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone


MODEL = "gemini-3.5-flash-lite"
PROMPT_FILE = "packages/chat-core/src/quri_chat_core/infrastructure/pydantic_ai_engine.py"
RETRIEVER_FILE = "apps/demo-api/src/infrastructure/retrieval/sqlite_retriever.py"
PROMPT_OLD = r'"and separate the material-grounded part from the general-knowledge supplement.\n"'
PROMPT_NEW = PROMPT_OLD.replace(
    r"\n",
    r" Even when the materials support most of the answer, label any step, command, or recommendation that does not appear in the retrieved materials as a general-knowledge supplement.\n",
)
VECTOR_OLD = "def __init__(self, conn: sqlite3.Connection, embedder: Embedder, *, top_k: int = 5):"
VECTOR_NEW = VECTOR_OLD.replace("top_k: int = 5", "top_k: int = 3")
KEYWORD_OLD = "def __init__(self, conn: sqlite3.Connection, *, top_k: int = 5):"
KEYWORD_NEW = KEYWORD_OLD.replace("top_k: int = 5", "top_k: int = 3")


def sha256(path):
    result = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            result.update(block)
    return result.hexdigest()


def git(root, *args):
    return subprocess.check_output(
        ["git", *args], cwd=root, text=False, stderr=subprocess.DEVNULL
    )


def replace_once(text, old, new):
    if text.count(old) != 1:
        raise ValueError("Expected one exact occurrence of experimental target")
    return text.replace(old, new)


def condition_sources(root, phase, implementation_change=None, advanced_retriever="vector"):
    paths = (PROMPT_FILE, RETRIEVER_FILE)
    originals = {}
    modified = {}
    for rel in paths:
        path = root / rel
        actual = path.read_bytes()
        committed = git(root, "show", f"HEAD:{rel}")
        if actual != committed:
            raise RuntimeError(f"Unexpected local modification: {rel}")
        originals[path] = actual
        modified[path] = actual
    changes = {
        "implementation": (PROMPT_FILE, PROMPT_OLD, PROMPT_NEW),
        "advanced": (
            (RETRIEVER_FILE, KEYWORD_OLD, KEYWORD_NEW)
            if advanced_retriever == "keyword"
            else (RETRIEVER_FILE, VECTOR_OLD, VECTOR_NEW)
        ),
    }
    if implementation_change is not None:
        rel = implementation_change["path"]
        if rel not in paths:
            raise ValueError("Implementation target must be the prompt or retriever module")
        old, new = implementation_change["old"], implementation_change["new"]
        if not old or old == new or "\n" in old or "\n" in new:
            raise ValueError("Implementation must replace one exact source line or line fragment")
        changes["implementation"] = (rel, old, new)
    change = None
    if phase in changes:
        rel, old, new = changes[phase]
        path = root / rel
        modified[path] = replace_once(originals[path].decode("utf-8"), old, new).encode("utf-8")
        change = {"path": rel, "old": old, "new": new}
    return originals, modified, change


def json_write(path, data):
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def append_jsonl(path, data):
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(data, ensure_ascii=False) + "\n")
        f.flush()
        os.fsync(f.fileno())


def read_jsonl(path):
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def request(url, body=None, timeout=180):
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json", "Accept": "text/event-stream"} if data else {}
    with urllib.request.urlopen(urllib.request.Request(url, data=data, headers=headers), timeout=timeout) as response:
        return response.read()


def wait_for_server(proc, base_url, seconds=90):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if proc.poll() is not None:
            raise RuntimeError(f"Demo API exited with status {proc.returncode}; inspect private server log")
        try:
            api_schema = json.loads(request(base_url + "/openapi.json", timeout=2))
            if "/v1/chat" in api_schema["paths"]:
                return
        except (urllib.error.URLError, TimeoutError):
            pass
        time.sleep(1)
    raise TimeoutError("Demo API did not become ready")


def stop_server(proc):
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)


def enrich_sources(record, db):
    calls = record.get("tool_calls") or []
    block_ids = {r["block_id"] for call in calls for r in call.get("results", [])}
    block_ids.update(c["block_id"] for c in record.get("citations", []))
    sources = {}
    for block_id in sorted(block_ids):
        row = db.execute(
            "SELECT m.title, b.page_number, m.lecture_slug "
            "FROM blocks b JOIN materials m ON b.material_id=m.id WHERE b.id=?",
            (block_id,),
        ).fetchone()
        if row:
            sources[block_id] = {"title": row[0], "page_number": row[1], "lecture_slug": row[2]}
    return sources


class AttemptFailed(Exception):
    def __init__(self, kind, retryable=True):
        super().__init__(kind)
        self.kind = kind
        self.retryable = retryable


def send_case(case, base_url, trace_path, model):
    payload = {
        "message": case["question"],
        "thread_id": None,
        "request_token": str(uuid.uuid4()),
        "scope": case.get("scope"),
    }
    start_offset = trace_path.stat().st_size if trace_path.exists() else 0
    started = time.monotonic()
    body = b""
    try:
        body = request(base_url + "/v1/chat", payload)
    except urllib.error.HTTPError as exc:
        raise AttemptFailed(f"HTTP_{exc.code}", exc.code in (429, 500, 502, 503, 504)) from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise AttemptFailed(type(exc).__name__) from None
    wall_elapsed = time.monotonic() - started
    # Trace is appended only after the engine has finished and the conversation is saved.
    if not trace_path.exists():
        raise AttemptFailed("missing_trace")
    with trace_path.open("rb") as stream:
        stream.seek(start_offset)
        new_lines = stream.read().splitlines()
    traces = [json.loads(l) for l in new_lines if l.strip()]
    candidates = [r for r in traces if r.get("question") == case["question"]]
    if len(candidates) != 1:
        if b'"type":"error"' in body or b'"type": "error"' in body:
            raise AttemptFailed("SSE_error_without_trace")
        raise AttemptFailed("missing_or_ambiguous_trace")
    record = candidates[0]
    if record.get("versions", {}).get("model") != model:
        raise AttemptFailed("unexpected_model", False)
    if not str(record.get("answer", "")).strip():
        raise AttemptFailed("empty_answer")
    if not record.get("versions", {}).get("system_prompt_sha256"):
        raise AttemptFailed("missing_prompt_version", False)
    usage = record.get("usage", {})
    if any(not isinstance(usage.get(k), int) or usage[k] < 0 for k in ("input_tokens", "output_tokens")):
        raise AttemptFailed("invalid_token_usage", False)
    elapsed = record.get("elapsed_s")
    if not isinstance(elapsed, (int, float)) or not math.isfinite(elapsed) or elapsed < 0:
        raise AttemptFailed("invalid_elapsed", False)
    return record, round(wall_elapsed, 3)


def build_summary(path, requested_ids):
    records = read_jsonl(path)
    counts = len(records)
    if counts != len({r["id"] for r in records}):
        raise RuntimeError("Duplicate completed case")
    return {
        "requested": len(requested_ids),
        "completed": counts,
        "missing_ids": [i for i in requested_ids if i not in {r["id"] for r in records}],
        "elapsed_s": round(sum(r["trace"]["elapsed_s"] for r in records), 3),
        "input_tokens": sum(r["trace"]["usage"]["input_tokens"] for r in records),
        "output_tokens": sum(r["trace"]["usage"]["output_tokens"] for r in records),
        "prompt_hashes": sorted({r["trace"]["versions"]["system_prompt_sha256"] for r in records}),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, type=Path, help="Clean open-quri checkout")
    parser.add_argument("--cases", required=True, type=Path)
    parser.add_argument("--index", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path, help="Private directory, outside public repo")
    parser.add_argument("--phase", choices=("baseline", "implementation", "advanced"), required=True)
    parser.add_argument("--ids", nargs="+", help="Required for implementation: selected failed + control question")
    parser.add_argument("--implementation-change", type=Path, help="Optional JSON with path, old, new for one evidence-based replacement")
    parser.add_argument("--advanced-retriever", choices=("keyword", "vector"), default="vector", help="Advanced phase: reduce only this retriever's top_k from 5 to 3")
    parser.add_argument("--defer-ids", nargs="+", help="Keep these IDs in the fixed evaluation set but send them after the other cases")
    parser.add_argument("--continue-on-error", action="store_true", help="After retries are exhausted for a transient error, proceed to subsequent cases")
    parser.add_argument("--interval", type=float, default=30.0)
    parser.add_argument("--retry-wait", type=float, default=65.0)
    parser.add_argument("--port", type=int, default=18001)
    parser.add_argument("--model", default=MODEL)
    args = parser.parse_args()
    if args.interval < 0 or args.retry_wait < 0:
        parser.error("Wait times must be nonnegative")
    if args.phase == "implementation" and (not args.ids or len(args.ids) != 2):
        parser.error("Implementation requires exactly two selected IDs")
    if args.phase != "implementation" and args.ids:
        parser.error("Baseline and advanced must use the complete question set")
    if args.phase != "implementation" and args.implementation_change:
        parser.error("This replacement is only for the implementation phase")
    if args.phase != "advanced" and args.advanced_retriever != "vector":
        parser.error("The advanced retriever override applies only to the advanced phase")
    if not os.environ.get("GEMINI_API_KEY"):
        raise RuntimeError("GEMINI_API_KEY must be present in the runtime environment")
    root = args.repo.resolve(strict=True)
    index = args.index.resolve(strict=True)
    cases_path = args.cases.resolve(strict=True)
    case_rows = json.loads(cases_path.read_text(encoding="utf-8-sig"))
    all_ids = [r["id"] for r in case_rows]
    if len(all_ids) < 20 or len(all_ids) != len(set(all_ids)):
        raise ValueError("Need at least 20 unique case IDs")
    if args.ids and not set(args.ids).issubset(all_ids):
        raise ValueError("Selected ID missing from cases")
    cases = [row for row in case_rows if not args.ids or row["id"] in args.ids]
    requested_ids = [r["id"] for r in cases]
    deferred = set(args.defer_ids or [])
    if not deferred.issubset(requested_ids):
        parser.error("Deferred IDs must belong to this phase's evaluation set")
    cases.sort(key=lambda row: row["id"] in deferred)
    out = args.output.resolve() / args.phase
    out.mkdir(parents=True, exist_ok=True)
    trace_path = out / "traces.jsonl"
    records_path = out / "records.jsonl"
    manifest_file = out / "manifest.json"
    summary_file = out / "summary.json"
    implementation_change = json.loads(args.implementation_change.read_text(encoding="utf-8-sig")) if args.implementation_change else None
    originals, modified, change = condition_sources(root, args.phase, implementation_change, args.advanced_retriever)
    identity = {
        "phase": args.phase,
        "model": args.model,
        "llm_provider": "gemini",
        "index_sha256": sha256(index),
        "eval_set_sha256": sha256(cases_path),
        "open_quri_commit": git(root, "rev-parse", "HEAD").decode().strip(),
        "requested_ids": requested_ids,
        "fresh_thread": True,
        "keywords_top_k": (3 if args.phase == "advanced" and args.advanced_retriever == "keyword" else 5) if args.implementation_change is None else None,
        "vector_top_k": (3 if args.phase == "advanced" and args.advanced_retriever == "vector" else 5) if args.implementation_change is None else None,
        "change": change,
        "sources": {str(p.relative_to(root)): hashlib.sha256(contents).hexdigest() for p, contents in modified.items()},
    }
    if manifest_file.exists():
        saved = json.loads(manifest_file.read_text(encoding="utf-8"))
        saved.setdefault("change", change)
        if saved != identity:
            raise RuntimeError("Saved condition differs; choose a new output directory")
        json_write(manifest_file, identity)
    else:
        if records_path.exists():
            raise RuntimeError("Prior records are missing condition metadata")
        json_write(manifest_file, identity)
    done = {r["id"] for r in read_jsonl(records_path)}
    if not done.issubset(requested_ids):
        raise RuntimeError("Completed records include unexpected question IDs")
    if done == set(requested_ids):
        print("All cases already completed", flush=True)
        json_write(summary_file, build_summary(records_path, requested_ids))
        return 0
    env = dict(os.environ)
    env.update(
        LLM_PROVIDER="gemini",
        ANSWER_AGENT_MODEL_NAME=args.model,
        INDEX_DB_PATH=str(index),
        CHAT_DB_PATH=str(out / "chat.sqlite"),
        QURI_TRACE="1",
        QURI_TRACE_FILE=str(trace_path),
        PUBLIC_BASE_URL=f"http://127.0.0.1:{args.port}",
    )
    db = sqlite3.connect(index.as_uri() + "?mode=ro&immutable=1", uri=True)
    base_url = f"http://127.0.0.1:{args.port}"
    result = 0
    stop_now = False
    try:
        with socket.socket() as probe:
            if probe.connect_ex(("127.0.0.1", args.port)) == 0:
                raise RuntimeError("The requested loopback port is already in use")
        for path, contents in modified.items():
            if contents != originals[path]:
                path.write_bytes(contents)
        with (out / "server.log").open("ab") as log:
            process = subprocess.Popen(
                [sys.executable, "-m", "uvicorn", "src.main:create_app", "--factory", "--host", "127.0.0.1", "--port", str(args.port)],
                cwd=root / "apps" / "demo-api",
                env=env,
                stdout=log,
                stderr=subprocess.STDOUT,
            )
            try:
                wait_for_server(process, base_url)
                last_start = None
                for case in cases:
                    case_id = case["id"]
                    if case_id in done:
                        continue
                    for attempt in (1, 2):
                        if last_start is not None:
                            time.sleep(max(0, args.interval - (time.monotonic() - last_start)))
                        last_start = time.monotonic()
                        print(f"{args.phase} {case_id} attempt {attempt}", flush=True)
                        try:
                            trace, wall = send_case(case, base_url, trace_path, args.model)
                        except AttemptFailed as exc:
                            append_jsonl(out / "attempt_errors.jsonl", {
                                "id": case_id, "attempt": attempt, "kind": exc.kind,
                                "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                            })
                            print(f"{args.phase} {case_id}: {exc.kind}", flush=True)
                            if attempt == 2 or not exc.retryable:
                                result = 2
                                stop_now = not args.continue_on_error or not exc.retryable
                                break
                            time.sleep(args.retry_wait)
                        else:
                            append_jsonl(records_path, {
                                "id": case_id, "question": case["question"],
                                "scope": case.get("scope"), "wall_elapsed_s": wall,
                                "trace": trace, "sources": enrich_sources(trace, db),
                            })
                            done.add(case_id)
                            json_write(summary_file, build_summary(records_path, requested_ids))
                            print(f"OK {len(done)}/{len(cases)} {case_id} {trace['elapsed_s']}s {trace['usage']}", flush=True)
                            break
                    if stop_now:
                        break
                    if case_id not in done:
                        time.sleep(args.retry_wait)
            finally:
                stop_server(process)
    finally:
        db.close()
        for path, original in originals.items():
            if path.read_bytes() != original:
                path.write_bytes(original)
        json_write(summary_file, build_summary(records_path, requested_ids))
    return result


if __name__ == "__main__":
    raise SystemExit(main())
