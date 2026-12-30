#!/usr/bin/env python3
"""Repair tool: delete rejections that were caused by a rate limit, not by a
verdict about the account.

WHY THIS EXISTS
---------------
`storage.already_seen_usernames()` treats any row in `rejections` as
"resolved, never spend a request on it again". That is correct for a real
verdict (does_not_exist, private_account, below_confidence_threshold,
geography_not_confirmed) but catastrophic for a row written because Instagram
was throttling us: the candidate was never actually evaluated, yet it is now
permanently blacklisted.

Measured live 2026-08-11: a run of 560 candidates produced ZERO HTTP 401s in
its first 331, then 228 of the next 229 were HTTP 401 -- a step function that
never reverted, i.e. rate-limit escalation, not a per-account login wall.
Re-probing four of those usernames after an idle period returned 404, 404, 404
and one **200 EXISTS** (@lokerbandarlampungupdate, a real account). So at least
one real account had been permanently rejected on false grounds.

`src/fetcher.py` now classifies HTTP 401 on these surfaces as
`ThrottleSuspected` (retryable, trips the circuit breaker, never recorded as a
rejection), so new runs cannot reintroduce this. This tool cleans up rows
written before that fix, and stays in the repo because a future Instagram
throttle signature could land in the same trap.

USAGE
-----
    venv/bin/python3 tools/purge_throttle_rejections.py            # dry run
    venv/bin/python3 tools/purge_throttle_rejections.py --apply    # delete

Only rows matching BOTH markers are touched, so genuine auth walls that are
not 401 (e.g. a 302 redirect to /accounts/login/) are left alone.
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

PROJECT = Path(__file__).resolve().parent.parent
DB = PROJECT / "data" / "database" / "research.db"

# A rejection is a throttle artefact only if it is BOTH the auth-required
# bucket AND carries the 401 status. Deliberately narrow.
WHERE = """
    rejection_reason = 'not_verifiable_anonymously'
    AND evidence LIKE '%AuthRequiredError%'
    AND evidence LIKE '%401%'
"""


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--apply", action="store_true", help="actually delete (default: dry run)")
    ap.add_argument("--db", default=str(DB), help=f"database path (default: {DB})")
    args = ap.parse_args()

    db_path = Path(args.db)
    if not db_path.is_file():
        print(f"no database at {db_path}", file=sys.stderr)
        return 1

    conn = sqlite3.connect(db_path)
    victims = list(conn.execute(f"SELECT username, candidate_region FROM rejections WHERE {WHERE}"))
    total = conn.execute("SELECT COUNT(*) FROM rejections").fetchone()[0]

    print(f"database          : {db_path}")
    print(f"rejections total  : {total}")
    print(f"throttle artefacts: {len(victims)}  (HTTP 401 -> was never really evaluated)")
    if victims:
        print("\nsample (first 10):")
        for username, region in victims[:10]:
            print(f"  @{username:<32} candidate_region={region}")

    # Show what is deliberately NOT touched, so the narrowness is auditable.
    print("\npreserved rejection reasons (real verdicts):")
    for reason, n in conn.execute(
        f"SELECT rejection_reason, COUNT(*) FROM rejections WHERE NOT ({WHERE}) GROUP BY 1 ORDER BY 2 DESC"
    ):
        print(f"  {reason:<30} {n}")

    if not args.apply:
        print(f"\nDRY RUN -- nothing deleted. Re-run with --apply to remove {len(victims)} row(s).")
        return 0

    conn.execute(f"DELETE FROM rejections WHERE {WHERE}")
    conn.commit()
    remaining = conn.execute("SELECT COUNT(*) FROM rejections").fetchone()[0]
    print(f"\nDELETED {len(victims)} throttle artefact(s). rejections: {total} -> {remaining}")
    print("Those usernames are now UNKNOWN again and will be retried by the next discover run.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
