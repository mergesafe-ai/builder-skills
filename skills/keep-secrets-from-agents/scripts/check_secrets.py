#!/usr/bin/env python3
"""List the ways a coding agent in this project could read or leak its secrets.

Standard library only, no network. Reads the project's files and prints JSON
findings. It changes nothing: fixing is the skill's job.

It never prints a secret value. Secret files are read only to tell real values
from placeholders and to list key NAMES. Instruction-file findings give the
file, the line number and the matched trigger (a command name, a secret file
name, a variable name), never the surrounding text of the line.

Checks:
  1. secret files (.env, keys, credential files): tracked by git? gitignored?
  2. agent read access per tool, through each tool's documented setting
     (Claude Code permissions.deny, Cursor .cursorignore, Gemini CLI
     .geminiignore, Codex permission profiles in the project and user config;
     Copilot is reported only, see not_checked)
  3. agent instruction files that point the agent at a secret file, or tell
     it to print secrets or the environment
  4. one secret file mixing a token the agent's task needs with other secrets

Usage:
    python3 check_secrets.py /path/to/repo > findings.json
"""

from __future__ import annotations

import bisect
import functools
import json
import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path

SKILL_NAME = "keep-secrets-from-agents"
# Dependency and cache folders. Python virtualenvs are skipped by their pyvenv.cfg, not by name, so a
# folder called env/, dist/, build/, vendor/ or target/ holding a real .env is still scanned.
SKIP_DIRS = {"node_modules", ".git", "__pycache__", ".next", ".nuxt", ".tox", ".mypy_cache", ".pytest_cache"}
MAX_BYTES = 1_000_000

TEMPLATE_SUFFIXES = ("example", "sample", "template", "tmpl", "dist", "defaults", "default", "schema", "test.example")
SSH_KEYS = {"id_rsa", "id_dsa", "id_ecdsa", "id_ed25519", "id_ecdsa_sk", "id_ed25519_sk", "id_xmss"}

