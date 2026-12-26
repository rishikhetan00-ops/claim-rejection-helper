"""The steps behind one answer.

1. read_letter      AI reads the letter and pulls out the facts.
2. find_wording     Find the public policy wording PDF (known list first, then web search).
3. load_pdf         Download the PDF and keep its text page by page.
4. date_checks      Plain Python works out the deciding dates (rules.py).
5. decide           AI reads the policy text and gives the verdict, proof, steps and message.
6. check_quotes     Plain Python confirms every quoted clause really is in the PDF,
                    and takes the page number from the PDF itself.
"""

import io
import json
import os
import re
import time
from functools import lru_cache
from urllib.parse import urlparse

import requests
from google import genai
from google.genai import types
from pypdf import PdfReader

from rules import IRDAI_RULES, date_checks, fmt, parse_date

HERE = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(HERE, "plans.json"), encoding="utf-8") as f:
    PLANS = json.load(f)

FALLBACK_MODELS = ["gemini-3.6-flash", "gemini-3.5-flash-lite", "gemini-2.5-flash"]
BROWSER_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/131.0 Safari/537.36",
    "Accept": "application/pdf,*/*",
}
CATEGORIES = [
    "non_disclosure",          # insurer says a condition was hidden in the proposal form
    "pre_existing_waiting",    # PED waiting period not over
    "specific_waiting",        # listed illness or surgery waiting period not over
    "initial_waiting",         # first 30 days
    "permanent_exclusion",     # treatment never covered (cosmetic, etc.)
    "not_hospitalisation",     # could have been treated without admission, OPD, etc.
    "documents",               # papers missing
    "policy_not_active",       # lapsed, grace period, not yet started
    "other",
]


# ---------------------------------------------------------------- AI helpers

class Brain:
    """A thin wrapper around Gemini so every step asks for JSON the same way."""

    def __init__(self, api_key, model=None):
        # Two minutes per call at most, so the customer is never left waiting on a stuck request.
        self.client = genai.Client(api_key=api_key, http_options=types.HttpOptions(timeout=120_000))
        first = model or "gemini-3.6-flash"
        self.models = [first] + [m for m in FALLBACK_MODELS if m != first]

    def ask_json(self, prompt, parts=None, read_urls=False):
        """Ask for a JSON answer. read_urls=True lets Gemini open the web links named in the prompt."""
        contents = list(parts or []) + [prompt]
        if read_urls:
            # Gemini can't combine its link reader with strict JSON mode, so we ask for JSON in words.
            config = types.GenerateContentConfig(temperature=0, tools=[types.Tool(url_context=types.UrlContext())])
        else:
            config = types.GenerateContentConfig(temperature=0, response_mime_type="application/json")
        last_error, errors = None, []
        for model in self.models:
            for attempt in range(2):
                try:
                    reply = self.client.models.generate_content(model=model, contents=contents, config=config)
                    return json.loads(clean_json(reply.text))
                except Exception as err:
                    last_error = err
                    errors.append(err)
                    text = str(err)
                    if "API key" in text or "API_KEY" in text or "PERMISSION_DENIED" in text:
                        raise RuntimeError("The AI key was refused. Check GEMINI_API_KEY in the app's secrets.")
                    if attempt == 0 and any(c in text for c in ("429", "503", "RESOURCE_EXHAUSTED", "UNAVAILABLE")):
                        time.sleep(15)  # busy or rate limited: wait a moment and try the same model once more
                        continue
                    break  # model missing or a bad answer: try the next model
        if any(c in str(e) for e in errors for c in ("429", "RESOURCE_EXHAUSTED")):
            raise RuntimeError("The free AI service is busy or has hit its limit for the moment. Please try again in a minute")
        raise RuntimeError(f"The AI service didn't answer: {errors[0] if errors else last_error}")


def clean_json(text):
    """Pull the JSON object out of a reply, even if it came with a sentence or a code fence around it."""
    text = (text or "").strip()
    text = re.sub(r"^```(?:json)?|```$", "", text, flags=re.MULTILINE).strip()
    if not text.startswith("{") and "{" in text:
        text = text[text.index("{"): text.rindex("}") + 1]
    return text


# ---------------------------------------------------------------- 1. read the letter

