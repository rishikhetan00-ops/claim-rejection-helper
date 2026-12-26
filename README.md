# Claim Rejection Helper

A small web app that reads a rejected health insurance claim letter (India) and tells the customer, in plain words, whether the rejection looks right, which policy clause decides it, what to do next and what to write to the insurer.

## How it works

| Step | What happens | Where in the code |
|---|---|---|
| 1 | Gemini reads the letter (pasted text, PDF or photo) and pulls out the facts: plan, dates, reason for rejection | `engine.read_letter` |
| 2 | The tool looks for the plan's public policy wording: first in `plans.json`, then by web search, preferring the insurer's own website | `engine.find_wording`, `engine.search_wording` |
| 3 | It downloads the PDF and keeps the text page by page | `engine.load_pdf` |
| 4 | Plain Python works out the deciding dates: months of cover, the 60-month moratorium, when a waiting period ends, the Ombudsman deadline | `rules.date_checks` |
| 5 | Gemini reads the policy text with those dates and the general IRDAI rules, and gives a verdict (unfair, fair or can't tell yet), the clauses, steps and the email | `engine.decide` |
| 6 | Plain Python checks the verdict against the dates. If they disagree, the AI gets one chance to redo its whole answer with the correction, and if it still disagrees the answer says so | `engine.rule_problems` |
| 7 | Plain Python checks every quoted clause against the PDF. A quote that isn't word for word in the document is dropped, and the page number comes from the PDF itself | `engine.check_quotes` |

The date checks in step 6 are:
- a waiting-period or non-disclosure case without the first policy date must be "can't tell yet", with the cut-off date as the question
- a non-disclosure rejection after 60 months of cover, with no fraud alleged, must be "unfair"
- a waiting-period rejection can't be "fair" if the waiting period was already over on the day of admission

If the policy PDF can't be downloaded (some insurer sites refuse cloud servers), Gemini opens the link itself and the answer marks its quotes as not checked word for word. If no policy wording can be found at all, the answer says it rests on the general IRDAI rules only and asks for the PDF. Busy or rate-limited AI calls wait 8 seconds and retry, then fall back to another model, and every AI call stops after two minutes.

It also compares the product code (UIN) in the letter with the one printed on the public policy document and warns if they differ, and it fills in the insurer's grievance email from `plans.json` when it knows the company.

## Put it online (free, about 15 minutes)

1. **Get a Gemini key.** Go to aistudio.google.com, sign in with your Google account and create an API key. The free tier is enough.
2. **Put the code on GitHub.** Create a new public repository (for example `claim-helper`) and upload these files: `app.py`, `engine.py`, `rules.py`, `plans.json`, `requirements.txt`, `README.md`.
3. **Deploy.** Go to share.streamlit.io, sign in with GitHub, choose "Create app", pick the repository, set the main file to `app.py`.
4. **Add the key.** In the app's Advanced settings (or Settings, then Secrets) paste:
   ```
   GEMINI_API_KEY = "your key"
   GEMINI_MODEL = "gemini-3.6-flash"
   ```
5. Open the app link in a private browser window to check it opens without a login.

Free Streamlit apps go to sleep after some days without visitors. Anyone who opens the link can wake it with one click, but open it yourself every day or two while it's being reviewed.

If `gemini-3.6-flash` isn't available on your key, the tool falls back to `gemini-3.5-flash-lite` and then `gemini-2.5-flash` on its own. You can also change `GEMINI_MODEL` in the secrets.

## Run it on your laptop

```
pip install -r requirements.txt
export GEMINI_API_KEY="your key"
streamlit run app.py
```

## Common changes

- **Add a plan:** copy a block in `plans.json`, change `names`, `insurer` and the wording link. Put the insurer's own link first. The list has 14 common plans now.
- **Add or fix a grievance email:** the `grievance` list in `plans.json`. Most come from the Council for Insurance Ombudsmen list at cioins.co.in.
- **Add a date check:** `rule_problems` in `engine.py`.
- **Change the wording of the answer:** `engine.as_markdown` builds the whole answer. The screen and the download use the same text.
- **Change how careful it is:** the rules for "unfair", "fair" and "unclear" are at the end of `DECIDE_PROMPT` in `engine.py`.
- **Change a general rule** (for example a waiting period limit): `IRDAI_RULES` in `rules.py`.

## Limits

- It reads the latest public policy wording. An older policy can have slightly different terms, so the answer says which document it used.
- It can't see the proposal form, the policy schedule or medical records, so it says when one of those decides the case.
- It gives general information, not legal advice, and never recommends a plan.

## How the verdict is kept honest

- Dates are worked out in plain Python (rules.py), never by the AI.
- The tool checks both waiting periods a policy can apply: the pre-existing disease wait and the wait for the policy's list of specified illnesses. Each gets its own line in "Your dates".
- engine.rule_problems compares the AI's verdict with those dates. If months of cover are below a waiting period that applies, the tool will never say the wait was served. If the insurer calls an illness pre-existing but the letter shows no diagnosis or treatment before the policy, the verdict must be "can't tell yet", and the message asks the insurer for its evidence.
- If the AI still breaks a date rule after one correction, engine.make_safe replaces its verdict with "can't tell yet" at low confidence and drops the drafted message.
- engine.apply_caps lowers confidence when the outcome rests on medical records the letter doesn't show.
- Every quote is matched word for word against the policy PDF, and the page number comes from the PDF.
