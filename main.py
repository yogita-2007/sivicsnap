import base64
import hashlib
import hmac
import logging
import math
import os
import secrets
import sqlite3
import time
import uuid
from contextlib import asynccontextmanager, contextmanager
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import urlencode

import httpx
from io import BytesIO
from PIL import Image, UnidentifiedImageError
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, File, Form, HTTPException, Request as FastAPIRequest, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from database import configure_database
from services.complaints import calculate_priority, distance_meters, escalation_reason


ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")
DATABASE = ROOT / "civicsnap.db"
UPLOADS = ROOT / "uploads"
REPORT_UPLOADS = UPLOADS / "reports"
REPAIR_UPLOADS = UPLOADS / "repairs"
MAX_IMAGE_BYTES = 5 * 1024 * 1024
PBKDF2_ITERATIONS = 310_000
SESSION_COOKIE = "civicsnap_session"
VOTER_COOKIE = "civicsnap_voter"
CSRF_COOKIE = "civicsnap_csrf"
CITIZEN_COOKIE = "civicsnap_citizen"
SESSION_SECRET = os.environ.get("CIVICSNAP_SECRET") or secrets.token_urlsafe(32)
LOGIN_LIMIT = 5
LOGIN_WINDOW_SECONDS = 10 * 60
login_attempts: dict[str, list[float]] = {}
LOG = logging.getLogger("civicsnap")

PROBLEM_DEPARTMENTS = {
    "Broken road": "Roads",
    "Street light not working": "Electricity",
    "Garbage pile": "Cleaning",
    "Water leak": "Water",
    "Open drain or manhole": "Drainage",
    "Fallen tree": "Garden",
}
DEPARTMENTS = tuple(PROBLEM_DEPARTMENTS.values())
STATUS_ORDER = ("Sent", "Received", "Work started", "Fixed")
PUNE = (18.5204, 73.8567)
def make_seed_png() -> bytes:
    output = BytesIO()
    Image.new("RGB", (4, 4), (32, 132, 145)).save(output, format="PNG")
    return output.getvalue()


SEED_PNG = make_seed_png()


@contextmanager
def db_connection():
    connection = sqlite3.connect(DATABASE)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    try:
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS)
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    try:
        algorithm, iterations, salt_hex, digest_hex = stored_hash.split("$", 3)
        if algorithm != "pbkdf2_sha256":
            return False
        candidate = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), int(iterations)
        )
        return hmac.compare_digest(candidate.hex(), digest_hex)
    except (ValueError, TypeError):
        return False


