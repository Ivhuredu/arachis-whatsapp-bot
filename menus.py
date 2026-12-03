from config import *

from services import *

def build_marketplace_home(phone):
    featured = get_featured_products(5)

    save_marketplace_temp(
        phone,
        "featured:" + ",".join([str(p[0]) for p in featured])
    )

    text = (
        "🛒 *ARACHIS MARKETPLACE*\n\n"
        "Buy and sell ingredients, packaging, tools and services used by Arachis students.\n\n"
        "📂 *CATEGORIES*\n"
        "1️⃣ Beverages\n"
        "2️⃣ Detergents\n"
        "3️⃣ Spices\n"
        "4️⃣ Advanced Products\n"
        "5️⃣ Packaging\n"
        "6️⃣ Machinery and Tools\n"
        "7️⃣ Branding and Labels\n\n"
        "🔎 Type *SEARCH* to search for a product.\n"
        "🛒 Type *CART* to view selected products.\n"
        "📤 Type *SELL* to upload your product for sale.\n\n"
    )

    if featured:
        text += "⭐ *FEATURED PRODUCTS*\n"
        for i, p in enumerate(featured, start=1):
            product_id, name, category, price, unit, location = p
            text += f"P{i}. {name} - {price} {unit} | {location}\n"

        text += "\nReply with category number or featured product code, e.g. *P1*.\n"

    text += "\n↩ Type *MENU* to go back."

    return text

# =========================
# MENUS
# =========================
def main_menu(user=None):
    """
    Main conversational dashboard.
    AI-first, task-oriented navigation.
    """

    name = ""

    if user:
        name = (
            user.get("full_name")
            or user.get("name")
            or ""
        )

    greeting = (
        f"👋 Hello *{name}*!\n\n"
        if name
        else
        "👋 Hello!\n\n"
    )

    return (
        "🏠 *ARACHIS MANUFACTURING AI*\n\n"

        + greeting +

        "I'm your virtual manufacturing and business assistant.\n\n"

        "*How can I help you today?*\n\n"

        "1️⃣ I want to *learn manufacturing*\n"
        "2️⃣ I want to *make a product*\n"
        "3️⃣ I want to *grow my business*\n"
        "4️⃣ I want to *buy or sell*\n"
        "5️⃣ I need *business tools*\n"
        "6️⃣ *My account*\n\n"

        "🤖 *Or simply ask me your question naturally.*\n\n"

        "*For example:*\n"
        "• How do I make dishwash?\n"
        "• Calculate a 200L batch.\n"
        "• Find SLES suppliers in Harare.\n"
        "• When is the next practical training?\n"
        "• Help me start a business with $100.\n\n"

        "💡 You can type *MENU* anytime to return here."
    )

def build_learn_menu():
    return (
        "📚 *MY LEARNING*\n\n"

        "Welcome to your Arachis learning centre.\n\n"

        "Choose an option:\n\n"

        "1️⃣ Open My Lessons\n"
        "2️⃣ Ask AI Trainer\n"
        "3️⃣ Practical Training\n"
        "4️⃣ Download Arachis App\n"
        "5️⃣ Upgrade My Training\n\n"

        "💬 You can also ask naturally:\n"
        "• Continue my Pine Gel lesson.\n"
        "• Explain CMC.\n"
        "• Test my knowledge.\n"
        "• When is the next practical training?\n\n"

        "↩ Type *MENU* to return."
    )

def build_manufacture_menu():
    return (
        "🏭 *MAKE A PRODUCT*\n\n"

        "What would you like to do?\n\n"

        "1️⃣ Product Formulas\n"
        "2️⃣ Batch Calculator\n"
        "3️⃣ Troubleshoot a Product\n"
        "4️⃣ Quality Control\n"
        "5️⃣ Analyse a Product Photo\n"
        "6️⃣ Ingredients Guide\n\n"

        "💬 Or ask:\n"
        "• My bleach is separating.\n"
        "• Calculate a 250L batch.\n"
        "• Analyse this product.\n\n"

        "↩ Type *MENU* to return."
    )

def build_business_menu():
    return (
        "💼 *GROW MY BUSINESS*\n\n"

        "How can I help your business?\n\n"

        "1️⃣ Start a Manufacturing Business\n"
        "2️⃣ Pricing & Profit\n"
        "3️⃣ Marketing & Advertising\n"
        "4️⃣ Branding\n"
        "5️⃣ Business Advisor\n"
        "6️⃣ Funding & Growth\n\n"

        "💬 Or ask:\n"
        "• Help me start with $100.\n"
        "• Price my dishwash.\n"
        "• Create a Facebook advert.\n\n"

        "↩ Type *MENU* to return."
    )

