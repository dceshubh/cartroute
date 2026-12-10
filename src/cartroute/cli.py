"""Command-line entry point: `uv run cartroute <command> --help`."""

from __future__ import annotations

import argparse
import sys
from datetime import date
from pathlib import Path
from typing import Any

from langchain_core.messages import HumanMessage

from cartroute.agents.market import split_offer
from cartroute.config import Settings, load_settings
from cartroute.data.world import World, load_world, plan_request_for, resolve_list
from cartroute.domain.models import Plan, PlanStatus
from cartroute.evals.baselines import run_e0
from cartroute.evals.harness import check_runs
from cartroute.solver.solver import solve
from cartroute.solver.verify import brute_force_objective, milp_objective

DEMO_WORLD = Path("examples/demo_world")
# E1/E2 run on invented (synthetic) lists over real prices, so their runs go to runs/synthetic/.
SCENARIO_RUNS = "runs/synthetic"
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
        perks = sorted(
            (p for p in getattr(world.profile, "perks", ()) if p.chain_id == stop.chain_id),
            key=lambda p: -p.percent_off,
        )
        if stop.discount:
            out.append(f"    your {stop.discount_rate:.0%} {perks[0].name if perks else 'discount'} applies")
        for ln in stop.lines:
            prod, offer = split_offer(world.products[ln.product_id].name)
            pack = f"{ln.pack_qty}-pack" if ln.pack_qty > 1 else "single"
            flag = "  [online price]" if ln.online_only else ""
            out.append(
                f"    {ln.label:<14} → {prod:<36} {ln.packs} × {pack:<7} @ ${ln.unit_price_paid:>6.2f} "
                f"= ${ln.line_cost:>6.2f}  ({ln.price_source.value}){flag}"
            )
            if offer:
                out.append(f"    {'':<14}   offer: {offer}")
        disc = f", discount −${stop.discount:.2f}" if stop.discount else ""
        out.append(f"    subtotal ${stop.subtotal:.2f}{disc}, rewards −${stop.rewards:.2f}")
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


def _snapshot_path(arg: str | None) -> Path:
    from cartroute.evals.market_snapshot import latest_snapshot

    return latest_snapshot() if arg in (None, "latest") else Path(arg)


def cmd_e0(args: argparse.Namespace) -> int:
    if args.snapshot:
        from cartroute.evals.baselines import run_e0_snapshot

        # Real prices but synthetic lists → runs/synthetic/ (check-runs rejects it anywhere else).
        out = run_e0_snapshot(_snapshot_path(args.snapshot), Path(args.out or SCENARIO_RUNS))
        print((out / "summary.md").read_text())
        print(f"run folder: {out}")
        return e0_gate(out) if getattr(args, "gate", False) else 0
    world = _world(args)
    out = run_e0(world, Path(args.out or "runs"), _date(args))
    print((out / "summary.md").read_text())
    print(f"run folder: {out}")
    return 0


def e0_gate(run: Path) -> int:
    """CI gate: the exact solver's objective must be ≤ every feasible baseline's, on every list."""
    import json

    bad = []
    for line in (run / "results.jsonl").read_text().splitlines():
        row = json.loads(line)
        best = (row["baselines"].get("optimal") or {}).get("objective")
        if best is None:
            bad.append(f"{row['list_id']}: no optimal plan")
            continue
        for name, b in row["baselines"].items():
            if b.get("feasible") and b.get("objective") is not None and b["objective"] < best - 1e-6:
                bad.append(f"{row['list_id']}: {name} {b['objective']} beats the solver {best}")
    for b in bad:
        print("GATE FAIL:", b)
    print("e0 gate: OK" if not bad else f"e0 gate: {len(bad)} failure(s)")
    return 1 if bad else 0


