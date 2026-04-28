from flask import Flask, render_template, request, redirect, url_for, session, flash
from flask_socketio import SocketIO, join_room, emit
from pymongo import MongoClient
from werkzeug.security import generate_password_hash, check_password_hash
from flask_dance.contrib.google import make_google_blueprint, google
from dotenv import load_dotenv
try:
    from flask_dance.contrib.azure import make_azure_blueprint, azure
except ImportError:
    make_azure_blueprint = None
    azure = None
import os
import smtplib
import datetime
import random
import time
from email.message import EmailMessage

load_dotenv()

app = Flask(__name__)
app.secret_key = "secret"

socketio = SocketIO(app, async_mode="threading", cors_allowed_origins="*")

# ================= DB ================= #
client = MongoClient("mongodb://localhost:27017/")
db = client["quiz_app"]

users = db["users"]
rooms_collection = db["rooms"]
verification_codes = db["verification_codes"]

rooms = {}

google_client_id = os.getenv("GOOGLE_CLIENT_ID", "YOUR_GOOGLE_CLIENT_ID")
google_client_secret = os.getenv("GOOGLE_CLIENT_SECRET", "YOUR_GOOGLE_CLIENT_SECRET")
google_enabled = (
    bool(google_client_id)
    and bool(google_client_secret)
    and not google_client_id.startswith("YOUR_")
    and not google_client_secret.startswith("YOUR_")
)

google_bp = make_google_blueprint(
    client_id=google_client_id,
    client_secret=google_client_secret,
    redirect_to="google_login",
)
app.register_blueprint(google_bp, url_prefix="/login")

if make_azure_blueprint:
    microsoft_bp = make_azure_blueprint(
        client_id=os.getenv("MICROSOFT_CLIENT_ID", "YOUR_MICROSOFT_CLIENT_ID"),
        client_secret=os.getenv("MICROSOFT_CLIENT_SECRET", "YOUR_MICROSOFT_CLIENT_SECRET"),
        tenant=os.getenv("MICROSOFT_TENANT_ID", "common"),
        redirect_to="microsoft_login",
    )
    app.register_blueprint(microsoft_bp, url_prefix="/login")


def send_verification_email(recipient_email, code):
    smtp_host = os.getenv("SMTP_HOST")
    smtp_port = int(os.getenv("SMTP_PORT", "587"))
    smtp_username = os.getenv("SMTP_USERNAME")
    smtp_password = os.getenv("SMTP_PASSWORD")
    smtp_sender = os.getenv("SMTP_SENDER", smtp_username or "noreply@example.com")

    if not smtp_host or not smtp_username or not smtp_password:
        raise RuntimeError(
            "SMTP is not configured. Set SMTP_HOST, SMTP_PORT, SMTP_USERNAME, SMTP_PASSWORD, and optionally SMTP_SENDER."
        )

    message = EmailMessage()
    message["Subject"] = "Your Quiz App verification code"
    message["From"] = smtp_sender
    message["To"] = recipient_email
    message.set_content(
        f"Your verification code is {code}. This code expires in 10 minutes."
    )

    with smtplib.SMTP(smtp_host, smtp_port) as server:
        server.starttls()
        server.login(smtp_username, smtp_password)
        server.send_message(message)


def create_verification_code(email):
    code = f"{random.randint(0, 999999):06d}"
    expires_at = datetime.datetime.utcnow() + datetime.timedelta(minutes=10)

    verification_codes.update_one(
        {"email": email},
        {"$set": {"code": code, "expires_at": expires_at}},
        upsert=True,
    )
    return code


def is_valid_email(value):
    return "@" in value and "." in value


def build_question_payload(room):
    idx = room["current_q"]
    question = room["questions"][idx]
    return {
        "question": question["question"],
        "options": question["options"],
        "image": question.get("image"),
        "timer": question.get("timer", 30),
        "number": idx + 1,
        "total": len(room["questions"]),
    }


def emit_question(pin, sid=None):
    room = rooms[pin]
    payload = build_question_payload(room)
    question_timer = payload["timer"]
    elapsed = int(time.time() - room["start_time"]) if room["start_time"] else 0
    remaining = max(question_timer - elapsed, 0)

    if sid:
        emit("new_question", payload, to=sid)
        emit("start_timer", remaining, to=sid)
        return

    emit("new_question", payload, room=pin)
    emit("start_timer", question_timer, room=pin)


