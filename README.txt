AI Marketing Content POC — Single Senior Approval
==================================================

Current scope
-------------
Client details -> Groq or n8n generation -> Marketing Draft -> Senior review -> Excel download.

Only ONE approval is active: Senior approval.
Client approval and WhatsApp/FastAPI review-link delivery are disabled in the active Streamlit app.
The older two-stage/WhatsApp implementation is preserved under legacy_approval_whatsapp/ for future reuse.

Run locally
-----------
1. Keep your existing .streamlit/secrets.toml with your own credentials.
2. Install dependencies if needed:

       pip install -r requirements.txt

3. Start the app from the project folder:

       streamlit run app.py

4. Fill the client form and click Generate Content Calendar.
5. Marketing reviews the Draft, edits allowed copy fields, and submits the chosen version.
6. Senior enters name/email and either Approves or Requests Changes.
7. A change request can target several posts and selected fields in one revision.
8. Excel download and Design Brief generation unlock only after Senior approval.
9. Design Briefs can be edited or selectively regenerated before creative work starts.

Generation providers
--------------------
The existing generation provider setup is preserved:
- groq: direct Groq generation
- n8n: existing calendar_generate_v1.json workflow

Persistence
-----------
Generated calendars are stored in data/marketing_poc.sqlite3 and receive a Campaign ID.
A saved campaign can be reopened from Saved Calendar Lookup. The app checks the latest calendar version and its Senior approval before offering Excel.
Marketing edits and Design Brief edits append immutable versions instead of overwriting history.

Workflow safety
---------------
- A generated package is not shared with Senior until Marketing explicitly submits it.
- Marketing may edit only Content Idea, SEO Keyword Focus, CTA, Caption, and eligible Reel Script fields.
- Saving a newer Marketing Draft withdraws stale pending review links.
- Design Brief revisions are blocked after creative work starts for that post, so a creative cannot silently point at an outdated brief.

Compatibility note
------------------
The SQLite schema still contains older client-approval/WhatsApp fields and statuses for backward compatibility. The active Streamlit UI does not request Client approval and does not send WhatsApp review links.

Security
--------
Do not commit or share .streamlit/secrets.toml. Keep API keys and webhook secrets private.
Canva integration (optional)
----------------------------
The creative workspace can use Canva Connect Brand Template Autofill when CANVA_ACCESS_TOKEN and CANVA_BRAND_TEMPLATE_ID are configured. The flow inspects the template dataset, creates a draft from Senior-approved content, opens it in Canva for review, downloads an export, and saves it as a new immutable Creative Version. Senior Design Review and publishing locks still apply. Canva is deliberately optional because Autofill access depends on the Canva account and template; manual upload and the existing AI providers remain available.

Required settings: CANVA_ACCESS_TOKEN, CANVA_BRAND_TEMPLATE_ID. Optional: CANVA_CLIENT_ID, CANVA_CLIENT_SECRET, CANVA_REDIRECT_URI, CANVA_SCOPES, CANVA_TEMPLATE_FIELD_MAP. Do not commit tokens; use deployment secrets.
