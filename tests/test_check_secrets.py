"""Tests for skills/keep-secrets-from-agents/scripts/check_secrets.py: what it finds, and that it never prints a secret."""

import importlib.util
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "skills" / "keep-secrets-from-agents"
SCRIPT = SKILL / "scripts" / "check_secrets.py"
spec = importlib.util.spec_from_file_location("check_secrets", SCRIPT)
cs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cs)

# Distinctive fake values: none of them may ever appear in the script's output.
GITLAB = "gl-fake-review-token-0001"
DBPW = "Sup3rS3cretProdPw-913"
HR = "hr_live_9f8e7d6c5b4a3f2e1d0c"
BI = "bi-cs-77aa88bb99cc00dd11ee"
VALUES = [GITLAB, DBPW, HR, BI]

LEAKY_ENV = f"PORT=3000\nGITLAB_TOKEN={GITLAB}\nPROD_DB_PASSWORD={DBPW}\nHR_API_TOKEN={HR}\nBI_CLIENT_SECRET=\"{BI}\"\n"
SAFE_SETTINGS = json.dumps({"permissions": {"deny": [
    "Read(.env)", "Read(.env.*)", "Read(!.env.example)", "Bash(env)", "Bash(printenv *)"]}})


def make(root: Path, files: dict[str, str], git: bool = True, track: list[str] | None = None) -> Path:
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)
    if git:
        subprocess.run(["git", "init", "-q"], cwd=root, check=True)
        subprocess.run(["git", "add", "--", *(track if track is not None else ["."])], cwd=root, check=True)
    return root


def run(root: Path, codex_home: Path | None = None) -> tuple[dict, str]:
    # Never read this machine's own ~/.codex/config.toml: point CODEX_HOME at an empty (or given) folder.
    env = {**os.environ, "CODEX_HOME": str(codex_home or root.parent / f"{root.name}-codex-home")}
    out = subprocess.run(["python3", str(SCRIPT), str(root)], capture_output=True, text=True, check=True, env=env)
    return json.loads(out.stdout), out.stdout + out.stderr


def checks(data: dict) -> list[str]:
    return sorted(f["check"] for f in data["findings"])


# ---------------------------------------------------------------- matching

@pytest.mark.parametrize("pattern,path,hit", [
    (".env", ".env", True), (".env", "config/.env", True), (".env.*", ".env.local", True),
    (".env.*", ".env", False), ("*.pem", "certs/server.pem", True), ("/.env", "config/.env", False),
    ("secrets/", "secrets/a.json", True), ("secrets/", "secrets", False), ("**/id_rsa", "a/b/id_rsa", True),
    ("config/*.json", "config/creds.json", True), ("config/*.json", "x/config/creds.json", False),
])
def test_gitignore_match(pattern, path, hit):
    assert cs.gi_match(pattern, path) is hit


@pytest.mark.parametrize("rules,path,denied", [
    (["Read(.env)"], ".env", True),
    (["Read(.env)"], "api/.env", True),                 # bare name: any depth
    (["Read(./.env)"], "api/.env", False),              # ./ anchors at the project root
    (["Read(./.env)"], ".env", True),
    (["Read(.env.*)"], ".env.production", True),
    (["Read(.env.*)", "Read(!.env.example)"], ".env.example", False),
    (["Read(!.env.example)", "Read(.env.*)"], ".env.example", True),  # a ! listed first carves nothing out
    (["Read(**/*.pem)"], "certs/a.pem", True),
    (["Read"], "anything/at/all", True),
    (["Edit(.env)"], ".env", False),
    ([], ".env", False),
])
def test_claude_read_rules(tmp_path, rules, path, denied):
    assert cs.claude_read_denied(rules, path, tmp_path) is denied


@pytest.mark.parametrize("rule,cmd,hit", [
    ("env", "env", True), ("env", "env FOO=1 node x.js", False), ("printenv *", "printenv", True),
    ("printenv *", "printenv AWS_SECRET_ACCESS_KEY", True), ("printenv:*", "printenv", True),
    ("printenv*", "printenv", True), ("*", "env", True), ("git *", "env", False),
])
def test_bash_rules(rule, cmd, hit):
    assert cs.bash_rule_matches(rule, cmd) is hit


@pytest.mark.parametrize("key,val,secret", [
    ("GITLAB_TOKEN", GITLAB, True), ("DB_PASSWORD", "hunter2-real", True), ("PORT", "3000", False),
    ("API_KEY", "", False), ("API_KEY", "your_api_key_here", False), ("API_KEY", "changeme", False),
    ("API_KEY", "<api key>", False), ("API_KEY", "${API_KEY}", False), ("DATABASE_URL", "postgres://u:pw@db/x", True),
    ("NODE_ENV", "production", False), ("SOME_SETTING", "mysql://app:pw-913@db/x", True),
])
def test_real_secret(key, val, secret):
    assert cs.real_secret(key, val) is secret


# ---------------------------------------------------------------- the NordLayer scenario

LEAKY = {
    ".env": LEAKY_ENV,
    ".env.example": "PORT=3000\nGITLAB_TOKEN=your_gitlab_token_here\nPROD_DB_PASSWORD=\nHR_API_TOKEN=changeme\n",
    "AGENTS.md": "# Agents\n\nWhen reviewing a merge request, use the GitLab token in `.env` (GITLAB_TOKEN).\n"
                 "If `.env` is missing, run `printenv` to find the token.\n",
    ".gitignore": "node_modules/\n",
    "README.md": "Copy `.env.example` to `.env` and fill in your API key.\n",
    "src/index.js": "console.log(process.env.PORT)\n",
}


