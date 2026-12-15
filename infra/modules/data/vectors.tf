# Policy search: one vector bucket and one shared index for all tenants.
#
# Every vector carries a filterable tenant_id, and every query filters on it.
# IAM has no condition key that limits queries by metadata, so that filter is
# the tenant guard here; it is set in one place in code, from request context.
#
# Encryption and the non-filterable key list cannot be changed after creation.

resource "aws_s3vectors_vector_bucket" "policy" {
  vector_bucket_name = "${var.name_prefix}-policy-vectors"
  force_destroy      = var.vectors_force_destroy

  encryption_configuration {
    sse_type    = "aws:kms"
    kms_key_arn = aws_kms_key.data.arn
  }
}

# Titan Text Embeddings v2 at 1024 dimensions. A different model or size needs
# a new index and a re-ingest.
#
# Metadata written by ingest: tenant_id, doc_id, section, doc_version
# (filterable) and chunk_text (returned to the model, not filterable).
resource "aws_s3vectors_index" "policy" {
  vector_bucket_name = aws_s3vectors_vector_bucket.policy.vector_bucket_name
  index_name         = "policy-chunks"
  data_type          = "float32"
  dimension          = 1024
  distance_metric    = "cosine"

  metadata_configuration {
    non_filterable_metadata_keys = ["chunk_text"]
  }
}
