"""URL, address, redirect and size enforcement in the gateway and connector."""

from __future__ import annotations

import socket
import ssl
import unittest
from typing import Any
from unittest import mock

import httpcore

from police_archive.config import Limits
from police_archive.fetch.client import FetchError, _checked
from police_archive.gateway.app import site_proxy
from police_archive.gateway.core import FetchRequest, GatewayCore, GatewayError
from police_archive.network.connector import HttpsUpstream, KeptUpstream, UpstreamError
from police_archive.network.ip_policy import is_public_address
from police_archive.network.throttle import HostThrottle
from police_archive.network.url_policy import (
    HostsAndDomains,
    PolicyError,
    check_allowed,
    normalize_url,
)
from tests.support.fakes import OfflineCase, Reply, html, no_sleep
from tests.support.guard import NetworkBlocked

SEED = "https://police.alphaville.example/records/call-logs"


class GuardTests(unittest.TestCase):
    def test_test_process_cannot_reach_a_network(self) -> None:
        with self.assertRaises(NetworkBlocked):
            socket.getaddrinfo("police.alphaville.example", 443)
        with socket.socket() as sock, self.assertRaises(NetworkBlocked):
            sock.connect(("192.0.2.1", 443))


class UrlPolicyTests(unittest.TestCase):
    def refuses(self, url: str, code: str) -> None:
        with self.subTest(url), self.assertRaises(PolicyError) as caught:
            normalize_url(url)
        self.assertEqual(caught.exception.code, code)

    def test_schemes_ports_and_credentials(self) -> None:
        for url in ("http://a.example/", "ftp://a.example/", "file:///etc/passwd", "gopher://a.b/"):
            self.refuses(url, "scheme_not_allowed")
        self.refuses("https://a.example:8443/", "port_not_allowed")
        self.refuses("https://user:pw@a.example/", "userinfo_not_allowed")

    def test_ip_literals_in_every_spelling(self) -> None:
        for host in ("127.0.0.1", "[::1]", "2130706433", "0x7f.0.0.1", "127.1", "169.254.169.254"):
            with self.subTest(host), self.assertRaises(PolicyError):
                normalize_url(f"https://{host}/")

    def test_special_names_and_malformed_input(self) -> None:
        self.refuses("https://localhost/", "invalid_host")
        self.refuses("https://metadata.google.internal/", "special_use_host")
        self.refuses("https://printer.local/", "special_use_host")
        self.refuses("https://a.example./", "invalid_host")
        for url in ("https://a.example\\@b.example/", "https://a.example/\r\nX: y", "https://a b/"):
            self.refuses(url, "malformed_url")
        self.refuses("https://a.example/" + "x" * 3000, "url_too_long")

    def test_host_matching_is_exact(self) -> None:
        allowed = frozenset({"pd.example"})
        self.assertEqual(check_allowed("https://PD.example#frag", allowed), "https://pd.example/")
        for url in (
            "https://www.pd.example/",
            "https://pd.example.evil.example/",
            "https://evilpd.example/",
        ):
            with self.subTest(url), self.assertRaises(PolicyError) as caught:
                check_allowed(url, allowed)
            self.assertEqual(caught.exception.code, "host_not_approved")


class AddressPolicyTests(unittest.TestCase):
    def test_nonpublic_addresses(self) -> None:
        for address in (
            "0.0.0.0", "10.1.2.3", "100.64.0.1", "100.100.100.200", "127.0.0.1", "169.254.169.254",
            "168.63.129.16", "172.16.0.1", "192.0.2.1", "192.168.1.1", "198.18.0.1", "224.0.0.1",
            "240.0.0.1", "255.255.255.255", "::", "::1", "::ffff:10.0.0.1", "::ffff:8.8.8.8",
            "64:ff9b::a00:1", "fc00::1", "fd00:ec2::254", "fe80::1", "fe80::1%eth0", "ff02::1",
            "2001:db8::1", "2001::1", "2002:a00:1::", "not-an-address", "",
        ):
            with self.subTest(address):
                self.assertFalse(is_public_address(address))

    def test_public_addresses(self) -> None:
        for address in ("8.8.8.8", "1.1.1.1", "2606:4700::1111", "2a00:1450:4001::1"):
            with self.subTest(address):
                self.assertTrue(is_public_address(address))