LETTER_PROMPT = """You help people in India understand a rejected health insurance claim.
Read the rejection letter above and return JSON with exactly these keys. Use null when the letter doesn't say. Never guess a date.

{
 "customer_name": string|null,
 "letter_insurer": string|null,            // the company that wrote the letter
 "plan_name": string|null,                 // the health plan, e.g. "Optima Secure"
 "plan_insurer": string|null,              // the company that sells that plan, if named or obvious from the plan name
 "policy_uin": string|null,
 "claim_number": string|null,
 "policy_number": string|null,
 "letter_date": "YYYY-MM-DD"|null,
 "sum_insured": string|null,
 "sum_insured_increased": true|false|null, // true if the letter says the sum insured went up after the first policy, false if it says it is unchanged
 "first_policy_start": "YYYY-MM-DD"|null,  // start of the FIRST policy, not the current one
 "renewed_without_break": true|false|null,
 "prior_continuous_cover_months": integer|null, // earlier continuous cover with another insurer; 0 if the letter says there was none
 "current_period_start": "YYYY-MM-DD"|null,
 "current_period_end": "YYYY-MM-DD"|null,
 "admission_date": "YYYY-MM-DD"|null,
 "discharge_date": "YYYY-MM-DD"|null,
 "diagnosis": string|null,
 "treatment": string|null,
 "amount_claimed": string|null,
 "accident": true|false|null,
 "rejection_category": one of %s,
 "rejection_reason": string,               // the insurer's reason in one plain sentence
 "condition_blamed": string|null,          // the illness the insurer points to, e.g. "high blood pressure since 2018"
 "waiting_period_cited_months": integer|null,
 "diagnosed_before_policy": true|false|null, // true if the letter says the illness was diagnosed, treated or declared before the first policy started; false if it says it was first found after; null if it doesn't say
 "first_diagnosed": "YYYY-MM-DD"|null,      // when the illness was first diagnosed, if the letter says
 "fraud_alleged": true|false,              // true only if the letter itself says fraud
 "clause_cited": string|null,              // clause number the insurer quotes, if any
 "customer_points": [string],              // anything the customer already argued, as the letter reports it
 "missing_facts": [string]                 // facts not in the letter that could change the answer
}
""" % json.dumps(CATEGORIES)


def read_letter(brain, text=None, file_bytes=None, mime_type=None):
    parts = []
    if file_bytes:
        parts.append(types.Part.from_bytes(data=file_bytes, mime_type=mime_type or "application/pdf"))
    if text:
        parts.append("REJECTION LETTER:\n" + text)
    return brain.ask_json(LETTER_PROMPT, parts)


# ---------------------------------------------------------------- 2. find the policy wording

def simplify(name):
    return re.sub(r"[^a-z0-9.]+", " ", (name or "").lower()).strip()


def known_plan(plan_name):
    """Match the plan against plans.json. Longest matching name wins, so 'reassure 2.0' beats 'reassure'."""
    wanted = simplify(plan_name)
    best, best_len = None, 0
    for plan in PLANS["plans"]:
        for alias in plan["names"]:
            a = simplify(alias)
            if a and a in wanted and len(a) > best_len:
                best, best_len = plan, len(a)
    return best


def is_insurer_site(url):
    host = urlparse(url).netloc.lower()
    return any(d in host for d in PLANS["insurer_domains"])


def search_wording(plan_name, insurer):
    """Web search for the policy wording PDF. Insurer websites come first."""
    try:
        from ddgs import DDGS
    except ImportError:
        return []
    queries = [
        f"{insurer or ''} {plan_name} policy wording pdf",
        f"{plan_name} policy terms and conditions pdf",
        f"{plan_name} health insurance policy wordings UIN",
    ]
    found = []
    try:
        with DDGS() as ddgs:
            for q in queries:
                try:
                    for hit in ddgs.text(q.strip(), max_results=10, region="in-en"):
                        url = hit.get("href") or hit.get("url") or ""
                        if url.lower().split("?")[0].endswith(".pdf") and url not in [f["url"] for f in found]:
                            found.append({"url": url, "official": is_insurer_site(url)})
                except Exception:
                    continue
    except Exception:
        return []
    # Insurer's own site first. Skip brochures, prospectuses and claim forms.
    bad = ("brochure", "prospectus", "claim-form", "claim_form", "proposal")
    found = [f for f in found if not any(b in f["url"].lower() for b in bad)]
    found.sort(key=lambda f: (not f["official"], "wording" not in f["url"].lower()))
    return found[:6]


def find_wording(facts, user_url=None):
    """Links to try first: the customer's own link, then our known list. Returns (candidates, plan)."""
    plan = known_plan(facts.get("plan_name"))
    candidates = []
    if user_url:
        candidates.append({"url": user_url.strip(), "official": is_insurer_site(user_url), "from": "you"})
    if plan:
        candidates += [dict(w, **{"from": "known list"}) for w in plan["wording"]]
    return candidates, plan


# ---------------------------------------------------------------- 3. download the PDF

@lru_cache(maxsize=32)
def download(url):
    """Download once and remember it, so the second customer with the same plan gets an answer faster."""
    resp = requests.get(requests.utils.requote_uri(url), headers=BROWSER_HEADERS, timeout=30)
    resp.raise_for_status()
    return resp.content


