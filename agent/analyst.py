"""Analyst agent v1: answers one business question about Olist orders from the marts (or, as an ablation, raw).

Usage (from the repo root):
    echo '{"question": "...", "answer_schema": {...}}' | python agent/analyst.py

Reads one JSON object {"question", "answer_schema"} from stdin and prints the full response on stdout: the analysis in
prose, then the JSON envelope of evals/ANSWER_FORMAT.md as the last ```json block. At exit it always writes one line
to stderr:  USAGE {"input_tokens": n, "output_tokens": n, "tool_calls": n, "model": s, "docs": s, "brief": s,
"scope": s}  (model, docs, brief and scope are null when the configuration below is invalid or was not read).

Configuration (ablations), from environment variables; unset or empty means the default, which is the v1 agent:
    ANALYST_MODEL   model id, must start with "claude-" (default claude-sonnet-5-5)
    ANALYST_DOCS    full (default): brief, docs/metrics.md, marts yml docs, ANSWER_FORMAT.md
                    schema: as full without docs/metrics.md (the marts yml docs, doc() blocks resolved, stay)
                    none: no documents; only the brief and ANSWER_FORMAT.md (tables via information_schema)
    ANALYST_BRIEF   full (default) | minimal: drops the rules between the rules markers of agent/BRIEF.md
                    (role, tool, limits and the answer-format instruction stay). In full mode only the marker
                    lines are removed.
    The lines of agent/BRIEF.md between docs markers (the document line of section 2, the relative-dates rule)
    are dropped unless ANALYST_DOCS is full; in section 2 a one-line replacement for the mode takes their place.
    ANALYST_SCOPE   marts (default) | raw: the sandbox reads the raw schema only (the source tables as loaded,
                    unqualified names resolve there) and the run_sql description says so. Requires
                    ANALYST_DOCS=none. The prompt gets RAW_SCOPE_LINE where the marts section would be, and the
                    lines between marts markers of agent/BRIEF.md are dropped (section 2 gets RAW_BRIEF_LINES).
    Marker lines never reach the prompt.
    ANALYST_MEMORY_LIMIT  memory limit of the run_sql tool, such as 512MB or 2GiB (default 2GiB, at least 64MiB). Not
                    part of the ablations: it changes no prompt, no tool text and no reported configuration. Set it
                    lower where the app has little RAM (agent/sandbox.py explains what it does and does not cover).

Exit codes: 0 answered (the envelope may still say cannot_answer), 1 failure (API error after retries, refusal,
output limit hit (stop_reason max_tokens) or empty answer), 2 bad input, bad configuration or missing
OLIST_AGENT_API_KEY.

Every model turn is streamed (client.messages.stream) and read with get_final_message(): the SDK requires
streaming for a max_tokens this large. Adaptive thinking (the model default, not set here) counts against the
same max_tokens as the visible answer.

The model sees only the system prompt built from ALLOWED_DOCS, the question with its answer_schema, and the results
of its own run_sql calls (agent/sandbox.py). The API key is replaced by [redacted] in everything returned to the model
and in every error printed or traced.

Feedback: if ANALYST_FEEDBACK_FILE is set to a non-empty file, its text is appended to the user message (after the
question and answer_schema). The system prompt is never changed; without it the request is exactly as before. An
unreadable feedback file exits 2. The pipeline (agent/pipeline.py) uses it for its retry.

Trace: if AGENT_TRACE_FILE is set, one JSON line per event is appended to that file (flushed per line):
    {"event": "text", "turn": n, "text"}                   each non-empty text block the model returns
    {"event": "sql", "turn": n, "tool_use_id", "sql"}      each run_sql call, over-budget ones included
    {"event": "tool_result", "tool_use_id", "content", "is_error"}   exactly what goes back to the model
    {"event": "budget_message", "text"}                    when the query budget runs out
    {"event": "final", "text"}                             the response printed on stdout
    {"event": "error", "message"}                          the failure printed on stderr
Only these fields are written: never the API key, request headers, the system prompt or raw API objects.
Without the variable no file is written. A trace file that cannot be opened exits 2.
"""
import json
import os
import random
import re
import sys
import time
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
import sandbox as sandbox_mod  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
MODEL = "claude-sonnet-5-5"
MAX_TOKENS = 128000         # the model maximum; thinking and answer share it; needs streaming
MAX_TOOL_CALLS = 10
MAX_TURNS = MAX_TOOL_CALLS + 5  # hard stop if the model keeps asking for tools after the budget
MAX_RETRIES = 3
BACKOFF_SECONDS = 2.0
API_TIMEOUT_SECONDS = 240
KEY_ENV = "OLIST_AGENT_API_KEY"
TRACE_ENV = "AGENT_TRACE_FILE"
FEEDBACK_ENV = "ANALYST_FEEDBACK_FILE"  # optional text appended to the user message only (the pipeline's retry)
MODEL_ENV, DOCS_ENV, BRIEF_ENV, SCOPE_ENV = "ANALYST_MODEL", "ANALYST_DOCS", "ANALYST_BRIEF", "ANALYST_SCOPE"
MEMORY_ENV = "ANALYST_MEMORY_LIMIT"  # memory limit of run_sql; deliberately not part of read_config's four settings
DOCS_MODES = ("full", "schema", "none")
BRIEF_MODES = ("full", "minimal")
SCOPE_MODES = tuple(sandbox_mod.SCOPES)  # marts, raw
RULES_START, RULES_END = "<!-- rules:start -->", "<!-- rules:end -->"  # whole lines in agent/BRIEF.md
DOCS_START, DOCS_END = "<!-- docs:start -->", "<!-- docs:end -->"      # lines that depend on the documents
DOCS_REPLACEMENT = {  # takes the place of the section 2 docs block when the documents are left out
    "schema": "- You know the table and column descriptions of the marts.",
    "none": "- You have no documents; discover tables and columns with information_schema.",
}
MARTS_START, MARTS_END = "<!-- marts:start -->", "<!-- marts:end -->"  # lines specific to the marts
RAW_BRIEF_LINE = "- Queries the raw schema only: the source tables as loaded."
RAW_BRIEF_LINES = (  # in the raw scope, the n-th marts block of section 2 is replaced by the n-th line
    RAW_BRIEF_LINE,
    "- Cannot see anything under evals/ (except evals/ANSWER_FORMAT.md, loaded by the agent's code from its allowed "
    "list) or the SQL of the dbt models.",
)
RAW_SCOPE_LINE = "You can query the raw source tables (schema raw); discover them with information_schema."
_MODEL_ID = re.compile(r"claude-\S+")

