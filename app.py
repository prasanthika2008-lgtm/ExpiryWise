
import os
import sqlite3
import csv
import io
from datetime import date
from functools import wraps

import requests

from flask import (
    Flask, jsonify, redirect, render_template,
    request, url_for, flash, Response, abort
)

from flask_login import (
    LoginManager, login_user, logout_user,
    login_required, current_user, UserMixin
)

from flask_wtf.csrf import CSRFProtect
from werkzeug.security import generate_password_hash, check_password_hash

from error_handlers import register_error_handlers
from recipes import get_recipe_ideas
from recommendation import get_recommendation, get_status


# ---------------- APP CONFIGURATION ----------------

app = Flask(__name__)

app.config["SECRET_KEY"] = os.environ.get(
    "SECRET_KEY", "development-only-change-this-secret"
)

app.config["MAX_CONTENT_LENGTH"] = 8 * 1024 * 1024

app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"

if os.environ.get("APP_ENV") == "production":
    if not os.environ.get("SECRET_KEY"):
        raise RuntimeError("SECRET_KEY must be configured in production.")
    app.config["SESSION_COOKIE_SECURE"] = True

csrf = CSRFProtect(app)

login_manager = LoginManager()
login_manager.init_app(app)
login_manager.login_view = "login"
login_manager.login_message = "Please log in to continue."

register_error_handlers(app)

DATABASE = os.environ.get("EXPIRYWISE_DB", "database.db")

CATEGORIES = [
    "Dairy", "Meat", "Fruits", "Vegetables",
    "Bakery", "Packaged", "Medicine", "Other"
]

SOON_DAYS = 5

BARCODE_IGNORED_MESSAGE = (
    "Product saved, but the barcode was invalid and was ignored."
)


# ---------------- DATABASE ----------------

def get_db():
    conn = sqlite3.connect(DATABASE)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def create_table():
    conn = get_db()

    conn.execute("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT NOT NULL UNIQUE,
            password_hash TEXT NOT NULL,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
    """)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS products (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            expiry_date TEXT NOT NULL
        )
    """)

    existing = {
        row["name"]
        for row in conn.execute("PRAGMA table_info(products)")
    }

    new_columns = {
        "category": "TEXT DEFAULT 'Other'",
        "quantity": "INTEGER DEFAULT 1",
        "barcode": "TEXT",
        "added_date": "TEXT",
        "user_id": "INTEGER REFERENCES users(id)",
        "usage_status": "TEXT DEFAULT 'Pending'",
        "action_date": "TEXT"
    }

    for column, ddl in new_columns.items():
        if column not in existing:
            conn.execute(
                f"ALTER TABLE products ADD COLUMN {column} {ddl}"
            )

    conn.commit()
    conn.close()


# ---------------- USER MODEL ----------------

class User(UserMixin):

    def __init__(self, user_id, username):
        self.id = str(user_id)
        self.username = username


@login_manager.user_loader
def load_user(user_id):

    conn = get_db()

    row = conn.execute(
        "SELECT id, username FROM users WHERE id = ?",
        (user_id,)
    ).fetchone()

    conn.close()

    if row:
        return User(row["id"], row["username"])

    return None


# ---------------- AUTHENTICATION ----------------

def register_user(username, password):

    username = username.strip()

    if len(username) < 3 or len(username) > 30:
        return False, "Username must contain 3 to 30 characters."

    if not username.replace("_", "").isalnum():
        return False, "Username can contain letters, numbers and underscores."

    if len(password) < 8:
        return False, "Password must contain at least 8 characters."

    conn = get_db()

    try:
        # Preserve old products by assigning them to the first account.
        user_count = conn.execute(
            "SELECT COUNT(*) FROM users"
        ).fetchone()[0]

        password_hash = generate_password_hash(password)

        cursor = conn.execute(
            """
            INSERT INTO users (username, password_hash)
            VALUES (?, ?)
            """,
            (username, password_hash)
        )

        new_user_id = cursor.lastrowid

        if user_count == 0:
            conn.execute(
                "UPDATE products SET user_id = ? WHERE user_id IS NULL",
                (new_user_id,)
            )

        conn.commit()

        return True, "Registration successful."

    except sqlite3.IntegrityError:
        conn.rollback()
        return False, "Username already exists."

    finally:
        conn.close()


def verify_user(username, password):

    conn = get_db()

    row = conn.execute(
        """
        SELECT id, username, password_hash
        FROM users
        WHERE username = ?
        """,
        (username.strip(),)
    ).fetchone()

    conn.close()

    if row and check_password_hash(row["password_hash"], password):
        return User(row["id"], row["username"])

    return None


