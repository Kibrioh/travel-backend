# Infinity Tours API

Flask API for trip enquiries and the staff lead dashboard. Deploy this repository as a Render Python web service using the root `render.yaml` Blueprint.

## Render setup

Deploy the frontend static site first, then create the Blueprint from this repository. Set `FRONTEND_ORIGIN` to the frontend’s HTTPS origin without a trailing slash. The admin username and recovery email are preconfigured as the agency email. Enter the initial admin password as a Render secret. The initial password is hashed into PostgreSQL on first startup; remove `INFINITY_ADMIN_INITIAL_PASSWORD` from Render after the first successful deploy. Render generates `SECRET_KEY` and creates the Key Value service used by the rate limiter.

Admin sign-in and password changes use six-digit, ten-minute codes sent to the admin email. Sign-in first checks the email and password, then emails a one-time code. Password changes require the current password before sending their code. Configure `SMTP_HOST`, `SMTP_USERNAME`, `SMTP_PASSWORD`, and `MAIL_FROM` in Render. For Gmail, use an app password for SMTP rather than the mailbox sign-in password. The current admin session remains valid after the password changes.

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
