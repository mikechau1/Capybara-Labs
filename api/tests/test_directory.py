"""GET /directory: who and which departments a grant can name (the Policies page's lists)."""

from app.modules.auth.dev_users import DEV_USERS
from tests import factories as make
from tests.conftest import as_user


def test_lists_the_demo_people_and_the_departments(db, db_client):
    make.department(db, "finance", name="Finance").owner_webhook_url = "https://hooks.example/s"
    make.department(db, "engineering", name="Engineering")
    found = db_client.get("/api/v1/directory", headers=as_user("fin.owner"))
    assert found.status_code == 200
    body = found.json()
    assert body["departments"] == [
        {"id": "engineering", "name": "Engineering"},
        {"id": "finance", "name": "Finance"},
    ]  # sorted, and never a webhook: it is a password in effect
    people = {p["user_id"]: p for p in body["people"]}
    assert set(people) == {u.user_id for u in DEV_USERS.values()}
    assert people[DEV_USERS["eng.member"].user_id] == {
        "user_id": DEV_USERS["eng.member"].user_id,
        "display_name": "Eli Park",
        "department": "engineering",
        "role": "member",
    }
    assert [p["display_name"] for p in body["people"]] == sorted(
        p["display_name"] for p in body["people"]
    )


def test_needs_a_login(client):
    assert client.get("/api/v1/directory").status_code == 401
