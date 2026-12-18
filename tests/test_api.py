from fastapi.testclient import TestClient
from sqlalchemy import text, exc
import pytest
import io
import base64
import re
from datetime import datetime, timedelta

from sqlalchemy.engine.base import Engine, Connection


# The `client` and `db_conn` fixtures are automatically injected by pytest from conftest.py.


def test_health_check(client: TestClient):
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "database": "ok"}


def test_health_check_db_error(client: TestClient, monkeypatch):
    """
    /health must always return 200, even when the database is unreachable:
    it doubles as Cloud Run's Startup probe, and a non-2xx status there would
    make Cloud Run refuse to start/route traffic to the container over an
    external DB outage a restart can't fix. The failure must still be
    reflected in the body (`database: "error"`), just not leaked into it as
    raw exception text - that goes to the logs instead.
    """
    from main import engine
    def mock_connect_error():
        raise exc.OperationalError("Connection failed", {}, "Mocked error")
    monkeypatch.setattr(engine, "connect", mock_connect_error)
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "degraded", "database": "error"}


def test_security_no_api_key(client: TestClient):
    response = client.get("/topics")
    assert response.status_code == 422


def test_security_invalid_api_key(client: TestClient):
    headers = {"X-API-Key": "this-is-a-fake-key"}
    response = client.get("/topics", headers=headers)
    assert response.status_code == 401
    assert response.json()["detail"] == "Invalid API Key"


def test_security_inactive_api_key(client: TestClient, db_conn):
    with db_conn.begin():
        api_key = "my-inactive-key"
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (0, 'testclient', :apikey, NOW(), NOW())"), {"apikey": api_key})
    
    headers = {"X-API-Key": api_key}
    response = client.get("/topics", headers=headers)
    assert response.status_code == 403
    assert response.json()["detail"] == "API Key is not active"


def test_list_help_topics(client: TestClient, db_conn):
    with db_conn.begin():
        db_conn.execute(text("INSERT INTO ost_help_topic (topic_id, ispublic, noautoresp, topic, created, updated, isactive) VALUES (1, 1, 0, 'Active Public Topic', NOW(), NOW(), 1)"))
        db_conn.execute(text("INSERT INTO ost_help_topic (topic_id, ispublic, noautoresp, topic, created, updated, isactive) VALUES (2, 0, 0, 'Active Private Topic', NOW(), NOW(), 1)"))
        db_conn.execute(text("INSERT INTO ost_help_topic (topic_id, ispublic, noautoresp, topic, created, updated, isactive) VALUES (3, 1, 0, 'Inactive Topic', NOW(), NOW(), 0)"))
        api_key = "topics-test-key"
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', :apikey, NOW(), NOW())"), {"apikey": api_key})

    headers = {"X-API-Key": api_key}
    response = client.get("/topics", headers=headers)
    assert response.status_code == 200
    topics = response.json()
    assert len(topics) == 2
    assert {t["topic_id"] for t in topics} == {1, 2}


def test_list_help_topics_uses_flags_without_isactive_column(client: TestClient, db_conn, monkeypatch):
    """Newer osTicket schemas have no `isactive` column; active state lives in the FLAG_ACTIVE bit of `flags`."""
    import main
    monkeypatch.setattr(main, "_help_topic_has_isactive", lambda conn: False)
    with db_conn.begin():
        db_conn.execute(text("INSERT INTO ost_help_topic (topic_id, ispublic, noautoresp, topic, created, updated, flags) VALUES (1, 1, 0, 'Active Topic', NOW(), NOW(), 2)"))
        db_conn.execute(text("INSERT INTO ost_help_topic (topic_id, ispublic, noautoresp, topic, created, updated, flags) VALUES (2, 1, 0, 'Active Custom Numbers', NOW(), NOW(), 3)"))
        db_conn.execute(text("INSERT INTO ost_help_topic (topic_id, ispublic, noautoresp, topic, created, updated, flags) VALUES (3, 1, 0, 'Archived Topic', NOW(), NOW(), 4)"))
        db_conn.execute(text("INSERT INTO ost_help_topic (topic_id, ispublic, noautoresp, topic, created, updated, flags) VALUES (4, 1, 0, 'Disabled Topic', NOW(), NOW(), 0)"))
        api_key = "topics-flags-test-key"
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', :apikey, NOW(), NOW())"), {"apikey": api_key})

    response = client.get("/topics", headers={"X-API-Key": api_key})
    assert response.status_code == 200
    assert {t["topic_id"] for t in response.json()} == {1, 2}


def test_list_departments(client: TestClient, db_conn):
    with db_conn.begin():
        db_conn.execute(text("INSERT INTO ost_department (id, name, signature, ispublic, created, updated) VALUES (1, 'Support', '', 1, NOW(), NOW())"))
        db_conn.execute(text("INSERT INTO ost_department (id, name, signature, ispublic, created, updated) VALUES (2, 'Sales', '', 1, NOW(), NOW())"))
        api_key = "dept-test-key"
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', :apikey, NOW(), NOW())"), {"apikey": api_key})

    headers = {"X-API-Key": api_key}
    response = client.get("/departments", headers=headers)
    assert response.status_code == 200
    departments = response.json()
    assert len(departments) == 2
    assert {d["name"] for d in departments} == {"Support", "Sales"}



def test_custom_table_prefix(client: TestClient, db_conn, monkeypatch):
    """With TABLE_PREFIX set, both the API-key check and the endpoint query read the prefixed tables."""
    import main as main_module

    with db_conn.begin():
        db_conn.execute(text("CREATE TABLE alt_api_key LIKE ost_api_key"))
        db_conn.execute(text("CREATE TABLE alt_department LIKE ost_department"))
    try:
        with db_conn.begin():
            db_conn.execute(text("INSERT INTO alt_department (id, name, signature, ispublic, created, updated) VALUES (1, 'Prefixed', '', 1, NOW(), NOW())"))
            db_conn.execute(text("INSERT INTO ost_department (id, name, signature, ispublic, created, updated) VALUES (1, 'Default', '', 1, NOW(), NOW())"))
            db_conn.execute(text("INSERT INTO alt_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', 'alt-key', NOW(), NOW())"))
        monkeypatch.setattr(main_module, "TABLE_PREFIX", "alt_")

        response = client.get("/departments", headers={"X-API-Key": "alt-key"})
        assert response.status_code == 200
        assert [d["name"] for d in response.json()] == ["Prefixed"]
    finally:
        with db_conn.begin():
            db_conn.execute(text("DROP TABLE IF EXISTS alt_api_key, alt_department"))

def test_list_teams(client: TestClient, db_conn):
    with db_conn.begin():
        db_conn.execute(text("INSERT INTO ost_team (team_id, name, notes, created, updated) VALUES (1, 'Test Team', 'Team for testing', NOW(), NOW())"))
        db_conn.execute(text("INSERT INTO ost_team (team_id, name, notes, created, updated) VALUES (2, 'Another Test Team', 'Another team for testing', NOW(), NOW())"))
        api_key = "team-test-key"
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', :apikey, NOW(), NOW())"), {"apikey": api_key})

    headers = {"X-API-Key": api_key}
    response = client.get("/teams", headers=headers)
    assert response.status_code == 200
    teams = response.json()
    assert len(teams) == 2
    assert {t["name"] for t in teams} == {"Test Team", "Another Test Team"}


def test_list_statuses(client: TestClient, db_conn):
    with db_conn.begin():
        db_conn.execute(text("INSERT INTO ost_ticket_status (id, name, state, mode, flags, properties, created, updated) VALUES (1, 'Open', 'open', 3, 0, '{}', NOW(), NOW())"))
        db_conn.execute(text("INSERT INTO ost_ticket_status (id, name, state, mode, flags, properties, created, updated) VALUES (2, 'Resolved', 'closed', 3, 0, '{}', NOW(), NOW())"))
        api_key = "status-test-key"
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', :apikey, NOW(), NOW())"), {"apikey": api_key})

    headers = {"X-API-Key": api_key}
    response = client.get("/statuses", headers=headers)
    assert response.status_code == 200
    statuses = response.json()
    assert len(statuses) == 2
    assert {s["name"] for s in statuses} == {"Open", "Resolved"}


def test_list_users_scenarios(client: TestClient, db_conn):
    with db_conn.begin():
        api_key = "user-scenarios-key"
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', :apikey, NOW(), NOW())"), {"apikey": api_key})
    headers = {"X-API-Key": api_key}

    response = client.get("/users", headers=headers)
    assert response.status_code == 200
    data = response.json()
    assert data["total"] == 0
    assert data["items"] == []

    with db_conn.begin():
        now = datetime.now()
        for i in range(3):
            created_time = now - timedelta(seconds=i)
            user_res = db_conn.execute(text("INSERT INTO ost_user (org_id, name, created, updated, default_email_id) VALUES (0, :name, :ct, :ct, 0)"), {"name": f"User {3-i}", "ct": created_time})
            user_id = user_res.lastrowid
            email_res = db_conn.execute(text("INSERT INTO ost_user_email (user_id, address) VALUES (:uid, :email)"), {"uid": user_id, "email": f"user{3-i}@example.com"})
            db_conn.execute(text("UPDATE ost_user SET default_email_id = :eid WHERE id = :uid"), {"eid": email_res.lastrowid, "uid": user_id})

    response = client.get("/users?email=user2@example.com", headers=headers)
    assert response.status_code == 200
    data = response.json()
    assert data["total"] == 1
    assert data["items"][0]["name"] == "User 2"

    response = client.get("/users?email=nonexistent@example.com", headers=headers)
    assert response.status_code == 200
    data = response.json()
    assert data["total"] == 0
    assert data["items"] == []


def test_pagination_links(client: TestClient, db_conn):
    with db_conn.begin():
        now = datetime.now()
        for i in range(3):
            created_time = now - timedelta(seconds=i)
            user_res = db_conn.execute(text("INSERT INTO ost_user (org_id, name, created, updated, default_email_id) VALUES (0, :name, :ct, :ct, 0)"), {"name": f"User {3-i}", "ct": created_time})
            user_id = user_res.lastrowid
            email_res = db_conn.execute(text("INSERT INTO ost_user_email (user_id, address) VALUES (:uid, :email)"), {"uid": user_id, "email": f"user{3-i}@example.com"})
            db_conn.execute(text("UPDATE ost_user SET default_email_id = :eid WHERE id = :uid"), {"eid": email_res.lastrowid, "uid": user_id})
        api_key = "pagination-key"
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', :apikey, NOW(), NOW())"), {"apikey": api_key})
    
    headers = {"X-API-Key": api_key}

    # First page
    response = client.get("/users?limit=1&offset=0", headers=headers)
    data = response.json()
    assert data["previous"] is None
    assert data["next"] is not None

    # Middle page
    response = client.get("/users?limit=1&offset=1", headers=headers)
    data = response.json()
    assert data["previous"] is not None
    assert data["next"] is not None

    # Last page
    response = client.get("/users?limit=1&offset=2", headers=headers)
    data = response.json()
    assert data["previous"] is not None
    assert data["next"] is None


def test_get_user(client: TestClient, db_conn):
    with db_conn.begin():
        user_res = db_conn.execute(text("INSERT INTO ost_user (org_id, name, created, updated, default_email_id) VALUES (0, 'Specific User', NOW(), NOW(), 0)"))
        user_id = user_res.lastrowid
        email_res = db_conn.execute(text("INSERT INTO ost_user_email (user_id, address) VALUES (:uid, 'specific@example.com')"), {"uid": user_id})
        db_conn.execute(text("UPDATE ost_user SET default_email_id = :eid WHERE id = :uid"), {"eid": email_res.lastrowid, "uid": user_id})
        api_key = "user-get-key"
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', :apikey, NOW(), NOW())"), {"apikey": api_key})

    headers = {"X-API-Key": api_key}
    response = client.get(f"/users/{user_id}", headers=headers)
    
    assert response.status_code == 200
    assert response.json()["id"] == user_id


def test_get_user_not_found(client: TestClient, db_conn):
    with db_conn.begin():
        api_key = "user-not-found-key"
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', :apikey, NOW(), NOW())"), {"apikey": api_key})

    headers = {"X-API-Key": api_key}
    response = client.get("/users/99999", headers=headers)
    assert response.status_code == 404


def test_list_tickets_pagination(client: TestClient, db_conn):
    with db_conn.begin():
        db_conn.execute(text("INSERT INTO ost_department (id, name, signature, ispublic, created, updated) VALUES (1, 'Support', '', 1, NOW(), NOW())"))
        db_conn.execute(text("INSERT INTO ost_department (id, name, signature, ispublic, created, updated) VALUES (2, 'Sales', '', 1, NOW(), NOW())"))
        db_conn.execute(text("INSERT INTO ost_team (team_id, name, notes, created, updated) VALUES (1, 'First Line', '', NOW(), NOW())"))
        db_conn.execute(text("INSERT INTO ost_team (team_id, name, notes, created, updated) VALUES (2, 'Escalations', '', NOW(), NOW())"))
        db_conn.execute(text("INSERT INTO ost_help_topic (topic_id, ispublic, noautoresp, topic, created, updated, isactive) VALUES (1, 1, 0, 'General', NOW(), NOW(), 1)"))
        db_conn.execute(text("INSERT INTO ost_help_topic (topic_id, ispublic, noautoresp, topic, created, updated, isactive) VALUES (2, 1, 0, 'Inquiries', NOW(), NOW(), 1)"))
        db_conn.execute(text("INSERT INTO ost_ticket_status (id, name, state, mode, flags, properties, created, updated) VALUES (1, 'Open', 'open', 3, 0, '{}', NOW(), NOW())"))
        db_conn.execute(text("INSERT INTO ost_ticket_status (id, name, state, mode, flags, properties, created, updated) VALUES (3, 'Closed', 'closed', 3, 0, '{}', NOW(), NOW())"))
        
        user_ids = []
        for i in range(5):
            user_res = db_conn.execute(text("INSERT INTO ost_user (org_id, name, created, updated, default_email_id) VALUES (0, :name, NOW(), NOW(), 0)"), {"name": f"Ticket User {i+1}"})
            user_id = user_res.lastrowid
            user_ids.append(user_id)
            email_res = db_conn.execute(text("INSERT INTO ost_user_email (user_id, address) VALUES (:uid, :email)"), {"uid": user_id, "email": f"ticketuser{i+1}@example.com"})
            db_conn.execute(text("UPDATE ost_user SET default_email_id = :eid WHERE id = :uid"), {"eid": email_res.lastrowid, "uid": user_id})

        now = datetime.now()
        db_conn.execute(text("INSERT INTO ost_ticket (number, user_id, dept_id, team_id, topic_id, status_id, created, updated) VALUES ('101', :uid, 1, 1, 2, 3, :ct, :ct)"), {"uid": user_ids[0], "ct": now})
        db_conn.execute(text("INSERT INTO ost_ticket (number, user_id, dept_id, team_id, topic_id, status_id, created, updated) VALUES ('102', :uid, 2, 2, 1, 1, :ct, :ct)"), {"uid": user_ids[1], "ct": now - timedelta(seconds=1)})
        db_conn.execute(text("INSERT INTO ost_ticket (number, user_id, dept_id, team_id, topic_id, status_id, created, updated) VALUES ('103', :uid, 1, 1, 1, 3, :ct, :ct)"), {"uid": user_ids[2], "ct": now - timedelta(seconds=2)})
        db_conn.execute(text("INSERT INTO ost_ticket (number, user_id, dept_id, team_id, topic_id, status_id, created, updated) VALUES ('104', :uid, 2, 2, 1, 1, :ct, :ct)"), {"uid": user_ids[3], "ct": now - timedelta(seconds=3)})
        db_conn.execute(text("INSERT INTO ost_ticket (number, user_id, dept_id, team_id, topic_id, status_id, created, updated) VALUES ('105', :uid, 1, 1, 1, 1, :ct, :ct)"), {"uid": user_ids[4], "ct": now - timedelta(seconds=4)})

        api_key = "ticket-list-key"
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', :apikey, NOW(), NOW())"), {"apikey": api_key})

    headers = {"X-API-Key": api_key}

    response = client.get("/tickets?status_id=1", headers=headers)
    assert response.status_code == 200
    data = response.json()
    assert data["total"] == 3
    assert {item["number"] for item in data["items"]} == {"102", "104", "105"}

    response = client.get("/tickets?topic_id=1", headers=headers)
    assert response.status_code == 200
    data = response.json()
    assert data["total"] == 4
    assert {item["number"] for item in data["items"]} == {"102", "103", "104", "105"}

    response = client.get("/tickets?dept_id=1", headers=headers)
    assert response.status_code == 200
    data = response.json()
    assert data["total"] == 3
    assert {item["number"] for item in data["items"]} == {"101", "103", "105"}

    response = client.get("/tickets?email=ticketuser2@example.com", headers=headers)
    assert response.status_code == 200
    data = response.json()
    assert data["total"] == 1
    assert data["items"][0]["number"] == "102"

    # First page
    response = client.get("/tickets?limit=1&offset=0", headers=headers)
    data = response.json()
    assert data["previous"] is None
    assert data["next"] is not None

    # Middle page
    response = client.get("/tickets?limit=1&offset=1", headers=headers)
    data = response.json()
    assert data["previous"] is not None
    assert data["next"] is not None

    # Last page
    response = client.get("/tickets?limit=1&offset=4", headers=headers)
    data = response.json()
    assert data["previous"] is not None
    assert data["next"] is None


def test_list_tickets_date_filters(client: TestClient, db_conn):
    with db_conn.begin():
        db_conn.execute(text("INSERT INTO ost_ticket_status (id, name, state, mode, flags, properties, created, updated) VALUES (1, 'Open', 'open', 3, 0, '{}', NOW(), NOW())"))
        user_res = db_conn.execute(text("INSERT INTO ost_user (org_id, name, created, updated, default_email_id) VALUES (0, 'Date Filter User', NOW(), NOW(), 0)"))
        user_id = user_res.lastrowid
        email_res = db_conn.execute(text("INSERT INTO ost_user_email (user_id, address) VALUES (:uid, 'datefilter@example.com')"), {"uid": user_id})
        db_conn.execute(text("UPDATE ost_user SET default_email_id = :eid WHERE id = :uid"), {"eid": email_res.lastrowid, "uid": user_id})

        old_time = datetime(2020, 1, 1, 12, 0, 0)
        new_time = datetime(2024, 6, 1, 12, 0, 0)
        db_conn.execute(text("INSERT INTO ost_ticket (number, user_id, status_id, created, updated) VALUES ('OLD-1', :uid, 1, :t, :t)"), {"uid": user_id, "t": old_time})
        db_conn.execute(text("INSERT INTO ost_ticket (number, user_id, status_id, created, updated) VALUES ('NEW-1', :uid, 1, :t, :t)"), {"uid": user_id, "t": new_time})

        api_key = "date-filter-key"
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', :apikey, NOW(), NOW())"), {"apikey": api_key})

    headers = {"X-API-Key": api_key}

    response = client.get("/tickets?updated_after=2023-01-01T00:00:00", headers=headers)
    assert response.status_code == 200
    data = response.json()
    assert data["total"] == 1
    assert data["items"][0]["number"] == "NEW-1"

    response = client.get("/tickets?updated_before=2021-01-01T00:00:00", headers=headers)
    assert response.status_code == 200
    data = response.json()
    assert data["total"] == 1
    assert data["items"][0]["number"] == "OLD-1"

    response = client.get("/tickets?updated_after=2019-01-01T00:00:00&updated_before=2025-01-01T00:00:00", headers=headers)
    assert response.status_code == 200
    assert response.json()["total"] == 2


def test_create_and_get_ticket(client: TestClient, db_conn):
    with db_conn.begin():
        db_conn.execute(text("INSERT INTO ost_department (id, name, signature, ispublic, created, updated) VALUES (1, 'Test Department', 'Test Signature', 1, NOW(), NOW())"))
        db_conn.execute(text("INSERT INTO ost_team (team_id, name, notes, created, updated) VALUES (1, 'Test Team', 'Team for testing', NOW(), NOW())"))
        db_conn.execute(text("INSERT INTO ost_help_topic (topic_id, ispublic, noautoresp, topic, created, updated) VALUES (1, 1, 1, 'Test Topic', NOW(), NOW())"))
        db_conn.execute(text("INSERT INTO ost_ticket_status (id, name, state, mode, flags, properties, created, updated) VALUES (1, 'Open', 'open', 3, 0, '{}', NOW(), NOW())"))
        db_conn.execute(text("INSERT INTO ost_sequence (id, name, next, updated) VALUES (1, 'ticket_number', 0, NOW())"))
        db_conn.execute(text("INSERT INTO ost_config (`key`, `value`, namespace, updated) VALUES ('ticket_sequence_id', '1', 'core', NOW())"))
        db_conn.execute(text("INSERT INTO ost_config (`key`, `value`, namespace, updated) VALUES ('ticket_number_format', 'GCE-######', 'core', NOW())"))
        
        user_res = db_conn.execute(text("INSERT INTO ost_user (org_id, name, created, updated, default_email_id) VALUES (0, 'Test User', NOW(), NOW(), 0)"))
        user_id = user_res.lastrowid
        email_res = db_conn.execute(text("INSERT INTO ost_user_email (user_id, address) VALUES (:uid, 'testuser@example.com')"), {"uid": user_id})
        db_conn.execute(text("UPDATE ost_user SET default_email_id = :eid WHERE id = :uid"), {"eid": email_res.lastrowid, "uid": user_id})
        
        api_key = "my-secret-test-key"
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', :apikey, NOW(), NOW())"), {"apikey": api_key})

    headers = {"X-API-Key": api_key}
    ticket_data = {"user_id": user_id, "subject": "Test", "message": "Test"}
    
    create_response = client.post("/tickets", headers=headers, json=ticket_data)
    assert create_response.status_code == 200
    new_ticket_id = create_response.json()["ticket_id"]

    get_response = client.get(f"/tickets/{new_ticket_id}", headers=headers)
    assert get_response.status_code == 200
    assert get_response.json()["number"] == "GCE-000001"


def _setup_ticket_creation(db_conn, with_details_form: bool = True) -> tuple:
    """Minimal data to create a ticket; optionally osTicket's Ticket Details form (type 'T')
    with its `subject` field. Returns (user_id, api_key, subject_field_id)."""
    with db_conn.begin():
        db_conn.execute(text("INSERT INTO ost_ticket_status (id, name, state, mode, flags, properties, created, updated) VALUES (1, 'Open', 'open', 3, 0, '{}', NOW(), NOW())"))
        db_conn.execute(text("INSERT INTO ost_sequence (id, name, next, updated) VALUES (1, 'ticket_number', 0, NOW())"))
        db_conn.execute(text("INSERT INTO ost_config (`key`, `value`, namespace, updated) VALUES ('ticket_sequence_id', '1', 'core', NOW())"))
        user_id = db_conn.execute(text("INSERT INTO ost_user (org_id, name, created, updated, default_email_id) VALUES (0, 'Test User', NOW(), NOW(), 0)")).lastrowid
        api_key = "my-secret-test-key"
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', :apikey, NOW(), NOW())"), {"apikey": api_key})
        field_id = None
        if with_details_form:
            # A contact form first, so the Ticket Details form doesn't get id 1 by chance.
            db_conn.execute(text("INSERT INTO ost_form (type, title, created, updated) VALUES ('U', 'Contact Information', NOW(), NOW())"))
            form_id = db_conn.execute(text("INSERT INTO ost_form (type, title, created, updated) VALUES ('T', 'Ticket Details', NOW(), NOW())")).lastrowid
            field_id = db_conn.execute(text("INSERT INTO ost_form_field (form_id, label, name, type, sort, created, updated) VALUES (:fid, 'Issue Summary', 'subject', 'text', 1, NOW(), NOW())"), {"fid": form_id}).lastrowid
            db_conn.execute(text("INSERT INTO ost_form_field (form_id, label, name, type, sort, created, updated) VALUES (:fid, 'Priority Level', 'priority', 'priority', 2, NOW(), NOW())"), {"fid": form_id})
    return user_id, api_key, field_id


