"""S3 error codes (closed vocabulary), redaction helpers and the loopback-only http seam."""

from __future__ import annotations

import logging

import pytest

from tessera_control.project_artifacts import ProjectArtifactStorageError
from tessera_control.s3_compatible import S3CompatibleClient, S3Credentials
from tessera_control.s3_errors import (
    MAX_ERROR_BODY,
    S3_ERROR_CODES,
    error_code,
    install_httpx_log_filter,
    redact_text,
    redact_url,
    status_why,
)

CANARY = "provider-message-canary"


def _error(code: str, *, extra: str = "") -> bytes:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f"<Error><Code>{code}</Code><Message>{CANARY} at s3.private.example</Message>"
        f"<Resource>/private-bucket/key</Resource><RequestId>REQ-{CANARY}</RequestId>"
        f"<HostId>{CANARY}</HostId>{extra}</Error>"
    ).encode()


@pytest.mark.parametrize("code", sorted(S3_ERROR_CODES))
def test_known_codes_are_returned_and_unknown_codes_read_as_other(code):
    assert error_code(_error(code)) == code
    assert error_code(_error("SomethingProviderSpecific")) == "other"
    assert error_code(_error("Bad Code<>")) is None  # not even well-formed XML
    assert error_code(b"<Error><Message>no code</Message></Error>") == "other"
    namespaced = (
        b'<Error xmlns="http://s3.amazonaws.com/doc/2006-03-01/"><Code>'
        + code.encode()
        + b"</Code></Error>"
    )
    assert error_code(namespaced) == code


def test_message_resource_and_request_id_are_never_returned():
    why, code = status_why(403, _error("SignatureDoesNotMatch"))
    assert why == "HTTP 403 (SignatureDoesNotMatch)" and code == "SignatureDoesNotMatch"
    for text in (why, str(code)):
        assert CANARY not in text and "private" not in text and "REQ-" not in text
    assert status_why(404, b"") == ("HTTP 404", None)
    assert status_why(500, b"plain text from a proxy") == ("HTTP 500", None)
    assert error_code(None) is None and error_code(b"<ListBucketResult/>") is None


def test_a_body_with_a_doctype_or_entity_is_refused():
    bomb = (
        b'<?xml version="1.0"?><!DOCTYPE e [<!ENTITY a "aaaaaaaa">'
        b'<!ENTITY b "&a;&a;&a;&a;">]><Error><Code>AccessDenied</Code><Message>&b;</Message>'
        b"</Error>"
    )
    assert error_code(bomb) == "other"
    assert error_code(b"<Error><Code>AccessDenied</Code><!-- c --></Error>") == "other"


def test_a_utf16_or_non_utf8_body_is_refused_unparsed():
    # In UTF-16 the bytes of ``<!`` are not adjacent: a byte search alone would miss the DTD.
    document = '<!DOCTYPE Error [<!ENTITY a "AccessDenied">]><Error><Code>&a;</Code></Error>'
    for encoding in ("utf-16", "utf-16-le", "utf-16-be", "utf-32"):
        assert error_code(document.encode(encoding)) == "other"
    plain = "<Error><Code>AccessDenied</Code></Error>"
    assert error_code(plain.encode("utf-16")) == "other"  # BOM / NUL: never parsed
    assert error_code(b"<Error><Code>Access\x00Denied</Code></Error>") == "other"
    latin = b'<?xml version="1.0" encoding="ISO-8859-1"?><Error><Code>AccessDenied</Code></Error>'
    assert error_code(latin) == "other"
    assert error_code(b"<Error><Code>\xff\xfe</Code></Error>") == "other"  # not UTF-8
    assert error_code(plain.encode()) == "AccessDenied"
    assert error_code(b'<?xml version="1.0" encoding="UTF-8"?>' + plain.encode()) == "AccessDenied"


