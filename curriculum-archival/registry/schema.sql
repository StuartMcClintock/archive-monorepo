-- Institution registry schema. See registry/SCHEMA.md for a guide.
-- Conventions: *_id text keys are permanent; flags are 1 = yes, 0 = confirmed no, NULL = unknown.

CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT) WITHOUT ROWID;

-- ---------------------------------------------------------------- provenance
CREATE TABLE release (
  release_id       TEXT PRIMARY KEY,          -- dataset/school year/version/first 8 of file hash
  dataset          TEXT NOT NULL,             -- e.g. ccd_school_directory
  title            TEXT NOT NULL,
  publisher        TEXT NOT NULL,
  school_year      TEXT NOT NULL,             -- '2025-2026'
  version          TEXT,
  release_status   TEXT NOT NULL CHECK (release_status IN ('final','preliminary')),
  as_of_date       TEXT,
  publication      TEXT,
  source_url       TEXT NOT NULL,
  landing_page     TEXT,
  terms            TEXT,
  file_path        TEXT NOT NULL,             -- relative to the raw data folder
  file_member      TEXT,                      -- file inside the zip that was read
  file_sha256      TEXT NOT NULL,
  file_bytes       INTEGER NOT NULL,
  retrieved_at     TEXT NOT NULL,
  remote_modified  TEXT,
  record_selection TEXT,                      -- set when only some source rows are kept
  source_rows      INTEGER NOT NULL,          -- rows in the source file
  kept_rows        INTEGER NOT NULL,          -- rows stored in source_record
  sort_key         TEXT NOT NULL,             -- larger = preferred
  imported_at      TEXT NOT NULL
);

CREATE TABLE release_document (
  release_id TEXT NOT NULL REFERENCES release,
  title TEXT, url TEXT NOT NULL, file_path TEXT NOT NULL, sha256 TEXT NOT NULL, retrieved_at TEXT NOT NULL,
  PRIMARY KEY (release_id, url)
) WITHOUT ROWID;

CREATE TABLE source_field (                   -- the data dictionary for each release
  release_id TEXT NOT NULL REFERENCES release,
  position INTEGER NOT NULL,                  -- 0-based index into source_record.field_values
  name TEXT NOT NULL, description TEXT, allowed_values TEXT,
  PRIMARY KEY (release_id, position)
) WITHOUT ROWID;

CREATE TABLE source_record (                  -- every imported row, verbatim
  record_id      INTEGER PRIMARY KEY,
  release_id     TEXT NOT NULL REFERENCES release,
  row_number     INTEGER NOT NULL,            -- 1-based data row in the source file
  institution_id TEXT NOT NULL REFERENCES institution,
  field_values   TEXT NOT NULL,               -- JSON array in source_field order
  UNIQUE (release_id, row_number)
);
CREATE INDEX source_record_institution ON source_record (institution_id);

-- ---------------------------------------------------------------- institutions
CREATE TABLE institution (
  -- nces:lea:<LEAID>, nces:sea:<state code>, nces:pss:<PPIN>, or nces:sch:<SCHID>. Public schools use SCHID (state code +
  -- school number) because the 12-digit NCESSCH contains the district and changes when a school moves to another one.
  institution_id TEXT PRIMARY KEY,
  kind TEXT NOT NULL CHECK (kind IN ('public_school','private_school','local_agency','state_agency')),
  first_year TEXT, last_year TEXT,            -- first/last school year with a directory record
  in_latest_release INTEGER                   -- 0 = absent from the newest directory of its kind
);

CREATE TABLE institution_identifier (
  institution_id TEXT NOT NULL REFERENCES institution,
  scheme TEXT NOT NULL,                       -- NCESSCH, LEAID, PPIN, FIPST, ST_SCHID, ST_LEAID, SCHID
  value TEXT NOT NULL,
  first_year TEXT NOT NULL, last_year TEXT NOT NULL,
  PRIMARY KEY (institution_id, scheme, value)
) WITHOUT ROWID;
CREATE INDEX identifier_value ON institution_identifier (value, scheme);

