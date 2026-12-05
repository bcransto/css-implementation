-- Content: fill tool.url for four tools that existed before the NCII loads and had no URL; the loads never
-- overwrite a tool row, so they left these empty. Values are the web addresses NCII's 2026-12 charts give
-- (site_url() of "Where to Obtain" / "Website"): Read Naturally from the intervention chart, DIBELS 8th Edition
-- and Star from the screening chart. NCII prints Star's as http://www.renaissance.com; stored as https, the same
-- address the other Renaissance tools here use. Fill only: each UPDATE applies only while url is NULL.
-- Apply to the LIVE database:
--   ssh bcransto@pinto 'sqlite3 -bail ~/css-implementation/css.db' < db/migrations/2026-12-04-fill-tool-urls.sql
BEGIN;
UPDATE tool SET url = 'https://www.readnaturally.com' WHERE id = 'read-nat' AND url IS NULL;
UPDATE tool SET url = 'https://dibels.uoregon.edu' WHERE id = 'dibels' AND url IS NULL;
UPDATE tool SET url = 'https://www.renaissance.com' WHERE id = 'star-r' AND url IS NULL;
UPDATE tool SET url = 'https://www.renaissance.com' WHERE id = 'star-m' AND url IS NULL;
COMMIT;
