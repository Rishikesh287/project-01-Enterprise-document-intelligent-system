import importlib
import io
import zipfile
from dataclasses import replace
from threading import Event
from time import monotonic, sleep
from unittest.mock import Mock

import jwt
import pytest
from fastapi.testclient import TestClient

from app.ai_module.schemas import DocumentAnalysis
from app.config.config import Settings
from app.services import request_limits
from app.utils.custom_logger import DocumentIntelligenceLogger


PASSWORD = "example test passphrase"


@pytest.fixture
def build_app(tmp_path, monkeypatch):
    settings = Settings(storage_dir=tmp_path, groq_api_key="test", huggingface_token="test")
    monkeypatch.setattr(Settings, "from_env", classmethod(lambda cls: settings))
    main = importlib.import_module("app.main")
    monkeypatch.setattr(main, "DocumentIntelligenceLogger", lambda: DocumentIntelligenceLogger(tmp_path / "logs"))
    return lambda **changes: main.create_app(replace(settings, **changes))


def signup(client, username):
    return client.post("/api/auth/signup", data={"username": username, "password": PASSWORD})


def test_local_login_logout_and_cross_origin_mutation(build_app):
    with TestClient(build_app()) as client:
        assert client.post("/api/sessions").status_code == 401
        assert client.post("/api/auth/login", data={"username": "alice", "password": "incorrect"}).status_code == 401
        signed_up = signup(client, "alice")
        assert signed_up.status_code == 204
        cookie = signed_up.headers["set-cookie"].lower()
        assert "httponly" in cookie and "samesite=strict" in cookie
        assert client.get("/api/auth/session").json()["account_id"]
        assert client.put(
            "/api/instructions/analysis", headers={"Origin": "https://other.example"}, json={"instructions": "example"},
        ).status_code == 403
        assert client.post("/api/auth/logout").status_code == 204
        assert client.get("/api/reports").status_code == 401
        assert client.post("/api/auth/login", data={"username": "alice", "password": PASSWORD}).status_code == 204


def test_session_ownership_hides_data_and_rejects_upload_before_processing(build_app):
    app = build_app()
    with TestClient(app) as alice, TestClient(app) as bob:
        assert signup(alice, "alice").status_code == 204
        assert signup(bob, "bob").status_code == 204
        session = alice.post("/api/sessions").json()["session_id"]
        url = f"/api/sessions/{session}"
        assert alice.get(url).status_code == 200
        assert [item["session_id"] for item in alice.get("/api/sessions").json()["sessions"]] == [session]
        assert bob.get("/api/sessions").json()["sessions"] == []
        assert bob.get(url).status_code == 404
        assert bob.get(f"/api/conversations?session_id={session}").status_code == 404
        assert bob.delete(url).status_code == 404
        assert bob.post(f"{url}/documents", files={"files": ("invalid.exe", b"test")}).status_code == 404
        assert alice.get(url).status_code == 200


def test_named_knowledge_bases_are_listed_only_for_their_owner(build_app):
    app = build_app(auth_mode="local")
    with TestClient(app) as client:
        created = client.post("/api/sessions?name=Policy%20Documents")
        assert created.status_code == 201
        session = created.json()
        assert session["name"] == "Policy Documents"
        assert session["documents"] == []
        assert client.get("/api/sessions").json()["sessions"] == [session]
        assert client.post("/api/sessions?name=%20%20").status_code == 422


def test_valid_jwt_required_for_protected_api(build_app):
    secret = "test-secret-not-used-in-production" * 2
    app = build_app(app_env="production", auth_mode="jwt", jwt_secret=secret)
    settings = app.state.settings
    claims = {"sub": "owner", "iss": settings.jwt_issuer, "aud": settings.jwt_audience, "exp": 4_102_444_800}
    with TestClient(app) as client:
        assert client.get("/api/reports").status_code == 401
        invalid = jwt.encode({**claims, "aud": "wrong"}, secret, algorithm="HS256")
        assert client.get("/api/reports", headers={"Authorization": f"Bearer {invalid}"}).status_code == 401
        valid = jwt.encode(claims, secret, algorithm="HS256")
        assert client.get("/api/reports", headers={"Authorization": f"Bearer {valid}"}).status_code == 200