# Known token shapes. Used to classify values and to redact excerpts; never printed.
TOKEN_SHAPES = [
    ("GitLab token", r"glpat-[0-9A-Za-z_-]{16,}"),
    ("GitHub token", r"(?:ghp|gho|ghu|ghs|ghr)_[0-9A-Za-z]{20,}|github_pat_[0-9A-Za-z_]{20,}"),
    ("AWS access key id", r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    ("Slack token", r"xox[abposr]-[0-9A-Za-z-]{10,}"),
    ("API secret key", r"\bsk-(?:live_|test_|proj-|ant-)?[0-9A-Za-z_-]{16,}"),
    ("Stripe key", r"\b[rs]k_live_[0-9A-Za-z]{16,}"),
    ("Google API key", r"\bAIza[0-9A-Za-z_-]{35}\b"),
    ("private key", r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    # Any case (POSTGRES://). The scheme is capped at 32 characters, so a long run without :// stays linear.
    ("password in URL", r"(?i:[a-z][a-z0-9+.-]{0,31})://[^/\s:@]*:[^\s@]+@"),
]
TOKEN_RE = re.compile("|".join(f"(?:{p})" for _, p in TOKEN_SHAPES))
LONG_OPAQUE = re.compile(r"[A-Za-z0-9+/_=-]{24,}")

# A key name is secret when one of its _-separated parts is a secret word, so AUTHOR_NAME, KEYBOARD_LAYOUT,
# TOKENIZER_MODEL and NEXTAUTH_URL are not. AUTH counts only as the last part (GITHUB_AUTH, not AUTH_PROVIDER).
SECRET_PARTS = {"KEY", "KEYS", "TOKEN", "TOKENS", "SECRET", "SECRETS", "PASSWORD", "PASSWORDS", "PASSWD", "PWD",
                "PASSPHRASE", "CREDENTIAL", "CREDENTIALS", "DSN", "PAT", "APIKEY", "ACCESSKEY", "SECRETKEY",
                "PRIVATEKEY", "AUTHTOKEN", "ACCESSTOKEN", "CLIENTSECRET"}
# Names that are secret as a whole or as an ending: POSTGRES_DATABASE_URL, AZURE_STORAGE_CONNECTION_STRING.
SECRET_KEY_ENDINGS = ("DATABASE_URL", "DB_URL", "CONNECTION_STRING", "CONN_STR", "CONNECTION_STR", "CONN_STRING")


def secret_name(key: str) -> bool:
    k = key.upper()
    parts = [x for x in re.split(r"[_.-]", k) if x]
    hits = {x for x in parts if x in SECRET_PARTS}
    if hits and hits <= {"KEY", "KEYS"} and {"PUBLIC", "PUBLISHABLE", "PUB"} & set(parts):
        return False  # SSH_PUBLIC_KEY, STRIPE_PUBLISHABLE_KEY: meant to be shared
    # AUTH and PASS count only as the last part: GITHUB_AUTH and SMTP_PASS, not AUTH_PROVIDER or PASS_THROUGH.
    return k.endswith(SECRET_KEY_ENDINGS) or bool(hits) or parts[-1:] in (["AUTH"], ["PASS"])


# Tokens an agent typically needs for a coding task (review, CI, issues). The service name must be a whole part:
# GL_TOKEN and CI_JOB_TOKEN match, GLOBAL_API_KEY and CIPHER_KEY do not.
TASK_TOKEN_NAME = re.compile(r"^(?:GITLAB|GL|GITHUB|GH|BITBUCKET|CI|CIRCLECI|CIRCLE|BUILDKITE|JIRA|LINEAR|SENTRY|NPM|PYPI|CODECOV|VERCEL|"
                             r"NETLIFY)(?:_[A-Z0-9]+)*_(?:TOKEN|KEY|PAT)$", re.I)
PLACEHOLDER = re.compile(r"^$|^(changeme|change_me|change-me|replace_?me|todo|tbd|none|null|nil|xxx+|\*+|\.\.\.|"
                         r"dummy|example|sample|placeholder|secret|password|token|key|test|foo|bar|"
                         r"your(?:[-_ ](?:own|api|secret|secrets|key|keys|token|password|pass|access|auth|app|client|value|here|user|"
                         r"username|name|id|email|account|project|private|public|db|database|github|gitlab|slack|"
                         r"stripe|openai|aws|google))+[-_ ]?[0-9]{0,3}|[a-z_ -]*[-_ ]here|<.*>|\{\{.*\}\}|\$\{.*\}|\$[A-Z_]+|.*example\.com.*)$", re.I)


def finding(check, file, line, found, fix, tool=None):
    out = {"check": check, "file": file, "line": line, "found": found, "fix": fix}
    if tool:
        out["tool"] = tool
    return out


def read(path: Path) -> str:
    """The file's text, cut to its first MAX_BYTES; empty if it can't be read."""
    try:
        with open(path, "rb") as fh:
            return fh.read(MAX_BYTES).decode("utf-8", errors="replace")
    except OSError:
        return ""


def too_large(path: Path) -> bool:
    try:
        return path.stat().st_size > MAX_BYTES
    except OSError:
        return False


def redact(text: str) -> str:
    text = TOKEN_RE.sub("[redacted]", text)
    return LONG_OPAQUE.sub("[redacted]", text)


def walk(repo: Path):
    for root, dirs, files in os.walk(repo):
        rel_root = Path(root).relative_to(repo)
        # Skip build and dependency folders, and copies of this skill (its own text mentions .env).
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS and not (d == SKILL_NAME and "skills" in rel_root.parts)
                   and not os.path.exists(os.path.join(root, d, "pyvenv.cfg"))]  # never raises
        for f in files:
            yield (Path(root) / f).relative_to(repo)


# ---------------------------------------------------------------- gitignore-style matching

def _glob_to_regex(pat: str) -> str:
    out, i = "", 0
    while i < len(pat):
        if pat.startswith("**/", i):
            out += "(?:.*/)?"
            i += 3
        elif pat.startswith("/**", i) and i + 3 == len(pat):
            out += "/.*"
            i += 3
        elif pat.startswith("**", i):
            out += ".*"
            i += 2
        elif pat[i] == "*":
            out += "[^/]*"
            i += 1
        elif pat[i] == "?":
            out += "[^/]"
            i += 1
        elif pat[i] == "[":
            j = pat.find("]", i)
            if j == -1:
                out += re.escape(pat[i])
                i += 1
            else:
                cls = pat[i + 1:j]
                # gitignore negates a class with [!...]; Python regex uses [^...].
                out += "[" + ("^" + cls[1:] if cls.startswith("!") else cls) + "]"
                i = j + 1
        else:
            out += re.escape(pat[i])
            i += 1
    return out


BAD_PATTERNS: set[str] = set()


def gi_match(pattern: str, rel: str, anchored: bool | None = None, parents_only: bool = False) -> bool:
    """Does one gitignore-style pattern match the file at rel (posix, relative)?"""
    pat = pattern.strip()
    if not pat:
        return False
    dir_only = pat.endswith("/")
    pat = pat.rstrip("/")
    if anchored is None:
        anchored = "/" in pat
    pat = pat.lstrip("/")
    try:
        rx = re.compile(_glob_to_regex(pat) + "$")
    except re.error:
        # A malformed class such as [z-a]: match nothing, and report it rather than crash the scan.
        BAD_PATTERNS.add(pattern.strip())
        return False
    parts = rel.split("/")
    # A pattern matches the file itself, or any directory above it.
    candidates = ["/".join(parts[:n]) for n in range(1, len(parts) + 1)]
    if dir_only or parents_only:
        candidates = candidates[:-1]
    for c in candidates:
        if anchored:
            if rx.match(c):
                return True
        elif rx.match(c.split("/")[-1]):
            return True
    return False


def ignore_file_covers(lines: list[str], rel: str) -> bool:
    covered = parent_out = False
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("!"):
            # As in git, a file can't be re-included when a directory above it is excluded.
            if gi_match(line[1:], rel) and not parent_out:
                covered = False
        elif gi_match(line, rel):
            covered = True
            parent_out = parent_out or gi_match(line, rel, parents_only=True)
    return covered


# ---------------------------------------------------------------- git

GIT_TIMEOUTS: list[str] = []


def git(repo: Path, *args: str) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=180,
                              encoding="utf-8", errors="surrogateescape")  # file names need not be UTF-8
    except subprocess.TimeoutExpired:
        GIT_TIMEOUTS.append(next((a for a in args if not a.startswith("-") and "=" not in a), "git"))
        return None
    except OSError:
        return None


def is_git(repo: Path) -> bool:
    r = git(repo, "rev-parse", "--is-inside-work-tree")
    return bool(r and r.returncode == 0 and r.stdout.strip() == "true")


def tracked_files(repo: Path) -> set[str]:
    r = git(repo, "ls-files", "-z")
    return set(r.stdout.split("\0")) - {""} if r and r.returncode == 0 else set()


def committed_paths(repo: Path, rels: list[str]) -> set[str]:
    """Which of these paths were ever committed, in one history walk rather than one per file."""
    if not rels:
        return set()
    # -z: names unquoted even when non-ASCII; --relative: relative to the scanned folder, like rels.
    r = git(repo, "-c", "core.quotePath=false", "log", "--all", "--format=", "--name-only", "-z", "--relative",
            "--", *rels)
    if not (r and r.returncode == 0):
        return set()
    return {x.strip("\n") for x in r.stdout.split("\0")} & set(rels)


def gitignored(repo: Path, rel: str) -> bool:
    r = git(repo, "check-ignore", "-q", "--no-index", rel)
    return bool(r and r.returncode == 0)


# ---------------------------------------------------------------- 1. secret files

def is_template(name: str) -> bool:
    low = name.lower()
    return any(low.endswith("." + s) or low.endswith("_" + s) or low.endswith("-" + s) for s in TEMPLATE_SUFFIXES)


def plausible_key(name: str) -> bool:
    """A key name, not a line of key material: base64 lines can look like NAME=... too."""
    if len(name) > 64:
        return False
    mixed = re.search(r"[a-z]", name) and re.search(r"[A-Z]", name) and re.search(r"\d", name)
    return not (mixed and "_" not in name and len(name) >= 16)