def build_player_list(room):
    return [{"name": player, "avatar": room["avatars"].get(player, "")} for player in room["players"]]


def sync_room_record(pin):
    room = rooms.get(pin)

    if not room:
        return

    scoreboard = build_scoreboard(room)
    winner = scoreboard[0] if scoreboard else None

    rooms_collection.update_one(
        {"pin": pin},
        {
            "$set": {
                "status": room["status"],
                "players": build_player_list(room),
                "scores": scoreboard,
                "winner": winner,
                "player_count": len(room["players"]),
                "question_count": len(room["questions"]),
                "updated_at": datetime.datetime.now(),
                "finished_at": room.get("finished_at"),
            }
        },
    )


def send_question(pin):
    room = rooms[pin]

    if room["current_q"] >= len(room["questions"]):
        room["status"] = "ended"
        emit("quiz_end", build_scoreboard(room), room=pin)
        return

    room["answers"] = []
    room["start_time"] = time.time()
    room["status"] = "question"
    room["current_answer"] = None
    room["scores_revealed"] = False
    sync_room_record(pin)

    emit_question(pin)


def calculate_round_scores(room):
    if room["scores_revealed"]:
        return

    correct_answer = room["current_answer"]
    correct_attempts = [a for a in room["answers"] if a["answer"] == correct_answer]
    correct_attempts.sort(key=lambda item: item["time"])

    for index, answer in enumerate(correct_attempts):
        score = max(1000 - index * 200, 100)
        room["scores"][answer["name"]] += score

    room["scores_revealed"] = True


def build_scoreboard(room):
    scoreboard = []

    for player in room["players"]:
        scoreboard.append(
            {
                "name": player,
                "score": room["scores"].get(player, 0),
                "avatar": room["avatars"].get(player, ""),
            }
        )

    scoreboard.sort(key=lambda item: item["score"], reverse=True)
    return scoreboard


# ================= AUTH ================= #

@app.route("/")
def home():
    if "user" not in session:
        return redirect(url_for("login"))
    return render_template("index.html")


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = request.form["username"].strip().lower()
        password = request.form["password"]

        user = users.find_one({"username": username})

        if user and user.get("password") and check_password_hash(user["password"], password):
            session["user"] = username
            return redirect("/")

        if user and user.get("auth_provider") in {"google", "microsoft"}:
            flash(f"Use Sign in with {user['auth_provider'].title()} for that account.")
            return render_template(
                "login.html",
                microsoft_enabled=bool(make_azure_blueprint),
                google_enabled=google_enabled,
            )

        flash("Invalid login")

    return render_template(
        "login.html",
        microsoft_enabled=bool(make_azure_blueprint),
        google_enabled=google_enabled,
    )


@app.route("/send_signup_code", methods=["POST"])
def send_signup_code():
    email = request.form["email"].strip().lower()

    if not is_valid_email(email):
        flash("Enter a valid email address.")
        return redirect("/login")

    if users.find_one({"username": email}):
        flash("An account with that email already exists.")
        return redirect("/login")

    code = create_verification_code(email)

    try:
        send_verification_email(email, code)
        flash("Verification code sent. Check your email and finish sign up below.")
    except Exception as exc:
        flash(f"Could not send verification email: {exc}")

    return redirect("/login")


@app.route("/register", methods=["POST"])
def register():
    username = request.form["username"].strip().lower()
    code = request.form["code"].strip()
    password = generate_password_hash(request.form["password"])

    if users.find_one({"username": username}):
        flash("User exists")
        return redirect("/login")

    verification = verification_codes.find_one({"email": username})
    now = datetime.datetime.utcnow()

    if not verification:
        flash("Send a verification code first.")
        return redirect("/login")

    if verification["expires_at"] < now:
        flash("That verification code expired. Send a new one.")
        return redirect("/login")

    if verification["code"] != code:
        flash("Invalid verification code.")
        return redirect("/login")

    users.insert_one({"username": username, "password": password, "auth_provider": "email"})
    verification_codes.delete_one({"email": username})
    flash("Registered!")
    return redirect("/login")


@app.route("/logout")
def logout():
    session.clear()
    return redirect("/login")


@app.route("/google_login")
def google_login():
    if not google_enabled:
        flash("Google login is not configured yet.")
        return redirect("/login")

    if not google.authorized:
        return redirect(url_for("google.login"))

    info = google.get("/oauth2/v2/userinfo").json()
    email = info["email"]

    if not users.find_one({"username": email}):
        users.insert_one({"username": email, "auth_provider": "google"})

    session["user"] = email
    return redirect("/")