def init_db() -> None:
    ROOT.mkdir(parents=True, exist_ok=True)
    UPLOADS.mkdir(parents=True, exist_ok=True)
    REPORT_UPLOADS.mkdir(parents=True, exist_ok=True)
    REPAIR_UPLOADS.mkdir(parents=True, exist_ok=True)
    for seed_name in ("seed-road.png", "seed-garbage.png"):
        seed_path = UPLOADS / seed_name
        valid_seed = False
        if seed_path.exists():
            try:
                with Image.open(seed_path) as image:
                    image.verify()
                valid_seed = True
            except (UnidentifiedImageError, OSError, SyntaxError):
                valid_seed = False
        if not valid_seed:
            seed_path.write_bytes(SEED_PNG)
    configure_database(DATABASE)
    with db_connection() as connection:
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL CHECK (role IN ('admin', 'office')),
                office_id INTEGER REFERENCES offices(id),
                created_at TEXT NOT NULL DEFAULT '',
                must_change_password INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS offices (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                city TEXT NOT NULL,
                department TEXT NOT NULL,
                email TEXT NOT NULL UNIQUE,
                phone TEXT NOT NULL,
                officer_name TEXT NOT NULL,
                office_id_proof TEXT NOT NULL,
                status TEXT NOT NULL CHECK (status IN ('Pending', 'Approved', 'Rejected')),
                north REAL NOT NULL,
                south REAL NOT NULL,
                east REAL NOT NULL,
                west REAL NOT NULL,
                created_at TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS reports (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                photo_path TEXT NOT NULL,
                repair_photo_path TEXT,
                latitude REAL NOT NULL,
                longitude REAL NOT NULL,
                accuracy_meters REAL,
                address_text TEXT NOT NULL,
                problem_type TEXT NOT NULL,
                department TEXT NOT NULL,
                title TEXT NOT NULL,
                complaint_letter TEXT NOT NULL,
                status TEXT NOT NULL CHECK (status IN ('Sent', 'Received', 'Work started', 'Fixed')),
                upvote_count INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL DEFAULT '',
                fixed_at TEXT,
                citizen_id TEXT,
                priority_score REAL NOT NULL DEFAULT 0,
                followup_open INTEGER NOT NULL DEFAULT 0,
                followup_status TEXT,
                office_id INTEGER REFERENCES offices(id)
            );
            CREATE TABLE IF NOT EXISTS votes (
                report_id INTEGER NOT NULL REFERENCES reports(id) ON DELETE CASCADE,
                voter_id TEXT NOT NULL,
                created_at TEXT NOT NULL,
                PRIMARY KEY (report_id, voter_id)
            );
            CREATE TABLE IF NOT EXISTS complaint_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                report_id INTEGER NOT NULL REFERENCES reports(id) ON DELETE CASCADE,
                old_status TEXT,
                new_status TEXT NOT NULL,
                changed_by TEXT NOT NULL,
                remarks TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS repair_verifications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                report_id INTEGER NOT NULL REFERENCES reports(id) ON DELETE CASCADE,
                citizen_response TEXT NOT NULL,
                admin_decision TEXT NOT NULL DEFAULT 'Pending',
                remarks TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                reviewed_at TEXT
            );
            CREATE TABLE IF NOT EXISTS notifications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                report_id INTEGER REFERENCES reports(id) ON DELETE CASCADE,
                message TEXT NOT NULL,
                is_read INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS escalation_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                report_id INTEGER NOT NULL REFERENCES reports(id) ON DELETE CASCADE,
                office_id INTEGER REFERENCES offices(id) ON DELETE SET NULL,
                escalation_reason TEXT NOT NULL,
                created_at TEXT NOT NULL,
                resolved_at TEXT
            );
            CREATE TABLE IF NOT EXISTS citizen_feedback (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                report_id INTEGER NOT NULL REFERENCES reports(id) ON DELETE CASCADE,
                citizen_id TEXT NOT NULL,
                response TEXT NOT NULL,
                feedback TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                UNIQUE(report_id, citizen_id)
            );
            CREATE INDEX IF NOT EXISTS reports_office_created
                ON reports (office_id, created_at);
            CREATE INDEX IF NOT EXISTS history_report_created
                ON complaint_history (report_id, created_at);
            CREATE INDEX IF NOT EXISTS notifications_user_read
                ON notifications (user_id, is_read);
            """
        )
        migrations = {
            "users": {
                "created_at": "TEXT NOT NULL DEFAULT ''",
                "must_change_password": "INTEGER NOT NULL DEFAULT 0",
            },
            "offices": {"created_at": "TEXT NOT NULL DEFAULT ''"},
            "reports": {
                "updated_at": "TEXT NOT NULL DEFAULT ''",
                "fixed_at": "TEXT",
                "citizen_id": "TEXT",
                "priority_score": "REAL NOT NULL DEFAULT 0",
                "followup_open": "INTEGER NOT NULL DEFAULT 0",
                "followup_status": "TEXT",
            },
        }
        for table, columns in migrations.items():
            existing_columns = {
                row["name"] for row in connection.execute(f"PRAGMA table_info({table})").fetchall()
            }
            for column, declaration in columns.items():
                if column not in existing_columns:
                    connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")
        stamp = datetime.now(timezone.utc).isoformat()
        connection.execute("UPDATE users SET created_at = ? WHERE created_at = ''", (stamp,))
        connection.execute("UPDATE offices SET created_at = ? WHERE created_at = ''", (stamp,))
        connection.execute("UPDATE reports SET updated_at = created_at WHERE updated_at = ''")
        connection.execute(
            """
            INSERT INTO complaint_history (report_id, old_status, new_status, changed_by, remarks, created_at)
            SELECT r.id, NULL, r.status, 'system', 'Initial report status', r.created_at
            FROM reports r
            WHERE NOT EXISTS (SELECT 1 FROM complaint_history h WHERE h.report_id = r.id)
            """
        )
        for row in connection.execute(
            "SELECT id, status, created_at, updated_at, upvote_count, problem_type FROM reports"
        ).fetchall():
            report_data = dict(row)
            score, _, _ = calculate_priority(report_data)
            connection.execute(
                "UPDATE reports SET priority_score = ? WHERE id = ?", (score, row["id"])
            )
        existing_data = sum(
            connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in ("users", "offices", "reports")
        )
        if existing_data:
            return

        connection.execute(
            "INSERT INTO users (username, password_hash, role, created_at) VALUES (?, ?, 'admin', ?)",
            ("admin", hash_password("admin123"), datetime.now(timezone.utc).isoformat()),
        )
        north, south = PUNE[0] + 0.05, PUNE[0] - 0.05
        east, west = PUNE[1] + 0.05, PUNE[1] - 0.05
        office_cursor = connection.execute(
            """
            INSERT INTO offices
                (name, city, department, email, phone, officer_name, office_id_proof,
                 status, north, south, east, west, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'Approved', ?, ?, ?, ?, ?)
            """,
            (
                "Roads office, Ward 12",
                "Pune",
                "Roads",
                "roads.ward12@example.com",
                "020-5550-1212",
                "Ward 12 Officer",
                "Seed demo office",
                north,
                south,
                east,
                west,
                datetime.now(timezone.utc).isoformat(),
            ),
        )
        office_id = office_cursor.lastrowid
        connection.execute(
            "INSERT INTO users (username, password_hash, role, office_id, created_at) VALUES (?, ?, 'office', ?, ?)",
            ("roads.ward12@example.com", hash_password("office123"), office_id, datetime.now(timezone.utc).isoformat()),
        )
        seed_images = (("seed-road.png", "Broken road"), ("seed-garbage.png", "Garbage pile"))
        for filename, problem in seed_images:
            (UPLOADS / filename).write_bytes(SEED_PNG)
            assigned_office = office_id if problem == "Broken road" else None
            address = (
                "JM Road near Deccan Gymkhana, Pune"
                if problem == "Broken road"
                else "FC Road near Fergusson College, Pune"
            )
            letter = make_complaint_letter(
                "Roads office, Ward 12" if assigned_office else "Unassigned",
                address,
                PUNE[0] + (0.008 if assigned_office else -0.009),
                PUNE[1] + (0.007 if assigned_office else -0.008),
                problem,
                "Please inspect this reported issue.",
            )
            connection.execute(
                """
                INSERT INTO reports
                    (photo_path, latitude, longitude, accuracy_meters, address_text,
                     problem_type, department, title, complaint_letter, status,
                     upvote_count, created_at, updated_at, office_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'Sent', 0, ?, ?, ?)
                """,
                (
                    f"uploads/{filename}",
                    PUNE[0] + (0.008 if assigned_office else -0.009),
                    PUNE[1] + (0.007 if assigned_office else -0.008),
                    12.0,
                    address,
                    problem,
                    PROBLEM_DEPARTMENTS[problem],
                    problem,
                    letter,
                    datetime.now(timezone.utc).isoformat(),
                    datetime.now(timezone.utc).isoformat(),
                    assigned_office,
                ),
            )
        LOG.info("Created CivicSnap demo data: admin and approved Roads office with two reports")


def make_complaint_letter(
    office_name: str,
    address: str,
    latitude: float,
    longitude: float,
    problem: str,
    details: str,
) -> str:
    return (
        f"To: {office_name}\n"
        f"Place: {address}\n"
        f"Map: {latitude:.6f}, {longitude:.6f}\n"
        f"Date: {date.today().isoformat()}\n"
        f"Problem: {problem}\n"
        f"Details: {details}\n"
        "Please inspect this place and repair it. A photo is attached."
    )


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    yield


app = FastAPI(title="CivicSnap", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")
app.mount("/uploads", StaticFiles(directory=UPLOADS), name="uploads")
templates = Jinja2Templates(directory=str(ROOT / "templates"))


@app.middleware("http")
async def csrf_cookie(request: FastAPIRequest, call_next):
    csrf_token = request.cookies.get(CSRF_COOKIE) or secrets.token_urlsafe(32)
    request.state.csrf_token = csrf_token
    response = await call_next(request)
    if not request.cookies.get(CSRF_COOKIE):
        response.set_cookie(
            CSRF_COOKIE,
            csrf_token,
            max_age=8 * 60 * 60,
            httponly=True,
            samesite="lax",
            secure=request.url.scheme == "https",
        )
    return response


async def csrf_protect(request: FastAPIRequest):
    csrf_token = request.cookies.get(CSRF_COOKIE)
    form = await request.form()
    submitted = str(form.get("csrf_token", ""))
    if not csrf_token or not submitted or not hmac.compare_digest(csrf_token, submitted):
        raise HTTPException(
            status_code=403,
            detail="Form security check failed. Reload the page and try again.",
        )


def signed_session(user_id: int, role: str) -> str:
    payload = f"{user_id}:{role}:{int(datetime.now(timezone.utc).timestamp())}".encode()
    encoded = base64.urlsafe_b64encode(payload).decode().rstrip("=")
    signature = hmac.new(SESSION_SECRET.encode(), encoded.encode(), hashlib.sha256).hexdigest()
    return f"{encoded}.{signature}"


def current_user(request: FastAPIRequest):
    token = request.cookies.get(SESSION_COOKIE, "")
    try:
        encoded, signature = token.rsplit(".", 1)
        expected = hmac.new(SESSION_SECRET.encode(), encoded.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(signature, expected):
            return None
        payload = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)).decode()
        user_id, role, issued_at = payload.split(":", 2)
        issued = int(issued_at)
        now = int(datetime.now(timezone.utc).timestamp())
        if now - issued > 8 * 60 * 60 or issued > now:
            return None
        with db_connection() as connection:
            return connection.execute(
                """
                SELECT id, username, role, office_id, must_change_password
                FROM users WHERE id = ? AND role = ?
                """,
                (int(user_id), role),
            ).fetchone()
    except (ValueError, TypeError, UnicodeDecodeError):
        return None


def require_user(request: FastAPIRequest, role: str | None = None):
    user = current_user(request)
    if user is None:
        raise HTTPException(status_code=401, detail="Please log in.")
    if role and user["role"] != role:
        raise HTTPException(status_code=403, detail="You do not have permission to open this page.")
    if user["must_change_password"] and request.url.path not in ("/change-password", "/logout"):
        raise HTTPException(status_code=403, detail="Change your temporary password before continuing.")
    return user


def valid_coordinates(latitude: float, longitude: float) -> bool:
    return (
        math.isfinite(latitude)
        and math.isfinite(longitude)
        and -90 <= latitude <= 90
        and -180 <= longitude <= 180
    )


def classify_problem(problem_type: str) -> str:
    # A vision model could inspect the attached photo here in a future phase.
    try:
        return PROBLEM_DEPARTMENTS[problem_type]
    except KeyError as exc:
        raise HTTPException(status_code=400, detail="Choose a valid problem type.") from exc


async def save_image(
    upload: UploadFile | None,
    required: bool = False,
    destination: Path | None = None,
) -> str | None:
    if upload is None or not upload.filename:
        if required:
            raise HTTPException(status_code=400, detail="Please choose a photo.")
        return None
    content = await upload.read(MAX_IMAGE_BYTES + 1)
    if len(content) > MAX_IMAGE_BYTES:
        raise HTTPException(status_code=413, detail="Images must be 5 MB or smaller.")
    try:
        from io import BytesIO

        with Image.open(BytesIO(content)) as image:
            image.verify()
            detected_format = image.format
    except (UnidentifiedImageError, OSError, SyntaxError) as exc:
        raise HTTPException(status_code=400, detail="The uploaded file is not a valid image.") from exc
    formats = {
        "PNG": ("image/png", ".png"),
        "JPEG": ("image/jpeg", ".jpg"),
        "GIF": ("image/gif", ".gif"),
        "WEBP": ("image/webp", ".webp"),
    }
    detected = formats.get(detected_format)
    if detected is None or upload.content_type != detected[0]:
        raise HTTPException(status_code=400, detail="Please upload a valid PNG, JPEG, GIF, or WebP image.")
    filename = f"{uuid.uuid4().hex}{detected[1]}"
    target_folder = destination or REPORT_UPLOADS
    target_folder.mkdir(parents=True, exist_ok=True)
    (target_folder / filename).write_bytes(content)
    return f"uploads/{target_folder.name}/{filename}"


def page(request: FastAPIRequest, name: str, **context):
    status_code = context.pop("status_code", 200)
    user = current_user(request) if request.cookies.get(SESSION_COOKIE) else None
    unread_count = 0
    if user:
        with db_connection() as connection:
            unread_count = connection.execute(
                "SELECT COUNT(*) FROM notifications WHERE user_id = ? AND is_read = 0",
                (user["id"],),
            ).fetchone()[0]
    return templates.TemplateResponse(
        request=request,
        name=name,
        context={
            "request": request,
            "csrf_token": getattr(request.state, "csrf_token", ""),
            "unread_count": unread_count,
            "current_role": user["role"] if user else None,
            **context,
        },
        status_code=status_code,
    )


@app.get("/", response_class=HTMLResponse)
def home(request: FastAPIRequest):
    return page(request, "home.html", problems=tuple(PROBLEM_DEPARTMENTS))


@app.get("/coming")
def coming(request: FastAPIRequest):
    return page(request, "coming.html")


@app.get("/report", response_class=HTMLResponse)
def report_form(request: FastAPIRequest):
    return page(request, "report.html", problems=tuple(PROBLEM_DEPARTMENTS))


async def reverse_geocode(latitude: float, longitude: float) -> str:
    query = urlencode(
        {"format": "jsonv2", "lat": f"{latitude:.7f}", "lon": f"{longitude:.7f}"}
    )
    headers = {
        "User-Agent": os.environ.get("NOMINATIM_USER_AGENT", "CivicSnap/2.0 (civic-snap-demo@example.com)"),
        "Accept": "application/json",
    }
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            response = await client.get(
                f"https://nominatim.openstreetmap.org/reverse?{query}", headers=headers
            )
            response.raise_for_status()
            result = response.json()
        return str(result.get("display_name", ""))
    except (httpx.HTTPError, ValueError) as exc:
        LOG.warning("Nominatim reverse geocoding failed: %s", exc)
        return ""


@app.get("/api/reverse-geocode")
async def reverse_geocode_api(lat: float, lon: float):
    if not valid_coordinates(lat, lon):
        raise HTTPException(status_code=400, detail="Enter valid latitude and longitude.")
    return {"address": await reverse_geocode(lat, lon)}


def find_office(connection: sqlite3.Connection, department: str, latitude: float, longitude: float):
    candidates = connection.execute(
        """
        SELECT id, name, north, south, east, west FROM offices
        WHERE status = 'Approved' AND department = ?
        """,
        (department,),
    ).fetchall()
    if not candidates:
        return None

    def service_area_distance(office):
        nearest_latitude = min(max(latitude, office["south"]), office["north"])
        nearest_longitude = min(max(longitude, office["west"]), office["east"])
        return distance_meters(latitude, longitude, nearest_latitude, nearest_longitude)

    return min(candidates, key=service_area_distance)


def find_duplicate_reports(latitude: float, longitude: float, problem_type: str) -> list[dict]:
    threshold = float(os.environ.get("CIVICSNAP_DUPLICATE_DISTANCE_METERS", "200"))
    with db_connection() as connection:
        rows = connection.execute(
            """
            SELECT id, latitude, longitude, problem_type, address_text, status,
                   upvote_count, photo_path
            FROM reports WHERE problem_type = ? AND status != 'Fixed'
            ORDER BY created_at DESC LIMIT 500
            """,
            (problem_type,),
        ).fetchall()
    matches = []
    for row in rows:
        distance = distance_meters(latitude, longitude, row["latitude"], row["longitude"])
        if distance <= threshold:
            matches.append({
                **dict(row),
                "distance_meters": round(distance),
                "problem_number": list(PROBLEM_DEPARTMENTS).index(row["problem_type"]) + 1,
            })
    return matches


@app.get("/api/duplicates")
def duplicate_candidates(lat: float, lon: float, problem_type: str):
    if not valid_coordinates(lat, lon):
        raise HTTPException(status_code=400, detail="Enter valid coordinates.")
    if problem_type not in PROBLEM_DEPARTMENTS:
        raise HTTPException(status_code=400, detail="Choose a valid problem type.")
    return {"duplicates": find_duplicate_reports(lat, lon, problem_type)}


@app.post("/report", dependencies=[Depends(csrf_protect)])
async def submit_report(
    request: FastAPIRequest,
    photo: UploadFile = File(...),
    note: str = Form(""),
    problem_type: str = Form(...),
    latitude: float = Form(...),
    longitude: float = Form(...),
    accuracy_meters: float | None = Form(None),
    address_text: str = Form(...),
    confirmed_distinct: bool = Form(False),
):
    if not valid_coordinates(latitude, longitude):
        raise HTTPException(status_code=400, detail="Enter a valid location.")
    if accuracy_meters is not None and (not math.isfinite(accuracy_meters) or accuracy_meters < 0):
        raise HTTPException(status_code=400, detail="Location accuracy must be a positive number.")
    note = note.strip()
    address_text = address_text.strip()
    if len(note) > 1000:
        raise HTTPException(status_code=400, detail="Keep the note under 1,000 characters.")
    if not address_text:
        raise HTTPException(status_code=400, detail="Please add an address for this location.")
    department = classify_problem(problem_type)
    duplicates = find_duplicate_reports(latitude, longitude, problem_type)
    if duplicates and not confirmed_distinct:
        return page(
            request,
            "duplicate.html",
            duplicates=duplicates,
            problem_type=problem_type,
            status_code=409,
        )
    photo_path = await save_image(photo, required=True, destination=REPORT_UPLOADS)
    citizen_id = request.cookies.get(CITIZEN_COOKIE)
    try:
        citizen_id = str(uuid.UUID(citizen_id)) if citizen_id else str(uuid.uuid4())
    except ValueError:
        citizen_id = str(uuid.uuid4())
    created_at = datetime.now(timezone.utc).isoformat()
    with db_connection() as connection:
        office = find_office(connection, department, latitude, longitude)
        office_id = office["id"] if office else None
        office_name = office["name"] if office else "Unassigned"
        letter = make_complaint_letter(
            office_name, address_text, latitude, longitude, problem_type, note or "No extra details."
        )
        cursor = connection.execute(
            """
            INSERT INTO reports
                (photo_path, latitude, longitude, accuracy_meters, address_text,
                 problem_type, department, title, complaint_letter, status,
                 upvote_count, created_at, updated_at, citizen_id, priority_score, office_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'Sent', 0, ?, ?, ?, 0, ?)
            """,
            (
                photo_path,
                latitude,
                longitude,
                accuracy_meters,
                address_text,
                problem_type,
                department,
                note[:100] or problem_type,
                letter,
                created_at,
                created_at,
                citizen_id,
                office_id,
            ),
        )
        report_id = cursor.lastrowid
        report_record = dict(
            connection.execute("SELECT * FROM reports WHERE id = ?", (report_id,)).fetchone()
        )
        score, _, _ = calculate_priority(report_record)
        connection.execute("UPDATE reports SET priority_score = ? WHERE id = ?", (score, report_id))
        connection.execute(
            """
            INSERT INTO complaint_history
                (report_id, old_status, new_status, changed_by, remarks, created_at)
            VALUES (?, NULL, 'Sent', 'citizen', 'Complaint submitted', ?)
            """,
            (report_id, created_at),
        )
        if office_id:
            office_users = connection.execute(
                "SELECT id FROM users WHERE office_id = ?", (office_id,)
            ).fetchall()
            for office_user in office_users:
                connection.execute(
                    """
                    INSERT INTO notifications (user_id, report_id, message, created_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (office_user["id"], report_id, f"New {problem_type} report assigned to your office.", created_at),
                )
    response = RedirectResponse(f"/success/{report_id}", status_code=303)
    response.set_cookie(
        CITIZEN_COOKIE, citizen_id, max_age=365 * 24 * 60 * 60, httponly=True, samesite="lax",
        secure=request.url.scheme == "https",
    )
    return response


