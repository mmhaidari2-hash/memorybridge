/**
 * Sample receipt for the /verify page's "Try the sample receipt" button.
 *
 * REAL values, issued by the local probe server on 2026-12-05 for the
 * harmless public demo memory:
 *   "MemoryBridge sample memory — this receipt is a public demo."
 * (memory_id 3d30a4eb-97fe-4d44-85fc-487e420e0bb8, probe DB
 * mb_pubverify_live on this VM, probe signing key held in env only.)
 *
 * A sample receipt only verifies on the server that issued it (same
 * signing key + same database row). On any other server — including a
 * fresh deploy — it comes back `no_receipt`, and the page says so
 * ("This sample was issued by a different server…"). To re-issue a
 * sample for another server, store a sample memory on that server and
 * copy its receipt here, then rebuild (see VERIFY_PAGE.md).
 */
export const SAMPLE_RECEIPT = {
  memory_id: "3d30a4eb-97fe-4d44-85fc-487e420e0bb8",
  content_sha256: "33e981e3824f401390532ffb1bbe90e6d501444204b0065b0eb8ab272960a702",
  signature: "9b763c1ec6fd523e0752e8861047cfa848e601945397bd34929b6ab479a3f7bc",
  key_id: "receipt-v1",
  issued_at: "2026-12-05T07:10:19.564749Z",
  algorithm: "hmac-sha256-v1",
} as const;
