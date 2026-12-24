"""Translate each NCES dataset into the unified tables.

Every adapter receives a Loader (see build.py) and one source row at a time as {field: text}. The
row has already been stored verbatim, so an adapter only decides what the unified columns mean.
"""
import re

GRADES = {"PK": "offers_pk", "KG": "offers_kg", "UG": "offers_ungraded", "AE": "offers_adult",
          **{str(n): f"offers_{n:02d}" for n in range(1, 14)}}
PLACEHOLDERS = {"M", "N", "N/A", "NA", "NONE", "NULL", "NO ADDRESS", "MISSING", "NOT REPORTED"}
OPERATING = {"1": 1, "2": 0, "3": 1, "4": 1, "5": 1, "6": 0, "7": 0, "8": 1}  # NCES's definition
LOCALES = {
    "11": "City: large", "12": "City: midsize", "13": "City: small",
    "21": "Suburb: large", "22": "Suburb: midsize", "23": "Suburb: small",
    "31": "Town: fringe", "32": "Town: distant", "33": "Town: remote",
    "41": "Rural: fringe", "42": "Rural: distant", "43": "Rural: remote"}


class Fields:
    """Collects unified values and the reason for every one that is empty."""

    def __init__(self, row):
        self.row, self.values, self.reasons = row, {}, {}

    def text(self, column, source, placeholders=True):
        raw = self.row.get(source)
        value = raw.strip() if raw is not None else None
        if source not in self.row:
            self.empty(column, "not_in_dataset")
        elif not value:
            self.empty(column, "blank")
        elif placeholders and value.upper() in PLACEHOLDERS:
            self.empty(column, "placeholder: " + value)
        else:
            self.values[column] = value
        return self.values[column]

    def flag(self, column, source, yes="Yes", no="No"):
        raw = self.row.get(source)
        if raw in (yes, no):
            self.values[column] = int(raw == yes)
        else:
            self.empty(column, "not_in_dataset" if source not in self.row else _reason(raw))
        return self.values[column]

    def empty(self, column, reason):
        self.values[column] = None
        self.reasons[column] = reason

    def absent(self, *columns):
        for column in columns:
            self.empty(column, "not_in_dataset")


def _reason(raw):
    return (raw or "blank").strip().lower().replace(" ", "_") or "blank"


def _street(row, prefix):
    parts = [(row.get(prefix + str(n)) or "").strip() for n in (1, 2, 3)]
    return ", ".join(p for p in parts if p and p.upper() not in PLACEHOLDERS), parts[0]


def _public_school(load, row):
    """Identify a school by state code + school number, which stay the same when it changes district."""
    number = row["NCESSCH"]
    if not re.fullmatch(r"\d{12}", number):
        raise ValueError(f"NCESSCH {number!r} is not 12 digits")
    permanent = number[:2] + number[7:]
    if row.get("SCHID") not in (None, "", permanent):
        raise ValueError(f"SCHID {row['SCHID']!r} does not agree with NCESSCH {number!r}")
    return load.institution("public_school", permanent, {"NCESSCH": number, "SCHID": permanent})


def _iso_date(text):
    match = re.fullmatch(r"(\d\d?)/(\d\d?)/(\d{4})", (text or "").strip())
    return f"{match[3]}-{int(match[1]):02d}-{int(match[2]):02d}" if match else None


def _ccd_contact(f):
    row = f.row
    f.text("state", "ST", placeholders=False)
    for column, prefix in (("street", "LSTREET"), ("mail_street", "MSTREET")):
        joined, first = _street(row, prefix)
        if joined:
            f.values[column] = joined
        else:
            f.empty(column, "placeholder: " + first if first else "blank")
    for column, source in (("city", "LCITY"), ("location_state", "LSTATE"), ("zip", "LZIP"), ("zip4", "LZIP4"),
                           ("mail_city", "MCITY"), ("mail_state", "MSTATE"), ("mail_zip", "MZIP"),
                           ("mail_zip4", "MZIP4"), ("phone", "PHONE"), ("website", "WEBSITE")):
        f.text(column, source)
    website = f.values["website"]
    if website and not re.fullmatch(r"(https?://)?[^\s/.]+(\.[^\s/.]+)+\.?([/:?#]\S*)?", website, re.I):
        f.empty("website", "not_a_web_address: " + website)