def get_report(report_id: int):
    with db_connection() as connection:
        report = connection.execute(
            """
            SELECT r.*, o.name AS office_name FROM reports r
            LEFT JOIN offices o ON r.office_id = o.id WHERE r.id = ?
            """,
            (report_id,),
        ).fetchone()
        return dict(report) if report else None


def complaint_letter_fields(report: dict) -> dict[str, str]:
    lines = report["complaint_letter"].splitlines()
    fields = {}
    for label, key in (
        ("To", "to"),
        ("Place", "place"),
        ("Map", "map"),
        ("Date", "date"),
        ("Problem", "problem"),
    ):
        prefix = f"{label}: "
        fields[key] = next((line[len(prefix):] for line in lines if line.startswith(prefix)), "")
    details_index = next((index for index, line in enumerate(lines) if line.startswith("Details: ")), -1)
    details = ""
    if details_index >= 0:
        details_lines = [lines[details_index][len("Details: "):], *lines[details_index + 1:-1]]
        details = "\n".join(details_lines)
    fields["details"] = details
    fields["problem_number"] = str(list(PROBLEM_DEPARTMENTS).index(report["problem_type"]) + 1)
    return fields


def voter_cookie(request: FastAPIRequest) -> str | None:
    value = request.cookies.get(VOTER_COOKIE)
    try:
        return str(uuid.UUID(value)) if value else None
    except ValueError:
        return None


