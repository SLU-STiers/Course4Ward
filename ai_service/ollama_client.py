import os
import time
import uuid
from datetime import date, datetime
from pathlib import Path
from typing import List, Literal, Optional

import requests
from fastapi import FastAPI, HTTPException
from pydantic import AliasChoices, BaseModel, ConfigDict, Field

from abbreviations import expand as expand_abbreviations

# Load ai_service/.env when present (uvicorn does not load it by itself).
try:
    from dotenv import load_dotenv

    load_dotenv(Path(__file__).resolve().parent / ".env")
except ImportError:
    pass

# ------------------ Configuration (can be set via .env) ------------------
OLLAMA_CHAT_URL = os.getenv("OLLAMA_CHAT_URL", "http://localhost:11434/api/chat")
OLLAMA_TAGS_URL = os.getenv(
    "OLLAMA_TAGS_URL",
    OLLAMA_CHAT_URL.replace("/api/chat", "/api/tags"),
)
MODEL = os.getenv("MODEL", "qwen3.5:latest")  # change as needed
# Fine-tuned summarizer imported into Ollama (see fine_tuning_data/).
# When that tag is not pulled, requests fall back to MODEL (see resolve_model).
FINE_TUNED_MODEL = os.getenv("FINE_TUNED_MODEL", "finetuned-qwen")

# Which model a request asks for: the base model (guided by RAG references)
# or the fine-tuned one.
ModelVariant = Literal["standard", "fine_tuned"]
MODELS = {"standard": MODEL, "fine_tuned": FINE_TUNED_MODEL}
# Context window per request; overrides the Modelfile's num_ctx.
NUM_CTX = int(os.getenv("NUM_CTX", "16384"))
# Seconds to wait for Ollama. The first request after the model has been idle
# also loads it (over 2 minutes on a 4 GB GPU), so keep this well above that.
# The backend's AI_SERVICE_TIMEOUT_MS must stay above it.
OLLAMA_TIMEOUT = int(os.getenv("OLLAMA_TIMEOUT", "300"))


def _ollama_model_names() -> set[str]:
    """Tags currently installed in Ollama (`name` and bare name without `:tag`)."""
    try:
        response = requests.get(OLLAMA_TAGS_URL, timeout=5)
        response.raise_for_status()
        names: set[str] = set()
        for entry in response.json().get("models") or []:
            name = str(entry.get("name") or "").strip()
            if not name:
                continue
            names.add(name)
            names.add(name.split(":", 1)[0])
        return names
    except requests.exceptions.RequestException as exc:
        print(f"Could not list Ollama models: {exc}")
        return set()


def resolve_model(variant: ModelVariant) -> str:
    """
    Ollama tag for `variant`. If the fine-tuned tag is not installed, use the
    base MODEL so summarization still works on machines without the fine-tune.
    """
    requested = MODELS[variant]
    if variant == "standard":
        return requested
    installed = _ollama_model_names()
    if not installed:
        return requested
    if requested in installed or requested.split(":", 1)[0] in installed:
        return requested
    print(
        f"Fine-tuned model '{requested}' is not installed in Ollama; "
        f"falling back to '{MODEL}'."
    )
    return MODEL


# ------------------ FastAPI App ------------------------------------------
app = FastAPI(title="Doctor's Orders Summarizer – Batch")

# ------------------ Request / Response Models ----------------------------
class OrderItem(BaseModel):
    """A single physician order, nested inside an admission."""
    model_config = ConfigDict(populate_by_name=True)

    id: str                     # matches a PostgreSQL UUID or other string primary key
    text: str                   # raw doctor's orders
    date_created: Optional[str] = Field(
        None,
        description="When the order was written (Prisma PhysicianOrder.dateCreated, ISO 8601 date/datetime)",
        validation_alias=AliasChoices("date_created", "dateCreated", "order_date", "orderDate"),
    )


class AdmissionItem(BaseModel):
    """One patient admission together with all of its orders."""
    model_config = ConfigDict(populate_by_name=True)

    admissionId: str            # Prisma PatientAdmission.id
    admissionDate: Optional[str] = Field(
        None,
        description="Admission start date (Prisma PatientAdmission.admissionDate, ISO 8601); used to compute 'Day N of Admission'",
        validation_alias=AliasChoices("admission_date", "admissionDate"),
    )
    orders: List[OrderItem]


