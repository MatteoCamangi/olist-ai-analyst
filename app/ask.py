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
import logging
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import traceback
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
POLL_SECONDS = 0.5
CHILD_ENV = ("PATH", "HOME", "TMPDIR", "TEMP", "TMP", "LANG", "LC_ALL", "SYSTEMROOT", "ANALYST_MEMORY_LIMIT", "OLIST_DB_PATH",
             KEY_ENV)

# The analyst and the reviewer need an answer_schema for every question; a free-text question has none, so it gets this.
# The descriptions below are instructions to the model (the app's own text; the eval path never uses this schema).
# The money rule is about text fields only: chart values stay plain numbers.
MAX_CHARTS = 3
MAX_CAVEAT = 200
MONEY_RULE = ('Money is written in Brazilian reais as "R$ 1,234,567" (thousands separators; no decimals for totals above '
              'R$ 10,000; two decimals for averages and unit prices). Percentages have one decimal. Never write a money '
              'amount without the currency.')
PLAIN_NAMES = ('Write category names in plain words (health and beauty), not raw database names (health_beauty), '
               'in the headline and the details.')
CORRELATION_RULE = ("For a correlation, state the coefficient and its type (Pearson or Spearman), the number of "
                    "observations, and whether it is weak, moderate or strong (rough guide by absolute value: below 0.3 "
                    "weak, 0.3 to 0.6 moderate, above 0.6 strong). When helpful, give the share of the variation it "
                    "explains (the coefficient squared). Prefer showing group averages next to the coefficient. Say "
                    "explicitly that correlation does not prove cause.")
DATASET_RULE = ('Say "the dataset", never "marts" or a table or schema name, in explanations and when you cannot answer.')
CHART = {  # one item of answer.charts (answer.chart_data, one chart with the same fields, is still read for saved examples)
    "chart_type": ("One of bar | line | pie | grouped_bar | stacked_bar | scatter | funnel; use only these. bar: rankings "
                   "and comparisons of 3 or more groups. line: trends over time, oldest first (one line per "
                   "series if there are several). pie: non-negative parts of one whole. grouped_bar and "
                   "stacked_bar: comparing groups across a second dimension (every point needs a series). "
                   "scatter: the relationship between two measures (points are {x, y, label}). funnel: only for "
                   "sequential stages where each step is a subset of the previous one (2 to 8 steps, largest first, "
                   "in funnel order, for example orders placed, then delivered, then reviewed); define each step in "
                   "details (for example \"has a delivery date\") and use the caveat for recent periods that had not "
                   "had time to reach later steps. If the data cannot support the funnel the user asked for (for "
                   "example a browsing or cart funnel), say so in the answer instead of building a different one. "
                   "When the user "
                   "does not name a type, pick the one that best fits the data. Fill charts whenever the user asks "
                   "for a chart or graph, and on your own when one of these fits the answer; otherwise set charts "
                   "to null. Draw one chart per thing the user asks for (up to 3), each one a separate chart in the "
                   "charts list; if more than 3 are asked, draw the 3 most important and say in details which were "
                   "left out. Every value must come from your own query results."),
    "title": "string",
    "unit": 'string: what the values (the y axis) measure, for example "R$", "%" or "orders"',
    "ordered": ("boolean: set ordered true when the labels have a natural order (day ranges, months, age "
                "buckets), false for unordered categories such as states or product categories"),
    "note": ("string, optional: when your details say that a partial or excluded period was left out, say so "
             "here in a few words, for example 'August 2018 left out: partial month'. Otherwise leave it out."),
    "x_unit": "string, scatter only: what x measures",
    "points": ("list of point, each {label (string), value (number: plain, no currency symbol or thousands "
               "separator), series (string, optional: only for line, grouped_bar and stacked_bar, at most 6 "
               "series)}; for scatter each {x (number), y (number), label (string, optional)}. At most 60 "
               "categories (300 scatter points), in the order to be drawn."),
}
ANSWER_SCHEMA = {
    "status": "answered | cannot_answer",
    "answer": {
        "headline": ("string: ONE sentence of at most about 140 characters with the single most important figure; put "
                     "other figures in details. " + MONEY_RULE + " " + PLAIN_NAMES + " " + DATASET_RULE),
        "details": ("list of detail (string): extra figures and caveats. For a question with several parts, answer each "
                    "part as its own short line. For a why question, describe what the data shows, with numbers, and say "
                    "explicitly that the data cannot prove causes; do not offer causes (holidays, promotions) unless the "
                    "data shows them. Refer to sellers by their ID and note that the dataset has only anonymised seller "
                    "IDs. If the chart type you used differs from what the user asked for, say which type you used. "
                    + CORRELATION_RULE + " " + MONEY_RULE + " " + PLAIN_NAMES + " " + DATASET_RULE),
        "metric_definition": "string. " + MONEY_RULE + " " + DATASET_RULE,
        "caveat": ("string, at most 200 characters: one short plain sentence, shown under the headline. Fill it "
                   "whenever the answer could be over-read: always for correlations and associations (\"correlation "
                   "does not prove cause\" plus one possible other factor), for why questions (the data shows what "
                   "happened, not why), for comparisons between groups of very different size, and when a period is "
                   "partial. Leave it empty for simple counts and totals."),
        "charts": [CHART],
    },
}
CURRENCY_NOTE = ("Amounts are shown in Brazilian reais (R$). The dataset's field descriptions do not name a currency; "
                 "this follows from it being Brazilian marketplace data.")

