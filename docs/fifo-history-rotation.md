# FIFO audit history rotation

All three live FIFO channels rotate finalized records before scans when the pretty-printed UTF-8 state reaches 500,000 bytes. Keep the last 500 source IDs, at least 48 hours of receipts, pinned historical guards, unresolved claims/outcomes and non-final Daangn publications. The Telegram cursor never moves backwards. An archived-through guard rejects accidental pending replay.

Archives are immutable, channel-specific JSON chunks in `state/fifo_archive/<state stem>/`. Regular chunks use a SHA-256 content address; the initial atomic migration uses its parent commit ID. An archive is written and read back before the live queue is compacted with its existing compare-and-swap guard. No external posts are touched. A crash may leave an unreferenced archive chunk but cannot remove unconfirmed records. Manual historical lookups must include the archive directory, not just the hot state. No automatic retention deletion is performed.

The existing 60-minute source freshness rule, discount gate and one-submit safeguards remain unchanged. If an unusually large pending queue or unresolved records exhaust the cap despite rotation, fail closed rather than discard live work.
