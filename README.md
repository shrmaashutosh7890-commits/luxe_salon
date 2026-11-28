# Luxury Salon Website — Starter Project

A responsive salon landing page, appointment request form, Flask API, SQLite database, and private admin workspace. The lead and booking tables start empty. No sample customer names, phone numbers, emails, appointments, or leads are inserted.

## Run locally (Windows)

1. Install Python 3.10 or newer.
2. Extract this folder.
3. Open the folder in VS Code.
4. In the VS Code terminal run:

   ```bash
   python -m venv .venv
   .venv\Scripts\activate
   python -m pip install -r requirements.txt
   ```

5. Set environment variables before starting the app. In PowerShell:

   ```powershell
   $env:SECRET_KEY = "replace-with-a-long-random-secret"
   $env:SALON_ADMIN_USERNAME = "choose-a-username"
   $env:SALON_ADMIN_PASSWORD = "choose-a-unique-password-at-least-12-chars"
   python app.py
   ```

6. Open `http://127.0.0.1:5000` for the website and `http://127.0.0.1:5000/admin` for the admin dashboard.

The first run creates the database and adds only the editable service catalogue. It does not create leads or bookings. Admin credentials are created from environment variables on first initialization; if you change the environment variables later, an existing admin account is not automatically overwritten.

## Important configuration

- Services and prices are starter catalogue content; edit them in the admin database or adjust the initialization list in `app.py`.
- The public site uses remote editorial images from Unsplash for visual presentation. Replace them with client-approved, licensed images before commercial delivery and verify each image's current license and source.
- Set `COOKIE_SECURE=true` when deployed behind HTTPS.
- Set a strong, unique `SECRET_KEY` and admin password for every deployment.
- Use a persistent disk or managed database in production. A local SQLite file on ephemeral hosting can be lost on redeploy.
- Back up the database and restrict access to customer data.
- This starter uses a basic salon-wide appointment-slot conflict check. It does not yet account for individual stylist schedules, appointment duration overlaps, email/SMS notifications, payments, or automated calendar integrations.
- Add production rate limiting, an admin password-change flow, deployment-specific CSRF review, privacy/cookie notices, and appropriate data-retention procedures before taking real customer information at scale.
- Admin CSV export currently exports bookings. Lead CSV export and full service/staff editor are not included yet.

## Deploy

Deploy the Flask app to a Python-compatible host such as Render. Configure the environment variables in the host dashboard, set the start command to `gunicorn app:app` (add `gunicorn` to requirements if using that command), and attach persistent storage for `salon.db`. Do not commit `.env`, passwords, or database files to Git.