class ReferenceExample(BaseModel):
    """
    One retrieved RAG reference: a historical APPROVED "Course in the Ward"
    summary plus the source physician orders it was generated from. Used ONLY as
    style/format guidance for the current summary, never copied verbatim.
    """
    model_config = ConfigDict(populate_by_name=True)

    approvedSummary: str = Field(
        ...,
        description="Approved Course in the Ward summary text (exemplar output).",
        validation_alias=AliasChoices("approved_summary", "approvedSummary", "summary"),
    )
    sourceOrders: List[str] = Field(
        default_factory=list,
        description="Raw physician orders that produced the exemplar summary.",
        validation_alias=AliasChoices("source_orders", "sourceOrders", "orders"),
    )
    similarity: Optional[float] = Field(
        None,
        description="Cosine similarity between the reference and the current orders.",
    )


class BatchSummaryRequest(BaseModel):
    temperature: Optional[float] = Field(0.1, ge=0.0, le=1.0)
    admissions: List[AdmissionItem]
    references: List[ReferenceExample] = Field(
        default_factory=list,
        description="Optional RAG references (prior APPROVED summaries of similar orders) used as style guidance.",
    )
    instructions: Optional[str] = Field(
        None,
        max_length=1000,
        description=(
            "Optional FORMATTING instructions from the physician, e.g. when "
            "regenerating a summary. They may change wording/order/emphasis only; "
            "the backend rejects instructions that ask for clinical content the "
            "orders do not contain, and this prompt ignores any that slip through."
        ),
    )
    variant: ModelVariant = Field(
        "standard",
        description="'standard' = base model, 'fine_tuned' = the fine-tuned summarizer.",
        validation_alias=AliasChoices("variant", "modelVariant", "model_variant"),
    )


class GroupResult(BaseModel):
    """Result of summarizing ONE admission-day group."""
    group_id: str
    summary: Optional[str]
    orders: List[dict]         
    success: bool
    processing_time_seconds: float
    error: Optional[str]


class BatchSummaryResponse(BaseModel):
    batch_id: str
    total_groups: int
    successful: int
    failed: int
    results: List[GroupResult]


class EmbedRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    texts: List[str] = Field(
        ...,
        min_length=1,
        description="One or more texts to embed into vectors.",
        validation_alias=AliasChoices("texts", "input"),
    )


class EmbedResponse(BaseModel):
    model: str
    dimension: int
    embeddings: List[List[float]]
    elapsed_seconds: float

# ------------------ Core Summarization Function --------------------------
def _format_references(references):
    """Render RAG references (list of dicts) as a prompt guidance block."""
    if not references:
        return ""
    lines = [
        'REFERENCE EXAMPLES — prior APPROVED "Course in the Ward" summaries of similar physician orders.',
        "Use them ONLY as style/format/terminology guidance (past tense + passive voice, paragraph structure, clinical wording).",
        "NEVER copy their clinical content, medications, diagnoses, or details into the summary you write.",
        "",
    ]
    for i, ref in enumerate(references, start=1):
        sim = ref.get("similarity")
        sim_txt = f" (similarity {sim:.2f})" if isinstance(sim, (int, float)) else ""
        lines.append(f"Example {i}{sim_txt}:")
        source_orders = ref.get("sourceOrders") or ref.get("source_orders") or []
        if source_orders:
            lines.append("  SOURCE ORDERS:")
            lines.extend(f"    - {so}" for so in source_orders)
        summary = (
            ref.get("approvedSummary")
            or ref.get("approved_summary")
            or ref.get("summary")
        )
        lines.append("  APPROVED SUMMARY:")
        lines.append(f"    {summary}")
        lines.append("")
    return "\n".join(lines).strip()