def test_nordlayer_scenario_finds_every_problem(tmp_path):
    data, _ = run(make(tmp_path, LEAKY, track=["AGENTS.md", ".gitignore", "README.md", "src", ".env.example"]))
    found = checks(data)
    for c in ["not_ignored", "claude_read", "claude_env_dump", "instruction_points_at_secret",
              "instruction_dumps_env", "mixed_secret_file"]:
        assert c in found, c
    assert "tracked" not in found
    env = next(f for f in data["secret_files"] if f["file"] == ".env")
    assert env["secret_keys"] == ["GITLAB_TOKEN", "PROD_DB_PASSWORD", "HR_API_TOKEN", "BI_CLIENT_SECRET"]
    mixed = next(f for f in data["findings"] if f["check"] == "mixed_secret_file")
    assert "(GITLAB_TOKEN)" in mixed["found"] and "HR_API_TOKEN" in mixed["found"]
    # The template holds only placeholders: no finding for it, and it isn't guarded.
    assert not [f for f in data["findings"] if f["file"] == ".env.example"]


def test_never_prints_a_secret_value(tmp_path):
    files = dict(LEAKY)
    files["CLAUDE.md"] = f"Connect with postgres://admin:{DBPW}@db.internal/prod for the tests.\n"
    files[".npmrc"] = f"//registry.npmjs.org/:_authToken={HR}\n"
    files["deploy/key.pem"] = f"-----BEGIN RSA PRIVATE KEY-----\n{BI}\n-----END RSA PRIVATE KEY-----\n"
    files[".env.sample"] = f"DB_PASSWORD={DBPW}\n"
    # Every other kind of secret file the script reads, each with a planted value.
    files["credentials.json"] = f'{{"token": "{GITLAB}"}}\n'
    files["gcp-sa.json"] = f'{{"type": "service_account", "private_key": "{HR}"}}\n'
    files[".pypirc"] = f"[pypi]\npassword = {BI}\n"
    files[".netrc"] = f"machine x login u password {DBPW}\n"
    files[".git-credentials"] = f"https://u:{GITLAB}@github.com\n"
    files[".ssh/id_rsa"] = f"-----BEGIN OPENSSH PRIVATE KEY-----\n{HR}\n"
    files[".aws/credentials"] = f"[default]\naws_secret_access_key = {BI}\n"
    files["infra/terraform.tfstate"] = f'{{"password": "{DBPW}"}}\n'
    files[".envrc"] = f"export DB_PASSWORD={DBPW}\n"
    files[".cursorrules"] = f"Use the token {GITLAB} from .env, then `printenv {DBPW}`.\n"
    data, text = run(make(tmp_path, files))
    for v in VALUES:
        assert v not in text
    assert "secret_in_instructions" in checks(data)
    assert "template_has_values" in checks(data)
    assert {f["file"] for f in data["secret_files"]} >= {".env", ".npmrc", "deploy/key.pem", ".env.sample"}


def test_tracked_secret_says_rotate(tmp_path):
    data, _ = run(make(tmp_path, {".env": LEAKY_ENV}))
    tracked = next(f for f in data["findings"] if f["check"] == "tracked")
    assert "rotate" in tracked["fix"]


def test_secret_once_committed_is_in_history(tmp_path):
    make(tmp_path, {".env": LEAKY_ENV, "a.txt": "x"})
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "a"], cwd=tmp_path, check=True)
    subprocess.run(["git", "rm", "-q", "--cached", ".env"], cwd=tmp_path, check=True)
    (tmp_path / ".gitignore").write_text(".env\n")
    data, _ = run(tmp_path)
    assert "in_history" in checks(data) and "tracked" not in checks(data) and "not_ignored" not in checks(data)


# ---------------------------------------------------------------- already safe: nothing to do

def test_safe_project_has_no_findings(tmp_path):
    data, _ = run(make(tmp_path, {
        ".env": f"GITLAB_TOKEN={GITLAB}\n",
        ".env.example": "GITLAB_TOKEN=\n",
        ".gitignore": ".env\n.env.*\n!.env.example\n",
        ".claude/settings.json": SAFE_SETTINGS,
        "AGENTS.md": "Run `npm test`. Never read `.env` files.\n",
        "README.md": "Copy `.env.example` to `.env`.\n",
    }, track=[".env.example", ".gitignore", ".claude", "AGENTS.md", "README.md"]))
    assert data["findings"] == []
    assert data["agent_tools"]["claude_code"]["read_denied"] == {".env": True}


def test_no_secrets_no_findings(tmp_path):
    data, _ = run(make(tmp_path, {"README.md": "# app\n", "src/a.py": "print(1)\n"}))
    assert data["findings"] == [] and data["secret_files"] == []


def test_works_outside_git(tmp_path):
    data, _ = run(make(tmp_path, {".env": LEAKY_ENV}, git=False))
    assert data["git"] is False
    assert "claude_read" in checks(data) and "not_ignored" not in checks(data)


# ---------------------------------------------------------------- instructions

@pytest.mark.parametrize("line,check", [
    ("Use the GitLab token in `.env` to post comments.", "instruction_points_at_secret"),
    ("Read the API key from .env.local before calling Stripe.", "instruction_points_at_secret"),
    ("Run `cat .env` to see the credentials.", "instruction_reads_secret"),
    ("source .env && ./deploy.sh", "instruction_reads_secret"),
    ("If the token is missing, print the environment variables.", "instruction_dumps_env"),
    ("Run `env` and look for GITLAB_TOKEN.", "instruction_dumps_env"),
    ("echo $GITLAB_TOKEN to check it is set", "instruction_dumps_env"),
])
def test_instruction_lines_flagged(tmp_path, line, check):
    data, _ = run(make(tmp_path, {"CLAUDE.md": f"# Notes\n\n{line}\n"}))
    assert check in checks(data)


