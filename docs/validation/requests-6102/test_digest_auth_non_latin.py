"""Regression tests for non-latin credentials in HTTPDigestAuth.

See https://github.com/psf/requests/issues/6102.

Expected behaviour (RFC 7616):

* A1 is hashed over the UTF-8 octets of ``username:realm:password`` (the server
  advertises ``charset=UTF-8`` in the challenge).
* A username that cannot be represented in a latin-1 HTTP header is sent with
  the RFC 5987 ``username*=UTF-8''...`` parameter instead of being embedded as
  raw unicode or as a Python ``bytes`` repr.
* UTF-8 ``bytes`` credentials (the workaround suggested in issue #5089) are
  treated the same way as the equivalent ``str`` credentials.
"""

import hashlib
import threading
from urllib.parse import unquote_to_bytes

import pytest

import requests
from requests.auth import HTTPDigestAuth
from requests.utils import parse_dict_header
from tests.testserver.server import Server, consume_socket_content

REALM = "me@kennethreitz.com"
NONCE = "6bf5d6e4da1ce66918800195d6b9130d"
URL = "http://example.com/"

CHALLENGE_WITH_QOP = {
    "realm": REALM,
    "nonce": NONCE,
    "qop": "auth",
    "algorithm": "MD5",
    "charset": "UTF-8",
}
CHALLENGE_WITHOUT_QOP = {"realm": REALM, "nonce": NONCE, "charset": "UTF-8"}

NON_LATIN_CREDENTIALS = [
    ("Ondřej", "heslíčko"),
    ("Сергей_Ласточкин", "1234"),
]

# Response values for the no-qop challenge / GET /, computed from the UTF-8
# octets of "username:realm:password" per RFC 7616 section 3.4.2.
EXPECTED_RESPONSE_WITHOUT_QOP = {
    "Ondřej": "3d8d3aeebdfaa337c33145bce82b36d2",
    "Сергей_Ласточкин": "c649ba6b49726aae517665582fb04bd6",
}

CHALLENGE_401 = (
    b"HTTP/1.1 401 UNAUTHORIZED\r\n"
    b"Content-Length: 0\r\n"
    b'WWW-Authenticate: Digest realm="me@kennethreitz.com", '
    b'nonce="6bf5d6e4da1ce66918800195d6b9130d", qop="auth", charset=UTF-8\r\n\r\n'
)
RESPONSE_200 = b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n"


def _build_digest_header(username, password, challenge):
    auth = HTTPDigestAuth(username, password)
    auth.init_per_thread_state()
    auth._thread_local.chal = dict(challenge)
    header = auth.build_digest_header("GET", URL)
    assert header is not None
    return header


def _digest_params(header):
    assert header.startswith("Digest "), f"not a Digest header: {header!r}"
    return parse_dict_header(header[len("Digest ") :])


def _assert_username_star(header, username):
    """Assert the header is wire-safe and carries the username per RFC 5987."""
    assert header.isascii(), (
        "Authorization header must be sendable as latin-1/ASCII, got "
        f"{header!r}"
    )
    params = _digest_params(header)
    username_star = params.get("username*")
    assert username_star is not None, (
        f"non-latin username must use the username* parameter, got: {header!r}"
    )
    assert "username" not in params, (
        "username and username* must not both be sent (RFC 7616 section 3.4): "
        f"{header!r}"
    )
    charset, sep, encoded = username_star.partition("''")
    assert sep == "''" and charset.lower() == "utf-8", (
        f"invalid RFC 5987 ext-value for username*: {username_star!r}"
    )
    assert unquote_to_bytes(encoded).decode("utf-8") == username
    return params


def _expected_response(username, password, params, method="GET"):
    """Recompute the Digest response from the request parameters."""
    ha1 = hashlib.md5(
        f"{username}:{params['realm']}:{password}".encode("utf-8")
    ).hexdigest()
    ha2 = hashlib.md5(f"{method}:{params['uri']}".encode("utf-8")).hexdigest()
    secret = (
        f"{ha1}:{params['nonce']}:{params['nc']}:"
        f"{params['cnonce']}:auth:{ha2}"
    )
    return hashlib.md5(secret.encode("ascii")).hexdigest()


def _assert_response(header, username, password):
    params = _digest_params(header)
    assert params["response"] == _expected_response(username, password, params)


@pytest.mark.parametrize("username,password", NON_LATIN_CREDENTIALS)
def test_build_digest_header_encodes_non_latin_username(username, password):
    header = _build_digest_header(username, password, CHALLENGE_WITH_QOP)
    _assert_username_star(header, username)
    _assert_response(header, username, password)


@pytest.mark.parametrize("username,password", NON_LATIN_CREDENTIALS)
def test_utf8_bytes_credentials_match_str_credentials(username, password):
    header_str = _build_digest_header(username, password, CHALLENGE_WITHOUT_QOP)
    header_bytes = _build_digest_header(
        username.encode("utf-8"), password.encode("utf-8"), CHALLENGE_WITHOUT_QOP
    )
    assert header_bytes == header_str
    params = _assert_username_star(header_str, username)
    assert params["response"] == EXPECTED_RESPONSE_WITHOUT_QOP[username]


def test_ascii_credentials_keep_quoted_username():
    header = _build_digest_header("user", "pass", CHALLENGE_WITH_QOP)
    params = _digest_params(header)
    assert params["username"] == "user"
    assert "username*" not in params
    _assert_response(header, "user", "pass")


def _digest_response_handler(sock):
    first_request = consume_socket_content(sock, timeout=0.5)
    assert first_request.startswith(b"GET / HTTP/1.1")
    sock.send(CHALLENGE_401)
    second_request = consume_socket_content(sock, timeout=0.5)
    sock.send(RESPONSE_200)
    return second_request


def _raw_authorization_header(raw_request):
    for line in raw_request.split(b"\r\n"):
        if line.lower().startswith(b"authorization:"):
            return line.split(b":", 1)[1].strip().decode("ascii")
    raise AssertionError(f"no Authorization header in request: {raw_request!r}")


@pytest.mark.parametrize(
    "username,password",
    [
        ("Ondřej", "heslíčko"),
        ("Сергей_Ласточкин", "1234"),
        ("Ondřej".encode("utf-8"), "heslíčko".encode("utf-8")),
        ("Сергей_Ласточкин".encode("utf-8"), b"1234"),
    ],
    ids=["czech-str", "cyrillic-str", "czech-utf8-bytes", "cyrillic-utf8-bytes"],
)
def test_requests_digest_auth_roundtrip_with_non_latin_credentials(
    username, password
):
    close_server = threading.Event()
    server = Server(_digest_response_handler, wait_to_close_event=close_server)
    with server as (host, port):
        try:
            response = requests.get(
                f"http://{host}:{port}/", auth=HTTPDigestAuth(username, password)
            )
        except UnicodeEncodeError as exc:
            pytest.fail(
                "requests could not send the Digest Authorization header for "
                f"non-latin credentials: {exc}"
            )
        finally:
            close_server.set()

    assert response.status_code == 200
    raw_request = server.handler_results[0]
    assert raw_request.startswith(b"GET / HTTP/1.1")
    authorization = _raw_authorization_header(raw_request)
    username_str = username.decode("utf-8") if isinstance(username, bytes) else username
    password_str = password.decode("utf-8") if isinstance(password, bytes) else password
    _assert_username_star(authorization, username_str)
    _assert_response(authorization, username_str, password_str)
    assert b"b'" not in raw_request, (
        f"Python bytes repr leaked into the request: {raw_request!r}"
    )