def _ccd_status_and_grades(f):
    row, v = f.row, f.values
    f.text("status", "SY_STATUS_TEXT")
    f.text("status_updated", "UPDATED_STATUS_TEXT")
    v["status_date"] = _iso_date(row.get("EFFECTIVE_DATE"))
    if v["status_date"] is None:
        f.empty("status_date", "blank" if not row.get("EFFECTIVE_DATE") else "unreadable: " + row["EFFECTIVE_DATE"])
    v["is_operating"] = OPERATING[row["SY_STATUS"]]
    v["operating_basis"] = "reported_status"
    f.flag("is_out_of_state", "OUT_OF_STATE_FLAG")
    f.text("level", "LEVEL")
    if v["level"] == "Not applicable":
        f.empty("level", "not_applicable")

    none = row.get("NOGRADES")
    v["grades_status"] = {"Yes": "none_offered", "No": "reported", "Not reported": "not_reported",
                          None: "not_in_dataset"}[none]
    for grade, column in GRADES.items():
        f.flag(column, f"G_{grade}_OFFERED")
    for column, source in (("lowest_grade", "GSLO"), ("highest_grade", "GSHI")):
        code = row.get(source)
        if code in ("M", "N", "", None):
            f.empty(column, {"M": "not_reported", "N": "not_applicable", "": "blank", None: "not_in_dataset"}[code])
        else:
            v[column] = code


# ------------------------------------------------------------------ CCD directories
def state_directory(load, row, record):
    sea = load.institution("state_agency", row["FIPST"], {"FIPST": row["FIPST"]})
    f = Fields(row)
    f.values["name"] = row["SEA_NAME"]
    f.values["nces_id"] = row["FIPST"]
    _ccd_contact(f)
    f.values.update(is_operating=1, operating_basis="reported_status", grades_status="not_in_dataset")
    f.absent("status", "status_updated", "status_date", "level", "lowest_grade", "highest_grade", *GRADES.values())
    f.values["operating_schools"] = _count(row.get("OPERATIONAL_SCHOOLS"))
    load.snapshot(sea, record, f)
    return sea


def agency_directory(load, row, record):
    lea = load.institution("local_agency", row["LEAID"], {"LEAID": row["LEAID"], "ST_LEAID": row["ST_LEAID"]})
    f = Fields(row)
    f.values["name"] = row["LEA_NAME"]
    f.values["nces_id"] = row["LEAID"]
    _ccd_contact(f)
    _ccd_status_and_grades(f)
    f.text("type_code", "LEA_TYPE")
    f.text("type", "LEA_TYPE_TEXT")
    code = row.get("CHARTER_LEA")
    f.text("charter_status", "CHARTER_LEA_TEXT", placeholders=False)
    if code == "NOTCHR":
        f.values["is_charter"] = 0
    elif code and code.startswith("CHRT"):
        f.values["is_charter"] = 1
    else:
        f.empty("is_charter", "not_applicable" if code == "NA" else _reason(code))
    f.values["operating_schools"] = _count(row.get("OPERATIONAL_SCHOOLS"))
    load.snapshot(lea, record, f)
    sea = load.institution("state_agency", row["FIPST"], {"FIPST": row["FIPST"]})
    load.relate(lea, "overseen_by", sea, "reported", "FIPST")
    if row.get("UNION"):
        load.unions.setdefault((row["ST"], row["UNION"]), []).append((lea, row["LEA_TYPE"]))
    return lea


def school_directory(load, row, record):
    school = _public_school(load, row)
    load.identify(school, "ST_SCHID", row["ST_SCHID"])
    f = Fields(row)
    f.values["name"] = row["SCH_NAME"]
    f.values["nces_id"] = row["NCESSCH"]
    _ccd_contact(f)
    _ccd_status_and_grades(f)
    f.text("type_code", "SCH_TYPE")
    f.text("type", "SCH_TYPE_TEXT")
    f.flag("is_charter", "CHARTER_TEXT")
    f.text("charter_status", "CHARTER_TEXT", placeholders=False)
    f.flag("is_reconstituted", "RECON_STATUS")
    load.snapshot(school, record, f)
    lea = load.institution("local_agency", row["LEAID"], {"LEAID": row["LEAID"]})
    load.relate(school, "administered_by", lea, "reported", "LEAID")
    for position in (1, 2):
        number, name = row.get(f"CHARTAUTH{position}"), row.get(f"CHARTAUTHN{position}")
        if number or name:
            load.authorizers.append((school, position, row["ST"], number or None, name or None))
    return school


