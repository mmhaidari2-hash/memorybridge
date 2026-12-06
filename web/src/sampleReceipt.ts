/**
 * Sample receipt for the /verify page's "Try the sample receipt" button.
 *
 * REAL values, issued by the LIVE server on 2026-12-06 for the harmless
 * public demo memory:
 *   "MemoryBridge sample memory — this receipt is a public demo."
 * (memory_id d3118b16-6088-49d4-92fd-7936c2549300, tenant
 * sample-receipt-live-2 on memorybridge-api-production.up.railway.app;
 * verified `valid` through POST /v1/memory/public-verify the same day.)
 *
 * A sample receipt only verifies on the server that issued it (same
 * signing key + same database row). On any other server it comes back
 * `no_receipt`, and the page says so ("This sample was issued by a
 * different server…"). To re-issue a sample for another server, store a
 * sample memory on that server and copy its receipt here, then rebuild
 * (see VERIFY_PAGE.md).
 */
export const SAMPLE_RECEIPT = {
  memory_id: "d3118b16-6088-49d4-92fd-7936c2549300",
  content_sha256: "33e981e3824f401390532ffb1bbe90e6d501444204b0065b0eb8ab272960a702",
  signature: "ed75f72cf49f5d59bd29403489b0f2698b9c8c054d9203aac3faa7ffbb41e489",
  key_id: "receipt-v1",
  issued_at: "2026-12-06T17:23:19.815884Z",
  algorithm: "hmac-sha256-v1",
} as const;
