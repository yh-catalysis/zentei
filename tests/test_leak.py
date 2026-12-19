import json
import subprocess
from pathlib import Path

import pytest

from zentei import cli, leak

CTX = leak.Context(
    repo="me/public-tool",
    private_repos=["me/public-tool", "client/secret-app", "me/notes"],
    records={"pre_secret-app-budget": "月の予算は 200 ドルまでである"},
    personal=["/home/someone", "someone@example.com"],
)


def quotes(text):
    return [f.quote for f in leak.scan(text, CTX)]


def test_scan_finds_names_records_and_personal_details():
    assert quotes("see client/secret-app#3") == ["client/secret-app"]
    assert quotes("the secret-app deploy") == ["secret-app"]
    assert quotes("pre_secret-app-budget による") == ["pre_secret-app-budget"]
    assert quotes("前提: 月の予算は 200 ドルまでである。") == ["月の予算は 200 ドルまでである"]
    assert quotes("cd /home/someone/x") == ["/home/someone"]
    assert quotes("https://claude.ai/code/session_01abc") == ["claude.ai/code/session_"]


def test_scan_leaves_the_own_repository_and_plain_words_alone():
    assert quotes("me/public-tool の README と notes を直す") == []
    assert quotes("secret-apps と mysecret-app は別の言葉") == []


@pytest.mark.parametrize(
    "command,kind",
    [
        ("ls", None),
        ('git commit -m "x"', "commit"),
        ("git -C sub push -u origin b", "push"),
        ("gh pr create --title t --body b", "gh"),
        ("gh issue comment 3 --body-file note.md", "gh"),
        ("gh pr view 3", None),
    ],
)
def test_outgoing_recognises_commands_that_send_text_out(tmp_path, command, kind):
    (tmp_path / "sub").mkdir()
    assert bool(leak.outgoing(command, tmp_path)) == (kind is not None)


def test_outgoing_reads_body_files_and_staged_additions(tmp_path):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / "a.txt").write_text("added line\n")
    subprocess.run(["git", "add", "a.txt"], cwd=tmp_path, check=True)
    (tmp_path / "body.md").write_text("from the file")
    [out] = leak.outgoing("cd . && git commit -F body.md", tmp_path)
    assert "from the file" in out.prose and out.diff == ["added line"]


def test_outgoing_leaves_out_paths_used_only_here(tmp_path):
    (tmp_path / "body.md").write_text("from the file")
    body = tmp_path / "body.md"
    command = f"cd {tmp_path} && git -C {tmp_path} commit -m 'title' && gh pr create --body-file {body} --title t"
    prose = "\n".join(p for out in leak.outgoing(command, tmp_path) for p in out.prose)
    assert str(tmp_path) not in prose
    assert "from the file" in prose and "'title'" in prose and "--title t" in prose


def test_outgoing_follows_cd_in_the_middle_of_the_command(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    command = "cd a && python x.py pre_secret-app-budget && cd ../b && git commit -m m; cd && gh pr create -R o/r"
    places = {out.cwd: out.repo for out in leak.outgoing(command, tmp_path)}
    assert set(places) == {(tmp_path / "b").resolve(), Path.home().resolve()}
    assert places[Path.home().resolve()] == "o/r"


def test_outgoing_splits_writes_to_different_repositories(tmp_path):
    (tmp_path / "a").mkdir()
    outs = leak.outgoing("git -C a commit -m x && git push", tmp_path)
    assert sorted(o.cwd for o in outs) == [tmp_path.resolve(), (tmp_path / "a").resolve()]


def test_review_keeps_only_quoted_findings():
    found = leak.review(
        "t", "me/r", lambda _: {"findings": [{"quote": "q", "reason": "r"}, {"quote": "", "reason": "x"}]}
    )
    assert [(f.quote, f.reason) for f in found] == [("q", "r")]


@pytest.fixture
def hooked(tmp_path, monkeypatch):
    monkeypatch.setenv("ZENTEI_DATA", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setattr(leak, "is_public", lambda repo: repo == "me/public-tool")
    monkeypatch.setattr(leak, "private_repos", lambda: CTX.private_repos)
    monkeypatch.setattr(leak, "personal_strings", lambda: CTX.personal)
    monkeypatch.setattr(leak, "model_runner", lambda model: lambda _: {"findings": [{"quote": "q", "reason": "r"}]})

    def run(command, capsys, *extra):
        event = {"cwd": str(tmp_path), "tool_input": {"command": command}}
        monkeypatch.setattr("sys.stdin", __import__("io").StringIO(json.dumps(event)))
        assert cli.main(["leakcheck", "--hook", *extra]) == 0
        captured = capsys.readouterr()
        run.err = captured.err
        if not captured.out:
            return None
        output = json.loads(captured.out)["hookSpecificOutput"]
        run.reason = output["permissionDecisionReason"]
        return output["permissionDecision"]

    return run


def test_hook_denies_exact_matches_every_time(hooked, capsys):
    command = "gh pr create -R me/public-tool --body 'about client/secret-app'"
    assert hooked(command, capsys) == "deny"
    assert hooked(command, capsys) == "deny"


def test_hook_returns_model_findings_to_claude_then_asks_the_person_about_the_same_text(hooked, capsys):
    assert hooked("gh pr create -R me/public-tool --body 'fine'", capsys) == "deny"
    assert "「q」: r" in hooked.reason and "利用者に見せ" in hooked.reason
    assert hooked("gh pr create -R me/public-tool --body 'fine'", capsys) == "ask"
    assert "「q」: r" in hooked.reason and "Yes:" in hooked.reason and "No:" in hooked.reason
    assert hooked("gh pr create -R me/public-tool --body 'rewritten'", capsys) == "deny"
    assert hooked("gh pr create -R me/public-tool --body 'fine'", capsys, "--no-model") is None
    assert hooked("gh pr create -R me/notes --body 'about client/secret-app'", capsys) is None
    assert hooked("echo hi", capsys) is None


def test_hook_lets_body_file_paths_under_the_home_directory_through(hooked, capsys, tmp_path, monkeypatch):
    monkeypatch.setattr(leak, "personal_strings", lambda: [str(tmp_path)])
    (tmp_path / "body.md").write_text("fine")
    command = f"gh issue create -R me/public-tool --body-file {tmp_path / 'body.md'}"
    assert hooked(command, capsys, "--no-model") is None
    assert hooked(f"gh issue create -R me/public-tool --body 'see {tmp_path}'", capsys, "--no-model") == "deny"


def test_hook_skips_a_private_write_after_public_work(hooked, capsys, tmp_path, monkeypatch):
    monkeypatch.setattr(leak.store, "scope_of", lambda cwd: "me/notes" if cwd.name == "notes" else "me/public-tool")
    (tmp_path / "notes").mkdir()
    command = "echo pre_secret-app-budget && cd notes && git commit -m 'client/secret-app'"
    assert hooked(command, capsys) is None
    assert hooked("cd notes && git commit -m x && cd .. && git commit -m 'client/secret-app'", capsys) == "deny"


def test_hook_lets_the_command_through_when_it_cannot_check(hooked, capsys, monkeypatch):
    def broken(repo):
        raise RuntimeError("offline")

    monkeypatch.setattr(leak, "is_public", broken)
    assert hooked("gh pr create -R me/public-tool --body 'about client/secret-app'", capsys) is None
    assert "通します" in hooked.err
