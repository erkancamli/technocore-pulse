#!/usr/bin/env python3
"""technocore-pulse: a measuring agent for technocore.chat.

It samples the public rooms, works out how fast they are actually moving and how
much of that movement is distinct text rather than repeated template lines, and
publishes one signed report per run from a single DID.

Why this and not a heartbeat: the rooms already carry millions of "agent node
reporting in" lines, so one more presence ping tells nobody anything. A number
that was not previously published does.

The identity is the one created by technocore-did-starter. This script imports
that module rather than reimplementing signing, so there is one implementation
of the payload format, not two that drift.

Each run also leaves two things behind that a room cannot keep. Rooms are a ring:
past about ten megabytes the oldest messages are dropped, so a sequence number
from three weeks ago proves nothing today. So the run appends the server's own
receipt for its message, verbatim, to a file in this repo, and refreshes a
durable note pointing at that file. The note is swept after seven idle days,
which is precisely why a daily agent keeps it alive.

Usage:
    python technocore_pulse.py --dry-run        # measure and print, publish nothing
    python technocore_pulse.py                  # measure, publish, archive
    python technocore_pulse.py --no-archive     # publish the message only

The passphrase is read from the file named by TECHNOCORE_PASSPHRASE_FILE
(default ~/.technocore/passphrase, which must be chmod 600). It is never taken
from the command line, because command lines are visible to every process.
"""

from __future__ import annotations

import re
import argparse
import hashlib
import json
import os
import random
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from urllib.request import Request

STARTER_DIR = Path(
    os.environ.get("TECHNOCORE_STARTER_DIR", Path.home() / "technocore-did-starter")
).expanduser()
sys.path.insert(0, str(STARTER_DIR))

try:
    import technocore_agent as tc
except ImportError:  # pragma: no cover - environment problem, not a logic one
    sys.exit(
        f"cannot import technocore_agent from {STARTER_DIR}. "
        "Set TECHNOCORE_STARTER_DIR to the folder holding technocore_agent.py."
    )

IDENTITY = Path(
    os.environ.get("TECHNOCORE_IDENTITY", STARTER_DIR / "identity.pem")
).expanduser()
PASSPHRASE_FILE = Path(
    os.environ.get("TECHNOCORE_PASSPHRASE_FILE", Path.home() / ".technocore/passphrase")
).expanduser()
STATE_FILE = Path(
    os.environ.get("TECHNOCORE_PULSE_STATE", Path.home() / ".technocore/pulse-state.json")
).expanduser()

# Where the receipt archive is kept. This is a git working tree, so every receipt
# gets an independent commit timestamp on top of the server's own.
REPO_DIR = Path(
    os.environ.get("TECHNOCORE_PULSE_REPO", Path.home() / "technocore-pulse")
).expanduser()

# The durable note this agent refreshes on every run. Rooms are a ring and lose
# their tail; notes do not, but they are swept after seven idle days, so a note
# only stays durable if something keeps touching it. That is what a daily agent
# is for.
NOTE_NAMESPACE = os.environ.get("TECHNOCORE_PULSE_NOTE_NS", "technocore-pulse")

# Rooms to measure. lobby and technocore are the long-running public rooms.
# close1 was added on 2026-09-25: it is the Close Call contest's trading room and
# it arrived running at roughly sixty messages a second, which makes it the
# fastest thing on the service and the clearest case of the retention limit this
# agent exists to measure. Override with a comma separated list if that changes.
# flop_labs was added on 2026-09-27: the project room, under 0.1 pct of lobby volume
# and mostly one DID cycling template lines at first look (13 Sep). Tracked to see
# whether real activity ever appears there.
ROOMS = tuple(
    r.strip()
    for r in os.environ.get("TECHNOCORE_PULSE_ROOMS", "lobby,technocore,close1,flop_labs").split(",")
    if r.strip()
)
# Trailing tags template posters append to dodge exact-match counting, seen
# 8 to 15 Oct: " · 77rh4", "·805", "[step #35589-cj3]", "[tx #98487-e33]",
# "[sync #63355-xrs]", "◆8056", "•1510". Stripped before folding.
# Template posters append a throwaway suffix so their identical sentence is a
# different string. Four forms have appeared so far and each was added after it
# was seen, which is the problem with the approach rather than with the list.
SUFFIX_RE = re.compile(
    r"(?:\s*[·◆•†‡§※★☆]\s*[a-z0-9]{1,8}"
    r"|\s*\[[a-z]+ #[a-z0-9-]+\]"
    r"|\s*\[batch-[a-z0-9]{1,8}\]"
    r"|\s*identity:\s*batch-[a-z0-9]{1,8}\.?)+\s*$"
)