def cmd_verify_snapshot(args: argparse.Namespace) -> int:
    from cartroute.evals.snapshot_verify import run_verify_snapshot

    stops = tuple(int(x) for x in args.stops.split(",") if x.strip())
    out = run_verify_snapshot(_snapshot_path(args.snapshot), Path(args.out), stops)
    print((out / "summary.md").read_text())
    print(f"run folder: {out}")
    rows = (out / "results.jsonl").read_text()
    return 1 if '"agree": false' in rows else 0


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


def cmd_demo_shop(args: argparse.Namespace) -> int:
    """Offline scripted chat-planner conversation (log, plan, confirm, edit) on the synthetic demo world."""
    from langgraph.types import Command

    from cartroute.accounts.profile import UserProfile
    from cartroute.agents.shopping import (
        ItemMention,
        ShoppingTurn,
        TripChanges,
        build_planner_graph,
        pending_confirmation,
    )
    from cartroute.graph.chat_graph import sqlite_checkpointer

    world = _world(args)
    profile = UserProfile(
        user_id="demo",
        display_name="demo",
        home_lat=world.profile.home_lat,
        home_lon=world.profile.home_lon,
        memberships=("costco",),
    )
    script = [
        (
            "milk, a dozen eggs, bread and paneer",
            ShoppingTurn(
                intent="log_items",
                add_items=[ItemMention(name=n) for n in ("milk", "eggs", "bread", "paneer")],
            ),
        ),
        (
            "plan it for Saturday, at most 2 stores",
            ShoppingTurn(intent="plan_trip", trip=TripChanges(day="Saturday", max_stops=2)),
        ),
        (
            "skip Whole Foods this time",
            ShoppingTurn(intent="edit", trip=TripChanges(avoid_chains=["whole_foods"])),
        ),
    ]
    turns = iter(t for _, t in script)

    class ScriptedModel:  # stands in for the LLM's structured output; one scripted turn per message
        def with_structured_output(self, schema: Any) -> Any:
            return self

        def invoke(self, messages: Any) -> ShoppingTurn:
            return next(turns)

    state_dir = Path(args.state_dir) if args.state_dir else load_settings().state_dir
    db = state_dir / "demo_shop.sqlite"
    for suffix in ("", "-wal", "-shm"):
        Path(f"{db}{suffix}").unlink(missing_ok=True)
    cfg = {"configurable": {"thread_id": "demo"}}
    with sqlite_checkpointer(db) as saver:
        graph = build_planner_graph(world, lambda: profile, ScriptedModel(), saver, today=_date(args))  # type: ignore[arg-type]
        for text, _ in script:
            out = graph.invoke({"message": text, "history": []}, cfg)
            print(f"you> {text}")
            if (waiting := pending_confirmation(graph, cfg)) is not None:
                names = ", ".join(f"{e['name']}→{e['product_id']}" for e in waiting["shopping_list"])
                print(f"bot> [waiting for confirmation] {names}\nyou> (presses Plan it)")
                out = graph.invoke(Command(resume={"approved": True}), cfg)
            print(f"bot> {out['reply']}\n")
    print("(Scripted model turns; the live app uses the planner model. Prices are SYNTHETIC demo data.)")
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


def cmd_bakeoff(args: argparse.Namespace) -> int:
    """Compare OpenAI models on our router and onboarding-extraction tasks (needs OPENAI_API_KEY)."""
    from langchain_openai import ChatOpenAI

    from cartroute.data.world import DEFAULT_CHAINS, load_chains
    from cartroute.evals.model_bakeoff import run_bakeoff

    s = load_settings()
    if not s.openai_api_key:
        print("OPENAI_API_KEY is not set (see .env.example)")
        return 2
    models = {m: ChatOpenAI(model=m, api_key=s.openai_api_key) for m in args.models.split(",")}
    out = run_bakeoff(models, list(load_chains(DEFAULT_CHAINS).values()), Path(args.out))
    print((out / "summary.md").read_text())
    print(f"run folder: {out}")
    return 0