@app.route("/register", methods=["GET", "POST"])
def register():

    if current_user.is_authenticated:
        return redirect(url_for("index"))

    error = None

    if request.method == "POST":

        username = request.form.get("username", "")
        password = request.form.get("password", "")

        success, message = register_user(username, password)

        if success:
            flash(message, "success")
            return redirect(url_for("login"))

        error = message

    return render_template("register.html", error=error)


@app.route("/login", methods=["GET", "POST"])
def login():

    if current_user.is_authenticated:
        return redirect(url_for("index"))

    error = None

    if request.method == "POST":

        username = request.form.get("username", "")
        password = request.form.get("password", "")

        user = verify_user(username, password)

        if user:
            login_user(user)
            return redirect(url_for("index"))

        error = "Invalid username or password."

    return render_template("login.html", error=error)


@app.route("/logout", methods=["POST"])
@login_required
def logout():

    logout_user()

    flash("You have been logged out.", "success")

    return redirect(url_for("login"))


# ---------------- VALIDATION ----------------

def validate_product(form):

    name = (form.get("name") or "").strip()
    expiry_raw = (form.get("expiry_date") or "").strip()
    category = form.get("category") or "Other"
    barcode = (form.get("barcode") or "").strip() or None

    barcode_ignored = False

    if not name:
        return None, "Product name is required."

    if len(name) > 100:
        return None, "Product name must be 100 characters or fewer."

    try:
        expiry = date.fromisoformat(expiry_raw)
    except ValueError:
        return None, "Please enter a valid expiry date."

    if expiry.year < 2000 or expiry.year > 2100:
        return None, "Expiry date looks wrong."

    if category not in CATEGORIES:
        category = "Other"

    try:
        quantity = int(form.get("quantity") or 1)
    except ValueError:
        return None, "Quantity must be a whole number."

    if not 1 <= quantity <= 999:
        return None, "Quantity must be between 1 and 999."

    if barcode and (not barcode.isdigit() or len(barcode) > 14):
        barcode = None
        barcode_ignored = True

    return {
        "name": name,
        "expiry_date": expiry.isoformat(),
        "category": category,
        "quantity": quantity,
        "barcode": barcode,
        "barcode_ignored": barcode_ignored
    }, None


# ---------------- PRODUCT PROCESSING ----------------

def get_products(user_id=None):

    if user_id is None:
        if not current_user.is_authenticated:
            return []
        user_id = int(current_user.get_id())

    conn = get_db()

    rows = conn.execute(
        """
        SELECT * FROM products
        WHERE user_id = ?
        ORDER BY expiry_date
        """,
        (user_id,)
    ).fetchall()

    conn.close()

    products = []
    today = date.today()

    for row in rows:

        try:
            expiry = date.fromisoformat(row["expiry_date"])
        except ValueError:
            continue

        days_left = (expiry - today).days
        category = row["category"] or "Other"

        products.append({
            "id": row["id"],
            "name": row["name"],
            "expiry_date": row["expiry_date"],
            "category": category,
            "quantity": row["quantity"] or 1,
            "barcode": row["barcode"],
            "days_left": days_left,
            "status": get_status(days_left, SOON_DAYS),
            "recommendation": get_recommendation(
                row["name"], days_left
            )
        })

    return products
# ================= PHASE 3 - RESTORED FEATURES =================

# Extend product data with usage tracking.
_get_products_base = get_products

def get_products(user_id=None):
    products = _get_products_base(user_id)
    if not products:
        return products

    ids = [p["id"] for p in products]
    conn = get_db()
    placeholders = ",".join("?" for _ in ids)
    rows = conn.execute(
        f"SELECT id, usage_status, action_date FROM products WHERE id IN ({placeholders})",
        ids
    ).fetchall()
    conn.close()

    usage = {r["id"]: r for r in rows}
    for p in products:
        row = usage.get(p["id"])
        p["usage_status"] = row["usage_status"] if row else "Pending"
        p["action_date"] = row["action_date"] if row else None

    return products


