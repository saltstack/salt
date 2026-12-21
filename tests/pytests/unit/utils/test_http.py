import socketserver
import ssl
import threading
import urllib
from http.server import BaseHTTPRequestHandler

import pytest
import requests
from pytest_httpserver import HTTPServer
from pytestshellutils.utils import ports
from werkzeug.wrappers import Response  # pylint: disable=3rd-party-module-not-gated

import salt.utils.http as http
from tests.support.mock import MagicMock, patch

try:
    import trustme
except ImportError:
    trustme = None


def test_requests_session_verify_ssl_false(ssl_webserver, integration_files_dir):
    """
    test salt.utils.http.session when using verify_ssl
    """
    for verify in [True, False, None]:
        kwargs = {"verify_ssl": verify}
        if verify is None:
            kwargs.pop("verify_ssl")

        if verify is True or verify is None:
            with pytest.raises(requests.exceptions.SSLError) as excinfo:
                session = http.session(**kwargs)
                ret = session.get(ssl_webserver.url("this.txt"))
        else:
            session = http.session(**kwargs)
            ret = session.get(ssl_webserver.url("this.txt"))
            assert ret.status_code == 200


def test_session_ca_bundle_verify_false():
    """
    test salt.utils.http.session when using
    both ca_bunlde and verify_ssl false
    """
    ret = http.session(ca_bundle="/tmp/test_bundle", verify_ssl=False)
    assert ret is False


def test_session_headers():
    """
    test salt.utils.http.session when setting
    headers
    """
    ret = http.session(headers={"Content-Type": "application/json"})
    assert ret.headers["Content-Type"] == "application/json"


def test_session_ca_bundle():
    """
    test salt.utils.https.session when setting ca_bundle
    """
    fpath = "/tmp/test_bundle"
    patch_os = patch("os.path.exists", MagicMock(return_value=True))
    with patch_os:
        ret = http.session(ca_bundle=fpath)
    assert ret.verify == fpath


def test_sanitize_url_hide_fields_none():
    """
    Tests sanitizing a url when the hide_fields kwarg is None.
    """
    mock_url = "https://api.testing.com/?&foo=bar&test=testing"
    ret = http.sanitize_url(mock_url, hide_fields=None)
    assert ret == mock_url


def test_sanitize_url_no_elements():
    """
    Tests sanitizing a url when no elements should be sanitized.
    """
    mock_url = "https://api.testing.com/?&foo=bar&test=testing"
    ret = http.sanitize_url(mock_url, [""])
    assert ret == mock_url


def test_sanitize_url_single_element():
    """
    Tests sanitizing a url with only a single element to be sanitized.
    """
    mock_url = (
        "https://api.testing.com/?&keep_it_secret=abcdefghijklmn"
        "&api_action=module.function"
    )
    mock_ret = (
        "https://api.testing.com/?&keep_it_secret=XXXXXXXXXX&"
        "api_action=module.function"
    )
    ret = http.sanitize_url(mock_url, ["keep_it_secret"])
    assert ret == mock_ret


def test_sanitize_url_multiple_elements():
    """
    Tests sanitizing a url with multiple elements to be sanitized.
    """
    mock_url = (
        "https://api.testing.com/?rootPass=badpassword%21"
        "&skipChecks=True&api_key=abcdefghijklmn"
        "&NodeID=12345&api_action=module.function"
    )
    mock_ret = (
        "https://api.testing.com/?rootPass=XXXXXXXXXX"
        "&skipChecks=True&api_key=XXXXXXXXXX"
        "&NodeID=12345&api_action=module.function"
    )
    ret = http.sanitize_url(mock_url, ["api_key", "rootPass"])
    assert ret == mock_ret


# _sanitize_components tests


def test_sanitize_components_no_elements():
    """
    Tests when zero elements need to be sanitized.
    """
    mock_component_list = ["foo=bar", "bar=baz", "hello=world"]
    mock_ret = "foo=bar&bar=baz&hello=world&"
    ret = http._sanitize_url_components(mock_component_list, "api_key")
    assert ret == mock_ret


