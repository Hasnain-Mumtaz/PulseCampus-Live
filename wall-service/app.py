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

DB_PATH = "/data/wall.db"
os.makedirs("/data", exist_ok=True)
DB_LOCK = threading.Lock()

HOST_PIN = os.environ.get("HOST_PIN", "")
REQUIRE_APPROVAL = os.environ.get("REQUIRE_APPROVAL", "true").lower() == "true"
VALID_CATEGORIES = {"Question", "Idea", "Feedback", "Shoutout"}
MAX_POSTS_PER_DEVICE = 5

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


def is_board_open(conn):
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
            """CREATE TABLE IF NOT EXISTS posts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                device_token TEXT,
                pass_id TEXT,
                author TEXT NOT NULL DEFAULT 'Student',
                category TEXT NOT NULL DEFAULT 'Question',
                message TEXT NOT NULL,
                featured INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT
            )"""
        )
        cols = {r[1] for r in conn.execute("PRAGMA table_info(posts)").fetchall()}
        if "device_token" not in cols:
            conn.execute("ALTER TABLE posts ADD COLUMN device_token TEXT")
        if "pass_id" not in cols:
            conn.execute("ALTER TABLE posts ADD COLUMN pass_id TEXT")
        if "author" not in cols:
            conn.execute("ALTER TABLE posts ADD COLUMN author TEXT NOT NULL DEFAULT 'Student'")
        if "category" not in cols:
            conn.execute("ALTER TABLE posts ADD COLUMN category TEXT NOT NULL DEFAULT 'Question'")
        if "featured" not in cols:
            conn.execute("ALTER TABLE posts ADD COLUMN featured INTEGER NOT NULL DEFAULT 0")
        if "status" not in cols:
            conn.execute("ALTER TABLE posts ADD COLUMN status TEXT NOT NULL DEFAULT 'pending'")
        conn.commit()
    finally:
        conn.close()


init_db()


@app.route("/health", methods=["GET"])
def health():
    conn = get_db()
    try:
        open_flag = is_board_open(conn)
    finally:
        conn.close()
    return jsonify({
        "status": "healthy",
        "service": "wall-service",
        "moderation": REQUIRE_APPROVAL,
        "is_open": open_flag,
    }), 200


@app.route("/posts", methods=["GET"])
def get_posts():
    conn = get_db()
    try:
        rows = conn.execute(
            """SELECT id, pass_id, author, category, message, featured, created_at
               FROM posts
               WHERE status = 'approved'
               ORDER BY featured DESC, id DESC
               LIMIT 50"""
        ).fetchall()
        open_flag = is_board_open(conn)
    finally:
        conn.close()
    return jsonify({
        "posts": [dict(r) for r in rows],
        "moderation": REQUIRE_APPROVAL,
        "is_open": open_flag,
    }), 200


@app.route("/posts", methods=["POST"])
def add_post():
    data = request.get_json(silent=True) or {}
    token = (data.get("device_token") or "").strip()[:80]
    pass_id = (data.get("pass_id") or "").strip()[:16]
    author = (data.get("author") or "").strip()[:30]
    category = (data.get("category") or "Question").strip()
    msg = (data.get("message") or "").strip()[:180]

    if len(token) < 16:
        return jsonify({"error": "Missing device pass token."}), 400
    if category not in VALID_CATEGORIES:
        category = "Question"
    if len(author) < 2:
        return jsonify({"error": "Please save your display name first."}), 400
    if len(msg) < 3:
        return jsonify({"error": "Message is too short."}), 400
    if has_blocked_term(author) or has_blocked_term(msg):
        return jsonify({"error": "Flagged by safety filter. Keep it respectful."}), 400

    with DB_LOCK:
        conn = get_db()
        try:
            if not is_board_open(conn):
                return jsonify({"error": "Q&A Board is currently paused by the Host."}), 403
            count = conn.execute(
                "SELECT COUNT(*) FROM posts WHERE device_token = ?", (token,)
            ).fetchone()[0]
            if count >= MAX_POSTS_PER_DEVICE:
                return jsonify({
                    "error": f"Limit reached ({MAX_POSTS_PER_DEVICE} posts per device)."
                }), 429
            status = "pending" if REQUIRE_APPROVAL else "approved"
            conn.execute(
                """INSERT INTO posts (device_token, pass_id, author, category, message, featured, status, created_at)
                   VALUES (?, ?, ?, ?, ?, 0, ?, ?)""",
                (token, pass_id, author, category, msg, status, time.strftime("%H:%M:%S")),
            )
            conn.commit()
        finally:
            conn.close()

    return jsonify({
        "status": status,
        "message": (
            "Submitted! Waiting for Host approval."
            if status == "pending"
            else "Posted live!"
        ),
    }), 201


@app.route("/posts/<int:post_id>/upvote", methods=["POST"])
def upvote_disabled(post_id):
    return jsonify({"error": "Only the Host can highlight/feature posts."}), 403


@app.route("/admin/posts", methods=["GET"])
def admin_posts():
    if not is_host(request):
        return jsonify({"error": "Unauthorized"}), 401
    conn = get_db()
    try:
        pending = conn.execute(
            """SELECT id, pass_id, author, category, message, featured, status, created_at
               FROM posts WHERE status = 'pending' ORDER BY id ASC"""
        ).fetchall()
        open_flag = is_board_open(conn)
    finally:
        conn.close()
    return jsonify({
        "pending": [dict(r) for r in pending],
        "is_open": open_flag,
    }), 200


@app.route("/admin/posts/<int:post_id>/approve", methods=["POST"])
def approve_post(post_id):
    if not is_host(request):
        return jsonify({"error": "Unauthorized"}), 401
    with DB_LOCK:
        conn = get_db()
        try:
            cur = conn.execute("UPDATE posts SET status = 'approved' WHERE id = ?", (post_id,))
            changed = cur.rowcount
            conn.commit()
        finally:
            conn.close()
    if not changed:
        return jsonify({"error": "Post not found"}), 404
    return jsonify({"approved": post_id}), 200


@app.route("/admin/posts/<int:post_id>/feature", methods=["POST"])
def feature_post(post_id):
    if not is_host(request):
        return jsonify({"error": "Unauthorized"}), 401
    with DB_LOCK:
        conn = get_db()
        try:
            row = conn.execute("SELECT featured FROM posts WHERE id = ?", (post_id,)).fetchone()
            if not row:
                return jsonify({"error": "Post not found"}), 404
            new_val = 0 if row["featured"] else 1
            conn.execute("UPDATE posts SET featured = ? WHERE id = ?", (new_val, post_id))
            conn.commit()
        finally:
            conn.close()
    return jsonify({"id": post_id, "featured": new_val}), 200


@app.route("/admin/posts/<int:post_id>", methods=["DELETE"])
def delete_post(post_id):
    if not is_host(request):
        return jsonify({"error": "Unauthorized"}), 401
    with DB_LOCK:
        conn = get_db()
        try:
            conn.execute("DELETE FROM posts WHERE id = ?", (post_id,))
            conn.commit()
        finally:
            conn.close()
    return jsonify({"deleted": post_id}), 200


@app.route("/admin/toggle", methods=["POST"])
def admin_toggle():
    if not is_host(request):
        return jsonify({"error": "Unauthorized"}), 401
    with DB_LOCK:
        conn = get_db()
        try:
            new_val = "0" if is_board_open(conn) else "1"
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
            conn.execute("DELETE FROM posts")
            conn.commit()
        finally:
            conn.close()
    return jsonify({"reset": True}), 200


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5002, threaded=True)