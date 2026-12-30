from datetime import date, datetime
import json

from database import get_db, release_db


ADMIN_EVENT_STEPS = [
    ("title", "Enter the workshop title."),
    ("city", "Enter the city or town."),
    ("venue", "Enter the venue name and location."),
    ("event_date", "Enter the event date as YYYY-MM-DD (example: 2027-01-30)."),
    ("start_time", "Enter the start time in 24-hour format (HH:MM), for example 09:00."),
    ("end_time", "Enter the end time in 24-hour format (HH:MM), for example 16:00."),
    ("fee", "Enter the full training fee in USD (numbers only, e.g. 25)."),
    ("deposit", "Enter the booking deposit in USD (numbers only, e.g. 5)."),
    ("products", "Enter the products covered, separated by commas."),
    ("seats", "Enter the total number of available seats (whole number)."),
]


def _save_draft(phone, payload):
    conn = get_db()
    try:
        c = conn.cursor()
        c.execute("""
            INSERT INTO admin_training_event_drafts (phone, payload, updated_at)
            VALUES (%s, %s::jsonb, CURRENT_TIMESTAMP)
            ON CONFLICT (phone) DO UPDATE
            SET payload=EXCLUDED.payload, updated_at=CURRENT_TIMESTAMP
        """, (phone, json.dumps(payload)))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        release_db(conn)


def _get_draft(phone):
    conn = get_db()
    try:
        c = conn.cursor()
        c.execute("SELECT payload FROM admin_training_event_drafts WHERE phone=%s", (phone,))
        row = c.fetchone()
        if not row:
            return None
        return row[0] if isinstance(row[0], dict) else json.loads(row[0])
    except Exception:
        conn.rollback()
        raise
    finally:
        release_db(conn)


def _delete_draft(phone):
    conn = get_db()
    try:
        c = conn.cursor()
        c.execute("DELETE FROM admin_training_event_drafts WHERE phone=%s", (phone,))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        release_db(conn)


def _send_next_prompt(phone, payload, send_message):
    step_index = payload["step"]
    key, prompt = ADMIN_EVENT_STEPS[step_index]
    send_message(
        phone,
        f"🗓️ *CREATE TRAINING EVENT* ({step_index + 1}/{len(ADMIN_EVENT_STEPS)})\n\n"
        f"{prompt}\n\nReply *CANCEL* to stop."
    )


def _event_summary(payload):
    return (
        "📋 *PLEASE CONFIRM THIS TRAINING EVENT*\n\n"
        f"🎓 Title: {payload['title']}\n"
        f"🏙 City: {payload['city']}\n"
        f"📍 Venue: {payload['venue']}\n"
        f"📅 Date: {payload['event_date']}\n"
        f"🕘 Time: {payload['start_time']}–{payload['end_time']}\n"
        f"💵 Fee: ${payload['fee']:.2f}\n"
        f"💳 Deposit: ${payload['deposit']:.2f}\n"
        f"🧪 Products: {payload['products']}\n"
        f"👥 Seats: {payload['seats']}\n\n"
        "Reply *YES* to save this event, or *NO* to discard it."
    )