CREATE TABLE snapshot (                       -- one institution as described by one directory release
  snapshot_id INTEGER PRIMARY KEY,
  institution_id TEXT NOT NULL REFERENCES institution,
  release_id TEXT NOT NULL REFERENCES release,
  record_id INTEGER NOT NULL REFERENCES source_record,
  school_year TEXT NOT NULL,
  nces_id TEXT NOT NULL,                      -- official ID in that release: NCESSCH, LEAID, PPIN or state code
  name TEXT NOT NULL,
  state TEXT,                                 -- state/jurisdiction responsible (not always where it is located)
  street TEXT, city TEXT, location_state TEXT, zip TEXT, zip4 TEXT,
  mail_street TEXT, mail_city TEXT, mail_state TEXT, mail_zip TEXT, mail_zip4 TEXT,
  phone TEXT, website TEXT,
  is_operating INTEGER, operating_basis TEXT, -- 'reported_status' or 'survey_respondent'
  status TEXT, status_updated TEXT, status_date TEXT,
  type_code TEXT, type TEXT, level TEXT,
  grades_status TEXT,                         -- reported | none_offered | not_reported | not_in_dataset
  lowest_grade TEXT, highest_grade TEXT,
  offers_pk INTEGER, offers_kg INTEGER, offers_01 INTEGER, offers_02 INTEGER, offers_03 INTEGER,
  offers_04 INTEGER, offers_05 INTEGER, offers_06 INTEGER, offers_07 INTEGER, offers_08 INTEGER,
  offers_09 INTEGER, offers_10 INTEGER, offers_11 INTEGER, offers_12 INTEGER, offers_13 INTEGER,
  offers_ungraded INTEGER, offers_adult INTEGER,
  is_charter INTEGER, charter_status TEXT,
  is_out_of_state INTEGER, is_reconstituted INTEGER,
  is_religious INTEGER, religious_orientation TEXT,
  operating_schools INTEGER,                  -- agencies only, as published
  null_reasons TEXT NOT NULL,                 -- JSON: why each empty column is empty
  UNIQUE (institution_id, release_id)
);
CREATE INDEX snapshot_release ON snapshot (release_id);

CREATE TABLE geography (                      -- NCES EDGE point locations
  geography_id INTEGER PRIMARY KEY,
  institution_id TEXT NOT NULL REFERENCES institution,
  release_id TEXT NOT NULL REFERENCES release,
  record_id INTEGER NOT NULL REFERENCES source_record,
  school_year TEXT NOT NULL,
  latitude REAL, longitude REAL, county_fips TEXT, county TEXT,
  locale_code TEXT, locale TEXT, metro_code TEXT, metro TEXT, congressional_district TEXT,
  UNIQUE (institution_id, release_id)
);

CREATE TABLE school_characteristics (
  characteristics_id INTEGER PRIMARY KEY,
  institution_id TEXT NOT NULL REFERENCES institution,
  release_id TEXT NOT NULL REFERENCES release,
  record_id INTEGER NOT NULL REFERENCES source_record,
  school_year TEXT NOT NULL,
  virtual_code TEXT, virtual_status TEXT, is_shared_time INTEGER, shared_time_status TEXT,
  UNIQUE (institution_id, release_id)
);

CREATE TABLE enrollment (
  enrollment_id INTEGER PRIMARY KEY,
  institution_id TEXT NOT NULL REFERENCES institution,
  release_id TEXT NOT NULL REFERENCES release,
  record_id INTEGER NOT NULL REFERENCES source_record,
  school_year TEXT NOT NULL,
  students INTEGER,                           -- excludes adult education; NULL is not zero
  students_with_adult INTEGER,
  status TEXT NOT NULL,                       -- source data flag: Reported, Derived, Missing, Suppressed…
  UNIQUE (institution_id, release_id)
);

-- ---------------------------------------------------------------- relationships
CREATE TABLE relationship (                   -- read as: subject <type> object
  subject_id TEXT NOT NULL REFERENCES institution,
  type TEXT NOT NULL CHECK (type IN ('administered_by','overseen_by','component_of','authorized_by')),
  object_id TEXT NOT NULL REFERENCES institution,
  release_id TEXT NOT NULL REFERENCES release,
  school_year TEXT NOT NULL,
  basis TEXT NOT NULL CHECK (basis IN ('reported','derived')),
  evidence TEXT NOT NULL,
  PRIMARY KEY (subject_id, type, object_id, release_id)
) WITHOUT ROWID;
CREATE INDEX relationship_object ON relationship (object_id, type);

CREATE TABLE charter_authorizer (             -- as reported, whether or not it could be matched
  institution_id TEXT NOT NULL REFERENCES institution,
  release_id TEXT NOT NULL REFERENCES release,
  position INTEGER NOT NULL,
  authorizer_state_id TEXT, authorizer_name TEXT,
  matched_institution_id TEXT REFERENCES institution,
  PRIMARY KEY (institution_id, release_id, position)
) WITHOUT ROWID;

CREATE TABLE curated_link (                   -- mergers, splits, successors; from data/curated/institution_links.csv
  from_id TEXT NOT NULL REFERENCES institution,
  link_type TEXT NOT NULL CHECK (link_type IN ('merged_into','succeeded_by','split_into','same_as','shares_administration_with')),
  to_id TEXT NOT NULL REFERENCES institution,
  effective_date TEXT, evidence_url TEXT NOT NULL, note TEXT,
  PRIMARY KEY (from_id, link_type, to_id)
) WITHOUT ROWID;