# Every file the agent's prompt is built from. Nothing else is ever read for the model.
BRIEF = "agent/BRIEF.md"
METRICS = "docs/metrics.md"
MARTS_YML = "dbt/models/marts/_marts.yml"
ANSWER_FORMAT = "evals/ANSWER_FORMAT.md"
DOC_BLOCK_FILES = (  # {% docs %} blocks referenced by doc() in the marts yml; only referenced blocks are used
    "dbt/models/marts/_marts__docs.md",
    "dbt/models/intermediate/_intermediate__docs.md",
)
ALLOWED_DOCS = (BRIEF, METRICS, MARTS_YML, *DOC_BLOCK_FILES, ANSWER_FORMAT)

BUDGET_MESSAGE = (f"Query budget used ({MAX_TOOL_CALLS} of {MAX_TOOL_CALLS}). Answer now from the results you have, "
                  "or answer with status cannot_answer if they are not enough. No more queries can run.")
OVER_BUDGET_RESULT = "ERROR: not run, the query budget is used up."

_DOC_BLOCK = re.compile(r"{%\s*docs\s+(\w+)\s*%}(.*?){%\s*enddocs\s*%}", re.DOTALL)
_DOC_REF = re.compile(r"{{\s*doc\(\s*['\"](\w+)['\"]\s*\)\s*}}")


