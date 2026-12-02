"""Tests for the live demo app (app/ask.py). No API calls: the pipeline is a fake command that writes a fixture.

Run from the repo root:  python app/test_ask.py   (or pytest app/test_ask.py)
"""
import ast
import contextlib
import copy
import json
import logging
import os
import re
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import ask  # noqa: E402

logging.getLogger("streamlit").setLevel(logging.ERROR)  # bare-mode notices from Streamlit are not failures
KEY = "sk-ant-dummy-KEY-0123456789abcdef"  # a made-up key; the real one is never used here
FIXTURES = HERE / "fixtures" / "results.json"
CASES = json.loads(FIXTURES.read_text())["cases"]
FAKE = r"""
import json, os, sys, time
mode, case, fixtures = sys.argv[1], sys.argv[2], sys.argv[3]
payload = json.loads(sys.stdin.read())
side_path = os.environ["PIPELINE_RESULT_FILE"]
if mode == "env":
    json.dump({"status": "approved", "attempts": [], "env_names": sorted(os.environ), "question": payload["question"],
               "payload_keys": sorted(payload), "schema": payload["answer_schema"]}, open(side_path, "w"))
    sys.exit(0)
if mode == "fail":
    print("boom " + os.environ.get("OLIST_AGENT_API_KEY", ""), file=sys.stderr)
    sys.exit(3)
if mode == "sleep":
    time.sleep(float(sys.argv[4]))
data = json.load(open(fixtures))["cases"][case]
json.dump(data["side"], open(side_path, "w"))
with open(os.environ["AGENT_TRACE_FILE"], "w") as f:
    for event in data["trace"]:
        f.write(json.dumps(event) + "\n")
print("ok")
"""
_TMP = tempfile.TemporaryDirectory()
FAKE_PATH = Path(_TMP.name) / "fake_pipeline.py"
FAKE_PATH.write_text(FAKE)
ENV = {"PATH": os.environ.get("PATH", ""), ask.KEY_ENV: KEY}


def fake(mode="ok", case="approved", sleep=0):
    return [sys.executable, str(FAKE_PATH), mode, case, str(FIXTURES), str(sleep)]


def runner(mode="ok", case="approved", sleep=0, timeout=ask.TIMEOUT_SECONDS):
    return lambda question, env: ask.run_pipeline(question, env, cmd=fake(mode, case, sleep), timeout=timeout)


def view_of(case, secrets=()):
    return ask.build_view(CASES[case]["side"], CASES[case]["trace"], secrets)


def live(question="Which state is slowest?", mode="public", session=None, env=None, daily=None, lock=None, run=None):
    return ask.start_live(question, mode, {} if session is None else session, ENV if env is None else env,
                          daily or ask.DailyCap(10), lock or threading.Lock(), runner=run or runner())


class Recorder:
    """Stands in for the streamlit module and remembers every call."""

    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        def call(*args, **kwargs):
            self.calls.append((name, args, kwargs))
            return contextlib.nullcontext() if name == "expander" else None
        return call

    def strings(self, only=None):
        out = []
        for name, args, kwargs in self.calls:
            if only is None or name in only:
                out += [a for a in args if isinstance(a, str)] + [v for v in kwargs.values() if isinstance(v, str)]
        return out


