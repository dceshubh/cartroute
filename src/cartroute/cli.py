"""Command-line entry point: `uv run cartroute <command> --help`."""

from __future__ import annotations

import argparse
import sys
from datetime import date
from pathlib import Path
from typing import Any

from langchain_core.messages import HumanMessage

from cartroute.config import Settings, load_settings
from cartroute.data.world import World, load_world, plan_request_for, resolve_list
from cartroute.domain.models import Plan, PlanStatus
from cartroute.evals.baselines import run_e0
from cartroute.evals.harness import check_runs
from cartroute.solver.solver import solve
from cartroute.solver.verify import brute_force_objective, milp_objective

DEMO_WORLD = Path("examples/demo_world")
SYNTHETIC_BANNER = "!! SYNTHETIC world: numbers below are for demonstration only, not results.\n"


def _world(args: argparse.Namespace) -> World:
    world = load_world(
        Path(args.world),
        Path(args.private) if args.private else None,
        Path(args.chains) if args.chains else None,
    )
    if world.synthetic:
        print(SYNTHETIC_BANNER)
    return world


def _date(args: argparse.Namespace) -> date:
    return date.fromisoformat(args.date) if args.date else date.today()


def format_plan(plan: Plan, world: World, labels: dict[str, str] | None = None) -> str:
    labels = labels or {}

    def names(ids: tuple[str, ...]) -> str:
        return ", ".join(labels.get(i, i) for i in ids)

    out: list[str] = []
    if plan.status is PlanStatus.INFEASIBLE:
        out.append("No feasible plan.")
        out += [f"  - {n}" for n in plan.notes]
        if plan.unavailable_item_ids:
            out.append(f"  not sold at any eligible store: {names(plan.unavailable_item_ids)}")
        return "\n".join(out)
    cards = {c.card_id: c.name for c in world.cards}
    for stop in plan.stops:
        card = cards.get(stop.card_id or "", "no accepted card configured")
        out.append(f"Stop {stop.order}: {stop.store_name}  —  pay with {card} ({stop.reward_rate:.1%} back)")
        for ln in stop.lines:
            prod = world.products[ln.product_id].name
            pack = f"{ln.pack_qty}-pack" if ln.pack_qty > 1 else "single"
            flag = "  [online price]" if ln.online_only else ""
            out.append(
                f"    {ln.label:<14} → {prod:<36} {ln.packs} × {pack:<7} @ ${ln.unit_price_paid:>6.2f} "
                f"= ${ln.line_cost:>6.2f}  ({ln.price_source.value}){flag}"
            )
        out.append(f"    subtotal ${stop.subtotal:.2f}, rewards −${stop.rewards:.2f}")
    out.append("")
    out.append(
        f"Items ${plan.item_cost:.2f} − rewards ${plan.rewards:.2f} = net ${plan.net_cost:.2f}; "
        f"{len(plan.stops)} stop(s), ~{plan.travel_miles:.1f} mi round trip (road estimate)"
    )
    out.append(
        f"Objective (net + stop penalty + travel cost, unrounded): ${plan.objective:.2f}; "
        f"{plan.subsets_evaluated} store combinations evaluated"
    )
    if plan.unavailable_item_ids:
        out.append(
            f"Not sold at any eligible store in a usable pack size: {names(plan.unavailable_item_ids)}"
        )
    if plan.skipped_item_ids:
        out.append(f"Skipped (cheaper to skip at the configured penalty): {names(plan.skipped_item_ids)}")
    out += [f"Note: {n}" for n in plan.notes]
    return "\n".join(out)


def cmd_lists(args: argparse.Namespace) -> int:
    world = _world(args)
    for lst in world.lists:
        flag = " [synthetic]" if lst.synthetic else ""
        print(
            f"{lst.list_id:<24} {len(lst.items):>3} items  captured {lst.captured_at}  ({lst.source}){flag}"
        )
    return 0


