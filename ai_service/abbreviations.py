"""
Abbreviation list (abbreviations.csv), applied to the orders in code before
the model sees them, so a listed term always gets the same, reviewed wording.

CSV columns:
  term     the abbreviation as shown to people
  meaning  its medical meaning; empty = a known term kept as written (brand
           names, words in capitals)
  plain    the wording that replaces it, for readers outside medicine: the
           medical name first with a plain explanation in brackets ("plain
           normal saline (a salt-water solution)"), but plain words first for
           symptoms and actions ("nothing by mouth"); drugs keep their name first ("potassium chloride
           (a potassium supplement)"). Empty = use `meaning`. "\\1" inserts
           the pattern's first group (q6h -> 6).
  plain_source  where the plain wording comes from: CHV = the Consumer Health
           Vocabulary's preferred name, CHV-UMLS = the UMLS preferred name in
           the CHV file (biomedinfo.smhs.gwu.edu/chv-files), written = ours.
  chv_score  CHV's easiness score for a full-word row (0-1, higher = easier).
           Full-word rows (term == meaning, "creatinine") explain hard words
           doctors write in full: the ones scoring under 0.5 in CHV. Their
           pattern skips a word already followed by "(", and "\\g<0>" keeps
           the word as written ("Creatinine (a kidney function test)").
  pattern  optional regex; empty = the term as a whole word, case-sensitive.
           Nothing right after "Dr." is ever replaced ("Dr. FD Calera").
  status   ai_checked | approved | rejected (rejected rows are ignored).
           ai_checked = checked against the orders by Claude, not yet by a
           physician; approved = physician-approved.

Rows apply top to bottom, so put a context rule ("Stage IV" is not IV) and a
longer term (CXR PA) above the shorter one it contains (CXR).
"""
import csv
import re
from pathlib import Path

CSV_PATH = Path(__file__).resolve().parent / "abbreviations.csv"
_WORD = re.compile(r"(?<![\w/])[A-Za-z][A-Za-z0-9/-]*(?![\w/])")
_ROMAN = re.compile(r"[IVX]+")


def load(path: Path = CSV_PATH):
    rows = []
    with open(path, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            # ponytail: ai_checked rows are used until a physician reviews the list;
            # switch to status == "approved" before this goes to production.
            if row["status"].strip() == "rejected":
                continue
            term = row["term"].strip()
            pattern = row["pattern"].strip() or rf"(?<![A-Za-z0-9/]){re.escape(term)}(?![A-Za-z0-9/])"
            wording = (row.get("plain") or "").strip() or row["meaning"].strip()
            rows.append((term, re.compile(r"(?<!Dr\. )(?<!Dr )(?:" + pattern + ")"), wording))
    return rows


TERMS = load()
# Full words explained in place ("creatinine"); not abbreviations, so a rewrite may use them bare.
FULL_WORDS = {term for term, _, meaning in TERMS if meaning.startswith(r"\g<0>")}
# Known words: kept-as-written terms, and abbreviations a meaning repeats ("ECG").
_KEPT = {term for term, _, meaning in TERMS if not meaning} | set(_WORD.findall(" ".join(m for _, _, m in TERMS)))


def _looks_abbreviated(word: str) -> bool:
    """EVD, IM-IDS, FeSO4: starts with a capital, two or more capitals making up
    half the letters. Units (cmH2O, mEq) and Roman numerals are not counted."""
    letters = [c for c in word if c.isalpha()]
    caps = sum(c.isupper() for c in letters)
    return word[0].isupper() and caps >= 2 and caps * 2 >= len(letters) and not _ROMAN.fullmatch(word)


def expand(text: str, terms=None):
    """
    Replace every listed term with its wording. Returns (text, unlisted):
    `unlisted` are the abbreviation-looking words still left, in order of
    first appearance, for the model to handle and for review.
    """
    for term, pattern, meaning in terms if terms is not None else TERMS:
        if not meaning:
            continue

        def repl(m, meaning=meaning):
            out = m.expand(meaning)
            # "6u", "PNSS1L": keep a space between a number and a spelled-out word.
            if m.start() and m.string[m.start() - 1].isdigit() and out[:1].isalpha():
                out = " " + out
            if m.string[m.end():m.end() + 1].isdigit() and (out[-1:].isalpha() or out.endswith(")")):
                out += " "
            return out

        text = pattern.sub(repl, text)
    unlisted = [w for w in dict.fromkeys(_WORD.findall(text)) if _looks_abbreviated(w) and w not in _KEPT]
    return text, unlisted


if __name__ == "__main__":
    cases = {  # order text -> expected text (bugs found reviewing the list against the orders)
        "PNSS 1L x 80cc/hr": "plain normal saline (a salt-water solution) 1L x 80 cc per hour",
        "PNSS1L": "plain normal saline (a salt-water solution) 1L",
        "KCl 20mEqs in 100cc PNSS q6h x 2 cycles": "potassium chloride (a potassium supplement) 20mEqs in 100cc plain normal saline (a salt-water solution) every 6 hours x 2 cycles",
        "Ceftriaxone 2g IV OD": "Ceftriaxone (an antibiotic) 2g through a vein once a day",
        "Stage IV CA": "Stage IV CA",
        "ECG": "electrocardiogram (ECG, a heart tracing)",
        "MVS q15 x 2 hours, q30 x 2 h": "check vital signs q15 x 2 hours, q30 x 2 h",
        "vital signs Q15 minutes": "vital signs every 15 minutes",
        "Repeat HS trop i": "Repeat HS trop i",
        "1 tab OD in HS": "1 tablet once a day at bedtime",
        "Paracetamol 600mg IV q6 PRN": "Paracetamol (a pain and fever medicine) 600mg through a vein every 6 hours as needed",
        "Titrate down PS by 2 q1 until": "Titrate down pressure support by 2 every hour until",
        "PCT 600mg IV q4H RTC": "paracetamol (a pain and fever medicine) 600mg through a vein every 4 hours around the clock",
        "Refer Dr. FD Calera": "Refer Dr. FD Calera",
        "STAT WAB CT with IV contrast": "urgent whole abdomen CT with intravenous contrast",
        "Blood CS x 2 sites": "Blood culture and sensitivity (a test for germs and the antibiotics that work on them) x 2 sites",
        "sec to PD": "sec to PD",
        "salbutamol 1 neb q6h": "salbutamol (an airway-relaxing medicine) 1 nebule every 6 hours",
        "serum Na and K were requested": "serum sodium and potassium were requested",
        "Vitamin K 10mg IV OD, K 3.5": "Vitamin K 10mg through a vein once a day, potassium 3.5",
        "Creatinine, urinalysis": "Creatinine (a kidney function test), urinalysis (a urine test)",
        "creatinine (a kidney function test)": "creatinine (a kidney function test)",
        "Crea": "creatinine (a kidney function test)",
    }
    for given, want in cases.items():
        assert expand(given)[0] == want, (given, expand(given)[0])
    out, left = expand("Stage IV CA. PCR at 15 cmH2O. ECG. PNSS")
    assert left == ["CA", "PCR"], left
    print("ok:", len(cases), "cases")