class AgentError(Exception):
    """A failure that ends the run with exit code 1. The message never holds the API key or response bodies."""


class Trace:
    """Appends one JSON line per event to a file. Callers pass only the documented fields."""

    def __init__(self, path):
        self._f = open(path, "a", encoding="utf-8")

    def event(self, kind, **fields):
        self._f.write(json.dumps({"event": kind, **fields}, ensure_ascii=False) + "\n")
        self._f.flush()

    def close(self):
        self._f.close()


class NoTrace:
    def event(self, kind, **fields):
        pass

    def close(self):
        pass


# -- prompt ----------------------------------------------------------------------------------------------

def read_allowed(rel_path):
    if rel_path not in ALLOWED_DOCS:
        raise ValueError(f"{rel_path} is not in ALLOWED_DOCS")
    return (ROOT / rel_path).read_text()


def doc_blocks():
    blocks = {}
    for path in DOC_BLOCK_FILES:
        for name, body in _DOC_BLOCK.findall(read_allowed(path)):
            blocks[name] = " ".join(body.split())
    return blocks


def marts_docs():
    """Markdown for every model in the marts yml: description and columns, with doc() references resolved."""
    blocks = doc_blocks()

    def resolve(text):
        def sub(m):
            if m.group(1) not in blocks:
                raise ValueError(f"doc('{m.group(1)}') has no docs block in DOC_BLOCK_FILES")
            return blocks[m.group(1)]
        return " ".join(_DOC_REF.sub(sub, text or "").split())

    out = []
    for model in yaml.safe_load(read_allowed(MARTS_YML))["models"]:
        out.append(f"### marts.{model['name']}\n\n{resolve(model.get('description'))}\n")
        for col in model.get("columns", []):
            out.append(f"- `{col['name']}`: {resolve(col.get('description'))}")
        out.append("")
    return "\n".join(out)


def read_config(env):
    """{"model", "docs", "brief", "scope"} from the environment; unset or empty means the default. Raises ValueError."""
    model = env.get(MODEL_ENV) or MODEL
    docs = env.get(DOCS_ENV) or "full"
    brief = env.get(BRIEF_ENV) or "full"
    if not _MODEL_ID.fullmatch(model):
        raise ValueError(f"{MODEL_ENV} must be a model id starting with claude-, got {model!r}")
    if docs not in DOCS_MODES:
        raise ValueError(f"{DOCS_ENV} must be one of {', '.join(DOCS_MODES)}, got {docs!r}")
    if brief not in BRIEF_MODES:
        raise ValueError(f"{BRIEF_ENV} must be one of {', '.join(BRIEF_MODES)}, got {brief!r}")
    scope = env.get(SCOPE_ENV) or "marts"
    if scope not in SCOPE_MODES:
        raise ValueError(f"{SCOPE_ENV} must be one of {', '.join(SCOPE_MODES)}, got {scope!r}")
    if scope == "raw" and docs != "none":
        raise ValueError(f"{SCOPE_ENV}=raw needs {DOCS_ENV}=none (the documents describe the marts), got {docs!r}")
    return {"model": model, "docs": docs, "brief": brief, "scope": scope}


def read_memory_limit(env):
    """The run_sql memory limit from the environment as DuckDB text (unset or empty: the default). Raises ValueError."""
    try:
        return sandbox_mod.parse_memory_limit(env.get(MEMORY_ENV) or sandbox_mod.DEFAULT_MEMORY_LIMIT)[0]
    except ValueError as exc:
        raise ValueError(f"{MEMORY_ENV}: {exc}") from None


