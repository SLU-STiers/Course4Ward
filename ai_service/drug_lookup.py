"""Draft drug explanations for abbreviations.csv from NLM RxClass.

A drug's explanation should say what the drug is, which stays true whatever it
was given for; the reason comes from the order's "#" heading. The class comes
from FDA's Established Pharmacologic Class (EPC: furosemide -> Loop Diuretic),
one official class per drug, turned into plain words once per class in
EPC_PLAIN so a new drug of a known class needs no new wording. MED-RT's
"may_treat" list counts a drug's uses, so a reviewer can see where a
one-purpose explanation ("a calcium supplement") would mislead.
(MED-RT's physiologic effects were tried first and dropped: they mix mechanisms
and side effects, e.g. dexamethasone -> "Decreased Protein Synthesis".)

    python drug_lookup.py            # look up new names, write drug_review.csv
    python drug_lookup.py --self-test

Only drug names are sent (to rxnav.nlm.nih.gov), never order text. Answers are
kept in drug_medrt.json, the record of what RxClass said; delete an entry to
look it up again. drug_review.csv is a draft for a person to check: nothing
here edits abbreviations.csv.
"""
import csv
import json
import re
import sys
import time
import urllib.parse
import urllib.request
from collections import Counter
from pathlib import Path

from abbreviations import TERMS

HERE = Path(__file__).parent
CACHE = HERE / "drug_medrt.json"
OUT = HERE / "drug_review.csv"
GROUPS = HERE.parent / "fine_tuning_data" / "groups.txt"
API = "https://rxnav.nlm.nih.gov/REST/rxclass/class/byDrugName.json?drugName="

# Names RxNorm (U.S.) knows under another name: INN -> USAN, local brands -> generics.
# ponytail: hand list; Philippine brands need the PH FDA verification portal to confirm.
SYNONYMS = {
    "salbutamol": "albuterol", "paracetamol": "acetaminophen", "n-acetylcysteine": "acetylcysteine",
    "nac": "acetylcysteine", "glyceryl trinitrate": "nitroglycerin",
    "duavent": "albuterol/ipratropium", "pulmodual": "albuterol/ipratropium", "combivent": "albuterol/ipratropium",
    "zynapse": "citicoline", "lasix": "furosemide", "arixtra": "fondaparinux", "fundaparinux": "fondaparinux",
    "entresto": "sacubitril/valsartan", "glyxambi": "empagliflozin/linagliptin", "coralan": "ivabradine",
    "vestar": "trimetazidine", "prosec": "omeprazole", "ezoprole": "esomeprazole", "amphoter": "pantoprazole",
    "pantopraz": "pantoprazole", "kefurox": "cefuroxime", "zepim": "cefepime", "mersa": "vancomycin",
    "tapimycin": "piperacillin/tazobactam", "norkenz": "norepinephrine", "kenzapin": "nicardipine",
    "ketomed": "ketorolac", "parcetol": "acetaminophen", "nasathera": "phenylpropanolamine/acetaminophen",
    "regular insulin": "insulin", "ri": "insulin", "kcl": "potassium chloride", "nahco3": "sodium bicarbonate",
    "bicarbonate": "sodium bicarbonate", "feso4": "ferrous sulfate", "udca": "ursodiol", "tmz": "trimetazidine",
    "hnbb": "scopolamine", "leviteracetam": "levetiracetam", "pregaballin": "pregabalin", "avibactum": "avibactam",
    "albumin": "albumin human", "epa-dha": "omega-3-acid ethyl esters", "hrze": "isoniazid/rifampin/pyrazinamide/ethambutol",
}