@app.route("/microsoft_login")
def microsoft_login():
    if not make_azure_blueprint or not azure:
        flash("Microsoft login is not configured yet.")
        return redirect("/login")

    if not azure.authorized:
        return redirect(url_for("azure.login"))

    info = azure.get("/v1.0/me").json()
    email = (info.get("mail") or info.get("userPrincipalName") or "").lower()

    if not email:
        flash("Could not read your Microsoft account email.")
        return redirect("/login")

    if not users.find_one({"username": email}):
        users.insert_one({"username": email, "auth_provider": "microsoft"})

    session["user"] = email
    return redirect("/")


# ================= PAGES ================= #

@app.route("/host")
def host():
    if "user" not in session:
        return redirect("/login")
    return render_template("host.html")


@app.route("/player")
def player():
    if "user" not in session:
        return redirect("/login")
    return render_template("player.html", user=session["user"], pin=request.args.get("pin"))


@app.route("/history")
def history():
    data = list(
        rooms_collection.find({"created_by": session.get("user")})
        .sort("created_at", -1)
        .limit(25)
    )

    total_games = len(data)
    total_questions = sum(room.get("question_count", len(room.get("questions", []))) for room in data)
    completed_games = sum(1 for room in data if room.get("status") == "ended")

    return render_template(
        "history.html",
        rooms=data,
        total_games=total_games,
        total_questions=total_questions,
        completed_games=completed_games,
    )


@app.route("/history/clear", methods=["POST"])
def clear_history():
    if "user" not in session:
        return redirect("/login")

    rooms_collection.delete_many({"created_by": session["user"]})
    flash("History cleared.")
    return redirect("/history")


@app.route("/history/delete/<pin>", methods=["POST"])
def delete_history_entry(pin):
    if "user" not in session:
        return redirect("/login")

    rooms_collection.delete_one({"pin": pin, "created_by": session["user"]})
    flash("Room history deleted.")
    return redirect("/history")


@app.route("/room/<pin>")
def room_details(pin):
    room = rooms_collection.find_one({"pin": pin})
    return render_template("room_details.html", room=room)


@app.route("/host_room")
def host_room():
    return render_template("host_room.html", pin=request.args.get("pin"))


@app.route("/host_live")
def host_live():
    return render_template("host_live.html", pin=request.args.get("pin"))


# ================= SOCKET ================= #

@socketio.on("create_room")
def create_room():
    pin = str(random.randint(100000, 999999))

    rooms[pin] = {
        "players": [],
        "player_sids": {},
        "avatars": {},
        "scores": {},
        "questions": [],
        "current_q": 0,
        "answers": [],
        "start_time": None,
        "status": "lobby",
        "current_answer": None,
        "scores_revealed": False,
    }

    rooms_collection.insert_one(
        {
            "pin": pin,
            "created_by": session.get("user"),
            "created_at": datetime.datetime.now(),
            "status": "lobby",
            "players": [],
            "scores": [],
            "winner": None,
            "question_count": 0,
            "player_count": 0,
        }
    )

    emit("room_created", {"pin": pin})


@socketio.on("host_join")
def host_join(data):
    pin = data["pin"]

    if pin not in rooms:
        emit("room_error", {"message": "Room not found."})
        return

    join_room(pin)
    room = rooms[pin]

    emit("update_players", build_player_list(room))
    emit("question_count_updated", {"count": len(room["questions"])})
    emit(
        "host_sync",
        {
            "status": room["status"],
            "current_q": room["current_q"],
            "total_questions": len(room["questions"]),
            "scores": build_scoreboard(room),
            "current_answer": room["current_answer"],
        },
    )

    if room["status"] == "question":
        emit_question(pin, request.sid)
    elif room["status"] == "answer" and room["current_answer"]:
        emit("show_answer", {"answer": room["current_answer"]}, to=request.sid)
    elif room["status"] == "scoreboard":
        emit("show_answer", {"answer": room["current_answer"]}, to=request.sid)
        emit("update_scores", build_scoreboard(room), to=request.sid)
    elif room["status"] == "ended":
        emit("quiz_end", build_scoreboard(room), to=request.sid)