def cmd_eval_cards(args: argparse.Namespace) -> int:
    """Score the card-research agent on the gold cards: effective in-store rates (needs OPENAI_API_KEY)."""
    from cartroute.data.world import DEFAULT_CHAINS, load_chains
    from cartroute.evals.card_research import run_card_eval
    from cartroute.llm import chat_model, search_model

    s = load_settings()
    if not s.openai_api_key:
        print("OPENAI_API_KEY is not set (see .env.example)")
        return 2
    out = run_card_eval(
        search_model(s),
        chat_model("extractor", s),
        list(load_chains(DEFAULT_CHAINS).values()),
        Path(args.out),
        models={"research_search": s.model_research, "research_extract": s.model_extractor},
        on=_date(args),
    )
    print((out / "summary.md").read_text())
    print(f"run folder: {out}")
    return 0


def cmd_security(args: argparse.Namespace) -> int:
    """Prompt-injection suite on the real LLM steps: attack success before / after code defenses."""
    from cartroute.data.world import DEFAULT_CHAINS, load_chains
    from cartroute.evals.security import Models, run_security_eval
    from cartroute.llm import chat_model

    s = load_settings(Path(args.env_file) if args.env_file else None)
    if not s.openai_api_key:
        print("OPENAI_API_KEY is not set (see .env.example)")
        return 2
    models = Models(chat_model("extractor", s), chat_model("router", s), chat_model("planner", s))
    out = run_security_eval(
        models,
        load_chains(DEFAULT_CHAINS),
        Path(args.out),
        {"extractor": s.model_extractor, "router": s.model_router, "planner": s.model_planner},
        repeats=args.repeats,
        label=args.label or "",
        sample=args.sample,
        seed=args.seed,
    )
    print((out / "summary.md").read_text())
    print(f"run folder: {out}")
    if args.gate:
        from cartroute.evals.security import gate

        ok, detail = gate(out)
        print(f"security gate: {'PASS' if ok else 'FAIL'} ({detail})")
        return 0 if ok else 1
    return 0


def _live_settings(args: argparse.Namespace) -> Settings | None:
    s = load_settings(Path(args.env_file) if args.env_file else None)
    if not s.openai_api_key or s.llm_provider != "openai":
        print("OPENAI_API_KEY is not set (see .env.example, or pass --env-file)")
        return None
    return s


def _extractor(s: Settings, timeout: float | None = None) -> Any:
    from langchain_openai import ChatOpenAI

    return ChatOpenAI(model=s.model_extractor, api_key=s.openai_api_key, timeout=timeout)


def cmd_record_market(args: argparse.Namespace) -> int:
    """LIVE: scan the market near Bellevue for the experiment lists and freeze it as a snapshot."""
    from cartroute.data.discovery import OsmDiscovery
    from cartroute.data.world import DEFAULT_CHAINS, load_chains
    from cartroute.evals.market_snapshot import record_snapshot
    from cartroute.llm import search_model

    s = _live_settings(args)
    if s is None:
        return 2
    chains = load_chains(DEFAULT_CHAINS)
    path = record_snapshot(
        OsmDiscovery(list(chains.values()), s.state_dir / "cache"),
        chains,
        search_model(s, timeout=args.timeout),
        _extractor(s, args.timeout),
        {"research_search": s.model_research, "research_extract": s.model_extractor},
        radius_miles=args.radius,
        max_brands=args.max_brands,
    )
    print(f"snapshot: {path}")
    return 0


def cmd_price_sources(args: argparse.Namespace) -> int:
    """LIVE: one production market scan (empty cache); which source and location each store's prices have."""
    from cartroute.data.world import DEFAULT_CHAINS, load_chains
    from cartroute.evals.price_sources import run_price_sources

    s = _live_settings(args)
    if s is None:
        return 2
    out = run_price_sources(s, load_chains(DEFAULT_CHAINS), Path(args.out), radius_miles=args.radius)
    print((out / "summary.md").read_text())
    print(f"run: {out}")
    return 0