# FDA EPC class -> plain wording (the noun after "a"/"an"), most telling first: a
# drug with several classes (a combination) takes the first one listed here. ""
# means the class alone would mislead or say nothing (an antidote class for a
# drug mostly used otherwise, the helper half of a combination). A class missing
# here is listed in unmapped_class for the reviewer to add.
EPC_PLAIN = {
    # infections
    "Penicillin-class Antibacterial": "antibiotic", "Cephalosporin Antibacterial": "antibiotic",
    "Penem Antibacterial": "antibiotic", "Glycopeptide Antibacterial": "antibiotic",
    "Fluoroquinolone Antibacterial": "antibiotic", "Macrolide Antimicrobial": "antibiotic",
    "Lincosamide Antibacterial": "antibiotic", "Nitroimidazole Antimicrobial": "antibiotic",
    "Tetracycline-class Antibacterial": "antibiotic", "Sulfonamide Antibacterial": "antibiotic",
    "RNA Synthetase Inhibitor Antibacterial": "antibiotic", "Rifamycin Antibacterial": "tuberculosis medicine",
    "Antimycobacterial": "tuberculosis medicine", "Azole Antifungal": "antifungal medicine",
    # airways
    "beta2-Adrenergic Agonist": "airway-relaxing medicine", "Mucolytic": "mucus-thinning medicine",
    "Anticholinergic": "medicine that relaxes the airways and gut muscles",
    # heart, blood pressure, blood vessels
    "Catecholamine": "medicine that supports the heartbeat and blood pressure",
    "beta-Adrenergic Blocker": "medicine that slows the heart and lowers blood pressure",
    "Angiotensin 2 Receptor Blocker": "blood pressure medicine",
    "Dihydropyridine Calcium Channel Blocker": "medicine that relaxes blood vessels",
    "Calcium Channel Blocker": "medicine that relaxes blood vessels",
    "Nitrate Vasodilator": "medicine that widens the heart's blood vessels",
    "Central alpha-2 Adrenergic Agonist": "medicine that calms the nervous system and lowers blood pressure",
    "Hyperpolarization-activated Cyclic Nucleotide-gated Channel Blocker": "medicine that slows the heart rate",
    "Amide Local Anesthetic": "numbing medicine",  # before Antiarrhythmic: lidocaine here is a throat spray
    "Antiarrhythmic": "heart rhythm medicine", "Adenosine Receptor Agonist": "heart rhythm medicine",
    "Anti-anginal": "chest pain medicine",
    "Loop Diuretic": "water pill that removes extra fluid", "Aldosterone Antagonist": "water pill that keeps potassium",
    "Osmotic Diuretic": "medicine that draws out excess fluid",
    # blood
    "Factor Xa Inhibitor": "blood thinner", "Low Molecular Weight Heparin": "blood thinner",
    "P2Y12 Platelet Inhibitor": "blood thinner that keeps platelets from clumping",
    "Platelet Aggregation Inhibitor": "blood thinner that keeps platelets from clumping",
    "Antifibrinolytic Agent": "medicine that helps stop bleeding",
    # sugar, fats, uric acid, hormones
    "Sodium-Glucose Cotransporter 2 Inhibitor": "diabetes medicine that also protects the heart and kidneys",
    "Biguanide": "diabetes medicine", "Sulfonylurea": "diabetes medicine", "Dipeptidyl Peptidase 4 Inhibitor": "diabetes medicine",
    "HMG-CoA Reductase Inhibitor": "cholesterol medicine", "Xanthine Oxidase Inhibitor": "medicine that lowers uric acid",
    "Corticosteroid": "steroid that calms inflammation", "Progestin": "hormone medicine",
    "Somatostatin Analog": "medicine that reduces gut secretions and blood flow to the gut",
    # stomach and bowel
    "Proton Pump Inhibitor": "stomach acid reducer", "Histamine-2 Receptor Antagonist": "stomach acid reducer",
    "Serotonin-3 Receptor Antagonist": "anti-vomiting medicine",
    "Dopamine-2 Receptor Antagonist": "anti-nausea medicine that speeds stomach emptying",
    "Osmotic Laxative": "laxative", "Stimulant Laxative": "laxative", "Bile Acid": "medicine that helps bile flow",
    # pain, nerves, muscles, mind
    "Opioid Agonist": "strong pain medicine", "Nonsteroidal Anti-inflammatory Drug": "anti-inflammatory pain medicine",
    "Cyclooxygenase Inhibitor": "pain and fever medicine",
    "Benzodiazepine": "sedative", "Atypical Antipsychotic": "calming antipsychotic medicine",
    "Histamine-1 Receptor Antagonist": "antihistamine allergy medicine",
    "gamma-Aminobutyric Acid-ergic Agonist": "muscle relaxant", "Alkylating Drug": "cancer medicine",
    # helpers that say nothing alone
    "beta Lactamase Inhibitor": "", "Antidote": "", "Antidote for Acetaminophen Overdose": "",
    "alpha-Adrenergic Blocker": "", "beta-Adrenergic Agonist": "", "Aromatic Amino Acid Decarboxylation Inhibitor": "",
}


def drug_names():
    """Drug names to look up: term-list drugs plus names written before a dose (twice or more) in the orders."""
    sys.path.insert(0, str(GROUPS.parent))
    from batch_test import DOSE, DRUG_ENDING, load_groups
    dosed = Counter(name.lower() for g in load_groups(GROUPS) for text in g["orders"] for name, _, _ in DOSE.findall(text))
    names = {n for n, c in dosed.items() if c >= 2 and len(n) > 3 and re.search(r"[aeiou]", n)}
    drug_words = re.compile(r"medicine|antibiotic|supplement|steroid|insulin|pill|laxative|cream|ointment")
    names |= {t.lower() for t, _, m in TERMS if m and (DRUG_ENDING.search(t.lower()) or drug_words.search(m))}
    return sorted(names | set(SYNONYMS) | {"neuroaid", "totilac"})