NOTICE = ("Answers are written by an AI model and can be wrong. Answers to your own questions are not graded; "
          "results of graded runs are in the README.")
REPO_URL = "https://github.com/MatteoCamangi/olist-ai-analyst"  # the one place the repository address is written
README_URL = REPO_URL + "#readme"
# Static markup built only from our own constants: a small muted link, right-aligned, at the baseline of the title row.
GITHUB_LINK_HTML = (f'<div style="text-align:right;font-size:0.85rem;padding-bottom:0.6rem;">'
                    f'<a href="{REPO_URL}" target="_blank" rel="noopener noreferrer" '
                    f'style="color:#6b7280;text-decoration:none;">GitHub ↗</a></div>')
# Static CSS (no visitor or model text in it). Streamlit buttons are one line with an ellipsis; the saved-question buttons
# (keys example_0, example_1, ... give them the class st-key-example_N) wrap their text and grow in height. Ask live and
# every other button are untouched.
SAVED_QUESTION_CSS = """<style>
[class*="st-key-example_"] button { height: auto; min-height: 2.5rem; padding-top: 0.5rem; padding-bottom: 0.5rem;
  justify-content: flex-start; text-align: left; }
[class*="st-key-example_"] button, [class*="st-key-example_"] button * { white-space: normal !important;
  overflow: visible !important; text-overflow: clip !important; text-align: left; overflow-wrap: anywhere; }
[class*="st-key-example_"] button p { margin: 0; }
</style>"""
# Built from SESSION_LIMIT, so the note never disagrees with the limit. The daily total is not named, and its remaining
# count is never shown.
LIMITS_NOTE = (f"Live questions are limited: {SESSION_LIMIT} per visit, plus a small daily total shared by all visitors. "
               "Saved questions are always free and unlimited.")
DATASET_URL = "https://www.kaggle.com/datasets/olistbr/brazilian-ecommerce"
FOOTER = (f"Demo project on public data: the [Olist Brazilian E-Commerce dataset]({DATASET_URL}) (Kaggle, CC BY-NC-SA 4.0). "
          "Not affiliated with or endorsed by Olist. For non-commercial use.")
AI_CAPTION = "AI-generated, can be wrong"
LABEL_CHARS = 40  # longest label the owner can type; a saved question without a label is shown in full
# Checked against the marts: 99,441 orders placed 2016-09-04 to 2018-10-17 (329 in 2016, 20 after August 2018); the last
# delivered order was placed 2018-08-29; docs/metrics.md and docs/data_notes.md: no refund, return, cost or commission data.
DATA_NOTE = ("About the data: a public dataset of about 100,000 orders from a Brazilian marketplace, mostly 2017 and 2018 "
             "(the first order is from September 2016 and the last from October 2018). Orders that were delivered were all "
             "placed by August 2018, so recent questions are limited to that. It has no cost or profit data, so questions "
             "about margins or profitability can't be answered.")
# What is in the data, shown under the notice while no answer is on screen. Static text; the wording follows
# dbt/models/marts/_marts.yml and docs/metrics.md. Three lines ("  \n" is a line break in markdown); the first wraps.
GUIDE_NOTE = ("In the data: orders (status, dates, delivery times, review scores, customer city and state), repeat purchases "
              "by customer, products and their categories, anonymous sellers, and item prices and freight.  \n"
              "Revenue is the price of items in delivered orders, without freight, in Brazilian reais.  \n"
              "Not sure what to ask? Try one of the saved questions.")
OWNER_WARNING = "Save only questions you wrote yourself; never copy a question from the eval files."
INTRO = ("Ask a business question about the Olist Brazilian e-commerce data in plain English. An analyst agent writes "
         "and runs the SQL, a reviewer agent checks the answer, and anything the reviewer is not happy with gets one "
         "retry and then goes to a person.")
NOTICE_LINKED = NOTICE.replace("the README", f"the [README]({README_URL})")
STATUSES = ("approved", "approved_after_retry", "needs_human_review", "analyst_failed")
FAILED_BADGE = ("error", "The analyst could not answer this question")  # the only badge left: no "approved" badges
CHART_NOTE = "Chart drawn from the analyst's query results"
MSG_NO_KEY = "Live questions are not available here because the server has no API key set. The saved examples still work."
MSG_SESSION = f"You have used your {SESSION_LIMIT} live questions for this session. The saved examples are free and instant."
MSG_BUSY = "Another live question is being answered right now. Please try again in a minute, or open a saved example."
MSG_DAILY = "The daily limit of live questions has been reached. Please come back tomorrow, or open a saved example."
MSG_TIMEOUT = "That took longer than 5 minutes, so it was stopped. Try a simpler question, or open a saved example."
STDERR_LINES = 20
log = logging.getLogger("streamlit.ask_app")  # the Streamlit server console
MSG_FAILED = "Something went wrong while answering. Please try again later, or open a saved example."

_KEY_SHAPE = re.compile(r"sk-[A-Za-z0-9_\-]{12,}")
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_MD_SPECIAL = re.compile(r"([\\`*_{}\[\]()#<>$&|~:])")
_ABS_PATH = re.compile(r"(?<![\w/.\-])/(?!/)(?:[\w.\-@+~]+/)*[\w.\-@+~]+")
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


def md_plain(text, limit=600):
    """text for a markdown call (st.header, st.button): markdown characters escaped so it is shown as typed, one line."""
    return _MD_SPECIAL.sub(r"\\\1", " ".join(clean(text, limit=limit).split()))