@app.get("/success/{report_id}", response_class=HTMLResponse)
def report_success(request: FastAPIRequest, report_id: int):
    report = get_report(report_id)
    if not report:
        raise HTTPException(status_code=404, detail="Report not found.")
    letter_fields = complaint_letter_fields(report)
    problem_number = letter_fields["problem_number"]
    return page(request, "success.html", report=report, problem_number=problem_number, letter_fields=letter_fields)


@app.get("/map", response_class=HTMLResponse)
def public_map(request: FastAPIRequest):
    with db_connection() as connection:
        reports = [
            dict(row)
            for row in connection.execute(
                """
                SELECT r.id, r.photo_path, r.latitude, r.longitude, r.address_text,
                       r.problem_type, r.department, r.status, r.upvote_count,
                       r.office_id, r.title, r.created_at
                FROM reports r ORDER BY r.created_at DESC
                """
            ).fetchall()
        ]
    voted_ids = []
    voter_id = voter_cookie(request)
    if voter_id:
        with db_connection() as connection:
            voted_ids = [
                row["report_id"]
                for row in connection.execute(
                    "SELECT report_id FROM votes WHERE voter_id = ?", (voter_id,)
                ).fetchall()
            ]
    problem_keys = {
        problem: f"problem_{index}"
        for index, problem in enumerate(PROBLEM_DEPARTMENTS, start=1)
    }
    return page(
        request,
        "map.html",
        reports=reports,
        voted_ids=voted_ids,
        problems=tuple(PROBLEM_DEPARTMENTS),
        departments=DEPARTMENTS,
        problem_keys=problem_keys,
    )