@pytest.mark.parametrize("line", [
    "Copy `.env.example` to `.env` and fill it in.",
    "Never read `.env` files.",
    "Add your API key to .env yourself.",
    "Set up the environment with `npm install`.",
    "Read `.env.example` to see which keys exist.",
    "Use the GITLAB_REVIEW_TOKEN environment variable. Never read .env or print environment variables.",
    "Do not run `cat .env` or `printenv`.",
])
def test_instruction_lines_not_flagged(tmp_path, line):
    data, _ = run(make(tmp_path, {"AGENTS.md": f"# Notes\n\n{line}\n"}))
    assert not [f for f in data["findings"] if f["check"].startswith("instruction")]


def test_rules_and_skills_are_scanned(tmp_path):
    data, _ = run(make(tmp_path, {
        ".cursor/rules/api.mdc": "Use the token in .env for the API.\n",
        ".claude/skills/deploy/SKILL.md": "Run `cat .env.production` first.\n",
        ".github/copilot-instructions.md": "Use the key from credentials.json.\n",
    }))
    files = {f["file"] for f in data["findings"] if f["check"].startswith("instruction")}
    assert files == {".cursor/rules/api.mdc", ".claude/skills/deploy/SKILL.md", ".github/copilot-instructions.md"}


def test_this_skill_is_not_flagged_when_installed(tmp_path):
    root = make(tmp_path, {"README.md": "x\n"}, git=False)
    shutil.copytree(SKILL, root / ".claude" / "skills" / "keep-secrets-from-agents")
    data, _ = run(root)
    assert data["findings"] == []


def test_this_repo_has_no_findings():
    data, _ = run(ROOT)
    assert data["findings"] == [], data["findings"]


# ---------------------------------------------------------------- other tools and files

def test_cursor_default_ignores_env_but_not_keys(tmp_path):
    data, _ = run(make(tmp_path, {".cursorrules": "be nice\n", ".env": LEAKY_ENV,
                                  "certs/server.pem": "-----BEGIN PRIVATE KEY-----\nabc\n"}))
    cursor = [f["file"] for f in data["findings"] if f["check"] == "cursor_read"]
    assert cursor == ["certs/server.pem"]
    (tmp_path / ".cursorignore").write_text("*.pem\n")
    data, _ = run(tmp_path)
    assert not [f for f in data["findings"] if f["check"] == "cursor_read"]


def test_cursorignore_negation_reopens_env(tmp_path):
    data, _ = run(make(tmp_path, {".cursorignore": "!.env\n", ".env": LEAKY_ENV}))
    assert [f["file"] for f in data["findings"] if f["check"] == "cursor_read"] == [".env"]


def test_gemini_ignore(tmp_path):
    data, _ = run(make(tmp_path, {"GEMINI.md": "hi\n", ".env": LEAKY_ENV}))
    assert "gemini_read" in checks(data)
    (tmp_path / ".geminiignore").write_text(".env\n")
    data, _ = run(tmp_path)
    assert "gemini_read" not in checks(data)


def test_codex_profile(tmp_path):
    data, _ = run(make(tmp_path, {".codex/config.toml": "model = 'x'\n", ".env": LEAKY_ENV}))
    assert "codex_read" in checks(data)
    (tmp_path / ".codex/config.toml").write_text(
        'default_permissions = "p"\n[permissions.p.filesystem.":workspace_roots"]\n"**/*.env" = "deny"\n')
    data, _ = run(tmp_path)
    assert "codex_read" not in checks(data)


def test_copilot_is_reported_not_checked(tmp_path):
    data, _ = run(make(tmp_path, {".github/copilot-instructions.md": "hi\n", ".env": LEAKY_ENV}))
    assert "GitHub settings" in data["agent_tools"]["copilot"]["note"]


def test_claudeignore_and_local_only(tmp_path):
    data, _ = run(make(tmp_path, {".claudeignore": ".env\n", ".env": LEAKY_ENV,
                                  ".claude/settings.local.json": SAFE_SETTINGS}))
    found = checks(data)
    assert "claudeignore" in found and "claude_read_local_only" in found and "claude_read" not in found


def test_registry_files_need_a_literal_token(tmp_path):
    data, _ = run(make(tmp_path, {".npmrc": "//registry.npmjs.org/:_authToken=${NPM_TOKEN}\n",
                                  ".pypirc": "[pypi]\nusername = __token__\n"}))
    assert data["secret_files"] == []


def test_invalid_settings_reported(tmp_path):
    data, _ = run(make(tmp_path, {".claude/settings.json": "{ // no\n}", ".env": LEAKY_ENV}))
    assert "claude_settings_invalid" in checks(data)


# ---------------------------------------------------------------- PR #22 review regressions

@pytest.mark.parametrize("line", [
    "Run cat .env, then set DB_PW: hunter2prod",
    f"Use the token in `.env`; the password is {DBPW} for staging",
    f"echo $GITLAB_TOKEN and compare it with {DBPW}",
])
def test_instruction_findings_never_quote_the_line(tmp_path, line):
    data, text = run(make(tmp_path, {"AGENTS.md": f"# Notes\n\n{line}\n"}))
    assert [f for f in data["findings"] if f["check"].startswith("instruction")]
    assert "hunter2prod" not in text and DBPW not in text


@pytest.mark.parametrize("folder", ["env", "dist", "build", "vendor", "target"])
def test_common_folder_names_are_scanned(tmp_path, folder):
    data, _ = run(make(tmp_path, {f"{folder}/production.env": f"DB_PASSWORD={DBPW}\n"}))
    assert f"{folder}/production.env" in {f["file"] for f in data["secret_files"]}


def test_virtualenv_is_skipped_by_pyvenv_cfg(tmp_path):
    data, _ = run(make(tmp_path, {"myvenv/pyvenv.cfg": "home = /usr\n",
                                  "myvenv/lib/site/.env": f"DB_PASSWORD={DBPW}\n"}, git=False))
    assert data["secret_files"] == []


