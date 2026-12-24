-- Optional: applied only when the pgvector extension is available
-- (it is in the pgvector/pgvector Docker image; native Windows installs usually lack it).
-- Without it, retrieval falls back to cosine similarity over REAL[] in Python.
CREATE EXTENSION IF NOT EXISTS vector;
ALTER TABLE runbook_chunks ADD COLUMN IF NOT EXISTS embedding_vec vector;
