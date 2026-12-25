from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCANNER = ROOT / "tools" / "secret_scan.py"


def _load_scanner():
    spec = importlib.util.spec_from_file_location("secret_scan", SCANNER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["secret_scan"] = module
    spec.loader.exec_module(module)
    return module


scan = _load_scanner()


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(repo),
        check=check,
        capture_output=True,
        text=True,
    )


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    _git(repo, "init")
    _git(repo, "config", "user.email", "scan-test@example.com")
    _git(repo, "config", "user.name", "Scan Test")
    _git(repo, "config", "commit.gpgsign", "false")
    (repo / "README").write_text("ok\n", encoding="utf-8")
    _git(repo, "add", "README")
    _git(repo, "commit", "-m", "init")
    return repo


def _commit_file(repo: Path, rel: str, content: str | bytes, force: bool = False) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content, encoding="utf-8")
    add_args = ["add"]
    if force:
        add_args.append("-f")
    add_args.append(rel)
    _git(repo, *add_args)
    _git(repo, "commit", "-m", f"add {rel}")


def _run_scan(repo: Path, *args: str, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCANNER), *args],
        cwd=str(repo),
        input=stdin,
        capture_output=True,
        text=True,
        check=False,
    )


def _fake_sk_proj() -> str:
    return "sk-" + "proj-" + ("A" * 24)


def _fake_sk_generic() -> str:
    return "sk-" + ("B" * 24)


def _fake_telegram() -> str:
    return ("1" * 9) + ":" + ("C" * 35)


def _fake_pem_header() -> str:
    return "-----" + "BEGIN " + "RSA " + "PRIVATE" + " KEY" + "-----"


def _fake_github_pat() -> str:
    return "gh" + "p_" + ("D" * 36)


def _combined(proc: subprocess.CompletedProcess[str]) -> str:
    return (proc.stdout or "") + (proc.stderr or "")


def test_blocked_paths_unit() -> None:
    assert scan.is_blocked_path(".env") is True
    assert scan.is_blocked_path(".env.local") is True
    assert scan.is_blocked_path(".env.bak") is True
    assert scan.is_blocked_path(".env.example") is False
    assert scan.is_blocked_path("config/.env.example") is False
    assert scan.is_blocked_path("data/tg_user.session") is True
    assert scan.is_blocked_path("secrets/token.txt") is True
    assert scan.is_blocked_path("data/kwork_storage.json") is True
    assert scan.is_blocked_path("data/flru_storage.json") is True
    assert scan.is_blocked_path("data/yandex_storage.json") is True
    assert scan.is_blocked_path("data/kwork_browser_profile/Default/Cookies") is True
    assert scan.is_blocked_path("src/config.py") is False