def school_characteristics(load, row, record):
    school = _public_school(load, row)
    f = Fields(row)
    f.text("virtual_code", "VIRTUAL", placeholders=False)
    f.text("virtual_status", "VIRTUAL_TEXT")
    f.flag("is_shared_time", "SHARED_TIME")
    f.text("shared_time_status", "SHARED_TIME", placeholders=False)
    load.add("school_characteristics", school, record, f.values)
    return school


# ------------------------------------------------------------------ CCD enrollment
MEMBERSHIP_TOTALS = {"Education Unit Total": "students_with_adult",
                     "Derived - Education Unit Total minus Adult Education Count": "students"}


def membership_selected(row):
    return row["TOTAL_INDICATOR"] in MEMBERSHIP_TOTALS


def school_membership(load, row, record):
    school = _public_school(load, row)
    entry = load.pending.setdefault(school, {})
    column = MEMBERSHIP_TOTALS[row["TOTAL_INDICATOR"]]
    entry[column] = _count(row["STUDENT_COUNT"])
    if column == "students_with_adult":
        entry.update(record_id=record, status=row["DMS_FLAG"])
    return school


def _count(text):
    """A published count, or None for blanks and NCES's negative missing codes."""
    return int(text) if text and re.fullmatch(r"\d+", text) else None


# ------------------------------------------------------------------ EDGE locations
def _geography(load, row, record, institution):
    f = Fields(row)
    v = f.values
    try:
        latitude, longitude = float(row["LAT"]), float(row["LON"])
        valid = -90 <= latitude <= 90 and -180 <= longitude <= 180 and (latitude, longitude) != (0, 0)
    except (TypeError, ValueError):
        valid = False
    v["latitude"], v["longitude"] = (latitude, longitude) if valid else (None, None)
    if not valid:
        load.problem("bad_coordinates", institution, f"LAT={row['LAT']!r} LON={row['LON']!r}")
    for column, source in (("county_fips", "CNTY"), ("county", "NMCNTY"), ("locale_code", "LOCALE"),
                           ("metro_code", "CBSA"), ("metro", "NMCBSA"), ("congressional_district", "CD")):
        f.text(column, source)
    v["locale"] = LOCALES.get(v["locale_code"])
    load.add("geography", institution, record, v)


def edge_public_school(load, row, record):
    school = _public_school(load, row)
    _geography(load, row, record, school)
    return school


def edge_public_agency(load, row, record):
    lea = load.institution("local_agency", row["LEAID"], {"LEAID": row["LEAID"]})
    _geography(load, row, record, lea)
    return lea


def edge_private_school(load, row, record):
    school = load.institution("private_school", row["PPIN"], {"PPIN": row["PPIN"]})
    f = Fields(row)
    f.values["name"] = row["NAME"]
    f.values["nces_id"] = row["PPIN"]
    for column, source in (("state", "STATE"), ("street", "STREET"), ("city", "CITY"),
                           ("location_state", "STATE"), ("zip", "ZIP")):
        f.text(column, source)
    # Only schools that completed the survey as eligible private schools are in this file.
    f.values.update(is_operating=1, operating_basis="survey_respondent", grades_status="not_in_dataset")
    f.absent("zip4", "mail_street", "mail_city", "mail_state", "mail_zip", "phone", "website", "status",
             "status_updated", "status_date", "type_code", "type", "level", "lowest_grade", "highest_grade",
             "is_charter", "is_religious", "religious_orientation", *GRADES.values())
    load.snapshot(school, record, f)
    _geography(load, row, record, school)
    return school


# ------------------------------------------------------------------ PSS survey (optional, manual download)
PSS_GRADES = {"offers_ungraded": "P135", "offers_pk": "P145", "offers_kg": "P155",
              **{f"offers_{n:02d}": f"P{175 + 10 * n}" for n in range(1, 13)}}
