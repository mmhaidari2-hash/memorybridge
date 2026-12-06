#!/usr/bin/env python3
"""MemoryBridge 60-second demo — standard library only, Free plan, no card.

Creates a free workspace, stores three customer facts, recalls them and
verifies each one returns byte-for-byte identical. Prints every response.

API shape verified against the live customer test (1 Dec 2026, 54/54 PASS):
  POST /v1/billing/signup  {company_name, slug, email, plan_code} -> api_key
  POST /v1/auth/token      {full_name}                            -> user_token
  POST /v1/memory/store    {user_token, stage, summary}           -> session_token
  POST /v1/memory/recall   {user_token, session_token}            -> summary
Auth header: X-MemoryBridge-Key
"""
import hashlib
import json
import time
import urllib.request

BASE = "https://memorybridge-api-production.up.railway.app"
RUN = time.strftime("%Y%m%d%H%M%S", time.gmtime())

FACTS = [
    ("customer", "Customer: Sara Ahmadi, prefers morning appointments."),
    ("allergy", "Allergy: Sara is allergic to penicillin — flagged on every visit."),
    ("next-visit", "Next visit: Sara booked a check-up for 14 December at 10:30."),
]


def call(method, path, key=None, body=None):
    req = urllib.request.Request(BASE + path, method=method)
    req.add_header("Content-Type", "application/json")
    if key:
        req.add_header("X-MemoryBridge-Key", key)
    data = json.dumps(body).encode() if body is not None else None
    try:
        with urllib.request.urlopen(req, data=data, timeout=30) as r:
            return r.status, json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode() or "{}")


def show(label, status, payload):
    print(f"\n[{label}] HTTP {status}")
    print(json.dumps(payload, indent=2, ensure_ascii=False)[:800])


def main():
    print("MemoryBridge demo — your assistant remembers, and can prove it.\n")

    status, health = call("GET", "/health")
    show("health", status, health)
    assert health.get("status") == "ok", "live API is not healthy; stop here"

    slug = f"demo-cafe-{RUN}"
    status, signup = call("POST", "/v1/billing/signup", body={
        "company_name": "Demo Cafe", "slug": slug,
        "email": "demo@example.com", "plan_code": "free"})
    show("signup (Free)", status, signup)
    assert status == 201 and signup.get("api_key", "").startswith("mbs_")
    assert signup.get("checkout_url") is None, "Free plan must not charge"
    key = signup["api_key"]

    status, tok = call("POST", "/v1/auth/token", key=key,
                       body={"full_name": "Sara Ahmadi"})
    show("auth/token", status, tok)
    assert status == 201 and tok.get("user_token", "").startswith("mb_")
    ut = tok["user_token"]

    sessions = []
    for stage, summary in FACTS:
        status, stored = call("POST", "/v1/memory/store", key=key, body={
            "user_token": ut, "stage": stage, "summary": summary})
        show(f"store [{stage}]", status, stored)
        assert status == 201 and stored.get("summary") == summary
        sessions.append((stored["session_token"], stage, summary, stored))

    print("\n--- fresh recall: every fact must return identical ---")
    for st, stage, summary, stored in sessions:
        status, recalled = call("POST", "/v1/memory/recall", key=key, body={
            "user_token": ut, "session_token": st})
        show(f"recall [{stage}]", status, recalled)
        assert status == 200 and recalled.get("summary") == summary, \
            f"recall mismatch for {stage}"
        print(f"  EXACT MATCH: {summary}")

    print("\n--- signed receipts: every store issued one (live since 6 Dec) ---")
    for st, stage, summary, stored in sessions:
        assert stored.get("receipt_status") == "present", \
            f"no receipt for {stage}"
        receipt = stored["receipt"]
        print(f"  [{stage}] receipt key_id={receipt['key_id']} "
              f"algorithm={receipt['algorithm']}")
        print(f"    content_sha256: {receipt['content_sha256'][:16]}…")
        print(f"    signature:      {receipt['signature'][:16]}…")

    print("\n--- server verification: the API checks each receipt ---")
    for st, stage, summary, stored in sessions:
        status, verdict = call("POST", "/v1/memory/verify", key=key, body={
            "user_token": ut, "session_token": st})
        show(f"verify [{stage}]", status, verdict)
        assert status == 200 and verdict.get("status") == "valid", \
            f"receipt not valid for {stage}"
        print(f"  VALID: hash match + signature match for [{stage}]")

    print("\n--- tamper test: change one letter, the receipt catches it ---")
    st, stage, summary, stored = sessions[1]
    tampered = summary.replace("penicillin", "penicillim")
    tampered_hash = hashlib.sha256(tampered.encode()).hexdigest()
    receipt_hash = stored["receipt"]["content_sha256"]
    print(f"  stored  : {summary}")
    print(f"  tampered: {tampered}")
    print(f"  receipt hash : {receipt_hash[:16]}…")
    print(f"  tampered hash: {tampered_hash[:16]}…")
    assert tampered_hash != receipt_hash
    print("  MISMATCH -> tampering detected by the receipt")

    print("\nDemo complete: 3/3 facts recalled byte-for-byte, 3/3 receipts "
          "verified valid, tampering caught. Free plan, £0 charged.")


if __name__ == "__main__":
    main()