def test_httpcore_connection_targets_are_blanked_in_logs():
    import logging

    from tessera_control.s3_errors import RedactUrlFilter

    record = logging.LogRecord(
        "httpcore.connection",
        logging.DEBUG,
        __file__,
        1,
        "connect_tcp.started host='127.0.0.1' port=35987 local_address=None timeout=5",
        None,
        None,
    )
    assert RedactUrlFilter().filter(record)
    text = record.getMessage()
    assert "127.0.0.1" not in text and "35987" not in text and "host=[redacted]" in text
    tls = logging.LogRecord(
        "httpcore.connection",
        logging.DEBUG,
        __file__,
        1,
        "start_tls.started ssl_context=<x> server_hostname='%s' timeout=5",
        ("0" * 32 + ".r2.cloudflarestorage.com",),
        None,
    )
    assert RedactUrlFilter().filter(tls)
    assert "r2.cloudflarestorage.com" not in tls.getMessage()


def test_an_oversized_body_is_refused_unread():
    body = _error("AccessDenied", extra="<Pad>" + "x" * MAX_ERROR_BODY + "</Pad>")
    assert len(body) > MAX_ERROR_BODY
    assert error_code(body) == "other"


def test_redact_url_drops_query_and_userinfo():
    url = (
        "https://user:pass@acct.r2.example:8443/bucket/key?X-Amz-Algorithm=AWS4-HMAC-SHA256"
        "&X-Amz-Credential=KEYID%2F20260101%2Fauto%2Fs3%2Faws4_request&X-Amz-Signature=abc"
    )
    redacted = redact_url(url)
    assert redacted == "https://acct.r2.example:8443/bucket/key?[redacted]"
    for leaked in ("user", "pass", "X-Amz", "KEYID", "abc"):
        assert leaked not in redacted
    assert redact_url("http://127.0.0.1:9000/b/k") == "http://127.0.0.1:9000/b/k"


def test_redact_text_scrubs_signature_and_credential():
    text = (
        "Authorization: AWS4-HMAC-SHA256 Credential=KEYID/20260101/auto/s3/aws4_request, "
        "SignedHeaders=host, Signature=0123abcd; url ?X-Amz-Signature=feed&X-Amz-Expires=60 "
        "secret=TOPSECRETVALUE"
    )
    cleaned = redact_text(text, ["TOPSECRETVALUE", ""])
    for leaked in ("KEYID", "0123abcd", "feed", "TOPSECRETVALUE", "=60"):
        assert leaked not in cleaned
    assert "Signature=[redacted]" in cleaned and "X-Amz-Expires=[redacted]" in cleaned


def test_the_httpx_log_filter_hides_urls(caplog):
    install_httpx_log_filter()
    install_httpx_log_filter()  # idempotent
    logger = logging.getLogger("httpx")
    with caplog.at_level(logging.DEBUG, logger="httpx"):
        logger.info(
            'HTTP Request: %s %s "%s"',
            "GET",
            "http://127.0.0.1:9/standin-bucket/k?X-Amz-Signature=beef",
            "HTTP/1.1 200 OK",
        )
    assert caplog.records, "the record is kept, only rewritten"
    message = caplog.records[-1].getMessage()
    assert "127.0.0.1:9" not in message and "standin-bucket" not in message
    assert "beef" not in message and message.startswith("HTTP Request: GET http://[redacted]")


def _client(host: str, scheme: str) -> S3CompatibleClient:
    return S3CompatibleClient(
        endpoint_host=host,
        bucket="b-bucket",
        region="auto",
        credentials=S3Credentials("KEYIDEXAMPLE", "secretexample"),
        profile_id="p",
        scheme=scheme,
    )


@pytest.mark.parametrize(
    "host",
    [
        "s3.example.test",
        "0" * 32 + ".r2.cloudflarestorage.com",
        "127.0.0.2:9000",
        "localhost",
        "127.0.0.1",
        "localhost.example:80",
        "10.0.0.1:9000",
    ],
)
def test_http_scheme_is_refused_for_a_non_loopback_host(host):
    with pytest.raises(ProjectArtifactStorageError, match="loopback") as refused:
        _client(host, "http")
    assert host not in str(refused.value)
    with pytest.raises(ProjectArtifactStorageError):
        _client("s3.example.test", "ftp")


@pytest.mark.parametrize("host", ["127.0.0.1:9000", "localhost:65535"])
def test_http_scheme_is_accepted_for_loopback(host):
    client = _client(host, "http")
    assert client.scheme == "http" and host not in repr(client)
    client.close()
