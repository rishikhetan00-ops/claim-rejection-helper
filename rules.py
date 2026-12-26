"""Date maths and the general IRDAI rules the tool relies on.

Everything here is plain Python with no AI, so the dates in an answer are
always calculated the same way and can be checked by hand.
"""

from datetime import date, datetime

# General rules for retail health insurance in India (IRDAI Master Circular on
# Health Insurance, May 2024, and the Insurance Ombudsman Rules). The policy
# wording always wins where it is kinder to the customer.
IRDAI_RULES = """
General rules for retail health insurance in India (IRDAI Master Circular on Health Insurance, 2024; Insurance Ombudsman Rules, 2017):
1. Moratorium: after 60 continuous months of health cover (renewals, portability and migration all count), the insurer cannot contest a claim or the policy for non-disclosure or misrepresentation. The only exception is established fraud. If the sum insured was increased, the 60 months for the extra amount count from the date of the increase.
2. Pre-existing disease (PED) waiting period: at most 36 months of continuous cover. It counts from the start of the first policy with the insurer, and earlier continuous cover moved over through portability reduces it. Direct complications of a PED are treated like the PED.
3. Specific disease or procedure waiting period: at most 36 months, often 24. It applies even if the illness started after the policy was bought. It does not apply to treatment needed because of an accident.
4. Initial waiting period: usually 30 days from the first policy, except for accidents.
5. A rejection letter must name the policy clause it relies on.
6. Complaint path: complain in writing to the insurer's grievance team first. If they don't reply within 30 days, or the reply doesn't fix it, the customer can file a free complaint with the Insurance Ombudsman (cioins.co.in or bimabharosa.irdai.gov.in) within 1 year of the rejection, for claims up to Rs 50 lakh.
"""


def parse_date(value):
    """Turn 'YYYY-MM-DD' (or a date) into a date. Returns None if missing or bad."""
    if not value:
        return None
    if isinstance(value, date):
        return value
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%d %B %Y", "%d %b %Y"):
        try:
            return datetime.strptime(str(value).strip(), fmt).date()
        except ValueError:
            continue
    return None


def add_months(d, months):
    """Same day of the month, N months later (clamped to the month's last day)."""
    year = d.year + (d.month - 1 + months) // 12
    month = (d.month - 1 + months) % 12 + 1
    last_day = [31, 29 if (year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)) else 28,
                31, 30, 31, 30, 31, 31, 30, 31, 30, 31][month - 1]
    return date(year, month, min(d.day, last_day))


def full_months_between(start, end):
    """Whole months of cover completed from start up to end."""
    months = (end.year - start.year) * 12 + (end.month - start.month)
    if end.day < start.day:
        months -= 1
    return max(months, 0)


def fmt(d):
    return d.strftime("%d %B %Y").lstrip("0") if d else "not known"


def date_checks(facts, waiting_months=None):
    """Work out the dates that usually decide a rejection.

    facts: the details read from the letter (dict).
    waiting_months: the waiting period the policy wording gives for this case, if known.
    Returns a dict with plain-language lines and the raw numbers.
    """
    first_start = parse_date(facts.get("first_policy_start"))
    admitted = parse_date(facts.get("admission_date"))
    letter_date = parse_date(facts.get("letter_date"))
    prior_months = facts.get("prior_continuous_cover_months") or 0
    try:
        prior_months = int(prior_months)
    except (TypeError, ValueError):
        prior_months = 0

    out = {"lines": [], "months_covered": None, "moratorium_done": None,
           "waiting_done": None, "cutoff_first_policy_date": None,
           "ombudsman_deadline": None, "waiting_ends_on": None}

    if admitted and first_start:
        months = full_months_between(first_start, admitted) + prior_months
        out["months_covered"] = months
        extra = f" (including {prior_months} months of earlier cover)" if prior_months else ""
        out["lines"].append(
            f"Continuous cover on the day of admission ({fmt(admitted)}): {months} full months{extra}, "
            f"counted from {fmt(first_start)}.")
        moratorium_end = add_months(first_start, 60 - prior_months)
        out["moratorium_done"] = months >= 60
        if facts.get("rejection_category") in (None, "non_disclosure", "other"):
            out["lines"].append(
                f"60-month moratorium {'was completed' if months >= 60 else 'is not complete yet'}: "
                f"it {'ended' if months >= 60 else 'ends'} on {fmt(moratorium_end)}.")
        if waiting_months:
            ends = add_months(first_start, int(waiting_months) - prior_months)
            out["waiting_ends_on"] = ends
            out["waiting_done"] = admitted >= ends
            out["lines"].append(
                f"{waiting_months}-month waiting period {'was over' if admitted >= ends else 'was still running'} "
                f"on the day of admission: it {'ended' if admitted >= ends else 'ends'} on {fmt(ends)}.")
    elif admitted and waiting_months:
        cutoff = add_months(admitted, -int(waiting_months))
        out["cutoff_first_policy_date"] = cutoff
        out["lines"].append(
            "The letter doesn't say when the first policy started. "
            f"If continuous cover (including any earlier policy you ported from) began on or before {fmt(cutoff)}, "
            f"the {waiting_months}-month waiting period was already over on the day of admission.")

    if letter_date:
        deadline = add_months(letter_date, 12)
        out["ombudsman_deadline"] = deadline
        out["lines"].append(f"Last date to complain to the Insurance Ombudsman: about {fmt(deadline)} "
                            "(1 year from the rejection letter).")
    return out