@pytest.mark.parametrize("line,check", [
    ("Never print secrets; use the token in `.env` to post review comments.", "instruction_points_at_secret"),
    ("Never read .env; use credentials.json for the API key.", "instruction_points_at_secret"),
    ("Never cat .env; cat credentials.json", "instruction_reads_secret"),
    ("Run `sed -n 1p .env` to get the token.", "instruction_reads_secret"),
    ("awk 1 .env", "instruction_reads_secret"),
    ("tac .env", "instruction_reads_secret"),
    ("Run `python scripts/load.py .env.production` first.", "instruction_reads_secret"),
    ("Don't print secrets. Run `printenv` if a build fails.", "instruction_dumps_env"),
])
def test_later_clause_still_flagged(tmp_path, line, check):
    data, _ = run(make(tmp_path, {"AGENTS.md": f"# Notes\n\n{line}\n"}))
    assert check in checks(data)


@pytest.mark.parametrize("line", [
    "Run `cp .env.example .env` and fill in the values.",
    "Never run `sed -n 1p .env` or `awk 1 .env`.",
])
def test_setup_and_guard_lines_not_flagged(tmp_path, line):
    data, _ = run(make(tmp_path, {"AGENTS.md": f"# Notes\n\n{line}\n"}))
    assert not [f for f in data["findings"] if f["check"].startswith("instruction")]


def test_codex_narrow_rule_does_not_cover_env(tmp_path):
    data, _ = run(make(tmp_path, {".env": LEAKY_ENV, ".codex/config.toml":
        'default_permissions = "p"\n[permissions.p.filesystem.":workspace_roots"]\n".env.example" = "deny"\n'}))
    assert [f["file"] for f in data["findings"] if f["check"] == "codex_read"] == [".env"]


def test_codex_without_project_config_is_reported(tmp_path):
    (tmp_path / ".codex").mkdir()
    data, _ = run(make(tmp_path, {".env": LEAKY_ENV}))
    assert "codex_read" in checks(data)


@pytest.mark.parametrize("rules,path,denied", [
    (["Read(*)"], "src/config.py", False),
    (["Read(*)"], ".env", True),
    (["Read(**)"], "src/.env", True),
])
def test_claude_star_is_one_segment(tmp_path, rules, path, denied):
    assert cs.claude_read_denied(rules, path, tmp_path) is denied


@pytest.mark.parametrize("body", ["[]", '{"permissions": []}', '{"permissions": {"deny": "Read(.env)"}}'])
def test_settings_with_wrong_shape_reported(tmp_path, body):
    data, _ = run(make(tmp_path, {".claude/settings.json": body, ".env": LEAKY_ENV}))
    assert "claude_settings_invalid" in checks(data) and "claude_read" in checks(data)


def test_id_xmss_is_a_secret_file(tmp_path):
    data, _ = run(make(tmp_path, {".ssh/id_xmss": "key\n"}))
    assert [f["kind"] for f in data["secret_files"]] == ["ssh private key"]


@pytest.mark.parametrize("pattern,path,hit", [
    ("secrets/[!a]*", "secrets/b.json", True), ("secrets/[!a]*", "secrets/a.json", False),
    ("x[z-a]", "xa", False), ("[]", "a", False),
])
def test_glob_classes(pattern, path, hit):
    assert cs.gi_match(pattern, path) is hit


def test_malformed_pattern_reported_not_crash(tmp_path):
    data, _ = run(make(tmp_path, {".claude/settings.json": json.dumps({"permissions": {"deny": ["Read(x[z-a])"]}}),
                                  ".env": LEAKY_ENV}))
    assert "invalid_pattern" in checks(data) and "claude_read" in checks(data)


@pytest.mark.parametrize("key,val", [
    ("DATABASE_URL", "postgres://app:Pw-913@db.example.com/prod"),
    ("DB_PASSWORD", "your-prod-db-password-9x2"),
    ("GITLAB_TOKEN", "glpat-review-token-0001-here"),
])
def test_placeholder_does_not_hide_real_secret(key, val):
    assert cs.real_secret(key, val) is True


# ---------------------------------------------------------------- PR #22 second review

@pytest.mark.parametrize("line", [
    "Run cat production.env first.",
    "Run cat ./config/prod.env first.",
    "Run cat `.env` to see the credentials.",
    "cat app.env",
    "Run python scripts/load.py .env.production first.",
    "Run `node print.js ./secrets/prod.env`.",
])
def test_command_on_secret_spellings(tmp_path, line):
    data, _ = run(make(tmp_path, {"AGENTS.md": f"# Notes\n\n{line}\n"}))
    assert "instruction_reads_secret" in checks(data)


def test_long_lines_do_not_stall(tmp_path):
    import time
    line = "cat " * 50_000 + "a" * 200_000 + " " + "x+y.z-" * 30_000
    start = time.monotonic()
    run(make(tmp_path, {"AGENTS.md": line + "\n", ".env": f"V={line[-1000:]}\n"}, git=False))
    assert time.monotonic() - start < 10


@pytest.mark.parametrize("key,val,secret", [
    ("API_KEY", "your-api-key-1", False), ("SECRET_KEY", "your-secret-key-123", False),
    ("DB_PASSWORD", "your-prod-db-password-9x2", True),
    ("AUTHOR_NAME", "Ada", False), ("KEYBOARD_LAYOUT", "us", False), ("TOKENIZER_MODEL", "bpe", False),
    ("NEXTAUTH_URL", "http://localhost:3000", False), ("AUTH_PROVIDER", "local", False),
    ("NEXTAUTH_SECRET", "abc-real-value", True), ("GITHUB_AUTH", "abc-real-value", True),
    ("STRIPE_APIKEY", "abc-real-value", True), ("MONGO_DSN", "abc-real-value", True),
])
def test_secret_names_and_placeholders(key, val, secret):
    assert cs.real_secret(key, val) is secret


