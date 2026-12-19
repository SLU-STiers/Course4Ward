"""Try the summarizer on new orders, through the exact prompt the AI service sends.

Run from the repo root with a Python that has the ai_service requirements:
  python fine_tuning_data/try_orders.py                     # built-in samples, fine-tuned model
  python fine_tuning_data/try_orders.py --only 2            # just sample 2
  python fine_tuning_data/try_orders.py --model course4ward-summarizer-v2 qwen3.5:4b   # side by side
  python fine_tuning_data/try_orders.py --file my_orders.txt
  python fine_tuning_data/try_orders.py --self-test         # offline check of this script

Orders file: each sample starts with a line "=== <title>", then one order per line
(shorthand is fine: the abbreviation list is applied exactly as in the service).
Needs Ollama running with the model(s). The checks and flags are hints, not a
verdict: read each summary against its orders.
"""
import argparse
import json
import re
import sys
import time
import urllib.request
from datetime import date
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "ai_service"))
from abbreviations import expand  # noqa: E402
from batch_test import check  # noqa: E402  the batch test's hard/soft checks
from ollama_client import NUM_CTX, OLLAMA_CHAT_URL, build_prompt  # noqa: E402

SAMPLES = """
=== New admission (tests requested, PRN)
Admit to ward. Soft diet. PNSS 1L x 100cc/hr. /Dr. Aquino
CBC, Na, K, Crea, CXR PA today. /Aquino
Ceftriaxone 2g IV OD. Paracetamol 500mg 1 tab q4h PRN for T >= 38. /Aquino
VS q4h. O2 sat every shift. /Aquino

=== Endoscopy day (result, real referral)
NPO. D5LRS 1L x 120cc/hr. /Dr. Navarro
Omeprazole 40mg IV q12h. Metoclopramide 10mg IV q8h PRN for vomiting. /Navarro
Hgb 9.8. Repeat CBC in 6 hours. /Navarro
Refer to GI for endoscopy tomorrow. /Navarro
May have clear liquids after endoscopy. /Navarro

=== Doses changed during the day
Furosemide 40mg IV q12h. Fluid restriction 1L/day. Daily weight. /Dr. Ramos
K 3.4. KCl 1 tab BID x 3 days. /Ramos
Decrease Furosemide to 20mg IV q12h. /Ramos
Hold Losartan if SBP < 100. Request 2D echo. /Ramos

=== Before and after gallbladder surgery (consent note, post-op)
For laparoscopic cholecystectomy. NPO post midnight. Consent secured. /Dr. Lim
Cefazolin 1g IV 30 mins before surgery. /Lim
Post-op: Clear liquids once awake, then soft diet as tolerated. Ketorolac 30mg IV q8h x 3 doses. Paracetamol 1g IV q6h. /Lim
Ambulate as tolerated. May go home tomorrow if stable. /Lim

=== Blood sugar control (non-orders)
Cr 2.1. Hold Metformin. Insulin glargine 10 units SC at bedtime. /Dr. Pascual
CBG pre-meals and at bedtime. Diabetic diet 1800 kcal/day. /Pascual
Insulin lispro per sliding scale. /Pascual
Patient and family updated. Follow up CBG results. /Pascual
"""


def parse(text):
    """"=== title" blocks -> [(title, [order, ...])]."""
    samples = []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("==="):
            samples.append((line[3:].strip(), []))
        elif line and samples:
            samples[-1][1].append(line)
    return [s for s in samples if s[1]]


