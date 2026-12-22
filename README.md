# Infinity Tours API

Flask API for trip enquiries and the staff lead dashboard. Deploy this repository as a Render Python web service using the root `render.yaml` Blueprint.

## Render setup

Deploy the frontend static site first, then create the Blueprint from this repository. Set `FRONTEND_ORIGIN` to the frontend’s HTTPS origin without a trailing slash. The admin username and recovery email are preconfigured as the agency email. Enter the initial admin password as a Render secret. The initial password is hashed into PostgreSQL on first startup; remove `INFINITY_ADMIN_INITIAL_PASSWORD` from Render after the first successful deploy. Render generates `SECRET_KEY` and creates the Key Value service used by the rate limiter.

Admin sign-in and password changes use six-digit, ten-minute codes sent to the admin email. Sign-in first checks the email and password, then emails a one-time code. Password changes require the current password before sending their code. Configure `SMTP_HOST`, `SMTP_USERNAME`, `SMTP_PASSWORD`, and `MAIL_FROM` in Render. For Gmail, use an app password for SMTP rather than the mailbox sign-in password. The current admin session remains valid after the password changes.

The API health endpoint is `/api/health`. `DATABASE_URL` must be a PostgreSQL connection string in production. Use a pooled PostgreSQL URL for Render web traffic. The API applies credentialed CORS only to the configured frontend origin.

Never commit `.env`, database files, password hashes, SMTP credentials, or customer enquiry exports.

## Local development

```sh
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python app.py
```

Without `DATABASE_URL_POOLED` or `DATABASE_URL`, local development uses `inquiries.sqlite3` in this repository.
