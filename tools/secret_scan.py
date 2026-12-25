from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

ZERO_SHA_RE = re.compile(r"^0+$")
SK_PROJ_RE = re.compile(r"sk-proj-[A-Za-z0-9_\-]{20,}")
SK_GENERIC_RE = re.compile(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_\-]{17,}")
TELEGRAM_RE = re.compile(r"\b\d{8,12}:[A-Za-z0-9_-]{30,}\b")
PEM_RE = re.compile("BEGIN " + ".*" + "PRIVATE" + " KEY")
ASSIGN_RE = re.compile(
    r"(?i)(api[_-]?key|secret|token|password)['\"]?\s*[=:]\s*['\"]?([A-Za-z0-9_\-\.]{16,})"
)
ENV_NAME_RE = re.compile(r"^[A-Z][A-Z0-9]*(_[A-Z0-9]+)+$")
IDENT_PATH_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)+$")
GITHUB_PAT_RE = re.compile(r"\bghp_[A-Za-z0-9]{36}\b")
GITHUB_PAT_FINE_RE = re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b")
SLACK_TOKEN_RE = re.compile(r"\bxox[bp]-[A-Za-z0-9-]{10,}\b")
STRIPE_LIVE_RE = re.compile(r"\b(?:sk|rk)_live_[A-Za-z0-9]{16,}\b")
BLOCKED_STORAGE = {
    "data/kwork_storage.json",
    "data/flru_storage.json",
    "data/yandex_storage.json",
}


class ScannerError(Exception):
    pass


@dataclass(frozen=True)
class Finding:
    path: str
    line: int
    rule: str
    preview: str | None = None

    def format(self) -> str:
        if self.rule == "blocked-path":
            return f"{self.path} blocked-path"
        return f"{self.path}:{self.line} rule={self.rule} preview={self.preview}"


def scanner_dir() -> Path:
    return Path(__file__).resolve().parent


def redact_preview(value: str) -> str:
    if len(value) < 6:
        return (value[:1] + "..." + value[-1:]) if value else "..."
    return value[:4] + "..." + value[-2:]


def load_allowlist(repo_root: Path) -> tuple[set[str], set[str]]:
    candidates = [
        repo_root / "tools" / "secret_scan_allowlist.txt",
        scanner_dir() / "secret_scan_allowlist.txt",
    ]
    values: set[str] = set()
    lines: set[str] = set()
    seen: set[Path] = set()
    for path in candidates:
        resolved = path.resolve()
        if resolved in seen or not path.is_file():
            continue
        seen.add(resolved)
        text = path.read_text(encoding="utf-8")
        for raw in text.splitlines():
            item = raw.strip()
            if not item or item.startswith("#"):
                continue
            values.add(item)
            lines.add(item)
            lines.add(raw.rstrip("\r\n"))
    return values, lines


def normalize_path(path: str) -> str:
    p = path.replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p.lstrip("/")


def is_blocked_path(path: str) -> bool:
    p = normalize_path(path)
    parts = [part for part in p.split("/") if part]
    if not parts:
        return False
    base = parts[-1]
    base_l = base.lower()
    lowered = p.lower()

    if base_l == ".env":
        return True
    if base_l.startswith(".env.") and base_l != ".env.example":
        return True
    if base_l.endswith(".session"):
        return True
    if any(part.lower() == "secrets" for part in parts):
        return True
    if lowered in BLOCKED_STORAGE:
        return True
    name = parts[-1].lower()
    if len(parts) >= 2 and parts[0].lower() == "data" and "storage" in name and name.endswith(".json"):
        return True
    for part in parts:
        pl = part.lower()
        if pl == "browser_profile" or pl.endswith("_browser_profile"):
            return True
    return False


def is_placeholder_value(value: str) -> bool:
    if not value:
        return True
    if ENV_NAME_RE.fullmatch(value):
        return True
    if IDENT_PATH_RE.fullmatch(value):
        return True
    if value.startswith("$"):
        return True
    return False


