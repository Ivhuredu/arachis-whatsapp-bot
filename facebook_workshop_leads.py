"""Facebook Click-to-WhatsApp workshop lead handling.

Requires the accompanying SQL migration before this module is enabled in production.
"""
from datetime import datetime
from database import get_db, release_db
from config import ADMIN_NUMBERS


def _event_details(row):
    event_id, title, city, venue, venue_address, event_date, start_time, end_time, fee, deposit, products, status = row
    date_text = event_date.strftime("%A, %d %B %Y") if hasattr(event_date, "strftime") else str(event_date)
    time_text = " - ".join(str(x) for x in (start_time, end_time) if x) or "To be confirmed"
    venue_text = venue or venue_address or "Venue to be confirmed"
    return {
        "id": event_id, "title": title, "city": city or "",
        "venue": venue_text, "date": date_text, "time": time_text,
        "fee": float(fee or 0), "deposit": float(deposit or 0),
        "products": products or "", "status": (status or "").lower()
    }


def _get_lead(phone):
    conn = get_db()
    try:
        c = conn.cursor()
        c.execute("""
            SELECT id, event_id, full_name, location, status, booking_number
            FROM facebook_workshop_leads
            WHERE phone=%s AND status IN ('awaiting_name','awaiting_location','awaiting_confirmation','awaiting_deposit','deposit_submitted')
            ORDER BY updated_at DESC, id DESC LIMIT 1
        """, (phone,))
        return c.fetchone()
    finally:
        release_db(conn)


def _event_by_id(event_id):
    conn = get_db()
    try:
        c = conn.cursor()
        c.execute("""
            SELECT id,title,city,venue,venue_address,event_date,start_time,end_time,
                   fee,deposit,products_taught,registration_status
            FROM training_events WHERE id=%s LIMIT 1
        """, (event_id,))
        row = c.fetchone()
        return _event_details(row) if row else None
    finally:
        release_db(conn)


def _send_event_intro(phone, event, send_message):
    products = event["products"] or "Details available on request"
    send_message(
        phone,
        "👋 Thank you for enquiring about ProSkill Practical Training!\n\n"
        f"🎓 *{event['title']}*\n"
        f"📍 {event['city']} — {event['venue']}\n"
        f"📅 {event['date']}\n"
        f"🕒 {event['time']}\n"
        f"🧪 Products: {products}\n\n"
        f"Training fee: ${event['fee']:g}\n"
        f"Booking deposit: ${event['deposit']:g}\n\n"
        "May I have your full name?"
    )