def _subject_answers(db_conn, ticket_id: int) -> list:
    with db_conn.begin():  # ends the read transaction: the teardown needs to begin its own
        return db_conn.execute(text("""
            SELECT fe.form_id, fev.field_id, fev.value FROM ost_form_entry fe
            JOIN ost_form_entry_values fev ON fev.entry_id = fe.id
            WHERE fe.object_type = 'T' AND fe.object_id = :tid
        """), {"tid": ticket_id}).all()


def test_create_ticket_stores_subject_in_ticket_details(client: TestClient, db_conn):
    """osTicket shows the subject from the Ticket Details form and lists it from ost_ticket__cdata,
    not from the first thread entry's title: creating a ticket must fill both."""
    db_conn.execute(text("CREATE TABLE IF NOT EXISTS ost_ticket__cdata (ticket_id int(11) unsigned NOT NULL, subject mediumtext, priority mediumtext, PRIMARY KEY (ticket_id))"))
    db_conn.commit()
    try:
        user_id, api_key, field_id = _setup_ticket_creation(db_conn)
        response = client.post("/tickets", headers={"X-API-Key": api_key},
                               json={"user_id": user_id, "subject": "Agenda indisponível", "message": "Corpo"})
        assert response.status_code == 200
        ticket_id = response.json()["ticket_id"]

        answers = _subject_answers(db_conn, ticket_id)
        assert [(a.field_id, a.value) for a in answers] == [(field_id, "Agenda indisponível")]
        cdata = db_conn.execute(text("SELECT subject, priority FROM ost_ticket__cdata WHERE ticket_id = :tid"), {"tid": ticket_id}).one()
        assert (cdata.subject, cdata.priority) == ("Agenda indisponível", None)

        # The API's own reads keep using the first message's title.
        assert client.get(f"/tickets/{ticket_id}", headers={"X-API-Key": api_key}).json()["subject"] == "Agenda indisponível"
    finally:
        db_conn.rollback()
        db_conn.execute(text("DROP TABLE IF EXISTS ost_ticket__cdata"))
        db_conn.commit()


def test_create_ticket_subject_without_cdata_table(client: TestClient, db_conn):
    """osTicket creates ost_ticket__cdata on demand; when it doesn't exist yet, the form entry is enough."""
    user_id, api_key, field_id = _setup_ticket_creation(db_conn)
    response = client.post("/tickets", headers={"X-API-Key": api_key},
                           json={"user_id": user_id, "subject": "Sem cdata", "message": "Corpo"})
    assert response.status_code == 200
    answers = _subject_answers(db_conn, response.json()["ticket_id"])
    assert [(a.field_id, a.value) for a in answers] == [(field_id, "Sem cdata")]


def test_create_ticket_without_ticket_details_form(client: TestClient, db_conn):
    """No Ticket Details form (or no subject field): the ticket is still created, subject only as the title."""
    user_id, api_key, _ = _setup_ticket_creation(db_conn, with_details_form=False)
    response = client.post("/tickets", headers={"X-API-Key": api_key},
                           json={"user_id": user_id, "subject": "Só título", "message": "Corpo"})
    assert response.status_code == 200
    ticket_id = response.json()["ticket_id"]
    assert _subject_answers(db_conn, ticket_id) == []
    assert client.get(f"/tickets/{ticket_id}", headers={"X-API-Key": api_key}).json()["subject"] == "Só título"


def _seed_priorities(db_conn):
    """osTicket's default priorities."""
    with db_conn.begin():
        db_conn.execute(text("""
            INSERT INTO ost_ticket_priority (priority_id, priority, priority_desc, priority_color, priority_urgency, ispublic)
            VALUES (1, 'low', 'Low', '#DDFFDD', 4, 1), (2, 'normal', 'Normal', '#FFFFF0', 3, 1),
                   (3, 'high', 'High', '#FEE7E7', 2, 1), (4, 'emergency', 'Emergency', '#FEE7E7', 1, 1)
        """))


def _priority_answers(db_conn, ticket_id: int) -> list:
    with db_conn.begin():
        return db_conn.execute(text("""
            SELECT fev.value, fev.value_id FROM ost_form_entry fe
            JOIN ost_form_entry_values fev ON fev.entry_id = fe.id
            JOIN ost_form_field ff ON ff.id = fev.field_id AND ff.name = 'priority'
            WHERE fe.object_type = 'T' AND fe.object_id = :tid
        """), {"tid": ticket_id}).all()


@pytest.mark.parametrize("priority_id, expected", [(None, ("Normal", 2)), (3, ("High", 3))],
                         ids=["default-normal", "given"])
def test_create_ticket_sets_priority(client: TestClient, db_conn, priority_id, expected):
    """The agent panel's ticket lists show the priority from the Ticket Details form's answer and
    ost_ticket__cdata: without it the "Priority" column is empty."""
    db_conn.execute(text("CREATE TABLE IF NOT EXISTS ost_ticket__cdata (ticket_id int(11) unsigned NOT NULL, subject mediumtext, priority mediumtext, PRIMARY KEY (ticket_id))"))
    db_conn.commit()
    try:
        user_id, api_key, _ = _setup_ticket_creation(db_conn)
        _seed_priorities(db_conn)
        payload = {"user_id": user_id, "subject": "Agenda", "message": "Corpo"}
        if priority_id is not None:
            payload["priority_id"] = priority_id

        response = client.post("/tickets", headers={"X-API-Key": api_key}, json=payload)

        assert response.status_code == 200
        ticket_id = response.json()["ticket_id"]
        assert [tuple(a) for a in _priority_answers(db_conn, ticket_id)] == [expected]
        cdata = db_conn.execute(text("SELECT subject, priority FROM ost_ticket__cdata WHERE ticket_id = :tid"), {"tid": ticket_id}).one()
        db_conn.commit()
        assert (cdata.subject, cdata.priority) == ("Agenda", str(expected[1]))
    finally:
        db_conn.rollback()
        db_conn.execute(text("DROP TABLE IF EXISTS ost_ticket__cdata"))
        db_conn.commit()


def test_create_ticket_rejects_unknown_priority(client: TestClient, db_conn):
    user_id, api_key, _ = _setup_ticket_creation(db_conn)
    _seed_priorities(db_conn)

    response = client.post("/tickets", headers={"X-API-Key": api_key},
                           json={"user_id": user_id, "subject": "S", "message": "M", "priority_id": 9})

    assert response.status_code == 400
    assert "Priority with id 9" in response.json()["detail"]
    assert _query(db_conn, "SELECT COUNT(*) AS n FROM ost_ticket")[0]["n"] == 0


def test_create_ticket_without_priority_field_still_works(client: TestClient, db_conn):
    """A Ticket Details form without a priority field: the ticket is created without a priority."""
    user_id, api_key, field_id = _setup_ticket_creation(db_conn)
    _seed_priorities(db_conn)
    with db_conn.begin():
        db_conn.execute(text("DELETE FROM ost_form_field WHERE name = 'priority'"))

    response = client.post("/tickets", headers={"X-API-Key": api_key},
                           json={"user_id": user_id, "subject": "S", "message": "M"})

    assert response.status_code == 200
    answers = _subject_answers(db_conn, response.json()["ticket_id"])
    assert [(a.field_id, a.value) for a in answers] == [(field_id, "S")]


def test_create_ticket_with_seq_format(client: TestClient, db_conn):
    with db_conn.begin():
        db_conn.execute(text("INSERT INTO ost_department (id, name, signature, ispublic, created, updated) VALUES (1, 'Test Department', 'Test Signature', 1, NOW(), NOW())"))
        db_conn.execute(text("INSERT INTO ost_team (team_id, name, notes, created, updated) VALUES (1, 'Test Team', 'Team for testing', NOW(), NOW())"))
        db_conn.execute(text("INSERT INTO ost_help_topic (topic_id, ispublic, noautoresp, topic, created, updated) VALUES (1, 1, 1, 'Test Topic', NOW(), NOW())"))
        db_conn.execute(text("INSERT INTO ost_ticket_status (id, name, state, mode, flags, properties, created, updated) VALUES (1, 'Open', 'open', 3, 0, '{}', NOW(), NOW())"))
        db_conn.execute(text("INSERT INTO ost_sequence (id, name, next, updated) VALUES (1, 'ticket_number', 0, NOW())"))
        db_conn.execute(text("INSERT INTO ost_config (`key`, `value`, namespace, updated) VALUES ('ticket_sequence_id', '1', 'core', NOW())"))
        db_conn.execute(text("INSERT INTO ost_config (`key`, `value`, namespace, updated) VALUES ('ticket_number_format', 'TICKET-%SEQ', 'core', NOW())"))
        
        user_res = db_conn.execute(text("INSERT INTO ost_user (org_id, name, created, updated, default_email_id) VALUES (0, 'Test User', NOW(), NOW(), 0)"))
        user_id = user_res.lastrowid
        email_res = db_conn.execute(text("INSERT INTO ost_user_email (user_id, address) VALUES (:uid, 'testuser@example.com')"), {"uid": user_id})
        db_conn.execute(text("UPDATE ost_user SET default_email_id = :eid WHERE id = :uid"), {"eid": email_res.lastrowid, "uid": user_id})
        
        api_key = "my-secret-test-key"
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', :apikey, NOW(), NOW())"), {"apikey": api_key})

    headers = {"X-API-Key": api_key}
    ticket_data = {"user_id": user_id, "subject": "Test", "message": "Test"}
    
    create_response = client.post("/tickets", headers=headers, json=ticket_data)
    assert create_response.status_code == 200
    assert create_response.json()["number"] == "TICKET-1"


def _setup_numbering(db_conn, sequence_id=None, number_format=None, sequences=()) -> tuple:
    """Ticket-creation data plus numbering settings. `sequences`: (id, next) rows of ost_sequence.
    Returns (user_id, headers)."""
    user_id, api_key, _ = _setup_ticket_creation(db_conn, with_details_form=False)
    with db_conn.begin():
        db_conn.execute(text("DELETE FROM ost_sequence"))
        db_conn.execute(text("DELETE FROM ost_config WHERE `key` IN ('ticket_sequence_id', 'ticket_number_format')"))
        for seq_id, nxt in sequences:
            db_conn.execute(text("INSERT INTO ost_sequence (id, name, next, updated) VALUES (:id, 'seq', :n, NOW())"),
                            {"id": seq_id, "n": nxt})
        if sequence_id is not None:
            db_conn.execute(text("INSERT INTO ost_config (`key`, `value`, namespace, updated) VALUES ('ticket_sequence_id', :v, 'core', NOW())"),
                            {"v": str(sequence_id)})
        if number_format is not None:
            db_conn.execute(text("INSERT INTO ost_config (`key`, `value`, namespace, updated) VALUES ('ticket_number_format', :v, 'core', NOW())"),
                            {"v": number_format})
    return user_id, {"X-API-Key": api_key}


def _create(client, headers, user_id, topic_id=None) -> str:
    body = {"user_id": user_id, "subject": "S", "message": "M"}
    if topic_id is not None:
        body["topic_id"] = topic_id
    response = client.post("/tickets", headers=headers, json=body)
    assert response.status_code == 200, response.text
    return response.json()["number"]


def test_ticket_number_random_when_no_sequence(client: TestClient, db_conn):
    """osTicket's "Random" numbering (ticket_sequence_id 0): random digits in the format. Before,
    the number came from LAST_INSERT_ID(), i.e. the id of whatever the connection inserted last."""
    user_id, headers = _setup_numbering(db_conn, sequence_id=0, number_format="HD-######")
    numbers = {_create(client, headers, user_id) for _ in range(5)}
    assert len(numbers) == 5
    assert all(re.fullmatch(r"HD-\d{6}", n) for n in numbers), numbers


def test_ticket_number_random_when_sequence_missing(client: TestClient, db_conn):
    """A configured sequence that doesn't exist falls back to random numbers, as in osTicket."""
    user_id, headers = _setup_numbering(db_conn, sequence_id=7, number_format="########")
    numbers = {_create(client, headers, user_id) for _ in range(3)}
    assert len(numbers) == 3
    assert all(re.fullmatch(r"\d{8}", n) for n in numbers), numbers


def test_ticket_number_default_format_is_six_digits(client: TestClient, db_conn):
    user_id, headers = _setup_numbering(db_conn, sequence_id=1, sequences=[(1, 41)])
    assert _create(client, headers, user_id) == "000042"


def test_ticket_number_uses_help_topic_custom_numbering(client: TestClient, db_conn):
    """A help topic with custom numbering (flag 0x1) uses its own sequence and format; other
    topics use the system's."""
    user_id, headers = _setup_numbering(db_conn, sequence_id=1, number_format="SYS-####",
                                        sequences=[(1, 0), (2, 499)])
    with db_conn.begin():
        db_conn.execute(text("INSERT INTO ost_help_topic (topic_id, ispublic, noautoresp, topic, created, updated, flags, sequence_id, number_format) "
                             "VALUES (33, 1, 0, 'Custom', NOW(), NOW(), 1, 2, 'DGC-#####')"))
        db_conn.execute(text("INSERT INTO ost_help_topic (topic_id, ispublic, noautoresp, topic, created, updated, flags, sequence_id, number_format) "
                             "VALUES (34, 1, 0, 'Flag off', NOW(), NOW(), 0, 2, 'DGC-#####')"))
        db_conn.execute(text("INSERT INTO ost_help_topic (topic_id, ispublic, noautoresp, topic, created, updated, flags, sequence_id, number_format) "
                             "VALUES (35, 1, 0, 'Custom random', NOW(), NOW(), 1, 0, NULL)"))
    assert _create(client, headers, user_id, topic_id=33) == "DGC-00500"
    assert _create(client, headers, user_id, topic_id=34) == "SYS-0001"
    assert _create(client, headers, user_id) == "SYS-0002"
    assert re.fullmatch(r"\d{6}", _create(client, headers, user_id, topic_id=35))
    assert _create(client, headers, user_id, topic_id=33) == "DGC-00501"


def test_ticket_number_skips_numbers_in_use(client: TestClient, db_conn):
    """Numbers already taken (by osTicket itself or another client) are skipped."""
    user_id, headers = _setup_numbering(db_conn, sequence_id=1, number_format="######", sequences=[(1, 0)])
    with db_conn.begin():
        for number in ("000001", "000002"):
            db_conn.execute(text("INSERT INTO ost_ticket (number, user_id, dept_id, topic_id, status_id, created, updated) "
                                 "VALUES (:n, :u, 1, 1, 1, NOW(), NOW())"), {"n": number, "u": user_id})
    assert _create(client, headers, user_id) == "000003"


def test_ticket_number_random_retries_on_collision(client: TestClient, db_conn, monkeypatch):
    import main as main_module
    user_id, headers = _setup_numbering(db_conn, sequence_id=0, number_format="######")
    with db_conn.begin():
        db_conn.execute(text("INSERT INTO ost_ticket (number, user_id, dept_id, topic_id, status_id, created, updated) "
                             "VALUES ('000123', :u, 1, 1, 1, NOW(), NOW())"), {"u": user_id})
    draws = iter([123, 123, 456])
    monkeypatch.setattr(main_module, "_random_value", lambda fmt: next(draws))
    assert _create(client, headers, user_id) == "000456"


def test_ticket_number_gives_up_after_max_attempts(client: TestClient, db_conn, monkeypatch):
    import main as main_module
    user_id, headers = _setup_numbering(db_conn, sequence_id=0, number_format="######")
    with db_conn.begin():
        db_conn.execute(text("INSERT INTO ost_ticket (number, user_id, dept_id, topic_id, status_id, created, updated) "
                             "VALUES ('000123', :u, 1, 1, 1, NOW(), NOW())"), {"u": user_id})
    monkeypatch.setattr(main_module, "_random_value", lambda fmt: 123)
    response = client.post("/tickets", headers=headers, json={"user_id": user_id, "subject": "S", "message": "M"})
    assert response.status_code == 500
    assert db_conn.execute(text("SELECT COUNT(*) FROM ost_ticket")).scalar() == 1
    db_conn.rollback()


def test_create_ticket_invalid_user(client: TestClient, db_conn):
    with db_conn.begin():
        api_key = "invalid-user-key"
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', :apikey, NOW(), NOW())"), {"apikey": api_key})

    headers = {"X-API-Key": api_key}
    ticket_data = {"user_id": 99999, "subject": "Test", "message": "This should fail."}
    
    response = client.post("/tickets", headers=headers, json=ticket_data)
    assert response.status_code == 400


def test_create_ticket_message_too_long(client: TestClient, db_conn):
    with db_conn.begin():
        api_key = "message-too-long-key"
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', :apikey, NOW(), NOW())"), {"apikey": api_key})

    headers = {"X-API-Key": api_key}
    ticket_data = {"user_id": 1, "subject": "Test", "message": "x" * 65536}

    response = client.post("/tickets", headers=headers, json=ticket_data)
    assert response.status_code == 422


def test_create_ticket_internal_error(client: TestClient, db_conn, monkeypatch):
    with db_conn.begin():
        user_res = db_conn.execute(text(
            "INSERT INTO ost_user (org_id, name, created, updated, default_email_id) VALUES (0, 'Error User', NOW(), NOW(), 0)"))
        user_id = user_res.lastrowid
        email_res = db_conn.execute(
            text("INSERT INTO ost_user_email (user_id, address) VALUES (:uid, 'error@example.com')"), {"uid": user_id})
        db_conn.execute(text("UPDATE ost_user SET default_email_id = :eid WHERE id = :uid"),
                        {"eid": email_res.lastrowid, "uid": user_id})

        db_conn.execute(text(
            "INSERT INTO ost_ticket_status (name, state, mode, flags, properties, created, updated) VALUES ('Open', 'open', 0, 0, '{}', NOW(), NOW())"))

        api_key = "internal-error-key"
        db_conn.execute(text(
            "INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', :apikey, NOW(), NOW())"),
                        {"apikey": api_key})

    original_execute = Connection.execute

    def mock_execute_error(self, statement, *args, **kwargs):
        sql_str = str(statement)

        # noinspection SqlDialectInspection,SqlNoDataSourceInspection
        if "INSERT INTO " + "ost_ticket" in sql_str:
            raise Exception("Simulated internal server error")

        return original_execute(self, statement, *args, **kwargs)

    monkeypatch.setattr(Connection, "execute", mock_execute_error)

    headers = {"X-API-Key": api_key}
    ticket_data = {"user_id": user_id, "subject": "Test", "message": "Test"}

    response = client.post("/tickets", headers=headers, json=ticket_data)
    assert response.status_code == 500
    assert "internal error" in response.json()["detail"].lower()


def test_create_ticket_no_open_status(client: TestClient, db_conn):
    with db_conn.begin():
        user_res = db_conn.execute(text("INSERT INTO ost_user (org_id, name, created, updated, default_email_id) VALUES (0, 'No Status User', NOW(), NOW(), 0)"))
        user_id = user_res.lastrowid
        email_res = db_conn.execute(text("INSERT INTO ost_user_email (user_id, address) VALUES (:uid, 'nostatus@example.com')"), {"uid": user_id})
        db_conn.execute(text("UPDATE ost_user SET default_email_id = :eid WHERE id = :uid"), {"eid": email_res.lastrowid, "uid": user_id})
        api_key = "no-open-status-key"
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', :apikey, NOW(), NOW())"), {"apikey": api_key})

    headers = {"X-API-Key": api_key}
    response = client.post("/tickets", headers=headers, json={"user_id": user_id, "subject": "Test", "message": "Test"})
    assert response.status_code == 500
    assert "open" in response.json()["detail"]


def test_close_ticket_no_closed_status(client: TestClient, db_conn):
    with db_conn.begin():
        user_res = db_conn.execute(text("INSERT INTO ost_user (org_id, name, created, updated, default_email_id) VALUES (0, 'No Close Status User', NOW(), NOW(), 0)"))
        user_id = user_res.lastrowid
        email_res = db_conn.execute(text("INSERT INTO ost_user_email (user_id, address) VALUES (:uid, 'noclosestatus@example.com')"), {"uid": user_id})
        db_conn.execute(text("UPDATE ost_user SET default_email_id = :eid WHERE id = :uid"), {"eid": email_res.lastrowid, "uid": user_id})
        ticket_res = db_conn.execute(text("INSERT INTO ost_ticket (number, user_id, status_id, created, updated) VALUES ('NCS-1', :uid, 1, NOW(), NOW())"), {"uid": user_id})
        ticket_id = ticket_res.lastrowid
        api_key = "no-closed-status-key"
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', :apikey, NOW(), NOW())"), {"apikey": api_key})

    headers = {"X-API-Key": api_key}
    response = client.put(f"/tickets/{ticket_id}/close", headers=headers)
    assert response.status_code == 500
    assert "closed" in response.json()["detail"]


def test_list_tickets_invalid_status_id(client: TestClient, db_conn):
    with db_conn.begin():
        api_key = "ticket-invalid-status-id-key"
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', :apikey, NOW(), NOW())"), {"apikey": api_key})

    headers = {"X-API-Key": api_key}
    response = client.get("/tickets?status_id=1,abc", headers=headers)
    assert response.status_code == 422
    assert "status_id" in response.json()["detail"]


def test_get_ticket_includes_subject_message_and_closed(client: TestClient, db_conn):
    with db_conn.begin():
        user_res = db_conn.execute(text("INSERT INTO ost_user (org_id, name, created, updated, default_email_id) VALUES (0, 'Content User', NOW(), NOW(), 0)"))
        user_id = user_res.lastrowid
        email_res = db_conn.execute(text("INSERT INTO ost_user_email (user_id, address) VALUES (:uid, 'content@example.com')"), {"uid": user_id})
        db_conn.execute(text("UPDATE ost_user SET default_email_id = :eid WHERE id = :uid"), {"eid": email_res.lastrowid, "uid": user_id})

        ticket_res = db_conn.execute(text("INSERT INTO ost_ticket (number, user_id, status_id, created, updated, closed) VALUES ('CONTENT-1', :uid, 1, NOW(), NOW(), '2026-01-02 03:04:05')"), {"uid": user_id})
        ticket_id = ticket_res.lastrowid
        second_ticket_res = db_conn.execute(text("INSERT INTO ost_ticket (number, user_id, status_id, created, updated) VALUES ('CONTENT-2', :uid, 1, NOW(), NOW())"), {"uid": user_id})
        second_ticket_id = second_ticket_res.lastrowid
        db_conn.execute(text("INSERT INTO ost_ticket_status (id, name, state, properties, created, updated) VALUES (1, 'Open', 'open', '{}', NOW(), NOW())"))

        thread_res = db_conn.execute(text("INSERT INTO ost_thread (object_id, object_type, created) VALUES (:tid, 'T', NOW())"), {"tid": ticket_id})
        thread_id = thread_res.lastrowid

        # first entry ('M', the original message) should win over a later reply/note
        db_conn.execute(text("INSERT INTO ost_thread_entry (thread_id, type, title, body, poster, created, updated) VALUES (:thid, 'M', 'Original Subject', 'Original Message', 'Requester', NOW(), NOW())"), {"thid": thread_id})
        db_conn.execute(text("INSERT INTO ost_thread_entry (thread_id, type, title, body, poster, created, updated) VALUES (:thid, 'N', 'A later note', 'Should not be picked', 'API', NOW(), NOW())"), {"thid": thread_id})

        api_key = "content-key"
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', :apikey, NOW(), NOW())"), {"apikey": api_key})

    headers = {"X-API-Key": api_key}
    response = client.get(f"/tickets/{ticket_id}", headers=headers)
    assert response.status_code == 200
    body = response.json()
    assert body["subject"] == "Original Subject"
    assert body["message"] == "Original Message"
    assert body["closed"].startswith("2026-01-02T03:04:05")