def scan_text(
    path: str,
    text: str,
    allow_values: set[str],
    allow_lines: set[str],
) -> list[Finding]:
    findings: list[Finding] = []
    for idx, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if stripped in allow_lines or line.rstrip("\r\n") in allow_lines:
            continue
        occupied: list[tuple[int, int]] = []

        def overlaps(start: int, end: int) -> bool:
            return any(start < b and end > a for a, b in occupied)

        def add_match(rule: str, secret: str, start: int, end: int) -> None:
            if secret in allow_values:
                return
            if overlaps(start, end):
                return
            occupied.append((start, end))
            findings.append(
                Finding(path=path, line=idx, rule=rule, preview=redact_preview(secret))
            )

        for match in SK_PROJ_RE.finditer(line):
            add_match("sk-proj", match.group(0), match.start(), match.end())
        for match in SK_GENERIC_RE.finditer(line):
            add_match("sk-generic", match.group(0), match.start(), match.end())
        for match in GITHUB_PAT_RE.finditer(line):
            add_match("github-pat", match.group(0), match.start(), match.end())
        for match in GITHUB_PAT_FINE_RE.finditer(line):
            add_match("github-pat", match.group(0), match.start(), match.end())
        for match in SLACK_TOKEN_RE.finditer(line):
            add_match("slack-token", match.group(0), match.start(), match.end())
        for match in STRIPE_LIVE_RE.finditer(line):
            add_match("stripe-live", match.group(0), match.start(), match.end())
        for match in TELEGRAM_RE.finditer(line):
            add_match("telegram-bot-token", match.group(0), match.start(), match.end())
        pem = PEM_RE.search(line)
        if pem:
            add_match("pem-private-key", pem.group(0), pem.start(), pem.end())
        for match in ASSIGN_RE.finditer(line):
            value = match.group(2)
            if value in allow_values or is_placeholder_value(value):
                continue
            add_match("assignment", value, match.start(2), match.end(2))
    return findings


def run_git(args: list[str], cwd: Path, check: bool = True) -> subprocess.CompletedProcess[bytes]:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            check=False,
        )
    except FileNotFoundError as exc:
        raise ScannerError("git executable not found") from exc
    if check and proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise ScannerError(err or f"git {' '.join(args)} failed")
    return proc


def git_text(args: list[str], cwd: Path, check: bool = True) -> str:
    proc = run_git(args, cwd, check=check)
    return proc.stdout.decode("utf-8", errors="replace")


def repo_root_from(cwd: Path) -> Path:
    proc = run_git(["rev-parse", "--show-toplevel"], cwd, check=False)
    if proc.returncode != 0:
        raise ScannerError("not a git repository")
    return Path(proc.stdout.decode("utf-8", errors="replace").strip())


def is_zero_sha(sha: str) -> bool:
    return bool(ZERO_SHA_RE.fullmatch(sha))


def has_upstream(cwd: Path) -> bool:
    proc = run_git(
        ["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"],
        cwd,
        check=False,
    )
    return proc.returncode == 0


def rev_parse(cwd: Path, rev: str) -> str:
    proc = run_git(["rev-parse", "--verify", rev], cwd, check=False)
    if proc.returncode != 0:
        raise ScannerError(f"invalid revision: {rev}")
    return proc.stdout.decode("utf-8", errors="replace").strip()


def list_commits(cwd: Path, rev_args: list[str]) -> list[str]:
    proc = run_git(["rev-list", *rev_args], cwd, check=False)
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise ScannerError(err or "git rev-list failed")
    return [line.strip() for line in proc.stdout.decode("utf-8", errors="replace").splitlines() if line.strip()]


def commit_paths(cwd: Path, sha: str) -> list[str]:
    text = git_text(
        [
            "diff-tree",
            "--no-commit-id",
            "--name-only",
            "-r",
            "--diff-filter=ACMR",
            "--root",
            "--first-parent",
            "-m",
            sha,
        ],
        cwd,
    )
    paths: list[str] = []
    seen: set[str] = set()
    for line in text.splitlines():
        path = normalize_path(line.strip())
        if path and path not in seen:
            seen.add(path)
            paths.append(path)
    return paths


def blob_size(cwd: Path, sha: str, path: str) -> int:
    proc = run_git(["cat-file", "-s", f"{sha}:{path}"], cwd, check=False)
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise ScannerError(err or f"cannot read blob size for {sha}:{path}")
    try:
        return int(proc.stdout.decode("ascii", errors="replace").strip())
    except ValueError as exc:
        raise ScannerError(f"invalid blob size for {sha}:{path}") from exc


def blob_bytes(cwd: Path, sha: str, path: str) -> bytes:
    proc = run_git(["show", f"{sha}:{path}"], cwd, check=False)
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise ScannerError(err or f"cannot read blob {sha}:{path}")
    return proc.stdout