def handle_facebook_workshop_message(phone, message, incoming, send_message, admin_numbers=None, media_uploader=None):
    """Return True when this message belongs to a mapped Facebook workshop lead."""
    referral = message.get("referral") or {}
    source_id = str(referral.get("source_id") or "").strip()
    lead = _get_lead(phone)

    if source_id:
        conn = get_db()
        try:
            c = conn.cursor()
            c.execute("""
                SELECT event_id, active, campaign_name
                FROM facebook_workshop_ad_campaigns
                WHERE facebook_ad_id=%s LIMIT 1
            """, (source_id,))
            campaign = c.fetchone()
            if not campaign or not campaign[1]:
                send_message(phone, "Thank you for contacting ProSkill. This advert is not currently linked to an active workshop. Please reply TRAINING for current workshop information.")
                return True
            campaign_name = campaign[2]
            event = _event_by_id(campaign[0])
            if not event or event["status"] not in ("open", "registration open", "active"):
                send_message(phone, "Thank you for your interest. Registration for this workshop is not currently open. Please reply TRAINING for upcoming workshops.")
                return True
            # Keep one active conversation per WhatsApp number. If the person
            # clicks a different workshop advert, close the earlier unbooked
            # enquiry so subsequent replies are not attached to the wrong event.
            c.execute("""
                UPDATE facebook_workshop_leads
                SET status='superseded',updated_at=CURRENT_TIMESTAMP
                WHERE phone=%s
                  AND status IN ('awaiting_name','awaiting_location','awaiting_confirmation')
            """, (phone,))
            c.execute("""
                INSERT INTO facebook_workshop_leads
                    (phone,event_id,facebook_ad_id,status,created_at,updated_at)
                VALUES (%s,%s,%s,'awaiting_name',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)
                RETURNING id
            """, (phone, event["id"], source_id))
            conn.commit()
        finally:
            release_db(conn)
        # Notify admins immediately when a new mapped Facebook advert enquiry arrives.
        admins = admin_numbers or ADMIN_NUMBERS
        for admin in admins:
            send_message(
                admin,
                "📣 *NEW FACEBOOK WORKSHOP ENQUIRY*\\n\\n"
                f"Workshop: {event['title']}\\n"
                f"City: {event['city']}\\n"
                f"Customer WhatsApp: {phone}\\n"
                f"Facebook Ad ID: {source_id}\\n"
                f"Campaign: {campaign_name or 'Not supplied'}\\n"
                "Customer status: New enquiry — name not yet collected."
            )
        _send_event_intro(phone, event, send_message)
        return True

    if not lead:
        return False

    lead_id, event_id, full_name, location, status, booking = lead
    event = _event_by_id(event_id)
    if not event:
        send_message(phone, "I could not retrieve this workshop's details. Please contact ProSkill admin.")
        return True

    value = (incoming or "").strip()
    upper = value.upper()

    if upper in ("STOP", "CANCEL"):
        conn = get_db()
        try:
            c = conn.cursor()
            c.execute("UPDATE facebook_workshop_leads SET status='cancelled',updated_at=CURRENT_TIMESTAMP WHERE id=%s", (lead_id,))
            conn.commit()
        finally:
            release_db(conn)
        send_message(phone, "You have been opted out of this workshop enquiry follow-up. Thank you.")
        return True

    if status == "awaiting_name":
        if len(value) < 2:
            send_message(phone, "Please enter your full name.")
            return True
        conn = get_db()
        try:
            c = conn.cursor()
            c.execute("UPDATE facebook_workshop_leads SET full_name=%s,status='awaiting_location',updated_at=CURRENT_TIMESTAMP WHERE id=%s", (value[:160], lead_id))
            conn.commit()
        finally:
            release_db(conn)
        send_message(phone, f"Thank you, {value}. Which town or area are you travelling from?")
        return True

    if status == "awaiting_location":
        if len(value) < 2:
            send_message(phone, "Please enter your town or area.")
            return True
        conn = get_db()
        try:
            c = conn.cursor()
            c.execute("UPDATE facebook_workshop_leads SET location=%s,status='awaiting_confirmation',updated_at=CURRENT_TIMESTAMP WHERE id=%s", (value[:160], lead_id))
            conn.commit()
        finally:
            release_db(conn)
        send_message(phone, f"Thank you.\n\nWorkshop: *{event['title']}*\nLocation: {event['city']}\nDate: {event['date']}\nFee: ${event['fee']:g}\nDeposit: ${event['deposit']:g}\n\nReply *YES* if you would like to reserve a place, or *NO* if you are not proceeding.")
        return True

    if status == "awaiting_confirmation":
        if upper not in ("YES", "Y", "1"):
            if upper in ("NO", "N", "2"):
                conn = get_db()
                try:
                    c = conn.cursor()
                    c.execute("UPDATE facebook_workshop_leads SET status='not_interested',updated_at=CURRENT_TIMESTAMP WHERE id=%s", (lead_id,))
                    conn.commit()
                finally:
                    release_db(conn)
                send_message(phone, "Thank you for letting us know. We hope to train you another time.")
            else:
                send_message(phone, "Please reply YES to continue or NO to stop this booking.")
            return True

        if event["deposit"] <= 0:
            send_message(phone, "Thank you. Admin will contact you with the booking arrangements.")
            return True

        booking = f"AR-{event_id}-{datetime.now().strftime('%y%m%d')}-{lead_id:06d}"
        conn = get_db()
        try:
            c = conn.cursor()
            c.execute("UPDATE facebook_workshop_leads SET booking_number=%s,status='awaiting_deposit',updated_at=CURRENT_TIMESTAMP WHERE id=%s", (booking, lead_id))
            conn.commit()
        finally:
            release_db(conn)
        send_message(phone, f"🎟 *Your workshop booking reference:* {booking}\n\nPlease pay the deposit of *${event['deposit']:g}* to EcoCash *0773208904* (Beloved Nkomo), then forward your EcoCash confirmation SMS or payment screenshot here. Your place is confirmed after admin verifies the payment.")
        return True

    if status == "awaiting_deposit":
        proof_text = value[:2000]
        proof_link = ""
        media_type = message.get("type", "")
        media = message.get(media_type, {}) if media_type in ("image", "document") else {}
        media_id = media.get("id") if media else None
        if media_id and media_uploader:
            try:
                uploaded = media_uploader(media_id, lead_id, media_type)
                proof_text = uploaded.get("reference", "WhatsApp attachment uploaded")
                proof_link = uploaded.get("admin_url", "")
            except Exception as exc:
                print("WORKSHOP PAYMENT PROOF UPLOAD ERROR:", str(exc))
                send_message(phone, "I received your attachment but could not store it for admin review. Please resend the EcoCash confirmation SMS as text, or try the screenshot again.")
                return True
        elif media_id:
            send_message(phone, "I received the attachment, but secure file storage is not available. Please send the EcoCash confirmation SMS as text.")
            return True

        conn = get_db()
        try:
            c = conn.cursor()
            c.execute("UPDATE facebook_workshop_leads SET payment_proof=%s,status='deposit_submitted',updated_at=CURRENT_TIMESTAMP WHERE id=%s", (proof_text, lead_id))
            conn.commit()
        finally:
            release_db(conn)
        admins = admin_numbers or ADMIN_NUMBERS
        for admin in admins:
            proof_message = f"\\nProof reference: {proof_text}"
            if proof_link:
                proof_message += f"\\nOpen payment proof (link expires in 7 days): {proof_link}"
            send_message(admin, f"💳 *FACEBOOK WORKSHOP DEPOSIT SUBMITTED*\\n\\nBooking: {booking}\\nName: {full_name}\\nPhone: {phone}\\nWorkshop: {event['title']}{proof_message}\\n\\nTo approve after verification, reply: APPROVE {booking}")
        send_message(phone, "Thank you. Your deposit proof has been sent to ProSkill for verification. We will confirm once it has been checked.")
        return True

    if status == "deposit_submitted":
        send_message(phone, "Your deposit is awaiting admin verification. We will message you when it has been reviewed.")
        return True

    return False