def test_upload_validation_rejects_invalid_names_formats_and_large_analysis(build_app):
    app = build_app(auth_mode="local", max_analysis_file_mb=1)
    invalid_docx = io.BytesIO()
    with zipfile.ZipFile(invalid_docx, "w") as archive:
        archive.writestr("data.txt", "Not a Word document")
    uploads = [
        (("..\\outside.txt", b"content"), 400),
        (("thing.exe", b"content"), 415),
        (("empty.txt", b""), 400),
        (("broken.pdf", b"Not a PDF"), 422),
        (("broken.docx", invalid_docx.getvalue()), 422),
        (("binary.txt", b"example\x00"), 422),
        (("large.txt", b"x" * (1024 * 1024 + 1)), 413),
    ]
    app.state.portal.analyze = Mock()
    with TestClient(app) as client:
        for upload, status_code in uploads:
            response = client.post("/api/analyze", files={"file": upload})
            assert response.status_code == status_code, response.text
    app.state.portal.analyze.assert_not_called()


def test_rate_and_daily_quota_are_enforced_per_account(build_app, monkeypatch):
    now = [86_400 * 10]
    monkeypatch.setattr(request_limits, "time", lambda: now[0])
    app = build_app(requests_per_minute=2, requests_per_day=3)
    monkeypatch.setattr(app.state.portal.document_chat, "general_reply", lambda *a, **kw: "Hello")
    question = {"question": "Hello"}
    with TestClient(app) as alice, TestClient(app) as bob:
        assert signup(alice, "alice").status_code == 204
        assert signup(bob, "bob").status_code == 204
        assert [alice.post("/api/chat", json=question).status_code for _ in range(2)] == [200, 200]
        limited = alice.post("/api/chat", json=question)
        assert limited.status_code == 429 and limited.headers["retry-after"] == "60"
        assert bob.post("/api/chat", json=question).status_code == 200
        now[0] += 60
        assert alice.post("/api/chat", json=question).status_code == 200
        quota = alice.post("/api/chat", json=question)
        assert quota.status_code == 429 and "Daily" in quota.json()["detail"]
        now[0] += 86400
        assert alice.post("/api/chat", json=question).status_code == 200


def test_signin_attempt_limit_applies_per_client(build_app, monkeypatch):
    monkeypatch.setattr(request_limits, "time", lambda: 60)
    with TestClient(build_app(auth_attempts_per_minute=1)) as client:
        form = {"username": "someone", "password": PASSWORD}
        assert client.post("/api/auth/login", data=form).status_code == 401
        limited = client.post("/api/auth/login", data=form)
        assert limited.status_code == 429 and limited.headers["retry-after"] == "60"


def test_background_analysis_is_owned_and_limited_per_user(build_app, monkeypatch):
    app = build_app(max_background_jobs_per_user=1)
    started, release = Event(), Event()

    def analyze(document, instructions):
        started.set()
        assert release.wait(5)
        return DocumentAnalysis(title="Report", summary="Done", keywords=[], language="en", page_count=1, mode="groq")

    monkeypatch.setattr(app.state.portal, "analyze", analyze)
    with TestClient(app) as alice, TestClient(app) as bob:
        assert signup(alice, "alice").status_code == 204
        assert signup(bob, "bob").status_code == 204
        files = {"file": ("report.txt", b"A" * 16000)}
        try:
            response = alice.post("/api/analyze", files=files)
            assert response.status_code == 202 and started.wait(2)
            location = response.headers["Location"]
            assert alice.get(location).json()["status"] == "running"
            assert bob.get(location).status_code == 404
            assert alice.post("/api/analyze", files=files).status_code == 429
        finally:
            release.set()
        deadline = monotonic() + 3
        while monotonic() < deadline:
            status = alice.get(location).json()
            if status["status"] == "succeeded":
                break
            sleep(0.01)
        assert status["result"]["summary"] == "Done"
        assert alice.get(f"/api/reports/{status['review_id']}").status_code == 200
