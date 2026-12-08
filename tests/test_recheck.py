import json
from datetime import UTC, date, datetime, timedelta

import pytest

from zentei import cli
from zentei import recheck as rc
from zentei.model import Event
from zentei.state import apply, fold, impact


def ev(n: int, type: str, data: dict) -> Event:
    at = datetime(2026, 1, 1, tzinfo=UTC) + timedelta(minutes=n)
    return Event(id=f"evt_{n:032x}", at=at, machine="a", type=type, data=data)


def premise(pid: str, **extra) -> dict:
    return {"id": pid, "statement": "s", "kind": "fact", "scope": "global", "as_of": "2026-01-01"} | extra


def decision(did: str, deps: list[dict]) -> dict:
    return {"id": did, "scope": "o/r", "title": "t", "chosen": "c", "depends_on": deps}


TODAY = date(2026, 6, 1)


def state_with(*premises):
    events = [ev(n, "premise.added", p) for n, p in enumerate(premises, 1)]
    return fold(events)


def test_targets_are_old_or_unconfirmed_facts_oldest_first():
    s = state_with(
        premise("pre_recent", as_of="2026-05-01"),
        premise("pre_old", as_of="2025-01-01"),
        premise("pre_never", as_of=None),
        premise("pre_plan", kind="situation", as_of=None),
        premise("pre_other-repo", as_of=None, scope="a/b"),
    )
    ids = [ps.premise.id for ps in rc.targets(s, TODAY, 90, None)]
    assert ids == ["pre_never", "pre_other-repo", "pre_old"]
    assert [ps.premise.id for ps in rc.targets(s, TODAY, 90, "o/r")] == ["pre_never", "pre_old"]


def test_broken_result_is_recorded_with_its_sources_and_reaches_the_decisions():
    s = fold(
        [
            ev(1, "premise.added", premise("pre_price", as_of="2025-01-01")),
            ev(2, "decision.added", decision("dec_x", [{"on": "pre_price", "strength": "critical"}])),
        ]
    )

    def run(prompt):
        assert "2025-01-01" in prompt
        return {"result": "broken", "evidence": "値上げされた。", "sources": ["https://example.com/pricing"]}

    verdict = rc.check(s.premises["pre_price"], run, "m", TODAY)
    assert verdict.event.data["evidence"] == "値上げされた。 https://example.com/pricing"
    assert verdict.event.origin.extractor == "recheck:m"
    apply(s, verdict.event)
    assert [f.decision.id for f in impact(s)] == ["dec_x"]


def test_unknown_result_is_not_recorded():
    s = state_with(premise("pre_vague", as_of=None))
    verdict = rc.check(
        s.premises["pre_vague"], lambda _: {"result": "unknown", "evidence": "", "sources": []}, "m", TODAY
    )
    assert verdict.event is None


def test_undecided_premises_are_skipped_until_the_cutoff(tmp_path, monkeypatch):
    monkeypatch.setenv("ZENTEI_MACHINE", "m")
    s = state_with(premise("pre_vague", as_of=None), premise("pre_clear", as_of=None))
    unknowns = rc.Unknowns(tmp_path)
    unknowns.record("pre_vague", date(2026, 5, 1))
    later = rc.Unknowns(tmp_path).seen
    assert [ps.premise.id for ps in rc.targets(s, TODAY, 90, None, later)] == ["pre_clear"]
    assert len(rc.targets(s, date(2026, 9, 1), 90, None, later)) == 2


@pytest.fixture
def data(tmp_path, monkeypatch):
    monkeypatch.setenv("ZENTEI_DATA", str(tmp_path))
    monkeypatch.setenv("ZENTEI_MACHINE", "m")
    return tmp_path


def test_recheck_tells_only_what_each_break_newly_affects(data, capsys, monkeypatch):
    items = [
        {"type": "premise.added", "data": premise("pre_a", as_of=None)},
        {"type": "premise.added", "data": premise("pre_b", as_of=None)},
        {"type": "decision.added", "data": decision("dec_a", [{"on": "pre_a", "strength": "critical"}])},
        {"type": "decision.added", "data": decision("dec_b", [{"on": "pre_b", "strength": "critical"}])},
    ]
    (data / "in.json").write_text(json.dumps(items), encoding="utf-8")
    assert cli.main(["apply", str(data / "in.json")]) == 0
    monkeypatch.setattr(rc, "web_runner", lambda model: lambda _: {"result": "broken", "evidence": "e", "sources": []})
    capsys.readouterr()
    assert cli.main(["recheck"]) == 0
    out = capsys.readouterr().out
    assert out.count("`dec_a`") == 1 and out.count("`dec_b`") == 1

    monkeypatch.setattr(rc, "web_runner", lambda model: lambda _: {"result": "holds", "evidence": "e", "sources": []})
    assert cli.main(["recheck"]) == 0
    assert "調べ直す前提はありません" in capsys.readouterr().out
    assert cli.main(["recheck", "pre_a"]) == 0
    assert cli.main(["impact"]) == 0
    assert "`dec_a`" not in capsys.readouterr().out
    assert cli.main(["recheck", "pre_missing"]) == 1
    assert cli.main(["recheck", "--limit", "1", "pre_a", "pre_b"]) == 0
    assert "2 件のうち 2 件" in capsys.readouterr().out


def test_prompt_carries_what_the_decisions_rejected_and_why():
    s = fold(
        [
            ev(1, "premise.added", premise("pre_needs-data")),
            ev(
                2,
                "decision.added",
                decision("dec_no-block", [{"on": "pre_needs-data", "role": "rules_out", "alternative": "in app"}])
                | {"alternatives": [{"option": "in app", "reason": "needs data"}, {"option": "CDN", "reason": "dns"}]},
            ),
        ]
    )
    prompt = rc.build_prompt(s.premises["pre_needs-data"], TODAY, s)
    assert "却下した案: CDN（理由: dns）" in prompt
    assert "却下した案: CDN" not in rc.build_prompt(s.premises["pre_needs-data"], TODAY)