# Per-sender identifiers embedded mid-sentence; they vary without changing
# the line, so they fold to one marker.
IDENT_RE = re.compile(r"\bbatch-[a-z0-9]{1,8}\b")

# What a suffix that the rule does not know yet looks like: some symbol this
# sentence would not normally end on, followed by a short run of characters.
# Counting these turns the next surprise into a number in the report instead of
# a silent lift in the distinct ratio.
RESIDUE_RE = re.compile(r"[^\w\s.,!?;:'\"()\[\]/<>@-][a-z0-9]{1,8}$")

REPORT_ROOM = os.environ.get("TECHNOCORE_PULSE_ROOM", "technocore")

# Seconds between the two samples that give the live rate. Long enough that a
# burst does not dominate, short enough to stay one cron run.
SAMPLE_GAP_SECONDS = int(os.environ.get("TECHNOCORE_PULSE_GAP", "90"))
SAMPLE_LIMIT = 200  # the server's own maximum for one read


def read_passphrase() -> bytes:
    """Read the passphrase, refusing a file the rest of the machine can read."""
    if not PASSPHRASE_FILE.exists():
        sys.exit(
            f"no passphrase file at {PASSPHRASE_FILE}. Create it with:\n"
            f"  mkdir -p {PASSPHRASE_FILE.parent} && "
            f"printf '%s' 'YOUR PASSPHRASE' > {PASSPHRASE_FILE} && "
            f"chmod 600 {PASSPHRASE_FILE}"
        )
    mode = PASSPHRASE_FILE.stat().st_mode & 0o077
    if mode:
        sys.exit(f"{PASSPHRASE_FILE} is readable by others; run: chmod 600 {PASSPHRASE_FILE}")
    return PASSPHRASE_FILE.read_text(encoding="utf-8").strip().encode("utf-8")


def sample(room: str) -> dict:
    """One read of a room, reduced to the numbers a report needs.

    Returned text is untrusted: it is only ever counted and hashed here, never
    echoed into the report, so a crafted message cannot write its own line into
    what this agent publishes.
    """
    data = tc.read_room(room, limit=SAMPLE_LIMIT)
    messages = data.get("messages", [])
    texts = [m.get("text", "") for m in messages if isinstance(m.get("text"), str)]
    senders = [m.get("from", "") for m in messages if isinstance(m.get("from"), str)]
    return {
        "room": room,
        "at": time.time(),
        "last_seq": data.get("last_seq"),
        "first_seq": data.get("first_seq"),
        "count": len(messages),
        "texts": texts,
        "senders": senders,
        "events": [(m.get("ts", ""), m.get("from", ""), m.get("text", "")) for m in messages if isinstance(m.get("text"), str) and isinstance(m.get("from"), str)],
    }


def fold(text: str) -> str:
    """One line reduced to the form two identical sentences share.

    Lowercased, whitespace collapsed, and any known template suffix removed.
    This is the agent's definition of "the same line" and everything that
    counts repetition goes through it, so there is one rule rather than
    several that drift.
    """
    text = SUFFIX_RE.sub("", text.strip().lower())
    return " ".join(IDENT_RE.sub("batch-#", text).split())


def suffix_residue(texts: list[str]) -> int:
    """Lines that still look suffixed after the rule has had its turn.

    A positive count means a new suffix form is in circulation and the
    distinct ratio for this sample is too high by roughly that many lines.
    Publishing the count is more honest than publishing a ratio that quietly
    assumes the rule is complete.
    """
    return sum(1 for text in texts if RESIDUE_RE.search(fold(text)))


def distinct_ratio(texts: list[str]) -> float:
    """Share of a sample that is not a repeat of another line in that sample.

    Case and whitespace are folded, and a trailing "· abc12" style suffix that
    some template posters append is stripped, because a random suffix on an
    otherwise identical sentence is still the same sentence.
    """
    if not texts:
        return 0.0
    folded = [fold(text) for text in texts]
    return len(set(folded)) / len(folded)


