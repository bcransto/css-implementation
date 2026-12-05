-- Correction: six tool.url values the 2026-12-04 NCII loads built wrongly. The loaders took the whole part of
-- NCII's "Where to Obtain" text that contained an address (or an email address) and put "https://" in front:
-- e.g. easycbm had 'https://District accounts: https://www.riversideinsights.com/easy_cbm'. The loaders now use
-- ncii_load.site_url(), which takes the first real web address and skips email addresses; these are its answers.
-- This changes existing values on purpose (they were our own load's mistakes, not anyone's edits); each UPDATE
-- applies only if the row still holds the bad value, so a URL someone has since fixed by hand is left alone.
-- Apply to the LIVE database:
--   ssh bcransto@pinto 'sqlite3 -bail ~/css-implementation/css.db' < db/migrations/2026-12-04-fix-tool-urls.sql
BEGIN;
UPDATE tool SET url = 'http://ebi.missouri.edu/?s=incremental+rehearsal' WHERE id = 'incremental-rehearsal' AND url = 'https://The intervention is listed on several websites including: http://ebi.missouri.edu/?s=incremental+rehearsal and http://interventioncentral.com/academic-interventions/math-facts/math-computation-promote';
UPDATE tool SET url = 'https://kucrl.ku.edu' WHERE id = 'learning-strategies-curriculum-the-word-identification-strategy' AND url = 'https://1122 West Campus Road • Rm. 732 • Lawrence, KS 66045 PHONE: (785)-864-4780 • FAX: (785)-864-5728 EMAIL: orderkucrl@ku.edu • WEBSITE: kucrl.ku.edu';
UPDATE tool SET url = 'https://dibels.uoregon.edu/market/' WHERE id = 'read-aloud-small-group-curriculum' AND url = 'https://support@dibels.uoregon.edu';
UPDATE tool SET url = 'https://www.springmath.org' WHERE id = 'springmath' AND url = 'https://info@springmathaccelerate.com';
UPDATE tool SET url = 'https://www.inresg.org' WHERE id = 'assessing-student-proficiency-in-early-number-sense-aspens' AND url = 'https://Instructional Research Group (www.inresg.org)';
UPDATE tool SET url = 'https://www.riversideinsights.com/easy_cbm' WHERE id = 'easycbm' AND url = 'https://District accounts: https://www.riversideinsights.com/easy_cbm';
COMMIT;
