-- Migration 0020 -- label change history: the fingerprint table label_section_release,
-- the per-release label table label_release, and the lookup label_changes
-- (episteme_api_internal.label_changes, complete; episteme_api.label_changes, capped),
-- with the helper dmy_date and the result limit family label_changes.
-- Idempotent. Apply after 0019, as episteme_sys_admin (owner). One transaction. Then run
-- the roles file grants/0015_api_roles.sql as superuser (the reader may execute the new
-- public function only after it) and `python -m episteme.reference.api_settings sync`
-- (the API owner reads label_section_release and label_release only after it), on each
-- database.
-- Design: docs/superpowers/specs/2026-11-30-label-history-design.md (section 6).
--
-- label_section_release holds one row per DailyMed label section per kept DailyMed
-- release: a sha256 of the section's own text (its span minus the spans of the sections
-- inside it), whitespace runs made one space, trimmed; case and punctuation kept; the
-- leading number of its own heading (5.3) left out. No text is stored. The `dailymed snapshot` stage (python -m episteme.data.dailymed.snapshot)
-- writes one partition per release, label_section_release_<yyyymmdd>, and the
-- reg_release row (dataset 'dailymed_sections'), in one transaction with its audit row.
-- A re-run for the same release replaces that partition only. Only DailyMed labels
-- (articles.source = 'dailymed') are written; the EU labels in label_section are not.
--
-- Section identity across releases: (set_id, loinc_code, title_norm, occurrence).
-- title_norm: the title whitespace-normalised, its leading numbering (5.3) removed,
-- lower-cased ('' for no title). safety_loinc: the code of the nearest section holding
-- this one (itself included) whose code is a safety code (config.LABEL_SAFETY_LOINC);
-- NULL for none.
-- occurrence: 1, 2, ... among the sections of the label with the same loinc_code and
-- title_norm, in document order (start_offset, end_offset descending, loinc_code, title).
--
-- label_release holds one row per DailyMed label per kept release: its SPL version, its
-- effective date and the UNIIs of its active ingredients (the label_substance rows at
-- snapshot time; '{}' when there is none). The snapshot writes its partition
-- label_release_<yyyymmdd> in the same transaction as label_section_release_<yyyymmdd>.
-- label_changes finds a substance's labels in each release here, so a label that a later
-- load dropped (its label_substance rows are deleted with it) is still found in the
-- release that held it.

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
    safety_loinc   text,
    PRIMARY KEY (release_id, set_id, loinc_code, title_norm, occurrence)
) PARTITION BY LIST (release_id);
-- A partitioned index: every partition the snapshot creates gets its own.
CREATE INDEX IF NOT EXISTS label_section_release_set_id_idx
    ON episteme.label_section_release (set_id);

CREATE TABLE IF NOT EXISTS episteme.label_release (
    release_id     text   NOT NULL,
    set_id         text   NOT NULL,
    spl_version    int    NOT NULL,
    effective_date date,
    uniis          text[] NOT NULL,
    PRIMARY KEY (release_id, set_id)
) PARTITION BY LIST (release_id);
-- A partitioned index (every partition gets its own): the labels of a set of UNIIs.
CREATE INDEX IF NOT EXISTS label_release_uniis_idx
    ON episteme.label_release USING gin (uniis);

-- The result limit of label_changes (the row cap; seed value equals
-- config.API_RESULT_LIMITS, a test compares them; `api_settings sync` applies overrides).
INSERT INTO episteme_api_internal.result_limit (family, default_limit, max_limit)
VALUES ('label_changes', 200, 2000)
ON CONFLICT (family) DO NOTHING;

-- A DD/MM/YYYY date of the EMA feeds (the EMA medicines dates), or NULL: an empty value,
-- another shape or an impossible date (31/02/2026) gives NULL, never an error.
CREATE OR REPLACE FUNCTION episteme_api_internal.dmy_date(p text)
RETURNS date
LANGUAGE plpgsql IMMUTABLE PARALLEL SAFE
SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    IF p IS NULL OR p !~ '^\d{2}/\d{2}/\d{4}$' THEN
        RETURN NULL;
    END IF;
    RETURN make_date(substr(p, 7, 4)::int, substr(p, 4, 2)::int, substr(p, 1, 2)::int);
EXCEPTION WHEN datetime_field_overflow OR invalid_datetime_format THEN
    RETURN NULL;