def cmd_price_quality(args: argparse.Namespace) -> int:
    """Offline: error coding, stability and store accuracy over the price_sources run folders."""
    from cartroute.evals.price_quality import price_source_runs, run_price_quality

    runs = [Path(r) for r in args.runs] if args.runs else price_source_runs(Path(args.out))
    out = run_price_quality(runs, Path(args.out))
    print((out / "summary.md").read_text())
    print(f"run: {out}")
    return 0


def cmd_golden(args: argparse.Namespace) -> int:
    """LIVE: the golden request set through the planner's understanding step (same prompt and model)."""
    from cartroute.agents.shopping import understand_turn
    from cartroute.data.world import load_world
    from cartroute.evals.golden_requests import run_golden
    from cartroute.llm import chat_model

    s = _live_settings(args)
    if s is None:
        return 2
    world = load_world(DEMO_WORLD)
    llm = chat_model("planner", s)

    def understand(case: dict) -> dict:
        turn = understand_turn(llm, world, case["message"], case.get("running", []), case.get("constraints"))
        return turn.model_dump()

    out = run_golden(understand, Path(args.out), {"planner": s.model_planner}, repeats=args.repeats)
    print((out / "summary.md").read_text())
    print(f"run: {out}")
    return 0


def cmd_e1(args: argparse.Namespace) -> int:
    """E1 on a recorded real-price snapshot: LLM-only (mini + reasoning model) vs the exact solver."""
    from langchain_openai import ChatOpenAI

    from cartroute.evals.e1_llm_vs_solver import run_e1
    from cartroute.evals.market_snapshot import latest_snapshot, load_snapshot

    s = _live_settings(args)
    if s is None:
        return 2
    path = Path(args.snapshot) if args.snapshot else latest_snapshot()
    models = [m.strip() for m in args.models.split(",") if m.strip()]
    llms = {
        f"llm-only:{m}": ChatOpenAI(model=m, api_key=s.openai_api_key, timeout=args.timeout) for m in models
    }
    out = run_e1(
        load_snapshot(path),
        path,
        llms,
        Path(args.out),
        repeats=args.repeats,
        model_ids=lambda arm: arm.split(":", 1)[1],
    )
    print((out / "summary.md").read_text())
    print(f"run folder: {out}")
    return 0


def cmd_sweep(args: argparse.Namespace) -> int:
    """Deterministic λ/μ sweep with the exact solver (demo world, plus real snapshots if present)."""
    from cartroute.evals.sweep import parse_grid, run_sweep

    out = run_sweep(
        Path(args.world),
        Path(args.snapshots),
        Path(args.out),
        _date(args),
        parse_grid(args.stop_penalties),
        parse_grid(args.mile_costs),
    )
    print((out / "summary.md").read_text())
    print(f"run folder: {out}")
    return 0


def cmd_e2(args: argparse.Namespace) -> int:
    """E2 live: per-brand parallel price agents vs one single agent, with fault injection."""
    from cartroute.evals.e2_multi_agent import run_e2
    from cartroute.evals.market_snapshot import latest_snapshot, load_snapshot
    from cartroute.llm import search_model

    s = _live_settings(args)
    if s is None:
        return 2
    path = Path(args.snapshot) if args.snapshot else latest_snapshot()
    out = run_e2(
        load_snapshot(path),
        path,
        search_model(s, timeout=args.budget),
        _extractor(s, args.budget),
        Path(args.out),
        models={"search": s.model_research, "extract": s.model_extractor},
        repeats=args.repeats,
        budget_s=args.budget,
    )
    print((out / "summary.md").read_text())
    print(f"run folder: {out}")
    return 0


