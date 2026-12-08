"""Have a model with web access check again the premises about the outside world."""

from __future__ import annotations

import json
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from zentei import state as st
from zentei import store
from zentei.model import GLOBAL, Event

Runner = Callable[[str], dict[str, Any]]

TOOLS = "WebSearch,WebFetch"

SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["result", "evidence", "sources"],
    "properties": {
        "result": {"enum": ["holds", "broken", "unknown"]},
        "evidence": {"type": "string"},
        "sources": {"type": "array", "items": {"type": "string"}},
    },
}

SYSTEM = (
    "前提が今も成り立つかを、Web の公開情報で確かめる。"
    "公式の文書、料金表、変更履歴のような一次情報を優先する。"
    "根拠の URL を開いて読んだうえで決める。決められなければ unknown を返す。"
    "broken は、前提の文そのものが否定されたときだけに使う。"
)


class Unknowns:
    """Premises that came back undecided, and when, so later runs skip them for a while.

    Kept per machine, like events; every machine's file is read.
    """

    def __init__(self, root: Path) -> None:
        self.dir = root / "recheck"
        self.path = self.dir / f"{store.machine_name()}.json"
        self.seen: dict[str, date] = {}
        for f in sorted(self.dir.glob("*.json")):
            for pid, day in json.loads(f.read_text("utf-8")).items():
                self.seen[pid] = max(self.seen.get(pid, date.min), date.fromisoformat(day))

    def record(self, premise_id: str, day: date) -> None:
        own = json.loads(self.path.read_text("utf-8")) if self.path.exists() else {}
        own[premise_id] = day.isoformat()
        self.seen[premise_id] = day
        self.dir.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(own, ensure_ascii=False, indent=1, sort_keys=True) + "\n", "utf-8")


def targets(
    state: st.State, today: date, older_than: int, scope: str | None, undecided: dict[str, date] | None = None
) -> list[st.PremiseState]:
    """Facts never confirmed, or confirmed before the cutoff: the oldest first, then the more relied on.

    Those that came back undecided after the cutoff are left out: public sources will hardly say more so soon.
    """
    cutoff = today - timedelta(days=older_than)
    undecided = undecided or {}
    key = st.importance(state)
    chosen = [
        ps
        for ps in state.premises.values()
        if ps.premise.kind == "fact"
        and ps.status != "broken"
        and (ps.premise.as_of is None or ps.premise.as_of < cutoff)
        and (not scope or ps.premise.scope in (scope, GLOBAL))
        and undecided.get(ps.premise.id, date.min) < cutoff
    ]
    return sorted(chosen, key=lambda ps: (ps.premise.as_of or date.min, key(ps.premise.id)))


def _decisions_on(state: st.State, premise_id: str) -> list[str]:
    """The active decisions resting on the premise, with what they chose and what they rejected and why."""
    lines = []
    for ds in state.decisions.values():
        d = ds.decision
        if ds.status != "active" or not any(dep.on == premise_id for dep in state.dependencies(d)):
            continue
        lines.append(f"- 判断: {d.title}（採った案: {d.chosen}）")
        lines += [f"  - 却下した案: {a.option}（理由: {a.reason}）" for a in d.alternatives]
    return lines


def build_prompt(ps: st.PremiseState, today: date, state: st.State | None = None) -> str:
    p = ps.premise
    lines = [
        f"今日は {today} である。次の前提が今も成り立つかを確かめる。",
        "",
        f"- 前提: {p.statement}",
        f"- 崩れる条件: {p.breaks_when or '（書かれていない。前提の文が成り立たなくなったら崩れたとする）'}",
        f"- 前に確かめた日: {p.as_of or 'なし'}",
    ]
    if ps.evidence:
        lines.append(f"- 前の根拠: {ps.evidence}")
    context = _decisions_on(state, p.id) if state else []
    if context:
        lines += ["", "この前提に依拠している判断（参考。判断の良し悪しは評価しない）:", *context]
    lines += [
        "",
        "返すもの:",
        "- result: 成り立つなら holds、崩れる条件を満たすなら broken、一次情報で決められないなら unknown",
        "- evidence: 決めた理由を1〜2文で。根拠にした記述の要点を含める",
        "- sources: 読んで根拠にした URL",
        "",
        "判定の決まり:",
        "- broken は、一次情報が前提の文そのものを否定したときだけに使う",
        "- 「〜ことがある」「〜場合がある」という前提は、そうならなかった例があっても崩れない。"
        "そうなりうることを一次情報が否定したときだけ broken とする",
        "- 前提がある手段や製品について述べているとき、別の手段や製品で同じことができても、その前提は崩れない",
        "- 上の判断で却下した案を使うことを前提にした反論では、broken としない。"
        "却下した案は、別の理由ですでに使わないと決めている",
        "- 前提の文の一部だけが変わっていて、崩れる条件を満たさないときは holds とし、変わった点を evidence に書く",
        "- 前提が非公開のコード、設計、手元の環境、特定の組織の事情についてのもので、公開情報では確かめられないときは、"
        "調べずに unknown を返す",
    ]
    return "\n".join(lines)


def web_runner(model: str) -> Runner:
    def run(prompt: str) -> dict[str, Any]:
        with tempfile.TemporaryDirectory() as empty:
            done = subprocess.run(
                ["claude", "-p", "--model", model, "--output-format", "json", "--no-session-persistence"]
                + ["--tools", TOOLS, "--allowedTools", TOOLS, "--setting-sources", "", "--strict-mcp-config"]
                + ["--system-prompt", SYSTEM, "--json-schema", json.dumps(SCHEMA)],
                input=prompt,
                capture_output=True,
                text=True,
                cwd=empty,
                timeout=900,
            )
        if done.returncode != 0:
            raise RuntimeError(done.stderr.strip() or done.stdout.strip()[:500])
        output = json.loads(done.stdout).get("structured_output")
        if not isinstance(output, dict) or output.get("result") not in ("holds", "broken", "unknown"):
            raise RuntimeError("the model returned no structured output")
        return output

    return run


@dataclass
class Verdict:
    premise: st.PremiseState
    result: str
    evidence: str
    event: Event | None


def check(ps: st.PremiseState, run: Runner, model: str, today: date, state: st.State | None = None) -> Verdict:
    output = run(build_prompt(ps, today, state))
    sources = [s for s in output.get("sources", []) if s.strip()]
    evidence = " ".join([output["evidence"].strip(), *sources]).strip()
    if output["result"] == "unknown":
        return Verdict(ps, "unknown", evidence, None)
    data = {"premise": ps.premise.id, "result": output["result"], "as_of": today.isoformat()}
    if evidence:
        data["evidence"] = evidence
    event = store.new_event("premise.checked", data, {"kind": "manual", "extractor": f"recheck:{model}"})
    return Verdict(ps, output["result"], evidence, event)
