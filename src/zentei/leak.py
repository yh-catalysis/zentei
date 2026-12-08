"""Find what should not go out to a public repository: names, records and personal details from elsewhere."""

from __future__ import annotations

import contextlib
import json
import os
import re
import subprocess
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from zentei import state as st
from zentei import store
from zentei.model import GLOBAL

Runner = Callable[[str], dict[str, Any]]

CACHE_SECONDS = 24 * 60 * 60

PRIVATE_URL = re.compile(r"claude\.ai/(?:code/session_|artifact|public/artifacts|chat/|project/)|Claude-Session:", re.I)
RECORD_ID = re.compile(r"\b(?:pre|dec)_[a-z0-9]+(?:-[a-z0-9]+)*\b")

GIT_COMMIT = re.compile(r"\bgit\b(?:\s+-C\s+(\S+))?\s+commit\b")
GIT_PUSH = re.compile(r"\bgit\b(?:\s+-C\s+(\S+))?\s+push\b")
GH_WRITE = re.compile(r"\bgh\s+(?:(?:pr|issue)\s+(?:create|edit|comment|review)|release\s+(?:create|edit))\b")
LEADING_CD = re.compile(r"^\s*cd\s+(\S+)\s*&&")
GH_REPO = re.compile(r"(?:-R|--repo)[\s=]+(\S+)")
BODY_FILE = re.compile(r"(?:--body-file|-F|--file|--notes-file)[\s=]+(\S+)")

SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["findings"],
    "properties": {
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["quote", "reason"],
                "properties": {"quote": {"type": "string"}, "reason": {"type": "string"}},
            },
        }
    },
}

CRITERIA = """公開リポジトリのコミット、PR、Issue に書く文章を読み、全世界に公開してはいけない箇所を挙げる。

挙げるもの:
- 個人の事情（「手間になっている」「忙しい」など）
- 書き手のアカウントの集計（リポジトリ数、警告の数など）、日付つきの体験談
- 別のリポジトリや組織、顧客、案件についての具体的な作業・経緯・数字・人名
- 書き手しか開けない URL や、個人のアクセス権に紐づく情報

挙げないもの:
- 誰にでも当てはまる問題と設計の理由、コード、ライブラリや製品の一般的な名前
- このリポジトリ自身の Issue・PR の番号、ファイル名、関数名
- 定型の行（Co-Authored-By、Generated with Claude Code）

挙げた箇所は quote に原文のまま短く引用し、reason に理由を1文で書く。無ければ空の配列を返す。"""


@dataclass
class Finding:
    quote: str
    reason: str


@dataclass
class Context:
    """What counts as foreign to the repository being written to."""

    repo: str
    private_repos: list[str] = field(default_factory=list)
    records: dict[str, str] = field(default_factory=dict)  # id -> statement, of other repositories
    personal: list[str] = field(default_factory=list)


def _bare_name_is_distinctive(name: str) -> bool:
    """Bare repository names that are plain words would match ordinary text."""
    return len(name) >= 6 or bool(re.search(r"[-_.0-9]", name))


def scan(text: str, ctx: Context) -> list[Finding]:
    """Exact matches of what belongs elsewhere. Case is ignored for names, not for record ids."""
    found: list[Finding] = []
    lower = text.casefold()
    own = ctx.repo.casefold()
    for full in ctx.private_repos:
        if full.casefold() == own:
            continue
        name = full.split("/")[-1]
        if full.casefold() in lower:
            found.append(Finding(full, "非公開リポジトリの名前"))
        elif (
            _bare_name_is_distinctive(name)
            and name.casefold() != own.split("/")[-1]
            and re.search(rf"(?<![\w.-]){re.escape(name.casefold())}(?![\w-])", lower)
        ):
            found.append(Finding(name, f"非公開リポジトリ {full} の名前"))
    for rid in sorted(set(RECORD_ID.findall(text))):
        if rid in ctx.records:
            found.append(Finding(rid, "別のリポジトリの前提・判断の ID"))
    for rid, statement in ctx.records.items():
        if len(statement) >= 12 and statement in text:
            found.append(Finding(statement, f"別のリポジトリの記録 {rid} の文"))
    for value in ctx.personal:
        if value and value.casefold() in lower:
            found.append(Finding(value, "手元の環境や個人に紐づく文字列"))
    for m in PRIVATE_URL.finditer(text):
        found.append(Finding(m.group(0), "個人のアクセス権に紐づく URL や行"))
    return found


def model_runner(model: str) -> Runner:
    def run(prompt: str) -> dict[str, Any]:
        with tempfile.TemporaryDirectory() as empty:
            done = subprocess.run(
                ["claude", "-p", "--model", model, "--output-format", "json", "--no-session-persistence"]
                + ["--tools", "", "--setting-sources", "", "--strict-mcp-config"]
                + ["--system-prompt", CRITERIA, "--json-schema", json.dumps(SCHEMA)],
                input=prompt,
                capture_output=True,
                text=True,
                cwd=empty,
                timeout=120,
            )
        if done.returncode != 0:
            raise RuntimeError(done.stderr.strip() or done.stdout.strip()[:500])
        output = json.loads(done.stdout).get("structured_output")
        if not isinstance(output, dict):
            raise RuntimeError("the model returned no structured output")
        return output

    return run