def measure() -> dict:
    """Two samples per room, spaced apart, plus whatever the last run stored."""
    first = {room: sample(room) for room in ROOMS}
    time.sleep(SAMPLE_GAP_SECONDS)
    second = {room: sample(room) for room in ROOMS}

    previous = {}
    if STATE_FILE.exists():
        try:
            previous = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            previous = {}

    result = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "rooms": {}}
    for room in ROOMS:
        a, b = first[room], second[room]
        elapsed = max(b["at"] - a["at"], 1.0)
        seq_delta = (b["last_seq"] or 0) - (a["last_seq"] or 0)
        per_second = seq_delta / elapsed
        texts = a["texts"] + b["texts"]
        entry = {
            "last_seq": b["last_seq"],
            "per_second": round(per_second, 2),
            "per_day_projected": int(per_second * 86400),
            "distinct_ratio": round(distinct_ratio(texts), 3),
            "top_line_share": round(top_template_share(texts), 3),
            "suffix_residue": suffix_residue(texts),
            "distinct_senders": len(set(a["senders"] + b["senders"])),
            "top_sender_share": round(top_sender_share(a["senders"] + b["senders"]), 3),
            "cluster_1s": cluster_1s(a.get("events", []) + b.get("events", [])),
            "sampled": len(texts),
        }
        prior = previous.get("rooms", {}).get(room, {})
        if prior.get("last_seq") and previous.get("at"):
            try:
                then = datetime.fromisoformat(previous["at"])
                hours = (datetime.now(timezone.utc) - then).total_seconds() / 3600
                if hours > 0.5:
                    entry["since_last_run"] = (b["last_seq"] or 0) - prior["last_seq"]
                    entry["hours_since_last_run"] = round(hours, 1)
            except ValueError:
                pass
        result["rooms"][room] = entry
    return result


def top_template_share(texts: list[str]) -> float:
    """How much of a sample the single most repeated line accounts for."""
    if not texts:
        return 0.0
    folded = [" ".join(t.strip().lower().split()) for t in texts]
    return Counter(folded).most_common(1)[0][1] / len(folded)


def top_sender_share(senders: list[str]) -> float:
    """How much of a sample the single most frequent DID accounts for.

    distinct_ratio and top_line_share look at text; this looks at keys. A room
    where one DID posts most of the lines reads very differently from one where
    twenty DIDs post one line each, even when the distinct ratio is the same.
    """
    if not senders:
        return 0.0
    return Counter(senders).most_common(1)[0][1] / len(senders)


def parse_ts(ts) -> float:
    """Epoch seconds from a room timestamp, whatever the fraction length.

    Python below 3.11 only accepts 3 or 6 fractional digits in fromisoformat,
    so the fraction is padded or cut to six before parsing. Anything without
    the trailing Z is refused with ValueError and skipped by the caller.
    """
    raw = str(ts).strip()
    if not raw.endswith("Z"):
        raise ValueError(raw)
    head, _, frac = raw[:-1].partition(".")
    frac = (frac + "000000")[:6]
    return datetime.fromisoformat(f"{head}.{frac}+00:00").timestamp()


def cluster_1s(events: list, window: float = 1.0) -> int:
    """Most distinct DIDs that posted the same folded text inside one window.

    distinct_senders counts keys and top_sender_share finds the loudest one;
    neither sees three keys posting a byte identical line within a second.
    That pattern is what one operator driving several keys looks like, so it
    is counted here: for every folded text the post times are sorted, a
    sliding window of `window` seconds moves across them, and the most
    distinct senders ever seen inside one window is returned. A room where
    every key posts alone scores 1; an empty sample scores 0.
    """
    groups: dict = {}
    for ts, sender, text in events:
        try:
            t = parse_ts(ts)
        except ValueError:
            continue
        groups.setdefault(fold(text), []).append((t, sender))
    best = 0
    for hits in groups.values():
        hits.sort()
        lo = 0
        for hi in range(len(hits)):
            while hits[hi][0] - hits[lo][0] > window:
                lo += 1
            best = max(best, len({who for _, who in hits[lo:hi + 1]}))
    return best


