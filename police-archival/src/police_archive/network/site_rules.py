"""Which hosts may be opened for a department, beyond those that a person named one by one.

Two rules of the operator can add hosts, and both are off unless the settings turn them on:

- own_subdomains: every host below one of the department's own domains, such as docs.example.gov
  for www.example.gov.
- meeting_services: a town's own host at a company that publishes minutes and agendas, such as
  exampletown.portal.civicclerk.com, once the department's own website links to it.

The gateway enforces the first rule and the list of companies. That a website linked to a host is
known only to the collector's code, which finds the links. The model has no part in either.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass

from police_archive.network.url_policy import HostsAndDomains, host_of

# The first part of hosts that a company uses for itself, or for the files of all its customers.
_SHARED = re.compile(
    r"(?:www|ww|web|api|webapi|app|apps|portal|cdn|static|assets|media|files?|docs?|help|support|"
    r"status|blog|info|go|get|learn|login|auth|sso|id|identity|accounts?|admin|mail|email|demo|"
    r"test|dev|staging|legistar|granicus)\d*")


def domains_of(hosts: Iterable[str]) -> frozenset[str]:
    return frozenset(host.removeprefix("www.") for host in hosts)


@dataclass(frozen=True)
class SiteRules:
    approved: frozenset[str]  # The department's own hosts.
    third_party: frozenset[str] = frozenset()
    own_domains: frozenset[str] = frozenset()
    services: frozenset[str] = frozenset()

    def is_own(self, host: str) -> bool:
        return host in HostsAndDomains(self.approved, self.own_domains)

    def service_of(self, host: str) -> str | None:
        """The company of a host that belongs to one of its customers."""
        customer = self._customer(host)
        return customer[1] if customer else None

    def _customer(self, host: str) -> tuple[str, str] | None:
        if _SHARED.fullmatch(host.split(".", 1)[0]):
            return None
        return next(((host.split(".", 1)[0], name) for name in self.services
                     if host.endswith(f".{name}")), None)

    def opens(self, host: str, linked_from: str | None) -> bool:
        """Whether the collector may open a host that it found a link to on this page."""
        if host in self.third_party or self.is_own(host):
            return True
        customer, page = self._customer(host), host_of(linked_from or "")
        return customer is not None and (
            self.is_own(page) or self._customer(page) == customer)

    def hosts_for(self, url: str) -> HostsAndDomains:
        """What the gateway allows for one request, with its redirects. A website cannot lead it
        to a company's host, nor one customer's host to another's."""
        host = host_of(url)
        named = self.approved | self.third_party
        if customer := self._customer(host):
            # Some have several, as exampletown.civicclerk.com leads to its portal.
            town, company = customer
            named |= {host, f"{town}.{company}", f"{town}.portal.{company}"}
        return HostsAndDomains(named, self.own_domains)