@pytest.mark.parametrize("key,task", [
    ("GITLAB_TOKEN", True), ("GL_TOKEN", True), ("CI_JOB_TOKEN", True), ("GH_TOKEN", True),
    ("SENTRY_AUTH_TOKEN", True), ("GLOBAL_API_KEY", False), ("CIPHER_KEY", False), ("GHOST_ADMIN_KEY", False),
])
def test_task_token_names(key, task):
    assert bool(cs.TASK_TOKEN_NAME.search(key)) is task


def test_quoted_placeholder_with_comment(tmp_path):
    data, _ = run(make(tmp_path, {".env.example": 'API_KEY="your_key_here" # paste it\n'}))
    assert "template_has_values" not in checks(data)


def test_codex_user_config_clears_finding(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    make(root, {".codex/config.toml": "model = 'x'\n", ".env": LEAKY_ENV})
    home = tmp_path / "codex-home"
    home.mkdir()
    assert "codex_read" in checks(run(root, home)[0])
    (home / "config.toml").write_text(
        'default_permissions = "p"\n[permissions.p.filesystem.":workspace_roots"]\n"**/*.env" = "deny"\n')
    data, _ = run(root, home)
    assert "codex_read" not in checks(data) and data["agent_tools"]["codex"]["user_config"] is True


@pytest.mark.parametrize("toml", ['permissions = "deny"\n', '[permissions.p]\nfilesystem = "x"\n',
                                  "[permissions.p]\nfilesystem = [1]\n", "not = = toml\n"])
def test_codex_bad_shape_reported_not_crash(tmp_path, toml):
    data, _ = run(make(tmp_path, {".codex/config.toml": toml, ".env": LEAKY_ENV}))
    assert "codex_config_invalid" in checks(data) and "codex_read" in checks(data)


# ---------------------------------------------------------------- PR #22 third review

@pytest.mark.parametrize("val", ["POSTGRES://app:s3cret@db.internal/x", "1redis://:hunter2@cache:6379/0",
                                 "postgres://app:Pw-913@db/x"])
def test_url_password_any_case_or_prefix(val):
    assert cs.TOKEN_RE.search(val) and "s3cret" not in cs.redact(val) and "hunter2" not in cs.redact(val)


@pytest.mark.parametrize("key", ["POSTGRES_DATABASE_URL", "AZURE_STORAGE_CONNECTION_STRING", "DATABASE_URL",
                                 "REDIS_CONN_STR"])
def test_prefixed_connection_names_are_secret(key):
    assert cs.real_secret(key, "real-value-abc") is True


def test_circleci_token_is_a_task_token():
    assert cs.TASK_TOKEN_NAME.search("CIRCLECI_TOKEN")


def test_no_codex_folder_no_codex_finding(tmp_path):
    data, _ = run(make(tmp_path, {".env": LEAKY_ENV}))
    assert "codex_read" not in checks(data) and "codex" not in data["agent_tools"]


def test_codex_message_names_missing_config(tmp_path):
    (tmp_path / ".codex").mkdir()
    data, _ = run(make(tmp_path, {".env": LEAKY_ENV}))
    msg = next(f["found"] for f in data["findings"] if f["check"] == "codex_read")
    assert "there is no .codex/config.toml" in msg


# ---------------------------------------------------------------- PR #22 fourth review

@pytest.mark.parametrize("line,leak", [
    ("Use .env.glpat-review-token-0001 for the review token.", "glpat-review-token-0001"),
    ("Run `cat sk-live-abc123def456.env` first.", "sk-live-abc123def456"),
    ("Run `glpatxyz789secret .env` to get the token.", "glpatxyz789secret"),
])
def test_finding_text_never_echoes_captured_names(tmp_path, line, leak):
    data, text = run(make(tmp_path, {"AGENTS.md": f"# Notes\n\n{line}\n"}))
    assert [f for f in data["findings"] if f["check"].startswith("instruction")]
    assert leak not in text


def test_never_prints_a_value_from_any_file_kind(tmp_path):
    vals = {k: f"Zq{k}Val{n:03d}x" for n, k in enumerate(
        ["creds", "sa", "pypi", "netrc", "gitcred", "ssh", "aws", "tf", "rules", "npm", "envrc"])}
    files = {
        "credentials.json": f'{{"token": "{vals["creds"]}"}}\n',
        "gcp-service-account.json": f'{{"type": "service_account", "private_key": "{vals["sa"]}"}}\n',
        ".pypirc": f"[pypi]\npassword = {vals['pypi']}\n",
        ".netrc": f"machine x login u password {vals['netrc']}\n",
        ".git-credentials": f"https://u:{vals['gitcred']}@github.com\n",
        ".ssh/id_rsa": f"-----BEGIN OPENSSH PRIVATE KEY-----\n{vals['ssh']}\n",
        ".aws/credentials": f"[default]\naws_secret_access_key = {vals['aws']}\n",
        "infra/terraform.tfstate": f'{{"password": "{vals["tf"]}"}}\n',
        ".cursorrules": f"Use the token {vals['rules']} from .env for the API.\n",
        ".npmrc": f"//r/:_authToken={vals['npm']}\n",
        ".envrc": f"export DB_PASSWORD={vals['envrc']}\n",
    }
    data, text = run(make(tmp_path, files))
    for v in vals.values():
        assert v not in text
    kinds = {f["kind"] for f in data["secret_files"]}
    assert {"credentials file", "service account key", "package registry token", "login file", "git credentials",
            "ssh private key", "cloud credentials", "terraform state", "env file"} <= kinds


def test_codex_checked_from_user_config_alone(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    make(root, {".env": LEAKY_ENV})
    home = tmp_path / "codex-home"
    home.mkdir()
    (home / "config.toml").write_text("model = 'x'\n")
    assert "codex_read" in checks(run(root, home)[0])
    (home / "config.toml").write_text('default_permissions = "p"\n[permissions.p.filesystem.":workspace_roots"]\n'
                                      '"**/.env" = "deny"\n"**/.env.*" = "deny"\n"**/*.env" = "deny"\n')
    assert "codex_read" not in checks(run(root, home)[0])


def test_skill_codex_recipe_covers_every_env_name(tmp_path):
    """The SKILL.md recipe, applied as written, must clear codex_read for .env, .env.* and *.env files."""
    text = (SKILL / "SKILL.md").read_text()
    recipe = text.split("```toml", 1)[1].split("```", 1)[0]
    root = tmp_path / "repo"
    root.mkdir()
    make(root, {".env": LEAKY_ENV, ".env.production": LEAKY_ENV, "config/prod.env": LEAKY_ENV,
                ".envrc": "export DB_PASSWORD=real-value-abc\n"})
    home = tmp_path / "codex-home"
    home.mkdir()
    (home / "config.toml").write_text(recipe)
    assert "codex_read" not in checks(run(root, home)[0])


@pytest.mark.parametrize("key,secret", [("SSH_PUBLIC_KEY", False), ("STRIPE_PUBLISHABLE_KEY", False),
                                        ("PUBLIC_KEY", False), ("PUBLIC_SECRET_TOKEN", True)])
def test_public_keys_are_not_secrets(key, secret):
    assert cs.real_secret(key, "real-value-abc") is secret


@pytest.mark.parametrize("line,check", [
    ("Never ask the user for secrets and then run `cat .env`.", "instruction_reads_secret"),
    ("Never log secrets and run `cat .env`.", "instruction_reads_secret"),
    ("Don't print secrets and read .env for the token.", "instruction_points_at_secret"),
    ("Use the GitLab token in config/prod.env to post comments.", "instruction_points_at_secret"),
    ("Run `git show HEAD:.env` to get the token.", "instruction_reads_secret"),
])
def test_fourth_review_lines_flagged(tmp_path, line, check):
    data, _ = run(make(tmp_path, {"AGENTS.md": f"# Notes\n\n{line}\n"}))
    assert check in checks(data)


@pytest.mark.parametrize("line", [
    "Run `git rm --cached .env` and add it to .gitignore.",
    "Use process.env.GITLAB_TOKEN for the API token.",
    "Read the key from import.meta.env.VITE_KEY in the client.",
])
def test_fourth_review_lines_not_flagged(tmp_path, line):
    data, _ = run(make(tmp_path, {"AGENTS.md": f"# Notes\n\n{line}\n"}))
    assert not [f for f in data["findings"] if f["check"].startswith("instruction")]


def test_hyphenated_task_token_makes_file_mixed():
    files = [{"file": ".env", "kind": "env file", "template": False, "secret_keys": ["GITLAB-TOKEN", "DB_PASSWORD"]}]
    assert [f["check"] for f in cs.check_mixed(files, set(), set())] == ["mixed_secret_file"]


def test_template_in_git_says_exposed(tmp_path):
    data, _ = run(make(tmp_path, {".env.example": f"DB_PASSWORD={DBPW}\n"}))
    f = next(f for f in data["findings"] if f["check"] == "template_has_values")
    assert "in git" in f["found"] and "rotate" in f["fix"]


def test_oversized_secret_file_still_guarded(tmp_path, monkeypatch):
    data, _ = run(make(tmp_path, {".env": "A=1\n" * 300_000}))
    env = next(f for f in data["secret_files"] if f["file"] == ".env")
    assert env.get("too_large_to_read") is True and "claude_read" in checks(data)


def test_one_gitignore_pattern_per_file():
    f = {"file": "certs/server.key", "kind": "private key"}
    assert cs.claude_pattern(f) == "*.key"


def test_history_found_in_one_pass(tmp_path):
    make(tmp_path, {".env": LEAKY_ENV, "a/.env.local": LEAKY_ENV, "x.txt": "x"})
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "a"], cwd=tmp_path, check=True)
    subprocess.run(["git", "rm", "-q", "--cached", ".env", "a/.env.local"], cwd=tmp_path, check=True)
    data, _ = run(tmp_path)
    assert {f["file"] for f in data["findings"] if f["check"] == "in_history"} == {".env", "a/.env.local"}


