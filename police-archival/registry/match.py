"""Link each agency to the government that runs it, and so to an official website.

The FBI list has no websites and shares no ID with the Census listing, so agencies are matched by
name, state and county. A wrong match would point the collector at the wrong site. Anything
uncertain is therefore marked "likely" or left ambiguous, never presented as certain.
"""

import re
from collections import Counter, defaultdict
from urllib.parse import urlsplit

KINDS = "CITY AND COUNTY|CHARTER TOWNSHIP|TOWNSHIP|CITY|TOWN|VILLAGE|BOROUGH|COUNTY|PARISH|TWP"
_PREFIX = re.compile(
    rf"^(THE )?({KINDS}|MUNICIPALITY|PLANTATION|CORPORATION|CITY PARISH|CITY AND BOROUGH"
    r"|(CIVIL|METRO) TOWNSHIP|[A-Z ]*GOVERNMENT) OF "
)
_SUFFIX = re.compile(rf" ({KINDS})$")
_AGENCY_WORDS = re.compile(
    r"\b(METROPOLITAN POLICE|METRO POLICE|BUREAU OF POLICE|DIVISION OF POLICE"
    r"|POLICE|SHERIFFS?|DEPARTMENT OF PUBLIC SAFETY|PUBLIC SAFETY|MARSHALS?)\b.*$"
)
_MERGED = re.compile("COUNTY|CONSOLIDATED|UNIFIED|METRO|PARISH")
# Pages on these sites are not a government's own website. Approving such a host would approve
# everybody else's pages on it too.
_NOT_OWN = re.compile(
    r"(^|\.)((facebook|twitter|x|instagram|youtube|linkedin|geocities|google|tripod|angelfire)\.com"
    r"|wikipedia\.org)$")


def clean(name):
    text = name.upper().replace("&", " AND ").replace("-", " ").replace("/", " ")
    text = re.sub(r"[^A-Z0-9 ]", "", text)
    text = re.sub(r"\bSAINT\b", "ST", re.sub(r"\bMOUNT\b", "MT", re.sub(r"\bFORT\b", "FT", text)))
    return " ".join(text.split())


def key(name):
    """Spacing varies between the sources: "DeKalb" and "De Kalb", "LaSalle" and "La Salle"."""
    return name.replace(" ", "")


def split_kind(name):
    """("TOWNSHIP OF HURON" or "HURON TOWNSHIP") -> ("HURON", "TOWNSHIP")."""
    text = clean(name)
    prefix = _PREFIX.match(text)
    if prefix:
        return text[prefix.end():], prefix.group(2)
    suffix = _SUFFIX.search(text)
    if suffix:
        return text[:suffix.start()], suffix.group(1).replace("TWP", "TOWNSHIP")
    return text, None


def place_of(agency_name):
    """The place in an agency's name: "Reno Police Department, Lamar County" -> "RENO"."""
    return _AGENCY_WORDS.sub("", clean(agency_name.split(",")[0])).strip()


def website(address):
    """Normalize a published address to (https URL, host), or None if it is not usable."""
    address = (address or "").strip()
    if not address or re.search(r"[\s@\\]", address):
        return None
    try:
        parts = urlsplit(address if "://" in address else "https://" + address)
        host = (parts.hostname or "").lower()
        port = parts.port
    except ValueError:
        return None
    labels = host.split(".")
    if parts.scheme.lower() not in ("http", "https") or port not in (None, 80, 443):
        return None
    if len(labels) < 2 or not all(re.fullmatch(r"(?!-)[a-z0-9-]{1,63}(?<!-)", x) for x in labels):
        return None
    if not re.fullmatch(r"[a-z]{2,}", labels[-1]) or _NOT_OWN.search(host):
        return None
    query = "?" + parts.query if parts.query else ""
    return f"https://{host}{parts.path or '/'}{query}", host


