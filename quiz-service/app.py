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

DB_PATH = "/data/quiz.db"
os.makedirs("/data", exist_ok=True)
DB_LOCK = threading.Lock()

HOST_PIN = os.environ.get("HOST_PIN", "")
DURATION_SEC = 60
GRACE_SEC = 4

QUESTIONS = [
    {
        "q": "Which AWS feature acts as a virtual firewall controlling EC2 inbound ports?",
        "opts": ["Security Group", "S3 Bucket", "IAM Billing Tag", "CloudShell"],
        "ans": 0,
    },
    {
        "q": "What keeps PulseCampus SQLite data safe when a container restarts or is replaced?",
        "opts": ["RAM Cache", "Docker Volume", "Browser Cookies", "Dockerfile ENV"],
        "ans": 1,
    },
    {
        "q": "Where should AWS SSH keys be stored for GitHub Actions auto-deploy?",
        "opts": ["README.md", "docker-compose.yml", "GitHub Encrypted Secrets", "index.html"],
        "ans": 2,
    },
    {
        "q": "Which Git command pushes code and triggers our CI/CD auto-deploy to AWS EC2?",
        "opts": ["git status", "git commit", "git push origin main", "git log"],
        "ans": 2,
    },
]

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


def is_quiz_open(conn):
    row = conn.execute("SELECT value FROM settings WHERE key = 'is_open'").fetchone()
    return True if row is None else row["value"] == "1"


def public_questions():
    return [{"q": q["q"], "opts": q["opts"]} for q in QUESTIONS]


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
            """CREATE TABLE IF NOT EXISTS attempts (
                device_token TEXT PRIMARY KEY,
                pass_id TEXT,
                player TEXT NOT NULL,
                started_at REAL NOT NULL
            )"""
        )
        conn.execute(
            """CREATE TABLE IF NOT EXISTS scores (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                device_token TEXT,
                pass_id TEXT,
                player TEXT NOT NULL,
                correct_count INTEGER NOT NULL DEFAULT 0,
                score INTEGER NOT NULL,
                elapsed_sec INTEGER NOT NULL DEFAULT 60,
                created_at TEXT
            )"""
        )
        cols = {r[1] for r in conn.execute("PRAGMA table_info(scores)").fetchall()}
        if "device_token" not in cols:
            conn.execute("ALTER TABLE scores ADD COLUMN device_token TEXT")
        if "pass_id" not in cols:
            conn.execute("ALTER TABLE scores ADD COLUMN pass_id TEXT")
        if "correct_count" not in cols:
            conn.execute("ALTER TABLE scores ADD COLUMN correct_count INTEGER NOT NULL DEFAULT 0")
        if "elapsed_sec" not in cols:
            conn.execute("ALTER TABLE scores ADD COLUMN elapsed_sec INTEGER NOT NULL DEFAULT 60")
        if "created_at" not in cols:
            conn.execute("ALTER TABLE scores ADD COLUMN created_at TEXT")
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_scores_token ON scores(device_token)"
        )
        conn.commit()
    finally:
        conn.close()


init_db()


def compute_rank(conn, device_token):
    rows = conn.execute(
        "SELECT device_token FROM scores ORDER BY score DESC, elapsed_sec ASC, id ASC"
    ).fetchall()
    for idx, r in enumerate(rows, start=1):
        if r["device_token"] == device_token:
            return idx
    return None


@app.route("/health", methods=["GET"])
def health():
    conn = get_db()
    try:
        open_flag = is_quiz_open(conn)
    finally:
        conn.close()
    return jsonify({"status": "healthy", "service": "quiz-service", "is_open": open_flag}), 200


