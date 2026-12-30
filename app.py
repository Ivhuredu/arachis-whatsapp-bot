import hashlib
from urllib.parse import parse_qsl
import PyPDF2
import requests
from flask import Flask, request, jsonify, redirect, url_for
from database import get_db, release_db, init_db
import os
import json
import base64
import boto3
from botocore.client import Config
from urllib.parse import urlparse, unquote
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
from werkzeug.utils import secure_filename
from functools import wraps
from flask import Response
from dataclasses import dataclass
from menus import *
from config import *
from ai import *
from utils import safe_text
from services import *
from facebook_workshop_leads import handle_facebook_workshop_message, process_workshop_followups, facebook_lead_report
from admin_training_event_wizard import handle_admin_training_event

ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD")

def check_auth(username, password):
    return username == "admin" and password == ADMIN_PASSWORD
    
def authenticate():
    return Response(
        'Login required', 401,
        {'WWW-Authenticate': 'Basic realm="Admin Login"'}
    )

def requires_auth(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        auth = request.authorization
        if not auth or not check_auth(auth.username, auth.password):
            return authenticate()
        return f(*args, **kwargs)
    return decorated

import random
from datetime import datetime

def generate_booking_number(event_id):
    today = datetime.now().strftime("%y%m%d")
    rand = random.randint(1000, 9999)
    return f"AR-{event_id}-{today}-{rand}"


app = Flask(__name__)

app.config["MARKETPLACE_FOLDER"] = MARKETPLACE_FOLDER
app.config["UPLOAD_FOLDER"] = UPLOAD_FOLDER
app.config["APK_FOLDER"] = APK_FOLDER

# =========================
# CONFIG
# =========================
WHATSAPP_TOKEN = os.getenv("WHATSAPP_TOKEN")
PHONE_NUMBER_ID = os.getenv("PHONE_NUMBER_ID")
VERIFY_TOKEN = os.getenv("VERIFY_TOKEN")

openai_client = OpenAI(api_key=os.getenv("OPENAI_API_KEY"))

PAYNOW_INTEGRATION_ID = os.getenv("PAYNOW_INTEGRATION_ID", "").strip()
PAYNOW_INTEGRATION_KEY = os.getenv("PAYNOW_INTEGRATION_KEY", "").strip()
PAYNOW_PAID_STATUSES = {"paid"}

# ProSkill on-demand library: fixed US$5 per video; access is permanent.
LIVE_TRAINING_PRICE = 5.0
    
# =========================
# HELPERS
# =========================
def normalize_phone(phone):
    return phone if phone.startswith("+") else "+" + phone

def is_admin_phone(phone):
    return phone in ADMIN_NUMBERS
    
from datetime import date

def whatsapp_media_disabled_for(phone):
    if phone in ADMIN_NUMBERS:
        return False

    today = date.today()
    cutoff = date.fromisoformat(DISABLE_WHATSAPP_MEDIA_FROM)

    return today >= cutoff
    
def send_message(phone, text):
    url = f"https://graph.facebook.com/v18.0/{PHONE_NUMBER_ID}/messages"

    headers = {
        "Authorization": f"Bearer {WHATSAPP_TOKEN}",
        "Content-Type": "application/json"
    }

    if text is None:
        text = ""

    text = safe_text(text).strip()

    chunks = []
    max_len = 3000

    while len(text) > max_len:
        cut = text.rfind("\n", 0, max_len)
        if cut == -1:
            cut = max_len

        chunks.append(text[:cut].strip())
        text = text[cut:].strip()

    if text:
        chunks.append(text)

    for i, chunk in enumerate(chunks, start=1):

        if len(chunks) > 1:
            chunk = f"Part {i}/{len(chunks)}\n\n{chunk}"

        payload = {
            "messaging_product": "whatsapp",
            "to": phone.replace("+", ""),
            "type": "text",
            "text": {"body": chunk}
        }

        try:
            response = requests.post(
                url,
                headers=headers,
                json=payload,
                timeout=15
            )

            print("MESSAGE STATUS:", response.status_code)
            print("MESSAGE RESPONSE:", response.text)

            try:
                data = response.json()
                message_id = data["messages"][0]["id"]

                conn = get_db()
                c = conn.cursor()
                c.execute("""
                    INSERT INTO outbound_messages (phone, whatsapp_message_id, message_type, status)
                    VALUES (%s, %s, %s, %s)
                    ON CONFLICT (whatsapp_message_id)
                    DO UPDATE SET status='accepted', updated_at=CURRENT_TIMESTAMP
                """, (phone, message_id, "text", "accepted"))

                conn.commit()
                release_db(conn)

            except Exception as e:
                print("OUTBOUND SAVE ERROR:", e)

            if response.status_code != 200:
                log_activity(phone, "send_message_failed", response.text[:500])

        except Exception as e:
            print("SEND MESSAGE ERROR:", e)
            log_activity(phone, "send_message_exception", str(e)[:500])

def send_image(phone, image_url, caption=""):
    """
    Sends a marketplace product picture through WhatsApp Cloud API.

    The image_url must be public HTTPS, for example:
    https://arachis-whatsapp-bot-2.onrender.com/static/marketplace/dishwash_starter.jpg
    """

    url = f"https://graph.facebook.com/v18.0/{PHONE_NUMBER_ID}/messages"

    headers = {
        "Authorization": f"Bearer {WHATSAPP_TOKEN}",
        "Content-Type": "application/json"
    }

    payload = {
        "messaging_product": "whatsapp",
        "to": phone.replace("+", ""),
        "type": "image",
        "image": {
            "link": image_url,
            "caption": safe_text(caption)[:1000]
        }
    }

    try:
        response = requests.post(url, headers=headers, json=payload, timeout=15)

        print("IMAGE STATUS:", response.status_code)
        print("IMAGE RESPONSE:", response.text)

        if response.status_code != 200:
            log_activity(phone, "send_image_failed", response.text[:500])

    except Exception as e:
        print("SEND IMAGE ERROR:", e)
        log_activity(phone, "send_image_exception", str(e)[:500])

def send_image_by_id(phone, media_id, caption=""):
    """
    Sends a WhatsApp image using a stored WhatsApp media ID.
    Useful for customer-uploaded product pictures.
    """

    url = f"https://graph.facebook.com/v18.0/{PHONE_NUMBER_ID}/messages"

    headers = {
        "Authorization": f"Bearer {WHATSAPP_TOKEN}",
        "Content-Type": "application/json"
    }

    payload = {
        "messaging_product": "whatsapp",
        "to": phone.replace("+", ""),
        "type": "image",
        "image": {
            "id": media_id,
            "caption": safe_text(caption)[:1000]
        }
    }

    try:
        response = requests.post(url, headers=headers, json=payload, timeout=15)

        print("IMAGE ID STATUS:", response.status_code)
        print("IMAGE ID RESPONSE:", response.text)

        if response.status_code != 200:
            log_activity(phone, "send_image_id_failed", response.text[:500])

    except Exception as e:
        print("SEND IMAGE ID ERROR:", e)
        log_activity(phone, "send_image_id_exception", str(e)[:500])

def download_whatsapp_image(media_id):

    url = f"https://graph.facebook.com/v18.0/{media_id}"

    headers = {
        "Authorization": f"Bearer {WHATSAPP_TOKEN}"
    }

    r = requests.get(url, headers=headers)
    media_url = r.json()["url"]

    image = requests.get(media_url, headers=headers)

    path = f"/tmp/{media_id}.jpg"

    with open(path, "wb") as f:
        f.write(image.content)

    return path


def save_workshop_payment_proof(media_id, lead_id, media_type):
    """Download a WhatsApp payment attachment and store it privately in B2."""
    if not WHATSAPP_TOKEN:
        raise RuntimeError("WhatsApp access token is not configured.")
    headers = {"Authorization": f"Bearer {WHATSAPP_TOKEN}"}
    metadata_response = requests.get(f"https://graph.facebook.com/v18.0/{media_id}", headers=headers, timeout=20)
    metadata_response.raise_for_status()
    metadata = metadata_response.json()
    media_url = metadata.get("url")
    content_type = (metadata.get("mime_type") or "").lower()
    allowed_types = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "application/pdf": "pdf"}
    if not media_url or content_type not in allowed_types:
        raise ValueError("Unsupported payment proof file type.")
    file_response = requests.get(media_url, headers=headers, timeout=30)
    file_response.raise_for_status()
    file_bytes = file_response.content
    if not file_bytes or len(file_bytes) > 10 * 1024 * 1024:
        raise ValueError("Payment proof is empty or exceeds 10 MB.")
    object_key = f"workshop-payment-proofs/{lead_id}/{media_id}.{allowed_types[content_type]}"
    client = get_b2_client()
    client.put_object(Bucket=B2_BUCKET_NAME, Key=object_key, Body=file_bytes, ContentType=content_type, ServerSideEncryption="AES256")
    signed_url = client.generate_presigned_url(
        ClientMethod="get_object",
        Params={"Bucket": B2_BUCKET_NAME, "Key": object_key},
        ExpiresIn=7 * 24 * 60 * 60
    )
    return {"reference": f"b2://{B2_BUCKET_NAME}/{object_key}", "admin_url": signed_url}


def save_marketplace_whatsapp_image(product_id, media_id):
    """
    Copy a seller's WhatsApp image into the private Backblaze bucket.
    Store a stable b2:// reference; signed URLs are generated by the
    mobile marketplace endpoint when the app requests the catalogue.
    """
    if not WHATSAPP_TOKEN:
        raise RuntimeError("WhatsApp access token is not configured.")

    headers = {"Authorization": f"Bearer {WHATSAPP_TOKEN}"}
    metadata_response = requests.get(
        f"https://graph.facebook.com/v18.0/{media_id}",
        headers=headers,
        timeout=20
    )
    metadata_response.raise_for_status()
    metadata = metadata_response.json()

    media_url = metadata.get("url")
    content_type = (metadata.get("mime_type") or "").lower()
    allowed_types = {
        "image/jpeg": "jpg",
        "image/png": "png",
        "image/webp": "webp"
    }

    if not media_url or content_type not in allowed_types:
        raise ValueError("WhatsApp returned an unsupported image type.")

    image_response = requests.get(
        media_url, headers=headers, timeout=30
    )
    image_response.raise_for_status()
    image_bytes = image_response.content

    if not image_bytes or len(image_bytes) > 5 * 1024 * 1024:
        raise ValueError("Marketplace image is empty or exceeds 5 MB.")

    extension = allowed_types[content_type]
    object_key = f"marketplace/products/{product_id}.{extension}"

    get_b2_client().put_object(
        Bucket=B2_BUCKET_NAME,
        Key=object_key,
        Body=image_bytes,
        ContentType=content_type,
        CacheControl="public, max-age=86400"
    )

    image_reference = f"b2://{B2_BUCKET_NAME}/{object_key}"
    conn = get_db()
    try:
        c = conn.cursor()
        c.execute(
            "UPDATE marketplace_products SET image_url=%s WHERE id=%s",
            (image_reference, product_id)
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        release_db(conn)

    return image_reference

def seed_prices():
    conn = get_db()
    c = conn.cursor()

    prices = [
        ("SLES", 3.50, "kg"),
        ("Caustic Soda", 3.00, "kg"),
        ("Sulphonic Acid", 4.50, "litre"),
        ("Perfume", 1.0, "30ml"),
        ("Bermacol", 7.0, "kg"),
        ("Amido", 1.0, "100ml"),
        ("CAPB", 2.50, "500g"),
        ("Soda Ash", 2.00, "kg"),
        ("Glycerine", 5.0, "kg"),
        ("Petroleum Jelly", 3.50, "kg"),
        ("Perfume", 1.0, "30ml"),
        ("Dye Yellow-Oil based", 2.0, "10ml"),
        ("White Oil", 2.25, "500g"),
        ("Pine Oil", 10.0, "litre"),
        ("Sodium Hypochlorite", 2.0, "kg"),
        ("Butyl Glycol", 7.0, "kg"),
        ("Sodium Metasillicate", 0.75, "250g"),
        ("Bermacol", 0.50, "20g"),
        ("Acid Stable Perfume", 1.0, "30ml"),
        ("Ardogen", 7.0, "kg"),
        ("Citric Acid", 5.0, "kg"),
        ("Ethanol", 3.0, "kg"),
        ("Paraffin Oil", 4.50, "kg"),
        ("Fragrance Oil", 1.0, "30ml"),
        ("Pine Gel Container", 0.25, "1litre"),
        ("Dishwash Container", 0.25, "750ml"),
        ("Foam Bath Container", 0.30, "1litre"),
        ("NP9", 5.5, "kg"),
        ("NP6", 6.0, "kg")
    ]

    for p in prices:
        c.execute("""
        INSERT INTO ingredient_prices (name, price_per_unit, unit)
        VALUES (%s,%s,%s)
        ON CONFLICT (name) DO UPDATE
        SET price_per_unit = EXCLUDED.price_per_unit
        """, p)

    conn.commit()
    release_db(conn)

def get_all_prices():

    conn = get_db()
    c = conn.cursor()

    c.execute("SELECT name, price_per_unit, unit FROM ingredient_prices")

    rows = c.fetchall()
    release_db(conn)

    price_text = ""

    for r in rows:
        price_text += f"{r[0]}: ${r[1]} per {r[2]}\n"

    return price_text


def send_pdf(phone, pdf_url, caption):
    """Send lesson notes as a WhatsApp document.

    Lesson access is checked by the caller. This helper must not disable PDFs
    globally based on the old media cutoff date.
    """
    url = f"https://graph.facebook.com/v18.0/{PHONE_NUMBER_ID}/messages"
    headers = {
        "Authorization": f"Bearer {WHATSAPP_TOKEN}",
        "Content-Type": "application/json"
    }
    payload = {
        "messaging_product": "whatsapp",
        "to": phone.replace("+", ""),
        "type": "document",
        "document": {"link": pdf_url, "caption": safe_text(caption)[:1000]}
    }
    try:
        response = requests.post(url, headers=headers, json=payload, timeout=20)
        print("PDF SEND STATUS:", phone, response.status_code)
        print("PDF SEND RESPONSE:", response.text[:1000])
        if response.status_code not in (200, 201):
            log_activity(phone, "send_pdf_failed", response.text[:500])
            return False
        return True
    except Exception as e:
        print("PDF SEND ERROR:", phone, type(e).__name__, str(e)[:500])
        log_activity(phone, "send_pdf_exception", str(e)[:500])
        return False

def send_voice(phone, audio_url):

    # Lesson audio is available to students through the WhatsApp lesson catalogue.
    url = f"https://graph.facebook.com/v18.0/{PHONE_NUMBER_ID}/messages"

    headers = {
        "Authorization": f"Bearer {WHATSAPP_TOKEN}",
        "Content-Type": "application/json"
    }

    payload = {
        "messaging_product": "whatsapp",
        "to": phone.replace("+", ""),
        "type": "audio",
        "audio": {
            "link": audio_url
        }
    }

    response = requests.post(url, headers=headers, json=payload, timeout=15)

    print("VOICE STATUS:", response.status_code)
    print("VOICE RESPONSE:", response.text)

def send_app_download(phone):
    render_apk_url = "https://arachis-whatsapp-bot-2.onrender.com/static/apk/arachis.apk"

    url = f"https://graph.facebook.com/v18.0/{PHONE_NUMBER_ID}/messages"

    headers = {
        "Authorization": f"Bearer {WHATSAPP_TOKEN}",
        "Content-Type": "application/json"
    }

    send_message(
        phone,
        "📱 *ARACHIS ONLINE TRAINING APP*\n\n"
        "The app file is being sent below.\n\n"
        "After downloading:\n"
        "1️⃣ Tap the APK file\n"
        "2️⃣ Allow installation if asked\n"
        "3️⃣ Open the app\n"
        "4️⃣ Login using your approved WhatsApp number"
    )

    payload = {
        "messaging_product": "whatsapp",
        "to": phone.replace("+", ""),
        "type": "document",
        "document": {
            "link": render_apk_url,
            "filename": "Arachis_Online_Training.apk",
            "caption": "📱 Arachis Online Training App"
        }
    }

    response = requests.post(url, headers=headers, json=payload, timeout=30)

    print("APK SEND STATUS:", response.status_code)
    print("APK SEND RESPONSE:", response.text)

    send_message(
        phone,
        "Alternative download from APKPure:\n"
        f"{APKPURE_URL}"
    )

import time

def send_audio_series(phone, module):

    # Lesson audio is available to students through the WhatsApp lesson catalogue.
    base_url = "https://arachis-whatsapp-bot-2.onrender.com/static/audio"

    found = False

    for i in range(1, 10):

        # file WITHOUT cache first
        clean_url = f"{base_url}/{module}_{i}.ogg"

        r = requests.get(clean_url)

        if r.status_code == 200:
            found = True

            # tell user which part
            send_message(phone, f"▶️ Part {i}")

            # 🔥 CACHE FIX (VERY IMPORTANT)
            versioned_url = clean_url + f"?v={int(time.time())}"

            send_voice(phone, versioned_url)

        else:
            break

    # Fallback to a single audio file when numbered parts are not present.
    if not found:
        clean_url = f"{base_url}/{module}.ogg"
        try:
            audio_check = requests.get(clean_url, timeout=15)
            if audio_check.status_code == 200:
                versioned_url = clean_url + f"?v={int(time.time())}"
                send_voice(phone, versioned_url)
            else:
                send_message(
                    phone,
                    "ℹ️ Audio for this lesson is not uploaded yet. "
                    "You can still use the PDF notes sent below."
                )
        except Exception as e:
            print("AUDIO CHECK ERROR:", module, type(e).__name__, str(e)[:300])
            send_message(
                phone,
                "ℹ️ Audio could not be loaded right now. "
                "You can still use the PDF notes sent below."
            )


def paynow_hash(values_in_order, integration_key):
    """
    Paynow's documented algorithm: concatenate the message's values (in the
    exact order they appear, excluding the hash field itself), append the
    integration key, UTF-8 encode, SHA512, output as UPPERCASE hex.
    The key is lower-cased first — every real Paynow key is already lower-case,
    so this only matters if you ever get one that isn't, but both official SDKs
    do it and skipping it is a silent, hard-to-spot failure mode.
    """
    joined = "".join(values_in_order) + integration_key.lower()
    return hashlib.sha512(joined.encode("utf-8")).hexdigest().upper()


def verify_paynow_response(raw_body, integration_key):
    """
    Verifies ANY message from Paynow (initiate response, poll response, or the
    /paynow/result webhook body) against its own hash. Hashes every field that
    actually arrived, in arrival order — never a fixed/documented field list,
    since Paynow sends fields (e.g. paynowreference) that aren't in the official
    table but ARE inside the digest. Returns the parsed fields dict, or None if
    the hash doesn't check out (meaning: never trust this message).
    """
    pairs = parse_qsl(raw_body, keep_blank_values=True)
    received_hash = next((v for k, v in pairs if k.lower() == "hash"), None)
    if not received_hash:
        return None

    values = [v for k, v in pairs if k.lower() != "hash"]
    if paynow_hash(values, integration_key) != received_hash.upper():
        return None

    return {k.lower(): v for k, v in pairs}

def normalize_ecocash_msisdn(phone):
    # Paynow wants local format (0773xxxxxx), not the +263 format you store for WhatsApp.
    p = phone.strip()
    if p.startswith("+263"):
        return "0" + p[4:]
    if p.startswith("263"):
        return "0" + p[3:]
    return p

def initiate_paynow_mobile_payment(
    student_phone,
    payment_phone,
    package,
    amount,
    method="ecocash"
):
    if not PAYNOW_INTEGRATION_ID or not PAYNOW_INTEGRATION_KEY:
        return False, "Payments are not set up yet. Contact admin.", None

    payment_phone = normalize_ecocash_msisdn(payment_phone)

    reference = f"PN-{int(time.time())}-{random.randint(1000, 9999)}"

    base_url = "https://arachis-whatsapp-bot-2.onrender.com"

    fields = [
        ("id", PAYNOW_INTEGRATION_ID),
        ("reference", reference),
        ("amount", f"{amount:.2f}"),
        ("additionalinfo", f"Arachis {package} package"),
        ("returnurl", f"{base_url}/paynow/return?reference={reference}"),
        ("resulturl", f"{base_url}/paynow/result"),
        ("authemail", "nkomobeloved3@gmail.com"),
        ("phone", payment_phone),
        ("method", method),
        ("merchanttrace", reference[-32:]),
        ("status", "Message"),
    ]

    fields.append(
        (
            "hash",
            paynow_hash(
                [v for _, v in fields],
                PAYNOW_INTEGRATION_KEY
            )
        )
    )

    try:
        response = requests.post(
            "https://www.paynow.co.zw/interface/remotetransaction",
            data=dict(fields),
            timeout=20
        )

    except Exception as e:
        print("PAYNOW CONNECTION ERROR:", e)

        return (
            False,
            "Could not reach Paynow. Please try again.",
            None
        )

    parsed = verify_paynow_response(
        response.text,
        PAYNOW_INTEGRATION_KEY
    )

    if not parsed:

        print(
            "PAYNOW HASH MISMATCH ON INITIATE:",
            response.text
        )

        return (
            False,
            "Payment could not be started safely. Please try again.",
            None
        )

    if parsed.get("status", "").lower() != "ok":

        return (
            False,
            parsed.get(
                "error",
                "Payment could not be started."
            ),
            None
        )

    conn = get_db()
    c = conn.cursor()

    c.execute("""
        INSERT INTO paynow_transactions (
            reference,
            student_phone,
            payment_phone,
            phone,
            package,
            amount,
            method,
            status,
            poll_url,
            merchant_trace
        )
        VALUES (%s,%s,%s,%s,%s,%s,%s,'sent',%s,%s)
    """, (
        reference,
        student_phone,
        payment_phone,
        student_phone,
        package,
        amount,
        method,
        parsed.get("pollurl", ""),
        reference[-32:]
    ))

    conn.commit()
    release_db(conn)

    return (
        True,
        "Check your EcoCash phone for the payment prompt and enter your PIN to complete the payment.",
        reference
    )

def apply_paynow_payment(reference):

    conn = get_db()
    c = conn.cursor()

    c.execute("""
        SELECT
            student_phone,
            payment_phone,
            phone,
            package,
            status
        FROM paynow_transactions
        WHERE reference=%s
    """, (reference,))

    row = c.fetchone()

    if not row:
        release_db(conn)

        print(
            "PAYNOW APPLY ERROR: transaction not found:",
            reference
        )

        return False

    student_phone = row[0]
    payment_phone = row[1]
    old_phone = row[2]
    package = row[3]
    current_status = row[4]

    # Backwards compatibility with old transactions
    if not student_phone:
        student_phone = old_phone

    # Keep paid transactions eligible for idempotent entitlement repair.
    # The paid flag is now committed together with the access grant below.
    was_paid = str(current_status or "").lower() == "paid"
    release_db(conn)

    # ==========================================
    # LIVE TRAINING PAYMENT
    # ==========================================

    if package.startswith("live_training_class_"):

        # A student can purchase Live Training before logging in.
        # Ensure the WhatsApp number exists in users so later login can succeed.
        conn = get_db()
        c = conn.cursor()
        c.execute("""
            INSERT INTO users (phone, state, payment_status, is_paid)
            VALUES (%s, 'main', 'approved', 1)
            ON CONFLICT (phone) DO NOTHING
        """, (student_phone,))
        conn.commit()
        release_db(conn)

        try:
            class_id = int(
                package.replace(
                    "live_training_class_",
                    ""
                )
            )
        except ValueError:

            print(
                "INVALID LIVE TRAINING PACKAGE:",
                package
            )

            return False

        conn = get_db()
        c = conn.cursor()

        c.execute("""
            INSERT INTO live_training_access
                (
                    phone,
                    class_id,
                    payment_reference
                )
            VALUES (%s, %s, %s)
            ON CONFLICT (phone, class_id)
            DO NOTHING
        """, (
            student_phone,
            class_id,
            reference
        ))

        c.execute("""
            UPDATE paynow_transactions
            SET status='paid', updated_at=CURRENT_TIMESTAMP
            WHERE reference=%s
        """, (reference,))
        conn.commit()
        release_db(conn)

        if not was_paid:
            send_message(
                student_phone,
                "🎉 *VIDEO PURCHASE SUCCESSFUL!*\n\n"
                "💵 Amount Paid: $5\n"
                "✅ You now have lifetime access to this video.\n\n"
                "Open the ProSkill App and watch it whenever you want."
            )
            send_admin_alert(
                "VIDEO PAYMENT APPROVED",
                f"Student: {student_phone}\nVideo/Class ID: {class_id}\n"
                f"Amount: $5.00\nPaynow reference: {reference}\n"
                "Access: lifetime video access granted"
            )

        log_activity(
            student_phone,
            "live_training_payment",
            f"Class {class_id} | {reference}"
        )

        print(
            "LIVE TRAINING ACCESS GRANTED:",
            student_phone,
            "class:",
            class_id,
            "reference:",
            reference
        )

        return True

    # ------------------------------------------
    # NEW FORMULA PACKAGES
    # ------------------------------------------

    base_package = package.split("|", 1)[0].strip().lower()

    if base_package in [
        "formula_custom",
        "formula_2",
        "formula_10",
        "formula_all"
    ]:

        conn = get_db()
        c = conn.cursor()

        # New students are allowed to pay before logging in. Create the
        # account row now so the successful payment can unlock it.
        c.execute("""
            INSERT INTO users (phone, state, payment_status, is_paid)
            VALUES (%s, 'main', 'approved', 1)
            ON CONFLICT (phone) DO NOTHING
        """, (student_phone,))
        conn.commit()

        selected_modules = []

        if "|" in package:
            encoded_modules = package.split("|", 1)[1].strip()
            if encoded_modules:
                selected_modules = [
                    item.strip() for item in encoded_modules.split(",") if item.strip()
                ]

        if not selected_modules and base_package != "formula_all":
            selected_modules = get_custom_modules(student_phone)

        if base_package == "formula_all":
            selected_modules = (
                DETERGENT_MODULES +
                BEVERAGE_MODULES +
                SPICES_MODULES +
                ADVANCED_MODULES
            )

        selected_modules = list(dict.fromkeys(selected_modules))

        required_count = {
            "formula_custom": 1,
            "formula_2": 2,
            "formula_10": 10
        }.get(base_package)

        if required_count is not None and len(selected_modules) != required_count:
            release_db(conn)
            print(
                "FORMULA PAYMENT ERROR:",
                base_package,
                "expected", required_count,
                "received", len(selected_modules)
            )
            return False

        for module in selected_modules:
            c.execute("""
                INSERT INTO module_access (phone, module)
                VALUES (%s, %s)
                ON CONFLICT (phone, module) DO NOTHING
            """, (student_phone, module))

        c.execute("""
            UPDATE users
            SET
                is_paid=1,
                payment_status='approved',
                package='custom',
                pending_purchase=NULL
            WHERE phone=%s
        """, (student_phone,))

        c.execute("""
            UPDATE paynow_transactions
            SET status='paid', updated_at=CURRENT_TIMESTAMP
            WHERE reference=%s
        """, (reference,))
        conn.commit()
        release_db(conn)

        formula_amount = {
            "formula_custom": 3.0,
            "formula_2": 5.0,
            "formula_10": 10.0,
            "formula_all": 20.0
        }[base_package]

        if not was_paid:
            send_message(
                student_phone,
                "🎉 *PAYMENT SUCCESSFUL!*\n\n"
                f"📚 Formula Package: {base_package.replace('_', ' ').title()}\n"
                f"💵 Paid: ${formula_amount:.2f}\n\n"
                f"✅ {len(selected_modules)} formula(s) unlocked.\n"
                "📱 Open the ProSkill App to access your lessons."
            )

        if not was_paid:
            send_admin_alert(
                "FORMULA PAYMENT APPROVED",
                f"Student: {student_phone}\nPackage: {base_package}\n"
                f"Amount: ${formula_amount:.2f}\n"
                f"Formulas unlocked: {len(selected_modules)}\nPaynow reference: {reference}"
            )
        log_activity(student_phone, "formula_package_payment", reference)
        return True

    # ------------------------------------------
    # Determine package access
    # ------------------------------------------

    has_spices = 1 if package in [
        "spices",
        "advanced"
    ] else 0

    has_advanced = 1 if package == "advanced" else 0

    # ------------------------------------------
    # Activate student's account
    # ------------------------------------------

    conn = get_db()
    c = conn.cursor()

    c.execute("""
        INSERT INTO users (phone, state, payment_status, is_paid)
        VALUES (%s, 'main', 'approved', 1)
        ON CONFLICT (phone) DO NOTHING
    """, (student_phone,))
    c.execute("""
        UPDATE users
        SET
            is_paid=1,
            payment_status='approved',
            package=%s,
            has_spices=CASE
                WHEN %s=1 THEN 1
                ELSE has_spices
            END,
            has_advanced=CASE
                WHEN %s=1 THEN 1
                ELSE has_advanced
            END,
            pending_purchase=NULL
        WHERE phone=%s
        RETURNING phone
    """, (
        package,
        has_spices,
        has_advanced,
        student_phone
    ))

    activated_user = c.fetchone()

    c.execute("""
        UPDATE paynow_transactions
        SET status='paid', updated_at=CURRENT_TIMESTAMP
        WHERE reference=%s
    """, (reference,))
    conn.commit()
    release_db(conn)

    if not activated_user:

        print(
            "PAYNOW WARNING: payment successful but "
            "student account was not found:",
            student_phone
        )

        return False

    # ------------------------------------------
    # Notify student
    # ------------------------------------------

    if not was_paid:
        send_message(
            student_phone,
            "🎉 *PAYMENT SUCCESSFUL!*\n\n"
            f"Package: *{package.upper()}*\n\n"
            "✅ Your payment has been confirmed by Paynow.\n"
            "✅ Your package is now active.\n"
            "✅ Your lessons are unlocked.\n\n"
            "Type *MENU* to continue."
        )

    # ------------------------------------------
    # Log payment
    # ------------------------------------------

    if not was_paid:
        send_admin_alert(
            "PAYNOW PAYMENT APPROVED",
            f"Student: {student_phone}\nPayment number: {payment_phone or student_phone}\n"
            f"Package: {package.upper()}\nPaynow reference: {reference}\n"
            "Access: package activated"
        )
    log_activity(
        student_phone,
        "paynow_payment_applied",
        reference
    )

    print(
        "PAYNOW PAYMENT ACTIVATED:",
        reference,
        "student:",
        student_phone,
        "payment:",
        payment_phone,
        "package:",
        package
    )

    return True

# =========================
# ADMIN ALERTS
# =========================
def send_admin_alert(title, body):
    """Send admin alerts and report WhatsApp API rejections in Render logs."""
    if not WHATSAPP_TOKEN or not PHONE_NUMBER_ID:
        print("ADMIN ALERT CONFIG ERROR: missing WhatsApp token or phone number ID.")
        return False

    url = f"https://graph.facebook.com/v18.0/{PHONE_NUMBER_ID}/messages"
    headers = {
        "Authorization": f"Bearer {WHATSAPP_TOKEN}",
        "Content-Type": "application/json"
    }
    message_text = f"🔔 {title}\n\n{body}"
    all_sent = True

    for admin in ADMIN_NUMBERS:
        payload = {
            "messaging_product": "whatsapp",
            "to": admin.replace("+", ""),
            "type": "text",
            "text": {"body": message_text[:4000]}
        }
        try:
            response = requests.post(url, headers=headers, json=payload, timeout=15)
            print("ADMIN ALERT STATUS:", admin, response.status_code, response.text[:1000])
            if response.status_code not in (200, 201):
                all_sent = False
                log_activity(admin, "admin_alert_rejected", f"{title}: {response.text[:400]}")
        except Exception as e:
            all_sent = False
            print(f"ADMIN ALERT FAILED for {admin}:", type(e).__name__, str(e)[:500])
            try:
                log_activity(admin, "admin_alert_exception", f"{title}: {str(e)[:400]}")
            except Exception:
                pass
    return all_sent
    
def send_template(phone, template_name):

    url = f"https://graph.facebook.com/v18.0/{PHONE_NUMBER_ID}/messages"

    headers = {
        "Authorization": f"Bearer {WHATSAPP_TOKEN}",
        "Content-Type": "application/json"
    }

    payload = {
        "messaging_product": "whatsapp",
        "to": phone.replace("+", ""),
        "type": "template",
        "template": {
            "name": template_name,
            "language": {"code": "en"}
        }
    }

    response = requests.post(url, headers=headers, json=payload, timeout=15)

    print("🔥 TEMPLATE STATUS:", response.status_code)
    print("🔥 TEMPLATE RESPONSE:", response.text)

    try:
        data = response.json()
        message_id = data["messages"][0]["id"]

        conn = get_db()
        c = conn.cursor()
        c.execute("""
            INSERT INTO template_messages (phone, template_name, whatsapp_message_id, status)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (whatsapp_message_id)
            DO UPDATE SET status='accepted', updated_at=CURRENT_TIMESTAMP
        """, (phone, template_name, message_id, "accepted"))

        conn.commit()
        release_db(conn)

    except Exception as e:
        print("TEMPLATE SAVE ERROR:", e)

    return response.status_code, response.text
    
def update_metrics(phone, event):
    conn = get_db()
    c = conn.cursor()

    # ensure row exists
    c.execute("""
        INSERT INTO student_metrics (phone)
        VALUES (%s)
        ON CONFLICT (phone) DO NOTHING
    """, (phone,))

    if event == "message":
        c.execute("""
            UPDATE student_metrics
            SET total_messages = total_messages + 1,
                last_active = CURRENT_TIMESTAMP
            WHERE phone=%s
        """, (phone,))

    elif event == "ai":
        c.execute("""
            UPDATE student_metrics
            SET ai_questions = ai_questions + 1,
                last_active = CURRENT_TIMESTAMP
            WHERE phone=%s
        """, (phone,))

    elif event == "module":
        c.execute("""
            UPDATE student_metrics
            SET modules_opened = modules_opened + 1,
                last_active = CURRENT_TIMESTAMP
            WHERE phone=%s
        """, (phone,))

    conn.commit()
    release_db(conn)

def mark_paid(phone):
    conn = get_db()
    c = conn.cursor()
    c.execute(
        "UPDATE users SET is_paid=1, payment_status='approved' WHERE phone=%s",
        (phone,)
    )
    conn.commit()
    release_db(conn)

def revoke_access(phone):
    conn = get_db()
    c = conn.cursor()

    # remove paid access
    c.execute("""
        UPDATE users
        SET is_paid=0,
            payment_status='revoked',
            package='none',
            active_module=NULL
        WHERE phone=%s
    """, (phone,))

    # remove opened lesson access
    c.execute("DELETE FROM module_access WHERE phone=%s", (phone,))

    # remove custom selected modules
    c.execute("DELETE FROM custom_module_access WHERE phone=%s", (phone,))

    # remove AI memory
    c.execute("DELETE FROM ai_memory WHERE phone=%s", (phone,))

    conn.commit()
    release_db(conn)
    
    log_activity(phone, "access_revoked", "admin")

def already_processed_message(message_id, phone, incoming):
    conn = get_db()
    c = conn.cursor()

    try:
        c.execute("""
            INSERT INTO processed_messages (whatsapp_message_id, phone, incoming)
            VALUES (%s, %s, %s)
            ON CONFLICT (whatsapp_message_id) DO NOTHING
            RETURNING whatsapp_message_id
        """, (message_id, phone, incoming))

        inserted = c.fetchone()
        conn.commit()
        release_db(conn)

        return inserted is None

    except Exception as e:
        print("DEDUP ERROR:", e)
        conn.rollback()
        release_db(conn)
        return False
        
import re

def extract_ecocash_details(text):
    """
    Extract payment amount and EcoCash reference from a real EcoCash confirmation SMS.

    This function deliberately rejects app shortcut messages such as:
    ARACHIS_APP_PAYMENT_CONFIRMATION

    The app message must only move the user into awaiting_payment.
    It must never approve payment by itself.
    """

    if not text:
        return None, None, None

    original_text = text
    text = text.replace(",", "")
    lower_text = text.lower()

    # Never treat app commands as payment proof
    blocked_app_commands = [
        "arachis_app_payment_confirmation",
        "arachis_marketplace_order",
        "arachis_marketplace_sell"
    ]

    if any(cmd in lower_text for cmd in blocked_app_commands):
        return None, None, None

    # Must look like a real EcoCash message
    ecocash_keywords = [
        "ecocash",
        "you have received",
        "received",
        "transfer",
        "transaction",
        "txn",
        "ref",
        "reference"
    ]

    if not any(k in lower_text for k in ecocash_keywords):
        return None, None, None

    # Amount patterns commonly seen in EcoCash messages
    amount_match = re.search(
        r"(?:usd|zwg|\$)\s*(\d+(?:\.\d{1,2})?)|amount[:\s]*(\d+(?:\.\d{1,2})?)",
        text,
        re.I
    )

    amount = None

    if amount_match:
        amount_text = amount_match.group(1) or amount_match.group(2)
        amount = float(amount_text)

    # Reference must be explicit and reasonably long
    ref_match = re.search(
        r"(?:reference|ref|transaction\s*id|txn\s*id|code)[:\s#-]*([A-Za-z0-9]{6,})",
        text,
        re.I
    )

    reference = ref_match.group(1).strip() if ref_match else None

    # Optional sender number
    phone_match = re.search(r"07\d{8}", original_text)
    sender = phone_match.group(0) if phone_match else None

    return amount, reference, sender

def verify_and_apply_payment(phone, message):

    amount, reference, sender = extract_ecocash_details(message)

    if not reference:
        return False, "Handina kuona reference number mu message."

    if not amount:
        return False, "Handina kuona mari yatumirwa muSMS."

    ecocash_keywords = ["ecocash", "transfer", "paid", "you have received", "transaction", "cash out"]

    if not any(k in message.lower() for k in ecocash_keywords):
        return False, "Tumira EcoCash confirmation SMS chaiyo."

    conn = get_db()
    c = conn.cursor()

    c.execute("SELECT 1 FROM payments WHERE reference=%s", (reference,))
    if c.fetchone():
        release_db(conn)
        return False, "Reference yakamboshandiswa kare."

    c.execute("SELECT package FROM users WHERE phone=%s", (phone,))
    package_row = c.fetchone()
    selected_package = package_row[0] if package_row else "none"

    c.execute("SELECT package, pending_purchase FROM users WHERE phone=%s", (phone,))
    package_row = c.fetchone()

    current_package = package_row[0] if package_row else "none"
    pending_purchase = package_row[1] if package_row else None

    if pending_purchase == "advanced_full":
        if amount < ADVANCED_PRICE:
            release_db(conn)
            return False, "Mari ishoma. Advanced Full Package iri $20."
        package = "advanced"

    elif pending_purchase == "spices_full":
        if amount < SPICES_PRICE:
            release_db(conn)
            return False, "Mari ishoma. Spices & Seasonings package iri $10."
        package = "spices"

    elif pending_purchase == "upgrade_basic_to_premium":
        if amount < UPGRADE_BASIC_TO_PREMIUM:
            release_db(conn)
            return False, "Mari ishoma. Upgrade yeBasic to Premium iri $5."
        package = "premium"

    elif pending_purchase == "upgrade_basic_to_spices":
        if amount < UPGRADE_BASIC_TO_SPICES:
            release_db(conn)
            return False, "Mari ishoma. Add Spices iri $5."
        package = current_package

    elif pending_purchase == "upgrade_basic_to_advanced":
        if amount < UPGRADE_BASIC_TO_ADVANCED:
            release_db(conn)
            return False, "Mari ishoma. Basic to Advanced upgrade iri $10."
        package = "advanced"

    elif pending_purchase == "upgrade_premium_to_spices":
        if amount < UPGRADE_PREMIUM_TO_SPICES:
            release_db(conn)
            return False, "Mari ishoma. Premium add Spices iri $5."
        package = current_package

    elif pending_purchase == "upgrade_premium_to_advanced":
        if amount < UPGRADE_PREMIUM_TO_ADVANCED:
            release_db(conn)
            return False, "Mari ishoma. Premium to Advanced upgrade iri $7."
        package = "advanced"

    elif current_package == "custom":
        selected_modules = get_custom_modules(phone)
        expected_amount = len(selected_modules) * CUSTOM_PRICE_PER_MODULE

        if expected_amount <= 0:
            release_db(conn)
            return False, "Hausati wasarudza ma formula eCustom Package."

        if amount < expected_amount:
            release_db(conn)
            return False, f"Mari ishoma. Custom package yako iri ${expected_amount:.2f}."

        package = "custom"

    elif current_package == "basic":
        if amount < BASIC_PRICE:
            release_db(conn)
            return False, f"Mari ishoma. Basic package iri ${BASIC_PRICE:.2f}."
        package = "basic"

    elif current_package == "premium":
        if amount < PREMIUM_PRICE:
            release_db(conn)
            return False, f"Mari ishoma. Premium package iri ${PREMIUM_PRICE:.2f}."
        package = "premium"
        
    c.execute("""
        INSERT INTO payments (phone, reference, amount, raw_text)
        VALUES (%s,%s,%s,%s)
    """, (phone, reference, amount, message))

    conn.commit()
    release_db(conn)

    mark_paid(phone)

    if package == "custom":

        selected_modules = get_custom_modules(phone)

        conn = get_db()
        c = conn.cursor()

        for module in selected_modules:
            c.execute("""
                INSERT INTO module_access (phone, module)
                VALUES (%s, %s)
                ON CONFLICT (phone, module) DO NOTHING
            """, (phone, module))

        conn.commit()
        release_db(conn)

    conn = get_db()
    c = conn.cursor()
    has_spices = 0
    has_advanced = 0

    if pending_purchase in ["spices_full", "upgrade_basic_to_spices", "upgrade_premium_to_spices"]:
        has_spices = 1

    if pending_purchase in ["advanced_full", "upgrade_basic_to_advanced", "upgrade_premium_to_advanced"]:
        has_spices = 1
        has_advanced = 1

    if package == "advanced":
        has_spices = 1
        has_advanced = 1

    c.execute("""
        UPDATE users
        SET package=%s,
            has_spices = CASE WHEN %s=1 THEN 1 ELSE has_spices END,
            has_advanced = CASE WHEN %s=1 THEN 1 ELSE has_advanced END,
            pending_purchase=NULL
        WHERE phone=%s
    """, (package, has_spices, has_advanced, phone))
    conn.commit()
    release_db(conn)

    send_admin_alert(
        "AUTO PAYMENT APPROVED",
        f"Phone: {phone}\nPaid: ${amount}\nPackage: {package.upper()}\nRef: {reference}"
    )

    return True, f"🎉 Payment confirmed!\nPackage: {package.upper()}\nWava kukwanisa kuvhura ma lessons."

def admin_training_events():

    events = get_all_training_events()

    if not events:
        return "❌ No training events found."

    msg = "📅 *TRAINING EVENTS*\n\n"

    for e in events:

        (
            event_id,
            title,
            city,
            venue,
            event_date,
            start_time,
            fee,
            deposit,
            status,
            booked,
            seats
        ) = e

        available = seats - booked

        msg += (
            f"🆔 {event_id}\n"
            f"📌 {title}\n"
            f"🏙 City: {city}\n"
            f"📍 Venue: {venue}\n"
            f"📅 Date: {event_date}\n"
            f"🕘 Time: {start_time}\n"
            f"💵 Fee: ${fee}\n"
            f"💰 Deposit: ${deposit}\n"
            f"👥 Seats: {booked}/{seats}\n"
            f"✅ Available: {available}\n"
            f"📖 Status: {status}\n"
            "-----------------------------\n"
        )

    return msg

def add_training_event(
    title,
    city,
    venue,
    event_date,
    start_time,
    end_time,
    fee,
    deposit,
    products,
    seats
):

    conn = get_db()
    c = conn.cursor()

    c.execute("""
        INSERT INTO training_events(
            title,
            city,
            venue,
            event_date,
            start_time,
            end_time,
            fee,
            deposit,
            products_taught,
            total_seats
        )
        VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
    """,(
        title,
        city,
        venue,
        event_date,
        start_time,
        end_time,
        fee,
        deposit,
        products,
        seats
    ))

    conn.commit()
    release_db(conn)

def extract_pdf_text(pdf_filename):

    try:
        path = os.path.join("static/lessons", pdf_filename)

        with open(path, "rb") as file:
            reader = PyPDF2.PdfReader(file)
            text = ""

            for page in reader.pages:
                text += page.extract_text() + "\n"

        return text

    except Exception as e:
        print("PDF READ ERROR:", e)
        return ""

def clean_pdf_text(text: str) -> str:
    if not text:
        return ""

    
    text = safe_text(text)

    # remove null bytes (critical for postgres)
    text = text.replace("\x00", "")

    # remove other invisible control chars except newline/tab
    text = "".join(ch for ch in text if ord(ch) >= 32 or ch in "\n\t")

    # compress excessive whitespace
    text = " ".join(text.split())

    return text

def save_pdf_to_db(module_name, pdf_filename):

    raw_text = extract_pdf_text(pdf_filename)
    text = clean_pdf_text(raw_text)

    if not text:
        print("No text extracted")
        return

    conn = get_db()
    c = conn.cursor()

    text = text[:15000]

    c.execute("""
        INSERT INTO lesson_content (module, content)
        VALUES (%s, %s)
        ON CONFLICT (module)
        DO UPDATE SET content = EXCLUDED.content
    """, (module_name, text))

    conn.commit()
    release_db(conn)

    print(f"Saved {module_name} to database")

def auto_sync_lessons():

    folder = "static/lessons"

    if not os.path.exists(folder):
        return

    conn = get_db()
    c = conn.cursor()

    for file in os.listdir(folder):

        if not file.endswith(".pdf"):
            continue

        module = file.replace(".pdf","")

        c.execute("SELECT 1 FROM lesson_content WHERE module=%s",(module,))
        exists = c.fetchone()

        if not exists:
            print("Auto learning lesson:", module)
            save_pdf_to_db(module, file)

    release_db(conn)

def get_lesson_from_db(module_name):

    conn = get_db()
    c = conn.cursor()

    c.execute(
        "SELECT content FROM lesson_content WHERE module=%s",
        (module_name,)
    )

    row = c.fetchone()
    release_db(conn)

    if row:
        return row[0]

    return ""

def get_relevant_lesson_chunk(module, question):

    lesson = get_lesson_from_db(module)

    if not lesson:
        return ""

    chunks = lesson.split("\n")
    question_words = question.lower().split()

    scored_chunks = []

    for chunk in chunks:
        text = chunk.lower()
        score = sum(1 for w in question_words if w in text)

        if score > 0:
            scored_chunks.append((score, chunk))

    scored_chunks.sort(reverse=True)

    top_chunks = [c[1] for c in scored_chunks[:3]]

    return "\n".join(top_chunks) if top_chunks else lesson[:1000]
   
def allowed_file(filename):
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS

def allowed_image_file(filename):
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_IMAGE_EXTENSIONS

def load_lessons():

    lessons = {}

    folder = "static/lessons"

    if not os.path.exists(folder):
        return lessons

    for file in os.listdir(folder):

        if file.endswith(".pdf"):

            module = file.replace(".pdf", "")

            label = module.replace("_", " ").title()

            lessons[module] = (file, f"📘 {label}")

    return lessons

ALL_MODULES = load_lessons()

def get_audio_url(module):
    return f"https://arachis-whatsapp-bot-2.onrender.com/static/audio/{module}.ogg"

def get_drink_modules():

    modules = load_lessons()

    return [
        k for k in modules
        if "drink" in k or "syrup" in k or "cordial" in k
    ]



def build_product_list_message(phone, products, title):
    if not products:
        return (
            f"🛒 *{title}*\n\n"
            "No products found yet.\n\n"
            "Type *SELL* to upload your own product.\n"
            "Type *MARKET* to go back."
        )

    save_marketplace_temp(
        phone,
        "results:" + ",".join([str(p[0]) for p in products])
    )

    text = f"🛒 *{title}*\n\n"

    for i, p in enumerate(products, start=1):
        product_id, name, category, price, unit, location = p
        text += f"{i}️⃣ {name}\n"
        text += f"   💵 {price} {unit}\n"
        text += f"   📍 {location}\n\n"

    text += (
        "Reply with product number to view details.\n"
        "Type *CART* to view selected products.\n"
        "Type *SEARCH* to search.\n"
        "Type *MARKET* to go back."
    )

    return text


def send_marketplace_product_details(phone, product_id):
    product = get_marketplace_product(product_id)

    if not product:
        send_message(phone, "❌ Product not found.")
        return

    (
        pid, category, name, description, price, unit,
        seller_name, seller_phone, seller_location,
        image_url, image_media_id, status
    ) = product

    caption = f"{name} | {price} {unit}"

    if image_media_id:
        send_image_by_id(phone, image_media_id, caption)

    elif image_url:
        send_image(phone, image_url, caption)

    text = (
        f"🛒 *{name}*\n\n"
        f"📂 Category: {category}\n"
        f"📝 Description: {description}\n\n"
        f"💵 Price: {price} {unit}\n\n"
        f"🏭 Seller: {seller_name}\n"
        f"📞 Contact: {seller_phone}\n"
        f"📍 Location: {seller_location}\n\n"
        "⚠️ Confirm stock, price and delivery with the seller before paying.\n\n"
        "Reply *ADD* to choose quantity and add this product to your cart.\n"
        "Reply *CART* to view your cart.\n"
        "Type *MARKET* to continue shopping."
    )

    save_marketplace_temp(phone, f"selected_product:{pid}")

    send_message(phone, text)


def add_marketplace_product(
    category,
    name,
    description,
    price,
    unit,
    seller_name,
    seller_phone,
    seller_location,
    image_media_id,
    created_by
):
    conn = get_db()
    c = conn.cursor()

    c.execute("""
        INSERT INTO marketplace_products (
            category, name, description, price, unit,
            seller_name, seller_phone, seller_location,
            image_media_id, status, created_by
        )
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,'pending',%s)
        RETURNING id
    """, (
        category,
        name,
        description,
        price,
        unit,
        seller_name,
        seller_phone,
        seller_location,
        image_media_id,
        created_by
    ))

    product_id = c.fetchone()[0]

    conn.commit()
    release_db(conn)

    return product_id

def finalize_marketplace_product_upload(phone, image_media_id=None):
    """
    Finalizes a WhatsApp marketplace product upload.

    Works for:
    - product uploaded with photo
    - product uploaded with SKIP / no photo

    It saves product as pending, alerts all admin numbers,
    and gives seller the option to add another product.
    """

    temp = get_marketplace_temp(phone)

    data = {}

    for part in temp.split("|"):
        if "=" in part:
            key, value = part.split("=", 1)
            data[key] = value

    category = data.get("category", "Other")
    name = data.get("name", "Unnamed Product")
    description = data.get("description", "")
    price = data.get("price", "Contact seller")
    unit = data.get("unit", "")
    seller_name = data.get("seller_name", "Marketplace Seller")
    seller_location = data.get("seller_location", "Zimbabwe")

    product_id = add_marketplace_product(
        category=category,
        name=name,
        description=description,
        price=price,
        unit=unit,
        seller_name=seller_name,
        seller_phone=phone,
        seller_location=seller_location,
        image_media_id=image_media_id,
        created_by=phone
    )

    image_saved_to_b2 = False
    if image_media_id:
        try:
            save_marketplace_whatsapp_image(product_id, image_media_id)
            image_saved_to_b2 = True
        except Exception as image_error:
            # Preserve the product submission and WhatsApp media ID as fallback.
            print(
                "MARKETPLACE B2 IMAGE UPLOAD ERROR:",
                type(image_error).__name__,
                str(image_error)[:300]
            )

    clear_marketplace_temp(phone)

    # Keep seller in a follow-up state so they can add another product quickly.
    set_state(phone, "marketplace_after_upload")

    if not image_media_id:
        photo_status = "No photo / placeholder will be used"
    elif image_saved_to_b2:
        photo_status = "Photo saved permanently"
    else:
        photo_status = "Photo attached (cloud backup pending)"

    send_message(
        phone,
        "✅ *PRODUCT SUBMITTED FOR REVIEW*\n\n"
        f"Product ID: {product_id}\n"
        f"Name: {name}\n"
        f"Category: {category}\n"
        f"Price: {price} {unit}\n"
        f"Photo: {photo_status}\n\n"
        "Your product has been sent to Admin for approval.\n"
        "It will appear in the marketplace after approval.\n\n"
        "What do you want to do next?\n\n"
        "1️⃣ Add another product\n"
        "2️⃣ Go to main menu\n\n"
        "Reply with *1* or *2*."
    )

    send_admin_alert(
        "NEW MARKETPLACE PRODUCT NEEDS APPROVAL",
        f"Product ID: {product_id}\n"
        f"Seller: {seller_name}\n"
        f"Seller Phone: {phone}\n"
        f"Category: {category}\n"
        f"Product: {name}\n"
        f"Description: {description}\n"
        f"Price: {price} {unit}\n"
        f"Location: {seller_location}\n"
        f"Photo: {photo_status}\n\n"
        f"✅ Approve using:\n"
        f"approve product {product_id}\n\n"
        f"❌ Reject using:\n"
        f"reject product {product_id}"
    )

    return product_id


def approve_marketplace_product(product_id):
    conn = get_db()
    c = conn.cursor()

    c.execute("""
        UPDATE marketplace_products
        SET status='active'
        WHERE id=%s
        RETURNING name, seller_phone
    """, (product_id,))

    row = c.fetchone()

    conn.commit()
    release_db(conn)

    return row


def reject_marketplace_product(product_id):
    conn = get_db()
    c = conn.cursor()

    c.execute("""
        UPDATE marketplace_products
        SET status='rejected'
        WHERE id=%s
        RETURNING name, seller_phone
    """, (product_id,))

    row = c.fetchone()

    conn.commit()
    release_db(conn)

    return row

import re

def parse_app_marketplace_order(raw_text):
    customer = ""
    delivery = ""
    note = ""
    items = []

    lines = [line.strip() for line in raw_text.splitlines() if line.strip()]

    for line in lines:
        low = line.lower()

        if low.startswith("customer:"):
            customer = line.split(":", 1)[1].strip()

        elif low.startswith("delivery:"):
            delivery = line.split(":", 1)[1].strip()

        elif low.startswith("note:"):
            note = line.split(":", 1)[1].strip()

        elif re.match(r"^\d+\.", line):
            parts = [p.strip() for p in line.split("|")]

            name = ""
            qty = "1"
            price = ""
            seller_name = ""
            seller_phone = ""

            first = parts[0]
            if "." in first:
                name = first.split(".", 1)[1].strip()
            else:
                name = first.strip()

            for p in parts[1:]:
                pl = p.lower()

                if pl.startswith("qty:"):
                    qty = p.split(":", 1)[1].strip()

                elif pl.startswith("price:"):
                    price = p.split(":", 1)[1].strip()

                elif pl.startswith("seller:"):
                    seller_name = p.split(":", 1)[1].strip()

                elif pl.startswith("seller phone:"):
                    seller_phone = normalize_phone(p.split(":", 1)[1].strip())

            items.append({
                "name": name,
                "qty": qty,
                "price": price,
                "seller_name": seller_name,
                "seller_phone": seller_phone
            })

    return {
        "customer": customer,
        "delivery": delivery,
        "note": note,
        "items": items
    }


def send_marketplace_order_to_admin_and_sellers(order_data, buyer_phone):
    items = order_data.get("items", [])
    customer = order_data.get("customer", buyer_phone)
    delivery = order_data.get("delivery", "")
    note = order_data.get("note", "")

    if not items:
        return False

    admin_text = "🛒 *NEW MARKETPLACE APP ORDER*\n\n"
    admin_text += f"Customer: {customer}\n"
    admin_text += f"WhatsApp: {buyer_phone}\n"

    if delivery:
        admin_text += f"Delivery: {delivery}\n"

    if note:
        admin_text += f"Note: {note}\n"

    admin_text += "\nItems:\n"

    for i, item in enumerate(items, start=1):
        admin_text += (
            f"{i}. {item['name']} | Qty: {item['qty']} | Price: {item['price']}\n"
            f"   Seller: {item['seller_name']} | {item['seller_phone']}\n"
        )

    send_admin_alert("MARKETPLACE ORDER", admin_text)

    grouped = {}

    for item in items:
        seller_phone = item.get("seller_phone", "").strip()

        if not seller_phone:
            continue

        if seller_phone not in grouped:
            grouped[seller_phone] = []

        grouped[seller_phone].append(item)

    for seller_phone, seller_items in grouped.items():
        seller_name = seller_items[0].get("seller_name", "Seller")

        seller_text = "🛒 *NEW PRODUCT ORDER*\n\n"
        seller_text += f"Customer: {customer}\n"
        seller_text += f"Customer WhatsApp: {buyer_phone}\n"

        if delivery:
            seller_text += f"Delivery: {delivery}\n"

        if note:
            seller_text += f"Note: {note}\n"

        seller_text += "\nProducts ordered from you:\n"

        for i, item in enumerate(seller_items, start=1):
            seller_text += f"{i}. {item['name']} | Qty: {item['qty']} | Price: {item['price']}\n"

        seller_text += "\nPlease contact the customer directly."

        send_message(seller_phone, seller_text)

    return True

def parse_marketplace_cart(cart_text):
    """
    Cart format stored in marketplace_carts.cart:
    12:2,15:1,20:4

    Means:
    product 12 qty 2
    product 15 qty 1
    product 20 qty 4
    """

    cart = {}

    if not cart_text:
        return cart

    raw = cart_text.replace("cart:", "").strip()

    if not raw:
        return cart

    for part in raw.split(","):
        if ":" not in part:
            continue

        product_id, qty = part.split(":", 1)

        if product_id.strip().isdigit() and qty.strip().isdigit():
            qty_value = int(qty.strip())

            if qty_value > 0:
                cart[int(product_id.strip())] = qty_value

    return cart


def save_marketplace_cart(phone, cart):
    """
    Saves cart in marketplace_carts so browsing/searching does not erase it.
    """

    cart_text = ",".join(
        [f"{product_id}:{qty}" for product_id, qty in cart.items() if qty > 0]
    )

    conn = get_db()
    c = conn.cursor()

    c.execute("""
        INSERT INTO marketplace_carts (phone, cart)
        VALUES (%s, %s)
        ON CONFLICT (phone)
        DO UPDATE SET cart = EXCLUDED.cart,
                      updated_at = CURRENT_TIMESTAMP
    """, (phone, cart_text))

    conn.commit()
    release_db(conn)


def get_marketplace_cart(phone):
    """
    Reads cart from marketplace_carts.
    Do NOT read from marketplace_temp because marketplace_temp is used for
    featured/results/selected_product/seller-upload states.
    """

    conn = get_db()
    c = conn.cursor()

    c.execute("SELECT cart FROM marketplace_carts WHERE phone=%s", (phone,))
    row = c.fetchone()

    release_db(conn)

    return parse_marketplace_cart(row[0]) if row and row[0] else {}


def add_product_to_cart(phone, product_id, qty=1):
    cart = get_marketplace_cart(phone)

    if product_id in cart:
        cart[product_id] += qty
    else:
        cart[product_id] = qty

    save_marketplace_cart(phone, cart)

    return cart


def remove_product_from_cart(phone, product_id):
    cart = get_marketplace_cart(phone)

    if product_id in cart:
        del cart[product_id]

    save_marketplace_cart(phone, cart)

    return cart


def clear_marketplace_cart(phone):
    conn = get_db()
    c = conn.cursor()

    c.execute("DELETE FROM marketplace_carts WHERE phone=%s", (phone,))

    conn.commit()
    release_db(conn)


def get_products_from_cart(cart):
    """
    Returns full product details for all cart items.
    """

    products = []

    for product_id, qty in cart.items():
        product = get_marketplace_product(product_id)

        if not product:
            continue

        (
            pid, category, name, description, price, unit,
            seller_name, seller_phone, seller_location,
            image_url, image_media_id, status
        ) = product

        products.append({
            "id": pid,
            "category": category,
            "name": name,
            "description": description,
            "price": price,
            "unit": unit,
            "seller_name": seller_name,
            "seller_phone": seller_phone,
            "seller_location": seller_location,
            "qty": qty
        })

    return products


def build_cart_message(phone):
    cart = get_marketplace_cart(phone)
    products = get_products_from_cart(cart)

    if not products:
        return (
            "🛒 *YOUR CART IS EMPTY*\n\n"
            "Go back to the marketplace and add products first.\n\n"
            "Type *MARKET* to continue shopping."
        )

    text = "🛒 *YOUR MARKETPLACE CART*\n\n"

    for i, p in enumerate(products, start=1):
        text += (
            f"{i}. {p['name']}\n"
            f"   Qty: {p['qty']}\n"
            f"   Price: {p['price']} {p['unit']}\n"
            f"   Seller: {p['seller_name']}\n"
            f"   Contact: {p['seller_phone']}\n\n"
        )

    text += (
        "Reply:\n"
        "✅ *CHECKOUT* to place order\n"
        "🗑 *REMOVE 1* to remove item number 1\n"
        "❌ *CLEAR* to empty cart\n"
        "🛒 *MARKET* to continue shopping"
    )

    return text


def build_order_data_from_cart(phone, delivery="", note=""):
    cart = get_marketplace_cart(phone)
    products = get_products_from_cart(cart)

    items = []

    for p in products:
        seller_phone = p["seller_phone"] or ""

        if seller_phone:
            seller_phone = normalize_phone(seller_phone)

        items.append({
            "name": p["name"],
            "qty": str(p["qty"]),
            "price": f"{p['price']} {p['unit']}".strip(),
            "seller_name": p["seller_name"],
            "seller_phone": seller_phone
        })

    return {
        "customer": phone,
        "delivery": delivery,
        "note": note,
        "items": items
    }
    
def detect_module_from_question(question, allowed_modules):
    if not question:
        return None

    q = question.lower()

    keyword_map = {
        "dishwash": "dishwash",
        "dish wash": "dishwash",

        "bleach": "thick_bleach",
        "jik": "thick_bleach",

        "foam": "foam_bath",
        "pine": "pine_gel",
        "toilet": "toilet_cleaner",

        "engine": "engine_cleaner",
        "engine 2": "engine_cleaner2",

        "laundry": "laundry_bar",
        "bar soap": "laundry_bar",

        "fabric": "fabric_softener",
        "softener": "fabric_softener",

        "petroleum": "petroleum_jelly",
        "vaseline": "petroleum_jelly",

        "floor polish": "floor_polish",

        "car shampoo": "car_shampoo",
        "car wash": "car_shampoo",

        "degreaser": "acidic_metal_degreaser",
        "acid": "acidic_metal_degreaser",

        "tyre": "tyre_polish",

        "shoe polish": "paste_shoe_polish",
        "liquid polish": "liquid_shoe_polish",

        "tile": "tile_cleaner",

        "conditioner": "hair_conditioner",
        "hair shampoo": "hair_shampoo",

        "washing paste": "washing_paste",
        "bath soap": "bath_soap",

        "freezits": "freezits",
        "ice cream": "ice_cream",

        "baobab": "baobab_drink",
        "cascade": "juice_cascade",
        "orange drink": "orange_drink",
        "raspberry": "raspberry_drink",
        "cream soda": "cream_soda",

        "low cost orange": "low_cost_orange_drink",
        "orange drink": "orange_drink",

        "low cost raspberry": "low_cost_raspberry_drink",

        "universal cordial": "universal_cordial",
        "cordial": "universal_cordial" 
    }

    # 1️⃣ strict keyword match but only if user owns module
    for key, module in keyword_map.items():
        if key in q and module in allowed_modules:
            return module

    # if no keyword match → stay in last module
    if allowed_modules:
        return allowed_modules[-1]


    # 2️⃣ direct module name mention
    for module in allowed_modules:
        if module.replace("_", " ") in q:
            return module

    # 3️⃣ fallback = last opened module
    return allowed_modules[-1] if allowed_modules else None

def open_lesson_direct(phone, module):
    modules = load_lessons()

    if module not in modules:
        send_message(phone, "❌ Lesson PDF not found. Upload it in admin.")
        return

    pdf, label = modules[module]

    record_module_access(phone, module)
    update_metrics(phone, "module")
    log_activity(phone, "open_module", module)

    send_message(
        phone,
        f"{label}\n\n📚 Your lesson materials are being delivered here in WhatsApp."
    )

    send_message(phone, "🎧 *Lesson audio* (listen in order) 👇")
    send_audio_series(phone, module)

    send_pdf(
        phone,
        f"https://arachis-whatsapp-bot-2.onrender.com/static/lessons/{pdf}",
        label
    )

    send_message(
        phone,
        "Kana pane chausinganzwisise, bvunza pano 🤖\n\n"
        "➡️ Type *NEXT* to return to lessons.\n"
        "🏠 Type *MENU* for main dashboard."
    )

    conn = get_db()
    c = conn.cursor()
    c.execute(
        "UPDATE users SET active_module=%s WHERE phone=%s",
        (module, phone)
    )
    conn.commit()
    release_db(conn)
    
def get_whatsapp_lesson_groups(phone):
    """Return only lessons that are unlocked and backed by an uploaded PDF."""
    allowed = set(get_allowed_modules_for_user(phone))
    available = load_lessons()

    course_definitions = [
        ("detergents", "Detergent Manufacturing", DETERGENT_MODULES),
        ("drinks", "Drinks Manufacturing", BEVERAGE_MODULES),
        ("spices", "Spices & Seasonings", SPICE_MODULES),
        ("advanced", "Advanced Manufacturing", ADVANCED_MODULES),
    ]

    groups = []
    known_modules = set()

    for key, title, course_modules in course_definitions:
        lesson_modules = list(dict.fromkeys(
            module for module in course_modules
            if module in allowed and module in available
        ))
        known_modules.update(course_modules)
        if lesson_modules:
            groups.append((key, title, lesson_modules))

    other_modules = [
        module for module in allowed
        if module not in known_modules and module in available
    ]
    if other_modules:
        groups.append(("other", "Other Unlocked Lessons", sorted(other_modules)))

    return groups


def build_whatsapp_lesson_categories(phone):
    groups = get_whatsapp_lesson_groups(phone)
    user = get_user(phone) or {}
    package = (user.get("package") or "Guest").title()
    unlocked_count = sum(len(group[2]) for group in groups)

    if not groups:
        return (
            "📚 *MY WHATSAPP LESSONS*\n\n"
            f"Package: *{package}*\n"
            "Unlocked lessons with uploaded PDFs: *0*\n\n"
            "There are no unlocked lesson PDFs available for this account yet.\n"
            "Type *MENU* to return, then choose the upgrade option."
        )

    text = (
        "📚 *MY WHATSAPP LESSONS*\n\n"
        f"📦 Package: *{package}*\n"
        f"📖 Unlocked lessons available here: *{unlocked_count}*\n\n"
        "Choose a course:\n\n"
    )
    for index, (_, title, lesson_modules) in enumerate(groups, start=1):
        text += f"{index}️⃣ {title} ({len(lesson_modules)} lessons)\n"
    text += "\nReply with the course number.\nType *MENU* to return."
    return text


def build_whatsapp_lesson_list(phone, category_key):
    groups = get_whatsapp_lesson_groups(phone)
    selected = next(
        (group for group in groups if group[0] == category_key),
        None
    )

    if not selected:
        return None

    _, title, lesson_modules = selected
    available = load_lessons()

    text = f"📖 *{title.upper()}*\n\n"
    for index, module in enumerate(lesson_modules, start=1):
        label = available[module][1]
        text += f"{index}️⃣ {label.replace('📘 ', '')}\n"
    text += (
        "\nReply with a lesson number to receive its audio and PDF.\n"
        "Type *MENU* to return to the main menu."
    )
    return text


def find_direct_lesson_match(incoming):
    lesson_aliases = {
        # Detergents
        "dishwash": "dishwash",
        "dish wash": "dishwash",
        "liquid laundry soap": "liquid_laundry_soap",
        "fabric softener": "fabric_softener",
        "bleach": "thick_bleach",
        "thick bleach": "thick_bleach",
        "washing paste": "washing_paste",
        "toilet cleaner": "toilet_cleaner",
        "pine gel": "pine_gel",
        "pinegel": "pine_gel",
        "foam bath": "foam_bath",
        "car shampoo": "car_shampoo",
        "engine cleaner": "engine_cleaner",
        "perfume": "perfume",
        "tile cleaner": "tile_cleaner",
        "floor polish": "floor_polish",
        "tyre polish": "tyre_polish",
        "shoe polish": "paste_shoe_polish",
        "hair shampoo": "hair_shampoo",
        "hair conditioner": "hair_conditioner",
        "petroleum jelly": "petroleum_jelly",
        "vaseline": "petroleum_jelly",
        "bath soap": "bath_soap",
        "laundry bar": "laundry_bar",
        "washing powder": "washing_powder",
        "scouring powder": "scouring_powder",
        "roll on": "roll_on",
        "roll-on": "roll_on",

        # Beverages
        "baobab": "baobab_drink",
        "baobab drink": "baobab_drink",
        "cream soda": "cream_soda",
        "freezits": "freezits",
        "freezit": "freezits",
        "ice cream": "ice_cream",
        "cascade": "juice_cascade",
        "juice cascade": "juice_cascade",
        "orange drink": "orange_drink",
        "raspberry drink": "raspberry_drink",
        "cordial": "universal_cordial",
        "universal cordial": "universal_cordial",

        # Advanced
        "paint": "paint",
        "gummies": "gummies",
        "gummy": "gummies",
        "glue": "glue",
        "maheu": "maheu",
        "lotion": "lotion",
        "body cream": "body_cream",
        "beauty cream": "body_cream",
        "cream": "body_cream",
        "methylated spirit": "methylated_spirit",
        "battery acid": "battery_acid",
        "deo blocks": "deo_blocks",
        "toilet blocks": "deo_blocks",

        #Spices
        "chicken spice": "chicken_spice",
        "peri peri": "peri_peri_spice",
        "peri peri spice": "peri_peri_spice",
        "curry powder": "curry_powder",
        "curry beef": "curry_beef_spice",
        "curry beef spice": "curry_beef_spice",
        "curry garlic herb": "curry_garlic_herb",
        "rice spice": "rice_spice",
        "tea masala": "tea_masala",
        "ginger powder": "ginger_powder",
        "cinnamon blend": "cinnamon_blend",
        "royco": "royco_style_soup",
        "royco soup": "royco_style_soup",
        "sauce spice": "sauce_spice_base",
        "sauce spice base": "sauce_spice_base",
    }

    cleaned = incoming.lower().strip()

    if cleaned in lesson_aliases:
        return lesson_aliases[cleaned]

    for module in DETERGENT_MODULES + BEVERAGE_MODULES + ADVANCED_MODULES + SPICE_MODULES:
        if cleaned == module.replace("_", " "):
            return module

    return None

def get_registration_name(phone):

    conn = get_db()
    c = conn.cursor()

    c.execute("""
        SELECT full_name
        FROM offline_registrations
        WHERE phone=%s
    """, (phone,))

    row = c.fetchone()

    release_db(conn)

    return row[0] if row else ""

# ==========================================
# PENDING ACTION HELPERS
# ==========================================

def set_pending_action(phone, action):

    conn = get_db()
    c = conn.cursor()

    c.execute("""
        UPDATE users
        SET pending_action=%s
        WHERE phone=%s
    """, (action, phone))

    conn.commit()
    release_db(conn)

def get_pending_action(phone):

    conn = get_db()
    c = conn.cursor()

    c.execute("""
        SELECT pending_action
        FROM users
        WHERE phone=%s
    """, (phone,))

    row = c.fetchone()

    release_db(conn)

    if row:
        return row[0]

    return None


def clear_pending_action(phone):

    conn = get_db()
    c = conn.cursor()

    c.execute("""
        UPDATE users
        SET pending_action=NULL
        WHERE phone=%s
    """, (phone,))

    conn.commit()
    release_db(conn)

# ==========================================
# ARACHIS BRAIN
# ==========================================

def route_employee(message):

    text = message.lower().strip()

    # ----------------------------
    # PRACTICAL TRAINING
    # ----------------------------

    training = [
        "training",
        "offline",
        "practical",
        "workshop",
        "register",
        "registration",
        "book",
        "book seat",
        "reserve",
        "deposit",
        "venue",
        "location",
        "date",
        "when is the training",
        "next training",
        "bulawayo",
        "harare",
        "gweru"
    ]

    if any(word in text for word in training):
        return "TRAINING"


    # ----------------------------
    # PAYMENT
    # ----------------------------

    payment = [
        "pay",
        "payment",
        "ecocash",
        "upgrade",
        "deposit",
        "$5",
        "$10",
        "$20"
    ]

    if any(word in text for word in payment):
        return "PAYMENT"


    # ----------------------------
    # MARKETPLACE
    # ----------------------------

    marketplace = [
        "marketplace",
        "sell",
        "buyer",
        "supplier",
        "suppliers",
        "ingredient",
        "ingredients",
        "machine",
        "equipment",
        "bottle",
        "container",
        "label"
    ]

    if any(word in text for word in marketplace):
        return "MARKETPLACE"


    # ----------------------------
    # CALCULATOR
    # ----------------------------

    calculator = [
        "profit",
        "calculator",
        "cost",
        "pricing",
        "price",
        "calculate"
    ]

    if any(word in text for word in calculator):
        return "CALCULATOR"


    # ----------------------------
    # LESSONS
    # ----------------------------

    lessons = [
        "lesson",
        "continue",
        "pine gel",
        "dishwash",
        "bleach",
        "foam bath",
        "formula",
        "cmc",
        "sles"
    ]

    if any(word in text for word in lessons):
        return "LESSON"


    return "AI"
    
# =========================
# WEBHOOK
# =========================

def send_workshop_followup_template(phone, template_name, language, parameters):
    """Send an approved WhatsApp template with the two workshop reminder parameters."""
    url = f"https://graph.facebook.com/v18.0/{PHONE_NUMBER_ID}/messages"
    payload = {
        "messaging_product": "whatsapp",
        "to": phone.replace("+", ""),
        "type": "template",
        "template": {
            "name": template_name,
            "language": {"code": language},
            "components": [{
                "type": "body",
                "parameters": [
                    {"type": "text", "text": str(parameters[0])},
                    {"type": "text", "text": str(parameters[1])}
                ]
            }]
        }
    }
    try:
        response = requests.post(
            url,
            headers={"Authorization": f"Bearer {WHATSAPP_TOKEN}", "Content-Type": "application/json"},
            json=payload,
            timeout=20
        )
        print("WORKSHOP FOLLOWUP TEMPLATE:", response.status_code, response.text[:1000])
        if response.status_code not in (200, 201):
            return False
        try:
            data = response.json()
            message_id = data.get("messages", [{}])[0].get("id")
            if message_id:
                conn = get_db()
                try:
                    c = conn.cursor()
                    c.execute("""
                        INSERT INTO template_messages (phone,template_name,whatsapp_message_id,status)
                        VALUES (%s,%s,%s,'accepted')
                        ON CONFLICT (whatsapp_message_id) DO UPDATE
                        SET status='accepted',updated_at=CURRENT_TIMESTAMP
                    """, (phone, template_name, message_id))
                    conn.commit()
                finally:
                    release_db(conn)
        except Exception as e:
            print("WORKSHOP TEMPLATE LOG ERROR:", e)
        return True
    except Exception as e:
        print("WORKSHOP TEMPLATE SEND ERROR:", e)
        return False


@app.route("/internal/workshop-followups", methods=["POST"])
def internal_workshop_followups():
    secret = os.getenv("WORKSHOP_FOLLOWUP_SECRET", "").strip()
    supplied = request.headers.get("Authorization", "")
    if not secret or supplied != f"Bearer {secret}":
        return jsonify({"error": "unauthorized"}), 401
    template_name = os.getenv("WORKSHOP_FOLLOWUP_TEMPLATE_NAME", "").strip()
    language = os.getenv("WORKSHOP_FOLLOWUP_TEMPLATE_LANGUAGE", "en").strip()
    try:
        result = process_workshop_followups(
            send_workshop_followup_template,
            template_name,
            language
        )
        return jsonify({"status": "ok", **result}), 200
    except Exception as e:
        print("WORKSHOP FOLLOWUP JOB ERROR:", e)
        return jsonify({"status": "error", "message": "follow-up job failed"}), 500


@app.route("/webhook", methods=["GET"])
def verify():
    mode = request.args.get("hub.mode")
    token = request.args.get("hub.verify_token")
    challenge = request.args.get("hub.challenge")

    if mode == "subscribe" and token == VERIFY_TOKEN:
        return challenge, 200
    return "Verification failed", 403


@app.route("/webhook", methods=["POST"])
def webhook():

    data = request.get_json()
    
    ai_handled = False

    print("WEBHOOK RECEIVED")

    try:
        statuses = data["entry"][0]["changes"][0]["value"].get("statuses", [])

        if statuses:
            conn = get_db()
            c = conn.cursor()

            for s in statuses:
                message_id = s.get("id")
                status = s.get("status")
                error_details = ""

                if "errors" in s:
                    error_details = str(s["errors"])

                c.execute("""
                    UPDATE template_messages
                    SET status=%s,
                        error_details=%s,
                        updated_at=CURRENT_TIMESTAMP
                    WHERE whatsapp_message_id=%s
                """, (status, error_details, message_id))

                print("📩 TEMPLATE DELIVERY STATUS:", message_id, status, error_details)

            conn.commit()
            release_db(conn)

            return "OK", 200

    except Exception as e:
        print("STATUS WEBHOOK ERROR:", e)

    try:
        message = data["entry"][0]["changes"][0]["value"]["messages"][0]
        phone = normalize_phone(message["from"])
        message_id = message["id"]

        msg_type = message["type"]

        if msg_type == "text":
            incoming = message["text"]["body"].strip().lower()

        elif msg_type == "button":
            incoming = message["button"]["text"].strip().lower()

        elif msg_type == "interactive":
            interactive = message.get("interactive", {})

            if interactive.get("type") == "button_reply":
                incoming = interactive["button_reply"]["title"].strip().lower()
            elif interactive.get("type") == "list_reply":
                incoming = interactive["list_reply"]["title"].strip().lower()
            else:
                incoming = ""

        elif msg_type in ("image", "document", "audio", "video", "sticker"):
            media = message.get(msg_type, {}) or {}
            caption = (media.get("caption") or "").strip()
            media_id = media.get("id") or ""
            incoming = caption or (f"[{msg_type} attachment received; media id: {media_id}]" if media_id else f"[{msg_type} attachment received]")

        else:
            incoming = ""

        text = incoming.lower().strip()

        if already_processed_message(message_id, phone, incoming):
            print("⚠️ DUPLICATE MESSAGE IGNORED:", message_id)
            return "OK", 200

        update_metrics(phone, "message")
        log_activity(phone, "incoming_message", msg_type)

    except Exception:
        return "OK", 200

    # Admin event commands and active wizard replies must be intercepted
    # before Facebook lead routing and user lookup. Admins may not have a
    # customer record, and an admin message must never fall through to AI.
    if handle_admin_training_event(
        phone=phone,
        incoming=incoming,
        admin_numbers=ADMIN_NUMBERS,
        send_message=send_message,
    ):
        return jsonify({"status": "ok"})

    # Facebook Click-to-WhatsApp workshop enquiries are handled before
    # ordinary customer conversation states so the correct advert/event is retained.
    if handle_facebook_workshop_message(
        phone=phone,
        message=message,
        incoming=incoming,
        send_message=send_message,
        admin_numbers=ADMIN_NUMBERS,
        media_uploader=save_workshop_payment_proof,
    ):
        return jsonify({"status": "ok"})

    create_user(phone)
    user = get_user(phone)
    if not user:
        return "OK", 200

    # Admin marketplace moderation commands must bypass conversation states.
    if incoming.startswith("approve product ") and phone in ADMIN_NUMBERS:

        parts = incoming.split()

        if len(parts) < 3 or not parts[2].isdigit():
            send_message(phone, "Use: approve product 12")
            return jsonify({"status": "ok"})

        product_id = int(parts[2])
        result = approve_marketplace_product(product_id)

        if not result:
            send_message(phone, "❌ Product not found.")
            return jsonify({"status": "ok"})

        product_name, seller_phone = result

        send_message(phone, f"✅ Product approved: {product_name}")

        if seller_phone:
            send_message(
                seller_phone,
                f"🎉 Your marketplace product has been approved:\n\n"
                f"✔ {product_name}\n\n"
                "It can now appear in Arachis Marketplace."
            )

        return jsonify({"status": "ok"})

    if incoming.startswith("reject product ") and phone in ADMIN_NUMBERS:

        parts = incoming.split()

        if len(parts) < 3 or not parts[2].isdigit():
            send_message(phone, "Use: reject product 12")
            return jsonify({"status": "ok"})

        product_id = int(parts[2])
        result = reject_marketplace_product(product_id)

        if not result:
            send_message(phone, "❌ Product not found.")
            return jsonify({"status": "ok"})

        product_name, seller_phone = result

        send_message(phone, f"❌ Product rejected: {product_name}")

        if seller_phone:
            send_message(
                seller_phone,
                f"Your marketplace product was not approved:\n\n"
                f"{product_name}\n\n"
                "Please contact Admin if you need help correcting the listing."
            )

        return jsonify({"status": "ok"})



    # =========================
    # QUICK LESSON SHORTCUTS
    # =========================
    lesson_shortcuts = {
        "detergents": "detergents_menu",
        "detergent": "detergents_menu",
        "ma detergents": "detergents_menu",
        "beverages": "beverages_menu",
        "drinks": "beverages_menu",
        "madrinks": "beverages_menu",
        "advanced": "advanced_menu",
        "advanced manufacturing": "advanced_menu",
        "manufacturing": "advanced_menu",
        "spices": "spices_menu",
        "spice": "spices_menu",
        "seasonings": "spices_menu",
        "spices and seasonings": "spices_menu",
    }

    if incoming in lesson_shortcuts:
        fresh_user = get_user(phone)

        if not fresh_user["is_paid"]:
            send_message(phone, "🔒 Lessons are for paid students only.\nNyora *PAY* kuti utange.")
            return jsonify({"status": "ok"})

        target_state = lesson_shortcuts[incoming]
        set_state(phone, target_state)

        if target_state == "detergents_menu":
            send_message(phone, build_detergent_menu(phone))

        elif target_state == "beverages_menu":
            send_message(phone, build_beverage_menu(phone))

        elif target_state == "advanced_menu":
            send_message(phone, build_advanced_menu(phone))

        elif target_state == "spices_menu":
            send_message(phone, build_spices_menu(phone))

        return jsonify({"status": "ok"})

    # =========================
    # DOWNLOAD APP SHORTCUTS
    # Do NOT include "10" here because 10 can also be a lesson number
    # =========================
    if incoming in ["app", "apk", "download app", "download apk", "android app"]:
        send_app_download(phone)
        return jsonify({"status": "ok"})

    if incoming in ["market", "marketplace", "buy", "shop"]:
        set_state(phone, "marketplace_home")
        send_message(phone, build_marketplace_home(phone))
        return jsonify({"status": "ok"})

    if incoming in ["cart", "my cart", "basket"]:
        set_state(phone, "marketplace_cart")
        send_message(phone, build_cart_message(phone))
        return jsonify({"status": "ok"})

    # =========================
    # APP SHORTCUTS: MARKETPLACE SELL + PAYMENT CONFIRMATION
    # These commands come from the Android app buttons.
    # Put this BEFORE direct lesson opening and BEFORE AI handling.
    # =========================

    if incoming.startswith("arachis_marketplace_sell") or incoming in ["sell product", "upload product", "post product"]:
        set_state(phone, "marketplace_sell_category")

        send_message(
            phone,
            "📤 *SELL YOUR PRODUCT ON ARACHIS MARKETPLACE*\n\n"
            "Choose product category:\n\n"
            "1️⃣ Beverages\n"
            "2️⃣ Detergents\n"
            "3️⃣ Spices\n"
            "4️⃣ Advanced Products\n"
            "5️⃣ Packaging\n"
            "6️⃣ Machinery and Tools\n"
            "7️⃣ Branding and Labels\n\n"
            "Reply with category number."
        )

        return jsonify({"status": "ok"})

    if incoming.startswith("arachis_app_payment_confirmation"):

        # This message comes from the Android app's "I have paid" button.
        # It must NOT approve payment.
        # It only prepares the user for EcoCash SMS verification.

        selected_plan = "premium"

        if "plan id:" in incoming:
            try:
                selected_plan = incoming.split("plan id:", 1)[1].split("\n", 1)[0].strip().lower()
            except Exception:
                selected_plan = "premium"

        if selected_plan not in ["basic", "premium", "custom", "advanced", "spices"]:
            if "basic" in incoming:
                selected_plan = "basic"
            elif "advanced" in incoming:
                selected_plan = "advanced"
            elif "spices" in incoming:
                selected_plan = "spices"
            elif "custom" in incoming:
                selected_plan = "custom"
            else:
                selected_plan = "premium"

        conn = get_db()
        c = conn.cursor()

        if selected_plan == "advanced":
            c.execute("""
                UPDATE users
                SET pending_purchase='advanced_full',
                    package='none',
                    payment_status='awaiting',
                    is_paid=0
                WHERE phone=%s
            """, (phone,))

        elif selected_plan == "spices":
            c.execute("""
                UPDATE users
                SET pending_purchase='spices_full',
                    package='none',
                    payment_status='awaiting',
                    is_paid=0
                WHERE phone=%s
            """, (phone,))

        elif selected_plan == "basic":
            c.execute("""
                UPDATE users
                SET package='basic',
                    pending_purchase=NULL,
                    payment_status='awaiting',
                    is_paid=0
                WHERE phone=%s
            """, (phone,))

        elif selected_plan == "custom":
            c.execute("""
                UPDATE users
                SET package='custom',
                    pending_purchase=NULL,
                    payment_status='awaiting',
                    is_paid=0
                WHERE phone=%s
            """, (phone,))

        else:
            c.execute("""
                UPDATE users
                SET package='premium',
                    pending_purchase=NULL,
                    payment_status='awaiting',
                    is_paid=0
                WHERE phone=%s
            """, (phone,))

        conn.commit()
        release_db(conn)

        if selected_plan == "custom":
            try:
                formula_line = ""

                for line in incoming.split("\n"):
                    if line.lower().startswith("custom formula ids:"):
                        formula_line = line.split(":", 1)[1].strip()
                        break

                if formula_line:
                    clear_custom_modules(phone)

                    all_modules = DETERGENT_MODULES + BEVERAGE_MODULES + ADVANCED_MODULES + SPICE_MODULES

                    for module in [x.strip().lower() for x in formula_line.split(",") if x.strip()]:
                        if module in all_modules:
                            add_custom_module(phone, module)

            except Exception as e:
                print("APP CUSTOM FORMULA SAVE ERROR:", e)

        set_state(phone, "awaiting_payment")

        send_message(
            phone,
            "✅ *PAYMENT CONFIRMATION MODE*\n\n"
            f"Plan selected from app: *{selected_plan.upper()}*\n\n"
            "Now send your full EcoCash confirmation SMS here.\n\n"
            "⚠️ Do not type only 'I have paid'.\n"
            "The message must include:\n"
            "✔ Amount paid\n"
            "✔ EcoCash reference number\n"
            "✔ EcoCash confirmation wording\n\n"
            "The bot will approve automatically only after receiving a valid EcoCash confirmation SMS."
        )

        return jsonify({"status": "ok"})

    if incoming.startswith("arachis_marketplace_order"):

        raw_text = ""

        if msg_type == "text":
            raw_text = message["text"]["body"].strip()
        else:
            raw_text = incoming

        order_data = parse_app_marketplace_order(raw_text)

        if not order_data.get("items"):
            send_message(
                phone,
                "❌ No valid products were found in your order.\nPlease go back to the app and try again."
            )
            return jsonify({"status": "ok"})

        ok = send_marketplace_order_to_admin_and_sellers(order_data, phone)

        if ok:
            send_message(
                phone,
                "✅ *ORDER RECEIVED*\n\n"
                "Your marketplace order has been sent to:\n"
                "✔ Admin\n"
                "✔ Seller(s)\n\n"
                "The seller will contact you directly to confirm stock, payment and delivery."
            )
        else:
            send_message(
                phone,
                "❌ Failed to process your order.\nPlease try again."
            )

        return jsonify({"status": "ok"})

    # ==========================================
    # UNIFIED ADMIN APPROVAL COMMAND
    # ==========================================

    if phone in ADMIN_NUMBERS and incoming.strip().upper() in ("ADREPORT", "AD LEADS", "FACEBOOK LEADS"):
        try:
            rows = facebook_lead_report(30)
            if not rows:
                send_message(phone, "No Facebook workshop leads found in the last 30 days.")
            else:
                lines = ["📊 *FACEBOOK WORKSHOP LEADS — LAST 30 DAYS*"]
                for ad_id,campaign,event_title,leads,approved in rows:
                    lines.append(f"\\n*{event_title}*\\nCampaign: {campaign or '-'}\\nAd ID: {ad_id}\\nLeads: {leads}\\nDeposits approved: {approved}")
                send_message(phone, "\\n".join(lines))
        except Exception as e:
            print("FACEBOOK LEAD REPORT ERROR:", e)
            send_message(phone, "Could not generate the Facebook lead report. Check that the database migration has been applied.")
        return jsonify({"status": "ok"})

    # Facebook advert campaign administration
    if phone in ADMIN_NUMBERS and incoming.strip().upper().startswith("ADMAP "):
        parts = incoming.strip().split(maxsplit=3)
        if len(parts) < 3 or not parts[1].isdigit():
            send_message(phone, "Use: ADMAP EVENT_ID FACEBOOK_AD_ID [Campaign name]")
            return jsonify({"status": "ok"})
        try:
            event_id = int(parts[1])
            ad_id = parts[2].strip()
            campaign_name = parts[3].strip() if len(parts) > 3 else None
            conn = get_db()
            c = conn.cursor()
            c.execute("SELECT title FROM training_events WHERE id=%s", (event_id,))
            event_row = c.fetchone()
            if not event_row:
                release_db(conn)
                send_message(phone, f"Workshop event ID {event_id} was not found.")
                return jsonify({"status": "ok"})
            c.execute("""
                INSERT INTO facebook_workshop_ad_campaigns (facebook_ad_id,event_id,campaign_name,active)
                VALUES (%s,%s,%s,TRUE)
                ON CONFLICT (facebook_ad_id) DO UPDATE
                SET event_id=EXCLUDED.event_id,campaign_name=EXCLUDED.campaign_name,
                    active=TRUE,updated_at=CURRENT_TIMESTAMP
            """, (ad_id,event_id,campaign_name))
            conn.commit()
            release_db(conn)
            send_message(phone, f"✅ Facebook advert mapped.\\nAd ID: {ad_id}\\nWorkshop: {event_row[0]} (Event {event_id})")
        except Exception as e:
            print("FACEBOOK AD MAP ERROR:", e)
            send_message(phone, "Could not save this advert mapping. Check the database migration and try again.")
        return jsonify({"status": "ok"})

    if phone in ADMIN_NUMBERS and incoming.strip().upper() == "ADLIST":
        conn = get_db()
        try:
            c = conn.cursor()
            c.execute("""
                SELECT a.facebook_ad_id,a.event_id,e.title,a.campaign_name,a.active
                FROM facebook_workshop_ad_campaigns a
                JOIN training_events e ON e.id=a.event_id
                ORDER BY a.created_at DESC
            """)
            rows = c.fetchall()
        finally:
            release_db(conn)
        if rows:
            lines = ["📣 *FACEBOOK AD MAPPINGS*"]
            for ad_id,event_id,title,campaign_name,active in rows:
                lines.append(f"\\nAd: {ad_id}\\nEvent {event_id}: {title}\\nCampaign: {campaign_name or '-'}\\nStatus: {'Active' if active else 'Paused'}")
            send_message(phone, "\\n".join(lines))
        else:
            send_message(phone, "No Facebook adverts have been mapped yet.\\nUse: ADMAP EVENT_ID FACEBOOK_AD_ID [Campaign name]")
        return jsonify({"status": "ok"})

    if phone in ADMIN_NUMBERS and incoming.strip().lower().startswith("approve "):

        parts = incoming.strip().split()

    # ------------------------------------------
    # BASIC COMMAND VALIDATION
    # ------------------------------------------

        if len(parts) < 2:
            send_message(
                phone,
                "❌ Invalid approval command.\n\n"
                "ONLINE LESSON:\n"
                "approve +2637xxxx basic\n"
                "approve +2637xxxx premium\n"
                "approve +2637xxxx advanced\n"
                "approve +2637xxxx spices\n"
                "approve +2637xxxx custom dishwash\n\n"
                "OFFLINE TRAINING:\n"
                "approve AR-XXXXX"
            )
            return jsonify({"status": "ok"})


        target = parts[1].strip()

        # ==========================================
        # LIVE TRAINING CLASS APPROVAL
        # ==========================================
        # Example: approve live +263773208904 12
        if target.lower() == "live":
            if len(parts) < 4:
                send_message(
                    phone,
                    "❌ Live Training approval needs the student number and class ID.\n\n"
                    "Use:\n"
                    "approve live +2637xxxx CLASS_ID\n\n"
                    "Example:\n"
                    "approve live +263773208904 12"
                )
                return jsonify({"status": "ok"})

            live_student = normalize_phone(parts[2])
            try:
                live_class_id = int(parts[3])
            except (TypeError, ValueError):
                send_message(phone, "❌ Invalid class ID. Use the numeric Live Training class ID from the dashboard.")
                return jsonify({"status": "ok"})

            conn = get_db()
            c = conn.cursor()
            c.execute("""
                SELECT id, title
                FROM live_training_classes
                WHERE id=%s
                LIMIT 1
            """, (live_class_id,))
            live_class = c.fetchone()

            if not live_class:
                release_db(conn)
                send_message(phone, f"❌ Live Training class {live_class_id} was not found.")
                return jsonify({"status": "ok"})

            
            # Give each manual approval a unique payment reference.
            manual_reference = (
                f"manual_whatsapp_{live_student}_{live_class_id}"
            )

            c.execute("""
                INSERT INTO live_training_access
                    (phone, class_id, payment_reference)
                VALUES (%s, %s, %s)
                ON CONFLICT DO NOTHING
            """, (
                live_student,
                live_class_id,
                manual_reference
            ))

            conn.commit()
            release_db(conn)

            log_activity(live_student, "manual_live_training_approved", f"Class {live_class_id}")

            send_message(
                live_student,
                "🎉 *LIVE TRAINING ACCESS APPROVED!*\n\n"
                f"Class: {live_class[1]}\n"
                "✅ You can now open the Arachis App and unlock/view this class.\n"
                "💬 Class chat is also available for questions, including after the video replay expires."
            )
            send_message(
                phone,
                "✅ *LIVE TRAINING APPROVED*\n\n"
                f"Student: {live_student}\n"
                f"Class ID: {live_class_id}\n"
                f"Class: {live_class[1]}"
            )
            return jsonify({"status": "ok"})


    # ==========================================
    # OFFLINE PRACTICAL TRAINING APPROVAL
    # ==========================================
        #
        # Offline booking numbers start with AR-
        #
        # Example:
        # approve AR-123-20260817-4567
        #

        if target.upper().startswith("AR-"):

            booking = target

            conn = get_db()
            c = conn.cursor()

            c.execute("""
                SELECT
                    phone,
                    event_id,
                    full_name,
                    event_title
                FROM offline_registrations
                WHERE booking_number=%s
            """, (booking,))

            row = c.fetchone()

            if not row:
                c.execute("""
                    SELECT phone,event_id,full_name,booking_number
                    FROM facebook_workshop_leads
                    WHERE booking_number=%s AND status='deposit_submitted'
                    LIMIT 1
                """, (booking,))
                fb_row = c.fetchone()
                if fb_row:
                    student_phone, fb_event_id, full_name, booking = fb_row
                    c.execute("SELECT title,fee,deposit FROM training_events WHERE id=%s", (fb_event_id,))
                    fb_event = c.fetchone()
                    c.execute("""
                        UPDATE facebook_workshop_leads
                        SET status='deposit_approved',updated_at=CURRENT_TIMESTAMP
                        WHERE booking_number=%s
                    """, (booking,))
                    conn.commit()
                    release_db(conn)
                    event_title = fb_event[0] if fb_event else "ProSkill workshop"
                    fee = float(fb_event[1] or 0) if fb_event else 0
                    deposit = float(fb_event[2] or 0) if fb_event else 0
                    balance = max(0, fee - deposit)
                    send_message(
                        student_phone,
                        f"🎉 *DEPOSIT APPROVED!*\\n\\n"
                        f"Hello {full_name}, your deposit of ${deposit:g} for *{event_title}* has been approved.\\n\\n"
                        f"🎟 Booking: {booking}\\n"
                        f"💵 Balance due on training day: ${balance:g}\\n\\n"
                        "Your booking is confirmed. We look forward to seeing you."
                    )
                    send_message(phone, f"✅ Facebook workshop deposit approved.\\nBooking: {booking}\\nStudent: {full_name}\\nWorkshop: {event_title}")
                    return jsonify({"status": "ok"})
                release_db(conn)
                send_message(
                    phone,
                    f"❌ Booking number not found or deposit is not awaiting approval.\\n\\nBooking: {booking}"
                )
                return jsonify({"status": "ok"})


            student_phone = row[0]
            event_id = row[1]
            full_name = row[2]
            event_title = row[3]

            # Approve registration
            c.execute("""
                UPDATE offline_registrations
                SET registration_status='Deposit Approved'
                WHERE booking_number=%s
            """, (booking,))

            conn.commit()
            release_db(conn)


            # Notify student
            send_message(
                student_phone,
                f"🎉 *DEPOSIT APPROVED!*\n\n"
                f"Hello {full_name},\n\n"
                f"Your $5 deposit for:\n"
                f"🎓 {event_title}\n\n"
                f"has been successfully approved.\n\n"
                f"🎟 Booking Number: {booking}\n\n"
                f"✅ Your seat is now RESERVED.\n\n"
                f"💵 Balance to pay on training day: $15\n\n"
                f"We look forward to seeing you at the training."
            )


            # Notify admin
            send_message(
                phone,
                f"✅ *OFFLINE TRAINING APPROVED*\n\n"
                f"Student: {full_name}\n"
                f"Phone: {student_phone}\n"
                f"Booking: {booking}\n"
                f"Training: {event_title}"
            )

            return jsonify({"status": "ok"})


    # ==========================================
    # ONLINE LESSON APPROVAL
    # ==========================================

        # Expected:
        #
        # approve +263772926711 basic
        # approve +263772926711 premium
        # approve +263772926711 advanced
        # approve +263772926711 spices
        # approve +263772926711 custom foam_bath
        #

        if not target.startswith("+"):

            send_message(
                phone,
                "❌ Invalid approval command.\n\n"
                "For online lessons use:\n"
                "approve +2637xxxx package\n\n"
                "Example:\n"
                "approve +263772926711 custom foam_bath\n\n"
                "For practical training use:\n"
                "approve AR-XXXXX"
            )

            return jsonify({"status": "ok"})


        # Need at least:
        # approve
        # phone
        # package

        if len(parts) < 3:

            send_message(
                phone,
                "❌ Missing package.\n\n"
                "Use:\n"
                "approve +2637xxxx basic\n"
                "approve +2637xxxx premium\n"
                "approve +2637xxxx advanced\n"
                "approve +2637xxxx spices\n"
                "approve +2637xxxx custom foam_bath"
            )

            return jsonify({"status": "ok"})


        target = normalize_phone(parts[1])
        package = parts[2].lower().strip()


    # ==========================================
    # CUSTOM ONLINE LESSON
    # ==========================================

        if package == "custom":

            if len(parts) < 4:

                send_message(
                    phone,
                    "❌ Custom formula is missing.\n\n"
                    "Use:\n"
                    "approve +2637xxxx custom module_name\n\n"
                    "Example:\n"
                    "approve +263772926711 custom foam_bath"
                )

                return jsonify({"status": "ok"})


            module = parts[3].lower().strip()


            all_modules = (
                DETERGENT_MODULES
                + BEVERAGE_MODULES
                + ADVANCED_MODULES
                + SPICE_MODULES
            )


            if module not in all_modules:

                send_message(
                    phone,
                    "❌ Invalid module name.\n\n"
                    "Examples:\n"
                    "dishwash\n"
                    "foam_bath\n"
                    "pine_gel\n"
                    "freezits\n"
                    "paint"
                )

                return jsonify({"status": "ok"})


            create_user(target)


            conn = get_db()
            c = conn.cursor()


            # Approve payment
            c.execute("""
                UPDATE users
                SET
                    is_paid=1,
                    payment_status='approved',
                    package='custom'
                WHERE phone=%s
            """, (target,))


        # Unlock custom module
            c.execute("""
                INSERT INTO custom_module_access (phone, module)
                VALUES (%s, %s)
                ON CONFLICT (phone, module) DO NOTHING
            """, (target, module))


        # Also unlock normal module access
            c.execute("""
                INSERT INTO module_access (phone, module)
                VALUES (%s, %s)
                ON CONFLICT (phone, module) DO NOTHING
            """, (target, module))


            conn.commit()
            release_db(conn)


            log_activity(
                target,
                "manual_custom_approved",
                module
            )


        # Student notification
            send_message(
                target,
                f"🎉 *Payment Approved!*\n\n"
                f"Custom Formula Unlocked:\n"
                f"✔ {module.replace('_', ' ').title()}\n\n"
                f"Nyora *MENU* kuti uvhure lesson yako."
            )


        # Admin confirmation
            send_message(
                phone,
                f"✅ *ONLINE PAYMENT APPROVED*\n\n"
                f"Student: {target}\n"
                f"Package: CUSTOM\n"
                f"Formula: {module.replace('_', ' ').title()}"
            )


            return jsonify({"status": "ok"})


    # ==========================================
    # NORMAL ONLINE PACKAGES
    # ==========================================

        if package not in [
            "basic",
            "premium",
            "advanced",
            "spices"
        ]:

            send_message(
                phone,
                "❌ Invalid package.\n\n"
                "Available packages:\n"
                "basic\n"
                "premium\n"
                "advanced\n"
                "spices\n"
                "custom"
            )

            return jsonify({"status": "ok"})


        create_user(target)


        conn = get_db()
        c = conn.cursor()


        has_spices = 1 if package in [
            "spices",
            "advanced"
        ] else 0

        has_advanced = 1 if package == "advanced" else 0


        c.execute("""
            UPDATE users
            SET
                is_paid=1,
                payment_status='approved',
                package=%s,
                has_spices=%s,
                has_advanced=%s,
                pending_purchase=NULL
            WHERE phone=%s
        """, (
            package,
            has_spices,
            has_advanced,
            target
        ))


        conn.commit()
        release_db(conn)


    # Student notification
        send_message(
            target,
            f"🎉 *Payment Approved!*\n\n"
            f"Package: {package.upper()}\n\n"
            f"Nyora *MENU* kuti utange kudzidza."
        )


    # Admin confirmation
        send_message(
            phone,
            f"✅ *ONLINE PAYMENT APPROVED*\n\n"
            f"Student: {target}\n"
            f"Package: {package.upper()}"
        )


        return jsonify({"status": "ok"})

    user = get_user(phone)
    state = user.get("state", STATE_MAIN)

    # ==========================================
    # GLOBAL COMMANDS
    # ==========================================

    incoming_upper = incoming.strip().upper()

    # Main dashboard
    if incoming_upper in ["MENU", "HOME", "START"]:

        set_state(phone, STATE_MAIN)

        send_message(
            phone,
            main_menu(user)
        )

        return jsonify({"status": "ok"})


    # Help
    if incoming_upper == "HELP":

        send_message(
            phone,
            "🤖 *ARACHIS HELP*\n\n"
            "You can:\n\n"
            "• Type *MENU* to return to the dashboard.\n"
            "• Ask any manufacturing question.\n"
            "• Ask about training.\n"
            "• Ask about suppliers.\n"
            "• Ask about your business.\n\n"
            "Example:\n"
            "\"How do I make Dishwash?\""
        )

        return jsonify({"status": "ok"})


    # Cancel current operation
    if incoming_upper == "CANCEL":

        set_state(phone, STATE_MAIN)

        send_message(
            phone,
            "✅ Current operation cancelled.\n\n"
            + main_menu(user)
        )

        return jsonify({"status": "ok"})


    # Back
    if incoming_upper == "BACK":

        set_state(phone, STATE_MAIN)

        send_message(
            phone,
            main_menu(user)
        )

        return jsonify({"status": "ok"})

    # ==========================================
    # PENDING ACTION HANDLER
    # ==========================================

    pending_action = get_pending_action(phone)

    if pending_action == "training_registration":

        text = incoming.lower().strip()

        registration_confirmations = [
            "yes",
            "yes please",
            "yes i want to book",
            "yes i want to register",
            "i want to book",
            "i want to register",
            "book",
            "book me",
            "register",
            "register me",
            "booking",
            "proceed",
            "yes proceed",
            "continue",
            "ok",
            "okay",
            "sure",
            "interested",
            "join",
            "reserve",
            "reserve my seat"
        ]

        if any(
            phrase in text
            for phrase in registration_confirmations
        ):

            clear_pending_action(phone)

            set_state(phone, "offline_name")

            send_message(
                phone,
                "🎓 *PRACTICAL TRAINING REGISTRATION*\n\n"

                "Great! Let's reserve your seat.\n\n"

                "💵 Training Fee: $20\n"
                "💳 Deposit Required: $5\n"
                "💰 Balance: $15\n\n"

                "Your seat will be reserved once the $5 deposit "
                "has been confirmed.\n\n"

                "✍🏽 Please enter your *FULL NAME*."
            )

            return jsonify({"status": "ok"})

    # ==========================================
    # LEARN MENU
    # ==========================================

    if state == STATE_LEARN:

        if incoming == "1":

            set_state(phone, "whatsapp_lessons_category")
            send_message(phone, build_whatsapp_lesson_categories(phone))
            return jsonify({"status":"ok"})

        elif incoming == "2":

            set_state(phone, "browse_courses")

            send_message(
                phone,
                build_courses_menu()
            )

            return jsonify({"status":"ok"})

        elif incoming == "3":

            upcoming = get_next_training()

            if not upcoming:

                send_message(
                    phone,
                    "There are currently no practical training events."
                )

                return jsonify({"status":"ok"})

            (
                event_id,
                title,
                city,
                venue,
                event_date,
                start_time,
                fee,
                deposit,
                products,
                status,
                booked,
                seats
            ) = upcoming

            set_state(phone, "offline_name")

            send_message(
                phone,
                f"🎓 *{title}*\n\n"
                f"📍 {venue}\n"
                f"🏙 {city}\n"
                f"📅 {event_date}\n"
                f"🕘 {start_time}\n\n"
                f"💵 Training Fee: ${fee}\n"
                f"💳 Deposit Required: ${deposit}\n\n"

                "📝 Let's reserve your seat.\n\n"

                "Please enter your *FULL NAME*."
            )

            return jsonify({"status":"ok"})


        elif incoming == "4":

            send_app_download(phone)

            return jsonify({"status":"ok"})


        elif incoming == "5":

            incoming = "upgrade"

        elif incoming == "6":

            send_message(
                phone,
                build_certificates_message(phone)
            )

            return jsonify({"status":"ok"})


        elif incoming.upper() in ["MENU","HOME","BACK"]:

            set_state(phone, STATE_MAIN)

            send_message(phone, main_menu(get_user(phone)))

            return jsonify({"status":"ok"})



    # ==========================================
    # MANUFACTURE MENU
    # ==========================================

    elif state == STATE_MANUFACTURE:

        if incoming == "1":

            set_state(phone, STATE_VIRTUAL_EMPLOYEE)

            send_message(
                phone,
                "🧪 *PRODUCT FORMULAS*\n\n"
                "Tell me which product you want to make.\n\n"
                "Examples:\n"
                "• Dishwash\n"
                "• Pine Gel\n"
                "• Foam Bath\n"
                "• Fabric Softener\n"
                "• Car Shampoo\n\n"
                "I'll guide you using your Arachis lessons."
            )

            return jsonify({"status":"ok"})

        elif incoming == "2":

            set_state(phone, STATE_VIRTUAL_EMPLOYEE)

            send_message(
                phone,
                "📊 *BATCH CALCULATOR*\n\n"
                "Tell me:\n\n"
                "• Product name\n"
                "• Required batch size\n\n"
                "Example:\n"
                "Calculate 250L Dishwash."
            )

            return jsonify({"status":"ok"})

        elif incoming == "3":

            set_state(phone, STATE_VIRTUAL_EMPLOYEE)

            send_message(
                phone,
                "🛠 *PRODUCT TROUBLESHOOTING*\n\n"
                "Describe your problem.\n\n"
                "Examples:\n"
                "• My bleach separated.\n"
                "• My pine gel is too thin.\n"
                "• My dishwash has no foam."
            )

            return jsonify({"status":"ok"})

        elif incoming == "4":

            set_state(phone, STATE_VIRTUAL_EMPLOYEE)

            send_message(
                phone,
                "✅ *QUALITY CONTROL*\n\n"
                "Tell me which product you want to check.\n\n"
                "Example:\n"
                "Check my fabric softener quality."
            )

            return jsonify({"status":"ok"})

        elif incoming == "5":

            set_state(phone, "awaiting_product_photo")

            send_message(
                phone,
                "📷 *PRODUCT ANALYSIS*\n\n"
                "Please send a clear photo of your product.\n\n"
                "You can also describe the problem."
            )

            return jsonify({"status":"ok"})

        elif incoming == "6":

            set_state(phone, STATE_VIRTUAL_EMPLOYEE)

            send_message(
                phone,
                "🧪 *INGREDIENT GUIDE*\n\n"
                "Ask about any ingredient.\n\n"
                "Examples:\n"
                "• What is SLES?\n"
                "• What does CMC do?\n"
                "• Can I replace NP9?"
            )

            return jsonify({"status":"ok"})
        elif incoming in ["back","menu","home"]:

            set_state(phone, STATE_MAIN)
            send_message(phone, main_menu(get_user(phone)))
            return jsonify({"status":"ok"})


    # ==========================================
    # BUSINESS MENU
    # ==========================================

    elif state == STATE_BUSINESS:

        if incoming == "1":

            set_state(phone, STATE_VIRTUAL_EMPLOYEE)

            send_message(
                phone,
                "🚀 *START A MANUFACTURING BUSINESS*\n\n"
                "Tell me about your situation.\n\n"
                "Examples:\n"
                "• I have $100.\n"
                "• I want to start from home.\n"
                "• Which product is most profitable?\n\n"
                "I'll help you build a business plan."
            )

            return jsonify({"status":"ok"})

        elif incoming == "2":

            set_state(phone, STATE_VIRTUAL_EMPLOYEE)

            send_message(
                phone,
                "💰 *PRICING & PROFIT*\n\n"
                "Tell me:\n\n"
                "• Product name\n"
                "• Batch size\n"
                "• Production cost (if known)\n\n"
                "Example:\n"
                "Price my 20L Dishwash."
            )

            return jsonify({"status":"ok"})

        elif incoming == "3":

            set_state(phone, STATE_VIRTUAL_EMPLOYEE)

            send_message(
                phone,
                "📢 *MARKETING ASSISTANT*\n\n"
                "I can help you create:\n\n"
                "• WhatsApp adverts\n"
                "• Facebook posts\n"
                "• Posters\n"
                "• Promotional messages\n\n"
                "Tell me what you want to advertise."
            )

            return jsonify({"status":"ok"})

        elif incoming == "4":

            set_state(phone, STATE_VIRTUAL_EMPLOYEE)

            send_message(
                phone,
                "🎨 *BRANDING ASSISTANT*\n\n"
                "I can help with:\n\n"
                "• Product names\n"
                "• Labels\n"
                "• Logos\n"
                "• Packaging ideas\n\n"
                "Tell me about your product."
            )

            return jsonify({"status":"ok"})

        elif incoming == "5":

            set_state(phone, STATE_VIRTUAL_EMPLOYEE)

            send_message(
                phone,
                "💼 *BUSINESS ADVISOR*\n\n"
                "Ask me anything about growing your business.\n\n"
                "Examples:\n"
                "• How do I increase sales?\n"
                "• Which product should I add?\n"
                "• Help me grow my business."
            )

            return jsonify({"status":"ok"})

        elif incoming == "6":

            set_state(phone, STATE_VIRTUAL_EMPLOYEE)

            send_message(
                phone,
                "📈 *FUNDING & GROWTH*\n\n"
                "I can help you:\n\n"
                "• Raise capital\n"
                "• Reinvest profits\n"
                "• Expand your manufacturing business\n\n"
                "Tell me your current situation."
            )

            return jsonify({"status":"ok"})

        elif incoming in ["back","menu","home"]:

            set_state(phone, STATE_MAIN)
            send_message(phone, main_menu(get_user(phone)))
            return jsonify({"status":"ok"})


    # ==========================================
    # MARKETPLACE
    # ==========================================

    elif state == STATE_MARKETPLACE:

        if incoming == "1":

            set_state(phone, "marketplace_home")

            send_message(
                phone,
                build_marketplace_home(phone)
            )

            return jsonify({"status":"ok"})

        elif incoming == "2":

            set_state(phone, "supplier_directory")

            send_message(
                phone,
                "🏭 *SUPPLIER DIRECTORY*\n\n"

                "1️⃣ Detergent Ingredients\n"
                "2️⃣ Beverage Ingredients\n"
                "3️⃣ Containers & Bottles\n"
                "4️⃣ Laboratory Equipment\n"
                "5️⃣ Search Any Ingredient\n\n"

                "Reply with a number."
            )

            return jsonify({"status":"ok"})

        elif incoming == "3":

            set_state(phone, "marketplace_sell_category")

            send_message(
                phone,
                "📤 *SELL YOUR PRODUCT ON ARACHIS MARKETPLACE*\n\n"
                "Choose product category:\n\n"
                "1️⃣ Beverages\n"
                "2️⃣ Detergents\n"
                "3️⃣ Spices\n"
                "4️⃣ Advanced Products\n"
                "5️⃣ Packaging\n"
                "6️⃣ Machinery & Tools\n"
                "7️⃣ Branding & Labels\n\n"
                "Reply with category number."
            )

            return jsonify({"status":"ok"})

        elif incoming == "4":

            set_state(phone, STATE_VIRTUAL_EMPLOYEE)

            send_message(
                phone,
                "📦 *PACKAGING SUPPLIERS*\n\n"
                "Tell me what packaging you need.\n\n"
                "Examples:\n"
                "• 500ml bottles\n"
                "• Trigger sprayers\n"
                "• Labels\n"
                "• Buckets"
            )

            return jsonify({"status":"ok"})

        elif incoming == "5":

            set_state(phone, STATE_VIRTUAL_EMPLOYEE)

            send_message(
                phone,
                "⚙ *MACHINERY & EQUIPMENT*\n\n"
                "Tell me what equipment you need.\n\n"
                "Examples:\n"
                "• Mixing tank\n"
                "• Heat sealer\n"
                "• Filling machine\n"
                "• Earth auger"
            )

            return jsonify({"status":"ok"})

        elif incoming == "6":

            set_state(phone, "marketplace_cart")

            send_message(
                phone,
                build_cart_message(phone)
            )

            return jsonify({"status":"ok"})

        elif incoming in ["back","menu","home"]:

            set_state(phone, STATE_MAIN)
            send_message(phone, main_menu(get_user(phone)))
            return jsonify({"status":"ok"})


    # ==========================================
    # TOOLS
    # ==========================================

    elif state == STATE_TOOLS:

        if incoming == "1":

            set_state(phone, "calc_menu")

            send_message(
                phone,
                "💰 *PROFIT CALCULATOR*\n\n"
                "Choose calculator:\n\n"
                "1️⃣ Detailed Calculator\n"
                "2️⃣ Quick Calculator\n\n"
                "Reply with 1 or 2."
            )

            return jsonify({"status":"ok"})

        elif incoming == "2":

            set_state(phone, STATE_VIRTUAL_EMPLOYEE)

            send_message(
                phone,
                "📊 *BATCH CALCULATOR*\n\n"
                "Example:\n"
                "Calculate a 500L Pine Gel batch."
            )

            return jsonify({"status":"ok"})

        elif incoming == "3":

            set_state(phone, STATE_VIRTUAL_EMPLOYEE)

            send_message(
                phone,
                "📏 *UNIT CONVERTER*\n\n"
                "Examples:\n"
                "• Convert 5kg to grams.\n"
                "• Convert 250ml to litres.\n"
                "• Convert pounds to kilograms."
            )

            return jsonify({"status":"ok"})

        elif incoming == "4":

            set_state(phone, STATE_VIRTUAL_EMPLOYEE)

            send_message(
                phone,
                "🧮 *PRODUCT COSTING*\n\n"
                "Tell me:\n\n"
                "• Product name\n"
                "• Ingredient costs\n\n"
                "I'll calculate the production cost."
            )

            return jsonify({"status":"ok"})

        elif incoming == "5":

            set_state(phone, STATE_VIRTUAL_EMPLOYEE)

            send_message(
                phone,
                "🤖 *ARACHIS VIRTUAL EMPLOYEE*\n\n"
                "Ask me anything about manufacturing, business, suppliers, training or your account."
            )

            return jsonify({"status":"ok"})

        elif incoming == "6":

            send_app_download(phone)

            return jsonify({"status":"ok"})

        elif incoming in ["back","menu","home"]:

            set_state(phone, STATE_MAIN)
            send_message(phone, main_menu(get_user(phone)))
            return jsonify({"status":"ok"})


    # ==========================================
    # ACCOUNT
    # ==========================================

    elif state == STATE_ACCOUNT_SETTINGS:

        if incoming == "1":
            conn = get_db()
            cur = conn.cursor()
            cur.execute("""
                INSERT INTO customer_profiles (phone, language)
                VALUES (%s, 'english')
                ON CONFLICT (phone) DO UPDATE SET language='english', updated_at=CURRENT_TIMESTAMP
            """, (phone,))
            conn.commit()
            release_db(conn)
            send_message(phone, "Language saved: English. Reply 0 to return to My Account.")
            return jsonify({"status": "ok"})

        elif incoming == "2":
            conn = get_db()
            cur = conn.cursor()
            cur.execute("""
                INSERT INTO customer_profiles (phone, language)
                VALUES (%s, 'shona')
                ON CONFLICT (phone) DO UPDATE SET language='shona', updated_at=CURRENT_TIMESTAMP
            """, (phone,))
            conn.commit()
            release_db(conn)
            send_message(phone, "Mutauro wachengetwa: Shona. Pindura 0 kuti udzokere kuMy Account.")
            return jsonify({"status": "ok"})

        elif incoming == "3":
            conn = get_db()
            cur = conn.cursor()
            cur.execute("""
                INSERT INTO customer_profiles (phone, marketing_updates_enabled)
                VALUES (%s, TRUE)
                ON CONFLICT (phone) DO UPDATE SET
                    marketing_updates_enabled = NOT COALESCE(customer_profiles.marketing_updates_enabled, TRUE),
                    updated_at = CURRENT_TIMESTAMP
                RETURNING marketing_updates_enabled
            """, (phone,))
            enabled = bool(cur.fetchone()[0])
            conn.commit()
            release_db(conn)
            status = "ON" if enabled else "OFF"
            send_message(phone, f"Optional training and promotional updates: {status}. Essential account and payment messages may still be sent.")
            return jsonify({"status": "ok"})

        elif incoming in ["0", "back", "menu"]:
            set_state(phone, STATE_ACCOUNT)
            send_message(phone, build_account_dashboard(phone))
            return jsonify({"status": "ok"})

        else:
            send_message(phone, "Reply with 1, 2, 3 or 0.\n1. English\n2. Shona\n3. Toggle optional training/promotional updates\n0. Back")
            return jsonify({"status": "ok"})

    elif state == STATE_ACCOUNT:
    
        if incoming == "1":

            send_message(
                phone,
                build_subscription_details(phone)
            )

            return jsonify({"status":"ok"})

        elif incoming == "2":

            set_state(phone, "upgrade_offer")

            send_message(
                phone,
                "⬆ *UPGRADE YOUR ACCOUNT*\n\n"
                "Upgrade from your current package to unlock more lessons.\n\n"
                "1️⃣ Upgrade Now\n"
                "2️⃣ Cancel\n\n"
                "Reply with 1 or 2."
            )

            return jsonify({"status":"ok"})

        

        elif incoming == "3":

            send_message(
                phone,
                build_payment_history(phone)
            )

            return jsonify({"status":"ok"})

        elif incoming == "4":

            send_message(
                phone,
                build_certificates_message(phone)
            )

            return jsonify({"status":"ok"})

        elif incoming == "5":

            send_app_download(phone)

            return jsonify({"status":"ok"})

        elif incoming == "6":
            conn = get_db()
            cur = conn.cursor()
            cur.execute("""
                SELECT COALESCE(language, 'english'), COALESCE(marketing_updates_enabled, TRUE)
                FROM customer_profiles WHERE phone=%s
            """, (phone,))
            row = cur.fetchone()
            release_db(conn)
            language = (row[0] if row else "english") or "english"
            updates = bool(row[1]) if row else True
            set_state(phone, STATE_ACCOUNT_SETTINGS)
            msg = ("⚙ *ACCOUNT SETTINGS*\n\n"
                   f"Language: {language.title()}\n"
                   f"Optional training and promotional updates: {'ON' if updates else 'OFF'}\n\n"
                   "1. English\n2. Shona\n3. Toggle optional updates (ON/OFF)\n0. Back to My Account")
            send_message(phone, msg)
            return jsonify({"status":"ok"})

        elif incoming in ["back","menu","home"]:

            set_state(phone, STATE_MAIN)
            send_message(phone, main_menu(get_user(phone)))
            return jsonify({"status":"ok"})

    elif state == STATE_STUDENT_DASHBOARD:

        if incoming == "1":

            set_state(phone, STATE_OPEN_LESSONS)

            send_message(
                phone,
                build_open_lessons_menu(phone)
            )

            return jsonify({"status":"ok"})

        elif incoming == "2":

            set_state(phone, STATE_VIRTUAL_EMPLOYEE)

            send_message(
                phone,
                "🤖 Ask me anything about your lessons."
            )

            return jsonify({"status":"ok"})


        elif incoming == "3":

            upcoming = get_next_training()

            if upcoming:

                (
                    event_id,
                    title,
                    city,
                    venue,
                    event_date,
                    start_time,
                    fee,
                    deposit,
                    products,
                    status,
                    booked,
                    seats
                ) = upcoming

                send_message(
                    phone,
                    f"🎓 {title}\n\n"
                    f"📍 {city}\n"
                    f"📅 {event_date}\n"
                    f"💵 ${fee}"
                )

            else:

                send_message(
                    phone,
                    "There are currently no practical training events."
                )

            return jsonify({"status":"ok"})


        elif incoming == "4":

            send_app_download(phone)

            return jsonify({"status":"ok"})


        elif incoming == "5":

            send_message(
                phone,
                "💳 Reply *UPGRADE* to view available packages."
            )

            return jsonify({"status":"ok"})


        elif incoming.upper() in ["MENU","BACK","HOME"]:

            set_state(phone, STATE_MAIN)

            send_message(
                phone,
                main_menu(get_user(phone))
            )

            return jsonify({"status":"ok"})
    # ==========================================
    # OPEN LESSONS
    # ==========================================

    elif state == STATE_OPEN_LESSONS:

        if incoming == "1":

            set_state(phone, "whatsapp_lessons_category")
            send_message(phone, build_whatsapp_lesson_categories(phone))
            return jsonify({"status":"ok"})


        elif incoming == "2":

            send_app_download(phone)

            return jsonify({"status":"ok"})


        elif incoming == "3":

            send_message(
                phone,
                "🛠 Let's solve your problem.\n\n"
                "Tell me what is happening.\n\n"
                "Examples:\n"
                "• My lessons are locked.\n"
                "• I cannot login.\n"
                "• The app is not opening."
            )

            set_state(phone, "app_support")

            return jsonify({"status":"ok"})


        elif incoming == "4":

            set_state(phone, "ai_virtual_employee" )

            send_message(
                phone,
                "🤖 Ask me anything about your lessons."
            )

            return jsonify({"status":"ok"})


        elif incoming.upper() in ["MENU","BACK","HOME"]:

            set_state(phone, STATE_MAIN)

            send_message(
                phone,
                main_menu(get_user(phone))
            )

            return jsonify({"status":"ok"})

    # ==========================================
    # WHATSAPP LESSON CATALOGUE
    # ==========================================

    elif state == "whatsapp_lessons_category":

        groups = get_whatsapp_lesson_groups(phone)

        if not groups:
            send_message(phone, build_whatsapp_lesson_categories(phone))
            return jsonify({"status": "ok"})

        if not incoming.isdigit():
            send_message(phone, "Reply with a course number, or type MENU to return.")
            return jsonify({"status": "ok"})

        index = int(incoming) - 1
        if index < 0 or index >= len(groups):
            send_message(phone, "Invalid course number. Please choose from the list.")
            return jsonify({"status": "ok"})

        category_key = groups[index][0]
        set_state(phone, f"whatsapp_lesson_list_{category_key}")
        send_message(phone, build_whatsapp_lesson_list(phone, category_key))
        return jsonify({"status": "ok"})

    elif isinstance(state, str) and state.startswith("whatsapp_lesson_list_"):

        category_key = state.replace("whatsapp_lesson_list_", "", 1)
        lesson_menu = build_whatsapp_lesson_list(phone, category_key)

        if not lesson_menu:
            set_state(phone, "whatsapp_lessons_category")
            send_message(phone, build_whatsapp_lesson_categories(phone))
            return jsonify({"status": "ok"})

        if incoming.strip().upper() in ["NEXT", "LESSONS"]:
            send_message(phone, lesson_menu)
            return jsonify({"status": "ok"})

        if not incoming.isdigit():
            send_message(
                phone,
                "Reply with a lesson number to receive its audio and PDF. "
                "Type NEXT to see the lesson list again, or MENU to return."
            )
            return jsonify({"status": "ok"})

        groups = get_whatsapp_lesson_groups(phone)
        selected_group = next(
            (group for group in groups if group[0] == category_key),
            None
        )

        if not selected_group:
            set_state(phone, "whatsapp_lessons_category")
            send_message(phone, build_whatsapp_lesson_categories(phone))
            return jsonify({"status": "ok"})

        lesson_modules = selected_group[2]
        index = int(incoming) - 1

        if index < 0 or index >= len(lesson_modules):
            send_message(phone, "Invalid lesson number. Please choose from the list.")
            return jsonify({"status": "ok"})

        module = lesson_modules[index]

        if module not in get_allowed_modules_for_user(phone):
            send_message(phone, "🔒 This lesson is not included in your current package.")
            return jsonify({"status": "ok"})

        open_lesson_direct(phone, module)
        return jsonify({"status": "ok"})

    # ==========================================
    # VIRTUAL EMPLOYEE
    # ARACHIS BRAIN
    # ==========================================

    elif state == STATE_VIRTUAL_EMPLOYEE:

        text = incoming.lower().strip()

        # ==========================================
        # MENU
        # ==========================================

        if text in ["menu", "back", "home"]:

            clear_pending_action(phone)

            set_state(phone, STATE_MAIN)

            send_message(
                phone,
                main_menu(get_user(phone))
            )

            return jsonify({"status": "ok"})


    # ==========================================
    # PRACTICAL TRAINING
    # ==========================================

        training_words = [
            "training",
            "offline training",
            "practical training",
            "practical",
            "workshop",
            "bulawayo",
            "harare",
            "gweru",
            "next training",
            "when is the next training",
            "when is training",
            "training date",
            "training dates",
            "training venue",
            "training location",
            "where is the training",
            "where is training",
            "how much is training",
            "training fee",
            "training cost",
            "training deposit",
            "deposit for training"
        ]


        if any(word in text for word in training_words):

            upcoming = get_next_training()

            if not upcoming:

                clear_pending_action(phone)

                send_message(
                    phone,
                    "There are currently no upcoming "
                    "practical training events."
                )

                return jsonify({"status": "ok"})


            (
                event_id,
                title,
                city,
                venue,
                event_date,
                start_time,
                fee,
                deposit,
                products,
                status,
                booked,
                seats
            ) = upcoming


        # ------------------------------------------
        # CHECK AVAILABLE SEATS
        # ------------------------------------------

            try:
                remaining_seats = max(
                    0,
                    int(seats or 0) - int(booked or 0)
                )
            except Exception:
                remaining_seats = 0


        # ------------------------------------------
        # IF USER IS ALREADY ASKING TO REGISTER
        # ------------------------------------------

            registration_words = [
                "register",
                "registration",
                "register me",
                "i want to register",
                "i want to book",
                "book",
                "book me",
                "booking",
                "reserve",
                "reserve my seat",
                "book my seat",
                "sign me up",
                "join training",
                "attend training"
            ]


            if any(word in text for word in registration_words):

                if remaining_seats <= 0:

                    clear_pending_action(phone)

                    send_message(
                        phone,
                        "❌ Unfortunately, this training is now full."
                    )

                    return jsonify({"status": "ok"})


                clear_pending_action(phone)

                set_state(phone, "offline_name")

                send_message(
                    phone,

                    f"🎓 *{title}*\n\n"

                    f"📍 {venue}\n"
                    f"🏙 {city}\n"
                    f"📅 {event_date}\n"
                    f"🕘 {start_time}\n\n"

                    f"💵 Training Fee: ${fee}\n"
                    f"💳 Deposit Required: ${deposit}\n"
                    f"🪑 Seats Remaining: {remaining_seats}\n\n"

                    "📝 *Let's reserve your seat.*\n\n"

                    "✍🏽 Please enter your *FULL NAME*."
                )

                return jsonify({"status": "ok"})


        # ------------------------------------------
        # GENERAL TRAINING INFORMATION
        # ------------------------------------------

            # Remember that the next response may be
            # an acceptance such as YES / PROCEED / BOOK.
            set_pending_action(phone, "training_registration")


            send_message(
                phone,

                f"🎓 *NEXT PRACTICAL TRAINING*\n\n"

                f"📍 {venue}\n"
                f"🏙 {city}\n"
                f"📅 {event_date}\n"
                f"🕘 {start_time}\n\n"

                f"💵 Training Fee: ${fee}\n"
                f"💳 Deposit Required: ${deposit}\n"
                f"🪑 Seats Remaining: {remaining_seats}\n\n"

                "You can reserve your seat with a *$5 deposit*.\n"
                "The remaining balance is paid on or before "
                "the training day.\n\n"

                "Would you like to register for this training?\n\n"

                "Reply *YES* to continue."
            )

            return jsonify({"status": "ok"})


    # ==========================================
    # PAYMENT
    # PAYNOW WHATSAPP FLOW
    # ==========================================

    payment_words = [
        "pay",
        "payment",
        "payment details",
        "ecocash"
    ]

    if any(word in text for word in payment_words):

        clear_pending_action(phone)

        set_state(phone, "pay_menu")

        send_message(
            phone,
            "💳 *ARACHIS PAYMENT*\n\n"
            "Choose your package:\n\n"
            "1️⃣ Basic\n"
            "2️⃣ Premium\n"
            "3️⃣ Custom\n"
            "4️⃣ Advanced\n"
            "5️⃣ Spices & Seasonings\n\n"
            "Reply with the number of your choice.\n\n"
            "After selecting your package, "
            "you will enter your EcoCash number and "
            "Paynow will send the payment request."
        )

        return jsonify({"status": "ok"})


    # ==========================================
    # SUPPLIERS
    # ==========================================

        supplier_words = [
            "supplier",
            "suppliers",
            "ingredient supplier",
            "ingredient suppliers",
            "where can i buy",
            "where do i buy",
            "chemical supplier",
            "chemical suppliers",
            "container supplier",
            "bottle supplier",
            "packaging supplier"
        ]


        if any(word in text for word in supplier_words):

            clear_pending_action(phone)

            set_state(phone, "supplier_directory")

            send_message(
                phone,
                "🧪 *SUPPLIER DIRECTORY*\n\n"

                "Choose a category:\n\n"

                "1️⃣ Detergent Ingredients\n"
                "2️⃣ Drink Ingredients\n"
                "3️⃣ Containers & Bottles\n"
                "4️⃣ Laboratory Equipment\n"
                "5️⃣ Search for a Supplier\n\n"

                "Reply with 1, 2, 3, 4 or 5."
            )

            return jsonify({"status": "ok"})


    # ==========================================
    # CALCULATOR
    # ==========================================

        calculator_words = [
            "calculator",
            "calculate",
            "calculate profit",
            "profit calculator",
            "profit",
            "cost calculator",
            "costing",
            "cost",
            "pricing",
            "selling price"
        ]


        if any(word in text for word in calculator_words):

            clear_pending_action(phone)

            set_state(phone, STATE_CALCULATOR)

            send_message(
                phone,
                build_calculator_menu()
            )

            return jsonify({"status": "ok"})


    # ==========================================
    # DEFAULT → MANUFACTURING AI
    # ==========================================

        clear_pending_action(phone)

        ai_answer = ai_virtual_employee(
            phone,
            incoming
        )

        send_message(
            phone,
            ai_answer
        )

        log_activity(
            phone,
            "ai_question",
            incoming
        )

        update_metrics(
            phone,
            "ai"
        )

        log_activity(
            phone,
            "ai_answer",
            ai_answer[:500]
        )

        return jsonify({"status": "ok"})

    # ==========================================
    # BROWSE COURSES
    # ==========================================

    elif state == "browse_courses":

        if incoming in ["1","2","3","4","5"]:

            send_message(
                phone,
                build_course_list(incoming)
            )

            return jsonify({"status":"ok"})

        elif incoming.upper() in ["BACK", "MENU", "HOME"]:

            set_state(phone, STATE_LEARN)

            send_message(
                phone,
                build_learn_menu()
            )

            return jsonify({"status":"ok"})

    # ==========================================
    # SUPPLIER DIRECTORY
    # ==========================================

    elif state == "supplier_directory":

        if incoming == "1":

            send_message(
                phone,
                "🧪 *DETERGENT INGREDIENT SUPPLIERS*\n\n"

                "1. Grace Rita Plastics\n"
                "📍 Harare\n"
                "📞 +263775641533\n\n"

                "2. Tamayi Chemicals\n"
                "📍 South Africa\n"
                "📞 +27655521810\n\n"

                "3. Nastovert Chemicals\n"
                "📍 Harare\n"
                "📞 +263774692352\n\n"

                "4. MazChem\n"
                "📍 Harare\n"
                "📞 +263772597141\n\n"

                "5. ArrowChem\n"
                "📍 Bulawayo / Gweru\n"
                "📞 +263780381618"
            )

            return jsonify({"status":"ok"})


        elif incoming == "2":

            send_message(
                phone,
                "🥤 *DRINK INGREDIENT SUPPLIERS*\n\n"

                "1. Codchem Chemicals\n"
                "📍 Harare\n"
                "📞 +263772866766\n\n"

                "2. Acol Chemicals\n"
                "📍 Bulawayo / Harare\n"
                "📞 +263778730915"
            )

            return jsonify({"status":"ok"})


        elif incoming == "3":

            send_message(
                phone,
                "🧴 *CONTAINER & BOTTLE SUPPLIERS*\n\n"

                "1. Grace Rita Plastics\n"
                "📞 +263775641533\n\n"

                "2. BriPak Packaging\n"
                "📞 +263783213322\n\n"

                "3. TekPak Plastics\n"
                "📞 +263775142283"
            )

            return jsonify({"status":"ok"})


        elif incoming == "4":

            send_message(
                phone,
                "🧪 *LABORATORY EQUIPMENT*\n\n"

                "1. Reditek Chemicals\n"
                "📞 +263773903806\n\n"

                "2. Graniteside Chemicals\n"
                "📞 +263774547609\n\n"

                "3. Mega Mark Scientific\n"
                "📞 +263771263978"
            )

            return jsonify({"status":"ok"})


        elif incoming == "5":

            set_state(phone, STATE_VIRTUAL_EMPLOYEE)

            send_message(
                phone,
                "🔎 Tell me which ingredient or equipment you are looking for.\n\n"

                "Examples:\n"
                "• SLES\n"
                "• NP9\n"
                "• Citric Acid\n"
                "• Bottles\n"
                "• Labels"
            )

            return jsonify({"status":"ok"})


        elif incoming.upper() in ["BACK","MENU","HOME"]:

            set_state(phone, STATE_MARKETPLACE)

            send_message(
                phone,
                build_marketplace_menu()
            )

            return jsonify({"status":"ok"})
    

    # 🔥 HANDLE TEMPLATE REPLIES (FIXED)
    if user["state"] == "promo_offer" and incoming in ["yes", "ok", "interested", "view"]:

        set_state(phone, "pay_menu")

        send_message(
            phone,
            "💳 *SELECT YOUR TRAINING PACKAGE*\n\n"
            "1️⃣ Basic – $5\n"
            "2️⃣ Premium – $10\n"
            "3️⃣ Custom – $2 per formula\n"
            "4️⃣ Advanced Manufacturing – $20\n"
            "5️⃣ Spices & Seasonings – $10\n\n"
            "Reply with 1, 2, 3, 4 or 5."
        )

        return jsonify({"status": "ok"})

    if msg_type == "image" and user["state"] == "marketplace_sell_photo":

        media_id = message["image"]["id"]

        finalize_marketplace_product_upload(
            phone=phone,
            image_media_id=media_id
        )

        return jsonify({"status": "ok"})

    if user["state"] == "marketplace_sell_photo" and incoming in ["skip", "no photo", "none", "0"]:

        finalize_marketplace_product_upload(
            phone=phone,
            image_media_id=None
        )

        return jsonify({"status": "ok"})

    if msg_type == "image":

        if not user["is_paid"]:
            send_message(
                phone,
                "📷 Photo analysis is available to paid students only.\nNyora *PAY* kuti utange."
            )
            return jsonify({"status": "ok"})

        media_id = message["image"]["id"]

        image_path = download_whatsapp_image(media_id)

        # store image path temporarily
        conn = get_db()
        c = conn.cursor()
        c.execute("""
            INSERT INTO temp_orders (phone, item)
            VALUES (%s,%s)
            ON CONFLICT (phone)
            DO UPDATE SET item = EXCLUDED.item
        """, (phone, image_path))
        conn.commit()
        release_db(conn)

        set_state(phone, "photo_details")

        send_message(
            phone,
            "📷 *PHOTO RECEIVED*\n\n"
            "Ndibatsirei ne details idzi kuti ndi diagnose problem:\n\n"
            "Nyora seizvi:\n\n"
            "Product: Thick Bleach\n"
            "Ingredients: SLES + Hypo + Caustic\n"
            "Batch size: 20 litres\n"
            "Problem: very watery\n\n"
            "Tumira message yako seizvi."
        )

        return jsonify({"status": "ok"})


    # START OF YOUR OLD LOGIC

    if incoming == "admin" and phone in ADMIN_NUMBERS:
        conn = get_db()
        c = conn.cursor()
        c.execute("SELECT COUNT(*) FROM users")
        total = c.fetchone()[0]
        c.execute("SELECT COUNT(*) FROM users WHERE is_paid=1")
        paid = c.fetchone()[0]
        release_db(conn)
        send_message(phone, f"📊 *ADMIN DASHBOARD*\n\n👥 Users: {total}\n💰 Paid: {paid}")
        return jsonify({"status": "ok"})

    if incoming.lower() == "admin events":

        if phone not in ADMIN_NUMBERS:
            send_message(phone, "Unauthorized.")
            return jsonify({"status": "ok"})

        send_message(phone, admin_training_events())
        return jsonify({"status": "ok"})

    if incoming.startswith("reset device ") and phone in ADMIN_NUMBERS:
        target = incoming.replace("reset device ", "").strip()

        if not target:
            send_message(phone, "Use: reset device +2637xxxxxxxx")
            return jsonify({"status": "ok"})

        target = normalize_phone(target)

        reset_device_lock(target, reset_by=phone)

        send_message(
            target,
            "✅ Your Arachis app device has been reset.\n\n"
            "You can now login on your new phone using your approved WhatsApp number."
        )

        send_message(
            phone,
            f"✅ Device lock reset for {target}"
        )

        return jsonify({"status": "ok"})

    if incoming.startswith("approve ") and phone in ADMIN_NUMBERS:

        parts = incoming.split()

        if len(parts) < 3:
            send_message(
                phone,
                "Use:\n"
                "approve +2637xxxx basic\n"
                "approve +2637xxxx premium\n"
                "approve +2637xxxx advanced\n"
                "approve +2637xxxx spices\n"
                "approve +2637xxxx custom module_name\n\n"
                "Example:\n"
                "approve +263773208904 custom dishwash"
            )
            return jsonify({"status": "ok"})

        target = normalize_phone(parts[1])
        package = parts[2].lower()

        if package == "custom":

            if len(parts) < 4:
                send_message(
                    phone,
                    "For custom use:\n"
                    "approve +2637xxxx custom module_name\n\n"
                    "Example:\n"
                    "approve +263773208904 custom dishwash"
                )
                return jsonify({"status": "ok"})

            module = parts[3].lower().strip()

            all_modules = DETERGENT_MODULES + BEVERAGE_MODULES + ADVANCED_MODULES + SPICE_MODULES

            if module not in all_modules:
                send_message(
                    phone,
                    "Invalid module name.\n\n"
                    "Use module key like:\n"
                    "dishwash\n"
                    "pine_gel\n"
                    "freezits\n"
                    "paint"
                )
                return jsonify({"status": "ok"})

            create_user(target)

            conn = get_db()
            c = conn.cursor()

            c.execute("""
                UPDATE users
                SET is_paid=1,
                    payment_status='approved',
                    package='custom'
                WHERE phone=%s
            """, (target,))

            c.execute("""
                INSERT INTO custom_module_access (phone, module)
                VALUES (%s, %s)
                ON CONFLICT (phone, module) DO NOTHING
            """, (target, module))

            c.execute("""
                INSERT INTO module_access (phone, module)
                VALUES (%s, %s)
                ON CONFLICT (phone, module) DO NOTHING
            """, (target, module))

            conn.commit()
            release_db(conn)

            log_activity(target, "manual_custom_approved", module)

            send_message(
                target,
                f"🎉 Payment Approved!\n\n"
                f"Custom Formula Unlocked:\n"
                f"✔ {module.replace('_',' ').title()}\n\n"
                "Nyora MENU kuti uvhure lesson yako."
            )

            send_message(
                phone,
                f"✅ Custom approved:\n"
                f"{target}\n"
                f"Formula: {module}"
            )

            return jsonify({"status": "ok"})

        if package not in ["basic", "premium", "advanced", "spices"]:
            send_message(phone, "Package must be basic, premium, spices, advanced or custom")
            return jsonify({"status": "ok"})

        create_user(target)

        conn = get_db()
        c = conn.cursor()

        has_spices = 1 if package in ["spices", "advanced"] else 0
        has_advanced = 1 if package == "advanced" else 0

        c.execute("""
            UPDATE users
            SET is_paid=1,
                payment_status='approved',
                package=%s,
                has_spices=%s,
                has_advanced=%s,
                pending_purchase=NULL
            WHERE phone=%s
        """, (package, has_spices, has_advanced, target))

        conn.commit()
        release_db(conn)

        send_message(target, f"🎉 Payment Approved!\nPackage: {package.upper()}")
        send_message(phone, f"✅ Approved: {target} ({package})")

        return jsonify({"status": "ok"})

    if incoming.lower() in ["menu", "start", "makadini", "hie"]:

        user = get_user(phone)

        # Brand new user
        if not user:

            create_user(phone)   # if your project already has this

            set_state(phone, "qualify")

            send_message(
                phone,
                "👋 *Welcome to Arachis Training!*\n\n"
                "Why do you want to learn?\n\n"
                "1️⃣ Start a business\n"
                "2️⃣ Make products for personal use\n\n"
                "Reply with 1 or 2."
            )

            return jsonify({"status": "ok"})

        # Existing user
        set_state(phone, STATE_MAIN)

        send_message(
            phone,
            main_menu(user)
        )

        return jsonify({"status": "ok"})

    if incoming.lower() == "pay":

        set_state(phone, "pay_menu")

        send_message(
            phone,
            build_payment_menu()
        )

        return jsonify({"status": "ok"})
        
    # =========================
    # HELP MENU
    # =========================
    if user["state"] == "help_menu":

        if incoming == "1":
            send_message(
                phone,
                "💳 *HOW TO PAY*\n\n"
                "*153*1*1*0773208904*amount#\n\n"
                "Send EcoCash confirmation SMS here."
            )

        elif incoming == "2":
            send_message(
                phone,
                "📚 *HOW TO USE COURSE*\n\n"
                "1. Open Course Lessons\n"
                "2. Choose category\n"
                "3. Open lesson\n"
                "4. Listen audio\n"
                "5. Read PDF\n\n"
                "You can ask questions anytime 🤖"
            )

        elif incoming == "3":
            send_message(
                phone,
                "👤 *ADMIN SUPPORT*\n\n"
                "WhatsApp: +263773208904"
            )

        else:
            send_message(phone, "Sarudza 1, 2 or 3")
            return jsonify({"status": "ok"})

        send_message(phone, "\n↩ Nyora MENU kudzokera")
        return jsonify({"status": "ok"})

    # ==========================================
    # MAIN MENU
    # ==========================================

    if user["state"] == STATE_MAIN:

        if incoming == "1":
            set_state(phone, STATE_LEARN)
            send_message(phone, build_learn_menu())
            return jsonify({"status":"ok"})

        elif incoming == "2":
            set_state(phone, STATE_MANUFACTURE)
            send_message(phone, build_manufacture_menu())
            return jsonify({"status":"ok"})

        elif incoming == "3":
            set_state(phone, STATE_BUSINESS)
            send_message(phone, build_business_menu())
            return jsonify({"status":"ok"})

        elif incoming == "4":
            set_state(phone, STATE_MARKETPLACE)
            send_message(phone, build_marketplace_menu())
            return jsonify({"status":"ok"})

        elif incoming == "5":
            set_state(phone, STATE_TOOLS)
            send_message(phone, build_tools_menu())
            return jsonify({"status":"ok"})

        elif incoming == "6":

            set_state(phone, STATE_ACCOUNT)

            send_message(
                phone,
                build_account_dashboard(phone)
            )

            return jsonify({"status":"ok"})
    # =========================
    # QUALIFICATION STAGE
    # =========================

    if user["state"] == "qualify":

        if incoming == "1":

            set_state(phone, "pitch")

            send_message(
                phone,
                "🚀 *Excellent Choice!*\n\n"
                "Arachis has helped many Zimbabweans start businesses making:\n\n"
                "🧴 Detergents\n"
                "🥤 Beverages\n"
                "🌶️ Spices & Seasonings\n"
                "🧴 Cosmetics\n"
                "🏭 Advanced Manufacturing Products\n\n"
                "Many of our students are already earning income from these skills.\n\n"
                "Reply *YES* to see the available training packages."
            )

            return jsonify({"status": "ok"})


        elif incoming == "2":

            set_state(phone, "pitch")

            send_message(
                phone,
                "👏 *Great!*\n\n"
                "You'll learn how to make high-quality products for your home while gaining practical manufacturing skills.\n\n"
                "Many students also discover they can turn these skills into a business later.\n\n"
                "Reply *YES* to see the available training packages."
            )

            return jsonify({"status": "ok"})


        else:

            send_message(
                phone,
                "Please choose:\n\n"
                "1️⃣ Start a business\n"
                "2️⃣ Make products for personal use"
            )

            return jsonify({"status": "ok"})


    # =========================
    # PITCH STAGE
    # =========================

    if user["state"] == "pitch":

        if incoming.lower() in ["yes", "ok", "start", "continue"]:

            set_state(phone, "pay_menu")

            send_message(
                phone,
                "🎓 *CHOOSE YOUR TRAINING PACKAGE*\n\n"
                "Select the package that best suits your goals:\n\n"
                "1️⃣ Basic Training – $5\n"
                "2️⃣ Premium Training – $10\n"
                "3️⃣ Custom Package – $2 per formula\n"
                "4️⃣ Advanced Manufacturing – $20\n"
                "5️⃣ Spices & Seasonings – $10\n\n"
                "Reply with *1, 2, 3, 4 or 5*."
            )

            return jsonify({"status": "ok"})

        elif incoming.upper() in ["BACK", "MENU", "HOME"]:

            set_state(phone, STATE_MAIN)

            send_message(
                phone,
                main_menu(get_user(phone))
            )

            return jsonify({"status": "ok"})

        else:

            send_message(
                phone,
                "Reply *YES* to continue or type *MENU* to return to the main menu."
            )

            return jsonify({"status": "ok"})
            
    elif user["state"] == "course_lessons":

        if incoming == "1":

            set_state(phone, "detergents_menu")

            menu = "🧪 *DETERGENT LESSONS*\n\n"
            
            fresh_user = get_user(phone)

            detergent_list = DETERGENT_MODULES

            if fresh_user.get("package") == "basic":
                allowed = PACKAGES["basic"]["modules"]
                detergent_list = [m for m in DETERGENT_MODULES if m in allowed]

            elif fresh_user.get("package") == "custom":
                allowed = get_custom_modules(phone)
                detergent_list = [m for m in DETERGENT_MODULES if m in allowed]

            for i, module in enumerate(detergent_list, start=1):
                name = module.replace("_", " ").title()
                menu += f"{i}️⃣ {name}\n"

            if not detergent_list:
                send_message(phone, "Hauna detergent lessons pa custom package yako.")
                return jsonify({"status": "ok"})

            menu += "\nReply with number"

            send_message(phone, menu)
            return jsonify({"status": "ok"})

        elif incoming == "2":

            set_state(phone, "beverages_menu")

            beverages = [
                "baobab_drink",
                "cream_soda",
                "freezits",
                "ice_cream",
                "juice_cascade",
                "low_cost_orange_drink",
                "low_cost_raspberry_drink",
                "orange_drink",
                "raspberry_drink",
                "universal_cordial"
            ]

            beverages.sort()
            
            fresh_user = get_user(phone)

            if fresh_user.get("package") == "basic":
                allowed = PACKAGES["basic"]["modules"]
                beverages = [m for m in beverages if m in allowed]

            elif fresh_user.get("package") == "custom":
                allowed = get_custom_modules(phone)
                beverages = [m for m in beverages if m in allowed]

            if not beverages:
                send_message(phone, "Hauna beverage lessons pa custom package yako.")
                return jsonify({"status": "ok"})

            menu = "🥤 *BEVERAGE LESSONS*\n\n"

            for i, module in enumerate(beverages, start=1):
                name = module.replace("_", " ").title()
                menu += f"{i}️⃣ {name}\n"

            menu += "\nReply with number"

            send_message(phone, menu)
            return jsonify({"status": "ok"})

        elif incoming == "3":
            set_state(phone, "advanced_menu")

            advanced = ADVANCED_MODULES

            fresh_user = get_user(phone)

            if fresh_user.get("package") == "advanced":
                allowed = ADVANCED_MODULES

            elif fresh_user.get("package") == "custom":
                allowed = get_custom_modules(phone)
                advanced = [m for m in ADVANCED_MODULES if m in allowed]

            else:
                send_message(
                    phone,
                    "🔒 Advanced Manufacturing is a separate package.\n\n"
                    "💵 Price: $20\n"
                    "Nyora PAY kuti ubhadhare."
                )
                return jsonify({"status":"ok"})

            menu = "🏭 *ADVANCED MANUFACTURING*\n\n"

            for i, module in enumerate(advanced, start=1):
                name = module.replace("_"," ").title()
                menu += f"{i}️⃣ {name}\n"

            menu += "\nReply with number"

            send_message(phone, menu)
            return jsonify({"status":"ok"})
            
        elif incoming == "4":
            set_state(phone, "spices_menu")
            send_message(phone, build_spices_menu(phone))
            return jsonify({"status": "ok"})

    elif user["state"] == "detergents_menu":

        if not incoming.isdigit():

            # 👉 allow AI questions inside lessons
            allowed_modules = get_user_modules(phone, incoming)

            ai_answer = ai_virtual_employee (phone, incoming)

            send_message(phone, ai_answer)

            ai_handled = True

            log_activity(phone, "ai_question", incoming)
            update_metrics(phone, "ai")

            return jsonify({"status": "ok"})

        index = int(incoming) - 1

        if index < 0 or index >= len(DETERGENT_MODULES):
            send_message(phone, "Invalid choice")
            return jsonify({"status": "ok"})

        fresh_user = get_user(phone)

        detergent_list = DETERGENT_MODULES

        if fresh_user.get("package") == "basic":
            allowed = PACKAGES["basic"]["modules"]
            detergent_list = [m for m in DETERGENT_MODULES if m in allowed]

        elif fresh_user.get("package") == "custom":
            allowed = get_custom_modules(phone)
            detergent_list = [m for m in DETERGENT_MODULES if m in allowed]

        index = int(incoming) - 1

        if index < 0 or index >= len(detergent_list):
            send_message(phone, "Invalid choice")
            return jsonify({"status": "ok"})

        module = detergent_list[index]

        modules = load_lessons()

        if module not in modules:
            send_message(phone, "Lesson not uploaded yet")
            return jsonify({"status": "ok"})

        pdf, label = modules[module]

        # 📘 Send lesson title
        send_message(
            phone,
             f"{label}\n\n📱 This lesson is now read inside the Arachis App.\n\nType *MENU* then choose *10 - Download App*.\n\n🤖 AI support is still available here."
        )

        # 🔊 FORCE AUDIO FIRST
        if not whatsapp_media_disabled_for(phone):
            send_message(phone, "🎧 Lesson audio (listen in order) 👇")

        send_audio_series(phone, module)

        # 📄 THEN SEND PDF
        send_pdf(
            phone,
            f"https://arachis-whatsapp-bot-2.onrender.com/static/lessons/{pdf}",
            label
        )

        # 🤖 AI prompt
        send_message(
            phone,
            "Kana pane chausinganzwisise, bvunza pano 🤖\n\n"
            "➡️ Type *NEXT* to return to this lesson menu.\n"
            "🏠 Type *MENU* for main dashboard."
        )
        conn = get_db()
        c = conn.cursor()

        c.execute(
            "UPDATE users SET active_module=%s WHERE phone=%s",
            (module, phone)
        )

        conn.commit()
        release_db(conn)

        return jsonify({"status": "ok"})

    elif user["state"] == "beverages_menu":

        beverages = [
            "baobab_drink",
            "cream_soda",
            "freezits",
            "ice_cream",
            "juice_cascade",
            "low_cost_orange_drink",
            "low_cost_raspberry_drink",
            "orange_drink",
            "raspberry_drink",
            "universal_cordial"
        ]

        beverages.sort()
        
        fresh_user = get_user(phone)

        if fresh_user.get("package") == "basic":
            allowed = PACKAGES["basic"]["modules"]
            beverages = [m for m in beverages if m in allowed]

        elif fresh_user.get("package") == "custom":
            allowed = get_custom_modules(phone)
            beverages = [m for m in beverages if m in allowed]

        if not incoming.isdigit():

            # 👉 allow AI questions inside lessons
            allowed_modules = get_user_modules(phone, incoming)

            ai_answer = ai_virtual_employee(phone, incoming)

            send_message(phone, ai_answer)

            ai_handled = True

            log_activity(phone, "ai_question", incoming)
            update_metrics(phone, "ai")

            return jsonify({"status": "ok"})

        index = int(incoming) - 1

        if index < 0 or index >= len(beverages):
            send_message(phone, "Invalid choice")
            return jsonify({"status": "ok"})

        module = beverages[index]

        modules = load_lessons()

        if module not in modules:
            send_message(phone, "❌ Lesson PDF not found. Upload it in admin.")
            return jsonify({"status": "ok"})

        pdf, label = modules[module]

        # 📘 Send lesson title
        send_message(
            phone,
             f"{label}\n\n📱 This lesson is now read inside the Arachis App.\n\nType *MENU* then choose *10 - Download App*.\n\n🤖 AI support is still available here."
        )

        # 🔊 FORCE AUDIO FIRST
        if not whatsapp_media_disabled_for(phone):
            send_message(phone, "🎧 Lesson audio (listen in order) 👇")

        send_audio_series(phone, module)

        # 📄 THEN SEND PDF
        send_pdf(
            phone,
            f"https://arachis-whatsapp-bot-2.onrender.com/static/lessons/{pdf}",
            label
        )

        # 🤖 AI prompt
        send_message(
            phone,
            "Kana pane chausinganzwisise, bvunza pano 🤖\n\n"
            "➡️ Type *NEXT* to return to this lesson menu.\n"
            "🏠 Type *MENU* for main dashboard."
        )

        conn = get_db()
        c = conn.cursor()

        c.execute(
            "UPDATE users SET active_module=%s WHERE phone=%s",
            (module, phone)
        )

        conn.commit()
        release_db(conn)
        
        return jsonify({"status": "ok"})

    elif user["state"] == "advanced_menu":

        allowed_modules = get_allowed_modules_for_user(phone)
        advanced = [m for m in ADVANCED_MODULES if m in allowed_modules]

        if not advanced:
            send_message(
                phone,
                "🔒 Advanced Manufacturing is locked.\n\n"
                "Nyora *UPGRADE* kuti uvhure."
            )
            return jsonify({"status": "ok"})

        if not incoming.isdigit():
            allowed_modules = get_user_modules(phone, incoming)
            ai_answer = ai_virtual_employee(phone, incoming)
            send_message(phone, ai_answer)
            log_activity(phone, "ai_question", incoming)
            update_metrics(phone, "ai")
            return jsonify({"status": "ok"})

        index = int(incoming) - 1

        if index < 0 or index >= len(advanced):
            send_message(phone, "Invalid choice")
            return jsonify({"status": "ok"})

        module = advanced[index]

        modules = load_lessons()

        if module not in modules:
            send_message(phone, "❌ Lesson PDF not found. Upload it in admin.")
            return jsonify({"status": "ok"})

        pdf, label = modules[module]

        record_module_access(phone, module)
        update_metrics(phone, "module")
        log_activity(phone, "open_module", module)

        send_message(
            phone,
            f"{label}\n\n📱 This lesson is now read inside the Arachis App.\n\nType *MENU* then choose *10 - Download App*.\n\n🤖 AI support is still available here."
        )
        
        if not whatsapp_media_disabled_for(phone):
            send_message(phone, "🎧 Lesson audio (listen in order) 👇")
        send_audio_series(phone, module)

        send_pdf(
            phone,
            f"https://arachis-whatsapp-bot-2.onrender.com/static/lessons/{pdf}",
            label
        )

        send_message(
            phone,
            "Kana pane chausinganzwisise, bvunza pano 🤖\n\n"
            "➡️ Type *NEXT* to return to this lesson menu.\n"
            "🏠 Type *MENU* for main dashboard."
        )

        conn = get_db()
        c = conn.cursor()
        c.execute(
            "UPDATE users SET active_module=%s WHERE phone=%s",
            (module, phone)
        )
        conn.commit()
        release_db(conn)

        return jsonify({"status": "ok"})

    elif user["state"] == "spices_menu":

        allowed_modules = get_allowed_modules_for_user(phone)
        spices = [m for m in SPICE_MODULES if m in allowed_modules]

        if not spices:
            send_message(
                phone,
                "🔒 Spices & Seasonings is locked.\n\n"
                "Nyora *UPGRADE* kuti uvhure."
            )
            return jsonify({"status": "ok"})

        if not incoming.isdigit():
            allowed_modules = get_user_modules(phone, incoming)
            ai_answer = ai_virtual_employee(phone, incoming)
            send_message(phone, ai_answer)
            log_activity(phone, "ai_question", incoming)
            update_metrics(phone, "ai")
            return jsonify({"status": "ok"})

        index = int(incoming) - 1

        if index < 0 or index >= len(spices):
            send_message(phone, "Invalid choice")
            return jsonify({"status": "ok"})

        module = spices[index]
        open_lesson_direct(phone, module)

        return jsonify({"status": "ok"})

    # =====================================================
    # PAYMENT HELPER
    # =====================================================

    def send_payment_instructions(phone, title, amount):

        send_message(
            phone,
            f"📲 *{title}*\n\n"

            "Pay using EcoCash:\n\n"

            f"*153*1*1*0773208904*{amount}#\n\n"

            "👤 Recipient: Beloved Nkomo\n"
            f"💵 Amount: ${amount} + EcoCash charges\n\n"

            "📩 After payment, simply forward the EcoCash confirmation SMS here.\n\n"

            "Type MENU anytime to cancel."
        )


    # =====================================================
    # UPGRADE COMMAND
    # =====================================================

    if incoming.lower() == "upgrade":

        user = get_user(phone)

        package = (user.get("package") or "").lower()

        if package == "basic":

            set_state(phone, "upgrade_select")

            send_message(
                phone,
                "🚀 *UPGRADE YOUR TRAINING*\n\n"

                "Current Package:\n"
                "🎓 Basic\n\n"

                "Available Upgrades:\n\n"

                "1️⃣ Premium Package (+$5)\n"
                "   ✔ More lessons\n"
                "   ✔ AI Support\n\n"

                "2️⃣ Add Spices Course (+$5)\n"
                "   ✔ Complete Spices Training\n\n"

                "3️⃣ Upgrade to Advanced (+$10)\n"
                "   ✔ Industrial Manufacturing\n\n"

                "Reply with 1, 2 or 3."
            )

            return jsonify({"status":"ok"})


        elif package == "premium":

            set_state(phone, "upgrade_select")

            send_message(
                phone,
                "🚀 *UPGRADE YOUR TRAINING*\n\n"

                "Current Package:\n"
                "🏆 Premium\n\n"

                "Available Upgrades:\n\n"

                "1️⃣ Add Spices Course (+$5)\n\n"

                "2️⃣ Upgrade to Advanced (+$7)\n\n"

                "Reply with 1 or 2."
            )

            return jsonify({"status":"ok"})


        else:

            send_message(
                phone,
                "✅ Your current package does not have any available upgrades."
            )

            return jsonify({"status":"ok"})


    # =====================================================
    # UPGRADE SELECTION
    # =====================================================

    elif user["state"] == "upgrade_select":

        if incoming.upper() in ["MENU", "BACK", "HOME"]:

            set_state(phone, STATE_MAIN)

            send_message(
                phone,
                main_menu(get_user(phone))
            )

            return jsonify({"status":"ok"})


        package = (user.get("package") or "").lower()

        pending = None
        amount = 0
        title = ""


        # ------------------------------------------
        # BASIC
        # ------------------------------------------

        if package == "basic":

            if incoming == "1":

                pending = "upgrade_basic_to_premium"
                amount = 5
                title = "BASIC ➜ PREMIUM"

            elif incoming == "2":

                pending = "upgrade_basic_to_spices"
                amount = 5
                title = "ADD SPICES COURSE"

            elif incoming == "3":

                pending = "upgrade_basic_to_advanced"
                amount = 10
                title = "BASIC ➜ ADVANCED"

            else:

                send_message(
                    phone,
                    "Please choose 1, 2 or 3."
                )

                return jsonify({"status":"ok"})


        # ------------------------------------------
        # PREMIUM
        # ------------------------------------------

        elif package == "premium":

            if incoming == "1":

                pending = "upgrade_premium_to_spices"
                amount = 5
                title = "ADD SPICES COURSE"

            elif incoming == "2":

                pending = "upgrade_premium_to_advanced"
                amount = 7
                title = "PREMIUM ➜ ADVANCED"

            else:

                send_message(
                    phone,
                    "Please choose 1 or 2."
                )

                return jsonify({"status":"ok"})


        else:

            send_message(
                phone,
                "Upgrade not available."
            )

            return jsonify({"status":"ok"})


        # ------------------------------------------
        # Save Pending Purchase
        # ------------------------------------------

        conn = get_db()

        c = conn.cursor()

        c.execute(
            """
            UPDATE users
            SET pending_purchase=%s
            WHERE phone=%s
            """,
            (pending, phone)
        )

        conn.commit()

        release_db(conn)


        set_state(phone, "awaiting_payment")


        send_payment_instructions(

            phone,

            title,

            amount

        )

        return jsonify({"status":"ok"})
    # =====================================================
    # PAYMENT MENU
    # =====================================================

    elif user["state"] == "pay_menu":

        if incoming.upper() in ["MENU", "BACK", "HOME"]:

            set_state(phone, STATE_MAIN)

            send_message(
                phone,
                main_menu(get_user(phone))
            )

            return jsonify({"status":"ok"})


        # ==========================================
        # 1 — CUSTOM: 1 FORMULA
        # ==========================================

        if incoming == "1":

            clear_custom_modules(phone)

            conn = get_db()
            c = conn.cursor()

            c.execute("""
                UPDATE users
                SET pending_purchase='formula_custom'
                WHERE phone=%s
            """, (phone,))

            conn.commit()
            release_db(conn)

            set_state(phone, "custom_selecting")

            all_modules = (
                DETERGENT_MODULES +
                BEVERAGE_MODULES +
                SPICES_MODULES +
                ADVANCED_MODULES
            )

            menu = (
                "🧩 *CUSTOM FORMULA*\n\n"
                "Choose *1 formula*.\n"
                "Price: *$3*\n\n"
            )

            for i, module in enumerate(all_modules, start=1):
                menu += f"{i}. {module.replace('_',' ').title()}\n"

            menu += (
                "\nReply with the formula number.\n"
                "Example: 5\n\n"
                "Type *DONE* when finished."
            )

            send_message(phone, menu)

            return jsonify({"status": "ok"})


        # ==========================================
        # 2 — 2 FORMULAS
        # ==========================================

        elif incoming == "2":

            clear_custom_modules(phone)

            conn = get_db()
            c = conn.cursor()

            c.execute("""
                UPDATE users
                SET pending_purchase='formula_2'
                WHERE phone=%s
            """, (phone,))

            conn.commit()
            release_db(conn)

            set_state(phone, "custom_selecting")

            all_modules = (
                DETERGENT_MODULES +
                BEVERAGE_MODULES +
                SPICES_MODULES +
                ADVANCED_MODULES
            )

            menu = (
                "📚 *2 FORMULA PACKAGE*\n\n"
                "Choose exactly *2 formulas*.\n"
                "Price: *$5*\n\n"
            )

            for i, module in enumerate(all_modules, start=1):
                menu += f"{i}. {module.replace('_',' ').title()}\n"

            menu += (
                "\nReply with numbers separated by commas.\n"
                "Example: 1,7\n\n"
                "Type *DONE* when finished."
            )

            send_message(phone, menu)

            return jsonify({"status": "ok"})


        # ==========================================
        # 3 — 10 FORMULAS
        # ==========================================

        elif incoming == "3":

            clear_custom_modules(phone)

            conn = get_db()
            c = conn.cursor()

            c.execute("""
                UPDATE users
                SET pending_purchase='formula_10'
                WHERE phone=%s
            """, (phone,))

            conn.commit()
            release_db(conn)

            set_state(phone, "custom_selecting")

            all_modules = (
                DETERGENT_MODULES +
                BEVERAGE_MODULES +
                SPICES_MODULES +
                ADVANCED_MODULES
            )

            menu = (
                "📚 *10 FORMULA PACKAGE*\n\n"
                "Choose exactly *10 formulas*.\n"
                "Price: *$10*\n\n"
            )

            for i, module in enumerate(all_modules, start=1):
                menu += f"{i}. {module.replace('_',' ').title()}\n"

            menu += (
                "\nReply with numbers separated by commas.\n"
                "Example: 1,4,7,9,12,15,18,20,25,30\n\n"
                "Type *DONE* when finished."
            )

            send_message(phone, menu)

            return jsonify({"status": "ok"})


        # ==========================================
        # 4 — ALL FORMULAS
        # ==========================================

        elif incoming == "4":

            conn = get_db()
            c = conn.cursor()

            c.execute("""
                UPDATE users
                SET pending_purchase='formula_all'
                WHERE phone=%s
            """, (phone,))

            conn.commit()
            release_db(conn)

            set_state(phone, "awaiting_payment")

            send_payment_instructions(
                phone,
                "ALL FORMULAS PACKAGE",
                ALL_FORMULAS_PRICE
            )

            return jsonify({"status": "ok"})


        else:

            send_message(
                phone,
                "Please choose:\n\n"
                "1️⃣ Custom — $3 for 1 formula\n"
                "2️⃣ 2 Formulas — $5\n"
                "3️⃣ 10 Formulas — $10\n"
                "4️⃣ All Formulas — $20"
            )

            return jsonify({"status": "ok"})

    # =====================================================
    # CUSTOM PACKAGE SELECTION
    # =====================================================

    elif user["state"] == "custom_selecting":

        if incoming.upper() in ["MENU", "BACK", "HOME"]:

            set_state(phone, STATE_MAIN)

            send_message(
                phone,
                main_menu(get_user(phone))
            )

            return jsonify({"status":"ok"})


        all_modules = (
            DETERGENT_MODULES +
            BEVERAGE_MODULES +
            SPICES_MODULES
        )


        # ==========================================
        # FINISH SELECTION
        # ==========================================

        if incoming.lower() == "done":

            selected = get_custom_modules(phone)

            if not selected:
                send_message(
                    phone,
                    "❌ You haven't selected any formulas yet."
                )
                return jsonify({"status": "ok"})

            purchase_type = get_user(phone).get("pending_purchase")

            count = len(selected)

            # ------------------------------------------
            # VALIDATE PACKAGE SIZE
            # ------------------------------------------

            if purchase_type == "formula_custom":

                if count != 1:
                    send_message(
                        phone,
                        "❌ Custom package allows exactly 1 formula.\n\n"
                        "Please select only 1 formula."
                    )
                    return jsonify({"status": "ok"})

                total = CUSTOM_PRICE_PER_MODULE

            elif purchase_type == "formula_2":

                if count != 2:
                    send_message(
                        phone,
                        f"❌ You selected {count} formulas.\n\n"
                        "This package requires exactly 2 formulas."
                    )
                    return jsonify({"status": "ok"})

                total = TWO_FORMULAS_PRICE

            elif purchase_type == "formula_10":

                if count != 10:
                    send_message(
                        phone,
                        f"❌ You selected {count} formulas.\n\n"
                        "This package requires exactly 10 formulas."
                    )
                    return jsonify({"status": "ok"})

                total = TEN_FORMULAS_PRICE

            else:
                send_message(
                    phone,
                    "❌ Invalid package selection."
                )
                return jsonify({"status": "ok"})

            set_state(phone, "awaiting_payment")

            selected_names = "\n".join(
                f"✔ {m.replace('_',' ').title()}"
                for m in selected
            )

            send_message(
                phone,
                f"""📚 *FORMULA PACKAGE SUMMARY*

        {selected_names}

        ━━━━━━━━━━━━━━━━━━
        📚 Total Formulae: {count}
        💵 Total: ${total:.2f}
        ━━━━━━━━━━━━━━━━━━

        Now complete payment."""
            )

            send_payment_instructions(
                phone,
                "FORMULA PACKAGE",
                total
            )

            return jsonify({"status": "ok"})

    # =====================================================
    # AWAITING PAYMENT
    # =====================================================

    # =====================================================
    # AWAITING PAYMENT
    # PAYNOW ECOCASH FLOW
    # =====================================================

    elif user["state"] == "awaiting_payment":

        if incoming.upper() in ["MENU", "BACK", "HOME"]:

            set_state(phone, STATE_MAIN)

            send_message(
                phone,
                main_menu(get_user(phone))
            )

            return jsonify({"status": "ok"})


        # ------------------------------------------
        # Get pending purchase
        # ------------------------------------------

        user = get_user(phone)

        if not user:

            send_message(
                phone,
                "❌ Your account could not be found. Please type MENU."
            )

            return jsonify({"status": "ok"})


        pending_purchase = user.get("pending_purchase")

        if not pending_purchase:

            send_message(
                phone,
                "❌ No payment is currently pending.\n\n"
                "Type MENU to start again."
            )

            set_state(phone, STATE_MAIN)

            return jsonify({"status": "ok"})


        # ------------------------------------------
        # Determine package and price
        # ------------------------------------------

        package = None
        amount = None
        title = None


        if pending_purchase == "basic":

            package = "basic"
            amount = BASIC_PRICE
            title = "BASIC TRAINING PACKAGE"


        elif pending_purchase == "premium":

            package = "premium"
            amount = PREMIUM_PRICE
            title = "PREMIUM TRAINING PACKAGE"


        elif pending_purchase == "advanced_full":

            package = "advanced"
            amount = ADVANCED_PRICE
            title = "ADVANCED MANUFACTURING PACKAGE"


        elif pending_purchase == "spices_full":

            package = "spices"
            amount = SPICES_PRICE
            title = "SPICES & SEASONINGS PACKAGE"


        elif pending_purchase == "upgrade_basic_to_premium":

            package = "premium"
            amount = 5
            title = "BASIC ➜ PREMIUM"


        elif pending_purchase == "upgrade_basic_to_spices":

            package = "spices"
            amount = 5
            title = "ADD SPICES COURSE"


        elif pending_purchase == "upgrade_basic_to_advanced":

            package = "advanced"
            amount = 10
            title = "BASIC ➜ ADVANCED"


        elif pending_purchase == "upgrade_premium_to_spices":

            package = "spices"
            amount = 5
            title = "ADD SPICES COURSE"


        elif pending_purchase == "upgrade_premium_to_advanced":

            package = "advanced"
            amount = 7
            title = "PREMIUM ➜ ADVANCED"


        else:

            send_message(
                phone,
                "❌ I could not identify the selected package.\n\n"
                "Please type MENU and try again."
            )

            return jsonify({"status": "ok"})


        # ------------------------------------------
        # Student must enter EcoCash number
        # ------------------------------------------

        payment_phone = incoming.strip()

        # Remove spaces and common separators
        payment_phone = (
            payment_phone
            .replace(" ", "")
            .replace("-", "")
        )


        # Basic Zimbabwe mobile validation
        if payment_phone.startswith("+263"):

            if len(payment_phone) != 13:

                send_message(
                    phone,
                    "❌ Invalid EcoCash number.\n\n"
                    "Example:\n"
                    "0771234567\n\n"
                    "Please enter your EcoCash number again."
                )

                return jsonify({"status": "ok"})


        elif payment_phone.startswith("263"):

            if len(payment_phone) != 12:

                send_message(
                    phone,
                    "❌ Invalid EcoCash number.\n\n"
                    "Example:\n"
                    "0771234567\n\n"
                    "Please enter your EcoCash number again."
                )

                return jsonify({"status": "ok"})


        elif payment_phone.startswith("0"):

            if len(payment_phone) != 10:

                send_message(
                    phone,
                    "❌ Invalid EcoCash number.\n\n"
                    "Example:\n"
                    "0771234567\n\n"
                    "Please enter your EcoCash number again."
                )

                return jsonify({"status": "ok"})


        else:

            send_message(
                phone,
                "❌ Invalid EcoCash number.\n\n"
                "Please enter it like:\n"
                "0771234567"
            )

            return jsonify({"status": "ok"})


        # ------------------------------------------
        # Start Paynow payment
        # ------------------------------------------

        send_message(
            phone,
            "⏳ *Starting payment...*\n\n"
            f"Package: *{title}*\n"
            f"Amount: *${amount}*\n"
            f"EcoCash: *{payment_phone}*\n\n"
            "Please wait for the EcoCash payment prompt."
        )


        success, reply, reference = initiate_paynow_mobile_payment(
            student_phone=phone,
            payment_phone=payment_phone,
            package=package,
            amount=amount,
            method="ecocash"
        )


        if not success:

            send_message(
                phone,
                "❌ *PAYMENT COULD NOT BE STARTED*\n\n"
                f"{reply}\n\n"
                "Please try again or type MENU."
            )

            return jsonify({"status": "ok"})


        # ------------------------------------------
        # Payment request successfully sent
        # ------------------------------------------

        set_state(phone, "payment_pending")


        send_message(
            phone,
            "📲 *PAYMENT REQUEST SENT*\n\n"
            f"Package: *{title}*\n"
            f"Amount: *${amount}*\n\n"
            f"EcoCash: *{payment_phone}*\n\n"
            "👉 Check that EcoCash phone now.\n"
            "👉 Enter your EcoCash PIN when prompted.\n\n"
            "⏳ Your package will activate automatically "
            "after Paynow confirms the payment.\n\n"
            "⚠️ Do not send your EcoCash PIN to this WhatsApp number."
        )

        return jsonify({"status": "ok"})

    # =====================================================
    # PAYNOW PAYMENT PENDING
    # =====================================================

    elif user["state"] == "payment_pending":

        if incoming.upper() in ["MENU", "BACK", "HOME"]:

            send_message(
                phone,
                "⏳ Your Paynow payment is still being processed.\n\n"
                "If you have already entered your EcoCash PIN, "
                "please wait for confirmation.\n\n"
                "You do not need to send the EcoCash SMS."
            )

            return jsonify({"status": "ok"})


        send_message(
            phone,
            "⏳ *PAYMENT STILL PROCESSING*\n\n"
            "Please complete the EcoCash payment prompt on your phone.\n\n"
            "Once Paynow confirms the payment, "
            "your package will activate automatically.\n\n"
            "You do not need to forward your EcoCash SMS."
        )

        return jsonify({"status": "ok"})

    elif user["state"] == "marketplace_home":

        if incoming in ["cart", "my cart", "basket"]:
            set_state(phone, "marketplace_cart")
            send_message(phone, build_cart_message(phone))
            return jsonify({"status": "ok"})

        if incoming in MARKETPLACE_CATEGORIES:
            category = MARKETPLACE_CATEGORIES[incoming]
            products = get_products_by_category(category)

            set_state(phone, "marketplace_results")
            send_message(phone, build_product_list_message(phone, products, category))
            return jsonify({"status": "ok"})

        elif incoming in ["search", "find"]:
            set_state(phone, "marketplace_search")
            send_message(
                phone,
                "🔎 *MARKETPLACE SEARCH*\n\n"
                "Type the product you are looking for.\n\n"
                "Example:\n"
                "SLES\n"
                "bottles\n"
                "labels\n"
                "spice\n"
                "mixing bucket"
            )
            return jsonify({"status": "ok"})

        elif incoming in ["sell", "upload", "post product", "sell product"]:
            set_state(phone, "marketplace_sell_category")

            send_message(
                phone,
                "📤 *SELL YOUR PRODUCT ON ARACHIS MARKETPLACE*\n\n"
                "Choose product category:\n\n"
                "1️⃣ Beverages\n"
                "2️⃣ Detergents\n"
                "3️⃣ Spices\n"
                "4️⃣ Advanced Products\n"
                "5️⃣ Packaging\n"
                "6️⃣ Machinery and Tools\n"
                "7️⃣ Branding and Labels\n\n"
                "Reply with category number."
            )
            return jsonify({"status": "ok"})

        elif incoming.startswith("p") and incoming[1:].isdigit():

            temp = get_marketplace_temp(phone)

            if not temp.startswith("featured:"):
                send_message(phone, "Product list expired. Type *MARKET* to refresh.")
                return jsonify({"status": "ok"})

            ids = temp.replace("featured:", "").split(",")
            index = int(incoming[1:]) - 1

            if index < 0 or index >= len(ids):
                send_message(phone, "Invalid featured product.")
                return jsonify({"status": "ok"})

            set_state(phone, "marketplace_product")
            send_marketplace_product_details(phone, int(ids[index]))
            return jsonify({"status": "ok"})

        else:
            send_message(phone, build_marketplace_home(phone))
            return jsonify({"status": "ok"})


    elif user["state"] == "marketplace_search":

        products = search_marketplace_products(incoming)

        set_state(phone, "marketplace_results")

        send_message(
            phone,
            build_product_list_message(phone, products, f"Search Results for: {incoming}")
        )

        return jsonify({"status": "ok"})


    elif user["state"] == "marketplace_results":

        if incoming in ["cart", "my cart", "basket"]:
            set_state(phone, "marketplace_cart")
            send_message(phone, build_cart_message(phone))
            return jsonify({"status": "ok"})

        if incoming in ["search", "find"]:
            set_state(phone, "marketplace_search")
            send_message(phone, "🔎 Type the product you are looking for.")
            return jsonify({"status": "ok"})

        if incoming in ["market", "marketplace", "back"]:
            set_state(phone, "marketplace_home")
            send_message(phone, build_marketplace_home(phone))
            return jsonify({"status": "ok"})

        if not incoming.isdigit():
            send_message(phone, "Reply with product number, or type *MARKET* to go back.")
            return jsonify({"status": "ok"})

        temp = get_marketplace_temp(phone)

        if not temp.startswith("results:"):
            send_message(phone, "Product list expired. Type *MARKET* to refresh.")
            return jsonify({"status": "ok"})

        ids = temp.replace("results:", "").split(",")
        index = int(incoming) - 1

        if index < 0 or index >= len(ids):
            send_message(phone, "Invalid product number.")
            return jsonify({"status": "ok"})

        product_id = int(ids[index])

        set_state(phone, "marketplace_product")
        send_marketplace_product_details(phone, product_id)

        return jsonify({"status": "ok"})

    elif user["state"] == "marketplace_product":

        temp = get_marketplace_temp(phone)

        if incoming in ["market", "marketplace", "back"]:
            set_state(phone, "marketplace_home")
            send_message(phone, build_marketplace_home(phone))
            return jsonify({"status": "ok"})

        if incoming in ["cart", "my cart", "basket"]:
            set_state(phone, "marketplace_cart")
            send_message(phone, build_cart_message(phone))
            return jsonify({"status": "ok"})

        if incoming in ["add", "add to cart"]:

            if not temp.startswith("selected_product:"):
                send_message(phone, "Product not selected. Type *MARKET*.")
                return jsonify({"status": "ok"})

            product_id = int(temp.replace("selected_product:", ""))
            product = get_marketplace_product(product_id)

            if not product:
                send_message(phone, "❌ Product not found.")
                return jsonify({"status": "ok"})

            (
                pid, category, name, description, price, unit,
                seller_name, seller_phone, seller_location,
                image_url, image_media_id, status
            ) = product

            save_marketplace_temp(phone, f"add_quantity:{pid}")

            set_state(phone, "marketplace_quantity")

            send_message(
                phone,
                f"🔢 *QUANTITY REQUIRED*\n\n"
                f"Product: *{name}*\n"
                f"Price: {price} {unit}\n\n"
                "How many do you want to add to cart?\n\n"
                "Example:\n"
                "1\n"
                "5\n"
                "10\n"
                "25\n\n"
                "Reply with quantity number."
            )

            return jsonify({"status": "ok"})

        send_message(
            phone,
            "Reply *ADD* to choose quantity and add this product to cart, *CART* to view cart, or *MARKET* to continue shopping."
        )
        return jsonify({"status": "ok"})

    elif user["state"] == "marketplace_quantity":

        temp = get_marketplace_temp(phone)

        if incoming in ["market", "marketplace", "back"]:
            set_state(phone, "marketplace_home")
            send_message(phone, build_marketplace_home(phone))
            return jsonify({"status": "ok"})

        if incoming in ["cart", "my cart", "basket"]:
            set_state(phone, "marketplace_cart")
            send_message(phone, build_cart_message(phone))
            return jsonify({"status": "ok"})

        if not temp.startswith("add_quantity:"):
            set_state(phone, "marketplace_home")
            send_message(phone, "Product selection expired. Type *MARKET* to start again.")
            return jsonify({"status": "ok"})

        if not incoming.isdigit():
            send_message(
                phone,
                "Please enter quantity as a number.\n\n"
                "Example:\n"
                "10"
            )
            return jsonify({"status": "ok"})

        qty = int(incoming)

        if qty <= 0:
            send_message(phone, "Quantity must be 1 or more.")
            return jsonify({"status": "ok"})

        if qty > 1000:
            send_message(phone, "Quantity is too high. Please enter a smaller quantity.")
            return jsonify({"status": "ok"})

        product_id = int(temp.replace("add_quantity:", ""))
        product = get_marketplace_product(product_id)

        if not product:
            set_state(phone, "marketplace_home")
            send_message(phone, "❌ Product not found. Type *MARKET* to continue.")
            return jsonify({"status": "ok"})

        (
            pid, category, name, description, price, unit,
            seller_name, seller_phone, seller_location,
            image_url, image_media_id, status
        ) = product

        add_product_to_cart(phone, pid, qty)

        set_state(phone, "marketplace_cart")

        send_message(
            phone,
            f"✅ *ADDED TO CART*\n\n"
            f"Product: {name}\n"
            f"Quantity: {qty}\n"
            f"Price: {price} {unit}\n\n"
            + build_cart_message(phone)
        )

        return jsonify({"status": "ok"})

    elif user["state"] == "marketplace_cart":

        if incoming in ["market", "marketplace", "shop", "back"]:
            set_state(phone, "marketplace_home")
            send_message(phone, build_marketplace_home(phone))
            return jsonify({"status": "ok"})

        if incoming in ["cart", "my cart", "basket"]:
            send_message(phone, build_cart_message(phone))
            return jsonify({"status": "ok"})

        if incoming == "clear":
            clear_marketplace_cart(phone)
            send_message(
                phone,
                "🗑 Cart cleared.\n\nType *MARKET* to continue shopping."
            )
            return jsonify({"status": "ok"})

        if incoming.startswith("remove "):
            parts = incoming.split()

            if len(parts) < 2 or not parts[1].isdigit():
                send_message(phone, "Use: *REMOVE 1*")
                return jsonify({"status": "ok"})

            remove_index = int(parts[1]) - 1

            cart = get_marketplace_cart(phone)
            product_ids = list(cart.keys())

            if remove_index < 0 or remove_index >= len(product_ids):
                send_message(phone, "Invalid cart item number.")
                return jsonify({"status": "ok"})

            product_id = product_ids[remove_index]
            remove_product_from_cart(phone, product_id)

            send_message(
                phone,
                "✅ Item removed.\n\n" + build_cart_message(phone)
            )

            return jsonify({"status": "ok"})

        if incoming in ["checkout", "place order", "order"]:

            cart = get_marketplace_cart(phone)

            if not cart:
                send_message(phone, build_cart_message(phone))
                return jsonify({"status": "ok"})

            set_state(phone, "marketplace_checkout_location")

            send_message(
                phone,
                "📍 *DELIVERY / PICKUP LOCATION*\n\n"
                "Please enter your town or pickup location.\n\n"
                "Example:\n"
                "Harare CBD\n"
                "Gweru\n"
                "Bulawayo\n"
                "Mataga\n\n"
                "If you will collect from seller, type *COLLECT*."
            )

            return jsonify({"status": "ok"})

        send_message(
            phone,
            "Reply *CHECKOUT* to place order, *REMOVE 1* to remove item, *CLEAR* to empty cart, or *MARKET* to continue shopping."
        )
        return jsonify({"status": "ok"})

    elif user["state"] == "marketplace_checkout_location":

        delivery_location = incoming.title()

        order_data = build_order_data_from_cart(
            phone=phone,
            delivery=delivery_location,
            note="Order created inside WhatsApp marketplace cart."
        )

        if not order_data.get("items"):
            set_state(phone, "marketplace_home")
            send_message(
                phone,
                "❌ Your cart is empty.\n\nType *MARKET* to continue shopping."
            )
            return jsonify({"status": "ok"})

        ok = send_marketplace_order_to_admin_and_sellers(order_data, phone)

        if ok:
            clear_marketplace_cart(phone)
            set_state(phone, "main")

            send_message(
                phone,
                "✅ *ORDER RECEIVED*\n\n"
                "Your marketplace order has been sent to:\n"
                "✔ Admin\n"
                "✔ Seller(s)\n\n"
                f"📍 Location: {delivery_location}\n\n"
                "The seller will contact you directly to confirm stock, payment and delivery.\n\n"
                "⚠️ Do not pay before confirming stock and seller details."
            )

            send_message(phone, main_menu())
            return jsonify({"status": "ok"})

        send_message(
            phone,
            "❌ Failed to process your order. Please try again."
        )
        return jsonify({"status": "ok"})


    elif user["state"] == "marketplace_sell_category":

        if incoming not in MARKETPLACE_CATEGORIES:
            send_message(phone, "Choose category number from 1 to 7.")
            return jsonify({"status": "ok"})

        category = MARKETPLACE_CATEGORIES[incoming]
        save_marketplace_temp(phone, f"sell|category={category}")

        set_state(phone, "marketplace_sell_name")

        send_message(
            phone,
            f"📂 Category selected: *{category}*\n\n"
            "Enter product name.\n\n"
            "Example:\n"
            "SLES\n"
            "Empty 750ml Bottles\n"
            "Chicken Spice Ingredients\n"
            "Label Printing Service"
        )

        return jsonify({"status": "ok"})


    elif user["state"] == "marketplace_sell_name":

        temp = get_marketplace_temp(phone)
        temp += f"|name={incoming.title()}"
        save_marketplace_temp(phone, temp)

        set_state(phone, "marketplace_sell_description")

        send_message(
            phone,
            "📝 Enter short product description.\n\n"
            "Example:\n"
            "Good quality SLES for dishwash, foam bath and shampoo."
        )

        return jsonify({"status": "ok"})


    elif user["state"] == "marketplace_sell_description":

        temp = get_marketplace_temp(phone)
        temp += f"|description={incoming}"
        save_marketplace_temp(phone, temp)

        set_state(phone, "marketplace_sell_price")

        send_message(
            phone,
            "💵 Enter price.\n\n"
            "Example:\n"
            "$3.50\n"
            "$1 per 30ml\n"
            "Contact seller"
        )

        return jsonify({"status": "ok"})


    elif user["state"] == "marketplace_sell_price":

        temp = get_marketplace_temp(phone)
        temp += f"|price={incoming}"
        save_marketplace_temp(phone, temp)

        set_state(phone, "marketplace_sell_unit")

        send_message(
            phone,
            "📏 Enter unit or size.\n\n"
            "Example:\n"
            "per kg\n"
            "per litre\n"
            "each\n"
            "per 100 labels\n"
            "Leave blank by typing *NONE* if not applicable."
        )

        return jsonify({"status": "ok"})


    elif user["state"] == "marketplace_sell_unit":

        unit = "" if incoming == "none" else incoming

        temp = get_marketplace_temp(phone)
        temp += f"|unit={unit}"
        save_marketplace_temp(phone, temp)

        set_state(phone, "marketplace_sell_seller_name")

        send_message(
            phone,
            "🏭 Enter seller or business name.\n\n"
            "Example:\n"
            "Tariro Chemicals\n"
            "Arachis Student Supplier\n"
            "Kuda Packaging"
        )

        return jsonify({"status": "ok"})


    elif user["state"] == "marketplace_sell_seller_name":

        temp = get_marketplace_temp(phone)
        temp += f"|seller_name={incoming.title()}"
        save_marketplace_temp(phone, temp)

        set_state(phone, "marketplace_sell_location")

        send_message(
            phone,
            "📍 Enter seller location.\n\n"
            "Example:\n"
            "Harare CBD\n"
            "Gweru\n"
            "Bulawayo\n"
            "Online"
        )

        return jsonify({"status": "ok"})


    elif user["state"] == "marketplace_sell_location":

        temp = get_marketplace_temp(phone)
        temp += f"|seller_location={incoming.title()}"
        save_marketplace_temp(phone, temp)

        set_state(phone, "marketplace_sell_photo")

        send_message(
            phone,
            "🖼 *PRODUCT PICTURE*\n\n"
            "Upload a clear product picture if you have one.\n\n"
            "Or type *SKIP* if you do not want to add a picture now.\n\n"
            "⚠️ Product will be reviewed by Admin before appearing in the marketplace."
        )

        return jsonify({"status": "ok"})

    elif user["state"] == "marketplace_after_upload":

        if incoming in ["1", "add", "add another", "another", "next", "next product"]:
            set_state(phone, "marketplace_sell_category")

            send_message(
                phone,
                "📤 *ADD ANOTHER PRODUCT*\n\n"
                "Choose product category:\n\n"
                "1️⃣ Beverages\n"
                "2️⃣ Detergents\n"
                "3️⃣ Spices\n"
                "4️⃣ Advanced Products\n"
                "5️⃣ Packaging\n"
                "6️⃣ Machinery and Tools\n"
                "7️⃣ Branding and Labels\n\n"
                "Reply with category number."
            )

            return jsonify({"status": "ok"})

        elif incoming in ["2", "menu", "main", "done", "finish"]:
            set_state(phone, "main")
            send_main_menu_with_marketplace_placeholder(phone)
            return jsonify({"status": "ok"})

        else:
            send_message(
                phone,
                "Reply:\n"
                "1️⃣ Add another product\n"
                "2️⃣ Go to main menu"
            )
            return jsonify({"status": "ok"})

    elif user["state"] == "business_lessons":

        modules = list(BUSINESS_MODULES.keys())

        if not incoming.isdigit():

            ai_answer = ai_virtual_employee(
                phone,
                incoming
            )

            send_message(phone, ai_answer)

            ai_handled = True

            log_activity(phone, "ai_question", incoming)
            update_metrics(phone, "ai")
            log_activity(phone, "ai_answer", ai_answer[:500])

            return jsonify({"status": "ok"})

        if 1 <= int(incoming) <= len(modules):

            module = modules[int(incoming)-1]
            pdf, label = BUSINESS_MODULES[module]

            record_module_access(phone, module)
            update_metrics(phone, "module")

            send_message(
                phone,
                f"{label}\n\n📱 This lesson is now read inside the Arachis App.\n\nType *MENU* then choose *10 - Download App*.\n\n🤖 AI support is still available here."
            )

            send_audio_series(phone, module)

            send_pdf(
                phone,
                f"https://arachis-whatsapp-bot-2.onrender.com/static/lessons/{pdf}", 
                label
            )

            send_message(phone, "Bvunza chero mubvunzo 🤖")

            conn = get_db()
            c = conn.cursor()
            c.execute(
                "UPDATE users SET active_module=%s WHERE phone=%s",
                (module, phone)
            )
            conn.commit()
            release_db(conn)

            return jsonify({"status": "ok"})

        else:
            send_message(phone, "Invalid choice")
            return jsonify({"status": "ok"})

    elif user["state"] == "photo_details":

        conn = get_db()
        c = conn.cursor()

        c.execute("SELECT item FROM temp_orders WHERE phone=%s", (phone,))
        row = c.fetchone()

        release_db(conn)

        if not row:
            send_message(phone, "❌ Image not found. Send photo again.")
            return jsonify({"status": "ok"})

        image_path = row[0]

        send_message(phone, "🔍 Ndiri kuongorora product yako...")

        student_details = incoming
        
        ai_result = ai_analyze_product(image_path, student_details)
        
        send_message(phone, ai_result)

        log_activity(phone, "ai_photo_analysis", incoming)

        set_state(phone, "ai_chat")

        return jsonify({"status": "ok"})

    elif user["state"] == "offline_intro":

        if incoming.lower() == "yes":

            set_state(phone, "offline_name")

            send_message(
                phone,
                "📝 *PRACTICAL TRAINING REGISTRATION*\n\n"

                "Thank you for choosing Arachis Practical Training.\n\n"

                "💵 Training Fee: *$20*\n"
                "💳 Deposit Required: *$5*\n"
                "💰 Balance: *$15* (pay on or before training day)\n\n"

                "✅ Your seat is only reserved after the $5 deposit has been confirmed.\n\n"

                "Let's begin.\n\n"

                "✍🏽 Please enter your *FULL NAME*."
            )

            return jsonify({"status":"ok"})

    elif user["state"] == "offline_name":

        conn = get_db()
        c = conn.cursor()

        c.execute("""
            INSERT INTO offline_registrations (phone, full_name)
            VALUES (%s, %s)
            ON CONFLICT (phone)
            DO UPDATE SET full_name = EXCLUDED.full_name
        """, (phone, incoming.title()))

        conn.commit()
        release_db(conn)

        set_state(phone, "offline_location")

        send_message(
            phone,
            "📍 Please enter your Town or Area."
        )

        return jsonify({"status":"ok"})

    elif user["state"] == "offline_location":

        conn = get_db()
        c = conn.cursor()

        c.execute("""
            UPDATE offline_registrations
            SET location=%s
            WHERE phone=%s
        """, (incoming.title(), phone))

        conn.commit()

        c.execute("""
            SELECT
                id,
                title,
                city,
                venue,
                event_date,
                fee,
                deposit
            FROM training_events
            WHERE status='Open'
            ORDER BY event_date
        """)

        events = c.fetchall()

        release_db(conn)

        if not events:

            set_state(phone, STATE_MAIN)

            send_message(
                phone,
                "There are currently no open practical training events."
            )

            return jsonify({"status":"ok"})

        menu = "🎓 *SELECT YOUR TRAINING*\n\n"

        for i, event in enumerate(events, start=1):

            menu += (
                f"{i}. {event[1]}\n"
                f"📍 {event[2]}\n"
                f"📅 {event[4]}\n"
                f"💵 ${event[5]} | Deposit ${event[6]}\n\n"
            )

        menu += "Reply with the training number."

        set_state(phone, "offline_event")

        send_message(phone, menu)

        return jsonify({"status":"ok"})

    elif user["state"] == "offline_event":

        conn = get_db()
        c = conn.cursor()

        c.execute("""
            SELECT
                id,
                title
            FROM training_events
            WHERE status='Open'
            ORDER BY event_date
        """)

        events = c.fetchall()

        if not incoming.isdigit():

            release_db(conn)

            send_message(
                phone,
                "Reply with the training number."
            )

            return jsonify({"status":"ok"})

        choice = int(incoming)

        if choice < 1 or choice > len(events):

            release_db(conn)

            send_message(
                phone,
                "Invalid selection."
            )

            return jsonify({"status":"ok"})

        event = events[choice-1]

        c.execute("""
            UPDATE offline_registrations
            SET
                event_id=%s,
                event_title=%s
            WHERE phone=%s
        """, (
            event[0],
            event[1],
            phone
        ))

        conn.commit()
        release_db(conn)

        set_state(phone, "offline_choice")

        send_message(
            phone,
            "🧪 Choose your FREE 10L ingredient package:\n\n"
            "1️⃣ Dishwash\n"
            "2️⃣ Thick Bleach\n"
            "3️⃣ Foam Bath\n"
            "4️⃣ Pine Gel\n\n"
            "Reply with 1, 2, 3 or 4."
        )

        return jsonify({"status":"ok"})

    elif user["state"] == "offline_choice":

        choices = {
            "1": "Dishwash",
            "2": "Thick Bleach",
            "3": "Foam Bath",
            "4": "Pine Gel"
        }

        product = choices.get(incoming)

        if not product:

            send_message(
                phone,
                "Please reply with:\n\n"
                "1️⃣ Dishwash\n"
                "2️⃣ Thick Bleach\n"
                "3️⃣ Foam Bath\n"
                "4️⃣ Pine Gel"
            )

            return jsonify({"status":"ok"})

        conn = get_db()
        c = conn.cursor()

        # Get registration details
        c.execute("""
            SELECT
                event_id,
                event_title,
                full_name,
                location
            FROM offline_registrations
            WHERE phone=%s
        """, (phone,))

        row = c.fetchone()

        if not row:

            release_db(conn)

            send_message(
                phone,
                "Registration not found. Please start again."
            )

            set_state(phone, STATE_MAIN)

            return jsonify({"status":"ok"})

        event_id, event_title, full_name, location = row

        # Generate booking number
        booking_number = generate_booking_number(event_id)

        # Save registration
        c.execute("""
            UPDATE offline_registrations
            SET
                detergent_choice=%s,
                booking_number=%s,
                registration_status='Awaiting Deposit'
            WHERE phone=%s
        """, (
            product,
            booking_number,
            phone
        ))

        conn.commit()

        release_db(conn)

        set_state(phone, "awaiting_offline_deposit")

        # ===============================
        # STUDENT CONFIRMATION
        # ===============================

        send_message(
            phone,
            f"🎉 *REGISTRATION SUCCESSFUL!*\n\n"

            f"🎟 *Booking Number*\n"
            f"{booking_number}\n\n"

            f"👤 {full_name}\n"
            f"📍 {location}\n"
            f"🎓 {event_title}\n"
            f"🎁 FREE Product: {product}\n\n"

            "━━━━━━━━━━━━━━━━━━\n"
            "💵 Training Fee: $20\n"
            "💳 Deposit Required: $5\n"
            "💰 Balance: $15\n"
            "━━━━━━━━━━━━━━━━━━\n\n"

            "✅ Your seat will only be reserved once your $5 deposit has been approved.\n\n"

            "📲 *PAY YOUR DEPOSIT*\n\n"

            "*153*1*1*0773208904*5#\n\n"

            "👤 Recipient: Beloved Nkomo\n\n"

            "After payment, please forward your EcoCash confirmation SMS here."
        )

        # ===============================
        # ADMIN NOTIFICATION
        # ===============================

        send_message(
            ADMIN_NUMBERS[0],
            f"🆕 *NEW TRAINING REGISTRATION*\n\n"

            f"🎟 Booking: {booking_number}\n\n"

            f"👤 {full_name}\n"
            f"📞 {phone}\n"
            f"📍 {location}\n\n"

            f"🎓 {event_title}\n\n"

            f"🎁 FREE Product: {product}\n\n"

            "💳 Status: Awaiting $5 Deposit"
        )

        return jsonify({"status":"ok"})
    # ==========================================
    # AWAITING OFFLINE TRAINING DEPOSIT
    # ==========================================

    elif user["state"] == "awaiting_offline_deposit":

        if incoming.upper() in ["MENU", "BACK", "HOME"]:

            set_state(phone, STATE_MAIN)

            send_message(
                phone,
                main_menu(get_user(phone))
            )

            return jsonify({"status":"ok"})


        conn = get_db()
        c = conn.cursor()

        c.execute("""
            UPDATE offline_registrations
            SET
                payment_proof=%s,
                registration_status='Deposit Submitted'
            WHERE phone=%s
        """, (incoming, phone))

        conn.commit()

        c.execute("""
            SELECT
                booking_number,
                full_name,
                event_title
            FROM offline_registrations
            WHERE phone=%s
        """, (phone,))

        booking, name, event = c.fetchone()

        release_db(conn)

        # Notify Admin

        send_message(
            ADMIN_NUMBERS[0],
            f"💳 *DEPOSIT SUBMITTED*\n\n"

            f"🎟 {booking}\n\n"

            f"👤 {name}\n"

            f"📞 {phone}\n\n"

            f"🎓 {event}\n\n"

            f"Payment Proof:\n\n"

            f"{incoming}\n\n"

            f"Reply:\n"

            f"APPROVE {booking}\n\n"

            f"or\n\n"

            f"REJECT {booking}"
        )

        set_state(phone, STATE_MAIN)

        send_message(
            phone,
            "✅ Thank you.\n\n"

            "Your deposit has been submitted for verification.\n\n"

            "You'll receive confirmation once it has been approved."
        )

        return jsonify({"status":"ok"})

    elif user["state"] == "calc_menu":

        if incoming == "1":
            set_state(phone, "calc_detailed_units")

            # initialize temp storage
            conn = get_db()
            c = conn.cursor()
            c.execute("""
                INSERT INTO temp_orders (phone, item, quantity)
                VALUES (%s, %s, %s)
                ON CONFLICT (phone)
                DO UPDATE SET item = '', quantity = 0
            """, (phone, "", 0))
            conn.commit()
            release_db(conn)

            send_message(phone, "Enter total units produced/ Wagadzira zvingani (e.g. 40):")
            return jsonify({"status": "ok"})

        elif incoming == "2":
            set_state(phone, "calc_quick_raw")

            send_message(phone, "Enter total raw material cost/ Maingedients acho Wamatenga Marii:")
            return jsonify({"status": "ok"})

    elif user["state"] == "calc_detailed_units":

        units = float(incoming)

        conn = get_db()
        c = conn.cursor()
        c.execute("""
            UPDATE temp_orders SET quantity=%s WHERE phone=%s
        """, (units, phone))
        conn.commit()
        release_db(conn)

        set_state(phone, "calc_detailed_raw")

        send_message(phone, "Enter total raw material cost/ Maingredients Wamatenga Marii:")
        return jsonify({"status": "ok"})

    elif user["state"] == "calc_detailed_raw":

        raw_cost = float(incoming)

        conn = get_db()
        c = conn.cursor()
        c.execute("""
            UPDATE temp_orders SET item=%s WHERE phone=%s
        """, (str(raw_cost), phone))
        conn.commit()
        release_db(conn)

        set_state(phone, "calc_detailed_packaging")

        send_message(phone, "Enter packaging cost per unit/ Zvigubhu Zvekuisira Zvaita Mari Chimwe Chete:")
        return jsonify({"status": "ok"})

    elif user["state"] == "calc_detailed_packaging":

        packaging = float(incoming)

        conn = get_db()
        c = conn.cursor()

        c.execute("SELECT item, quantity FROM temp_orders WHERE phone=%s", (phone,))
        row = c.fetchone()

        raw_cost = float(row[0])
        units = float(row[1])

        packaging_total = packaging * units
        total_cost = raw_cost + packaging_total
        cost_per_unit = total_cost / units

        # store temp values
        c.execute("""
            UPDATE temp_orders SET item=%s WHERE phone=%s
        """, (f"{raw_cost}|{packaging}|{units}", phone))

        conn.commit()
        release_db(conn)

        set_state(phone, "calc_detailed_price")

        send_message(phone, "Enter selling price per unit/ Uchatengesa chigubhu Chimwe chete Marii:")
        return jsonify({"status": "ok"})

    elif user["state"] == "calc_detailed_price":

        selling_price = float(incoming)

        conn = get_db()
        c = conn.cursor()

        c.execute("SELECT item FROM temp_orders WHERE phone=%s", (phone,))
        row = c.fetchone()

        raw_cost, packaging, units = map(float, row[0].split("|"))

        packaging_total = packaging * units
        total_cost = raw_cost + packaging_total
        cost_per_unit = total_cost / units
        revenue = selling_price * units
        profit = revenue - total_cost
        profit_per_unit = selling_price - cost_per_unit

        release_db(conn)

        send_message(
            phone,
            f"📊 *PRODUCTION SUMMARY*\n\n"
            f"🧾 Raw Materials: ${raw_cost:.2f}\n"
            f"📦 Packaging: ${packaging_total:.2f}\n"
            f"💵 Total Cost: ${total_cost:.2f}\n\n"
            f"📦 Units: {units}\n"
            f"💲 Cost per Unit: ${cost_per_unit:.2f}\n\n"
            f"💰 Selling Price: ${selling_price:.2f}\n"
            f"📈 Revenue: ${revenue:.2f}\n\n"
            f"🔥 Profit: ${profit:.2f}\n"
            f"📊 Profit per Unit: ${profit_per_unit:.2f}"
        )

        set_state(phone, "main")
        return jsonify({"status": "ok"})

    elif user["state"] == "calc_quick_raw":

        raw_cost = float(incoming)

        conn = get_db()
        c = conn.cursor()
        c.execute("""
            INSERT INTO temp_orders (phone, item)
            VALUES (%s, %s)
            ON CONFLICT (phone)
            DO UPDATE SET item = %s
        """, (phone, str(raw_cost), str(raw_cost)))
        conn.commit()
        release_db(conn)

        set_state(phone, "calc_quick_units")

        send_message(phone, "Enter number of units/ Wapeka Zvigubhu Zvingani:")
        return jsonify({"status": "ok"})

    elif user["state"] == "calc_quick_units":

        units = float(incoming)

        conn = get_db()
        c = conn.cursor()
        c.execute("""
            UPDATE temp_orders SET quantity=%s WHERE phone=%s
        """, (units, phone))
        conn.commit()
        release_db(conn)

        set_state(phone, "calc_quick_packaging")

        send_message(phone, "Enter packaging cost per unit/ Chigubhu Chekuisira Chinoita Marii Chimwe Chete:")
        return jsonify({"status": "ok"})

    elif user["state"] == "calc_quick_packaging":

        packaging = float(incoming)

        conn = get_db()
        c = conn.cursor()

        c.execute("SELECT item, quantity FROM temp_orders WHERE phone=%s", (phone,))
        row = c.fetchone()

        raw_cost = float(row[0])
        units = float(row[1])

        c.execute("""
            UPDATE temp_orders SET item=%s WHERE phone=%s
        """, (f"{raw_cost}|{packaging}|{units}", phone))

        conn.commit()
        release_db(conn)

        set_state(phone, "calc_quick_price")

        send_message(phone, "Enter selling price per unit/ Uchatengesa Marii Chigubhu Chimwe Chete:")
        return jsonify({"status": "ok"})

    elif user["state"] == "calc_quick_price":

        selling_price = float(incoming)

        conn = get_db()
        c = conn.cursor()

        c.execute("SELECT item FROM temp_orders WHERE phone=%s", (phone,))
        row = c.fetchone()

        raw_cost, packaging, units = map(float, row[0].split("|"))

        packaging_total = packaging * units
        total_cost = raw_cost + packaging_total
        cost_per_unit = total_cost / units
        revenue = selling_price * units
        profit = revenue - total_cost
        profit_per_unit = selling_price - cost_per_unit

        release_db(conn)
        
        send_message(
            phone,
            f"📊 *QUICK RESULTS*\n\n"
            f"💵 Total Cost: ${total_cost:.2f}\n"
            f"💲 Cost per Unit: ${cost_per_unit:.2f}\n\n"
            f"📈 Revenue: ${revenue:.2f}\n\n"
            f"🔥 Profit: ${profit:.2f}\n"
            f"📊 Profit per Unit: ${profit_per_unit:.2f}"
        )

        set_state(phone, "main")
        return jsonify({"status": "ok"})
        
    # =========================
    # PAID USER AI TRAINER
    # =========================

    if user["is_paid"] and not ai_handled:

    # -----------------------------------------
    # DAILY AI LIMIT
    # -----------------------------------------

        package = user.get("package", "basic")

        limit = 5

        if package == "premium":
            limit = 8

        elif package == "advanced":
            limit = 50

        elif package == "spices":
            limit = 5

        today_count = ai_questions_today(phone)

        if today_count >= limit:

            send_message(
                phone,
                f"⛔ Wapedza AI limit yako ye nhasi ({limit}).\n\n"
                "Unogona kuenderera mberi mangwana."
            )

            return jsonify({"status": "ok"})


    # -----------------------------------------
    # AI VIRTUAL EMPLOYEE
    # -----------------------------------------
    #
        # IMPORTANT:
        # Do NOT require the student to have opened
        # a module before asking the AI a question.
        #
        # The AI should be able to handle:
        # - manufacturing questions
        # - ingredient questions
        # - business questions
        # - supplier questions
        # - practical training questions
        # - costing/profit questions
        # - general Arachis questions
        # -----------------------------------------

        ai_answer = ai_virtual_employee(
            phone,
            incoming
        )


    # -----------------------------------------
    # LOG AI ACTIVITY
    # -----------------------------------------

        log_activity(
            phone,
            "ai_question",
            incoming
        )

        update_metrics(
            phone,
            "ai"
        )

        log_activity(
            phone,
            "ai_answer",
            ai_answer[:500]
        )


    # -----------------------------------------
    # SEND AI RESPONSE
    # -----------------------------------------

        send_message(
            phone,
            ai_answer
        )

        return jsonify({"status": "ok"})


# =========================
# FINAL WEBHOOK FALLBACK
# =========================

    return jsonify({"status": "ok"})

# =========================
# ADMIN WEB DASHBOARD
# =========================
@app.route("/admin", methods=["GET", "POST"])
@requires_auth
def admin_dashboard():

    if request.method == "POST":

        form_action = request.form.get("form_action", "").strip()

        # =========================
        # ADMIN ADD MARKETPLACE PRODUCT
        # =========================
        if form_action == "add_marketplace_product":

            category = request.form.get("category", "").strip()
            name = request.form.get("name", "").strip()
            description = request.form.get("description", "").strip()
            price = request.form.get("price", "").strip()
            unit = request.form.get("unit", "").strip()
            seller_name = request.form.get("seller_name", "").strip()
            seller_phone = request.form.get("seller_phone", "").strip()
            seller_location = request.form.get("seller_location", "").strip()
            image_url = request.form.get("image_url", "").strip()

            image_file = request.files.get("marketplace_image")

            if not category or not name:
                return "Category and product name are required. Go back and complete the form."

            if not price:
                price = "Contact seller"

            if not seller_name:
                seller_name = "Arachis Marketplace"

            if not seller_phone:
                seller_phone = ADMIN_NUMBERS[0]

            seller_phone = normalize_phone(seller_phone)

            if not seller_location:
                seller_location = "Zimbabwe"

            # Optional image upload
            if image_file and image_file.filename and allowed_image_file(image_file.filename):
                os.makedirs(app.config["MARKETPLACE_FOLDER"], exist_ok=True)

                filename = secure_filename(image_file.filename)
                filename = f"marketplace_{int(time.time())}_{filename}"

                filepath = os.path.join(app.config["MARKETPLACE_FOLDER"], filename)
                image_file.save(filepath)

                base_url = request.host_url.rstrip("/")
                image_url = f"{base_url}/static/marketplace/{filename}"

            conn = get_db()
            c = conn.cursor()

            c.execute("""
                INSERT INTO marketplace_products (
                    category, name, description, price, unit,
                    seller_name, seller_phone, seller_location,
                    image_url, image_media_id, status, created_by
                )
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,NULL,'active','admin_dashboard')
            """, (
                category,
                name,
                description,
                price,
                unit,
                seller_name,
                seller_phone,
                seller_location,
                image_url
            ))

            conn.commit()
            release_db(conn)

            return redirect(url_for("admin_dashboard"))

        # =========================
        # EXISTING PDF/APK UPLOAD LOGIC
        # =========================
        file = request.files.get("file")

        if file and allowed_file(file.filename):

            filename = secure_filename(file.filename)
            ext = filename.rsplit(".", 1)[1].lower()

            if ext == "apk":
                os.makedirs(app.config["APK_FOLDER"], exist_ok=True)

                filepath = os.path.join(app.config["APK_FOLDER"], APP_APK_FILENAME)
                file.save(filepath)

                return redirect(url_for("admin_dashboard"))

            os.makedirs(app.config["UPLOAD_FOLDER"], exist_ok=True)

            filepath = os.path.join(app.config["UPLOAD_FOLDER"], filename)
            file.save(filepath)

            module_name = filename.replace(".pdf", "")
            save_pdf_to_db(module_name, filename)

            return redirect(url_for("admin_dashboard"))

    stats = get_dashboard_stats()
    
    # =========================================================
    # 📊 ENHANCED DASHBOARD METRICS
    # =========================================================
    conn = get_db()
    c = conn.cursor()

    # ============================================================
    # LIVE TRAINING DATA
    # ============================================================

    c.execute("""
        SELECT
            id,
            title,
            description,
            scheduled_at,
            video_url,
            thumbnail_url,
            language,
            status,
            duration_minutes,
            created_at
        FROM live_training_classes
        ORDER BY
            CASE
                WHEN scheduled_at >= CURRENT_TIMESTAMP THEN 0
                ELSE 1
            END,
            scheduled_at ASC NULLS LAST,
            created_at DESC
        LIMIT 100
    """)

    live_training_classes = c.fetchall()

    # -------------------------
    # APP METRICS
    # -------------------------

    c.execute("""
        SELECT COUNT(*)
        FROM app_installs
    """)
    total_app_devices = c.fetchone()[0] or 0

    c.execute("""
        SELECT COUNT(*)
        FROM app_installs
        WHERE last_opened_at::date = CURRENT_DATE
    """)
    app_active_today = c.fetchone()[0] or 0

    c.execute("""
        SELECT COUNT(*)
        FROM app_installs
        WHERE last_opened_at >= CURRENT_TIMESTAMP - INTERVAL '7 DAYS'
    """)
    app_active_week = c.fetchone()[0] or 0

    c.execute("""
        SELECT COUNT(*)
        FROM app_installs
        WHERE last_opened_at >= CURRENT_TIMESTAMP - INTERVAL '30 DAYS'
    """)
    app_active_month = c.fetchone()[0] or 0

    c.execute("""
        SELECT COALESCE(SUM(open_count), 0)
        FROM app_installs
    """)
    total_app_opens = c.fetchone()[0] or 0

    c.execute("""
        SELECT COALESCE(AVG(open_count), 0)
        FROM app_installs
    """)
    average_app_opens = round(float(c.fetchone()[0] or 0), 1)

    # -------------------------
    # TRAINING METRICS
    # -------------------------

    c.execute("""
        SELECT COUNT(*)
        FROM activity_log
        WHERE action = 'open_module'
    """)
    total_module_opens = c.fetchone()[0] or 0

    c.execute("""
        SELECT COUNT(*)
        FROM activity_log
        WHERE action = 'open_module'
        AND created_at::date = CURRENT_DATE
    """)
    module_opens_today = c.fetchone()[0] or 0

    c.execute("""
        SELECT details, COUNT(*) AS opens
        FROM activity_log
        WHERE action = 'open_module'
        GROUP BY details
        ORDER BY opens DESC
        LIMIT 10
    """)
    popular_modules = c.fetchall()

    # ============================================================
    # ANDROID LESSON ANALYTICS
    # ============================================================

    c.execute("""
        SELECT COUNT(*)
        FROM lesson_open_events
    """)
    android_lesson_opens = c.fetchone()[0] or 0

    c.execute("""
        SELECT COUNT(DISTINCT phone)
        FROM lesson_open_events
        WHERE phone IS NOT NULL
          AND phone <> ''
    """)
    android_students_opening_lessons = c.fetchone()[0] or 0

    c.execute("""
        SELECT COUNT(*)
        FROM lesson_open_events
        WHERE opened_at::date = CURRENT_DATE
    """)
    android_lesson_opens_today = c.fetchone()[0] or 0

    c.execute("""
        SELECT
            lesson_id,
            COALESCE(MAX(lesson_name), lesson_id) AS lesson_name,
            COUNT(*) AS opens
        FROM lesson_open_events
        GROUP BY lesson_id
        ORDER BY opens DESC
        LIMIT 20
    """)
    android_popular_lessons = c.fetchall()

    c.execute("""
        SELECT
            language,
            COUNT(*) AS opens
        FROM lesson_open_events
        GROUP BY language
        ORDER BY opens DESC
    """)
    android_language_usage = c.fetchall()

    c.execute("""
        SELECT
            phone,
            MAX(opened_at) AS last_lesson_opened
        FROM lesson_open_events
        WHERE phone IS NOT NULL
          AND phone <> ''
        GROUP BY phone
        ORDER BY last_lesson_opened DESC
        LIMIT 50
    """)
    recent_lesson_students = c.fetchall()

    # ============================================================
    # ANDROID LESSON OPEN DETAILS
    # ============================================================

    c.execute("""
        SELECT
            phone,
            lesson_id,
            lesson_name,
            category,
            language,
            device_model,
            app_version,
            opened_at
        FROM lesson_open_events
        ORDER BY opened_at DESC
        LIMIT 100
    """)

    android_lesson_open_details = c.fetchall()

    # -------------------------
    # STUDENT ENGAGEMENT
    # -------------------------

    c.execute("""
        SELECT COUNT(*)
        FROM student_metrics
        WHERE modules_opened > 0
    """)
    students_with_module_activity = c.fetchone()[0] or 0

    c.execute("""
        SELECT COUNT(*)
        FROM student_metrics
        WHERE modules_opened = 0
    """)
    students_without_module_activity = c.fetchone()[0] or 0

    c.execute("""
        SELECT phone, total_messages, ai_questions, modules_opened, last_active
        FROM student_metrics
        ORDER BY (
            COALESCE(total_messages, 0)
            + COALESCE(ai_questions, 0) * 2
            + COALESCE(modules_opened, 0) * 3
        ) DESC,
        last_active DESC
        LIMIT 50
    """)
    most_active_students = c.fetchall()

    # -------------------------
    # PAYMENT / APP CONVERSION
    # -------------------------

    c.execute("""
        SELECT COUNT(*)
        FROM users
        WHERE is_paid = 1
    """)
    paid_students = c.fetchone()[0] or 0

    c.execute("""
        SELECT COUNT(DISTINCT u.phone)
        FROM users u
        INNER JOIN app_installs a
            ON a.phone = u.phone
        WHERE u.is_paid = 1
    """)
    paid_with_app = c.fetchone()[0] or 0

    c.execute("""
        SELECT COUNT(DISTINCT u.phone)
        FROM users u
        INNER JOIN app_installs a
            ON a.phone = u.phone
        WHERE u.is_paid = 0
    """)
    unpaid_with_app = c.fetchone()[0] or 0

    c.execute("""
        SELECT COUNT(DISTINCT u.phone)
        FROM users u
        LEFT JOIN app_installs a
            ON a.phone = u.phone
        WHERE u.is_paid = 1
        AND a.phone IS NULL
    """)
    paid_without_app = c.fetchone()[0] or 0

    c.execute("""
        SELECT COUNT(DISTINCT u.phone)
        FROM users u
        INNER JOIN app_installs a
            ON a.phone = u.phone
        WHERE u.is_paid = 1
        AND (
            a.last_opened_at IS NULL
            OR a.last_opened_at < CURRENT_TIMESTAMP - INTERVAL '7 DAYS'
        )
    """)
    paid_inactive_7_days = c.fetchone()[0] or 0

    # -------------------------
    # RECENT APP USERS
    # -------------------------

    c.execute("""
        SELECT
            device_id,
            phone,
            app_version,
            device_model,
            last_opened_at,
            open_count
        FROM app_installs
        ORDER BY last_opened_at DESC NULLS LAST
        
    """)
    recent_installs = c.fetchall()

    release_db(conn)

    conn = get_db()
    c = conn.cursor()

    c.execute("""
        SELECT phone, action, details, created_at
        FROM activity_log
        ORDER BY created_at DESC
        LIMIT 100
    """)

    activities = c.fetchall()

    c.execute("SELECT phone, is_paid, payment_status FROM users")
    users = c.fetchall()
    # ===== OFFLINE REGISTRATIONS =====
    c.execute("""
        SELECT phone, full_name, location, detergent_choice, created_at
        FROM offline_registrations
        ORDER BY created_at DESC
    """)
    offline_regs = c.fetchall()
    
    c.execute("""
    SELECT details, COUNT(*)
    FROM activity_log
    WHERE action='open_module'
    GROUP BY details
    ORDER BY COUNT(*) DESC
    """)
    popular_modules = c.fetchall()

    c.execute("""
    SELECT phone, COUNT(*)
    FROM activity_log
    WHERE action='blocked_access'
    GROUP BY phone
    ORDER BY COUNT(*) DESC
    LIMIT 20
    """)

    blocked_users = c.fetchall()

    c.execute("""
    SELECT phone, followup_stage, last_followup
    FROM users
    WHERE is_paid = 0
    AND followup_stage > 0
    ORDER BY last_followup DESC
    """)

    followups = c.fetchall()
    c.execute("""
    SELECT COUNT(*)
    FROM users
    WHERE last_followup::date = CURRENT_DATE
    """)

    followups_today = c.fetchone()[0]
    
    c.execute("""
    SELECT phone, total_messages, ai_questions, modules_opened, last_active
    FROM student_metrics
    ORDER BY last_active DESC
    LIMIT 50
    """)
    students = c.fetchall()
    
    c.execute("""
        SELECT id, category, name, price, unit, seller_name, seller_phone,
               seller_location, status, created_at
        FROM marketplace_products
        ORDER BY created_at DESC
        LIMIT 100
    """)
    marketplace_products = c.fetchall()


    release_db(conn)
    
    html = "<h2>Arachis Admin Dashboard</h2>"

    # =========================================================
    # 📊 DASHBOARD
    # =========================================================

    html = "<h2>📊 Arachis Admin Dashboard</h2>"

    # =========================================================
    # SYSTEM OVERVIEW
    # =========================================================

    html += f"""
    <h3>👥 System Overview</h3>

    <table border="1" cellpadding="8" cellspacing="0">
        <tr>
            <th>Metric</th>
            <th>Value</th>
        </tr>

        <tr>
            <td>WhatsApp Users</td>
            <td><b>{stats['total_users']}</b></td>
        </tr>

        <tr>
            <td>Paid Students</td>
            <td><b>{paid_students}</b></td>
        </tr>

        <tr>
            <td>Total Android Devices</td>
            <td><b>{total_app_devices}</b></td>
        </tr>

        <tr>
            <td>Total App Opens</td>
            <td><b>{total_app_opens}</b></td>
        </tr>

        <tr>
            <td>Total Lesson Opens</td>
            <td><b>{total_module_opens}</b></td>
        </tr>

        <tr>
            <td>AI Questions</td>
            <td><b>{stats['ai_questions']}</b></td>
        </tr>

        <tr>
            <td>Blocked Access Attempts</td>
            <td><b>{stats['blocked_attempts']}</b></td>
        </tr>
    </table>

    <hr>
    """

    # =========================================================
    # APP ENGAGEMENT
    # =========================================================

    html += f"""
    <h3>📱 Android App Engagement</h3>

    <table border="1" cellpadding="8" cellspacing="0">
        <tr>
            <th>Metric</th>
            <th>Value</th>
        </tr>

        <tr>
            <td>Total Devices</td>
            <td><b>{total_app_devices}</b></td>
        </tr>

        <tr>
            <td>Active Today</td>
            <td><b>{app_active_today}</b></td>
        </tr>

        <tr>
            <td>Active This Week</td>
            <td><b>{app_active_week}</b></td>
        </tr>

        <tr>
            <td>Active This Month</td>
            <td><b>{app_active_month}</b></td>
        </tr>

        <tr>
            <td>Total App Opens</td>
            <td><b>{total_app_opens}</b></td>
        </tr>

        <tr>
            <td>Average Opens / Device</td>
            <td><b>{average_app_opens}</b></td>
        </tr>
    </table>

    <hr>
    """
    # ============================================================
    # ANDROID LESSON ANALYTICS
    # ============================================================

    html += f"""
    <hr>

    <h3>📚 Android Lesson Analytics</h3>

    <table border="1" cellpadding="8" cellspacing="0">

        <tr>
            <th>Metric</th>
            <th>Value</th>
        </tr>

        <tr>
            <td>Total Android Lesson Opens</td>
            <td><b>{android_lesson_opens}</b></td>
        </tr>

        <tr>
            <td>Lesson Opens Today</td>
            <td><b>{android_lesson_opens_today}</b></td>
        </tr>

        <tr>
            <td>Students Opening Lessons</td>
            <td><b>{android_students_opening_lessons}</b></td>
        </tr>

    </table>

    <h4>🔥 Most Opened Android Lessons</h4>
    """

    if android_popular_lessons:

        html += """
        <table border="1" cellpadding="6" cellspacing="0">

            <tr>
                <th>Lesson</th>
                <th>Opens</th>
            </tr>
        """

        for lesson in android_popular_lessons:

            html += f"""
            <tr>
                <td>{lesson[1]}</td>
                <td><b>{lesson[2]}</b></td>
            </tr>
            """

        html += "</table>"

    else:

        html += "<p>No Android lesson opens recorded yet.</p>"


    html += """
    <h4>🌍 Language Usage</h4>
    """

    if android_language_usage:

        html += """
        <table border="1" cellpadding="6" cellspacing="0">

            <tr>
                <th>Language</th>
                <th>Lesson Opens</th>
            </tr>
        """

        for language_row in android_language_usage:

            language_name = (
                "Shona"
                if language_row[0] == "sn"
                else "English"
                if language_row[0] == "en"
                else language_row[0]
            )

            html += f"""
            <tr>
                <td>{language_name}</td>
                <td><b>{language_row[1]}</b></td>
            </tr>
            """

        html += "</table>"

    else:

        html += "<p>No language usage recorded yet.</p>"

    html += "<hr>"

    # ============================================================
    # 📚 LESSON OPEN HISTORY
    # ============================================================

    html += """
    <hr>

    <h3>📚 Android Lesson Open History</h3>

    <p>
    This shows exactly which lessons students opened from the Android app.
    </p>
    """

    if android_lesson_open_details:

        html += """
        <table border="1" cellpadding="6" cellspacing="0">

            <tr>
                <th>Student</th>
                <th>Lesson</th>
                <th>Lesson ID</th>
                <th>Category</th>
                <th>Language</th>
                <th>Device</th>
                <th>App Version</th>
                <th>Opened At</th>
            </tr>
        """

        for row in android_lesson_open_details:

            (
                phone,
                lesson_id,
                lesson_name,
                category,
                language,
                device_model,
                app_version,
                opened_at
            ) = row

            if opened_at:
                try:
                    opened_display = opened_at.astimezone(
                        ZIMBABWE_TZ
                    ).strftime("%Y-%m-%d %H:%M")
                except Exception:
                    opened_display = str(opened_at)
            else:
                opened_display = ""

            language_display = (
                "Shona"
                if language == "sn"
                else "English"
            )

            html += f"""
            <tr>

                <td>{phone or "Unknown"}</td>

                <td>
                    <b>{lesson_name or lesson_id or "Unknown lesson"}</b>
                </td>

                <td>{lesson_id or ""}</td>

                <td>{category or ""}</td>

                <td>{language_display}</td>

                <td>{device_model or ""}</td>

                <td>{app_version or ""}</td>

                <td>{opened_display}</td>

            </tr>
            """

        html += "</table>"

    else:

        html += """
        <p>No Android lesson opens recorded yet.</p>
        """

    html += "<hr>"

    # ============================================================
    # 🎥 LIVE TRAINING / ONLINE CLASSROOM
    # ============================================================

    html += """
    <hr>

    <h3>🎥 ProSkill Video Learning Library</h3>

    <p>
    Add and publish on-demand training videos. Published videos remain
    visible in the student catalogue. Each video costs US$5 and successful
    payment gives the student lifetime access. Date/time is optional metadata.
    </p>

    <form method="POST" action="/admin/live-training/add">

        <label><b>Video Title</b></label><br>
        <input
            type="text"
            name="title"
            required
            placeholder="Example: Premium Dishwash Manufacturing"
            style="width:400px;"
        >

        <br><br>

        <label><b>Description</b></label><br>
        <textarea
            name="description"
            rows="4"
            cols="60"
            placeholder="What will students learn?"
        ></textarea>

        <br><br>

        <label><b>Optional Date and Time (not required for playback)</b></label><br>
        <input
            type="datetime-local"
            name="scheduled_at"
        >

        <br><br>

        <label><b>Backblaze Video File Key</b></label><br>

        <input
            type="text"
            name="video_url"
            placeholder="Example: videos/Dishwash.mp4"
            style="width:500px;"
        >

        <br>

        <small>
            Enter the exact video filename/path inside the
            arachis-training Backblaze bucket.
        </small>

        <br><br>

        <label><b>Thumbnail URL</b></label><br>
        <input
            type="url"
            name="thumbnail_url"
            placeholder="https://..."
            style="width:500px;"
        >

        <br><br>

        <label><b>Language</b></label><br>

        <select name="language">
            <option value="en">English</option>
            <option value="sn">Shona</option>
        </select>

        <br><br>

        <button type="submit">
            ➕ Add Video to Library
        </button>

    </form>

    <hr>

    <h4>📚 Library Videos</h4>
    """

    if live_training_classes:

        html += """
        <table border="1" cellpadding="6" cellspacing="0">

            <tr>
                <th>ID</th>
                <th>Title</th>
                <th>Optional Date</th>
                <th>Language</th>
                <th>Status</th>
                <th>Video</th>
                <th>Actions</th>
            </tr>
        """

        for live_class in live_training_classes:

            (
                class_id,
                title,
                description,
                scheduled_at,
                video_url,
                thumbnail_url,
                language,
                status,
                duration_minutes,
                created_at
            ) = live_class

            scheduled_display = (
                scheduled_at.strftime("%Y-%m-%d %H:%M")
                if scheduled_at
                else "Not scheduled"
            )

            if video_url:
                video_display = (
                    "<a href='"
                    + str(video_url)
                    + "' target='_blank'>Open Video</a>"
                )
            else:
                video_display = "No video"

            html += f"""
            <tr>

                <td>{class_id}</td>

                <td>
                    <b>{title}</b><br>
                    {description or ""}
                </td>

                <td>{scheduled_display}</td>

                <td>{language}</td>

                <td>
                    <b>{status}</b>
                </td>

                <td>
                    {video_display}
                </td>

                <td>

                    <a href="/admin/live-training/status/{class_id}/published">
                        Publish
                    </a>

                    |

                    <a href="/admin/live-training/status/{class_id}/draft">
                        Draft
                    </a>

                    |

                    <a href="/admin/live-training/status/{class_id}/archived">
                        Archive
                    </a>

                    |

                    <a
                        href="/admin/live-training/delete/{class_id}"
                        style="color:red;"
                        onclick="return confirm('Delete this Live Training session?');"
                    >
                        Delete
                    </a>

                </td>

            </tr>
            """

        html += "</table>"

    else:

        html += """
        <p>
            No Live Training sessions created yet.
        </p>
        """

    html += "<hr>"

    # =========================================================
    # TRAINING ENGAGEMENT
    # =========================================================

    html += f"""
    <h3>🎓 Training Engagement</h3>

    <table border="1" cellpadding="8" cellspacing="0">
        <tr>
            <th>Metric</th>
            <th>Value</th>
        </tr>

        <tr>
            <td>Total Lesson Opens</td>
            <td><b>{total_module_opens}</b></td>
        </tr>

        <tr>
            <td>Lesson Opens Today</td>
            <td><b>{module_opens_today}</b></td>
        </tr>

        <tr>
            <td>Students With Lesson Activity</td>
            <td><b>{students_with_module_activity}</b></td>
        </tr>

        <tr>
            <td>Students With No Lesson Activity</td>
            <td><b>{students_without_module_activity}</b></td>
        </tr>
    </table>

    <h4>🔥 Most Popular Lessons</h4>
    """

    if popular_modules:
        html += """
        <table border="1" cellpadding="6" cellspacing="0">
            <tr>
                <th>Rank</th>
                <th>Lesson</th>
                <th>Opens</th>
            </tr>
        """

        for i, module in enumerate(popular_modules, start=1):
            html += f"""
            <tr>
                <td>{i}</td>
                <td>{module[0]}</td>
                <td><b>{module[1]}</b></td>
            </tr>
            """

        html += "</table>"
    else:
        html += "<p>No lesson activity yet.</p>"

    html += "<hr>"

    # =========================================================
    # CONVERSION
    # =========================================================

    html += f"""
    <h3>💰 Student → App Conversion</h3>

    <table border="1" cellpadding="8" cellspacing="0">
        <tr>
            <th>Group</th>
            <th>Students</th>
        </tr>

        <tr>
            <td>Paid + Using App</td>
            <td><b>{paid_with_app}</b></td>
        </tr>

        <tr>
            <td>Paid + No App</td>
            <td><b>{paid_without_app}</b></td>
        </tr>

        <tr>
            <td>Unpaid + Using App</td>
            <td><b>{unpaid_with_app}</b></td>
        </tr>

        <tr>
            <td>Paid But Inactive 7+ Days</td>
            <td><b>{paid_inactive_7_days}</b></td>
        </tr>
    </table>

    <hr>
    """

    # =========================================================
    # STUDENT INTELLIGENCE
    # =========================================================

    html += """
    <h3>🧠 Most Active Students</h3>
    """

    if most_active_students:
        html += """
        <table border="1" cellpadding="6" cellspacing="0">
            <tr>
                <th>Phone</th>
                <th>Messages</th>
                <th>AI Questions</th>
                <th>Modules</th>
                <th>Last Active</th>
            </tr>
        """

        for s in most_active_students:
            html += f"""
            <tr>
                <td>{s[0]}</td>
                <td>{s[1]}</td>
                <td>{s[2]}</td>
                <td>{s[3]}</td>
                <td>{s[4]}</td>
            </tr>
            """

        html += "</table>"
    else:
        html += "<p>No student activity yet.</p>"

    html += "<hr>"
    
    # =========================================================
    # RECENT APP ACTIVITY
    # =========================================================

    html += """
    <h3>📲 Recent Android App Activity</h3>
    """

    if not recent_installs:
        html += "<p>No app activity tracked yet.</p>"
    else:
        html += """
        <table border="1" cellpadding="6" cellspacing="0">
            <tr>
                <th>Device</th>
                <th>Phone</th>
                <th>Version</th>
                <th>Model</th>
                <th>Last Open</th>
                <th>Total Opens</th>
            </tr>
        """

        for r in recent_installs:
            html += f"""
            <tr>
                <td>{r[0]}</td>
                <td>{r[1]}</td>
                <td>{r[2]}</td>
                <td>{r[3]}</td>
                <td>{r[4]}</td>
                <td><b>{r[5]}</b></td>
            </tr>
            """

        html += "</table>"

    html += "<hr>"

    html += "<hr><h3>🚫 Users Blocked From Modules</h3>"

    for b in blocked_users:
        html += f"{b[0]} | Attempts: {b[1]}<br>"
    
    # ===== UPLOAD =====
    html += """
    <h3>📤 Upload Lesson PDF or Android APK</h3>
    <form method="POST" enctype="multipart/form-data">
        <input type="file" name="file" required>
        <button type="submit">Upload PDF</button>
    </form>
    <hr>
    """
    html += """
    <h3>🛒 Add Marketplace Product</h3>

    <form method="POST" enctype="multipart/form-data">
        <input type="hidden" name="form_action" value="add_marketplace_product">

        <label>Category</label><br>
        <select name="category" required>
            <option value="">-- Select Category --</option>
            <option value="Beverages">Beverages</option>
            <option value="Detergents">Detergents</option>
            <option value="Spices">Spices</option>
            <option value="Advanced Products">Advanced Products</option>
            <option value="Packaging">Packaging</option>
            <option value="Machinery and Tools">Machinery and Tools</option>
            <option value="Branding and Labels">Branding and Labels</option>
        </select>
        <br><br>

        <label>Product Name</label><br>
        <input type="text" name="name" required placeholder="Example: 750ml Dishwash Bottles">
        <br><br>

        <label>Description</label><br>
        <textarea name="description" rows="4" cols="60" placeholder="Short product description"></textarea>
        <br><br>

        <label>Price</label><br>
        <input type="text" name="price" placeholder="Example: $0.25">
        <br><br>

        <label>Unit / Size</label><br>
        <input type="text" name="unit" placeholder="Example: each, per kg, per litre">
        <br><br>

        <label>Seller Name</label><br>
        <input type="text" name="seller_name" placeholder="Example: Arachis Production Store">
        <br><br>

        <label>Seller Phone</label><br>
        <input type="text" name="seller_phone" placeholder="Example: +263773208904">
        <br><br>

        <label>Seller Location</label><br>
        <input type="text" name="seller_location" placeholder="Example: Harare CBD">
        <br><br>

        <label>Product Image Upload</label><br>
        <input type="file" name="marketplace_image" accept="image/*">
        <br><br>

        <label>OR Product Image URL</label><br>
        <input type="text" name="image_url" size="80" placeholder="https://example.com/product.jpg">
        <br><br>

        <button type="submit">✅ Add Product To Marketplace</button>
    </form>

    <hr>
    """
    html += "<h3>🛒 Marketplace Products</h3>"

    if not marketplace_products:
        html += "<p>No marketplace products yet.</p>"
    else:
        html += """
        <table border="1" cellpadding="6" cellspacing="0">
            <tr>
                <th>ID</th>
                <th>Category</th>
                <th>Name</th>
                <th>Price</th>
                <th>Seller</th>
                <th>Phone</th>
                <th>Location</th>
                <th>Status</th>
                <th>Actions</th>
            </tr>
        """

        for p in marketplace_products:
            product_id = p[0]
            category = p[1]
            name = p[2]
            price = p[3]
            unit = p[4]
            seller_name = p[5]
            seller_phone = p[6]
            seller_location = p[7]
            status = p[8]

            html += f"""
            <tr>
                <td>{product_id}</td>
                <td>{category}</td>
                <td>{name}</td>
                <td>{price} {unit}</td>
                <td>{seller_name}</td>
                <td>{seller_phone}</td>
                <td>{seller_location}</td>
                <td><b>{status}</b></td>
                <td>
                    <a href="/admin/marketplace/status/{product_id}/active">Approve/Active</a> |
                    <a href="/admin/marketplace/status/{product_id}/pending">Pending</a> |
                    <a href="/admin/marketplace/status/{product_id}/rejected">Reject</a> |
                    <a href="/admin/marketplace/delete/{product_id}" style="color:red;">Delete</a>
                </td>
            </tr>
            """

        html += "</table><hr>"

    # ===== USERS =====
    html += "<h3>👥 Users</h3>"
    for u in users:
        phone = u[0]
        is_paid = u[1]
        payment_status = u[2]
   
        html += f"""
        {phone} | Paid: {is_paid} | Status: {payment_status}
        | <a href='/admin/approve-package/{phone}/basic'>Approve Basic</a>
        | <a href='/admin/approve-package/{phone}/premium'>Approve Premium</a>
        | <a href='/admin/approve-package/{phone}/advanced'>Approve Advanced</a>
        | <a href='/admin/approve-package/{phone}/spices'>Approve Spices</a>
        | <a href='/admin/reset-device/{phone}'>Reset Device</a>
        | <a href='/admin/revoke/{phone}' style='color:red;'>Revoke Access</a><br>
        """

    html += "<hr><h3>📣 Follow-Up Funnel</h3>"

    if not followups:
        html += "<p>No users in follow-up funnel.</p>"
    else:
        for f in followups:
            phone = f[0]
            stage = f[1]
            last = f[2]

            html += f"""
            📱 {phone} |
            Stage: {stage} |
            Last Followup: {last} |
            <a href="/admin/send-followup/{phone}">📤 Send Message</a>
            <br>
            """
    html += "<hr><h3>🧑🏽‍🏫 Offline Registrations</h3>"

    if not offline_regs:
        html += "<p>No offline registrations yet.</p>"
    else:
        for reg in offline_regs:
            phone = reg[0]
            full_name = reg[1]
            location = reg[2]
            detergent = reg[3]
            created = reg[4]

            html += f"""
            <b>{full_name}</b><br>
            📞 {phone}<br>
            📍 {location}<br>
            🧪 {detergent}<br>
            🗓 {created}<br>
            <a href='/admin/approve-offline/{phone}'>✅ Approve</a>
            <hr>
            """  

        html += """
        <hr>
        <h3>📣 Marketing</h3>
        <a href="/admin/followup-unpaid">Send follow-up to unpaid users</a>
        <hr>
        """

    html += "<hr><h3>📜 Activity Feed (Latest 1000)</h3>"

    # ===== ACTIVITY FEED =====
    for a in activities:
        phone = a[0]
        action = a[1]
        details = a[2]
        created_at = a[3]

        html += f"""
        <small>
        [{created_at}] <b>{phone}</b> → {action} ({details})
        </small><br>
        """
        
    return html

@app.route("/api/mobile/paynow/initiate", methods=["POST"])
def paynow_initiate():

    data = request.get_json(silent=True) or {}

    # Student's Arachis account / WhatsApp number
    student_phone_raw = data.get("phone", "").strip()

    # EcoCash number that should receive the payment request
    payment_phone_raw = data.get(
        "payment_phone",
        student_phone_raw
    ).strip()

    student_phone = normalize_phone(student_phone_raw)

    package = data.get("package", "").strip().lower()

    method = data.get(
        "method",
        "ecocash"
    ).strip().lower()


    # ------------------------------------------
    # Validate payment method
    # ------------------------------------------

    if method not in ("ecocash", "onemoney"):

        return jsonify({
            "success": False,
            "message": "Unsupported payment method."
        }), 400


    # ------------------------------------------
    # Validate student phone
    # ------------------------------------------

    if not student_phone_raw:

        return jsonify({
            "success": False,
            "message": "Student phone number is required."
        }), 400


    # ------------------------------------------
    # Validate EcoCash / OneMoney number
    # ------------------------------------------

    if not payment_phone_raw:

        return jsonify({
            "success": False,
            "message": "Payment phone number is required."
        }), 400


    # ------------------------------------------
    # Package prices
    # ------------------------------------------

    base_package = package.split("|", 1)[0].strip().lower()

    amount = {
        "formula_custom": 3.0,
        "formula_2": 5.0,
        "formula_10": 10.0,
        "formula_all": 20.0
    }.get(base_package)


    if amount is None:

        return jsonify({
            "success": False,
            "message": "Unknown package."
        }), 400


    # ------------------------------------------
    # Start Paynow transaction
    # ------------------------------------------

    ok, message, reference = initiate_paynow_mobile_payment(
        student_phone=student_phone,
        payment_phone=payment_phone_raw,
        package=package,
        amount=amount,
        method=method
    )


    return jsonify({
        "success": ok,
        "message": message,
        "reference": reference
    }), (200 if ok else 400)

@app.route("/api/mobile/live-training/pay", methods=["POST"])
def live_training_pay():

    data = request.get_json(silent=True) or {}

    student_phone_raw = str(
        data.get("phone", "")
    ).strip()

    payment_phone_raw = str(
        data.get("payment_phone", "")
    ).strip()

    class_id = data.get("class_id")

    method = str(
        data.get("method", "ecocash")
    ).strip().lower()

    # ------------------------------------------
    # Validate phone
    # ------------------------------------------

    if not student_phone_raw:
        return jsonify({
            "success": False,
            "message": "Phone number is required."
        }), 400

    if not payment_phone_raw:
        return jsonify({
            "success": False,
            "message": "Payment phone number is required."
        }), 400

    # ------------------------------------------
    # Validate class
    # ------------------------------------------

    try:
        class_id = int(class_id)
    except (TypeError, ValueError):
        return jsonify({
            "success": False,
            "message": "Invalid Live Training class."
        }), 400

    # ------------------------------------------
    # Validate payment method
    # ------------------------------------------

    if method not in ("ecocash", "onemoney"):
        return jsonify({
            "success": False,
            "message": "Unsupported payment method."
        }), 400

    student_phone = normalize_phone(student_phone_raw)

    # ------------------------------------------
    # Check class exists
    # ------------------------------------------

    conn = get_db()
    c = conn.cursor()

    c.execute("""
        SELECT id, title
        FROM live_training_classes
        WHERE id=%s
          AND status='published'
    """, (class_id,))

    class_row = c.fetchone()

    release_db(conn)

    if not class_row:
        return jsonify({
            "success": False,
            "message": "Live Training class not found."
        }), 404

    # ------------------------------------------
    # Check whether already paid
    # ------------------------------------------

    conn = get_db()
    c = conn.cursor()

    c.execute("""
        SELECT id
        FROM live_training_access
        WHERE phone=%s
          AND class_id=%s
    """, (
        student_phone,
        class_id
    ))

    existing_access = c.fetchone()

    release_db(conn)

    if existing_access:

        return jsonify({
            "success": True,
            "already_paid": True,
            "message": "You already have access to this Live Training."
        })

    # ------------------------------------------
    # VIDEO LIBRARY PRICING: US$5 PER VIDEO.
    # A successful payment creates a permanent per-video access row.
    # The app never determines or overrides this amount.
    # ------------------------------------------

    amount = LIVE_TRAINING_PRICE

    package = f"live_training_class_{class_id}"

    # ------------------------------------------
    # Start Paynow
    # ------------------------------------------

    ok, message, reference = initiate_paynow_mobile_payment(
        student_phone=student_phone,
        payment_phone=payment_phone_raw,
        package=package,
        amount=amount,
        method=method
    )

    return jsonify({
        "success": ok,
        "message": message,
        "reference": reference,
        "amount": amount,
        "class_id": class_id
    }), (200 if ok else 400)


@app.route("/api/mobile/paynow/status")
def paynow_status():
    reference = request.args.get("reference", "").strip()
    conn = get_db()
    c = conn.cursor()
    c.execute("SELECT poll_url, status FROM paynow_transactions WHERE reference=%s", (reference,))
    row = c.fetchone()
    release_db(conn)
    if not row:
        return jsonify({"success": False, "message": "Unknown reference"}), 404

    poll_url, current_status = row
    if current_status == "paid":
        # Re-run the idempotent grant to repair transactions marked paid by
        # the older implementation before access was successfully created.
        applied = apply_paynow_payment(reference)
        if applied:
            return jsonify({"success": True, "status": "paid"})
        return jsonify({"success": True, "status": "pending", "message": "Payment is confirmed; access is being repaired."})

    try:
        response = requests.post(poll_url, timeout=15)
    except Exception:
        return jsonify({"success": True, "status": "pending"})

    parsed = verify_paynow_response(response.text, PAYNOW_INTEGRATION_KEY)
    if not parsed:
        return jsonify({"success": True, "status": "pending"})

    status_word = parsed.get("status", "").strip().lower()
    status_message = str(
        parsed.get("error")
        or parsed.get("message")
        or ""
    ).strip()

    # NEVER unlock from the app merely because a payment request was created.
    # Only an authoritative Paynow "Paid" status can fulfil the purchase.
    if status_word in PAYNOW_PAID_STATUSES:
        applied = apply_paynow_payment(reference)
        if applied:
            return jsonify({"success": True, "status": "paid", "message": "Payment confirmed."})
        return jsonify({"success": True, "status": "pending", "message": "Payment was reported as paid, but access is still being processed."})

    failed_words = {
        "cancelled", "cancelled by user", "disputed", "failed", "declined",
        "insufficient credit", "insufficient funds", "insufficient balance",
        "insufficient balance in wallet"
    }
    if status_word in failed_words or any(word in status_word for word in ("insufficient", "declined", "failed", "cancelled")):
        return jsonify({
            "success": True,
            "status": "failed",
            "message": status_message or "Payment failed. No money was received and no access was unlocked."
        })

    return jsonify({"success": True, "status": "pending", "message": status_message})


@app.route("/paynow/result", methods=["POST"])
def paynow_result():
    # Paynow resulturl is authoritative; the return URL is not proof of payment.
    raw_body = request.get_data(as_text=True)
    parsed = verify_paynow_response(raw_body, PAYNOW_INTEGRATION_KEY)
    if not parsed:
        print("PAYNOW CALLBACK REJECTED: invalid or missing hash.")
        return "OK", 200

    status_word = str(parsed.get("status", "")).strip().lower()
    reference = str(parsed.get("reference", "")).strip()
    if status_word in PAYNOW_PAID_STATUSES:
        applied = apply_paynow_payment(reference)
        if not applied:
            print("PAYNOW CALLBACK: payment confirmed but fulfilment failed; it remains retryable:", reference)
    else:
        print("PAYNOW CALLBACK STATUS:", reference, status_word)
    return "OK", 200  # Paynow retries are not useful for invalid hashes; app polling retries fulfilment.


@app.route("/paynow/return")
def paynow_return():
    return "Thank you! Please return to the Arachis app."

@app.route("/payment-result", methods=["POST"])
def payment_result():
    return "OK", 200

@app.route("/payment-success")
def payment_success():
    return "Payment received. You may return to WhatsApp."

@app.route("/admin/approve/<phone>")
@requires_auth
def admin_approve(phone):
    mark_paid(normalize_phone(phone))
    return redirect(url_for("admin_dashboard"))

@app.route("/admin/approve-package/<phone>/<package>")
@requires_auth
def admin_approve_package(phone, package):
    phone = normalize_phone(phone)
    package = package.lower()

    if package not in ["basic", "premium", "advanced", "spices"]:
        return "Invalid package"

    has_spices = 1 if package in ["spices", "advanced"] else 0
    has_advanced = 1 if package == "advanced" else 0

    conn = get_db()
    c = conn.cursor()

    c.execute("""
        UPDATE users
        SET is_paid=1,
            payment_status='approved',
            package=%s,
            has_spices=%s,
            has_advanced=%s,
            pending_purchase=NULL
        WHERE phone=%s
    """, (package, has_spices, has_advanced, phone))

    conn.commit()
    release_db(conn)

    send_message(
        phone,
        f"🎉 Payment Approved!\nPackage: {package.upper()}\nWava kukwanisa kuona malesson ako."
    )

    return redirect(url_for("admin_dashboard"))

@app.route("/admin/revoke/<phone>")
@requires_auth
def admin_revoke(phone):
    phone = normalize_phone(phone)

    revoke_access(phone)

    send_message(
        phone,
        "⚠️ Your course access has been removed. If this is a mistake, contact Admin."
    )

    return redirect(url_for("admin_dashboard"))

@app.route("/admin/approve-offline/<phone>")
def approve_offline(phone):

    phone = normalize_phone(phone)

    # mark user as paid
    mark_paid(phone)

    # optional: log activity
    log_activity(phone, "offline_approved", "admin")

    # send confirmation message
    send_message(phone, "🎉 Wagamuchirwa! Wava kukwanisa kuona zvidzidzo zviripo.")

    return redirect(url_for("admin_dashboard"))

@app.route("/admin/marketplace/status/<int:product_id>/<status>")
@requires_auth
def admin_marketplace_status(product_id, status):

    if status not in ["active", "pending", "rejected"]:
        return "Invalid status"

    conn = get_db()
    c = conn.cursor()

    c.execute("""
        UPDATE marketplace_products
        SET status=%s
        WHERE id=%s
        RETURNING name, seller_phone
    """, (status, product_id))

    row = c.fetchone()

    conn.commit()
    release_db(conn)

    if row:
        product_name, seller_phone = row

        if seller_phone and status == "active":
            send_message(
                seller_phone,
                f"🎉 Your marketplace product is now active:\n\n"
                f"✔ {product_name}\n\n"
                "It can now appear in Arachis Marketplace."
            )

    return redirect(url_for("admin_dashboard"))

@app.route("/admin/marketplace/delete/<int:product_id>")
@requires_auth
def admin_marketplace_delete(product_id):

    conn = get_db()
    c = conn.cursor()

    c.execute("DELETE FROM marketplace_products WHERE id=%s", (product_id,))

    conn.commit()
    release_db(conn)

    return redirect(url_for("admin_dashboard"))

@app.route("/admin/followup-unpaid")
def followup_unpaid():

    conn = get_db()
    c = conn.cursor()

    c.execute("""
    SELECT phone, followup_stage
    FROM users
    WHERE is_paid = 0
    AND (last_followup IS NULL OR last_followup < NOW() - INTERVAL '24 HOURS')
    """)

    rows = c.fetchall()

    count = 0

    for phone, stage in rows:

        message = followup_message(stage)

        if message:
            send_template(phone, "reactivate_training")

            c.execute("""
            UPDATE users
            SET last_followup = NOW(),
                followup_stage = followup_stage + 1
            WHERE phone=%s
            """, (phone,))

            count += 1

    conn.commit()
    release_db(conn)

    return f"Sent {count} followups"

@app.route("/admin/send-followup/<phone>")
def admin_send_followup(phone):

    phone = normalize_phone(phone)

    conn = get_db()
    c = conn.cursor()

    c.execute("""
    SELECT followup_stage
    FROM users
    WHERE phone=%s
    """, (phone,))

    row = c.fetchone()

    if not row:
        DATABASE_POOL.putconn(conn)
        return "User not found"

    stage = row[0]

    message = followup_message(stage)

    if message:
        send_template(phone, "reactivate_training")

        c.execute("""
        UPDATE users
        SET last_followup = NOW(),
            followup_stage = followup_stage + 1
        WHERE phone=%s
        """, (phone,))

        conn.commit()

    release_db(conn)

    return redirect(url_for("admin_dashboard"))

@app.route("/data-deletion")
def data_deletion():
    return """
    <h2>Arachis Brands Data Deletion Policy</h2>
    <p>Users may request deletion of their WhatsApp data by contacting us at:</p>
    <p>Email: nkomobeloved3@gmail.com</p>
    <p>Or WhatsApp: +263773208904</p>
    <p>All requested data will be deleted within 7 working days.</p>
    """
@app.route("/api/mobile/install", methods=["POST"])
def mobile_install():
    try:
        data = request.get_json() or {}

        device_id = data.get("device_id", "").strip()
        phone = data.get("phone", "").strip()
        app_version = data.get("app_version", "").strip()
        device_model = data.get("device_model", "").strip()

        if phone:
            phone = normalize_phone(phone)

        if not device_id:
            return jsonify({
                "success": False,
                "message": "Device ID required"
            }), 400

        conn = get_db()
        c = conn.cursor()

        c.execute("""
            INSERT INTO app_installs (
                device_id,
                phone,
                app_version,
                device_model
            )
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (device_id)
            DO UPDATE SET
                phone = COALESCE(NULLIF(EXCLUDED.phone, ''), app_installs.phone),
                app_version = EXCLUDED.app_version,
                device_model = EXCLUDED.device_model,
                last_opened_at = CURRENT_TIMESTAMP,
                open_count = app_installs.open_count + 1
        """, (
            device_id,
            phone,
            app_version,
            device_model
        ))

        conn.commit()
        release_db(conn)

        return jsonify({
            "success": True,
            "message": "Install tracked"
        })

    except Exception as e:
        print("MOBILE INSTALL TRACK ERROR:", e)
        return jsonify({
            "success": False,
            "message": "Server error"
        }), 500

# ============================================================
# MOBILE LESSON OPEN TRACKING
# ============================================================

@app.route("/api/mobile/lesson-open", methods=["POST"])
def mobile_lesson_open():
    conn = None

    try:
        data = request.get_json(silent=True) or {}

        phone = str(data.get("phone", "") or "").strip()
        device_id = str(data.get("device_id", "") or "").strip()
        lesson_id = str(data.get("lesson_id", "") or "").strip()
        lesson_name = str(data.get("lesson_name", "") or "").strip()
        category = str(data.get("category", "") or "").strip()
        language = str(data.get("language", "en") or "en").strip().lower()
        app_version = str(data.get("app_version", "") or "").strip()
        device_model = str(data.get("device_model", "") or "").strip()

        if phone:
            phone = normalize_phone(phone)

        if not lesson_id:
            return jsonify({
                "success": False,
                "message": "Lesson ID required"
            }), 400

        # Keep language values predictable
        if language not in ["en", "sn"]:
            language = "en"

        conn = get_db()
        c = conn.cursor()

        c.execute("""
            INSERT INTO lesson_open_events (
                phone,
                device_id,
                lesson_id,
                lesson_name,
                category,
                language,
                app_version,
                device_model
            )
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
        """, (
            phone,
            device_id,
            lesson_id,
            lesson_name,
            category,
            language,
            app_version,
            device_model
        ))

        conn.commit()
        release_db(conn)
        conn = None

        # Also update the existing student activity system.
        if phone:
            try:
                update_metrics(phone, "module")
                log_activity(
                    phone,
                    "open_module_app",
                    lesson_id
                )
            except Exception as activity_error:
                print(
                    "LESSON ACTIVITY UPDATE ERROR:",
                    activity_error
                )

        return jsonify({
            "success": True,
            "message": "Lesson open tracked"
        })

    except Exception as e:
        print("MOBILE LESSON OPEN ERROR:", e)

        if conn:
            try:
                conn.rollback()
                release_db(conn)
            except Exception:
                pass

        # Tracking must NEVER prevent the student
        # from opening the lesson.
        return jsonify({
            "success": False,
            "message": "Tracking temporarily unavailable"
        }), 200

# ============================================================
# LIVE TRAINING / SCHEDULED REPLAY STATE
# ============================================================

HARARE_TZ = ZoneInfo("Africa/Harare")


def get_training_state(scheduled_at, duration_minutes=120):
    """
    Calculate the current state of a scheduled recorded training.

    States:
        unscheduled - no scheduled date/time
        upcoming    - scheduled time has not arrived
        live_now    - current time is within the training window
        replay      - scheduled training has finished

    All comparisons are timezone-aware.
    """

    if not scheduled_at:
        return {
            "state": "unscheduled",
            "label": "Not Scheduled",
            "is_live": False
        }

    # PostgreSQL timestamptz normally returns an aware datetime.
    # This also protects us if a naive datetime somehow comes back.
    if scheduled_at.tzinfo is None:
        # PostgreSQL connection returned a naive timestamp.
        # Treat it as UTC because Live Training times are stored in UTC.
        scheduled_at = scheduled_at.replace(tzinfo=timezone.utc)

    scheduled_at_utc = scheduled_at.astimezone(timezone.utc)

    now_utc = datetime.now(timezone.utc)

    try:
        duration_minutes = int(duration_minutes or 120)
    except (TypeError, ValueError):
        duration_minutes = 120

    # Prevent invalid/zero durations.
    if duration_minutes <= 0:
        duration_minutes = 120

    end_at_utc = scheduled_at_utc + timedelta(
        minutes=duration_minutes
    )

    # --------------------------------------------------------
    # BEFORE TRAINING
    # --------------------------------------------------------
    if now_utc < scheduled_at_utc:
        seconds_until_start = int(
            (scheduled_at_utc - now_utc).total_seconds()
        )

        return {
            "state": "upcoming",
            "label": "Upcoming",
            "is_live": False,
            "seconds_until_start": max(0, seconds_until_start),
            "started_at": scheduled_at_utc.isoformat(),
            "ends_at": end_at_utc.isoformat()
        }

    # --------------------------------------------------------
    # TRAINING IS CURRENTLY PLAYING
    # --------------------------------------------------------
    if now_utc < end_at_utc:
        seconds_remaining = int(
            (end_at_utc - now_utc).total_seconds()
        )

        return {
            "state": "live_now",
            "label": "LIVE NOW",
            "is_live": True,
            "seconds_until_start": 0,
            "seconds_remaining": max(0, seconds_remaining),
            "started_at": scheduled_at_utc.isoformat(),
            "ends_at": end_at_utc.isoformat()
        }

    # --------------------------------------------------------
    # RECORDING AVAILABLE (up to 12h after it aired)
    # --------------------------------------------------------
    expires_at_utc = end_at_utc + timedelta(hours=12)

    if now_utc < expires_at_utc:
        return {
            "state": "replay",
            "label": "Replay",
            "is_live": False,
            "seconds_until_start": 0,
            "seconds_remaining": 0,
            "started_at": scheduled_at_utc.isoformat(),
            "ends_at": end_at_utc.isoformat()
        }

    # --------------------------------------------------------
    # RECORDING EXPIRED — must not remain available indefinitely
    # --------------------------------------------------------
    return {
        "state": "expired",
        "label": "Expired",
        "is_live": False,
        "seconds_until_start": 0,
        "seconds_remaining": 0,
        "started_at": scheduled_at_utc.isoformat(),
        "ends_at": end_at_utc.isoformat()
    }

# ============================================================
# MOBILE LIVE TRAINING API
# ============================================================

def has_legacy_live_training_access(phone, class_id):
    """Grandfather students who already had normal paid access before the
    separate $12 Live Training Pass was introduced. New formula packages
    are intentionally excluded because Live Training is now separate.
    """
    if is_admin_phone(phone):
        return True

    conn = None
    try:
        conn = get_db()
        c = conn.cursor()

        # Explicit class access always wins.
        c.execute("""
            SELECT 1
            FROM live_training_access
            WHERE phone=%s AND class_id=%s
            LIMIT 1
        """, (phone, class_id))
        if c.fetchone():
            return True

        # Grandfather old paid packages.
        c.execute("""
            SELECT is_paid, package
            FROM users
            WHERE phone=%s
            LIMIT 1
        """, (phone,))
        row = c.fetchone()
        if not row:
            return False

        is_paid, package = row
        return bool(is_paid) and str(package or '').lower() in {
            'basic', 'premium', 'advanced', 'spices'
        }
    except Exception as e:
        print("LEGACY LIVE ACCESS CHECK ERROR:", repr(e))
        return False
    finally:
        if conn:
            release_db(conn)


@app.route("/api/mobile/live-training", methods=["GET"])
def mobile_live_training():

    # The catalogue is public. A phone number is optional and is used only
    # to mark which individual classes this student has unlocked.
    phone = request.args.get("phone", "").strip()
    phone = normalize_phone(phone) if phone else ""

    conn = None

    try:

        conn = get_db()
        c = conn.cursor()
        ensure_live_training_view_tables(c)

        c.execute("""
            SELECT
                id,
                title,
                description,
                scheduled_at,
                video_url,
                thumbnail_url,
                language,
                status,
                duration_minutes,
                created_at,
                updated_at
            FROM live_training_classes
            WHERE status = 'published'
            ORDER BY created_at DESC, id DESC
        """)

        rows = c.fetchall()

        release_db(conn)
        conn = None

        classes = []

        for row in rows:

            (
                class_id,
                title,
                description,
                scheduled_at,
                video_url,
                thumbnail_url,
                language,
                status,
                duration_minutes,
                created_at,
                updated_at
            ) = row

            # ------------------------------------------------
            # ON-DEMAND VIDEO LIBRARY STATE
            # ------------------------------------------------
            # Published videos are available in the catalogue permanently.
            # scheduled_at is retained for backward compatibility with old
            # records, but it no longer controls when a purchased video plays.
            training_state = {
                "state": "available",
                "label": "Available",
                "is_live": False,
                "seconds_until_start": 0,
                "seconds_remaining": 0
            }

            # ------------------------------------------------
            # PUBLIC VIEWER COUNTS (identity is never exposed here)
            # ------------------------------------------------
            current_viewers = 0
            total_unique_viewers = 0
            total_view_sessions = 0
            try:
                analytics_conn = get_db()
                analytics_cursor = analytics_conn.cursor()
                analytics_cursor.execute("""
                    SELECT
                        COUNT(DISTINCT phone) FILTER (
                            WHERE ended_at IS NULL AND last_seen_at >= CURRENT_TIMESTAMP - INTERVAL '90 seconds'
                        ),
                        COUNT(DISTINCT phone),
                        COUNT(*)
                    FROM live_training_view_sessions
                    WHERE class_id=%s
                """, (class_id,))
                analytics_row = analytics_cursor.fetchone()
                if analytics_row:
                    current_viewers = int(analytics_row[0] or 0)
                    total_unique_viewers = int(analytics_row[1] or 0)
                    total_view_sessions = int(analytics_row[2] or 0)
                release_db(analytics_conn)
            except Exception as analytics_error:
                print("LIVE VIEW CATALOGUE COUNTS ERROR:", repr(analytics_error))
                try:
                    release_db(analytics_conn)
                except Exception:
                    pass

            # ------------------------------------------------
            # CHECK LIVE TRAINING ACCESS
            # ------------------------------------------------
            # Explicit $12 class access OR grandfathered legacy package.
            has_access = has_legacy_live_training_access(phone, class_id)

            # ------------------------------------------------
            # GENERATE A FRESH PRIVATE BACKBLAZE VIDEO URL FOR EACH
            # AUTHORISED LIBRARY REQUEST. PURCHASE ACCESS DOES NOT EXPIRE.
            # ------------------------------------------------

            private_video_url = ""

            if has_access and video_url:

                try:

                    private_video_url = (
                        generate_b2_signed_video_url(
                            video_url,
                            expires_seconds=7200
                        )
                    )

                except Exception as video_error:

                    print(
                        "BACKBLAZE VIDEO URL ERROR:",
                        repr(video_error)
                    )

                    private_video_url = ""

            # ------------------------------------------------
            # BUILD RESPONSE
            # ------------------------------------------------

            classes.append({

                "id": class_id,

                "title": title or "",

                "description": description or "",

                "scheduled_at": (
                    scheduled_at.isoformat()
                    if scheduled_at
                    else None
                ),

                # IMPORTANT:
                # Android receives the temporary signed URL,
                # NOT the permanent Backblaze object URL.
                "video_url": private_video_url,

                "has_access": has_access,

                "payment_required": not has_access,

                "live_training_price": LIVE_TRAINING_PRICE,
                "access_type": "lifetime",
                "access_duration": "lifetime",

                "thumbnail_url": thumbnail_url or "",

                "language": language or "en",

                # Admin publication status
                "status": status or "published",

                # Every published item is an on-demand video.
                "training_state": "available",

                "training_state_label": "Available",

                "is_live": False,

                "current_viewers": current_viewers,
                "total_unique_viewers": total_unique_viewers,
                "total_view_sessions": total_view_sessions,

                "seconds_until_start": training_state.get(
                    "seconds_until_start",
                    0
                ),

                "seconds_remaining": training_state.get(
                    "seconds_remaining",
                    0
                ),

                "started_at": training_state.get(
                    "started_at"
                ),

                "ends_at": training_state.get(
                    "ends_at"
                ),

                "duration_minutes": (
                    int(duration_minutes)
                    if duration_minutes
                    else 120
                ),

                "created_at": (
                    created_at.isoformat()
                    if created_at
                    else None
                ),

                "updated_at": (
                    updated_at.isoformat()
                    if updated_at
                    else None
                )
            })

        return jsonify({
            "success": True,
            "classes": classes
        })

    except Exception as e:

        if conn:

            try:
                release_db(conn)
            except Exception:
                pass

        import traceback

        print(
            "ERROR /api/mobile/live-training:",
            repr(e)
        )

        traceback.print_exc()

        return jsonify({
            "success": False,
            "message": "Unable to load Live Training",
            "error": repr(e),
            "classes": []
        }), 500

# ============================================================
# LIVE TRAINING VIEWER ANALYTICS
# ============================================================

def ensure_live_training_view_tables(cursor):
    """Create viewer analytics tables safely if they are not present yet."""
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS live_training_view_sessions (
            id BIGSERIAL PRIMARY KEY,
            class_id INTEGER NOT NULL,
            phone TEXT NOT NULL,
            session_token VARCHAR(120) NOT NULL,
            started_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            last_seen_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            ended_at TIMESTAMPTZ,
            UNIQUE (class_id, session_token)
        )
    """)
    cursor.execute("""
        CREATE INDEX IF NOT EXISTS idx_live_training_views_class_last_seen
        ON live_training_view_sessions (class_id, last_seen_at DESC)
    """)
    cursor.execute("""
        CREATE INDEX IF NOT EXISTS idx_live_training_views_phone
        ON live_training_view_sessions (phone)
    """)


@app.route("/api/mobile/live-training/<int:class_id>/viewer/start", methods=["POST"])
def mobile_live_training_viewer_start(class_id):
    data = request.get_json(silent=True) or {}
    phone_raw = str(data.get("phone", "")).strip()
    session_token = str(data.get("session_id", "")).strip()
    if not phone_raw or not session_token:
        return jsonify({"success": False, "message": "Phone and session_id are required."}), 400
    if len(session_token) > 120:
        return jsonify({"success": False, "message": "Invalid session_id."}), 400
    phone = normalize_phone(phone_raw)
    conn = get_db()
    try:
        c = conn.cursor()
        ensure_live_training_view_tables(c)
        c.execute("SELECT id FROM live_training_classes WHERE id=%s", (class_id,))
        if not c.fetchone():
            conn.rollback()
            release_db(conn)
            return jsonify({"success": False, "message": "Training class not found."}), 404
        c.execute("""
            INSERT INTO live_training_view_sessions
                (class_id, phone, session_token, started_at, last_seen_at, ended_at)
            VALUES (%s, %s, %s, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, NULL)
            ON CONFLICT (class_id, session_token) DO UPDATE SET
                phone=EXCLUDED.phone,
                last_seen_at=CURRENT_TIMESTAMP,
                ended_at=NULL
        """, (class_id, phone, session_token))
        conn.commit()
        release_db(conn)
        return jsonify({"success": True, "message": "Viewing session started."})
    except Exception as e:
        print("LIVE VIEW START ERROR:", repr(e))
        try:
            conn.rollback()
            release_db(conn)
        except Exception:
            pass
        return jsonify({"success": False, "message": "Could not start viewer tracking."}), 500


@app.route("/api/mobile/live-training/<int:class_id>/viewer/heartbeat", methods=["POST"])
def mobile_live_training_viewer_heartbeat(class_id):
    data = request.get_json(silent=True) or {}
    phone_raw = str(data.get("phone", "")).strip()
    session_token = str(data.get("session_id", "")).strip()
    if not phone_raw or not session_token:
        return jsonify({"success": False, "message": "Phone and session_id are required."}), 400
    phone = normalize_phone(phone_raw)
    conn = get_db()
    try:
        c = conn.cursor()
        ensure_live_training_view_tables(c)
        c.execute("""
            UPDATE live_training_view_sessions
            SET last_seen_at=CURRENT_TIMESTAMP, ended_at=NULL
            WHERE class_id=%s AND phone=%s AND session_token=%s
            RETURNING id
        """, (class_id, phone, session_token))
        updated = c.fetchone()
        conn.commit()
        release_db(conn)
        if not updated:
            return jsonify({"success": False, "message": "Viewing session not found; start it again."}), 404
        return jsonify({"success": True})
    except Exception as e:
        print("LIVE VIEW HEARTBEAT ERROR:", repr(e))
        try:
            conn.rollback()
            release_db(conn)
        except Exception:
            pass
        return jsonify({"success": False, "message": "Could not update viewer tracking."}), 500


@app.route("/api/mobile/live-training/<int:class_id>/viewer/stop", methods=["POST"])
def mobile_live_training_viewer_stop(class_id):
    data = request.get_json(silent=True) or {}
    phone_raw = str(data.get("phone", "")).strip()
    session_token = str(data.get("session_id", "")).strip()
    if not phone_raw or not session_token:
        return jsonify({"success": False, "message": "Phone and session_id are required."}), 400
    phone = normalize_phone(phone_raw)
    conn = get_db()
    try:
        c = conn.cursor()
        ensure_live_training_view_tables(c)
        c.execute("""
            UPDATE live_training_view_sessions
            SET ended_at=COALESCE(ended_at, CURRENT_TIMESTAMP),
                last_seen_at=CURRENT_TIMESTAMP
            WHERE class_id=%s AND phone=%s AND session_token=%s
        """, (class_id, phone, session_token))
        conn.commit()
        release_db(conn)
        return jsonify({"success": True})
    except Exception as e:
        print("LIVE VIEW STOP ERROR:", repr(e))
        try:
            conn.rollback()
            release_db(conn)
        except Exception:
            pass
        return jsonify({"success": False, "message": "Could not stop viewer tracking."}), 500


@app.route("/api/mobile/live-training/<int:class_id>/viewers", methods=["GET"])
def mobile_live_training_viewer_summary(class_id):
    """Public aggregate counts; viewer identities/history are admin-only."""
    phone_raw = request.args.get("phone", "").strip()
    phone = normalize_phone(phone_raw) if phone_raw else ""
    conn = get_db()
    try:
        c = conn.cursor()
        ensure_live_training_view_tables(c)
        c.execute("SELECT id FROM live_training_classes WHERE id=%s", (class_id,))
        if not c.fetchone():
            release_db(conn)
            return jsonify({"success": False, "message": "Training class not found."}), 404
        c.execute("""
            SELECT
                COUNT(DISTINCT phone) FILTER (
                    WHERE ended_at IS NULL AND last_seen_at >= CURRENT_TIMESTAMP - INTERVAL '90 seconds'
                ) AS current_viewers,
                COUNT(DISTINCT phone) AS total_unique_viewers,
                COUNT(*) AS total_sessions
            FROM live_training_view_sessions
            WHERE class_id=%s
        """, (class_id,))
        row = c.fetchone()
        release_db(conn)
        return jsonify({
            "success": True,
            "class_id": class_id,
            "current_viewers": int(row[0] or 0),
            "total_unique_viewers": int(row[1] or 0),
            "total_sessions": int(row[2] or 0)
        })
    except Exception as e:
        print("LIVE VIEW SUMMARY ERROR:", repr(e))
        try:
            conn.rollback()
            release_db(conn)
        except Exception:
            pass
        return jsonify({"success": False, "message": "Could not load viewer counts."}), 500


@app.route("/api/mobile/live-training/<int:class_id>/viewers/admin", methods=["GET"])
def mobile_live_training_viewer_history_admin(class_id):
    phone_raw = request.args.get("phone", "").strip()
    phone = normalize_phone(phone_raw) if phone_raw else ""
    if not phone or not is_admin_phone(phone):
        return jsonify({"success": False, "message": "Admin access required."}), 403
    conn = get_db()
    try:
        c = conn.cursor()
        ensure_live_training_view_tables(c)
        c.execute("SELECT id FROM live_training_classes WHERE id=%s", (class_id,))
        if not c.fetchone():
            release_db(conn)
            return jsonify({"success": False, "message": "Training class not found."}), 404
        c.execute("""
            SELECT phone, MIN(started_at), MAX(last_seen_at), COUNT(*),
                   BOOL_OR(ended_at IS NULL AND last_seen_at >= CURRENT_TIMESTAMP - INTERVAL '90 seconds')
            FROM live_training_view_sessions
            WHERE class_id=%s
            GROUP BY phone
            ORDER BY MAX(last_seen_at) DESC
            LIMIT 1000
        """, (class_id,))
        rows = c.fetchall()
        release_db(conn)
        viewers = [{
            "phone": r[0],
            "first_watched_at": r[1].isoformat() if r[1] else None,
            "last_watched_at": r[2].isoformat() if r[2] else None,
            "sessions": int(r[3] or 0),
            "watching_now": bool(r[4])
        } for r in rows]
        return jsonify({"success": True, "class_id": class_id, "viewers": viewers})
    except Exception as e:
        print("LIVE VIEW HISTORY ERROR:", repr(e))
        try:
            conn.rollback()
            release_db(conn)
        except Exception:
            pass
        return jsonify({"success": False, "message": "Could not load viewer history."}), 500


@app.route("/api/mobile/live-training/<int:class_id>/chat", methods=["GET"])
def mobile_live_training_chat(class_id):
    # Reading class discussions is public. A phone number is optional and is
    # used only to label the current user; replay expiry does not affect chat.
    phone_raw = request.args.get("phone", "").strip()
    phone = normalize_phone(phone_raw) if phone_raw else ""

    conn = get_db()
    c = conn.cursor()
    c.execute("SELECT id FROM live_training_classes WHERE id=%s", (class_id,))
    if not c.fetchone():
        release_db(conn)
        return jsonify({"success": False, "message": "Training class not found."}), 404

    c.execute("""
        SELECT id, class_id, phone, message, message_type, reply_to_id, created_at
        FROM live_training_messages
        WHERE class_id=%s
        ORDER BY created_at ASC
        LIMIT 200
    """, (class_id,))
    rows = c.fetchall()
    release_db(conn)

    messages = []
    for row in rows:
        msg_id, row_class_id, sender_phone, message, message_type, reply_to_id, created_at = row
        messages.append({
            "id": msg_id,
            "class_id": str(row_class_id),
            "sender_label": "Arachis Admin" if is_admin_phone(sender_phone) else "Student " + str(sender_phone or "")[-4:],
            "message": message,
            "message_type": message_type or "comment",
            "reply_to_id": reply_to_id,
            "is_admin": is_admin_phone(sender_phone),
            "created_at": created_at.strftime("%d %b %H:%M") if created_at else ""
        })

    return jsonify({"success": True, "class_id": class_id, "messages": messages})

@app.route("/api/mobile/live-training/chat/admin", methods=["GET"])
def mobile_live_training_chat_admin():
    phone = normalize_phone(request.args.get("phone", "").strip())
    if not phone or not is_admin_phone(phone):
        return jsonify({"success": False, "message": "Admin access required."}), 403

    conn = get_db()
    c = conn.cursor()
    c.execute("""
        SELECT id, class_id, phone, message, message_type, reply_to_id, created_at
        FROM live_training_messages
        ORDER BY created_at DESC
        LIMIT 500
    """)
    rows = c.fetchall()
    release_db(conn)

    messages = []
    for row in reversed(rows):
        msg_id, row_class_id, sender_phone, message, message_type, reply_to_id, created_at = row
        messages.append({
            "id": msg_id,
            "class_id": str(row_class_id),
            "sender_label": "Arachis Admin" if is_admin_phone(sender_phone) else "Student " + sender_phone[-4:],
            "message": message,
            "message_type": message_type or "comment",
            "reply_to_id": reply_to_id,
            "is_admin": is_admin_phone(sender_phone),
            "created_at": created_at.strftime("%d %b %H:%M") if created_at else ""
        })

    return jsonify({"success": True, "messages": messages})


@app.route("/api/mobile/live-training/<int:class_id>/chat", methods=["POST"])
def mobile_live_training_chat_post(class_id):
    data = request.get_json(silent=True) or {}
    phone_raw = str(data.get("phone", "")).strip()
    phone = normalize_phone(phone_raw) if phone_raw else ""
    message = str(data.get("message", "")).strip()
    message_type = str(data.get("message_type", "comment")).strip().lower()
    reply_to_id = data.get("reply_to_id")

    if not phone:
        return jsonify({"success": False, "message": "Please log in before posting."}), 403
    if not message:
        return jsonify({"success": False, "message": "Message cannot be empty."}), 400
    if len(message) > 1000:
        return jsonify({"success": False, "message": "Message is too long. Maximum 1000 characters."}), 400
    if message_type not in ("comment", "question", "answer"):
        message_type = "comment"

    conn = get_db()
    c = conn.cursor()
    # Chat belongs to the class ID and remains open after the video/replay expires.
    # Do not require published status or a paid video pass to participate.
    c.execute("SELECT id FROM live_training_classes WHERE id=%s", (class_id,))
    if not c.fetchone():
        release_db(conn)
        return jsonify({"success": False, "message": "Training class not found."}), 404

    if not is_admin_phone(phone) and message_type == "answer":
        message_type = "comment"

    if reply_to_id:
        c.execute("SELECT id FROM live_training_messages WHERE id=%s AND class_id=%s", (reply_to_id, class_id))
        if not c.fetchone():
            reply_to_id = None

    c.execute("""
        INSERT INTO live_training_messages
            (class_id, phone, message, message_type, reply_to_id)
        VALUES (%s, %s, %s, %s, %s)
        RETURNING id
    """, (class_id, phone, message, message_type, reply_to_id))
    new_id = c.fetchone()[0]
    conn.commit()
    release_db(conn)

    return jsonify({"success": True, "id": new_id, "class_id": class_id})

@app.route("/api/mobile/live-training/<int:class_id>/chat/<int:message_id>", methods=["DELETE"])
def mobile_live_training_chat_delete(class_id, message_id):

    data = request.get_json(silent=True) or {}

    phone = normalize_phone(
        str(data.get("phone", "")).strip()
    )

    if not phone:
        return jsonify({
            "success": False,
            "message": "Please log in first."
        }), 403

    # ONLY ADMIN CAN DELETE
    if not is_admin_phone(phone):
        return jsonify({
            "success": False,
            "message": "Only Admin can delete comments or questions."
        }), 403

    conn = get_db()
    c = conn.cursor()

    # Make sure the message belongs to this class
    c.execute("""
        SELECT id
        FROM live_training_messages
        WHERE id=%s
          AND class_id=%s
    """, (message_id, class_id))

    row = c.fetchone()

    if not row:
        release_db(conn)

        return jsonify({
            "success": False,
            "message": "Message not found."
        }), 404

    c.execute("""
        DELETE FROM live_training_messages
        WHERE id=%s
          AND class_id=%s
    """, (message_id, class_id))

    conn.commit()
    release_db(conn)

    return jsonify({
        "success": True,
        "message": "Message deleted."
    })
        

@app.route("/api/mobile/learning/recent", methods=["GET"])
def mobile_learning_recent():
    """Return recent lesson opens for the currently registered device/account.

    This is activity history, not a completion/progress percentage. The app
    records lesson opens only, so the response deliberately makes no claim
    that a lesson was completed.
    """
    phone_raw = str(request.args.get("phone", "")).strip()
    device_id = str(request.args.get("device_id", "")).strip()
    if not phone_raw or not device_id:
        return jsonify({"success": False, "message": "WhatsApp phone and device ID are required."}), 400

    phone = normalize_phone(phone_raw)
    conn = None
    try:
        conn = get_db()
        c = conn.cursor()
        c.execute("SELECT device_id FROM users WHERE phone=%s", (phone,))
        user = c.fetchone()
        if not user:
            return jsonify({"success": False, "message": "Account not found."}), 404
        if not user[0] or user[0] != device_id:
            return jsonify({"success": False, "message": "This device is not authorised for this account."}), 403

        c.execute("""
            SELECT lesson_id, COALESCE(NULLIF(lesson_name, ''), lesson_id),
                   COALESCE(category, ''), opened_at
            FROM (
                SELECT DISTINCT ON (lesson_id)
                    lesson_id, lesson_name, category, opened_at
                FROM lesson_open_events
                WHERE phone=%s
                ORDER BY lesson_id, opened_at DESC
            ) recent
            ORDER BY opened_at DESC
            LIMIT 10
        """, (phone,))
        rows = c.fetchall()
        recent = [{
            "lesson_id": row[0],
            "lesson_name": row[1],
            "category": row[2],
            "opened_at": row[3].isoformat() if row[3] else ""
        } for row in rows]
        return jsonify({"success": True, "recent_lessons": recent, "record_scope": "lesson_opens"})
    except Exception as e:
        if conn:
            conn.rollback()
        print("MOBILE LEARNING RECENT ERROR:", type(e).__name__, str(e)[:250])
        return jsonify({"success": False, "message": "Could not load recent learning activity."}), 500
    finally:
        if conn:
            release_db(conn)


@app.route("/api/mobile/certificates", methods=["GET"])
def mobile_student_certificates():
    phone_raw = str(request.args.get("phone", "")).strip()
    device_id = str(request.args.get("device_id", "")).strip()
    if not phone_raw:
        return jsonify({"success": False, "message": "WhatsApp phone number is required."}), 400
    phone = normalize_phone(phone_raw)
    conn = get_db()
    c = conn.cursor()
    c.execute("SELECT device_id FROM users WHERE phone=%s", (phone,))
    row = c.fetchone()
    release_db(conn)
    if not row:
        return jsonify({"success": False, "message": "No account was found for this WhatsApp number."}), 404
    if not is_admin_phone(phone) and (not device_id or not row[0] or row[0] != device_id):
        return jsonify({"success": False, "message": "This device is not authorised for this account."}), 403
    return jsonify({"success": True, "certificates": get_student_certificates(phone, limit=50)})


@app.route("/admin/certificates/issue", methods=["POST"])
@requires_auth
def admin_issue_certificate():
    data = request.get_json(silent=True) or {}
    certificate_number = str(data.get("certificate_number", "")).strip()
    phone_raw = str(data.get("phone", "")).strip()
    student_name = str(data.get("student_name", "")).strip()
    course_name = str(data.get("course_name", "")).strip()
    certificate_url = str(data.get("certificate_url", "")).strip()
    issued_on = str(data.get("issued_on", "")).strip()

    if not all([certificate_number, phone_raw, student_name, course_name, certificate_url]):
        return jsonify({"success": False, "message": "certificate_number, phone, student_name, course_name and certificate_url are required."}), 400
    if not certificate_url.startswith("https://"):
        return jsonify({"success": False, "message": "certificate_url must be a secure HTTPS link."}), 400

    phone = normalize_phone(phone_raw)
    conn = get_db()
    try:
        c = conn.cursor()
        c.execute("SELECT phone FROM users WHERE phone=%s", (phone,))
        if not c.fetchone():
            return jsonify({"success": False, "message": "Create or verify the student's WhatsApp account before issuing a certificate."}), 404

        if issued_on:
            c.execute("""
                INSERT INTO student_certificates
                    (certificate_number, phone, student_name, course_name, issued_on, certificate_url, status)
                VALUES (%s, %s, %s, %s, %s::date, %s, 'issued')
            """, (certificate_number, phone, student_name, course_name, issued_on, certificate_url))
        else:
            c.execute("""
                INSERT INTO student_certificates
                    (certificate_number, phone, student_name, course_name, certificate_url, status)
                VALUES (%s, %s, %s, %s, %s, 'issued')
            """, (certificate_number, phone, student_name, course_name, certificate_url))
        conn.commit()
        return jsonify({"success": True, "message": "Certificate issued and linked to the student's account.", "certificate_number": certificate_number})
    except Exception as e:
        conn.rollback()
        if "unique" in str(e).lower():
            return jsonify({"success": False, "message": "That certificate number has already been used."}), 409
        print("CERTIFICATE ISSUE ERROR:", type(e).__name__, str(e)[:300])
        return jsonify({"success": False, "message": "Could not issue certificate. Check the details and try again."}), 500
    finally:
        release_db(conn)


@app.route("/api/mobile/payment-history", methods=["GET"])
def mobile_payment_history():
    phone_raw = str(request.args.get("phone", "")).strip()
    device_id = str(request.args.get("device_id", "")).strip()
    if not phone_raw:
        return jsonify({"success": False, "message": "WhatsApp phone number is required."}), 400
    phone = normalize_phone(phone_raw)
    conn = get_db()
    c = conn.cursor()
    c.execute("SELECT device_id FROM users WHERE phone=%s", (phone,))
    row = c.fetchone()
    release_db(conn)
    if not row:
        return jsonify({"success": False, "message": "No account was found for this WhatsApp number."}), 404
    if not is_admin_phone(phone) and (not device_id or not row[0] or row[0] != device_id):
        return jsonify({"success": False, "message": "This device is not authorised for this account."}), 403
    return jsonify({
        "success": True,
        "transactions": get_payment_history(phone, limit=50),
        "record_scope": "paynow"
    })

@app.route("/api/mobile/login", methods=["POST"])
def mobile_login():
    try:
        data = request.get_json() or {}

        phone = data.get("phone", "").strip()
        device_id = data.get("device_id", "").strip()
        device_model = data.get("device_model", "").strip()
        app_version = data.get("app_version", "").strip()

        if not phone:
            return jsonify({
                "success": False,
                "message": "Phone number required"
            }), 400

        phone = normalize_phone(phone)

        # Admin can login without device restriction
        admin_login = is_admin_phone(phone)

        # Non-admin students must send device_id
        # TEMPORARY LEGACY APP SUPPORT
        # Old app versions such as v3.5 may not send device_id.
        # Allow them for now, but do not apply device lock.
        # Remove this grace support after most students update.
        legacy_app_without_device_id = False

        if not admin_login and not device_id:
            legacy_app_without_device_id = True

        conn = get_db()
        c = conn.cursor()

        c.execute("""
            SELECT phone, is_paid, package, device_id, device_model, device_locked_at
            FROM users
            WHERE phone = %s
        """, (phone,))

        user = c.fetchone()

        if not user:
            release_db(conn)
            return jsonify({
                "success": False,
                "message": "Number not found. Please contact admin."
            }), 404

        db_phone, is_paid, package, saved_device_id, saved_device_model, device_locked_at = user

        if not is_paid:
            release_db(conn)
            return jsonify({
                "success": False,
                "message": "Payment not approved yet."
            }), 403

        # TEMPORARY: allow old app versions without device_id
        # This keeps v3.5 students working while you push the new APK.
        if legacy_app_without_device_id:
            DATABASE_POOL.putconn(conn)

            allowed_modules = get_allowed_modules_for_user(phone)

            return jsonify({
                "success": True,
                "phone": db_phone,
                "package": package,
                "allowed_modules": allowed_modules,
                "device_lock": {
                    "locked": False,
                    "legacy_mode": True,
                    "message": (
                        "Login allowed temporarily. "
                        "Please update your Arachis app to the latest version for secure access."
                    )
                },
                "warning": "Please update your Arachis app to the latest version."
            })

        # =========================
        # DEVICE LOCK SECURITY
        # =========================
        if not admin_login:

            # First successful login: bind this WhatsApp number to this device
            if not saved_device_id:
                c.execute("""
                    UPDATE users
                    SET device_id=%s,
                        device_model=%s,
                        device_locked_at=CURRENT_TIMESTAMP
                    WHERE phone=%s
                """, (device_id, device_model, phone))

                conn.commit()

                log_activity(
                    phone,
                    "device_lock_created",
                    f"{device_model} | {device_id[:12]}"
                )

            # Same device: allow login and refresh device model
            elif saved_device_id == device_id:
                c.execute("""
                    UPDATE users
                    SET device_model=%s
                    WHERE phone=%s
                """, (device_model, phone))

                conn.commit()

            # Different device: check if 30 days have passed
            else:
                c.execute("""
                    SELECT
                    CASE
                        WHEN device_locked_at IS NULL THEN TRUE
                        WHEN device_locked_at < NOW() - INTERVAL '30 DAYS' THEN TRUE
                        ELSE FALSE
                    END
                    FROM users
                    WHERE phone=%s
                """, (phone,))

                can_change_device = c.fetchone()[0]

                if can_change_device:
                    c.execute("""
                        UPDATE users
                        SET device_id=%s,
                            device_model=%s,
                            device_locked_at=CURRENT_TIMESTAMP
                        WHERE phone=%s
                    """, (device_id, device_model, phone))

                    conn.commit()

                    log_activity(
                        phone,
                        "device_lock_changed_after_30_days",
                        f"New: {device_model} | {device_id[:12]}"
                    )

                else:
                    release_db(conn)

                    log_activity(
                        phone,
                        "device_lock_blocked",
                        f"Attempted device: {device_model} | {device_id[:12]}"
                    )

                    return jsonify({
                        "success": False,
                        "message": (
                            "This WhatsApp number is already linked to another device for 30 days. "
                            "If you changed phone, please contact Arachis Admin to reset your device access."
                        ),
                        "device_locked": True,
                        "reset_required": True
                    }), 403

        # Track install/open after successful login
        if device_id:
            c.execute("""
                INSERT INTO app_installs (
                    device_id,
                    phone,
                    app_version,
                    device_model
                )
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (device_id)
                DO UPDATE SET
                    phone = COALESCE(NULLIF(EXCLUDED.phone, ''), app_installs.phone),
                    app_version = EXCLUDED.app_version,
                    device_model = EXCLUDED.device_model,
                    last_opened_at = CURRENT_TIMESTAMP,
                    open_count = app_installs.open_count + 1
            """, (
                device_id,
                phone,
                app_version,
                device_model
            ))

            conn.commit()

        release_db(conn)

        allowed_modules = get_allowed_modules_for_user(phone)

        return jsonify({
            "success": True,
            "phone": db_phone,
            "package": package,
            "allowed_modules": allowed_modules,
            "device_locked": False,
            "admin": admin_login
        })

    except Exception as e:
        print("MOBILE LOGIN ERROR:", e)
        return jsonify({
            "success": False,
            "message": "Server error. Please try again."
        }), 500

# ============================================================
# ADMIN LIVE TRAINING MANAGEMENT
# ============================================================
@app.route("/admin/live-training/add", methods=["POST"])
@requires_auth
def admin_live_training_add():

    title = request.form.get("title", "").strip()
    description = request.form.get("description", "").strip()
    scheduled_at_raw = request.form.get("scheduled_at", "").strip()
    video_url = request.form.get("video_url", "").strip()
    thumbnail_url = request.form.get("thumbnail_url", "").strip()
    language = request.form.get("language", "en").strip().lower()

    # Duration
    duration_minutes_raw = request.form.get(
        "duration_minutes",
        "120"
    ).strip()

    try:
        duration_minutes = int(duration_minutes_raw)
    except (TypeError, ValueError):
        duration_minutes = 120

    if duration_minutes <= 0:
        duration_minutes = 120

    if duration_minutes > 1440:
        duration_minutes = 1440

    if not title:
        return "Video title is required", 400

    if not video_url:
        return "Backblaze video file key is required", 400

    if language not in ["en", "sn"]:
        language = "en"

    # ========================================================
    # CONVERT ADMIN DATE/TIME FROM HARARE TIME TO UTC
    # ========================================================

    scheduled_at_db = None

    if scheduled_at_raw:

        try:
            # datetime-local gives us:
            # 2026-10-02T10:00
            #
            # We interpret that as Zimbabwe/Harare time.
            local_dt = datetime.strptime(
                scheduled_at_raw,
                "%Y-%m-%dT%H:%M"
            ).replace(
                tzinfo=HARARE_TZ
            )

            # Convert to UTC before storing in PostgreSQL
            scheduled_at_db = local_dt.astimezone(timezone.utc)

        except ValueError:
            return "Invalid scheduled date/time", 400

    # ========================================================
    # SAVE TRAINING
    # ========================================================

    conn = get_db()
    c = conn.cursor()

    c.execute("""
        INSERT INTO live_training_classes (
            title,
            description,
            scheduled_at,
            video_url,
            thumbnail_url,
            language,
            status,
            duration_minutes,
            created_by
        )
        VALUES (
            %s,
            %s,
            %s,
            %s,
            %s,
            %s,
            'draft',
            %s,
            'admin_dashboard'
        )
    """, (
        title,
        description,
        scheduled_at_db,
        video_url,
        thumbnail_url,
        language,
        duration_minutes
    ))

    conn.commit()
    release_db(conn)

    return redirect(url_for("admin_dashboard"))

@app.route("/admin/live-training/status/<int:class_id>/<status>")
@requires_auth
def admin_live_training_status(class_id, status):

    if status not in ["draft", "published", "archived"]:
        return "Invalid status", 400

    conn = get_db()
    c = conn.cursor()

    if status == "published":
        c.execute("""
            SELECT video_url
            FROM live_training_classes
            WHERE id=%s
        """, (class_id,))
        video_row = c.fetchone()
        if not video_row or not str(video_row[0] or "").strip():
            release_db(conn)
            return "Add a Backblaze video file key before publishing this video.", 400

    c.execute("""
        UPDATE live_training_classes
        SET
            status=%s,
            updated_at=CURRENT_TIMESTAMP
        WHERE id=%s
    """, (
        status,
        class_id
    ))

    conn.commit()
    release_db(conn)

    return redirect(url_for("admin_dashboard"))

@app.route("/admin/live-training/delete/<int:class_id>")
@requires_auth
def admin_live_training_delete(class_id):

    conn = get_db()
    c = conn.cursor()

    c.execute("""
        DELETE FROM live_training_classes
        WHERE id=%s
    """, (class_id,))

    conn.commit()
    release_db(conn)

    return redirect(url_for("admin_dashboard"))

@app.route("/api/mobile/marketplace/products", methods=["GET"])
def mobile_marketplace_products():
    try:
        category = request.args.get("category", "").strip()
        search = request.args.get("search", "").strip()

        conn = get_db()
        c = conn.cursor()

        if search:
            term = f"%{search}%"

            c.execute("""
                SELECT id, category, name, description, price, unit,
                       seller_name, seller_phone, seller_location,
                       image_url, image_media_id, status, created_at
                FROM marketplace_products
                WHERE status='active'
                AND (
                    LOWER(name) LIKE LOWER(%s)
                    OR LOWER(category) LIKE LOWER(%s)
                    OR LOWER(description) LIKE LOWER(%s)
                    OR LOWER(seller_location) LIKE LOWER(%s)
                )
                ORDER BY created_at DESC
                LIMIT 100
            """, (term, term, term, term))

        elif category:
            c.execute("""
                SELECT id, category, name, description, price, unit,
                       seller_name, seller_phone, seller_location,
                       image_url, image_media_id, status, created_at
                FROM marketplace_products
                WHERE status='active'
                AND LOWER(category)=LOWER(%s)
                ORDER BY created_at DESC
                LIMIT 100
            """, (category,))

        else:
            c.execute("""
                SELECT id, category, name, description, price, unit,
                       seller_name, seller_phone, seller_location,
                       image_url, image_media_id, status, created_at
                FROM marketplace_products
                WHERE status='active'
                ORDER BY created_at DESC
                LIMIT 100
            """)

        rows = c.fetchall()

        print(
            "MARKETPLACE PRODUCTS FOUND:",
            len(rows),
            "category=",
            category,
            "search=",
            search
        )

        release_db(conn)

        products = []

        for r in rows:
            product_id = r[0]
            image_url = r[9]
            image_media_id = r[10]

            # B2 objects remain private. Generate a temporary URL for the app.
            final_image_url = ""
            if image_url and str(image_url).startswith("b2://"):
                try:
                    object_key = get_b2_object_key(image_url)
                    final_image_url = get_b2_client().generate_presigned_url(
                        ClientMethod="get_object",
                        Params={
                            "Bucket": B2_BUCKET_NAME,
                            "Key": object_key
                        },
                        ExpiresIn=21600
                    )
                except Exception as signing_error:
                    print(
                        "MARKETPLACE IMAGE URL ERROR:",
                        type(signing_error).__name__,
                        str(signing_error)[:200]
                    )
            elif image_url:
                final_image_url = image_url

            products.append({
                "id": product_id,
                "category": r[1] or "",
                "name": r[2] or "",
                "description": r[3] or "",
                "price": r[4] or "Contact seller",
                "unit": r[5] or "",
                "seller_name": r[6] or "",
                "seller_phone": r[7] or "",
                "seller_location": r[8] or "",
                "image_url": final_image_url,
                "image_media_id": image_media_id or "",
                "status": r[11] or "",
                "created_at": str(r[12])
            })

        return jsonify({
            "success": True,
            "products": products
        })

    except Exception as e:
        print("MOBILE MARKETPLACE PRODUCTS ERROR:", e)

        return jsonify({
            "success": False,
            "message": "Failed to load marketplace products",
            "products": []
        }), 500


@app.route("/api/mobile/settings", methods=["GET", "POST"])
def mobile_account_settings():
    data = request.get_json(silent=True) or {}
    phone_raw = str(request.args.get("phone") or data.get("phone") or "").strip()
    device_id = str(request.args.get("device_id") or data.get("device_id") or "").strip()
    if not phone_raw:
        return jsonify({"success": False, "message": "WhatsApp phone number is required."}), 400
    phone = normalize_phone(phone_raw)
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("SELECT device_id FROM users WHERE phone=%s", (phone,))
        user = cur.fetchone()
        if not user:
            return jsonify({"success": False, "message": "Account not found."}), 404
        if not is_admin_phone(phone) and (not device_id or not user[0] or user[0] != device_id):
            return jsonify({"success": False, "message": "This device is not authorised for this account."}), 403

        if request.method == "POST":
            language = str(data.get("language", "")).strip().lower()
            updates = data.get("marketing_updates_enabled")
            if language and language not in ("english", "shona"):
                return jsonify({"success": False, "message": "Language must be english or shona."}), 400
            if updates is not None and not isinstance(updates, bool):
                return jsonify({"success": False, "message": "marketing_updates_enabled must be true or false."}), 400
            cur.execute("""
                INSERT INTO customer_profiles (phone, language, marketing_updates_enabled)
                VALUES (%s, COALESCE(NULLIF(%s, ''), 'english'), COALESCE(%s, TRUE))
                ON CONFLICT (phone) DO UPDATE SET
                    language = CASE WHEN %s = '' THEN customer_profiles.language ELSE %s END,
                    marketing_updates_enabled = COALESCE(%s, customer_profiles.marketing_updates_enabled),
                    updated_at = CURRENT_TIMESTAMP
            """, (phone, language, updates, language, language, updates))
            conn.commit()

        cur.execute("""
            SELECT COALESCE(language, 'english'), COALESCE(marketing_updates_enabled, TRUE)
            FROM customer_profiles WHERE phone=%s
        """, (phone,))
        row = cur.fetchone()
        return jsonify({"success": True, "settings": {
            "language": row[0] if row else "english",
            "marketing_updates_enabled": bool(row[1]) if row else True
        }})
    except Exception as e:
        conn.rollback()
        print("MOBILE SETTINGS ERROR:", type(e).__name__, str(e)[:250])
        return jsonify({"success": False, "message": "Could not load or save account settings."}), 500
    finally:
        release_db(conn)

@app.route("/")
def home():
    return "Arachis WhatsApp Bot Running"

"""ProSkill v3.30 Phase 1 backend patch.

Paste/import this patch into the deployed Flask app after `app`, `get_db`,
`release_db`, `requires_auth`, `normalize_phone`, `log_activity`, and `send_message`
are defined. Run migrations/20261216_v330_ecosystem_foundation.sql once first.
The source backend supplied for this project already uses PostgreSQL and Flask.
"""
import html as _html
import hmac as _hmac
import time as _time
import json as _json
from urllib.parse import quote as _urlquote


def _v330_authorized_mobile_device(phone, device_id):
    if is_admin_phone(phone):
        return True
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("SELECT device_id FROM users WHERE phone=%s", (phone,))
        row = cur.fetchone()
        return bool(row and row[0] and device_id and row[0] == device_id)
    finally:
        release_db(conn)


def _v330_profile_json(row):
    if not row:
        return None
    return {
        "business_name": row[0] or "", "business_category": row[1] or "",
        "city": row[2] or "", "province": row[3] or "", "description": row[4] or "",
        "products_manufactured": row[5] or "", "experience_level": row[6] or "",
        "public_visible": bool(row[7])
    }


@app.route("/api/mobile/suppliers", methods=["GET"])
def v330_mobile_suppliers():
    search = str(request.args.get("search", "")).strip()[:100]
    category = str(request.args.get("category", "")).strip()[:100]
    city = str(request.args.get("city", "")).strip()[:100]
    conn = None
    try:
        conn = get_db()
        cur = conn.cursor()
        sql = """
            SELECT s.id, s.business_name, s.description, s.phone, s.whatsapp_phone,
                   s.city, s.province, s.address, s.categories, s.delivery_available,
                   s.minimum_order_notes, s.verified, COUNT(p.id) AS products_count,
                   s.updated_at
            FROM suppliers s
            LEFT JOIN supplier_products p ON p.supplier_id=s.id AND p.status='active'
            WHERE s.status='active' AND s.verified=TRUE
        """
        args = []
        if search:
            sql += " AND (s.business_name ILIKE %s OR s.description ILIKE %s OR s.city ILIKE %s OR s.province ILIKE %s OR s.categories::text ILIKE %s)"
            term = f"%{search}%"
            args.extend([term, term, term, term, term])
        if category:
            sql += " AND s.categories::text ILIKE %s"
            args.append(f"%{category}%")
        if city:
            sql += " AND (s.city ILIKE %s OR s.province ILIKE %s)"
            args.extend([f"%{city}%", f"%{city}%"])
        sql += " GROUP BY s.id ORDER BY s.business_name ASC LIMIT 100"
        cur.execute(sql, tuple(args))
        rows = cur.fetchall()
        release_db(conn)
        result = []
        for r in rows:
            cats = r[8] or []
            if isinstance(cats, str):
                try: cats = _json.loads(cats)
                except Exception: cats = []
            result.append({
                "id": r[0], "business_name": r[1] or "", "description": r[2] or "",
                "phone": r[3] or "", "whatsapp_phone": r[4] or "", "city": r[5] or "",
                "province": r[6] or "", "address": r[7] or "", "categories": cats,
                "delivery_available": bool(r[9]), "minimum_order_notes": r[10] or "",
                "verified": bool(r[11]), "products_count": int(r[12] or 0),
                "updated_at": r[13].isoformat() if r[13] else ""
            })
        return jsonify({"success": True, "suppliers": result})
    except Exception as exc:
        try: release_db(conn)
        except Exception: pass
        print("V330 SUPPLIER LIST ERROR:", type(exc).__name__, str(exc)[:250])
        return jsonify({"success": False, "message": "Supplier directory is temporarily unavailable.", "suppliers": []}), 500


@app.route("/api/mobile/suppliers/<int:supplier_id>", methods=["GET"])
def v330_mobile_supplier_detail(supplier_id):
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("""
            SELECT id,business_name,description,phone,whatsapp_phone,city,province,address,
                   categories,delivery_available,minimum_order_notes,verified,updated_at
            FROM suppliers WHERE id=%s AND status='active' AND verified=TRUE
        """, (supplier_id,))
        r = cur.fetchone()
        if not r:
            return jsonify({"success": False, "message": "Supplier not found."}), 404
        cur.execute("""SELECT id,product_name,category,description,price_amount,currency_code,
                              price_unit,minimum_order_quantity,availability_status,price_updated_at
                       FROM supplier_products WHERE supplier_id=%s AND status='active'
                       ORDER BY category,product_name""", (supplier_id,))
        products = [{"id": p[0], "product_name": p[1], "category": p[2], "description": p[3],
                     "price_amount": float(p[4]) if p[4] is not None else None,
                     "currency_code": p[5], "price_unit": p[6], "minimum_order_quantity": p[7],
                     "availability_status": p[8], "price_updated_at": p[9].isoformat() if p[9] else ""}
                    for p in cur.fetchall()]
        cats = r[8] or []
        if isinstance(cats, str):
            try: cats = _json.loads(cats)
            except Exception: cats = []
        supplier = {"id": r[0], "business_name": r[1], "description": r[2], "phone": r[3],
                    "whatsapp_phone": r[4], "city": r[5], "province": r[6], "address": r[7],
                    "categories": cats, "delivery_available": bool(r[9]),
                    "minimum_order_notes": r[10], "verified": bool(r[11]),
                    "updated_at": r[12].isoformat() if r[12] else ""}
        return jsonify({"success": True, "supplier": supplier, "products": products})
    except Exception as exc:
        print("V330 SUPPLIER DETAIL ERROR:", type(exc).__name__, str(exc)[:250])
        return jsonify({"success": False, "message": "Could not load supplier details."}), 500
    finally:
        release_db(conn)


@app.route("/api/mobile/business/profile", methods=["GET", "PUT", "DELETE"])
def v330_mobile_business_profile():
    data = request.get_json(silent=True) or {}
    phone_raw = str(request.args.get("phone") or data.get("phone") or "").strip()
    device_id = str(request.args.get("device_id") or data.get("device_id") or "").strip()
    if not phone_raw or not device_id:
        return jsonify({"success": False, "message": "Phone and device ID are required."}), 400
    phone = normalize_phone(phone_raw)
    if not _v330_authorized_mobile_device(phone, device_id):
        return jsonify({"success": False, "message": "This device is not authorised for this account."}), 403
    conn = get_db()
    try:
        cur = conn.cursor()
        if request.method == "GET":
            cur.execute("""SELECT business_name,business_category,city,province,description,
                                  products_manufactured,experience_level,public_visible
                           FROM business_profiles WHERE phone=%s""", (phone,))
            row = cur.fetchone()
            return jsonify({"success": True, "profile": _v330_profile_json(row)})
        if request.method == "DELETE":
            cur.execute("DELETE FROM business_profiles WHERE phone=%s", (phone,))
            conn.commit()
            return jsonify({"success": True, "message": "Business profile deleted."})

        fields = {
            "business_name": str(data.get("business_name", "")).strip(),
            "business_category": str(data.get("business_category", "")).strip(),
            "city": str(data.get("city", "")).strip(),
            "province": str(data.get("province", "")).strip(),
            "description": str(data.get("description", "")).strip(),
            "products_manufactured": str(data.get("products_manufactured", "")).strip(),
            "experience_level": str(data.get("experience_level", "")).strip(),
        }
        limits = {"business_name":180,"business_category":100,"city":100,"province":100,
                  "description":1500,"products_manufactured":1000,"experience_level":80}
        for key, value in fields.items():
            if len(value) > limits[key]:
                return jsonify({"success": False, "message": key.replace('_',' ').title()+" is too long."}), 400
        if not fields["business_name"] or not fields["business_category"] or not fields["city"]:
            return jsonify({"success": False, "message": "Business name, category and city are required."}), 400
        public_visible = data.get("public_visible", False)
        if not isinstance(public_visible, bool):
            return jsonify({"success": False, "message": "public_visible must be true or false."}), 400
        cur.execute("""INSERT INTO business_profiles
            (phone,business_name,business_category,city,province,description,products_manufactured,experience_level,public_visible)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT (phone) DO UPDATE SET business_name=EXCLUDED.business_name,
            business_category=EXCLUDED.business_category,city=EXCLUDED.city,province=EXCLUDED.province,
            description=EXCLUDED.description,products_manufactured=EXCLUDED.products_manufactured,
            experience_level=EXCLUDED.experience_level,public_visible=EXCLUDED.public_visible,
            updated_at=CURRENT_TIMESTAMP
            RETURNING business_name,business_category,city,province,description,products_manufactured,experience_level,public_visible""",
            (phone, fields["business_name"], fields["business_category"], fields["city"], fields["province"],
             fields["description"], fields["products_manufactured"], fields["experience_level"], public_visible))
        profile = _v330_profile_json(cur.fetchone())
        conn.commit()
        return jsonify({"success": True, "profile": profile})
    except Exception as exc:
        conn.rollback()
        print("V330 BUSINESS PROFILE ERROR:", type(exc).__name__, str(exc)[:250])
        return jsonify({"success": False, "message": "Could not save business profile."}), 500
    finally:
        release_db(conn)


@app.route("/api/mobile/business-profiles", methods=["GET"])
def v330_public_business_profiles():
    search = str(request.args.get("search", "")).strip()[:100]
    conn = get_db()
    try:
        cur = conn.cursor()
        if search:
            term = f"%{search}%"
            cur.execute("""SELECT business_name,business_category,city,province,description,products_manufactured,experience_level
                           FROM business_profiles WHERE public_visible=TRUE AND
                           (business_name ILIKE %s OR business_category ILIKE %s OR city ILIKE %s OR province ILIKE %s OR products_manufactured ILIKE %s)
                           ORDER BY business_name LIMIT 100""", (term,term,term,term,term))
        else:
            cur.execute("""SELECT business_name,business_category,city,province,description,products_manufactured,experience_level
                           FROM business_profiles WHERE public_visible=TRUE ORDER BY business_name LIMIT 100""")
        rows = cur.fetchall()
        return jsonify({"success": True, "profiles": [{"business_name":r[0],"business_category":r[1],"city":r[2],"province":r[3],"description":r[4],"products_manufactured":r[5],"experience_level":r[6]} for r in rows]})
    except Exception as exc:
        print("V330 PUBLIC BUSINESS DIRECTORY ERROR:", type(exc).__name__, str(exc)[:200])
        return jsonify({"success": False, "message": "Business directory is temporarily unavailable.", "profiles": []}), 500
    finally:
        release_db(conn)


@app.route("/admin/devices", methods=["GET"])
@requires_auth
def v330_admin_devices():
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("""SELECT ai.phone, ai.device_model, ai.app_version, ai.first_opened_at,
                              ai.last_opened_at, ai.open_count, ai.device_id, u.device_id
                       FROM app_installs ai LEFT JOIN users u ON u.phone=ai.phone
                       ORDER BY ai.last_opened_at DESC NULLS LAST LIMIT 500""")
        rows = cur.fetchall()
    finally:
        release_db(conn)
    body = ["<!doctype html><html><head><meta name='viewport' content='width=device-width,initial-scale=1'><title>ProSkill Device Management</title>",
            "<style>body{font:15px Arial;margin:20px;background:#f5f7fa;color:#172033}h1{color:#12304a}table{border-collapse:collapse;width:100%;background:white}th,td{padding:10px;border:1px solid #ddd;text-align:left}th{background:#e8eef3}form{margin:0}.btn{background:#9b2c2c;color:white;border:0;padding:8px 12px;border-radius:5px}</style></head><body>",
            "<h1>ProSkill Device Management</h1><p>Device history is retained. Resetting clears only the user's current device lock; it does not remove payments, course access or certificates.</p><table><thead><tr><th>Phone</th><th>Device model</th><th>App version</th><th>First registered</th><th>Last opened</th><th>Opens</th><th>Link status</th><th>Action</th></tr></thead><tbody>"]
    for row in rows:
        phone, model, version, first_seen, last_seen, opens, install_id, current_id = row
        linked = bool(install_id and current_id and install_id == current_id)
        safe_phone = _html.escape(str(phone or ""), quote=True)
        body.append("<tr><td>"+safe_phone+"</td><td>"+_html.escape(str(model or "—"))+"</td><td>"+_html.escape(str(version or "—"))+"</td><td>"+_html.escape(str(first_seen or "—"))+"</td><td>"+_html.escape(str(last_seen or "—"))+"</td><td>"+str(int(opens or 0))+"</td><td>"+("Current linked device" if linked else "Historical / not current")+"</td><td>")
        if phone:
            body.append("<form method='post' action='/admin/reset-device/"+_urlquote(str(phone), safe='')+"'><input type='hidden' name='confirm_token' value='"+_v330_reset_token(str(phone))+"'><button class='btn' type='submit' onclick=\"return confirm('Reset this student device lock?')\">Reset device</button></form>")
        body.append("</td></tr>")
    body.append("</tbody></table></body></html>")
    return "".join(body)


def _v330_reset_token(phone):
    expiry = int(_time.time()) + 600
    payload = phone + "|" + str(expiry)
    secret = (ADMIN_PASSWORD or "").encode("utf-8")
    signature = _hmac.new(secret, payload.encode("utf-8"), "sha256").hexdigest()
    return str(expiry) + "." + signature


def _v330_valid_reset_token(phone, token):
    try:
        expiry_raw, signature = token.split(".", 1)
        expiry = int(expiry_raw)
        if expiry < int(_time.time()) or expiry > int(_time.time()) + 660:
            return False
        payload = phone + "|" + str(expiry)
        expected = _hmac.new((ADMIN_PASSWORD or "").encode("utf-8"), payload.encode("utf-8"), "sha256").hexdigest()
        return _hmac.compare_digest(signature, expected)
    except Exception:
        return False


@app.route("/admin/reset-device/<path:phone>", methods=["GET", "POST"])
@requires_auth
def v330_admin_reset_device(phone):
    phone = normalize_phone(_html.unescape(phone))
    if request.method == "GET":
        token = _v330_reset_token(phone)
        return ("<!doctype html><html><body style='font:16px Arial;margin:40px'>"
                "<h2>Confirm device reset</h2><p>Reset the current device lock for " + _html.escape(phone) + "?</p>"
                "<form method='post'><input type='hidden' name='confirm_token' value='" + token + "'>"
                "<button type='submit'>Confirm reset</button> <a href='/admin/devices'>Cancel</a></form></body></html>")
    if not _v330_valid_reset_token(phone, str(request.form.get("confirm_token", ""))):
        return "Invalid or expired confirmation. Return to Device Management and try again.", 400
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("UPDATE users SET device_id=NULL, device_model=NULL, device_locked_at=NULL WHERE phone=%s", (phone,))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        release_db(conn)
    log_activity(phone, "device_lock_reset", "admin_v330")
    try:
        send_message(phone, "Your ProSkill app device access has been reset. You can now sign in on your new phone.")
    except Exception as exc:
        print("DEVICE RESET NOTIFICATION ERROR:", type(exc).__name__)
    return redirect(url_for("v330_admin_devices"))


# Admin supplier CRUD: only admins can create or change suppliers. New records start pending.
@app.route("/admin/api/suppliers", methods=["POST"])
@requires_auth
def v330_admin_create_supplier():
    data = request.get_json(silent=True) or {}
    name = str(data.get("business_name", "")).strip()
    if not name or len(name) > 180:
        return jsonify({"success": False, "message": "A business name of 1–180 characters is required."}), 400
    delivery = data.get("delivery_available", False)
    if not isinstance(delivery, bool):
        return jsonify({"success": False, "message": "delivery_available must be true or false."}), 400
    cats = data.get("categories", [])
    if not isinstance(cats, list) or len(cats) > 30 or not all(isinstance(x, str) and len(x) <= 100 for x in cats):
        return jsonify({"success": False, "message": "categories must be a list of short text values."}), 400
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("""INSERT INTO suppliers (business_name,description,phone,whatsapp_phone,city,province,address,categories,delivery_available,minimum_order_notes,status,verified)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s,%s,'pending',FALSE) RETURNING id""",
            (name, str(data.get("description", ""))[:2000], str(data.get("phone", ""))[:40], str(data.get("whatsapp_phone", ""))[:40],
             str(data.get("city", ""))[:100], str(data.get("province", ""))[:100], str(data.get("address", ""))[:500],
             _json.dumps(cats), delivery, str(data.get("minimum_order_notes", ""))[:500]))
        supplier_id = cur.fetchone()[0]
        conn.commit()
        return jsonify({"success": True, "supplier_id": supplier_id, "status": "pending", "verified": False}), 201
    except Exception as exc:
        conn.rollback()
        print("V330 CREATE SUPPLIER ERROR:", type(exc).__name__, str(exc)[:200])
        return jsonify({"success": False, "message": "Could not create supplier."}), 500
    finally:
        release_db(conn)


@app.route("/admin/api/suppliers/<int:supplier_id>/products", methods=["POST"])
@requires_auth
def v330_admin_create_supplier_product(supplier_id):
    data = request.get_json(silent=True) or {}
    name = str(data.get("product_name", "")).strip()
    if not name or len(name) > 180:
        return jsonify({"success": False, "message": "A product name of 1–180 characters is required."}), 400
    amount = data.get("price_amount")
    if amount in (None, ""):
        amount = None
    else:
        try:
            amount = float(amount)
            if amount < 0 or amount > 100000000:
                raise ValueError()
        except (TypeError, ValueError):
            return jsonify({"success": False, "message": "price_amount must be a non-negative number or null."}), 400
    availability = str(data.get("availability_status", "available")).lower()
    if availability not in ("available", "limited", "out_of_stock", "on_request"):
        return jsonify({"success": False, "message": "Invalid availability_status."}), 400
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("SELECT id FROM suppliers WHERE id=%s", (supplier_id,))
        if not cur.fetchone():
            return jsonify({"success": False, "message": "Supplier not found."}), 404
        cur.execute("""INSERT INTO supplier_products
            (supplier_id,product_name,category,description,price_amount,currency_code,price_unit,minimum_order_quantity,availability_status,price_updated_at,status)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,CASE WHEN %s::numeric IS NULL THEN NULL ELSE CURRENT_TIMESTAMP END,'active')
            RETURNING id""",
            (supplier_id, name, str(data.get("category", ""))[:100], str(data.get("description", ""))[:1500],
             amount, str(data.get("currency_code", "USD"))[:8], str(data.get("price_unit", ""))[:60],
             str(data.get("minimum_order_quantity", ""))[:100], availability, amount))
        product_id = cur.fetchone()[0]
        conn.commit()
        return jsonify({"success": True, "product_id": product_id}), 201
    except Exception as exc:
        conn.rollback()
        print("V330 CREATE SUPPLIER PRODUCT ERROR:", type(exc).__name__, str(exc)[:200])
        return jsonify({"success": False, "message": "Could not create supplier product."}), 500
    finally:
        release_db(conn)


@app.route("/admin/api/suppliers/<int:supplier_id>/status", methods=["POST"])
@requires_auth
def v330_admin_supplier_status(supplier_id):
    data = request.get_json(silent=True) or {}
    status = str(data.get("status", "")).lower()
    if status not in ("pending", "active", "suspended", "rejected"):
        return jsonify({"success": False, "message": "Invalid supplier status."}), 400
    verified = data.get("verified", status == "active")
    if not isinstance(verified, bool):
        return jsonify({"success": False, "message": "verified must be true or false."}), 400
    if status != "active": verified = False
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("UPDATE suppliers SET status=%s,verified=%s,updated_at=CURRENT_TIMESTAMP WHERE id=%s RETURNING id", (status, verified, supplier_id))
        row = cur.fetchone()
        conn.commit()
        if not row: return jsonify({"success": False, "message": "Supplier not found."}), 404
        return jsonify({"success": True, "supplier_id": supplier_id, "status": status, "verified": verified})
    except Exception as exc:
        conn.rollback()
        print("V330 SUPPLIER STATUS ERROR:", type(exc).__name__)
        return jsonify({"success": False, "message": "Could not update supplier status."}), 500
    finally:
        release_db(conn)


try:
    init_db()
    auto_sync_lessons()
    seed_prices()
    seed_marketplace_products()
    print("Startup successful")
except Exception as e:
    print("Startup error:", e)

@app.route("/test-template")
def test_template():

    phone = "+263773208904"  # ⚠️ NOT your bot number

    print("🚀 TEST TEMPLATE TRIGGERED")

    send_template(phone, "reactivate_training")

    return "Template sent"

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))


































































































































































































































































































































































































































































































































      
           





































































































































































































































































































































































































































































































































































































































































































































































































































































































































































































































































      
           


































































































































































































































































































































































































































































































































































































































































































































































































































































































































































































































































      
           





































































































































































































































































































































































































































































































































































































































































































































































































































































































































































































































































      
           


































































































































































































































































































































































































































































































































































































































































































































































































































































































































































































































































      
           





































































































































































































































































































































































































































































































































































































































































































































































































































































































































































































































































      
           































































































































































































































































































































































































































































































