def build_marketplace_menu():
    return (
        "🛒 *BUY OR SELL*\n\n"

        "Choose an option:\n\n"

        "1️⃣ Buy Ingredients\n"
        "2️⃣ Find Suppliers\n"
        "3️⃣ Sell My Products\n"
        "4️⃣ Packaging\n"
        "5️⃣ Machinery & Equipment\n"
        "6️⃣ My Marketplace\n\n"

        "💬 Or ask:\n"
        "• Find SLES in Harare.\n"
        "• I want to sell Pine Gel.\n"
        "• Where can I buy bottles?\n\n"

        "↩ Type *MENU* to return."
    )

def build_tools_menu():
    return (
        "🧰 *BUSINESS TOOLS*\n\n"

        "Choose a tool:\n\n"

        "1️⃣ Profit Calculator\n"
        "2️⃣ Batch Calculator\n"
        "3️⃣ Unit Converter\n"
        "4️⃣ Product Costing\n"
        "5️⃣ AI Assistant\n"
        "6️⃣ Downloads\n\n"

        "💬 Or ask:\n"
        "• Calculate my profit.\n"
        "• Convert litres to kilograms.\n\n"

        "↩ Type *MENU* to return."
    )

def build_account_menu():
    return (
        "👤 *MY ACCOUNT*\n\n"

        "Manage your account:\n\n"

        "1️⃣ My Dashboard\n"
        "2️⃣ My Subscription\n"
        "3️⃣ Upgrade My Plan\n"
        "4️⃣ Payment History\n"
        "5️⃣ Downloads\n"
        "6️⃣ Settings\n\n"

        "💬 Or ask:\n"
        "• What package do I have?\n"
        "• Upgrade my account.\n\n"

        "↩ Type *MENU* to return."
    )

def build_student_dashboard(phone):

    user = get_user(phone)

    package = (user.get("package") or "Guest").title()

    if package == "Guest":
        role = "Guest"
    else:
        role = "Student"

    lessons = get_unlocked_lesson_count(phone)

    return (
        "🎓 *STUDENT DASHBOARD*\n\n"

        f"👤 Role: *{role}*\n"
        f"📦 Package: *{package}*\n"
        f"📚 Unlocked Lessons: *{lessons}*\n\n"

        "Choose an option:\n\n"

        "1️⃣ Open My Lessons\n"
        "2️⃣ Ask AI Trainer\n"
        "3️⃣ Practical Training\n"
        "4️⃣ Download App\n"
        "5️⃣ Upgrade My Training\n\n"

        "💬 Ask me anything about your lessons.\n\n"

        "↩ Type *MENU* to return."
    )

def build_open_lessons_menu(phone):

    user = get_user(phone)

    package = (
        user.get("package")
        or "Guest"
    ).title()

    return (

        "📱 *OPEN MY LESSONS*\n\n"

        "You can now study your unlocked lessons directly in WhatsApp "
        "or use the Android app.\n\n"

        f"📦 Package: *{package}*\n\n"

        "Choose an option:\n\n"

        "1️⃣ Browse Lessons on WhatsApp\n"
        "2️⃣ Download Latest App\n"
        "3️⃣ I Can't Access My Lessons\n"
        "4️⃣ Ask AI Trainer\n\n"

        "↩ Type *MENU* to return."
    )

# ==========================================
# CONTINUE MY LEARNING
# ==========================================

def build_student_dashboard(phone):

    user = get_user(phone)

    package = "Guest"

    if user:
        package = (user.get("package") or "Guest").title()

    lessons = get_unlocked_modules(phone)

    lesson_count = len(lessons)

    text = (
        "📚 *YOUR LEARNING*\n\n"

        f"🎓 Package: *{package}*\n"

        f"📖 Unlocked Lessons: *{lesson_count}*\n\n"

        "📱 Continue your learning inside the *Arachis Business App*.\n\n"

        "Need help understanding a lesson?\n\n"

        "You can ask me questions like:\n"

        "• Explain SLES.\n"
        "• Why is my Pine Gel separating?\n"
        "• Test me on Dishwash.\n"
        "• Calculate a 100L batch.\n\n"

        "📲 Type *APP* to open the app.\n"

        "↩ Type *MENU* to return."
    )

    return text

# ==========================================
# ALL COURSES
# ==========================================