def load_pdf(url=None, data=None):
    """Return a list of page texts. Page 1 is index 0."""
    if data is None:
        data = download(url)
    if b"%PDF" not in data[:1024]:
        raise ValueError("That link didn't give a PDF file.")
    reader = PdfReader(io.BytesIO(data))
    pages = [(page.extract_text() or "") for page in reader.pages]
    if sum(len(p) for p in pages) < 2000:
        raise ValueError("The PDF has almost no readable text (it may be a scanned image).")
    return pages


UIN_PATTERN = re.compile(r"\b[A-Z]{5,7}[A-Z0-9]{5,10}V\d{6}\b")


def uin_in(pages):
    """The product's UIN printed in the policy document, if any (e.g. HDFHLIP25041V062425)."""
    for page in pages[:5]:
        found = UIN_PATTERN.findall(page.replace(" ", ""))
        if found:
            return found[0]
    return None


def grievance_email(company):
    """The grievance email for the company that wrote the letter, from plans.json."""
    name = simplify(company)
    for g in PLANS.get("grievance", []):
        if any(m in name for m in g["match"]):
            return g
    return None


def looks_like_the_plan(pages, plan_name):
    """Quick check that the PDF is a policy wording for this plan, not a brochure for another one."""
    text = " ".join(pages[:6]).lower()
    words = [w for w in simplify(plan_name).split() if len(w) > 2]
    has_name = all(w in text for w in words) if words else True
    has_wording = any(k in text for k in ("exclusion", "waiting period", "definitions", "policy wording", "terms and conditions"))
    return has_name and has_wording and len(pages) >= 8


def get_policy(candidates, plan_name, uploaded=None):
    """Try each candidate until one opens and looks right. Returns (source, pages, tried)."""
    tried = []
    if uploaded:
        try:
            return {"url": None, "official": None, "from": "your upload"}, load_pdf(data=uploaded), tried
        except Exception as err:
            tried.append(f"Your uploaded policy file: {err}")
    for cand in candidates:
        try:
            pages = load_pdf(cand["url"])
            trusted = cand["from"] in ("you", "known list") and len(pages) >= 8
            if trusted or looks_like_the_plan(pages, plan_name):
                return cand, pages, tried
            tried.append(f"{cand['url']}: doesn't look like this plan's policy wording")
        except Exception as err:
            tried.append(f"{cand['url']}: {err}")
    return None, None, tried


# ---------------------------------------------------------------- 5. decide