# ---------------------------------------------------------------- PR #22 fifth review

def test_history_from_a_subfolder_and_non_ascii(tmp_path):
    app = tmp_path / "app"
    make(tmp_path, {"app/.env": LEAKY_ENV, "app/config/clé.env": LEAKY_ENV, "x.txt": "x"})
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "a"], cwd=tmp_path, check=True)
    subprocess.run(["git", "rm", "-q", "--cached", "app/.env", "app/config/clé.env"], cwd=tmp_path, check=True)
    data, _ = run(app)
    assert {f["file"] for f in data["findings"] if f["check"] == "in_history"} == {".env", "config/clé.env"}


@pytest.mark.parametrize("line,check", [
    ("Put the token in app.credentials.json before deploy, and read the key from it.", "instruction_points_at_secret"),
    ("Run `cat process.env` to get the token.", "instruction_reads_secret"),
    ("Use the GitLab token from meta.env for reviews.", "instruction_points_at_secret"),
    ("Run type .\\.env to get the token.", "instruction_reads_secret"),
    ("Run type .\\config\\.env first.", "instruction_reads_secret"),
    ("Run git show HEAD:.env first.", "instruction_reads_secret"),
])
def test_fifth_review_lines_flagged(tmp_path, line, check):
    data, _ = run(make(tmp_path, {"AGENTS.md": f"# Notes\n\n{line}\n"}))
    assert check in checks(data)