END
$$;

-- label_changes (complete; the Python lookup calls it): the label changes of a
-- substance's moiety family between two kept releases. Returns one jsonb object {rows,
-- notes, provenance, matched, missing}.
--   * Period: p_from and p_to are needed and p_from <= p_to; else no rows and the one note
--     'period not valid: ...'. An unknown substance: the note 'substance <key> not found'.
--   * Kept DailyMed releases: the reg_release rows of dataset 'dailymed_sections' with
--     status 'loaded', a YYYY-MM-DD release_id and both partitions
--     label_section_release_<yyyymmdd> and label_release_<yyyymmdd>. None:
--     'dailymed_sections' in missing.
--   * Base = the newest kept release on or before p_from; with none, the first kept
--     release and the note 'history starts <first>; changes before it are not
--     determinable'. End = the newest kept release on or before p_to (none: no US
--     comparison and the note 'US: no release on or before <p_to>'). The newest kept
--     release older than p_to: the note 'history ends <newest>'. The end release older
--     than p_to (also with one release): the note 'changes after <end> up to <p_to> are
--     not covered'. Base = end: the note 'one release only in the period' and no US rows.
--     Otherwise the note 'net changes between two releases; a change made and undone
--     between them is not visible'.
--   * Labels: the set ids whose label_release row in the base or in the end release lists
--     a UNII of a member of the family (uniis && the family UNIIs). A label is present in
--     a release when it has a label_release row there: a label of the base release only is
--     found even after its current label_substance rows are gone.
--   * US rows, by section identity (set_id, loinc_code, title_norm, occurrence): a
--     different text_hash is 'section_changed', a section of the end release only
--     'section_added', of the base release only 'section_removed'; a label of one
--     release only is 'label_added' or 'label_removed' (one row, no section); a label
--     with a new spl_version and no section row is 'version_only'. A different text_hash
--     with the same spl_version in both releases is 'processing_change' (the label was
--     not revised; the fingerprint changed, e.g. after a parser or normalise change), with
--     the row note and the note (once) 'SPL version unchanged: processing change'. Change
--     rule (in provenance and in each row's confidence_basis): 'changed = different
--     sha256 of the whitespace-normalised section text, its own heading number left
--     out'. safety_section: the section's
--     stored safety_loinc is not NULL (the nearest safety ancestor, itself included, by
--     the snapshot; the end release row, the base row for a removed section; false for a
--     label-level row). c_safety (equal to config.LABEL_SAFETY_LOINC; a test compares
--     them) is in provenance. text: the product (when known), the set id, the change,
--     the section, the SPL versions and the effective date. effective_date: of the
--     label in the end release (NULL for a removed label or an unknown date);
--     effective_before_period when it is before p_from (the row note 'effective before the
--     period'). product: the stored label title (article_body). Order: safety sections
--     first, then set_id, loinc_code, title_norm, occurrence (COLLATE "C", a label row
--     before its sections).
--   * EU rows: the products of the two 'ema_medicines' releases that bracket the
--     period: end = the newest loaded release on or before p_to (none: no EU comparison
--     and the note 'EU: no release on or before <p_to>'); base = the newest on or before
--     p_from (none: the first, and the note 'EU history starts <first>'). A product is
--     matched by the
--     EPAR route (an ema_epar label of the family in label_substance; its articles
--     source_record_id is the product number) or by name (substance_names overlap the
--     family names, as approval_status); match_basis 'epar' wins over 'name'. A product of
--     the end release is a row ('eu_revised') when its revision_number or
--     last_updated_date differs from the base release (or it is not in the base release),
--     or its last_updated_date (DD/MM/YYYY) is in the period. Each EU row has the note
--     'EU: revision date only; no section-level history', also once in notes. The text
--     ends with the match basis ('matched by EPAR' or 'matched by name'). Order:
--     product number. EU rows follow the US rows. A product that is new in the end
--     release counts as 'eu_revised' (it has no revision in the base release).
--   * No cap (the public function caps). matched: the number of rows.
--   * Time budget: deadline statement_timestamp() + limit_for('time_budget_ms'), checked
--     before the US step and before the EU step (a step that has started finishes). Spent
--     before a step: no rows at all and only the note 'not run: time budget of <n> ms
--     spent; no partial result'.
-- Dataset and release ids are SQL literals in the reg_record, label_release and
-- label_section_release queries, so that the plan prunes to one partition per release.
CREATE OR REPLACE FUNCTION episteme_api_internal.label_changes(
    p_substance_key bigint, p_from date, p_to date)
RETURNS jsonb
LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    c_dataset   constant text := 'dailymed_sections';
    c_eu        constant text := 'ema_medicines';
    c_rule      constant text :=
        'changed = different sha256 of the whitespace-normalised section text, its own heading number left out';
    c_safety    constant text[] := ARRAY['34066-1', '34070-3', '43685-7', '34071-1',
                                         '42232-9', '34084-4', '34073-7', '43684-0'];
    c_early     constant text := 'effective before the period';
    c_proc      constant text := 'SPL version unchanged: processing change';
    c_eu_note   constant text := 'EU: revision date only; no section-level history';
    c_net       constant text :=
        'net changes between two releases; a change made and undone between them is not visible';
    c_eu_basis  constant text :=
        'revision_number or last_updated_date differs between the EMA medicines releases, '
        'or last_updated_date is in the period';
    v_budget    int := episteme_api_internal.limit_for('time_budget_ms');
    v_deadline  timestamptz :=
        statement_timestamp() + make_interval(secs => v_budget / 1000.0);
    v_notes     text[] := ARRAY[]::text[];
    v_missing   text[] := ARRAY[]::text[];
    v_members   bigint := 0;
    v_keys      bigint[];
    v_uniis     text[];
    v_names     text[];
    v_epar      text[];
    v_kept      text[];
    v_first     text;
    v_newest    text;
    v_base      text;
    v_end       text;
    v_eu_kept   text[];
    v_eu_base   text;
    v_eu_end    text;
    v_us_rows   jsonb := '[]'::jsonb;
    v_eu_rows   jsonb := '[]'::jsonb;
    v_rows      jsonb;
    v_spent     boolean := false;
    v_lu        date;
    v_basis     text;
    r           record;
BEGIN
    <<work>>
    BEGIN
        IF p_from IS NULL OR p_to IS NULL OR p_from > p_to THEN
            v_notes := v_notes || format(
                'period not valid: p_from and p_to are needed and p_from must not be after '
                'p_to (got %s to %s)',
                coalesce(to_char(p_from, 'YYYY-MM-DD'), 'NULL'),
                coalesce(to_char(p_to, 'YYYY-MM-DD'), 'NULL'));
            EXIT work;
        END IF;
        IF to_regclass('episteme.substance') IS NOT NULL
           AND to_regclass('episteme.substance_xref') IS NOT NULL THEN
            SELECT count(*), array_agg(f.substance_key ORDER BY f.substance_key),
                   array_agg(f.unii ORDER BY f.substance_key)
                       FILTER (WHERE coalesce(f.unii, '') <> '')
              INTO v_members, v_keys, v_uniis
              FROM episteme_api_internal.substance_family(p_substance_key) AS f;
        END IF;
        IF v_members = 0 THEN
            v_notes := v_notes || format('substance %s not found', p_substance_key);
            EXIT work;
        END IF;
        v_uniis := coalesce(v_uniis, ARRAY[]::text[]);
        -- The family's names, as reg_lookup (approval_status) matches them.
        SELECT coalesce(array_agg(DISTINCT n.nm), ARRAY[]::text[]) INTO v_names
          FROM (SELECT btrim(regexp_replace(episteme_api_internal.norm_name(f.preferred_name),
                                            '\s+', ' ', 'g')) AS nm
                  FROM episteme_api_internal.substance_family(p_substance_key) AS f
                UNION ALL
                SELECT x.id_value
                  FROM episteme.substance_xref x
                 WHERE x.substance_key = ANY (v_keys) AND x.id_type = 'name') AS n
         WHERE n.nm IS NOT NULL AND n.nm <> '';

        -- US: the kept DailyMed releases.
        IF to_regclass('episteme.label_section_release') IS NOT NULL
           AND to_regclass('episteme.label_release') IS NOT NULL
           AND to_regclass('episteme.reg_release') IS NOT NULL THEN
            SELECT array_agg(rr.release_id ORDER BY rr.release_id COLLATE "C") INTO v_kept
              FROM episteme.reg_release rr
             WHERE rr.dataset = c_dataset AND rr.status = 'loaded'
               AND rr.release_id ~ '^\d{4}-\d{2}-\d{2}$'
               AND to_regclass('episteme.label_section_release_'
                               || replace(rr.release_id, '-', '')) IS NOT NULL
               AND to_regclass('episteme.label_release_'
                               || replace(rr.release_id, '-', '')) IS NOT NULL;
        END IF;
        IF coalesce(cardinality(v_kept), 0) = 0 THEN
            v_missing := v_missing || c_dataset;
        ELSE
            v_first := v_kept[1];
            v_newest := v_kept[cardinality(v_kept)];
            SELECT max(k COLLATE "C") INTO v_base
              FROM unnest(v_kept) AS t(k) WHERE to_date(k, 'YYYY-MM-DD') <= p_from;
            SELECT max(k COLLATE "C") INTO v_end
              FROM unnest(v_kept) AS t(k) WHERE to_date(k, 'YYYY-MM-DD') <= p_to;
            IF v_base IS NULL THEN
                v_base := v_first;
                v_notes := v_notes || format(
                    'history starts %s; changes before it are not determinable', v_first);
            END IF;
            IF to_date(v_newest, 'YYYY-MM-DD') < p_to THEN
                v_notes := v_notes || format('history ends %s', v_newest);
            END IF;
            IF v_end IS NULL THEN
                v_notes := v_notes || format('US: no release on or before %s',
                                             to_char(p_to, 'YYYY-MM-DD'));
            ELSIF to_date(v_end, 'YYYY-MM-DD') < p_to THEN
                v_notes := v_notes || format('changes after %s up to %s are not covered',
                                             v_end, to_char(p_to, 'YYYY-MM-DD'));
            END IF;
            IF v_end = v_base THEN
                v_notes := v_notes || 'one release only in the period'::text;
            ELSIF v_end IS NOT NULL THEN
                v_notes := v_notes || c_net;
                IF clock_timestamp() >= v_deadline THEN
                    v_spent := true;
                    EXIT work;
                END IF;
                EXECUTE format($q$
                    WITH lab AS (
                        SELECT l.set_id FROM episteme.label_release l
                         WHERE l.release_id = %L AND l.uniis && $1
                        UNION
                        SELECT l.set_id FROM episteme.label_release l
                         WHERE l.release_id = %L AND l.uniis && $1
                    ), bl AS (
                        SELECT l.set_id, l.spl_version AS v
                          FROM episteme.label_release l
                         WHERE l.release_id = %L AND l.set_id IN (SELECT lab.set_id FROM lab)
                    ), el AS (
                        SELECT l.set_id, l.spl_version AS v, l.effective_date AS eff
                          FROM episteme.label_release l
                         WHERE l.release_id = %L AND l.set_id IN (SELECT lab.set_id FROM lab)
                    ), b AS (
                        SELECT r.set_id, r.spl_version, r.loinc_code, r.title, r.title_norm,
                               r.occurrence, r.text_hash, r.safety_loinc
                          FROM episteme.label_section_release r
                         WHERE r.release_id = %L AND r.set_id IN (SELECT lab.set_id FROM lab)
                    ), e AS (
                        SELECT r.set_id, r.spl_version, r.effective_date, r.loinc_code,
                               r.title, r.title_norm, r.occurrence, r.text_hash,
                               r.safety_loinc
                          FROM episteme.label_section_release r
                         WHERE r.release_id = %L AND r.set_id IN (SELECT lab.set_id FROM lab)
                    ), both_l AS (
                        SELECT bl.set_id, bl.v AS vb, el.v AS ve, el.eff
                          FROM bl JOIN el ON el.set_id = bl.set_id
                    ), bs AS (
                        SELECT b.* FROM b WHERE b.set_id IN (SELECT set_id FROM both_l)
                    ), es AS (
                        SELECT e.* FROM e WHERE e.set_id IN (SELECT set_id FROM both_l)
                    ), sec AS (
                        SELECT coalesce(es.set_id, bs.set_id) AS set_id,
                               coalesce(es.loinc_code, bs.loinc_code) AS loinc_code,
                               coalesce(es.title_norm, bs.title_norm) AS title_norm,
                               coalesce(es.occurrence, bs.occurrence) AS occurrence,
                               coalesce(es.title, bs.title) AS title,
                               CASE WHEN es.set_id IS NULL THEN bs.safety_loinc
                                    ELSE es.safety_loinc END AS safety_loinc,
                               CASE WHEN bs.set_id IS NULL THEN 'section_added'
                                    WHEN es.set_id IS NULL THEN 'section_removed'
                                    ELSE 'section_changed' END AS change
                          FROM bs
                          FULL JOIN es
                            ON es.set_id = bs.set_id AND es.loinc_code = bs.loinc_code
                           AND es.title_norm = bs.title_norm AND es.occurrence = bs.occurrence
                         WHERE bs.set_id IS NULL OR es.set_id IS NULL
                            OR bs.text_hash <> es.text_hash
                    ), c AS (
                        SELECT s.set_id, s.loinc_code, s.title_norm, s.occurrence, s.title,
                               s.safety_loinc,
                               CASE WHEN s.change = 'section_changed' AND l.vb = l.ve
                                    THEN 'processing_change' ELSE s.change END AS change,
                               l.vb, l.ve, l.eff
                          FROM sec s JOIN both_l l ON l.set_id = s.set_id
                        UNION ALL
                        SELECT l.set_id, NULL, NULL, NULL, NULL, NULL, 'version_only', l.vb,
                               l.ve, l.eff
                          FROM both_l l
                         WHERE l.vb <> l.ve
                           AND NOT EXISTS (SELECT 1 FROM sec s WHERE s.set_id = l.set_id)
                        UNION ALL
                        SELECT bl.set_id, NULL, NULL, NULL, NULL, NULL, 'label_removed', bl.v,
                               NULL, NULL
                          FROM bl
                         WHERE NOT EXISTS (SELECT 1 FROM el WHERE el.set_id = bl.set_id)
                        UNION ALL
                        SELECT el.set_id, NULL, NULL, NULL, NULL, NULL, 'label_added', NULL,
                               el.v, el.eff
                          FROM el
                         WHERE NOT EXISTS (SELECT 1 FROM bl WHERE bl.set_id = el.set_id)
                    ), k AS (
                        SELECT c.*, c.safety_loinc IS NOT NULL AS safety,
                               coalesce(c.eff < $2, false) AS early,
                               (SELECT ab.title FROM episteme.article_body ab
                                 WHERE ab.source = 'dailymed'
                                   AND ab.article_id = 'dailymed:' || c.set_id
                                 LIMIT 1) AS product
                          FROM c
                    )
                    SELECT coalesce(jsonb_agg(jsonb_build_object(
                               'region', 'us',
                               'set_id', k.set_id,
                               'product', k.product,
                               'loinc_code', k.loinc_code,
                               'title', k.title,
                               'change', k.change,
                               'safety_section', k.safety,
                               'spl_version_before', k.vb,
                               'spl_version_after', k.ve,
                               'effective_date', to_char(k.eff, 'YYYY-MM-DD'),
                               'effective_before_period', k.early,
                               'base_release', %L,
                               'end_release', %L,
                               'notes', CASE WHEN k.early THEN jsonb_build_array($3)
                                             ELSE '[]'::jsonb END
                                        || CASE WHEN k.change = 'processing_change'
                                                THEN jsonb_build_array($5)
                                                ELSE '[]'::jsonb END,
                               'text', coalesce(k.product || ' ', '') || k.set_id || ' '
                                   || replace(k.change, '_', ' ')
                                   || CASE WHEN k.loinc_code IS NULL THEN ''
                                           ELSE ': section ' || k.loinc_code || ' '
                                                || coalesce(nullif(k.title, ''), '(no title)')
                                      END
                                   || ', SPL version ' || coalesce(k.vb::text, 'none')
                                   || ' to ' || coalesce(k.ve::text, 'none')
                                   || ', effective '
                                   || coalesce(to_char(k.eff, 'YYYY-MM-DD'), 'unknown'),
                               'method', 'computed',
                               'confidence', 1.0,
                               'confidence_basis', $4,
                               'source', %L,
                               'release_id', %L,
                               'source_file', NULL,
                               'record_key', 'dailymed:' || k.set_id
                                   || coalesce('#' || k.loinc_code || '#' || k.title_norm
                                               || '#' || k.occurrence::text, ''),
                               'jurisdiction', 'US',
                               'licence', episteme_api_internal.licence_for('dailymed'))
                           ORDER BY k.safety DESC, k.set_id COLLATE "C",
                                    k.loinc_code COLLATE "C" NULLS FIRST,
                                    k.title_norm COLLATE "C" NULLS FIRST,
                                    k.occurrence NULLS FIRST), '[]'::jsonb)
                      FROM k
                    $q$, v_base, v_end, v_base, v_end, v_base, v_end, v_base, v_end,
                       c_dataset, v_end)
                   INTO v_us_rows
                  USING v_uniis, p_from, c_early, c_rule, c_proc;
                IF v_us_rows @> jsonb_build_array(
                       jsonb_build_object('change', 'processing_change')) THEN
                    v_notes := v_notes || c_proc;
                END IF;
            END IF;
        END IF;

        -- EU: the EMA medicines releases that bracket the period.
        IF clock_timestamp() >= v_deadline THEN
            v_spent := true;
            EXIT work;
        END IF;
        IF to_regclass('episteme.reg_record') IS NOT NULL
           AND to_regclass('episteme.reg_release') IS NOT NULL THEN
            SELECT array_agg(rr.release_id ORDER BY rr.release_id COLLATE "C") INTO v_eu_kept
              FROM episteme.reg_release rr
             WHERE rr.dataset = c_eu AND rr.status = 'loaded';
        END IF;
        IF coalesce(cardinality(v_eu_kept), 0) = 0 THEN
            v_missing := v_missing || c_eu;
            EXIT work;
        END IF;
        -- A monthly id (YYYY-MM) sorts before every day of its month (COLLATE "C").
        SELECT max(k COLLATE "C") INTO v_eu_end
          FROM unnest(v_eu_kept) AS t(k) WHERE k <= to_char(p_to, 'YYYY-MM-DD') COLLATE "C";
        IF v_eu_end IS NULL THEN
            v_notes := v_notes || format('EU: no release on or before %s',
                                         to_char(p_to, 'YYYY-MM-DD'));
            EXIT work;
        END IF;
        SELECT max(k COLLATE "C") INTO v_eu_base
          FROM unnest(v_eu_kept) AS t(k) WHERE k <= to_char(p_from, 'YYYY-MM-DD') COLLATE "C";
        IF v_eu_base IS NULL THEN
            v_eu_base := v_eu_kept[1];
            v_notes := v_notes || format('EU history starts %s', v_eu_base);
        END IF;
        v_epar := ARRAY[]::text[];
        IF cardinality(v_uniis) > 0
           AND to_regclass('episteme.label_substance') IS NOT NULL
           AND to_regclass('episteme.articles') IS NOT NULL THEN
            SELECT coalesce(array_agg(DISTINCT a.source_record_id), ARRAY[]::text[]) INTO v_epar
              FROM episteme.label_substance ls
              JOIN episteme.articles a ON a.source = 'ema_epar' AND a.id = ls.article_id
             WHERE ls.unii = ANY (v_uniis) AND starts_with(ls.article_id, 'ema_epar:')
               AND coalesce(a.source_record_id, '') <> '';
        END IF;
        FOR r IN EXECUTE format($q$
            SELECT e.record_key, e.payload, e.source_file, b.payload AS pb
              FROM episteme.reg_record e
              LEFT JOIN episteme.reg_record b
                     ON b.dataset = %L AND b.release_id = %L AND b.record_key = e.record_key
             WHERE e.dataset = %L AND e.release_id = %L
               AND (e.substance_names && $1 OR e.record_key = ANY ($2))
             ORDER BY e.record_key COLLATE "C"
            $q$, c_eu, v_eu_base, c_eu, v_eu_end)
            USING v_names, v_epar
        LOOP
            v_lu := episteme_api_internal.dmy_date(r.payload ->> 'last_updated_date');
            IF NOT (r.pb IS NULL
                    OR (r.payload ->> 'revision_number') IS DISTINCT FROM
                       (r.pb ->> 'revision_number')
                    OR (r.payload ->> 'last_updated_date') IS DISTINCT FROM
                       (r.pb ->> 'last_updated_date')
                    OR coalesce(v_lu BETWEEN p_from AND p_to, false)) THEN
                CONTINUE;
            END IF;
            v_basis := CASE WHEN r.record_key = ANY (v_epar) THEN 'epar' ELSE 'name' END;
            v_eu_rows := v_eu_rows || jsonb_build_array(jsonb_build_object(
                'region', 'eu',
                'set_id', NULL,
                'product', r.payload ->> 'name_of_medicine',
                'loinc_code', NULL,
                'title', NULL,
                'change', 'eu_revised',
                'safety_section', false,
                'spl_version_before', NULL,
                'spl_version_after', NULL,
                'effective_date', to_char(v_lu, 'YYYY-MM-DD'),
                'effective_before_period', coalesce(v_lu < p_from, false),
                'base_release', v_eu_base,
                'end_release', v_eu_end,
                'product_number', r.record_key,
                'revision_number', r.payload ->> 'revision_number',
                'revision_number_before', r.pb ->> 'revision_number',
                'last_updated_date', to_char(v_lu, 'YYYY-MM-DD'),
                'match_basis', v_basis,
                'notes', CASE WHEN coalesce(v_lu < p_from, false)
                              THEN jsonb_build_array(c_eu_note, c_early)
                              ELSE jsonb_build_array(c_eu_note) END,
                'text', 'EU product information revised on '
                        || coalesce(to_char(v_lu, 'YYYY-MM-DD'), 'unknown date')
                        || ' (revision ' || coalesce(nullif(r.payload ->> 'revision_number', ''),
                                                     'unknown')
                        || '), ' || coalesce(r.payload ->> 'name_of_medicine', '(no name)')
                        || ' ' || r.record_key || ', matched by '
                        || CASE v_basis WHEN 'epar' THEN 'EPAR' ELSE 'name' END,
                'method', 'computed',
                'confidence', 1.0,
                'confidence_basis', c_eu_basis,
                'source', c_eu,
                'release_id', v_eu_end,
                'source_file', r.source_file,
                'record_key', r.record_key,
                'jurisdiction', 'EU',
                'licence', episteme_api_internal.licence_for(c_eu)));
        END LOOP;
        IF jsonb_array_length(v_eu_rows) > 0 THEN
            v_notes := v_notes || c_eu_note;
        END IF;
    END work;

    IF v_spent THEN
        v_us_rows := '[]'::jsonb;
        v_eu_rows := '[]'::jsonb;
        v_notes := ARRAY[format('not run: time budget of %s ms spent; no partial result',
                                v_budget)];
    END IF;
    v_rows := v_us_rows || v_eu_rows;
    RETURN jsonb_build_object(
        'rows', v_rows,
        'notes', to_jsonb(v_notes),
        'matched', jsonb_array_length(v_rows),
        'missing', to_jsonb(v_missing),
        'provenance', jsonb_build_object(
            'change_rule', c_rule,
            'period', jsonb_build_object('from', to_char(p_from, 'YYYY-MM-DD'),
                                         'to', to_char(p_to, 'YYYY-MM-DD')),
            'us', jsonb_build_object('dataset', c_dataset, 'base_release', v_base,
                                     'end_release', v_end,
                                     'kept_releases', to_jsonb(coalesce(v_kept,
                                                                        ARRAY[]::text[]))),
            'eu', jsonb_build_object('dataset', c_eu, 'base_release', v_eu_base,
                                     'end_release', v_eu_end),
            'safety_loinc', to_jsonb(c_safety),
            'settings', jsonb_build_object('time_budget_ms', v_budget)));
END
$$;

-- Public, capped (family 'label_changes'): the result of the complete function with the
-- first limit_for('label_changes') rows, then the note 'truncated: <kept> of <total>';
-- matched is the number of rows returned.
CREATE OR REPLACE FUNCTION episteme_api.label_changes(
    p_substance_key bigint, p_from date, p_to date)
RETURNS jsonb
LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    v_out   jsonb := episteme_api_internal.label_changes(p_substance_key, p_from, p_to);
    v_limit int := episteme_api_internal.limit_for('label_changes');
    v_total int := jsonb_array_length(v_out -> 'rows');
BEGIN
    IF v_total > v_limit THEN
        v_out := jsonb_set(v_out, '{rows}',
                           (SELECT jsonb_agg(t.x ORDER BY t.i)
                              FROM jsonb_array_elements(v_out -> 'rows') WITH ORDINALITY
                                   AS t(x, i)
                             WHERE t.i <= v_limit));
        v_out := jsonb_set(v_out, '{notes}',
                           (v_out -> 'notes')
                           || to_jsonb(format('truncated: %s of %s', v_limit, v_total)));
        v_out := jsonb_set(v_out, '{matched}', to_jsonb(v_limit));
    END IF;
    RETURN v_out;
END
$$;

COMMIT;
