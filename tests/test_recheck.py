from datetime import UTC, date, datetime, timedelta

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