@app.route("/status", methods=["GET"])
def quiz_status():
    token = (request.args.get("token") or "").strip()[:80]
    with DB_LOCK:
        conn = get_db()
        try:
            open_flag = is_quiz_open(conn)
            if len(token) < 16:
                return jsonify({
                    "state": "new",
                    "is_open": open_flag,
                    "total_qs": len(QUESTIONS),
                    "duration_sec": DURATION_SEC,
                }), 200

            done = conn.execute(
                "SELECT pass_id, player, correct_count, score, elapsed_sec FROM scores WHERE device_token = ?",
                (token,),
            ).fetchone()
            if done:
                rank = compute_rank(conn, token)
                return jsonify({
                    "state": "done",
                    "is_open": open_flag,
                    "result": {**dict(done), "rank": rank, "total_qs": len(QUESTIONS)},
                }), 200

            att = conn.execute(
                "SELECT pass_id, player, started_at FROM attempts WHERE device_token = ?",
                (token,),
            ).fetchone()
            if att:
                remaining = int(max(0, DURATION_SEC - (time.time() - att["started_at"])))
                if remaining > 0:
                    return jsonify({
                        "state": "active",
                        "is_open": open_flag,
                        "remaining_sec": remaining,
                        "questions": public_questions(),
                    }), 200

                try:
                    conn.execute(
                        """INSERT INTO scores (device_token, pass_id, player, correct_count, score, elapsed_sec, created_at)
                           VALUES (?, ?, ?, 0, 0, ?, ?)""",
                        (token, att["pass_id"], att["player"], DURATION_SEC, time.strftime("%H:%M:%S")),
                    )
                    conn.commit()
                except sqlite3.IntegrityError:
                    pass
                rank = compute_rank(conn, token)
                return jsonify({
                    "state": "done",
                    "is_open": open_flag,
                    "result": {
                        "pass_id": att["pass_id"],
                        "player": att["player"],
                        "correct_count": 0,
                        "score": 0,
                        "elapsed_sec": DURATION_SEC,
                        "rank": rank,
                        "total_qs": len(QUESTIONS),
                        "expired": True,
                    },
                }), 200

            return jsonify({
                "state": "new",
                "is_open": open_flag,
                "total_qs": len(QUESTIONS),
                "duration_sec": DURATION_SEC,
            }), 200
        finally:
            conn.close()


@app.route("/start", methods=["POST"])
def start_quiz():
    data = request.get_json(silent=True) or {}
    token = (data.get("device_token") or "").strip()[:80]
    pass_id = (data.get("pass_id") or "").strip()[:16]
    player = (data.get("player") or "").strip()[:25]

    if len(token) < 16:
        return jsonify({"error": "Missing device pass token."}), 400
    if len(player) < 2:
        return jsonify({"error": "Please save your display name first."}), 400
    if has_blocked_term(player):
        return jsonify({"error": "Name flagged by safety filter."}), 400

    with DB_LOCK:
        conn = get_db()
        try:
            if not is_quiz_open(conn):
                return jsonify({"error": "Quiz is currently closed by the Host."}), 403

            done = conn.execute(
                "SELECT pass_id, player, correct_count, score, elapsed_sec FROM scores WHERE device_token = ?",
                (token,),
            ).fetchone()
            if done:
                rank = compute_rank(conn, token)
                return jsonify({
                    "error": "You already completed the quiz on this device.",
                    "result": {**dict(done), "rank": rank, "total_qs": len(QUESTIONS)},
                }), 409

            att = conn.execute(
                "SELECT started_at FROM attempts WHERE device_token = ?", (token,)
            ).fetchone()
            if att:
                remaining = int(max(0, DURATION_SEC - (time.time() - att["started_at"])))
                if remaining <= 0:
                    return jsonify({"error": "Your 60-second attempt has expired."}), 409
                return jsonify({
                    "questions": public_questions(),
                    "remaining_sec": remaining,
                    "resumed": True,
                }), 200

            conn.execute(
                "INSERT INTO attempts (device_token, pass_id, player, started_at) VALUES (?, ?, ?, ?)",
                (token, pass_id, player, time.time()),
            )
            conn.commit()
        finally:
            conn.close()

    return jsonify({
        "questions": public_questions(),
        "remaining_sec": DURATION_SEC,
        "resumed": False,
    }), 201


