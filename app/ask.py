"""Live demo: ask the analyst -> reviewer -> retry pipeline a question about the Olist data.

Run from the repo root:  streamlit run app/ask.py        (DEMO_MODE=owner streamlit run app/ask.py for owner mode)

Two modes, chosen by the environment variable DEMO_MODE:
  public (default)  saved examples from demos/*.json show instantly, with no API call. A live question is limited to
                    300 characters, 2 per visitor session, DEMO_DAILY_CAP per UTC day (default 10, counted in memory)
                    and one live run at a time. Visitor questions are never stored; only counters are kept.
  owner             no limits, and a "Save as example" button writes demos/<slug>.json.

The pipeline runs as a subprocess exactly as the eval runner starts an agent (question and answer_schema as JSON on
stdin, PIPELINE_RESULT_FILE and AGENT_TRACE_FILE pointing at temp files). Only the environment variables it needs are
passed on. OLIST_AGENT_API_KEY is never shown, logged or saved: everything displayed goes through clean().
All model and visitor text is shown as plain text (st.text / st.code), never as markdown or HTML.

The logic is plain functions so the tests can drive it without a browser; the screen is built in main().
"""
import datetime as dt
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PIPELINE = ROOT / "agent" / "pipeline.py"
DEMOS = ROOT / "demos"

KEY_ENV = "OLIST_AGENT_API_KEY"
MODE_ENV, CAP_ENV = "DEMO_MODE", "DEMO_DAILY_CAP"
MAX_QUESTION_CHARS = 300      # public
OWNER_MAX_QUESTION_CHARS = 2000  # owner: not a limit on use, only a guard against pasting a document
SESSION_LIMIT = 2
DEFAULT_DAILY_CAP = 10
TIMEOUT_SECONDS = 300
MAX_DEMOS, MAX_DEMO_BYTES = 50, 200_000
PRICE_IN, PRICE_OUT, PRICE_DATE = 2.0, 10.0, "2026-11-03"  # dollars per million tokens (list prices)
EST_COST = "$0.15"
CHILD_ENV = ("PATH", "HOME", "TMPDIR", "TEMP", "TMP", "LANG", "LC_ALL", "SYSTEMROOT", "ANALYST_MEMORY_LIMIT", KEY_ENV)

# The analyst and the reviewer need an answer_schema for every question; a free-text question has none, so it gets this.
ANSWER_SCHEMA = {"status": "answered | cannot_answer",
                 "answer": {"headline": "string", "details": "list of detail (string)", "metric_definition": "string"}}

NOTICE = ("Answers are written by an AI model and can be wrong. Answers to your own questions are not graded; "
          "results of graded runs are in the README.")
OWNER_WARNING = "Save only questions you wrote yourself; never copy a question from the eval files."
INTRO = ("Ask a business question about the Olist Brazilian e-commerce data in plain English. An analyst agent writes "
         "and runs the SQL, a reviewer agent checks the answer, and anything the reviewer is not happy with gets one "
         "retry and then goes to a person.")
STATUS_BADGES = {
    "approved": ("success", "Approved by the reviewer"),
    "approved_after_retry": ("success", "Approved by the reviewer after one retry"),
    "needs_human_review": ("warning", "Held back: a person needs to look at this one"),
    "analyst_failed": ("error", "The analyst could not answer this question"),
}
MSG_NO_KEY = "Live questions are not available here because the server has no API key set. The saved examples still work."
MSG_SESSION = f"You have used your {SESSION_LIMIT} live questions for this session. The saved examples are free and instant."
MSG_BUSY = "Another live question is being answered right now. Please try again in a minute, or open a saved example."
MSG_DAILY = "The daily limit of live questions has been reached. Please come back tomorrow, or open a saved example."
MSG_TIMEOUT = "That took longer than 5 minutes, so it was stopped. Try a simpler question, or open a saved example."
MSG_FAILED = "Something went wrong while answering. Please try again later, or open a saved example."

_KEY_SHAPE = re.compile(r"sk-[A-Za-z0-9_\-]{12,}")
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_JSON_BLOCK = re.compile(r"```json\s*(.*?)```", re.DOTALL)


# -- text hygiene ------------------------------------------------------------------------------------------

def clean(text, secrets=(), limit=4000):
    """text as a plain string: secrets and anything shaped like an API key replaced by [redacted], control
    characters dropped, cut at limit characters."""
    s = "" if text is None else str(text)
    for secret in secrets or ():
        if secret and len(secret) >= 8:
            s = s.replace(secret, "[redacted]")
    s = _KEY_SHAPE.sub("[redacted]", _CONTROL.sub("", s))
    return s if len(s) <= limit else s[:limit] + "..."