def flags(summary, orders):
    """Errors seen in testing that batch_test's checks do not catch.

    ponytail: keyword heuristics; a faithfulness judge (or a person) is the real check.
    """
    low, found = orders.lower(), []
    # Rule 6: a reason ("For pneumonia, ...") only when the orders give one, i.e. a "#" heading.
    if "#" not in orders and re.search(r"(^|[.!?]\s+)For [^,.]{3,80},", summary):
        found.append('names a reason ("For ..., ...") but the orders give none (rule 6)')
    if re.search(r"\b(he|she|his|her|him)\b", summary, re.I):
        found.append("gender pronoun (orders never give one)")
    if re.search(r"\b(referred|consulted)\b", summary, re.I) and not re.search(r"refer|consult|co-?manage", low):
        found.append("referral/consult not in the orders")
    if re.search(r"\b(was|were) (done|performed|obtained)\b", summary, re.I):
        found.append("says a test was done; orders usually only request it")
    if re.search(r"counsel|consent|verbali[sz]ed|family (was )?updated|follow(ed)?[- ]up|\bscore\b", summary, re.I):
        found.append("non-order note kept: consent, counselling, family update, follow-up or risk score (rule 7)")
    return found


def summarize(model, prompt, timeout):
    body = {
        "model": model, "messages": [{"role": "user", "content": prompt}], "stream": False, "think": False,
        "options": {"temperature": 0.1, "num_ctx": NUM_CTX},  # same options as the service
    }
    req = urllib.request.Request(OLLAMA_CHAT_URL, json.dumps(body).encode(), {"Content-Type": "application/json"})
    t = time.time()
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.load(resp)["message"]["content"].strip(), time.time() - t


def self_test():
    samples = parse(SAMPLES)
    assert len(samples) == 5 and all(len(orders) >= 4 for _, orders in samples)
    assert parse("=== A\n#Heading drug 1\n\n=== B\n") == [("A", ["#Heading drug 1"])]
    assert flags("The patient was counselled and said he understood.", "x") == [
        "gender pronoun (orders never give one)",
        "non-order note kept: consent, counselling, family update, follow-up or risk score (rule 7)"]
    assert flags("The family was updated and a Caprini score of 2 was noted.", "x") != []
    assert flags("Fluids were started. For pneumonia, ceftriaxone was given.", "Ceftriaxone 2g IV OD") == [
        'names a reason ("For ..., ...") but the orders give none (rule 6)']
    assert flags("For pneumonia, ceftriaxone was given.", "#CAP Ceftriaxone 2g IV OD") == []
    assert flags("The patient was referred to Cardiology.", "Refer to Cardio") == []
    assert flags("A chest x-ray was requested.", "CXR") == []
    print("self-test passed")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--model", nargs="+", default=["course4ward-summarizer-v2"])
    ap.add_argument("--file", help='orders file: "=== title" then one order per line')
    ap.add_argument("--only", type=int, nargs="+", metavar="N", help="run just these sample numbers")
    ap.add_argument("--timeout", type=int, default=600, help="seconds per summary")
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args()
    if args.self_test:
        return self_test()

    samples = parse(Path(args.file).read_text(encoding="utf-8") if args.file else SAMPLES)
    for n, (title, orders) in enumerate(samples, 1):
        if args.only and n not in args.only:
            continue
        numbered = orders[0] if len(orders) == 1 else "\n".join(f"{i}. {o}" for i, o in enumerate(orders, 1))
        prompt = build_prompt(numbered, f"Day 1 of Admission #SAMPLE{n} ({date.today()})")
        print(f"\n{'=' * 20} {n}. {title} {'=' * 20}\nORDERS\n{numbered}")
        for model in args.model:
            try:
                summary, seconds = summarize(model, prompt, args.timeout)
            except Exception as exc:  # model missing, Ollama down, timeout: report and go on
                print(f"\n--- {model}: FAILED: {exc}")
                continue
            # The expanded orders count as source too: the list adds wording such as "50% dextrose".
            fails, warns, metrics = check(summary, numbered + "\n" + expand(numbered)[0])
            hints = flags(summary, numbered)
            status = "FAIL" if fails else ("WARN" if warns or hints else "PASS")
            print(f"\n--- {model} ({seconds:.1f}s, {metrics.get('words')} words) ---\n{summary}")
            print(f"[{status}] number coverage {metrics.get('number_coverage')}")
            for item in fails:
                print(f"  FAIL  {item}")
            for item in warns + hints:
                print(f"  WARN  {item}")


if __name__ == "__main__":
    main()
