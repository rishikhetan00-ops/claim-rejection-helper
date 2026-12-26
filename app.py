"""Claim Rejection Helper: the screen.

Run locally:  streamlit run app.py
The AI key comes from Streamlit secrets (GEMINI_API_KEY) or an environment variable.
"""

import os
from datetime import date

import streamlit as st

import engine

st.set_page_config(page_title="Claim Rejection Helper", page_icon="🩺", layout="centered")


def secret(name, default=None):
    try:
        return st.secrets[name]
    except Exception:
        return os.environ.get(name, default)


API_KEY = secret("GEMINI_API_KEY")
MODEL = secret("GEMINI_MODEL", "gemini-3.6-flash")

st.title("Claim Rejection Helper")
st.write("Your health insurance claim was rejected and the letter is hard to follow. "
         "Paste it here. In a minute or two you'll know whether the rejection looks right, "
         "the policy clause behind it, and exactly what to do next.")

# ---------------------------------------------------------------- input
tab_paste, tab_upload = st.tabs(["Paste the letter", "Upload the letter (PDF or photo)"])
with tab_paste:
    letter_text = st.text_area("Rejection letter", height=260,
                               placeholder="Paste the full text of the rejection letter here")
with tab_upload:
    upload = st.file_uploader("Letter file", type=["pdf", "png", "jpg", "jpeg", "webp", "heic"])

with st.expander("Optional: details that make the answer and the message more exact"):
    c1, c2 = st.columns(2)
    name = c1.text_input("Your name")
    policy_no = c2.text_input("Policy number")
    phone = c1.text_input("Phone number")
    email = c2.text_input("Email address")
    first_start = st.date_input("When did your FIRST policy with this insurer start? (leave as is if you don't know)",
                                value=None, min_value=date(1995, 1, 1), max_value=date.today(), format="DD/MM/YYYY")
    st.caption("Renewal notices and the first policy schedule show this date. If you moved (ported) from another insurer, "
               "use the start date of that earlier policy.")
    policy_url = st.text_input("Link to your policy wording PDF, if you have one")
    policy_upload = st.file_uploader("Or upload your policy wording PDF", type=["pdf"], key="policy")

st.caption("Please remove details you don't want to share. Your letter is sent to Google's Gemini AI to be read "
           "and is not stored by this tool.")

go = st.button("Check my letter", type="primary", use_container_width=True)

# ---------------------------------------------------------------- run
if go:
    if not API_KEY:
        st.error("The tool's AI key isn't set up yet. Add GEMINI_API_KEY in the app's secrets.")
        st.stop()
    if not letter_text.strip() and not upload:
        st.warning("Paste the letter or upload it first.")
        st.stop()

    extra = {"customer_name": name, "policy_number": policy_no, "phone": phone, "email": email,
             "first_policy_start": first_start.isoformat() if first_start else None}
    with st.status("Working on it...", expanded=True) as status:
        try:
            result = engine.run(
                API_KEY, MODEL,
                letter_text=letter_text.strip() or None,
                letter_file=upload.getvalue() if upload else None,
                letter_mime=upload.type if upload else None,
                extra=extra,
                policy_url=policy_url or None,
                policy_file=policy_upload.getvalue() if policy_upload else None,
                progress=lambda msg: st.write(msg + "..."),
            )
            status.update(label="Done", state="complete", expanded=False)
        except Exception as err:
            status.update(label="Something went wrong", state="error")
            st.error(f"I couldn't finish: {err}. Please try again in a minute.")
            st.stop()
    st.session_state["result"] = result

# ---------------------------------------------------------------- answer
result = st.session_state.get("result")
if result:
    if result.get("error") == "no_policy":
        f = result["facts"]
        st.warning(f"I couldn't open the policy wording for **{f.get('plan_name') or 'this plan'}**, "
                   "so I won't guess a verdict. Paste a link to the policy wording PDF, or upload it, "
                   "in the optional section above and press the button again. The insurer's website "
                   "and your policy email usually have it.")
        with st.expander("Links I tried"):
            for t in result.get("tried", []):
                st.write(t)
    else:
        verdict = result.get("verdict")
        box = {"unfair": st.success, "fair": st.info, "unclear": st.warning}.get(verdict, st.info)
        box(f"**{engine.VERDICT_LABEL.get(verdict, verdict)}**\n\n{result.get('headline', '')}")
        if verdict == "unclear" and not (result.get("facts") or {}).get("first_policy_start"):
            st.info("If you know the date your first policy started, or you find a link to your policy wording, "
                    "add it in the optional section above and press Check my letter again.")
        text = engine.as_markdown(result)
        # The coloured box already shows the verdict, so show the rest from "Confidence" on.
        shown = text[text.index("Confidence:"):]
        m = result.get("message") if result.get("needs_message") else None
        if m and "### Message to send" in shown:
            # Show the message in a box that wraps long lines and has a copy button.
            before, after = shown.split("### Message to send", 1)
            after = after.split("```", 2)[-1]
            st.markdown(before)
            st.markdown(f"### Message to send\n\nTo: {m.get('to', '')}  \nSubject: {m.get('subject', '')}")
            st.code(m.get("body", ""), language=None, wrap_lines=True)
            st.caption("Use the copy button on the top right of the message box.")
            st.markdown(after)
        else:
            st.markdown(shown)
        st.download_button("Download this answer", text, file_name="claim-answer.md", mime="text/markdown")

st.divider()
st.caption("This is general information to help you understand your letter. It is not legal advice and it doesn't "
           "recommend any insurance plan. It is an independent tool and is not linked to any insurer. "
           "Check the quoted clause in your own policy document before you act. Version 1.7")
