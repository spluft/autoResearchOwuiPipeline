#!/usr/bin/env python3
"""Evals harness for Open WebUI 'Авто Режим' pipeline (model nd-router.auto).

Stdlib only. Default mode runs ONLY cases tagged 'quick' (no search budget
burn). Cases where Deep Research reaches a full report are tagged 'costly'
and require --yes-costly.

Usage:
  python3 run_evals.py                    # quick cases only
  python3 run_evals.py --yes-costly       # all cases (burns search budget)
  python3 run_evals.py --case math-simple
  python3 run_evals.py --baseline         # also write evals/baseline.json
  python3 run_evals.py --compare          # diff vs baseline.json, exit 1 on regression
"""
import argparse
import json
import os
import re
import statistics
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
QUERIES = os.path.join(HERE, "queries.json")
BASELINE = os.path.join(HERE, "baseline.json")
DEFAULT_BASE_URL = "http://192.168.1.203:30333"
DEFAULT_KEY_FILE = "/opt/data/profiles/spluft/cache/scratch/dr-research/.eval_key"
DEFAULT_MODEL = "nd-router.auto"
REQUEST_TIMEOUT = 1200  # seconds, per request (same as probe6)

DR_PLAN_MARKER = "[[DR-PLAN]]"
REPORT_MARKERS = ("support pass", "ledger=", "## источники",
                "[источник](", "сборка без llm-синтеза", "verified through")
# rc7: for expect_report=False only pipe-mechanical strings count — a plain
# answer may legitimately contain its own "## Источники" section (observed
# flaky FAIL on override-dr-off: census answer cited sources on its own).
REPORT_MARKERS_STRICT = ("support pass", "ledger=", "сборка без llm-синтеза",
                         "verified through")


def load_key(path):
    with open(path) as f:
        return f.read().strip()


def unwrap_sse(raw):
    """Response message.content may itself contain 'data: ' SSE lines (probe6)."""
    if not raw.lstrip().startswith("data:"):
        return raw
    pieces = []
    for line in raw.splitlines():
        if line.startswith("data: ") and line != "data: [DONE]":
            try:
                dl = json.loads(line[6:]).get("choices", [{}])[0].get("delta") or {}
            except Exception:
                continue
            c = dl.get("content") or ""  # reasoning_content is intentionally ignored
            if c:
                pieces.append(c)
    return "".join(pieces)


