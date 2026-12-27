from flask import Flask, request, jsonify
from flask_cors import CORS
import hmac
import os
import re
import sqlite3
import threading
import time

app = Flask(__name__)
CORS(
    app,
    resources={r"/*": {"origins": "*"}},
    allow_headers=["Content-Type", "X-Host-Pin"],
    methods=["GET", "POST", "DELETE", "OPTIONS"],
)

DB_PATH = "/data/votes.db"
os.makedirs("/data", exist_ok=True)
DB_LOCK = threading.Lock()

HOST_PIN = os.environ.get("HOST_PIN", "")
QUESTION = "After Graduation, What's Your #1 Priority?"
OPTIONS = ["Job in Tech", "MS Abroad", "Freelancing", "Own Startup"]

DEFAULT_BLOCKED = "idiot,stupid,abuse,hate,spam,scam,trash,loser,dumb"
BLOCKED_TERMS = {
    t.strip().lower()
    for t in os.environ.get("BLOCKED_TERMS", DEFAULT_BLOCKED).split(",")
    if t.strip()
}


def has_blocked_term(text):
    norm = re.sub(r"[^a-z0-9\s]", " ", text.lower())
    return any(term in norm.split() for term in BLOCKED_TERMS)


def is_host(req):
    pin = req.headers.get("X-Host-Pin", "")
    return bool(HOST_PIN) and bool(pin) and hmac.compare_digest(pin, HOST_PIN)


def get_db():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000;")
    return conn


def is_poll_open(conn):
    row = conn.execute("SELECT value FROM settings WHERE key = 'is_open'").fetchone()
    return True if row is None else row["value"] == "1"


def init_db():
    conn = get_db()
    try:
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute(
            """CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )"""
        )
        conn.execute("INSERT OR IGNORE INTO settings (key, value) VALUES ('is_open', '1')")
        conn.execute(
            """CREATE TABLE IF NOT EXISTS votes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                device_token TEXT,
                pass_id TEXT,
                voter_name TEXT,
                option_name TEXT NOT NULL,
                created_at TEXT
            )"""
        )
        # Safe migration for earlier volume schemas
        cols = {r[1] for r in conn.execute("PRAGMA table_info(votes)").fetchall()}
        if "device_token" not in cols:
            conn.execute("ALTER TABLE votes ADD COLUMN device_token TEXT")
        if "pass_id" not in cols:
            conn.execute("ALTER TABLE votes ADD COLUMN pass_id TEXT")
        if "voter_name" not in cols:
            conn.execute("ALTER TABLE votes ADD COLUMN voter_name TEXT")
        if "created_at" not in cols:
            conn.execute("ALTER TABLE votes ADD COLUMN created_at TEXT")
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_votes_token ON votes(device_token)"
        )
        conn.commit()
    finally:
        conn.close()


init_db()


@app.route("/health", methods=["GET"])
def health():
    conn = get_db()
    try:
        open_flag = is_poll_open(conn)
    finally:
        conn.close()
    return jsonify({"status": "healthy", "service": "vote-service", "is_open": open_flag}), 200


@app.route("/votes", methods=["GET"])
def get_votes():
    token = (request.args.get("token") or "").strip()[:80]
    conn = get_db()
    try:
        rows = dict(
            conn.execute(
                "SELECT option_name, COUNT(*) FROM votes GROUP BY option_name"
            ).fetchall()
        )
        my_vote = None
        if len(token) >= 16:
            existing = conn.execute(
                "SELECT option_name FROM votes WHERE device_token = ?", (token,)
            ).fetchone()
            if existing:
                my_vote = existing["option_name"]
        open_flag = is_poll_open(conn)
    finally:
        conn.close()

    results = {opt: rows.get(opt, 0) for opt in OPTIONS}
    return jsonify({
        "question": QUESTION,
        "results": results,
        "total": sum(results.values()),
        "my_vote": my_vote,
        "is_open": open_flag,
    }), 200


@app.route("/votes", methods=["POST"])
def cast_vote():
    data = request.get_json(silent=True) or {}
    opt = data.get("option")
    token = (data.get("device_token") or "").strip()[:80]
    pass_id = (data.get("pass_id") or "").strip()[:16]
    voter_name = (data.get("voter_name") or "Guest").strip()[:30]

    if opt not in OPTIONS:
        return jsonify({"error": "Invalid option."}), 400
    if len(token) < 16:
        return jsonify({"error": "Missing device pass token."}), 400
    if has_blocked_term(voter_name):
        return jsonify({"error": "Name flagged by safety filter."}), 400

    with DB_LOCK:
        conn = get_db()
        try:
            if not is_poll_open(conn):
                return jsonify({"error": "Poll is currently closed by the Host."}), 403

            try:
                conn.execute(
                    """INSERT INTO votes (device_token, pass_id, voter_name, option_name, created_at)
                       VALUES (?, ?, ?, ?, ?)""",
                    (token, pass_id, voter_name, opt, time.strftime("%H:%M:%S")),
                )
                conn.commit()
            except sqlite3.IntegrityError:
                existing = conn.execute(
                    "SELECT option_name FROM votes WHERE device_token = ?", (token,)
                ).fetchone()
                return jsonify({
                    "error": "Already voted on this device.",
                    "my_vote": existing["option_name"] if existing else None,
                }), 409
        finally:
            conn.close()
    return jsonify({"message": f"Vote recorded for {opt}", "my_vote": opt}), 201


@app.route("/admin/voters", methods=["GET"])
def admin_voters():
    if not is_host(request):
        return jsonify({"error": "Unauthorized"}), 401
    conn = get_db()
    try:
        rows = conn.execute(
            """SELECT id, pass_id, voter_name, option_name, created_at
               FROM votes ORDER BY id DESC LIMIT 100"""
        ).fetchall()
        open_flag = is_poll_open(conn)
    finally:
        conn.close()
    return jsonify({"voters": [dict(r) for r in rows], "is_open": open_flag}), 200


@app.route("/admin/toggle", methods=["POST"])
def admin_toggle():
    if not is_host(request):
        return jsonify({"error": "Unauthorized"}), 401
    with DB_LOCK:
        conn = get_db()
        try:
            new_val = "0" if is_poll_open(conn) else "1"
            conn.execute(
                "INSERT OR REPLACE INTO settings (key, value) VALUES ('is_open', ?)", (new_val,)
            )
            conn.commit()
        finally:
            conn.close()
    return jsonify({"is_open": new_val == "1"}), 200


@app.route("/admin/reset", methods=["POST"])
def admin_reset():
    if not is_host(request):
        return jsonify({"error": "Unauthorized"}), 401
    with DB_LOCK:
        conn = get_db()
        try:
            conn.execute("DELETE FROM votes")
            conn.commit()
        finally:
            conn.close()
    return jsonify({"reset": True}), 200


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5001, threaded=True)