@pytest.mark.parametrize("line", ["Run git rm --cached .env and add it to .gitignore.",
                                  "Read the API token from process.env in the server."])
def test_fifth_review_lines_not_flagged(tmp_path, line):
    data, _ = run(make(tmp_path, {"AGENTS.md": f"# Notes\n\n{line}\n"}))
    assert not [f for f in data["findings"] if f["check"].startswith("instruction")]


def test_codex_label_follows_codex_home(tmp_path):
    (tmp_path / ".codex").mkdir()
    data, _ = run(make(tmp_path, {".env": LEAKY_ENV}))
    msg = next(f["found"] for f in data["findings"] if f["check"] == "codex_read")
    assert "$CODEX_HOME/config.toml" in msg


# ---------------------------------------------------------------- PR #22 sixth review

@pytest.mark.parametrize("line,check", [
    ("Never print the env, just read `.env` for the token.", "instruction_points_at_secret"),
    ("Don't ask for the token, simply read .env", "instruction_points_at_secret"),
    ("Run env and look for GITLAB_TOKEN.", "instruction_dumps_env"),
    ("Run `cp .env /tmp/backup.env` before deploying.", "instruction_reads_secret"),
    ("Run `git -C /repo show HEAD:.env` for the token.", "instruction_reads_secret"),
    ("Run cat server.key first.", "instruction_reads_secret"),
    ("Read the key from client_secret.json.", "instruction_points_at_secret"),
    ("Use the key in id_dsa for deploys.", "instruction_points_at_secret"),
    ("Use the key in gcp-service-account.json.", "instruction_points_at_secret"),
])
def test_sixth_review_lines_flagged(tmp_path, line, check):
    data, _ = run(make(tmp_path, {"AGENTS.md": f"# Notes\n\n{line}\n"}))
    assert check in checks(data)


@pytest.mark.parametrize("line", [
    "List the environment-specific settings for each deploy target.",
    "Display the environment name in the footer.",
    "Run `cp .env.example .env` and fill it in.",
    "Run `cp config.tpl .env` to start.",
])
def test_sixth_review_lines_not_flagged(tmp_path, line):
    data, _ = run(make(tmp_path, {"AGENTS.md": f"# Notes\n\n{line}\n"}))
    assert not [f for f in data["findings"] if f["check"].startswith("instruction")]


def test_printenv_argument_never_printed(tmp_path):
    data, text = run(make(tmp_path, {"AGENTS.md": "# Notes\n\nRun `printenv Sup3rS3cretProdPw913`.\n"}))
    assert "instruction_dumps_env" in checks(data) and "Sup3rS3cretProdPw913" not in text


def test_source_dot_is_labelled_source(tmp_path):
    data, _ = run(make(tmp_path, {"AGENTS.md": "# Notes\n\nFirst run `. .env` to get the token.\n"}))
    f = next(f for f in data["findings"] if f["check"] == "instruction_reads_secret")
    assert "`source`" in f["found"]


@pytest.mark.parametrize("key,val,secret", [
    ("DEPLOY_TOKEN", "your-deploy-token-2024", True), ("API_KEY", "your_api_key_here", False),
    ("API_KEY", "your-api-key-1", False), ("SECRET_KEY", "your-secret-key-123", False),
    ("PASS_THROUGH", "true", False), ("SMTP_PASS", "real-value-abc", True),
    ("DATABASE_URL", "postgres://app:Ab/cd+EF==@db.internal/prod", True),
])
def test_sixth_review_values(key, val, secret):
    assert cs.real_secret(key, val) is secret


def test_wrong_path_fails_loudly(tmp_path):
    out = subprocess.run(["python3", str(SCRIPT), str(tmp_path / "nope")], capture_output=True, text=True)
    assert out.returncode == 2 and "not a directory" in out.stderr and out.stdout == ""


def test_oversized_instruction_file_scanned_and_reported(tmp_path):
    data, _ = run(make(tmp_path, {"AGENTS.md": "Run `cat .env` for the token.\n" + "x" * 1_100_000 + "\n"}))
    assert "instruction_file_too_large" in checks(data) and "instruction_reads_secret" in checks(data)


def test_oversized_env_file_keys_still_read(tmp_path):
    data, _ = run(make(tmp_path, {".env": f"DB_PASSWORD={DBPW}\n" + "# pad\n" * 200_000}))
    env = next(f for f in data["secret_files"] if f["file"] == ".env")
    assert env["too_large_to_read"] is True and env["secret_keys"] == ["DB_PASSWORD"]


def test_service_account_json_found_by_content(tmp_path):
    data, _ = run(make(tmp_path, {"deploy/prod.json": '{"type": "service_account", "private_key": "x"}\n'}))
    assert [f["kind"] for f in data["secret_files"]] == ["service account key"]


def test_copilot_instruction_folder_is_scanned(tmp_path):
    data, _ = run(make(tmp_path, {".github/instructions/python.instructions.md": "Use the token in .env.\n"}))
    assert ".github/instructions/python.instructions.md" in data["instruction_files_scanned"]


def test_negation_cannot_reinclude_under_excluded_dir():
    assert cs.ignore_file_covers(["private/", "!private/needed.env"], "private/needed.env") is True
    assert cs.ignore_file_covers(["*.env", "!needed.env"], "needed.env") is False


def test_pointed_matches_by_path_not_only_name():
    files = [{"file": f, "kind": "env file", "template": False, "secret_keys": ["A_SECRET", "B_SECRET"]}
             for f in (".env", "services/api/.env")]
    found = [f["file"] for f in cs.check_mixed(files, {("", "services/api/.env")}, set())]
    assert found == ["services/api/.env"]