def scan_nul_blob_with_gitleaks(path: str, data: bytes) -> list[Finding]:
    exe = gitleaks_available()
    if not exe:
        return []
    stripped = data.replace(b"\x00", b" ")
    with tempfile.TemporaryDirectory(prefix="secret-scan-") as tmp:
        blob_path = Path(tmp) / "blob.txt"
        report_path = Path(tmp) / "report.json"
        blob_path.write_bytes(stripped)
        cmd = [
            exe,
            "detect",
            "--no-git",
            "--redact",
            "--no-banner",
            "--source",
            str(blob_path),
            "--report-format",
            "json",
            "--report-path",
            str(report_path),
        ]
        try:
            proc = subprocess.run(cmd, capture_output=True, check=False)
        except FileNotFoundError:
            return []
        if proc.returncode not in (0, 1):
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            raise ScannerError(err or "gitleaks detect failed on NUL blob")
        if proc.returncode == 0:
            return []
        return [
            Finding(
                path=path,
                line=1,
                rule="gitleaks",
                preview=redact_preview("redacted"),
            )
        ]


def scan_blob(
    cwd: Path,
    sha: str,
    path: str,
    allow_values: set[str],
    allow_lines: set[str],
) -> list[Finding]:
    if is_blocked_path(path):
        return [Finding(path=path, line=0, rule="blocked-path")]
    blob_size(cwd, sha, path)
    data = blob_bytes(cwd, sha, path)
    text = data.decode("utf-8", errors="replace")
    findings = scan_text(path, text, allow_values, allow_lines)
    if b"\x00" in data:
        findings.extend(scan_nul_blob_with_gitleaks(path, data))
    return findings


def scan_commits(
    cwd: Path,
    commits: list[str],
    allow_values: set[str],
    allow_lines: set[str],
) -> list[Finding]:
    findings: list[Finding] = []
    seen: set[tuple[str, int, str, str | None]] = set()
    for sha in commits:
        for path in commit_paths(cwd, sha):
            for finding in scan_blob(cwd, sha, path, allow_values, allow_lines):
                key = (finding.path, finding.line, finding.rule, finding.preview)
                if key in seen:
                    continue
                seen.add(key)
                findings.append(finding)
    return findings


def range_commits_for_push(cwd: Path, local_sha: str, remote_sha: str) -> tuple[list[str], str | None]:
    if is_zero_sha(local_sha):
        return [], None
    if is_zero_sha(remote_sha):
        commits = list_commits(cwd, [local_sha, "--not", "--remotes"])
        if not commits:
            commits = list_commits(cwd, [local_sha])
        return commits, None
    return list_commits(cwd, [f"{remote_sha}..{local_sha}"]), f"{remote_sha}..{local_sha}"


def parse_range(value: str) -> tuple[str, str, str]:
    if "..." in value:
        left, right = value.split("...", 1)
        op = "..."
    elif ".." in value:
        left, right = value.split("..", 1)
        op = ".."
    else:
        raise ScannerError("range must look like A..B or A...B")
    if not left or not right:
        raise ScannerError("range must look like A..B or A...B")
    return left, right, op


def _first_existing_file(paths: list[Path]) -> str | None:
    for path in paths:
        try:
            if path.is_file():
                return str(path)
        except OSError:
            continue
    return None


def gitleaks_available() -> str | None:
    found = shutil.which("gitleaks") or shutil.which("gitleaks.exe")
    if found:
        return found
    candidates: list[Path] = []
    local = os.environ.get("LOCALAPPDATA")
    if local:
        winget = Path(local) / "Microsoft" / "WinGet"
        candidates.append(winget / "Links" / "gitleaks.exe")
        packages = winget / "Packages"
        if packages.is_dir():
            candidates.extend(packages.glob("Gitleaks.Gitleaks*/gitleaks.exe"))
            candidates.extend(packages.glob("Gitleaks.Gitleaks*/*/gitleaks.exe"))
    for key in ("ProgramFiles", "ProgramFiles(x86)"):
        root = os.environ.get(key)
        if not root:
            continue
        winget = Path(root) / "WinGet"
        candidates.append(winget / "Links" / "gitleaks.exe")
        packages = winget / "Packages"
        if packages.is_dir():
            candidates.extend(packages.glob("Gitleaks.Gitleaks*/gitleaks.exe"))
            candidates.extend(packages.glob("Gitleaks.Gitleaks*/*/gitleaks.exe"))
    user_profile = os.environ.get("USERPROFILE")
    if user_profile:
        candidates.append(Path(user_profile) / "scoop" / "shims" / "gitleaks.exe")
        candidates.append(Path(user_profile) / "scoop" / "apps" / "gitleaks" / "current" / "gitleaks.exe")
    return _first_existing_file(candidates)