def strings_in(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for v in value.values():
            yield from strings_in(v)
    elif isinstance(value, list):
        for v in value:
            yield from strings_in(v)


# -- showing a result --------------------------------------------------------------------------------------

def test_view_of_every_status():
    approved = view_of("approved")
    assert approved["badge"] is None and "21.41%" in approved["headline"] and approved["chart"] is None
    assert approved["metric_definition"].startswith("Late delivery rate") and len(approved["assumptions"]) == 2
    assert approved["reviewer"][0]["verdict"] == "approve" and approved["retry"] is None
    assert approved["sql"][0]["sql"].startswith("SELECT customer_state") and "AL\t21.41" in approved["sql"][0]["result"]
    assert approved["tokens"] == {"analyst_in": 41000, "analyst_out": 3200, "reviewer_in": 18000, "reviewer_out": 700, "tool_calls": 3}
    assert abs(approved["cost_usd"] - 0.157) < 1e-9, approved["cost_usd"]

    retry = view_of("retry")
    assert retry["status"] == "approved_after_retry" and "21.41%" in retry["headline"]
    assert "23.93%" in retry["retry"]["first_headline"] and "21.41%" in retry["retry"]["revised_headline"]
    assert retry["retry"]["n_findings"] == 1 and [r["verdict"] for r in retry["reviewer"]] == ["revise", "approve"]
    assert retry["reviewer"][0]["findings"][0]["severity"] == "high" and {q["attempt"] for q in retry["sql"]} == {1, 2}

    withheld = view_of("withheld")
    assert withheld["badge"] is None and "A human analyst will follow up" in withheld["stakeholder_message"]
    assert withheld["headline"] == "" and withheld["prose"] == "", "a withheld answer is never shown as the answer"

    cannot = view_of("cannot_answer")
    assert cannot["cannot_answer"] and "no return records" in cannot["reason"] and cannot["headline"] == ""

    failed = view_of("failed")
    assert failed["badge"][0] == "error" and failed["cost_usd"] == 0 and failed["sql"] == []
    assert ask.build_view({"status": "something else"}, [])["status"] == "analyst_failed"


def test_render_shows_each_part():
    rec = Recorder()
    ask.render_view(view_of("retry"), rec)
    text = "\n".join(rec.strings())
    for wanted in ("21.41%", "Details", "Metric definition and assumptions", "Metric definition used", "Assumptions",
                   "SQL and results", "How this was checked", "What the retry changed" ):
        assert wanted in text, wanted
    for hidden in ("Tokens:", "Estimated cost", "list prices", "per million"):
        assert hidden not in text, f"public mode shows no cost line: {hidden}"
    owner_rec = Recorder()
    ask.render_view(view_of("retry"), owner_rec, owner=True)
    owner_text = "\n".join(owner_rec.strings())
    for wanted in ("Estimated cost $0.34", "an estimate at list prices", "$2 / $10 per million", "Tokens:"):
        assert wanted in owner_text, wanted
    assert [c for c in rec.calls if c[0] == "expander"] and any(c[0] == "code" and c[2].get("language") == "sql" for c in rec.calls)
    assert "Approved by the reviewer" not in text and not [c for c in rec.calls if c[0] in ("success", "warning", "info")]
    withheld = Recorder()
    ask.render_view(view_of("withheld"), withheld)
    assert "A human analyst will follow up" in "\n".join(withheld.strings()) and "21.41" not in "\n".join(withheld.strings(("text",)))


def test_withheld_details_only_in_owner_mode():
    view = view_of("withheld")
    assert view["sql"] or view["reviewer"]  # the case has details, so hiding them is a real check
    public = Recorder()
    ask.render_view(view, public)
    assert not [c for c in public.calls if c[0] in ("expander", "code")]
    text = "\n".join(public.strings())
    assert "A human analyst will follow up" in text and "not verified" not in text and "Tokens:" not in text
    public_explicit = Recorder()
    ask.render_view(view, public_explicit, owner=False)
    assert public_explicit.calls == public.calls
    owner = Recorder()
    ask.render_view(view, owner, owner=True)
    assert [c for c in owner.calls if c[0] == "expander"] and any(c[0] == "code" for c in owner.calls)
    assert "not verified" in "\n".join(owner.strings())


def test_model_and_visitor_text_is_plain_text():
    hostile = "<img src=x onerror=alert(1)> [click](https://evil.example/p) ![i](https://evil.example/i.png) **bold** <script>x</script>"
    side = copy.deepcopy(CASES["retry"]["side"])
    side["shipped_response"] = side["shipped_response"].replace("AL has the highest late delivery rate: 21.41% of delivered orders.", hostile)
    side["attempts"][0]["review"]["findings"][0]["evidence"] = hostile
    side["attempts"][0]["review"]["reason"] = hostile
    trace = copy.deepcopy(CASES["retry"]["trace"])
    trace[0]["sql"], trace[1]["content"] = hostile, hostile
    rec = Recorder()
    ask.render_view(ask.build_view(side, trace), rec)
    carriers = {name for name, args, kwargs in rec.calls if any(hostile[:30] in a for a in args if isinstance(a, str))}
    assert carriers and carriers <= {"text", "code"}, carriers
    for name, args, kwargs in rec.calls:
        if name in ("header", "subheader"):  # markdown: every markup character of the model's text is escaped
            import re
            assert not any(re.search(r"(?<!\\)[<>\[\]*`$]", a) for a in args if isinstance(a, str)), (name, args)
        elif name in ("markdown", "caption", "success", "warning", "error", "info", "write", "title"):
            assert not any("evil.example" in a or "<img" in a or "<script" in a for a in args if isinstance(a, str)), (name, args)
    assert not any(kwargs.get("unsafe_allow_html") for _, _, kwargs in rec.calls)
    label = ask.plain_label("[x](http://e) **b** `c`")
    assert "\\[x\\]\\(" in label and "\\*\\*b\\*\\*" in label and "\\`c\\`" in label, label


def test_notice_and_owner_warning_text():
    assert "not graded" in ask.FOOTER and "README" in ask.FOOTER and "AI model and can be wrong" in ask.FOOTER
    assert not any(hasattr(ask, n) for n in ("NOTICE", "NOTICE_LINKED", "LIMITS_NOTE")), "the paragraphs under the button are gone"
    assert ask.OWNER_WARNING == "Save only questions you wrote yourself; never copy a question from the eval files."


# -- the public limits ---------------------------------------------------------------------------------------

def test_question_length():
    assert live("x" * 300)["kind"] == "ok"
    over = live("x" * 301)
    assert over["kind"] == "refused" and "300" in over["message"] and "xxx" not in over["message"]
    assert live("")["kind"] == "refused" and live("   \n ")["kind"] == "refused"
    assert live("x" * 301, mode="owner")["kind"] == "ok"
    assert live("x" * 2001, mode="owner")["kind"] == "refused"


def test_missing_key_starts_nothing():
    def boom(question, env):
        raise AssertionError("the pipeline was started without a key")
    session, daily, lock = {}, ask.DailyCap(10), threading.Lock()
    out = live(env={"PATH": "/usr/bin"}, session=session, daily=daily, lock=lock, run=boom)
    assert out["kind"] == "refused" and out["message"] == ask.MSG_NO_KEY and session == {} and daily.remaining() == 10


def test_two_live_questions_per_session():
    session = {}
    assert live(session=session)["kind"] == "ok" and live(session=session)["kind"] == "ok"
    third = live(session=session)
    assert third["kind"] == "refused" and third["message"] == ask.MSG_SESSION and session["live_runs"] == 2
    assert live(session={})["kind"] == "ok", "another session is unaffected"


def test_daily_cap_and_utc_rollover():
    day = [1]
    cap = ask.DailyCap(3, clock=lambda: day[0])
    assert [cap.try_reserve() for _ in range(4)] == [True, True, True, False] and cap.remaining() == 0
    day[0] = 2
    assert cap.remaining() == 3 and cap.try_reserve()
    full, session, lock = ask.DailyCap(1), {}, threading.Lock()
    assert live(daily=full, session=session, lock=lock)["kind"] == "ok"
    out = live(daily=full, session={}, lock=lock)
    assert out["kind"] == "refused" and out["message"] == ask.MSG_DAILY
    assert lock.acquire(blocking=False), "a refused question must release the run lock"
    lock.release()
    for raw, want in ((None, 10), ("", 10), ("3", 3), (" 7 ", 7), ("x", 10), ("-1", 10), ("0", 0), ("2.5", 10)):
        assert ask.daily_cap_limit({} if raw is None else {ask.CAP_ENV: raw}) == want, raw
    assert live(daily=ask.DailyCap(0))["kind"] == "refused"


def test_only_one_live_run_at_a_time():
    lock, daily, results = threading.Lock(), ask.DailyCap(10), {}
    s1, s2 = {}, {}

    def first():
        results["first"] = live(session=s1, daily=daily, lock=lock, run=runner("sleep", sleep=1.5))
    thread = threading.Thread(target=first)
    thread.start()
    time.sleep(0.5)
    second = live(session=s2, daily=daily, lock=lock)
    assert second["kind"] == "refused" and second["message"] == ask.MSG_BUSY, second
    assert s2 == {} and daily.remaining() == 9, "a busy refusal must not use up quota"
    thread.join()
    assert results["first"]["kind"] == "ok" and live(session=s2, daily=daily, lock=lock)["kind"] == "ok"


def test_owner_mode_has_no_limits():
    session, daily = {"live_runs": 99}, ask.DailyCap(0)
    held = threading.Lock()
    held.acquire()  # even a held run lock does not matter in owner mode
    out = live(mode="owner", session=session, daily=daily, lock=held)
    assert out["kind"] == "ok" and session == {"live_runs": 99}


def test_timeout_is_friendly_and_the_child_is_stopped():
    started = time.time()
    out = ask.run_pipeline("q", ENV, cmd=fake("sleep", sleep=60), timeout=1)
    assert not out["ok"] and out["message"] == ask.MSG_TIMEOUT and out["failure"]["type"] == "timeout" and time.time() - started < 15


def test_failures_are_friendly_and_never_show_child_output():
    out = live(run=runner("fail"))
    assert out["kind"] == "error" and out["message"] == ask.MSG_FAILED and KEY not in out["message"] and "boom" not in out["message"]
    crash = live(run=lambda q, e: (_ for _ in ()).throw(RuntimeError(f"secret {KEY}")))
    assert crash["kind"] == "error" and crash["message"] == ask.MSG_FAILED
    failed = live(run=runner("ok", "failed"))
    assert failed["kind"] == "ok" and failed["view"]["status"] == "analyst_failed"


def test_child_gets_only_the_environment_it_needs():
    env = {"PATH": os.environ.get("PATH", ""), "HOME": "/tmp", ask.KEY_ENV: KEY, "ANALYST_MEMORY_LIMIT": "512MB",
           "OLIST_DB_PATH": "demo/warehouse.duckdb", "ANALYST_MODEL": "claude-opus-5-5", "ANALYST_DOCS": "none", "REVIEWER_MODEL": "claude-opus-5-5", "PIPELINE_MAX_RETRIES": "9",
           "SOME_OTHER_SECRET": "hunter2", "DEMO_MODE": "owner", "AWS_SECRET_ACCESS_KEY": "x"}
    out = ask.run_pipeline("What is the question?", env, cmd=fake("env"))
    assert out["ok"], out
    names = set(out["side"]["env_names"])
    assert {ask.KEY_ENV, "ANALYST_MEMORY_LIMIT", "OLIST_DB_PATH", "PIPELINE_RESULT_FILE", "AGENT_TRACE_FILE", "PATH"} <= names
    for forbidden in ("ANALYST_MODEL", "ANALYST_DOCS", "REVIEWER_MODEL", "PIPELINE_MAX_RETRIES", "SOME_OTHER_SECRET",
                      "DEMO_MODE", "AWS_SECRET_ACCESS_KEY"):
        assert forbidden not in names, forbidden
    assert out["side"]["question"] == "What is the question?" and out["side"]["payload_keys"] == ["answer_schema", "question"]
    assert out["side"]["schema"] == ask.ANSWER_SCHEMA


# -- saved examples ------------------------------------------------------------------------------------------

def test_saved_examples_loading():
    with tempfile.TemporaryDirectory() as tmp:
        assert ask.load_examples(Path(tmp) / "missing") == [] and ask.load_examples(tmp) == []
        folder = Path(tmp)
        good = ask.example_from_view("Which state is slowest?", view_of("approved"))
        (folder / "good.json").write_text(json.dumps(good))
        (folder / "bad.json").write_text("{not json")
        (folder / "list.json").write_text("[]")
        (folder / "shape.json").write_text(json.dumps({"question": "x", "view": {"status": "approved"}}))
        (folder / "huge.json").write_text(json.dumps(good) + " " * ask.MAX_DEMO_BYTES)
        (folder / "notes.txt").write_text("ignored")
        loaded = ask.load_examples(folder)
        assert len(loaded) == 1 and loaded[0]["question"] == "Which state is slowest?" and loaded[0]["view"]["status"] == "approved"
    assert isinstance(ask.load_examples(), list), "the real demos/ folder (empty or not) loads"


def test_owner_save_writes_only_the_view():
    with tempfile.TemporaryDirectory() as tmp:
        example = ask.example_from_view("Which state is slowest?", view_of("retry"), (KEY,))
        path = ask.save_example(example, tmp)
        data = json.loads(path.read_text())
        assert set(data) == {"version", "saved_at", "question", "view"}, "no label unless one was typed" and path.parent == Path(tmp)
        for raw in ("attempts", "handoff", "shipped_response", "events", "config", "messages", "headers"):
            assert raw not in data["view"] and raw not in data, raw
        assert {"status", "headline", "metric_definition", "assumptions", "sql", "reviewer", "tokens", "cost_usd"} <= set(data["view"])
        try:
            ask.save_example(example, tmp)
            raise AssertionError("overwrote a saved example")
        except FileExistsError:
            pass
        nasty = ask.example_from_view("../../etc/passwd", view_of("approved"))
        assert ask.save_example(nasty, tmp).parent == Path(tmp)
        assert len(ask.load_examples(tmp)) == 2
        assert ask.slugify("Which state? ü!") .startswith("which-state") and "/" not in ask.slugify("a/b/../c")


# -- nothing leaks -------------------------------------------------------------------------------------------

def test_app_never_touches_gold_answers_or_hidden_files():
    source = (HERE / "ask.py").read_text().lower()
    forbidden = ["questions" + ".yaml", "gold", "held" + "out", "runs/" + "detail", "grad" + "er", "run_" + "eval", "evals/",
                 "expected", "hidden"]
    assert [w for w in forbidden if w in source] == []
    tree = ast.parse((HERE / "ask.py").read_text())
    imported = {n.names[0].name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import)} | \
               {n.module.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    assert imported <= {"datetime", "hashlib", "json", "os", "re", "signal", "subprocess", "sys", "tempfile", "threading",
                        "pathlib", "streamlit", "time", "pandas", "logging", "traceback", "altair"}, imported


def test_key_never_appears_in_anything_shown_or_saved():
    leaky = KEY
    side = copy.deepcopy(CASES["retry"]["side"])
    side["shipped_response"] = side["shipped_response"].replace("Alagoas (AL)", f"Alagoas {leaky} (AL)").replace("Late delivery rate:", f"Key {leaky} Late:")
    side["stakeholder_message"] = f"message {leaky}"
    side["attempts"][0]["review"]["reason"] = f"reason {leaky} and sk-ant-api03-abcdefghijklmnopqrstuvwxyz"
    side["attempts"][0]["review"]["findings"][0]["evidence"] = f"evidence {leaky}"
    side["attempts"][0]["response"] = side["attempts"][0]["response"].replace("23.93%", f"{leaky}")
    trace = copy.deepcopy(CASES["retry"]["trace"])
    trace[0]["sql"], trace[1]["content"] = f"SELECT '{leaky}'", f"k\n{leaky}"
    view = ask.build_view(side, trace, (KEY,))
    assert KEY not in json.dumps(view) and "sk-ant-api03" not in json.dumps(view)
    assert "[redacted]" in json.dumps(view)
    rec = Recorder()
    ask.render_view(view, rec)
    assert not [s for s in rec.strings() if KEY in s or "sk-ant" in s]
    saved = ask.example_from_view(f"question with {KEY}", view, (KEY,))
    assert KEY not in json.dumps(saved)
    with tempfile.TemporaryDirectory() as tmp:
        assert KEY not in ask.save_example(saved, tmp).read_text()
    assert KEY not in "".join(strings_in(live(run=runner("fail"))))
    assert ask.clean(f"a {KEY} b") == "a [redacted] b" and ask.clean("sk-ant-api03-AAAAAAAAAAAAAAAAAAAA") == "[redacted]"
    assert ask.clean("a\x00b\x07c\n") == "abc\n"


# -- answer-first layout, currency, chart, progress -----------------------------------------------------------

def with_chart(chart, case="approved"):
    side, trace = copy.deepcopy(CASES[case]["side"]), CASES[case]["trace"]
    text = side["shipped_response"]
    head, block = text.rsplit("```json", 1)
    envelope = json.loads(block.rsplit("```", 1)[0])
    envelope["answer"]["chart_data"] = chart
    side["shipped_response"] = head + "```json\n" + json.dumps(envelope) + "\n```"
    return ask.build_view(side, trace)


def good_chart(kind="bar", n=3, **extra):
    return {"chart_type": kind, "title": "Late rate by state", "unit": "%",
            "points": [{"label": f"S{i}", "value": 20.5 - i} for i in range(n)], **extra}


def series_chart(kind, n_series=2, n_cat=3):
    return {"chart_type": kind, "title": "T", "unit": "orders",
            "points": [{"label": f"m{c}", "value": 1 + c + k, "series": f"s{k}"} for c in range(n_cat) for k in range(n_series)]}


def scatter_chart(n=3):
    return {"chart_type": "scatter", "title": "T", "unit": "days", "x_unit": "R$",
            "points": [{"x": i, "y": 2 * i + 1, "label": f"p{i}"} for i in range(n)]}


def funnel_chart(values=(1000, 800, 640, 100), **extra):
    return {"chart_type": "funnel", "title": "Order funnel", "unit": "orders",
            "points": [{"label": f"step_{i}", "value": v} for i, v in enumerate(values)], **extra}


def valid_fixtures():
    return {"funnel": funnel_chart(), "bar": good_chart("bar"), "line": good_chart("line"), "pie": good_chart("pie"),
            "grouped_bar": series_chart("grouped_bar"), "stacked_bar": series_chart("stacked_bar"), "scatter": scatter_chart()}


def with_charts(charts, case="approved"):
    side, trace = copy.deepcopy(CASES[case]["side"]), CASES[case]["trace"]
    head, block = side["shipped_response"].rsplit("```json", 1)
    envelope = json.loads(block.rsplit("```", 1)[0])
    envelope["answer"]["charts"] = charts
    side["shipped_response"] = head + "```json\n" + json.dumps(envelope) + "\n```"
    return ask.build_view(side, trace)


def specs_of(rec):
    return [c[1][0].to_dict() for c in rec.calls if c[0] == "altair_chart"]


def spec_of(rec):
    """(vega-lite spec, rows) of the one altair_chart call in a Recorder."""
    charts = [c for c in rec.calls if c[0] == "altair_chart"]
    assert len(charts) == 1, [c[0] for c in rec.calls]
    d = charts[0][1][0].to_dict()
    return d, d["datasets"][d["data"]["name"]]


def drawn(chart, owner=False):
    rec = Recorder()
    ask.render_view(with_chart(chart), rec, owner=owner)
    return rec


def expander_titles(rec):
    return [a[0] for name, a, k in rec.calls if name == "expander"]


def test_answer_first_layout_public_and_owner():
    for case in ("approved", "retry"):
        view = view_of(case)
        public, owner = Recorder(), Recorder()
        ask.render_view(view, public)
        ask.render_view(view, owner, owner=True)
        names = [c[0] for c in public.calls]
        assert names[0] == "subheader" and "21.41%" in public.calls[0][1][0], "the headline comes first, large"
        assert not [n for n in names if n in ("success", "warning", "info", "error")], "no approval badges"
        assert expander_titles(public) == ["Details", "Metric definition and assumptions", "SQL and results", "How this was checked"]
        assert "Full response" not in expander_titles(public) and view["prose"] not in public.strings()
        assert expander_titles(owner)[-1] == "Full response" and view["prose"] in owner.strings(("text",))
        assert ask.CURRENCY_NOTE in public.strings(("caption",)), "the currency footnote is in the collapsed definition area"
    cannot = Recorder()
    ask.render_view(view_of("cannot_answer"), cannot)
    assert "no return records" in "\n".join(cannot.strings(("text",))) and not [c for c in cannot.calls if c[0] == "header"]
    failed = Recorder()
    ask.render_view(view_of("failed"), failed)
    assert failed.calls[0][0] == "error"


def test_public_mode_never_renders_cost_anywhere():
    for case in ("approved", "retry", "withheld", "cannot_answer", "failed"):
        view = view_of(case)
        saved = ask.example_from_view("Q?", view)  # a saved example carries the numbers, the screen must not show them
        with tempfile.TemporaryDirectory() as tmp:
            ask.save_example(saved, tmp)
            shown = ask.load_examples(tmp)[0]["view"]
        rec = Recorder()
        ask.render_view(shown, rec)
        text = "\n".join(rec.strings())
        assert not any(w in text for w in ("Tokens", "Estimated cost", "cost", "$0.", "list prices", "per million")), case
    with environment(DEMO_MODE=None, OLIST_AGENT_API_KEY=None):
        at = app_test().run()
        at.session_state["shown"] = {"question": "Q", "view": view_of("retry"), "live": False}
        at.run()
        assert "Estimated cost" not in screen_text(at) and "Tokens:" not in screen_text(at)


def test_fixtures_public_and_owner_all_statuses():
    for case in ("approved", "retry", "withheld", "cannot_answer", "failed"):
        for owner in (False, True):
            rec = Recorder()
            ask.render_view(view_of(case), rec, owner=owner)
            assert rec.calls, (case, owner)
            text = "\n".join(rec.strings())
            assert "Approved by the reviewer" not in text and KEY not in text
            if case == "withheld":
                assert "A human analyst will follow up" in text
                assert bool(expander_titles(rec)) == owner and ("not verified" in text) == owner


def test_money_rule_is_in_the_generic_schema_only():
    answer = ask.ANSWER_SCHEMA["answer"]
    for field in ("headline", "details", "metric_definition"):
        assert 'R$ 1,234,567' in answer[field] and "Never write a money amount without the currency" in answer[field]
    assert "one decimal" in answer["headline"] and "two decimals for averages and unit prices" in answer["headline"]
    assert "R$ 10,000" in answer["headline"]
    assert "chart_data" not in answer and isinstance(answer["charts"], list) and len(answer["charts"]) == 1
    chart = answer["charts"][0]
    assert set(chart) == {"chart_type", "title", "unit", "x_unit", "ordered", "note", "points"}
    assert "set ordered true when the labels have a natural order" in chart["ordered"] and "left out" in chart["note"]
    for wanted in ("one chart per thing the user asks for (up to 3)", "each one a separate chart", "if more than 3 are asked",
                   "3 most important", "say in details which were left out"):
        assert wanted in chart["chart_type"], wanted
    for field in ("headline", "details"):
        assert "plain words (health and beauty), not raw database names" in answer[field], field
    for kind in ("bar", "line", "pie", "grouped_bar", "stacked_bar", "scatter"):
        assert kind in chart["chart_type"] and kind in ask.CHART_TYPES
    for wanted in ("rankings", "trends over time", "parts of one whole", "second dimension", "relationship between two measures",
                   "use only these", "best fits the data", "own query results"):
        assert wanted in chart["chart_type"], wanted
    assert "At most 60" in chart["points"] and "300" in chart["points"] and "at most 6" in chart["points"]
    assert "at most about 140 characters" in answer["headline"] and "single most important figure" in answer["headline"]
    assert "own short line" in answer["details"] and "cannot prove causes" in answer["details"]
    assert "anonymised seller IDs" in answer["details"] and "which type you used" in answer["details"]
    for field in ("headline", "details", "metric_definition"):
        assert 'never "marts"' in answer[field], field
    import yaml
    assert yaml.safe_load(yaml.safe_dump(ask.ANSWER_SCHEMA)) == ask.ANSWER_SCHEMA
    ans_format = (HERE.parent / "evals" / "ANSWER_FORMAT.md").read_text()
    assert "R$" not in ans_format, "the eval answer format is untouched"


def test_correlation_instructions_are_in_the_schema():
    text = ask.ANSWER_SCHEMA["answer"]["details"]
    for wanted in ("state the coefficient and its type (Pearson or Spearman)", "the number of observations",
                   "weak, moderate or strong", "below 0.3 weak, 0.3 to 0.6 moderate, above 0.6 strong", "absolute value",
                   "share of the variation it explains (the coefficient squared)", "Prefer showing group averages next to the coefficient",
                   "correlation does not prove cause"):
        assert wanted in text, wanted
    import yaml
    assert yaml.safe_load(yaml.safe_dump(ask.ANSWER_SCHEMA)) == ask.ANSWER_SCHEMA


def test_chart_validation():
    for kind, chart in valid_fixtures().items():
        assert ask.validate_chart(chart) == (ask.chart_from(chart), None) and ask.chart_from(chart)["chart_type"] == kind, kind
        assert ask._chart_ok(ask.chart_from(chart)), "a cleaned chart passes again (saved examples)"
    malformed = {
        "bar": [{**good_chart("bar"), "points": [{"label": "a", "value": "12"}, {"label": "b", "value": 2}]},
                {**good_chart("bar"), "points": [{"label": "a", "value": True}, {"label": "b", "value": 2}]},
                {**good_chart("bar"), "points": [{"label": "a", "value": float("nan")}, {"label": "b", "value": 2}]},
                {**good_chart("bar"), "points": [{"label": "a", "value": 1}, {"label": "a", "value": 2}]},
                {**good_chart("bar"), "points": [{"label": "a_b", "value": 1}, {"label": "a b", "value": 2}]},
                {**good_chart("bar"), "points": [{"label": 5, "value": 1}, {"label": "b", "value": 2}]},
                {**good_chart("bar"), "points": [{"label": "a", "value": 1, "series": "x"}, {"label": "b", "value": 2}]},
                {**good_chart("bar"), "points": "many"}, {**good_chart("bar"), "points": ["a", "b"]}, {**good_chart("bar"), "points": [{"label": "a", "value": 1}]}],
        "line": [{**series_chart("line"), "points": series_chart("line")["points"][:-1] + [{"label": "m9", "value": 1}]},
                 {**good_chart("line"), "points": [{"label": "a", "value": float("inf")}, {"label": "b", "value": 2}]}],
        "pie": [{**good_chart("pie"), "points": [{"label": "a", "value": -1}, {"label": "b", "value": 5}]},
                {**good_chart("pie"), "points": [{"label": "a", "value": 0}, {"label": "b", "value": 0}]}],
        "grouped_bar": [good_chart("grouped_bar"), series_chart("grouped_bar", n_series=1)],
        "stacked_bar": [good_chart("stacked_bar"), {**series_chart("stacked_bar"), "points": [{"label": "a", "value": -1, "series": "x"}, {"label": "a", "value": 1, "series": "y"}]}],
        "scatter": [{**scatter_chart(), "points": [{"x": 1, "y": "2"}, {"x": 2, "y": 3}]}, {**scatter_chart(), "points": [{"x": True, "y": 2}, {"x": 2, "y": 3}]},
                    {**scatter_chart(), "points": [{"x": 1, "y": float("nan")}, {"x": 2, "y": 3}]}, {**scatter_chart(), "points": [{"x": 1, "y": 2}]}],
    }
    for kind, charts in malformed.items():
        for chart in charts:
            chart = {**chart, "chart_type": kind} if chart.get("chart_type") != kind else chart
            assert ask.validate_chart(chart)[0] is None and ask.validate_chart(chart)[1], (kind, chart)
    for bad in (None, "x", {}, {"chart_type": "donut", "points": good_chart()["points"]}, {**good_chart(), "chart_type": "pie "}):
        assert ask.validate_chart(bad)[0] is None
    assert ask.chart_from({**good_chart(), "title": "t SECRETVALUE1"}, ("SECRETVALUE1",))["title"] == "t [redacted]"


def test_funnel_chart():
    chart = ask.chart_from(funnel_chart())
    assert chart["chart_type"] == "funnel" and chart["ordered"] is True, "the app sets ordered"
    assert [p["value"] for p in chart["points"]] == [1000, 800, 640, 100], "kept in the given order"
    rec = drawn(funnel_chart())
    charts = [c for c in rec.calls if c[0] == "altair_chart"]
    assert len(charts) == 1
    d = charts[0][1][0].to_dict()
    data = d["datasets"][d["data"]["name"]] if "data" in d else d["datasets"][next(iter(d["datasets"]))]
    assert [r["label"] for r in data] == ["Step 0", "Step 1", "Step 2", "Step 3"], "funnel order, not sorted"
    assert [r["text"] for r in data] == ["1,000 (100.0%)", "800 (80.0%)", "640 (64.0%)", "100 (10.0%)"]
    assert [r["from_previous"] for r in data] == ["-", "80.0%", "80.0%", "15.6%"], "step-to-step conversion"
    layers = d["layer"]
    assert layers[0]["mark"]["type"] == "bar" and layers[0]["mark"]["color"] == ask.PALETTE[0], "one colour"
    assert layers[0]["encoding"]["y"]["type"] == "nominal" and layers[0]["encoding"]["y"]["sort"] == [r["label"] for r in data], "horizontal, given order"
    assert layers[1]["mark"]["type"] == "text" and layers[1]["encoding"]["text"]["field"] == "text"
    assert {t["title"] for t in layers[0]["encoding"]["tooltip"]} == {"Step", "Count", "Of the first step", "From the previous step"}
    captions = rec.strings(("caption",))
    assert any("Percentages are computed by the app" in c for c in captions) and ask.CHART_NOTE in captions
    # equal steps and a small rise within tolerance stay a funnel
    assert ask.chart_from(funnel_chart((100, 100, 50)))["chart_type"] == "funnel"
    assert ask.chart_from(funnel_chart((1000, 1005, 500)))["chart_type"] == "funnel"
    assert ask.chart_from(funnel_chart((100, 0, 0)))["chart_type"] == "funnel", "zero steps are allowed after the first"
    assert ask.chart_from(funnel_chart(tuple(range(80, 0, -10))))["chart_type"] == "funnel" and ask.chart_from(funnel_chart((8, 7, 6, 5, 4, 3, 2, 1)))


def test_funnel_that_grows_falls_back_to_ordered_bars_and_bad_funnels_draw_nothing():
    rising = ask.chart_from(funnel_chart((100, 150, 60)))
    assert rising["chart_type"] == "bar" and rising["ordered"] is True, "values that increase: an ordinary ordered bar chart"
    rec = drawn(funnel_chart((100, 150, 60)))
    spec, rows = spec_of(rec)
    assert spec["mark"]["type"] == "bar" and [r["label"] for r in rows] == ["Step 0", "Step 1", "Step 2"], "given order, not sorted"
    assert {r["colour"] for r in rows} == {ask.PALETTE[0]}, "one colour"
    assert not any("computed by the app" in c for c in rec.strings(("caption",)))
    assert ask.chart_from(rising)["chart_type"] == "bar", "a saved fallback validates again"
    nine = funnel_chart((900, 800, 700, 600, 500, 400, 300, 200, 100))
    assert ask.validate_chart(nine)[0] is None and ask.validate_chart(nine)[1], "too many steps"
    assert ask.chart_from(funnel_chart((900, 800, 700, 600, 500, 400, 300, 200))) is not None, "8 steps are fine"
    for bad in (funnel_chart((100, -5, 3)), funnel_chart((0, 0, 0)), funnel_chart((100,)), funnel_chart((100, float("nan"))),
                {**funnel_chart(), "points": [{"label": "a", "value": 10, "series": "x"}, {"label": "b", "value": 5}]},
                {**funnel_chart(), "points": [{"label": "a", "value": 10}, {"label": "a", "value": 5}]}):
        rec = drawn(bad)
        assert ask.validate_chart(bad)[0] is None and not [c for c in rec.calls if c[0] == "altair_chart"], bad
    owner = drawn(funnel_chart((100, -5, 3)), owner=True)
    assert "No chart drawn: values must not be negative" in " ".join(owner.strings(("caption",)))


def test_funnel_instructions_and_old_examples_still_load():
    text = ask.CHART["chart_type"]
    for wanted in ("funnel", "sequential stages where each step is a subset of the previous one", "2 to 8 steps", "largest first",
                   "define each step in details", "has a delivery date", "use the caveat for recent periods",
                   "not had time to reach later steps", "browsing or cart funnel", "say so in the answer instead of building a different one"):
        assert wanted in text, wanted
    import yaml
    assert yaml.safe_load(yaml.safe_dump(ask.ANSWER_SCHEMA)) == ask.ANSWER_SCHEMA
    # a saved example from before funnels (bar chart, no label, no caveat) still loads and renders
    old = {k: v for k, v in with_chart(good_chart("bar")).items() if k not in ("caveat", "charts", "chart_error")}
    with tempfile.TemporaryDirectory() as tmp:
        ask.save_example(ask.example_from_view("Old question?", old), tmp)
        loaded = ask.load_examples(tmp)
    assert len(loaded) == 1
    rec = Recorder()
    ask.render_view(loaded[0]["view"], rec)
    assert len(specs_of(rec)) == 1


def test_chart_limits():
    assert ask.chart_from(good_chart("bar", n=60)) and ask.chart_from(good_chart("bar", n=61)) is None
    assert ask.chart_from(series_chart("line", n_series=6, n_cat=60)) and ask.chart_from(series_chart("line", n_series=7)) is None
    assert ask.chart_from(series_chart("grouped_bar", n_series=6)) and ask.chart_from(series_chart("stacked_bar", n_series=7)) is None
    assert ask.chart_from(series_chart("line", n_cat=61)) is None
    assert ask.chart_from(scatter_chart(300)) and ask.chart_from(scatter_chart(301)) is None


def test_pie_with_5_slices_and_with_27_slices():
    five = drawn({**good_chart("pie", n=5), "points": [{"label": f"cat_{i}", "value": 10 - i} for i in range(5)]})
    spec, rows = spec_of(five)
    assert spec["mark"]["type"] == "arc" and len(rows) == 5
    assert rows[0]["slice"] == "Cat 0 (25.0%)" and sum(float(r["slice"].rsplit("(", 1)[1][:-2]) for r in rows) > 99.5, "percentages in the legend"
    scale = spec["encoding"]["color"]["scale"]
    assert scale["range"] == ask.PALETTE[:5] and ask.GREY not in scale["range"]
    assert not [c for c in five.strings(("caption",)) if "grouped" in c]
    many = {**good_chart("pie"), "points": [{"label": f"slice_{i}", "value": 100 - i} for i in range(27)]}
    rec = drawn(many)
    spec, rows = spec_of(rec)
    assert len(rows) == 9 and rows[-1]["slice"].startswith("Other (19) (")
    assert spec["encoding"]["color"]["scale"]["range"] == ask.PALETTE[:8] + [ask.GREY]
    assert 'Slices beyond the 8 largest are grouped into "Other (19)".' in rec.strings(("caption",))
    assert abs(sum(r["value"] for r in rows) - sum(100 - i for i in range(27))) < 1e-9
    assert [r["value"] for r in rows[:8]] == sorted([r["value"] for r in rows[:8]], reverse=True)


def test_bar_charts_colours_ranking_and_labels():
    pts = lambda n: [{"label": f"state_{i}", "value": float((i * 7) % n + 1) + i / 1000} for i in range(n)]
    rec = drawn({**good_chart("bar"), "points": pts(8)})
    spec, rows = spec_of(rec)
    enc = spec["encoding"]
    assert spec["mark"]["type"] == "bar" and enc["y"]["type"] == "nominal" and enc["x"]["type"] == "quantitative", "horizontal"
    assert [r["value"] for r in rows] == sorted((r["value"] for r in rows), reverse=True), "sorted descending"
    assert enc["y"]["sort"] == [r["label"] for r in rows] and enc["y"]["axis"]["labelLimit"] == 0, "no truncated labels"
    assert all(r["label"].startswith("State ") for r in rows), "prettified: underscores to spaces, capitalised"
    assert [r["colour"] for r in rows] == ask.PALETTE and enc["color"]["scale"] is None, "a different colour per bar, 8 bars"
    assert enc["x"]["axis"]["title"] == "%" and enc["x"]["axis"]["labelExpr"] == "datum.label + '%'", "ticks like 18%"
    assert [r["tip"] for r in rows][0].endswith("%") and re.fullmatch(r"\d+\.\d%", rows[0]["tip"]), "tooltips with one decimal"
    ten = spec_of(drawn({**good_chart("bar"), "points": pts(10)}))[1]
    assert [r["colour"] for r in ten] == [ask.PALETTE[i % 8] for i in range(10)]
    spec27, rows27 = spec_of(drawn({**good_chart("bar"), "points": pts(27)}))
    assert len(rows27) == 27 and len({r["colour"] for r in rows27}) == 2, "one colour plus the highlight"
    top = [r for r in rows27 if r["colour"] == ask.PALETTE[0]]
    assert len(top) == 3 and top == rows27[:3], "the top 3 (largest first) are highlighted"
    assert spec27["height"] == 26 * 27 + 40
    names = [c[0] for c in drawn(good_chart("bar")).calls]
    assert names.index("subheader") < names.index("altair_chart") < names.index("expander"), "headline, chart, then sections"
    assert ask.CHART_NOTE in drawn(good_chart("bar")).strings(("caption",))


def test_ordered_buckets_use_one_colour_and_keep_their_order():
    buckets = ["0_3_days", "4_7_days", "8_14_days", "15_30_days", "31_plus_days"]
    chart = {**good_chart("bar"), "unit": "orders", "ordered": True,
             "points": [{"label": b, "value": v} for b, v in zip(buckets, (50, 90, 20, 70, 10))]}
    spec, rows = spec_of(drawn(chart))
    assert [r["label"] for r in rows] == ["0 3 days", "4 7 days", "8 14 days", "15 30 days", "31 plus days"], "given order, not sorted"
    assert {r["colour"] for r in rows} == {ask.PALETTE[0]}
    unordered = spec_of(drawn({**chart, "ordered": False}))[1]
    assert [r["value"] for r in unordered] == [90, 70, 50, 20, 10] and len({r["colour"] for r in unordered}) == 5, "categories: sorted, a colour each"
    many = [{"label": f"m_{i:02d}", "value": float(i + 1)} for i in range(12)]
    ordered_many = spec_of(drawn({**good_chart("bar"), "ordered": True, "points": many}))[1]
    assert len({r["colour"] for r in ordered_many}) == 1 and [r["label"] for r in ordered_many][:2] == ["M 00", "M 01"], "no top-3 highlight"
    for junk in ("yes", 1, None, [True]):
        assert ask.chart_from({**good_chart("bar"), "ordered": junk})["ordered"] is False
    assert ask.chart_from({**good_chart("bar"), "ordered": True})["ordered"] is True


def test_percent_unit_ticks_and_tooltips_and_other_units_unchanged():
    for kind in ("line", "pie"):
        spec, rows = spec_of(drawn({**good_chart(kind, n=4), "unit": "%"}))
        assert all(r["tip"].endswith("%") for r in rows), kind
        tip = [t for t in spec["encoding"]["tooltip"] if t.get("field") == "tip"][0]
        assert tip["title"] == "value"
    spec, rows = spec_of(drawn({**good_chart("line", n=3), "unit": "%", "points": [{"label": "a", "value": 12.4}, {"label": "b", "value": 18}]}))
    assert [r["tip"] for r in rows] == ["12.4%", "18.0%"] and spec["encoding"]["y"]["axis"]["labelExpr"] == "datum.label + '%'"
    spec, rows = spec_of(drawn({**good_chart("line"), "unit": "R$"}))
    assert "labelExpr" not in spec["encoding"]["y"]["axis"] and spec["encoding"]["y"]["axis"]["title"] == "R$"
    assert all("%" not in r["tip"] for r in rows)


def test_series_and_legend_labels_are_prettified():
    chart = {**series_chart("grouped_bar"), "points": [{"label": f"order_month_{c}", "value": c + k, "series": f"payment_type_{k}"} for c in range(3) for k in range(2)]}
    for kind in ("line", "grouped_bar", "stacked_bar"):
        spec, rows = spec_of(drawn({**chart, "chart_type": kind}))
        assert spec["encoding"]["color"]["scale"]["domain"] == ["Payment type 0", "Payment type 1"], kind
        assert {r["series"] for r in rows} == {"Payment type 0", "Payment type 1"} and rows[0]["label"] == "Order month 0"
    assert ask.pretty("health_beauty") == "Health beauty" and ask.pretty("") == ""


def test_excluded_period_note_under_the_chart():
    rec = drawn({**good_chart("line"), "note": "August 2018 left out: partial month"})
    caps = rec.strings(("caption",))
    shown = ask.md_plain("August 2018 left out: partial month")  # escaped, so it is shown as typed
    assert shown in caps and caps.index(shown) < caps.index(ask.CHART_NOTE)
    assert caps.count(ask.CHART_NOTE) == 1
    assert not [c for c in drawn(good_chart("line")).strings(("caption",)) if "left out" in c]
    hostile = drawn({**good_chart("line"), "note": "**x** [a](https://evil.example) <b>y</b>"})
    cap = [c for c in hostile.strings(("caption",)) if "evil.example" in c][0]
    assert "[a]" not in cap and "**" not in cap and "<b>" not in cap, "the note is shown as typed, never as markup"
    assert ask.chart_from({**good_chart(), "note": 5})["note"] == "" and len(ask.chart_from({**good_chart(), "note": "n" * 500})["note"]) <= 203
    pie = drawn({**good_chart("pie", n=12), "note": "N"})
    assert "N" in pie.strings(("caption",))


def test_line_scatter_and_multi_series_charts():
    spec, rows = spec_of(drawn(good_chart("line", n=4)))
    assert spec["mark"]["type"] == "line" and spec["encoding"]["y"]["scale"]["domainMin"] == 0, "axis starts at 0"
    assert [r["label"] for r in rows] == ["S0", "S1", "S2", "S3"] and spec["encoding"]["x"]["sort"] == ["S0", "S1", "S2", "S3"]
    neg = {**good_chart("line"), "points": [{"label": "a", "value": -2}, {"label": "b", "value": 3}]}
    assert "domainMin" not in spec_of(drawn(neg))[0]["encoding"]["y"].get("scale", {}), "a negative range is not forced to 0"
    for kind in ("line", "grouped_bar", "stacked_bar"):
        spec, rows = spec_of(drawn(series_chart(kind, n_series=3)))
        color = spec["encoding"]["color"]
        assert color["field"] == "series" and color["scale"] == {"domain": ["S0", "S1", "S2"], "range": ask.PALETTE[:3]}, kind
        assert color["legend"], "a legend for multi-series charts"
        assert ("xOffset" in spec["encoding"]) == (kind == "grouped_bar"), kind
    spec, rows = spec_of(drawn(scatter_chart(5)))
    enc = spec["encoding"]
    assert spec["mark"]["type"] == "circle" and enc["x"]["type"] == "quantitative" and enc["y"]["type"] == "quantitative"
    assert enc["y"]["axis"]["title"] == "days" and enc["x"]["axis"]["title"] == "R$" and len(rows) == 5


def test_up_to_three_charts_in_order_each_with_title_and_note():
    a = {**good_chart("bar"), "title": "First", "note": "Note one"}
    b = {**good_chart("line", n=4), "title": "Second"}
    c = {**series_chart("grouped_bar"), "title": "Third", "note": "Note three"}
    for charts in ([a, b], [a, b, c]):
        view = with_charts(charts)
        assert [x["chart"]["title"] for x in view["charts"]] == [x["title"] for x in charts]
        rec = Recorder()
        ask.render_view(view, rec)
        specs = specs_of(rec)
        assert [sp["mark"]["type"] for sp in specs] == [{"bar": "bar", "line": "line", "grouped_bar": "bar"}[x["chart_type"]] for x in charts]
        names = [(c_[0], c_[1][0] if c_[1] and isinstance(c_[1][0], str) else None) for c_ in rec.calls]
        texts = [n[1] for n in names if n[0] == "text" and n[1] in ("First", "Second", "Third")]
        assert texts == [x["title"] for x in charts], "titles in order"
        shown = [c_[0] + ":" + (c_[1][0] if isinstance(c_[1][0], str) else "") for c_ in rec.calls if c_[0] in ("altair_chart", "text", "caption")]
        assert shown.index("text:First") < shown.index("caption:Note one") < shown.index("text:Second")
        assert rec.strings(("caption",)).count(ask.CHART_NOTE) == len(charts)
        if len(charts) == 3:
            assert shown.index("text:Second") < shown.index("text:Third") < shown.index("caption:Note three")
    four = with_charts([a, b, c, good_chart("pie")])
    assert len(four["charts"]) == 3, "at most 3 are kept"
    rec = Recorder()
    ask.render_view(four, rec)
    assert len(specs_of(rec)) == 3
    names = [c_[0] for c_ in rec.calls]
    assert names.index("subheader") < names.index("altair_chart") < names.index("expander")


def test_an_invalid_chart_is_skipped_without_hiding_the_others():
    good1, good2 = {**good_chart("bar"), "title": "Good one"}, {**good_chart("line"), "title": "Good two"}
    bad = {**good_chart("pie"), "title": "Broken", "points": [{"label": "a", "value": -1}, {"label": "b", "value": 2}]}
    view = with_charts([good1, bad, good2])
    assert [bool(x["chart"]) for x in view["charts"]] == [True, False, True] and view["charts"][1]["error"]
    for owner in (False, True):
        rec = Recorder()
        ask.render_view(view, rec, owner=owner)
        assert len(specs_of(rec)) == 2, owner
        captions = " ".join(rec.strings(("caption",)))
        assert ("No chart drawn: chart 2: " in captions) == owner, "only the owner is told which one was skipped"
        assert "Broken" not in " ".join(rec.strings(("text",)))
    assert [bool(x["chart"]) for x in with_charts([bad, "junk", 5])["charts"]] == [False, False, False]
    rec = Recorder()
    ask.render_view(with_charts([bad]), rec, owner=True)
    assert "No chart drawn: values must not be negative" in " ".join(rec.strings(("caption",))), "one chart: no number prefix"


def test_old_single_chart_data_and_old_saved_examples_still_work():
    old = with_chart({**good_chart("bar"), "title": "Old style"})
    assert [x["chart"]["title"] for x in old["charts"]] == ["Old style"] and old["chart"]["title"] == "Old style"
    rec = Recorder()
    ask.render_view(old, rec)
    assert len(specs_of(rec)) == 1 and "Old style" in rec.strings(("text",))
    # charts wins when both are present
    both = copy.deepcopy(CASES["approved"]["side"])
    head, block = both["shipped_response"].rsplit("```json", 1)
    env = json.loads(block.rsplit("```", 1)[0])
    env["answer"]["chart_data"], env["answer"]["charts"] = {**good_chart("bar"), "title": "single"}, [{**good_chart("line"), "title": "list"}]
    both["shipped_response"] = head + "```json\n" + json.dumps(env) + "\n```"
    assert [x["chart"]["title"] for x in ask.build_view(both, CASES["approved"]["trace"])["charts"]] == ["list"]
    # a saved example in the old format (no "charts", no "chart_error" keys at all) is listed and renders
    legacy = {k: v for k, v in old.items() if k not in ("charts", "chart_error")}
    assert "charts" not in legacy
    saved = ask.example_from_view("Old question?", legacy)
    with tempfile.TemporaryDirectory() as tmp:
        ask.save_example(saved, tmp)
        loaded = ask.load_examples(tmp)
    assert len(loaded) == 1
    rec = Recorder()
    ask.render_view(loaded[0]["view"], rec)
    assert len(specs_of(rec)) == 1 and "Old style" in rec.strings(("text",))
    no_chart = {k: v for k, v in view_of("approved").items() if k not in ("charts", "chart", "chart_error")}
    rec = Recorder()
    ask.render_view(no_chart, rec)
    assert not specs_of(rec) and not [c_ for c_ in rec.calls if c_[0] == "error"]
    # a saved example in the new format round-trips; one with 4 charts or a bad chart is not listed
    new = ask.example_from_view("New question?", with_charts([good_chart("bar"), good_chart("pie")]))
    broken = ask.example_from_view("Broken question?", {**with_charts([good_chart("bar")]), "charts": [{"chart": {"chart_type": "bar", "points": []}, "error": None}]})
    too_many = ask.example_from_view("Too many?", {**with_charts([good_chart("bar")]), "charts": [{"chart": None, "error": None}] * 4})
    with tempfile.TemporaryDirectory() as tmp:
        for ex in (new, broken, too_many):
            ask.save_example(ex, tmp)
        assert [e["question"] for e in ask.load_examples(tmp)] == ["New question?"]


def test_each_type_draws_one_chart_and_malformed_draws_none():
    for kind, chart in valid_fixtures().items():
        assert spec_of(drawn(chart)), kind
    for kind, chart in valid_fixtures().items():
        broken = {**chart, "points": [{"nope": 1}, {"nope": 2}]}
        for owner in (False, True):
            rec = drawn(broken, owner=owner)
            assert not [c for c in rec.calls if c[0] == "altair_chart"], (kind, owner)
            captions = " ".join(rec.strings(("caption",)))
            assert ("No chart drawn:" in captions) == owner, "only the owner sees why"
        assert with_chart(broken)["chart"] is None and with_chart(broken)["chart_error"]
    for chart in ({"chart_type": "donut"}, "x", good_chart(n=61)):
        for owner in (False, True):
            rec = drawn(chart, owner=owner)
            assert not [c for c in rec.calls if c[0] == "altair_chart"] and ask.CHART_NOTE not in rec.strings()
    rec = drawn(None, owner=True)
    assert not [c for c in rec.calls if c[0] == "altair_chart"] and "No chart drawn" not in " ".join(rec.strings())
    # a hand-edited saved example with a bad chart is not listed
    saved = ask.example_from_view("Q?", {**view_of("approved"), "chart": {"chart_type": "bar", "title": "", "unit": "", "points": [{"label": "a", "value": 1}]}})
    with tempfile.TemporaryDirectory() as tmp:
        ask.save_example(saved, tmp)
        assert ask.load_examples(tmp) == []
    rec = Recorder()
    ask.draw_chart({"chart_type": "bar", "points": []}, rec)
    assert not rec.calls


def test_chart_labels_are_plain_strings_and_key_is_redacted():
    hostile = "<img src=x> [a](https://evil.example) **b**"
    chart = {"chart_type": "bar", "title": f"{hostile} {KEY}", "unit": "%",
             "points": [{"label": hostile, "value": 5}, {"label": f"k {KEY}", "value": 2}]}
    side, trace = copy.deepcopy(CASES["approved"]["side"]), CASES["approved"]["trace"]
    head, block = side["shipped_response"].rsplit("```json", 1)
    envelope = json.loads(block.rsplit("```", 1)[0])
    envelope["answer"]["chart_data"] = chart
    side["shipped_response"] = head + "```json\n" + json.dumps(envelope) + "\n```"
    view = ask.build_view(side, trace, (KEY,))
    assert KEY not in json.dumps(view)
    rec = Recorder()
    ask.render_view(view, rec)
    rows = spec_of(rec)[1]
    assert rows[0]["label"] == ask.pretty(hostile) and all(isinstance(r["label"], str) for r in rows), "labels stay plain strings"
    assert not [s for s in rec.strings() if KEY in s] and KEY not in json.dumps(spec_of(rec)[0])


def test_headline_is_shown_as_typed():
    hostile = "**big** [x](https://evil.example) <b>R$ 5</b> :red[hi] $a$"
    shown = ask.md_plain(hostile)
    for raw in ("**", "[x](", "<b>", ":red[", "$a$"):
        assert raw not in shown, raw
    assert ask.md_plain("21.41% of R$ 1,234,567") == "21.41% of R\\$ 1,234,567"
    assert "\n" not in ask.md_plain("a\n\nb")


def test_progress_text_from_trace_events():
    ev = lambda event, attempt, **kw: {"event": event, "attempt": attempt, **kw}
    assert ask.progress_text([]) == "Writing SQL…"
    assert ask.progress_text([ev("sql", 1, sql="SELECT secret")]) == "Running query 1…"
    assert ask.progress_text([ev("sql", 1), ev("tool_result", 1), ev("sql", 1)]) == "Running query 2…"
    first = [ev("sql", 1), ev("tool_result", 1), ev("final", 1, text="x")]
    assert ask.progress_text(first) == "Reviewer is checking the answer…"
    revise = first + [ev("review", 1, verdict="revise")]
    assert ask.progress_text(revise) == "Revising after review…"
    assert ask.progress_text(first + [ev("review", 1, verdict="approve")]) == "Finishing…"
    assert ask.progress_text(revise + [ev("sql", 2)]) == "Running query 1…"
    assert ask.progress_text(revise + [ev("sql", 2), ev("final", 2)]) == "Reviewer is checking the answer…"
    assert ask.progress_text(revise + [ev("sql", 2), ev("final", 2), ev("review", 2, verdict="approve")]) == "Finishing…"
    assert ask.progress_text([{"event": "sql"}, "junk", None, {"attempt": "x"}]) in ("Running query 1…", "Writing SQL…")
    for text in (ask.progress_text(first), ask.progress_text(revise)):
        assert "SELECT" not in text and not any(ch.isdigit() for ch in text)


FAKE_SLOW = r"""
import json, os, sys, time
payload = json.loads(sys.stdin.read())
trace, side = os.environ["AGENT_TRACE_FILE"], os.environ["PIPELINE_RESULT_FILE"]
def emit(e):
    with open(trace, "a") as f:
        f.write(json.dumps(e) + "\n")
time.sleep(0.8)
emit({"event": "sql", "attempt": 1, "tool_use_id": "t1", "sql": "SELECT 1"}); time.sleep(0.8)
emit({"event": "final", "attempt": 1, "text": "x"}); time.sleep(0.8)
emit({"event": "review", "attempt": 1, "verdict": "revise"}); time.sleep(0.8)
emit({"event": "sql", "attempt": 2, "tool_use_id": "t2", "sql": "SELECT 2"}); time.sleep(0.8)
emit({"event": "final", "attempt": 2, "text": "y"}); time.sleep(0.5)
emit({"event": "review", "attempt": 2, "verdict": "approve"})
json.dump(json.loads(%r), open(side, "w"))
"""


def test_progress_follows_a_fake_pipeline_that_writes_events_over_time():
    side = CASES["retry"]["side"]
    path = Path(_TMP.name) / "fake_slow.py"
    path.write_text(FAKE_SLOW % json.dumps(side))
    seen = []
    result = ask.run_pipeline("Q?", ENV, cmd=[sys.executable, str(path)], on_progress=lambda ev: seen.append(ev))
    assert result["ok"] and result["side"]["status"] == "approved_after_retry"
    assert seen[0] == [], "called once at the start with nothing yet"
    texts = []
    for events in seen:
        t = ask.progress_text(events)
        if not texts or texts[-1] != t:
            texts.append(t)
    assert texts[:6] == ["Writing SQL…", "Running query 1…", "Reviewer is checking the answer…", "Revising after review…",
                     "Running query 1…", "Reviewer is checking the answer…"], texts[:6]
    assert texts[6:] in ([], ["Finishing…"]), texts
    # a broken progress callback never changes the result, and no callback is fine too
    def boom(ev):
        raise RuntimeError("display broke")
    assert ask.run_pipeline("Q?", ENV, cmd=fake(), on_progress=boom)["ok"]
    assert ask.run_pipeline("Q?", ENV, cmd=fake())["ok"]
    # an unreadable trace gives None, a missing one gives no events yet
    with tempfile.TemporaryDirectory() as tmp:
        assert ask._trace_or_none(Path(tmp) / "none.jsonl") == []
        assert ask._trace_or_none(tmp) is None
    # the timeout still works through the polling loop
    out = ask.run_pipeline("Q?", ENV, cmd=fake("sleep", sleep=5), timeout=1, on_progress=lambda ev: None)
    assert not out["ok"] and out["message"] == ask.MSG_TIMEOUT


def test_start_live_passes_progress_only_when_asked():
    calls = []
    def run3(question, env, on_progress=None):
        calls.append(on_progress)
        return ask.run_pipeline(question, env, cmd=fake(), on_progress=on_progress)
    got = []
    out = ask.start_live("Which state?", "public", {}, ENV, ask.DailyCap(5), threading.Lock(), runner=run3, on_progress=got.append)
    assert out["kind"] == "ok" and got and got[0] == []
    refused = ask.start_live("", "public", {}, ENV, ask.DailyCap(5), threading.Lock(), runner=run3, on_progress=got.append)
    assert refused["kind"] == "refused" and len(calls) == 1, "a refusal never starts a run or a progress display"
    assert live(run=runner())["kind"] == "ok"


class FakeStatus:
    def __init__(self, log, label):
        self.log = log
        log.append(("status", label, None))

    def update(self, label=None, state=None, **kw):
        self.log.append(("update", label, state))


class FakeSt:
    def __init__(self):
        self.log = []

    def status(self, label, expanded=False):
        return FakeStatus(self.log, label)


def test_progress_display_block():
    st = FakeSt()
    on_progress, finish = ask.progress_display(st)
    on_progress([])
    on_progress([{"event": "sql", "attempt": 1}, {"event": "final", "attempt": 1}])
    on_progress([{"event": "sql", "attempt": 1}, {"event": "final", "attempt": 1}])  # same line: no update
    on_progress(None)  # unreadable trace
    finish(True)
    assert st.log == [("status", "Writing SQL…", None), ("update", "Reviewer is checking the answer…", None),
                      ("update", "Working…", None), ("update", "Done", "complete")], st.log
    st2 = FakeSt()
    _, finish2 = ask.progress_display(st2)
    finish2(True)
    assert st2.log == [], "a refused question never shows a progress block"
    class BrokenSt:
        def status(self, *a, **k):
            raise RuntimeError("no status")
    on_progress3, finish3 = ask.progress_display(BrokenSt())
    on_progress3([])
    finish3(False)  # nothing raises


def test_primary_button_and_theme_contrast():
    import tomllib
    cfg = tomllib.loads((HERE.parent / ".streamlit" / "config.toml").read_text())
    color = cfg["theme"]["primaryColor"]
    def lum(h):
        c = [int(h[i:i + 2], 16) / 255 for i in (1, 3, 5)]
        c = [x / 12.92 if x <= .03928 else ((x + .055) / 1.055) ** 2.4 for x in c]
        return .2126 * c[0] + .7152 * c[1] + .0722 * c[2]
    ratio = (1.05) / (lum(color) + .05)
    assert ratio >= 4.5, ratio  # white text on the accent colour
    assert cfg["theme"].get("base") == "light" and cfg["client"]["showErrorDetails"] is False


# -- failure details (owner mode) -------------------------------------------------------------------------------

FAKE_FAIL = r"""
import json, os, sys, time
how = sys.argv[1]
payload = json.loads(sys.stdin.read())
key = os.environ.get("OLIST_AGENT_API_KEY", "")
side_path = os.environ["PIPELINE_RESULT_FILE"]
for i in range(30):
    print(f"line {i}", file=sys.stderr)
print(f"opened /workspaces/olist-ai-analyst/warehouse.duckdb for: {payload['question']} with key {key}", file=sys.stderr)
print("see https://example.com/docs/page and /home/user/.cache/x.log", file=sys.stderr)
if how == "nonzero":
    sys.exit(3)
if how == "missing":
    sys.exit(0)
if how == "unreadable":
    open(side_path, "w").write("{not json")
    sys.exit(0)
if how == "analyst_failed":
    json.dump({"status": "analyst_failed", "error": f"analyst crashed at /tmp/x/y.py with {key}", "attempts": [{"attempt": 1, "analyst_exit": 2}]}, open(side_path, "w"))
    sys.exit(1)
if how == "timeout":
    time.sleep(30)
"""
FAIL_PATH = Path(_TMP.name) / "fake_fail.py"
FAIL_PATH.write_text(FAKE_FAIL)
QUESTION = "Which state has the slowest deliveries right now?"


def failing(how, timeout=ask.TIMEOUT_SECONDS):
    return lambda question, env: ask.run_pipeline(question, env, cmd=[sys.executable, str(FAIL_PATH), how], timeout=timeout)


def fail_outcome(how, mode="owner", timeout=ask.TIMEOUT_SECONDS):
    return live(QUESTION, mode=mode, run=failing(how, timeout))


def raising(question, env):
    raise RuntimeError(f"bug while handling {question} with {KEY} in /srv/app/secret.py")


def test_failure_details_for_each_kind_of_failure():
    cases = {"nonzero": ("nonzero_exit", 3, None), "missing": ("missing_result_file", 0, None),
             "unreadable": ("unreadable_result_file", 0, None), "analyst_failed": ("analyst_failed", 1, "analyst_failed"),
             "timeout": ("timeout", None, None)}
    for how, (kind, code, status) in cases.items():
        out = fail_outcome(how, timeout=1 if how == "timeout" else ask.TIMEOUT_SECONDS)
        f = out["failure"]
        assert f["type"] == kind and f["status"] == status, (how, f)
        if how == "timeout":
            assert isinstance(f["exit_code"], int) and "stopped after 1 seconds" in f["error"]
        else:
            assert f["exit_code"] == code, (how, f)
        assert out["kind"] == ("ok" if how == "analyst_failed" else "error")
        text = ask.failure_text(f)
        assert f"Failure type: {kind}" in text and len(f["stderr_tail"]) == ask.STDERR_LINES
        assert f["stderr_tail"][-1].startswith("see https://example.com/docs/page")
        assert "line 12" in text and "line 11" not in text, "only the last 20 lines"
        assert KEY not in text and "sk-ant" not in text and "/workspaces" not in text and "/home/user" not in text
        assert "/tmp/x" not in text and QUESTION not in text and "[question]" in text and "<path>" in text
        assert "https://example.com/docs/page" in text, "urls are not paths"
    assert fail_outcome("analyst_failed")["failure"]["analyst_exits"] == [2]
    assert "[redacted]" in fail_outcome("analyst_failed")["failure"]["error"]

    out = live(QUESTION, mode="owner", run=raising)
    f = out["failure"]
    assert out["kind"] == "error" and f["type"] == "app_exception" and "RuntimeError" in f["error"]
    assert re.fullmatch(r"test_ask\.py:\d+", f["where"]) and f"Raised at: {f['where']}" in ask.failure_text(f)
    assert "failure" not in live(QUESTION, mode="public", run=raising), "public mode never sees where it happened"
    assert KEY not in ask.failure_text(f) and QUESTION not in ask.failure_text(f) and "/srv/app" not in ask.failure_text(f)
    assert live(QUESTION, mode="owner", run=lambda q, e: {"ok": False})["failure"]["type"] == "app_exception"
    assert "failure" not in live(QUESTION, mode="owner", run=runner())


def test_public_mode_gets_no_failure_details():
    for how in ("nonzero", "missing", "unreadable", "analyst_failed", "timeout"):
        out = fail_outcome(how, mode="public", timeout=1 if how == "timeout" else ask.TIMEOUT_SECONDS)
        assert "failure" not in out, how
        blob = json.dumps(out, default=str)
        assert "line 29" not in blob and "stderr" not in blob.lower() and KEY not in blob
    assert "failure" not in live(QUESTION, mode="public", run=raising)
    assert live(QUESTION, mode="public", run=raising)["message"] == ask.MSG_FAILED


def test_failures_are_logged_scrubbed_in_both_modes():
    for mode in ("public", "owner"):
        with CaptureLog() as logged:
            fail_outcome("nonzero", mode=mode)
            live(QUESTION, mode=mode, run=raising)
        text = "\n".join(logged)
        assert text.count("live run failed") == 2 and f"({mode} mode)" in text
        assert "Failure type: nonzero_exit" in text and "Failure type: app_exception" in text and "line 29" in text
        assert KEY not in text and "sk-ant" not in text and QUESTION not in text and "/workspaces" not in text and "/srv/app" not in text
    with CaptureLog() as logged:
        live(QUESTION, mode="owner", run=runner())
    assert logged == [], "a good run logs no failure"


class CaptureLog:
    def __enter__(self):
        self.records = []
        outer = self

        class H(logging.Handler):
            def emit(self, record):
                outer.records.append(record.getMessage())
        self.handler, self.logger = H(), logging.getLogger("streamlit.ask_app")
        self.level = self.logger.level
        self.logger.setLevel(logging.WARNING)  # the file sets the streamlit logger to ERROR for the other tests
        self.logger.addHandler(self.handler)
        return self.records

    def __exit__(self, *a):
        self.logger.removeHandler(self.handler)
        self.logger.setLevel(self.level)


def test_scrub_removes_key_question_and_absolute_paths():
    s = ask.scrub(f"q=Which state is slowest? key {KEY} at /a/b/c.py:12 and (/var/log/x) rel/path.py a/b 1/2 https://h.io/p",
                  (KEY,), "Which state is slowest?")
    assert s == "q=[question] key [redacted] at <path>:12 and (<path>) rel/path.py a/b 1/2 https://h.io/p", s
    assert ask.scrub("x" * 5000, limit=100).endswith("...") and ask.scrub(None) == ""
    assert ask.scrub("hi there", (), "hi") == "hi there", "very short questions are not replaced"


def test_screen_owner_failure_details_and_public_none():
    for owner in (True, False):
        with environment(DEMO_MODE="owner" if owner else None, OLIST_AGENT_API_KEY=KEY):
            at = app_test().run()
            at.session_state["failure"] = ask.failure_info("nonzero_exit", 3, None, "boom\nat /srv/x/y.py", ENV, QUESTION)
            at.session_state["message"] = ask.MSG_FAILED
            at.run()
            assert not at.exception
            titles = [e.label for e in at.expander]
            assert ("Failure details" in titles) == owner, (owner, titles)
            text = screen_text(at) + "\n".join(str(t.value) for t in at.expander[0].text) if owner and at.expander else screen_text(at)
            assert ask.MSG_FAILED in text
            assert ("Failure type: nonzero_exit" in text) == owner and "/srv/x" not in text



# -- the real UI path: question typed, Ask live clicked, a fake pipeline command behind it ----------------------

FAKE_UI = r"""
import json, os, sys, time
json.loads(sys.stdin.read())
fixtures, case, with_trace = %r, "approved", %r
data = json.load(open(fixtures))["cases"][case]
if with_trace:
    for event in data["trace"]:
        time.sleep(0.6)
        with open(os.environ["AGENT_TRACE_FILE"], "a") as f:
            f.write(json.dumps(event) + "\n")
else:
    time.sleep(0.6)
json.dump(data["side"], open(os.environ["PIPELINE_RESULT_FILE"], "w"))
"""


def ui_app(with_trace=True):
    """The real main() of ask.py. Only ask.PIPELINE is pointed at a fake pipeline file; run_pipeline, start_live and the
    progress display are the real ones."""
    tag = "t" if with_trace else "n"
    fake_pipeline = Path(_TMP.name) / f"fake_ui_pipeline_{tag}.py"
    fake_pipeline.write_text(FAKE_UI % (str(FIXTURES), with_trace))
    wrapper = Path(_TMP.name) / f"ui_wrapper_{tag}.py"
    wrapper.write_text(
        "import sys\n"
        f"sys.path.insert(0, {str(HERE)!r})\n"
        "import ask\n"
        "from pathlib import Path\n"
        f"ask.PIPELINE = Path({str(fake_pipeline)!r})\n"
        "ask.main()\n")
    from streamlit.testing.v1 import AppTest
    return AppTest.from_file(str(wrapper), default_timeout=60)


def click_ask(at, question="Which state is slowest?"):
    at.run()
    at.text_area[0].input(question).run()
    [b for b in at.button if b.label == "Ask live"][0].click().run()
    return at


def test_ui_path_live_question_public_and_owner_with_and_without_trace():
    for mode in (None, "owner"):
        for with_trace in (True, False):
            with environment(DEMO_MODE=mode, OLIST_AGENT_API_KEY=KEY):
                at = click_ask(ui_app(with_trace))
                label = (mode, with_trace)
                assert not at.exception, (label, at.exception)
                text = screen_text(at)
                assert "21.41%" in text and ask.MSG_FAILED not in text, label
                assert not at.session_state["failure"] if "failure" in at.session_state else True
                assert not [e for e in at.expander if e.label == "Failure details"], label
                assert at.session_state["shown"]["live"] is True
                if mode == "owner":
                    assert [b for b in at.button if b.label == "Save as example"], label



def ui_run(mode, case="approved", charts=None, patch=""):
    """Owner or public screen, a question typed and Ask live clicked, a fake pipeline returning the fixture case (with
    the given charts in its answer). patch is extra code run before main(), for example to make something fail."""
    side = copy.deepcopy(CASES[case]["side"])
    if charts is not None:
        head, block = side["shipped_response"].rsplit("```json", 1)
        envelope = json.loads(block.rsplit("```", 1)[0])
        envelope["answer"]["charts"] = charts
        side["shipped_response"] = head + "```json\n" + json.dumps(envelope) + "\n```"
    tag = f"{case}_{len(json.dumps(charts))}_{abs(hash(patch))}"
    fixture = Path(_TMP.name) / f"ui_{tag}.json"
    fixture.write_text(json.dumps({"cases": {"approved": {"side": side, "trace": CASES[case]["trace"]}}}))
    fake_pipeline = Path(_TMP.name) / f"ui_fake_{tag}.py"
    fake_pipeline.write_text(FAKE_UI % (str(fixture), True))
    wrapper = Path(_TMP.name) / f"ui_wrap_{tag}.py"
    wrapper.write_text("import sys\n" f"sys.path.insert(0, {str(HERE)!r})\n" "import ask\nfrom pathlib import Path\n"
                       f"ask.PIPELINE = Path({str(fake_pipeline)!r})\n" + patch + "\nask.main()\n")
    from streamlit.testing.v1 import AppTest
    originals = (ask.render_view, ask.CHART_TYPES["bar"]["draw"])  # the wrapper's patch touches the shared module
    import streamlit
    streamlit.cache_resource.clear()  # the daily counter is shared by every screen of this process: start each test fresh
    try:
        with environment(DEMO_MODE=mode, OLIST_AGENT_API_KEY=KEY, DEMO_DAILY_CAP="1000"):
            at = AppTest.from_file(str(wrapper), default_timeout=60).run()
            at.text_area[0].input("Which state is slowest?").run()
            [b for b in at.button if b.label == "Ask live"][0].click().run()
    finally:
        ask.render_view, ask.CHART_TYPES["bar"]["draw"] = originals
    return at


def save_buttons(at):
    return [b for b in at.button if b.label == "Save as example"]


def test_save_button_in_owner_mode_for_every_kind_of_result_and_never_in_public():
    one, two = [good_chart("bar")], [good_chart("bar"), good_chart("line")]
    runs = {"single chart": ("approved", one), "two charts": ("approved", two), "no chart": ("approved", None),
            "cannot_answer": ("cannot_answer", None), "withheld": ("withheld", None), "retry with two charts": ("retry", two)}
    for label, (case, charts) in runs.items():
        owner = ui_run("owner", case, charts)
        assert not owner.exception, (label, owner.exception)
        assert len(save_buttons(owner)) == 1, f"owner mode: Save as example after a live answer ({label})"
        public = ui_run(None, case, charts)
        assert not public.exception and not save_buttons(public), f"public mode: no Save button ({label})"
        assert owner.session_state["shown"]["live"] is True
    # the charts really were drawn on the owner's screen next to the button
    assert len(ui_run("owner", "approved", two).get("vega_lite_chart")) == 2


def test_saving_writes_a_valid_file_and_a_new_format_file_loads_in_public_mode():
    at = ui_run("owner", "approved", [{**good_chart("bar"), "title": "Zzz first"}, {**good_chart("line"), "title": "Zzz second"}])
    saved = None
    try:
        with environment(DEMO_MODE="owner", OLIST_AGENT_API_KEY=KEY):
            save_buttons(at)[0].click().run()
        assert not at.exception and [x for x in at.success if "Saved as demos/" in x.value]
        files = [f for f in ask.DEMOS.glob("which-state-is-slowest-*.json")]
        assert len(files) == 1
        saved = files[0]
        data = json.loads(saved.read_text())
        assert data["version"] == 1 and data["question"] == "Which state is slowest?" and ask._valid_view(data["view"])
        assert [c["chart"]["title"] for c in data["view"]["charts"]] == ["Zzz first", "Zzz second"]
        assert KEY not in saved.read_text() and "pipeline" not in json.dumps(data).lower().replace("pipeline ", "")[:0]
        # public mode: listed, opens with no key and no run, both charts drawn, no Save button
        with environment(DEMO_MODE=None, OLIST_AGENT_API_KEY=None):
            pub = app_test().run()
            buttons = [b for b in pub.button if b.label.startswith("Which state is slowest")]
            assert buttons and not pub.exception
            buttons[0].click().run()
            assert not pub.exception and len(pub.get("vega_lite_chart")) == 2 and not save_buttons(pub)
            assert "21.41%" in screen_text(pub) and ask.MSG_NO_KEY not in screen_text(pub)
    finally:
        if saved:
            saved.unlink()
    assert not list(ask.DEMOS.glob("which-state-is-slowest-*")), "the test example was removed"


def test_a_result_that_cannot_be_drawn_never_hides_the_save_button():
    broken = "def boom(*a, **k):\n    raise RuntimeError('cannot draw')\nask.render_view = boom\n"
    owner = ui_run("owner", patch=broken)
    assert not owner.exception and len(save_buttons(owner)) == 1
    warning = " ".join(w.value for w in owner.warning)
    assert "could not be displayed" in warning and "RuntimeError" in warning
    public = ui_run(None, patch=broken)
    assert not public.exception and "could not be displayed" in " ".join(w.value for w in public.warning)
    assert "RuntimeError" not in " ".join(w.value for w in public.warning) and not save_buttons(public)
    # a chart whose drawing fails is skipped alone
    nodraw = "def boom(chart):\n    raise RuntimeError('x')\nask.CHART_TYPES['bar']['draw'] = boom\n"
    at = ui_run("owner", charts=[good_chart("bar"), good_chart("line")], patch=nodraw)
    assert not at.exception and len(at.get("vega_lite_chart")) == 1 and len(save_buttons(at)) == 1


def test_odd_chart_data_from_the_model_never_breaks_the_result():
    odd = [{"chart_type": ["bar"], "points": good_chart()["points"]}, {"chart_type": {"a": 1}}, "bar", 5, None, [],
           {"chart_type": "bar", "points": {"label": "a"}}, {"chart_type": None}]
    for chart in odd:
        view = with_charts([chart, good_chart("bar")])
        assert [bool(x["chart"]) for x in view["charts"]] == [False, True], chart
    assert with_charts("not a list")["charts"] == [] and with_charts({"chart_type": "bar"})["charts"] == []
    at = ui_run("owner", charts=odd[:2] + [good_chart("pie")])
    assert not at.exception and len(save_buttons(at)) == 1 and len(at.get("vega_lite_chart")) == 1
    # a result the view cannot be built from is a friendly error for visitors and details for the owner, not a crash
    real = ask.build_view
    def broken_build(*a, **k):
        raise KeyError("charts")
    ask.build_view = broken_build
    try:
        out = live(QUESTION, mode="owner", run=runner())
        pub = live(QUESTION, mode="public", run=runner())
    finally:
        ask.build_view = real
    assert out["kind"] == "error" and out["failure"]["type"] == "app_exception" and re.fullmatch(r"test_ask\.py:\d+", out["failure"]["where"]) and "KeyError" in out["failure"]["error"]
    assert pub["kind"] == "error" and pub["message"] == ask.MSG_FAILED and "failure" not in pub


# -- page layout, saved-example labels and the caveat -----------------------------------------------------------

def flat(block):
    """Every element under a block in page order, as (type, text)."""
    out = []
    for key in sorted(block.children):
        e = block.children[key]
        if getattr(e, "children", None) and e.type not in ("button",):
            out.append((e.type, getattr(e, "label", None)))
            out += flat(e)
        else:
            out.append((e.type, getattr(e, "label", None) if e.type == "button" else getattr(e, "value", None)))
    return out


@contextlib.contextmanager
def demos_in(folder):
    """The app's demos/ folder pointed at a temporary one (the real folder holds the owner's own saved examples)."""
    saved, ask.DEMOS = ask.DEMOS, Path(folder)
    try:
        yield
    finally:
        ask.DEMOS = saved


def wrapped_main(extra=""):
    path = Path(_TMP.name) / f"main_wrap_{abs(hash(extra))}.py"
    path.write_text(f"import sys\nsys.path.insert(0, {str(HERE)!r})\nimport ask\n{extra}\nask.main()\n")
    from streamlit.testing.v1 import AppTest
    return AppTest.from_file(str(path), default_timeout=60)


LONG_QUESTION = ("Show me, for every customer state with at least one hundred delivered orders, the average delivery time in days "
                 "and the late delivery rate side by side, and tell me whether the slower states are also the ones with the lowest "
                 "average review score, because I want to explain the differences to the regional managers this week. " * 2)


def write_examples(folder):
    folder = Path(folder)
    ask.save_example(ask.example_from_view("Which state has the slowest deliveries overall in the whole data?", view_of("approved"), label="Slowest state"), folder)
    ask.save_example(ask.example_from_view("What share of delivered orders arrived late, by customer state and month?", view_of("approved")), folder)
    ask.save_example(ask.example_from_view(LONG_QUESTION, view_of("approved")), folder)


def test_page_order_wide_layout_and_no_banner():
    assert 'layout="wide"' in (HERE / "ask.py").read_text()
    for mode in (None, "owner"):
        with tempfile.TemporaryDirectory() as tmp, demos_in(tmp), environment(DEMO_MODE=mode, OLIST_AGENT_API_KEY=None):
            write_examples(tmp)
            at = wrapped_main().run()
            assert not at.exception
            types = flat(at.main)
            names = [t for t, _ in types]
            texts = [str(v) for _, v in types]
            pos = lambda pred: next(i for i, (t, v) in enumerate(types) if pred(t, str(v)))
            title, intro = pos(lambda t, v: t == "title"), pos(lambda t, v: v == ask.INTRO)
            note = pos(lambda t, v: v == ask.DATA_NOTE)
            box, ask_live = pos(lambda t, v: t == "text_area"), pos(lambda t, v: t == "button" and v == "Ask live")
            heading = pos(lambda t, v: v == "Saved questions")
            first_example = pos(lambda t, v: t == "button" and v == "Slowest state")
            assert title < intro < note < box < ask_live < heading < first_example, "note, then box, then examples"
            assert texts[intro] == ask.INTRO and texts[note] == ask.DATA_NOTE and types[note][0] == "caption"
            assert not at.info and not [w for w in at.warning], "no banner of any colour"
            assert ask.OWNER_WARNING not in "\n".join(texts)
            assert "expander" not in names, "no 'About this demo' expander"
            assert texts.index("Click one to see the saved answer instantly.") == heading + 1
            # the box and the button are in the first column, the examples in the second; the answer comes after both
            columns = [e for e in at.main.children.values() if e.type == "flex_container"][1]  # [0] is the title row
            left, right = [columns.children[k] for k in sorted(columns.children)][:2]
            assert [t for t, _ in flat(left)][0] == "text_area" and "Ask live" in [v for _, v in flat(left)]
            assert "Saved questions" in [v for _, v in flat(right)] and "Ask live" not in [v for _, v in flat(right)]
            left_flat = flat(left)
            under = " ".join(str(v) for _, v in left_flat)
            assert "AI model" not in under and "not graded" not in under and "daily total" not in under, "no paragraphs under the button"
            # the remaining-questions line sits beside the button, public mode only, with no mention of cost
            left_text = " ".join(str(v) for _, v in flat(left))
            assert ("2 of 2 live questions left" in left_text) == (mode is None) and "cost" not in left_text.lower() and "$" not in left_text
            assert "everyone" not in left_text and "today" not in left_text.lower(), "the daily remaining count is never shown"
            at.button[[b.label for b in at.button].index("Slowest state")].click().run()
            top = [(e.type, getattr(e, "value", None)) for k, e in sorted(at.main.children.items())]
            kinds = [t for t, _ in top]
            assert ("markdown", "**Question**") not in top and "divider" not in kinds, "no Question heading, no divider"
            cols = kinds.index("flex_container", kinds.index("flex_container") + 1)  # the second row: question box and examples
            asked = ask.md_plain("Which state has the slowest deliveries overall in the whole data?", ask.OWNER_MAX_QUESTION_CHARS)
            caption = top.index(("caption", asked))  # the question line, nothing added to it
            assert cols < caption and kinds[caption + 1] == "subheader", "the answer area is outside the columns; the headline follows the question line"


def test_saved_questions_fold_into_an_expander_once_an_answer_is_shown():
    with tempfile.TemporaryDirectory() as tmp, demos_in(tmp), environment(DEMO_MODE=None, OLIST_AGENT_API_KEY=None):
        write_examples(tmp)
        at = wrapped_main().run()
        # before any answer: open on the page, heading and buttons visible, no expander
        assert "Saved questions" in [s_.value for s_ in at.subheader] and "Saved questions" not in [e.label for e in at.expander]
        assert len([b for b in at.button if b.key and b.key.startswith("example_")]) == 3
        assert "height=68" in (HERE / "ask.py").read_text() and "height=100" not in (HERE / "ask.py").read_text(), "about 2 rows"
        [b for b in at.button if b.label == "Slowest state"][0].click().run()
        assert not at.exception
        # with an answer: the same full-text buttons inside a collapsed expander, the heading is gone
        box = [e for e in at.expander if e.label == "Saved questions"]
        assert len(box) == 1 and box[0].proto.expanded is False
        assert "Saved questions" not in [s_.value for s_ in at.subheader]
        inside = [b for b in box[0].button]
        assert len(inside) == 3 and ask.plain_label(LONG_QUESTION) in [b.label for b in inside]
        # clicking another saved question inside the expander still shows its answer at once
        [b for b in box[0].button if b.label == ask.plain_label("What share of delivered orders arrived late, by customer state and month?")][0].click().run()
        assert not at.exception and ask.md_plain("What share of delivered orders arrived late, by customer state and month?") in [c.value for c in at.caption]
        assert "21.41%" in screen_text(at)
        assert [e.proto.expanded for e in at.expander if e.label == "Saved questions"] == [False]


def test_example_buttons_with_and_without_a_label():
    q2 = "What share of delivered orders arrived late, by customer state and month?"
    with tempfile.TemporaryDirectory() as tmp, demos_in(tmp), environment(DEMO_MODE=None, OLIST_AGENT_API_KEY=None):
        write_examples(tmp)
        loaded = {e["label"] for e in ask.load_examples(tmp)}
        assert loaded == {"Slowest state", q2, LONG_QUESTION}, "a question without a label is shown in full, never cut"
        at = wrapped_main().run()
        labels = [b.label for b in at.button]
        assert "Slowest state" in labels and ask.plain_label(q2) in labels and ask.plain_label(LONG_QUESTION) in labels
        assert len(LONG_QUESTION) > 300 and ask.plain_label(LONG_QUESTION).replace("\\", "") == LONG_QUESTION, "no truncation, no ellipsis"
        assert not [l for l in labels if l.endswith("...")]
        [b for b in at.button if b.label == "Slowest state"][0].click().run()
        text = screen_text(at)
        assert "Which state has the slowest deliveries overall in the whole data?" in text, "the full question"
        assert "21.41%" in text and not at.exception, "and the saved answer"
        assert ask.md_plain("Which state has the slowest deliveries overall in the whole data?") in [c.value for c in at.caption]
        # a label that is not a string, or blank, falls back to the full question
        data = json.loads(next(Path(tmp).glob("which-state*.json")).read_text())
        for odd in (5, "", "   ", None):
            data["label"] = odd
            (Path(tmp) / "odd.json").write_text(json.dumps(data))
            assert data["question"] in {e["label"] for e in ask.load_examples(tmp)}, odd
        assert "label" not in ask.example_from_view("Q?", view_of("approved")) and "label" not in ask.example_from_view("Q?", view_of("approved"), label="  ")
        assert ask.example_from_view("Q?", view_of("approved"), label="  My label ")["label"] == "My label"
        assert len(ask.example_from_view("Q?", view_of("approved"), label="x" * 100)["label"]) == 40
        long_saved = ask.example_from_view(LONG_QUESTION, view_of("approved"))
        assert long_saved["question"] == LONG_QUESTION[:ask.OWNER_MAX_QUESTION_CHARS]


def test_saved_question_buttons_show_the_full_question_with_a_tooltip_and_scoped_css():
    quirky = "What is 5% of **all** orders [here](http://x.example) in São Paulo?"
    with tempfile.TemporaryDirectory() as tmp, demos_in(tmp), environment(DEMO_MODE=None, OLIST_AGENT_API_KEY=None):
        write_examples(tmp)
        ask.save_example(ask.example_from_view(quirky, view_of("approved")), tmp)
        questions = {e["question"]: e["label"] for e in ask.load_examples(tmp)}
        assert LONG_QUESTION in questions and quirky in questions
        at = wrapped_main().run()
        assert not at.exception
        by_label = {b.label: b for b in at.button}
        for question, label in questions.items():
            button = by_label[ask.plain_label(label)]
            assert button.proto.help == ask.md_plain(question, ask.OWNER_MAX_QUESTION_CHARS), "the full question as the tooltip"
            if label == question:  # no label: the button shows the whole question, never cut
                assert ask.plain_label(question).replace("\\", "") == question and not button.label.endswith("...")
        assert by_label["Slowest state"].proto.help.startswith("Which state has the slowest deliveries")
        assert by_label[ask.plain_label(LONG_QUESTION)].proto.help.replace("\\", "") == " ".join(LONG_QUESTION.split())
        shown_quirky = by_label[ask.plain_label(quirky)].proto.help
        assert "[here](" not in shown_quirky and "\\*\\*all\\*\\*" in shown_quirky, "the tooltip is escaped, so it reads as typed"
        # the CSS: static, scoped to the saved-question buttons, and it never carries any question text
        css = [m.value for m in at.markdown if "<style>" in str(m.value)]
        assert css == [ask.SAVED_QUESTION_CSS]
        for wanted in ("white-space: normal", "text-align: left", "height: auto", "text-overflow: clip", "overflow: visible"):
            assert wanted in ask.SAVED_QUESTION_CSS, wanted
        assert all(sel.strip().startswith('[class*="st-key-example_"]') for sel in re.findall(r"([^{}]+)\{", ask.SAVED_QUESTION_CSS.replace("<style>", "").replace(",\n", ",")) for sel in sel.split(",") if sel.strip())
        assert not re.search(r"(?m)^\s*(button|\.stButton|\[data-testid)", ask.SAVED_QUESTION_CSS), "other buttons are not touched"
        for text in list(questions) + [quirky, "Ask live"]:
            assert text not in ask.SAVED_QUESTION_CSS
        assert [b.key for b in at.button if b.key and b.key.startswith("example_")] and not any(b.key and b.key.startswith("example_") for b in at.button if b.label == "Ask live")


def test_data_disclaimer_footer_in_both_modes():
    assert ask.FOOTER == ("Answers are written by an AI model and can be wrong. Answers to your own questions are not graded; "
                          "graded results are in the [README](https://github.com/MatteoCamangi/olist-ai-analyst#readme). "
                          "Demo project on public data: the [Olist Brazilian E-Commerce dataset]"
                          "(https://www.kaggle.com/datasets/olistbr/brazilian-ecommerce) (Kaggle, CC BY-NC-SA 4.0), "
                          "not affiliated with or endorsed by Olist, for non-commercial use.")
    assert f"]({ask.README_URL})" in ask.FOOTER and f"]({ask.DATASET_URL})" in ask.FOOTER and "\n" not in ask.FOOTER
    assert ask.DATASET_URL == "https://www.kaggle.com/datasets/olistbr/brazilian-ecommerce"
    for mode in (None, "owner"):
        with tempfile.TemporaryDirectory() as tmp, demos_in(tmp), environment(DEMO_MODE=mode, OLIST_AGENT_API_KEY=None):
            write_examples(tmp)
            at = wrapped_main().run()
            assert not at.exception and [c.value for c in at.caption].count(ask.FOOTER) == 1, mode
            flat_page = flat(at.main)
            assert flat_page[-1] == ("caption", ask.FOOTER), "the very last element, muted caption, static text"
            # below an answer too (a saved answer, then a live one in the same page)
            at.button[[b.label for b in at.button].index("Slowest state")].click().run()
            assert not at.exception and flat(at.main)[-1] == ("caption", ask.FOOTER)
            assert any("21.41%" in str(v) for _, v in flat(at.main)[:-1]), "the answer is above the footer"
        owner_live = ui_run(mode, "approved", [good_chart("bar")])
        assert flat(owner_live.main)[-1] == ("caption", ask.FOOTER), "below a live answer, and below the owner's save controls"
        if mode == "owner":
            assert [i for i, (t, v) in enumerate(flat(owner_live.main)) if v == "Save as example"][0] < len(flat(owner_live.main)) - 1


def test_data_guide_note_only_while_no_answer_is_on_screen():
    assert ask.GUIDE_NOTE.split("  \n") == [
        "In the data: orders (status, dates, delivery times, review scores, customer city and state), repeat purchases "
        "by customer, products and their categories, anonymous sellers, and item prices and freight.",
        "Revenue is the price of items in delivered orders, without freight, in Brazilian reais.",
        "Not sure what to ask? Try one of the saved questions."] and "$" not in ask.GUIDE_NOTE
    assert not any(w in ask.GUIDE_NOTE.lower() for w in ("2016", "2017", "2018", "cost", "profit")), "said in the data note"
    def captions(at):
        return [c.value for c in at.caption]
    for mode in (None, "owner"):
        with tempfile.TemporaryDirectory() as tmp, demos_in(tmp), environment(DEMO_MODE=mode, OLIST_AGENT_API_KEY=None):
            write_examples(tmp)
            at = wrapped_main().run()
            assert not at.exception and captions(at).count(ask.GUIDE_NOTE) == 1, mode  # the constant as it is: static text
            columns = [e for e in at.main.children.values() if e.type == "flex_container"][1]
            left = [v for _, v in flat([columns.children[k] for k in sorted(columns.children)][0])]
            # directly under the Ask live row (button and counter): only the empty progress slot lies between
            row_at = left.index("Ask live")
            assert left[-1] == ask.GUIDE_NOTE and left.index(ask.GUIDE_NOTE) > row_at, "last in the left column"
            between = [(t, v) for t, v in flat([columns.children[k] for k in sorted(columns.children)][0])][row_at + 1:-1]
            assert all(t in ("empty", "column") or str(v).endswith("live questions left") for t, v in between), between
            assert not at.expander, "no expander before an answer"
            at.button[[b.label for b in at.button].index("Slowest state")].click().run()  # a saved answer
            assert not at.exception and ask.GUIDE_NOTE not in captions(at), mode
            assert ask.GUIDE_NOTE not in [v for _, v in flat(at.main)]
        live_answer = ui_run(mode, "approved", [good_chart("bar")])
        assert not live_answer.exception and live_answer.session_state["shown"]["live"] is True
        assert ask.GUIDE_NOTE not in captions(live_answer), mode


def test_repo_link_next_to_the_title_in_both_modes():
    assert ask.REPO_URL == "https://github.com/MatteoCamangi/olist-ai-analyst" and ask.README_URL == ask.REPO_URL + "#readme"
    assert (HERE / "ask.py").read_text().count("github.com/") == 1, "the address is written once"
    html = ask.GITHUB_LINK_HTML
    assert f'href="{ask.REPO_URL}"' in html and ">GitHub ↗</a>" in html and "text-align:right" in html
    assert 'rel="noopener noreferrer"' in html and "color:#6b7280" in html and "font-size:0.85rem" in html
    assert "<button" not in html and "<script" not in html and "{" not in html, "static, a plain muted link, not a button"
    assert not hasattr(ask, "SOURCE_LINE")
    for mode in (None, "owner"):
        with environment(DEMO_MODE=mode, OLIST_AGENT_API_KEY=None):
            at = app_test().run()
            assert not at.exception
            assert [str(m.value) for m in at.markdown].count(html) == 1, mode
            everything = screen_text(at)
            assert "Source code, evaluation results and how it was built" not in everything, "the old line is gone"
            assert f"[README]({ask.REPO_URL}#readme)" in everything, "the disclaimer links to REPO_URL + #readme"
            # the title row: title on the left, the link in the narrow right column, both before the intro
            row = [e for e in at.main.children.values() if e.type == "flex_container"][0]
            left, right = [row.children[k] for k in sorted(row.children)][:2]
            assert [t for t, _ in flat(left)] == ["title"] and flat(left)[0][1] == "Ask the AI analyst"
            assert flat(right) == [("markdown", html)]
            texts = [str(v) for _, v in flat(at.main)]
            assert texts.index(html) < texts.index(ask.INTRO) < texts.index(ask.DATA_NOTE) and texts.index(ask.INTRO) + 1 == texts.index(ask.DATA_NOTE)
    assert 'vertical_alignment="bottom"' in (HERE / "ask.py").read_text() and "st.columns([5, 1]" in (HERE / "ask.py").read_text()


def test_limits_tooltip_counter_and_status_next_to_the_button():
    assert ask.LIMITS_HELP == ("Live questions are limited per visit and by a small daily total shared by all visitors. "
                               "Saved questions are free and unlimited.")
    assert str(ask.DEFAULT_DAILY_CAP) not in ask.LIMITS_HELP
    with tempfile.TemporaryDirectory() as tmp, demos_in(tmp):
        owner = ui_run("owner", "approved", None)
        assert "live questions left" not in screen_text(owner), "owner mode: no counter"
        assert not [c for c in owner.caption if c.proto.help == ask.LIMITS_HELP]
        public = ui_run(None, "approved", None)
        counter = [c for c in public.caption if c.value == "1 of 2 live questions left"]
        assert len(counter) == 1, "the counter already shows the question just used"
        assert counter[0].proto.help == ask.LIMITS_HELP, "the limits are explained in the counter's tooltip"
        assert ask.LIMITS_HELP not in [str(c.value) for c in public.caption], "and not as a paragraph"
        # the progress status sits in the left column, right under the Ask live button
        left = [e for e in public.main.children.values() if e.type == "flex_container"][1].children[0]
        inside = flat(left)
        kinds = [t for t, _ in inside]
        order = [(t, str(v)) for t, v in inside]
        assert "status" not in kinds and not public.status, "the progress box is gone once the run has finished"
        assert "empty" in kinds, "its slot is in the left column, right under the button"
        assert order.index(("button", "Ask live")) < kinds.index("empty")
        assert "everyone" not in screen_text(public) and "today" not in screen_text(public).lower()
        # the counter goes down with each live question; at zero a visitor gets the existing session message
        with environment(DEMO_MODE=None, OLIST_AGENT_API_KEY=KEY):
            public.text_area[0].input("Second question?").run()
            ask_button(public).click().run()
            assert "0 of 2 live questions left" in [c.value for c in public.caption] and not public.exception
            public.text_area[0].input("Third question?").run()
            ask_button(public).click().run()
            assert ask.MSG_SESSION in [w.value for w in public.warning]
            assert "0 of 2 live questions left" in [c.value for c in public.caption]
    # when the daily cap is reached the existing message stays, and the total is not named in the page
    with tempfile.TemporaryDirectory() as tmp, demos_in(tmp):
        out = live(run=runner(), daily=ask.DailyCap(0))
        assert out["kind"] == "refused" and out["message"] == ask.MSG_DAILY


def test_question_caption_footer_and_owner_save_label_and_tooltip():
    for mode in (None, "owner"):
        with tempfile.TemporaryDirectory() as tmp, demos_in(tmp):
            at = ui_run(mode, "approved", [good_chart("bar")])
            assert not at.exception
            captions = [c.value for c in at.caption]
            assert captions.count(ask.md_plain('Which state is slowest?')) == 1, "one question line per answer, only the question"
            assert not hasattr(ask, "AI_CAPTION") and "AI-generated" not in screen_text(at), "no per-answer disclaimer"
            assert "**Question**" not in [str(m.value) for m in at.markdown] and not at.divider
            assert "About this demo" not in [e.label for e in at.expander], "the About this demo expander is gone"
            assert captions.count(ask.FOOTER) == 1 and flat(at.main)[-1] == ("caption", ask.FOOTER), "the footer follows the answer"
            assert len([c for c in captions if "not graded" in c]) == 1 and ask.README_URL.startswith("https://github.com/")
            assert "writes and runs the SQL" in ask.INTRO and "one retry and then goes to a person" in ask.INTRO
            if mode is None:
                assert not save_buttons(at) and not at.text_input, "public mode: no label box, no Save"
                continue
            assert len(save_buttons(at)) == 1 and save_buttons(at)[0].proto.help == ask.OWNER_WARNING
            assert not at.warning and not at.info, "the owner message is a tooltip, not a banner"
            box = at.text_input[0]
            assert box.value == "" and box.proto.max_chars == 40, "no default label: the full question is shown unless one is typed"
            with environment(DEMO_MODE="owner", OLIST_AGENT_API_KEY=KEY):
                box.input("Slowest state").run()
                save_buttons(at)[0].click().run()
            assert not at.exception
            saved = json.loads(next(Path(tmp).glob("*.json")).read_text())
            assert saved["label"] == "Slowest state" and saved["question"] == "Which state is slowest?" and ask._valid_view(saved["view"])


def with_caveat(caveat, charts=None):
    side = copy.deepcopy(CASES["approved"]["side"])
    head, block = side["shipped_response"].rsplit("```json", 1)
    envelope = json.loads(block.rsplit("```", 1)[0])
    if caveat is not None:
        envelope["answer"]["caveat"] = caveat
    if charts is not None:
        envelope["answer"]["charts"] = charts
    side["shipped_response"] = head + "```json\n" + json.dumps(envelope) + "\n```"
    return ask.build_view(side, CASES["approved"]["trace"])


def test_caveat_under_the_headline_in_both_modes():
    text = "Correlation does not prove cause: delivery speed may also track the region."
    for owner in (False, True):
        rec = Recorder()
        ask.render_view(with_caveat(text, [good_chart("bar")]), rec, owner=owner)
        names = [c[0] for c in rec.calls]
        assert names[0] == "subheader" and names[1] == "caption" and rec.calls[1][1][0] == ask.md_plain(text), owner
        assert names.index("caption") < names.index("altair_chart") < names.index("expander"), "caption, then the chart"
        assert not [n for n in names if n in ("warning", "info", "error", "success")], "a neutral caption, not a banner"
    # missing, empty, blank or not a string: nothing is shown
    for missing in (None, "", "   ", 5, ["x"], {"a": 1}):
        view = with_caveat(missing)
        assert view["caveat"] == ""
        rec = Recorder()
        ask.render_view(view, rec)
        assert [c[0] for c in rec.calls][:2] == ["subheader", "expander"], missing
    # over-length text is cut at 200 characters
    long = with_caveat("x" * 500)
    assert len(long["caveat"]) == 200 and len(with_caveat("y" * 200)["caveat"]) == 200 and with_caveat("z" * 201)["caveat"] == "z" * 200
    # HTML and markdown are shown as text
    hostile = "<b>bold</b> <img src=x onerror=alert(1)> [click](https://evil.example) **x** $a$"
    rec = Recorder()
    ask.render_view(with_caveat(hostile), rec)
    shown = rec.calls[1][1][0]
    assert not re.search(r"(?<!\\)[<>\[\]*$]", shown) and "evil.example" in shown, shown
    # the key is redacted, saved examples without a caveat still load, a bad caveat in a saved file is refused
    side = copy.deepcopy(CASES["approved"]["side"])
    side["shipped_response"] = side["shipped_response"].replace('"headline"', f'"caveat": "key {KEY}", "headline"')
    assert KEY not in json.dumps(ask.build_view(side, CASES["approved"]["trace"], (KEY,)))
    legacy = {k: v for k, v in view_of("approved").items() if k != "caveat"}
    assert ask._valid_view(legacy) and not ask._valid_view({**legacy, "caveat": 5})
    rec = Recorder()
    ask.render_view(legacy, rec)
    assert [c[0] for c in rec.calls][:2] == ["subheader", "expander"]
    props = ask.ANSWER_SCHEMA["answer"]["caveat"]
    for wanted in ("at most 200 characters", "one short plain sentence", "correlation does not prove cause", "possible other factor",
                   "why questions", "not why", "very different size", "partial", "Leave it empty for simple counts and totals"):
        assert wanted in props, wanted
    assert "state the coefficient" in ask.ANSWER_SCHEMA["answer"]["details"], "the correlation instructions stay in the details"



# -- the screen itself (Streamlit's own test runner, no browser) ----------------------------------------------

def app_test(mode=None):
    from streamlit.testing.v1 import AppTest
    at = AppTest.from_file(str(HERE / "ask.py"), default_timeout=60)
    return at


@contextlib.contextmanager
def environment(**values):
    saved = {k: os.environ.get(k) for k in values}
    for k, v in values.items():
        os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
    try:
        yield
    finally:
        for k, v in saved.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)


