-- Migration 0020 -- label change history: the fingerprint table label_section_release.
-- Idempotent. Apply after 0019, as episteme_sys_admin (owner). One transaction.
-- Design: docs/superpowers/specs/2026-11-30-label-history-design.md (section 6).
--
-- label_section_release holds one row per DailyMed label section per kept DailyMed
-- release: a sha256 of the section's own text (its span minus the spans of the sections
-- inside it), whitespace runs made one space, trimmed; case and punctuation kept. No text
-- is stored. The `dailymed snapshot` stage (python -m episteme.data.dailymed.snapshot)
-- writes one partition per release, label_section_release_<yyyymmdd>, and the
-- reg_release row (dataset 'dailymed_sections'), in one transaction with its audit row.
-- A re-run for the same release replaces that partition only. Only DailyMed labels
-- (articles.source = 'dailymed') are written; the EU labels in label_section are not.
--
-- Section identity across releases: (set_id, loinc_code, title_norm, occurrence).
-- title_norm: the title lower-cased and whitespace-normalised ('' for no title).
-- occurrence: 1, 2, ... among the sections of the label with the same loinc_code and
-- title_norm, in document order (start_offset, end_offset descending, loinc_code, title).

BEGIN;

CREATE TABLE IF NOT EXISTS episteme.label_section_release (
    release_id     text NOT NULL,
    set_id         text NOT NULL,
    spl_version    int  NOT NULL,
    effective_date date,
    loinc_code     text NOT NULL,
    title          text NOT NULL,
    title_norm     text NOT NULL,
    occurrence     int  NOT NULL,
    text_hash      text NOT NULL,
    n_chars        int  NOT NULL,
    PRIMARY KEY (release_id, set_id, loinc_code, title_norm, occurrence)
) PARTITION BY LIST (release_id);
-- A partitioned index: every partition the snapshot creates gets its own.
CREATE INDEX IF NOT EXISTS label_section_release_set_id_idx
    ON episteme.label_section_release (set_id);

COMMIT;