def process_workshop_followups(send_template, template_name, language="en", limit=100):
    """Send due, approved-template reminders to interested leads."""
    if not template_name:
        raise ValueError("WORKSHOP_FOLLOWUP_TEMPLATE_NAME is not configured")
    conn = get_db()
    sent = 0
    try:
        c = conn.cursor()
        c.execute("""
            SELECT id,phone,COALESCE(full_name,'there'),event_id,reminder_stage
            FROM facebook_workshop_leads
            WHERE status IN ('awaiting_name','awaiting_location','awaiting_confirmation')
              AND reminder_stage < 2
              AND (
                (reminder_stage=0 AND created_at <= CURRENT_TIMESTAMP - INTERVAL '24 hours')
                OR
                (reminder_stage=1 AND last_reminder_at <= CURRENT_TIMESTAMP - INTERVAL '48 hours')
              )
            ORDER BY created_at ASC
            LIMIT %s
            FOR UPDATE SKIP LOCKED
        """, (limit,))
        rows = c.fetchall()
        for lead_id,phone,name,event_id,stage in rows:
            c.execute("SELECT title FROM training_events WHERE id=%s", (event_id,))
            event = c.fetchone()
            if not event:
                c.execute("UPDATE facebook_workshop_leads SET reminder_stage=2,updated_at=CURRENT_TIMESTAMP WHERE id=%s", (lead_id,))
                continue
            ok = send_template(phone, template_name, language, [name, event[0]])
            if ok:
                c.execute("""
                    UPDATE facebook_workshop_leads
                    SET reminder_stage=reminder_stage+1,last_reminder_at=CURRENT_TIMESTAMP,
                        updated_at=CURRENT_TIMESTAMP
                    WHERE id=%s
                """, (lead_id,))
                sent += 1
        conn.commit()
        return {"selected": len(rows), "sent": sent}
    except Exception:
        conn.rollback()
        raise
    finally:
        release_db(conn)


def facebook_lead_report(days=30):
    conn = get_db()
    try:
        c = conn.cursor()
        c.execute("""
            SELECT a.facebook_ad_id,a.campaign_name,e.title,
                   COUNT(l.id) AS leads,
                   COUNT(l.id) FILTER (WHERE l.status='deposit_approved') AS approved
            FROM facebook_workshop_ad_campaigns a
            JOIN training_events e ON e.id=a.event_id
            LEFT JOIN facebook_workshop_leads l ON l.facebook_ad_id=a.facebook_ad_id
              AND l.created_at >= CURRENT_TIMESTAMP - (%s * INTERVAL '1 day')
            GROUP BY a.facebook_ad_id,a.campaign_name,e.title
            ORDER BY leads DESC,a.created_at DESC
        """, (days,))
        return c.fetchall()
    finally:
        release_db(conn)