def brief_text(mode="full", docs="full", scope="marts"):
    """agent/BRIEF.md without its marker lines (always removed).

    minimal drops every line inside a rules block. A docs mode other than full drops every line inside a docs block;
    the docs block of section 2 is replaced by DOCS_REPLACEMENT[docs]. The raw scope drops every line inside a marts
    block; the n-th marts block of section 2 is replaced by RAW_BRIEF_LINES[n].
    """
    if mode not in BRIEF_MODES:
        raise ValueError(f"unknown brief mode {mode!r}")
    if docs not in DOCS_MODES:
        raise ValueError(f"unknown docs mode {docs!r}")
    if scope not in SCOPE_MODES:
        raise ValueError(f"unknown scope {scope!r}")
    drop = {"rules": mode == "minimal", "docs": docs != "full", "marts": scope == "raw"}
    replacement = {"rules": (), "docs": (DOCS_REPLACEMENT.get(docs),), "marts": RAW_BRIEF_LINES}
    markers = {RULES_START: ("rules", True), RULES_END: ("rules", False),
               DOCS_START: ("docs", True), DOCS_END: ("docs", False),
               MARTS_START: ("marts", True), MARTS_END: ("marts", False)}
    kept, heading = [], ""
    inside = dict.fromkeys(drop, False)
    blocks, in_section_2 = dict.fromkeys(drop, 0), dict.fromkeys(drop, 0)
    for line in read_allowed(BRIEF).splitlines(keepends=True):
        if line.startswith("## "):
            heading = line
        marker = markers.get(line.strip())
        if marker:
            kind, opening = marker
            if inside[kind] == opening:
                raise ValueError(f"unbalanced or nested {kind} markers in BRIEF.md")
            inside[kind] = opening
            if opening:
                blocks[kind] += 1
                if heading.startswith("## 2."):
                    if drop[kind] and in_section_2[kind] < len(replacement[kind]):
                        kept.append(replacement[kind][in_section_2[kind]] + "\n")
                    in_section_2[kind] += 1
            continue
        if any(inside[k] and drop[k] for k in drop):
            continue
        kept.append(line)
    if any(inside.values()) or not blocks["rules"] or in_section_2["docs"] != 1 \
            or in_section_2["marts"] != len(RAW_BRIEF_LINES):
        raise ValueError(f"BRIEF.md needs balanced markers, a rules block, one docs block and {len(RAW_BRIEF_LINES)} "
                         "marts blocks in section 2")
    return "".join(kept)


def build_system_prompt(docs="full", brief="full", scope="marts"):
    if docs not in DOCS_MODES:
        raise ValueError(f"unknown docs mode {docs!r}")
    if scope == "raw" and docs != "none":
        raise ValueError("the raw scope needs docs none")
    sections = [
        "You are the Olist analyst agent described in the brief below. You answer one question per conversation. "
        "Use the run_sql tool to query the warehouse; every number in your answer must come from a query you ran. "
        "Your final message is the answer itself: a few sentences for a human reader, then the JSON envelope as the "
        "last ```json block, exactly as in the answer format at the end of this prompt.",
        "# Brief\n\n" + brief_text(brief, docs, scope).strip(),
    ]
    if docs == "full":
        sections.append("# Metric definitions (docs/metrics.md)\n\n" + read_allowed(METRICS).strip())
    if docs in ("full", "schema"):
        sections.append("# Marts (the only tables you can query; unqualified names resolve to the marts schema)\n\n"
                        + marts_docs().strip())
    if scope == "raw":
        sections.append(RAW_SCOPE_LINE)
    sections.append("# Answer format (evals/ANSWER_FORMAT.md)\n\n" + read_allowed(ANSWER_FORMAT).strip())
    return "\n\n".join(sections)


def build_user_message(payload):
    schema = yaml.safe_dump(payload["answer_schema"], sort_keys=False, allow_unicode=True).strip()
    return f"Question:\n{payload['question']}\n\nanswer_schema:\n```yaml\n{schema}\n```"


# -- API -------------------------------------------------------------------------------------------------

RETRYABLE_STREAM_ERRORS = ("overloaded_error", "api_error")


def _stream_error_type(exc):
    """The error type of an error event sent inside a stream (the HTTP status is then 200), or None."""
    body = getattr(exc, "body", None)
    error = body.get("error") if isinstance(body, dict) else None
    return error.get("type") if isinstance(error, dict) else None