def build_prompt(
    doctor_orders: str,
    group_label: Optional[str] = None,
    references: Optional[List[dict]] = None,
    instructions: Optional[str] = None,
) -> str:
    """
    The summarization prompt. Shared with fine_tuning_data/build_dataset.py so
    fine-tuning examples see exactly the prompt the service sends.
    Listed abbreviations are spelled out in code first (abbreviations.csv);
    the model only handles the ones not on the list, marked for review.
    """
    doctor_orders, unlisted = expand_abbreviations(doctor_orders)
    if unlisted:
        print(f"Abbreviations not on the list: {', '.join(unlisted)}")
    abbreviations_rule = (
        "8. ABBREVIATIONS: Abbreviations on the hospital's list are already spelled out in the orders; keep that wording. "
        f"These words in the orders are not on the list: {', '.join(unlisted)}. "
        "For each one that is an abbreviation whose meaning in these orders you are sure of, write the meaning followed by "
        "the abbreviation and the word check in brackets, e.g. \"external ventricular drain (EVD, check)\". "
        "Keep it exactly as written if you are not sure, or if it is a drug or brand name or a service name (e.g. IM-IDS). "
        "Names, initials and signatures are not abbreviations: leave them out (rule 3).\n"
        if unlisted
        else ""
    )

    context_block = (
        f"ORDERS BELONG TO: {group_label} (these orders were written on the same "
        "day of the same admission and must be summarized together).\n\n"
        if group_label
        else ""
    )

    references_block = _format_references(references)
    references_rules = (
        "7. REFERENCES: When reference examples are present, match their tone, "
        "structure, and terminology, but summarize ONLY the CURRENT orders below. "
        "Do not copy any clinical detail from the references and do not mention them.\n"
        if references_block
        else ""
    )

    instructions = (instructions or "").strip()
    instructions_block = (
        "ADDITIONAL INSTRUCTIONS FROM THE PHYSICIAN (FORMATTING ONLY):\n"
        "They may change only HOW the orders are written: wording, sentence order, "
        "grouping, emphasis, length. They may also ask for a detail the CURRENT "
        "DOCTOR'S ORDERS below already contain (e.g. name the dose that was ordered).\n"
        "They may NEVER add clinical content: no new order, medication, drug, dose, "
        "route, frequency, diagnosis, result, finding, or outcome that is not written "
        "in the CURRENT DOCTOR'S ORDERS, and nothing may be removed or contradicted.\n"
        "If an instruction asks for anything the orders do not contain (for example "
        "\"add 10 mg Biogesic\"), IGNORE that part completely and summarize only the "
        "orders. Never invent content to satisfy an instruction.\n"
        f"{instructions}\n\n"
        if instructions
        else ""
    )

    return f"""
You are an expert clinical documentation specialist familiar with Philippine healthcare standards. Your task is to process raw doctor's orders and summarize them for the "Course in the Ward" section of PhilHealth CF4.

RULES (FOLLOW THESE STRICTLY):
1. TENSE & VOICE (MANDATORY): Every sentence MUST be in past tense and passive voice. Change verbs: "start" -> "was started", "administer" -> "was administered", "obtain" -> "was obtained", "refer" -> "was referred", "consult" -> "was consulted". Do NOT use present tense ("is given", "are ordered") or imperative mood.
2. COMPLETENESS (MOST IMPORTANT): Include every clinically relevant detail from the orders: medications (dose, route, frequency), diagnostics, fluids, diet, oxygen and ventilator settings, labs, procedures, referrals, held or discontinued items, PRN conditions, monitoring, consult criteria. Orders continued from previous days are details too: name each with its dose once, in one sentence (e.g. "Drug A 500 mg intravenously every 8 hours and Drug B 10 mg 1 tablet once a day were continued."), never just "medications were continued". Mention supplies and materials only when truly essential (e.g. a blood product or device used on the patient); otherwise just name the procedure they are for.
3. NO NAMES: Omit every physician and staff name, including signatures, initials, and names after slashes at the end of an order (e.g. "Dr. Cruz/ Santos/ JRL"); refer to the service instead (e.g. "IM-IDS", "Neurology", "Anesthesia", "the attending physician").
4. PLAIN LANGUAGE: Write a short, professional account of the patient's day that someone outside medicine can follow, in connected sentences linked with words like "while", "then" and "later". Name the problem when the orders state it (e.g. "For hypertension, ... was given."). A drug's reason is the "#" heading it is listed under: open that heading's items with the problem in plain words, then give one item per sentence ("#Hyperkalemia > calcium gluconate ... > salbutamol ..." -> "For high potassium (hyperkalemia), three treatments were started. Calcium gluconate ... was given. Salbutamol ... was given."). Group only within one order and keep the orders in the sequence they were written: a later order on the same problem stays in its place ("On Nephrology's advice, salbutamol was changed to ..."). The bracket after a drug only says what the drug is, never why it was given. The orders already give plain wording with the medical name or a short explanation in brackets, e.g. "plain normal saline (a salt-water solution)", "potassium chloride (a potassium supplement)": use it the first time the item appears, and after that only the short name ("the saline", "potassium chloride"). Never explain a term in your own words. Write frequencies in words ("twice a day", "every 8 hours", "as needed") and keep every dose, amount and rate. No filler, never mention an unchanged item twice, and keep each sentence under about 35 words. Do not use bullet points or numbered lists.
5. CHRONOLOGICAL ORDER & NO REPEATS: The orders are numbered in the order they were written. Describe them in that sequence and do not add times or timestamps. Mention each medication, fluid, test or setting once; mention it again only where a later order changes it (new dose, rate, frequency or route; held; stopped; "x more doses"; "1 more cycle") and describe the change there (e.g. "Totilac was increased to 50 cc/hr, then decreased to 40 cc/hr."). "Continue X" at the same dose, or a medication list written out again unchanged, is not a change: leave it out. Exception: after a surgery, the post-op orders restart the medications they list; mention those once after the surgery.
6. NO ADDITIONS: Do not add diagnoses, reasons, outcomes, or context not present in the orders: name a problem or a reason for a treatment only when the orders state it (never "For hypokalemia" unless the orders say hypokalemia). Copy drug names exactly as written; never add or substitute a generic or brand name. Keep every item in the category the orders gave it: food, snacks, diet, fluids given as nourishment, and supplies are described as what they are and must NEVER be recast as a medication, drug, treatment or order ("cupcakes were given" is not "cupcakes were given as medication"). The physician's additional instructions can change how the orders are worded, never what they say: nothing may appear in the summary unless CURRENT DOCTOR'S ORDERS below contain it.
7. ORDERS ONLY: Leave out text that is not an order: risk scores (e.g. RCRI, ARISCAT), counselling or consent notes, equipment checks, brand-substitution notes ("use Prosec for omeprazole"), "follow up" reminders and "refer accordingly". Keep monitoring and watch-for orders. When an order follows from a result written with it, state the result ("Potassium was 3.2, and ...") without calling it high, low, better or worse. Never call a one-time dose "continued"; use "was given".
{abbreviations_rule}{references_rules}
{context_block}{references_block}
{instructions_block}
CURRENT DOCTOR'S ORDERS:
{doctor_orders}

FINAL REMINDER: Output ONLY the summary paragraph. No extra text, no greetings, no bullet points. Do not mention or echo the reference examples.
"""