def cmd_plan(args: argparse.Namespace) -> int:
    world = _world(args)
    lst = next((x for x in world.lists if x.list_id == args.list), None)
    if lst is None:
        print(f"unknown list {args.list!r}; available: {', '.join(x.list_id for x in world.lists)}")
        return 2
    res = resolve_list(lst, world.products)
    if res.unresolved:
        print(f"Could not match to the catalog (skipped): {', '.join(res.unresolved)}\n")
    overrides: dict[str, Any] = {}
    if args.max_stops is not None:
        overrides["max_stops"] = args.max_stops
    if args.radius is not None:
        overrides["radius_miles"] = args.radius
    if args.only_chains is not None:
        overrides["allowed_chain_ids"] = tuple(c.strip() for c in args.only_chains.split(",") if c.strip())
    req = plan_request_for(world, res.items, _date(args), **overrides)
    plan = solve(req, world.context())
    print(format_plan(plan, world, {i.item_id: i.label for i in res.items}))
    if args.verify:
        bf = brute_force_objective(req, world.context())
        print(
            f"\nIndependent brute-force optimum: {bf:.6f}  (solver: {plan.objective:.6f})"
            if bf is not None
            else "\nBrute force: infeasible"
        )
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    """Solver vs brute force (with travel) and vs MILP (travel-free) for every list in the world."""
    world = _world(args)
    ctx = world.context()
    ok = True
    for lst in world.lists:
        req = plan_request_for(world, resolve_list(lst, world.products).items, _date(args))
        s, bf = solve(req, ctx).objective, brute_force_objective(req, ctx)
        req0 = req.model_copy(update={"mile_cost_usd": 0.0})
        s0, m0 = solve(req0, ctx).objective, milp_objective(req0, ctx)
        match = bf is not None and m0 is not None and abs(s - bf) < 1e-4 and abs(s0 - m0) < 1e-4
        ok &= match
        print(
            f"{lst.list_id:<22} solver={s:.4f} brute-force={bf if bf is None else round(bf, 4)}  | "
            f"travel-free solver={s0:.4f} milp={m0 if m0 is None else round(m0, 4)}  "
            f"{'OK' if match else 'MISMATCH'}"
        )
    return 0 if ok else 1


def cmd_e0(args: argparse.Namespace) -> int:
    world = _world(args)
    out = run_e0(world, Path(args.out), _date(args))
    print((out / "summary.md").read_text())
    print(f"run folder: {out}")
    return 0


def cmd_check_runs(args: argparse.Namespace) -> int:
    problems = check_runs(Path(args.root), allow_synthetic=args.allow_synthetic)
    for p in problems:
        print("FAIL:", p)
    print("check-runs: OK" if not problems else f"check-runs: {len(problems)} problem(s)")
    return 1 if problems else 0


def cmd_demo_chat(args: argparse.Namespace) -> int:
    """Scripted 3-turn conversation with the offline fake router, persisted to SQLite, then re-read."""
    from cartroute.graph.chat_graph import build_chat_graph, sqlite_checkpointer
    from cartroute.llm import chat_model

    state_dir = Path(args.state_dir) if args.state_dir else load_settings().state_dir
    db = state_dir / "demo_chat.sqlite"
    for suffix in ("", "-wal", "-shm"):
        Path(f"{db}{suffix}").unlink(missing_ok=True)
    turns = ["milk, eggs and bread", "add bananas, paneer", "plan my trip for Saturday, max 3 stores"]
    scripted = ['{"intent": "log_items"}', '{"intent": "log_items"}', '{"intent": "plan_trip"}']
    offline = Settings(llm_provider="fake")
    cfg = {"configurable": {"thread_id": "demo-thread"}}
    with sqlite_checkpointer(db) as saver:
        graph = build_chat_graph(chat_model("router", offline, fake_responses=scripted), saver)
        for t in turns:
            state = graph.invoke({"messages": [HumanMessage(t)]}, cfg)
            print(f"you> {t}\n  [intent={state['intent']}]\nbot> {state['messages'][-1].content}\n")
    # Re-open from disk with a brand-new graph and connection to show the thread survived.
    with sqlite_checkpointer(db) as saver:
        snap = build_chat_graph(chat_model("router", offline), saver).get_state(cfg)
    print(
        f"Reloaded thread from {db}: {len(snap.values['messages'])} messages, "
        f"running list = {snap.values.get('running_list')}"
    )
    print("(The router here is a scripted fake model; real intent classification needs OPENAI_API_KEY.)")
    return 0


def cmd_discover(args: argparse.Namespace) -> int:
    from cartroute.data.discovery import OsmDiscovery, OverpassError
    from cartroute.data.world import load_chains

    chains = list(load_chains(Path(args.chains)).values())
    print("Querying OpenStreetMap (public Overpass servers can take up to a minute; results are cached)…")
    try:
        found = OsmDiscovery(chains, Path(args.cache)).discover(
            args.lat, args.lon, args.radius, use_cache=not args.refresh
        )
    except OverpassError as e:
        print(f"Store discovery failed: {e}")
        return 1
    known = [d for d in found if d.chain_id]
    print(f"{len(found)} grocery-type shops within {args.radius} mi; {len(known)} mapped to known chains:\n")
    for d in sorted(found, key=lambda d: (d.chain_id is None, d.chain_id or "", d.name)):
        print(f"  {d.chain_id or '(unknown)':<12} {d.name:<40} {d.lat:.4f},{d.lon:.4f}  {d.osm_ref}")
    return 0