def _retryable(exc):
    import anthropic
    if isinstance(exc, (anthropic.RateLimitError, anthropic.APIConnectionError)):
        return True
    if not isinstance(exc, anthropic.APIStatusError):
        return False
    return exc.status_code >= 500 or _stream_error_type(exc) in RETRYABLE_STREAM_ERRORS


def _describe(exc):
    status = getattr(exc, "status_code", None)
    kind = _stream_error_type(exc)
    return type(exc).__name__ + (f" (status {status})" if status else "") + (f" ({kind})" if kind else "")


def call_with_retry(client, sleep, **kwargs):
    import anthropic
    for attempt in range(MAX_RETRIES + 1):
        try:
            with client.messages.stream(**kwargs) as stream:
                return stream.get_final_message()
        except anthropic.APIError as exc:
            if not _retryable(exc):
                raise AgentError(f"API error: {_describe(exc)}") from None
            if attempt == MAX_RETRIES:
                raise AgentError(f"API error after {MAX_RETRIES + 1} attempts: {_describe(exc)}") from None
            sleep(BACKOFF_SECONDS * 2 ** attempt + random.uniform(0, 1))


# -- loop ------------------------------------------------------------------------------------------------

def _add_usage(usage, u):
    if u is None:
        return
    usage["input_tokens"] += sum(getattr(u, k, 0) or 0 for k in
                                 ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
    usage["output_tokens"] += getattr(u, "output_tokens", 0) or 0


def run(payload, client, sandbox, usage, sleep=time.sleep, system=None, trace=None, model=MODEL,
        tool=sandbox_mod.TOOL, feedback=None, secrets=()):
    """Return the final response text. Updates usage in place, so it is complete even when this raises.
    feedback, when given, is appended to the user message; the system prompt never changes. Every string in
    secrets (the API key) is replaced by [redacted] in what the tool returns to the model."""
    trace = trace or NoTrace()
    system = system if system is not None else build_system_prompt()
    content = build_user_message(payload)
    if feedback:
        content += "\n\n" + feedback.strip()
    messages = [{"role": "user", "content": content}]
    tool_choice = {"type": "auto"}
    for turn in range(1, MAX_TURNS + 1):
        response = call_with_retry(
            client, sleep, model=model, max_tokens=MAX_TOKENS, system=system, messages=messages,
            tools=[tool], tool_choice=tool_choice, cache_control={"type": "ephemeral"})
        _add_usage(usage, response.usage)
        messages.append({"role": "assistant", "content": response.content})
        for block in response.content:
            if block.type == "text" and block.text.strip():
                trace.event("text", turn=turn, text=block.text)

        if response.stop_reason == "tool_use":
            results = []
            for block in response.content:
                if block.type != "tool_use":
                    continue
                sql = block.input.get("sql", "") if isinstance(block.input, dict) else ""
                trace.event("sql", turn=turn, tool_use_id=block.id, sql=sql)
                if usage["tool_calls"] < MAX_TOOL_CALLS:
                    usage["tool_calls"] += 1
                    out = sandbox_mod.redact(sandbox.run_sql(sql), secrets)
                    result = {"type": "tool_result", "tool_use_id": block.id, "content": out,
                              "is_error": out.startswith("ERROR")}
                else:
                    result = {"type": "tool_result", "tool_use_id": block.id, "content": OVER_BUDGET_RESULT,
                              "is_error": True}
                results.append(result)
                trace.event("tool_result", tool_use_id=block.id, content=result["content"],
                            is_error=result["is_error"])
            if usage["tool_calls"] >= MAX_TOOL_CALLS:
                results.append({"type": "text", "text": BUDGET_MESSAGE})
                trace.event("budget_message", text=BUDGET_MESSAGE)
                tool_choice = {"type": "none"}
            messages.append({"role": "user", "content": results})
            continue

        if response.stop_reason == "end_turn":
            text = "\n\n".join(b.text for b in response.content if b.type == "text" and b.text.strip()).strip()
            if not text:
                raise AgentError("the model returned no text")
            trace.event("final", text=text)
            return text
        if response.stop_reason == "refusal":
            raise AgentError("the model refused (stop_reason refusal)")
        if response.stop_reason == "max_tokens":
            raise AgentError(f"output limit hit: one model turn used all {MAX_TOKENS} max_tokens "
                             "(stop_reason max_tokens)")
        raise AgentError(f"unexpected stop_reason {response.stop_reason}")
    raise AgentError(f"no final answer after {MAX_TURNS} turns")


# -- CLI -------------------------------------------------------------------------------------------------

def _default_client(api_key):
    import anthropic
    return anthropic.Anthropic(api_key=api_key, max_retries=0, timeout=API_TIMEOUT_SECONDS)


def main(stdin=None, stdout=None, stderr=None, env=None, client_factory=None, sandbox_factory=None,
         sleep=time.sleep):
    stdin, stdout, stderr = stdin or sys.stdin, stdout or sys.stdout, stderr or sys.stderr
    env = os.environ if env is None else env
    usage = {"input_tokens": 0, "output_tokens": 0, "tool_calls": 0}
    config = dict.fromkeys(("model", "docs", "brief", "scope"))  # all null until read
    sandbox, trace, secrets = None, NoTrace(), ()
    try:
        try:
            payload = json.loads(stdin.read())
            if not isinstance(payload, dict) or not {"question", "answer_schema"} <= set(payload):
                raise ValueError("need an object with question and answer_schema")
        except ValueError as exc:
            print(f"analyst: bad input: {exc}", file=stderr)
            return 2
        try:
            config = read_config(env)
        except ValueError as exc:
            print(f"analyst: bad config: {exc}", file=stderr)
            return 2
        try:
            memory_limit = read_memory_limit(env)
        except ValueError as exc:
            print(f"analyst: bad config: {exc}", file=stderr)
            return 2
        api_key = env.get(KEY_ENV)
        if not api_key:
            print(f"analyst: {KEY_ENV} is not set", file=stderr)
            return 2
        secrets = (api_key,)
        feedback = None
        if env.get(FEEDBACK_ENV):
            try:
                feedback = Path(env[FEEDBACK_ENV]).read_text().strip() or None
            except OSError as exc:
                print(f"analyst: cannot read feedback file ({type(exc).__name__})", file=stderr)
                return 2
        if env.get(TRACE_ENV):
            try:
                trace = Trace(env[TRACE_ENV])
            except OSError as exc:
                print(f"analyst: cannot open trace file ({type(exc).__name__})", file=stderr)
                return 2
        try:
            client = (client_factory or _default_client)(api_key)
            if sandbox_factory is None:
                sandbox = sandbox_mod.Sandbox(scope=config["scope"], memory_limit=memory_limit, secrets=secrets)
            else:
                sandbox = sandbox_factory(scope=config["scope"])
            system = build_system_prompt(config["docs"], config["brief"], config["scope"])
            text = run(payload, client, sandbox, usage, sleep=sleep, system=system, trace=trace,
                       model=config["model"], tool=sandbox_mod.tool_for(config["scope"]), feedback=feedback,
                       secrets=secrets)
        except AgentError as exc:
            message = sandbox_mod.redact(str(exc), secrets)
            print(f"analyst: {message}", file=stderr)
            trace.event("error", message=message)
            return 1
        except Exception as exc:  # only database errors (e.g. a lock) show their text; others could echo request data
            detail = f": {sandbox_mod._one_line(exc)}" if isinstance(exc, sandbox_mod.duckdb.Error) else ""
            message = sandbox_mod.redact(f"failed: {type(exc).__name__}{detail}", secrets)
            print(f"analyst: {message}", file=stderr)
            trace.event("error", message=message)
            return 1
        print(text, file=stdout)
        return 0
    finally:
        if sandbox is not None:
            sandbox.close()
        trace.close()
        print("USAGE " + json.dumps({**usage, **config}), file=stderr)
        stderr.flush()


if __name__ == "__main__":
    sys.exit(main())