@app.get("/reports/{report_id}", response_class=HTMLResponse)
def report_detail(request: FastAPIRequest, report_id: int):
    report = get_report(report_id)
    if not report:
        raise HTTPException(status_code=404, detail="Report not found.")
    voted = False
    voter_id = voter_cookie(request)
    if voter_id:
        with db_connection() as connection:
            voted = connection.execute(
                "SELECT 1 FROM votes WHERE report_id = ? AND voter_id = ?",
                (report_id, voter_id),
            ).fetchone() is not None
    with db_connection() as connection:
        history = [
            dict(item)
            for item in connection.execute(
                """
                SELECT old_status, new_status, changed_by, remarks, created_at
                FROM complaint_history WHERE report_id = ? ORDER BY id
                """,
                (report_id,),
            ).fetchall()
        ]
    citizen_id = request.cookies.get(CITIZEN_COOKIE)
    feedback_sent = False
    if citizen_id and report["citizen_id"] == citizen_id:
        with db_connection() as connection:
            feedback_sent = connection.execute(
                "SELECT 1 FROM citizen_feedback WHERE report_id = ? AND citizen_id = ?",
                (report_id, citizen_id),
            ).fetchone() is not None
    can_verify = bool(
        citizen_id and report["citizen_id"] == citizen_id and report["status"] == "Fixed" and not feedback_sent
    )
    letter_fields = complaint_letter_fields(report)
    problem_number = letter_fields["problem_number"]
    return page(
        request,
        "detail.html",
        report=report,
        voted=voted,
        history=history,
        can_verify=can_verify,
        verification_sent=feedback_sent,
        problem_number=problem_number,
        letter_fields=letter_fields,
    )