_GITLEAKS_WARNED = False


def run_gitleaks(cwd: Path, log_opts: str | None) -> int:
    global _GITLEAKS_WARNED
    exe = gitleaks_available()
    if not exe:
        if not _GITLEAKS_WARNED:
            print(
                "secret-scan: warning: gitleaks not on PATH; continuing with Python rules",
                file=sys.stderr,
            )
            _GITLEAKS_WARNED = True
        return 0
    cmd = [exe, "git", "--redact"]
    if log_opts:
        cmd.extend(["--log-opts", log_opts])
    cmd.append(str(cwd))
    try:
        proc = subprocess.run(cmd, cwd=str(cwd), capture_output=True, check=False)
    except FileNotFoundError:
        if not _GITLEAKS_WARNED:
            print(
                "secret-scan: warning: gitleaks not on PATH; continuing with Python rules",
                file=sys.stderr,
            )
            _GITLEAKS_WARNED = True
        return 0
    out = proc.stdout.decode("utf-8", errors="replace")
    err = proc.stderr.decode("utf-8", errors="replace")
    if out:
        sys.stdout.write(out)
        if not out.endswith("\n"):
            sys.stdout.write("\n")
    if err:
        sys.stderr.write(err)
        if not err.endswith("\n"):
            sys.stderr.write("\n")
    return proc.returncode


def print_findings(findings: list[Finding]) -> None:
    print("secret-scan: BLOCKED")
    for finding in findings:
        print(finding.format())


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Scan git commits for secrets before push")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--pre-push", action="store_true", help="read git pre-push refs from stdin")
    group.add_argument("--range", dest="rev_range", help="scan commit range A..B")
    return parser


def collect_pre_push(cwd: Path) -> tuple[list[str], list[str | None]]:
    commits: list[str] = []
    log_opts: list[str | None] = []
    seen: set[str] = set()
    raw = sys.stdin.read()
    for line in raw.splitlines():
        item = line.strip()
        if not item:
            continue
        parts = item.split()
        if len(parts) != 4:
            raise ScannerError("invalid pre-push stdin line")
        _local_ref, local_sha, _remote_ref, remote_sha = parts
        range_commits, opts = range_commits_for_push(cwd, local_sha, remote_sha)
        log_opts.append(opts)
        for sha in range_commits:
            if sha not in seen:
                seen.add(sha)
                commits.append(sha)
    return commits, log_opts


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    cwd = Path.cwd()
    try:
        root = repo_root_from(cwd)
        allow_values, allow_lines = load_allowlist(root)
        findings: list[Finding] = []
        gitleaks_opts: list[str | None] = []

        if args.pre_push:
            commits, gitleaks_opts = collect_pre_push(root)
            findings = scan_commits(root, commits, allow_values, allow_lines)
        elif args.rev_range:
            left, right, op = parse_range(args.rev_range)
            left_sha = rev_parse(root, left)
            right_sha = rev_parse(root, right)
            revspec = f"{left_sha}{op}{right_sha}"
            commits = list_commits(root, [revspec])
            findings = scan_commits(root, commits, allow_values, allow_lines)
            gitleaks_opts = [revspec]
        else:
            if has_upstream(root):
                upstream = rev_parse(root, "@{u}")
                head = rev_parse(root, "HEAD")
                commits = list_commits(root, [f"{upstream}..{head}"])
                findings = scan_commits(root, commits, allow_values, allow_lines)
                gitleaks_opts = [f"{upstream}..{head}"]
            else:
                head = rev_parse(root, "HEAD")
                commits = list_commits(root, [head])
                findings = scan_commits(root, commits, allow_values, allow_lines)
                gitleaks_opts = [None]

        gitleaks_failed = False
        gitleaks_error = False
        if args.pre_push and not gitleaks_opts and not findings:
            gitleaks_opts = []
        elif not gitleaks_opts:
            gitleaks_opts = [None]
        for opts in gitleaks_opts:
            code = run_gitleaks(root, opts)
            if code == 1:
                gitleaks_failed = True
            elif code != 0:
                gitleaks_error = True

        if gitleaks_error:
            print("secret-scan: gitleaks failed", file=sys.stderr)
            return 2
        if findings or gitleaks_failed:
            if findings:
                print_findings(findings)
            elif gitleaks_failed:
                print("secret-scan: BLOCKED")
            return 1
        return 0
    except ScannerError as exc:
        print(f"secret-scan: error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