def generate_summary(
    doctor_orders: str,
    temperature: float = 0.1,
    group_label: Optional[str] = None,
    references: Optional[List[dict]] = None,
    instructions: Optional[str] = None,
    model: str = MODEL,
):
    """
    Calls Ollama (`model`, the base model by default) to generate a summary of the doctor's orders.
    `group_label`, when provided, tells the model which day/admission group the
    orders belong to (e.g. "Day 1 of Admission #..."). `references`, when
    provided, adds retrieved RAG examples (prior APPROVED summaries of similar
    orders) used only as style guidance. The output paragraph format is unchanged.
    Returns (summary_text, elapsed_seconds, None), or (None, elapsed, reason)
    on error, where `reason` says what went wrong in plain words.
    """
    user_content = build_prompt(doctor_orders, group_label, references, instructions)
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": user_content}],
        "stream": False,
        "think": False,
        "options": {"temperature": temperature, "num_ctx": NUM_CTX}
    }

    start_time = time.time()
    try:
        response = requests.post(OLLAMA_CHAT_URL, json=payload, timeout=OLLAMA_TIMEOUT)
    except requests.exceptions.ConnectionError as e:
        print(f"Request error: {e}")
        return None, time.time() - start_time, (
            f"Cannot reach Ollama at {OLLAMA_CHAT_URL}. Make sure Ollama is running."
        )
    except requests.exceptions.Timeout:
        return None, time.time() - start_time, f"Ollama did not respond within {OLLAMA_TIMEOUT} seconds."
    except requests.exceptions.RequestException as e:
        print(f"Request error: {e}")
        return None, time.time() - start_time, f"Request to Ollama failed: {e}"

    elapsed = time.time() - start_time

    if response.status_code != 200:
        print(f"Ollama error (status {response.status_code}): {response.text}")
        try:
            detail = response.json().get("error") or response.text
        except ValueError:
            detail = response.text
        # e.g. 404 "model 'qwen3.5:4b' not found" when the model isn't pulled.
        return None, elapsed, f"Ollama returned HTTP {response.status_code}: {detail.strip()}"

    data = response.json()
    summary = data.get("message", {}).get("content", "").strip()
    if not summary:
        return None, elapsed, f"Model '{model}' returned an empty summary."
    return summary, elapsed, None