def test_get_ticket_without_thread_entries_has_null_content(client: TestClient, db_conn):
    with db_conn.begin():
        user_res = db_conn.execute(text("INSERT INTO ost_user (org_id, name, created, updated, default_email_id) VALUES (0, 'No Thread User', NOW(), NOW(), 0)"))
        user_id = user_res.lastrowid
        email_res = db_conn.execute(text("INSERT INTO ost_user_email (user_id, address) VALUES (:uid, 'nothread@example.com')"), {"uid": user_id})
        db_conn.execute(text("UPDATE ost_user SET default_email_id = :eid WHERE id = :uid"), {"eid": email_res.lastrowid, "uid": user_id})

        ticket_res = db_conn.execute(text("INSERT INTO ost_ticket (number, user_id, status_id, created, updated) VALUES ('NOTHREAD-1', :uid, 1, NOW(), NOW())"), {"uid": user_id})
        ticket_id = ticket_res.lastrowid
        db_conn.execute(text("INSERT INTO ost_ticket_status (id, name, state, properties, created, updated) VALUES (1, 'Open', 'open', '{}', NOW(), NOW())"))

        api_key = "no-thread-key"
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', :apikey, NOW(), NOW())"), {"apikey": api_key})

    headers = {"X-API-Key": api_key}
    response = client.get(f"/tickets/{ticket_id}", headers=headers)
    assert response.status_code == 200
    body = response.json()
    assert body["subject"] is None
    assert body["message"] is None
    assert body["closed"] is None


def test_get_ticket_not_found(client: TestClient, db_conn):
    with db_conn.begin():
        api_key = "ticket-not-found-key"
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', :apikey, NOW(), NOW())"), {"apikey": api_key})

    headers = {"X-API-Key": api_key}
    response = client.get("/tickets/99999", headers=headers)
    assert response.status_code == 404


def test_add_attachment_to_ticket(client: TestClient, db_conn):
    with db_conn.begin():
        user_res = db_conn.execute(text("INSERT INTO ost_user (org_id, name, created, updated, default_email_id) VALUES (0, 'Attachment User', NOW(), NOW(), 0)"))
        user_id = user_res.lastrowid
        email_res = db_conn.execute(text("INSERT INTO ost_user_email (user_id, address) VALUES (:uid, 'attachment@example.com')"), {"uid": user_id})
        db_conn.execute(text("UPDATE ost_user SET default_email_id = :eid WHERE id = :uid"), {"eid": email_res.lastrowid, "uid": user_id})
        
        ticket_res = db_conn.execute(text("INSERT INTO ost_ticket (number, user_id, status_id, created, updated) VALUES ('1', :uid, 1, NOW(), NOW())"), {"uid": user_id})
        ticket_id = ticket_res.lastrowid
        
        thread_res = db_conn.execute(text("INSERT INTO ost_thread (object_id, object_type, created) VALUES (:tid, 'T', NOW())"), {"tid": ticket_id})
        thread_id = thread_res.lastrowid
        
        entry_res = db_conn.execute(text("INSERT INTO ost_thread_entry (thread_id, poster, body, created, updated) VALUES (:thid, 'Poster', 'Body', NOW(), NOW())"), {"thid": thread_id})
        entry_id = entry_res.lastrowid

        api_key = "attachment-key"
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', :apikey, NOW(), NOW())"), {"apikey": api_key})

    headers = {"X-API-Key": api_key}
    response = client.post(f"/tickets/{ticket_id}/messages/{entry_id}/attach", headers=headers, files={"file": ("test.txt", io.BytesIO(b"test"), "text/plain")})
    assert response.status_code == 200
    response = client.post(f"/tickets/0/messages/0/attach", headers=headers, files={"file": ("test.txt", io.BytesIO(b"test"), "text/plain")})
    assert response.status_code == 404


def test_add_attachment_to_ticket_via_attachments_endpoint(client: TestClient, db_conn):
    with db_conn.begin():
        user_res = db_conn.execute(text("INSERT INTO ost_user (org_id, name, created, updated, default_email_id) VALUES (0, 'Attachment Endpoint User', NOW(), NOW(), 0)"))
        user_id = user_res.lastrowid
        email_res = db_conn.execute(text("INSERT INTO ost_user_email (user_id, address) VALUES (:uid, 'attachment-endpoint@example.com')"), {"uid": user_id})
        db_conn.execute(text("UPDATE ost_user SET default_email_id = :eid WHERE id = :uid"), {"eid": email_res.lastrowid, "uid": user_id})

        ticket_res = db_conn.execute(text("INSERT INTO ost_ticket (number, user_id, status_id, created, updated) VALUES ('ATTACH-EP-1', :uid, 1, NOW(), NOW())"), {"uid": user_id})
        ticket_id = ticket_res.lastrowid

        thread_res = db_conn.execute(text("INSERT INTO ost_thread (object_id, object_type, created) VALUES (:tid, 'T', NOW())"), {"tid": ticket_id})
        thread_id = thread_res.lastrowid

        entry_res = db_conn.execute(text("INSERT INTO ost_thread_entry (thread_id, poster, body, created, updated) VALUES (:thid, 'Poster', 'Body', NOW(), NOW())"), {"thid": thread_id})
        entry_id = entry_res.lastrowid

        api_key = "attachment-endpoint-key"
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', :apikey, NOW(), NOW())"), {"apikey": api_key})

    headers = {"X-API-Key": api_key}
    response = client.post(f"/tickets/{ticket_id}/messages/{entry_id}/attachments", headers=headers, files={"file": ("test.txt", io.BytesIO(b"test"), "text/plain")})
    assert response.status_code == 200
    response = client.post(f"/tickets/0/messages/0/attachments", headers=headers, files={"file": ("test.txt", io.BytesIO(b"test"), "text/plain")})
    assert response.status_code == 404


def test_add_attachment_rejects_entry_from_other_object_type(client: TestClient, db_conn):
    with db_conn.begin():
        user_res = db_conn.execute(text("INSERT INTO ost_user (org_id, name, created, updated, default_email_id) VALUES (0, 'Attachment User', NOW(), NOW(), 0)"))
        user_id = user_res.lastrowid
        email_res = db_conn.execute(text("INSERT INTO ost_user_email (user_id, address) VALUES (:uid, 'attachment2@example.com')"), {"uid": user_id})
        db_conn.execute(text("UPDATE ost_user SET default_email_id = :eid WHERE id = :uid"), {"eid": email_res.lastrowid, "uid": user_id})

        ticket_res = db_conn.execute(text("INSERT INTO ost_ticket (number, user_id, status_id, created, updated) VALUES ('2', :uid, 1, NOW(), NOW())"), {"uid": user_id})
        ticket_id = ticket_res.lastrowid

        # A thread for a different object type that happens to share the same object_id as the ticket.
        other_thread_res = db_conn.execute(text("INSERT INTO ost_thread (object_id, object_type, created) VALUES (:tid, 'A', NOW())"), {"tid": ticket_id})
        other_thread_id = other_thread_res.lastrowid
        other_entry_res = db_conn.execute(text("INSERT INTO ost_thread_entry (thread_id, poster, body, created, updated) VALUES (:thid, 'Poster', 'Body', NOW(), NOW())"), {"thid": other_thread_id})
        other_entry_id = other_entry_res.lastrowid

        api_key = "attachment-cross-type-key"
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', :apikey, NOW(), NOW())"), {"apikey": api_key})

    headers = {"X-API-Key": api_key}
    response = client.post(f"/tickets/{ticket_id}/messages/{other_entry_id}/attach", headers=headers, files={"file": ("test.txt", io.BytesIO(b"test"), "text/plain")})
    assert response.status_code == 404


def test_list_ticket_attachments(client: TestClient, db_conn):
    with db_conn.begin():
        user_res = db_conn.execute(text("INSERT INTO ost_user (org_id, name, created, updated, default_email_id) VALUES (0, 'Attachment List User', NOW(), NOW(), 0)"))
        user_id = user_res.lastrowid
        email_res = db_conn.execute(text("INSERT INTO ost_user_email (user_id, address) VALUES (:uid, 'attachment-list@example.com')"), {"uid": user_id})
        db_conn.execute(text("UPDATE ost_user SET default_email_id = :eid WHERE id = :uid"), {"eid": email_res.lastrowid, "uid": user_id})

        ticket_res = db_conn.execute(text("INSERT INTO ost_ticket (number, user_id, status_id, created, updated) VALUES ('ATTACH-1', :uid, 1, NOW(), NOW())"), {"uid": user_id})
        ticket_id = ticket_res.lastrowid
        second_ticket_res = db_conn.execute(text("INSERT INTO ost_ticket (number, user_id, status_id, created, updated) VALUES ('CONTENT-2', :uid, 1, NOW(), NOW())"), {"uid": user_id})
        second_ticket_id = second_ticket_res.lastrowid
        thread_res = db_conn.execute(text("INSERT INTO ost_thread (object_id, object_type, created) VALUES (:tid, 'T', NOW())"), {"tid": ticket_id})
        thread_id = thread_res.lastrowid
        second_thread_res = db_conn.execute(text("INSERT INTO ost_thread (object_id, object_type, created) VALUES (:tid, 'T', NOW())"), {"tid": second_ticket_id})
        second_thread_id = second_thread_res.lastrowid
        entry_res = db_conn.execute(text("INSERT INTO ost_thread_entry (thread_id, poster, body, created, updated) VALUES (:thid, 'Poster', 'Body', NOW(), NOW())"), {"thid": thread_id})
        entry_id = entry_res.lastrowid
        second_entry_res = db_conn.execute(text("INSERT INTO ost_thread_entry (thread_id, type, title, body, poster, created, updated) VALUES (:thid, 'M', 'Second ticket message', 'Second ticket text', 'Poster', NOW(), NOW())"), {"thid": second_thread_res.lastrowid})
        second_entry_id = second_entry_res.lastrowid
        file_res = db_conn.execute(text("INSERT INTO ost_file (ft, type, size, name, `key`, signature, created) VALUES ('T', 'text/plain', 4, 'test.txt', 'key', 'signature', NOW())"))
        file_id = file_res.lastrowid
        second_file_res = db_conn.execute(text("INSERT INTO ost_file (ft, type, size, name, `key`, signature, created) VALUES ('T', 'text/plain', 4, 'test2.txt', 'key', 'signature', NOW())"))
        second_file_id = second_file_res.lastrowid
        db_conn.execute(text("INSERT INTO ost_file_chunk (file_id, chunk_id, filedata) VALUES (:fid, 0, :data)"), {"fid": file_id, "data": b"test"})
        db_conn.execute(text("INSERT INTO ost_attachment (object_id, type, file_id, inline) VALUES (:eid, 'H', :fid, 0)"), {"eid": entry_id, "fid": file_id})
        db_conn.execute(text("INSERT INTO ost_file_chunk (file_id, chunk_id, filedata) VALUES (:fid, 0, :data)"), {"fid": second_file_id, "data": b"test"})
        db_conn.execute(text("INSERT INTO ost_attachment (object_id, type, file_id, inline) VALUES (:eid, 'H', :fid, 0)"), {"eid": second_entry_id, "fid": second_file_id})

        api_key = "attachment-list-key"
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', :apikey, NOW(), NOW())"), {"apikey": api_key})

    response = client.get(f"/tickets/attachments?ticket_ids={ticket_id},{second_ticket_id}", headers={"X-API-Key": api_key})
    assert response.status_code == 200
    assert response.json()[0]["file_id"] == file_id
    assert response.json()[0]["entry_id"] == entry_id
    assert response.json()[0]["thread_id"] == thread_id
    assert response.json()[0]["name"] == "test.txt"
    assert response.json()[0]["content"] == base64.b64encode(b"test").decode("ascii")
    assert response.json()[1]["file_id"] == second_file_id
    assert response.json()[1]["entry_id"] == second_entry_id
    assert response.json()[1]["thread_id"] == second_thread_id
    assert response.json()[1]["name"] == "test2.txt"
    assert response.json()[1]["content"] == base64.b64encode(b"test").decode("ascii")


def test_get_ticket_attachments(client: TestClient, db_conn):
    with db_conn.begin():
        user_res = db_conn.execute(text("INSERT INTO ost_user (org_id, name, created, updated, default_email_id) VALUES (0, 'Single Attachment User', NOW(), NOW(), 0)"))
        user_id = user_res.lastrowid
        email_res = db_conn.execute(text("INSERT INTO ost_user_email (user_id, address) VALUES (:uid, 'single-attachment@example.com')"), {"uid": user_id})
        db_conn.execute(text("UPDATE ost_user SET default_email_id = :eid WHERE id = :uid"), {"eid": email_res.lastrowid, "uid": user_id})

        ticket_res = db_conn.execute(text("INSERT INTO ost_ticket (number, user_id, status_id, created, updated) VALUES ('SINGLE-ATTACH-1', :uid, 1, NOW(), NOW())"), {"uid": user_id})
        ticket_id = ticket_res.lastrowid
        thread_res = db_conn.execute(text("INSERT INTO ost_thread (object_id, object_type, created) VALUES (:tid, 'T', NOW())"), {"tid": ticket_id})
        thread_id = thread_res.lastrowid
        entry_res = db_conn.execute(text("INSERT INTO ost_thread_entry (thread_id, poster, body, created, updated) VALUES (:thid, 'Poster', 'Body', NOW(), NOW())"), {"thid": thread_id})
        entry_id = entry_res.lastrowid
        file_res = db_conn.execute(text("INSERT INTO ost_file (ft, type, size, name, `key`, signature, created) VALUES ('T', 'text/plain', 4, 'test.txt', 'key', 'signature', NOW())"))
        file_id = file_res.lastrowid
        db_conn.execute(text("INSERT INTO ost_file_chunk (file_id, chunk_id, filedata) VALUES (:fid, 0, :data)"), {"fid": file_id, "data": b"test"})
        db_conn.execute(text("INSERT INTO ost_attachment (object_id, type, file_id, inline) VALUES (:eid, 'H', :fid, 0)"), {"eid": entry_id, "fid": file_id})

        api_key = "single-attachment-key"
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', :apikey, NOW(), NOW())"), {"apikey": api_key})

    response = client.get(f"/tickets/{ticket_id}/attachments", headers={"X-API-Key": api_key})
    assert response.status_code == 200
    assert len(response.json()) == 1
    assert response.json()[0]["file_id"] == file_id
    assert response.json()[0]["entry_id"] == entry_id
    assert response.json()[0]["thread_id"] == thread_id
    assert response.json()[0]["content"] == base64.b64encode(b"test").decode("ascii")


def test_get_ticket_attachments_not_found(client: TestClient, db_conn):
    with db_conn.begin():
        api_key = "single-attachment-not-found-key"
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', :apikey, NOW(), NOW())"), {"apikey": api_key})

    response = client.get("/tickets/99999/attachments", headers={"X-API-Key": api_key})
    assert response.status_code == 404


def test_list_ticket_attachments_not_found(client: TestClient, db_conn):
    with db_conn.begin():
        api_key = "attachment-list-not-found-key"
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', :apikey, NOW(), NOW())"), {"apikey": api_key})

    response = client.get("/tickets/attachments?ticket_ids=99999", headers={"X-API-Key": api_key})
    assert response.status_code == 404


def test_list_ticket_attachments_missing_ticket_ids(client: TestClient, db_conn):
    with db_conn.begin():
        api_key = "attachment-list-missing-ids-key"
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', :apikey, NOW(), NOW())"), {"apikey": api_key})

    response = client.get("/tickets/attachments", headers={"X-API-Key": api_key})
    assert response.status_code == 422


def test_list_attachments(client: TestClient, db_conn):
    with db_conn.begin():
        user_res = db_conn.execute(text("INSERT INTO ost_user (org_id, name, created, updated, default_email_id) VALUES (0, 'Top Level Attachment User', NOW(), NOW(), 0)"))
        user_id = user_res.lastrowid
        email_res = db_conn.execute(text("INSERT INTO ost_user_email (user_id, address) VALUES (:uid, 'top-level-attachment@example.com')"), {"uid": user_id})
        db_conn.execute(text("UPDATE ost_user SET default_email_id = :eid WHERE id = :uid"), {"eid": email_res.lastrowid, "uid": user_id})

        ticket_res = db_conn.execute(text("INSERT INTO ost_ticket (number, user_id, status_id, created, updated) VALUES ('TOP-ATTACH-1', :uid, 1, NOW(), NOW())"), {"uid": user_id})
        ticket_id = ticket_res.lastrowid
        thread_res = db_conn.execute(text("INSERT INTO ost_thread (object_id, object_type, created) VALUES (:tid, 'T', NOW())"), {"tid": ticket_id})
        thread_id = thread_res.lastrowid
        entry_res = db_conn.execute(text("INSERT INTO ost_thread_entry (thread_id, poster, body, created, updated) VALUES (:thid, 'Poster', 'Body', NOW(), NOW())"), {"thid": thread_id})
        entry_id = entry_res.lastrowid
        file_res = db_conn.execute(text("INSERT INTO ost_file (ft, type, size, name, `key`, signature, created) VALUES ('T', 'text/plain', 4, 'test.txt', 'key', 'signature', NOW())"))
        file_id = file_res.lastrowid
        db_conn.execute(text("INSERT INTO ost_file_chunk (file_id, chunk_id, filedata) VALUES (:fid, 0, :data)"), {"fid": file_id, "data": b"test"})
        db_conn.execute(text("INSERT INTO ost_attachment (object_id, type, file_id, inline) VALUES (:eid, 'H', :fid, 0)"), {"eid": entry_id, "fid": file_id})

        api_key = "top-level-attachment-key"
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', :apikey, NOW(), NOW())"), {"apikey": api_key})

    response = client.get(f"/attachments?ticket_ids={ticket_id}", headers={"X-API-Key": api_key})
    assert response.status_code == 200
    assert len(response.json()) == 1
    assert response.json()[0]["file_id"] == file_id
    assert response.json()[0]["entry_id"] == entry_id
    assert response.json()[0]["thread_id"] == thread_id
    assert response.json()[0]["content"] == base64.b64encode(b"test").decode("ascii")


def test_list_attachments_cid_matches_lowercased_inline_image_reference(client: TestClient, db_conn):
    """
    osTicket rewrites inline <img src="cid:..."> references in a message
    body to the attachment's file key, lowercased. `cid` in the response
    must match that lowercased value exactly, so API consumers can relate
    an <img src="cid:..."> tag in the message HTML back to its attachment.
    """
    with db_conn.begin():
        user_res = db_conn.execute(text("INSERT INTO ost_user (org_id, name, created, updated, default_email_id) VALUES (0, 'CID User', NOW(), NOW(), 0)"))
        user_id = user_res.lastrowid
        email_res = db_conn.execute(text("INSERT INTO ost_user_email (user_id, address) VALUES (:uid, 'cid@example.com')"), {"uid": user_id})
        db_conn.execute(text("UPDATE ost_user SET default_email_id = :eid WHERE id = :uid"), {"eid": email_res.lastrowid, "uid": user_id})

        ticket_res = db_conn.execute(text("INSERT INTO ost_ticket (number, user_id, status_id, created, updated) VALUES ('CID-1', :uid, 1, NOW(), NOW())"), {"uid": user_id})
        ticket_id = ticket_res.lastrowid
        thread_res = db_conn.execute(text("INSERT INTO ost_thread (object_id, object_type, created) VALUES (:tid, 'T', NOW())"), {"tid": ticket_id})
        thread_id = thread_res.lastrowid
        entry_res = db_conn.execute(text(
            "INSERT INTO ost_thread_entry (thread_id, poster, body, created, updated) "
            "VALUES (:thid, 'Poster', '<img src=\"cid:qs0ac0bdyk8bckeiaqnw3gdpsjlkszgm\" alt=\"image\" />', NOW(), NOW())"
        ), {"thid": thread_id})
        entry_id = entry_res.lastrowid
        file_res = db_conn.execute(text("INSERT INTO ost_file (ft, type, size, name, `key`, signature, created) VALUES ('T', 'image/jpeg', 4, 'inline.jpg', 'QS0aC0BDyK8bCKeIaqnw3gDpSjlkSZgM', 'signature', NOW())"))
        file_id = file_res.lastrowid
        db_conn.execute(text("INSERT INTO ost_file_chunk (file_id, chunk_id, filedata) VALUES (:fid, 0, :data)"), {"fid": file_id, "data": b"test"})
        db_conn.execute(text("INSERT INTO ost_attachment (object_id, type, file_id, inline) VALUES (:eid, 'H', :fid, 1)"), {"eid": entry_id, "fid": file_id})

        api_key = "cid-key"
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', :apikey, NOW(), NOW())"), {"apikey": api_key})

    response = client.get(f"/attachments?ticket_ids={ticket_id}", headers={"X-API-Key": api_key})
    assert response.status_code == 200
    assert response.json()[0]["cid"] == "qs0ac0bdyk8bckeiaqnw3gdpsjlkszgm"


def test_list_attachments_without_stored_chunks_returns_null_content(client: TestClient, db_conn, monkeypatch):
    """
    A file whose bytes live in a non-database storage backend (ost_file.bk
    != 'D', e.g. filesystem storage) has no ost_file_chunk rows. If the
    osTicket HTTP fallback is unconfigured or fails, content must come back
    null, not "" - an empty string would misleadingly imply a genuinely
    empty file.
    """
    import main
    monkeypatch.setattr(main.osticket_client, "fetch_attachment_content", lambda **kwargs: None)

    with db_conn.begin():
        user_res = db_conn.execute(text("INSERT INTO ost_user (org_id, name, created, updated, default_email_id) VALUES (0, 'External Backend User', NOW(), NOW(), 0)"))
        user_id = user_res.lastrowid
        email_res = db_conn.execute(text("INSERT INTO ost_user_email (user_id, address) VALUES (:uid, 'external-backend@example.com')"), {"uid": user_id})
        db_conn.execute(text("UPDATE ost_user SET default_email_id = :eid WHERE id = :uid"), {"eid": email_res.lastrowid, "uid": user_id})

        ticket_res = db_conn.execute(text("INSERT INTO ost_ticket (number, user_id, status_id, created, updated) VALUES ('EXT-BACKEND-1', :uid, 1, NOW(), NOW())"), {"uid": user_id})
        ticket_id = ticket_res.lastrowid
        thread_res = db_conn.execute(text("INSERT INTO ost_thread (object_id, object_type, created) VALUES (:tid, 'T', NOW())"), {"tid": ticket_id})
        thread_id = thread_res.lastrowid
        entry_res = db_conn.execute(text("INSERT INTO ost_thread_entry (thread_id, poster, body, created, updated) VALUES (:thid, 'Poster', 'Body', NOW(), NOW())"), {"thid": thread_id})
        entry_id = entry_res.lastrowid
        file_res = db_conn.execute(text("INSERT INTO ost_file (ft, bk, type, size, name, `key`, signature, created) VALUES ('T', 'F', 'image/png', 23547, 'screenshot.png', 'key2', 'signature2', NOW())"))
        file_id = file_res.lastrowid
        # No ost_file_chunk row for this file_id - bytes are stored elsewhere.
        db_conn.execute(text("INSERT INTO ost_attachment (object_id, type, file_id, inline) VALUES (:eid, 'H', :fid, 1)"), {"eid": entry_id, "fid": file_id})

        api_key = "external-backend-key"
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', :apikey, NOW(), NOW())"), {"apikey": api_key})

    response = client.get(f"/attachments?ticket_ids={ticket_id}", headers={"X-API-Key": api_key})
    assert response.status_code == 200
    assert len(response.json()) == 1
    assert response.json()[0]["size"] == 23547
    assert response.json()[0]["content"] is None


