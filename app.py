"""
SkillSwap - Student Skill Exchange Platform
=============================================
A Flask + SQLite web app that lets students offer skills they know and
find other students who can teach them skills they want to learn.

Run with:  python app.py
Then visit http://127.0.0.1:5000
"""

import os
import time
import sqlite3
from functools import wraps

from flask import (
    Flask, render_template, request, redirect,
    url_for, session, flash, g, jsonify
)
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename

# -----------------------------------------------------------------------
# App configuration
# -----------------------------------------------------------------------
app = Flask(__name__)
app.secret_key = "skillswap-dev-secret-key-change-in-production"  # used to sign session cookies

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATABASE = os.path.join(BASE_DIR, "database.db")
UPLOAD_FOLDER = os.path.join(BASE_DIR, "static", "images", "uploads")
ALLOWED_EXTENSIONS = {"png", "jpg", "jpeg", "gif", "webp"}

app.config["UPLOAD_FOLDER"] = UPLOAD_FOLDER
app.config["MAX_CONTENT_LENGTH"] = 5 * 1024 * 1024  # 5 MB max upload size

os.makedirs(UPLOAD_FOLDER, exist_ok=True)

# Departments / years offered in dropdowns across the app
DEPARTMENTS = [
    "Computer Science", "Information Technology", "Electronics",
    "Mechanical", "Civil", "Electrical", "Business Administration",
    "Design", "Mathematics", "Other"
]
YEARS = ["1st Year", "2nd Year", "3rd Year", "4th Year", "Postgraduate"]


# -----------------------------------------------------------------------
# Database helpers
# -----------------------------------------------------------------------
def get_db():
    """Return a SQLite connection stored on the Flask 'g' object so that
    only one connection is opened per request."""
    db = getattr(g, "_database", None)
    if db is None:
        db = g._database = sqlite3.connect(DATABASE)
        db.row_factory = sqlite3.Row  # rows behave like dictionaries
        db.execute("PRAGMA foreign_keys = ON")
    return db


@app.teardown_appcontext
def close_db(exception=None):
    """Close the database connection at the end of every request."""
    db = getattr(g, "_database", None)
    if db is not None:
        db.close()


