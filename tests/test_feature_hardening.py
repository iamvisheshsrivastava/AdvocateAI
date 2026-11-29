from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient

from auth_utils import create_access_token
from errors import AppError
from app import app as backend_app
from routers.notifications import router as notifications_router
from services import legal_action_service
from services import matching_service


def _raise_runtime_error(*_args, **_kwargs):
    raise RuntimeError("boom")


def test_legal_action_guide_falls_back_for_unknown_issue(monkeypatch):
    monkeypatch.setattr(legal_action_service, "LEGAL_ACTIONS", {})
    monkeypatch.setattr(legal_action_service.cache_service, "get", lambda _key: None)
    monkeypatch.setattr(legal_action_service.cache_service, "set", lambda *args, **kwargs: None)
    monkeypatch.setattr(legal_action_service, "OPENROUTER_API_KEY", None)

    guide = legal_action_service.build_legal_action_guide("something unusual happened")

    assert guide["issue_type"] == "unknown"
    assert guide["actions"]
    assert guide["disclaimer"]


def test_fallback_issue_type_matches_known_keywords():
    assert legal_action_service._fallback_issue_type("I need to report my stolen phone") == "lost_phone"
    assert legal_action_service._fallback_issue_type("My landlord won't return my security deposit") == "tenant_dispute"
    assert legal_action_service._fallback_issue_type("The seller refused a refund for a defective product") == "consumer_complaint"
    assert legal_action_service._fallback_issue_type("My employer has not paid my salary") == "employment_complaint"
    assert legal_action_service._fallback_issue_type("completely unrelated text") == "unknown"


def test_responsiveness_score_ranges_are_bounded():
    score = matching_service._compute_responsiveness_score(4, 8, 4)

    assert 0.0 <= score <= 1.0


def test_match_reason_includes_contextual_clues():
    reasons = matching_service._build_match_reason(
        legal_area="Tenant Dispute",
        city="Austin",
        professional_city="Austin",
        category="Tenant Dispute",
        languages="English, Spanish",
        availability_status="available",
        embedding_score=0.7,
        responsiveness_score=0.8,
    )

    assert any("Specializes" in reason for reason in reasons)
    assert any("Located" in reason for reason in reasons)


def test_notifications_router_handles_service_failures(monkeypatch):
    monkeypatch.setattr("routers.notifications.get_notifications", _raise_runtime_error)
    monkeypatch.setattr("routers.notifications.mark_notifications_read", _raise_runtime_error)

    app = FastAPI()
    app.include_router(notifications_router)
    client = TestClient(app)

    token = create_access_token(user_id=1, role="client", email="user1@example.com")
    headers = {"Authorization": f"Bearer {token}"}

    response = client.get("/notifications", params={"user_id": 1}, headers=headers)
    assert response.status_code == 200
    assert response.json() == {"items": [], "unread_count": 0}

    response = client.post(
        "/notifications/read",
        json={"user_id": 1, "notification_ids": [1, 2]},
        headers=headers,
    )
    assert response.status_code == 200
    assert response.json() == {"success": False}


def test_notifications_router_rejects_cross_user_access(monkeypatch):
    monkeypatch.setattr("routers.notifications.get_notifications", _raise_runtime_error)
    monkeypatch.setattr("routers.notifications.mark_notifications_read", _raise_runtime_error)

    app = FastAPI()
    app.include_router(notifications_router)
    client = TestClient(app)

    token = create_access_token(user_id=1, role="client", email="user1@example.com")
    headers = {"Authorization": f"Bearer {token}"}

    response = client.get("/notifications", params={"user_id": 2}, headers=headers)
    assert response.status_code == 403

    response = client.get("/notifications", params={"user_id": 1})
    assert response.status_code == 401



# ---------------------------------------------------------------------------
# Issue #36: signup must enforce the same 6-character password minimum the
# Flutter frontend enforces (test_app/lib/signup_page.dart) -- the backend is
# the actual security boundary, so it must reject short passwords itself.
# ---------------------------------------------------------------------------


def test_signup_rejects_password_shorter_than_six_characters():
    client = TestClient(backend_app)

    response = client.post(
        "/signup",
        json={"username": "short-pw-user", "password": "abc12"},  # ggignore -- test fixture, not a real credential
    )

    assert response.status_code == 422


def test_signup_accepts_password_of_exactly_six_characters(monkeypatch):
    from routers import auth as auth_router

    monkeypatch.setattr(
        auth_router,
        "get_db_connection",
        _raise_runtime_error,
    )
    monkeypatch.setattr(
        auth_router,
        "_create_local_user",
        lambda username, password, email, role: {
            "id": 1,
            "name": username,
            "email": email,
            "role": role,
        },
    )
    client = TestClient(backend_app)

    response = client.post(
        "/signup",
        json={"username": "exact-six-user", "password": "abcdef"},  # ggignore -- test fixture, not a real credential
    )

    assert response.status_code == 200
    assert response.json()["success"] is True


def test_app_error_serializes_cleanly():
    app = FastAPI()

    @app.get("/boom")
    def boom() -> None:
        raise AppError("bad request", status_code=409, details={"field": "value"})

    app.add_exception_handler(AppError, backend_app.exception_handlers[AppError])
    client = TestClient(app)

    response = client.get("/boom")
    assert response.status_code == 409
    assert response.json()["detail"] == "bad request"
    assert response.json()["details"] == {"field": "value"}