DECIDE_PROMPT = """You are a careful claims helper for ordinary people in India. A wrong answer can cost a family lakhs of rupees or push them into a fight they can't win, so be exact and honest.

FACTS FROM THE REJECTION LETTER (JSON):
{facts}

DATES WORKED OUT BY THE CALCULATOR (trust these over your own maths):
{dates}

EXTRA DETAILS FROM THE CUSTOMER (may be empty):
{extra}

GENERAL RULES:
{rules}

NOTES ABOUT THIS PLAN FROM OUR KNOWN LIST (may be empty):
{plan_notes}

GRIEVANCE CONTACT FOR THE COMPANY THAT WROTE THE LETTER (may be empty):
{grievance}
{correction}

{policy}

TASK
Decide whether the rejection looks right under this policy wording and the general rules.
- "unfair": the policy wording or a rule clearly supports paying the claim on the facts given.
- "fair": the policy wording clearly supports the rejection on the facts given.
- "unclear": one missing fact decides it (for example the first policy date, an optional cover on the schedule, or what the proposal form asked). Say exactly which fact and what each answer would mean.
Never call a rejection unfair unless you can quote the clause that supports the customer. Never call it fair just because the insurer says so.
Look for clauses that help the customer as well as the one the insurer relies on (moratorium, portability, accident exceptions, optional covers that waive waiting periods, definitions).
Check the insurer's own numbers against the policy: is the waiting period in the letter the one the policy sets? Is the illness really in the list the insurer names? Does a complication fall under the pre-existing disease clause?
WAITING PERIODS: check both the pre-existing disease (PED) wait and the policy's list of specified illnesses and procedures (often Excl02), which has its own wait and applies even to an illness that started after the policy. Say which one the insurer relies on, whether this illness is on the specified list, and give both numbers below. Never say a waiting period was served or over unless the calculator line above says so. Months of cover below the waiting period means the wait was still running.
PRE-EXISTING DISEASE: an illness counts as pre-existing only if it fits the policy's own definition (usually diagnosed, or treated or advised by a doctor, within a set time before the first policy). If the insurer calls it pre-existing and the letter shows no diagnosis or treatment before the first policy, quote that definition and do not take the insurer's word for it. The verdict is then "unclear" unless the specified-illness wait settles it, with the deciding question being what evidence shows the illness existed before the policy. Tell the customer to ask the insurer for the records it relied on, and to collect the first-diagnosis report and a letter from the treating doctor saying when the illness was first found. Put that request for evidence in the message.
For non-disclosure, the insurer must also show the condition existed before the policy and was asked about. After the 60-month moratorium these don't matter, because the claim can't be contested at all unless fraud is established.
Only one verdict. If your reasons point both ways, choose "unclear".

QUOTES: copy each quote word for word from the policy text above, 15 to 60 words, one continuous passage from a single page. Do not join passages or fix spelling. Give the clause number as printed in the policy.

WRITING: plain English a 14-year-old can follow. Short sentences. No jargon without explaining it. Address the customer as "you". No em dashes.

MESSAGE: if the customer should write to the insurer, write the complete email so it can be sent as it is. No placeholders, no square brackets. Use only facts you have. Mention the claim number, the plan, the clause numbers and the dates. Polite and firm. Ask for the claim to be reviewed and paid, and ask for a written reply. Sign off with the customer's name from the letter or the extra details, and add the policy number, phone and email only if the extra details give them. If no name is known, end with "Yours sincerely," and nothing after it. Never sign as "Customer" or any other made-up name.
"to" is the grievance team of the company that wrote the letter. Use the grievance contact above if one is given. Otherwise give an email address only if it appears in the letter or the policy text for that same company, and if there is none write the team and company name and add "(the email address is in your policy document and on the insurer's website)". Never invent an address.
Never state as fact in the message anything the letter or the extra details don't give, such as when cover began; for "unclear", put such facts as "if" or ask the insurer to confirm them.
For "unclear", name in "why" or "next steps" every optional cover or clause in the plan notes or the policy that could change the answer (for example a cover that waives or shortens a waiting period).
For "unclear", write the message only if it is useful whichever way the missing fact turns out, for example asking the insurer to recheck the waiting period from the start of continuous cover and to state the date they used. If the verdict is "fair", set needs_message to false unless there is still something worth asking.

Return JSON only:
{{
 "verdict": "unfair"|"fair"|"unclear",
 "headline": string,                 // one sentence, e.g. "This rejection looks wrong. Your policy no longer lets the insurer reject claims for non-disclosure."
 "confidence": "high"|"medium"|"low",
 "why": [string],                    // 2 to 4 short points
 "waiting_months_in_policy": integer|null,  // the waiting period the insurer's ground relies on, as this policy sets it
 "ped_wait_months": integer|null,           // the pre-existing disease waiting period this policy sets
 "on_specific_list": true|false|null,       // is this illness or surgery on the policy's specified illness/procedure list?
 "specific_wait_months": integer|null,      // the wait for that list, only if the illness is on it
 "specific_list_item": string|null,         // where it is listed, e.g. "Excl02, gall bladder calculi"
 "clauses": [{{"clause": string, "title": string, "quote": string, "page": integer, "meaning": string}}],
 "deciding_question": string|null,   // only for "unclear": the one question, and what each answer means
 "next_steps": [string],             // in order, each starting with a verb
 "needs_message": true|false,
 "message": {{"to": string, "subject": string, "body": string}}|null,
 "cannot_check": [string]            // things the tool could not confirm; never list something the letter already states
}}
"""


KEY_WORDS = ["specified", "listed conditions", "moratorium", "pre-existing", "pre existing", "waiting period", "excl0", "exclusion",
             "portability", "disclosure", "misrepresentation", "definition", "grievance", "ombudsman",
             "complication", "optional cover", "accident"]


def policy_text(pages, facts, limit=300_000):
    """The policy text for the AI, page by page. Long documents keep the pages that matter most."""
    tagged = [f"[[PAGE {i + 1}]]\n{p}" for i, p in enumerate(pages)]
    if sum(len(t) for t in tagged) <= limit:
        return "\n".join(tagged)
    words = KEY_WORDS + [w for w in simplify(" ".join(str(facts.get(k) or "") for k in
                         ("diagnosis", "treatment", "condition_blamed", "clause_cited"))).split() if len(w) > 4]
    scored = sorted(range(len(pages)), key=lambda i: -sum(pages[i].lower().count(w) for w in words))
    keep, size = set(), 0
    for i in scored:
        if size + len(tagged[i]) > limit:
            continue
        keep.add(i)
        size += len(tagged[i])
    return "\n".join(tagged[i] for i in sorted(keep))


