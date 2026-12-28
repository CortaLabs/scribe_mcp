-- Session binding classification: the project key decides.
-- The numbered migration runner owns the corresponding scribe_migrations row.
--
-- Replaces only the classifier function and its trigger from migration 007. A
-- supplied key selects its project in any root when the name agrees; without a
-- key the session's root and the name decide, as before. No existing row is
-- read or rewritten here, so applying this file again changes no data.
--
-- init.sql carries the same function body and must change together with it.

CREATE OR REPLACE FUNCTION session_projects_classify_binding()
RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
    session_repo_root TEXT;
    session_found BOOLEAN;
    match_count BIGINT;
    usable_key_count BIGINT;
    usable_key TEXT;
    supplied_key TEXT;
    name_match_count BIGINT;
    key_removed BOOLEAN := FALSE;
BEGIN
    supplied_key := NEW.project_key;

    IF TG_OP = 'UPDATE' THEN
        NEW.binding_generation := OLD.binding_generation;
        IF NEW.binding_generation IS NULL THEN
            NEW.binding_generation := 1;
        END IF;

        -- A key taken off a row that keeps its name (its project was deleted)
        -- must not be replaced by a name lookup: that could select a
        -- different project of the same name.
        key_removed := OLD.project_key IS NOT NULL
            AND NEW.project_key IS NULL
            AND NEW.project_name IS NOT DISTINCT FROM OLD.project_name;

        -- An unchanged key is merely the stored value when a legacy writer
        -- rebinds by project_name. Derive the new canonical key in that case.
        IF NEW.project_name IS DISTINCT FROM OLD.project_name
           AND NEW.project_key IS NOT DISTINCT FROM OLD.project_key THEN
            supplied_key := NULL;
        END IF;
    ELSE
        NEW.binding_generation := 1;
    END IF;

    -- Classification always starts unresolved. A supplied key selects the
    -- project in any root and is accepted only with that project's name. Without
    -- a key the name is looked up in the session's root. Neither branch decides
    -- whether a caller may use the project.
    NEW.project_key := NULL;
    NEW.binding_state := 'unresolved';

    SELECT ss.repo_root, TRUE
    INTO session_repo_root, session_found
    FROM scribe_sessions AS ss
    WHERE ss.session_id = NEW.session_id;

    IF NEW.project_name IS NULL THEN
        NEW.binding_state_reason := 'project_name_absent';
    ELSIF key_removed THEN
        NEW.binding_state_reason := 'project_key_missing';
    ELSIF session_found IS NOT TRUE THEN
        NEW.binding_state_reason := 'session_missing';
    ELSIF supplied_key IS NOT NULL THEN
        SELECT COUNT(*), COUNT(*) FILTER (WHERE p.name = NEW.project_name)
        INTO match_count, name_match_count
        FROM scribe_projects AS p
        WHERE p.project_key = supplied_key;

        IF BTRIM(supplied_key) = '' THEN
            NEW.binding_state_reason := 'project_key_missing';
        ELSIF match_count > 1 THEN
            NEW.binding_state_reason := 'project_identity_ambiguous';
        ELSIF name_match_count <> 1 THEN
            NEW.binding_state_reason := 'project_key_mismatch';
        ELSE
            NEW.project_key := supplied_key;
            NEW.binding_state := 'resolved';
            NEW.binding_state_reason := NULL;
        END IF;
    ELSE
        SELECT
            COUNT(*),
            COUNT(*) FILTER (WHERE NULLIF(BTRIM(p.project_key), '') IS NOT NULL),
            MIN(p.project_key) FILTER (WHERE NULLIF(BTRIM(p.project_key), '') IS NOT NULL)
        INTO match_count, usable_key_count, usable_key
        FROM scribe_projects AS p
        WHERE p.repo_root = session_repo_root
          AND p.name = NEW.project_name;

        IF match_count = 0 THEN
            NEW.binding_state_reason := 'project_identity_zero_matches';
        ELSIF match_count > 1 THEN
            NEW.binding_state_reason := 'project_identity_ambiguous';
        ELSIF usable_key_count <> 1 THEN
            NEW.binding_state_reason := 'project_key_missing';
        ELSE
            NEW.project_key := usable_key;
            NEW.binding_state := 'resolved';
            NEW.binding_state_reason := NULL;
        END IF;
    END IF;

    IF TG_OP = 'UPDATE'
       AND OLD.binding_state IS NOT NULL
       AND (
           NEW.project_name IS DISTINCT FROM OLD.project_name
           OR NEW.project_key IS DISTINCT FROM OLD.project_key
           OR NEW.binding_state IS DISTINCT FROM OLD.binding_state
           OR NEW.binding_state_reason IS DISTINCT FROM OLD.binding_state_reason
       ) THEN
        NEW.binding_generation := OLD.binding_generation + 1;
    END IF;

    RETURN NEW;
END
$$;

DROP TRIGGER IF EXISTS session_projects_classify_binding ON session_projects;
CREATE TRIGGER session_projects_classify_binding
    BEFORE INSERT OR UPDATE ON session_projects
    FOR EACH ROW
    EXECUTE FUNCTION session_projects_classify_binding();