def parse_env(text: str) -> list[tuple[str, str]]:
    out, open_quote, in_block = [], None, False
    for line in text.splitlines():
        if open_quote:  # inside a multi-line quoted value: skip until the closing quote
            if open_quote in line:
                open_quote = None
            continue
        if in_block:  # inside an unquoted -----BEGIN ... -----END block
            in_block = "-----END" not in line
            continue
        if "-----BEGIN" in line and "=" not in line.split("-----BEGIN")[0]:
            in_block = "-----END" not in line
            continue
        m = re.match(r"\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_.-]*)\s*[=:]\s*(.*)$", line)
        if not m or line.lstrip().startswith("#"):
            continue
        val = m.group(2).strip()
        if val and val[0] in "'\"" and val.count(val[0]) == 1:
            open_quote = val[0]  # the value continues on the next lines
            val = val[1:]
            if "-----BEGIN" in val:
                val = "-----BEGIN PRIVATE KEY-----"  # classify the value, never keep key material
        if not plausible_key(m.group(1)):
            continue
        q = re.match(r"""(["'])(.*?)\1(?:\s+#.*)?\s*$""", val)
        if q:  # a quoted value, perhaps followed by a comment: API_KEY="your_key_here" # paste it
            val = q.group(2)
        else:
            val = re.split(r"\s+#", val, maxsplit=1)[0].strip()
        out.append((m.group(1), val))
    return out


def real_secret(key: str, val: str) -> bool:
    # A known token shape is a secret even inside placeholder-looking text.
    if TOKEN_RE.search(val):
        return True
    if PLACEHOLDER.match(val.strip()):
        return False
    return secret_name(key)


def classify(rel: Path, text_of) -> dict | None:
    """Return what kind of secret file this is, or None if it isn't one."""
    name = rel.name
    low = name.lower()
    if low == ".env" or low.startswith(".env.") or low.endswith(".env") or low == ".dev.vars" \
            or low.startswith(".dev.vars."):
        pairs = parse_env(text_of())
        secret_keys = [k for k, v in pairs if real_secret(k, v)]
        return {"kind": "env file", "template": is_template(name), "key_names": [k for k, _ in pairs],
                "secret_keys": secret_keys}
    if low == ".envrc":
        pairs = parse_env(text_of())
        secret_keys = [k for k, v in pairs if real_secret(k, v)]
        return {"kind": "env file", "template": False, "key_names": [k for k, _ in pairs],
                "secret_keys": secret_keys} if secret_keys else None
    if low in SSH_KEYS:
        return {"kind": "ssh private key"}
    if low == "master.key" or (low.endswith(".key") and rel.parent.name == "credentials"
                               and "config" in rel.parts):
        return {"kind": "rails master key"}
    if low == "secrets.toml":
        return {"kind": "secrets file"}
    if low == "local.settings.json":
        return {"kind": "local settings"}
    if low.endswith((".pem", ".key")):
        return {"kind": "private key"} if "PRIVATE KEY" in text_of()[:4096] else None
    if low.endswith((".p12", ".pfx", ".jks", ".keystore")):
        return {"kind": "key store"}
    if low == "credentials.json" or low == "client_secret.json" or low.startswith("client_secret_"):
        return {"kind": "credentials file"}
    if low.endswith(".json"):
        t = text_of()
        if '"service_account"' in t and '"private_key"' in t:
            return {"kind": "service account key"}
    if low == "credentials" and rel.parent.name in (".aws",):
        return {"kind": "cloud credentials"}
    if low in (".npmrc", ".yarnrc.yml"):
        t = text_of()
        for m in re.finditer(r"(_authToken|_auth|_password|npmAuthToken)\s*[=:]\s*['\"]?([^\s'\"]+)", t):
            if not PLACEHOLDER.match(m.group(2)):
                return {"kind": "package registry token"}
        return None
    if low == ".pypirc":
        for m in re.finditer(r"^\s*password\s*[=:]\s*(\S+)", text_of(), re.M):
            if not PLACEHOLDER.match(m.group(1)):
                return {"kind": "package registry token"}
        return None
    if low in (".netrc", "_netrc"):
        return {"kind": "login file"} if re.search(r"\bpassword\s+\S+", text_of()) else None
    if low == ".git-credentials":
        return {"kind": "git credentials"}
    if low.endswith((".tfstate", ".tfstate.backup")):
        return {"kind": "terraform state"}
    return None


def find_secret_files(repo: Path, in_git: bool) -> list[dict]:
    tracked = tracked_files(repo) if in_git else set()
    out = []
    for rel in walk(repo):
        info = classify(rel, lambda r=rel: read(repo / r))
        if not info:
            continue
        p = rel.as_posix()
        info = {"file": p, **info}
        try:
            if (repo / rel).stat().st_size > MAX_BYTES:
                # Still a secret file by its name, so every access check applies; its keys were not read.
                info["too_large_to_read"] = True
        except OSError:
            pass
        if in_git:
            info["tracked"] = p in tracked
            info["gitignored"] = gitignored(repo, p)
        else:
            info["tracked"] = info["gitignored"] = info["in_git_history"] = None
        out.append(info)
    if in_git:
        past = committed_paths(repo, [f["file"] for f in out if not f["tracked"]])
        for f in out:
            f["in_git_history"] = f["tracked"] or f["file"] in past
    return sorted(out, key=lambda f: f["file"])


def protected(f: dict) -> bool:
    """Secret files worth guarding: everything except templates holding only placeholders."""
    return not (f.get("template") and not f.get("secret_keys"))