def decide(brain, facts, pages, dates, plan, extra, correction="", urls=None):
    """pages: the policy text. If the PDF couldn't be downloaded, pages is empty and urls lists links
    for Gemini to open itself. If there are no links either, the answer rests on the general rules only."""
    g = grievance_email(facts.get("letter_insurer") or "")
    if pages:
        policy = "THE POLICY WORDING, PAGE BY PAGE (each page starts with [[PAGE n]]):\n" + policy_text(pages, facts)
    elif urls:
        policy = ("THE POLICY WORDING: I couldn't download it myself. Open these links and read the policy wording there. "
                  "Use the page numbers printed in the document:\n" + "\n".join(urls))
    else:
        policy = ("THE POLICY WORDING: not available. Answer from the general rules only, return no clauses, "
                  "set confidence to low, and make the first next step: find the policy wording PDF (insurer website "
                  "or policy email) and add it to this tool to get a checked answer.")
    prompt = DECIDE_PROMPT.format(
        facts=json.dumps(facts, ensure_ascii=False, indent=1),
        dates="\n".join(dates["lines"]) or "No dates could be worked out.",
        extra=json.dumps(extra, ensure_ascii=False),
        rules=IRDAI_RULES,
        plan_notes=(plan or {}).get("notes", ""),
        grievance=f"{g['email']} (source: {g['source']})" if g else "",
        correction=f"\nCORRECTION FROM THE CHECKER, FIX THIS IN YOUR ANSWER:\n{correction}\n" if correction else "",
        policy=policy,
    )
    return brain.ask_json(prompt, read_urls=bool(urls) and not pages)


def policy_waits(facts, result):
    """The waiting periods to check, from the AI's reading of the policy, with the letter's number as a fallback."""
    waits = {}
    ped = result.get("ped_wait_months")
    spec = result.get("specific_wait_months") if result.get("on_specific_list") else None
    cited = result.get("waiting_months_in_policy") or facts.get("waiting_period_cited_months")
    category = facts.get("rejection_category")
    if category == "pre_existing_waiting":
        ped = ped or cited
    elif category == "specific_waiting":
        spec = spec or cited
    if category == "specific_waiting":
        ped = None  # the pre-existing wait isn't the insurer's ground here, so its date would only confuse
    for key, value in (("ped", ped), ("specific", spec)):
        try:
            if value:
                waits[key] = int(value)
        except (TypeError, ValueError):
            pass
    return waits


def rule_problems(facts, dates, result):
    """Plain-Python checks on the AI's verdict. Returns what is wrong, or an empty string."""
    problems = []
    category = facts.get("rejection_category")
    verdict = result.get("verdict")
    waits = dates.get("waits") or {}
    ped, spec = waits.get("ped"), waits.get("specific")
    accident = facts.get("accident") is True
    if (category in ("pre_existing_waiting", "specific_waiting", "initial_waiting", "non_disclosure")
            and not parse_date(facts.get("first_policy_start")) and verdict != "unclear"):
        problems.append("The letter doesn't give the first policy start date, and this kind of rejection turns on it. "
                        "The verdict must be \"unclear\", with the cut-off date from the calculator as the deciding question.")
    if (category == "non_disclosure" and dates.get("moratorium_done") and not facts.get("fraud_alleged")
            and facts.get("sum_insured_increased") is not True and verdict != "unfair"):
        problems.append("The calculator shows the 60-month moratorium was complete on the day of admission and the letter "
                        "alleges no fraud, so a rejection for non-disclosure looks unfair. Quote the moratorium clause.")
    if accident and category in ("pre_existing_waiting", "specific_waiting", "initial_waiting") and verdict == "fair":
        problems.append("The letter says the treatment was needed because of an accident. Waiting periods usually don't "
                        "apply to accidents, so check the accident exception before calling the rejection fair.")
    if category in ("pre_existing_waiting", "specific_waiting") and not accident:
        # A wait that applies whether or not the illness was pre-existing, and is still running, settles it.
        spec_running = spec is not None and spec["done"] is False
        if category == "specific_waiting" and spec_running and verdict == "unfair":
            problems.append(f"The calculator shows the {spec['months']}-month waiting period for listed illnesses was "
                            f"still running on the day of admission (it ends on {fmt(spec['ends'])}). "
                            "The rejection can't be called unfair on the dates.")
        if category == "pre_existing_waiting" and ped is not None and ped["done"] is False:
            if spec_running:
                if verdict == "unfair":
                    problems.append(f"The {spec['months']}-month wait for listed illnesses was still running, and it applies "
                                    "even if the illness began after the policy. The rejection can't be called unfair.")
            elif facts.get("diagnosed_before_policy") is True:
                if verdict == "unfair":
                    problems.append(f"The calculator shows the {ped['months']}-month pre-existing disease wait was still "
                                    f"running on the day of admission (it ends on {fmt(ped['ends'])}), and the letter says "
                                    "the illness was known before the policy. Never say the wait was served.")
            elif verdict != "unclear":
                problems.append(f"The calculator shows the {ped['months']}-month pre-existing disease wait was still running "
                                f"(it ends on {fmt(ped['ends'])}), so the wait was not served. But the letter shows no "
                                "diagnosis or treatment before the policy started, so whether the illness was pre-existing "
                                "at all decides it. The verdict must be \"unclear\": ask what evidence shows it existed "
                                "before the policy, quote the policy's definition of pre-existing disease, and make the "
                                "message ask the insurer for that evidence.")
        relevant = [w for w in (ped if category == "pre_existing_waiting" else None, spec) if w]
        if relevant and all(w["done"] is True for w in relevant) and verdict == "fair":
            problems.append("The calculator shows every waiting period that applies was already over on the day of "
                            "admission, so the rejection can't be fair on that ground.")
    return " ".join(problems)


