from flask_login import UserMixin
from werkzeug.security import generate_password_hash, check_password_hash


class User(UserMixin):

    def __init__(self, user_id, username):
        self.id = user_id
        self.username = username


def get_user(user_id, get_db):
    """Load a user from the database."""

    conn = get_db()

    row = conn.execute(
        "SELECT id, username FROM users WHERE id = ?",
        (user_id,)
    ).fetchone()

    conn.close()

    if row:
        return User(row["id"], row["username"])

    return None


def register_user(username, password, get_db):
    """Create a user with a hashed password."""

    username = username.strip()

    if not username:
        return False, "Username is required."

    if len(username) < 3 or len(username) > 30:
        return False, "Username must contain 3 to 30 characters."

    if not username.replace("_", "").isalnum():
        return False, "Use only letters, numbers and underscores."

    if len(password) < 8:
        return False, "Password must contain at least 8 characters."

    conn = get_db()

    try:
        password_hash = generate_password_hash(password)

        conn.execute(
            """
            INSERT INTO users (username, password_hash, created_at)
            VALUES (?, ?, datetime('now'))
            """,
            (username, password_hash)
        )

        conn.commit()
        return True, "Registration successful."

    except Exception:
        conn.rollback()
        return False, "Username already exists."

    finally:
        conn.close()


def verify_user(username, password, get_db):
    """Verify username and password."""

    conn = get_db()

    row = conn.execute(
        "SELECT id, username, password_hash FROM users WHERE username = ?",
        (username.strip(),)
    ).fetchone()

    conn.close()

    if row and check_password_hash(row["password_hash"], password):
        return User(row["id"], row["username"])

    return None