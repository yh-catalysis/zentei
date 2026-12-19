"""Command line: take in events, check premises, and ask what is affected."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path

from pydantic import ValidationError

from zentei import harvest as hv
from zentei import leak, store
from zentei import recheck as rc
from zentei import state as st
from zentei.model import GLOBAL, Event

STATUS_LABEL = {"holds": "成立", "broken": "崩れた", "unverified": "未確認"}


def _load(root: Path) -> tuple[list[Event], st.State]:
    events = store.read_events(root)
    return events, st.fold(events)


def _read_items(path: str) -> list[dict]:
    text = sys.stdin.read() if path == "-" else Path(path).read_text(encoding="utf-8")
    text = text.strip()
    if text.startswith("["):
        return json.loads(text)
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def cmd_apply(args: argparse.Namespace) -> int:
    """Validate the whole batch against the current state before writing any of it."""
    root = store.data_dir()
    _, state = _load(root)
    accepted, errors = [], []
    for index, item in enumerate(_read_items(args.file), 1):
        try:
            event = store.new_event(item["type"], item["data"], item.get("origin"))
        except (KeyError, TypeError, ValidationError) as e:
            detail = e.errors()[0] if isinstance(e, ValidationError) else {"msg": repr(e), "loc": ()}
            where = ".".join(str(x) for x in detail["loc"])
            errors.append(f"{index}: {where}: {detail['msg']}" if where else f"{index}: {detail['msg']}")
            continue
        reason = st.problem(state, event)
        if reason:
            errors.append(f"{index}: {reason}")
            continue
        st.apply(state, event)
        accepted.append(event)
    if errors:
        print("\n".join(errors), file=sys.stderr)
        print(f"{len(errors)} 件に問題があるため、何も書き込んでいません", file=sys.stderr)
        return 1
    if not args.dry_run:
        store.append_events(root, accepted)
    print(f"{len(accepted)} 件を{'確認しました（書き込みなし）' if args.dry_run else '書き込みました'}")
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    root = store.data_dir()
    _, state = _load(root)
    data = {"premise": args.premise, "result": args.result, "as_of": (args.as_of or date.today()).isoformat()}
    if args.evidence:
        data["evidence"] = args.evidence
    event = store.new_event("premise.checked", data)
    if reason := st.problem(state, event):
        print(reason, file=sys.stderr)
        return 1
    store.append_events(root, [event])
    st.apply(state, event)
    _print_findings(state, st.impact(state))
    return 0


def _premise_line(ps: st.PremiseState) -> str:
    p = ps.premise
    line = f"- [{STATUS_LABEL[ps.status]}] `{p.id}` ({p.kind}) {p.statement}"
    if p.as_of:
        line += f"（{p.as_of} 時点）"
    if p.breaks_when:
        line += f" / 崩れる条件: {p.breaks_when}"
    return line


def _print_findings(state: st.State, findings: list[st.Finding], limit: int | None = None, rest_hint: str = "") -> None:
    """Decisions in each section are ordered by importance; past the limit, only their number is told."""

    def statement(record_id: str) -> str:
        if record_id in state.premises:
            return f"`{record_id}` {state.premises[record_id].premise.statement}"
        if record_id in state.decisions:
            return f"`{record_id}` {state.decisions[record_id].decision.title}"
        return f"`{record_id}`"

    if not findings:
        print("影響を受ける判断はありません")
        return
    sections = [
        ("見直しが要る判断", lambda f: f.needs_review),
        ("根拠が減った判断", lambda f: f.weakened and not f.needs_review),
        ("却下した案が復活しうる判断", lambda f: f.revivable),
    ]
    key = st.importance(state)
    for title, pick in sections:
        chosen = sorted((f for f in findings if pick(f)), key=lambda f: key(f.decision.id))
        if not chosen:
            continue
        print(f"## {title}\n")
        for f in chosen[:limit]:
            d = f.decision
            print(f"- `{d.id}` [{d.scope}] {d.title}: {d.chosen}")
            if title.startswith("却下"):
                for option, causes in f.revivable.items():
                    print(f"  - 復活しうる案: {option}")
                    for cause in causes:
                        print(f"    - 却下の根拠だった: {statement(cause)}")
            else:
                for cause in f.needs_review if title.startswith("見直し") else f.weakened:
                    print(f"  - {statement(cause)}")
        _print_rest(len(chosen) - len(chosen[:limit]), rest_hint)
        print()


def _print_rest(rest: int, hint: str) -> None:
    if rest > 0:
        print(f"- ほかに {rest} 件。{hint}" if hint else f"- ほかに {rest} 件")


def cmd_impact(args: argparse.Namespace) -> int:
    _, state = _load(store.data_dir())
    unknown = [p for p in args.premise if not state.has(p)]
    if unknown:
        print(f"unknown records: {unknown}", file=sys.stderr)
        return 1
    _print_findings(state, st.impact(state, args.premise))
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    _, state = _load(store.data_dir())
    premises = [ps for ps in state.premises.values() if not args.scope or ps.premise.scope == args.scope]
    decisions = [ds for ds in state.decisions.values() if not args.scope or ds.decision.scope == args.scope]
    print(f"## 前提 {len(premises)} 件\n")
    for ps in sorted(premises, key=lambda ps: (ps.premise.scope, ps.premise.id)):
        print(f"{_premise_line(ps)} [{ps.premise.scope}]")
    print(f"\n## 判断 {len(decisions)} 件\n")
    for ds in sorted(decisions, key=lambda ds: (ds.decision.scope, ds.decision.id)):
        d = ds.decision
        print(f"- [{ds.status}] `{d.id}` [{d.scope}] {d.title}: {d.chosen}（依存 {len(d.depends_on)} 件）")
    for warning in state.warnings:
        print(f"warning: {warning}", file=sys.stderr)
    return 0


# Records are written from every repository, so the rules for writing one travel with the summary.
PREMISE_RULES = """\
前提を記録するときは、次を守ること（詳しくは zentei の README の「前提の線引き」）。
- 判断自身の理由、判断や却下した案から当然に出てくる帰結は、前提にしない。
- 今ある実装や設定で、別の判断がその上に立っているものは前提にする。
- 誰か、どのアプリか、何の数字かを省かずに書く。振る舞いの見込みは言い切らず「〜することがある」と書く。
- 今の事実と食い違って見えても、文が曖昧なだけなら崩れたとせず、取り下げて具体的な文に書き直す。
"""


def cmd_context(args: argparse.Namespace) -> int:
    """A short summary for a coding agent to read at the start of work in one repository.

    It lists what needs attention and what other repositories share, not every record:
    the full list would cost attention at the start of every session.
    """
    args.scope = args.scope or store.scope_of(Path.cwd())
    if not args.scope:
        return 0
    _, state = _load(store.data_dir())
    premises, decisions = st.in_scope(state, args.scope)
    shared = sum(1 for ps in state.premises.values() if ps.premise.scope == GLOBAL)
    if not premises and not decisions and not shared:
        return 0
    active = [ds.decision for ds in decisions if ds.status == "active"]
    print(f"# このリポジトリの判断が依拠している前提（{args.scope}）\n")
    print(f"判断 {len(active)} 件、前提 {len(premises)} 件の記録がある。")
    print("作業中に、前提と食い違う情報に気づいたら利用者に知らせること。")
    if premises or decisions:
        print(f"全件は `zentei list --scope {args.scope}` で出る。")
        print("ある前提が崩れたときの影響は `zentei impact <前提の id>` で出る。")
    print(f"ほかのリポジトリで確かめた、この利用者の環境やサービスについての前提が {shared} 件ある。")
    print("技術的な方針や設計を答える前に、`zentei find <言葉>...` を1回実行すること。")
    print("言葉は、話題に出てくる環境・サービス・道具・関数の名前を3〜6語並べる。")
    print("例: `zentei find docker postgres healthcheck compose`")
    print("どれかを含む記録が、多く含む順に出る。\n")
    print(PREMISE_RULES)
    findings = [f for f in st.impact(state) if f.decision.scope == args.scope]
    if findings:
        _print_findings(state, findings, args.limit, "全件は `zentei impact` で出る。")
    critical = {dep.on for d in active for dep in state.dependencies(d) if dep.strength == "critical"}
    groups = [
        ("確かめていない前提", lambda ps: ps.status == "unverified"),
        ("崩れたら判断の見直しが要る前提", lambda ps: ps.status == "holds" and ps.premise.id in critical),
    ]
    key = st.importance(state)
    for title, pick in groups:
        chosen = sorted((ps for ps in premises if pick(ps)), key=lambda ps: key(ps.premise.id))
        if chosen:
            print(f"## {title}\n")
            print("\n".join(_premise_line(ps) for ps in chosen[: args.limit]))
            _print_rest(len(chosen) - args.limit, f"全件は `zentei list --scope {args.scope}` で出る。")
            print()
    return 0


def cmd_find(args: argparse.Namespace) -> int:
    """Records whose id or text contains any of the words, those containing more of them first.

    Whoever searches does not know how a record was worded, so a record is not required
    to contain every word. Among records containing as many, the more important come first.
    """
    _, state = _load(store.data_dir())
    words = {w.casefold() for w in args.words}

    def hits(*texts: str | None) -> int:
        text = " ".join(t for t in texts if t).casefold()
        return sum(w in text for w in words)

    key = st.importance(state)
    found: list[tuple[int, tuple, str]] = []
    for ps in state.premises.values():
        p = ps.premise
        if (not args.scope or p.scope == args.scope) and (n := hits(p.id, p.statement, p.breaks_when)):
            found.append((-n, key(p.id), f"{_premise_line(ps)} [{p.scope}]"))
    for ds in state.decisions.values():
        d = ds.decision
        if (not args.scope or d.scope == args.scope) and (n := hits(d.id, d.title, d.chosen)):
            found.append((-n, key(d.id), f"- [判断] `{d.id}` [{d.scope}] {d.title}: {d.chosen}"))
    if not found:
        print("該当する記録はありません")
        return 0
    found.sort()
    print("\n".join(line for _, _, line in found[: args.limit]))
    if len(found) > args.limit:
        print(f"ほかに {len(found) - args.limit} 件あります。言葉を足すか、--limit を上げてください")
    return 0


def cmd_harvest(args: argparse.Namespace) -> int:
    """Read each new or changed file, and write what was extracted from it before moving to the next."""
    root = store.data_dir()
    ledger = hv.Ledger(root)
    run = hv.claude_runner(args.model)
    failed = 0
    for name in args.files:
        source = hv.make_source(Path(name), args.scope, args.kind, args.date)
        if not args.force and not ledger.is_new(source):
            print(f"済み  {source.ref}")
            continue
        _, state = _load(root)
        try:
            result = hv.extract(source, state, run, args.model)
        except (RuntimeError, OSError, ValueError, KeyError) as e:
            failed += 1
            print(f"失敗  {source.ref}: {e}", file=sys.stderr)
            continue
        if result.errors:
            failed += 1
            print(f"失敗  {source.ref}: " + " / ".join(result.errors[:3]), file=sys.stderr)
            continue
        if not args.dry_run:
            store.append_events(root, result.events)
            ledger.record(source, result.questions)
        added = [e.type.split(".")[0] for e in result.events]
        counts = f"前提 {added.count('premise')} / 判断 {added.count('decision')} / 質問 {len(result.questions)}"
        print(f"取込  {source.ref}: {counts}")
    return 1 if failed else 0


def _finding_key(f: st.Finding) -> tuple:
    revivable = tuple(sorted((option, tuple(causes)) for option, causes in f.revivable.items()))
    return (f.decision.id, tuple(f.needs_review), tuple(f.weakened), revivable)


def cmd_recheck(args: argparse.Namespace) -> int:
    """Check one premise at a time, and write each result before moving to the next."""
    root = store.data_dir()
    _, state = _load(root)
    today = date.today()
    unknowns = rc.Unknowns(root)
    if args.premise:
        missing = [pid for pid in args.premise if state.resolve(pid) not in state.premises]
        if missing:
            print(f"unknown premises: {missing}", file=sys.stderr)
            return 1
        chosen = [state.premises[state.resolve(pid)] for pid in args.premise]
    else:
        chosen = rc.targets(state, today, args.older_than, args.scope, unknowns.seen)
    if not chosen:
        print("調べ直す前提はありません")
        return 0
    limit = len(chosen) if args.premise else args.limit
    print(f"対象 {len(chosen)} 件のうち {min(len(chosen), limit)} 件を調べます")
    run = rc.web_runner(args.model)
    label = {"holds": "成立", "broken": "崩れた", "unknown": "不明"}
    failed = 0
    for ps in chosen[:limit]:
        try:
            verdict = rc.check(ps, run, args.model, today, state)
        except (RuntimeError, OSError, ValueError, KeyError) as e:
            failed += 1
            print(f"失敗    `{ps.premise.id}`: {e}", file=sys.stderr)
            continue
        print(f"{label[verdict.result]:<6}`{ps.premise.id}` {ps.premise.statement}")
        print(f"        {verdict.evidence}")
        if args.dry_run:
            continue
        if not verdict.event:
            unknowns.record(ps.premise.id, today)
            continue
        before = {_finding_key(f) for f in st.impact(state)}
        store.append_events(root, [verdict.event])
        st.apply(state, verdict.event)
        new = [f for f in st.impact(state) if _finding_key(f) not in before]
        if new:
            _print_findings(state, new)
    return 1 if failed else 0


def _report(findings: list[leak.Finding]) -> str:
    seen, lines = set(), []
    for f in findings:
        if (f.quote, f.reason) not in seen:
            seen.add((f.quote, f.reason))
            lines.append(f"- 「{f.quote}」: {f.reason}")
    return "\n".join(lines)


def _leak_findings(repo: str, prose: list[str], diff: list[str], model: str | None) -> tuple[list, list]:
    _, state = _load(store.data_dir())
    ctx = leak.context_for(repo, state, leak.private_repos(), leak.personal_strings())
    exact = [f for text in prose + diff for f in leak.scan(text, ctx)]
    judged = []
    if model and not exact and prose:
        judged = leak.review("\n\n".join(prose), repo, leak.model_runner(model))
    return exact, judged


def _hook_decision(decision: str, reason: str) -> None:
    output = {"hookEventName": "PreToolUse", "permissionDecision": decision, "permissionDecisionReason": reason}
    print(json.dumps({"hookSpecificOutput": output}, ensure_ascii=False))


LEAK_HEAD = "公開リポジトリ {} に出す文章に、公開してはいけない可能性のある箇所があります。"

JUDGED_TO_CLAUDE = """モデルの判定なので誤りもありえます。
このコマンドは実行していません。指摘した箇所と理由を利用者に見せ、次のどちらにするかを選んでもらってください。
- 書き直す: 指摘した箇所を、誰にでも当てはまる問題と設計の理由に書き直して実行する。書き直した文章も調べます
- このまま出す: 同じコマンドを変えずに実行し直す。そのときは確認画面で、このまま公開してよいかを利用者に尋ねます"""

JUDGED_TO_PERSON = """この文章は一度 Claude に差し戻し済みで、Claude は変えずに出そうとしています。
モデルの判定なので誤りもありえます。
- Yes: このまま実行し、全世界に公開します
- No: 実行しません。理由は Claude に伝わらないので、続けて書き直しを頼んでください"""


def cmd_leakcheck(args: argparse.Namespace) -> int:
    """Exact matches are refused. What only the model finds can be wrong, so it is refused once with the
    findings, for Claude to rewrite or to ask the person; the same text sent again is put to the person.

    A first refusal is what reaches Claude: the reason of an "ask" is shown only to the person, and a
    "No" there tells Claude nothing.

    Anything that keeps the check from running lets the command through: the check must not stop work.
    """
    model = None if args.no_model else args.model
    if args.hook:
        try:
            event = json.loads(sys.stdin.read())
            outs = leak.outgoing(event.get("tool_input", {}).get("command", ""), Path(event.get("cwd") or "."))
            found = []
            for out in outs:
                if out.repo and leak.is_public(out.repo):
                    found.append((out, *_leak_findings(out.repo, out.prose, out.diff, model)))
            exact = [(out.repo, ex) for out, ex, _ in found if ex]
            judged = [(out, ju) for out, _, ju in found if ju]
            if exact:
                body = "\n".join(f"{LEAK_HEAD.format(repo)}\n{_report(ex)}" for repo, ex in exact)
                _hook_decision("deny", f"{body}\nこのコマンドは実行していません。書き直してから実行してください。")
            elif judged:
                body = "\n".join(f"{LEAK_HEAD.format(out.repo)}\n{_report(ju)}" for out, ju in judged)
                fresh = [out for out, _ in judged if not leak.was_reported(out.repo, out.prose + out.diff)]
                for out in fresh:
                    leak.mark_reported(out.repo, out.prose + out.diff)
                if fresh:
                    _hook_decision("deny", f"{body}\n{JUDGED_TO_CLAUDE}")
                else:
                    _hook_decision("ask", f"{body}\n{JUDGED_TO_PERSON}")
        except Exception as e:  # noqa: BLE001 - see the docstring
            print(f"zentei leakcheck: 調べられなかったので通します: {e}", file=sys.stderr)
        return 0
    repo = args.repo or store.scope_of(Path.cwd())
    if not repo:
        print("リポジトリが分かりません。--repo で指定してください", file=sys.stderr)
        return 2
    texts = [Path(f).read_text(encoding="utf-8") if f != "-" else sys.stdin.read() for f in args.files or ["-"]]
    exact, judged = _leak_findings(repo, texts, [], model)
    if not exact and not judged:
        print("見つかりませんでした")
        return 0
    if exact:
        print(f"## 一致したもの\n\n{_report(exact)}\n")
    if judged:
        print(f"## モデルが挙げたもの\n\n{_report(judged)}\n")
    return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="zentei", description="判断が依拠する前提を記録し、影響を照会する")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("apply", help="イベントを検証して取り込む（JSON の配列、または JSON Lines）")
    p.add_argument("file", help="ファイルのパス。- で標準入力")
    p.add_argument("--dry-run", action="store_true", help="検証だけ行い、書き込まない")
    p.set_defaults(func=cmd_apply)

    p = sub.add_parser("check", help="前提を確かめた結果を記録する")
    p.add_argument("premise")
    p.add_argument("result", choices=["holds", "broken"])
    p.add_argument("--as-of", type=date.fromisoformat)
    p.add_argument("--evidence")
    p.set_defaults(func=cmd_check)

    p = sub.add_parser("impact", help="崩れた前提の影響を出す。前提を指定すると、崩れたと仮定して出す")
    p.add_argument("premise", nargs="*")
    p.set_defaults(func=cmd_impact)

    p = sub.add_parser("list", help="前提と判断の一覧")
    p.add_argument("--scope")
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("context", help="エージェントに読ませる、リポジトリごとの要約")
    p.add_argument("--scope", help="owner/name。省くと、作業ディレクトリの origin から決める")
    p.add_argument("--limit", type=int, default=5, help="見出しごとの件数の上限")
    p.set_defaults(func=cmd_context)

    p = sub.add_parser("find", help="言葉で前提と判断を探す（多くの言葉を含むものから順に出す）")
    p.add_argument("words", nargs="+")
    p.add_argument("--scope", help="owner/name、または global")
    p.add_argument("--limit", type=int, default=10, help="件数の上限")
    p.set_defaults(func=cmd_find)

    p = sub.add_parser("recheck", help="確かめた日が古い外の事実を、Web で調べ直して記録する")
    p.add_argument("premise", nargs="*", help="調べ直す前提。指定すると、崩れた前提も含めてこれだけを調べる")
    p.add_argument("--scope", help="owner/name。そのリポジトリの前提と、共通の前提だけを調べる")
    p.add_argument("--older-than", type=int, default=90, help="これより前（日数）に確かめた前提を対象にする")
    p.add_argument("--limit", type=int, default=5, help="1回に調べる件数。前提を指定したときは使わない")
    p.add_argument("--model", default="sonnet")
    p.add_argument("--dry-run", action="store_true", help="調べた結果を出すだけで、記録しない")
    p.set_defaults(func=cmd_recheck)

    p = sub.add_parser("leakcheck", help="公開リポジトリに出す文章から、非公開の情報を見つける")
    p.add_argument("files", nargs="*", help="調べる文章のファイル。省くと標準入力")
    p.add_argument("--repo", help="書く先の owner/name。省くと作業ディレクトリの origin から決める")
    p.add_argument(
        "--hook", action="store_true", help="Claude Code の PreToolUse フックとして、標準入力のイベントを調べる"
    )
    p.add_argument("--model", default="haiku", help="一致では見つからない箇所を探すモデル")
    p.add_argument("--no-model", action="store_true", help="モデルで探さず、一致だけを調べる")
    p.set_defaults(func=cmd_leakcheck)

    p = sub.add_parser("harvest", help="意思決定ドキュメントやメモリから、前提と判断を抜き出して取り込む")
    p.add_argument("files", nargs="+")
    p.add_argument("--scope", required=True, help="owner/name")
    p.add_argument("--kind", choices=["doc", "memory"], required=True)
    p.add_argument("--model", default="haiku")
    p.add_argument("--date", type=date.fromisoformat, help="文書の日付。省くと、Git の履歴やメモリの更新日から取る")
    p.add_argument("--force", action="store_true", help="読んだことのある文書も読み直す")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=cmd_harvest)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