def check_git(files: list[dict], in_git: bool) -> list[dict]:
    out = []
    for f in files:
        if f.get("template"):
            if f.get("secret_keys"):
                # Templates are meant to be committed, so tracked/not_ignored don't apply; say if values reached git.
                in_git_now = bool(f.get("tracked") or f.get("in_git_history"))
                out.append(finding("template_has_values", f["file"], None,
                                   f"a template file holds real-looking values for: {', '.join(f['secret_keys'])}"
                                   + ("; it is in git, so they are exposed" if in_git_now else ""),
                                   "replace each value with a placeholder" + ("; rotate those secrets: they are in "
                                   "git history" if in_git_now else "; if the file was ever shared, rotate them")))
            continue
        if not in_git:
            continue
        if f["tracked"]:
            out.append(finding("tracked", f["file"], None, f"{f['kind']} is committed to git",
                               "stop tracking it (`git rm --cached`), gitignore it, and rotate every secret in "
                               "it: removing it from git does not undo the exposure"))
        elif f["in_git_history"]:
            out.append(finding("in_history", f["file"], None, f"{f['kind']} was committed in the past",
                               "rotate every secret it held; it is still in git history"))
        if not f["gitignored"]:
            out.append(finding("not_ignored", f["file"], None, f"{f['kind']} is not covered by .gitignore",
                               f"add `{claude_pattern(f)}` to .gitignore"))
    return out


# ---------------------------------------------------------------- 2. agent read access