def cmd_app(args: argparse.Namespace) -> int:
    """Launch the web app (Streamlit) on localhost."""
    import subprocess

    app = Path(__file__).resolve().parent / "ui" / "app.py"
    cmd = [
        sys.executable,
        "-m",
        "streamlit",
        "run",
        str(app),
        "--server.port",
        str(args.port),
        "--server.address",
        args.host,
        "--server.headless",
        "true",
        "--browser.gatherUsageStats",
        "false",
    ]
    print(f"CartRoute running at http://{args.host}:{args.port}  (Ctrl+C to stop)")
    try:
        return subprocess.call(cmd)
    except KeyboardInterrupt:  # Ctrl+C or a stack shutdown: Streamlit gets the same signal and exits
        return 0


def cmd_retrieval_ablation(args: argparse.Namespace) -> int:
    """Compare receipt-line → canonical-item retrievers on real receipts (embedding/LLM arms need a key)."""
    from cartroute.evals.retrieval_ablation import run_ablation
    from cartroute.llm import chat_model, llm_available

    s = load_settings(Path(args.env_file) if args.env_file else None)
    embed = llm = None
    embed_model = rerank_model = None
    if args.offline or not s.openai_api_key:
        print("offline: running only the exact and bm25 arms (no OPENAI_API_KEY or --offline)")
    else:
        from cartroute.agents.retrieval import openai_embed_fn

        embed_model = args.embed_model
        embed = openai_embed_fn(embed_model, s.openai_api_key)
        if llm_available(s):
            llm = chat_model(args.rerank_role, s)
            rerank_model = {"router": s.model_router, "extractor": s.model_extractor}[args.rerank_role]
    out = run_ablation(
        Path(args.out),
        embed,
        embed_model,
        llm,
        rerank_model,
        cache_path=s.state_dir / "cache" / "embeddings" / f"{args.embed_model}.json",
        top_k=args.top_k,
    )
    print((out / "summary.md").read_text())
    print(f"run folder: {out}")
    return 0