class RecordingStream(httpcore.AsyncMockStream):
    server_names: list[str | None] = []

    async def start_tls(self, ssl_context, server_hostname=None, timeout=None):  # type: ignore
        self.server_names.append(server_hostname)
        assert ssl_context.verify_mode is ssl.CERT_REQUIRED and ssl_context.check_hostname
        return self


class RecordingBackend(httpcore.AsyncNetworkBackend):
    def __init__(self) -> None:
        self.connected: list[tuple[str, int]] = []

    async def connect_tcp(self, host, port, *args, **kwargs):  # type: ignore
        self.connected.append((host, port))
        return RecordingStream([b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok"])


async def answer_every_time(self: Any, *_: Any, **__: Any) -> bytes:
    return b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok"


class ConnectorTests(unittest.IsolatedAsyncioTestCase):
    async def fetch(self, addresses: list[str]) -> tuple[RecordingBackend, bytes, int]:
        backend = RecordingBackend()
        lookups = 0

        async def resolver(host: str) -> list[str]:
            nonlocal lookups
            lookups += 1
            # A rebinding server would answer differently the second time.
            return addresses if lookups == 1 else ["127.0.0.1"]

        upstream = HttpsUpstream(resolver, backend)
        async with upstream.open("GET", "https://pd.example/x", {}, 5) as response:
            body = b"".join([chunk async for chunk in response.body])
        return backend, body, lookups

    async def test_connects_to_the_validated_address_with_the_original_tls_name(self) -> None:
        RecordingStream.server_names = []
        backend, body, lookups = await self.fetch(["8.8.8.8"])
        self.assertEqual(body, b"ok")
        self.assertEqual(backend.connected, [("8.8.8.8", 443)])
        self.assertEqual(RecordingStream.server_names, ["pd.example"])
        self.assertEqual(lookups, 1)

    async def test_any_nonpublic_answer_refuses_the_connection(self) -> None:
        for answer in (["10.0.0.1"], ["8.8.8.8", "169.254.169.254"], ["fd00::1"]):
            with self.subTest(answer), self.assertRaises(PolicyError) as caught:
                await self.fetch(answer)
            self.assertEqual(caught.exception.code, "nonpublic_address")
        with self.assertRaises(UpstreamError):
            await self.fetch([])

    async def test_a_kept_connection_is_used_again_and_a_new_one_is_checked(self) -> None:
        for upstream_class, connections in ((HttpsUpstream, 3), (KeptUpstream, 1)):
            backend = RecordingBackend()
            addresses = ["8.8.8.8"]

            async def resolver(host: str, addresses: list[str] = addresses) -> list[str]:
                return addresses

            upstream = upstream_class(resolver, backend)
            with mock.patch.object(RecordingStream, "read", answer_every_time):
                for _ in range(3):
                    async with upstream.open("GET", "https://pd.example/x", {}, 5) as response:
                        self.assertEqual(b"".join([c async for c in response.body]), b"ok")
            self.assertEqual(len(backend.connected), connections)
            if isinstance(upstream, KeptUpstream):
                await upstream.aclose()
                addresses[:] = ["127.0.0.1"]
                with self.assertRaises(PolicyError):
                    async with upstream.open("GET", "https://pd.example/x", {}, 5):
                        pass


class GatewayTests(OfflineCase):
    def core(self) -> GatewayCore:
        return GatewayCore(self.configuration, self.upstream, HostThrottle(sleep=no_sleep))

    async def fetch(self, url: str = SEED, department: str = "alphaville-pd") -> bytes:
        request = FetchRequest(department_id=department, url=url, kind="page")
        async with self.core().fetch(request) as response:
            return b"".join([chunk async for chunk in response.body])

    async def refuses(
        self, code: str, url: str = SEED, department: str = "alphaville-pd"
    ) -> GatewayError:
        with self.assertRaises(GatewayError) as caught:
            await self.fetch(url, department)
        self.assertEqual(caught.exception.code, code)
        return caught.exception

    async def test_only_the_departments_own_hosts(self) -> None:
        await self.refuses("host_not_approved", "https://gammaton.example/pd/dispatch")
        await self.refuses("unknown_department", department="nobody")
        self.assertEqual(self.upstream.requests, [])

    async def test_redirects_are_checked_at_every_hop(self) -> None:
        hop = "https://police.alphaville.example/hop"
        self.upstream.replies[SEED] = Reply(status=302, headers={"location": "/hop"})
        self.upstream.replies[hop] = html("fine")
        self.assertEqual(await self.fetch(), b"fine")

        for location, code in (
            ("https://evil.example/", "redirect_not_approved"),
            ("http://evil.example/", "redirect_not_approved"),
            ("http://police.alphaville.example:8080/", "redirect_refused"),
            ("http://user@police.alphaville.example/", "redirect_refused"),
            ("http://127.0.0.1/", "redirect_refused"),
            ("ftp://police.alphaville.example/", "redirect_refused"),
            ("https://169.254.169.254/latest/", "redirect_refused"),
            ("//evil.example/x", "redirect_not_approved"),
        ):
            with self.subTest(location):
                self.upstream.replies[hop] = Reply(status=301, headers={"location": location})
                await self.refuses(code)
        self.assertFalse(any("evil" in url for _, url, _ in self.upstream.requests))

        self.upstream.replies[hop] = Reply(status=302, headers={"location": "/hop"})
        await self.refuses("too_many_redirects")

    async def test_a_redirect_to_http_is_followed_over_https(self) -> None:
        new = "https://police.alphaville.example/new?y=1"
        self.upstream.replies[new] = html("fine")
        for location in ("http://police.alphaville.example/new?y=1",
                         "HTTP://Police.Alphaville.example:80/new?y=1"):
            with self.subTest(location):
                self.upstream.requests.clear()
                self.upstream.replies[SEED] = Reply(status=301, headers={"location": location})
                self.assertEqual(await self.fetch(), b"fine")
                self.assertEqual(self.upstream.urls(), [SEED, new])

    async def test_a_website_that_insists_on_http_is_asked_only_once(self) -> None:
        plain = {"location": SEED.replace("https:", "http:")}
        self.upstream.replies[SEED] = Reply(status=301, headers=plain)
        error = await self.refuses("redirect_refused")
        self.assertFalse(error.retryable)
        self.assertEqual(self.upstream.urls(), [SEED])

    async def test_the_robots_file_may_be_behind_such_a_redirect(self) -> None:
        site = "https://police.alphaville.example"
        self.upstream.replies |= {
            SEED: html("fine"),
            f"{site}/robots.txt": Reply(
                status=301, headers={"location": "http://police.alphaville.example/r.txt"}),
            f"{site}/r.txt": Reply(b"User-agent: *\nDisallow: /private"),
        }
        self.assertEqual(await self.fetch(), b"fine")
        self.upstream.replies[f"{site}/r.txt"] = Reply(b"User-agent: *\nDisallow: /")
        await self.refuses("robots_disallowed")

    async def test_size_limits_with_and_without_a_declared_length(self) -> None:
        self.configuration = self.make_configuration(max_page_bytes=2000)
        self.upstream.replies[SEED] = Reply(b"x" * 5000)
        await self.refuses("response_too_large")
        self.upstream.replies[SEED] = Reply(b"x" * 5000, headers={"content-length": "10"})
        await self.refuses("response_too_large")

    async def test_compressed_bodies_are_refused(self) -> None:
        self.upstream.replies[SEED] = Reply(b"x", headers={"content-encoding": "gzip"})
        await self.refuses("content_encoding")

    async def test_the_robots_file_of_a_website_company(self) -> None:
        robots = "https://police.alphaville.example/robots.txt"
        theirs = "https://cms2.websites.example/alphaville/robots.txt"
        self.upstream.replies[SEED] = html("fine")
        self.upstream.replies[robots] = Reply(status=302, headers={"location": theirs})
        await self.refuses("robots_disallowed")  # Nobody named this company.
        self.assertNotIn(theirs, [url for _, url, _ in self.upstream.requests])

        self.configuration.settings = self.configuration.settings.model_copy(
            update={"robots_domains": ["websites.example"]})
        self.assertEqual(await self.fetch(), b"fine")  # It has no such file, so no rules.
        self.upstream.replies[theirs] = Reply(b"User-agent: *\nDisallow: /records/")
        await self.refuses("robots_disallowed")
        self.upstream.replies[theirs] = Reply(status=403)
        await self.refuses("robots_disallowed")
        for elsewhere in ("https://evil.example/robots.txt", "https://evilwebsites.example/robots.txt",
                          "https://websites.example/robots.txt",
                          "https://cms2.websites.example/alphaville/other.txt"):
            with self.subTest(elsewhere):
                self.upstream.requests.clear()
                self.upstream.replies[robots] = Reply(
                    status=302, headers={"location": elsewhere})
                await self.refuses("robots_disallowed")
                self.assertEqual([url for _, url, _ in self.upstream.requests], [robots])

        # Only robots.txt: a page may not be there, asked for or by a redirect.
        self.upstream.replies[robots] = Reply(status=404)
        await self.refuses("host_not_approved", "https://cms2.websites.example/alphaville/robots.txt")
        self.upstream.replies[SEED] = Reply(status=302, headers={"location": theirs})
        await self.refuses("redirect_not_approved")

    def test_hosts_below_a_domain(self) -> None:
        hosts = HostsAndDomains({"pd.example"}, ["websites.example"])
        for host, expected in (("pd.example", True), ("cms2.websites.example", True),
                               ("a.b.websites.example", True), ("websites.example", False),
                               ("evilwebsites.example", False), ("x.pd.example", False),
                               ("websites.example.evil.test", False)):
            self.assertEqual(host in hosts, expected, host)
        self.assertNotIn("x.example", HostsAndDomains({"pd.example"}, []))

    async def test_the_rules_for_hosts_that_nobody_named(self) -> None:
        own = "https://docs.police.alphaville.example/x"
        town = "https://alphaville.meetings.example/x"
        other = "https://betatown.meetings.example/x"
        self.upstream.replies |= {url: html("fine") for url in (own, town, other)}
        for url in (own, town):
            await self.refuses("host_not_approved", url)
        self.configuration.settings = self.configuration.settings.model_copy(
            update={"own_subdomains": True, "meeting_services": ["meetings.example"]})
        for url in (own, town):
            self.assertEqual(await self.fetch(url), b"fine")
        for url in (
            "https://docs.police.alphaville.example.evil.test/", "https://alphaville.example/",
            "https://other.alphaville.example/", "https://evilpolice.alphaville.example/",
            "https://x.files.docuhost.example/",  # That of a third party is not its own.
            "https://meetings.example/", "https://www.meetings.example/",
            "https://api2.meetings.example/", "https://alphaville.evilmeetings.example/",
            "https://docs.data.betatown.example/",
        ):
            with self.subTest(url):
                await self.refuses("host_not_approved", url)
        portal = "https://alphaville.portal.meetings.example/x"
        # A redirect may lead to an own host, but from no website to a service, nor within it.
        for start, target, expected in (
            (SEED, own, None), (town, SEED, None), (town, own, None),
            (town, portal, None), (town, "https://betatown.portal.meetings.example/x",
                                   "redirect_not_approved"),
            (SEED, town, "redirect_not_approved"), (town, other, "redirect_not_approved"),
            (town, "https://evil.example/", "redirect_not_approved"),
        ):
            with self.subTest(start=start, target=target):
                self.upstream.replies |= {
                    url: html("fine") for url in (SEED, own, town, other, portal)}
                self.upstream.replies[start] = Reply(status=302, headers={"location": target})
                if expected:
                    self.assertEqual((await self.refuses(expected, start)).url, target)
                else:
                    self.assertEqual(await self.fetch(start), b"fine")

    async def test_robots_rules_and_pace_also_hold_there(self) -> None:
        self.configuration.settings = self.configuration.settings.model_copy(
            update={"own_subdomains": True, "meeting_services": ["meetings.example"]})
        towns = [f"https://{name}.meetings.example" for name in ("alphaville", "betatown")]
        self.upstream.replies |= {f"{town}/x": html("fine") for town in towns}
        self.upstream.replies[f"{towns[0]}/robots.txt"] = Reply(b"User-agent: *\nDisallow: /")
        await self.refuses("robots_disallowed", f"{towns[0]}/x")
        # robots.txt may be on another host of the department, as some are.
        docs = "https://docs.police.alphaville.example/robots.txt"
        self.upstream.replies |= {
            "https://police.alphaville.example/robots.txt": Reply(
                status=301, headers={"location": docs}),
            docs: Reply(b"User-agent: *\nDisallow: /private"), SEED: html("fine")}
        self.assertEqual(await self.fetch(), b"fine")

        # Towns at the same company take turns, and one that is told to slow down slows all.
        waits: list[str] = []
        throttle = HostThrottle(sleep=no_sleep)
        with (mock.patch.object(throttle, "wait", mock.AsyncMock(
                side_effect=lambda name, _: waits.append(name))),
              mock.patch.object(throttle, "defer") as defer):
            core = GatewayCore(self.configuration, self.upstream, throttle)
            self.upstream.replies[f"{towns[1]}/x"] = Reply(
                status=429, headers={"retry-after": "60"})
            with self.assertRaises(GatewayError):
                async with core.fetch(FetchRequest(
                        department_id="alphaville-pd", url=f"{towns[1]}/x", kind="page")):
                    pass
        self.assertEqual(waits, ["betatown.meetings.example", "meetings.example"] * 2)
        self.assertEqual([call.args for call in defer.call_args_list],
                         [("betatown.meetings.example", 60), ("meetings.example", 60)])

    async def test_the_browsers_way_out_includes_these_domains(self) -> None:
        self.configuration.settings = self.configuration.settings.model_copy(
            update={"robots_domains": ["websites.example"], "own_subdomains": True,
                    "meeting_services": ["meetings.example"]})
        with (mock.patch("police_archive.gateway.app.EgressProxy") as proxy,
              mock.patch("asyncio.start_server", mock.AsyncMock(return_value=mock.Mock()))):
            async with site_proxy(self.configuration):
                pass
        allowed = proxy.call_args.args[0]
        self.assertIn("police.alphaville.example", allowed)
        for host in ("cms2.websites.example", "docs.police.alphaville.example",
                     "alphaville.meetings.example", "files.docuhost.example"):
            self.assertIn(host, allowed)
        for host in ("evil.example", "x.files.docuhost.example", "alphaville.example"):
            self.assertNotIn(host, allowed)

    async def test_robots_policy(self) -> None:
        robots = "https://police.alphaville.example/robots.txt"
        self.upstream.replies[robots] = Reply(b"User-agent: *\nDisallow: /records/")
        await self.refuses("robots_disallowed")
        self.upstream.replies[robots] = Reply(status=403)
        await self.refuses("robots_disallowed")
        self.upstream.replies[robots] = Reply(status=503)
        error = await self.refuses("robots_unavailable")
        self.assertTrue(error.retryable)
        self.assertEqual(self.upstream.urls(), [])

    async def test_requests_carry_no_credentials(self) -> None:
        await self.fetch()
        for _, _, headers in self.upstream.requests:
            self.assertLessEqual(
                {name.lower() for name in headers},
                {"user-agent", "accept", "accept-encoding", "connection"},
            )

    async def test_http_surface_is_one_fetch_route(self) -> None:
        client = self.gateway_client()._client
        for method, path in (("CONNECT", "/"), ("GET", "/v1/fetch"), ("POST", "/"), ("GET", "/x")):
            response = await client.request(method, path)
            self.assertIn(response.status_code, (404, 405))
        extra = await client.post(
            "/v1/fetch",
            json={"department_id": "alphaville-pd", "url": SEED, "kind": "page",
                  "allowed_hosts": ["evil.example"]},
        )
        self.assertEqual(extra.json()["code"], "bad_request")

    async def test_collector_enforces_the_limit_again(self) -> None:
        async def chunks():  # type: ignore[no-untyped-def]
            yield b"x" * 100

        with self.assertRaises(FetchError):
            [chunk async for chunk in _checked(chunks(), 50, None, SEED)]
        with self.assertRaises(FetchError) as caught:
            [chunk async for chunk in _checked(chunks(), 500, 200, SEED)]
        self.assertTrue(caught.exception.retryable)

    async def test_rate_limit_response_is_reported_with_its_delay(self) -> None:
        self.upstream.replies[SEED] = Reply(status=429, headers={"retry-after": "9999"})
        with self.assertRaises(FetchError) as caught:
            async with self.gateway_client().stream("alphaville-pd", SEED, "page", Limits()):
                pass
        self.assertEqual(caught.exception.code, "rate_limited")
        self.assertEqual(caught.exception.retry_after, 9999)


if __name__ == "__main__":
    unittest.main()