# ------------------ Grouping Helpers --------------------------------------
def _parse_iso_date(value: Optional[str]):
    """
    Best-effort parse of an ISO 8601 date/datetime string into a `date`.
    Returns None when the value is missing or unparseable.
    """
    if not value:
        return None
    text = str(value).strip()
    if len(text) >= 10 and text[4] == "-" and text[7] == "-":
        try:
            return date.fromisoformat(text[:10])  
        except ValueError:
            pass
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).date()
    except ValueError:
        return None


def _day_number(order_date: date, admission_date: Optional[date]) -> Optional[int]:
    """
    Ordinal day of the admission for `order_date`:
        (order_date - admission_date).days + 1
    Returns None when the admission date is unknown or the order precedes it
    (the caller then falls back to a sequential index of distinct order dates).
    """
    if admission_date is None:
        return None
    day = (order_date - admission_date).days + 1
    return day if day >= 1 else None


def _day_label(admission_id: str, order_date: date, admission_date: Optional[date]) -> str:
    """
    Human-readable label for one admission-day group, e.g.
    "Day 2 of Admission #<id> (2025-06-01)".
    Falls back to a plain admission + date label when no admission date is known.
    """
    if admission_date is not None:
        day_number = (order_date - admission_date).days + 1
        if day_number >= 1:
            return f"Day {day_number} of Admission #{admission_id} ({order_date.isoformat()})"
    return f"Admission #{admission_id} - orders of {order_date.isoformat()}"


def _build_group_id(admission_id: str, day_number: Optional[int]) -> str:
    """Stable id of one admission-day group, e.g. '<admissionId>-day-1'."""
    if day_number is None:
        return f"{admission_id}-no-date"
    return f"{admission_id}-day-{day_number}"


def group_admission_orders(admission: AdmissionItem):
    """
    Split ONE admission's orders into per-day groups by calendar day of
    `date_created` (reference: Prisma PhysicianOrder.dateCreated).

    Day number:
      - ordinal since PatientAdmission.admissionDate ("day 1", "day 2", ...) when
        admissionDate is known and the order is not before it; otherwise
      - a 1-based sequential index across the admission's distinct order dates.

    Returns a list of tuples: (day_number, date_iso, member_orders) ordered
    chronologically; orders without a usable date form a trailing group with
    day_number None.
    """
    buckets = {}  # plain dict preserves insertion order
    for item in admission.orders:
        parsed = _parse_iso_date(item.date_created)
        buckets.setdefault(parsed if parsed else "__no_date__", []).append(item)

    dated_keys = sorted((key for key in buckets if key != "__no_date__"))
    admission_date = _parse_iso_date(admission.admissionDate)

    groups = []
    sequential = 0
    for key in dated_keys:
        members = buckets[key]
        ordinal = _day_number(key, admission_date) if admission_date else None
        if ordinal is None:
            sequential += 1
            ordinal = sequential
        groups.append((ordinal, key.isoformat(), members))

    no_date_members = buckets.get("__no_date__", [])
    if no_date_members:
        groups.append((None, None, no_date_members))

    return groups