def plain_label(text):
    """A button label with markdown characters escaped, so it is shown as typed."""
    return re.sub(r"([\\`*_{}\[\]()#+\-.!|~<>$&])", r"\\\1", clean(text, limit=120))


# -- configuration and limits ------------------------------------------------------------------------------

def demo_mode(env):
    return "owner" if (env.get(MODE_ENV) or "").strip().lower() == "owner" else "public"


def daily_cap_limit(env):
    try:
        value = int((env.get(CAP_ENV) or "").strip())
    except ValueError:
        return DEFAULT_DAILY_CAP
    return value if value >= 0 else DEFAULT_DAILY_CAP


def utc_today():
    return dt.datetime.now(dt.timezone.utc).date()


class DailyCap:
    """Live questions per UTC day, in memory only. A question is counted when its run starts."""

    def __init__(self, limit, clock=utc_today):
        self.limit, self.clock = limit, clock
        self._lock = threading.Lock()
        self._day, self._count = clock(), 0

    def _roll(self):
        today = self.clock()
        if today != self._day:
            self._day, self._count = today, 0

    def try_reserve(self):
        with self._lock:
            self._roll()
            if self._count >= self.limit:
                return False
            self._count += 1
            return True

    def remaining(self):
        with self._lock:
            self._roll()
            return max(0, self.limit - self._count)


def check_question(question, mode):
    """None when the question may be asked, else a message for the visitor. Never repeats the question."""
    limit = OWNER_MAX_QUESTION_CHARS if mode == "owner" else MAX_QUESTION_CHARS
    if not question or not question.strip():
        return "Please type a question first."
    if len(question.strip()) > limit:
        return f"Please keep the question to {limit} characters (yours has {len(question.strip())})."
    return None


# -- running the pipeline ----------------------------------------------------------------------------------

def child_env(env, side_path, trace_path):
    """Only what the pipeline needs: no other variable of this process reaches it."""
    out = {k: env[k] for k in CHILD_ENV if env.get(k)}
    out["PIPELINE_RESULT_FILE"], out["AGENT_TRACE_FILE"] = str(side_path), str(trace_path)
    return out


