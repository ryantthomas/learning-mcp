"""Launch configuration and the fail-closed auth rule.

The rule under test is the one whose failure is silent and severe: serving on a
public interface with no token hands anyone who finds the URL read and write
access to a person's entire learning history. It must be impossible to do by
accident, not merely discouraged, so it gets tests rather than a README warning.

`plan_launch` is deliberately separate from `main` so none of this opens a socket.
"""

import asyncio

import pytest

from learning_mcp import server


def plan(argv=None, **env):
    return server.plan_launch(argv or [], env=env)


class TestDefaults:
    def test_bare_invocation_is_stdio_on_loopback(self):
        launch = plan()
        assert launch.transport == "stdio"
        assert launch.host == "127.0.0.1"
        assert launch.port == 8000
        assert launch.token is None

    def test_transport_can_be_set_by_env(self):
        assert plan(LEARNING_MCP_TRANSPORT="streamable-http").transport == "streamable-http"

    def test_flag_beats_env(self):
        launch = plan(["--transport", "stdio"], LEARNING_MCP_TRANSPORT="streamable-http")
        assert launch.transport == "stdio"

    def test_an_unknown_transport_is_rejected(self):
        with pytest.raises(SystemExit):
            plan(["--transport", "carrier-pigeon"])


class TestPort:
    def test_port_env_is_honoured(self):
        """Most hosts inject $PORT rather than passing an argument."""
        assert plan(PORT="9001").port == 9001

    def test_namespaced_port_wins_over_bare_port(self):
        assert plan(LEARNING_MCP_PORT="9002", PORT="9001").port == 9002

    def test_flag_wins_over_both(self):
        assert plan(["--port", "9003"], LEARNING_MCP_PORT="9002", PORT="9001").port == 9003

    def test_host_env_is_honoured(self):
        assert plan(HOST="0.0.0.0", LEARNING_MCP_TOKEN="t").host == "0.0.0.0"


class TestFailClosed:
    def test_public_bind_without_a_token_refuses_to_start(self):
        with pytest.raises(SystemExit):
            plan(["--transport", "streamable-http", "--host", "0.0.0.0"])

    def test_the_refusal_explains_the_risk_and_the_fix(self, capsys):
        with pytest.raises(SystemExit):
            plan(["--transport", "streamable-http", "--host", "0.0.0.0"])

        message = capsys.readouterr().err
        assert "LEARNING_MCP_TOKEN" in message
        assert "learning history" in message

    def test_public_bind_with_a_token_is_allowed(self):
        launch = plan(
            ["--transport", "streamable-http", "--host", "0.0.0.0"],
            LEARNING_MCP_TOKEN="a-long-random-string",
        )
        assert launch.token == "a-long-random-string"

    @pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "::1"])
    def test_loopback_stays_frictionless_without_a_token(self, host):
        launch = plan(["--transport", "streamable-http", "--host", host])
        assert launch.token is None

    def test_stdio_never_requires_a_token(self):
        """A subprocess exposes nothing to the network."""
        assert plan(["--transport", "stdio", "--host", "0.0.0.0"]).token is None

    def test_an_empty_token_counts_as_no_token(self):
        """An unset env var often arrives as "" — it must not satisfy the check."""
        with pytest.raises(SystemExit):
            plan(["--transport", "streamable-http", "--host", "0.0.0.0"], LEARNING_MCP_TOKEN="")


class TestHttpApp:
    def test_no_token_means_no_auth_wrapper(self):
        app = server.build_http_app(None)
        assert not isinstance(app, server.BearerAuthMiddleware)

    def test_a_token_wraps_the_app_in_auth(self):
        app = server.build_http_app("secret")
        assert isinstance(app, server.BearerAuthMiddleware)


class TestBearerMiddleware:
    """Exercised directly at the ASGI level — no server, no socket."""

    @pytest.fixture
    def middleware(self):
        reached = []

        async def downstream(scope, receive, send):
            reached.append(scope["type"])

        mw = server.BearerAuthMiddleware(downstream, "s3cret")
        mw.reached = reached
        return mw

    @staticmethod
    def request(middleware, headers, scope_type="http"):
        """Drive one ASGI call and return whatever the middleware sent."""
        sent = []

        async def send(message):
            sent.append(message)

        async def receive():
            return {"type": "http.request", "body": b""}

        scope = {"type": scope_type, "headers": headers, "path": "/mcp", "method": "POST"}
        asyncio.run(middleware(scope, receive, send))
        return sent

    def test_a_correct_token_reaches_the_server(self, middleware):
        sent = self.request(middleware, [(b"authorization", b"Bearer s3cret")])
        assert middleware.reached == ["http"]
        assert sent == []

    def test_a_missing_header_is_rejected(self, middleware):
        sent = self.request(middleware, [])
        assert middleware.reached == []
        assert sent[0]["status"] == 401

    def test_a_wrong_token_is_rejected(self, middleware):
        sent = self.request(middleware, [(b"authorization", b"Bearer wrong")])
        assert middleware.reached == []
        assert sent[0]["status"] == 401

    def test_a_bare_token_without_the_bearer_scheme_is_rejected(self, middleware):
        sent = self.request(middleware, [(b"authorization", b"s3cret")])
        assert sent[0]["status"] == 401

    def test_the_rejection_carries_a_www_authenticate_header(self, middleware):
        sent = self.request(middleware, [])
        headers = dict(sent[0]["headers"])
        assert b"www-authenticate" in headers

    def test_non_http_scopes_pass_straight_through(self, middleware):
        """Lifespan events must not be answered with a 401."""
        sent = self.request(middleware, [], scope_type="lifespan")
        assert middleware.reached == ["lifespan"]
        assert sent == []
