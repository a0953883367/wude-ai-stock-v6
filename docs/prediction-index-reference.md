# Prediction index: forward-outcome ledger reference

The prediction index is limited to 300,000 UTF-8 bytes. Its separately published
`reports/forward_outcome_ledger.json` retains the complete ledger. The
`forward_outcome_ledger` index member may contain either the legacy inline
ledger or an external reference whose `format` is `external_json_v1`.

For the external format, resolve the exact relative path
`forward_outcome_ledger.json` within the same reports snapshot. The descriptor
`bytes` is the length of the actual UTF-8 file and `sha256` is the SHA-256 digest
of its raw bytes; verify both before parsing. The parsed ledger's `updated_at`
must match the descriptor and the prediction index. Treat a missing file,
mismatched digest, length or batch as unavailable; do not infer completed
outcomes or silently substitute another batch. A descriptor explicitly carries
`complete_payload_inline: false`.

Existing readers that only consume other index fields or independently consume
the standalone ledger retain those fields and the complete standalone file.
Consumers previously reading ledger records directly from inside the index
must add the format check above; do not interpret the descriptor as records.
No market data, rankings, predictions, order permissions, or size ceiling is
changed by this storage contract.