def test_sanitize_components_one_element():
    """
    Tests a single component to be sanitized.
    """
    mock_component_list = ["foo=bar", "api_key=abcdefghijklmnop"]
    mock_ret = "foo=bar&api_key=XXXXXXXXXX&"
    ret = http._sanitize_url_components(mock_component_list, "api_key")
    assert ret == mock_ret


def test_sanitize_components_multiple_elements():
    """
    Tests two componenets to be sanitized.
    """
    mock_component_list = ["foo=bar", "foo=baz", "api_key=testing"]
    mock_ret = "foo=XXXXXXXXXX&foo=XXXXXXXXXX&api_key=testing&"
    ret = http._sanitize_url_components(mock_component_list, "foo")
    assert ret == mock_ret


@pytest.mark.slow_test
def test_query_null_response():
    """
    This tests that we get a null response when raise_error=False and the
    host/port cannot be reached.
    """
    host = "127.0.0.1"

    port = ports.get_unused_localhost_port()

    url = f"http://{host}:{port}/"
    result = http.query(url, raise_error=False)
    assert result == {"body": None}, result


def test_query_error_handling():
    ret = http.query("http://127.0.0.1:0")
    assert isinstance(ret, dict)
    assert isinstance(ret.get("error", None), str)
    ret = http.query("http://myfoobardomainthatnotexist")
    assert isinstance(ret, dict)
    assert isinstance(ret.get("error", None), str)


def test_query_tornado_httperror_no_response():
    """
    Tests that http.query handles a Tornado HTTPError where exc.response is None.
    This happens on connection-level failures such as a connect timeout (HTTP 599)
    where no HTTP response is ever received from the server.
    """
    import salt.ext.tornado.httpclient

    http_error = salt.ext.tornado.httpclient.HTTPError(599, "Timeout while connecting")
    assert http_error.response is None

    mock_client = MagicMock()
    mock_client.fetch.side_effect = http_error

    with patch("salt.utils.http.HTTPClient", return_value=mock_client):
        ret = http.query("https://example.com/test", backend="tornado")

    assert isinstance(ret, dict)
    assert ret.get("status") == 599
    assert "Timeout while connecting" in ret.get("error", "")
    assert "body" not in ret


class _CloseWithoutContentLengthHandler(BaseHTTPRequestHandler):
    """
    Serves a response of a given size with no Content-Length header,
    forcing the client to read until the connection is closed.
    """

    response_size = 0

    def do_GET(self):  # noqa: N802
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.end_headers()
        remaining = self.response_size
        chunk = b"x" * (1024 * 1024)
        while remaining:
            to_write = chunk[: min(len(chunk), remaining)]
            try:
                self.wfile.write(to_write)
            except OSError:
                # Client gave up (e.g. it hit a read buffer limit); nothing
                # left to do but stop serving this request.
                return
            remaining -= len(to_write)

    def log_message(self, *args):  # pylint: disable=arguments-differ
        pass


@pytest.mark.slow_test
def test_query_tornado_no_content_length_large_body_not_truncated():
    """
    Regression test for https://github.com/saltstack/salt/issues/69916

    Tornado's ``SimpleAsyncHTTPClient`` enforces a default ``max_buffer_size``
    of 100MiB independently of ``max_body_size``/``http_max_body``. When a
    server does not send a ``Content-Length`` header (forcing Salt to read
    until the connection closes), downloads larger than 100MiB were silently
    truncated at ~100MiB instead of completing or raising an error.
    """
    # Comfortably larger than Tornado's 100MiB (104857600 byte) default
    # max_buffer_size, so a truncation would be reliably detected.
    response_size = 101 * 1024 * 1024

    handler = type(
        "Handler",
        (_CloseWithoutContentLengthHandler,),
        {"response_size": response_size},
    )
    httpd = socketserver.TCPServer(("127.0.0.1", 0), handler)
    port = httpd.server_address[1]
    server_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    server_thread.start()

    received = []

    def on_chunk(chunk):
        received.append(chunk)

    try:
        ret = http.query(
            f"http://127.0.0.1:{port}/",
            backend="tornado",
            stream=True,
            streaming_callback=on_chunk,
            opts={},
        )
    finally:
        httpd.shutdown()
        server_thread.join(timeout=5)

    assert "error" not in ret, ret.get("error")
    total_received = sum(len(chunk) for chunk in received)
    assert total_received == response_size, (
        f"Expected {response_size} bytes but received {total_received}; "
        "the download was truncated (see #69916)"
    )