def review(text: str, repo: str, run: Runner) -> list[Finding]:
    output = run(f"書く先: 公開リポジトリ {repo}\n\n--- 文章 ---\n{text}")
    return [Finding(f["quote"], f["reason"]) for f in output.get("findings", []) if f.get("quote")]


# --- gathering what a command would send out ---


@dataclass
class Outgoing:
    repo: str | None
    cwd: Path
    prose: list[str]  # written by hand: messages and bodies
    diff: list[str]  # lines added to files


def _git(cwd: Path, *args: str) -> str:
    done = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, timeout=30)
    return done.stdout if done.returncode == 0 else ""


def _added_lines(patch: str) -> str:
    return "\n".join(line[1:] for line in patch.splitlines() if line.startswith("+") and not line.startswith("+++"))


def outgoing(command: str, cwd: Path) -> Outgoing | None:
    """What the command sends out, or None if it sends nothing worth checking."""
    commit, push, gh = GIT_COMMIT.search(command), GIT_PUSH.search(command), GH_WRITE.search(command)
    if not (commit or push or gh):
        return None
    if m := LEADING_CD.match(command):
        cwd = (cwd / os.path.expanduser(m.group(1))).resolve()
    git_c = (commit or push).group(1) if (commit or push) else None
    if git_c:
        cwd = (cwd / os.path.expanduser(git_c)).resolve()
    repo = None
    if gh and (m := GH_REPO.search(command)):
        repo = m.group(1)
    repo = repo or store.scope_of(cwd)
    prose = [command]
    for name in BODY_FILE.findall(command):
        path = (cwd / os.path.expanduser(name.strip("'\""))).resolve()
        if path.is_file():
            prose.append(path.read_text(encoding="utf-8", errors="replace"))
    diff = []
    if commit:
        diff.append(_added_lines(_git(cwd, "diff", "--cached")))
        if re.search(r"\s(-a|--all|-am)\b", command):
            diff.append(_added_lines(_git(cwd, "diff")))
    if push:
        base = "@{upstream}" if _git(cwd, "rev-parse", "--abbrev-ref", "@{upstream}").strip() else "origin/HEAD"
        prose.append(_git(cwd, "log", "--format=%B", f"{base}..HEAD"))
        diff.append(_added_lines(_git(cwd, "log", "-p", "--format=", f"{base}..HEAD")))
    return Outgoing(repo, cwd, [p for p in prose if p.strip()], [d for d in diff if d.strip()])


# --- what is private, cached because asking GitHub takes a while ---


def _cache_dir() -> Path:
    return Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "zentei"


def _cached(name: str, fetch: Callable[[], Any]) -> Any:
    path = _cache_dir() / name
    if path.exists() and time.time() - path.stat().st_mtime < CACHE_SECONDS:
        return json.loads(path.read_text("utf-8"))
    value = fetch()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False), "utf-8")
    return value


def _gh(*args: str) -> str:
    done = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=60)
    if done.returncode != 0:
        raise RuntimeError(done.stderr.strip())
    return done.stdout


def is_public(repo: str) -> bool:
    visibility = _cached(
        f"visibility-{repo.replace('/', '__')}.json",
        lambda: _gh("repo", "view", repo, "--json", "visibility", "-q", ".visibility").strip(),
    )
    return visibility == "PUBLIC"


def private_repos() -> list[str]:
    def fetch() -> list[str]:
        out = _gh("api", "--paginate", "user/repos?visibility=private&per_page=100", "--jq", ".[].full_name")
        return sorted(set(out.split()))

    return _cached("private-repos.json", fetch)


def personal_strings() -> list[str]:
    values = {str(Path.home()), store.machine_name()}
    done = subprocess.run(["git", "config", "--global", "user.email"], capture_output=True, text=True)
    values.add(done.stdout.strip())
    with contextlib.suppress(RuntimeError):
        values.add(_cached("user-email.json", lambda: _gh("api", "user", "--jq", '.email // ""').strip()))
    # noreply addresses are made to be published; short values would match too much
    return sorted(v for v in values if len(v) >= 6 and "noreply" not in v)


def context_for(repo: str, state: st.State, private: list[str], personal: list[str]) -> Context:
    records: dict[str, str] = {}
    for pid, ps in state.premises.items():
        if ps.premise.scope not in (GLOBAL, repo):
            records[pid] = ps.premise.statement
    for did, ds in state.decisions.items():
        if ds.decision.scope not in (GLOBAL, repo):
            records[did] = ds.decision.title
    return Context(repo, private, records, personal)