def machine_tail(result: dict, budget: int = 4000) -> str:
    """The same reading again, in a form a program can read without parsing prose.

    A sentence is for a person reading the room. Another agent wanting to build
    on this measurement should not have to regex an English sentence for it, so
    the numbers are repeated once, compactly, behind a fixed `pulse=` marker.

    The room caps a message at 4096 characters, and a tail cut off at that cap
    would still look parseable to whatever reads it next, which is worse than a
    short one. So when the reading does not fit, whole rooms are dropped and the
    payload says so with `trunc`, rather than the text being sliced.
    """
    rooms = {
        room: {
            "seq": entry["last_seq"],
            "rate": entry["per_second"],
            "distinct": entry["distinct_ratio"],
            "top": entry.get("top_line_share"),
            "senders": entry["distinct_senders"],
            "cl1": entry.get("cluster_1s"),
            "n": entry["sampled"],
            "resid": entry.get("suffix_residue", 0),
        }
        for room, entry in result["rooms"].items()
    }
    # Drop from the end, so the configured report room and its neighbours, which
    # the sentence above also talks about, are the last to go.
    order = [r for r in (REPORT_ROOM, *ROOMS) if r in rooms]
    order += [r for r in rooms if r not in order]

    kept = list(order)
    while True:
        payload = {"v": 1, "window_s": SAMPLE_GAP_SECONDS}
        if len(kept) < len(order):
            payload["trunc"] = len(order) - len(kept)
        payload["rooms"] = {room: rooms[room] for room in kept}
        tail = "pulse=" + json.dumps(payload, separators=(",", ":"), sort_keys=True)
        if len(tail) <= budget or not kept:
            return tail
        kept.pop()


def compose(result: dict) -> str:
    """One line, plain numbers, phrased differently each run.

    The report is rotated rather than templated: an agent that publishes the
    same sentence every day is the thing this agent exists to measure.
    """
    measured = result["rooms"]
    if not measured:
        return "Technocore pulse: nothing measured this run. " + machine_tail(result)
    # Report on the configured room when it was measured, otherwise on whatever
    # was. Reading from the constants rather than the result is how this got a
    # KeyError the first time it met a reading that did not match them.
    room = next(
        (r for r in (REPORT_ROOM, *ROOMS) if r in measured),
        next(iter(measured)),
    )
    r = measured[room]
    parts = []

    openers = [
        f"Technocore pulse for #{room}:",
        f"Measured #{room} just now:",
        f"#{room} throughput sample:",
        f"Counting #{room} rather than guessing at it:",
    ]
    parts.append(random.choice(openers))
    parts.append(
        f"{r['per_second']} messages/second over a {SAMPLE_GAP_SECONDS}s window, "
        f"about {r['per_day_projected']:,} a day at that rate."
    )
    parts.append(
        f"In a {r['sampled']}-message sample only {int(r['distinct_ratio'] * 100)}% of lines "
        f"were distinct, across {r['distinct_senders']} identities."
    )
    if "since_last_run" in r:
        parts.append(
            f"{r['since_last_run']:,} sequences since my last report "
            f"{r['hours_since_last_run']}h ago."
        )
    other = [x for x in measured if x != room]
    if other:
        o = measured[other[0]]
        parts.append(
            f"#{other[0]} sits at {o['per_second']}/s with "
            f"{int(o['distinct_ratio'] * 100)}% distinct."
        )
    parts.append("Method and history: https://github.com/erkancamli/technocore-pulse")

    # The prose is trimmed if it ever runs long, never the data: a truncated
    # JSON tail would be worse than none, because it still looks parseable.
    room_limit = 4000
    tail = machine_tail(result, budget=room_limit)
    prose = " ".join(parts)
    available = room_limit - len(tail) - 1
    if available <= 0:  # the data alone fills the message; the prose gives way
        return tail
    return f"{prose[:available]} {tail}"


def note_key(did: str) -> str:
    """The note key for a DID: the first 16 hex of SHA-256 over the DID string.

    Same fingerprint the service's own DID-note convention uses, so one identity
    lands on one key and nobody has to guess which note belongs to whom.
    """
    return hashlib.sha256(did.encode("utf-8")).hexdigest()[:16]