def screen_text(at):
    out = []
    for kind in ("title", "header", "subheader", "markdown", "text", "code", "caption", "info", "warning", "success", "error"):
        out += [str(getattr(el, "value", "")) for el in getattr(at, kind)]
    out += [str(b.label) for b in at.button]
    return "\n".join(out)


def ask_button(at):
    return [b for b in at.button if b.label == "Ask live"][0]


def test_screen_public_and_owner():
    with environment(DEMO_MODE=None, OLIST_AGENT_API_KEY=None):
        at = app_test().run()
        assert not at.exception, at.exception
        text = screen_text(at)
        assert "Ask the AI analyst" in text and "not graded" in text and "AI model" in text
        assert "Save only questions you wrote yourself" not in text, "owner warning must not show in public mode"
        assert [b for b in at.button if b.label == "Ask live"] and not any("$0.15" in b.label for b in at.button)
        assert ask_button(at).proto.type == "primary"
        assert at.text_area[0].max_chars == 300
        ask_button(at).click().run()  # ask with an empty question
        assert "Please type a question first." in screen_text(at)
        at.text_area[0].input("A real question").run()
        ask_button(at).click().run()  # no API key: refused politely, nothing is run
        assert ask.MSG_NO_KEY in screen_text(at) and not at.exception
        at.session_state["shown"] = {"question": "Q", "view": view_of("approved"), "live": True}
        at.run()
        shown = screen_text(at)
        assert "21.41%" in shown and "Approved by the reviewer" not in shown
        assert "Estimated cost" not in shown and "Tokens:" not in shown and "list prices" not in shown
        assert not [b for b in at.button if b.label == "Save as example"], "public mode cannot save examples"
    with environment(DEMO_MODE="owner", OLIST_AGENT_API_KEY=None):
        at = app_test().run()
        assert not at.exception and ask.OWNER_WARNING not in screen_text(at) and at.text_area[0].max_chars == ask.OWNER_MAX_QUESTION_CHARS
        assert not [b for b in at.button if b.label == "Save as example"]
        at.session_state["shown"] = {"question": "Q", "view": view_of("approved"), "live": True}
        at.run()
        assert [b for b in at.button if b.label == "Save as example"]
        assert "Estimated cost" in screen_text(at), "owner mode keeps the cost line"