def test_clean_head_exits_zero(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    proc = _run_scan(repo)
    assert proc.returncode == 0
    assert "BLOCKED" not in _combined(proc)


def test_env_path_blocked_even_if_empty(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _commit_file(repo, ".env", "", force=True)
    proc = _run_scan(repo)
    out = _combined(proc)
    assert proc.returncode == 1
    assert "secret-scan: BLOCKED" in out
    assert ".env blocked-path" in out


def test_session_and_storage_paths_blocked(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _commit_file(repo, "data/tg_user.session", "x", force=True)
    proc = _run_scan(repo)
    assert proc.returncode == 1
    assert "data/tg_user.session blocked-path" in _combined(proc)

    repo2 = _init_repo(tmp_path / "s")
    _commit_file(repo2, "data/kwork_storage.json", "{}", force=True)
    proc2 = _run_scan(repo2)
    assert proc2.returncode == 1
    assert "data/kwork_storage.json blocked-path" in _combined(proc2)

    repo3 = _init_repo(tmp_path / "p")
    _commit_file(repo3, "data/yandex_browser_profile/Default/Cookies", "x", force=True)
    proc3 = _run_scan(repo3)
    assert proc3.returncode == 1
    assert "blocked-path" in _combined(proc3)


def test_sk_proj_detected_and_secret_not_printed(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    secret = _fake_sk_proj()
    _commit_file(repo, "leak.txt", f"token line\n{secret}\n")
    proc = _run_scan(repo)
    out = _combined(proc)
    assert proc.returncode == 1
    assert "secret-scan: BLOCKED" in out
    assert "leak.txt:" in out
    assert "rule=sk-proj" in out
    assert "preview=" in out
    assert secret not in out
    assert secret[:4] + "..." + secret[-2:] in out


def test_generic_sk_telegram_pem_and_assignment(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    generic = _fake_sk_generic()
    telegram = _fake_telegram()
    pem = _fake_pem_header()
    assigned = "zZ" * 10
    body = "\n".join(
        [
            generic,
            telegram,
            pem,
            "api_key=" + assigned,
            "",
        ]
    )
    _commit_file(repo, "many.txt", body)
    proc = _run_scan(repo)
    out = _combined(proc)
    assert proc.returncode == 1
    assert "rule=sk-generic" in out
    assert "rule=telegram-bot-token" in out
    assert "rule=pem-private-key" in out
    assert "rule=assignment" in out
    assert generic not in out
    assert telegram not in out
    assert assigned not in out


def test_allowlisted_test_key_does_not_fail(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _commit_file(repo, "cfg.txt", "api_key=test-key\npassword=kosareva-test-key\n")
    proc = _run_scan(repo)
    assert proc.returncode == 0, _combined(proc)
    assert "BLOCKED" not in _combined(proc)


def test_env_example_empty_openai_key_does_not_fail(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _commit_file(repo, ".env.example", "OPENAI_API_KEY=\nTELEGRAM_BOT_TOKEN=\n")
    proc = _run_scan(repo)
    assert proc.returncode == 0, _combined(proc)
    assert "BLOCKED" not in _combined(proc)


def test_range_mode(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    base = _git(repo, "rev-parse", "HEAD").stdout.strip()
    secret = _fake_sk_proj()
    _commit_file(repo, "later.txt", secret + "\n")
    head = _git(repo, "rev-parse", "HEAD").stdout.strip()
    proc = _run_scan(repo, "--range", f"{base}..{head}")
    out = _combined(proc)
    assert proc.returncode == 1
    assert secret not in out
    clean = _run_scan(repo, "--range", f"{base}..{base}")
    assert clean.returncode == 0, _combined(clean)


def test_pre_push_stdin(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    secret = _fake_sk_proj()
    _commit_file(repo, "push.txt", secret + "\n")
    local = _git(repo, "rev-parse", "HEAD").stdout.strip()
    zero = "0" * 40
    stdin = f"refs/heads/main {local} refs/heads/main {zero}\n"
    proc = _run_scan(repo, "--pre-push", stdin=stdin)
    out = _combined(proc)
    assert proc.returncode == 1
    assert secret not in out


def test_invalid_range_exits_two(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    proc = _run_scan(repo, "--range", "not-a-range")
    assert proc.returncode == 2


def test_redact_preview_never_full() -> None:
    secret = _fake_sk_proj()
    preview = scan.redact_preview(secret)
    assert preview != secret
    assert secret not in preview
    assert preview == secret[:4] + "..." + secret[-2:]


def test_assignment_identifier_paths_are_clean(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _commit_file(
        repo,
        "refs.py",
        "api_key=settings.lightrag_api_key\ntoken=self._github_token\n",
    )
    proc = _run_scan(repo)
    assert proc.returncode == 0, _combined(proc)
    assert "BLOCKED" not in _combined(proc)
    assert scan.is_placeholder_value("settings.lightrag_api_key") is True
    assert scan.is_placeholder_value("self._github_token") is True
    assert scan.is_placeholder_value("os.environ") is True


def test_literal_assignment_blocked(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    assigned = "qW" * 12
    _commit_file(repo, "literal.txt", "api_key=" + assigned + "\n")
    proc = _run_scan(repo)
    out = _combined(proc)
    assert proc.returncode == 1
    assert "rule=assignment" in out
    assert assigned not in out


def test_json_quoted_api_key_blocked(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    assigned = "kL" * 12
    body = (
        '{"api_key": "' + assigned + '"}\n'
        '{"api_key":"' + assigned + '"}\n'
        "{'token': '" + assigned + "'}\n"
        '{"ANTHROPIC_API_KEY": "' + assigned + '"}\n'
    )
    _commit_file(repo, "creds.json", body)
    proc = _run_scan(repo)
    out = _combined(proc)
    assert proc.returncode == 1
    assert "creds.json:" in out
    assert "rule=assignment" in out
    assert assigned not in out


def test_json_empty_and_placeholder_api_key_clean(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    body = (
        '{"api_key": ""}\n'
        '{"api_key": "OPENAI_API_KEY"}\n'
        '{"token": "settings.lightrag_api_key"}\n'
        '{"password": "self._github_token"}\n'
    )
    _commit_file(repo, "placeholders.json", body)
    proc = _run_scan(repo)
    assert proc.returncode == 0, _combined(proc)
    assert "BLOCKED" not in _combined(proc)


def test_symmetric_range_catches_one_side_secret(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    base_branch = _git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    _git(repo, "checkout", "-b", "left")
    secret = _fake_sk_proj()
    _commit_file(repo, "left-only.txt", secret + "\n")
    left = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _git(repo, "checkout", base_branch)
    _git(repo, "checkout", "-b", "right")
    _commit_file(repo, "right-only.txt", "clean\n")
    right = _git(repo, "rev-parse", "HEAD").stdout.strip()

    two_dot = _run_scan(repo, "--range", f"{left}..{right}")
    assert secret not in _combined(two_dot)

    proc = _run_scan(repo, "--range", f"{left}...{right}")
    out = _combined(proc)
    assert proc.returncode == 1, out
    assert "left-only.txt:" in out
    assert "rule=sk-proj" in out
    assert secret not in out


def test_blob_read_failure_exits_two(tmp_path: Path, monkeypatch) -> None:
    repo = _init_repo(tmp_path)
    _commit_file(repo, "ok.txt", "hello\n")

    def boom(*_args, **_kwargs):
        raise scan.ScannerError("simulated blob read failure")

    monkeypatch.setattr(scan, "blob_bytes", boom)
    monkeypatch.chdir(repo)
    assert scan.main([]) == 2


def test_large_text_file_sk_proj_blocked(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    secret = _fake_sk_proj()
    body = ("x" * 1_000_001) + "\n" + secret + "\n"
    _commit_file(repo, "huge.txt", body)
    proc = _run_scan(repo)
    out = _combined(proc)
    assert proc.returncode == 1
    assert "huge.txt:" in out
    assert "rule=sk-proj" in out
    assert secret not in out


def test_nul_with_token_blocked(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    token = _fake_telegram()
    payload = b"\x00\x01prefix " + token.encode("ascii") + b"\x00trailer"
    _commit_file(repo, "mixed.bin", payload)
    proc = _run_scan(repo)
    out = _combined(proc)
    assert proc.returncode == 1
    assert "mixed.bin:" in out
    assert "rule=telegram-bot-token" in out
    assert token not in out


def test_nul_with_github_pat_blocked(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    pat = _fake_github_pat()
    payload = b"\x00\x01prefix " + pat.encode("ascii") + b"\x00trailer"
    _commit_file(repo, "pat.bin", payload)
    proc = _run_scan(repo)
    out = _combined(proc)
    assert proc.returncode == 1
    assert "pat.bin:" in out
    assert "BLOCKED" in out
    assert pat not in out


def test_gitleaks_discovery_finds_winget_install() -> None:
    found = scan.gitleaks_available()
    which = shutil.which("gitleaks")
    if which:
        assert found is not None
        assert Path(found).name.lower().startswith("gitleaks")
        return
    local = Path(os.environ.get("LOCALAPPDATA", ""))
    winget_hit = False
    if local:
        packages = local / "Microsoft" / "WinGet" / "Packages"
        links = local / "Microsoft" / "WinGet" / "Links" / "gitleaks.exe"
        winget_hit = links.is_file() or (
            packages.is_dir() and any(packages.glob("Gitleaks.Gitleaks*/gitleaks.exe"))
        )
    if winget_hit:
        assert found is not None
        assert Path(found).is_file()
    else:
        assert found is None or Path(found).is_file()


def test_scanner_sources_are_clean() -> None:
    allow_values, allow_lines = scan.load_allowlist(ROOT)
    for rel in ("tools/secret_scan.py", "tests/test_secret_scan.py"):
        text = (ROOT / rel).read_text(encoding="utf-8")
        findings = scan.scan_text(rel, text, allow_values, allow_lines)
        assert findings == [], rel


def test_real_looking_pem_header_still_blocked(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    header = _fake_pem_header()
    _commit_file(repo, "key.pem", header + "\n" + ("M" * 64) + "\n")
    proc = _run_scan(repo)
    out = _combined(proc)
    assert proc.returncode == 1
    assert "key.pem:" in out
    assert "rule=pem-private-key" in out
    assert header not in out
    assert ("M" * 64) not in out