class _TruncatedContentLengthHandler(BaseHTTPRequestHandler):
    """
    Serves half of the advertised Content-Length and then drops the
    connection, simulating a mid-download failure.
    """

    body = b""

    def do_GET(self):  # noqa: N802
        truncated_at = len(self.body) // 2
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(self.body)))
        self.end_headers()
        self.wfile.write(self.body[:truncated_at])
        self.connection.close()

    def log_message(self, *args):  # pylint: disable=arguments-differ
        pass


def test_query_requests_connection_error_returns_error_dict():
    """
    Regression test for https://github.com/saltstack/salt/issues/69916

    The ``requests`` backend is the documented workaround for the Tornado
    ``max_buffer_size`` truncation bug, but unlike the ``tornado`` backend it
    did not catch connection errors: when a server closed the connection
    before delivering the full ``Content-Length``, the underlying
    ``requests`` exception propagated unhandled out of ``http.query()``
    instead of being reported the same way the ``tornado`` backend reports
    HTTP errors (via the returned dict's ``error``/``status`` keys).
    """
    handler = type(
        "Handler", (_TruncatedContentLengthHandler,), {"body": b"x" * (256 * 1024)}
    )
    httpd = socketserver.TCPServer(("127.0.0.1", 0), handler)
    port = httpd.server_address[1]
    server_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    server_thread.start()

    received = []

    def on_chunk(chunk):
        received.append(chunk)

    def on_header(hdr):
        pass

    try:
        ret = http.query(
            f"http://127.0.0.1:{port}/",
            backend="requests",
            stream=True,
            streaming_callback=on_chunk,
            header_callback=on_header,
            opts={},
        )
    finally:
        httpd.shutdown()
        server_thread.join(timeout=5)

    assert "handle" not in ret
    assert ret.get("error")


def test_parse_cookie_header():
    header = "; ".join(
        [
            "foo=bar",
            "expires=Mon, 03-Aug-20 14:26:27 GMT",
            "path=/",
            "domain=.mydomain.tld",
            "HttpOnly",
            "SameSite=Lax",
            "Secure",
        ]
    )
    ret = http.parse_cookie_header(header)
    cookie = ret.pop(0)
    assert cookie.name == "foo", cookie.name
    assert cookie.value == "bar", cookie.value
    assert cookie.expires == 1596464787, cookie.expires
    assert cookie.path == "/", cookie.path
    assert cookie.domain == ".mydomain.tld", cookie.domain
    assert cookie.secure
    # Only one cookie should have been returned, if anything is left in the
    # parse_cookie_header return then something went wrong.
    assert not ret


@pytest.mark.requires_network
def test_requests_multipart_formdata_post(httpserver):
    """
    Test handling of a multipart/form-data POST using the requests backend
    """
    match_this = (
        "{0}\r\nContent-Disposition: form-data;"
        ' name="fieldname_here"\r\n\r\nmydatahere\r\n{0}--\r\n'
    )

    def mirror_post_handler(request):
        return Response(request.data)

    httpserver.expect_request(
        "/multipart_form_data",
    ).respond_with_handler(mirror_post_handler)
    url = httpserver.url_for("/multipart_form_data")

    ret = http.query(
        url,
        method="POST",
        data="mydatahere",
        formdata=True,
        formdata_fieldname="fieldname_here",
        backend="requests",
    )
    body = ret.get("body", "")
    boundary = body[: body.find("\r")]
    assert body == match_this.format(boundary)