def test_list_attachments_uses_http_fallback_when_no_chunks(client: TestClient, db_conn, monkeypatch):
    """
    When a file has no ost_file_chunk rows, content is fetched via
    osticket_client.fetch_attachment_content(), keyed by the FILE's id
    (a.file_id / ost_file.id), not the attachment's id - a regression guard
    for a real historical bug where the two were conflated.
    """
    import main

    captured = {}

    def fake_fetch(**kwargs):
        captured.update(kwargs)
        return b"fetched-bytes"

    monkeypatch.setattr(main.osticket_client, "fetch_attachment_content", fake_fetch)

    with db_conn.begin():
        user_res = db_conn.execute(text("INSERT INTO ost_user (org_id, name, created, updated, default_email_id) VALUES (0, 'Fallback User', NOW(), NOW(), 0)"))
        user_id = user_res.lastrowid
        email_res = db_conn.execute(text("INSERT INTO ost_user_email (user_id, address) VALUES (:uid, 'fallback@example.com')"), {"uid": user_id})
        db_conn.execute(text("UPDATE ost_user SET default_email_id = :eid WHERE id = :uid"), {"eid": email_res.lastrowid, "uid": user_id})

        ticket_res = db_conn.execute(text("INSERT INTO ost_ticket (number, user_id, status_id, created, updated) VALUES ('FALLBACK-1', :uid, 1, NOW(), NOW())"), {"uid": user_id})
        ticket_id = ticket_res.lastrowid
        thread_res = db_conn.execute(text("INSERT INTO ost_thread (object_id, object_type, created) VALUES (:tid, 'T', NOW())"), {"tid": ticket_id})
        thread_id = thread_res.lastrowid
        entry_res = db_conn.execute(text("INSERT INTO ost_thread_entry (thread_id, poster, body, created, updated) VALUES (:thid, 'Poster', 'Body', NOW(), NOW())"), {"thid": thread_id})
        entry_id = entry_res.lastrowid
        file_res = db_conn.execute(text("INSERT INTO ost_file (ft, bk, type, size, name, `key`, signature, created) VALUES ('T', 'F', 'image/png', 5, 'photo.png', 'thekey', 'thehash', NOW())"))
        file_id = file_res.lastrowid
        attachment_res = db_conn.execute(text("INSERT INTO ost_attachment (object_id, type, file_id, inline) VALUES (:eid, 'H', :fid, 1)"), {"eid": entry_id, "fid": file_id})
        attachment_id = attachment_res.lastrowid

        api_key = "fallback-key"
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', :apikey, NOW(), NOW())"), {"apikey": api_key})

    response = client.get(f"/attachments?ticket_ids={ticket_id}", headers={"X-API-Key": api_key})
    assert response.status_code == 200
    assert response.json()[0]["content"] == base64.b64encode(b"fetched-bytes").decode("ascii")

    assert captured["file_id"] == file_id
    assert captured["attachment_id"] == attachment_id
    assert captured["key"] == "thekey"
    assert captured["file_hash"] == "thehash"


def test_list_attachments_prefers_db_chunks_over_http_fallback(client: TestClient, db_conn, monkeypatch):
    """When ost_file_chunk has data, the HTTP fallback must never be called."""
    import main

    def fail_if_called(**kwargs):
        raise AssertionError("fetch_attachment_content should not be called when DB chunks exist")

    monkeypatch.setattr(main.osticket_client, "fetch_attachment_content", fail_if_called)

    with db_conn.begin():
        user_res = db_conn.execute(text("INSERT INTO ost_user (org_id, name, created, updated, default_email_id) VALUES (0, 'DB Chunks User', NOW(), NOW(), 0)"))
        user_id = user_res.lastrowid
        email_res = db_conn.execute(text("INSERT INTO ost_user_email (user_id, address) VALUES (:uid, 'db-chunks@example.com')"), {"uid": user_id})
        db_conn.execute(text("UPDATE ost_user SET default_email_id = :eid WHERE id = :uid"), {"eid": email_res.lastrowid, "uid": user_id})

        ticket_res = db_conn.execute(text("INSERT INTO ost_ticket (number, user_id, status_id, created, updated) VALUES ('DB-CHUNKS-1', :uid, 1, NOW(), NOW())"), {"uid": user_id})
        ticket_id = ticket_res.lastrowid
        thread_res = db_conn.execute(text("INSERT INTO ost_thread (object_id, object_type, created) VALUES (:tid, 'T', NOW())"), {"tid": ticket_id})
        thread_id = thread_res.lastrowid
        entry_res = db_conn.execute(text("INSERT INTO ost_thread_entry (thread_id, poster, body, created, updated) VALUES (:thid, 'Poster', 'Body', NOW(), NOW())"), {"thid": thread_id})
        entry_id = entry_res.lastrowid
        file_res = db_conn.execute(text("INSERT INTO ost_file (ft, type, size, name, `key`, signature, created) VALUES ('T', 'text/plain', 4, 'test.txt', 'key3', 'signature3', NOW())"))
        file_id = file_res.lastrowid
        db_conn.execute(text("INSERT INTO ost_file_chunk (file_id, chunk_id, filedata) VALUES (:fid, 0, :data)"), {"fid": file_id, "data": b"test"})
        db_conn.execute(text("INSERT INTO ost_attachment (object_id, type, file_id, inline) VALUES (:eid, 'H', :fid, 0)"), {"eid": entry_id, "fid": file_id})

        api_key = "db-chunks-key"
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', :apikey, NOW(), NOW())"), {"apikey": api_key})

    response = client.get(f"/attachments?ticket_ids={ticket_id}", headers={"X-API-Key": api_key})
    assert response.status_code == 200
    assert response.json()[0]["content"] == base64.b64encode(b"test").decode("ascii")


def test_list_attachments_not_found(client: TestClient, db_conn):
    with db_conn.begin():
        api_key = "top-level-attachment-not-found-key"
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', :apikey, NOW(), NOW())"), {"apikey": api_key})

    response = client.get("/attachments?ticket_ids=99999", headers={"X-API-Key": api_key})
    assert response.status_code == 404


def test_list_attachments_missing_ticket_ids(client: TestClient, db_conn):
    with db_conn.begin():
        api_key = "top-level-attachment-missing-ids-key"
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', :apikey, NOW(), NOW())"), {"apikey": api_key})

    response = client.get("/attachments", headers={"X-API-Key": api_key})
    assert response.status_code == 422


def test_add_attachment_file_too_large(client: TestClient, db_conn, monkeypatch):
    with db_conn.begin():
        user_res = db_conn.execute(text("INSERT INTO ost_user (org_id, name, created, updated, default_email_id) VALUES (0, 'Upload Limit User', NOW(), NOW(), 0)"))
        user_id = user_res.lastrowid
        email_res = db_conn.execute(text("INSERT INTO ost_user_email (user_id, address) VALUES (:uid, 'uploadlimit@example.com')"), {"uid": user_id})
        db_conn.execute(text("UPDATE ost_user SET default_email_id = :eid WHERE id = :uid"), {"eid": email_res.lastrowid, "uid": user_id})

        ticket_res = db_conn.execute(text("INSERT INTO ost_ticket (number, user_id, status_id, created, updated) VALUES ('UL-1', :uid, 1, NOW(), NOW())"), {"uid": user_id})
        ticket_id = ticket_res.lastrowid

        thread_res = db_conn.execute(text("INSERT INTO ost_thread (object_id, object_type, created) VALUES (:tid, 'T', NOW())"), {"tid": ticket_id})
        thread_id = thread_res.lastrowid
        entry_res = db_conn.execute(text("INSERT INTO ost_thread_entry (thread_id, poster, body, created, updated) VALUES (:thid, 'Poster', 'Body', NOW(), NOW())"), {"thid": thread_id})
        entry_id = entry_res.lastrowid

        api_key = "upload-limit-key"
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', :apikey, NOW(), NOW())"), {"apikey": api_key})

    import main
    monkeypatch.setattr(main, "MAX_UPLOAD_BYTES", 10)
    monkeypatch.setattr(main, "MAX_UPLOAD_MB", 0)

    headers = {"X-API-Key": api_key}
    oversized = io.BytesIO(b"A" * 11)
    response = client.post(f"/tickets/{ticket_id}/messages/{entry_id}/attach", headers=headers, files={"file": ("big.txt", oversized, "text/plain")})
    assert response.status_code == 413
    assert "0 MB" in response.json()["detail"]


def test_add_attachment_db_error(client: TestClient, db_conn, monkeypatch):
    with db_conn.begin():
        api_key = "attach-db-error-key"
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', :apikey, NOW(), NOW())"), {"apikey": api_key})

    import main
    original_begin = main.engine.begin

    def mock_begin():
        raise Exception("Simulated DB failure")

    monkeypatch.setattr(main.engine, "begin", mock_begin)

    headers = {"X-API-Key": api_key}
    response = client.post("/tickets/1/messages/1/attach", headers=headers, files={"file": ("test.txt", io.BytesIO(b"data"), "text/plain")})
    assert response.status_code == 500
    assert "attachment" in response.json()["detail"].lower()


def test_add_note_to_ticket(client: TestClient, db_conn):
    with db_conn.begin():
        user_res = db_conn.execute(text("INSERT INTO ost_user (org_id, name, created, updated, default_email_id) VALUES (0, 'Note User', NOW(), NOW(), 0)"))
        user_id = user_res.lastrowid
        email_res = db_conn.execute(text("INSERT INTO ost_user_email (user_id, address) VALUES (:uid, 'note@example.com')"), {"uid": user_id})
        db_conn.execute(text("UPDATE ost_user SET default_email_id = :eid WHERE id = :uid"), {"eid": email_res.lastrowid, "uid": user_id})

        ticket_res = db_conn.execute(text("INSERT INTO ost_ticket (number, user_id, status_id, created, updated) VALUES ('NOTE-1', :uid, 1, NOW(), NOW())"), {"uid": user_id})
        ticket_id = ticket_res.lastrowid

        db_conn.execute(text("INSERT INTO ost_thread (object_id, object_type, created) VALUES (:tid, 'T', NOW())"), {"tid": ticket_id})

        api_key = "note-key"
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', :apikey, NOW(), NOW())"), {"apikey": api_key})

    headers = {"X-API-Key": api_key}
    note_data = {"body": "Forwarded to Ops as ticket #456.", "poster": "Ticket-Sync"}
    response = client.post(f"/tickets/{ticket_id}/note", headers=headers, json=note_data)
    assert response.status_code == 200
    entry_id = response.json()["entry_id"]
    assert entry_id > 0

    with db_conn.begin():
        row = db_conn.execute(text("SELECT type, body, poster, title FROM ost_thread_entry WHERE id = :id"), {"id": entry_id}).mappings().first()
    assert row["type"] == "N"
    assert row["body"] == "Forwarded to Ops as ticket #456."
    assert row["poster"] == "Ticket-Sync"
    assert row["title"] == ""


def test_add_note_to_ticket_via_notes_endpoint(client: TestClient, db_conn):
    with db_conn.begin():
        user_res = db_conn.execute(text("INSERT INTO ost_user (org_id, name, created, updated, default_email_id) VALUES (0, 'Notes Endpoint User', NOW(), NOW(), 0)"))
        user_id = user_res.lastrowid
        email_res = db_conn.execute(text("INSERT INTO ost_user_email (user_id, address) VALUES (:uid, 'notes-endpoint@example.com')"), {"uid": user_id})
        db_conn.execute(text("UPDATE ost_user SET default_email_id = :eid WHERE id = :uid"), {"eid": email_res.lastrowid, "uid": user_id})

        ticket_res = db_conn.execute(text("INSERT INTO ost_ticket (number, user_id, status_id, created, updated) VALUES ('NOTES-EP-1', :uid, 1, NOW(), NOW())"), {"uid": user_id})
        ticket_id = ticket_res.lastrowid

        db_conn.execute(text("INSERT INTO ost_thread (object_id, object_type, created) VALUES (:tid, 'T', NOW())"), {"tid": ticket_id})

        api_key = "notes-endpoint-key"
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', :apikey, NOW(), NOW())"), {"apikey": api_key})

    headers = {"X-API-Key": api_key}
    response = client.post(f"/tickets/{ticket_id}/notes", headers=headers, json={"body": "Note via the new endpoint."})
    assert response.status_code == 200
    entry_id = response.json()["entry_id"]
    assert entry_id > 0

    with db_conn.begin():
        row = db_conn.execute(text("SELECT type, body FROM ost_thread_entry WHERE id = :id"), {"id": entry_id}).mappings().first()
    assert row["type"] == "N"
    assert row["body"] == "Note via the new endpoint."


def test_add_note_body_too_long(client: TestClient, db_conn):
    with db_conn.begin():
        api_key = "note-too-long-key"
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', :apikey, NOW(), NOW())"), {"apikey": api_key})

    headers = {"X-API-Key": api_key}
    response = client.post("/tickets/1/notes", headers=headers, json={"body": "x" * 65536})
    assert response.status_code == 422


def test_add_message_to_ticket_returns_thread_and_entry_ids(client: TestClient, db_conn):
    with db_conn.begin():
        user_res = db_conn.execute(text("INSERT INTO ost_user (org_id, name, created, updated, default_email_id) VALUES (0, 'Message User', NOW(), NOW(), 0)"))
        user_id = user_res.lastrowid
        email_res = db_conn.execute(text("INSERT INTO ost_user_email (user_id, address) VALUES (:uid, 'message@example.com')"), {"uid": user_id})
        db_conn.execute(text("UPDATE ost_user SET default_email_id = :eid WHERE id = :uid"), {"eid": email_res.lastrowid, "uid": user_id})

        ticket_res = db_conn.execute(text("INSERT INTO ost_ticket (number, user_id, status_id, created, updated) VALUES ('MESSAGE-1', :uid, 1, NOW(), NOW())"), {"uid": user_id})
        ticket_id = ticket_res.lastrowid
        thread_res = db_conn.execute(text("INSERT INTO ost_thread (object_id, object_type, created) VALUES (:tid, 'T', NOW())"), {"tid": ticket_id})
        thread_id = thread_res.lastrowid

        api_key = "message-key"
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', :apikey, NOW(), NOW())"), {"apikey": api_key})

    response = client.post(
        f"/tickets/{ticket_id}/message",
        headers={"X-API-Key": api_key},
        json={"title": "A reply", "body": "The requested update is ready."},
    )
    assert response.status_code == 200
    assert response.json()["thread_id"] == thread_id
    entry_id = response.json()["entry_id"]
    assert entry_id > 0

    with db_conn.begin():
        row = db_conn.execute(text("SELECT thread_id, user_id, type, body, poster, title FROM ost_thread_entry WHERE id = :id"), {"id": entry_id}).mappings().first()
    assert row["thread_id"] == thread_id
    assert row["user_id"] == user_id
    assert row["type"] == "M"
    assert row["body"] == "The requested update is ready."
    assert row["poster"] == "API"
    assert row["title"] == "A reply"


def test_add_message_via_messages_endpoint(client: TestClient, db_conn):
    with db_conn.begin():
        user_res = db_conn.execute(text("INSERT INTO ost_user (org_id, name, created, updated, default_email_id) VALUES (0, 'Messages Endpoint User', NOW(), NOW(), 0)"))
        user_id = user_res.lastrowid
        email_res = db_conn.execute(text("INSERT INTO ost_user_email (user_id, address) VALUES (:uid, 'messages-endpoint@example.com')"), {"uid": user_id})
        db_conn.execute(text("UPDATE ost_user SET default_email_id = :eid WHERE id = :uid"), {"eid": email_res.lastrowid, "uid": user_id})

        ticket_res = db_conn.execute(text("INSERT INTO ost_ticket (number, user_id, status_id, created, updated) VALUES ('MESSAGES-EP-1', :uid, 1, NOW(), NOW())"), {"uid": user_id})
        ticket_id = ticket_res.lastrowid
        thread_res = db_conn.execute(text("INSERT INTO ost_thread (object_id, object_type, created) VALUES (:tid, 'T', NOW())"), {"tid": ticket_id})
        thread_id = thread_res.lastrowid

        api_key = "messages-endpoint-key"
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', :apikey, NOW(), NOW())"), {"apikey": api_key})

    response = client.post(
        f"/tickets/{ticket_id}/messages",
        headers={"X-API-Key": api_key},
        json={"title": "A reply", "body": "Sent via the new endpoint."},
    )
    assert response.status_code == 200
    assert response.json()["thread_id"] == thread_id
    entry_id = response.json()["entry_id"]
    assert entry_id > 0

    with db_conn.begin():
        row = db_conn.execute(text("SELECT thread_id, type, body FROM ost_thread_entry WHERE id = :id"), {"id": entry_id}).mappings().first()
    assert row["thread_id"] == thread_id
    assert row["type"] == "M"
    assert row["body"] == "Sent via the new endpoint."


def test_add_message_body_too_long(client: TestClient, db_conn):
    with db_conn.begin():
        api_key = "message-too-long-key"
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', :apikey, NOW(), NOW())"), {"apikey": api_key})

    headers = {"X-API-Key": api_key}
    response = client.post("/tickets/1/messages", headers=headers, json={"body": "x" * 65536})
    assert response.status_code == 422


def test_add_note_default_poster(client: TestClient, db_conn):
    with db_conn.begin():
        user_res = db_conn.execute(text("INSERT INTO ost_user (org_id, name, created, updated, default_email_id) VALUES (0, 'Note User 2', NOW(), NOW(), 0)"))
        user_id = user_res.lastrowid
        email_res = db_conn.execute(text("INSERT INTO ost_user_email (user_id, address) VALUES (:uid, 'note2@example.com')"), {"uid": user_id})
        db_conn.execute(text("UPDATE ost_user SET default_email_id = :eid WHERE id = :uid"), {"eid": email_res.lastrowid, "uid": user_id})

        ticket_res = db_conn.execute(text("INSERT INTO ost_ticket (number, user_id, status_id, created, updated) VALUES ('NOTE-2', :uid, 1, NOW(), NOW())"), {"uid": user_id})
        ticket_id = ticket_res.lastrowid

        db_conn.execute(text("INSERT INTO ost_thread (object_id, object_type, created) VALUES (:tid, 'T', NOW())"), {"tid": ticket_id})

        api_key = "note-default-poster-key"
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', :apikey, NOW(), NOW())"), {"apikey": api_key})

    headers = {"X-API-Key": api_key}
    response = client.post(f"/tickets/{ticket_id}/note", headers=headers, json={"body": "No poster given."})
    assert response.status_code == 200

    with db_conn.begin():
        row = db_conn.execute(text("SELECT poster FROM ost_thread_entry WHERE id = :id"), {"id": response.json()["entry_id"]}).mappings().first()
    assert row["poster"] == "API"


def test_add_note_ticket_not_found(client: TestClient, db_conn):
    with db_conn.begin():
        api_key = "note-not-found-key"
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', :apikey, NOW(), NOW())"), {"apikey": api_key})

    headers = {"X-API-Key": api_key}
    response = client.post("/tickets/99999/note", headers=headers, json={"body": "Should not be created."})
    assert response.status_code == 404


def test_add_note_db_error(client: TestClient, db_conn, monkeypatch):
    with db_conn.begin():
        api_key = "note-db-error-key"
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', :apikey, NOW(), NOW())"), {"apikey": api_key})

    import main
    original_begin = main.engine.begin

    def mock_begin():
        raise Exception("Simulated DB failure")

    monkeypatch.setattr(main.engine, "begin", mock_begin)

    headers = {"X-API-Key": api_key}
    response = client.post("/tickets/1/note", headers=headers, json={"body": "Test"})
    assert response.status_code == 500
    assert "note" in response.json()["detail"].lower()


def test_close_ticket(client: TestClient, db_conn):
    with db_conn.begin():
        user_res = db_conn.execute(text("INSERT INTO ost_user (org_id, name, created, updated, default_email_id) VALUES (0, 'Close User', NOW(), NOW(), 0)"))
        user_id = user_res.lastrowid
        email_res = db_conn.execute(text("INSERT INTO ost_user_email (user_id, address) VALUES (:uid, 'close@example.com')"), {"uid": user_id})
        db_conn.execute(text("UPDATE ost_user SET default_email_id = :eid WHERE id = :uid"), {"eid": email_res.lastrowid, "uid": user_id})
        
        ticket_res = db_conn.execute(text("INSERT INTO ost_ticket (number, user_id, status_id, created, updated) VALUES ('1', :uid, 1, NOW(), NOW())"), {"uid": user_id})
        ticket_id = ticket_res.lastrowid
        
        db_conn.execute(text("INSERT INTO ost_ticket_status (id, name, state, mode, flags, properties, created, updated) VALUES (3, 'Closed', 'closed', 3, 0, '{}', NOW(), NOW())"))
        
        api_key = "close-key"
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', :apikey, NOW(), NOW())"), {"apikey": api_key})

    headers = {"X-API-Key": api_key}
    
    response = client.put(f"/tickets/{ticket_id}/close", headers=headers)
    assert response.status_code == 200
    
    with db_conn.begin():
        result = db_conn.execute(text("SELECT status_id FROM ost_ticket WHERE ticket_id = :tid"), {"tid": ticket_id}).scalar()
        assert result == 3


def test_close_ticket_via_closed_endpoint(client: TestClient, db_conn):
    with db_conn.begin():
        user_res = db_conn.execute(text("INSERT INTO ost_user (org_id, name, created, updated, default_email_id) VALUES (0, 'Closed Endpoint User', NOW(), NOW(), 0)"))
        user_id = user_res.lastrowid
        email_res = db_conn.execute(text("INSERT INTO ost_user_email (user_id, address) VALUES (:uid, 'closed-endpoint@example.com')"), {"uid": user_id})
        db_conn.execute(text("UPDATE ost_user SET default_email_id = :eid WHERE id = :uid"), {"eid": email_res.lastrowid, "uid": user_id})

        ticket_res = db_conn.execute(text("INSERT INTO ost_ticket (number, user_id, status_id, created, updated) VALUES ('CLOSED-EP-1', :uid, 1, NOW(), NOW())"), {"uid": user_id})
        ticket_id = ticket_res.lastrowid

        db_conn.execute(text("INSERT INTO ost_ticket_status (id, name, state, mode, flags, properties, created, updated) VALUES (3, 'Closed', 'closed', 3, 0, '{}', NOW(), NOW())"))

        api_key = "closed-endpoint-key"
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', :apikey, NOW(), NOW())"), {"apikey": api_key})

    headers = {"X-API-Key": api_key}

    response = client.put(f"/tickets/{ticket_id}/closed", headers=headers)
    assert response.status_code == 200
    assert response.json()["status"] == "closed"

    with db_conn.begin():
        result = db_conn.execute(text("SELECT status_id FROM ost_ticket WHERE ticket_id = :tid"), {"tid": ticket_id}).scalar()
        assert result == 3


def test_close_ticket_not_found(client: TestClient, db_conn):
    with db_conn.begin():
        db_conn.execute(text("INSERT INTO ost_ticket_status (name, state, mode, flags, properties, created, updated) VALUES ('Closed', 'closed', 3, 0, '{}', NOW(), NOW())"))
        api_key = "close-not-found-key"
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', :apikey, NOW(), NOW())"), {"apikey": api_key})

    headers = {"X-API-Key": api_key}
    response = client.put("/tickets/99999/close", headers=headers)
    assert response.status_code == 404
    assert response.json()["detail"] == "Ticket not found."