PSS_TYPES = {"1": "Regular", "2": "Montessori", "3": "Special program emphasis", "4": "Special education",
             "5": "Career/technical/vocational", "6": "Alternative/other", "7": "Early childhood program/child care center"}
PSS_LEVELS = {"1": "Elementary", "2": "Secondary", "3": "Combined elementary and secondary"}
PSS_ORDER = ["offers_pk", "offers_kg"] + [f"offers_{n:02d}" for n in range(1, 13)]


def pss_survey(load, row, record):
    school = load.institution("private_school", row["PPIN"], {"PPIN": row["PPIN"]})
    f = Fields(row)
    v = f.values
    v["name"] = row["PINST"]
    v["nces_id"] = row["PPIN"]
    for column, source in (("mail_street", "PADDRS"), ("mail_city", "PCITY"), ("mail_state", "PSTABB"),
                           ("mail_zip", "PZIP"), ("mail_zip4", "PZIP4"), ("phone", "PPHONE")):
        f.text(column, source)
    # The physical address is filled in only when it differs from the mailing address.
    located = bool((row.get("PL_ADD") or "").strip())
    for column, local, mailing in (("street", "PL_ADD", "PADDRS"), ("city", "PL_CIT", "PCITY"),
                                   ("location_state", "PL_STABB", "PSTABB"), ("zip", "PL_ZIP", "PZIP")):
        f.text(column, local if located else mailing)
    v["state"] = v["location_state"]
    v.update(is_operating=1, operating_basis="survey_respondent", grades_status="reported")
    f.text("type_code", "P415")
    v["type"] = PSS_TYPES.get(v["type_code"])
    v["level"] = PSS_LEVELS.get(row.get("LEVEL"))
    for column, source in PSS_GRADES.items():
        f.flag(column, source, yes="1", no="2")
    offered = [c[7:].upper() for c in PSS_ORDER if v[c] == 1]
    for column, value in (("lowest_grade", offered[:1]), ("highest_grade", offered[-1:])):
        v[column] = value[0] if value else None
        if not value:
            f.empty(column, "ungraded_only" if v["offers_ungraded"] else "blank")
    f.flag("is_religious", "P430", yes="1", no="2")
    v["religious_orientation"] = {"1": "Catholic", "2": "Other religious", "3": "Nonsectarian"}.get(row.get("RELIG"))
    f.absent("website", "status", "status_updated", "status_date", "is_charter", "offers_13", "offers_adult")
    load.snapshot(school, record, f)
    load.add("enrollment", school, record, {
        "students": _count(row.get("NUMSTUDS")), "students_with_adult": None,
        "status": "Reported" if row.get("F_P305") == "0" else "Imputed or edited"})
    return school


# dataset: (adapter, required fields, row filter, directory kind it describes, rank among directories of a year)
DATASETS = {
    "ccd_state_directory": (state_directory, ["FIPST", "ST", "SEA_NAME"], None, "state_agency", 1),
    "ccd_agency_directory": (agency_directory, ["LEAID", "ST_LEAID", "LEA_NAME", "FIPST", "ST", "SY_STATUS",
                                                "LEA_TYPE"], None, "local_agency", 1),
    "ccd_school_directory": (school_directory, ["NCESSCH", "ST_SCHID", "SCH_NAME", "LEAID", "ST", "SY_STATUS"],
                             None, "public_school", 1),
    "edge_private_school": (edge_private_school, ["PPIN", "NAME", "LAT", "LON"], None, "private_school", 0),
    "pss_survey": (pss_survey, ["PPIN", "PINST", "PADDRS", "P430", "P305"], None, "private_school", 1),
    "ccd_school_characteristics": (school_characteristics, ["NCESSCH", "VIRTUAL"], None, None, 1),
    "edge_public_school": (edge_public_school, ["NCESSCH", "LAT", "LON"], None, None, 1),
    "edge_public_agency": (edge_public_agency, ["LEAID", "LAT", "LON"], None, None, 1),
    "ccd_school_membership": (school_membership, ["NCESSCH", "STUDENT_COUNT", "TOTAL_INDICATOR", "DMS_FLAG"],
                              membership_selected, None, 1),
}
