"""Google-created accounts (no password) can set one; accounts with a password must confirm it to change it."""
from tests.conftest import register


def make_google_only(db, username):
    """Turn a registered user into what 'Sign in with Google' creates: a google_id and no password."""
    from users.models import User
    user = db.query(User).filter_by(username=username).one()
    user.hashed_password = None
    user.google_id = f"google-sub-{username}"
    db.commit()


def test_profile_reports_how_the_account_signs_in(client, db):
    manual = register(client, "manual")
    me = client.get("/users/me", headers=manual).json()
    assert me["has_password"] is True and me["google_linked"] is False

    google = register(client, "googler")
    make_google_only(db, "googler")
    me = client.get("/users/me", headers=google).json()
    assert me["has_password"] is False and me["google_linked"] is True


def test_google_only_account_login_with_password_fails_cleanly(client, db):
    register(client, "googler")
    make_google_only(db, "googler")
    response = client.post("/auth/login", json={"username": "googler", "password": "anything123"})
    assert response.status_code == 401 and response.json()["error_code"] == "INVALID_CREDENTIALS"


def test_google_only_account_sets_first_password_then_can_log_in(client, db):
    headers = register(client, "googler")
    make_google_only(db, "googler")

    response = client.post("/users/change-password", headers=headers, json={"new_password": "brand-new-pass"})
    assert response.status_code == 200, response.text
    me = client.get("/users/me", headers=headers).json()
    assert me["has_password"] is True and me["google_linked"] is True     # both ways now

    login = client.post("/auth/login", json={"username": "googler", "password": "brand-new-pass"})
    assert login.status_code == 200

    # From now on the current password is required.
    again = client.post("/users/change-password", headers=headers, json={"new_password": "another-pass"})
    assert again.status_code == 422 and again.json()["error_code"] == "CURRENT_PASSWORD_REQUIRED"


def test_account_with_password_must_confirm_it(client):
    headers = register(client, "manual")
    wrong = client.post("/users/change-password", headers=headers,
                        json={"current_password": "not-it", "new_password": "newpass123"})
    assert wrong.status_code == 401 and wrong.json()["error_code"] == "WRONG_PASSWORD"
    missing = client.post("/users/change-password", headers=headers, json={"new_password": "newpass123"})
    assert missing.status_code == 422
    ok = client.post("/users/change-password", headers=headers,
                     json={"current_password": "password123", "new_password": "newpass123"})
    assert ok.status_code == 200
    assert client.post("/auth/login", json={"username": "manual", "password": "newpass123"}).status_code == 200