def make_safe(result, facts, dates, problems):
    """The AI broke a date rule twice. Don't show a verdict that contradicts the calculator."""
    result["verdict"] = "unclear"
    result["confidence"] = "low"
    result["headline"] = ("I can't give a safe verdict on this one, because the dates and my reading of the policy "
                          "disagree. Check the points below with the insurer before you decide.")
    result["why"] = [problems] + [w for w in result.get("why") or [] if not re.search(
        r"\b(served|already over|completed the|wait(ing period)? (was|is|has) (over|ended|finished))\b", w, re.I)]
    result["needs_message"], result["message"] = False, None
    result.setdefault("next_steps", []).insert(
        0, "Write to the insurer's grievance team and ask which clause and which dates they used to reject the claim.")
    return result


def apply_caps(result, facts):
    """Confidence rules the AI can't overrule."""
    order = ["low", "medium", "high"]
    cap = "high"
    if result.get("verdict") == "unclear":
        cap = "medium"
    if facts.get("rejection_category") in ("pre_existing_waiting", "non_disclosure") \
            and facts.get("diagnosed_before_policy") is not True and not (
                facts.get("rejection_category") == "non_disclosure" and result.get("verdict") == "unfair"):
        cap = "medium"   # the outcome rests on medical records the letter doesn't show
    if order.index(result.get("confidence") or "low") > order.index(cap):
        result["confidence"] = cap
    m = result.get("message") or {}
    if m.get("body"):
        m["body"] = re.sub(r"\n\s*(the )?customer\s*$", "", m["body"].rstrip(), flags=re.I)
    return result


# ---------------------------------------------------------------- 6. check the quotes

def squash(text):
    return re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()


def find_quote(quote, pages):
    """Return (page_number, score). Score 1.0 means an exact match after ignoring spacing and punctuation."""
    q = squash(quote)
    if not q:
        return None, 0.0
    best_page, best_score = None, 0.0
    for i, page in enumerate(pages):
        p = squash(page)
        if q in p:
            return i + 1, 1.0
        # PDFs often break words or lines oddly. Compare 6-word pieces instead.
        words = q.split()
        pieces = [" ".join(words[k:k + 6]) for k in range(0, max(len(words) - 5, 1), 3)]
        hits = sum(1 for piece in pieces if piece in p)
        score = hits / len(pieces) if pieces else 0
        if score > best_score:
            best_page, best_score = i + 1, score
    return best_page, best_score


def add_wait_options(result, facts, dates, plan):
    """Optional covers can waive or shorten a waiting period. Make sure the customer is told to check for them."""
    category = facts.get("rejection_category")
    key = {"pre_existing_waiting": "ped", "specific_waiting": "specific"}.get(category)
    if not key or facts.get("accident") is True:
        return result
    wait = (dates.get("waits") or {}).get(key)
    if wait and wait.get("done") is True:
        return result   # the wait is already over, so an option can't change the answer
    said = " ".join([result.get("deciding_question") or ""] + list(result.get("why") or []) +
                    list(result.get("next_steps") or [])).lower()
    if plan and "wait_options" in (plan or {}):
        options = [o for o in plan["wait_options"] if o.get("affects") in (key, "both")]
        missing = [o for o in options if o["clause"].lower() not in said]
        if missing:
            names = "; ".join(o["text"] for o in missing)
            result.setdefault("next_steps", []).insert(
                1 if result.get("next_steps") else 0,
                f"Check your policy schedule for {names}. If you have it, the waiting period behind this rejection "
                "may be waived or shorter, and the rejection may be wrong.")
    elif "optional" not in said and "add-on" not in said:
        result.setdefault("next_steps", []).insert(
            1 if result.get("next_steps") else 0,
            "Check your policy schedule for any optional cover you bought that waives or shortens waiting periods. "
            "If you have one, the waiting period behind this rejection may be shorter, and the rejection may be wrong.")
    return result


def drop_known(result, facts):
    """Take out 'couldn't check' lines about things the letter already answers."""
    known = []
    if facts.get("prior_continuous_cover_months") == 0:
        known += ["prior", "previous", "earlier insur", "another insurer", "ported", "portab"]
    if facts.get("sum_insured_increased") is False:
        known += ["sum insured"]
    if known:
        result["cannot_check"] = [x for x in result.get("cannot_check") or []
                                  if not any(k in x.lower() for k in known)]
    if facts.get("prior_continuous_cover_months") == 0:
        # The letter says there was no earlier insurance, so don't suggest porting it.
        result["next_steps"] = [x for x in result.get("next_steps") or []
                                if not re.search(r"\b(port|ported|porting|portability|older (health )?insurance|previous polic|earlier polic)", x, re.I)]
    return result