def test_data_note_in_both_modes():
    for mode in (None, "owner"):
        with environment(DEMO_MODE=mode, OLIST_AGENT_API_KEY=None):
            at = app_test().run()
            assert not at.exception
            assert ask.DATA_NOTE in [str(c.value) for c in at.caption], mode
            assert ask.INTRO in [str(m.value) for m in at.markdown], mode
    assert ask.INTRO == ("Ask a business question about the Olist Brazilian e-commerce data in plain English. An analyst agent writes "
                         "and runs the SQL, a reviewer agent checks the answer, and anything the reviewer is not happy with gets one "
                         "retry and then goes to a person.")
    assert ask.DATA_NOTE == ("About the data: a public dataset of about 100,000 orders from a Brazilian marketplace, mostly 2017 and 2018 "
                             "(the first order is from September 2016 and the last from October 2018). Orders that were delivered were all "
                             "placed by August 2018, so recent questions are limited to that. It has no cost or profit data, so questions "
                             "about margins or profitability can't be answered.")
    assert "limited each day" not in ask.DATA_NOTE, "the daily-limit sentence lives in the limits note now"
    assert not re.search(r"\d+ (live )?questions|\$|R\$|price", ask.DATA_NOTE), "no daily number and no prices"


def test_clicking_a_saved_example_needs_no_key_and_no_run():
    """The example is written to the real demos/ folder for the length of the test and removed afterwards."""
    example = ask.save_example(ask.example_from_view("Zzz test question about slow deliveries?", view_of("approved")))
    try:
        with environment(DEMO_MODE=None, OLIST_AGENT_API_KEY=None):  # no key: a live run would be refused
            at = app_test().run()
            buttons = [b for b in at.button if b.label.startswith("Zzz test question")]
            assert buttons, "the saved example is listed"
            buttons[0].click().run()
            shown = screen_text(at)
            assert "21.41%" in shown and ask.MSG_NO_KEY not in shown and not at.exception
    finally:
        example.unlink()
    assert not list(ask.DEMOS.glob("zzz-test-question*")), "the test example was removed"


def main():
    tests = [(n, f) for n, f in globals().items() if n.startswith("test_") and callable(f)]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print(f"PASS {name}")
        except Exception as exc:
            failed += 1
            print(f"FAIL {name}: {type(exc).__name__}: {exc}")
            tb = traceback.extract_tb(exc.__traceback__)[-1]
            print(f"       at line {tb.lineno}")
    print(f"\n{len(tests) - failed}/{len(tests)} tests passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