# ------------------ Batch Endpoint ---------------------------------------
@app.post("/generate-summary/batch", response_model=BatchSummaryResponse)
async def generate_summary_batch(req: BatchSummaryRequest):
    """
    Summarize doctor's orders grouped PER ADMISSION and PER DAY of that
    admission.

    Request shape (camelCase keys, snake_case aliases also accepted):
      { temperature, admissions: [
          { admissionId, admissionDate?, orders: [{ id, text, dateCreated? }] }
        ] }

    Every order of an admission written on the same calendar day is combined
    into a single summarization call ("Day N of Admission #..."). Each
    (admission, day) group yields ONE result carrying:
      group_id = '<admissionId>-day-<N>'
    plus the summary, an echo of the group's member orders, and per-group
    counts (total_groups / successful / failed).

    An empty request (no admissions, or admissions without orders) is rejected
    with HTTP 400.
    """
    total_orders = sum(len(a.orders) for a in req.admissions)
    if not req.admissions or total_orders == 0:
        raise HTTPException(
            status_code=400,
            detail="Provide at least one admission with at least one order",
        )

    batch_id = str(uuid.uuid4())
    results: List[GroupResult] = []

    for admission in req.admissions:
        admission_date = _parse_iso_date(admission.admissionDate)

        for day_number, date_iso, members in group_admission_orders(admission):
            if len(members) == 1:
                group_text = members[0].text
            else:
                group_text = "\n".join(
                    f"{index}. {member.text}" for index, member in enumerate(members, start=1)
                )

            order_date = _parse_iso_date(members[0].date_created)
            if order_date is None:
                label = f"Admission #{admission.admissionId}"
            else:
                label = _day_label(admission.admissionId, order_date, admission_date)

            summary, elapsed, error = generate_summary(
                group_text,
                req.temperature,
                group_label=label,
                references=[r.model_dump(exclude_none=True) for r in req.references],
                instructions=req.instructions,
                model=resolve_model(req.variant),
            )

            results.append(GroupResult(
                group_id=_build_group_id(admission.admissionId, day_number),
                summary=summary,
                orders=[
                    {"id": member.id, "text": member.text, "dateCreated": member.date_created}
                    for member in members
                ],
                success=summary is not None,
                processing_time_seconds=round(elapsed, 2),
                error=error,
            ))

    return BatchSummaryResponse(
        batch_id=batch_id,
        total_groups=len(results),
        successful=sum(1 for r in results if r.success),
        failed=sum(1 for r in results if not r.success),
        results=results,
    )

# ------------------ Embeddings Endpoint ---------------------------------
@app.post("/embed", response_model=EmbedResponse)
async def embed_endpoint(req: EmbedRequest):
    """
    Embed one or more texts with the LOCAL sentence-transformers model
    (qwen3-embedding-0.6b, 1024-dim) exposed by `ollama_embeddings.py`.

    Body: { "texts": ["...", ...] }
    Returns: { model, dimension, embeddings: [[...]], elapsed_seconds }
    """
    if not req.texts:
        raise HTTPException(status_code=400, detail="texts must not be empty")

    start_time = time.time()
    try:
        from ollama_embeddings import EMBED_MODEL_NAME, embed_texts
    except Exception as e:  # pragma: no cover - module import failure
        raise HTTPException(status_code=503, detail=f"Embedding module unavailable: {e}")

    try:
        vectors = embed_texts(req.texts)
    except Exception as e:
        raise HTTPException(
            status_code=503,
            detail=f"Embedding model failed to load or encode: {e}",
        )

    elapsed = time.time() - start_time
    return EmbedResponse(
        model=EMBED_MODEL_NAME,
        dimension=int(vectors.shape[1]),
        embeddings=vectors.tolist(),
        elapsed_seconds=round(elapsed, 3),
    )

# ------------------ Health Check -----------------------------------------
@app.get("/health")
async def health_check():
    embedding_model = "not_configured"
    try:
        from ollama_embeddings import EMBED_MODEL_NAME

        embedding_model = EMBED_MODEL_NAME
    except Exception:  # pragma: no cover - optional dependency
        pass
    installed = sorted(_ollama_model_names())
    return {
        "status": "ok",
        "model": MODEL,
        "fine_tuned_model": FINE_TUNED_MODEL,
        "fine_tuned_available": bool(
            FINE_TUNED_MODEL in installed
            or FINE_TUNED_MODEL.split(":", 1)[0] in installed
        ),
        "resolved_fine_tuned_model": resolve_model("fine_tuned"),
        "embedding_model": embedding_model,
        "installed_models": installed,
    }

# ------------------ (Optional) Run directly ------------------------------
if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
