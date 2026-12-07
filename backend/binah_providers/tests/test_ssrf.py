"""The SSRF boundary: what may be fetched, and what is refused before a socket."""

from __future__ import annotations

import ipaddress

from django.test import SimpleTestCase

from binah_providers.contracts import PageUnavailable
from binah_providers.ssrf import (
    address_is_public,
    host_is_public,
    is_public_http_url,
    normalized_host,
    resolve_pinned,
    validate_page_url,
)


def public(*addresses: str):
    def resolve(_hostname: str) -> tuple[str, ...]:
        return tuple(addresses)

    return resolve


class AddressClassificationTest(SimpleTestCase):
    def test_public_v4_and_v6_are_allowed(self):
        self.assertTrue(address_is_public(ipaddress.ip_address("93.184.216.34")))
        self.assertTrue(address_is_public(ipaddress.ip_address("2606:2800:220:1::1")))

    def test_private_and_adjacent_ranges_are_refused(self):
        for raw in (
            "0.0.0.0",
            "10.1.2.3",
            "100.64.0.1",
            "127.0.0.1",
            "169.254.169.254",
            "172.16.5.4",
            "192.168.1.1",
            "224.0.0.1",
            "::1",
            "fc00::1",
            "fe80::1",
            "::ffff:127.0.0.1",
            "64:ff9b::7f00:1",
            "2002:7f00:1::1",
        ):
            self.assertFalse(address_is_public(ipaddress.ip_address(raw)), raw)


class UrlJudgementTest(SimpleTestCase):
    def test_plain_public_https_url_is_accepted_and_https_is_added(self):
        self.assertEqual(validate_page_url("example.com/report"), "https://example.com/report")
        self.assertTrue(
            is_public_http_url("https://example.com/a", resolver=public("93.184.216.34"))
        )

    def test_literal_and_shorthand_addresses_are_refused(self):
        for raw in (
            "http://127.0.0.1/",
            "http://2130706433/",
            "http://0x7f000001/",
            "https://[::1]/",
            "http://169.254.169.254/latest",
        ):
            with self.assertRaises(PageUnavailable) as caught:
                validate_page_url(raw)
            self.assertEqual(caught.exception.code, "invalid_url", raw)

    def test_internal_names_and_single_labels_are_refused(self):
        for raw in ("http://localhost/", "https://wiki.internal/", "https://intranet/"):
            with self.assertRaises(PageUnavailable, msg=raw):
                validate_page_url(raw)

    def test_userinfo_and_odd_ports_are_refused(self):
        for raw in (
            "https://user:pass@example.com/",
            "https://example.com:8443/",
            "http://example.com:443/",
            "ftp://example.com/",
            "https://example.com/" + "a" * 2100,
        ):
            with self.assertRaises(PageUnavailable, msg=raw):
                validate_page_url(raw)

    def test_resolver_failure_refuses_the_host(self):
        def broken(_hostname: str) -> tuple[str, ...]:
            raise OSError("resolver down")

        self.assertFalse(host_is_public("example.com", resolver=broken))

    def test_resolver_answer_with_one_private_address_refuses_the_host(self):
        self.assertFalse(
            host_is_public("example.com", resolver=public("93.184.216.34", "10.0.0.5"))
        )

    def test_empty_resolver_answer_refuses_the_host(self):
        self.assertFalse(host_is_public("example.com", resolver=public()))


class PinningTest(SimpleTestCase):
    def test_pinned_target_threads_the_original_host(self):
        target = resolve_pinned(
            "https://example.com/a/b?q=1",
            resolver=public("93.184.216.34", "2606:2800:220:1::1"),
        )
        self.assertEqual(target.address, "93.184.216.34")
        self.assertEqual(target.host, "example.com")
        self.assertEqual(target.host_header_value, "example.com")
        self.assertEqual(target.request_url_base, "https://93.184.216.34")

    def test_a_private_answer_never_becomes_a_target(self):
        with self.assertRaises(PageUnavailable):
            resolve_pinned("https://example.com/", resolver=public("127.0.0.1"))

    def test_explicit_http_port_stays_in_the_url(self):
        target = resolve_pinned("http://example.com:80/x", resolver=public("93.184.216.34"))
        self.assertEqual(target.request_url_base, "http://93.184.216.34")
        self.assertEqual(target.host_header_value, "example.com")

    def test_idna_host_is_normalised_and_pinned_by_its_ascii_name(self):
        self.assertEqual(normalized_host("BÜCHER.example"), "xn--bcher-kva.example")
        target = resolve_pinned(
            "https://xn--bcher-kva.example/x", resolver=public("93.184.216.34")
        )
        self.assertEqual(target.host, "xn--bcher-kva.example")