@socketio.on("add_question")
def add_question(data):
    pin = data["pin"]

    if pin not in rooms:
        emit("room_error", {"message": "Room not found."})
        return

    rooms_collection.update_one({"pin": pin}, {"$push": {"questions": data}})

    rooms[pin]["questions"].append(
        {
            "question": data["question"],
            "options": data["options"],
            "answer": data["answer"],
            "image": data.get("image"),
            "timer": int(data.get("timer", 30)),
        }
    )

    sync_room_record(pin)
    emit("question_count_updated", {"count": len(rooms[pin]["questions"])}, room=pin)


@socketio.on("join_room")
def join(data):
    pin = data["pin"]
    name = data["name"].strip()
    avatar = data.get("avatar", "").strip()

    if pin not in rooms:
        emit("join_error", {"message": "Room not found."})
        return

    room = rooms[pin]

    if room["status"] != "lobby":
        emit("join_error", {"message": "Quiz already started. Joining is closed."})
        return

    if not name:
        emit("join_error", {"message": "Enter a valid player name."})
        return

    if name in room["scores"]:
        emit("join_error", {"message": "That name is already taken in this room."})
        return

    join_room(pin)

    room["players"].append(name)
    room["player_sids"][request.sid] = name
    room["avatars"][name] = avatar
    room["scores"][name] = 0

    sync_room_record(pin)
    emit("joined_success", {"name": name, "pin": pin, "avatar": avatar})
    emit(
        "update_players",
        build_player_list(room),
        room=pin,
    )


@socketio.on("start_quiz")
def start_quiz(data):
    pin = data["pin"]

    if pin not in rooms:
        emit("room_error", {"message": "Room not found."})
        return

    room = rooms[pin]

    if not room["questions"]:
        emit("room_error", {"message": "Add at least one question before starting."})
        return

    room["current_q"] = 0
    room["status"] = "question"
    room["current_answer"] = None
    room["scores_revealed"] = False

    sync_room_record(pin)
    emit("quiz_started", {"pin": pin}, room=pin)
    send_question(pin)


@socketio.on("submit_answer")
def submit_answer(data):
    pin = data["pin"]
    room = rooms.get(pin)

    if not room or room["status"] != "question":
        return

    player_name = room["player_sids"].get(request.sid, data.get("name"))

    if not player_name:
        return

    if any(answer["name"] == player_name for answer in room["answers"]):
        return

    room["answers"].append(
        {
            "name": player_name,
            "answer": data["answer"],
            "time": time.time() - room["start_time"],
        }
    )


@socketio.on("next_question")
def next_question(data):
    pin = data["pin"]
    room = rooms.get(pin)

    if not room:
        emit("room_error", {"message": "Room not found."})
        return

    if room["status"] == "question":
        current_question = room["questions"][room["current_q"]]
        correct_index = int(current_question["answer"])
        room["current_answer"] = current_question["options"][correct_index]
        room["status"] = "answer"
        emit("show_answer", {"answer": room["current_answer"]}, room=pin)
        return

    if room["status"] == "answer":
        calculate_round_scores(room)
        room["status"] = "scoreboard"
        sync_room_record(pin)
        emit("update_scores", build_scoreboard(room), room=pin)
        return

    if room["status"] == "scoreboard":
        room["current_q"] += 1

        if room["current_q"] >= len(room["questions"]):
            room["status"] = "ended"
            room["finished_at"] = datetime.datetime.now()
            sync_room_record(pin)
            emit("quiz_end", build_scoreboard(room), room=pin)
            return

        send_question(pin)


@socketio.on("end_quiz")
def end_quiz(data):
    pin = data["pin"]

    if pin in rooms:
        rooms[pin]["status"] = "ended"
        rooms[pin]["finished_at"] = datetime.datetime.now()
        sync_room_record(pin)
        emit("quiz_end", build_scoreboard(rooms[pin]), room=pin)


@socketio.on("disconnect")
def disconnect():
    for pin, room in rooms.items():
        player_name = room["player_sids"].pop(request.sid, None)

        if not player_name:
            continue

        if room["status"] == "lobby" and player_name in room["players"]:
            room["players"].remove(player_name)
            room["avatars"].pop(player_name, None)
            room["scores"].pop(player_name, None)
            sync_room_record(pin)
            emit(
                "update_players",
                build_player_list(room),
                room=pin,
            )

        break


if __name__ == "__main__":
    socketio.run(app, host="0.0.0.0", port=5000, debug=True)