def test_query_proxy(httpserver):
    """
    Test http.query with tornado and with proxy opts set
    and then test with no_proxy set to ensure we dont
    run into issue #55192 again.
    """
    data = "mydatahere"
    opts = {
        "proxy_host": "127.0.0.1",
        "proxy_port": 88,
        "proxy_username": "salt_test",
        "proxy_password": "super_secret",
    }

    with patch("requests.Session") as mock_session:
        mock_session.return_value = MagicMock()
        ret = http.query(
            "https://fake_url",
            method="POST",
            data=data,
            backend="tornado",
            opts=opts,
        )

        assert mock_session.return_value.proxies == {
            "http": "http://salt_test:super_secret@127.0.0.1:88",
            "https": "http://salt_test:super_secret@127.0.0.1:88",
        }

    opts["no_proxy"] = [httpserver.host]

    httpserver.expect_request(
        "/no_proxy_test",
    ).respond_with_data(data)
    url = httpserver.url_for("/no_proxy_test")

    with patch("requests.Session") as mock_session:
        mock_session.return_value = MagicMock()
        ret = http.query(
            url,
            method="POST",
            data=data,
            backend="tornado",
            opts=opts,
        )
        assert not isinstance(mock_session.return_value.proxies, dict)

    ret = http.query(url, method="POST", data=data, backend="tornado", opts=opts)
    body = ret.get("body", "")
    assert body == data


@pytest.mark.parametrize("backend", ["requests", "tornado", "urllib2"])
def test_backends_decode_body_false(httpserver, backend):
    """
    test all backends when using
    decode_body=False that it returns
    bytes and does not try to decode
    """
    url = "/test-bytes"
    data = b"test-bytes"
    httpserver.expect_request(
        url,
    ).respond_with_data(data, content_type="application/octet-stream")
    ret = http.query(
        httpserver.url_for(url),
        backend=backend,
        decode_body=False,
    )
    body = ret.get("body", "")
    assert isinstance(body, bytes)


@pytest.mark.parametrize("backend", ["requests", "tornado", "urllib2"])
def test_backends_decode_body_true(httpserver, backend):
    """
    test all backends when using decode_body=True that it returns string and decodes it.
    """
    url = "/test-decoded-bytes"
    data = b"test-decoded-bytes"
    httpserver.expect_request(
        url,
    ).respond_with_data(data, content_type="application/octet-stream")
    ret = http.query(
        httpserver.url_for(url),
        backend=backend,
    )
    body = ret.get("body", "")
    assert isinstance(body, str)


def test_requests_post_content_type(httpserver):
    url = httpserver.url_for("/post-content-type")
    data = urllib.parse.urlencode({"payload": "test"})
    opts = {
        "proxy_host": "127.0.0.1",
        "proxy_port": 88,
    }
    with patch("requests.Session") as mock_session:
        sess = MagicMock()
        sess.headers = {}
        mock_session.return_value = sess
        ret = http.query(
            url,
            method="POST",
            data=data,
            backend="tornado",
            opts=opts,
        )
        assert "Content-Type" in sess.headers
        assert sess.headers["Content-Type"] == "application/x-www-form-urlencoded"
        assert "Content-Length" in sess.headers
        assert sess.headers["Content-Length"] == "12"


@pytest.fixture(scope="module")
def https_ca():
    if trustme is None:
        pytest.skip("The 'trustme' library is not installed")
    return trustme.CA()


@pytest.fixture(scope="module")
def https_ca_bundle(https_ca, tmp_path_factory):
    path = tmp_path_factory.mktemp("https-ca") / "ca.pem"
    https_ca.cert_pem.write_to_path(str(path))
    return str(path)


