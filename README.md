# CivicSnap 2.0

CivicSnap is a civic issue reporting and repair-tracking app. Residents can submit an issue with a photo and exact map location; approved offices can manage assigned work, and city administrators can review performance and office requests.

## Features

- Location-based reports with photo upload, manual coordinates, map selection, and server-side OpenStreetMap reverse geocoding.
- Automatic department classification and assignment to an approved office in the matching department only. If multiple offices match, the office whose service-area box is closest to the report location is selected (a box containing the location has zero distance). Reports are unassigned only when that department has no approved office.
- Public report map, filters, report details, status history, and one upvote per browser and report.
- Office registration, approval workflow, service-area selection, priority sorting, and forward-only status updates.
- Admin-managed office password reset with a temporary password and mandatory change at next login.
- Repair photographs, citizen feedback, and audited admin review for follow-up requests.
- Similar-report suggestions, priority scoring, escalation flags, in-app office/admin notifications, and database-backed admin charts.
- CSRF checks, hashed passwords, signed sessions, login throttling, and validated image uploads (5 MB maximum).
- English, Marathi, and Hindi language selector for the home page, citizen report form, public map, report confirmation, and report details. The choice is saved in the browser.
- Mobile-friendly templates and CSS.

## Technology

- Python 3, FastAPI, Uvicorn, Jinja2, SQLite
- SQLAlchemy model definitions for schema creation when the installed extension can load; the Windows execution environment may block its native extension, in which case CivicSnap uses its SQLite compatibility path.
- Pillow for validating actual image contents; HTTPX for server-side Nominatim requests.
- Leaflet and OpenStreetMap for maps; Chart.js for city analytics.

## Project layout

```text
main.py
database.py
models.py
services/
  complaints.py
templates/
static/
  style.css
  i18n.js
uploads/
  reports/
  repairs/
tests/
  test_workflows.py
civicsnap.db
requirements.txt
```

The database and upload directories are created automatically. Existing data is upgraded in place; startup does not reset the database.

## Install on Windows

Open PowerShell in the project folder:

```powershell
cd "C:\Users\SANKET\Desktop\ok"
py -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env.example .env
```

Edit `.env` and replace the example values with a long random `CIVICSNAP_SECRET` and a descriptive `NOMINATIM_USER_AGENT` containing a contact address. The app generates a temporary random session key if `CIVICSNAP_SECRET` is not set; sessions will then expire when the app restarts.

## Run

```powershell
python -m uvicorn main:app --reload
```

Open:

- Home: http://127.0.0.1:8000/
- Citizen report: http://127.0.0.1:8000/report
- Public map: http://127.0.0.1:8000/map
- Office dashboard: http://127.0.0.1:8000/dashboard
- City admin: http://127.0.0.1:8000/admin

Stop the server with **Ctrl+C** in the terminal.

## Demo logins

- Admin: `admin` / `admin123`
- Roads office: `roads.ward12@example.com` / `office123`

Demo data is created only when the database has no users, offices, or reports. It includes the two sample reports and PNG images.

### Resetting an office password

1. Sign in as the city admin and open the admin dashboard.
2. Under **Office accounts and password reset**, set a temporary password of at least 8 characters.
3. Give it to the officer through a private channel. CivicSnap does not display it again or send it by email.
4. The officer signs in with the temporary password and must choose a new password before opening the dashboard.

There is no self-service email reset because CivicSnap has no email delivery configured.

## Location permissions

Choose **Use my location** and allow location access in the browser. The browser provides coordinates to CivicSnap; the FastAPI server requests an address from Nominatim. If GPS is denied, unavailable, or inaccurate, enter coordinates or click the map. A report cannot be sent without a location. Nominatim and OpenStreetMap tiles need internet access, and browser geolocation generally requires localhost or HTTPS.

## Tests

Run the workflow tests from the project directory:

```powershell
python -m unittest discover -s tests -v
```

The tests cover seed/migration behavior, authentication and CSRF, report routing, duplicate suggestions, status history, image validation, office approval, repair follow-up, and upvote deduplication.

## One-minute demo

1. Open **Report a problem**, choose a photo and **Broken road**, then press **Use my location** and allow access (or choose the map location).
2. Check the address and send the report. The pin appears at the saved coordinates on the public map.
3. Log in as `roads.ward12@example.com` / `office123`.
4. Mark the report **Received**, **Work started**, and **Fixed**, optionally adding repair evidence.
5. Return to the map and see the report status and pin color update. Open the report details to view its history or send repair feedback.

## Known limitations

- Citizen-facing screens and GPS/form messages are available in English, Marathi, and Hindi. Office and admin dashboard text is still primarily English.
- Citizens do not have accounts, so status changes are visible on the public report page rather than delivered as private citizen notifications. Offices and admins receive in-app notifications.
- The host's Windows application-control policy blocks SQLAlchemy's optional native extension. The app logs this and uses its tested SQLite compatibility path; enable the ORM path in an environment where SQLAlchemy can import normally.
- Login throttling is in-memory and resets when the server restarts. For a public deployment, use persistent rate limiting, HTTPS, a stable secret, and a production ASGI server configuration.
- Leaflet, OpenStreetMap, Nominatim, and Chart.js assets/services require an internet connection.