def scrub(text, secrets=(), question=None, limit=2000):
    """text for the owner's failure details and for the server log: the question, the API key (and anything shaped like
    one) and absolute file paths are replaced, control characters dropped."""
    s = "" if text is None else str(text)
    if question and len(question.strip()) >= 4:
        s = s.replace(question.strip(), "[question]")
    return _ABS_PATH.sub("<path>", clean(s, secrets, limit))


def plain_label(text):
    """A button label with markdown characters escaped, so it is shown as typed."""
    return re.sub(r"([\\`*_{}\[\]()#+\-.!|~<>$&])", r"\\\1", clean(text, limit=OWNER_MAX_QUESTION_CHARS))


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


def notify(on_progress, events):
    if on_progress is not None:
        try:
            on_progress(events)
        except Exception:  # a display problem must never stop or fail the run
            pass


def _trace_or_none(path):
    try:
        Path(path).read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return []  # the pipeline has not written an event yet
    except OSError:
        return None
    return _read_trace(path)


def _kill(proc):
    try:
        os.killpg(proc.pid, signal.SIGKILL)  # the pipeline and the agents it started
    except (AttributeError, ProcessLookupError, PermissionError, OSError):
        proc.kill()


def progress_text(events):
    """One fixed line for the progress display, from the trace events seen so far. Never contains SQL or numbers
    from the data. The pipeline copies an attempt's events into the trace when that attempt ends, so in practice the
    line changes at attempt boundaries (nothing yet -> reviewer checking -> revising -> finishing)."""
    events = [e for e in events if isinstance(e, dict)]
    if not events:
        return "Writing SQL…"
    last = max(_count(e.get("attempt")) or 1 for e in events)
    mine = [e for e in events if (_count(e.get("attempt")) or 1) == last]
    reviews = [e for e in mine if e.get("event") == "review"]
    if reviews:
        return "Revising after review…" if reviews[-1].get("verdict") in ("revise", "reject") else "Finishing…"
    if any(e.get("event") == "final" for e in mine):
        return "Reviewer is checking the answer…"
    n_sql = sum(1 for e in mine if e.get("event") == "sql")
    if n_sql:
        return f"Running query {n_sql}…"
    return "Revising after review…" if last > 1 else "Writing SQL…"