def handle_admin_training_event(phone, incoming, admin_numbers, send_message):
    """Handle the WhatsApp admin event-creation wizard. Returns True if consumed."""
    if phone not in admin_numbers:
        return False

    message = (incoming or "").strip()
    command = message.upper()

    if command == "ADD EVENT":
        payload = {"step": 0, "data": {}}
        _save_draft(phone, payload)
        send_message(phone, "🗓️ *CREATE TRAINING EVENT*\n\nLet's enter the workshop details one by one.\n\n" + ADMIN_EVENT_STEPS[0][1] + "\n\nReply *CANCEL* to stop.")
        return True

    if command in ("EVENTS", "LIST EVENTS"):
        conn = get_db()
        try:
            c = conn.cursor()
            c.execute("""
                SELECT id, title, city, venue, event_date, start_time, fee, deposit,
                       registration_status, booked_seats, total_seats
                FROM training_events
                ORDER BY event_date DESC, id DESC
                LIMIT 20
            """)
            rows = c.fetchall()
        finally:
            release_db(conn)
        if not rows:
            send_message(phone, "No training events are currently recorded.")
        else:
            lines = ["📅 *TRAINING EVENTS*"]
            for row in rows:
                event_id, title, city, venue, event_date, start_time, fee, deposit, status, booked, seats = row
                lines.append(
                    f"\n🆔 {event_id} — {title}\n{city} | {venue}\n"
                    f"{event_date} at {start_time or '-'}\nFee ${fee} | Deposit ${deposit}\n"
                    f"Seats: {booked}/{seats} | {status}"
                )
            send_message(phone, "\n".join(lines))
        return True

    payload = _get_draft(phone)
    if not payload:
        return False

    if command == "CANCEL":
        _delete_draft(phone)
        send_message(phone, "Event creation cancelled. No event was saved.")
        return True

    if payload.get("confirm"):
        if command == "NO":
            _delete_draft(phone)
            send_message(phone, "Event discarded. Nothing was saved.")
            return True
        if command != "YES":
            send_message(phone, "Please reply *YES* to save the event or *NO* to discard it. Reply *CANCEL* to stop.")
            return True
        data = payload["data"]
        conn = get_db()
        try:
            c = conn.cursor()
            c.execute("""
                INSERT INTO training_events (
                    title, city, venue, event_date, start_time, end_time,
                    fee, deposit, products_taught, total_seats,
                    registration_status, booked_seats
                )
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'open',0)
                RETURNING id
            """, (
                data["title"], data["city"], data["venue"], data["event_date"],
                data["start_time"], data["end_time"], data["fee"], data["deposit"],
                data["products"], data["seats"]
            ))
            event_id = c.fetchone()[0]
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            release_db(conn)
        _delete_draft(phone)
        send_message(phone, f"✅ *Training event saved successfully.*\n\nEvent ID: {event_id}\nTitle: {data['title']}\nCity: {data['city']}\nRegistration status: OPEN\n\nYou can now map a Facebook advert with:\nADMAP {event_id} FACEBOOK_AD_ID [Campaign name]")
        return True

    key, _ = ADMIN_EVENT_STEPS[payload["step"]]
    value = message

    try:
        if key == "title" and not value:
            raise ValueError("The title cannot be blank.")
        if key == "city" and not value:
            raise ValueError("The city cannot be blank.")
        if key == "venue" and not value:
            raise ValueError("The venue cannot be blank.")
        if key == "event_date":
            parsed = date.fromisoformat(value)
            if parsed < date.today():
                raise ValueError("The event date cannot be in the past.")
            value = parsed.isoformat()
        if key in ("start_time", "end_time"):
            parsed_time = datetime.strptime(value, "%H:%M").time()
            value = parsed_time.strftime("%H:%M")
            if key == "end_time" and value <= payload["data"]["start_time"]:
                raise ValueError("The end time must be later than the start time.")
        if key in ("fee", "deposit"):
            amount = float(value.replace("$", "").strip())
            if amount < 0:
                raise ValueError("Amount cannot be negative.")
            if key == "deposit" and amount > float(payload["data"]["fee"]):
                raise ValueError("The deposit cannot be greater than the full training fee.")
            value = amount
        if key == "products" and not value:
            raise ValueError("Enter at least one product.")
        if key == "seats":
            seats = int(value)
            if seats < 1:
                raise ValueError("Seats must be at least 1.")
            value = seats
    except (ValueError, TypeError):
        send_message(phone, "❌ That value is not valid. Please try again.\n\n" + ADMIN_EVENT_STEPS[payload["step"]][1])
        return True

    payload["data"][key] = value
    payload["step"] += 1
    if payload["step"] >= len(ADMIN_EVENT_STEPS):
        payload["confirm"] = True
        _save_draft(phone, payload)
        send_message(phone, _event_summary(payload["data"]))
    else:
        _save_draft(phone, payload)
        _send_next_prompt(phone, payload, send_message)
    return True