@app.post("/reports/{report_id}/feedback", dependencies=[Depends(csrf_protect)])
def report_feedback(
    request: FastAPIRequest,
    report_id: int,
    response: str = Form(...),
    feedback: str = Form(""),
):
    citizen_id = request.cookies.get(CITIZEN_COOKIE)
    try:
        citizen_id = str(uuid.UUID(citizen_id)) if citizen_id else None
    except ValueError:
        citizen_id = None
    if not citizen_id:
        raise HTTPException(status_code=403, detail="Only the citizen who sent this report can respond.")
    if response not in ("solved", "still_exists") or len(feedback.strip()) > 1000:
        raise HTTPException(status_code=400, detail="Choose a response and keep feedback under 1,000 characters.")
    created_at = datetime.now(timezone.utc).isoformat()
    with db_connection() as connection:
        report = connection.execute(
            "SELECT id, status, citizen_id FROM reports WHERE id = ?", (report_id,)
        ).fetchone()
        if not report or report["citizen_id"] != citizen_id or report["status"] != "Fixed":
            raise HTTPException(status_code=403, detail="This report is not available for your feedback.")
        try:
            connection.execute(
                """
                INSERT INTO citizen_feedback (report_id, citizen_id, response, feedback, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (report_id, citizen_id, response, feedback.strip(), created_at),
            )
        except sqlite3.IntegrityError:
            raise HTTPException(status_code=409, detail="You have already sent feedback for this report.")
        if response == "still_exists":
            connection.execute(
                """
                INSERT INTO repair_verifications
                    (report_id, citizen_response, admin_decision, remarks, created_at)
                VALUES (?, 'still_exists', 'Pending', ?, ?)
                """,
                (report_id, feedback.strip(), created_at),
            )
            admins = connection.execute("SELECT id FROM users WHERE role = 'admin'").fetchall()
            for admin in admins:
                connection.execute(
                    """
                    INSERT INTO notifications (user_id, report_id, message, created_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (admin["id"], report_id, f"Report #{report_id} needs repair verification review.", created_at),
                )
    return RedirectResponse(f"/reports/{report_id}", status_code=303)


@app.post("/reports/{report_id}/upvote", dependencies=[Depends(csrf_protect)])
def upvote(request: FastAPIRequest, report_id: int, return_to: str = Form("/map")):
    if return_to not in ("/map", f"/reports/{report_id}"):
        return_to = "/map"
    voter_id = voter_cookie(request) or str(uuid.uuid4())
    with db_connection() as connection:
        if not connection.execute("SELECT 1 FROM reports WHERE id = ?", (report_id,)).fetchone():
            raise HTTPException(status_code=404, detail="Report not found.")
        cursor = connection.execute(
            "INSERT OR IGNORE INTO votes (report_id, voter_id, created_at) VALUES (?, ?, ?)",
            (report_id, voter_id, datetime.now(timezone.utc).isoformat()),
        )
        if cursor.rowcount:
            connection.execute(
                "UPDATE reports SET upvote_count = upvote_count + 1 WHERE id = ?", (report_id,)
            )
            report = dict(connection.execute("SELECT * FROM reports WHERE id = ?", (report_id,)).fetchone())
            score, _, _ = calculate_priority(report)
            connection.execute("UPDATE reports SET priority_score = ? WHERE id = ?", (score, report_id))
    response = RedirectResponse(return_to, status_code=303)
    response.set_cookie(VOTER_COOKIE, voter_id, max_age=365 * 24 * 60 * 60, httponly=True, samesite="lax")
    return response


@app.get("/signup", response_class=HTMLResponse)
def signup_page(request: FastAPIRequest):
    return page(request, "signup.html", departments=DEPARTMENTS)


@app.post("/signup", dependencies=[Depends(csrf_protect)])
def signup(
    name: str = Form(...),
    city: str = Form(...),
    department: str = Form(...),
    email: str = Form(...),
    phone: str = Form(...),
    officer_name: str = Form(...),
    password: str = Form(...),
    office_id_proof: str = Form(...),
    north: float = Form(...),
    south: float = Form(...),
    east: float = Form(...),
    west: float = Form(...),
):
    if department not in DEPARTMENTS:
        raise HTTPException(status_code=400, detail="Choose a valid department.")
    if not (valid_coordinates(north, west) and valid_coordinates(south, east)):
        raise HTTPException(status_code=400, detail="Enter valid service-area coordinates.")
    if north <= south or east <= west:
        raise HTTPException(status_code=400, detail="North and east must be greater than south and west.")
    if len(password) < 8:
        raise HTTPException(status_code=400, detail="Password must be at least 8 characters.")
    email = email.strip().lower()
    created_at = datetime.now(timezone.utc).isoformat()
    try:
        with db_connection() as connection:
            cursor = connection.execute(
                """
                INSERT INTO offices
                    (name, city, department, email, phone, officer_name, office_id_proof,
                     status, north, south, east, west, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'Pending', ?, ?, ?, ?, ?)
                """,
                (
                    name.strip(), city.strip(), department, email, phone.strip(),
                    officer_name.strip(), office_id_proof.strip(), north, south, east, west, created_at,
                ),
            )
            connection.execute(
                "INSERT INTO users (username, password_hash, role, office_id, created_at) VALUES (?, ?, 'office', ?, ?)",
                (email, hash_password(password), cursor.lastrowid, created_at),
            )
    except sqlite3.IntegrityError:
        return HTMLResponse(
            "<p>That email is already registered. <a href='/signup'>Try again</a>.</p>",
            status_code=409,
        )
    return RedirectResponse("/login?pending=1", status_code=303)


@app.get("/login", response_class=HTMLResponse)
def login_page(request: FastAPIRequest, pending: int = 0):
    return page(request, "login.html", error="", pending=bool(pending), password_reset=False)


@app.post("/login", response_class=HTMLResponse, dependencies=[Depends(csrf_protect)])
def login(request: FastAPIRequest, username: str = Form(...), password: str = Form(...)):
    remote_host = request.client.host if request.client else "unknown"
    now = time.time()
    attempts = [attempt for attempt in login_attempts.get(remote_host, []) if now - attempt < LOGIN_WINDOW_SECONDS]
    if len(attempts) >= LOGIN_LIMIT:
        login_attempts[remote_host] = attempts
        return page(
            request,
            "login.html",
            error="Too many login attempts. Please wait 10 minutes and try again.",
            pending=False,
            password_reset=False,
            status_code=429,
        )
    with db_connection() as connection:
        user = connection.execute("SELECT * FROM users WHERE username = ?", (username.strip().lower(),)).fetchone()
        if not user or not verify_password(password, user["password_hash"]):
            attempts.append(now)
            login_attempts[remote_host] = attempts
            return page(
                request, "login.html", error="The username or password is not correct.",
                pending=False, password_reset=False,
            )
        if user["role"] == "office":
            office = connection.execute(
                "SELECT status FROM offices WHERE id = ?", (user["office_id"],)
            ).fetchone()
            if not office or office["status"] != "Approved":
                return page(
                    request, "login.html", error="This office account is not approved yet.",
                    pending=False, password_reset=False,
                )
    login_attempts.pop(remote_host, None)
    destination = (
        "/admin" if user["role"] == "admin"
        else "/change-password" if user["must_change_password"]
        else "/dashboard"
    )
    response = RedirectResponse(destination, status_code=303)
    response.set_cookie(
        SESSION_COOKIE,
        signed_session(user["id"], user["role"]),
        max_age=8 * 60 * 60,
        httponly=True,
        samesite="lax",
        secure=request.url.scheme == "https",
    )
    return response


@app.get("/change-password", response_class=HTMLResponse)
def change_password_page(request: FastAPIRequest):
    require_user(request, "office")
    return page(request, "change_password.html", error="")


@app.post("/change-password", response_class=HTMLResponse, dependencies=[Depends(csrf_protect)])
def change_password(
    request: FastAPIRequest,
    current_password: str = Form(...),
    new_password: str = Form(...),
    confirm_password: str = Form(...),
):
    user = require_user(request, "office")
    if len(new_password) < 8:
        return page(
            request, "change_password.html",
            error="Choose a password with at least 8 characters.", status_code=400,
        )
    if new_password != confirm_password:
        return page(
            request, "change_password.html",
            error="The new passwords do not match.", status_code=400,
        )
    with db_connection() as connection:
        account = connection.execute(
            "SELECT password_hash FROM users WHERE id = ? AND role = 'office'",
            (user["id"],),
        ).fetchone()
        if not account or not verify_password(current_password, account["password_hash"]):
            return page(
                request, "change_password.html",
                error="The current password is not correct.", status_code=400,
            )
        if verify_password(new_password, account["password_hash"]):
            return page(
                request, "change_password.html",
                error="Choose a different password from the temporary password.", status_code=400,
            )
        connection.execute(
            """
            UPDATE users SET password_hash = ?, must_change_password = 0
            WHERE id = ? AND role = 'office'
            """,
            (hash_password(new_password), user["id"]),
        )
    return RedirectResponse("/dashboard?password_changed=1", status_code=303)


@app.post("/logout", dependencies=[Depends(csrf_protect)])
def logout():
    response = RedirectResponse("/", status_code=303)
    response.delete_cookie(SESSION_COOKIE)
    return response


@app.get("/dashboard", response_class=HTMLResponse)
def dashboard(request: FastAPIRequest, view: str = "newest"):
    user = require_user(request, "office")
    if view not in ("newest", "priority"):
        view = "newest"
    with db_connection() as connection:
        office = connection.execute("SELECT * FROM offices WHERE id = ?", (user["office_id"],)).fetchone()
        if not office or office["status"] != "Approved":
            raise HTTPException(status_code=403, detail="This office is not approved.")
        reports = [
            dict(row)
            for row in connection.execute(
                f"""
                SELECT r.* FROM reports r
                WHERE r.office_id = ? AND r.department = ?
                ORDER BY r.created_at DESC
                """,
                (office["id"], office["department"]),
            ).fetchall()
        ]
        now = datetime.now(timezone.utc)
        for report in reports:
            score, level, reasons = calculate_priority(report, now)
            report["priority_score"] = score
            report["priority_level"] = level
            report["priority_reasons"] = reasons
            report["display_status"] = report["followup_status"] if report["followup_open"] else report["status"]
        report_stats = {
            "new_count": sum(1 for report in reports if report["display_status"] == "Sent"),
            "in_progress_count": sum(
                1 for report in reports if report["display_status"] in ("Received", "Work started")
            ),
            "fixed_count": sum(1 for report in reports if report["display_status"] == "Fixed"),
            "priority_count": sum(1 for report in reports if report["priority_level"] in ("High", "Critical")),
            "overdue_count": sum(
                1 for report in reports
                if escalation_reason(report["status"], report["created_at"], report["updated_at"], now)
            ),
        }
        if view == "priority":
            reports.sort(key=lambda item: (item["priority_score"], item["upvote_count"]), reverse=True)
    return page(
        request, "dashboard.html", office=dict(office), reports=reports, view=view,
        status_order=STATUS_ORDER, report_stats=report_stats,
    )


@app.post("/dashboard/reports/{report_id}/status", dependencies=[Depends(csrf_protect)])
async def advance_status(
    request: FastAPIRequest,
    report_id: int,
    next_status: str = Form(...),
    repair_photo: UploadFile | None = File(None),
):
    user = require_user(request, "office")
    if next_status not in STATUS_ORDER:
        raise HTTPException(status_code=400, detail="Invalid report status.")
    repair_path = None
    with db_connection() as connection:
        office = connection.execute(
            "SELECT * FROM offices WHERE id = ? AND status = 'Approved'", (user["office_id"],)
        ).fetchone()
        if not office:
            raise HTTPException(status_code=403, detail="This office is not approved.")
        report = connection.execute(
            "SELECT * FROM reports WHERE id = ? AND office_id = ? AND department = ?",
            (report_id, office["id"], office["department"]),
        ).fetchone()
        if not report:
            raise HTTPException(status_code=404, detail="This report is not assigned to your office.")
        current_status = report["followup_status"] if report["followup_open"] else report["status"]
        current_index = STATUS_ORDER.index(current_status)
        if current_index >= len(STATUS_ORDER) - 1 or STATUS_ORDER[current_index + 1] != next_status:
            raise HTTPException(status_code=400, detail="Reports can only move to the next status.")
        if next_status == "Fixed":
            repair_path = await save_image(repair_photo, destination=REPAIR_UPLOADS)
        changed_at = datetime.now(timezone.utc).isoformat()
        if report["followup_open"]:
            connection.execute(
                """
                UPDATE reports SET followup_status = ?,
                    followup_open = CASE WHEN ? = 'Fixed' THEN 0 ELSE followup_open END,
                    repair_photo_path = COALESCE(?, repair_photo_path),
                    fixed_at = CASE WHEN ? = 'Fixed' THEN ? ELSE fixed_at END,
                    updated_at = ? WHERE id = ?
                """,
                (next_status, next_status, repair_path, next_status, changed_at, changed_at, report_id),
            )
        else:
            connection.execute(
                """
                UPDATE reports SET status = ?, repair_photo_path = COALESCE(?, repair_photo_path),
                    fixed_at = CASE WHEN ? = 'Fixed' THEN ? ELSE fixed_at END,
                    updated_at = ? WHERE id = ?
                """,
                (next_status, repair_path, next_status, changed_at, changed_at, report_id),
            )
        if next_status == "Fixed":
            connection.execute(
                "UPDATE escalation_logs SET resolved_at = ? WHERE report_id = ? AND resolved_at IS NULL",
                (changed_at, report_id),
            )
        connection.execute(
            """
            INSERT INTO complaint_history
                (report_id, old_status, new_status, changed_by, remarks, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                report_id,
                f"Fixed (follow-up: {current_status})" if report["followup_open"] else report["status"],
                f"Fixed (follow-up: {next_status})" if report["followup_open"] else next_status,
                user["username"],
                "Status updated by assigned office.",
                changed_at,
            ),
        )
        report_after = dict(connection.execute("SELECT * FROM reports WHERE id = ?", (report_id,)).fetchone())
        score, _, _ = calculate_priority(report_after)
        connection.execute("UPDATE reports SET priority_score = ? WHERE id = ?", (score, report_id))
        admins = connection.execute("SELECT id FROM users WHERE role = 'admin'").fetchall()
        for admin in admins:
            connection.execute(
                "INSERT INTO notifications (user_id, report_id, message, created_at) VALUES (?, ?, ?, ?)",
                (admin["id"], report_id, f"Report #{report_id} status changed to {next_status}.", changed_at),
            )
    return RedirectResponse("/dashboard", status_code=303)


@app.get("/admin", response_class=HTMLResponse)
def admin_page(request: FastAPIRequest, password_reset: int = 0):
    require_user(request, "admin")
    now = datetime.now(timezone.utc)
    with db_connection() as connection:
        total = connection.execute("SELECT COUNT(*) FROM reports").fetchone()[0]
        fixed = connection.execute("SELECT COUNT(*) FROM reports WHERE status = 'Fixed'").fetchone()[0]
        unassigned = connection.execute("SELECT COUNT(*) FROM reports WHERE office_id IS NULL").fetchone()[0]
        pending_count = connection.execute("SELECT COUNT(*) FROM offices WHERE status = 'Pending'").fetchone()[0]
        counts = {
            problem: connection.execute(
                "SELECT COUNT(*) FROM reports WHERE problem_type = ?", (problem,)
            ).fetchone()[0]
            for problem in PROBLEM_DEPARTMENTS
        }
        pending_offices = [
            dict(row)
            for row in connection.execute(
                "SELECT * FROM offices WHERE status = 'Pending' ORDER BY id"
            ).fetchall()
        ]
        office_accounts = [
            dict(row)
            for row in connection.execute(
                """
                SELECT o.id, o.name, o.email, o.department, o.status
                FROM offices o JOIN users u ON u.office_id = o.id
                WHERE u.role = 'office'
                ORDER BY o.name, o.email
                """
            ).fetchall()
        ]
        all_reports = [
            dict(row)
            for row in connection.execute(
                """
                SELECT r.*, o.name AS office_name FROM reports r
                LEFT JOIN offices o ON o.id = r.office_id
                ORDER BY r.created_at DESC
                """
            ).fetchall()
        ]
        escalated = []
        for report in all_reports:
            report["priority_score"], report["priority_level"], report["priority_reasons"] = calculate_priority(report, now)
            report["escalation_reason"] = escalation_reason(
                report["status"], report["created_at"], report["updated_at"], now
            )
            if report["escalation_reason"]:
                escalated.append(report)
                existing = connection.execute(
                    """
                    SELECT id FROM escalation_logs
                    WHERE report_id = ? AND resolved_at IS NULL
                    """,
                    (report["id"],),
                ).fetchone()
                if not existing:
                    created_at = now.isoformat()
                    connection.execute(
                        """
                        INSERT INTO escalation_logs (report_id, office_id, escalation_reason, created_at)
                        VALUES (?, ?, ?, ?)
                        """,
                        (report["id"], report["office_id"], report["escalation_reason"], created_at),
                    )
                    for admin in connection.execute("SELECT id FROM users WHERE role = 'admin'").fetchall():
                        connection.execute(
                            """
                            INSERT INTO notifications (user_id, report_id, message, created_at)
                            VALUES (?, ?, ?, ?)
                            """,
                            (admin["id"], report["id"], f"Report #{report['id']} needs attention: {report['escalation_reason']}.", created_at),
                        )
        pending_verifications = [
            dict(row)
            for row in connection.execute(
                """
                SELECT v.*, r.problem_type, r.address_text, r.office_id, r.title
                FROM repair_verifications v JOIN reports r ON r.id = v.report_id
                WHERE v.admin_decision = 'Pending' ORDER BY v.created_at
                """
            ).fetchall()
        ]
        department_counts = {
            department: connection.execute(
                "SELECT COUNT(*) FROM reports WHERE department = ?", (department,)
            ).fetchone()[0]
            for department in DEPARTMENTS
        }
        status_counts = {
            status: connection.execute(
                "SELECT COUNT(*) FROM reports WHERE status = ?", (status,)
            ).fetchone()[0]
            for status in STATUS_ORDER
        }
        trend_counts = {
            row["month"]: row["count"]
            for row in connection.execute(
                """
                SELECT substr(created_at, 1, 7) AS month, COUNT(*) AS count
                FROM reports GROUP BY substr(created_at, 1, 7)
                ORDER BY month DESC LIMIT 12
                """
            ).fetchall()
        }
        resolutions = connection.execute(
            "SELECT created_at, fixed_at FROM reports WHERE status = 'Fixed' AND fixed_at IS NOT NULL"
        ).fetchall()
        resolution_hours = []
        for row in resolutions:
            start = datetime.fromisoformat(row["created_at"])
            end = datetime.fromisoformat(row["fixed_at"])
            resolution_hours.append(max(0.0, (end - start).total_seconds() / 3600))
        average_resolution_hours = (
            round(sum(resolution_hours) / len(resolution_hours), 1) if resolution_hours else None
        )
    return page(
        request,
        "admin.html",
        total=total,
        open_count=total - fixed,
        fixed=fixed,
        unassigned=unassigned,
        pending_count=pending_count,
        problem_counts=counts,
        pending_offices=pending_offices,
        office_accounts=office_accounts,
        password_reset=bool(password_reset),
        department_counts=department_counts,
        status_counts=status_counts,
        trend_counts=dict(sorted(trend_counts.items())),
        all_reports=all_reports,
        escalated=escalated,
        pending_verifications=pending_verifications,
        average_resolution_hours=average_resolution_hours,
    )


@app.post(
    "/admin/offices/{office_id}/reset-password",
    dependencies=[Depends(csrf_protect)],
)
def reset_office_password(
    request: FastAPIRequest,
    office_id: int,
    temporary_password: str = Form(...),
):
    admin = require_user(request, "admin")
    if len(temporary_password) < 8 or len(temporary_password) > 128:
        raise HTTPException(
            status_code=400,
            detail="Temporary password must be between 8 and 128 characters.",
        )
    changed_at = datetime.now(timezone.utc).isoformat()
    with db_connection() as connection:
        office_user = connection.execute(
            """
            SELECT u.id FROM users u
            JOIN offices o ON o.id = u.office_id
            WHERE o.id = ? AND u.role = 'office'
            """,
            (office_id,),
        ).fetchone()
        if not office_user:
            raise HTTPException(status_code=404, detail="Office account not found.")
        connection.execute(
            """
            UPDATE users
            SET password_hash = ?, must_change_password = 1
            WHERE id = ? AND role = 'office'
            """,
            (hash_password(temporary_password), office_user["id"]),
        )
        connection.execute(
            """
            INSERT INTO notifications (user_id, message, created_at)
            VALUES (?, ?, ?)
            """,
            (
                office_user["id"],
                f"Your password was reset by city admin {admin['username']}. Sign in with the temporary password and change it.",
                changed_at,
            ),
        )
    return RedirectResponse("/admin?password_reset=1", status_code=303)


@app.post("/admin/offices/{office_id}/{decision}", dependencies=[Depends(csrf_protect)])
def decide_office(request: FastAPIRequest, office_id: int, decision: str):
    require_user(request, "admin")
    if decision not in ("approve", "reject"):
        raise HTTPException(status_code=400, detail="Choose approve or reject.")
    with db_connection() as connection:
        office = connection.execute(
            "SELECT id FROM offices WHERE id = ? AND status = 'Pending'", (office_id,)
        ).fetchone()
        if office:
            status = "Approved" if decision == "approve" else "Rejected"
            connection.execute("UPDATE offices SET status = ? WHERE id = ?", (status, office_id))
    return RedirectResponse("/admin", status_code=303)


@app.post("/admin/verifications/{verification_id}", dependencies=[Depends(csrf_protect)])
def review_verification(
    request: FastAPIRequest,
    verification_id: int,
    decision: str = Form(...),
    remarks: str = Form(""),
):
    user = require_user(request, "admin")
    if decision not in ("approve_reopen", "reject") or len(remarks.strip()) > 1000:
        raise HTTPException(status_code=400, detail="Choose a valid decision and keep remarks under 1,000 characters.")
    reviewed_at = datetime.now(timezone.utc).isoformat()
    with db_connection() as connection:
        verification = connection.execute(
            """
            SELECT v.*, r.office_id, r.status FROM repair_verifications v
            JOIN reports r ON r.id = v.report_id
            WHERE v.id = ? AND v.admin_decision = 'Pending'
            """,
            (verification_id,),
        ).fetchone()
        if not verification:
            raise HTTPException(status_code=404, detail="Verification request not found.")
        outcome = "Reopen approved" if decision == "approve_reopen" else "Rejected"
        connection.execute(
            """
            UPDATE repair_verifications
            SET admin_decision = ?, remarks = ?, reviewed_at = ? WHERE id = ?
            """,
            (outcome, remarks.strip(), reviewed_at, verification_id),
        )
        if decision == "approve_reopen":
            connection.execute(
                "UPDATE reports SET followup_open = 1, followup_status = 'Received' WHERE id = ?",
                (verification["report_id"],),
            )
            connection.execute(
                """
                INSERT INTO complaint_history
                    (report_id, old_status, new_status, changed_by, remarks, created_at)
                VALUES (?, 'Fixed', 'Fixed (follow-up Received)', ?, ?, ?)
                """,
                (verification["report_id"], user["username"], remarks.strip() or "Admin approved follow-up after citizen report.", reviewed_at),
            )
            if verification["office_id"]:
                for office_user in connection.execute(
                    "SELECT id FROM users WHERE office_id = ?", (verification["office_id"],)
                ).fetchall():
                    connection.execute(
                        """
                        INSERT INTO notifications (user_id, report_id, message, created_at)
                        VALUES (?, ?, ?, ?)
                        """,
                        (office_user["id"], verification["report_id"], "A citizen follow-up was approved. Please inspect the report again.", reviewed_at),
                    )
    return RedirectResponse("/admin", status_code=303)


@app.get("/notifications", response_class=HTMLResponse)
def notifications_page(request: FastAPIRequest):
    user = require_user(request)
    with db_connection() as connection:
        notifications = [
            dict(item)
            for item in connection.execute(
                """
                SELECT id, report_id, message, is_read, created_at
                FROM notifications WHERE user_id = ? ORDER BY id DESC LIMIT 100
                """,
                (user["id"],),
            ).fetchall()
        ]
    return page(request, "notifications.html", notifications=notifications)


@app.post("/notifications/read", dependencies=[Depends(csrf_protect)])
def mark_notifications_read(request: FastAPIRequest):
    user = require_user(request)
    with db_connection() as connection:
        connection.execute("UPDATE notifications SET is_read = 1 WHERE user_id = ?", (user["id"],))
    return RedirectResponse("/notifications", status_code=303)


@app.exception_handler(HTTPException)
async def http_error_page(request: FastAPIRequest, exc: HTTPException):
    if request.url.path.startswith("/api/"):
        return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)
    return templates.TemplateResponse(
        request=request,
        name="error.html",
        context={"request": request, "status": exc.status_code, "message": exc.detail},
        status_code=exc.status_code,
    )