def init_db():
    """Create all tables if they do not already exist. Safe to call
    every time the app starts (CREATE TABLE IF NOT EXISTS)."""
    conn = sqlite3.connect(DATABASE)
    conn.execute("PRAGMA foreign_keys = ON")
    cur = conn.cursor()

    # ---- Users table -----------------------------------------------
    cur.execute("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            email TEXT UNIQUE NOT NULL,
            password TEXT NOT NULL,
            department TEXT,
            year TEXT,
            bio TEXT,
            profile_picture TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

    # ---- Skills table (offered or wanted) ---------------------------
    cur.execute("""
        CREATE TABLE IF NOT EXISTS skills (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            skill_name TEXT NOT NULL,
            skill_type TEXT NOT NULL CHECK(skill_type IN ('offered', 'wanted')),
            FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE
        )
    """)

    # ---- Requests table (skill-swap requests between students) -----
    cur.execute("""
        CREATE TABLE IF NOT EXISTS requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sender_id INTEGER NOT NULL,
            receiver_id INTEGER NOT NULL,
            skill_offered TEXT,
            skill_wanted TEXT,
            status TEXT NOT NULL DEFAULT 'pending'
                CHECK(status IN ('pending', 'accepted', 'rejected', 'completed')),
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (sender_id) REFERENCES users (id) ON DELETE CASCADE,
            FOREIGN KEY (receiver_id) REFERENCES users (id) ON DELETE CASCADE
        )
    """)

    # ---- Ratings table (feedback after a completed swap) -----------
    cur.execute("""
        CREATE TABLE IF NOT EXISTS ratings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            giver_id INTEGER NOT NULL,
            receiver_id INTEGER NOT NULL,
            request_id INTEGER,
            stars INTEGER NOT NULL CHECK(stars BETWEEN 1 AND 5),
            feedback TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (giver_id) REFERENCES users (id) ON DELETE CASCADE,
            FOREIGN KEY (receiver_id) REFERENCES users (id) ON DELETE CASCADE,
            FOREIGN KEY (request_id) REFERENCES requests (id) ON DELETE SET NULL
        )
    """)

    # ---- Teams table (for hackathons / competitions) ----------------
    cur.execute("""
        CREATE TABLE IF NOT EXISTS teams (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            description TEXT,
            team_type TEXT NOT NULL DEFAULT 'other'
                CHECK(team_type IN ('hackathon', 'coding_competition', 'project', 'other')),
            creator_id INTEGER NOT NULL,
            max_members INTEGER DEFAULT 4,
            event_date TEXT,
            status TEXT DEFAULT 'open' CHECK(status IN ('open', 'closed')),
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (creator_id) REFERENCES users (id) ON DELETE CASCADE
        )
    """)

    # ---- Team members table -----------------------------------------
    cur.execute("""
        CREATE TABLE IF NOT EXISTS team_members (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            team_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            role TEXT DEFAULT 'member' CHECK(role IN ('leader', 'member')),
            status TEXT DEFAULT 'pending' CHECK(status IN ('pending', 'accepted', 'rejected')),
            joined_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (team_id) REFERENCES teams (id) ON DELETE CASCADE,
            FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE,
            UNIQUE(team_id, user_id)
        )
    """)

    conn.commit()
    conn.close()


# -----------------------------------------------------------------------
# Small data-access helpers used across multiple routes
# -----------------------------------------------------------------------
def get_user(user_id):
    """Fetch a single user row by id."""
    return get_db().execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()


def get_skills(user_id, skill_type=None):
    """Fetch a user's skills, optionally filtered by 'offered' / 'wanted'."""
    db = get_db()
    if skill_type:
        return db.execute(
            "SELECT * FROM skills WHERE user_id = ? AND skill_type = ? ORDER BY skill_name",
            (user_id, skill_type)
        ).fetchall()
    return db.execute(
        "SELECT * FROM skills WHERE user_id = ? ORDER BY skill_type, skill_name", (user_id,)
    ).fetchall()


def get_rating_stats(user_id):
    """Return (average_rating, total_ratings) for a user, rounded to 1 decimal."""
    row = get_db().execute(
        "SELECT AVG(stars) AS avg_stars, COUNT(*) AS total FROM ratings WHERE receiver_id = ?",
        (user_id,)
    ).fetchone()
    avg = round(row["avg_stars"], 1) if row["avg_stars"] else 0
    return avg, row["total"]


def compute_matches(user_id):
    """
    The SkillSwap matching algorithm.

    A 'perfect match' happens when:
        - the other student offers something the current user wants, AND
        - the other student wants something the current user offers
    (i.e. both sides benefit -- a true two-way skill swap)

    A 'partial match' happens when only one of those directions is true
    (the other student can teach the current user something, but the
    current user doesn't currently offer anything they're looking for).

    Returns: (perfect_matches, partial_matches) -- both lists of dicts:
        {'user': <row>, 'they_teach_me': set(), 'i_teach_them': set(),
         'avg_rating': float, 'total_ratings': int}
    """
    db = get_db()

    my_offered = {
        r["skill_name"].strip().lower()
        for r in db.execute(
            "SELECT skill_name FROM skills WHERE user_id=? AND skill_type='offered'", (user_id,)
        )
    }
    my_wanted = {
        r["skill_name"].strip().lower()
        for r in db.execute(
            "SELECT skill_name FROM skills WHERE user_id=? AND skill_type='wanted'", (user_id,)
        )
    }

    other_ids = [
        r["user_id"] for r in db.execute(
            "SELECT DISTINCT user_id FROM skills WHERE user_id != ?", (user_id,)
        )
    ]

    perfect, partial = [], []

    for other_id in other_ids:
        other_offered_rows = db.execute(
            "SELECT skill_name FROM skills WHERE user_id=? AND skill_type='offered'", (other_id,)
        ).fetchall()
        other_wanted_rows = db.execute(
            "SELECT skill_name FROM skills WHERE user_id=? AND skill_type='wanted'", (other_id,)
        ).fetchall()

        other_offered = {r["skill_name"].strip().lower() for r in other_offered_rows}
        other_wanted = {r["skill_name"].strip().lower() for r in other_wanted_rows}

        they_teach_me = my_wanted & other_offered   # skills I want that they can teach
        i_teach_them = my_offered & other_wanted     # skills they want that I can teach

        if not they_teach_me:
            continue  # not relevant to me at all

        other_user = get_user(other_id)
        avg_rating, total_ratings = get_rating_stats(other_id)
        entry = {
            "user": other_user,
            "they_teach_me": sorted(they_teach_me),
            "i_teach_them": sorted(i_teach_them),
            "avg_rating": avg_rating,
            "total_ratings": total_ratings,
        }

        if they_teach_me and i_teach_them:
            perfect.append(entry)
        else:
            partial.append(entry)

    return perfect, partial


def allowed_file(filename):
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS


# -----------------------------------------------------------------------
# Auth decorator
# -----------------------------------------------------------------------
def login_required(view_func):
    """Redirect to the login page if no user is logged in."""
    @wraps(view_func)
    def wrapped(*args, **kwargs):
        if "user_id" not in session:
            flash("Please log in to continue.", "warning")
            return redirect(url_for("login"))
        return view_func(*args, **kwargs)
    return wrapped


# -----------------------------------------------------------------------
# Context processor -- makes a few things available in every template
# -----------------------------------------------------------------------
@app.context_processor
def inject_globals():
    pending_count = 0
    if "user_id" in session:
        row = get_db().execute(
            "SELECT COUNT(*) AS c FROM requests WHERE receiver_id=? AND status='pending'",
            (session["user_id"],)
        ).fetchone()
        pending_count = row["c"]
    return {
        "logged_in": "user_id" in session,
        "session_user_name": session.get("user_name"),
        "pending_count": pending_count,
        "DEPARTMENTS": DEPARTMENTS,
        "YEARS": YEARS,
    }


@app.template_filter("initials")
def initials_filter(name):
    """Turn 'Tejas Patel' into 'TP' for avatar placeholders."""
    if not name:
        return "?"
    parts = name.strip().split()
    if len(parts) == 1:
        return parts[0][:2].upper()
    return (parts[0][0] + parts[-1][0]).upper()


@app.template_filter("avatar_color")
def avatar_color_filter(user_id):
    """Pick a deterministic color from a small palette based on user id,
    so each student gets a consistent avatar background."""
    palette = ["#2563eb", "#0ea5e9", "#0891b2", "#4f46e5", "#7c3aed", "#0d9488"]
    try:
        return palette[int(user_id) % len(palette)]
    except (ValueError, TypeError):
        return palette[0]


# -----------------------------------------------------------------------
# Routes -- Public pages
# -----------------------------------------------------------------------
@app.route("/")
def index():
    if "user_id" in session:
        return redirect(url_for("dashboard"))
    return render_template("index.html")


@app.route("/register", methods=["GET", "POST"])
def register():
    if "user_id" in session:
        return redirect(url_for("dashboard"))

    if request.method == "POST":
        name = request.form.get("name", "").strip()
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        confirm_password = request.form.get("confirm_password", "")
        department = request.form.get("department", "").strip()
        year = request.form.get("year", "").strip()

        errors = []
        if not name or not email or not password:
            errors.append("Please fill in all required fields.")
        if password and len(password) < 6:
            errors.append("Password must be at least 6 characters long.")
        if password != confirm_password:
            errors.append("Passwords do not match.")

        if not errors:
            existing = get_db().execute(
                "SELECT id FROM users WHERE email = ?", (email,)
            ).fetchone()
            if existing:
                errors.append("An account with this email already exists.")

        if errors:
            for e in errors:
                flash(e, "danger")
            return render_template("register.html", form_data=request.form)

        # Hash the password before storing it -- never store plain text passwords
        hashed_password = generate_password_hash(password)
        db = get_db()
        db.execute(
            "INSERT INTO users (name, email, password, department, year) VALUES (?, ?, ?, ?, ?)",
            (name, email, hashed_password, department, year)
        )
        db.commit()

        flash("Account created successfully! Please log in.", "success")
        return redirect(url_for("login"))

    return render_template("register.html", form_data={})


@app.route("/login", methods=["GET", "POST"])
def login():
    if "user_id" in session:
        return redirect(url_for("dashboard"))

    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")

        user = get_db().execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()

        if user and check_password_hash(user["password"], password):
            session["user_id"] = user["id"]
            session["user_name"] = user["name"]
            flash(f"Welcome back, {user['name']}!", "success")
            next_page = request.args.get("next")
            return redirect(next_page or url_for("dashboard"))

        flash("Invalid email or password.", "danger")

    return render_template("login.html")


@app.route("/logout")
def logout():
    session.clear()
    flash("You have been logged out.", "info")
    return redirect(url_for("index"))


# -----------------------------------------------------------------------
# Routes -- Dashboard
# -----------------------------------------------------------------------
@app.route("/dashboard")
@login_required
def dashboard():
    uid = session["user_id"]
    user = get_user(uid)

    skills_offered = get_skills(uid, "offered")
    skills_wanted = get_skills(uid, "wanted")

    perfect_matches, partial_matches = compute_matches(uid)

    pending_received = get_db().execute(
        "SELECT COUNT(*) AS c FROM requests WHERE receiver_id=? AND status='pending'", (uid,)
    ).fetchone()["c"]

    avg_rating, total_ratings = get_rating_stats(uid)

    return render_template(
        "dashboard.html",
        user=user,
        skills_offered=skills_offered,
        skills_wanted=skills_wanted,
        perfect_matches=perfect_matches[:3],
        partial_matches=partial_matches[:3],
        total_matches=len(perfect_matches) + len(partial_matches),
        pending_received=pending_received,
        avg_rating=avg_rating,
        total_ratings=total_ratings,
    )


# -----------------------------------------------------------------------
# Routes -- Profile
# -----------------------------------------------------------------------
@app.route("/profile", methods=["GET", "POST"])
@login_required
def profile():
    uid = session["user_id"]
    db = get_db()

    if request.method == "POST":
        name = request.form.get("name", "").strip()
        department = request.form.get("department", "").strip()
        year = request.form.get("year", "").strip()
        bio = request.form.get("bio", "").strip()

        if not name:
            flash("Name cannot be empty.", "danger")
            return redirect(url_for("profile"))

        # Handle optional profile picture upload
        picture_file = request.files.get("profile_picture")
        new_filename = None
        if picture_file and picture_file.filename:
            if allowed_file(picture_file.filename):
                ext = picture_file.filename.rsplit(".", 1)[1].lower()
                new_filename = secure_filename(f"user{uid}_{int(time.time())}.{ext}")
                picture_file.save(os.path.join(app.config["UPLOAD_FOLDER"], new_filename))
            else:
                flash("Profile picture must be a PNG, JPG, GIF, or WEBP file.", "warning")

        if new_filename:
            db.execute(
                "UPDATE users SET name=?, department=?, year=?, bio=?, profile_picture=? WHERE id=?",
                (name, department, year, bio, new_filename, uid)
            )
        else:
            db.execute(
                "UPDATE users SET name=?, department=?, year=?, bio=? WHERE id=?",
                (name, department, year, bio, uid)
            )
        db.commit()
        session["user_name"] = name
        flash("Profile updated successfully!", "success")
        return redirect(url_for("profile"))

    user = get_user(uid)
    skills_offered = get_skills(uid, "offered")
    skills_wanted = get_skills(uid, "wanted")
    avg_rating, total_ratings = get_rating_stats(uid)
    recent_feedback = db.execute(
        """SELECT ratings.*, users.name AS giver_name FROM ratings
           JOIN users ON ratings.giver_id = users.id
           WHERE ratings.receiver_id = ? ORDER BY ratings.created_at DESC LIMIT 5""",
        (uid,)
    ).fetchall()

    return render_template(
        "profile.html",
        user=user,
        skills_offered=skills_offered,
        skills_wanted=skills_wanted,
        avg_rating=avg_rating,
        total_ratings=total_ratings,
        recent_feedback=recent_feedback,
    )


# -----------------------------------------------------------------------
# Routes -- Skills management (add / delete)
# -----------------------------------------------------------------------
@app.route("/skills/add", methods=["POST"])
@login_required
def add_skill():
    skill_name = request.form.get("skill_name", "").strip()
    skill_type = request.form.get("skill_type", "")

    if not skill_name or skill_type not in ("offered", "wanted"):
        flash("Please provide a valid skill name.", "danger")
    else:
        db = get_db()
        # avoid exact duplicate entries for the same user
        dup = db.execute(
            "SELECT id FROM skills WHERE user_id=? AND skill_type=? AND LOWER(skill_name)=LOWER(?)",
            (session["user_id"], skill_type, skill_name)
        ).fetchone()
        if dup:
            flash("You've already added that skill.", "warning")
        else:
            db.execute(
                "INSERT INTO skills (user_id, skill_name, skill_type) VALUES (?, ?, ?)",
                (session["user_id"], skill_name, skill_type)
            )
            db.commit()
            flash("Skill added!", "success")

    return redirect(request.referrer or url_for("dashboard"))


@app.route("/skills/delete/<int:skill_id>", methods=["POST"])
@login_required
def delete_skill(skill_id):
    db = get_db()
    db.execute(
        "DELETE FROM skills WHERE id=? AND user_id=?", (skill_id, session["user_id"])
    )
    db.commit()
    flash("Skill removed.", "info")
    return redirect(request.referrer or url_for("dashboard"))


# -----------------------------------------------------------------------
# Routes -- Search
# -----------------------------------------------------------------------
@app.route("/search")
@login_required
def search():
    skill_q = request.args.get("skill", "").strip()
    dept_q = request.args.get("department", "").strip()
    year_q = request.args.get("year", "").strip()
    uid = session["user_id"]

    db = get_db()
    query = """
        SELECT DISTINCT u.* FROM users u
        LEFT JOIN skills s ON u.id = s.user_id
        WHERE u.id != ?
    """
    params = [uid]

    if skill_q:
        query += " AND s.skill_name LIKE ?"
        params.append(f"%{skill_q}%")
    if dept_q:
        query += " AND u.department = ?"
        params.append(dept_q)
    if year_q:
        query += " AND u.year = ?"
        params.append(year_q)

    query += " ORDER BY u.name"
    results_raw = db.execute(query, params).fetchall()

    # attach each matching user's offered/wanted skills + rating for display
    results = []
    for u in results_raw:
        avg_rating, total_ratings = get_rating_stats(u["id"])
        results.append({
            "user": u,
            "offered": get_skills(u["id"], "offered"),
            "wanted": get_skills(u["id"], "wanted"),
            "avg_rating": avg_rating,
            "total_ratings": total_ratings,
        })

    searched = bool(skill_q or dept_q or year_q)

    return render_template(
        "search.html",
        results=results,
        skill_q=skill_q,
        dept_q=dept_q,
        year_q=year_q,
        searched=searched,
        my_offered=get_skills(uid, "offered"),
    )


# -----------------------------------------------------------------------
# Routes -- Matches
# -----------------------------------------------------------------------
@app.route("/matches")
@login_required
def matches():
    uid = session["user_id"]
    perfect_matches, partial_matches = compute_matches(uid)
    return render_template(
        "matches.html",
        perfect_matches=perfect_matches,
        partial_matches=partial_matches,
        my_offered=get_skills(uid, "offered"),
    )


# -----------------------------------------------------------------------
# Routes -- Requests (send / accept / reject / complete)
# -----------------------------------------------------------------------
@app.route("/requests")
@login_required
def requests_page():
    uid = session["user_id"]
    db = get_db()

    received = db.execute(
        """SELECT r.*, u.name AS other_name, u.id AS other_id,
                  u.profile_picture AS other_picture
           FROM requests r JOIN users u ON r.sender_id = u.id
           WHERE r.receiver_id = ? ORDER BY r.created_at DESC""",
        (uid,)
    ).fetchall()

    sent = db.execute(
        """SELECT r.*, u.name AS other_name, u.id AS other_id,
                  u.profile_picture AS other_picture
           FROM requests r JOIN users u ON r.receiver_id = u.id
           WHERE r.sender_id = ? ORDER BY r.created_at DESC""",
        (uid,)
    ).fetchall()

    # figure out which completed requests this user has already rated
    rated_ids = {
        row["request_id"] for row in db.execute(
            "SELECT request_id FROM ratings WHERE giver_id=?", (uid,)
        ).fetchall()
    }

    return render_template(
        "requests.html",
        received=received,
        sent=sent,
        rated_ids=rated_ids,
    )


@app.route("/requests/send", methods=["POST"])
@login_required
def send_request():
    uid = session["user_id"]
    receiver_id = request.form.get("receiver_id", type=int)
    skill_offered = request.form.get("skill_offered", "").strip()
    skill_wanted = request.form.get("skill_wanted", "").strip()

    if not receiver_id or receiver_id == uid:
        flash("Invalid swap request.", "danger")
        return redirect(request.referrer or url_for("dashboard"))

    db = get_db()
    existing = db.execute(
        """SELECT id FROM requests WHERE sender_id=? AND receiver_id=? AND status='pending'""",
        (uid, receiver_id)
    ).fetchone()
    if existing:
        flash("You already have a pending request with this student.", "warning")
    else:
        db.execute(
            """INSERT INTO requests (sender_id, receiver_id, skill_offered, skill_wanted, status)
               VALUES (?, ?, ?, ?, 'pending')""",
            (uid, receiver_id, skill_offered, skill_wanted)
        )
        db.commit()
        flash("Swap request sent!", "success")

    return redirect(request.referrer or url_for("dashboard"))


@app.route("/requests/respond/<int:req_id>", methods=["POST"])
@login_required
def respond_request(req_id):
    action = request.form.get("action")
    status = "accepted" if action == "accept" else "rejected"

    db = get_db()
    db.execute(
        "UPDATE requests SET status=? WHERE id=? AND receiver_id=?",
        (status, req_id, session["user_id"])
    )
    db.commit()
    flash(f"Request {status}.", "success" if status == "accepted" else "info")
    return redirect(url_for("requests_page"))


@app.route("/requests/complete/<int:req_id>", methods=["POST"])
@login_required
def complete_request(req_id):
    uid = session["user_id"]
    db = get_db()
    db.execute(
        """UPDATE requests SET status='completed'
           WHERE id=? AND (sender_id=? OR receiver_id=?) AND status='accepted'""",
        (req_id, uid, uid)
    )
    db.commit()
    flash("Swap marked as completed! You can now rate your partner.", "success")
    return redirect(url_for("requests_page"))


# -----------------------------------------------------------------------
# Routes -- Ratings
# -----------------------------------------------------------------------
@app.route("/ratings/add", methods=["POST"])
@login_required
def add_rating():
    uid = session["user_id"]
    receiver_id = request.form.get("receiver_id", type=int)
    request_id = request.form.get("request_id", type=int)
    stars = request.form.get("stars", type=int)
    feedback = request.form.get("feedback", "").strip()

    if not receiver_id or not stars or stars < 1 or stars > 5:
        flash("Please provide a valid star rating.", "danger")
        return redirect(url_for("requests_page"))

    db = get_db()
    already = db.execute(
        "SELECT id FROM ratings WHERE giver_id=? AND request_id=?", (uid, request_id)
    ).fetchone()

    if already:
        flash("You've already rated this swap.", "warning")
    else:
        db.execute(
            """INSERT INTO ratings (giver_id, receiver_id, request_id, stars, feedback)
               VALUES (?, ?, ?, ?, ?)""",
            (uid, receiver_id, request_id, stars, feedback)
        )
        db.commit()
        flash("Thanks for your feedback!", "success")

    return redirect(url_for("requests_page"))


# -----------------------------------------------------------------------
# Routes -- Teams
# -----------------------------------------------------------------------
TEAM_TYPES = {
    "hackathon": "Hackathon",
    "coding_competition": "Coding Competition",
    "project": "Project",
    "other": "Other",
}


def get_team_member_count(team_id):
    """Return number of accepted members (including leader) in a team."""
    row = get_db().execute(
        "SELECT COUNT(*) AS c FROM team_members WHERE team_id=? AND status='accepted'",
        (team_id,)
    ).fetchone()
    return row["c"]


@app.route("/teams")
@login_required
def teams():
    uid = session["user_id"]
    db = get_db()
    filter_type = request.args.get("type", "")
    filter_status = request.args.get("status", "open")

    query = """
        SELECT t.*, u.name AS creator_name,
               (SELECT COUNT(*) FROM team_members tm
                WHERE tm.team_id=t.id AND tm.status='accepted') AS member_count
        FROM teams t
        JOIN users u ON u.id = t.creator_id
        WHERE 1=1
    """
    params = []
    if filter_type:
        query += " AND t.team_type = ?"
        params.append(filter_type)
    if filter_status:
        query += " AND t.status = ?"
        params.append(filter_status)
    query += " ORDER BY t.created_at DESC"

    all_teams = db.execute(query, params).fetchall()

    # teams user is a member of (accepted)
    my_team_ids = {
        r["team_id"] for r in db.execute(
            "SELECT team_id FROM team_members WHERE user_id=? AND status='accepted'", (uid,)
        )
    }
    # teams user has a pending request for
    pending_team_ids = {
        r["team_id"] for r in db.execute(
            "SELECT team_id FROM team_members WHERE user_id=? AND status='pending'", (uid,)
        )
    }

    return render_template(
        "teams.html",
        all_teams=all_teams,
        my_team_ids=my_team_ids,
        pending_team_ids=pending_team_ids,
        TEAM_TYPES=TEAM_TYPES,
        filter_type=filter_type,
        filter_status=filter_status,
    )


@app.route("/teams/create", methods=["POST"])
@login_required
def create_team():
    uid = session["user_id"]
    name = request.form.get("name", "").strip()
    description = request.form.get("description", "").strip()
    team_type = request.form.get("team_type", "other")
    max_members = request.form.get("max_members", 4, type=int)
    event_date = request.form.get("event_date", "").strip()

    if not name:
        flash("Team name is required.", "danger")
        return redirect(url_for("teams"))

    if team_type not in TEAM_TYPES:
        team_type = "other"
    max_members = max(2, min(20, max_members))

    db = get_db()
    cur = db.execute(
        """INSERT INTO teams (name, description, team_type, creator_id, max_members, event_date)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (name, description, team_type, uid, max_members, event_date or None)
    )
    team_id = cur.lastrowid
    # creator is automatically an accepted leader
    db.execute(
        "INSERT INTO team_members (team_id, user_id, role, status) VALUES (?, ?, 'leader', 'accepted')",
        (team_id, uid)
    )
    db.commit()
    flash(f'Team "{name}" created successfully!', "success")
    return redirect(url_for("team_detail", team_id=team_id))


@app.route("/teams/<int:team_id>")
@login_required
def team_detail(team_id):
    uid = session["user_id"]
    db = get_db()

    team = db.execute(
        """SELECT t.*, u.name AS creator_name
           FROM teams t JOIN users u ON u.id = t.creator_id
           WHERE t.id = ?""",
        (team_id,)
    ).fetchone()

    if not team:
        flash("Team not found.", "danger")
        return redirect(url_for("teams"))

    # all accepted members with user info
    members = db.execute(
        """SELECT tm.*, u.name, u.department, u.year, u.profile_picture, u.id AS uid
           FROM team_members tm JOIN users u ON u.id = tm.user_id
           WHERE tm.team_id = ? AND tm.status = 'accepted'
           ORDER BY tm.role DESC, tm.joined_at""",
        (team_id,)
    ).fetchall()

    # pending join requests (only visible to leader)
    pending_requests = db.execute(
        """SELECT tm.*, u.name, u.department, u.year, u.profile_picture, u.id AS uid
           FROM team_members tm JOIN users u ON u.id = tm.user_id
           WHERE tm.team_id = ? AND tm.status = 'pending'
           ORDER BY tm.joined_at""",
        (team_id,)
    ).fetchall()

    member_count = len(members)
    is_leader = team["creator_id"] == uid
    my_membership = db.execute(
        "SELECT * FROM team_members WHERE team_id=? AND user_id=?", (team_id, uid)
    ).fetchone()

    return render_template(
        "team_detail.html",
        team=team,
        members=members,
        pending_requests=pending_requests,
        member_count=member_count,
        is_leader=is_leader,
        my_membership=my_membership,
        TEAM_TYPES=TEAM_TYPES,
    )


@app.route("/teams/<int:team_id>/join", methods=["POST"])
@login_required
def join_team(team_id):
    uid = session["user_id"]
    db = get_db()

    team = db.execute("SELECT * FROM teams WHERE id=?", (team_id,)).fetchone()
    if not team:
        flash("Team not found.", "danger")
        return redirect(url_for("teams"))

    if team["status"] == "closed":
        flash("This team is no longer accepting members.", "warning")
        return redirect(url_for("team_detail", team_id=team_id))

    member_count = get_team_member_count(team_id)
    if member_count >= team["max_members"]:
        flash("This team is already full.", "warning")
        return redirect(url_for("team_detail", team_id=team_id))

    existing = db.execute(
        "SELECT * FROM team_members WHERE team_id=? AND user_id=?", (team_id, uid)
    ).fetchone()
    if existing:
        flash("You've already sent a request or are a member.", "info")
        return redirect(url_for("team_detail", team_id=team_id))

    db.execute(
        "INSERT INTO team_members (team_id, user_id, role, status) VALUES (?, ?, 'member', 'pending')",
        (team_id, uid)
    )
    db.commit()
    flash("Join request sent! Waiting for the team leader to accept.", "success")
    return redirect(url_for("team_detail", team_id=team_id))


@app.route("/teams/<int:team_id>/respond/<int:member_user_id>", methods=["POST"])
@login_required
def respond_team_request(team_id, member_user_id):
    uid = session["user_id"]
    db = get_db()

    team = db.execute("SELECT * FROM teams WHERE id=?", (team_id,)).fetchone()
    if not team or team["creator_id"] != uid:
        flash("Not authorised.", "danger")
        return redirect(url_for("teams"))

    action = request.form.get("action")
    if action == "accept":
        member_count = get_team_member_count(team_id)
        if member_count >= team["max_members"]:
            flash("Team is already full.", "warning")
            return redirect(url_for("team_detail", team_id=team_id))
        db.execute(
            "UPDATE team_members SET status='accepted' WHERE team_id=? AND user_id=?",
            (team_id, member_user_id)
        )
        db.commit()
        flash("Member accepted!", "success")
    elif action == "reject":
        db.execute(
            "UPDATE team_members SET status='rejected' WHERE team_id=? AND user_id=?",
            (team_id, member_user_id)
        )
        db.commit()
        flash("Request declined.", "info")

    return redirect(url_for("team_detail", team_id=team_id))


@app.route("/teams/<int:team_id>/leave", methods=["POST"])
@login_required
def leave_team(team_id):
    uid = session["user_id"]
    db = get_db()
    team = db.execute("SELECT * FROM teams WHERE id=?", (team_id,)).fetchone()
    if team and team["creator_id"] == uid:
        flash("You're the team leader — you can't leave your own team. Delete it instead.", "warning")
        return redirect(url_for("team_detail", team_id=team_id))
    db.execute("DELETE FROM team_members WHERE team_id=? AND user_id=?", (team_id, uid))
    db.commit()
    flash("You've left the team.", "info")
    return redirect(url_for("teams"))


@app.route("/teams/<int:team_id>/close", methods=["POST"])
@login_required
def close_team(team_id):
    uid = session["user_id"]
    db = get_db()
    db.execute(
        "UPDATE teams SET status='closed' WHERE id=? AND creator_id=?", (team_id, uid)
    )
    db.commit()
    flash("Team is now closed to new members.", "info")
    return redirect(url_for("team_detail", team_id=team_id))


@app.route("/teams/<int:team_id>/reopen", methods=["POST"])
@login_required
def reopen_team(team_id):
    uid = session["user_id"]
    db = get_db()
    db.execute(
        "UPDATE teams SET status='open' WHERE id=? AND creator_id=?", (team_id, uid)
    )
    db.commit()
    flash("Team is now open for new members!", "success")
    return redirect(url_for("team_detail", team_id=team_id))


@app.route("/teams/<int:team_id>/delete", methods=["POST"])
@login_required
def delete_team(team_id):
    uid = session["user_id"]
    db = get_db()
    db.execute("DELETE FROM teams WHERE id=? AND creator_id=?", (team_id, uid))
    db.commit()
    flash("Team deleted.", "info")
    return redirect(url_for("teams"))


# -----------------------------------------------------------------------
# Entry point
# -----------------------------------------------------------------------
if __name__ == "__main__":
    init_db()  # make sure tables exist before the app starts handling requests
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False)
else:
    # also ensure the DB exists when imported (e.g. by a WSGI server)
    init_db()