# HOME
@app.route("/", methods=["GET", "POST"])
@login_required
def index():
    error = None
    saved_with_warning = False

    if request.method == "POST":
        values, error = validate_product(request.form)

        if values:
            conn = get_db()
            conn.execute("""
                INSERT INTO products
                (name, expiry_date, category, quantity, barcode,
                 added_date, user_id, usage_status)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'Pending')
            """, (
                values["name"], values["expiry_date"],
                values["category"], values["quantity"],
                values["barcode"], date.today().isoformat(),
                int(current_user.get_id())
            ))
            conn.commit()
            conn.close()

            if not values["barcode_ignored"]:
                return redirect(url_for("index"))

            saved_with_warning = True
            error = BARCODE_IGNORED_MESSAGE

    all_products = get_products()
    products = all_products

    search = request.args.get("search", "").strip().lower()
    status = request.args.get("status", "")
    category = request.args.get("category", "")

    if search:
        products = [p for p in products if search in p["name"].lower()]
    if status:
        products = [p for p in products if p["status"] == status]
    if category:
        products = [p for p in products if p["category"] == category]

    prefill = {
        "name": "" if saved_with_warning else request.form.get("name", request.args.get("name", "")),
        "expiry_date": "" if saved_with_warning else request.form.get("expiry_date", request.args.get("expiry_date", "")),
        "category": "" if saved_with_warning else request.form.get("category", request.args.get("category", "")),
        "barcode": "" if saved_with_warning else request.form.get("barcode", request.args.get("barcode", "")),
        "quantity": request.form.get("quantity", 1)
    }

    return render_template(
        "index.html",
        products=products,
        total=len(products),
        safe_count=sum(p["status"] == "Safe" for p in products),
        soon_count=sum(p["status"] == "Expiring Soon" for p in products),
        expired_count=sum(p["status"] == "Expired" for p in products),
        reminder_count=sum(p["status"] == "Expiring Soon" for p in all_products),
        categories=CATEGORIES,
        prefill=prefill,
        error=error
    )


# DELETE
@app.route("/delete/<int:id>", methods=["POST"])
@login_required
def delete(id):
    conn = get_db()
    conn.execute(
        "DELETE FROM products WHERE id=? AND user_id=?",
        (id, int(current_user.get_id()))
    )
    conn.commit()
    conn.close()
    return redirect(url_for("index"))


# EDIT
@app.route("/edit/<int:id>", methods=["GET", "POST"])
@login_required
def edit(id):
    conn = get_db()
    product = conn.execute(
        "SELECT * FROM products WHERE id=? AND user_id=?",
        (id, int(current_user.get_id()))
    ).fetchone()

    if product is None:
        conn.close()
        abort(404)

    if request.method == "POST":
        values, error = validate_product(request.form)

        if error:
            conn.close()
            return render_template("edit.html", product=product, error=error)

        conn.execute("""
            UPDATE products
            SET name=?, expiry_date=?, category=?, quantity=?, barcode=?
            WHERE id=? AND user_id=?
        """, (
            values["name"], values["expiry_date"],
            values["category"], values["quantity"],
            values["barcode"], id, int(current_user.get_id())
        ))
        conn.commit()
        conn.close()
        return redirect(url_for("index"))

    conn.close()
    return render_template("edit.html", product=product, error=None)


# SCANNER
@app.route("/scanner")
@login_required
def scanner():
    return render_template("scanner.html", categories=CATEGORIES)


# CATEGORY MAPPING
def map_category(raw):
    text = (raw or "").lower()
    rules = [
        ("Dairy", ("dairy", "milk", "cheese", "yogurt", "butter", "curd")),
        ("Meat", ("meat", "chicken", "fish", "seafood", "egg")),
        ("Fruits", ("fruit",)),
        ("Vegetables", ("vegetable",)),
        ("Bakery", ("bread", "bakery", "biscuit", "cake"))
    ]
    for category, words in rules:
        if any(word in text for word in words):
            return category
    return "Packaged" if text else "Other"


# BARCODE API
@app.route("/api/barcode/<code>")
def barcode_lookup(code):
    if not code.isdigit() or not 6 <= len(code) <= 14:
        return jsonify({"found": False, "error": "Invalid barcode"}), 400

    try:
        response = requests.get(
            f"https://world.openfoodfacts.org/api/v2/product/{code}.json",
            params={"fields": "product_name,brands,categories"},
            headers={"User-Agent": "ExpiryWise/1.0"},
            timeout=6
        )
        data = response.json()
    except (requests.RequestException, ValueError):
        return jsonify({"found": False, "error": "Lookup service unavailable"}), 502

    if data.get("status") != 1:
        return jsonify({"found": False})

    product = data.get("product", {})
    name = (product.get("product_name") or "").strip()
    brand = (product.get("brands") or "").split(",")[0].strip()

    if brand and brand.lower() not in name.lower():
        name = f"{brand} {name}".strip()

    return jsonify({
        "found": bool(name),
        "name": name,
        "category": map_category(product.get("categories"))
    })