def chat(base_url, key, model, messages, timeout=REQUEST_TIMEOUT, retries=1):
    body = json.dumps({"model": model, "messages": messages, "stream": False}).encode()
    last_err = None
    for attempt in range(retries + 1):
        req = urllib.request.Request(
            base_url.rstrip("/") + "/api/chat/completions",
            headers={"Authorization": "Bearer " + key,
                     "Content-Type": "application/json"},
            data=body, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                d = json.loads(r.read().decode())
            raw = (d.get("choices") or [{}])[0]["message"].get("content") or ""
            return unwrap_sse(raw)
        except urllib.error.HTTPError as e:
            last_err = "HTTP %s: %s" % (e.code, e.read().decode()[:200])
            if e.code < 500:  # auth/client errors: no retry
                raise RuntimeError(last_err)
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
            last_err = "network: %r" % (e,)
        if attempt < retries:
            print("  [retry] %s" % last_err)
            time.sleep(3)
    raise RuntimeError("request failed after %d retries: %s" % (retries, last_err))


def _throttled(text):
    if len((text or "").strip()) < 5:
        return True  # пустой/почти пустой стрим — транзиент, не поведение
    low = (text or "").lower()
    return ("вверх по потоку http" in low or "слишком много одновременных" in low
            or "http 503" in low or "http 429" in low)


def run_case(case, base_url, key, model_override=None):
    model = model_override or case.get("model") or DEFAULT_MODEL
    msgs = [{"role": "user", "content": case["user_query"]}]
    t0 = time.time()
    plan_text = chat(base_url, key, model, msgs)
    if _throttled(plan_text):
        time.sleep(30)
        t0 = time.time()
        plan_text = chat(base_url, key, model, msgs)
    final_text = plan_text
    if case.get("messages_mode") == "two_round":
        msgs.append({"role": "assistant", "content": plan_text})
        msgs.append({"role": "user", "content": case.get("confirm_word", "ок")})
        final_text = chat(base_url, key, model, msgs)
        if _throttled(final_text) and not _throttled(plan_text):
            time.sleep(30)
            final_text = chat(base_url, key, model, msgs)
    return plan_text, final_text, time.time() - t0


def check(case, plan_text, final_text):
    a = case["asserts"]
    reasons = []
    has_plan = DR_PLAN_MARKER in plan_text
    low = final_text.lower()

    if a.get("expect_dr_plan") is True and not has_plan:
        reasons.append("missing [[DR-PLAN]] in round-1")
    if a.get("expect_dr_plan") is False and has_plan:
        reasons.append("unexpected [[DR-PLAN]] (DR should be off)")

    if a.get("expect_dr_evidence") is True:
        has_report = any(m in low for m in REPORT_MARKERS)
        if not (has_plan or has_report):
            reasons.append("no DR evidence: neither [[DR-PLAN]] nor report markers")

    if a.get("expect_report") is True:
        for m in REPORT_MARKERS:
            if m not in low:
                reasons.append("report marker missing: %r" % m)
    if a.get("expect_report") is False and a.get("expect_report") is not None:
        if any(m in low for m in REPORT_MARKERS_STRICT):
            reasons.append("unexpected DR report markers")

    if a.get("ledger_gt_zero"):
        m = re.search(r"ledger=(\d+)", low)
        if not m:
            reasons.append("no ledger=N found")
        elif int(m.group(1)) <= 0:
            reasons.append("ledger=%s (expected >0)" % m.group(1))

    n = len(final_text)
    if "min_len" in a and n < a["min_len"]:
        reasons.append("len %d < min_len %d" % (n, a["min_len"]))
    if "max_len" in a and n > a["max_len"]:
        reasons.append("len %d > max_len %d" % (n, a["max_len"]))

    for s in a.get("must_contain", []):
        if s.lower() not in low:
            reasons.append("must_contain missing: %r" % s)
    for s in a.get("must_not_contain", []):
        if s.lower() in low:
            reasons.append("must_not_contain present: %r" % s)
    return reasons


def fmt_row(cols, widths):
    return "  ".join(str(c)[:w].ljust(w) for c, w in zip(cols, widths))


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--case", help="run a single case by id")
    ap.add_argument("--model", default=None,
                    help="override model (default: per-case / %s)" % DEFAULT_MODEL)
    ap.add_argument("--base-url", default=DEFAULT_BASE_URL)
    ap.add_argument("--key-file", default=DEFAULT_KEY_FILE)
    ap.add_argument("--yes-costly", action="store_true",
                    help="allow cases tagged 'costly' (they burn the monthly search budget)")
    ap.add_argument("--baseline", action="store_true",
                    help="write results to evals/baseline.json")
    ap.add_argument("--compare", action="store_true",
                    help="compare results against evals/baseline.json")
    ap.add_argument("--list", action="store_true", help="list cases and exit")
    args = ap.parse_args()

    cases = json.load(open(QUERIES))["cases"]
    if args.list:
        for c in cases:
            print("%-22s %-8s %s" % (c["id"], ",".join(c["tags"]), c["messages_mode"]))
        return 0

    if args.case:
        sel = [c for c in cases if c["id"] == args.case]
        if not sel:
            print("unknown case id: %s (--list to see ids)" % args.case)
            return 2
        if "costly" in sel[0]["tags"] and not args.yes_costly:
            print("case %s is 'costly' (full DR report burns search budget); "
                  "re-run with --yes-costly" % args.case)
            return 2
    else:
        sel = [c for c in cases
               if args.yes_costly or "quick" in c["tags"]]

    try:
        key = load_key(args.key_file)
    except OSError as e:
        print("cannot read key file %s: %r" % (args.key_file, e))
        return 2

    results = {}
    widths = (22, 6, 9, 8, 60)
    print(fmt_row(("case", "status", "latency", "len", "reasons"), widths))
    print("-" * 110)
    exit_code = 0
    for c in sel:
        try:
            plan, final, lat = run_case(c, args.base_url, key, args.model)
            reasons = check(c, plan, final)
            passed = not reasons
        except Exception as e:
            passed, lat, final = False, 0.0, ""
            reasons = ["request error: %s" % e]
        status = "PASS" if passed else "FAIL"
        print(fmt_row((c["id"], status, "%.1fs" % lat, len(final),
                       "; ".join(reasons) or "ok"), widths))
        results[c["id"]] = {"passed": passed, "latency_s": round(lat, 1),
                            "resp_len": len(final), "reasons": reasons}
        if not passed:
            exit_code = 1

    if args.compare and os.path.exists(BASELINE):
        base = json.load(open(BASELINE))["cases"]
        print("\n== compare vs baseline ==")
        cur_lat, base_lat = [], []
        for cid, r in results.items():
            b = base.get(cid)
            if not b:
                print("  %s: not in baseline" % cid)
                continue
            dlat = r["latency_s"] - b["latency_s"]
            dlen = r["resp_len"] - b["resp_len"]
            print("  %s: latency %+.1fs (base %.1fs), len %+d, pass %s->%s" % (
                cid, dlat, b["latency_s"], dlen,
                "P" if b["passed"] else "F", "P" if r["passed"] else "F"))
            if b["passed"] and not r["passed"]:
                print("  REGRESSION: %s went pass -> fail" % cid)
                exit_code = 1
            cur_lat.append(r["latency_s"])
            base_lat.append(b["latency_s"])
        if cur_lat and base_lat:
            cm, bm = statistics.median(cur_lat), statistics.median(base_lat)
            print("  median latency: %.1fs vs baseline %.1fs" % (cm, bm))
            if bm > 0 and cm > bm * 1.5:
                print("  REGRESSION: median latency grew >50%")
                exit_code = 1
    elif args.compare:
        print("no baseline.json found; run with --baseline first")
        return 2

    if args.baseline:
        prev = {}
        if os.path.exists(BASELINE):
            prev = json.load(open(BASELINE)).get("cases", {})
        prev.update(results)  # merge: don't drop costly entries from old baseline
        json.dump({"generated_at": int(time.time()),
                   "model": args.model or DEFAULT_MODEL,
                   "cases": prev}, open(BASELINE, "w"), indent=2, ensure_ascii=False)
        print("\nbaseline written: %s (%d cases total)" % (BASELINE, len(prev)))
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