def test_update_ticket_metadata_and_message(client: TestClient, db_conn):
    with db_conn.begin():
        api_key = "ticket-update-key"
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', :apikey, NOW(), NOW())"), {"apikey": api_key})

        user_res = db_conn.execute(text("INSERT INTO ost_user (org_id, name, created, updated, default_email_id) VALUES (0, 'Update User', NOW(), NOW(), 0)"))
        user_id = user_res.lastrowid
        email_res = db_conn.execute(text("INSERT INTO ost_user_email (user_id, address) VALUES (:uid, 'update@example.com')"), {"uid": user_id})
        db_conn.execute(text("UPDATE ost_user SET default_email_id = :eid WHERE id = :uid"), {"eid": email_res.lastrowid, "uid": user_id})

        db_conn.execute(text("INSERT INTO ost_department (id, name, signature, ispublic, created, updated) VALUES (1, 'Support', '', 1, NOW(), NOW())"))
        db_conn.execute(text("INSERT INTO ost_department (id, name, signature, ispublic, created, updated) VALUES (2, 'Sales', '', 1, NOW(), NOW())"))
        db_conn.execute(text("INSERT INTO ost_team (team_id, name, created, updated) VALUES (1, 'First Line', NOW(), NOW())"))
        db_conn.execute(text("INSERT INTO ost_team (team_id, name, created, updated) VALUES (2, 'Escalations', NOW(), NOW())"))
        db_conn.execute(text("INSERT INTO ost_ticket_status (id, name, state, mode, flags, properties, created, updated) VALUES (1, 'Open', 'open', 3, 0, '{}', NOW(), NOW())"))
        db_conn.execute(text("INSERT INTO ost_ticket_status (id, name, state, mode, flags, properties, created, updated) VALUES (2, 'Pending', 'pending', 3, 0, '{}', NOW(), NOW())"))

        ticket_res = db_conn.execute(text("INSERT INTO ost_ticket (number, user_id, dept_id, team_id, status_id, created, updated) VALUES ('UPD-1', :uid, 1, 1, 1, NOW(), NOW())"), {"uid": user_id})
        ticket_id = ticket_res.lastrowid

        thread_res = db_conn.execute(text("INSERT INTO ost_thread (object_id, object_type, created) VALUES (:tid, 'T', NOW())"), {"tid": ticket_id})
        thread_id = thread_res.lastrowid
        entry_res = db_conn.execute(text("INSERT INTO ost_thread_entry (thread_id, poster, title, body, created, updated) VALUES (:thid, 'Poster', 'Original subject', 'Original body', NOW(), NOW())"), {"thid": thread_id})
        entry_id = entry_res.lastrowid

    headers = {"X-API-Key": api_key}

    status_response = client.put(f"/tickets/{ticket_id}/status", headers=headers, json={"status_id": 2})
    assert status_response.status_code == 200
    assert status_response.json()["status"] == "updated"

    dept_response = client.put(f"/tickets/{ticket_id}/department", headers=headers, json={"dept_id": 2})
    assert dept_response.status_code == 200
    assert dept_response.json()["status"] == "updated"

    team_response = client.put(f"/tickets/{ticket_id}/team", headers=headers, json={"team_id": 2})
    assert team_response.status_code == 200
    assert team_response.json()["status"] == "updated"

    message_response = client.put(f"/tickets/{ticket_id}/message", headers=headers, json={"title": "Updated subject", "body": "Updated body"})
    assert message_response.status_code == 200
    assert message_response.json()["status"] == "updated"

    with db_conn.begin():
        updated_entry = db_conn.execute(text("SELECT title, body FROM ost_thread_entry WHERE id = :eid"), {"eid": entry_id}).mappings().first()
        updated_ticket = db_conn.execute(text("SELECT status_id, dept_id, team_id FROM ost_ticket WHERE ticket_id = :tid"), {"tid": ticket_id}).mappings().first()

    assert updated_entry["title"] == "Updated subject"
    assert updated_entry["body"] == "Updated body"
    assert updated_ticket["status_id"] == 2
    assert updated_ticket["dept_id"] == 2
    assert updated_ticket["team_id"] == 2


def test_patch_ticket_metadata_and_message_entry(client: TestClient, db_conn):
    with db_conn.begin():
        api_key = "ticket-patch-key"
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', :apikey, NOW(), NOW())"), {"apikey": api_key})

        user_res = db_conn.execute(text("INSERT INTO ost_user (org_id, name, created, updated, default_email_id) VALUES (0, 'Patch User', NOW(), NOW(), 0)"))
        user_id = user_res.lastrowid
        email_res = db_conn.execute(text("INSERT INTO ost_user_email (user_id, address) VALUES (:uid, 'patch@example.com')"), {"uid": user_id})
        db_conn.execute(text("UPDATE ost_user SET default_email_id = :eid WHERE id = :uid"), {"eid": email_res.lastrowid, "uid": user_id})

        db_conn.execute(text("INSERT INTO ost_department (id, name, signature, ispublic, created, updated) VALUES (1, 'Support', '', 1, NOW(), NOW())"))
        db_conn.execute(text("INSERT INTO ost_department (id, name, signature, ispublic, created, updated) VALUES (2, 'Sales', '', 1, NOW(), NOW())"))
        db_conn.execute(text("INSERT INTO ost_team (team_id, name, created, updated) VALUES (1, 'First Line', NOW(), NOW())"))
        db_conn.execute(text("INSERT INTO ost_team (team_id, name, created, updated) VALUES (2, 'Escalations', NOW(), NOW())"))
        db_conn.execute(text("INSERT INTO ost_ticket_status (id, name, state, mode, flags, properties, created, updated) VALUES (1, 'Open', 'open', 3, 0, '{}', NOW(), NOW())"))
        db_conn.execute(text("INSERT INTO ost_ticket_status (id, name, state, mode, flags, properties, created, updated) VALUES (2, 'Pending', 'pending', 3, 0, '{}', NOW(), NOW())"))

        ticket_res = db_conn.execute(text("INSERT INTO ost_ticket (number, user_id, dept_id, team_id, status_id, created, updated) VALUES ('PATCH-1', :uid, 1, 1, 1, NOW(), NOW())"), {"uid": user_id})
        ticket_id = ticket_res.lastrowid

        thread_res = db_conn.execute(text("INSERT INTO ost_thread (object_id, object_type, created) VALUES (:tid, 'T', NOW())"), {"tid": ticket_id})
        thread_id = thread_res.lastrowid
        entry_res = db_conn.execute(text("INSERT INTO ost_thread_entry (thread_id, poster, title, body, created, updated) VALUES (:thid, 'Poster', 'Original subject', 'Original body', NOW(), NOW())"), {"thid": thread_id})
        entry_id = entry_res.lastrowid

    headers = {"X-API-Key": api_key}

    status_response = client.patch(f"/tickets/{ticket_id}/status", headers=headers, json={"status_id": 2})
    assert status_response.status_code == 200
    assert status_response.json()["status"] == "updated"

    dept_response = client.patch(f"/tickets/{ticket_id}/department", headers=headers, json={"dept_id": 2})
    assert dept_response.status_code == 200
    assert dept_response.json()["status"] == "updated"

    team_response = client.patch(f"/tickets/{ticket_id}/team", headers=headers, json={"team_id": 2})
    assert team_response.status_code == 200
    assert team_response.json()["status"] == "updated"

    message_response = client.patch(f"/tickets/{ticket_id}/messages/{entry_id}", headers=headers, json={"title": "Updated subject", "body": "Updated body"})
    assert message_response.status_code == 200
    assert message_response.json()["status"] == "updated"

    with db_conn.begin():
        updated_entry = db_conn.execute(text("SELECT title, body FROM ost_thread_entry WHERE id = :eid"), {"eid": entry_id}).mappings().first()
        updated_ticket = db_conn.execute(text("SELECT status_id, dept_id, team_id FROM ost_ticket WHERE ticket_id = :tid"), {"tid": ticket_id}).mappings().first()

    assert updated_entry["title"] == "Updated subject"
    assert updated_entry["body"] == "Updated body"
    assert updated_ticket["status_id"] == 2
    assert updated_ticket["dept_id"] == 2
    assert updated_ticket["team_id"] == 2


def test_update_ticket_message_entry(client: TestClient, db_conn):
    with db_conn.begin():
        api_key = "ticket-update-entry-key"
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', :apikey, NOW(), NOW())"), {"apikey": api_key})

        user_res = db_conn.execute(text("INSERT INTO ost_user (org_id, name, created, updated, default_email_id) VALUES (0, 'Update Entry User', NOW(), NOW(), 0)"))
        user_id = user_res.lastrowid
        email_res = db_conn.execute(text("INSERT INTO ost_user_email (user_id, address) VALUES (:uid, 'update-entry@example.com')"), {"uid": user_id})
        db_conn.execute(text("UPDATE ost_user SET default_email_id = :eid WHERE id = :uid"), {"eid": email_res.lastrowid, "uid": user_id})

        ticket_res = db_conn.execute(text("INSERT INTO ost_ticket (number, user_id, status_id, created, updated) VALUES ('UPD-ENTRY-1', :uid, 1, NOW(), NOW())"), {"uid": user_id})
        ticket_id = ticket_res.lastrowid

        thread_res = db_conn.execute(text("INSERT INTO ost_thread (object_id, object_type, created) VALUES (:tid, 'T', NOW())"), {"tid": ticket_id})
        thread_id = thread_res.lastrowid
        first_entry_res = db_conn.execute(text("INSERT INTO ost_thread_entry (thread_id, type, poster, title, body, created, updated) VALUES (:thid, 'M', 'Poster', 'First subject', 'First body', NOW(), NOW())"), {"thid": thread_id})
        first_entry_id = first_entry_res.lastrowid
        second_entry_res = db_conn.execute(text("INSERT INTO ost_thread_entry (thread_id, type, poster, title, body, created, updated) VALUES (:thid, 'R', 'Poster', 'Second subject', 'Second body', NOW(), NOW())"), {"thid": thread_id})
        second_entry_id = second_entry_res.lastrowid

    headers = {"X-API-Key": api_key}

    response = client.put(f"/tickets/{ticket_id}/messages/{first_entry_id}", headers=headers, json={"body": "Updated first body"})
    assert response.status_code == 200
    assert response.json()["status"] == "updated"

    with db_conn.begin():
        first_entry = db_conn.execute(text("SELECT title, body FROM ost_thread_entry WHERE id = :eid"), {"eid": first_entry_id}).mappings().first()
        second_entry = db_conn.execute(text("SELECT title, body FROM ost_thread_entry WHERE id = :eid"), {"eid": second_entry_id}).mappings().first()

    assert first_entry["title"] == "First subject"
    assert first_entry["body"] == "Updated first body"
    assert second_entry["body"] == "Second body"


def test_update_ticket_message_entry_not_found(client: TestClient, db_conn):
    with db_conn.begin():
        api_key = "ticket-update-entry-not-found-key"
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', :apikey, NOW(), NOW())"), {"apikey": api_key})

    response = client.put("/tickets/99999/messages/99999", headers={"X-API-Key": api_key}, json={"body": "x"})
    assert response.status_code == 404


def test_update_ticket_message_entry_requires_title_or_body(client: TestClient, db_conn):
    with db_conn.begin():
        api_key = "ticket-update-entry-empty-key"
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', :apikey, NOW(), NOW())"), {"apikey": api_key})

    response = client.put("/tickets/1/messages/1", headers={"X-API-Key": api_key}, json={})
    assert response.status_code == 400


def test_update_ticket_message_entry_body_too_long(client: TestClient, db_conn):
    with db_conn.begin():
        api_key = "ticket-update-entry-too-long-key"
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', :apikey, NOW(), NOW())"), {"apikey": api_key})

    response = client.put("/tickets/1/messages/1", headers={"X-API-Key": api_key}, json={"body": "x" * 65536})
    assert response.status_code == 422


def test_update_ticket_attachment(client: TestClient, db_conn):
    with db_conn.begin():
        api_key = "ticket-attachment-update-key"
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', :apikey, NOW(), NOW())"), {"apikey": api_key})

        user_res = db_conn.execute(text("INSERT INTO ost_user (org_id, name, created, updated, default_email_id) VALUES (0, 'Attachment User', NOW(), NOW(), 0)"))
        user_id = user_res.lastrowid
        email_res = db_conn.execute(text("INSERT INTO ost_user_email (user_id, address) VALUES (:uid, 'attachment-update-unique@example.com')"), {"uid": user_id})
        db_conn.execute(text("UPDATE ost_user SET default_email_id = :eid WHERE id = :uid"), {"eid": email_res.lastrowid, "uid": user_id})

        ticket_res = db_conn.execute(text("INSERT INTO ost_ticket (number, user_id, status_id, created, updated) VALUES ('ATT-1', :uid, 1, NOW(), NOW())"), {"uid": user_id})
        ticket_id = ticket_res.lastrowid

        thread_res = db_conn.execute(text("INSERT INTO ost_thread (object_id, object_type, created) VALUES (:tid, 'T', NOW())"), {"tid": ticket_id})
        thread_id = thread_res.lastrowid
        entry_res = db_conn.execute(text("INSERT INTO ost_thread_entry (thread_id, poster, body, created, updated) VALUES (:thid, 'Poster', 'Body', NOW(), NOW())"), {"thid": thread_id})
        entry_id = entry_res.lastrowid

        file_res = db_conn.execute(text("INSERT INTO ost_file (ft, type, size, name, `key`, signature, created) VALUES ('T', 'text/plain', 4, 'old.txt', 'oldkey', 'oldsig', NOW())"))
        file_id = file_res.lastrowid
        db_conn.execute(text("INSERT INTO ost_file_chunk (file_id, chunk_id, filedata) VALUES (:fid, 0, :d)"), {"fid": file_id, "d": b"old"})
        db_conn.execute(text("INSERT INTO ost_attachment (object_id, type, file_id) VALUES (:eid, 'H', :fid)"), {"eid": entry_id, "fid": file_id})

    headers = {"X-API-Key": api_key}
    response = client.put(f"/tickets/{ticket_id}/attachment/{file_id}", headers=headers, files={"file": ("new.txt", io.BytesIO(b"new-data"), "text/plain")})
    assert response.status_code == 200
    assert response.json()["status"] == "updated"

    with db_conn.begin():
        updated_file = db_conn.execute(text("SELECT name, size FROM ost_file WHERE id = :fid"), {"fid": file_id}).mappings().first()
        updated_chunk = db_conn.execute(
            text("SELECT filedata FROM ost_file_chunk WHERE file_id = :fid AND chunk_id = 0"),
            {"fid": file_id}
        ).mappings().first()

    assert updated_file["name"] == "new.txt"
    assert updated_file["size"] == 8
    assert updated_chunk["filedata"] == b"new-data"


def test_update_ticket_attachment_via_attachments_endpoint(client: TestClient, db_conn):
    with db_conn.begin():
        api_key = "ticket-attachment-endpoint-update-key"
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', :apikey, NOW(), NOW())"), {"apikey": api_key})

        user_res = db_conn.execute(text("INSERT INTO ost_user (org_id, name, created, updated, default_email_id) VALUES (0, 'Attachment Endpoint Update User', NOW(), NOW(), 0)"))
        user_id = user_res.lastrowid
        email_res = db_conn.execute(text("INSERT INTO ost_user_email (user_id, address) VALUES (:uid, 'attachment-endpoint-update@example.com')"), {"uid": user_id})
        db_conn.execute(text("UPDATE ost_user SET default_email_id = :eid WHERE id = :uid"), {"eid": email_res.lastrowid, "uid": user_id})

        ticket_res = db_conn.execute(text("INSERT INTO ost_ticket (number, user_id, status_id, created, updated) VALUES ('ATT-EP-1', :uid, 1, NOW(), NOW())"), {"uid": user_id})
        ticket_id = ticket_res.lastrowid

        thread_res = db_conn.execute(text("INSERT INTO ost_thread (object_id, object_type, created) VALUES (:tid, 'T', NOW())"), {"tid": ticket_id})
        thread_id = thread_res.lastrowid
        entry_res = db_conn.execute(text("INSERT INTO ost_thread_entry (thread_id, poster, body, created, updated) VALUES (:thid, 'Poster', 'Body', NOW(), NOW())"), {"thid": thread_id})
        entry_id = entry_res.lastrowid

        file_res = db_conn.execute(text("INSERT INTO ost_file (ft, type, size, name, `key`, signature, created) VALUES ('T', 'text/plain', 4, 'old.txt', 'oldkey2', 'oldsig2', NOW())"))
        file_id = file_res.lastrowid
        db_conn.execute(text("INSERT INTO ost_file_chunk (file_id, chunk_id, filedata) VALUES (:fid, 0, :d)"), {"fid": file_id, "d": b"old"})
        db_conn.execute(text("INSERT INTO ost_attachment (object_id, type, file_id) VALUES (:eid, 'H', :fid)"), {"eid": entry_id, "fid": file_id})

    headers = {"X-API-Key": api_key}
    response = client.put(f"/tickets/{ticket_id}/attachments/{file_id}", headers=headers, files={"file": ("new.txt", io.BytesIO(b"new-data"), "text/plain")})
    assert response.status_code == 200
    assert response.json()["status"] == "updated"

    with db_conn.begin():
        updated_file = db_conn.execute(text("SELECT name, size FROM ost_file WHERE id = :fid"), {"fid": file_id}).mappings().first()

    assert updated_file["name"] == "new.txt"
    assert updated_file["size"] == 8


def test_patch_ticket_attachment(client: TestClient, db_conn):
    with db_conn.begin():
        api_key = "ticket-attachment-patch-key"
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', :apikey, NOW(), NOW())"), {"apikey": api_key})

        user_res = db_conn.execute(text("INSERT INTO ost_user (org_id, name, created, updated, default_email_id) VALUES (0, 'Attachment Patch User', NOW(), NOW(), 0)"))
        user_id = user_res.lastrowid
        email_res = db_conn.execute(text("INSERT INTO ost_user_email (user_id, address) VALUES (:uid, 'attachment-patch@example.com')"), {"uid": user_id})
        db_conn.execute(text("UPDATE ost_user SET default_email_id = :eid WHERE id = :uid"), {"eid": email_res.lastrowid, "uid": user_id})

        ticket_res = db_conn.execute(text("INSERT INTO ost_ticket (number, user_id, status_id, created, updated) VALUES ('ATT-PATCH-1', :uid, 1, NOW(), NOW())"), {"uid": user_id})
        ticket_id = ticket_res.lastrowid

        thread_res = db_conn.execute(text("INSERT INTO ost_thread (object_id, object_type, created) VALUES (:tid, 'T', NOW())"), {"tid": ticket_id})
        thread_id = thread_res.lastrowid
        entry_res = db_conn.execute(text("INSERT INTO ost_thread_entry (thread_id, poster, body, created, updated) VALUES (:thid, 'Poster', 'Body', NOW(), NOW())"), {"thid": thread_id})
        entry_id = entry_res.lastrowid

        file_res = db_conn.execute(text("INSERT INTO ost_file (ft, type, size, name, `key`, signature, created) VALUES ('T', 'text/plain', 4, 'old.txt', 'oldkey3', 'oldsig3', NOW())"))
        file_id = file_res.lastrowid
        db_conn.execute(text("INSERT INTO ost_file_chunk (file_id, chunk_id, filedata) VALUES (:fid, 0, :d)"), {"fid": file_id, "d": b"old"})
        db_conn.execute(text("INSERT INTO ost_attachment (object_id, type, file_id) VALUES (:eid, 'H', :fid)"), {"eid": entry_id, "fid": file_id})

    headers = {"X-API-Key": api_key}
    response = client.patch(f"/tickets/{ticket_id}/attachments/{file_id}", headers=headers, files={"file": ("new.txt", io.BytesIO(b"new-data"), "text/plain")})
    assert response.status_code == 200
    assert response.json()["status"] == "updated"

    with db_conn.begin():
        updated_file = db_conn.execute(text("SELECT name, size FROM ost_file WHERE id = :fid"), {"fid": file_id}).mappings().first()

    assert updated_file["name"] == "new.txt"
    assert updated_file["size"] == 8


def test_get_ticket_with_various_custom_fields(client: TestClient, db_conn: Connection):
    """
    Tests the custom field parsing logic for various data types:
    1. A JSON dictionary (dropdown choice).
    2. A JSON number.
    3. A plain text string (invalid JSON).
    4. A NULL value.
    """
    with db_conn.begin():
        # --- 1. Basic Setup ---
        api_key = "custom-fields-key"
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', :apikey, NOW(), NOW())"), {"apikey": api_key})
        user_res = db_conn.execute(text("INSERT INTO ost_user (org_id, default_email_id, name, created, updated) VALUES (0, 0, 'CF User', NOW(), NOW())"))
        user_id = user_res.lastrowid
        email_res = db_conn.execute(text("INSERT INTO ost_user_email (user_id, address) VALUES (:uid, 'cf_user@example.com')"), {"uid": user_id})
        db_conn.execute(text("UPDATE ost_user SET default_email_id = :eid WHERE id = :uid"), {"eid": email_res.lastrowid, "uid": user_id})
        ticket_res = db_conn.execute(text("INSERT INTO ost_ticket (number, user_id, status_id, created, updated) VALUES ('CF-1', :uid, 1, NOW(), NOW())"), {"uid": user_id})
        db_conn.execute(text("INSERT INTO ost_ticket_status (id, name, state, properties, created, updated) VALUES (1, 'Open', 'open', '{}', NOW(), NOW())"))
        ticket_id = ticket_res.lastrowid

        # --- 2. Form and Fields Setup ---
        form_res = db_conn.execute(text("INSERT INTO ost_form (title, created, updated) VALUES ('Test Form', NOW(), NOW())"))
        form_id = form_res.lastrowid
        
        field_choice_res = db_conn.execute(text("INSERT INTO ost_form_field (form_id, label, name, type, sort, created, updated) VALUES (:fid, 'Choice', 'choice_field', 'choices', 1, NOW(), NOW())"), {"fid": form_id})
        field_choice_id = field_choice_res.lastrowid
        field_number_res = db_conn.execute(text("INSERT INTO ost_form_field (form_id, label, name, type, sort, created, updated) VALUES (:fid, 'Number', 'number_field', 'text', 2, NOW(), NOW())"), {"fid": form_id})
        field_number_id = field_number_res.lastrowid
        field_text_res = db_conn.execute(text("INSERT INTO ost_form_field (form_id, label, name, type, sort, created, updated) VALUES (:fid, 'Text', 'text_field', 'text', 3, NOW(), NOW())"), {"fid": form_id})
        field_text_id = field_text_res.lastrowid
        field_empty_res = db_conn.execute(text("INSERT INTO ost_form_field (form_id, label, name, type, sort, created, updated) VALUES (:fid, 'Empty', 'empty_field', 'text', 4, NOW(), NOW())"), {"fid": form_id})
        field_empty_id = field_empty_res.lastrowid

        # --- 3. Form Entry and Values Setup ---
        entry_res = db_conn.execute(text("INSERT INTO ost_form_entry (form_id, object_id, object_type, created, updated) VALUES (:fid, :tid, 'T', NOW(), NOW())"), {"fid": form_id, "tid": ticket_id})
        entry_id = entry_res.lastrowid

        db_conn.execute(text("INSERT INTO ost_form_entry_values (entry_id, field_id, value) VALUES (:eid, :fid, :val)"), {"eid": entry_id, "fid": field_choice_id, "val": '{"14":"Médis"}'})
        db_conn.execute(text("INSERT INTO ost_form_entry_values (entry_id, field_id, value) VALUES (:eid, :fid, :val)"), {"eid": entry_id, "fid": field_number_id, "val": '123.45'})
        db_conn.execute(text("INSERT INTO ost_form_entry_values (entry_id, field_id, value) VALUES (:eid, :fid, :val)"), {"eid": entry_id, "fid": field_text_id, "val": 'Just a string'})
        db_conn.execute(text("INSERT INTO ost_form_entry_values (entry_id, field_id, value) VALUES (:eid, :fid, NULL)"), {"eid": entry_id, "fid": field_empty_id})

    # --- 4. API Call and Assertions ---
    headers = {"X-API-Key": api_key}
    response = client.get(f"/tickets/{ticket_id}", headers=headers)
    
    assert response.status_code == 200
    custom_fields = response.json()["custom_fields"]
    
    assert custom_fields["choice_field"] == "Médis"
    assert custom_fields["number_field"] == 123.45
    assert custom_fields["text_field"] == "Just a string"
    assert custom_fields["empty_field"] is None