# OCR API
@app.route("/api/ocr", methods=["POST"])
def ocr_expiry():
    import ocr

    file = request.files.get("image")
    if not file or not file.filename:
        return jsonify({"error": "No image uploaded"}), 400

    try:
        expiry, raw_text = ocr.extract_expiry_date(file.stream)
    except RuntimeError:
        return jsonify({"error": "OCR is not installed"}), 503
    except Exception:
        return jsonify({"error": "Could not read image"}), 400

    return jsonify({
        "expiry_date": expiry,
        "raw_text": raw_text.strip()[:500]
    })


# DASHBOARD
@app.route("/dashboard")
@login_required
def dashboard():
    products = get_products()
    by_status = {"Safe": 0, "Expiring Soon": 0, "Expired": 0}
    by_category = {}

    for p in products:
        by_status[p["status"]] += 1
        by_category[p["category"]] = by_category.get(p["category"], 0) + 1

    use_first = sorted(
        [p for p in products if p["days_left"] >= 0],
        key=lambda p: p["days_left"]
    )[:5]

    return render_template(
        "dashboard.html",
        total=len(products),
        by_status=by_status,
        by_category=by_category,
        use_first=use_first,
        waste_risk=by_status["Expiring Soon"] + by_status["Expired"]
    )


# RECIPES
@app.route("/api/recipes/<path:product_name>")
def recipes(product_name):
    return jsonify({
        "product": product_name,
        "recipes": get_recipe_ideas(product_name)
    })


# STATISTICS
@app.route("/api/stats")
@login_required
def stats():
    products = get_products()
    by_status = {"Safe": 0, "Expiring Soon": 0, "Expired": 0}
    by_category = {}

    for p in products:
        by_status[p["status"]] += 1
        by_category[p["category"]] = by_category.get(p["category"], 0) + 1

    return jsonify({
        "total": len(products),
        "by_status": by_status,
        "by_category": by_category
    })


# MARK USED / WASTED
@app.route("/products/<int:id>/<action>", methods=["POST"])
@login_required
def mark_product(id, action):
    if action not in ("used", "wasted"):
        abort(404)

    conn = get_db()
    cursor = conn.execute("""
        UPDATE products
        SET usage_status=?, action_date=?
        WHERE id=? AND user_id=?
    """, (
        action.capitalize(),
        date.today().isoformat(),
        id,
        int(current_user.get_id())
    ))
    conn.commit()
    conn.close()

    if cursor.rowcount == 0:
        abort(404)

    return redirect(url_for("index"))


# ANALYTICS
@app.route("/analytics")
@login_required
def analytics():
    user_id = int(current_user.get_id())
    conn = get_db()

    rows = conn.execute("""
        SELECT substr(action_date, 1, 7) AS month,
               SUM(CASE WHEN usage_status='Used' THEN 1 ELSE 0 END) AS used,
               SUM(CASE WHEN usage_status='Wasted' THEN 1 ELSE 0 END) AS wasted
        FROM products
        WHERE user_id=? AND action_date IS NOT NULL
        GROUP BY substr(action_date, 1, 7)
        ORDER BY month
    """, (user_id,)).fetchall()

    totals = conn.execute("""
        SELECT
          SUM(CASE WHEN usage_status='Used' THEN 1 ELSE 0 END) AS used,
          SUM(CASE WHEN usage_status='Wasted' THEN 1 ELSE 0 END) AS wasted
        FROM products WHERE user_id=?
    """, (user_id,)).fetchone()

    conn.close()

    used = totals["used"] or 0
    wasted = totals["wasted"] or 0
    total = used + wasted
    waste_percentage = round((wasted / total) * 100, 2) if total else 0

    monthly = [
        {"month": r["month"], "used": r["used"], "wasted": r["wasted"]}
        for r in rows
    ]

    return render_template(
        "analytics.html",
        used=used,
        wasted=wasted,
        waste_percentage=waste_percentage,
        monthly=monthly
    )


# CSV EXPORT
@app.route("/export.csv")
@login_required
def export_csv():
    products = get_products()
    output = io.StringIO()
    writer = csv.writer(output)

    writer.writerow([
        "Name", "Expiry Date", "Category", "Quantity",
        "Status", "Usage Status", "Action Date"
    ])

    for p in products:
        name = str(p["name"])
        if name.startswith(("=", "+", "-", "@")):
            name = "'" + name

        writer.writerow([
            name, p["expiry_date"], p["category"],
            p["quantity"], p["status"],
            p.get("usage_status", "Pending"),
            p.get("action_date") or ""
        ])

    return Response(
        output.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=expirywise.csv"}
    )


# Ensure database tables exist when Flask starts.
create_table()