@pytest.fixture
def https_server(https_ca):
    """
    Return a function that starts an https server on 127.0.0.1, with a
    certificate that is valid for ``cert_host``.
    """
    servers = []

    def _start(cert_host="127.0.0.1", require_client_cert=False):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        https_ca.issue_cert(cert_host).configure_cert(context)
        if require_client_cert:
            https_ca.configure_trust(context)
            context.verify_mode = ssl.CERT_REQUIRED
        server = HTTPServer(host="127.0.0.1", port=0, ssl_context=context)
        server.expect_request("/secure").respond_with_data("secure body")
        server.start()
        servers.append(server)
        return server.url_for("/secure")

    yield _start
    for server in servers:
        server.stop()


def test_query_urllib2_https(https_server, https_ca_bundle, minion_opts):
    """
    The urllib2 backend can query an https URL and verifies it with ca_bundle
    """
    ret = http.query(
        https_server(),
        backend="urllib2",
        opts=minion_opts,
        ca_bundle=https_ca_bundle,
        status=True,
    )
    assert "error" not in ret
    assert ret["body"] == "secure body"
    assert ret["status"] == 200


def test_query_urllib2_https_hostname_mismatch(
    https_server, https_ca_bundle, minion_opts
):
    """
    A trusted certificate that was issued for another host is rejected
    """
    ret = http.query(
        https_server(cert_host="other.example.com"),
        backend="urllib2",
        opts=minion_opts,
        ca_bundle=https_ca_bundle,
    )
    assert "The certificate was invalid" in ret["error"]
    assert "body" not in ret


def test_query_urllib2_https_untrusted_ca(https_server, tmp_path, minion_opts):
    """
    A certificate that was not signed by a CA in ca_bundle is rejected
    """
    other_ca_bundle = tmp_path / "other-ca.pem"
    trustme.CA().cert_pem.write_to_path(str(other_ca_bundle))
    ret = http.query(
        https_server(),
        backend="urllib2",
        opts=minion_opts,
        ca_bundle=str(other_ca_bundle),
    )
    assert "The certificate was invalid" in ret["error"]
    assert "body" not in ret


def test_query_urllib2_https_verify_ssl_false(https_server, tmp_path, minion_opts):
    """
    verify_ssl=False skips both the CA check and the host name check
    """
    other_ca_bundle = tmp_path / "other-ca.pem"
    trustme.CA().cert_pem.write_to_path(str(other_ca_bundle))
    ret = http.query(
        https_server(cert_host="other.example.com"),
        backend="urllib2",
        opts=minion_opts,
        ca_bundle=str(other_ca_bundle),
        verify_ssl=False,
    )
    assert "error" not in ret
    assert ret["body"] == "secure body"


@pytest.mark.parametrize("verify_ssl", [True, False])
@pytest.mark.parametrize("cert_type", [str, list])
def test_query_urllib2_https_client_cert(
    https_server,
    https_ca,
    https_ca_bundle,
    tmp_path,
    minion_opts,
    cert_type,
    verify_ssl,
):
    """
    The client certificate is sent, both as a single file with the certificate
    and the key, and as a list with a file for each
    """
    client = https_ca.issue_cert("client.example.com")
    if cert_type is str:
        cert = str(tmp_path / "client.pem")
        client.private_key_and_cert_chain_pem.write_to_path(cert)
    else:
        cert = [str(tmp_path / "client.crt"), str(tmp_path / "client.key")]
        client.cert_chain_pems[0].write_to_path(cert[0])
        client.private_key_pem.write_to_path(cert[1])
    ret = http.query(
        https_server(require_client_cert=True),
        backend="urllib2",
        opts=minion_opts,
        ca_bundle=https_ca_bundle,
        verify_ssl=verify_ssl,
        cert=cert,
    )
    assert "error" not in ret
    assert ret["body"] == "secure body"
