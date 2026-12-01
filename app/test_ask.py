"""Tests for the live demo app (app/ask.py). No API calls: the pipeline is a fake command that writes a fixture.

Run from the repo root:  python app/test_ask.py   (or pytest app/test_ask.py)
"""
import ast
import contextlib
import copy
import json
import logging
import os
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
    assert approved["badge"] == ["success", "Approved by the reviewer"] and "21.41%" in approved["headline"]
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
    assert withheld["badge"][0] == "warning" and "A human analyst will follow up" in withheld["stakeholder_message"]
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
    for wanted in ("Approved by the reviewer after one retry", "21.41%", "Metric definition used", "Assumptions",
                   "SQL and results", "Reviewer", "What the retry changed", "Estimated cost $0.34", "an estimate at list prices",
                   "$2 / $10 per million"):
        assert wanted in text, wanted
    assert [c for c in rec.calls if c[0] == "expander"] and any(c[0] == "code" and c[2].get("language") == "sql" for c in rec.calls)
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
        if name in ("markdown", "caption", "success", "warning", "error", "info", "write", "subheader", "title"):
            assert not any("evil.example" in a or "<img" in a or "<script" in a for a in args if isinstance(a, str)), (name, args)
    assert not any(kwargs.get("unsafe_allow_html") for _, _, kwargs in rec.calls)
    label = ask.plain_label("[x](http://e) **b** `c`")
    assert "\\[x\\]\\(" in label and "\\*\\*b\\*\\*" in label and "\\`c\\`" in label, label


def test_notice_and_owner_warning_text():
    assert "not graded" in ask.NOTICE and "README" in ask.NOTICE and "AI model" in ask.NOTICE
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
    assert out == {"ok": False, "message": ask.MSG_TIMEOUT} and time.time() - started < 15


def test_failures_are_friendly_and_never_show_child_output():
    out = live(run=runner("fail"))
    assert out["kind"] == "error" and out["message"] == ask.MSG_FAILED and KEY not in out["message"] and "boom" not in out["message"]
    crash = live(run=lambda q, e: (_ for _ in ()).throw(RuntimeError(f"secret {KEY}")))
    assert crash["kind"] == "error" and crash["message"] == ask.MSG_FAILED
    failed = live(run=runner("ok", "failed"))
    assert failed["kind"] == "ok" and failed["view"]["status"] == "analyst_failed"


def test_child_gets_only_the_environment_it_needs():
    env = {"PATH": os.environ.get("PATH", ""), "HOME": "/tmp", ask.KEY_ENV: KEY, "ANALYST_MEMORY_LIMIT": "512MB",
           "ANALYST_MODEL": "claude-opus-5-5", "ANALYST_DOCS": "none", "REVIEWER_MODEL": "claude-opus-5-5", "PIPELINE_MAX_RETRIES": "9",
           "SOME_OTHER_SECRET": "hunter2", "DEMO_MODE": "owner", "AWS_SECRET_ACCESS_KEY": "x"}
    out = ask.run_pipeline("What is the question?", env, cmd=fake("env"))
    assert out["ok"], out
    names = set(out["side"]["env_names"])
    assert {ask.KEY_ENV, "ANALYST_MEMORY_LIMIT", "PIPELINE_RESULT_FILE", "AGENT_TRACE_FILE", "PATH"} <= names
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
        assert set(data) == {"version", "saved_at", "question", "view"} and path.parent == Path(tmp)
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
                        "pathlib", "streamlit"}, imported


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
    for kind in ("title", "subheader", "markdown", "text", "code", "caption", "info", "warning", "success", "error"):
        out += [str(getattr(el, "value", "")) for el in getattr(at, kind)]
    out += [str(b.label) for b in at.button]
    return "\n".join(out)


def test_screen_public_and_owner():
    with environment(DEMO_MODE=None, OLIST_AGENT_API_KEY=None):
        at = app_test().run()
        assert not at.exception, at.exception
        text = screen_text(at)
        assert "Ask the Olist analyst" in text and "not graded" in text and "AI model" in text
        assert "Save only questions you wrote yourself" not in text, "owner warning must not show in public mode"
        assert any("about $0.15 per live question" in b.label for b in at.button)
        assert at.text_area[0].max_chars == 300
        at.button[-1].click().run()  # ask with an empty question
        assert "Please type a question first." in screen_text(at)
        at.text_area[0].input("A real question").run()
        at.button[-1].click().run()  # no API key: refused politely, nothing is run
        assert ask.MSG_NO_KEY in screen_text(at) and not at.exception
        at.session_state["shown"] = {"question": "Q", "view": view_of("approved"), "live": True}
        at.run()
        shown = screen_text(at)
        assert "21.41%" in shown and "Approved by the reviewer" in shown and "Estimated cost" in shown
        assert not [b for b in at.button if b.label == "Save as example"], "public mode cannot save examples"
    with environment(DEMO_MODE="owner", OLIST_AGENT_API_KEY=None):
        at = app_test().run()
        assert not at.exception and ask.OWNER_WARNING in screen_text(at) and at.text_area[0].max_chars == ask.OWNER_MAX_QUESTION_CHARS
        assert not [b for b in at.button if b.label == "Save as example"]
        at.session_state["shown"] = {"question": "Q", "view": view_of("approved"), "live": True}
        at.run()
        assert [b for b in at.button if b.label == "Save as example"]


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