def _read_result(path):
    """(dict, None) or (None, "missing" | "unreadable")."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        return None, "missing"
    except OSError:
        return None, "unreadable"
    try:
        data = json.loads(text)
    except ValueError:
        return None, "unreadable"
    return (data, None) if isinstance(data, dict) and isinstance(data.get("status"), str) else (None, "unreadable")


def _raised_at(exc):
    """file name and line of the frame that raised exc, e.g. "ask.py:314" (the file name only, never a full path)."""
    frames = traceback.extract_tb(exc.__traceback__)
    return f"{Path(frames[-1].filename).name}:{frames[-1].lineno}" if frames else None


def failure_info(kind, exit_code=None, side=None, stderr="", env=None, question=None, error=None, where=None):
    """What the owner sees for a failed run, all scrubbed: kind is one of timeout, nonzero_exit, missing_result_file,
    unreadable_result_file, analyst_failed, app_exception. No question text, no key, no absolute paths."""
    secrets = ((env or {}).get(KEY_ENV),)

    def sc(text, limit=300):
        return scrub(text, secrets, question, limit)

    side = side if isinstance(side, dict) else {}
    exits = [a.get("analyst_exit") for a in (side.get("attempts") or []) if isinstance(a, dict)]
    lines = (stderr or "").replace("\r", "").splitlines()[-STDERR_LINES:]
    return {"type": kind, "exit_code": exit_code if isinstance(exit_code, int) else None,
            "status": sc(side.get("status"), 60) or None, "error": sc(error if error is not None else side.get("error")) or None,
            "where": sc(where, 80) or None, "analyst_exits": [x for x in exits if isinstance(x, int)][:5],
            "stderr_tail": [sc(line) for line in lines]}


def failure_text(f):
    """The failure details as plain lines for st.text and the log (the strings are already scrubbed)."""
    out = [f"Failure type: {f['type']}", f"Exit code: {f['exit_code'] if f['exit_code'] is not None else 'none'}",
           f"Pipeline result status: {f['status'] or 'none'}", f"Error field: {f['error'] or 'none'}"]
    if f.get("where"):
        out.append(f"Raised at: {f['where']}")
    if f.get("analyst_exits"):
        out.append(f"Analyst exit codes by attempt: {f['analyst_exits']}")
    out.append(f"Last {len(f['stderr_tail'])} line(s) of the pipeline's stderr:" if f["stderr_tail"] else "The pipeline wrote nothing to stderr.")
    return "\n".join(out + f["stderr_tail"])


def run_pipeline(question, env, cmd=None, timeout=TIMEOUT_SECONDS, on_progress=None):
    """Run the pipeline on one question. {"ok": True, "side": dict, "trace": list} or {"ok": False, "message": str}.
    Nothing the child prints is shown to visitors; its last stderr lines go into the "failure" dict (scrubbed) for the
    owner and the log. on_progress(events) is called once at the start and then about every
    POLL_SECONDS with the trace events so far (None if the trace cannot be read); it never changes the result."""
    cmd = list(cmd) if cmd else [sys.executable, str(PIPELINE)]
    payload = json.dumps({"question": question, "answer_schema": ANSWER_SCHEMA})
    with tempfile.TemporaryDirectory(prefix="ask_") as tmp:
        side_path, trace_path = Path(tmp) / "result.json", Path(tmp) / "trace.jsonl"
        try:
            proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    text=True, cwd=ROOT, start_new_session=True,
                                    env=child_env(env, side_path, trace_path))
        except OSError as exc:
            return {"ok": False, "message": MSG_FAILED, "failure": failure_info(
                "app_exception", env=env, question=question, error=f"{type(exc).__name__}: could not start the pipeline")}
        deadline = time.monotonic() + timeout
        first = True
        while True:
            notify(on_progress, [] if first else _trace_or_none(trace_path))
            try:
                _, stderr = proc.communicate(payload if first else None,
                                             timeout=max(0.01, min(POLL_SECONDS, deadline - time.monotonic())))
                break
            except subprocess.TimeoutExpired:
                if time.monotonic() >= deadline:
                    _kill(proc)
                    _, stderr = proc.communicate()
                    return {"ok": False, "message": MSG_TIMEOUT, "failure": failure_info(
                        "timeout", proc.returncode, None, stderr, env, question, f"stopped after {timeout:g} seconds")}
            first = False
        side, why = _read_result(side_path)
        trace = _read_trace(trace_path)
    code = proc.returncode
    if side is None:
        kind = "nonzero_exit" if code else ("missing_result_file" if why == "missing" else "unreadable_result_file")
        return {"ok": False, "message": MSG_FAILED, "failure": failure_info(kind, code, None, stderr, env, question)}
    failure = failure_info("analyst_failed", code, side, stderr, env, question) if side.get("status") == "analyst_failed" else None
    return {"ok": True, "side": side, "trace": trace, "failure": failure}


def start_live(question, mode, session, env, daily, lock, runner=None, on_progress=None):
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
            result = runner(question, env) if on_progress is None else runner(question, env, on_progress=on_progress)
        except Exception as exc:  # whatever went wrong, the visitor sees one friendly line
            result = {"ok": False, "message": MSG_FAILED, "failure": failure_info(
                "app_exception", env=env, question=question, error=f"{type(exc).__name__}: {exc}", where=_raised_at(exc))}
    finally:
        if held:
            lock.release()
    failure = result.get("failure") if isinstance(result.get("failure"), dict) else None
    outcome = None
    if result.get("ok"):
        try:
            outcome = {"kind": "ok", "message": "", "view": build_view(result["side"], result["trace"], (env.get(KEY_ENV),))}
        except Exception as exc:  # a result the screen cannot be built from: one friendly line, details for the owner
            failure = failure_info("app_exception", env=env, question=question,
                                   error=f"{type(exc).__name__}: {exc}", where=_raised_at(exc))
            result = {"ok": False, "message": MSG_FAILED}
    if outcome is None:
        failure = failure or failure_info("app_exception", env=env, question=question, error="the run returned no result")
        outcome = {"kind": "error", "message": result.get("message") or MSG_FAILED, "view": None}
    if failure:
        log.warning("live run failed (%s mode)\n%s", mode, failure_text(failure))  # scrubbed, no question text
        if not public:
            outcome["failure"] = failure  # only the owner's screen ever gets the details
    return outcome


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

    status = side.get("status") if side.get("status") in STATUSES else "analyst_failed"
    attempts = [a for a in (side.get("attempts") or []) if isinstance(a, dict)]
    prose, envelope = split_response(side.get("shipped_response"))
    answer = envelope.get("answer") if isinstance(envelope.get("answer"), dict) else {}
    cannot = envelope.get("status") == "cannot_answer"
    raw = answer.get("charts") if isinstance(answer.get("charts"), list) else \
        ([answer["chart_data"]] if answer.get("chart_data") is not None else [])  # chart_data: the older single chart
    charts = [dict(zip(("chart", "error"), validate_chart(r, secrets))) for r in raw[:MAX_CHARTS]]
    chart, chart_error = (charts[0]["chart"], charts[0]["error"]) if charts else (None, None)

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
        "caveat": c(answer.get("caveat") if isinstance(answer.get("caveat"), str) else "", 4000)[:MAX_CAVEAT].strip(),
        "status": status, "badge": list(FAILED_BADGE) if status == "analyst_failed" else None,
        "charts": charts, "chart": chart, "chart_error": chart_error,
        "prose": c(prose), "headline": c(answer.get("headline"), 600), "details": strings(answer.get("details")),
        "metric_definition": c(answer.get("metric_definition"), 800), "assumptions": strings(envelope.get("assumptions")),
        "cannot_answer": cannot, "reason": c(envelope.get("reason"), 800) if cannot else "",
        "stakeholder_message": c(side.get("stakeholder_message")), "sql": sql, "reviewer": reviewer, "retry": retry,
        "tokens": tokens, "cost_usd": round(estimate_cost(total_in, total_out), 4),
    }


# -- charts: one validation table, one small draw function per type ----------------------------------------------

PALETTE = ["#0072B2", "#E69F00", "#009E73", "#CC79A7", "#56B4E9", "#D55E00", "#F0E442", "#000000"]  # Okabe-Ito
GREY, PIE_MAX, MAX_CATEGORIES, MAX_SERIES, MAX_SCATTER = "#999999", 8, 60, 6, 300
_num = lambda v: isinstance(v, (int, float)) and not isinstance(v, bool) and v == v and abs(v) != float("inf")
pretty = lambda s: s.replace("_", " ")[:1].upper() + s.replace("_", " ")[1:]


def validate_chart(data, secrets=()):
    """(clean chart, None) or (None, reason). Driven by CHART_TYPES: kind cat = {label, value, series?} points, xy =
    {x, y, label?}; series is no / optional / required; nonneg for parts of a whole and stacks."""
    spec = CHART_TYPES.get(data.get("chart_type")) if isinstance(data, dict) and isinstance(data.get("chart_type"), str) else None
    if spec is None:
        return None, "unknown chart type"
    pts = data.get("points")
    if not isinstance(pts, list) or not all(isinstance(p, dict) for p in pts):
        return None, "points are not a list of objects"
    if not 2 <= len(pts) <= (MAX_SCATTER if spec["kind"] == "xy" else spec.get("max", MAX_CATEGORIES * MAX_SERIES)):
        return None, "wrong number of points"
    out, c = [], lambda t, n=60: clean(t, secrets, n)
    for p in pts:
        if spec["kind"] == "xy":
            if not (_num(p.get("x")) and _num(p.get("y"))) or not isinstance(p.get("label", ""), (str, type(None))):
                return None, "scatter points need numeric x and y"
            out.append({"x": p["x"], "y": p["y"], "label": c(p.get("label") or "")})
            continue
        ser = p.get("series")
        if not isinstance(p.get("label"), str) or not p["label"].strip() or not _num(p.get("value")):
            return None, "each point needs a label and a finite numeric value"
        if (ser is not None and (not isinstance(ser, str) or not ser.strip())) or \
                (spec["series"] == "no" and ser is not None) or (spec["series"] == "required" and ser is None):
            return None, "series is missing or not allowed for this chart type"
        if spec["nonneg"] and p["value"] < 0:
            return None, "values must not be negative for this chart type"
        out.append({"label": c(p["label"]), "value": p["value"], "series": c(ser) if ser else None})
    if spec["kind"] == "cat":
        series, labels = {p["series"] for p in out}, {p["label"] for p in out}
        if (None in series and len(series) > 1) or len(series - {None}) > MAX_SERIES or len(labels) > MAX_CATEGORIES:
            return None, "too many series or categories, or series on only some points"
        if len({(pretty(p["label"]), p["series"]) for p in out}) != len(out):
            return None, "duplicate labels"
        if spec["series"] == "required" and len(series) < 2:
            return None, "needs at least 2 series"
        if spec["total"] and sum(p["value"] for p in out) <= 0:
            return None, "values do not add up to a whole"
    kind, ordered = data["chart_type"], data.get("ordered") is True
    if kind == "funnel":  # steps may not grow (1% tolerance); otherwise it is an ordinary ordered bar chart
        if any(b["value"] > a["value"] * 1.01 for a, b in zip(out, out[1:])):
            kind = "bar"
        elif out[0]["value"] <= 0:
            return None, "the first funnel step must be above zero"
        ordered = True
    return {"chart_type": kind, "title": c(data.get("title"), 120), "unit": c(data.get("unit"), 40),
            "x_unit": c(data.get("x_unit"), 40), "ordered": ordered,
            "note": c(data.get("note"), 200) if isinstance(data.get("note"), str) else "", "points": out}, None


def chart_from(data, secrets=()):
    return validate_chart(data, secrets)[0]


def _chart_ok(chart):
    return validate_chart(chart)[0] is not None


def _base(rows, height=300):
    import altair as alt
    import pandas as pd
    return alt.Chart(pd.DataFrame(rows)).properties(height=height), alt


def _pts(chart):  # category and series names in plain words: underscores to spaces, capitalised
    return [{**p, "label": pretty(p["label"]), "series": pretty(p["series"]) if p.get("series") else None, "tip": _tip(p["value"], chart["unit"])}
            for p in chart["points"]]


def _tip(v, unit):  # a "%" unit shows one decimal and the sign in tooltips
    return f"{v:.1f}%" if unit == "%" else f"{v:,.2f}".rstrip("0").rstrip(".")


def _vaxis(alt, unit):  # ticks like 18% when the unit is "%"
    return alt.Axis(title=unit or None, **({"labelExpr": "datum.label + '%'"} if unit == "%" else {}))


def _series_color(alt, points):
    names = list(dict.fromkeys(p["series"] for p in points))
    return alt.Color("series:N", title=None, scale=alt.Scale(domain=names, range=PALETTE[:len(names)]),
                     legend=alt.Legend(orient="bottom")), names


def draw_bar(chart):  # horizontal, every label in full. Unordered: largest first, a colour per bar up to 10, else top 3
    pts = _pts(chart)  # highlighted. Ordered buckets (day ranges, months) keep their order and use one colour
    if not chart["ordered"]:
        pts.sort(key=lambda p: -p["value"])
    many = len(pts) > 10
    rows = [{"label": p["label"], "value": p["value"], "tip": p["tip"],
             "colour": PALETTE[0] if chart["ordered"] or (many and i < 3) else "#A9BCD0" if many else PALETTE[i % 8]}
            for i, p in enumerate(pts)]
    base, alt = _base(rows, 26 * len(rows) + 40)
    return base.mark_bar().encode(
        y=alt.Y("label:N", sort=[r["label"] for r in rows], title=None, axis=alt.Axis(labelLimit=0)),
        x=alt.X("value:Q", axis=_vaxis(alt, chart["unit"])), color=alt.Color("colour:N", scale=None),
        tooltip=["label", alt.Tooltip("tip", title="value")]), None


def draw_line(chart):  # y starts at 0 when nothing is negative
    pts = _pts(chart)
    base, alt = _base(pts)
    scale = alt.Scale(domainMin=0) if min(p["value"] for p in pts) >= 0 else alt.Scale()
    color = _series_color(alt, pts)[0] if pts[0]["series"] else alt.value(PALETTE[0])
    return base.mark_line(point=True).encode(
        x=alt.X("label:N", sort=list(dict.fromkeys(p["label"] for p in pts)), title=None),
        y=alt.Y("value:Q", axis=_vaxis(alt, chart["unit"]), scale=scale), color=color,
        tooltip=["label", alt.Tooltip("tip", title="value")] + (["series"] if pts[0]["series"] else [])), None


def _grouped(stacked):
    def draw(chart):
        pts = _pts(chart)
        base, alt = _base(pts)
        enc = dict(x=alt.X("label:N", sort=list(dict.fromkeys(p["label"] for p in pts)), title=None),
                   y=alt.Y("value:Q", axis=_vaxis(alt, chart["unit"])), color=_series_color(alt, pts)[0],
                   tooltip=["label", "series", alt.Tooltip("tip", title="value")])
        if not stacked:
            enc["xOffset"] = alt.XOffset("series:N")
        return base.mark_bar().encode(**enc), None
    return draw


def draw_funnel(chart):  # bars in the given order, one colour; counts and percentages computed here, not by the analyst
    pts = _pts(chart)
    first, labels = pts[0]["value"], [p["label"] for p in pts]
    num = lambda v: f"{v:,.0f}" if float(v).is_integer() else f"{v:,.2f}"
    rows = [{"label": p["label"], "value": p["value"], "count": num(p["value"]), "of_first": f"{100 * p['value'] / first:.1f}%",
             "from_previous": "-" if i == 0 else (f"{100 * p['value'] / pts[i - 1]['value']:.1f}%" if pts[i - 1]["value"] else "-"),
             "text": f"{num(p['value'])} ({100 * p['value'] / first:.1f}%)"} for i, p in enumerate(pts)]
    base, alt = _base(rows, 44 * len(rows) + 30)
    y = alt.Y("label:N", sort=labels, title=None, axis=alt.Axis(labelLimit=0))
    x = alt.X("value:Q", axis=_vaxis(alt, chart["unit"]), scale=alt.Scale(domain=[0, max(p["value"] for p in pts) * 1.35]))
    tip = [alt.Tooltip("label", title="Step"), alt.Tooltip("count", title="Count"), alt.Tooltip("of_first", title="Of the first step"),
           alt.Tooltip("from_previous", title="From the previous step")]
    bars = base.mark_bar(color=PALETTE[0]).encode(y=y, x=x, tooltip=tip)
    text = base.mark_text(align="left", dx=5, color="#222222").encode(y=y, x=x, text="text:N")
    return bars + text, "Percentages are computed by the app: each step as a share of the first step, with the conversion from the previous step in the tooltip."


def draw_scatter(chart):
    base, alt = _base(chart["points"])
    return base.mark_circle(size=70, color=PALETTE[0]).encode(
        x=alt.X("x:Q", axis=_vaxis(alt, chart["x_unit"]), scale=alt.Scale(zero=False)), y=alt.Y("y:Q", axis=_vaxis(alt, chart["unit"]), scale=alt.Scale(zero=False)),
        tooltip=["label", "x", "y"]), None


def draw_pie(chart):  # more than PIE_MAX slices: the smallest are grouped into "Other (N)"; percentages in the legend
    pts = sorted(chart["points"], key=lambda p: -p["value"])
    note = None
    if len(pts) > PIE_MAX:
        rest = pts[PIE_MAX:]
        pts = pts[:PIE_MAX] + [{"label": f"Other ({len(rest)})", "value": sum(p["value"] for p in rest)}]
        note = f'Slices beyond the {PIE_MAX} largest are grouped into "{pts[-1]["label"]}".'
    total = sum(p["value"] for p in pts)
    rows = [{"slice": f"{pretty(p['label'])} ({100 * p['value'] / total:.1f}%)", "value": p["value"], "tip": _tip(p["value"], chart["unit"])} for p in pts]
    colours = [GREY if note and i == len(pts) - 1 else PALETTE[i] for i in range(len(pts))]
    base, alt = _base(rows, 320)
    return base.mark_arc().encode(theta=alt.Theta("value:Q", stack=True), order=alt.Order("value:Q", sort="descending"),
                                  color=alt.Color("slice:N", title=None, sort=[r["slice"] for r in rows],
                                                  scale=alt.Scale(domain=[r["slice"] for r in rows], range=colours)),
                                  tooltip=["slice", alt.Tooltip("tip", title="value")]), note


CHART_TYPES = {  # kind, series rule, values must be >= 0, values must add up to a whole, draw function
    "bar": dict(kind="cat", series="no", nonneg=False, total=False, draw=draw_bar),
    "line": dict(kind="cat", series="optional", nonneg=False, total=False, draw=draw_line),
    "pie": dict(kind="cat", series="no", nonneg=True, total=True, draw=draw_pie),
    "grouped_bar": dict(kind="cat", series="required", nonneg=False, total=False, draw=_grouped(False)),
    "stacked_bar": dict(kind="cat", series="required", nonneg=True, total=False, draw=_grouped(True)),
    "scatter": dict(kind="xy", series="no", nonneg=False, total=False, draw=draw_scatter),
    "funnel": dict(kind="cat", series="no", nonneg=True, total=False, draw=draw_funnel, max=8),
}


def draw_chart(chart, st, error=None, owner=False):
    """Draw a checked chart. Anything missing, unknown or malformed draws nothing; only the owner sees why."""
    try:
        if chart is None or not _chart_ok(chart):
            raise ValueError(error or "")
        figure, note = CHART_TYPES[chart["chart_type"]]["draw"](chart)
        figure.to_dict()  # the checks Streamlit runs on it, here, so a broken chart is skipped like an invalid one
    except Exception as exc:
        if owner and (error or str(exc)):
            st.caption(f"No chart drawn: {error or 'it could not be drawn'}")
        return
    if chart["title"]:
        st.text(chart["title"])
    try:
        st.altair_chart(figure, use_container_width=True, theme=None)
    except Exception:  # whatever the chart does, the rest of the page (and the owner's Save button) is still shown
        if owner:
            st.caption("No chart drawn: it could not be shown")
        return
    if chart.get("note"):
        st.caption(md_plain(chart["note"], 200))  # the analyst's own words about periods left out, as typed
    for line in (note, CHART_NOTE):
        if line:
            st.caption(line)


# -- saved examples -----------------------------------------------------------------------------------------

def _valid_view(view):
    if not isinstance(view, dict) or view.get("status") not in STATUSES:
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
    if view.get("chart") is not None and not _chart_ok(view["chart"]):
        return False
    if view.get("chart_error") is not None and not isinstance(view["chart_error"], str):
        return False
    if not isinstance(view.get("caveat", ""), str):
        return False
    charts = view.get("charts", [])
    if not (isinstance(charts, list) and len(charts) <= MAX_CHARTS and all(
            isinstance(c, dict) and (c.get("chart") is None or _chart_ok(c["chart"]))
            and (c.get("error") is None or isinstance(c["error"], str)) for c in charts)):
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
            question = clean(data["question"], limit=OWNER_MAX_QUESTION_CHARS)
            label = data.get("label") if isinstance(data.get("label"), str) else ""
            examples.append({"question": question, "view": data["view"],
                             "label": clean(label.strip(), limit=100) or question})  # no label: the full question
    return examples


def example_from_view(question, view, secrets=(), now=None, label=None):
    """What is saved: the question, an optional short button label (left out when empty: the button then shows the full
    question), the cleaned view and the time. No raw API payloads, no trace events."""
    now = now or dt.datetime.now(dt.timezone.utc)
    out = {"version": 1, "saved_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
           "question": clean(question, secrets, OWNER_MAX_QUESTION_CHARS), "view": view}
    label = clean((label or "").strip(), secrets, 10_000)[:LABEL_CHARS]
    if label:
        out["label"] = label
    return out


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
    """Show one result, answer first: the headline, the chart, then collapsed sections. st is the streamlit module (or a
    recorder in the tests). Model and visitor text goes to st.text and st.code, or through md_plain() into st.header;
    the other markdown calls carry fixed text of ours. A withheld answer shows only the stakeholder message in public
    mode; owner mode adds the SQL and reviewer sections under a "not verified" caption, the model's full response and the
    tokens and cost line."""
    status, t = view["status"], view["tokens"]
    if status == "analyst_failed":
        st.error(FAILED_BADGE[1])
    elif status == "needs_human_review":
        st.markdown("**Message for the person who asked**")
        st.text(view["stakeholder_message"])
        if not owner:
            return
        st.caption("The answer was held back. The details below are shown for transparency and were not verified.")
    else:
        if view["cannot_answer"]:
            st.markdown("**The data cannot answer this**")
            st.text(view["reason"])
        elif view["headline"]:
            st.subheader(md_plain(view["headline"]))
            if view.get("caveat"):
                st.caption(md_plain(view["caveat"], MAX_CAVEAT))  # a neutral line, shown as typed
        charts = view["charts"] if "charts" in view else \
            [{"chart": view.get("chart"), "error": view.get("chart_error")}]  # a saved example from before "charts"
        for i, c in enumerate(charts[:MAX_CHARTS]):
            draw_chart(c["chart"], st, (f"chart {i + 1}: " if len(charts) > 1 else "") + c["error"] if c.get("error") else None, owner)
        if view["details"]:
            with st.expander("Details"):
                st.text("\n".join(f"- {d}" for d in view["details"]))
        with st.expander("Metric definition and assumptions"):
            if view["metric_definition"]:
                st.markdown("**Metric definition used**")
                st.text(view["metric_definition"])
            if view["assumptions"]:
                st.markdown("**Assumptions**")
                st.text("\n".join(f"- {a}" for a in view["assumptions"]))
            st.caption(CURRENCY_NOTE)
    if view["sql"]:
        with st.expander("SQL and results"):
            for q in view["sql"]:
                st.caption(f"Attempt {q['attempt']}" + (" (error)" if q["is_error"] else ""))
                st.code(q["sql"], language="sql")
                st.code(q["result"], language=None)
    if view["reviewer"]:
        with st.expander("How this was checked"):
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
    if owner and view["prose"] and status != "analyst_failed":
        with st.expander("Full response"):
            st.text(view["prose"])
    if owner:  # visitors never see tokens or cost
        st.caption(f"Tokens: {t['analyst_in'] + t['reviewer_in']:,} in / {t['analyst_out'] + t['reviewer_out']:,} out "
                   f"(analyst {t['analyst_in']:,} / {t['analyst_out']:,}, reviewer {t['reviewer_in']:,} / {t['reviewer_out']:,}). "
                   f"Estimated cost ${view['cost_usd']:.2f}: an estimate at list prices (${PRICE_IN:g} / ${PRICE_OUT:g} per "
                   f"million input / output tokens, as of {PRICE_DATE}), with no cache discounts.")


def open_saved(session, example):
    """Button callback: runs before the page is drawn, so the page already knows an answer is on screen."""
    session["shown"] = {"question": example["question"], "view": example["view"], "live": False}
    session.pop("message", None)
    session.pop("failure", None)


def show_failure(failure, st):
    with st.expander("Failure details"):
        st.text(failure_text(failure))


def progress_display(st):
    """(on_progress, finish) for one live question. The st.status block is created when the run starts (never for a
    refused question) and shows only the fixed lines of progress_text(); if the trace cannot be read the line is a
    plain "Working…" with the status block's spinner; if the display itself breaks, the run goes on without it."""
    box = {}

    def on_progress(events):
        try:
            if "status" not in box:
                box["status"], box["text"] = st.status("Writing SQL…", expanded=False), "Writing SQL…"
            text = progress_text(events) if events is not None else "Working…"
            if text != box["text"]:
                box["status"].update(label=text)
                box["text"] = text
        except Exception:
            box["broken"] = True

    def finish(ok):
        if "status" in box and not box.get("broken"):
            box["status"].update(label="Done" if ok else "Stopped", state="complete" if ok else "error")

    return on_progress, finish