def test_list_tickets_with_custom_field_filters(client: TestClient, db_conn: Connection):
    """
    Tests the custom field filtering logic in the list_tickets endpoint, covering:
    1. Single text field search.
    2. Single JSON choice field search (with special characters).
    3. Multi-value search (comma-separated and repeated param).
    4. Multi-field search (AND condition).
    """
    with db_conn.begin():
        # --- 1. Basic Setup ---
        api_key = "custom-filter-key"
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', :apikey, NOW(), NOW())"), {"apikey": api_key})
        db_conn.execute(text("INSERT INTO ost_ticket_status (id, name, state, properties, created, updated) VALUES (1, 'Open', 'open', '{}', NOW(), NOW())"))

        # --- 2. Form and Fields ---
        form_res = db_conn.execute(text("INSERT INTO ost_form (title, created, updated) VALUES ('Search Form', NOW(), NOW())"))
        form_id = form_res.lastrowid
        field_efr_res = db_conn.execute(text("INSERT INTO ost_form_field (form_id, label, name, type, sort, created, updated) VALUES (:fid, 'EFR', 'EFR', 'choices', 1, NOW(), NOW())"), {"fid": form_id})
        field_efr_id = field_efr_res.lastrowid
        field_order_res = db_conn.execute(text("INSERT INTO ost_form_field (form_id, label, name, type, sort, created, updated) VALUES (:fid, 'Order ID', 'order_id', 'text', 2, NOW(), NOW())"), {"fid": form_id})
        field_order_id = field_order_res.lastrowid

        # --- 3. Tickets and Custom Field Values ---
        # Ticket 1: Médis, ORDER-A
        user1_res = db_conn.execute(text("INSERT INTO ost_user (org_id, default_email_id, name, created, updated) VALUES (0, 0, 'User A', NOW(), NOW())"))
        user1_id = user1_res.lastrowid
        email1_res = db_conn.execute(text("INSERT INTO ost_user_email (user_id, address) VALUES (:uid, 'user_a@example.com')"), {"uid": user1_id})
        db_conn.execute(text("UPDATE ost_user SET default_email_id = :eid WHERE id = :uid"), {"eid": email1_res.lastrowid, "uid": user1_id})
        ticket1_res = db_conn.execute(text("INSERT INTO ost_ticket (number, user_id, status_id, created, updated) VALUES ('T1', :uid, 1, NOW(), NOW())"), {"uid": user1_id})
        ticket1_id = ticket1_res.lastrowid
        entry1_res = db_conn.execute(text("INSERT INTO ost_form_entry (form_id, object_id, object_type, created, updated) VALUES (:fid, :tid, 'T', NOW(), NOW())"), {"fid": form_id, "tid": ticket1_id})
        entry1_id = entry1_res.lastrowid
        db_conn.execute(text("INSERT INTO ost_form_entry_values (entry_id, field_id, value) VALUES (:eid, :fid, :val)"), {"eid": entry1_id, "fid": field_efr_id, "val": '{"14":"Médis"}'})
        db_conn.execute(text("INSERT INTO ost_form_entry_values (entry_id, field_id, value) VALUES (:eid, :fid, :val)"), {"eid": entry1_id, "fid": field_order_id, "val": 'ORDER-A'})

        # Ticket 2: Multicare, ORDER-B
        user2_res = db_conn.execute(text("INSERT INTO ost_user (org_id, default_email_id, name, created, updated) VALUES (0, 0, 'User B', NOW(), NOW())"))
        user2_id = user2_res.lastrowid
        email2_res = db_conn.execute(text("INSERT INTO ost_user_email (user_id, address) VALUES (:uid, 'user_b@example.com')"), {"uid": user2_id})
        db_conn.execute(text("UPDATE ost_user SET default_email_id = :eid WHERE id = :uid"), {"eid": email2_res.lastrowid, "uid": user2_id})
        ticket2_res = db_conn.execute(text("INSERT INTO ost_ticket (number, user_id, status_id, created, updated) VALUES ('T2', :uid, 1, NOW(), NOW())"), {"uid": user2_id})
        ticket2_id = ticket2_res.lastrowid
        entry2_res = db_conn.execute(text("INSERT INTO ost_form_entry (form_id, object_id, object_type, created, updated) VALUES (:fid, :tid, 'T', NOW(), NOW())"), {"fid": form_id, "tid": ticket2_id})
        entry2_id = entry2_res.lastrowid
        db_conn.execute(text("INSERT INTO ost_form_entry_values (entry_id, field_id, value) VALUES (:eid, :fid, :val)"), {"eid": entry2_id, "fid": field_efr_id, "val": '{"15":"Multicare"}'})
        db_conn.execute(text("INSERT INTO ost_form_entry_values (entry_id, field_id, value) VALUES (:eid, :fid, :val)"), {"eid": entry2_id, "fid": field_order_id, "val": 'ORDER-B'})

    headers = {"X-API-Key": api_key}

    # Test 1: Search by JSON choice field with special character
    response = client.get("/tickets?EFR=Médis", headers=headers)
    assert response.status_code == 200
    assert response.json()["total"] == 1
    assert response.json()["items"][0]["number"] == "T1"

    # Test 2: Search by multiple values for one field (comma-separated)
    response = client.get("/tickets?EFR=Médis,Multicare", headers=headers)
    assert response.status_code == 200
    assert response.json()["total"] == 2
    assert {item["number"] for item in response.json()["items"]} == {"T1", "T2"}

    # Test 3: Search by multiple fields (AND condition)
    response = client.get("/tickets?EFR=Médis&order_id=ORDER-A", headers=headers)
    assert response.status_code == 200
    assert response.json()["total"] == 1
    assert response.json()["items"][0]["number"] == "T1"

    # Test 4: Search by multiple fields where only one matches (should return 0)
    response = client.get("/tickets?EFR=Médis&order_id=ORDER-B", headers=headers)
    assert response.status_code == 200
    assert response.json()["total"] == 0


def test_list_tickets_custom_field_filter_without_json_functions(client: TestClient, db_conn: Connection, monkeypatch):
    """
    Regression test for servers without JSON_EXTRACT/JSON_UNQUOTE (e.g. MariaDB
    < 10.2, as reported against a MariaDB 5.5.68 instance). Forces the
    "unsupported" fallback path and checks custom field filtering still works.
    """
    import main as main_module
    monkeypatch.setattr(main_module, "_supports_json_functions", False)

    with db_conn.begin():
        api_key = "no-json-functions-key"
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', :apikey, NOW(), NOW())"), {"apikey": api_key})
        db_conn.execute(text("INSERT INTO ost_ticket_status (id, name, state, properties, created, updated) VALUES (1, 'Open', 'open', '{}', NOW(), NOW())"))

        form_res = db_conn.execute(text("INSERT INTO ost_form (title, created, updated) VALUES ('Search Form', NOW(), NOW())"))
        form_id = form_res.lastrowid
        field_res = db_conn.execute(text("INSERT INTO ost_form_field (form_id, label, name, type, sort, created, updated) VALUES (:fid, 'Order ID', 'order_id', 'text', 1, NOW(), NOW())"), {"fid": form_id})
        field_id = field_res.lastrowid

        user_res = db_conn.execute(text("INSERT INTO ost_user (org_id, default_email_id, name, created, updated) VALUES (0, 0, 'User A', NOW(), NOW())"))
        user_id = user_res.lastrowid
        email_res = db_conn.execute(text("INSERT INTO ost_user_email (user_id, address) VALUES (:uid, 'user_a@example.com')"), {"uid": user_id})
        db_conn.execute(text("UPDATE ost_user SET default_email_id = :eid WHERE id = :uid"), {"eid": email_res.lastrowid, "uid": user_id})
        ticket_res = db_conn.execute(text("INSERT INTO ost_ticket (number, user_id, status_id, created, updated) VALUES ('T-NOJSON', :uid, 1, NOW(), NOW())"), {"uid": user_id})
        ticket_id = ticket_res.lastrowid
        entry_res = db_conn.execute(text("INSERT INTO ost_form_entry (form_id, object_id, object_type, created, updated) VALUES (:fid, :tid, 'T', NOW(), NOW())"), {"fid": form_id, "tid": ticket_id})
        db_conn.execute(text("INSERT INTO ost_form_entry_values (entry_id, field_id, value) VALUES (:eid, :fid, 'ORDER-A')"), {"eid": entry_res.lastrowid, "fid": field_id})

    headers = {"X-API-Key": api_key}
    response = client.get("/tickets?order_id=ORDER-A", headers=headers)
    assert response.status_code == 200
    assert response.json()["total"] == 1
    assert response.json()["items"][0]["number"] == "T-NOJSON"


def test_list_tickets_with_json_number_custom_field(client: TestClient, db_conn: Connection):
    """
    Tests that the list_tickets endpoint correctly parses a custom field
    whose value is a JSON-encoded number (e.g., '123.45').
    This specifically covers the `else` block in the custom field parsing logic.
    """
    with db_conn.begin():
        # --- Basic Setup ---
        api_key = "json-number-key"
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', :apikey, NOW(), NOW())"), {"apikey": api_key})
        db_conn.execute(text("INSERT INTO ost_ticket_status (id, name, state, properties, created, updated) VALUES (1, 'Open', 'open', '{}', NOW(), NOW())"))
        user_res = db_conn.execute(text("INSERT INTO ost_user (org_id, default_email_id, name, created, updated) VALUES (0, 0, 'JSON User', NOW(), NOW())"))
        user_id = user_res.lastrowid
        email_res = db_conn.execute(text("INSERT INTO ost_user_email (user_id, address) VALUES (:uid, 'json_user@example.com')"), {"uid": user_id})
        db_conn.execute(text("UPDATE ost_user SET default_email_id = :eid WHERE id = :uid"), {"eid": email_res.lastrowid, "uid": user_id})
        ticket_res = db_conn.execute(text("INSERT INTO ost_ticket (number, user_id, status_id, created, updated) VALUES ('T-JSON', :uid, 1, NOW(), NOW())"), {"uid": user_id})
        ticket_id = ticket_res.lastrowid

        # --- Form and Field Setup ---
        form_res = db_conn.execute(text("INSERT INTO ost_form (title, created, updated) VALUES ('JSON Number Form', NOW(), NOW())"))
        form_id = form_res.lastrowid
        field_res = db_conn.execute(text("INSERT INTO ost_form_field (form_id, label, name, type, sort, created, updated) VALUES (:fid, 'Amount', 'amount', 'text', 1, NOW(), NOW())"), {"fid": form_id})
        field_id = field_res.lastrowid
        entry_res = db_conn.execute(text("INSERT INTO ost_form_entry (form_id, object_id, object_type, created, updated) VALUES (:fid, :tid, 'T', NOW(), NOW())"), {"fid": form_id, "tid": ticket_id})
        db_conn.execute(text("INSERT INTO ost_form_entry_values (entry_id, field_id, value) VALUES (:eid, :fid, '123.45')"), {"eid": entry_res.lastrowid, "fid": field_id})

    headers = {"X-API-Key": api_key}
    response = client.get(f"/tickets?status_id=1", headers=headers)

    assert response.status_code == 200
    assert response.json()["total"] == 1
    item = response.json()["items"][0]
    assert item["custom_fields"]["amount"] == 123.45

def test_list_ticket_messages(client: TestClient, db_conn):
    with db_conn.begin():
        user_res = db_conn.execute(text("INSERT INTO ost_user (org_id, name, created, updated, default_email_id) VALUES (0, 'Content User', NOW(), NOW(), 0)"))
        user_id = user_res.lastrowid
        email_res = db_conn.execute(text("INSERT INTO ost_user_email (user_id, address) VALUES (:uid, 'content@example.com')"), {"uid": user_id})
        db_conn.execute(text("UPDATE ost_user SET default_email_id = :eid WHERE id = :uid"), {"eid": email_res.lastrowid, "uid": user_id})

        ticket_res = db_conn.execute(text("INSERT INTO ost_ticket (number, user_id, status_id, created, updated, closed) VALUES ('CONTENT-1', :uid, 1, NOW(), NOW(), '2026-01-02 03:04:05')"), {"uid": user_id})
        ticket_id = ticket_res.lastrowid
        second_ticket_res = db_conn.execute(text("INSERT INTO ost_ticket (number, user_id, status_id, created, updated) VALUES ('CONTENT-2', :uid, 1, NOW(), NOW())"), {"uid": user_id})
        second_ticket_id = second_ticket_res.lastrowid
        db_conn.execute(text("INSERT INTO ost_ticket_status (id, name, state, properties, created, updated) VALUES (1, 'Open', 'open', '{}', NOW(), NOW())"))

        thread_res = db_conn.execute(text("INSERT INTO ost_thread (object_id, object_type, created) VALUES (:tid, 'T', NOW())"), {"tid": ticket_id})
        thread_id = thread_res.lastrowid

        db_conn.execute(text("INSERT INTO ost_thread_entry (thread_id, type, title, body, poster, created, updated) VALUES (:thid, 'M', 'A message', 'Message text', 'Poster', NOW(), NOW())"), {"thid": thread_id})
        db_conn.execute(text("INSERT INTO ost_thread_entry (thread_id, type, title, body, poster, created, updated) VALUES (:thid, 'R', 'A reply', 'Reply text', 'Poster', NOW(), NOW())"), {"thid": thread_id})
        db_conn.execute(text("INSERT INTO ost_thread_entry (thread_id, type, title, body, poster, created, updated) VALUES (:thid, 'N', 'A note', 'Note text', 'Poster', NOW(), NOW())"), {"thid": thread_id})

        second_thread_res = db_conn.execute(text("INSERT INTO ost_thread (object_id, object_type, created) VALUES (:tid, 'T', NOW())"), {"tid": second_ticket_id})
        db_conn.execute(text("INSERT INTO ost_thread_entry (thread_id, type, title, body, poster, created, updated) VALUES (:thid, 'M', 'Second ticket message', 'Second ticket text', 'Poster', NOW(), NOW())"), {"thid": second_thread_res.lastrowid})

        api_key = "content-key"
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', :apikey, NOW(), NOW())"), {"apikey": api_key})

    headers = {"X-API-Key": api_key}
    response = client.get(f"/tickets/messages?ticket_ids={ticket_id},{second_ticket_id}", headers=headers)
    assert response.status_code == 200
    messages = response.json()
    assert len(messages) == 4
    assert {m["subject"] for m in messages} == {"A message", "A reply", "A note", "Second ticket message"}
    assert {m["message"] for m in messages} == {"Message text", "Reply text", "Note text", "Second ticket text"}


def test_get_ticket_messages(client: TestClient, db_conn):
    with db_conn.begin():
        user_res = db_conn.execute(text("INSERT INTO ost_user (org_id, name, created, updated, default_email_id) VALUES (0, 'Single Content User', NOW(), NOW(), 0)"))
        user_id = user_res.lastrowid
        email_res = db_conn.execute(text("INSERT INTO ost_user_email (user_id, address) VALUES (:uid, 'single-content@example.com')"), {"uid": user_id})
        db_conn.execute(text("UPDATE ost_user SET default_email_id = :eid WHERE id = :uid"), {"eid": email_res.lastrowid, "uid": user_id})

        ticket_res = db_conn.execute(text("INSERT INTO ost_ticket (number, user_id, status_id, created, updated) VALUES ('SINGLE-CONTENT-1', :uid, 1, NOW(), NOW())"), {"uid": user_id})
        ticket_id = ticket_res.lastrowid
        thread_res = db_conn.execute(text("INSERT INTO ost_thread (object_id, object_type, created) VALUES (:tid, 'T', NOW())"), {"tid": ticket_id})
        thread_id = thread_res.lastrowid
        db_conn.execute(text("INSERT INTO ost_thread_entry (thread_id, type, title, body, poster, created, updated) VALUES (:thid, 'M', 'A message', 'Message text', 'Poster', NOW(), NOW())"), {"thid": thread_id})
        db_conn.execute(text("INSERT INTO ost_thread_entry (thread_id, type, title, body, poster, created, updated) VALUES (:thid, 'R', 'A reply', 'Reply text', 'Poster', NOW(), NOW())"), {"thid": thread_id})

        api_key = "single-content-key"
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', :apikey, NOW(), NOW())"), {"apikey": api_key})

    response = client.get(f"/tickets/{ticket_id}/messages", headers={"X-API-Key": api_key})
    assert response.status_code == 200
    messages = response.json()
    assert len(messages) == 2
    assert {m["subject"] for m in messages} == {"A message", "A reply"}


def test_get_ticket_messages_not_found(client: TestClient, db_conn):
    with db_conn.begin():
        api_key = "single-content-not-found-key"
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', :apikey, NOW(), NOW())"), {"apikey": api_key})

    response = client.get("/tickets/99999/messages", headers={"X-API-Key": api_key})
    assert response.status_code == 404


def test_list_ticket_messages_not_found(client: TestClient, db_conn):
    with db_conn.begin():
        api_key = "attachment-list-not-found-key"
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', :apikey, NOW(), NOW())"), {"apikey": api_key})

    response = client.get("/tickets/messages?ticket_ids=99999", headers={"X-API-Key": api_key})
    assert response.status_code == 404


def test_list_ticket_messages_missing_ticket_ids(client: TestClient, db_conn):
    with db_conn.begin():
        api_key = "messages-list-missing-ids-key"
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', :apikey, NOW(), NOW())"), {"apikey": api_key})

    response = client.get("/tickets/messages", headers={"X-API-Key": api_key})
    assert response.status_code == 422


def test_list_messages(client: TestClient, db_conn):
    with db_conn.begin():
        user_res = db_conn.execute(text("INSERT INTO ost_user (org_id, name, created, updated, default_email_id) VALUES (0, 'Top Level Content User', NOW(), NOW(), 0)"))
        user_id = user_res.lastrowid
        email_res = db_conn.execute(text("INSERT INTO ost_user_email (user_id, address) VALUES (:uid, 'top-level-content@example.com')"), {"uid": user_id})
        db_conn.execute(text("UPDATE ost_user SET default_email_id = :eid WHERE id = :uid"), {"eid": email_res.lastrowid, "uid": user_id})

        ticket_res = db_conn.execute(text("INSERT INTO ost_ticket (number, user_id, status_id, created, updated) VALUES ('TOP-CONTENT-1', :uid, 1, NOW(), NOW())"), {"uid": user_id})
        ticket_id = ticket_res.lastrowid
        thread_res = db_conn.execute(text("INSERT INTO ost_thread (object_id, object_type, created) VALUES (:tid, 'T', NOW())"), {"tid": ticket_id})
        thread_id = thread_res.lastrowid
        db_conn.execute(text("INSERT INTO ost_thread_entry (thread_id, type, title, body, poster, created, updated) VALUES (:thid, 'M', 'A message', 'Message text', 'Poster', NOW(), NOW())"), {"thid": thread_id})

        api_key = "top-level-content-key"
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', :apikey, NOW(), NOW())"), {"apikey": api_key})

    response = client.get(f"/messages?ticket_ids={ticket_id}", headers={"X-API-Key": api_key})
    assert response.status_code == 200
    messages = response.json()
    assert len(messages) == 1
    assert messages[0]["subject"] == "A message"


def test_list_messages_not_found(client: TestClient, db_conn):
    with db_conn.begin():
        api_key = "top-level-content-not-found-key"
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', :apikey, NOW(), NOW())"), {"apikey": api_key})

    response = client.get("/messages?ticket_ids=99999", headers={"X-API-Key": api_key})
    assert response.status_code == 404


def test_list_messages_missing_ticket_ids(client: TestClient, db_conn):
    with db_conn.begin():
        api_key = "top-level-content-missing-ids-key"
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', :apikey, NOW(), NOW())"), {"apikey": api_key})

    response = client.get("/messages", headers={"X-API-Key": api_key})
    assert response.status_code == 422


def _seed_tickets_with_threads(db_conn, count):
    """Seeds `count` open tickets, each with a thread holding two entries."""
    db_conn.execute(text("INSERT INTO ost_ticket_status (id, name, state, mode, flags, properties, created, updated) VALUES (1, 'Open', 'open', 3, 0, '{}', NOW(), NOW())"))
    user_id = db_conn.execute(text("INSERT INTO ost_user (org_id, name, created, updated, default_email_id) VALUES (0, 'Bulk User', NOW(), NOW(), 0)")).lastrowid
    db_conn.execute(text("INSERT INTO ost_user_email (user_id, address) VALUES (:uid, 'bulk@example.com')"), {"uid": user_id})
    now = datetime.now()
    for i in range(count):
        ticket_id = db_conn.execute(
            text("INSERT INTO ost_ticket (number, user_id, status_id, created, updated) VALUES (:num, :uid, 1, :ct, :ct)"),
            {"num": f"BULK-{i:03d}", "uid": user_id, "ct": now - timedelta(minutes=i)},
        ).lastrowid
        thread_id = db_conn.execute(
            text("INSERT INTO ost_thread (object_id, object_type, created) VALUES (:tid, 'T', NOW())"), {"tid": ticket_id}
        ).lastrowid
        for title in (f"Subject {i}", f"Reply {i}"):
            db_conn.execute(
                text("INSERT INTO ost_thread_entry (thread_id, type, title, body, created, updated) VALUES (:th, 'M', :title, 'body', NOW(), NOW())"),
                {"th": thread_id, "title": title},
            )


def _get_with_data_query(client, url, api_key):
    """GETs `url` and returns (response, (statement, params)) of the GET /tickets data query it ran."""
    from sqlalchemy import event
    import main as main_module

    statements = []

    def capture(_conn, _cursor, statement, parameters, _context, _executemany):
        statements.append((statement, parameters))

    # The app's lifespan creates its own engine, so listen on that one.
    app_engine = main_module.engine
    event.listen(app_engine, "before_cursor_execute", capture)
    try:
        response = client.get(url, headers={"X-API-Key": api_key})
    finally:
        event.remove(app_engine, "before_cursor_execute", capture)
    return response, next((s, p) for s, p in statements if "ost_thread_entry" in s)


def _page_query_join_order(db_conn, data_sql, data_params):
    """Table aliases of the data query's inner page subquery (the DERIVED block), in join order."""
    rows = db_conn.exec_driver_sql("EXPLAIN " + data_sql, data_params).mappings().all()
    db_conn.rollback()
    return [row["table"] for row in rows if row["select_type"] == "DERIVED"]


def _max_r_loops(node, table_name):
    """Largest `r_loops` reported for `table_name` anywhere in an ANALYZE FORMAT=JSON plan."""
    found = 0
    if isinstance(node, dict):
        if node.get("table_name") == table_name:
            found = node.get("r_loops", 0)
        for value in node.values():
            found = max(found, _max_r_loops(value, table_name))
    elif isinstance(node, list):
        for value in node:
            found = max(found, _max_r_loops(value, table_name))
    return found


def test_list_tickets_fetches_first_message_only_for_the_page(client: TestClient, db_conn):
    """
    Regression test for GET /tickets taking about a minute on large databases.
    The data query used to join every matching ticket (including its first
    message's TEXT body) and filesort them all before applying LIMIT. The
    first-message lookup must run only for the tickets on the requested page,
    not once per matching ticket.
    """
    import json

    with db_conn.begin():
        _seed_tickets_with_threads(db_conn, 30)
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', 'bulk-key', NOW(), NOW())"))

    response, (data_sql, data_params) = _get_with_data_query(client, "/tickets?limit=5&offset=10", "bulk-key")

    assert response.status_code == 200
    data = response.json()
    assert data["total"] == 30
    assert [item["number"] for item in data["items"]] == [f"BULK-{i:03d}" for i in range(10, 15)]
    assert [item["subject"] for item in data["items"]] == [f"Subject {i}" for i in range(10, 15)]

    plan = json.loads(db_conn.exec_driver_sql("ANALYZE FORMAT=JSON " + data_sql, data_params).scalar_one())
    db_conn.rollback()
    # `te` is the first-message join: it must be probed once per page row.
    assert _max_r_loops(plan, "te") == 5


def test_list_tickets_page_is_driven_by_ticket_table(client: TestClient, db_conn):
    """
    Regression test for unfiltered GET /tickets polling taking seconds on
    MariaDB 5.5: its optimizer drove the page query from ost_user and
    filesorted every ticket. The page query must read ost_ticket first (so the
    `created` index serves ORDER BY ... LIMIT), except with the `email` filter,
    where the unique ost_user_email.address key is the selective starting point.
    """
    with db_conn.begin():
        _seed_tickets_with_threads(db_conn, 30)
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', 'driver-key', NOW(), NOW())"))

    response, (data_sql, data_params) = _get_with_data_query(client, "/tickets?limit=5", "driver-key")
    assert response.status_code == 200
    assert [item["number"] for item in response.json()["items"]] == [f"BULK-{i:03d}" for i in range(5)]
    assert _page_query_join_order(db_conn, data_sql, data_params)[0] == "t"

    response, (data_sql, data_params) = _get_with_data_query(client, "/tickets?limit=5&email=bulk@example.com", "driver-key")
    assert response.status_code == 200
    assert response.json()["total"] == 30
    assert _page_query_join_order(db_conn, data_sql, data_params)[0] == "ue"