def _read_json(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _read_trace(path):
    events = []
    try:
        lines = Path(path).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return events
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            events.append(event)
    return events


def _kill(proc):
    try:
        os.killpg(proc.pid, signal.SIGKILL)  # the pipeline and the agents it started
    except (AttributeError, ProcessLookupError, PermissionError, OSError):
        proc.kill()


def run_pipeline(question, env, cmd=None, timeout=TIMEOUT_SECONDS):
    """Run the pipeline on one question. {"ok": True, "side": dict, "trace": list} or {"ok": False, "message": str}.
    Nothing the child prints is kept or shown."""
    cmd = list(cmd) if cmd else [sys.executable, str(PIPELINE)]
    payload = json.dumps({"question": question, "answer_schema": ANSWER_SCHEMA})
    with tempfile.TemporaryDirectory(prefix="ask_") as tmp:
        side_path, trace_path = Path(tmp) / "result.json", Path(tmp) / "trace.jsonl"
        try:
            proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    text=True, cwd=ROOT, start_new_session=True,
                                    env=child_env(env, side_path, trace_path))
        except OSError:
            return {"ok": False, "message": MSG_FAILED}
        try:
            proc.communicate(payload, timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill(proc)
            proc.communicate()
            return {"ok": False, "message": MSG_TIMEOUT}
        side, trace = _read_json(side_path), _read_trace(trace_path)
    if side is None or not isinstance(side.get("status"), str):
        return {"ok": False, "message": MSG_FAILED}
    return {"ok": True, "side": side, "trace": trace}


def start_live(question, mode, session, env, daily, lock, runner=None):
    """Check every limit, then run one live question. Returns {"kind": "ok" | "refused" | "error", "message", "view"}.
    Order: length, API key, session limit, run lock, daily cap, so a refusal never uses up quota."""
    runner = runner or run_pipeline
    question = (question or "").strip()
    problem = check_question(question, mode)
    if problem:
        return {"kind": "refused", "message": problem, "view": None}
    if not env.get(KEY_ENV):
        return {"kind": "refused", "message": MSG_NO_KEY, "view": None}
    public, held = mode != "owner", False
    if public:
        if session.get("live_runs", 0) >= SESSION_LIMIT:
            return {"kind": "refused", "message": MSG_SESSION, "view": None}
        if not lock.acquire(blocking=False):
            return {"kind": "refused", "message": MSG_BUSY, "view": None}
        held = True
        if not daily.try_reserve():
            lock.release()
            return {"kind": "refused", "message": MSG_DAILY, "view": None}
        session["live_runs"] = session.get("live_runs", 0) + 1
    try:
        try:
            result = runner(question, env)
        except Exception:  # whatever went wrong, the visitor sees one friendly line
            result = {"ok": False, "message": MSG_FAILED}
    finally:
        if held:
            lock.release()
    if not result.get("ok"):
        return {"kind": "error", "message": result.get("message") or MSG_FAILED, "view": None}
    return {"kind": "ok", "message": "", "view": build_view(result["side"], result["trace"], (env.get(KEY_ENV),))}


# -- turning a result into something to show ----------------------------------------------------------------

def split_response(text):
    """(prose, envelope dict) of a response: the text before the last ```json block, and that block parsed."""
    text = text or ""
    blocks = list(_JSON_BLOCK.finditer(text))
    if not blocks:
        return text.strip(), {}
    try:
        envelope = json.loads(blocks[-1].group(1))
    except ValueError:
        envelope = {}
    return text[:blocks[-1].start()].strip(), envelope if isinstance(envelope, dict) else {}


def _count(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def estimate_cost(tokens_in, tokens_out):
    return (tokens_in * PRICE_IN + tokens_out * PRICE_OUT) / 1_000_000


def _headline(response):
    answer = split_response(response)[1].get("answer")
    return answer.get("headline") if isinstance(answer, dict) else None


def build_view(side, trace, secrets=()):
    """Everything the screen shows, as plain data. Every string has been through clean()."""
    def c(text, limit=4000):
        return clean(text, secrets, limit)

    def strings(value, limit=600, count=12):
        return [c(v, limit) for v in value[:count]] if isinstance(value, list) else []

    status = side.get("status") if side.get("status") in STATUS_BADGES else "analyst_failed"
    attempts = [a for a in (side.get("attempts") or []) if isinstance(a, dict)]
    prose, envelope = split_response(side.get("shipped_response"))
    answer = envelope.get("answer") if isinstance(envelope.get("answer"), dict) else {}
    cannot = envelope.get("status") == "cannot_answer"

    results = {(e.get("attempt"), e.get("tool_use_id")): e for e in trace if e.get("event") == "tool_result"}
    sql = []
    for e in trace:
        if e.get("event") == "sql" and len(sql) < 30:
            r = results.get((e.get("attempt"), e.get("tool_use_id")), {})
            sql.append({"attempt": _count(e.get("attempt")) or 1, "sql": c(e.get("sql"), 2000),
                        "result": c(r.get("content"), 1500), "is_error": bool(r.get("is_error"))})

    reviewer = []
    for a in attempts:
        review = a.get("review") if isinstance(a.get("review"), dict) else {}
        findings = [{"check": c(f.get("check"), 60), "severity": c(f.get("severity"), 20),
                     "evidence": c(f.get("evidence"), 600), "fix": c(f.get("fix"), 600)}
                    for f in (review.get("findings") or [])[:12] if isinstance(f, dict)]
        reviewer.append({"attempt": _count(a.get("attempt")) or len(reviewer) + 1,
                         "verdict": c(review.get("verdict"), 20) or None, "error": c(review.get("error"), 60) or None,
                         "reason": c(review.get("reason"), 800), "findings": findings})

    retry = None
    if len(attempts) >= 2:
        first = attempts[0].get("review") if isinstance(attempts[0].get("review"), dict) else {}
        retry = {"first_headline": c(_headline(attempts[0].get("response")), 600),
                 "revised_headline": c(_headline(attempts[1].get("response")), 600),
                 "n_findings": len(first.get("findings") or [])}

    totals = side.get("tokens") if isinstance(side.get("tokens"), dict) else {}
    a_tok = totals.get("analyst") if isinstance(totals.get("analyst"), dict) else {}
    r_tok = totals.get("reviewer") if isinstance(totals.get("reviewer"), dict) else {}
    tokens = {"analyst_in": _count(a_tok.get("input_tokens")), "analyst_out": _count(a_tok.get("output_tokens")),
              "reviewer_in": _count(r_tok.get("input_tokens")), "reviewer_out": _count(r_tok.get("output_tokens")),
              "tool_calls": _count(a_tok.get("tool_calls"))}
    total_in, total_out = tokens["analyst_in"] + tokens["reviewer_in"], tokens["analyst_out"] + tokens["reviewer_out"]
    return {
        "status": status, "badge": list(STATUS_BADGES[status]),
        "prose": c(prose), "headline": c(answer.get("headline"), 600), "details": strings(answer.get("details")),
        "metric_definition": c(answer.get("metric_definition"), 800), "assumptions": strings(envelope.get("assumptions")),
        "cannot_answer": cannot, "reason": c(envelope.get("reason"), 800) if cannot else "",
        "stakeholder_message": c(side.get("stakeholder_message")), "sql": sql, "reviewer": reviewer, "retry": retry,
        "tokens": tokens, "cost_usd": round(estimate_cost(total_in, total_out), 4),
    }


# -- saved examples -----------------------------------------------------------------------------------------

def _valid_view(view):
    if not isinstance(view, dict) or view.get("status") not in STATUS_BADGES:
        return False
    strs = ("prose", "headline", "metric_definition", "reason", "stakeholder_message")
    if not all(isinstance(view.get(k), str) for k in strs):
        return False
    if not all(isinstance(view.get(k), list) and all(isinstance(x, str) for x in view[k]) for k in ("details", "assumptions")):
        return False
    if not (isinstance(view.get("sql"), list) and all(isinstance(q, dict) and isinstance(q.get("sql"), str)
                                                       and isinstance(q.get("result"), str) for q in view["sql"])):
        return False
    if not (isinstance(view.get("reviewer"), list) and all(isinstance(r, dict) and isinstance(r.get("findings"), list)
                                                           for r in view["reviewer"])):
        return False
    tokens = view.get("tokens")
    return isinstance(tokens, dict) and isinstance(view.get("cost_usd"), (int, float))


def load_examples(folder=None):
    """The valid saved examples of demos/*.json. A missing or empty folder gives []; a file that is too big,
    malformed or the wrong shape is skipped."""
    folder = Path(folder) if folder else DEMOS
    try:
        files = sorted(folder.glob("*.json"))[:MAX_DEMOS]
    except OSError:
        return []
    examples = []
    for path in files:
        try:
            if path.stat().st_size > MAX_DEMO_BYTES:
                continue
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and isinstance(data.get("question"), str) and _valid_view(data.get("view")):
            examples.append({"question": clean(data["question"], limit=300), "view": data["view"]})
    return examples


def example_from_view(question, view, secrets=(), now=None):
    """What is saved: the question, the cleaned view and the time. No raw API payloads, no trace events."""
    now = now or dt.datetime.now(dt.timezone.utc)
    return {"version": 1, "saved_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "question": clean(question, secrets, OWNER_MAX_QUESTION_CHARS), "view": view}


def slugify(question):
    words = re.sub(r"[^a-z0-9]+", "-", question.lower()).strip("-")[:50].strip("-") or "question"
    return f"{words}-{hashlib.sha1(question.encode('utf-8')).hexdigest()[:6]}"


def save_example(example, folder=None):
    """Write demos/<slug>.json and return its path. Never overwrites; never writes outside the folder."""
    folder = Path(folder) if folder else DEMOS
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{slugify(example['question'])}.json"
    if path.resolve().parent != folder.resolve():
        raise ValueError("bad file name")
    with open(path, "x", encoding="utf-8") as f:  # "x": FileExistsError instead of replacing a saved example
        json.dump(example, f, indent=2, ensure_ascii=False)
        f.write("\n")
    return path


# -- the screen --------------------------------------------------------------------------------------------

def render_view(view, st, owner=False):
    """Show one result. st is the streamlit module (or a recorder in the tests). Model and visitor text only ever goes
    to st.text and st.code; the markdown calls below carry fixed text of ours. For a withheld answer only owner mode
    shows the SQL and reviewer details; public mode (the default here) shows the badge and the message only."""
    kind, label = view["badge"]
    getattr(st, kind)(label)
    if view["status"] == "needs_human_review":
        st.markdown("**Message for the person who asked**")
        st.text(view["stakeholder_message"])
        if not owner:
            return
        st.caption("The answer was held back. The details below are shown for transparency and were not verified.")
    elif view["status"] != "analyst_failed":
        if view["prose"]:
            st.text(view["prose"])
        if view["cannot_answer"]:
            st.markdown("**The data cannot answer this**")
            st.text(view["reason"])
        elif view["headline"]:
            st.markdown("**Answer**")
            st.text(view["headline"])
        if view["details"]:
            st.markdown("**Details**")
            st.text("\n".join(f"- {d}" for d in view["details"]))
        if view["metric_definition"]:
            st.markdown("**Metric definition used**")
            st.text(view["metric_definition"])
        if view["assumptions"]:
            st.markdown("**Assumptions**")
            st.text("\n".join(f"- {a}" for a in view["assumptions"]))
    if view["sql"]:
        with st.expander("SQL and results"):
            for q in view["sql"]:
                st.caption(f"Attempt {q['attempt']}" + (" (error)" if q["is_error"] else ""))
                st.code(q["sql"], language="sql")
                st.code(q["result"], language=None)
    if view["reviewer"]:
        with st.expander("Reviewer"):
            for r in view["reviewer"]:
                st.text(f"Attempt {r['attempt']}: {r['verdict'] or 'no verdict'}" + (f" ({r['error']})" if r["error"] else ""))
                if r["reason"]:
                    st.text(r["reason"])
                for f in r["findings"]:
                    st.text(f"[{f['severity']}] {f['check']}\nEvidence: {f['evidence']}\nFix: {f['fix']}")
            if view["retry"]:
                rt = view["retry"]
                st.markdown("**What the retry changed**")
                st.text(f"The reviewer's {rt['n_findings']} finding(s) triggered one retry.\n"
                        f"First answer: {rt['first_headline'] or '(none)'}\nRevised answer: {rt['revised_headline'] or '(none)'}")
    t = view["tokens"]
    st.caption(f"Tokens: {t['analyst_in'] + t['reviewer_in']:,} in / {t['analyst_out'] + t['reviewer_out']:,} out "
               f"(analyst {t['analyst_in']:,} / {t['analyst_out']:,}, reviewer {t['reviewer_in']:,} / {t['reviewer_out']:,}). "
               f"Estimated cost ${view['cost_usd']:.2f}: an estimate at list prices (${PRICE_IN:g} / ${PRICE_OUT:g} per "
               f"million input / output tokens, as of {PRICE_DATE}), with no cache discounts.")


def main():
    import streamlit as st

    st.set_page_config(page_title="Ask the Olist analyst")
    mode = demo_mode(os.environ)
    owner = mode == "owner"

    @st.cache_resource
    def shared():  # one lock and one counter for every visitor; the script itself re-runs on every click
        return {"lock": threading.Lock(), "daily": DailyCap(daily_cap_limit(os.environ))}

    shared_state = shared()
    st.title("Ask the Olist analyst")
    st.write(INTRO)
    st.info(NOTICE)
    if owner:
        st.warning(OWNER_WARNING)

    examples = load_examples()
    if examples:
        st.subheader("Saved examples")
        st.caption("Instant and free: these are saved results, not live runs.")
        for i, ex in enumerate(examples):
            if st.button(plain_label(ex["question"]), key=f"example_{i}"):
                st.session_state["shown"] = {"question": ex["question"], "view": ex["view"], "live": False}
                st.session_state.pop("message", None)

    st.subheader("Ask your own question")
    question = st.text_area("Your question about the Olist data", key="question", height=100,
                            max_chars=OWNER_MAX_QUESTION_CHARS if owner else MAX_QUESTION_CHARS)
    if not owner:
        st.caption(f"Live questions left in this session: {max(0, SESSION_LIMIT - st.session_state.get('live_runs', 0))}. "
                   f"Left today for everyone: {shared_state['daily'].remaining()}.")
    if st.button(f"Ask live (about {EST_COST} per live question)"):
        with st.spinner("The analyst and the reviewer are working. This usually takes under a minute."):
            outcome = start_live(question, mode, st.session_state, os.environ, shared_state["daily"],
                                 shared_state["lock"])
        if outcome["kind"] == "ok":
            st.session_state["shown"] = {"question": question.strip(), "view": outcome["view"], "live": True}
            st.session_state.pop("message", None)
        else:
            st.session_state["message"] = outcome["message"]

    if st.session_state.get("message"):
        st.warning(st.session_state["message"])
    shown = st.session_state.get("shown")
    if shown:
        st.divider()
        st.markdown("**Question**")
        st.text(shown["question"])
        render_view(shown["view"], st, owner=owner)
        if owner and shown["live"]:
            if st.button("Save as example"):
                try:
                    path = save_example(example_from_view(shown["question"], shown["view"], (os.environ.get(KEY_ENV),)))
                    st.success(f"Saved as demos/{path.name}")
                except FileExistsError:
                    st.warning("This question is already saved.")
                except (OSError, ValueError):
                    st.warning("Could not save the example.")


if __name__ == "__main__":
    main()
