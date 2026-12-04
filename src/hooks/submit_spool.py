#!/usr/bin/env python3
"""Turn spooled observations into session summaries and store them through the owner, one memory_store at a time.

Started detached by the Stop and SessionStart hooks (owner_client.spawn_submitter); safe to run by hand. One
submitter runs at a time, so the hooks add at most one call to the owner's queue: each run holds an OS byte lock on
STATE/submit.lock through one open handle for its whole life, and a run that cannot take it exits at once. Windows
drops the lock when the holder ends however it ends (crash, kill), and a live holder is never evicted, whatever its
age. The file is never deleted; its age and content mean nothing.

Hold switch: while STATE/submit.hold exists the submitter forms no batch and sends nothing; it exits at once and
quietly. The hooks keep spooling, and outbox batches stay as they are. Cutover step 11 creates the file before the
hooks are installed; it is removed after David approves the first write (Keel round 2 #7). The next run after that
submits as usual.

  1. A session's spool becomes a batch when it holds BATCH_N observations, or when its newest is IDLE_S old (the
     session went quiet). The files are MOVED into outbox/<batch>/, so each observation is in exactly one place.
  2. Each outbox batch freezes payload.json once (text and metadata) and is sent unchanged until it is answered:
     stored               -> the batch folder is deleted
     not started          -> kept as it is (owner down, busy or no token); this run stops; the next run resends
     anything else        -> moved to held/ and listed in held.log: the store may or may not have happened, so it
                             is never resent automatically (memory call rule 2026-11-18). A batch found with its
                             "sent" mark from a run that never got an answer is held the same way.
"""
import json
import os
import secrets
import shutil
import time
from collections import Counter

try:  # imported as the src.hooks package (tests, tools)
    from . import owner_client as oc
except ImportError:  # run as a script from the flat installed folder (the hook entries)
    import owner_client as oc

BATCH_N = int(os.environ.get("MEMORY_HOOK_BATCH_N", "50"))
IDLE_S = float(os.environ.get("MEMORY_HOOK_IDLE_S", "900"))
STORE_TIMEOUT_S = float(
    os.environ.get("MEMORY_HOOK_STORE_TIMEOUT", "1800")
)  # owner deadlines x its queue
MAX_TEXT = 6000


def on_hold():
    return (oc.STATE / "submit.hold").exists()


def log(name, line):
    with open(oc.STATE / name, "a", encoding="utf-8") as f:
        f.write(f"{oc.now_iso()} {line}\n")


def form_batches():
    for d in oc.dirs(oc.STATE / "spool"):
        files = oc.obs_files(d)
        while files and (
            len(files) >= BATCH_N or time.time() - files[-1].stat().st_mtime >= IDLE_S
        ):
            take, files = files[:BATCH_N], files[BATCH_N:]
            b = (
                oc.STATE
                / "outbox"
                / f"{d.name}--{time.time_ns()}-{secrets.token_hex(4)}"
            )  # same tick, new name
            b.mkdir(parents=True)
            for f in take:
                os.replace(f, b / f.name)


def freeze(b):
    p = b / "payload.json"
    if not p.exists():
        obs = [json.loads(f.read_text(encoding="utf-8")) for f in oc.obs_files(b)]
        project = obs[0].get("project") or "untagged"
        tools = Counter(o.get("tool", "") for o in obs)
        changed = sorted({o["file"] for o in obs if o.get("file") and o.get("edit")})
        lines = [
            f"Session activity summary (memory hooks): project {project}, client session "
            f"{obs[0].get('session', '')}, {obs[0]['ts'][:19]} to {obs[-1]['ts'][:19]} UTC.",
            f"{len(obs)} tool calls: "
            + ", ".join(f"{t} {n}" for t, n in tools.most_common())
            + f"; errors {sum(1 for o in obs if o.get('error'))}.",
        ]
        if changed:
            lines.append("Files changed: " + ", ".join(changed[:30]))
        lines.append("Activity:")
        lines += [
            f"[{o['ts'][11:19]}] {o.get('tool', '')}: {o.get('input', '')[:120]}"
            + (f" ERROR {o.get('result', '')[:80]}" if o.get("error") else "")
            for o in obs
        ]
        text = "\n".join(lines)[:MAX_TEXT]
        meta = {
            "project": project,
            "when": obs[0]["ts"],
            "why": "session activity summary (memory hooks)",
            "hook_batch": b.name,
            "observations": len(obs),
        }
        oc.write(
            p,
            json.dumps(
                {
                    "agent": obs[0].get("agent", "countersign"),
                    "text": text,
                    "metadata": meta,
                },
                ensure_ascii=True,
            ),
        )
    return json.loads(p.read_text(encoding="utf-8"))


def hold(b, why):
    dst = oc.STATE / "held" / b.name
    dst.parent.mkdir(parents=True, exist_ok=True)
    os.replace(b, dst)
    log("held.log", f"HELD {b.name} {why} -- not resent; review {dst}")


def send(b):
    """True to go on with the next batch, False to stop this run."""
    if (b / "sent").exists():
        hold(b, "unknown: an earlier run sent it and got no answer")
        return True
    if not (b / "payload.json").exists() and not oc.obs_files(b):
        shutil.rmtree(
            b
        )  # a run stopped between creating the folder and moving files into it
        return True
    try:
        payload = freeze(b)
    except (
        OSError,
        ValueError,
        KeyError,
        IndexError,
    ) as e:  # never sent: held for review, the queue goes on
        hold(b, f"unreadable batch, not sent ({type(e).__name__}: {str(e)[:120]})")
        return True
    oc.write(b / "sent", oc.now_iso())
    try:
        reply = oc.call(
            "memory_store",
            {"text": payload["text"], "metadata": payload["metadata"]},
            payload["agent"],
            STORE_TIMEOUT_S,
        )
    except oc.OwnerError as e:
        if e.kind in ("down", "busy", "notoken"):  # never started: keep it as it is
            (b / "sent").unlink(missing_ok=True)
            log("submit.log", f"KEPT {b.name} {e.kind}: {str(e)[:160]}")
            return False
        hold(b, f"{e.kind}: {str(e)[:160]}")
        return True
    if not reply.startswith("Stored memory: "):
        hold(b, f"unknown: unexpected reply {reply[:80]!r}")
        return True
    shutil.rmtree(b)
    log(
        "submit.log",
        f"STORED {b.name} {payload['metadata']['observations']} observations; "
        f"{reply.splitlines()[-1][:120]}",
    )
    return True


def main():
    import msvcrt  # Windows only, like spawn_submitter's flags; imported here so the package imports anywhere

    oc.STATE.mkdir(parents=True, exist_ok=True)
    fd = os.open(oc.STATE / "submit.lock", os.O_RDWR | os.O_CREAT)
    try:
        try:
            msvcrt.locking(
                fd, msvcrt.LK_NBLCK, 1
            )  # byte 0; held by this handle until unlocked or the process ends
        except OSError:
            return 0  # another submitter is running
        try:
            if on_hold():
                return 0  # first-write approval pending: nothing is formed or sent
            form_batches()
            for b in oc.dirs(oc.STATE / "outbox"):
                if on_hold() or not send(
                    b
                ):  # a hold placed during a run stops it before the next batch
                    break
        except (
            Exception
        ) as e:  # a hook helper never raises into the client; the spool stays where it is
            log("submit.log", f"ERROR {type(e).__name__}: {str(e)[:160]}")
        finally:
            try:  # closing the handle below releases it too; unlocking first frees it without delay
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
    finally:
        os.close(fd)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