def cmd_kroger_locations(args: argparse.Namespace) -> int:
    from cartroute.data.providers import KrogerClient, KrogerError

    s = load_settings()
    if not s.kroger_configured:
        print("Kroger credentials missing: set KROGER_CLIENT_ID and KROGER_CLIENT_SECRET in .env")
        return 2
    try:
        with KrogerClient(s.kroger_client_id or "", s.kroger_client_secret or "") as client:
            locations = client.locations_near_zip(args.zip, args.radius, args.chain)
    except KrogerError as e:
        print(f"Kroger API error: {e}")
        return 1
    for loc in locations:
        a = loc.get("address") or {}
        print(
            f"{loc.get('locationId', '?'):<10} {str(loc.get('chain') or '?'):<10} {loc.get('name', '?')}  "
            f"{a.get('addressLine1', '')}, {a.get('city', '')}"
        )
    print(f"{len(locations)} location(s)")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="cartroute", description="CartRoute grocery planner")
    sub = p.add_subparsers(dest="cmd", required=True)

    def world_args(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--world", default=str(DEMO_WORLD), help="world directory (default: synthetic demo)")
        sp.add_argument("--private", help="directory with profile.yaml and cards.yaml (default: --world)")
        sp.add_argument("--chains", help="chains.yaml (default: <world>/chains.yaml)")
        sp.add_argument("--date", help="plan date YYYY-MM-DD (default: today)")

    sp = sub.add_parser("lists", help="show the shopping lists available in a world")
    world_args(sp)
    sp.set_defaults(fn=cmd_lists)

    sp = sub.add_parser("plan", help="plan a trip for one shopping list")
    world_args(sp)
    sp.add_argument("--list", required=True)
    sp.add_argument("--max-stops", type=int)
    sp.add_argument("--radius", type=float, help="straight-line miles from home")
    sp.add_argument("--only-chains", help="comma-separated chain ids, e.g. costco,walmart")
    sp.add_argument("--verify", action="store_true", help="also compute the brute-force optimum")
    sp.set_defaults(fn=cmd_plan)

    sp = sub.add_parser("verify", help="cross-check solver vs brute force and MILP on every list")
    world_args(sp)
    sp.set_defaults(fn=cmd_verify)

    sp = sub.add_parser("e0", help="run the no-LLM baseline experiment and write a run folder")
    world_args(sp)
    sp.add_argument("--out", default="runs")
    sp.set_defaults(fn=cmd_e0)

    sp = sub.add_parser(
        "check-runs", help="fail if any run folder is not reportable (fake model or synthetic)"
    )
    sp.add_argument("--root", default="runs")
    sp.add_argument("--allow-synthetic", action="store_true", help="accept runs on synthetic data")
    sp.set_defaults(fn=cmd_check_runs)

    sp = sub.add_parser("demo-chat", help="offline scripted chat showing routing + persistence")
    sp.add_argument("--state-dir", help="where to keep the demo SQLite file (default: CARTROUTE_STATE_DIR)")
    sp.set_defaults(fn=cmd_demo_chat)

    sp = sub.add_parser("discover", help="find grocery stores near a point via OpenStreetMap")
    sp.add_argument("--lat", type=float, required=True)
    sp.add_argument("--lon", type=float, required=True)
    sp.add_argument("--radius", type=float, default=5.0)
    sp.add_argument("--chains", default="config/chains.yaml")
    sp.add_argument("--cache", default=".cartroute/cache")
    sp.add_argument("--refresh", action="store_true", help="ignore the cache")
    sp.set_defaults(fn=cmd_discover)

    sp = sub.add_parser("kroger-locations", help="list QFC/Fred Meyer stores near a ZIP (needs Kroger keys)")
    sp.add_argument("--zip", required=True)
    sp.add_argument("--radius", type=int, default=10)
    sp.add_argument("--chain", help="Kroger chain code filter (verify codes with an unfiltered call first)")
    sp.set_defaults(fn=cmd_kroger_locations)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return int(args.fn(args))
    except ValueError as e:  # DataError, pydantic ValidationError, solver input errors
        print(f"error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
