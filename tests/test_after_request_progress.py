"""Regression tests for resuming the after-request chain across the two
``finalize_request`` calls that happen when an after-request callback raises.

Before the fix, a failing callback made the first ``finalize_request`` re-raise
to ``wsgi_app``, which handled the error as a 500 and finalized the same
context a second time. The whole hook chain ran again from the start, so side
effects such as audit rows were duplicated, later callbacks and session saving
never ran, the ``request_finished`` signal was not sent, and headers attached
to the interrupted response were lost.
"""

from flask import after_this_request
from flask import Blueprint
from flask import request_finished
from flask import session
from flask.sessions import SecureCookieSessionInterface


class CountingSessionInterface(SecureCookieSessionInterface):
    def __init__(self) -> None:
        super().__init__()
        self.save_count = 0

    def save_session(self, app, session_, response) -> None:  # type: ignore[override]
        self.save_count += 1
        super().save_session(app, session_, response)


def test_audit_hook_runs_once_and_login_session_is_persisted(app, client):
    app.testing = False
    audit_rows: list[str | None] = []
    calls: list[str] = []
    finished: list[int] = []

    def on_finished(sender, response, **kwargs):
        finished.append(response.status_code)

    request_finished.connect(on_finished, app)
    try:

        @app.route("/login", methods=["POST"])
        def login():
            session["user"] = "alice"

            @after_this_request
            def attach_trace(response):
                calls.append("trace")
                response.headers["X-Trace-Id"] = "trace-1"
                return response

            @after_this_request
            def audit(response):
                calls.append("audit")
                audit_rows.append(session.get("user"))
                raise RuntimeError("audit sink failed")

            return "logged in"

        @app.route("/whoami")
        def whoami():
            return session.get("user") or "anonymous"

        response = client.post("/login")

        assert response.status_code == 500
        assert response.headers.get("X-Trace-Id") == "trace-1"
        assert audit_rows == ["alice"]
        assert calls == ["trace", "audit"]
        assert finished == [500]
        assert "session=" in response.headers.get("Set-Cookie", "")

        follow_up = client.get("/whoami")
        assert follow_up.status_code == 200
        assert follow_up.data == b"alice"
    finally:
        request_finished.disconnect(on_finished, app)


def test_chain_resumes_at_position_after_failing_callback(app, client):
    app.testing = False
    calls: list[str] = []

    @app.route("/")
    def index():
        @after_this_request
        def first(response):
            calls.append("first")
            response.headers["X-First"] = "1"
            return response

        @after_this_request
        def failing(response):
            calls.append("failing")
            raise RuntimeError("chain broke here")

        @after_this_request
        def last(response):
            calls.append("last")
            response.headers["X-Last"] = "2"
            return response

        return "ok"

    response = client.get("/")

    assert response.status_code == 500
    # Each callback runs exactly once; the chain continues after the failure
    # on the retried finalization instead of restarting or skipping all.
    assert calls == ["first", "failing", "last"]
    assert response.headers.get("X-First") == "1"
    assert response.headers.get("X-Last") == "2"


def test_app_after_request_chain_runs_once_and_session_saved_once(app, client):
    app.testing = False
    session_interface = CountingSessionInterface()
    app.session_interface = session_interface
    audit_rows: list[int] = []
    calls: list[str] = []
    finished: list[int] = []

    def on_finished(sender, response, **kwargs):
        finished.append(response.status_code)

    request_finished.connect(on_finished, app)
    try:
        blueprint = Blueprint("audit", __name__)

        # Registered first so reverse-order execution runs the trace hook
        # before the audit hook.
        @blueprint.after_request
        def audit(response):
            calls.append("audit")
            audit_rows.append(1)
            raise RuntimeError("audit sink failed")

        @blueprint.after_request
        def attach_trace(response):
            calls.append("trace")
            response.headers["X-Trace-Id"] = "app-trace"
            return response

        @blueprint.route("/login", methods=["POST"])
        def login():
            session["user"] = "alice"
            return "logged in"

        @app.route("/whoami")
        def whoami():
            return session.get("user") or "anonymous"

        app.register_blueprint(blueprint)

        response = client.post("/login")

        assert response.status_code == 500
        assert response.headers.get("X-Trace-Id") == "app-trace"
        assert audit_rows == [1]
        assert calls == ["trace", "audit"]
        assert session_interface.save_count == 1
        assert finished == [500]
        assert client.get("/whoami").data == b"alice"
    finally:
        request_finished.disconnect(on_finished, app)


def test_custom_500_response_keeps_body_and_carried_headers(app, client):
    app.testing = False
    audit_rows: list[int] = []
    calls: list[str] = []

    @app.errorhandler(500)
    def internal_server_error(error):
        return "internal server error", 500

    @app.route("/")
    def index():
        @after_this_request
        def attach_trace(response):
            calls.append("trace")
            response.headers["X-Trace-Id"] = "trace-9"
            return response

        @after_this_request
        def audit(response):
            calls.append("audit")
            audit_rows.append(1)
            raise RuntimeError("audit sink failed")

        return "view result"

    response = client.get("/")

    assert response.status_code == 500
    assert response.data == b"internal server error"
    assert response.headers.get("X-Trace-Id") == "trace-9"
    assert audit_rows == [1]
    assert calls == ["trace", "audit"]