def load_json(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def claude_rule_matches(content: str, rel: str, repo: Path) -> bool:
    """Does Read(content) cover the project file at rel? Per code.claude.com/docs/en/permissions."""
    c = content.strip()
    if c in ("", "**", "./**", "/**", "**/*"):
        return True
    if c in ("*", "./*", "/*"):
        # `*` stays within one path segment: only files directly in the project root.
        return "/" not in rel
    if c.startswith("//"):
        return gi_match(c[2:], (repo / rel).resolve().as_posix().lstrip("/"), anchored=True)
    if c.startswith("~/"):
        home = Path.home().as_posix().lstrip("/")
        return gi_match(home + "/" + c[2:], (repo / rel).resolve().as_posix().lstrip("/"), anchored=True)
    if c.startswith("./"):
        # Anchored at the project root. (Treated as anchored even for a bare filename,
        # so a nested copy is reported as uncovered rather than assumed safe.)
        return gi_match(c[2:], rel, anchored=True)
    if c.startswith("/"):
        return gi_match(c[1:], rel, anchored=True)
    return gi_match(c, rel)


def claude_read_denied(rules: list[str], rel: str, repo: Path) -> bool:
    denied = False
    for r in rules:
        if r == "Read":
            return True
        m = re.fullmatch(r"Read\((.*)\)", r)
        if not m:
            continue
        content = m.group(1)
        if content.startswith("!"):
            if denied and claude_rule_matches(content[1:], rel, repo):
                denied = False
        elif claude_rule_matches(content, rel, repo):
            denied = True
    return denied


def bash_rule_matches(content: str, cmd: str) -> bool:
    c = content.strip()
    if c in ("", "*"):
        return True
    if c.endswith(":*"):
        c = c[:-2] + " *"
    rx = "".join(".*" if ch == "*" else re.escape(ch) for ch in c)
    if re.fullmatch(rx, cmd):
        return True
    # "A * at the end, with a space before it, also matches the bare command" (only wildcard).
    return c.endswith(" *") and c.count("*") == 1 and cmd == c[:-2]


ENV_DUMPS = ["env", "printenv", "printenv AWS_SECRET_ACCESS_KEY"]
CLAUDE_SETTINGS = [".claude/settings.json", ".claude/settings.local.json"]


def check_claude(repo: Path, files: list[dict], needed: bool) -> tuple[list, dict]:
    out, deny_by_file = [], {}
    for s in CLAUDE_SETTINGS:
        data = load_json(repo / s)
        if data is None:
            if (repo / s).exists():
                out.append(finding("claude_settings_invalid", s, None, "settings file is not valid JSON, so "
                                   "Claude Code skips it and none of its deny rules apply",
                                   "fix the JSON (no comments, no trailing commas)", tool="claude_code"))
            continue
        perms = data.get("permissions") if isinstance(data, dict) else None
        deny = perms.get("deny") if isinstance(perms, dict) else None
        if not isinstance(data, dict) or (perms is not None and not isinstance(perms, dict)) \
                or (deny is not None and not isinstance(deny, list)):
            out.append(finding("claude_settings_invalid", s, None, "settings file is valid JSON but not the "
                               "expected shape (an object whose `permissions.deny` is a list), so its deny rules "
                               "could not be read", "make it `{\"permissions\": {\"deny\": [...]}}`",
                               tool="claude_code"))
            continue
        deny = deny or []
        deny_by_file[s] = [r for r in deny if isinstance(r, str)]
    rules = [r for s in CLAUDE_SETTINGS for r in deny_by_file.get(s, [])]
    shared = deny_by_file.get(".claude/settings.json", [])
    status = {"settings_files": sorted(deny_by_file), "read_denied": {}, "env_dump_denied": {}}

    if (repo / ".claudeignore").exists():
        out.append(finding("claudeignore", ".claudeignore", None,
                           "Claude Code does not read .claudeignore; its entries have no effect",
                           "move its entries into `Read(...)` deny rules in .claude/settings.json",
                           tool="claude_code"))
    for f in files:
        if not protected(f):
            continue
        ok = claude_read_denied(rules, f["file"], repo)
        status["read_denied"][f["file"]] = ok
        if not ok:
            out.append(finding("claude_read", f["file"], None,
                               "Claude Code can read this file: no `Read(...)` deny rule covers it",
                               f"add `Read({claude_pattern(f)})` to permissions.deny in .claude/settings.json",
                               tool="claude_code"))
        elif not claude_read_denied(shared, f["file"], repo):
            out.append(finding("claude_read_local_only", f["file"], None,
                               "only .claude/settings.local.json denies this file, which protects only this "
                               "machine's user", "add the same rule to the shared .claude/settings.json",
                               tool="claude_code"))
    for cmd in ENV_DUMPS:  # always reported in status; a finding only when there is something to protect
        status["env_dump_denied"][cmd] = any(r in ("Bash", "Bash(*)") or
                                             (re.fullmatch(r"Bash\((.*)\)", r) and bash_rule_matches(r[5:-1], cmd))
                                             for r in rules)
    if needed:
        missing = [c for c, ok in status["env_dump_denied"].items() if not ok]
        if missing:
            out.append(finding("claude_env_dump", ".claude/settings.json", None,
                               "nothing stops Claude Code from printing the shell environment: "
                               + ", ".join(f"`{c}`" for c in missing) + " would run",
                               "add `Bash(env)` and `Bash(printenv *)` to permissions.deny", tool="claude_code"))
    return out, status


def claude_pattern(f: dict) -> str:
    """The pattern to suggest for a secret file, the same in .gitignore, deny rules and ignore files."""
    name = Path(f["file"]).name
    if f["kind"] == "env file":
        return ".env" if name == ".env" else ".env.*" if name.startswith(".env.") else "*.env" \
            if name.endswith(".env") else ".dev.vars*" if name.startswith(".dev.vars") else name
    for ext in (".pem", ".key", ".tfstate"):
        if name.endswith(ext):
            return "*" + ext
    return name


def cursor_in_use(repo: Path) -> bool:
    return any((repo / p).exists() for p in (".cursor", ".cursorignore", ".cursorrules", ".cursorindexingignore"))


# From cursor.com/docs/context/ignore-files: ignored by default, plus everything in .gitignore.
CURSOR_DEFAULTS = [".env*"]


def check_cursor(repo: Path, files: list[dict]) -> tuple[list, dict]:
    lines = read(repo / ".cursorignore").splitlines()
    out, status = [], {"cursorignore": (repo / ".cursorignore").exists(), "read_blocked": {}}
    for f in files:
        if not protected(f):
            continue
        rel = f["file"]
        default = any(gi_match(p, rel) for p in CURSOR_DEFAULTS) or bool(f.get("gitignored"))
        reopened = any(l.strip().startswith("!") and gi_match(l.strip()[1:], rel) for l in lines)
        ok = (default and not reopened) or ignore_file_covers(lines, rel)
        status["read_blocked"][rel] = ok
        if not ok:
            why = ("a `!` line in .cursorignore re-includes it" if reopened
                   else "it is neither gitignored, nor in Cursor's default list, nor in .cursorignore")
            out.append(finding("cursor_read", rel, None, f"Cursor's agent can read this file: {why}",
                               f"add `{claude_pattern(f)}` to .cursorignore" + (" and remove the `!` line"
                                                                               if reopened else ""),
                               tool="cursor"))
    return out, status


def gemini_in_use(repo: Path) -> bool:
    return any((repo / p).exists() for p in (".gemini", "GEMINI.md", ".geminiignore"))


def check_gemini(repo: Path, files: list[dict]) -> tuple[list, dict]:
    lines = read(repo / ".geminiignore").splitlines()
    out, status = [], {"geminiignore": (repo / ".geminiignore").exists(), "listed": {}}
    for f in files:
        if not protected(f):
            continue
        ok = ignore_file_covers(lines, f["file"])
        status["listed"][f["file"]] = ok
        if not ok:
            out.append(finding("gemini_read", f["file"], None, "not listed in .geminiignore",
                               f"add `{claude_pattern(f)}` to .geminiignore and restart Gemini CLI",
                               tool="gemini_cli"))
    return out, status


def codex_user_config() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "config.toml"


def codex_denies(cfg) -> list[str] | None:
    """Deny globs in every permission profile's :workspace_roots; None if the config has the wrong shape."""
    perms = cfg.get("permissions", {}) if isinstance(cfg, dict) else None
    if not isinstance(perms, dict):
        return None
    out = []
    for prof in perms.values():
        fs = prof.get("filesystem", {}) if isinstance(prof, dict) else None
        roots = fs.get(":workspace_roots", {}) if isinstance(fs, dict) else None
        if not isinstance(roots, dict):
            return None
        out += [k for k, v in roots.items() if v == "deny" and isinstance(k, str)]
    return out


def codex_active(cfgs: list[dict]) -> tuple[str | None, bool]:
    """The profile named by default_permissions (project config first), and whether sandbox_mode is set anywhere."""
    name = next((c.get("default_permissions") for c in cfgs if isinstance(c.get("default_permissions"), str)), None)
    return name, any("sandbox_mode" in c for c in cfgs)


def check_codex(repo: Path, files: list[dict]) -> tuple[list, dict]:
    # SKILL.md suggests the user-level config, so read it as well as the project's.
    user_label = "$CODEX_HOME/config.toml" if os.environ.get("CODEX_HOME") else "~/.codex/config.toml"
    configs = [(".codex/config.toml", repo / ".codex" / "config.toml"), (user_label, codex_user_config())]
    envs = [f["file"] for f in files if protected(f) and f.get("kind") == "env file"]
    status = {"project_config": configs[0][1].exists(), "user_config": configs[1][1].exists(), "read_denied": {}}
    if not envs:
        return [], status
    out, parsed = [], []
    for label, path in configs:
        if not path.exists():
            continue
        try:
            cfg = tomllib.loads(read(path))
        except tomllib.TOMLDecodeError:
            cfg = None
        if cfg is None or codex_denies(cfg) is None:
            out.append(finding("codex_config_invalid", label, None, "Codex config is not valid TOML or its "
                               "`permissions` tables have an unexpected shape, so its deny rules could not be read",
                               "fix the file; profiles go under `[permissions.<name>.filesystem.\":workspace_roots\"]`",
                               tool="codex"))
        else:
            parsed.append(cfg)
    active, sandbox_mode = codex_active(parsed)
    status["active_profile"], status["sandbox_mode"] = active, sandbox_mode
    denies = []
    if active and not sandbox_mode:
        for cfg in parsed:
            prof = (cfg.get("permissions") or {}).get(active)
            if isinstance(prof, dict):
                denies += codex_denies({"permissions": {active: prof}}) or []
    if sandbox_mode:
        out.append(finding("codex_sandbox_mode", None, None, "`sandbox_mode` is set in a Codex config, so Codex uses "
                           "it instead of permission profiles and no deny rule applies",
                           "remove `sandbox_mode` and use a permission profile (see SKILL.md, Codex)", tool="codex"))
    for rel in envs:
        # Each env file must be covered by a deny glob; a rule for `.env.example` alone does not cover `.env`.
        ok = any(gi_match(k, rel, anchored=True) for k in denies)
        status["read_denied"][rel] = ok
        if not ok:
            have = [label for label, path in configs if path.exists()]
            where = (f"no active permission profile (`default_permissions`) in {' or '.join(have)}" if have else
                     f"there is no .codex/config.toml or {user_label}, so no permission profile")
            out.append(finding("codex_read", rel, None, f"{where} denies this file to Codex's sandboxed commands",
                               f"add `\"**/{claude_pattern({'file': rel, 'kind': 'env file'})}\" = \"deny\"` "
                               "to a permission profile (see SKILL.md, Codex)", tool="codex"))
    return out, status


def copilot_in_use(repo: Path) -> bool:
    return (repo / ".github" / "copilot-instructions.md").exists() or (repo / ".github" / "instructions").is_dir()


# ---------------------------------------------------------------- 3. instruction files

INSTRUCTION_NAMES = {"agents.md", "claude.md", "claude.local.md", "gemini.md", ".cursorrules", ".windsurfrules",
                     "copilot-instructions.md", "skill.md", "agent.md"}
# Secret-file names as instructions write them: the same kinds classify() reports.
# Dotted prefixes (prod.env, app.credentials.json, import.meta.env) come from the leading (?:[\w-]+\.)*, and
# a match may start only where a dotted run starts, so a long a.a.a... line is scanned once, not once per dot.
SECRET_FILE_NAMES = (r"(?:[\w-]+\.)*(?:[\w-]*\.env(?:\.[\w-]+)*|\.envrc|\.dev\.vars(?:\.[\w-]+)?|credentials\.json|"
                     r"client_secret[\w-]*\.json|[\w-]*service[-_]account[\w-]*\.json|"
                     r"id_(?:rsa|dsa|ecdsa|ed25519|xmss)(?:_sk)?|[\w-]+\.(?:pem|key|p12|pfx|jks|keystore|tfstate)|"
                     r"secrets\.toml|local\.settings\.json|\.npmrc|\.pypirc|_?netrc|\.netrc|\.git-credentials|"
                     r"\.aws/credentials)")
SECRET_REF = re.compile(rf"(?<![\w.-])({SECRET_FILE_NAMES})(?![\w-])", re.I)
# In prose, `process.env` / `process.env.TOKEN` / `import.meta.env.KEY` is the JavaScript object, not a file.
# Only references are excused; a command on it (`cat process.env`) is still flagged.
NOT_FILES = re.compile(r"^(process|import\.meta|meta)\.env(\.[A-Za-z_]\w*)?$", re.I)


def code_ref(line: str, r: re.Match) -> bool:
    """process.env[.NAME], or meta.env[.NAME] only as part of import.meta.env."""
    name = r.group(1)
    if not NOT_FILES.match(name):
        return False
    low = name.lower()
    return low.startswith(("process", "import.meta")) or line[:r.start()].lower().endswith("import.")
USE_VERB = re.compile(r"\b(read|reads|reading|use|uses|using|open|load|loads|source|cat|print|echo|show|take|"
                      r"grab|get|fetch|pull|look up|find|copy the|paste|from|(?:is|are|lives?|stored|kept|found|"
                      r"located|saved)\s+in|look\s+in|check)\b", re.I)
SECRET_WORD = re.compile(r"\b(token|tokens|key|keys|secret|secrets|password|passwords|credential|credentials|"
                         r"api[ _-]?key|pat)\b", re.I)
_SECRET_FILE = rf"(?P<file>{SECRET_FILE_NAMES})(?![\w-])"
READERS = (r"cat|tac|nl|less|more|head|tail|source|bat|type|grep|rg|sed|awk|cut|sort|strings|od|xxd|hexdump|base64|"
           r"dotenv|python3?|node|ruby|perl|php|deno|bun|git")
# Commands that create, list or delete a file without reading what is in it.
NOT_READERS = {"touch", "rm", "ls", "chmod", "chown", "mkdir", "ln", "echo", "printf", "stat"}
# Copies read their source: `cp .env /tmp/x` copies the secrets, `cp .env.example .env` does not.
COPIERS = {"cp", "mv", "scp", "rsync", "install"}
# git prints a file's contents only with some subcommands (`git -C repo show HEAD:.env`), not `git rm --cached .env`.
GIT_PRINTS = re.compile(r"\bgit\s+(?:-[Cc]\s+\S+\s+|--?[\w-]+(?:=\S+)?\s+)*(show|cat-file|diff|log|grep|blame|archive)\b",
                        re.I)


def not_reading(m: re.Match) -> bool:
    verb, target = cmd_parts(m)
    verb = verb.lower()
    if verb in COPIERS:
        args = [a for a in m.group(0).strip("`").split()[1:] if not a.startswith("-")]
        return not (args and args[0].strip("`'\"").endswith(target))  # only the first argument is read
    return verb in NOT_READERS or (verb == "git" and not GIT_PRINTS.search(m.group(0)))
COMMAND_ON_SECRET = re.compile(
    # A known file reader anywhere on the line,
    # up to 8 arguments, then the file, perhaps quoted or with a path: cat `.env`, cat ./config/prod.env.
    # (Bounded so a long line of reader words cannot make the scan quadratic.)
    rf"\b(?P<cmd>{READERS})\s+(?:[^\s;&|]+\s+){{0,8}}?[`'\"]?(?:[^\s`'\";&|]*[/:\\])?" + _SECRET_FILE
    # any command inside backticks whose arguments name a secret file,
    + r"|`(?P<cmd2>[a-z][\w.-]*)\s+(?:[^\s`]+\s+){0,8}?['\"]?(?:[^\s`'\"]*[/:\\])?"  # a path (/ or \\), or git's REV:path
    + _SECRET_FILE.replace("?P<file>", "?P<file2>")
    # or the shell's `. .env`.
    + r"|(?:^|[\s`;&|(])(?P<dot>\.)\s+\S*?(?P<file3>\.env(?:\.[\w-]+)*)(?![\w-])", re.I)
ENV_DUMP = re.compile(
    r"`\s*(?P<a>env|printenv(?:\s+\w+)?|export\s+-p|set)\s*`|^\s*(?:\$\s*)?(?P<b>env|printenv)\s*$|"
    r"\b(?P<c>printenv)\b|"
    # the environment piped to a filter: `env | grep TOKEN`, run set | grep KEY.
    r"(?:`\s*|^\s*(?:\$\s*)?|\b(?:run|execute)\s+|[;&]\s*)(?P<g>env|set|export(?:\s+-p)?)\s*\||"
    # "run env and look for the token": env as a command in prose.
    r"\b(?:run|execute|type|call)\s+(?P<f>env)\b(?=\s*(?:$|[.,;:!?)]|(?:and|then|to|or|first|again|if)\b))|"
    # "print the (shell) environment (variables)": environment as the whole object, not "environment name".
    r"\b(?P<d>print|dump|show|list|output|echo|display)\b[^.;\n]{0,30}\b(?:the\s+)?(?:shell\s+)?environment"
    r"(?:\s+variables)?(?=\s*(?:$|[.,;:!?)`]|(?:and|to|or|if|when|so|then|into|in|for|first)\b))|"
    r"\b(?P<e>echo)\s+\"?\$\{?(?P<var>[A-Z_]*(TOKEN|KEY|SECRET|PASSWORD)[A-Z_]*)",
    re.I | re.M)


NEGATED = re.compile(r"\b(never|don't|do not|must not|mustn't|should not|shouldn't|not allowed to|avoid)\b", re.I)


# A forbidding word guards only its own clause. Clauses end at sentence punctuation, commas, and joiners:
# "Never print secrets and run `cat .env`", "Never print the env, just read .env" still say to read .env.
CLAUSE_BREAK = re.compile(r"[.;!?](?=\s|$)|,|\b(?:but|instead|and|just|simply|only)\b", re.I)


@functools.lru_cache(maxsize=64)
def _breaks(line: str) -> list[int]:
    return [b.end() for b in CLAUSE_BREAK.finditer(line)]


def clause_start(line: str, pos: int) -> int:
    ends = _breaks(line)
    i = bisect.bisect_right(ends, pos) - 1
    return ends[i] if i >= 0 else 0


def negated(line: str, m: re.Match) -> bool:
    """A clause that forbids the action ("Never read .env") is a guard, not an instruction to do it.
    Only the clause holding the match counts: "Never print secrets; use the token in .env" is not a guard."""
    return bool(NEGATED.search(line[clause_start(line, m.start()):m.start()]))


def first_live(matches, line: str, skip=lambda m: False):
    """The first match that is not negated in its own clause (and not skipped)."""
    return next((m for m in matches if not skip(m) and not negated(line, m)), None)


def cmd_parts(m: re.Match) -> tuple[str, str]:
    if m.group("dot"):
        return ".", m.group("file3")
    if m.group("cmd2"):
        return m.group("cmd2"), m.group("file2")
    return m.group("cmd"), m.group("file")


KNOWN_FILES = {".env", ".envrc", "credentials.json", "client_secret.json", "id_rsa", "id_dsa", "id_ecdsa",
               "id_ed25519", "id_xmss", ".npmrc", ".pypirc", ".netrc", "_netrc", ".git-credentials", "credentials"}
KNOWN_ENV_SUFFIXES = {"local", "development", "dev", "production", "prod", "staging", "stage", "test", "ci", "preview"}
KNOWN_VERBS = set(READERS.split("|")) | {"python", "python3", "git"} | COPIERS


def file_label(name: str) -> str:
    """A captured file name can hold anything (`.env.glpat-...`): print it only if it is a well-known name."""
    base = Path(name).name.lower()
    if base in KNOWN_FILES or (base.startswith(".env.") and base[5:] in KNOWN_ENV_SUFFIXES):
        return base
    if ".env" in base:
        return "an env file"
    for ext in (".pem", ".key", ".p12", ".pfx", ".jks", ".keystore", ".tfstate"):
        if base.endswith(ext):
            return f"a {ext} file"
    return "a secret file"


def verb_label(verb: str) -> str:
    if verb == ".":
        return "source"  # the shell's `. .env`
    return verb.lower() if verb.lower() in KNOWN_VERBS else "a command"


def dump_label(m: re.Match) -> str:
    """The trigger words only; never the text around them."""
    if m.group("var"):
        return f"echo ${m.group('var')}"
    if m.group("d"):
        return f"{m.group('d').lower()} ... environment"
    if m.group("f"):
        return "env"
    if m.group("g"):
        return re.sub(r"\s+", " ", m.group("g").lower()) + " | ..."
    # Only the command word: never the argument after it (`printenv <anything>`).
    return re.sub(r"\s+", " ", (m.group("a") or m.group("b") or m.group("c")).strip()).split(" ")[0] \
        if not (m.group("a") or "").lower().startswith("export") else "export -p"


def instruction_files(repo: Path) -> list[Path]:
    out = []
    for rel in walk(repo):
        p = rel.as_posix().lower()
        if rel.name.lower() in INSTRUCTION_NAMES:
            out.append(rel)
        elif p.startswith(".cursor/rules/") or p.startswith(".github/instructions/") \
                or p.startswith(".claude/commands/") or p.startswith(".claude/agents/") \
                or p.startswith(".gemini/") and p.endswith(".md"):
            out.append(rel)
    return sorted(out)


def check_instructions(repo: Path, secret_names: set[str]) -> tuple[list, list[str], set[str], set[str]]:
    """Findings, files scanned, secret key names the files mention, secret file names they point at."""
    out, scanned, keys_named, pointed = [], [], set(), set()
    for rel in instruction_files(repo):
        p = rel.as_posix()
        text = read(repo / rel)
        if too_large(repo / rel):
            out.append(finding("instruction_file_too_large", p, None,
                               f"the file is over {MAX_BYTES // 1_000_000} MB; only its first {MAX_BYTES // 1_000_000} MB "
                               "were checked, and the agent may still read the rest",
                               "check the rest by hand; an instruction file this large is unusual"))
        if not text:
            continue
        scanned.append(p)
        for n, line in enumerate(text.splitlines(), 1):
            for kind, pattern in TOKEN_SHAPES:
                if re.search(pattern, line):
                    out.append(finding("secret_in_instructions", p, n,
                                       f"the instruction file itself contains a {kind}",
                                       "remove it from the file and rotate it"))
                    break
            for k in secret_names:
                if re.search(rf"\b{re.escape(k)}\b", line):
                    keys_named.add(k)
            refs = [r for r in SECRET_REF.finditer(line) if not is_template(r.group(1)) and not negated(line, r)
                    and not code_ref(line, r)]
            cmd = first_live(COMMAND_ON_SECRET.finditer(line), line, lambda m: is_template(cmd_parts(m)[1])
                             or not_reading(m))
            if cmd:
                verb, target = cmd_parts(cmd)
                pointed.add((rel.parent.as_posix(), target))
                out.append(finding("instruction_reads_secret", p, n,
                                   f"tells the agent to run `{verb_label(verb)}` on {file_label(target)}",
                                   "remove the line; give the agent a task-scoped token instead (SKILL.md, step 5)"))
            elif refs and USE_VERB.search(line) and SECRET_WORD.search(line):
                pointed.update((rel.parent.as_posix(), r.group(1)) for r in refs)
                out.append(finding("instruction_points_at_secret", p, n,
                                   f"points the agent at {file_label(refs[0].group(1))} for a secret",
                                   "replace with a task-scoped token the user creates (SKILL.md, step 5)"))
            dump = first_live(ENV_DUMP.finditer(line), line)
            if dump:
                out.append(finding("instruction_dumps_env", p, n,
                                   f"tells the agent to print the environment or a secret (`{dump_label(dump)}`)",
                                   "remove the line; if a value is needed, inject it only into the one command"))
    return out, scanned, keys_named, pointed


# ---------------------------------------------------------------- 4. mixed-purpose files

def is_pointed_at(file: str, pointed: set[tuple[str, str]]) -> bool:
    """A reference with a path matches that path; a bare name matches the file at the root or next to the
    instruction file that names it."""
    for where, ref in pointed:
        ref = ref.replace("\\", "/").lstrip("./") if "/" in ref or "\\" in ref else ref
        if "/" in ref:
            if file == ref or file.endswith("/" + ref):
                return True
        elif Path(file).name == ref and str(Path(file).parent) in (".", where):
            return True
    return False


def check_mixed(files: list[dict], pointed: set[tuple[str, str]], keys_named: set[str]) -> list[dict]:
    out = []
    for f in files:
        if f.get("kind") != "env file" or f.get("template"):
            continue
        keys = f.get("secret_keys") or []
        task = [k for k in keys if k in keys_named or TASK_TOKEN_NAME.search(re.sub(r"[-.]", "_", k))]
        others = [k for k in keys if k not in task]
        is_pointed = is_pointed_at(f["file"], pointed)
        # Mixed: the agent needs one token from this file, and the file holds other secrets too.
        # If the agent is told to read the file but no key is named, it gets every key: two or more is mixed.
        if (task and others) or (is_pointed and not task and len(others) > 1):
            out.append(finding("mixed_secret_file", f["file"], None,
                               "one file holds what the agent's task needs ("
                               + (", ".join(task) or "the agent is told to read this file")
                               + ") and secrets the task does not need (" + ", ".join(others) + ")",
                               "give the agent its own task-scoped token, kept outside this file; move the other "
                               "secrets out of the project (SKILL.md, steps 5-6)"))
    return out


# ---------------------------------------------------------------- main

def main(repo_arg: str) -> int:
    repo = Path(repo_arg).resolve()
    if not repo.is_dir():
        print(f"check_secrets.py: {repo_arg} is not a directory; give the project folder", file=sys.stderr)
        return 2
    in_git = is_git(repo)
    files = find_secret_files(repo, in_git)
    secret_names = {k for f in files for k in f.get("secret_keys", [])}
    instr, scanned, keys_named, pointed = check_instructions(repo, secret_names)
    guarded = [f for f in files if protected(f)]
    needed = bool(guarded) or bool(instr)

    findings = check_git(files, in_git)
    claude, claude_status = check_claude(repo, files, needed)
    findings += claude
    tools = {"claude_code": claude_status}
    if cursor_in_use(repo):
        c, tools["cursor"] = check_cursor(repo, files)
        findings += c
    if gemini_in_use(repo):
        g, tools["gemini_cli"] = check_gemini(repo, files)
        findings += g
    if (repo / ".codex").exists() or codex_user_config().exists():  # Codex set up for this project or this user
        c, tools["codex"] = check_codex(repo, files)
        findings += c
    if copilot_in_use(repo) and guarded:
        tools["copilot"] = {"note": "Copilot content exclusion is set in the repository's GitHub settings, "
                                    "not in a file, so this script cannot see it"}
    findings += instr
    findings += check_mixed(files, pointed, keys_named)
    if GIT_TIMEOUTS:
        findings.append(finding("git_check_incomplete", None, None,
                                f"git timed out ({', '.join(sorted(set(GIT_TIMEOUTS)))}), so tracked, gitignored and "
                                "history results may be missing", "re-run on a faster disk or check `git log --all -- "
                                "<file>` by hand for each secret file"))
    for pat in sorted(BAD_PATTERNS):
        findings.append(finding("invalid_pattern", None, None,
                                f"the ignore or permission pattern `{redact(pat)}` is not a valid glob, so this "
                                "check treated it as matching nothing; the tool may reject or ignore it too",
                                "fix the pattern (for example an empty or reversed `[...]` range)"))

    json.dump({
        "repo": str(repo),
        "git": in_git,
        "secret_files": files,
        "instruction_files_scanned": scanned,
        "agent_tools": tools,
        "findings": findings,
        "not_checked": "Values are never printed. User-level and managed settings (~/.claude/settings.json, "
                       "Cursor's global ignore list) are not read (the Codex user config, $CODEX_HOME/config.toml or else ~/.codex/config.toml, is); neither are Copilot "
                       "content exclusions, which live in GitHub settings. Secrets already in the shell "
                       "environment, and other ways an agent with a shell can read files, are not detected.",
    }, sys.stdout, indent=2)
    print()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "."))
