# MemoryBridge — 60-second demo for small businesses

**Your AI assistant remembers every customer exactly — and can prove it.**

Most AI assistants forget. The ones that "remember" ask you to trust them.
MemoryBridge does neither: it stores each fact, returns it byte-for-byte in a
fresh session, and issues a signed receipt for every memory. The API verifies
each receipt on demand, and the receipt's hash catches any change — alter one
letter and the hash no longer matches. A no-login public verification page is
next. Proof, not promises.

## Run it (2 minutes, free, no card)

```bash
python3 demo.py
```

The script uses only the Python standard library. It creates a free
MemoryBridge workspace, stores three facts about a demo customer, recalls
them in a fresh call, and checks that every fact comes back identical.
It prints each API response so you can see exactly what happened.

## What you will see

1. **Store** — three customer facts are saved (name, allergy, next visit).
2. **Recall** — the same three facts return, byte-for-byte identical.
3. **Receipt** — each stored memory carries a signed receipt; the API
   verifies it and reports `valid`.
4. **Tamper test** — the script changes one letter in a stored fact and
   shows the receipt's hash catching the change.

## Honest status

- The live API is healthy today (checked 6 Dec 2026, `/health` → `ok`).
- Paid plans stay closed until the billing key check passes; this demo is
  Free-plan only and charges nothing.
- Evidence behind the claims: `docs/EVIDENCE.md` in this repo (PR #34),
  54/54 customer-journey steps passed on the live service, 471 tests green
  on the provable-memory build (PR #35).

## Pricing (when paid selling opens)

Free $0 · Starter $49/mo · Growth $199/mo

## Built by

DODOMBA LTD (England & Wales, no. 17617854) — https://dodomba.co.uk