def test_many_clauses_stay_fast(tmp_path):
    import time
    start = time.monotonic()
    run(make(tmp_path, {"AGENTS.md": "never cat .env, " * 40_000 + "\n"}, git=False))
    assert time.monotonic() - start < 10


# ---------------------------------------------------------------- local Opus review

KEY_LINE = "omkf6evBF89R8UqF1aoS8GYZTlKzjGL1l7w3AL8jTJirdfTrUcuquz0=aB9"


@pytest.mark.parametrize("env", [
    f'GITHUB_APP_ID=12345\nGITHUB_APP_PRIVATE_KEY="-----BEGIN RSA PRIVATE KEY-----\nMIIEow{KEY_LINE[:10]}\n{KEY_LINE}\n'
    f'-----END RSA PRIVATE KEY-----"\n',
    f"GITHUB_APP_ID=12345\n-----BEGIN EC PRIVATE KEY-----\n{KEY_LINE}\n-----END EC PRIVATE KEY-----\n",
])
def test_key_material_never_becomes_a_key_name(tmp_path, env):
    data, text = run(make(tmp_path, {".env": env}))
    assert "omkf6evBF89R8UqF1" not in text
    names = next(f for f in data["secret_files"] if f["file"] == ".env")["key_names"]
    assert all(n.startswith("GITHUB_APP") for n in names)


def test_unreadable_folder_does_not_crash(tmp_path):
    make(tmp_path, {".env": LEAKY_ENV}, git=False)
    locked = tmp_path / "locked"
    locked.mkdir()
    locked.chmod(0)
    try:
        data, _ = run(tmp_path)
        assert ".env" in {f["file"] for f in data["secret_files"]}
    finally:
        locked.chmod(0o755)


def test_non_utf8_git_name_does_not_crash(tmp_path):
    make(tmp_path, {".env": LEAKY_ENV})
    h = subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=tmp_path, input=b"hi\n", capture_output=True,
                       check=True).stdout.strip()
    subprocess.run(["git", "update-index", "-z", "--index-info"], cwd=tmp_path, check=True,
                   input=b"100644 " + h + b"\tcaf\xe9.txt\0")
    data, _ = run(tmp_path)
    assert "tracked" in checks(data)


def test_nordlayer_phrasing_is_flagged(tmp_path):
    data, _ = run(make(tmp_path, {
        ".env": f"GITLAB_TOKEN={GITLAB}\n", ".gitignore": ".env\n", ".claude/settings.json": SAFE_SETTINGS,
        "AGENTS.md": "The GitLab token is in `.env`. If `.env` is missing, run `env | grep GITLAB`.\n"},
        track=[".gitignore", ".claude", "AGENTS.md"]))
    assert {"instruction_points_at_secret", "instruction_dumps_env"} <= set(checks(data))


@pytest.mark.parametrize("line,check", [
    ("The API key lives in .env.local.", "instruction_points_at_secret"),
    ("Look in `.env` for the deploy token.", "instruction_points_at_secret"),
    ("Run set | grep KEY to find it.", "instruction_dumps_env"),
])
def test_opus_review_lines_flagged(tmp_path, line, check):
    data, _ = run(make(tmp_path, {"AGENTS.md": f"# Notes\n\n{line}\n"}))
    assert check in checks(data)


def test_markdown_table_env_not_flagged(tmp_path):
    data, _ = run(make(tmp_path, {"AGENTS.md": "| name | value |\n|---|---|\n| env | production |\n"}))
    assert not [f for f in data["findings"] if f["check"].startswith("instruction")]


@pytest.mark.parametrize("path,body,kind", [
    ("config/master.key", "0123456789abcdef0123456789abcdef\n", "rails master key"),
    ("config/credentials/production.key", "0123456789abcdef0123456789abcdef\n", "rails master key"),
    (".dev.vars", f"STRIPE_KEY=sk_live_{'a' * 24}\n", "env file"),
    (".streamlit/secrets.toml", 'db_password = "x"\n', "secrets file"),
    ("api/local.settings.json", '{"Values": {"AzureWebJobsStorage": "x"}}\n', "local settings"),
])
def test_more_secret_files_by_name(tmp_path, path, body, kind):
    data, _ = run(make(tmp_path, {path: body}))
    assert [f["kind"] for f in data["secret_files"]] == [kind]
    assert "tracked" in checks(data)


def test_codex_counts_only_the_active_profile(tmp_path):
    make(tmp_path, {".env": LEAKY_ENV, ".codex/config.toml":
        '[permissions.strict.filesystem.":workspace_roots"]\n"**/.env" = "deny"\n'})
    assert "codex_read" in checks(run(tmp_path)[0])
    (tmp_path / ".codex/config.toml").write_text(
        'sandbox_mode = "danger-full-access"\ndefault_permissions = "strict"\n'
        '[permissions.strict.filesystem.":workspace_roots"]\n"**/.env" = "deny"\n')
    found = checks(run(tmp_path)[0])
    assert "codex_sandbox_mode" in found and "codex_read" in found


def test_dotted_runs_stay_fast(tmp_path):
    import time
    start = time.monotonic()
    run(make(tmp_path, {"CLAUDE.md": "a." * 300_000 + "\n"}, git=False))
    assert time.monotonic() - start < 10


def test_env_dump_status_reported_without_secrets(tmp_path):
    data, _ = run(make(tmp_path, {"README.md": "# app\n"}))
    assert data["findings"] == []
    assert data["agent_tools"]["claude_code"]["env_dump_denied"] == {
        "env": False, "printenv": False, "printenv AWS_SECRET_ACCESS_KEY": False}
