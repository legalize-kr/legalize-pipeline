from datetime import date
from xml.etree import ElementTree

from ordinances import detail_failure_allowlist


def test_known_http_500_details_are_expiring_and_error_specific():
    detail_failure_allowlist.load_allowlist.cache_clear()
    error = RuntimeError("500 Server Error: Internal Server Error")

    for serial in ("740452", "1079638", "1083571"):
        entry = detail_failure_allowlist.accepted_entry(serial, error, today=date(2026, 7, 12))
        assert entry is not None
        assert entry["reason"] == "upstream_http_500"
        assert detail_failure_allowlist.accepted_entry(
            serial, RuntimeError("404 Client Error"), today=date(2026, 7, 12)
        ) is None


def test_repeated_upstream_failures_are_grouped_and_expiring():
    detail_failure_allowlist.load_allowlist.cache_clear()

    malformed = detail_failure_allowlist.accepted_entry(
        "478868",
        ElementTree.ParseError("not well-formed (invalid token): line 1, column 1"),
        today=date(2026, 7, 18),
    )
    upstream_500 = detail_failure_allowlist.accepted_entry(
        "899529",
        RuntimeError("500 Server Error: Internal Server Error"),
        today=date(2026, 7, 18),
    )

    assert malformed is not None and malformed["reason"] == "upstream_malformed_xml"
    assert upstream_500 is not None and upstream_500["reason"] == "upstream_http_500"
    assert not detail_failure_allowlist.is_listed("1124911", today=date(2026, 7, 18))
    assert not detail_failure_allowlist.is_listed("478868", today=date(2027, 1, 31))


def test_latest_repeated_upstream_failures_are_quarantined():
    detail_failure_allowlist.load_allowlist.cache_clear()
    missing_error = RuntimeError("invalid 자치법규일련번호=<missing>")

    entry = detail_failure_allowlist.accepted_entry("949968", missing_error, today=date(2026, 7, 20))
    assert entry is not None and entry["reason"] == "upstream_missing_serial"

    upstream_500 = detail_failure_allowlist.accepted_entry(
        "1037286",
        RuntimeError("500 Server Error: Internal Server Error"),
        today=date(2026, 7, 20),
    )
    assert upstream_500 is not None
    assert upstream_500["reason"] == "upstream_http_500"


def test_newest_cache_refresh_failures_are_quarantined():
    detail_failure_allowlist.load_allowlist.cache_clear()
    missing_error = RuntimeError("invalid 자치법규일련번호=<missing>")

    for serial in (
        "722942",
        "729362",
        "729365",
        "729366",
        "733015",
        "737279",
        "1174287",
        "1174290",
        "1174298",
    ):
        entry = detail_failure_allowlist.accepted_entry(
            serial, missing_error, today=date(2026, 7, 22)
        )
        assert entry is not None
        assert entry["reason"] == "upstream_missing_serial"

    malformed = detail_failure_allowlist.accepted_entry(
        "2000603",
        ElementTree.ParseError("mismatched tag: line 1, column 320"),
        today=date(2026, 7, 22),
    )
    assert malformed is not None
    assert malformed["reason"] == "upstream_malformed_xml"


def test_repeated_missing_serials_are_quarantined_after_three_runs():
    detail_failure_allowlist.load_allowlist.cache_clear()
    missing_error = RuntimeError("invalid 자치법규일련번호=<missing>")
    serials = (
        "866942",
        "874079",
        "1001768",
        "849946",
        "859315",
        "852874",
        "770827",
        "862899",
        "834214",
        "874969",
    )

    for serial in serials:
        entry = detail_failure_allowlist.accepted_entry(
            serial,
            missing_error,
            today=date(2026, 7, 30),
        )
        assert entry is not None
        assert entry["reason"] == "upstream_missing_serial"

    assert detail_failure_allowlist.accepted_entry(
        "866942",
        RuntimeError("500 Server Error"),
        today=date(2026, 7, 30),
    ) is None