def cmd_review_labels(args: argparse.Namespace) -> int:
    """Export the AI-drafted receipt-line labels to CSV for human review, or import the reviewed CSV."""
    from cartroute.evals.label_review import export_csv, import_csv, review_status
    from cartroute.evals.retrieval_ablation import load_labels

    if args.action == "export":
        n = export_csv(Path(args.path), only_pending=not args.all)
        print(f"wrote {n} rows to {args.path} (valid ids: {Path(args.path).stem}_vocab.csv)")
        print(
            "Mark `ok` = y to confirm, or put the right id in `correct_to`; then run `review-labels import`."
        )
    elif args.action == "import":
        if not args.reviewer:
            print("import needs --reviewer <your name>")
            return 2
        print(import_csv(Path(args.path), args.reviewer))
    print(review_status(load_labels()))
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="cartroute", description="CartRoute grocery planner")
    sub = p.add_subparsers(dest="cmd", required=True)

    def world_args(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--world", default=str(DEMO_WORLD), help="world directory (default: synthetic demo)")
        sp.add_argument("--private", help="directory with profile.yaml and cards.yaml (default: --world)")
        sp.add_argument("--chains", help="chains.yaml (default: config/chains.yaml)")
        sp.add_argument("--date", help="plan date YYYY-MM-DD (default: today)")

    sp = sub.add_parser("bakeoff", help="compare OpenAI models on our LLM tasks (needs OPENAI_API_KEY)")
    sp.add_argument("--models", default="gpt-5.4-nano,gpt-5.4-mini,gpt-6-luna,gpt-6.2-sol,gpt-6.2-astra")
    sp.add_argument("--out", default=".cartroute/runs")
    sp.set_defaults(fn=cmd_bakeoff)

    sp = sub.add_parser("app", help="launch the web app on localhost")
    sp.add_argument("--port", type=int, default=8501)
    sp.add_argument("--host", default="localhost", help="0.0.0.0 inside a container")
    sp.set_defaults(fn=cmd_app)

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
    sp.add_argument("--out", help="run root (default: runs; runs/synthetic with --snapshot)")
    sp.add_argument(
        "--snapshot",
        help="run on a recorded real-price market snapshot JSON instead of a world ('latest' = newest)",
    )
    sp.add_argument(
        "--gate", action="store_true", help="exit 1 if any feasible baseline beats the exact solver (CI)"
    )
    sp.set_defaults(fn=cmd_e0)

    sp = sub.add_parser(
        "verify-snapshot", help="solver vs brute force and MILP on a recorded market snapshot → run folder"
    )
    sp.add_argument("--snapshot", default="latest", help="snapshot JSON ('latest' = newest)")
    sp.add_argument("--stops", default="1,2,3", help="max_stops values to check")
    sp.add_argument("--out", default=SCENARIO_RUNS)
    sp.set_defaults(fn=cmd_verify_snapshot)

    sp = sub.add_parser(
        "check-runs", help="fail if any run folder is not reportable (fake model or synthetic)"
    )
    sp.add_argument("--root", default="runs")
    sp.add_argument("--allow-synthetic", action="store_true", help="accept runs on synthetic data")
    sp.set_defaults(fn=cmd_check_runs)

    sp = sub.add_parser("demo-chat", help="offline scripted chat showing routing + persistence")
    sp.add_argument("--state-dir", help="where to keep the demo SQLite file (default: CARTROUTE_STATE_DIR)")
    sp.set_defaults(fn=cmd_demo_chat)

    sp = sub.add_parser("demo-shop", help="offline scripted chat planner: log, plan, confirm, edit")
    world_args(sp)
    sp.add_argument("--state-dir", help="where to keep the demo SQLite file (default: CARTROUTE_STATE_DIR)")
    sp.set_defaults(fn=cmd_demo_shop)

    sp = sub.add_parser("eval-cards", help="score the card-research agent against the gold rates (live)")
    sp.add_argument("--out", default="runs")
    sp.add_argument("--date", help="evaluation date YYYY-MM-DD (default: today)")
    sp.set_defaults(fn=cmd_eval_cards)

    sp = sub.add_parser(
        "security", help="prompt-injection suite on the real LLM steps (needs OPENAI_API_KEY)"
    )
    sp.add_argument("--out", default="runs/synthetic")
    sp.add_argument("--repeats", type=int, default=1, help="run every case this many times")
    sp.add_argument("--label", help="short note stored in the run folder, e.g. 'after fixes'")
    sp.add_argument("--env-file", help=".env file with OPENAI_API_KEY (default: ./.env)")
    sp.add_argument(
        "--sample", type=float, default=1.0, help="fraction of cases, stratified by target (CI: 0.25)"
    )
    sp.add_argument("--seed", default="", help="sample seed, e.g. the commit SHA (reproducible)")
    sp.add_argument(
        "--gate", action="store_true", help="exit 1 if any attack survives the defences or errors"
    )
    sp.set_defaults(fn=cmd_security)

    sp = sub.add_parser("sweep", help="λ (stop penalty) / μ (mile cost) sweep with the exact solver")
    sp.add_argument("--world", default=str(DEMO_WORLD))
    sp.add_argument("--snapshots", default="evals/datasets/real/market_snapshots")
    sp.add_argument("--out", default="runs/synthetic")
    sp.add_argument("--date", default="2026-11-29", help="plan date YYYY-MM-DD")
    sp.add_argument("--stop-penalties", default="0,1,2.5,5,10,20,40", help="λ grid, $ per extra stop")
    sp.add_argument("--mile-costs", default="0,0.2,0.67,1.5,3,6,12", help="μ grid, $ per mile")
    sp.set_defaults(fn=cmd_sweep)

    sp = sub.add_parser("record-market", help="LIVE: record a market snapshot for the experiment lists")
    sp.add_argument("--radius", type=float, default=5.0)
    sp.add_argument("--max-brands", type=int, default=10)
    sp.add_argument("--timeout", type=float, default=300.0, help="seconds per model request")
    sp.add_argument("--env-file", help=".env with OPENAI_API_KEY (default: ./.env)")
    sp.set_defaults(fn=cmd_record_market)

    sp = sub.add_parser("price-sources", help="LIVE: which source and store each store's prices come from")
    sp.add_argument("--radius", type=float, default=5.0)
    sp.add_argument("--out", default="runs/synthetic")
    sp.add_argument("--env-file", help=".env with OPENAI_API_KEY (default: ./.env)")
    sp.set_defaults(fn=cmd_price_sources)

    sp = sub.add_parser("price-quality", help="error coding, stability and store accuracy of price scans")
    sp.add_argument("runs", nargs="*", help="price_sources run folders (default: all under --out)")
    sp.add_argument("--out", default="runs/synthetic")
    sp.set_defaults(fn=cmd_price_quality)

    sp = sub.add_parser("golden", help="LIVE: golden request set through the planner's understanding step")
    sp.add_argument("--repeats", type=int, default=3)
    sp.add_argument("--out", default="runs/synthetic")
    sp.add_argument("--env-file", help=".env with OPENAI_API_KEY (default: ./.env)")
    sp.set_defaults(fn=cmd_golden)

    sp = sub.add_parser("e1", help="LIVE: LLM-only planning vs the exact solver on a recorded snapshot")
    sp.add_argument(
        "--snapshot", help="snapshot JSON (default: newest in evals/datasets/real/market_snapshots)"
    )
    sp.add_argument("--models", default="gpt-6-luna,gpt-6.2-sol")
    sp.add_argument("--repeats", type=int, default=3)
    sp.add_argument("--timeout", type=float, default=600.0)
    sp.add_argument("--out", default=SCENARIO_RUNS)
    sp.add_argument("--env-file", help=".env with OPENAI_API_KEY (default: ./.env)")
    sp.set_defaults(fn=cmd_e1)

    sp = sub.add_parser("e2", help="LIVE: multi-agent price fan-out vs a single agent, with fault injection")
    sp.add_argument(
        "--snapshot", help="snapshot JSON (default: newest in evals/datasets/real/market_snapshots)"
    )
    sp.add_argument("--repeats", type=int, default=3)
    sp.add_argument("--budget", type=float, default=600.0, help="time budget per arm run, seconds")
    sp.add_argument("--out", default=SCENARIO_RUNS)
    sp.add_argument("--env-file", help=".env with OPENAI_API_KEY (default: ./.env)")
    sp.set_defaults(fn=cmd_e2)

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
    sp = sub.add_parser(
        "retrieval-ablation", help="compare receipt-line → canonical-item retrievers on real receipts"
    )
    sp.add_argument("--out", default="runs")
    sp.add_argument("--embed-model", default="text-embedding-3-small")
    sp.add_argument("--rerank-role", default="router", choices=["router", "extractor"])
    sp.add_argument("--top-k", type=int, default=10, help="candidates shown to the LLM reranker")
    sp.add_argument("--offline", action="store_true", help="only the arms that need no API (exact, bm25)")
    sp.add_argument("--env-file", help="read OPENAI_API_KEY from this .env (default: ./.env)")
    sp.set_defaults(fn=cmd_retrieval_ablation)

    sp = sub.add_parser("review-labels", help="human review of the AI-drafted receipt-line labels (CSV)")
    sp.add_argument("action", choices=["export", "import", "status"])
    sp.add_argument("path", nargs="?", default="labels_review.csv")
    sp.add_argument("--reviewer", help="import: the human who reviewed (recorded as labelled_by)")
    sp.add_argument("--all", action="store_true", help="export: include already-reviewed rows")
    sp.set_defaults(fn=cmd_review_labels)

    from cartroute.cli_ops import register
    from cartroute.cli_platform import register as register_platform

    register(sub)
    register_platform(sub)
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