def build_courses_menu():

    return (
        "📚 *ALL COURSES*\n\n"

        "Choose a department:\n\n"

        "1️⃣ Detergent Manufacturing\n"
        "2️⃣ Drinks Manufacturing\n"
        "3️⃣ Spices & Seasonings\n"
        "4️⃣ Advanced Manufacturing\n"
        "5️⃣ Business Training\n\n"

        "Reply with a number.\n\n"

        "↩ Type *BACK* to return."
    )

# ==========================================
# COURSE LISTS
# ==========================================

def build_course_list(choice):

    courses = {

        "1": [
            "Dishwash",
            "Foam Bath",
            "Liquid Laundry Soap",
            "Fabric Softener",
            "Thick Bleach",
            "Pine Gel",
            "Petroleum Jelly",
            "Car Shampoo",
            "Engine Cleaner",
            "Tyre Polish",
            "Tile Cleaner"
            "Perfume"
            "Metal Degreaser"
            "Floor Polish"
            "Paste Shoe Polish"
            "Liquid Shoe Polish"
            "Hair Shampoo"
            "Hair Conditioner"
            "Bath Soap"
            "Laundry Bar"
            "Floor Glaze"
            "Washing Powder"
            "Scouring Powder"
            "Roll On"
        ],

        "2": [
            "Orange Drink",
            "Freezits",
            "Baobab Drink",
            "Universal Cordial",
            "Ice Cream"
            "Cream Soda"
            "Juice Cascade"
            "Low Cost Orange Drink"
            "Low Cost Raspberry Drink"
            "Raspberry Drink"
            
        ],

        "3": [
            "Chicken Spice",
            "Beef Spice",
            "Mixed Spice",
            "Tea Masala",
            "Rice Spice"
        ],

        "4": [
            "Body Cream",
            "Lotion",
            "Paint",
            "Glue",
            "Peanut Butter",
            "Yoghurt",
            "Biscuits"
        ],

        "5": [
            "Business Startup",
            "Pricing",
            "Marketing",
            "Branding",
            "Record Keeping"
        ]

    }

    if choice not in courses:
        return "Invalid choice."

    text = "📚 *AVAILABLE LESSONS*\n\n"

    for lesson in courses[choice]:
        text += f"• {lesson}\n"

    text += (
        "\n📱 These lessons are available inside the "
        "*Arachis Business App*.\n\n"
        "Type *APP* to continue learning.\n"
        "↩ Type *BACK* to return."
    )

    return text

def build_business_courses():

    return (
        "💼 *BUSINESS COURSES*\n\n"

        "Available lessons:\n\n"

        "1️⃣ Starting a Manufacturing Business\n"
        "2️⃣ Product Pricing\n"
        "3️⃣ Marketing & Advertising\n"
        "4️⃣ Branding\n"
        "5️⃣ Customer Service\n"
        "6️⃣ Record Keeping\n\n"

        "📱 These lessons are available in the "
        "*Arachis Business App*.\n\n"

        "Type *APP* to continue learning.\n"
        "↩ Type *BACK* to return."
    )
# ==========================================
# ACCOUNT DASHBOARD
# ==========================================

def build_account_dashboard(phone):

    user = get_user(phone)

    package = "Guest"

    if user:
        package = (user.get("package") or "Guest").title()

    lessons = len(get_unlocked_modules(phone))

    ai_today = 0

    training = "Check Learn → Practical Training"

    text = (
        "👤 *MY ARACHIS ACCOUNT*\n\n"

        f"🎓 Package: *{package}*\n\n"

        f"📚 Lessons Unlocked: *{lessons}*\n\n"

        f"🤖 AI Questions Today: *{ai_today}*\n\n"

        f"🎓 Next Training:\n{training}\n\n"

        "━━━━━━━━━━━━━━━━━━\n\n"

        "1️⃣ My Subscription\n"
        "2️⃣ Upgrade My Plan\n"
        "3️⃣ Payment History\n"
        "4️⃣ My Certificates\n"
        "5️⃣ Open Arachis App\n"
        "6️⃣ Settings\n\n"

        "↩ Type *MENU* to return."
    )

    return text

