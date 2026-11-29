-- Migration 272: Indexes for claims_to_facts promotion SELECT and claim_extraction eligibility.
-- Safe to run online (CREATE INDEX CONCURRENTLY not used — use manual CONCURRENTLY in prod if tables are huge).

-- Anti-join used in promote + backlog COUNT: versioned_facts.metadata->>'source_claim_id' = ec.id::text
CREATE INDEX IF NOT EXISTS idx_versioned_facts_metadata_source_claim_id
    ON intelligence.versioned_facts ((metadata->>'source_claim_id'))
    WHERE (metadata->>'source_claim_id') IS NOT NULL;

-- claim_extraction eligible contexts: NOT EXISTS on extracted_claims.context_id
CREATE INDEX IF NOT EXISTS idx_extracted_claims_context_id
    ON intelligence.extracted_claims (context_id)
    WHERE context_id IS NOT NULL;

-- Promote candidate scan: confidence-ordered unpromoted claims
CREATE INDEX IF NOT EXISTS idx_extracted_claims_confidence_id
    ON intelligence.extracted_claims (confidence DESC, id ASC);