def test_list_tickets_user_with_multiple_emails(client: TestClient, db_conn):
    """A user with several emails yields one row per email, each carrying its own address."""
    with db_conn.begin():
        db_conn.execute(text("INSERT INTO ost_ticket_status (id, name, state, mode, flags, properties, created, updated) VALUES (1, 'Open', 'open', 3, 0, '{}', NOW(), NOW())"))
        user_id = db_conn.execute(text("INSERT INTO ost_user (org_id, name, created, updated, default_email_id) VALUES (0, 'Two Emails', NOW(), NOW(), 0)")).lastrowid
        db_conn.execute(text("INSERT INTO ost_user_email (user_id, address) VALUES (:uid, 'first@example.com')"), {"uid": user_id})
        db_conn.execute(text("INSERT INTO ost_user_email (user_id, address) VALUES (:uid, 'second@example.com')"), {"uid": user_id})
        db_conn.execute(text("INSERT INTO ost_ticket (number, user_id, status_id, created, updated) VALUES ('MULTI-1', :uid, 1, NOW(), NOW())"), {"uid": user_id})
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', 'multi-email-key', NOW(), NOW())"))

    headers = {"X-API-Key": "multi-email-key"}

    response = client.get("/tickets", headers=headers)
    assert response.status_code == 200
    data = response.json()
    assert data["total"] == 2
    assert sorted(item["user_email"] for item in data["items"]) == ["first@example.com", "second@example.com"]

    response = client.get("/tickets?email=second@example.com", headers=headers)
    data = response.json()
    assert data["total"] == 1
    assert data["items"][0]["user_email"] == "second@example.com"


def test_user_without_email(client: TestClient, db_conn):
    """A user with no ost_user_email row, and their tickets, are still returned, with a null email."""
    with db_conn.begin():
        db_conn.execute(text("INSERT INTO ost_ticket_status (id, name, state, mode, flags, properties, created, updated) VALUES (1, 'Open', 'open', 3, 0, '{}', NOW(), NOW())"))
        user_id = db_conn.execute(text("INSERT INTO ost_user (org_id, name, created, updated, default_email_id) VALUES (0, 'No Email', NOW(), NOW(), 0)")).lastrowid
        ticket_id = db_conn.execute(text("INSERT INTO ost_ticket (number, user_id, status_id, created, updated) VALUES ('NOEMAIL-1', :uid, 1, NOW(), NOW())"), {"uid": user_id}).lastrowid
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', 'no-email-key', NOW(), NOW())"))

    headers = {"X-API-Key": "no-email-key"}

    response = client.get("/users", headers=headers)
    assert response.status_code == 200
    data = response.json()
    assert data["total"] == 1
    assert data["items"][0]["id"] == user_id
    assert data["items"][0]["email"] is None

    response = client.get(f"/users/{user_id}", headers=headers)
    assert response.status_code == 200
    assert response.json()["email"] is None

    response = client.get("/tickets", headers=headers)
    assert response.status_code == 200
    data = response.json()
    assert data["total"] == 1
    assert data["items"][0]["ticket_id"] == ticket_id
    assert data["items"][0]["user_email"] is None

    response = client.get(f"/tickets/{ticket_id}", headers=headers)
    assert response.status_code == 200
    assert response.json()["user_email"] is None

    # The email filter must still exclude users without an email.
    response = client.get("/tickets?email=someone@example.com", headers=headers)
    assert response.status_code == 200
    assert response.json()["total"] == 0


def test_add_ticket_updated_index_script(db_conn):
    """
    sql/add_ticket_updated_index.sql must create the `api_updated` index on
    ost_ticket.updated and be safe to run more than once.
    """
    from pathlib import Path

    script = (Path(__file__).parent.parent / "sql" / "add_ticket_updated_index.sql").read_text()
    sql = "\n".join(line for line in script.splitlines() if not line.startswith("--"))
    statements = [statement.strip() for statement in sql.split(";") if statement.strip()]

    def run_script():
        for statement in statements:
            db_conn.exec_driver_sql(statement)

    try:
        run_script()
        run_script()  # Re-running must be a no-op, not an error.
        index_columns = db_conn.execute(
            text("SHOW INDEX FROM ost_ticket WHERE Key_name = 'api_updated'")
        ).mappings().all()
        assert [row["Column_name"] for row in index_columns] == ["updated"]
    finally:
        # Keep the shared test schema identical to stock osTicket for other tests.
        db_conn.exec_driver_sql("ALTER TABLE ost_ticket DROP INDEX IF EXISTS api_updated")
        db_conn.rollback()


def _export(client, url, api_key):
    """GETs a GET /tickets/export URL and returns (response, parsed NDJSON lines)."""
    import json

    response = client.get(url, headers={"X-API-Key": api_key})
    lines = [json.loads(line) for line in response.text.splitlines()] if response.status_code == 200 else []
    return response, lines


def test_export_tickets_streams_all_tickets_in_batches(client: TestClient, db_conn, monkeypatch):
    """
    GET /tickets/export returns every ticket, once each, as NDJSON in ticket_id order, with the
    same fields as GET /tickets. A batch size that does not divide the ticket count checks that
    nothing is lost or repeated at batch boundaries, including the final partial batch.
    """
    import main
    monkeypatch.setattr(main, "EXPORT_BATCH_SIZE", 7)
    with db_conn.begin():
        _seed_tickets_with_threads(db_conn, 30)
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', 'export-key', NOW(), NOW())"))
        expected_ids = db_conn.execute(text("SELECT ticket_id FROM ost_ticket ORDER BY ticket_id")).scalars().all()

    response, lines = _export(client, "/tickets/export", "export-key")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/x-ndjson")
    assert [line["ticket_id"] for line in lines] == expected_ids
    # _seed_tickets_with_threads creates tickets in BULK-000.. order, so ids and numbers line up.
    assert [line["number"] for line in lines] == [f"BULK-{i:03d}" for i in range(30)]
    assert [line["subject"] for line in lines] == [f"Subject {i}" for i in range(30)]
    assert lines[0]["user_email"] == "bulk@example.com"
    assert set(lines[0]) == set(main.TicketItem.model_fields)

    # An exact multiple of the batch size must end cleanly too (the last batch comes back empty).
    monkeypatch.setattr(main, "EXPORT_BATCH_SIZE", 10)
    response, lines = _export(client, "/tickets/export", "export-key")
    assert [line["ticket_id"] for line in lines] == expected_ids


def test_export_tickets_one_line_per_ticket_with_default_email(client: TestClient, db_conn):
    """
    Unlike GET /tickets, a user with several emails still yields one line per ticket, carrying
    the user's default email, or their first email when no default is set.
    """
    with db_conn.begin():
        db_conn.execute(text("INSERT INTO ost_ticket_status (id, name, state, mode, flags, properties, created, updated) VALUES (1, 'Open', 'open', 3, 0, '{}', NOW(), NOW())"))
        with_default = db_conn.execute(text("INSERT INTO ost_user (org_id, name, created, updated, default_email_id) VALUES (0, 'With Default', NOW(), NOW(), 0)")).lastrowid
        db_conn.execute(text("INSERT INTO ost_user_email (user_id, address) VALUES (:uid, 'old@example.com')"), {"uid": with_default})
        default_email_id = db_conn.execute(text("INSERT INTO ost_user_email (user_id, address) VALUES (:uid, 'default@example.com')"), {"uid": with_default}).lastrowid
        db_conn.execute(text("UPDATE ost_user SET default_email_id = :eid WHERE id = :uid"), {"eid": default_email_id, "uid": with_default})
        no_default = db_conn.execute(text("INSERT INTO ost_user (org_id, name, created, updated, default_email_id) VALUES (0, 'No Default', NOW(), NOW(), 0)")).lastrowid
        db_conn.execute(text("INSERT INTO ost_user_email (user_id, address) VALUES (:uid, 'first@example.com')"), {"uid": no_default})
        db_conn.execute(text("INSERT INTO ost_user_email (user_id, address) VALUES (:uid, 'second@example.com')"), {"uid": no_default})
        no_email = db_conn.execute(text("INSERT INTO ost_user (org_id, name, created, updated, default_email_id) VALUES (0, 'No Email', NOW(), NOW(), 0)")).lastrowid
        for number, uid in (("E-1", with_default), ("E-2", no_default), ("E-3", no_email)):
            db_conn.execute(text("INSERT INTO ost_ticket (number, user_id, status_id, created, updated) VALUES (:num, :uid, 1, NOW(), NOW())"), {"num": number, "uid": uid})
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', 'export-email-key', NOW(), NOW())"))

    response, lines = _export(client, "/tickets/export", "export-email-key")
    assert response.status_code == 200
    assert [(line["number"], line["user_email"]) for line in lines] == [
        ("E-1", "default@example.com"),
        ("E-2", "first@example.com"),
        ("E-3", None),
    ]

    # Filtering by a non-default address still finds the ticket, once.
    response, lines = _export(client, "/tickets/export?email=second@example.com", "export-email-key")
    assert [line["number"] for line in lines] == ["E-2"]


def test_export_tickets_applies_filters(client: TestClient, db_conn):
    """GET /tickets/export accepts the same standard and custom field filters as GET /tickets."""
    with db_conn.begin():
        db_conn.execute(text("INSERT INTO ost_ticket_status (id, name, state, mode, flags, properties, created, updated) VALUES (1, 'Open', 'open', 3, 0, '{}', NOW(), NOW())"))
        db_conn.execute(text("INSERT INTO ost_ticket_status (id, name, state, mode, flags, properties, created, updated) VALUES (2, 'Closed', 'closed', 3, 0, '{}', NOW(), NOW())"))
        user_id = db_conn.execute(text("INSERT INTO ost_user (org_id, name, created, updated, default_email_id) VALUES (0, 'Filter User', NOW(), NOW(), 0)")).lastrowid
        form_id = db_conn.execute(text("INSERT INTO ost_form (title, created, updated) VALUES ('Export Form', NOW(), NOW())")).lastrowid
        field_id = db_conn.execute(text("INSERT INTO ost_form_field (form_id, label, name, type, sort, created, updated) VALUES (:fid, 'EFR', 'EFR', 'choices', 1, NOW(), NOW())"), {"fid": form_id}).lastrowid
        now = datetime.now()
        for number, status, age_days, efr in (("F-1", 1, 10, '{"14":"Médis"}'), ("F-2", 2, 1, '{"15":"Multicare"}'), ("F-3", 1, 1, '{"15":"Multicare"}')):
            ticket_id = db_conn.execute(
                text("INSERT INTO ost_ticket (number, user_id, status_id, created, updated) VALUES (:num, :uid, :st, :ts, :ts)"),
                {"num": number, "uid": user_id, "st": status, "ts": now - timedelta(days=age_days)},
            ).lastrowid
            entry_id = db_conn.execute(text("INSERT INTO ost_form_entry (form_id, object_id, object_type, created, updated) VALUES (:fid, :tid, 'T', NOW(), NOW())"), {"fid": form_id, "tid": ticket_id}).lastrowid
            db_conn.execute(text("INSERT INTO ost_form_entry_values (entry_id, field_id, value) VALUES (:eid, :fid, :val)"), {"eid": entry_id, "fid": field_id, "val": efr})
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', 'export-filter-key', NOW(), NOW())"))

    def numbers(url):
        response, lines = _export(client, url, "export-filter-key")
        assert response.status_code == 200
        return [line["number"] for line in lines]

    assert numbers("/tickets/export") == ["F-1", "F-2", "F-3"]
    assert numbers("/tickets/export?status_id=1") == ["F-1", "F-3"]
    since = (now - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%S")
    assert numbers(f"/tickets/export?updated_after={since}") == ["F-2", "F-3"]
    assert numbers("/tickets/export?EFR=Multicare&status_id=1") == ["F-3"]
    assert numbers("/tickets/export?EFR=Médis") == ["F-1"]
    _, lines = _export(client, "/tickets/export?EFR=Médis", "export-filter-key")
    assert lines[0]["custom_fields"] == {"EFR": "Médis"}
    assert numbers("/tickets/export?status_id=99") == []


def test_export_tickets_requires_api_key(client: TestClient, db_conn):
    """The export is authenticated like every other route."""
    response = client.get("/tickets/export")
    assert response.status_code == 422

    response = client.get("/tickets/export", headers={"X-API-Key": "no-such-key"})
    assert response.status_code == 401
    assert response.json()["detail"] == "Invalid API Key"


def test_export_tickets_batch_query_is_driven_by_ticket_primary_key(client: TestClient, db_conn):
    """
    Each export batch must be a primary-key range read on ost_ticket, so later batches cost the
    same as the first (no OFFSET scan) and no batch sorts or buffers every matching ticket.
    """
    import main
    from sqlalchemy import event

    with db_conn.begin():
        _seed_tickets_with_threads(db_conn, 30)
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', 'export-plan-key', NOW(), NOW())"))

    statements = []

    def capture(_conn, _cursor, statement, parameters, _context, _executemany):
        statements.append((statement, parameters))

    event.listen(main.engine, "before_cursor_execute", capture)
    try:
        response, _ = _export(client, "/tickets/export", "export-plan-key")
    finally:
        event.remove(main.engine, "before_cursor_execute", capture)
    assert response.status_code == 200

    ids_sql, ids_params = next((s, p) for s, p in statements if "t.ticket_id > " in s)
    rows = db_conn.exec_driver_sql("EXPLAIN " + ids_sql, ids_params).mappings().all()
    db_conn.rollback()
    assert rows[0]["table"] == "t"
    assert rows[0]["key"] == "PRIMARY"
    for row in rows:
        assert "filesort" not in (row["Extra"] or "")
        assert "temporary" not in (row["Extra"] or "")


def _create_ticket_with_attachments(db_conn, label, files):
    """
    Creates a ticket with one message holding one attachment per (name, chunks) in `files`.
    `chunks` is a list of (chunk_id, bytes), inserted in the given order. Returns (ticket_id, api_key).
    """
    with db_conn.begin():
        user_id = db_conn.execute(text("INSERT INTO ost_user (org_id, name, created, updated, default_email_id) VALUES (0, :n, NOW(), NOW(), 0)"), {"n": label}).lastrowid
        ticket_id = db_conn.execute(text("INSERT INTO ost_ticket (number, user_id, status_id, created, updated) VALUES (:n, :uid, 1, NOW(), NOW())"), {"n": label[:20], "uid": user_id}).lastrowid
        thread_id = db_conn.execute(text("INSERT INTO ost_thread (object_id, object_type, created) VALUES (:tid, 'T', NOW())"), {"tid": ticket_id}).lastrowid
        entry_id = db_conn.execute(text("INSERT INTO ost_thread_entry (thread_id, poster, body, created, updated) VALUES (:thid, 'Poster', 'Body', NOW(), NOW())"), {"thid": thread_id}).lastrowid
        for index, (name, chunks) in enumerate(files):
            size = sum(len(data) for _, data in chunks)
            file_id = db_conn.execute(text("INSERT INTO ost_file (ft, type, size, name, `key`, signature, created) VALUES ('T', 'application/octet-stream', :size, :name, :key, 'sig', NOW())"), {"size": size, "name": name, "key": f"{label}-{index}"}).lastrowid
            for chunk_id, data in chunks:
                db_conn.execute(text("INSERT INTO ost_file_chunk (file_id, chunk_id, filedata) VALUES (:fid, :cid, :data)"), {"fid": file_id, "cid": chunk_id, "data": data})
            db_conn.execute(text("INSERT INTO ost_attachment (object_id, type, file_id, inline) VALUES (:eid, 'H', :fid, 0)"), {"eid": entry_id, "fid": file_id})
        api_key = f"{label}-key"
        db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) VALUES (1, 'testclient', :apikey, NOW(), NOW())"), {"apikey": api_key})
    return ticket_id, api_key


def test_list_attachments_is_streamed_as_one_json_array(client: TestClient, db_conn):
    """
    Cloud Run rejects non-streamed responses over 32 MiB, so attachment lists are sent
    chunked (no Content-Length), while the body stays a single valid JSON array.
    """
    ticket_id, api_key = _create_ticket_with_attachments(db_conn, "stream-attach", [
        ("a.bin", [(0, b"aaa")]), ("b.bin", [(0, b"bbb")]), ("c.bin", [(0, b"ccc")]),
    ])

    for url in (f"/attachments?ticket_ids={ticket_id}", f"/tickets/{ticket_id}/attachments",
                f"/tickets/attachments?ticket_ids={ticket_id}"):
        response = client.get(url, headers={"X-API-Key": api_key})
        assert response.status_code == 200
        assert response.headers["content-type"] == "application/json"
        assert "content-length" not in response.headers
        body = response.json()
        assert [a["name"] for a in body] == ["a.bin", "b.bin", "c.bin"]
        assert [base64.b64decode(a["content"]) for a in body] == [b"aaa", b"bbb", b"ccc"]
        assert set(body[0]) == {"ticket_id", "attachment_id", "file_id", "thread_id", "entry_id", "name",
                                "type", "size", "inline", "created", "cid", "content"}


def test_list_attachments_joins_chunks_in_chunk_id_order(client: TestClient, db_conn):
    ticket_id, api_key = _create_ticket_with_attachments(db_conn, "chunk-order", [
        ("multi.bin", [(2, b"-end"), (0, b"start"), (1, b"-middle")]),
    ])

    response = client.get(f"/attachments?ticket_ids={ticket_id}", headers={"X-API-Key": api_key})

    assert response.status_code == 200
    assert base64.b64decode(response.json()[0]["content"]) == b"start-middle-end"


def test_list_attachments_streams_responses_larger_than_cloud_run_limit(client: TestClient, db_conn):
    """Three 12 MB files are ~48 MB of base64 - over Cloud Run's 32 MiB non-streamed limit."""
    big = b"x" * (12 * 1024 * 1024)
    ticket_id, api_key = _create_ticket_with_attachments(db_conn, "big-attach", [
        (f"big{i}.bin", [(0, big)]) for i in range(3)
    ])

    response = client.get(f"/attachments?ticket_ids={ticket_id}", headers={"X-API-Key": api_key})

    assert response.status_code == 200
    assert "content-length" not in response.headers
    assert len(response.content) > 32 * 1024 * 1024
    body = response.json()
    assert len(body) == 3
    assert all(len(a["content"]) == len(base64.b64encode(big)) for a in body)


def _attachment_ids(client, ticket_id, api_key):
    response = client.get(f"/attachments?ticket_ids={ticket_id}&include_content=false", headers={"X-API-Key": api_key})
    assert response.status_code == 200
    return {a["name"]: a["attachment_id"] for a in response.json()}


def test_list_attachments_include_content_false_skips_loading_files(client: TestClient, db_conn, monkeypatch):
    import main

    def fail_if_called(*args, **kwargs):
        raise AssertionError("file content must not be loaded when include_content=false")

    ticket_id, api_key = _create_ticket_with_attachments(db_conn, "no-content", [
        ("a.bin", [(0, b"aaa")]), ("b.bin", [(0, b"bbb")]),
    ])
    monkeypatch.setattr(main, "_load_attachment_content", fail_if_called)

    for url in (f"/attachments?ticket_ids={ticket_id}&include_content=false",
                f"/tickets/attachments?ticket_ids={ticket_id}&include_content=false",
                f"/tickets/{ticket_id}/attachments?include_content=false"):
        response = client.get(url, headers={"X-API-Key": api_key})
        assert response.status_code == 200
        body = response.json()
        assert [a["name"] for a in body] == ["a.bin", "b.bin"]
        assert all(a["content"] is None for a in body)
        assert all(a["size"] == 3 for a in body)


def test_list_attachments_include_content_defaults_to_true(client: TestClient, db_conn):
    ticket_id, api_key = _create_ticket_with_attachments(db_conn, "default-content", [("a.bin", [(0, b"aaa")])])

    response = client.get(f"/attachments?ticket_ids={ticket_id}", headers={"X-API-Key": api_key})

    assert base64.b64decode(response.json()[0]["content"]) == b"aaa"


def test_get_attachment_content_streams_db_chunks_as_raw_bytes(client: TestClient, db_conn):
    ticket_id, api_key = _create_ticket_with_attachments(db_conn, "raw-db", [
        ("relatório final.bin", [(1, b"-second"), (0, b"first"), (2, b"-third")]),
    ])
    attachment_id = _attachment_ids(client, ticket_id, api_key)["relatório final.bin"]

    response = client.get(f"/attachments/{attachment_id}/content", headers={"X-API-Key": api_key})

    assert response.status_code == 200
    assert response.content == b"first-second-third"
    assert response.headers["content-type"] == "application/octet-stream"
    assert response.headers["content-disposition"] == (
        "attachment; filename=\"relat_rio final.bin\"; filename*=UTF-8''relat%C3%B3rio%20final.bin")
    assert "content-length" not in response.headers


def test_get_attachment_content_uses_http_fallback_when_no_chunks(client: TestClient, db_conn, monkeypatch):
    import main

    captured = {}
    payload = bytes(range(256)) * 3000  # ~750 KB, sent in several pieces

    def fake_fetch(**kwargs):
        captured.update(kwargs)
        return payload

    monkeypatch.setattr(main.osticket_client, "fetch_attachment_content", fake_fetch)
    ticket_id, api_key = _create_ticket_with_attachments(db_conn, "raw-fallback", [("scan.pdf", [])])
    attachment_id = _attachment_ids(client, ticket_id, api_key)["scan.pdf"]
    with db_conn.begin():
        file_id = db_conn.execute(text("SELECT file_id FROM ost_attachment WHERE id = :id"), {"id": attachment_id}).scalar_one()

    response = client.get(f"/attachments/{attachment_id}/content", headers={"X-API-Key": api_key})

    assert response.status_code == 200
    assert response.content == payload
    assert "content-length" not in response.headers
    assert captured["file_id"] == file_id
    assert captured["attachment_id"] == attachment_id
    assert captured["key"] == "raw-fallback-0"


def test_get_attachment_content_returns_502_when_fallback_fails(client: TestClient, db_conn, monkeypatch):
    import main
    monkeypatch.setattr(main.osticket_client, "fetch_attachment_content", lambda **kwargs: None)
    ticket_id, api_key = _create_ticket_with_attachments(db_conn, "raw-fallback-fail", [("scan.pdf", [])])
    attachment_id = _attachment_ids(client, ticket_id, api_key)["scan.pdf"]

    response = client.get(f"/attachments/{attachment_id}/content", headers={"X-API-Key": api_key})

    assert response.status_code == 502


def test_get_attachment_content_not_found(client: TestClient, db_conn):
    _, api_key = _create_ticket_with_attachments(db_conn, "raw-missing", [])

    response = client.get("/attachments/999999/content", headers={"X-API-Key": api_key})

    assert response.status_code == 404


def test_get_attachment_content_ignores_non_ticket_attachments(client: TestClient, db_conn):
    """Only ticket thread attachments are exposed, the same set the list endpoints return."""
    _, api_key = _create_ticket_with_attachments(db_conn, "raw-non-ticket", [])
    with db_conn.begin():
        file_id = db_conn.execute(text("INSERT INTO ost_file (ft, type, size, name, `key`, signature, created) VALUES ('T', 'text/plain', 3, 'faq.txt', 'faqkey', 'sig', NOW())")).lastrowid
        db_conn.execute(text("INSERT INTO ost_file_chunk (file_id, chunk_id, filedata) VALUES (:fid, 0, 'faq')"), {"fid": file_id})
        attachment_id = db_conn.execute(text("INSERT INTO ost_attachment (object_id, type, file_id, inline) VALUES (1, 'F', :fid, 0)"), {"fid": file_id}).lastrowid

    response = client.get(f"/attachments/{attachment_id}/content", headers={"X-API-Key": api_key})

    assert response.status_code == 404


def test_get_attachment_content_requires_api_key(client: TestClient, db_conn):
    response = client.get("/attachments/1/content", headers={"X-API-Key": "not-a-real-key"})

    assert response.status_code in (401, 403)


# --- POST /users, and ticket creation fields used by email ingestion ---

def _query(db_conn, sql, params=None):
    """Read in its own transaction so the fixture's teardown can begin() cleanly."""
    with db_conn.begin():
        return db_conn.execute(text(sql), params or {}).mappings().all()