@app.route("/submit", methods=["POST"])
def submit_quiz():
    data = request.get_json(silent=True) or {}
    token = (data.get("device_token") or "").strip()[:80]
    answers = data.get("answers")

    if len(token) < 16 or not isinstance(answers, list):
        return jsonify({"error": "Invalid submission payload."}), 400

    with DB_LOCK:
        conn = get_db()
        try:
            if conn.execute(
                "SELECT 1 FROM scores WHERE device_token = ?", (token,)
            ).fetchone():
                return jsonify({"error": "Already submitted on this device."}), 409

            att = conn.execute(
                "SELECT pass_id, player, started_at FROM attempts WHERE device_token = ?",
                (token,),
            ).fetchone()
            if not att:
                return jsonify({"error": "Start the quiz first."}), 400

            elapsed = max(0.0, time.time() - att["started_at"])
            if elapsed > DURATION_SEC + GRACE_SEC:
                correct_count = 0
                speed_bonus = 0
                total_score = 0
                elapsed_int = DURATION_SEC
            else:
                elapsed_int = min(DURATION_SEC, int(round(elapsed)))
                correct_count = 0
                for i, q in enumerate(QUESTIONS):
                    if i < len(answers) and isinstance(answers[i], int) and answers[i] == q["ans"]:
                        correct_count += 1
                raw_time_bonus = max(0, DURATION_SEC - elapsed_int)
                speed_bonus = int(round(raw_time_bonus * (correct_count / len(QUESTIONS))))
                total_score = correct_count * 100 + speed_bonus

            try:
                conn.execute(
                    """INSERT INTO scores (device_token, pass_id, player, correct_count, score, elapsed_sec, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (token, att["pass_id"], att["player"], correct_count, total_score, elapsed_int, time.strftime("%H:%M:%S")),
                )
                conn.commit()
            except sqlite3.IntegrityError:
                return jsonify({"error": "Already submitted on this device."}), 409

            rank = compute_rank(conn, token)
        finally:
            conn.close()

    return jsonify({
        "result": {
            "pass_id": att["pass_id"],
            "player": att["player"],
            "correct_count": correct_count,
            "total_qs": len(QUESTIONS),
            "speed_bonus": speed_bonus,
            "score": total_score,
            "elapsed_sec": elapsed_int,
            "rank": rank,
            "expired": elapsed > DURATION_SEC + GRACE_SEC,
        },
        "correct_indices": [q["ans"] for q in QUESTIONS],
    }), 201


@app.route("/leaderboard", methods=["GET"])
def get_leaderboard():
    conn = get_db()
    try:
        rows = conn.execute(
            """SELECT id, pass_id, player, correct_count, score, elapsed_sec
               FROM scores
               ORDER BY score DESC, elapsed_sec ASC, id ASC
               LIMIT 15"""
        ).fetchall()
        open_flag = is_quiz_open(conn)
    finally:
        conn.close()
    return jsonify({
        "leaderboard": [dict(r) for r in rows],
        "is_open": open_flag,
        "max_score": len(QUESTIONS) * 100 + DURATION_SEC,
    }), 200


@app.route("/admin/scores/<int:score_id>", methods=["DELETE"])
def delete_score(score_id):
    if not is_host(request):
        return jsonify({"error": "Unauthorized"}), 401
    with DB_LOCK:
        conn = get_db()
        try:
            row = conn.execute(
                "SELECT device_token FROM scores WHERE id = ?", (score_id,)
            ).fetchone()
            conn.execute("DELETE FROM scores WHERE id = ?", (score_id,))
            if row and row["device_token"]:
                conn.execute(
                    "DELETE FROM attempts WHERE device_token = ?",
                    (row["device_token"],),
                )
            conn.commit()
        finally:
            conn.close()
    return jsonify({"deleted": score_id}), 200


@app.route("/admin/toggle", methods=["POST"])
def admin_toggle():
    if not is_host(request):
        return jsonify({"error": "Unauthorized"}), 401
    with DB_LOCK:
        conn = get_db()
        try:
            new_val = "0" if is_quiz_open(conn) else "1"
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
            conn.execute("DELETE FROM scores")
            conn.execute("DELETE FROM attempts")
            conn.commit()
        finally:
            conn.close()
    return jsonify({"reset": True}), 200


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5003, threaded=True)