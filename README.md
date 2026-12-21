# Infinity Tours API

Flask API for trip enquiries and the staff lead dashboard. Deploy this repository as a Render Python web service using the root `render.yaml` Blueprint.

## Render setup

Deploy the frontend static site first, then create the Blueprint from this repository. Render prompts for `DATABASE_URL`, the admin username, the password hash, the TOTP secret, and `FRONTEND_ORIGIN`. Set `FRONTEND_ORIGIN` to the frontend’s HTTPS origin without a trailing slash. Render generates `SECRET_KEY` and creates the Key Value service used by the rate limiter.

The API health endpoint is `/api/health`. `DATABASE_URL` must be a PostgreSQL connection string in production. Use a pooled PostgreSQL URL for Render web traffic. The API applies credentialed CORS only to the configured frontend origin.

Generate staff login values locally after installing requirements:

```sh
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python -c 'from werkzeug.security import generate_password_hash; print(generate_password_hash(input("Staff password: ")))'
python -c 'import pyotp; print(pyotp.random_base32())'
```

Never commit `.env`, database files, password hashes, authenticator secrets, or customer enquiry exports.

## Local development

```sh
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python app.py
```

Without `DATABASE_URL_POOLED` or `DATABASE_URL`, local development uses `inquiries.sqlite3` in this repository.