def check_quotes(result, pages):
    """Keep only quotes that really are in the PDF, with the page number taken from the PDF."""
    if not pages:
        # The AI read the document through a link, so the words can't be checked here. Say so plainly.
        for c in result.get("clauses") or []:
            c["verified"] = False
        if result.get("confidence") == "high":
            result["confidence"] = "medium"
        result.setdefault("cannot_check", []).append(
            "I couldn't download the policy document myself, so the quotes above come from the AI reading it "
            "through the link. Check them against the page before you rely on them.")
        return result
    kept, dropped = [], 0
    for c in result.get("clauses") or []:
        page, score = find_quote(c.get("quote", ""), pages)
        if score >= 0.8:
            c["page"], c["verified"] = page, True
            kept.append(c)
        else:
            dropped += 1
    result["clauses"] = kept
    if dropped:
        result.setdefault("cannot_check", []).append(
            f"I left out {dropped} quote(s) because I couldn't find those exact words in the policy document.")
    if not kept:
        result["confidence"] = "low"
        result.setdefault("cannot_check", []).append(
            "No quote could be matched to the policy document, so read the relevant clause yourself before acting.")
    return result


# ---------------------------------------------------------------- the whole run

def run(api_key, model, letter_text=None, letter_file=None, letter_mime=None,
        extra=None, policy_url=None, policy_file=None, progress=lambda msg: None):
    started = time.time()
    extra = {k: v for k, v in (extra or {}).items() if v}
    brain = Brain(api_key, model)

    progress("Reading your letter")
    facts = read_letter(brain, letter_text, letter_file, letter_mime)
    if extra.get("first_policy_start"):
        facts["first_policy_start"] = extra["first_policy_start"]
    if extra.get("customer_name") and not facts.get("customer_name"):
        facts["customer_name"] = extra["customer_name"]
    letter = (letter_text or "").lower()
    if re.search(r"sum insured[^\n]{0,40}unchanged", letter):
        facts["sum_insured_increased"] = False
    if re.search(r"(insurance|cover) before this[\s\S]{0,30}\bnone\b", letter):
        facts["prior_continuous_cover_months"] = 0

    progress(f"Finding the policy wording for {facts.get('plan_name') or 'your plan'}")
    candidates, plan = find_wording(facts, policy_url)
    source, pages, tried = get_policy(candidates, facts.get("plan_name") or "", policy_file)
    if not pages:
        # Not in our list, or the known link didn't open (sites move files). Search the web.
        found = [dict(w, **{"from": "web search"})
                 for w in search_wording(facts.get("plan_name") or "", facts.get("plan_insurer"))]
        source, pages, more = get_policy(found, facts.get("plan_name") or "")
        tried += more
    urls = []
    if not pages:
        # Some insurer sites refuse downloads from cloud servers. Let Gemini open the links itself instead.
        urls = [c["url"] for c in candidates][:3]
        if not urls:
            urls = [w["url"] for w in search_wording(facts.get("plan_name") or "", facts.get("plan_insurer"))][:3]
        pages = []
        source = {"url": urls[0], "official": is_insurer_site(urls[0]), "from": "read by the AI through the link"} if urls else None
        progress("I couldn't download the policy, so the AI is reading it through the link" if urls
                 else "I couldn't find the policy wording, so this answer uses the general rules only")

    progress("Reading the policy and checking the dates")
    waiting = facts.get("waiting_period_cited_months")
    dates = date_checks(facts, waiting)
    result = decide(brain, facts, pages, dates, plan, extra, urls=urls)

    # Redo the dates with the waiting periods the policy itself sets (PED and the specified-illness list).
    waits = policy_waits(facts, result)
    if waits:
        dates = date_checks(facts, waiting, waits)

    # Plain-Python checks. If the AI's verdict breaks one, it gets one chance to fix its whole answer.
    problems = rule_problems(facts, dates, result)
    if problems:
        progress("Double-checking the verdict against the dates")
        result = decide(brain, facts, pages, dates, plan, extra, correction=problems, urls=urls)
        waits = policy_waits(facts, result) or waits
        if waits:
            dates = date_checks(facts, waiting, waits)
        still = rule_problems(facts, dates, result)
        if still:
            result = make_safe(result, facts, dates, still)
    result = apply_caps(result, facts)

    # Is the public document the same version as the customer's policy?
    doc_uin, letter_uin = uin_in(pages) if pages else None, (facts.get("policy_uin") or "").replace(" ", "")
    if doc_uin and letter_uin and doc_uin != letter_uin:
        result.setdefault("cannot_check", []).append(
            f"Your letter shows product code {letter_uin}, but the public policy document is {doc_uin}. "
            "The clause numbers or wording in your own version may differ slightly.")

    progress("Checking every quote against the policy document")
    result = drop_known(result, facts)
    result = add_wait_options(result, facts, dates, plan)
    result = check_quotes(result, pages)
    if not source:
        result.setdefault("cannot_check", []).insert(0,
            "I couldn't find or open this plan's policy wording, so this answer rests on the general IRDAI rules only. "
            "Add a link to the policy wording PDF, or upload it, and check again for a checked answer.")
    result.update({"facts": facts, "dates": dates, "source": source, "plan": plan, "doc_uin": doc_uin,
                   "page_count": len(pages), "tried": tried, "seconds": round(time.time() - started)})
    return result