def main():
    import streamlit as st

    st.set_page_config(page_title="Ask the AI analyst", layout="wide")
    mode = demo_mode(os.environ)
    owner = mode == "owner"

    @st.cache_resource
    def shared():  # one lock and one counter for every visitor; the script itself re-runs on every click
        return {"lock": threading.Lock(), "daily": DailyCap(daily_cap_limit(os.environ))}

    shared_state = shared()
    title_col, link_col = st.columns([5, 1], vertical_alignment="bottom")  # narrow right column; wraps under the title on phones
    title_col.title("Ask the AI analyst")
    link_col.markdown(GITHUB_LINK_HTML, unsafe_allow_html=True)
    st.write(INTRO)
    st.caption(DATA_NOTE)

    examples = load_examples()
    left, right = st.columns([2, 1])  # the question box comes first in the page, so it is first when the columns stack
    with left:
        question = st.text_area("Your question about the Olist data", key="question", height=68,  # about 2 rows
                                max_chars=OWNER_MAX_QUESTION_CHARS if owner else MAX_QUESTION_CHARS)
        ask_col, left_col = st.columns([1, 3], vertical_alignment="center")
        asked = ask_col.button("Ask live", type="primary")
        counter = left_col.empty()  # filled after the run below, so it already shows the question just used
        status_slot = st.empty()  # the progress box of a live run appears here, right under the button, and is removed after
        if not owner:
            st.caption(LIMITS_NOTE)
        st.caption(NOTICE_LINKED)
        guide_slot = st.empty()  # filled below, only while no answer is on screen
    with right:
        saved_slot = st.container()  # filled below, once it is known whether an answer is on screen

    if asked:
        on_progress, _ = progress_display(status_slot.container())
        outcome = start_live(question, mode, st.session_state, os.environ, shared_state["daily"],
                             shared_state["lock"], on_progress=on_progress)
        status_slot.empty()  # the progress box only lives while the run does
        st.session_state["failure"] = outcome.get("failure") if owner else None
        if outcome["kind"] == "ok":
            st.session_state["shown"] = {"question": question.strip(), "view": outcome["view"], "live": True}
            st.session_state.pop("message", None)
        else:
            st.session_state["message"] = outcome["message"]

    if not owner:
        counter.caption(f"{max(0, SESSION_LIMIT - st.session_state.get('live_runs', 0))} of {SESSION_LIMIT} live questions left")
    if st.session_state.get("message"):
        st.warning(st.session_state["message"])
    if owner and st.session_state.get("failure"):
        show_failure(st.session_state["failure"], st)
    shown = st.session_state.get("shown")
    if not shown:  # the same condition that keeps the saved questions open
        guide_slot.caption(GUIDE_NOTE)
    with saved_slot:
        if examples:
            # before an answer the saved questions are open on the page; with an answer on screen they fold into an
            # expander, so the answer stays close under the Ask live button
            holder = st.expander("Saved questions", expanded=False) if shown else st.container()
            with holder:
                if not shown:
                    st.subheader("Saved questions")
                st.caption("Click one to see the saved answer instantly.")
                st.markdown(SAVED_QUESTION_CSS, unsafe_allow_html=True)
                for i, ex in enumerate(examples):
                    st.button(plain_label(ex["label"]), key=f"example_{i}", help=md_plain(ex["question"], OWNER_MAX_QUESTION_CHARS),
                              width="stretch", on_click=open_saved, args=(st.session_state, ex))
    if shown:
        st.caption(f"{md_plain(shown['question'], OWNER_MAX_QUESTION_CHARS)}  ·  {AI_CAPTION}")
        try:
            render_view(shown["view"], st, owner=owner)
        except Exception as exc:  # a result that cannot be drawn must not hide the owner's Save button
            st.warning("This result could not be displayed." + (f" ({type(exc).__name__} at {_raised_at(exc)})" if owner else ""))
        if owner and shown["live"]:
            label = st.text_input("Short label for the button (optional; empty shows the full question)", value="",
                                  max_chars=LABEL_CHARS, key=f"label_{slugify(shown['question'])}")
            if st.button("Save as example", help=OWNER_WARNING):
                try:
                    path = save_example(example_from_view(shown["question"], shown["view"], (os.environ.get(KEY_ENV),), label=label))
                    st.success(f"Saved as demos/{path.name}")
                except FileExistsError:
                    st.warning("This question is already saved.")
                except (OSError, ValueError):
                    st.warning("Could not save the example.")

    st.caption(FOOTER)  # the very last thing on the page, in both modes, below any answer


if __name__ == "__main__":
    main()
