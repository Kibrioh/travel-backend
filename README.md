# Infinity Tours API

Flask API for trip enquiries and the staff lead dashboard. Deploy this repository as a Render Python web service using the root `render.yaml` Blueprint.

## Render setup

Deploy the frontend static site first, then create the Blueprint from this repository. Set `FRONTEND_ORIGIN` to the frontend’s HTTPS origin without a trailing slash. The admin username and recovery email are preconfigured as the agency email. Enter the initial admin password as a Render secret. The initial password is hashed into PostgreSQL on first startup; remove `INFINITY_ADMIN_INITIAL_PASSWORD` from Render after the first successful deploy. Render generates `SECRET_KEY` and creates the Key Value service used by the rate limiter.

Admin sign-in and password changes use six-digit, ten-minute codes sent to the admin email. Sign-in first checks the email and password, then emails a one-time code. Password changes require the current password before sending their code. Configure `SMTP_HOST`, `SMTP_USERNAME`, `SMTP_PASSWORD`, and `MAIL_FROM` in Render. For Gmail, use an app password for SMTP rather than the mailbox sign-in password. The current admin session remains valid after the password changes.

Set `ADMIN_LOGIN_CODE_REQUIRED=false` to sign in with the password only, for example while email is unavailable. Use a long, unique password and turn codes back on once email works. Password changes always need an emailed code. Ten wrong passwords for the admin email within 15 minutes pause sign-in for everyone until that window ends.

## Staff dashboard

The dashboard at `/admin` has an overview, a searchable enquiry list, reply templates, follow-up dates, private notes and a history for each enquiry. Replies open in the staff member's own WhatsApp, email or phone app. The dashboard cannot see whether a message was sent, so staff confirm it to save it to the history. The first saved reply moves a New enquiry to Contacted. The new columns and the `inquiry_activity` table are created when the API starts.

Deploy the backend before the frontend, because the new dashboard pages need the new API routes.

## Client reviews

Visitors submit reviews on the homepage. Each one stays private until staff publish it under **Reviews** in the dashboard. Staff can publish, hide or delete a review but cannot change its text or rating. Reviewer email addresses are never sent to the public site. Share `https://YOUR-SITE/#write-review` with past clients to open the form directly.

## WhatsApp enquiry alerts

Every enquiry is saved to the staff dashboard first. If `WHATSAPP_ACCESS_TOKEN`, `WHATSAPP_PHONE_NUMBER_ID` and `WHATSAPP_NOTIFY_TO` are set, the API then sends a WhatsApp alert through Meta's Cloud API. The alert leaves out the customer's phone, email and notes.

Create a template in WhatsApp Manager with category **Utility**, name `new_trip_enquiry`, language **English** (`en`), and this body:

```
New trip enquiry #{{1}} from {{2}}.
Destination: {{3}}
Travel date: {{4}}
Travellers: {{5}}
Open the staff dashboard to see the full details and reply.
```

`WHATSAPP_NOTIFY_TO` is the staff number with country code, for example `2547XXXXXXXX`. It must be a different number from the one that sends the alerts. If the template uses another name or language, set `WHATSAPP_TEMPLATE_NAME` or `WHATSAPP_TEMPLATE_LANGUAGE`.

## Health and database

The API health endpoint is `/api/health`. `DATABASE_URL` must be a PostgreSQL connection string in production. Use a pooled PostgreSQL URL for Render web traffic. The API applies credentialed CORS only to the configured frontend origin.

Never commit `.env`, database files, password hashes, SMTP credentials, or customer enquiry exports.

## Trip prices and chat assistant

`pricing.py` holds the starting prices and the calculator. Staff change prices under **Prices** in the admin dashboard; changes are saved in the `prices` table and override the starting prices. The trip planner (`/api/estimate`) and the chat assistant (`/api/chat`) use the same calculator.

The chat needs `OPENAI_API_KEY` (https://platform.openai.com) on an account with API credit; a ChatGPT subscription does not include it. Without it the chat reports that it is unavailable and the planner still works. `CHAT_MODEL` sets the OpenAI model and `CHAT_DAILY_LIMIT` caps messages per day. Set a monthly spend limit in the OpenAI dashboard as well. Chat text is sent to OpenAI and is not stored by this API.

Run the tests with `python -m unittest discover tests`.

## Local development

```sh
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python app.py
```

Without `DATABASE_URL_POOLED` or `DATABASE_URL`, local development uses `inquiries.sqlite3` in this repository.
