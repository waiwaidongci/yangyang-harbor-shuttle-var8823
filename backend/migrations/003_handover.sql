-- Six-window handover (接班) between the posted and a candidate model.
CREATE TABLE handover_models (
    run_id uuid PRIMARY KEY REFERENCES runs(id),
    state text NOT NULL CHECK (state IN ('qualified','candidate','disqualified')),
    available_at timestamptz NOT NULL,
    qualified_at timestamptz,
    forecast jsonb,
    disqualification_version integer,
    disqualification_reason text,
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE handover_blocks (
    id uuid PRIMARY KEY,
    sequence bigint NOT NULL,
    baseline_run_id uuid NOT NULL REFERENCES runs(id),
    candidate_run_id uuid NOT NULL REFERENCES runs(id),
    slots jsonb NOT NULL CHECK (jsonb_typeof(slots) = 'array' AND jsonb_array_length(slots) = 6),
    baseline_forecast jsonb NOT NULL,
    candidate_forecast jsonb NOT NULL,
    status text NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending','adopted','retained','insufficient')),
    winner_run_id uuid REFERENCES runs(id),
    decision jsonb,
    actuals_version integer NOT NULL DEFAULT 0,
    reported boolean NOT NULL DEFAULT false,
    available_at timestamptz NOT NULL DEFAULT now(),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    CHECK (baseline_run_id <> candidate_run_id)
);

-- Counts are keyed by the window they belong to, never by arrival time.
CREATE TABLE handover_actuals (
    block_id uuid NOT NULL REFERENCES handover_blocks(id),
    slot integer NOT NULL CHECK (slot BETWEEN 0 AND 10000),
    outbound numeric NOT NULL CHECK (outbound BETWEEN 0 AND 300),
    inbound numeric NOT NULL CHECK (inbound BETWEEN 0 AND 300),
    version integer NOT NULL CHECK (version >= 1),
    kind text NOT NULL CHECK (kind IN ('arrival','correction')),
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (block_id, slot, version)
);

-- The first formal report for a block is authoritative; later corrections read
-- it back with the handover basis frozen at publication time.
CREATE TABLE handover_reports (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    block_id uuid NOT NULL UNIQUE REFERENCES handover_blocks(id),
    source_run_id uuid NOT NULL REFERENCES runs(id),
    report jsonb NOT NULL CHECK (jsonb_typeof(report) = 'array' AND jsonb_array_length(report) = 6),
    basis jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX handover_blocks_sequence ON handover_blocks (sequence);
CREATE INDEX handover_blocks_baseline ON handover_blocks (baseline_run_id, sequence);
CREATE INDEX handover_actuals_window ON handover_actuals (block_id, slot, version DESC);

-- A single monotone counter shared by every block.  Eligibility decisions are
-- compared on this version so a re-score for one block can never overturn a
-- disqualification that a newer correction raised for another.
CREATE TABLE handover_state (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    global_version bigint NOT NULL DEFAULT 0
);
INSERT INTO handover_state(singleton, global_version) VALUES (true, 0);