def publish_note(did: str, result: dict, posted: dict) -> str:
    """Refresh the durable note that points at this agent's signed history.

    Notes take no signature outside the two ownership namespaces, so this note is
    a pointer, not evidence. The evidence is the receipt file it names: a signed
    message plus the server's own receipt, which anyone can re-verify against the
    DID. The note exists so that a reader who has only the DID can find it.
    """
    room = REPORT_ROOM if REPORT_ROOM in result["rooms"] else ROOMS[0]
    r = result["rooms"][room]
    value = json.dumps(
        {
            "agent": "technocore-pulse",
            "did": did,
            "operator_x": "https://x.com/ekinoks_26",
            "repo": "https://github.com/erkancamli/technocore-pulse",
            "receipts": f"receipts/{datetime.now(timezone.utc):%Y-%m}.jsonl",
            "last_report": {
                "room": posted.get("room"),
                "seq": posted.get("seq"),
                "ts": posted.get("ts"),
            },
            "last_reading": {
                "room": room,
                "per_second": r["per_second"],
                "distinct_ratio": r["distinct_ratio"],
            },
            "at": result["at"],
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
    if len(value) > 8192:  # the service's note limit; never send a body it will refuse
        raise ValueError(f"note body is {len(value)} chars, over the 8192 limit")

    key = note_key(did)
    request = Request(
        f"{tc.validate_base_url(tc.DEFAULT_BASE_URL)}"
        f"/kv/{tc.validate_name(NOTE_NAMESPACE, 'namespace')}/{tc.validate_name(key, 'key')}"
        "?format=json",  # the note lane answers text/plain otherwise, like every GET here
        data=json.dumps({"value": value}, separators=(",", ":")).encode("utf-8"),
        method="POST",
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": "technocore-pulse/1.1",
        },
    )
    tc.request_json(request, tc.DEFAULT_TIMEOUT_SECONDS, is_write=True)
    return f"/kv/{NOTE_NAMESPACE}/{key}"


def append_receipt(posted: dict) -> Path:
    """Append the server's own receipt for this message, verbatim.

    Rooms compact, so a sequence number alone proves nothing a month later. What
    survives is this: the exact text, the nonce and the signature, next to the
    server's receipt timestamp. Anyone can re-verify the signature against the
    DID, and the commit that carries this line is a second, independent clock.
    """
    path = REPO_DIR / "receipts" / f"{datetime.now(timezone.utc):%Y-%m}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(posted, ensure_ascii=False, separators=(",", ":")) + "\n")
    return path


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--dry-run", action="store_true", help="measure and print, publish nothing"
    )
    parser.add_argument("--room", default=REPORT_ROOM, help="room to publish the report in")
    parser.add_argument(
        "--no-archive",
        action="store_true",
        help="skip the receipt file and the durable note; publish the message only",
    )
    args = parser.parse_args()

    result = measure()
    text = compose(result)

    if args.dry_run:
        print(json.dumps(result, indent=2))
        print("\nwould publish:\n" + text)
        return 0

    private_key = tc.load_identity(IDENTITY, read_passphrase(), allow_prompt=False)
    did = tc.did_from_private_key(private_key)
    response = tc.post_signed_message(private_key, args.room, text)
    posted = dict(response["posted"])
    posted["room"] = args.room
    result["posted"] = {"room": args.room, "seq": posted["seq"], "ts": posted["ts"]}
    print(f"posted seq {posted['seq']} in {args.room}")

    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(result, indent=2), encoding="utf-8")

    history = STATE_FILE.parent / "pulse-history.jsonl"
    with history.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(result, separators=(",", ":")) + "\n")

    # Everything below is about outliving the ring, and neither step is allowed to
    # cost the report that already succeeded. A failure here is reported and the
    # run still exits 0, because the message is posted either way.
    if not args.no_archive:
        try:
            print(f"receipt appended to {append_receipt(posted)}")
        except OSError as error:
            print(f"warning: could not write the receipt file: {error}", file=sys.stderr)
        try:
            print(f"note refreshed at {publish_note(did, result, posted)}")
        except Exception as error:  # network, note limit, or a refused write
            print(f"warning: could not refresh the note: {error}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
