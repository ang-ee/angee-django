-- Run with psql -v ON_ERROR_STOP=1 after provision, before any consumer starts.
-- Resolve the namespace once. Do not let search_path fall through to another host.
SELECT current_schema() AS host
\gset
SELECT to_regclass(format('%I.workflows_stepwatch', current_schema())) IS NOT NULL
       AND EXISTS (SELECT FROM :"host".django_content_type WHERE app_label = 'agents' AND model = 'agentturn') AS bridge
\gset

WITH target AS (
    SELECT to_regclass(format('%I.agents_agentturn', current_schema())) AS rel
), checks AS (
    SELECT contype, convalidated, pg_get_constraintdef(oid) AS definition
    FROM pg_constraint, target
    WHERE conrelid = rel AND conname = 'agents_turn_claim_columns'
), indexes AS (
    SELECT i.indexrelid::regclass AS idx, c.relname AS name, i.indisunique, i.indisvalid,
           i.indisready, i.indislive, i.indpred IS NOT NULL AS partial,
           i.indnkeyatts = 1 AND i.indnatts = 1 AND i.indexprs IS NULL AS single_key,
           a.attname AS key, pg_get_expr(i.indpred, i.indrelid) AS predicate
    FROM pg_index i
    JOIN target ON i.indrelid = target.rel
    JOIN pg_class c ON c.oid = i.indexrelid
    LEFT JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = i.indkey[0]
), expected(name, key, is_unique, predicate) AS (
    VALUES
        ('uniq_agents_turn_active_session', 'session_id', true,
         $$((status)::text = ANY ((ARRAY['running'::character varying, 'awaiting_approval'::character varying, 'stopping'::character varying])::text[]))$$),
        ('agents_turn_claimed', 'id', false,
         $$((status)::text = ANY ((ARRAY['running'::character varying, 'stopping'::character varying])::text[]))$$),
        ('agents_turn_pending', 'id', false, $$((status)::text = 'pending'::text)$$)
), compared AS (
    SELECT e.is_unique, e.name, i.predicate,
           (i.indisunique = e.is_unique AND i.indisvalid AND i.indisready AND i.indislive
            AND i.single_key AND i.key = e.key AND i.predicate = e.predicate) IS TRUE AS matches
    FROM expected e LEFT JOIN indexes i ON i.name = e.name
), heads AS (
    SELECT t.dispatched_at, t.dispatch_expires
    FROM :"host".agents_agentturn t
    JOIN :"host".agents_agentsession s ON s.id = t.session_id
    WHERE s.status <> 'closed' AND t.status = 'pending'
      AND NOT EXISTS (SELECT FROM :"host".agents_agentturn a
                      WHERE a.session_id = t.session_id AND a.status IN ('running', 'awaiting_approval', 'stopping'))
      AND NOT EXISTS (SELECT FROM :"host".agents_agentturn p
                      WHERE p.session_id = t.session_id AND p.status = 'pending' AND p.index < t.index)
)
SELECT 'claimed_rows' AS "check", count(*) = 0 AS ok, count(*)::text AS detail
FROM :"host".agents_agentturn WHERE status IN ('running', 'stopping')
UNION ALL
SELECT 'running_sessions', count(*) = 0, count(*)::text
FROM :"host".agents_agentsession s
WHERE s.status = 'running' AND NOT EXISTS (
    SELECT FROM :"host".agents_agentturn t
    WHERE t.session_id = s.id AND t.status IN ('running', 'awaiting_approval', 'stopping')
)
UNION ALL
SELECT 'claim_check', count(*) = 1 AND bool_and(contype = 'c' AND convalidated AND definition =
        $$CHECK (((NOT ((status)::text = ANY ((ARRAY['running'::character varying, 'stopping'::character varying])::text[]))) OR ((attempt >= 1) AND (claim_token IS NOT NULL) AND (deadline_at IS NOT NULL) AND (started_at IS NOT NULL))))$$),
       coalesce(max(definition), 'missing')
FROM checks
UNION ALL
SELECT 'active_unique', bool_and(matches) AND (SELECT count(*) = 1 FROM indexes WHERE partial AND indisunique),
       coalesce(max(predicate), 'missing')
FROM compared WHERE is_unique
UNION ALL
SELECT 'sweep_indexes', count(*) = 2 AND bool_and(matches),
       string_agg(name || ' ' || coalesce(predicate, 'missing'), ', ' ORDER BY name)
FROM compared WHERE NOT is_unique
UNION ALL
SELECT 'no_invalid_indexes', count(*) = 0, coalesce(string_agg(idx::text, ', ' ORDER BY idx::text), 'none')
FROM indexes WHERE NOT indisvalid
UNION ALL
SELECT 'columns', count(*) = 4 AND bool_and(atttypid = 'timestamp with time zone'::regtype AND NOT attnotnull),
       string_agg(attname, ', ' ORDER BY attname)
FROM pg_attribute, target
WHERE attrelid = rel AND NOT attisdropped
  AND attname IN ('started_at', 'deadline_at', 'dispatched_at', 'dispatch_expires')
UNION ALL
SELECT 'backlog', true, format('ordinary unstamped=%s, ordinary aged=%s, governed=%s',
    count(*) FILTER (WHERE dispatch_expires IS NULL AND dispatched_at IS NULL),
    count(*) FILTER (WHERE dispatch_expires IS NULL AND dispatched_at <= statement_timestamp() - interval '60 seconds'),
    count(*) FILTER (WHERE dispatch_expires IS NOT NULL))
FROM heads;

-- psql skips this statement entirely where the bridge tables do not exist.
\if :bridge
WITH turn_type AS (
    SELECT id FROM :"host".django_content_type WHERE app_label = 'agents' AND model = 'agentturn'
)
SELECT 'watches' AS "check", count(*) = 0 AS ok, count(*)::text AS detail
FROM :"host".workflows_stepwatch w
JOIN turn_type ON turn_type.id = w.content_type_id
JOIN :"host".workflows_steprun r ON r.id = w.step_run_id
JOIN :"host".agents_agentturn t ON t.id = w.object_id
WHERE NOT w.pending AND r.status = 'waiting' AND r.waiting_kind = 'record'
  AND t.status IN ('completed', 'failed', 'canceled')
UNION ALL
SELECT 'governed_legacy', count(*) = 0, count(*)::text
FROM :"host".workflows_steprecord r
JOIN turn_type ON turn_type.id = r.content_type_id
JOIN :"host".agents_agentturn t ON t.id = r.object_id
WHERE r.operation = 'created' AND t.status = 'pending' AND t.dispatch_expires IS NULL;
\else
SELECT * FROM (VALUES ('watches', true, 'n/a'), ('governed_legacy', true, 'n/a')) AS skipped("check", ok, detail);
\endif