def query(name):
    """RxClass facts for one drug: {"epc": [...], "treats": [...]}; {} if RxNorm does not know it."""
    def classes(params):
        url = API + urllib.parse.quote(name) + params
        with urllib.request.urlopen(url, timeout=30) as r:
            items = json.load(r).get("rxclassDrugInfoList", {}).get("rxclassDrugInfo", [])
        return sorted({it["rxclassMinConceptItem"]["className"] for it in items}), bool(items)
    epc, known_epc = classes("&relaSource=DAILYMED&relas=has_epc")
    treats, known = classes("&relaSource=MEDRT&relas=may_treat%20may_prevent")
    return {"epc": epc, "treats": treats} if known or known_epc else {}


def lookup(name, cache, ask=query):
    """MED-RT classes for a name, via SYNONYMS; a combination ("a/b", "a-b") unknown as a whole merges its parts."""
    name = SYNONYMS.get(name, name)
    if name not in cache or (cache[name] and "epc" not in cache[name]):  # older entries lack the EPC
        cache[name] = ask(name)
        time.sleep(0.1)  # RxNav allows 20 requests a second
        if not cache[name] and re.search(r"[/+-]", name):
            parts = [lookup(p.strip(), cache, ask)[1] for p in re.split(r"[/+-]", name) if p.strip()]
            merged = {k: sorted({x for p in parts for x in p.get(k, [])}) for k in ("epc", "treats")}
            cache[name] = merged if any(merged.values()) else {}
    return name, cache[name]


def draft(classes):
    """Plain explanation from the EPC classes: "an airway-relaxing medicine"; "" when no class is mapped."""
    have = set(classes.get("epc", []))
    text = next((plain for c, plain in EPC_PLAIN.items() if plain and c in have), "")  # most telling class
    return ("an " if text[:1] in tuple("aeiou") else "a ") + text if text else ""


def main():
    cache = json.loads(CACHE.read_text(encoding="utf-8")) if CACHE.exists() else {}
    with (HERE / "abbreviations.csv").open(encoding="utf-8", newline="") as f:  # the wording as the CSV states it
        current = {r["term"].lower(): (r["plain"] or r["meaning"]).replace(r"\g<0> ", "") for r in csv.DictReader(f)}
    rows = []
    for name in drug_names():
        resolved, classes = lookup(name, cache)
        rows.append({
            "name": name, "medrt_name": resolved if classes else "", "current": current.get(name, ""),
            "epc_class": "; ".join(classes.get("epc", [])),
            # a single drug in several classes (lidocaine: anesthetic + antiarrhythmic) may have several uses
            "several_classes": "yes" if len(classes.get("epc", [])) > 1 and "/" not in resolved else "",
            "unmapped_class": "; ".join(c for c in classes.get("epc", []) if c not in EPC_PLAIN),
            "uses": len(classes.get("treats", [])), "uses_list": "; ".join(classes.get("treats", [])[:12]),
            "draft": draft(classes), "source": "FDA EPC + MED-RT (NLM RxClass)" if classes else "not found: hand-write",
        })
    CACHE.write_text(json.dumps(cache, indent=1, sort_keys=True), encoding="utf-8")
    with OUT.open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    print(f"{len(rows)} names, {sum(bool(r['medrt_name']) for r in rows)} found in MED-RT, "
          f"{sum(bool(r['draft']) for r in rows)} with a draft -> {OUT.name}")


def self_test():
    global EPC_PLAIN
    saved, EPC_PLAIN = EPC_PLAIN, {"beta2-Adrenergic Agonist": "airway-relaxing medicine", "Loop Diuretic": "water pill",
                                   "Anticholinergic": "anticholinergic", "Antidote": ""}
    assert draft({"epc": ["Loop Diuretic"]}) == "a water pill"
    assert draft({"epc": ["Anticholinergic", "beta2-Adrenergic Agonist"]}) == "an airway-relaxing medicine"  # ranked
    assert draft({"epc": ["Antidote"]}) == ""
    known = {"albuterol": {"epc": ["beta2-Adrenergic Agonist"], "treats": ["Asthma"]},
             "ipratropium": {"epc": ["Anticholinergic"], "treats": ["COPD"]}}
    cache = {}  # the combination is unknown as a whole, so it is merged from its parts (no network)
    assert lookup("pulmodual", cache, ask=lambda n: known.get(n, {})) == \
        ("albuterol/ipratropium", {"epc": ["Anticholinergic", "beta2-Adrenergic Agonist"], "treats": ["Asthma", "COPD"]})
    EPC_PLAIN = saved
    print("ok")


if __name__ == "__main__":
    self_test() if "--self-test" in sys.argv else main()