def build_subscription_details(phone):
    """Show the student's current package and the access data stored for the account."""
    user = get_user(phone)

    if not user:
        return (
            "📦 *MY SUBSCRIPTION*\n\n"
            "We could not find an account linked to this WhatsApp number.\n"
            "Please contact support so we can check your registration.\n\n"
            "↩ Type *BACK* to return."
        )

    package = (user.get("package") or "Guest").replace("_", " ").title()
    is_paid = bool(user.get("is_paid"))
    payment_status = (user.get("payment_status") or "none").replace("_", " ").title()

    if is_paid:
        subscription_status = "Active"
    elif payment_status.lower() in ("pending", "processing", "sent"):
        subscription_status = "Payment Pending"
    else:
        subscription_status = "Not Active"

    lessons = len(get_unlocked_modules(phone))

    return (
        "📦 *MY SUBSCRIPTION*\n\n"
        f"🎓 Package: *{package}*\n"
        f"📌 Access status: *{subscription_status}*\n"
        f"💳 Payment status: *{payment_status}*\n"
        f"📚 Unlocked lessons: *{lessons}*\n\n"
        "ℹ️ Your account currently does not store a subscription expiry date, "
        "so no expiry date can be displayed here.\n\n"
        "To access more training, choose *Upgrade My Plan* from My Account.\n\n"
        "↩ Type *BACK* to return."
    )


def build_payment_history(phone):
    """Format recorded Paynow transactions for WhatsApp."""
    transactions = get_payment_history(phone, limit=10)
    if not transactions:
        return (
            "📜 *PAYMENT HISTORY*\n\n"
            "No Paynow transactions are recorded for this WhatsApp number yet.\n\n"
            "Payments made manually or outside the app may not appear here.\n\n"
            "↩ Type *BACK* to return to My Account."
        )
    lines = ["📜 *PAYMENT HISTORY*", "", "Your latest recorded Paynow transactions:", ""]
    for item in transactions:
        package = item["package"].replace("_", " ").title() or "Training"
        status = item["status"].replace("_", " ").title()
        method = item["method"].replace("_", " ").title() or "Paynow"
        date_text = item["created_at"].replace("T", " ")[:16] or "Date unavailable"
        lines.extend([
            f"💳 *${item['amount']:.2f} — {package}*",
            f"📌 Status: *{status}*",
            f"🏦 Method: {method}",
            f"📅 Date: {date_text}",
            f"🔖 Ref: {item['reference']}",
            ""
        ])
    lines.extend([
        "ℹ️ This list contains Paynow transactions recorded by the platform. Manual or external payments may not appear.",
        "",
        "↩ Type *BACK* to return to My Account."
    ])
    return "\n".join(lines)

def build_certificates_message(phone):
    """Show certificates formally issued to the student."""
    certificates = get_student_certificates(phone, limit=10)
    if not certificates:
        return (
            "🏆 *MY CERTIFICATES*\n\n"
            "There are no certificates issued to this WhatsApp number yet.\n\n"
            "Certificates are added after an authorised trainer or administrator verifies eligibility and issues them. Registration or payment alone does not create a certificate.\n\n"
            "↩ Type *BACK* to return to My Account."
        )
    lines = ["🏆 *MY CERTIFICATES*", "", "Your issued certificates:", ""]
    for item in certificates:
        lines.extend([
            f"🎓 *{item['course_name']}*",
            f"👤 {item['student_name']}",
            f"🔖 Certificate No: {item['certificate_number']}",
            f"📅 Issued: {item['issued_on'] or 'Date not recorded'}",
            f"📄 Download: {item['certificate_url']}",
            ""
        ])
    lines.extend(["Only certificates marked as issued are shown.", "", "↩ Type *BACK* to return to My Account."])
    return "\n".join(lines)


def build_payment_menu():

    return (
        "💳 *ARACHIS TRAINING PACKAGES*\n\n"

        "1️⃣ Basic Training - $5\n"
        "   ✔ Starter manufacturing lessons\n\n"

        "2️⃣ Premium Training - $10\n"
        "   ✔ Complete manufacturing course\n"
        "   ✔ AI Assistant\n\n"

        "3️⃣ Custom Package\n"
        "   ✔ $2 per formula\n\n"

        "4️⃣ Advanced Manufacturing - $20\n\n"

        "5️⃣ Spices & Seasonings - $10\n\n"

        "Reply with 1, 2, 3, 4 or 5."
    )
# ==========================================
# PRACTICAL TRAINING MENU
# ==========================================

def build_training_menu():

    return (
        "🎓 *PRACTICAL TRAINING*\n\n"

        "1️⃣ View Upcoming Training\n"
        "2️⃣ Register for Training\n"
        "3️⃣ My Registration Status\n"
        "4️⃣ Training FAQs\n\n"

        "↩ Reply *MENU* to return."
    )