def _seed_api_key(db_conn, api_key="my-secret-test-key"):
    db_conn.execute(text("INSERT INTO ost_api_key (isactive, ipaddr, apikey, created, updated) "
                         "VALUES (1, 'testclient', :apikey, NOW(), NOW())"), {"apikey": api_key})
    return {"X-API-Key": api_key}


def _seed_ticket_prereqs(db_conn):
    db_conn.execute(text("INSERT INTO ost_ticket_status (id, name, state, mode, flags, properties, created, updated) "
                         "VALUES (1, 'Open', 'open', 3, 0, '{}', NOW(), NOW())"))
    db_conn.execute(text("INSERT INTO ost_sequence (id, name, next, updated) VALUES (1, 'ticket_number', 0, NOW())"))
    db_conn.execute(text("INSERT INTO ost_config (`key`, `value`, namespace, updated) "
                         "VALUES ('ticket_sequence_id', '1', 'core', NOW())"))
    db_conn.execute(text("INSERT INTO ost_config (`key`, `value`, namespace, updated) "
                         "VALUES ('ticket_number_format', '######', 'core', NOW())"))


def test_create_user(client: TestClient, db_conn):
    with db_conn.begin():
        headers = _seed_api_key(db_conn)

    response = client.post("/users", headers=headers, json={"name": " Ana Silva ", "email": "ana@example.com"})
    assert response.status_code == 200
    body = response.json()
    assert body["name"] == "Ana Silva"
    assert body["email"] == "ana@example.com"

    (row,) = _query(db_conn, """
        SELECT u.name, u.org_id, ue.address, ue.user_id
        FROM ost_user u JOIN ost_user_email ue ON ue.id = u.default_email_id
        WHERE u.id = :uid
    """, {"uid": body["id"]})
    assert row["address"] == "ana@example.com"
    assert row["user_id"] == body["id"]
    assert row["org_id"] == 0

    # The new user is found by the existing email lookup.
    found = client.get("/users", headers=headers, params={"email": "ana@example.com"}).json()
    assert [u["id"] for u in found["items"]] == [body["id"]]


def test_create_user_duplicate_email_returns_409_with_existing_id(client: TestClient, db_conn):
    with db_conn.begin():
        headers = _seed_api_key(db_conn)

    first = client.post("/users", headers=headers, json={"name": "Ana", "email": "ana@example.com"})
    assert first.status_code == 200

    # Lookup is case-insensitive, as in osTicket (utf8 general_ci collation).
    second = client.post("/users", headers=headers, json={"name": "Ana 2", "email": "ANA@example.com"})
    assert second.status_code == 409
    assert second.json()["detail"]["user_id"] == first.json()["id"]
    assert _query(db_conn, "SELECT COUNT(*) AS n FROM ost_user")[0]["n"] == 1


def test_create_user_concurrent_insert_returns_409(client: TestClient, db_conn, monkeypatch):
    import main as main_module
    from sqlalchemy.exc import IntegrityError

    with db_conn.begin():
        headers = _seed_api_key(db_conn)

    original_execute = main_module.text

    def text_raising_on_email_insert(sql, *args, **kwargs):
        if "INSERT INTO ost_user_email" in sql:
            raise IntegrityError(sql, {}, Exception("Duplicate entry"))
        return original_execute(sql, *args, **kwargs)

    monkeypatch.setattr(main_module, "text", text_raising_on_email_insert)
    response = client.post("/users", headers=headers, json={"name": "Ana", "email": "ana@example.com"})
    assert response.status_code == 409


@pytest.mark.parametrize("payload", [
    {"name": "Ana", "email": "not-an-email"},
    {"name": "", "email": "ana@example.com"},
    {"name": "Ana", "email": "a" * 120 + "@example.com"},
])
def test_create_user_validation(client: TestClient, db_conn, payload):
    with db_conn.begin():
        headers = _seed_api_key(db_conn)
    assert client.post("/users", headers=headers, json=payload).status_code == 422


def test_create_user_requires_api_key(client: TestClient):
    assert client.post("/users", json={"name": "Ana", "email": "ana@example.com"}).status_code == 422


def test_create_ticket_returns_thread_and_entry_ids(client: TestClient, db_conn):
    with db_conn.begin():
        headers = _seed_api_key(db_conn)
        _seed_ticket_prereqs(db_conn)
    user_id = client.post("/users", headers=headers, json={"name": "Ana", "email": "ana@example.com"}).json()["id"]

    response = client.post("/tickets", headers=headers, json={"user_id": user_id, "subject": "S", "message": "M"})
    assert response.status_code == 200
    body = response.json()

    (entry,) = _query(db_conn, """
        SELECT te.id, te.thread_id, th.object_id, te.body, te.user_id, te.staff_id
        FROM ost_thread_entry te JOIN ost_thread th ON th.id = te.thread_id
        WHERE te.id = :eid
    """, {"eid": body["entry_id"]})
    assert entry["thread_id"] == body["thread_id"]
    assert entry["object_id"] == body["ticket_id"]
    assert entry["body"] == "M"
    # Posted by the requester: an entry with neither user nor staff breaks osTicket's ticket view.
    assert entry["user_id"] == user_id
    assert entry["staff_id"] == 0

    # The returned entry_id is usable straight away for attachments.
    upload = client.post(f"/tickets/{body['ticket_id']}/messages/{body['entry_id']}/attachments",
                         headers=headers, files={"file": ("a.txt", b"hello", "text/plain")})
    assert upload.status_code == 200


def _seed_agent(db_conn, staff_id=7, username="api.agent", isactive=1):
    db_conn.execute(text("INSERT INTO ost_staff (staff_id, username, signature, isactive, created, updated) "
                         "VALUES (:id, :u, '', :a, NOW(), NOW())"), {"id": staff_id, "u": username, "a": isactive})


def _created_events(db_conn, thread_id):
    return _query(db_conn, """
        SELECT staff_id, team_id, dept_id, topic_id, username, uid, uid_type, annulled, timestamp
        FROM ost_thread_event WHERE thread_id = :t AND state = 'created'
    """, {"t": thread_id})


def test_create_ticket_logs_created_event_for_requester(client: TestClient, db_conn):
    with db_conn.begin():
        headers = _seed_api_key(db_conn)
        _seed_ticket_prereqs(db_conn)
    user_id = client.post("/users", headers=headers, json={"name": "Ana", "email": "ana@example.com"}).json()["id"]

    body = client.post("/tickets", headers=headers, json={"user_id": user_id, "subject": "S", "message": "M",
                                                          "topic_id": 3, "dept_id": 4}).json()

    (event,) = _created_events(db_conn, body["thread_id"])
    # As osTicket logs a ticket from its API or email: by the requester, as SYSTEM, unassigned.
    assert (event["username"], event["uid"], event["uid_type"]) == ("SYSTEM", user_id, "U")
    assert (event["staff_id"], event["team_id"], event["dept_id"], event["topic_id"]) == (0, 0, 4, 3)
    assert event["annulled"] == 0


def test_create_ticket_with_staff_id_logs_created_event_for_agent(client: TestClient, db_conn):
    with db_conn.begin():
        headers = _seed_api_key(db_conn)
        _seed_ticket_prereqs(db_conn)
        _seed_agent(db_conn, staff_id=7, username="api.agent")
    user_id = client.post("/users", headers=headers, json={"name": "Ana", "email": "ana@example.com"}).json()["id"]

    response = client.post("/tickets", headers=headers,
                           json={"user_id": user_id, "subject": "S", "message": "M", "staff_id": 7})
    assert response.status_code == 200
    body = response.json()

    (event,) = _created_events(db_conn, body["thread_id"])
    assert (event["username"], event["uid"], event["uid_type"]) == ("api.agent", 7, "S")
    # Created by the agent, not assigned to them.
    assert event["staff_id"] == 0
    assert _query(db_conn, "SELECT staff_id FROM ost_ticket WHERE ticket_id = :t", {"t": body["ticket_id"]})[0]["staff_id"] == 0


@pytest.mark.parametrize("staff", [None, 0], ids=["unknown", "inactive"])
def test_create_ticket_rejects_unknown_or_inactive_agent(client: TestClient, db_conn, staff):
    with db_conn.begin():
        headers = _seed_api_key(db_conn)
        _seed_ticket_prereqs(db_conn)
        if staff is not None:
            _seed_agent(db_conn, staff_id=7, isactive=staff)
    user_id = client.post("/users", headers=headers, json={"name": "Ana", "email": "ana@example.com"}).json()["id"]

    response = client.post("/tickets", headers=headers,
                           json={"user_id": user_id, "subject": "S", "message": "M", "staff_id": 7})

    assert response.status_code == 400
    assert "Agent with id 7" in response.json()["detail"]
    assert _query(db_conn, "SELECT COUNT(*) AS n FROM ost_ticket")[0]["n"] == 0


def test_add_created_event_to_existing_ticket(client: TestClient, db_conn):
    with db_conn.begin():
        headers = _seed_api_key(db_conn)
        _seed_ticket_prereqs(db_conn)
        _seed_agent(db_conn, staff_id=7, username="api.agent")
    user_id = client.post("/users", headers=headers, json={"name": "Ana", "email": "ana@example.com"}).json()["id"]
    body = client.post("/tickets", headers=headers, json={"user_id": user_id, "subject": "S", "message": "M",
                                                          "topic_id": 3, "dept_id": 4}).json()
    # A ticket created before POST /tickets logged the event, dated in the past.
    with db_conn.begin():
        db_conn.execute(text("DELETE FROM ost_thread_event WHERE thread_id = :t"), {"t": body["thread_id"]})
        db_conn.execute(text("UPDATE ost_ticket SET created = '2026-12-01 10:00:00' WHERE ticket_id = :t"),
                        {"t": body["ticket_id"]})

    response = client.post(f"/tickets/{body['ticket_id']}/events/created", headers=headers, json={"staff_id": 7})
    assert response.status_code == 201
    assert response.json()["ticket_id"] == body["ticket_id"]

    (event,) = _created_events(db_conn, body["thread_id"])
    assert (event["username"], event["uid"], event["uid_type"]) == ("api.agent", 7, "S")
    assert (event["dept_id"], event["topic_id"]) == (4, 3)
    assert event["timestamp"] == datetime(2026, 12, 1, 10, 0, 0)

    again = client.post(f"/tickets/{body['ticket_id']}/events/created", headers=headers, json={})
    assert again.status_code == 409
    assert len(_created_events(db_conn, body["thread_id"])) == 1


def test_add_created_event_unknown_ticket(client: TestClient, db_conn):
    with db_conn.begin():
        headers = _seed_api_key(db_conn)

    response = client.post("/tickets/999/events/created", headers=headers, json={})

    assert response.status_code == 404


def _lastupdate(db_conn, ticket_id):
    return _query(db_conn, "SELECT lastupdate FROM ost_ticket WHERE ticket_id = :t", {"t": ticket_id})[0]["lastupdate"]


def _ticket_without_lastupdate(client, db_conn, headers):
    """A ticket as POST /tickets left it before 0.16.3: no lastupdate."""
    user_id = client.post("/users", headers=headers, json={"name": "Ana", "email": "ana@example.com"}).json()["id"]
    body = client.post("/tickets", headers=headers, json={"user_id": user_id, "subject": "S", "message": "M"}).json()
    with db_conn.begin():
        db_conn.execute(text("UPDATE ost_ticket SET lastupdate = NULL, created = '2026-12-01 10:00:00' WHERE ticket_id = :t"),
                        {"t": body["ticket_id"]})
        db_conn.execute(text("UPDATE ost_thread_entry SET created = '2026-12-01 10:00:00' WHERE thread_id = :t"),
                        {"t": body["thread_id"]})
    return body


def test_create_ticket_sets_lastupdate(client: TestClient, db_conn):
    with db_conn.begin():
        headers = _seed_api_key(db_conn)
        _seed_ticket_prereqs(db_conn)
    user_id = client.post("/users", headers=headers, json={"name": "Ana", "email": "ana@example.com"}).json()["id"]

    body = client.post("/tickets", headers=headers, json={"user_id": user_id, "subject": "S", "message": "M"}).json()

    (row,) = _query(db_conn, "SELECT created, lastupdate FROM ost_ticket WHERE ticket_id = :t", {"t": body["ticket_id"]})
    # The agent panel's "Last Updated" column: empty in the ticket lists when NULL.
    assert row["lastupdate"] is not None
    assert row["lastupdate"] == row["created"]


@pytest.mark.parametrize("change", ["message", "status", "close"])
def test_ticket_changes_set_lastupdate(client: TestClient, db_conn, change):
    with db_conn.begin():
        headers = _seed_api_key(db_conn)
        _seed_ticket_prereqs(db_conn)
        db_conn.execute(text("INSERT INTO ost_ticket_status (id, name, state, mode, flags, properties, created, updated) "
                             "VALUES (3, 'Closed', 'closed', 3, 0, '{}', NOW(), NOW())"))
    ticket_id = _ticket_without_lastupdate(client, db_conn, headers)["ticket_id"]

    if change == "message":
        response = client.post(f"/tickets/{ticket_id}/messages", headers=headers, json={"body": "More"})
    elif change == "status":
        response = client.patch(f"/tickets/{ticket_id}/status", headers=headers, json={"status_id": 3})
    else:
        response = client.put(f"/tickets/{ticket_id}/closed", headers=headers)
    assert response.status_code == 200

    assert _lastupdate(db_conn, ticket_id) > datetime(2026, 12, 1, 10, 0, 0)


def test_fill_lastupdate_from_latest_message(client: TestClient, db_conn):
    with db_conn.begin():
        headers = _seed_api_key(db_conn)
        _seed_ticket_prereqs(db_conn)
    body = _ticket_without_lastupdate(client, db_conn, headers)
    with db_conn.begin():
        # A later message and a later note: only messages count.
        db_conn.execute(text("INSERT INTO ost_thread_entry (thread_id, type, poster, title, body, created, updated) "
                             "VALUES (:t, 'M', 'Ana', '', 'Later', '2026-12-03 09:30:00', NOW()), "
                             "(:t, 'N', 'Agent', '', 'Note', '2026-12-05 08:00:00', NOW())"), {"t": body["thread_id"]})

    response = client.post(f"/tickets/{body['ticket_id']}/lastupdate", headers=headers)

    assert response.status_code == 200
    assert response.json() == {"ticket_id": body["ticket_id"], "lastupdate": "2026-12-03T09:30:00"}
    assert _lastupdate(db_conn, body["ticket_id"]) == datetime(2026, 12, 3, 9, 30, 0)

    again = client.post(f"/tickets/{body['ticket_id']}/lastupdate", headers=headers)
    assert again.status_code == 409
    assert _lastupdate(db_conn, body["ticket_id"]) == datetime(2026, 12, 3, 9, 30, 0)


def test_fill_lastupdate_without_messages_uses_created(client: TestClient, db_conn):
    with db_conn.begin():
        headers = _seed_api_key(db_conn)
        _seed_ticket_prereqs(db_conn)
    body = _ticket_without_lastupdate(client, db_conn, headers)
    with db_conn.begin():
        db_conn.execute(text("DELETE FROM ost_thread_entry WHERE thread_id = :t"), {"t": body["thread_id"]})

    response = client.post(f"/tickets/{body['ticket_id']}/lastupdate", headers=headers)

    assert response.status_code == 200
    assert _lastupdate(db_conn, body["ticket_id"]) == datetime(2026, 12, 1, 10, 0, 0)


def test_fill_lastupdate_unknown_ticket(client: TestClient, db_conn):
    with db_conn.begin():
        headers = _seed_api_key(db_conn)

    assert client.post("/tickets/999/lastupdate", headers=headers).status_code == 404


def _closed_ticket(client, db_conn, headers, closed_properties='{}'):
    """A ticket created through the API and then closed, with a 'closed' event in its history.
    Statuses: 1 Open (open), 3 Closed (closed, with closed_properties), 5 Reopened (open)."""
    with db_conn.begin():
        _seed_ticket_prereqs(db_conn)
        db_conn.execute(text("INSERT INTO ost_ticket_status (id, name, state, mode, flags, properties, created, updated) "
                             "VALUES (3, 'Closed', 'closed', 3, 0, :p, NOW(), NOW()), "
                             "(5, 'Reopened', 'open', 3, 0, '{}', NOW(), NOW())"), {"p": closed_properties})
    user_id = client.post("/users", headers=headers, json={"name": "Ana", "email": "ana@example.com"}).json()["id"]
    body = client.post("/tickets", headers=headers, json={"user_id": user_id, "subject": "S", "message": "M",
                                                          "topic_id": 3, "dept_id": 4}).json()
    assert client.put(f"/tickets/{body['ticket_id']}/closed", headers=headers).status_code == 200
    with db_conn.begin():
        db_conn.execute(text("UPDATE ost_ticket SET isanswered = 1, staff_id = 7 WHERE ticket_id = :t"), {"t": body["ticket_id"]})
        db_conn.execute(text("INSERT INTO ost_thread_event (thread_id, staff_id, team_id, dept_id, topic_id, state, "
                             "username, uid, uid_type, annulled, timestamp) "
                             "VALUES (:t, 7, 0, 4, 3, 'closed', 'agent', 7, 'S', 0, NOW())"), {"t": body["thread_id"]})
    return body, user_id


def _ticket_state(db_conn, ticket_id):
    return _query(db_conn, "SELECT status_id, reopened, isanswered, staff_id FROM ost_ticket WHERE ticket_id = :t",
                  {"t": ticket_id})[0]


def _events(db_conn, thread_id, state):
    return _query(db_conn, "SELECT staff_id, dept_id, topic_id, username, uid, uid_type, annulled "
                           "FROM ost_thread_event WHERE thread_id = :t AND state = :s", {"t": thread_id, "s": state})


def test_message_reopens_closed_ticket_with_its_reopen_status(client: TestClient, db_conn):
    with db_conn.begin():
        headers = _seed_api_key(db_conn)
    body, user_id = _closed_ticket(client, db_conn, headers, '{"allowreopen":true,"reopenstatus":5}')

    response = client.post(f"/tickets/{body['ticket_id']}/messages", headers=headers, json={"body": "Ainda preciso de ajuda"})

    assert response.status_code == 200
    assert response.json()["reopened"] is True
    state = _ticket_state(db_conn, body["ticket_id"])
    assert state["status_id"] == 5
    assert state["reopened"] is not None
    assert state["isanswered"] == 0
    assert state["staff_id"] == 7  # still assigned to the agent
    (reopened,) = _events(db_conn, body["thread_id"], "reopened")
    assert (reopened["username"], reopened["uid"], reopened["uid_type"]) == ("SYSTEM", user_id, "U")
    assert (reopened["staff_id"], reopened["dept_id"], reopened["topic_id"], reopened["annulled"]) == (7, 4, 3, 0)
    assert [e["annulled"] for e in _events(db_conn, body["thread_id"], "closed")] == [1]


def test_message_reopens_closed_ticket_with_default_status(client: TestClient, db_conn):
    """No reopen status on the closed status: osTicket's default status for new tickets."""
    with db_conn.begin():
        headers = _seed_api_key(db_conn)
        db_conn.execute(text("INSERT INTO ost_config (`key`, `value`, namespace, updated) "
                             "VALUES ('default_ticket_status_id', '5', 'core', NOW())"))
    body, _ = _closed_ticket(client, db_conn, headers)

    response = client.post(f"/tickets/{body['ticket_id']}/messages", headers=headers, json={"body": "Olá"})

    assert response.json()["reopened"] is True
    assert _ticket_state(db_conn, body["ticket_id"])["status_id"] == 5


@pytest.mark.parametrize("payload", [{"body": "Auto-reply", "reopen": False}, {"body": "Nota", "type": "N"}],
                         ids=["reopen-false", "not-a-message"])
def test_message_keeps_ticket_closed(client: TestClient, db_conn, payload):
    with db_conn.begin():
        headers = _seed_api_key(db_conn)
    body, _ = _closed_ticket(client, db_conn, headers)

    response = client.post(f"/tickets/{body['ticket_id']}/messages", headers=headers, json=payload)

    assert response.status_code == 200
    assert response.json()["reopened"] is False
    state = _ticket_state(db_conn, body["ticket_id"])
    assert (state["status_id"], state["reopened"]) == (3, None)
    assert _events(db_conn, body["thread_id"], "reopened") == []
    assert [e["annulled"] for e in _events(db_conn, body["thread_id"], "closed")] == [0]


def test_message_on_open_ticket_does_not_reopen(client: TestClient, db_conn):
    with db_conn.begin():
        headers = _seed_api_key(db_conn)
        _seed_ticket_prereqs(db_conn)
    user_id = client.post("/users", headers=headers, json={"name": "Ana", "email": "ana@example.com"}).json()["id"]
    body = client.post("/tickets", headers=headers, json={"user_id": user_id, "subject": "S", "message": "M"}).json()

    response = client.post(f"/tickets/{body['ticket_id']}/messages", headers=headers, json={"body": "Mais"})

    assert response.json()["reopened"] is False
    state = _ticket_state(db_conn, body["ticket_id"])
    assert (state["status_id"], state["reopened"]) == (1, None)
    assert _events(db_conn, body["thread_id"], "reopened") == []


def test_create_ticket_with_source(client: TestClient, db_conn):
    with db_conn.begin():
        headers = _seed_api_key(db_conn)
        _seed_ticket_prereqs(db_conn)
    user_id = client.post("/users", headers=headers, json={"name": "Ana", "email": "ana@example.com"}).json()["id"]

    body = client.post("/tickets", headers=headers,
                       json={"user_id": user_id, "subject": "S", "message": "M", "source": "Email"}).json()

    assert _query(db_conn, "SELECT source FROM ost_ticket WHERE ticket_id = :t", {"t": body["ticket_id"]})[0]["source"] == "Email"
    assert _query(db_conn, "SELECT source FROM ost_thread_entry WHERE id = :e", {"e": body["entry_id"]})[0]["source"] == "Email"


def test_create_ticket_without_source_keeps_default(client: TestClient, db_conn):
    with db_conn.begin():
        headers = _seed_api_key(db_conn)
        _seed_ticket_prereqs(db_conn)
    user_id = client.post("/users", headers=headers, json={"name": "Ana", "email": "ana@example.com"}).json()["id"]

    body = client.post("/tickets", headers=headers, json={"user_id": user_id, "subject": "S", "message": "M"}).json()

    assert _query(db_conn, "SELECT source FROM ost_ticket WHERE ticket_id = :t", {"t": body["ticket_id"]})[0]["source"] == "Other"


def test_create_ticket_invalid_source(client: TestClient, db_conn):
    with db_conn.begin():
        headers = _seed_api_key(db_conn)
    response = client.post("/tickets", headers=headers,
                           json={"user_id": 1, "subject": "S", "message": "M", "source": "Fax"})
    assert response.status_code == 422


def test_add_message_of_other_type_has_no_user(client: TestClient, db_conn):
    """Only messages (M) are attributed to the requester; a response or note is not theirs."""
    with db_conn.begin():
        headers = _seed_api_key(db_conn)
        _seed_ticket_prereqs(db_conn)
    user_id = client.post("/users", headers=headers, json={"name": "Rui", "email": "rui@example.com"}).json()["id"]
    ticket_id = client.post("/tickets", headers=headers,
                            json={"user_id": user_id, "subject": "S", "message": "M"}).json()["ticket_id"]

    reply = client.post(f"/tickets/{ticket_id}/messages", headers=headers, json={"body": "Reply"})
    response = client.post(f"/tickets/{ticket_id}/messages", headers=headers, json={"type": "R", "body": "Answer"})
    assert reply.status_code == 200 and response.status_code == 200

    rows = {r["id"]: r for r in _query(db_conn, "SELECT id, type, user_id FROM ost_thread_entry WHERE id IN (:a, :b)",
                                       {"a": reply.json()["entry_id"], "b": response.json()["entry_id"]})}
    assert rows[reply.json()["entry_id"]]["user_id"] == user_id
    assert rows[response.json()["entry_id"]]["user_id"] == 0