class Governments:
    """Census governments, searchable by state, level and name."""

    def __init__(self, units):
        self.by_name, self.by_alias = defaultdict(list), defaultdict(list)
        self.hosts = defaultdict(dict)
        for unit in units:
            name, _ = split_kind(unit["UNIT_NAME"])
            unit["_level"] = unit["UNIT_TYPE"][0]  # 1 county, 2 municipality, 3 township
            self.by_name[unit["STATE"], key(name)].append(unit)
            for alias in self._aliases(unit, name) - {name}:
                self.by_alias[unit["STATE"], key(alias)].append(unit)
            site = website(unit["WEB_ADDRESS"])
            if site:
                self.hosts[site[1]][unit["CENSUS_ID_PID6"]] = unit["_level"]

    @staticmethod
    def _aliases(unit, name):
        # "CITY OF AGAWAM TOWN", "CITY OF WEST VALLEY CITY", "CITY OF WASHINGTON DC"
        aliases = {_SUFFIX.sub("", name), re.sub(f" {unit['STATE']}$", "", name)}
        if re.search("GOVERNMENT|PARISH", unit["POLITICAL_CODE_DESCRIPTION"].upper()):
            # "NASHVILLE-DAVIDSON COUNTY" also answers to NASHVILLE and to DAVIDSON.
            parts = re.split(r"-| AND ", _PREFIX.sub("", unit["UNIT_NAME"].upper()))
            aliases |= {split_kind(part.split(" OF ")[-1])[0] for part in parts}
        return aliases

    def shared(self, host, unit):
        """Whether other governments use this host too. A county may lend its site to towns."""
        others = {i: level for i, level in self.hosts[host].items() if i != unit["CENSUS_ID_PID6"]}
        return unit["_level"] != "1" and (len(others) > 1 or "1" in others.values())

    def find(self, state, place, is_county, counties=None):
        """Return (certainty, units). Certainty is matched, likely, ambiguous or none.

        `counties` is where the agency is, if known.
        """
        name, kind = split_kind(place)
        full, short = (state, key(clean(place))), (state, key(name))
        if is_county:
            found = [u for u in self.by_name[full] + self.by_name[short] if u["_level"] == "1"]
            if found:
                return self._decide(found, "matched")
            # Such as San Francisco, which the Census lists as a municipality.
            found = [u for u in self.by_name[full] + self.by_name[short] + self.by_alias[short]
                     if _MERGED.search(u["POLITICAL_CODE_DESCRIPTION"].upper())]
            return self._decide(found, "likely")

        certainty = "matched"
        # "Oklahoma City" is a full name, while "Huron Township" is a name and a kind.
        found = [u for u in self.by_name[full] if u["_level"] != "1"]
        if not found and kind:
            found = [u for u in self.by_name[short] if u["_level"] != "1"
                     and kind in u["POLITICAL_CODE_DESCRIPTION"].upper().replace("-", " ")
                     and ("TOWNSHIP" in kind or "TOWNSHIP" not in u["POLITICAL_CODE_DESCRIPTION"])]
        if not found:
            certainty = "likely"
            found = [u for u in self.by_alias[full] if u["_level"] != "1"
                     or _MERGED.search(u["POLITICAL_CODE_DESCRIPTION"].upper())]
        if counties:
            nearby = [u for u in found if key(clean(u["COUNTY_AREA_NAME"])) in counties]
            if nearby:
                found = nearby
            else:
                certainty = "likely"
        if len(found) > 1:
            # "Huron Police" is the city's: the FBI list names township agencies as such.
            found = [u for u in found if u["_level"] == "2"] or found
        return self._decide(found, certainty)

    @staticmethod
    def _decide(found, certainty):
        found = list({u["CENSUS_ID_PID6"]: u for u in found}.values())
        if len(found) == 1:
            return certainty, found
        return ("ambiguous", found) if found else ("none", [])


def match_domains(domains, governments):
    """Index .gov domains by the government or by the police agency that registered them."""
    by_government, by_agency = defaultdict(list), defaultdict(list)
    for row in domains:
        if row["Domain type"] not in ("City", "County"):
            continue
        for name in filter(None, (row["Organization name"], row.get("Suborganization name"))):
            words = clean(name)
            if re.search(r"\b(POLICE|SHERIFFS?)\b", words):
                by_agency[_agency_key(row["State"], name)].append(row["Domain name"])
                break
        else:
            is_county = row["Domain type"] == "County"
            certainty, units = governments.find(row["State"], row["Organization name"], is_county)
            if len(units) == 1:
                by_government[units[0]["CENSUS_ID_PID6"]].append((row["Domain name"], certainty))
    return by_government, by_agency


def _agency_key(state, name):
    """Ignores the kind of place, so that two agencies that could be confused share a key."""
    return state, key(split_kind(place_of(name))[0]), "SHERIFF" in clean(name)


def link(agencies, units, domains):
    """Yield (agency, certainty, government or None, note, websites), best website first."""
    governments = Governments(units)
    by_government, by_agency = match_domains(domains, governments)
    names = Counter(_agency_key(a["state_abbr"], a["agency_name"]) for a in agencies.values())
    for agency in agencies.values():
        state, level = agency["state_abbr"], agency["agency_type_name"]
        if level not in ("City", "County"):
            yield agency, "none", None, f"no website source for type {level!r}", []
            continue
        # Connecticut is listed by planning region, which the Census file does not use.
        counties = {key(clean(county)) for county in agency["counties"].split(",")
                    if county.strip() and not re.search("NOT SPECIFIED|PLANNING REGION", county)}
        place = place_of(agency["agency_name"])
        certainty, found = governments.find(state, place, level == "County", counties)
        unit = found[0] if len(found) == 1 else None
        note = ""
        if certainty == "ambiguous":
            note = "could be: " + "; ".join(
                f"{u['UNIT_NAME']} ({u['COUNTY_AREA_NAME']})" for u in found[:6])

        listed = []
        agency_key = _agency_key(state, agency["agency_name"])
        if names[agency_key] == 1:  # The domain list cannot tell two "Perry" agencies apart.
            listed += [(d, "dotgov_agency", "matched") for d in by_agency[agency_key]]
        if unit:
            listed.append((unit["WEB_ADDRESS"], "census", certainty))
            listed += [(domain, "dotgov_government", "likely" if "likely" in (certainty, sure)
                        else "matched") for domain, sure in by_government[unit["CENSUS_ID_PID6"]]]
        sites = {}
        for address, source, sure in listed:
            site = website(address)
            if site:
                if source == "census" and governments.shared(site[1], unit):
                    sure = "shared_host"
                sites.setdefault(site[1].removeprefix("www."), {
                    "url": site[0], "host": site[1], "source": source, "certainty": sure})
        yield agency, certainty, unit, note, list(sites.values())
