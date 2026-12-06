"""
Tests for CORS fix in rest_cherrypy (CVE-2026-47810).
"""

import salt.netapi.rest_cherrypy.app as cherrypy_app
from tests.support.mock import MagicMock, patch


def _make_mock_cherrypy(origin="", apiopts=None, method="GET"):
    if apiopts is None:
        apiopts = {}

    mock = MagicMock()
    mock.config = {"apiopts": apiopts}
    mock.request.headers = {}
    if origin:
        mock.request.headers["Origin"] = origin
    mock.request.method = method
    mock.response.headers = {}
    mock.serving.request.handler = None
    mock.response.body = b""
    mock.response.status = 200
    mock.request.config.get.return_value = False
    return mock


# ---------------------------------------------------------------------------
# Test: arbitrary origin must NOT be reflected with credentials
# ---------------------------------------------------------------------------


def test_cors_unknown_origin_gets_wildcard():
    mock_cp = _make_mock_cherrypy(origin="https://evil.example.com")
    with patch.object(cherrypy_app, "cherrypy", mock_cp):
        cherrypy_app.cors_tool()
    assert mock_cp.response.headers["Access-Control-Allow-Origin"] == "*"
    assert "Access-Control-Allow-Credentials" not in mock_cp.response.headers


def test_cors_known_origin_is_reflected():
    apiopts = {"cors_origin": ["https://trusted.example.com"]}
    mock_cp = _make_mock_cherrypy(origin="https://trusted.example.com", apiopts=apiopts)
    with patch.object(cherrypy_app, "cherrypy", mock_cp):
        cherrypy_app.cors_tool()
    assert (
        mock_cp.response.headers["Access-Control-Allow-Origin"]
        == "https://trusted.example.com"
    )
    assert mock_cp.response.headers["Access-Control-Allow-Credentials"] == "true"


def test_cors_origin_not_in_allowlist_gets_wildcard():
    apiopts = {"cors_origin": ["https://trusted.example.com"]}
    mock_cp = _make_mock_cherrypy(origin="https://other.example.com", apiopts=apiopts)
    with patch.object(cherrypy_app, "cherrypy", mock_cp):
        cherrypy_app.cors_tool()
    assert mock_cp.response.headers["Access-Control-Allow-Origin"] == "*"
    assert "Access-Control-Allow-Credentials" not in mock_cp.response.headers


def test_cors_explicit_wildcard_never_grants_credentials():
    """
    cors_origin: '*' must allow any origin but never combine it with
    Access-Control-Allow-Credentials, per the CORS spec and matching the
    convention already documented for rest_tornado.
    """
    apiopts = {"cors_origin": "*"}
    mock_cp = _make_mock_cherrypy(origin="https://anyone.example.com", apiopts=apiopts)
    with patch.object(cherrypy_app, "cherrypy", mock_cp):
        cherrypy_app.cors_tool()
    assert mock_cp.response.headers["Access-Control-Allow-Origin"] == "*"
    assert "Access-Control-Allow-Credentials" not in mock_cp.response.headers


# ---------------------------------------------------------------------------
# Test: OPTIONS preflight must NOT grant a session token
# ---------------------------------------------------------------------------


def test_cors_options_does_not_grant_session_token():
    mock_cp = _make_mock_cherrypy(origin="https://evil.example.com", method="OPTIONS")
    mock_cp.request.headers["Access-Control-Request-Method"] = "GET"
    mock_cp.request.config.get.return_value = True  # sessions enabled

    with patch.object(cherrypy_app, "cherrypy", mock_cp):
        cherrypy_app.cors_tool()

    # session.__setitem__ must NOT have been called with "token"
    if hasattr(mock_cp.session, "__setitem__"):
        for call in mock_cp.session.__setitem__.call_args_list:
            assert (
                call[0][0] != "token"
            ), "OPTIONS preflight must not grant a session token"


def test_cors_options_known_origin_does_not_grant_session_token():
    apiopts = {"cors_origin": ["https://trusted.example.com"]}
    mock_cp = _make_mock_cherrypy(
        origin="https://trusted.example.com", apiopts=apiopts, method="OPTIONS"
    )
    mock_cp.request.headers["Access-Control-Request-Method"] = "POST"
    mock_cp.request.config.get.return_value = True

    with patch.object(cherrypy_app, "cherrypy", mock_cp):
        cherrypy_app.cors_tool()

    if hasattr(mock_cp.session, "__setitem__"):
        for call in mock_cp.session.__setitem__.call_args_list:
            assert (
                call[0][0] != "token"
            ), "OPTIONS preflight must not grant a session token"
