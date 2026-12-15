"""Local Journal.xlsx → Google Notebook sync (Bridge A).

Usage:
  python -m src.journal.notebook_cli sync --days 10 --dry-run
  python -m src.journal.notebook_cli sync --days 10 --apply
  python -m src.journal.notebook_cli watch
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import logging
import os
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv

from src.journal.notebook_sync import (
    NotebookSyncRequest,
    NotebookSyncResult,
    resolve_journal_path,
    sync_journal_to_notebook,
    window_bounds,
)

logger = logging.getLogger(__name__)

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_VPS_HOST = "LightRAG_Naive"
REMOTE_JOB = "/opt/freelance-responder/data/notebook_sync_request.json"
REMOTE_JOB_DONE = "/opt/freelance-responder/data/notebook_sync_request.done.json"
REMOTE_JOURNAL = "/opt/freelance-responder/data/response_journal.xlsx"
LOCAL_JOB_DIR = REPO_ROOT / "data" / "notebook_jobs"


def _load_env() -> None:
    load_dotenv(REPO_ROOT / ".env", override=False)


def _vps_host() -> str:
    return (os.environ.get("FREELANCE_VPS_HOST") or DEFAULT_VPS_HOST).strip()


def _remote_job_path() -> str:
    """Remote job file (NOTEBOOK_REMOTE_JOB override is used by tests/probes)."""
    return (os.environ.get("NOTEBOOK_REMOTE_JOB") or REMOTE_JOB).strip()


def _remote_job_done_path() -> str:
    job = _remote_job_path()
    return REMOTE_JOB_DONE if job == REMOTE_JOB else job + ".done"


def _ssh_common_opts() -> list[str]:
    """Keepalive-friendly non-interactive ssh options.

    NOTE: ControlMaster/ControlPersist is NOT usable here: OpenSSH for Windows
    9.5p2 fails with "getsockname failed: Not a socket" for AF_UNIX control
    sockets (verified 2026-12-14). Instead the watcher keeps ONE long-lived ssh
    session and streams jobs over it (see run_watch_stream), which removes the
    per-poll SSH login entirely.
    """
    return [
        "-T",
        "-o", "BatchMode=yes",
        "-o", "ConnectTimeout=15",
        "-o", "ServerAliveInterval=15",
        "-o", "ServerAliveCountMax=3",
    ]


def _run(cmd: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
    logger.info("+ %s", " ".join(cmd))
    return subprocess.run(cmd, check=check, text=True, capture_output=True)


def parse_job(raw: dict) -> NotebookSyncRequest:
    n_days = int(raw.get("n_days") or 10)
    n_days = max(1, min(n_days, 90))
    return NotebookSyncRequest(
        n_days=n_days,
        requested_at=raw.get("requested_at"),
        chat_id=str(raw.get("chat_id") or "") or None,
        request_id=str(raw.get("request_id") or "") or None,
    )


def _telegram_send_direct(token: str, chat_id: str, text: str) -> None:
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = urllib.parse.urlencode(
        {"chat_id": chat_id, "text": text[:3900]}
    ).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    with urllib.request.urlopen(req, timeout=8) as resp:
        body = resp.read().decode("utf-8", errors="replace")
    data = json.loads(body)
    if not data.get("ok"):
        raise RuntimeError(f"telegram sendMessage failed: {body[:300]}")


def _telegram_send_via_vps(token: str, chat_id: str, text: str) -> None:
    """Fallback when local PC cannot reach api.telegram.org (scp payload + remote python)."""
    host = _vps_host()
    LOCAL_JOB_DIR.mkdir(parents=True, exist_ok=True)
    payload_local = LOCAL_JOB_DIR / "tg_report_payload.json"
    script_local = LOCAL_JOB_DIR / "tg_send_remote.py"
    payload_local.write_text(
        json.dumps(
            {"token": token, "chat_id": chat_id, "text": text[:3900]},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    script_local.write_text(
        "import json\n"
        "import urllib.parse\n"
        "import urllib.request\n"
        "p = json.load(open('/tmp/notebook_tg_payload.json', encoding='utf-8'))\n"
        "data = urllib.parse.urlencode(\n"
        "    {'chat_id': p['chat_id'], 'text': p['text'][:3900]}\n"
        ").encode()\n"
        "req = urllib.request.Request(\n"
        "    f\"https://api.telegram.org/bot{p['token']}/sendMessage\",\n"
        "    data=data,\n"
        "    method='POST',\n"
        "    headers={'Content-Type': 'application/x-www-form-urlencoded'},\n"
        ")\n"
        "body = urllib.request.urlopen(req, timeout=30).read().decode()\n"
        "print(body)\n"
        "raise SystemExit(0 if json.loads(body).get('ok') else 1)\n",
        encoding="utf-8",
    )
    scp1 = _run(
        ["scp", str(payload_local), f"{host}:/tmp/notebook_tg_payload.json"],
        check=False,
    )
    if scp1.returncode != 0:
        raise RuntimeError(f"vps scp payload failed: {(scp1.stderr or '')[:200]}")
    scp2 = _run(
        ["scp", str(script_local), f"{host}:/tmp/notebook_tg_send.py"],
        check=False,
    )
    if scp2.returncode != 0:
        raise RuntimeError(f"vps scp script failed: {(scp2.stderr or '')[:200]}")
    proc = _run(
        ["ssh", host, "python3 /tmp/notebook_tg_send.py"],
        check=False,
    )
    try:
        payload_local.unlink(missing_ok=True)
    except OSError:
        pass
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "")[:300]
        raise RuntimeError(f"vps telegram fallback failed: {err}")


def send_telegram_message(text: str, *, chat_id: str | None = None) -> None:
    token = (os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
    target = (chat_id or os.environ.get("TELEGRAM_CHAT_ID") or "").strip()
    if not token or not target:
        raise RuntimeError("TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID missing")

    # Local PC often cannot reach api.telegram.org (WinError 10060) — fail fast, then VPS.
    prefer_vps = (os.environ.get("NOTEBOOK_TG_VIA_VPS") or "").strip().lower() in {
        "1",
        "true",
        "yes",
    }
    last_exc: Exception | None = None
    if not prefer_vps:
        try:
            _telegram_send_direct(token, target, text)
            return
        except Exception as exc:
            last_exc = exc
            logger.warning("telegram_direct_failed err=%s — try VPS", exc)
    try:
        _telegram_send_via_vps(token, target, text)
        logger.info("telegram_report_sent_via_vps")
        return
    except Exception as exc:
        raise RuntimeError(
            f"telegram direct+vps failed: direct={last_exc}; vps={exc}"
        ) from exc


def run_sync(
    *,
    days: int,
    apply: bool,
    journal: str | None = None,
    spreadsheet_id: str | None = None,
) -> NotebookSyncResult:
    _load_env()
    try:
        from src.config import get_settings

        settings = get_settings()
        journal_path = resolve_journal_path(
            journal, settings_path=settings.response_journal
        )
        sid = spreadsheet_id or settings.notebook_spreadsheet_id
        tz_name = settings.notebook_tz
        min_date = settings.notebook_min_date_value()
    except Exception:
        journal_path = resolve_journal_path(journal)
        sid = spreadsheet_id
        tz_name = None
        min_date = None

    start, end = window_bounds(days, tz_name=tz_name, min_date=min_date)
    print(f"journal={journal_path}")
    print(f"window={start.isoformat()}..{end.isoformat()} dry_run={not apply}")
    result = sync_journal_to_notebook(
        journal_path,
        n_days=days,
        spreadsheet_id=sid,
        tz_name=tz_name,
        min_date=min_date,
        dry_run=not apply,
    )
    print(result.summary())
    for err in result.errors:
        print(f"ERR: {err}", file=sys.stderr)
    return result


def _pull_job(local_path: Path) -> bool:
    host = _vps_host()
    local_path.parent.mkdir(parents=True, exist_ok=True)
    if local_path.exists():
        local_path.unlink()
    proc = _run(
        ["scp", f"{host}:{_remote_job_path()}", str(local_path)],
        check=False,
    )
    if proc.returncode != 0:
        stderr = (proc.stderr or "").lower()
        if "no such file" in stderr or "not found" in stderr:
            return False
        logger.warning("scp_job_failed: %s", proc.stderr.strip())
        return False
    return local_path.exists() and local_path.stat().st_size > 0


def _ack_job() -> None:
    host = _vps_host()
    job = _remote_job_path()
    done = _remote_job_done_path()
    script = (
        f"if [ -f {job} ]; then "
        f"mv -f {job} {done}; "
        f"fi"
    )
    proc = _run(["ssh", *_ssh_common_opts(), host, script], check=False)
    if proc.returncode != 0:
        logger.warning("ack_job_failed: %s", (proc.stderr or proc.stdout).strip())


def pull_vps_journal(dest: Path | None = None) -> Path:
    """scp fresh journal.xlsx from VPS over local RESPONSE_JOURNAL.

    /notebook reads the LOCAL file; without this pull, GS stays on stale Aug data.
    """
    _load_env()
    if dest is None:
        dest = resolve_journal_path(os.environ.get("RESPONSE_JOURNAL"))
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".tmp")
    if tmp.exists():
        tmp.unlink()
    host = _vps_host()
    remote = (os.environ.get("NOTEBOOK_REMOTE_JOURNAL") or REMOTE_JOURNAL).strip()
    proc = _run(["scp", f"{host}:{remote}", str(tmp)], check=False)
    if proc.returncode != 0 or not tmp.exists() or tmp.stat().st_size <= 0:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
        raise RuntimeError(
            f"scp journal failed: {(proc.stderr or proc.stdout or '').strip()[:300]}"
        )
    tmp.replace(dest)
    logger.info("pulled_vps_journal dest=%s bytes=%s", dest, dest.stat().st_size)
    print(f"pulled VPS journal → {dest} ({dest.stat().st_size} bytes)")
    return dest


def process_job_file(path: Path, *, apply: bool = True) -> NotebookSyncResult:
    raw = json.loads(path.read_text(encoding="utf-8"))
    job = parse_job(raw)
    try:
        pull_vps_journal()
    except Exception as exc:
        logger.exception("pull_vps_journal_failed")
        # Still try sync — but report the pull error in TG.
        result = run_sync(days=job.n_days, apply=apply)
        result.errors.append(f"journal_pull: {exc}")
        report = result.summary()
        if job.request_id:
            report = f"{report}\nrequest_id={job.request_id}"
        report = f"{report}\n⚠️ journal_pull failed: {exc}"
        try:
            send_telegram_message(report, chat_id=job.chat_id)
        except Exception as tg_exc:
            result.errors.append(f"telegram: {tg_exc}")
        return result
    result = run_sync(days=job.n_days, apply=apply)
    report = result.summary()
    if job.request_id:
        report = f"{report}\nrequest_id={job.request_id}"
    if job.requested_at:
        report = f"{report}\nrequested_at={job.requested_at}"
    try:
        send_telegram_message(report, chat_id=job.chat_id)
    except Exception as exc:
        logger.exception("telegram_report_failed")
        result.errors.append(f"telegram: {exc}")
    return result


def run_watch(*, poll_seconds: float = 15.0, apply: bool = True) -> None:
    _load_env()
    print(
        "Watch-Notebook: polling VPS job "
        f"{_vps_host()}:{REMOTE_JOB} every {poll_seconds:.0f}s "
        f"(apply={apply}). Ctrl+C to stop."
    )
    LOCAL_JOB_DIR.mkdir(parents=True, exist_ok=True)
    while True:
        local = LOCAL_JOB_DIR / "notebook_sync_request.json"
        try:
            if _pull_job(local):
                print(
                    f"[{datetime.now(timezone.utc).isoformat()}] job received → sync"
                )
                result = process_job_file(local, apply=apply)
                fatal = any(
                    e.startswith("google_auth") or e.startswith("journal_read")
                    for e in result.errors
                )
                if fatal:
                    print("kept remote job (fatal error)")
                else:
                    _ack_job()
                    print("ack: remote job → .done.json")
        except KeyboardInterrupt:
            print("watch stopped")
            return
        except Exception:
            logger.exception("watch_iteration_failed")
        time.sleep(poll_seconds)


def _stream_script(job_path: str) -> str:
    """Remote loop: PING heartbeat, or one base64 JOB frame per file version.

    - base64 keeps the frame on a single line, so a partially written file can
      never corrupt the stream (unlike byte-count framing);
    - the file signature (inode-size-mtime) makes the loop send each job once,
      so a slow client does not accumulate duplicate frames;
    - size is re-checked after a short pause to avoid shipping a half-written file.
    """
    return (
        "set -u\n"
        "JOB='" + job_path + "'\n"
        "LAST=''\n"
        "while :; do\n"
          '  if [ -f "$JOB" ]; then\n'
          '    SIG=$(stat -c \'%i-%s-%Y\' "$JOB" 2>/dev/null || echo x)\n'
          '    if [ "$SIG" != "$LAST" ]; then\n'
          '      S1=$(wc -c < "$JOB" 2>/dev/null | tr -d " ")\n'
          "      sleep 0.3\n"
          '      S2=$(wc -c < "$JOB" 2>/dev/null | tr -d " ")\n'
          '      if [ -n "$S2" ] && [ "$S1" = "$S2" ] && [ "$S2" -gt 0 ]; then\n'
          "        printf 'JOB %s\\n' \"$S2\"\n"
          '        base64 -w0 "$JOB" 2>/dev/null || base64 "$JOB" | tr -d "\\n"\n'
          "        printf '\\nENDJOB\\n'\n"
          '        LAST="$SIG"\n'
          "      fi\n"
          "    fi\n"
          "    sleep 1\n"
          "  else\n"
          "    LAST=''\n"
          "    printf 'PING\\n'\n"
          "    sleep 2\n"
          "  fi\n"
          "done\n"
    )



def _consume_stream(
    proc: subprocess.Popen[bytes],
    *,
    apply: bool,
    state: dict[str, str] | None = None,
) -> None:
    """Read framed jobs from the long-lived ssh session and process them.

    The remote loop re-sends the same job every second until it is acked, so a
    payload that was already processed is only re-acked (no double sync).
    """
    if state is None:
        state = {}
    out = proc.stdout
    if out is None:
        return
    while True:
        line = out.readline()
        if not line:
            return
        text = line.decode("utf-8", "replace").strip()
        if not text:
            continue
        if text == "PING":
            continue
        if not text.startswith("JOB "):
            logger.info("stream: %s", text[:200])
            continue
        try:
            size = int(text[4:].strip())
        except ValueError:
            logger.warning("stream: bad size frame %r", text[:100])
            return
        blob_line = out.readline()
        end = out.readline().decode("utf-8", "replace").strip()
        if not blob_line or end != "ENDJOB":
            logger.warning("stream: corrupted frame size=%s (reconnect)", size)
            return
        blob = blob_line.strip()
        if not blob:
            logger.info("stream: empty payload (file still being written), skip")
            continue
        try:
            payload = base64.b64decode(blob, validate=False)
            json.loads(payload.decode("utf-8"))
        except Exception:
            logger.warning("stream: undecodable payload (%s bytes), skip", len(blob))
            continue

        digest = hashlib.sha1(payload).hexdigest()
        if state.get("acked") == digest:
            logger.info("stream: job already acked (%s), re-ack", digest[:8])
            _ack_job()
            continue

        local = LOCAL_JOB_DIR / "notebook_sync_request.json"
        local.parent.mkdir(parents=True, exist_ok=True)
        local.write_bytes(payload)
        print(
            f"[{datetime.now(timezone.utc).isoformat()}] job received "
            f"({size} bytes) -> sync"
        )
        try:
            result = process_job_file(local, apply=apply)
        except Exception:
            logger.exception("job_processing_failed")
            print("kept remote job (processing error)")
            continue
        fatal = any(
            e.startswith("google_auth") or e.startswith("journal_read")
            for e in result.errors
        )
        if fatal:
            print("kept remote job (fatal error)")
        else:
            _ack_job()
            state["acked"] = digest
            print("ack: remote job -> .done.json")


def _drain_stderr(proc: subprocess.Popen[bytes], sink: list[str]) -> None:
    """Keep ssh stderr from filling the pipe and blocking the session."""
    err = proc.stderr
    if err is None:
        return
    for raw in err:
        line = raw.decode("utf-8", "replace").strip()
        if line:
            sink.append(line)
            logger.warning("ssh: %s", line)


def run_watch_stream(*, apply: bool = True) -> None:
    """Watch VPS job over ONE long-lived ssh session (no per-poll login).

    Windows OpenSSH has no working ControlMaster, so a persistent session that
    pushes PING/JOB frames replaces the old scp-every-15s loop: one TCP login
    instead of ~5760 per day.
    """
    _load_env()
    import threading

    host = _vps_host()
    job_path = _remote_job_path()
    print(
        "Watch-Notebook: streaming "
        f"{host}:{job_path} over one ssh session (apply={apply}). Ctrl+C to stop."
    )
    LOCAL_JOB_DIR.mkdir(parents=True, exist_ok=True)
    stream_state: dict[str, str] = {}
    backoff = 2.0
    while True:
        cmd = ["ssh", *_ssh_common_opts(), host, _stream_script(job_path)]
        logger.info("+ %s", " ".join(cmd[:8]) + " <stream script>")
        started = time.monotonic()
        stderr_lines: list[str] = []
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
        )
        drain = threading.Thread(
            target=_drain_stderr, args=(proc, stderr_lines), daemon=True
        )
        drain.start()
        try:
            _consume_stream(proc, apply=apply, state=stream_state)
        except KeyboardInterrupt:
            print("watch stopped")
            proc.kill()
            return
        except Exception:
            logger.exception("stream_iteration_failed")
        finally:
            try:
                proc.kill()
            except Exception:
                pass
            try:
                proc.wait(timeout=5)
            except Exception:
                pass
        lived = time.monotonic() - started
        if lived > 60:
            backoff = 2.0
        tail = stderr_lines[-1][:300] if stderr_lines else ""
        print(
            f"[{datetime.now(timezone.utc).isoformat()}] stream closed after "
            f"{lived:.0f}s{': ' + tail if tail else ''} - reconnect in {backoff:.0f}s"
        )
        time.sleep(backoff)
        backoff = min(30.0, backoff * 2)

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m src.journal.notebook_cli",
        description=(
            "Sync local journal.xlsx → Google Notebook sheet. "
            "Google SA credentials stay on LOCAL PC only."
        ),
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sync_p = sub.add_parser("sync", help="One-shot sync for last N days")
    sync_p.add_argument("--days", type=int, default=10, help="Window size N (1..90)")
    sync_p.add_argument("--journal", default=None, help="Override local journal.xlsx")
    sync_p.add_argument(
        "--spreadsheet-id",
        default=None,
        help="Override NOTEBOOK_SPREADSHEET_ID",
    )
    sync_p.add_argument(
        "--pull-vps",
        action="store_true",
        help="scp fresh journal.xlsx from VPS before sync",
    )
    mode = sync_p.add_mutually_exclusive_group()
    mode.add_argument(
        "--apply",
        action="store_true",
        help="Write to Google Sheets",
    )
    mode.add_argument(
        "--dry-run",
        action="store_true",
        help="Compute upserts without writing (default)",
    )

    watch_p = sub.add_parser(
        "watch",
        help=(
            "Loop: VPS job → sync --apply → TG report → ack. "
            "Default: one long-lived ssh session (stream). "
            "--poll N switches to the legacy scp poll loop."
        ),
    )
    watch_p.add_argument(
        "--poll",
        type=float,
        default=None,
        help=("Legacy scp polling: seconds between checks (e.g. 15). "
              "Omit to use the streaming session (default)."),
    )
    watch_p.add_argument(
        "--stream",
        action="store_true",
        help="Force the streaming session (default, same as omitting --poll)",
    )
    watch_p.add_argument(
        "--dry-run",
        action="store_true",
        help="Watch without writing to Google Sheets",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    # Redirected stdout/logs may use a legacy codepage (cp1251): a non-ASCII log
    # line must never kill the watcher process.
    for _stream in (sys.stdout, sys.stderr):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "sync":
        if getattr(args, "pull_vps", False):
            try:
                pull_vps_journal(
                    Path(args.journal) if args.journal else None
                )
            except Exception as exc:
                print(f"ERR: journal_pull: {exc}", file=sys.stderr)
                return 1
        result = run_sync(
            days=max(1, min(int(args.days), 90)),
            apply=bool(args.apply),
            journal=args.journal,
            spreadsheet_id=args.spreadsheet_id,
        )
        return 1 if result.errors else 0

    if args.command == "watch":
        apply = not args.dry_run
        if args.poll is not None and not args.stream:
            print(f"Watch-Notebook: legacy scp poll every {float(args.poll):.0f}s")
            run_watch(poll_seconds=float(args.poll), apply=apply)
        else:
            run_watch_stream(apply=apply)
        return 0

    parser.error(f"unknown command {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
