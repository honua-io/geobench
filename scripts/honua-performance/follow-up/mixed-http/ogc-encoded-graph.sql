-- Seed a new revision only in the disposable mixed fixture database.
-- The layer inherits its resource's primary binding. The OGC query handler then
-- uses the managed reader; the ordinary connection publisher sets an override.
DO $fixture$
DECLARE
    current_row honua.metadata_v2_current%ROWTYPE;
    snapshot honua.metadata_v2_snapshots%ROWTYPE;
    graph jsonb;
    current_slot integer;
    next_revision bigint;
    next_etag text;
    fixture_idx text;
    target constant text := 'pub-svc-publish-default-layer-4';
    stamp timestamptz := clock_timestamp();
BEGIN
    SELECT * INTO STRICT current_row FROM honua.metadata_v2_current WHERE environment = 'Production' FOR UPDATE;
    SELECT * INTO STRICT snapshot FROM honua.metadata_v2_snapshots
        WHERE environment = current_row.environment AND revision = current_row.revision;
    SELECT max(revision) + 1 INTO next_revision FROM honua.metadata_v2_snapshots WHERE environment = current_row.environment;
    graph := snapshot.document;
    IF graph->'layers' IS DISTINCT FROM graph->'publications' OR NOT EXISTS (
        SELECT 1 FROM honua.metadata_v2_resources_idx WHERE environment = current_row.environment
          AND revision = current_row.revision AND resource_id = 'res-layer-4' AND primary_storage_binding_id = 'binding-layer-4'
    ) THEN
        RAISE EXCEPTION 'Unexpected managed fixture graph';
    END IF;
    SELECT i-1 INTO STRICT current_slot FROM jsonb_array_elements(graph->'publications') WITH ORDINALITY AS p(v,i)
        WHERE v #>> '{metadata,id}' = target AND v->>'storageBindingId' = 'binding-layer-4';
    graph := graph #- ARRAY['publications',current_slot::text,'storageBindingId'];
    graph := jsonb_set(graph, '{layers}', graph->'publications');
    graph := jsonb_set(jsonb_set(graph, '{revision}', to_jsonb(next_revision)), '{generatedAt}', to_jsonb(stamp));
    next_etag := '"' || encode(sha256(convert_to(graph::text, 'UTF8')), 'hex') || '"';
    INSERT INTO honua.metadata_v2_snapshots(environment,revision,schema_version,api_version,document,etag,generated_at,created_at)
        VALUES (current_row.environment,next_revision,snapshot.schema_version,snapshot.api_version,graph,next_etag,stamp,stamp);
    FOREACH fixture_idx IN ARRAY ARRAY['metadata_v2_connections_idx','metadata_v2_resources_idx','metadata_v2_storage_bindings_idx',
                                      'metadata_v2_services_idx','metadata_v2_publications_idx'] LOOP
        EXECUTE format('INSERT INTO honua.%1$I SELECT (jsonb_populate_record(NULL::honua.%1$I,
                        to_jsonb(idx)||jsonb_build_object(''revision'', $3))).*
                        FROM honua.%1$I idx WHERE environment=$1 AND revision=$2',fixture_idx)
            USING current_row.environment,current_row.revision,next_revision;
    END LOOP;
    UPDATE honua.metadata_v2_publications_idx SET storage_binding_id=NULL WHERE environment=current_row.environment
        AND revision=next_revision AND publication_id=target AND storage_binding_id='binding-layer-4';
    IF NOT FOUND THEN RAISE EXCEPTION 'Unexpected publication index'; END IF;
    UPDATE honua.metadata_v2_current SET revision=next_revision,etag=next_etag,activated_at=stamp WHERE environment=current_row.environment;
END $fixture$;