CREATE TABLE discrepancy (                    -- problems noticed while importing
  release_id TEXT NOT NULL REFERENCES release,
  code TEXT NOT NULL, institution_id TEXT, detail TEXT NOT NULL
);

-- ---------------------------------------------------------------- newest record per institution
CREATE TABLE current_record (                 -- rebuilt after every import
  institution_id TEXT PRIMARY KEY REFERENCES institution,
  snapshot_id INTEGER NOT NULL, geography_id INTEGER, characteristics_id INTEGER, enrollment_id INTEGER,
  agency_id TEXT
) WITHOUT ROWID;
CREATE INDEX current_agency ON current_record (agency_id);

CREATE VIRTUAL TABLE institution_search USING fts5 (name, city, institution_id UNINDEXED, tokenize = 'unicode61 remove_diacritics 2');

CREATE VIEW institutions AS                   -- start here
SELECT i.institution_id, i.kind, s.nces_id, s.name, s.state, s.street, s.city, s.location_state, s.zip,
       s.phone, s.website, s.is_operating, s.operating_basis, s.status, s.status_updated, s.status_date,
       s.type, s.level, s.grades_status, s.lowest_grade, s.highest_grade,
       s.offers_pk, s.offers_kg, s.offers_01, s.offers_02, s.offers_03, s.offers_04, s.offers_05, s.offers_06,
       s.offers_07, s.offers_08, s.offers_09, s.offers_10, s.offers_11, s.offers_12, s.offers_13,
       s.offers_ungraded, s.offers_adult, s.is_charter, s.charter_status, s.is_religious, s.religious_orientation,
       ch.virtual_status, e.students, e.status AS students_status, e.school_year AS students_year,
       c.agency_id, a.name AS agency_name, s.operating_schools,
       g.latitude, g.longitude, g.county_fips, g.county, g.locale_code, g.locale, g.metro,
       s.school_year, i.first_year, i.last_year, i.in_latest_release, s.null_reasons, s.release_id, s.record_id
FROM current_record c
JOIN institution i USING (institution_id)
JOIN snapshot s ON s.snapshot_id = c.snapshot_id
LEFT JOIN geography g ON g.geography_id = c.geography_id
LEFT JOIN school_characteristics ch ON ch.characteristics_id = c.characteristics_id
LEFT JOIN enrollment e ON e.enrollment_id = c.enrollment_id
LEFT JOIN current_record ac ON ac.institution_id = c.agency_id
LEFT JOIN snapshot a ON a.snapshot_id = ac.snapshot_id;

CREATE VIEW source_values AS                  -- original values, one row per field, with definitions
SELECT r.institution_id, r.record_id, r.release_id, f.name AS field, v.value, f.description, f.allowed_values
FROM source_record r JOIN json_each(r.field_values) v
JOIN source_field f ON f.release_id = r.release_id AND f.position = v.key;

CREATE VIEW yearly_snapshot AS                -- the preferred directory record for each school year
SELECT * FROM (
  SELECT s.*, ROW_NUMBER() OVER (PARTITION BY s.institution_id, s.school_year ORDER BY r.sort_key DESC) AS pick
  FROM snapshot s JOIN release r USING (release_id)) WHERE pick = 1;

CREATE VIEW institution_changes AS            -- renames, status changes and moves between agencies
WITH y AS (
  SELECT y.institution_id, y.school_year, y.name, y.status, y.website,
         (SELECT object_id FROM relationship r WHERE r.subject_id = y.institution_id AND r.type = 'administered_by'
            AND r.release_id = y.release_id) AS agency
  FROM yearly_snapshot y),
p AS (SELECT *, LAG(school_year) OVER w AS prev_year, LAG(name) OVER w AS prev_name, LAG(status) OVER w AS prev_status,
             LAG(website) OVER w AS prev_website, LAG(agency) OVER w AS prev_agency
      FROM y WINDOW w AS (PARTITION BY institution_id ORDER BY school_year))
SELECT institution_id, prev_year, school_year, 'name' AS changed, prev_name AS old_value, name AS new_value FROM p WHERE prev_year IS NOT NULL AND prev_name IS NOT name
UNION ALL SELECT institution_id, prev_year, school_year, 'status', prev_status, status FROM p WHERE prev_year IS NOT NULL AND prev_status IS NOT status
UNION ALL SELECT institution_id, prev_year, school_year, 'website', prev_website, website FROM p WHERE prev_year IS NOT NULL AND prev_website IS NOT website
UNION ALL SELECT institution_id, prev_year, school_year, 'agency', prev_agency, agency FROM p WHERE prev_year IS NOT NULL AND prev_agency IS NOT agency;