# ---------------------------------------------------------------- one answer as text

VERDICT_LABEL = {
    "unfair": "Looks unfair: you have a good case to challenge it",
    "fair": "Looks fair: a challenge is unlikely to succeed",
    "unclear": "Can't tell yet: one detail decides it",
}


def page_link(url, page):
    """Link straight to a page of the PDF. Brackets and spaces are encoded so Markdown links don't break."""
    if not url:
        return ""
    safe = url.replace(" ", "%20").replace("(", "%28").replace(")", "%29")
    return f"{safe}#page={page}" if page else safe


def as_markdown(r):
    """The full answer as Markdown. The screen and the download use this same text."""
    f = r["facts"]
    lines = [f"## {VERDICT_LABEL.get(r.get('verdict'), r.get('verdict'))}",
             "", f"**{r.get('headline', '')}**", "",
             f"Confidence: {r.get('confidence', 'low')}", ""]
    lines += ["### Why"] + [f"- {w}" for w in r.get("why") or []]
    if r.get("deciding_question"):
        lines += ["", "### The one thing to check", r["deciding_question"]]
    lines += ["", "### The proof from your policy"]
    if not r.get("clauses"):
        lines += ["No clause could be shown. See \"What I couldn't check\" below.", ""]
    src = r.get("source") or {}
    for c in r.get("clauses") or []:
        link = page_link(src.get("url"), c.get("page"))
        lines += [f"**Clause {c.get('clause', '')}: {c.get('title', '')}** (page {c.get('page', '?')} of the PDF)",
                  f"> {c.get('quote', '')}", "", f"What it means: {c.get('meaning', '')}",
                  ("Checked: these exact words are on this page of the policy document." if c.get("verified")
                   else "Quoted by the AI from the linked document. Not checked word for word.")
                  + (f" [Open page {c.get('page')}]({link})" if link else ""), ""]
    if src.get("url"):
        note = "insurer's own website" if src.get("official") else "a copy hosted outside the insurer's website, so compare it with your own policy document"
        code = f", product code {r['doc_uin']}" if r.get("doc_uin") else ""
        if src.get("from") == "read by the AI through the link":
            note += ", read by the AI through the link"
        lines += [f"Policy document used: {src['url']} ({note}{code})", ""]
    elif src.get("from") == "your upload":
        lines += ["Policy document used: the file you uploaded", ""]
    lines += ["### Your dates"] + [f"- {d}" for d in r["dates"]["lines"]]
    lines += ["", "### What to do next"] + [f"{i}. {s}" for i, s in enumerate(r.get("next_steps") or [], 1)]
    m = r.get("message")
    if r.get("needs_message") and m:
        lines += ["", "### Message to send", f"To: {m.get('to', '')}  ", f"Subject: {m.get('subject', '')}",
                  "", "```", m.get("body", ""), "```"]
    if r.get("cannot_check"):
        lines += ["", "### What I couldn't check"] + [f"- {c}" for c in r["cannot_check"]]
    def day(v):
        d = parse_date(v)
        return fmt(d) if d else v

    read = [("Plan", f.get("plan_name")), ("Company that wrote the letter", f.get("letter_insurer")),
            ("Claim number", f.get("claim_number")), ("Treatment", " / ".join(x for x in (f.get("diagnosis"), f.get("treatment")) if x)),
            ("Amount claimed", f.get("amount_claimed")), ("Hospital stay", " to ".join(day(x) for x in (f.get("admission_date"), f.get("discharge_date")) if x)),
            ("First policy started", day(f.get("first_policy_start")) or "not in the letter"),
            ("Insurer's reason", f.get("rejection_reason"))]
    lines += ["", "### What I read from your letter (check these are right)"] + [f"- {k}: {v}" for k, v in read if v]
    if r.get("seconds") is not None:
        lines += ["", f"Answered in {r['seconds']} seconds."]
    return "\n".join(lines)
