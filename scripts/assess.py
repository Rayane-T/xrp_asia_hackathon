"""Sit the need committee: agents discuss each household's situation and settle its need score.

    python scripts/assess.py                 every household whose paragraph has no discussion yet
    python scripts/assess.py --all           every household again
    python scripts/assess.py --household 6   one household, and print the discussion
    python scripts/assess.py --voice scripted | model      (default: NEEDS_VOICE, see .env.example)

Each discussion is stored in the database and its hash is anchored on the ledger in one
transaction (--no-ledger skips that). The paragraphs never leave the database, except to the
model's API when the model voice is used.
"""
import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import db  # noqa: E402
from app.needs import assess  # noqa: E402


def show(household_id: int) -> None:
    row = assess.latest(household_id)
    if row is None:
        return
    for m in row["transcript"]:
        c = m["content"]
        if c["kind"] == "brief":
            print(c["text"], "\n")
        elif c["kind"] == "claim":
            print(f"[1] {m['sender']}: {c['delta']:+g}  {c['argument']}")
        elif c["kind"] == "challenge":
            print(f"[1] {m['sender']} on {c['to']}: " + ("agrees" if c["agrees"] else f"proposes {c['counter']:+g}")
                  + f"  {c['argument']}")
        elif c["kind"] == "answer":
            print(f"[2] {m['sender']}: {c['final']:+g}  {c['argument']}")
        elif c["kind"] == "verdict":
            print(f"[2] {m['sender']} on {c['to']}: {'accepts' if c['accepts'] else 'does not accept'}  {c['argument']}")
        else:
            print(f"\n{c['summary']}")
        for q in c.get("quotes", []):
            print(f'      "{q}"')
    print(f"\nvoice: {row['voice']}   discussion sha256: {row['transcript_hash']}   anchored in: {row['anchor_hash']}")
    for p in row["problems"]:
        print("PROBLEM:", p)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--all", action="store_true", help="discuss every household again")
    parser.add_argument("--household", type=int, help="one household, by its number")
    parser.add_argument("--voice", choices=["scripted", "model", "auto"])
    parser.add_argument("--no-ledger", action="store_true", help="store the discussions, anchor nothing")
    args = parser.parse_args()
    if args.voice:
        os.environ["NEEDS_VOICE"] = args.voice
    db.require()
    out = assess.run([args.household] if args.household else None,
                     only_stale=not (args.all or args.household), on_ledger=not args.no_ledger)
    print(f"{out['assessed']} households discussed, {out['skipped']} already up to date"
          + (f", anchored in {out['anchor']}" if out["anchor"] else ", nothing anchored"))
    if args.household:
        show(args.household)
    return 0


if __name__ == "__main__":
    sys.exit(main())
