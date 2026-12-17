"""
RAG Orchestrator v2 — Tái cấu trúc triệt để với LLM Gatekeeper.

Pipeline điều phối:
  User Query
    ↓
  [LLM Gatekeeper] ← Qwen 2.5 phân loại ý định (temperature=0.0)
    ├─ GREETING      → quick_reply() tĩnh     ⚡ EARLY EXIT
    ├─ TRASH         → cảnh báo lạc đề        ⚡ EARLY EXIT
    └─ FINANCIAL_RAG → full_rag_pipeline()     🔥 DÂY CHUYỀN HẠNG NẶNG
                          ↓
                       [Query Rewriting] (Qwen)
                          ↓
                       [Hybrid Search + Reranker] (Qdrant + BGE)
                          ↓
                       [Multi-Hop Generation] (Qwen Streaming)
                          ↓ (optional)
                       [Self-Correction] (Qwen)
"""

import os
import json
import hashlib
import re
import uuid
from datetime import datetime, timezone, timedelta
from typing import Iterator, List, Dict, Tuple, Optional, Any
import time

from src.services.vector_service import VectorService
from src.services.retrieval_adapter import RetrievalAdapter
from src.services.decision_context import (
    DecisionContextBuilder,
    ExistingEconomicCalendarAdapter,
    ExistingMacroDataAdapter,
    ExistingMarketDataAdapter,
)
from src.services.knowledge.query_decomposer import QueryDecomposer
from src.services.llm_service import LLMService
from src.services.orchestrator_contract import OrchestratorContractBuilder, OrchestratorInput
from src.services.response_gate import ResponseGate
from src.services.agents import (
    AgentDispatcher,
    AgentExecutionPlanBuilder,
    AgentResultAggregator,
    AgentRuntimeContext,
    AgentRuntimeRegistry,
    MarketContextAgentRuntime,
    StrategyAgentRuntime,
    RiskAgentRuntime,
    StrategyRiskConsistencyAgentRuntime,
    AgentAnswerComplianceGate,
    AgentAnswerComplianceInputBuilder,
    compact_agent_payload,
)
from src.services.agents.runtime import build_agent_handoff
from src.services.evidence import (
    AnswerContractBuilder,
    ClaimEvidenceValidator,
    EvidencePromptAssembler,
    EvidenceRefinementPlanner,
    EvidenceSelector,
    AnswerContractEvaluator,
)
from src.services.live_data_service import get_live_service
from src.services.semantic.query_plan import QueryPlan, QueryPlanAssembler
from src.services.semantic.resolved_semantics import (
    ResolvedSemanticState,
    SemanticCompletionPatch,
    SemanticFieldUpdate,
    apply_semantic_completion,
    bind_authoritative_position_reference,
    computational_completion_choices,
    computational_completion_value,
)
from src.services.semantic.structured_interpreter import StructuredSemanticInterpreter
from src.services.semantic.structured_semantics import COMPUTATIONAL_SPEC_FIELD, COMPUTATIONAL_SPEC_REFERENCE
from src.services.semantic.conversational_context import (
    ConversationalIntentContext,
    strategy_response_message,
)
from src.services.semantic.context_acquisition import ContextAcquisitionExecutor
from src.services.trading.decision.conversational_authorization import (
    project_conversational_trading_request,
)
from src.services.trading.reasoning.strategy_evidence import conversation_trading_scope
from src.config import Config

# Nhập các Mô-đun Modular RAG
from src.pipelines.modules.query_rewriter import QueryRewriterModule
from src.pipelines.modules.router import RouterModule, RouteAction
from src.pipelines.modules.reranker import RerankerModule
from src.pipelines.modules.evaluator import EvaluatorModule


def _research_brief_message(brief: dict) -> str:
    goal = brief["goal"]
    facts = [
        ("Objective", goal.get("objective")),
        ("Market", ", ".join(brief["symbols"])),
        ("Horizon", goal.get("horizon")),
        ("Account preference", brief["account_scope"]),
        ("Requested workflow", brief["requested_mode"]),
        ("Requested sources", ", ".join(brief["requested_sources"])),
    ]
    for key, label in (
        ("max_risk_per_trade_pct", "Research risk limit per trade"),
        ("max_drawdown_pct", "Research drawdown limit"),
    ):
        if key in goal:
            facts.append((label, f"{goal[key]:g}%"))
    lines = ["**Research brief**", *(f"- {label}: {value}" for label, value in facts if value)]
    lines.append(
        "No executable strategy has been established. Trading is not authorized. "
        "Profitability is an objective, not a guarantee."
    )
    if brief["missing_information"]:
        labels = {
            "symbols": "market or instrument",
            "research_goal.objective": "research objective",
            "research_goal.horizon": "evaluation horizon",
            "research_goal.max_risk_per_trade_pct": "maximum risk per trade (%)",
            "research_goal.max_drawdown_pct": "maximum drawdown (%)",
            "context_references.previous_research_goal": "the previous objective to continue",
        }
        missing = [labels[field] for field in brief["missing_information"] if field in labels]
        if missing:
            lines.append("Please clarify: " + ", ".join(dict.fromkeys(missing)) + ".")
    lines.append("Next research step: verify the requested evidence and define testable strategy rules. No research or backtest has been run.")
    return "\n\n".join(lines)


def _spec_text(value: Any) -> str:
    # Keep semantic text literal in Streamlit Markdown, including formulas and links.
    return re.sub(r"([\\`*_{}\[\]()<>!:~$&|])", r"\\\1", " ".join(str(value).split()))


def _spec_field_label(path: str) -> str:
    path = path.removeprefix(COMPUTATIONAL_SPEC_FIELD + ".")
    if path == f"context_references.{COMPUTATIONAL_SPEC_REFERENCE}":
        return "previous specification in this conversation"
    for plural, singular in (("parameters", "parameter"), ("data_requirements", "data requirement"),
                             ("outputs", "output")):
        path = path.replace(plural + "[", singular + "[")
    path = re.sub(r"\[([0-9]{1,3})\]", lambda match: " " + str(int(match[1]) + 1), path)
    return path.replace(".", " ").replace("_", " ")


def _computational_specification_message(plan: QueryPlan) -> str:
    spec = plan.computational_specification
    assert spec is not None
    prefix = COMPUTATIONAL_SPEC_FIELD
    summary = plan.constraints[prefix]
    sources = plan.semantic_context["field_sources"]
    missing, conflicts = summary["missing_information"], summary["conflicting_fields"]
    labels = {
        "USER_EXPLICIT": "",
        "CONVERSATION_INHERITED": " (from this conversation)",
        "USER_CONFIRMED_SUGGESTION": " (user-confirmed)",
    }
    recorded, suggestions, disputed = [], [], []
    conflicting_values = set(conflicts)
    for field in conflicts:
        if field.endswith(".range"):
            conflicting_values.update(f"{field.removesuffix('.range')}.{part}" for part in ("value", "minimum", "maximum"))

    def leaves(value, path, label=""):
        if isinstance(value, dict):
            for key, item in value.items():
                yield from leaves(item, f"{path}.{key}", key.replace("_", " "))
        elif isinstance(value, list):
            for index, item in enumerate(value):
                yield from leaves(item, f"{path}[{index}]", label)
        elif value is not None:
            yield path, label, value

    for key, section in spec.as_dict().items():
        if key in {"schema_version", "conflicts", "unsupported"}:
            continue
        for index, row in enumerate(section if isinstance(section, list) else [section]):
            path = f"{prefix}.{key}" + (f"[{index}]" if isinstance(section, list) else "")
            groups = ([], [], [])
            for field, label, value in leaves(row, path):
                source = sources.get(field)
                if source == "UNRESOLVED" or any(
                    field == gap or field.startswith((gap + ".", gap + "[")) for gap in missing
                ):
                    continue
                group = groups[2 if field in conflicting_values else 0 if source in labels else 1]
                group.append((f"{label}: " if label else "") + _spec_text(value) + labels.get(source, ""))
            for lines, group in zip((recorded, suggestions, disputed), groups):
                if group:
                    lines.append(f"- **{_spec_field_label(path).capitalize()}:** " + "; ".join(group))

    status = {
        "NEEDS_CLARIFICATION": "Clarification needed",
        "NEEDS_REVIEW": "Review needed",
        "SPECIFIED": "Specified for review",
    }[summary["status"]]
    sections = ["**Computational specification review**", f"**Status:** {status}. Not ready to run."]
    sections.append("**Confirmed requirements and parameters**\n" + "\n".join(recorded or ["None recorded."]))
    if suggestions:
        sections.append("**Unconfirmed values**\n" + "\n".join(suggestions))
    if missing:
        questions = [f"- What is the {_spec_text(_spec_field_label(field))}?" for field in missing]
        sections.append("**Missing information**\n" + "\n".join(questions))
    if conflicts or spec.conflicts:
        questions = []
        for field in conflicts:
            if field.endswith(".range"):
                label = _spec_text(_spec_field_label(field.removesuffix(".range")))
                questions.append(f"- What value and bounds should {label} use?")
            else:
                questions.append(f"- What should the {_spec_text(_spec_field_label(field))} be?")
        if f"{prefix}.configuration.authorization_mode" in conflicts:
            requested = plan.semantic_context["input"]["requested_mode"]
            disputed.append(f"- **Conflicting requested mode:** {_spec_text(requested)}")
        if spec.conflicts:
            questions.extend(f"- {_spec_text(conflict)}" for conflict in spec.conflicts)
            questions.append("- Which interpretation should be used for the ambiguity described above?")
        sections.append("**Conflicting or ambiguous requirements**\n" + "\n".join(disputed + questions))
    if spec.unsupported:
        sections.append("**Unsupported requirements**\n" + "\n".join(f"- {_spec_text(item)}" for item in spec.unsupported))
    sections.append(
        "**Runtime blocker:** Dynamic computation is not supported in this workflow. "
        "Data availability, freshness and completeness were not checked. "
        "No computation or research was run and trading is not authorized."
    )
    return "\n\n".join(sections)


def _bind_selected_position_context(query_plan, model) -> bool:
    """Persist only an exact authoritative read-model selection for continuation."""

    if (
        model is None
        or model.status != "AVAILABLE"
        or model.blockers
        or model.selected_position is None
    ):
        return False
    state = ResolvedSemanticState.from_dict(query_plan.semantic_context)
    query_plan.semantic_context = bind_authoritative_position_reference(
        state,
        model.selected_position.protected_reference,
    ).as_dict()
    return True


class RAGOrchestrator:
    """

    Facade Pattern: Một đầu mối duy nhất cho toàn bộ hệ thống RAG nâng cấp.

    Cơ chế Early Exit:
    - GREETING / TRASH → trả lời tĩnh ngay lập tức, KHÔNG nạp model nặng
    - CHỈ FINANCIAL_RAG mới kích hoạt: Query Rewrite → Qdrant → Reranker → Qwen Stream
    """

    RETRIEVAL_CAPABILITIES = frozenset({"official_report", "static_knowledge", "market_knowledge"})

    def __init__(self):
        print("🚀 [Orchestrator] Khởi động các dịch vụ cốt lõi...")
        self.vector_service = VectorService()
        self.retrieval_adapter = RetrievalAdapter(self.vector_service)
        self.query_decomposer = QueryDecomposer(self.retrieval_adapter.query_intent_router)
        self.llm_service    = LLMService()
        self.live_service   = get_live_service()
        self.market_adapter = ExistingMarketDataAdapter(self.live_service)
        self.calendar_adapter = ExistingEconomicCalendarAdapter(self.live_service)
        self.macro_adapter = ExistingMacroDataAdapter(self.live_service)
        self.decision_context_builder = DecisionContextBuilder(
            market_adapter=self.market_adapter,
            calendar_adapter=self.calendar_adapter,
            macro_adapter=self.macro_adapter,
            intent_router=self.retrieval_adapter.query_intent_router,
        )
        self.context_acquisition_executor = ContextAcquisitionExecutor(
            retrieval_adapter=self.retrieval_adapter,
            reranker_module=None,
            market_adapter=self.market_adapter,
            calendar_adapter=self.calendar_adapter,
            technical_adapter=self.decision_context_builder.technical_adapter,
            live_service=self.live_service,
        )
        self.orchestrator_contract_builder = OrchestratorContractBuilder()
        self.agent_runtime_registry = AgentRuntimeRegistry()
        self.agent_runtime_registry.register("MarketContextAgent", MarketContextAgentRuntime())
        self.agent_runtime_registry.register("StrategyAgent", StrategyAgentRuntime())
        self.agent_runtime_registry.register("RiskAgent", RiskAgentRuntime())
        self.agent_runtime_registry.register("StrategyRiskConsistencyAgent", StrategyRiskConsistencyAgentRuntime())
        self.agent_dispatcher = AgentDispatcher(self.agent_runtime_registry)
        self.evidence_selector = EvidenceSelector()
        self.answer_contract_builder = AnswerContractBuilder()
        self.evidence_prompt_assembler = EvidencePromptAssembler()
        self.claim_evidence_validator = ClaimEvidenceValidator()
        # ── Modular Components ──
        self.rewriter_module = QueryRewriterModule()
        self.router_module = RouterModule()
        self.structured_semantic_interpreter = StructuredSemanticInterpreter()
        self.reranker_module = RerankerModule()
        self.evaluator_module = EvaluatorModule()

        # ── In-Memory Caching Layer (TTL: 15 minutes) ──
        self._context_cache = {}
        self._CACHE_TTL = 15 * 60  # 15 phút

        print("✅ [Orchestrator] Hệ thống Modular RAG đã sẵn sàng!")

    # =========================================================================
    # PUBLIC API — Được gọi từ app.py
    # =========================================================================

    def sync_knowledge_base(self, force: bool = False) -> dict:
        return self.vector_service.sync_documents(force=force)

    def _goal_research_context(self, session_id, expected_key=None):
        from src.services.history_service import HistoryService
        from src.services.trading.research.historical_dataset import canonical_bytes, checksum
        from src.services.trading.research.proposal import ResearchScope

        history = HistoryService()
        snapshot = history.load_research_snapshot(session_id)
        messages = snapshot.get("messages", [])
        if not messages or messages[-1].get("intent") != "RESEARCH_BRIEF":
            raise ValueError("RESEARCH_BRIEF_NOT_CURRENT")
        tail = messages[-1]
        state = ResolvedSemanticState.from_dict(tail.get("resolved_semantic_state"))
        plan = self.decision_context_builder.query_plan_assembler.assemble_resolved("", state)
        if plan.primary_intent != "strategy_research_brief":
            raise ValueError("RESEARCH_BRIEF_INVALID")
        brief = plan.constraints["research_brief"]
        saved = tail.get("research_brief")
        plan.plan_id = saved["request_id"] if saved else checksum(canonical_bytes(state.as_dict()))[:24]
        brief["request_id"] = plan.plan_id
        if saved is not None and saved != brief:
            raise ValueError("RESEARCH_BRIEF_CHANGED")
        scope = ResearchScope(trading_scope=conversation_trading_scope(session_id))
        plan.constraints["trading_scope"] = scope.trading_scope
        key = checksum(canonical_bytes([scope.trading_scope, len(messages), plan.plan_id, state.as_dict()]))
        if expected_key is not None and key != expected_key:
            raise ValueError("RESEARCH_BRIEF_STALE")
        record = snapshot.get("research_proposals", {}).get(key)
        return history, messages, tail, plan, scope, key, record

    def inspect_goal_research(self, session_id: str, *, expected_tail=None) -> dict:
        from src.services.trading.research.historical_dataset import canonical_bytes, checksum
        from src.services.trading.research.proposal import ResearchContent, ResearchProposal

        _, _, tail, plan, scope, key, record = self._goal_research_context(session_id)
        if expected_tail is not None and tail != expected_tail:
            raise ValueError("RESEARCH_BRIEF_STALE")
        proposal = None
        pilot_rules_confirmed = False
        if record and record.get("status") == "SAVED":
            from src.services.trading.research.data_integration import approved_sources
            from src.services.trading.research.evidence_verification import HistoricalEvidenceVerifier
            sources = approved_sources(Config.DATA_DIR / "research", record, scope)
            verifier = HistoricalEvidenceVerifier(scope, sources) if sources else None
            proposal = ResearchProposal.replay(record["proposal"], scope=scope, verify_evidence=verifier)
            expected_brief = ResearchProposal.from_plan(
                plan, scope=scope, origin="AI_RESEARCHED", content=ResearchContent(), created_at=datetime.now(timezone.utc),
            ).brief
            if (proposal.brief != expected_brief or proposal.origin != "AI_RESEARCHED"
                    or proposal.head.revision_id != record["head_revision_id"]):
                raise ValueError("RESEARCH_PROPOSAL_BINDING_INVALID")
            if record.get("pilot_review"):
                from src.services.trading.research.historical_signals import rule_contract
                receipt = record.get("signal_rules_review", {})
                reviewed = next((item for item in proposal.revisions if item.revision_id == receipt.get("revision_id")), None)
                pilot_rules_confirmed = (receipt.get("purpose") == "HISTORICAL_SIGNALS_ONLY"
                    and receipt.get("rules_sha256") == rule_contract(proposal)["rules_sha256"]
                    and reviewed is not None
                    and reviewed.content.hypothesis_fingerprint() == proposal.head.content.hypothesis_fingerprint())
        return {
            "key": key, "brief": plan.constraints["research_brief"], "proposal": proposal,
            "pilot_review": record.get("pilot_review") if record else None,
            "pilot_policy_review": record.get("pilot_policy_review") if record else None,
            "pilot_tick_review": record.get("pilot_tick_review") if record else None,
            "pilot_bracket_revisions": record.get("pilot_bracket_revisions", []) if record else [],
            "pilot_scenario_draft": record.get("pilot_scenario_draft") if record else None,
            "pilot_rules_confirmed": pilot_rules_confirmed,
            "status": record["status"] if record else "NOT_GENERATED",
            "reason": record.get("reason", "") if record else "", "execution_allowed": False,
            "generation_token": checksum(canonical_bytes(record)) if record else None,
        }

    def stage_goal_replay_draft(self, session_id, key, review_sha256):
        from dataclasses import asdict
        from src.services.trading.research.data_integration import dataset_folder, historical_requests, inspect_local_bar_export
        from src.services.trading.research.historical_dataset import canonical_bytes, checksum, utc
        from src.services.trading.research.historical_signals import rule_contract
        from src.services.trading.research.input_package import _local
        from src.services.trading.research.native_replay import inspect_replay_tick_archive
        from src.services.trading.research.proposal import ResearchProposal, ResearchScope

        root = Config.DATA_DIR / "research"

        def pinned(prefix, pin):
            if not isinstance(pin, str) or not re.fullmatch(r"[a-f0-9]{64}", pin):
                raise ValueError("RESEARCH_REPLAY_DRAFT_PIN_INVALID")
            with _local(root / "readiness" / f"{prefix}_{pin}.json").open("rb") as stream:
                payload = stream.read(1024 * 1024 + 1)
            if len(payload) > 1024 * 1024 or checksum(payload) != pin:
                raise ValueError("RESEARCH_REPLAY_DRAFT_PIN_INVALID")
            return payload

        history, messages, tail, plan, scope, key, record = self._goal_research_context(session_id, key)
        if record:
            if (record.get("pilot_review") or {}).get("review_sha256") == review_sha256:
                return self.inspect_goal_research(session_id)
            raise ValueError("RESEARCH_REPLAY_DRAFT_REQUIRES_SEPARATE_CHAT")
        packet = json.loads(pinned("g4_pilot_review", review_sha256))
        origin = packet["proposal"]
        payload = pinned("proposal", origin["export_sha256"]).decode()
        draft = ResearchProposal.replay(payload, scope=ResearchScope.model_validate(json.loads(payload)["scope"]))
        if (draft.proposal_id != origin["proposal_id"] or draft.head.revision_id != origin["revision_id"]
                or draft.origin != "AI_RESEARCHED" or draft.reviews or len(draft.revisions) != 1
                or draft.head.content.strategy is not None
                or draft.review_status(draft.head.revision_id) != "EVIDENCE_PENDING"
                or any(item.status != "PENDING" for item in draft.head.content.evidence)):
            raise ValueError("RESEARCH_REPLAY_DRAFT_NOT_PENDING")
        proposal = ResearchProposal.from_plan(plan, scope=scope, origin=draft.origin,
                                              content=draft.head.content, created_at=draft.head.created_at)
        if proposal.brief.model_dump(exclude={"request_id"}) != draft.brief.model_dump(exclude={"request_id"}):
            raise ValueError("RESEARCH_REPLAY_DRAFT_BRIEF_MISMATCH")
        requests, blockers = historical_requests(proposal)
        if blockers or len(requests) != 1 or rule_contract(proposal)["rules_sha256"] != origin["rules_sha256"]:
            raise ValueError("RESEARCH_REPLAY_DRAFT_SPECIFICATION_MISMATCH")
        request = requests[0]
        bar, tick = packet["bar_source"], packet["tick_source"]
        now = datetime.now(timezone.utc)
        manifest = inspect_local_bar_export(root, request.export, bar["dataset_id"], bar["manifest_sha256"], now=now)
        if manifest["data_checksum"] != bar["data_sha256"]:
            raise ValueError("RESEARCH_REPLAY_DRAFT_BAR_PIN_MISMATCH")
        inspect_replay_tick_archive(dataset_folder(root, tick["dataset_id"]), request.export,
                                    manifest_sha256=tick["manifest_sha256"], data_sha256=tick["data_sha256"],
                                    start=int(utc(request.export.start).timestamp()), end=int(utc(request.end).timestamp()), now=now)
        selected = {"request": asdict(request), "status": "ACQUIRED",
                    **{name: bar[name] for name in ("dataset_id", "manifest_sha256", "data_sha256")}}
        review = {"review_sha256": review_sha256, "draft": origin, "imported_revision_id": proposal.head.revision_id,
                  "bar_source": bar, "tick_source": tick, "symbol_metadata": packet["symbol_metadata"],
                  "fixed_profile": packet["fixed_profile"], "missing_review": packet["missing_review"],
                  "specification_sha256": checksum(canonical_bytes(
                      proposal.head.content.development.model_dump(mode="json", exclude={"transaction_costs"})))}
        saved = {"status": "SAVED", "proposal": proposal.to_json(), "head_revision_id": proposal.head.revision_id,
                 "historical": {request.request_id: selected}, "pilot_review": review}
        if not history.save_research_state(session_id, count=len(messages), tail=tail, key=key, expected=None, record=saved):
            current = self.inspect_goal_research(session_id)
            if (current.get("pilot_review") or {}).get("review_sha256") == review_sha256:
                return current
            raise ValueError("RESEARCH_REVISION_CONFLICT")
        return self.inspect_goal_research(session_id)

    def inspect_goal_replay_policy_preview(self, session_id, key, revision_id, *, scenario=None):
        from src.services.trading.market.timeframes import timeframe_duration_seconds
        from src.services.trading.research.data_integration import dataset_folder, historical_requests
        from src.services.trading.research.historical_dataset import canonical_bytes, checksum, utc
        from src.services.trading.research.native_replay import inspect_replay_tick_archive, preview_buy_policy

        self._goal_research_context(session_id, key)
        view = self.inspect_goal_research(session_id)
        proposal, review = view["proposal"], view["pilot_review"]
        if not proposal or not review or proposal.head.revision_id != revision_id:
            raise ValueError("RESEARCH_REVISION_CONFLICT")
        development = proposal.head.content.development
        if not development or checksum(canonical_bytes(development.model_dump(mode="json", exclude={"transaction_costs"}))) != review["specification_sha256"]:
            raise ValueError("RESEARCH_REPLAY_DRAFT_SPECIFICATION_MISMATCH")
        if scenario is None and view["pilot_scenario_draft"]:
            return view["pilot_scenario_draft"]["preview"]
        requests, blockers = historical_requests(proposal)
        if blockers or len(requests) != 1:
            raise ValueError("BACKTEST_REPLAY_SINGLE_MARKET_TIMEFRAME_REQUIRED")
        request = requests[0]
        start, split, end = (int(utc(value).timestamp()) for value in (request.start, request.split, request.end))
        tick = review["tick_source"]
        root = Config.DATA_DIR / "research"
        manifest, quotes = inspect_replay_tick_archive(dataset_folder(root, tick["dataset_id"]), request.export,
            manifest_sha256=tick["manifest_sha256"], data_sha256=tick["data_sha256"], start=start, end=end,
            now=datetime.now(timezone.utc))
        windows = ((start, split),) if scenario is not None else ((start, split), (split, end))
        if scenario is not None:
            quotes = [quote for quote in quotes if quote[0] < split * 1000]
        return preview_buy_policy(manifest["contract"], quotes, windows,
                                  timeframe_duration_seconds(request.export.timeframe), scenario=scenario)

    def stage_goal_replay_scenario(self, session_id, key, revision_id, scenario):
        """Persist research draft fields only. Never write a review or computation claim."""
        history, messages, tail, _, _, key, record = self._goal_research_context(session_id, key)
        if not record or record["head_revision_id"] != revision_id or record.get("pilot_policy_review"):
            raise ValueError("RESEARCH_REPLAY_DRAFT_STALE_OR_REVIEWED")
        prior = record.get("pilot_scenario_draft")
        if prior:
            if prior["assumptions"] == scenario:
                return prior
            raise ValueError("RESEARCH_REPLAY_SCENARIO_ALREADY_FROZEN")
        preview = self.inspect_goal_replay_policy_preview(session_id, key, revision_id, scenario=scenario)
        draft = {"assumptions": scenario, "preview": preview, "source_revision_id": revision_id}
        if not history.save_research_state(session_id, count=len(messages), tail=tail, key=key, expected=record,
                                           record={**record, "pilot_scenario_draft": draft}):
            raise ValueError("RESEARCH_REVISION_CONFLICT")
        return draft

    def inspect_goal_financial_binding(self, session_id, key, revision_id):
        from src.services.trading.research.data_integration import historical_requests
        from src.services.trading.research.native_replay import financial_binding, financial_binding_pin

        pin = financial_binding_pin()
        if not pin:
            return None
        view = self.inspect_goal_research(session_id)
        proposal = view["proposal"]
        if view["key"] != key or not proposal or proposal.head.revision_id != revision_id or not view["pilot_review"]:
            raise ValueError("RESEARCH_REVISION_CONFLICT")
        requests, missing = historical_requests(proposal)
        signals = self.inspect_goal_research_signals(session_id)
        if missing or len(requests) != 1 or signals["status"] != "PASS":
            raise ValueError("BACKTEST_APPROVED_SIGNALS_REQUIRED")
        return financial_binding(Config.DATA_DIR / "research", pin, broker=requests[0].export.broker_symbol,
            signal_sha256=signals["result_sha256"], signal_request=signals["request"],
            tick=view["pilot_review"]["tick_source"])

    def review_goal_replay_policy(self, session_id, key, revision_id, fields, *, tick_approved, policy_approved,
                                 source_only=False, delegated_by_operator=False, expected_binding_sha256=""):
        from src.services.trading.research.data_integration import cost_readiness
        from src.services.trading.research.historical_dataset import canonical_bytes, checksum
        from src.services.trading.research.native_backtest import _number

        history, messages, tail, _, scope, key, record = self._goal_research_context(session_id, key)
        view = self.inspect_goal_research(session_id)
        proposal, review = view["proposal"], view["pilot_review"]
        if not proposal or not review or proposal.head.revision_id != revision_id:
            raise ValueError("RESEARCH_REVISION_CONFLICT")
        if source_only is True:
            from src.services.trading.research.data_integration import dataset_folder, historical_requests
            from src.services.trading.research.historical_dataset import utc
            from src.services.trading.research.native_replay import inspect_replay_tick_archive

            if tick_approved is not True or policy_approved is not False or fields:
                raise ValueError("RESEARCH_REPLAY_EXPLICIT_APPROVAL_REQUIRED")
            requests, blockers = historical_requests(proposal)
            if blockers or len(requests) != 1:
                raise ValueError("BACKTEST_REPLAY_SINGLE_MARKET_TIMEFRAME_REQUIRED")
            request, tick = requests[0], review["tick_source"]
            inspect_replay_tick_archive(dataset_folder(Config.DATA_DIR / "research", tick["dataset_id"]), request.export,
                manifest_sha256=tick["manifest_sha256"], data_sha256=tick["data_sha256"],
                start=int(utc(request.start).timestamp()), end=int(utc(request.end).timestamp()), now=datetime.now(timezone.utc))
            receipt = {"revision_id": revision_id, "scope": scope.model_dump(mode="json"),
                "tick": {name: tick[name] for name in ("dataset_id", "manifest_sha256", "data_sha256")},
                "purpose": "BOUNDED_REPLAY_REQUIRES_NATIVE_TICK_COMPARISON", "archive_status": "PARTIAL",
                "approval_provenance": "OPERATOR_DELEGATED_CODEX" if delegated_by_operator is True else "OPERATOR_REVIEW"}
            saved = {**record, "pilot_tick_review": receipt}
            if saved != record and not history.save_research_state(session_id, count=len(messages), tail=tail, key=key,
                                                                   expected=record, record=saved):
                raise ValueError("RESEARCH_REVISION_CONFLICT")
            return
        if tick_approved is not True or policy_approved is not True:
            raise ValueError("RESEARCH_REPLAY_EXPLICIT_APPROVAL_REQUIRED")
        specification = proposal.head.content.development
        if not specification or checksum(canonical_bytes(specification.model_dump(mode="json", exclude={"transaction_costs"}))) != review["specification_sha256"]:
            raise ValueError("RESEARCH_REPLAY_DRAFT_SPECIFICATION_MISMATCH")
        costs = cost_readiness(proposal)
        if costs["missing"]:
            raise ValueError("BACKTEST_USER_CONFIRMED_COSTS_REQUIRED")
        from src.services.trading.research.native_replay import RELATIVE_PROFILE
        relative = fields.get("profile") == RELATIVE_PROFILE
        names = set(review["missing_review"]["policy"])
        if relative:
            names = (names - {"stop_loss", "take_profit"}) | {"profile", "stop_distance", "target_distance"}
            revisions = record.get("pilot_bracket_revisions", [])
            locked = revisions[-1] if revisions else {}
            if (locked.get("revision_id") != revision_id or locked.get("decision") != "APPROVED_RESEARCH_BRACKET_ONLY"
                    or any(str(fields.get(name)) != str(value) for name, value in locked.get("policy", {}).items()
                           if name != "side")):
                raise ValueError("BACKTEST_REPLAY_RELATIVE_POLICY_NOT_REVIEWED")
        if set(fields) != names:
            raise ValueError("BACKTEST_REPLAY_POLICY_UNSUPPORTED")
        fields = dict(fields)
        if view["pilot_scenario_draft"]:
            frozen = view["pilot_scenario_draft"]["preview"]["fields"]
            if not relative and any(fields[name] != str(value) for name, value in frozen.items() if name in fields):
                raise ValueError("BACKTEST_REPLAY_IS_BRACKET_FROZEN")
            scenario_costs = view["pilot_scenario_draft"]["assumptions"]["cost_drafts"]
            if any(costs["assumptions"][name]["value"] != scenario_costs[name]["value"]
                   or costs["assumptions"][name]["unit"] != scenario_costs[name]["unit"]
                   for name in ("commission", "slippage")):
                raise ValueError("BACKTEST_REPLAY_DELEGATED_COST_SCENARIO_MISMATCH")
        brackets = ("stop_distance", "target_distance") if relative else ("stop_loss", "take_profit")
        for name in ("volume", "risk_cap", "risk_fraction", *brackets, "initial_deposit"):
            if _number(fields[name]) <= 0:
                raise ValueError("BACKTEST_REPLAY_POLICY_UNSUPPORTED")
        if ((not relative and _number(fields["stop_loss"]) >= _number(fields["take_profit"])) or _number(fields["risk_fraction"]) > 1
                or not re.fullmatch("[A-Z]{3}", fields["currency"])):
            raise ValueError("BACKTEST_REPLAY_POLICY_UNSUPPORTED")
        for name in ("leverage", "server_utc_offset_seconds", "max_signal_delay_ms"):
            if not re.fullmatch(r"-?[0-9]{1,9}", fields[name]):
                raise ValueError("BACKTEST_REPLAY_POLICY_UNSUPPORTED")
            fields[name] = int(fields[name])
        if (fields["leverage"] <= 0 or abs(fields["server_utc_offset_seconds"]) >= 86400
                or not 0 < fields["max_signal_delay_ms"] <= 86400000):
            raise ValueError("BACKTEST_REPLAY_POLICY_UNSUPPORTED")
        tick = review["tick_source"]
        reviewed = {"fields": fields, "cost_assumptions_sha256": checksum(canonical_bytes(costs["assumptions"])),
                    "tick": {name: tick[name] for name in ("dataset_id", "manifest_sha256", "data_sha256")},
                    "scope": scope.model_dump(mode="json"), "specification_sha256": review["specification_sha256"]}
        binding = self.inspect_goal_financial_binding(session_id, key, revision_id)
        if (not binding and (record.get("pilot_policy_review") or {}).get("financial_binding_sha256")
                or expected_binding_sha256 != (binding["binding_sha256"] if binding else "")):
            raise ValueError("BACKTEST_FINANCIAL_BINDING_NOT_REVIEWED")
        if binding:
            reviewed["financial_binding_sha256"] = expected_binding_sha256
        saved = {**record, "pilot_policy_review": reviewed}
        if saved != record and not history.save_research_state(session_id, count=len(messages), tail=tail, key=key,
                                                               expected=record, record=saved):
            raise ValueError("RESEARCH_REVISION_CONFLICT")

    def revise_goal_replay_bracket(self, session_id, key, revision_id, *, delegated_by_operator=False):
        from bisect import bisect_right
        from decimal import Decimal
        from src.services.trading.research.data_integration import dataset_folder, historical_requests
        from src.services.trading.research.historical_dataset import canonical_bytes, checksum, utc
        from src.services.trading.research.input_package import _publish
        from src.services.trading.research.native_replay import (
            PROFILE, calibrate_relative_bracket, entry_bracket, inspect_replay_tick_archive, _entry_loss, _scenario_cost,
        )

        if delegated_by_operator is not True:
            raise ValueError("RESEARCH_REPLAY_EXPLICIT_APPROVAL_REQUIRED")
        history, messages, tail, _, scope, _, record = self._goal_research_context(session_id, key)
        view = self.inspect_goal_research(session_id)
        proposal, review = view["proposal"], view["pilot_review"]
        if not proposal or proposal.head.revision_id != revision_id or not review:
            raise ValueError("RESEARCH_REVISION_CONFLICT")
        draft = record.get("pilot_scenario_draft")
        if not draft:
            raise ValueError("BACKTEST_REPLAY_SCENARIO_DRAFT_REQUIRED")
        specification = proposal.head.content.development
        if not specification or checksum(canonical_bytes(specification.model_dump(
                mode="json", exclude={"transaction_costs"}))) != review["specification_sha256"]:
            raise ValueError("RESEARCH_REPLAY_DRAFT_SPECIFICATION_MISMATCH")
        signals = self.inspect_goal_research_signals(session_id)
        if signals["status"] != "PASS":
            raise ValueError("BACKTEST_APPROVED_SIGNALS_REQUIRED")
        tick = review["tick_source"]
        receipt = record.get("pilot_tick_review", {})
        expected_tick = {name: tick[name] for name in ("dataset_id", "manifest_sha256", "data_sha256")}
        if (receipt.get("revision_id") != revision_id or receipt.get("tick") != expected_tick
                or receipt.get("scope") != scope.model_dump(mode="json")):
            raise ValueError("BACKTEST_REPLAY_APPROVED_TICK_SOURCE_REQUIRED")
        request = historical_requests(proposal)[0][0]
        root = Config.DATA_DIR / "research"
        manifest, quotes = inspect_replay_tick_archive(dataset_folder(root, tick["dataset_id"]), request.export,
            manifest_sha256=tick["manifest_sha256"], data_sha256=tick["data_sha256"],
            start=int(utc(request.start).timestamp()), end=int(utc(request.end).timestamp()), now=datetime.now(timezone.utc))
        original = {"profile": PROFILE, **draft["preview"]["fields"]}
        calibration = calibrate_relative_bracket(signals["result"], quotes, original, manifest["contract"],
                                                 is_end=int(utc(request.split).timestamp()))
        policy = {name: value for name, value in original.items() if name not in {"profile", "stop_loss", "take_profit"}}
        policy.update({name: calibration[name] for name in ("profile", "stop_distance", "target_distance")})
        scenario = draft["assumptions"]
        buffer, cost = _scenario_cost(manifest["contract"], policy["volume"],
                                      scenario["commission_per_lot_round_trip"], scenario["slippage_points"])
        times, checks = [row[0] for row in quotes], []
        budget = min(Decimal(policy["risk_cap"]), Decimal(policy["initial_deposit"]) * Decimal(policy["risk_fraction"]))
        for partition, rows in signals["result"]["partitions"].items():
            for signal in rows:
                if signal["action"] != "ENTRY" or signal["triggered"] is not True:
                    continue
                index = bisect_right(times, signal["signal_time"] * 1000)
                if index == len(quotes):
                    raise ValueError("BACKTEST_REPLAY_SIGNAL_TICK_MISSING")
                stamp, bid, ask = quotes[index]
                stop, target = entry_bracket(policy, manifest["contract"], bid, ask)
                loss = _entry_loss(policy, manifest["contract"], bid, ask)
                if loss + cost > budget or Decimal(ask) + buffer >= target or stamp - signal["signal_time"] * 1000 > policy["max_signal_delay_ms"]:
                    raise ValueError("BACKTEST_REPLAY_SIGNAL_RELATIVE_POLICY_INVALID")
                try:
                    _entry_loss(original, manifest["contract"], bid, ask)
                    previous = "VALID"
                except ValueError as exc:
                    previous = str(exc)
                checks.append({"partition": partition, "signal_time": signal["signal_time"], "time_msc": stamp,
                    "bid": bid, "ask": ask, "stop_loss": str(stop), "take_profit": str(target),
                    "risk_before_swap": str(loss + cost), "previous_absolute_bracket": previous})
        revised = {"schema_version": "r1-replay-bracket-policy/v1", "proposal_id": proposal.proposal_id,
            "revision_id": revision_id, "scope": scope.model_dump(mode="json"), "signal_sha256": signals["result_sha256"],
            "tick": expected_tick, "policy": policy, "calibration": calibration, "entry_checks": checks,
            "research_assumptions": {**scenario, "provenance": "OPERATOR_SELECTED_RESEARCH_ASSUMPTIONS"},
            "approval_provenance": "OPERATOR_DELEGATED_CODEX",
            "decision": "APPROVED_RESEARCH_BRACKET_ONLY", "execution_allowed": False,
            "blockers": ["ROLLOVER_OR_SWAP_MODEL_UNVERIFIED", "OFFLINE_SYMBOL_AND_CLOCK_NOT_QUALIFIED"]}
        pin = checksum(canonical_bytes(revised))
        path = _publish(root / "results", canonical_bytes(revised), prefix="replay_policy")
        revisions = record.get("pilot_bracket_revisions", [])
        if any(item["sha256"] == pin for item in revisions):
            return self.inspect_goal_research(session_id)
        saved = {**record, "pilot_bracket_revisions": [*revisions, {"sha256": pin, "path": str(path.relative_to(Config.DATA_DIR)),
            "policy": policy, "revision_id": revision_id, "decision": revised["decision"]}]}
        if not history.save_research_state(session_id, count=len(messages), tail=tail, key=key, expected=record, record=saved):
            raise ValueError("RESEARCH_REVISION_CONFLICT")
        return self.inspect_goal_research(session_id)

    def prepare_goal_native_replay(self, session_id, key, revision_id, *, continuous=False, purpose="FULL_BACKTEST"):
        from src.services.trading.research.data_integration import cost_readiness, dataset_folder
        from src.services.trading.research.evidence_verification import ApprovedHistoricalSource
        from src.services.trading.research.historical_dataset import canonical_bytes, checksum
        from src.services.trading.research.native_replay import PROFILE, prepare_replay, publish_replay_package

        _, _, _, _, scope, _, record = self._goal_research_context(session_id, key)
        view = self.inspect_goal_research(session_id)
        proposal = view["proposal"]
        if not proposal or proposal.head.revision_id != revision_id:
            raise ValueError("RESEARCH_REVISION_CONFLICT")
        if purpose == "CAPTURE_ONLY":
            from src.services.trading.research.native_replay import prepare_capture, publish_capture_package
            revisions = record.get("pilot_bracket_revisions", [])
            selected = revisions[-1] if revisions else {}
            if selected.get("revision_id") != revision_id or selected.get("decision") != "APPROVED_RESEARCH_BRACKET_ONLY":
                raise ValueError("BACKTEST_CAPTURE_TESTER_ASSUMPTIONS_REQUIRED")
            assumptions = {name: selected["policy"][name] for name in ("initial_deposit", "currency", "leverage")}
            package = prepare_capture(Config.DATA_DIR / "research", proposal, record,
                                      tester_assumptions=assumptions, now=datetime.now(timezone.utc))
            return publish_capture_package(Config.DATA_DIR / "research", package).name
        if purpose != "FULL_BACKTEST":
            raise ValueError("BACKTEST_REPLAY_PURPOSE_UNSUPPORTED")
        reviewed = record.get("pilot_policy_review")
        costs = cost_readiness(proposal)
        spec = proposal.head.content.development
        if (not reviewed or not spec or costs["missing"] or reviewed["scope"] != scope.model_dump(mode="json")
                or reviewed["cost_assumptions_sha256"] != checksum(canonical_bytes(costs["assumptions"]))
                or reviewed["specification_sha256"] != checksum(canonical_bytes(
                    spec.model_dump(mode="json", exclude={"transaction_costs"})))):
            raise ValueError("BACKTEST_REPLAY_POLICY_NOT_REVIEWED")
        if record.get("pilot_scenario_draft"):
            # The current replay contract cannot prove that no position crosses rollover.
            raise ValueError("BACKTEST_REPLAY_ROLLOVER_OR_SWAP_MODEL_UNVERIFIED")
        signal = record.get("signal_run", {}).get("result_sha256")
        if not signal:
            raise ValueError("BACKTEST_APPROVED_SIGNALS_REQUIRED")
        root = Config.DATA_DIR / "research"
        tick = reviewed["tick"]
        policy = {"profile": PROFILE, **reviewed["fields"], "side": "BUY", "deviation_points": 0,
                  "signal_sha256": signal, "tick_dataset_sha256": tick["data_sha256"],
                  "cost_assumptions_sha256": reviewed["cost_assumptions_sha256"]}
        from src.services.trading.research.native_replay import financial_binding_pin
        if "financial_binding_sha256" in reviewed:
            policy["financial_binding_sha256"] = reviewed["financial_binding_sha256"]
        package = prepare_replay(root, proposal, record, policy, reviewed_policy_sha256=checksum(canonical_bytes(policy)),
                                 trusted_binding_sha256=financial_binding_pin(),
                                 now=datetime.now(timezone.utc), continuous=continuous, tick_source=ApprovedHistoricalSource(
                                     dataset_folder(root, tick["dataset_id"]), tick["manifest_sha256"], scope))
        return publish_replay_package(root, package).name

    def generate_goal_research(self, session_id: str, key: str, *, retry=False, expected_generation=None) -> dict:
        history, _, _, _, _, _, record = self._goal_research_context(session_id, key)
        if record is not None and not retry:
            return self.inspect_goal_research(session_id)
        with history.research_generation_lock(key):
            return self._generate_goal_research_locked(session_id, key, retry, expected_generation)

    def _generate_goal_research_locked(self, session_id, key, retry, expected_generation):
        from src.services.trading.research.historical_dataset import canonical_bytes, checksum
        from src.services.trading.reasoning.llm_adapter import ProjectLLMReasoningProvider
        from src.services.trading.research.proposal import ResearchContent, ResearchProposal, generate_research_hypothesis

        history, messages, tail, plan, scope, key, record = self._goal_research_context(session_id, key)
        if record is not None:
            if not retry or record.get("status") == "SAVED":
                return self.inspect_goal_research(session_id)
            if record.get("status") not in {"FAILED", "GENERATING"} or expected_generation != checksum(canonical_bytes(record)):
                raise ValueError("RESEARCH_GENERATION_STALE")
            if record.get("owner") not in {None, history.research_generation_owner()}:
                raise ValueError("RESEARCH_RECOVERY_REQUIRES_OWNER_INSTANCE")
        elif retry:
            raise ValueError("RESEARCH_GENERATION_STALE")
        brief = plan.constraints["research_brief"]
        if not brief["goal"].get("objective") or not brief["symbols"] or plan.ambiguity:
            raise ValueError("RESEARCH_GOAL_CLARIFICATION_REQUIRED")
        base = ResearchProposal.from_plan(
            plan, scope=scope, origin="AI_RESEARCHED", content=ResearchContent(), created_at=datetime.now(timezone.utc),
        )
        attempt = {"generation_id": uuid.uuid4().hex, "owner": history.research_generation_owner(),
                   "attempt": record.get("attempt", 0) + 1 if record else 1}
        claim = {"status": "GENERATING", **attempt}
        if not history.save_research_state(session_id, count=len(messages), tail=tail, key=key, expected=record, record=claim):
            raise ValueError("RESEARCH_GENERATION_ALREADY_CLAIMED")
        try:
            provider = getattr(self, "research_hypothesis_provider", None)
            if provider is None:
                if not Config.TRADING_REASONING_LLM_ENABLED:
                    raise RuntimeError("RESEARCH_PROVIDER_UNAVAILABLE")
                provider = ProjectLLMReasoningProvider(structured_json=True)
            content = generate_research_hypothesis(base.brief, provider)
            proposal = ResearchProposal.from_plan(
                plan, scope=scope, origin="AI_RESEARCHED", content=content, created_at=datetime.now(timezone.utc),
            )
            updated = {"status": "SAVED", "proposal": proposal.to_json(), "head_revision_id": proposal.head.revision_id, **attempt}
        except Exception as exc:  # Untrusted provider boundary; never persist raw output or errors.
            updated = {"status": "FAILED", **attempt, "reason": (
                str(exc) if re.fullmatch(r"RESEARCH_HYPOTHESIS_[A-Z0-9_]{1,60}", str(exc)) else
                "RESEARCH_HYPOTHESIS_INVALID" if isinstance(exc, (ValueError, TypeError)) else "RESEARCH_PROVIDER_UNAVAILABLE"
            )}
        if not history.save_research_state(session_id, count=len(messages), tail=tail, key=key, expected=claim, record=updated):
            raise ValueError("RESEARCH_BRIEF_STALE")
        return self.inspect_goal_research(session_id)

    def revise_goal_research(self, session_id, key, revision_id, hypothesis):
        from src.services.trading.research.proposal import ResearchContent
        from src.services.trading.research.data_integration import approved_sources
        from src.services.trading.research.evidence_verification import HistoricalEvidenceVerifier

        history, messages, tail, _, scope, key, record = self._goal_research_context(session_id, key)
        current = self.inspect_goal_research(session_id)["proposal"]
        if current is None or current.head.revision_id != revision_id:
            raise ValueError("RESEARCH_REVISION_CONFLICT")
        if not isinstance(hypothesis, str) or not hypothesis.strip():
            raise ValueError("RESEARCH_HYPOTHESIS_EMPTY")
        payload = {**current.head.content.model_dump(), "hypothesis": hypothesis}
        if hypothesis != current.head.content.hypothesis and current.head.content.development is not None:
            payload["development"] = None
            payload["evidence"] = tuple(item.model_copy(update={
                "status": "PENDING", "data_quality": "UNKNOWN", "evaluation_version": None,
            }) for item in current.head.content.evidence)
        content = ResearchContent.model_validate(payload)
        updated = current.revise(
            scope=scope, parent_revision_id=revision_id, author="USER_AUTHORED", content=content,
            created_at=datetime.now(timezone.utc),
            verify_evidence=HistoricalEvidenceVerifier(scope, approved_sources(Config.DATA_DIR / "research", record, scope)),
        )
        if updated is current:
            return self.inspect_goal_research(session_id)
        saved = {**record, "status": "SAVED", "proposal": updated.to_json(), "head_revision_id": updated.head.revision_id}
        if not history.save_research_state(session_id, count=len(messages), tail=tail, key=key, expected=record, record=saved):
            raise ValueError("RESEARCH_REVISION_CONFLICT")
        return self.inspect_goal_research(session_id)

    def develop_goal_research(self, session_id, key, revision_id, *, development_json=None, confirmed_signal_rules=False,
                              delegated_by_operator=False):
        from src.services.trading.reasoning.llm_adapter import ProjectLLMReasoningProvider
        from src.services.trading.research.proposal import ResearchContent, ResearchDevelopment, develop_research_strategy
        from src.services.trading.research.data_integration import approved_sources
        from src.services.trading.research.evidence_verification import HistoricalEvidenceVerifier

        if confirmed_signal_rules and development_json is None:
            raise ValueError("RESEARCH_SIGNAL_USER_REVIEW_REQUIRED")
        history, _, _, _, _, _, _ = self._goal_research_context(session_id, key)
        with history.research_generation_lock(key):
            history, messages, tail, _, scope, key, record = self._goal_research_context(session_id, key)
            current = self.inspect_goal_research(session_id)["proposal"]
            if current is None or current.head.revision_id != revision_id:
                raise ValueError("RESEARCH_REVISION_CONFLICT")
            if development_json is None:
                provider = getattr(self, "research_hypothesis_provider", None)
                if provider is None:
                    if not Config.TRADING_REASONING_LLM_ENABLED:
                        raise RuntimeError("RESEARCH_PROVIDER_UNAVAILABLE")
                    provider = ProjectLLMReasoningProvider(structured_json=True)
                development = develop_research_strategy(current, provider)
                author = "AI_SUGGESTED"
            else:
                development = ResearchDevelopment.from_editor_json(development_json)
                author = "USER_AUTHORED"
            updated = current
            if development != current.head.content.development:
                payload = current.head.content.model_dump()
                payload["development"] = development
                # A new specification changes the evidence claim; retain references, not old validation.
                payload["evidence"] = tuple(item.model_copy(update={
                    "status": "PENDING", "data_quality": "UNKNOWN", "evaluation_version": None,
                }) for item in current.head.content.evidence)
                content = ResearchContent.model_validate(payload)
                updated = current.revise(scope=scope, parent_revision_id=revision_id, author=author,
                                         content=content, created_at=datetime.now(timezone.utc),
                                         verify_evidence=HistoricalEvidenceVerifier(scope, approved_sources(Config.DATA_DIR / "research", record, scope)))
            if updated is current and not confirmed_signal_rules:
                return self.inspect_goal_research(session_id)
            saved = {**record, "status": "SAVED", "proposal": updated.to_json(),
                     "head_revision_id": updated.head.revision_id}
            if confirmed_signal_rules is True:
                from src.services.trading.research.historical_signals import rule_contract
                saved["signal_rules_review"] = {"revision_id": updated.head.revision_id,
                    "rules_sha256": rule_contract(updated)["rules_sha256"], "purpose": "HISTORICAL_SIGNALS_ONLY"}
                if delegated_by_operator is True:
                    saved["signal_rules_review"]["approval_provenance"] = "OPERATOR_DELEGATED_CODEX"
            if not history.save_research_state(session_id, count=len(messages), tail=tail, key=key,
                                              expected=record, record=saved):
                raise ValueError("RESEARCH_REVISION_CONFLICT")
        return self.inspect_goal_research(session_id)

    def inspect_goal_historical_data(self, session_id):
        from src.services.trading.research.data_integration import historical_requests, inspect_historical_data, matching_history, cost_readiness, approved_sources, resolve_data_dependencies
        from src.services.trading.research.evidence_verification import HistoricalEvidenceVerifier
        _, _, _, _, scope, _, record = self._goal_research_context(session_id)
        proposal = self.inspect_goal_research(session_id)["proposal"]
        if proposal is None:
            return {"requests": [], "blockers": ["RESEARCH_PROPOSAL_REQUIRED"]}
        requests, missing = historical_requests(proposal)
        reports = []
        for request in requests:
            _, item = matching_history(record, request)
            report = inspect_historical_data(Config.DATA_DIR / "research", proposal, request, item)
            report["proposal_decision"] = proposal.review_status(proposal.head.revision_id)
            if item and item.get("source_approval"):
                reference = next((r for r in proposal.head.content.evidence if r.evidence_ref == item["dataset_id"]), None)
                if reference is not None:
                    verifier = HistoricalEvidenceVerifier(scope, approved_sources(Config.DATA_DIR / "research", record, scope))
                    proof = verifier.inspect(proposal, revision_id=proposal.head.revision_id, reference=reference, now=datetime.now(timezone.utc))
                    report["R2"] = {"outcome": proof.outcome, "reason": proof.reason, "claim_support": proof.claim_support,
                                    "reference_status": reference.status}
            report["next_operation"] = (
                "ACQUIRE_READ_ONLY_HISTORY" if item is None else
                "EXPLICIT_READ_ONLY_RETRY" if report["acquisition"] != "ACQUIRED" else
                "REVIEW_EXACT_DATA_SOURCE" if report["approval"] == "NOT_APPROVED" else
                "REVERIFY_R2_FOR_CURRENT_REVISION" if report.get("R2", {}).get("reference_status") != "VALIDATED" else
                "RESOLVE_INPUT_BLOCKERS" if report["blockers"] else
                "REVIEW_RESEARCH_REVISION" if report["proposal_decision"] != "ACCEPTED_FOR_NEXT_RESEARCH_STAGE" else
                "PREPARE_IS_OOS_INPUT_ONLY"
            )
            if item and item.get("input_package", {}).get("revision_id") == proposal.head.revision_id:
                report["input_package"] = item["input_package"]
            reports.append(report)
        window = proposal.head.content.development.historical_window if proposal.head.content.development else None
        return {"requests": reports, "blockers": missing, "costs": cost_readiness(proposal), "execution_allowed": False,
                "dependencies": [{"requirement_index": index, "symbol": req.symbol, "timeframe": req.timeframe,
                                  **resolve_data_dependencies(req)} for index, req in enumerate(proposal.head.content.development.specification.data_requirements)] if proposal.head.content.development else [],
                "status": "HISTORICAL_ACQUISITION_PENDING_USER_INPUT" if window is None or window.start is None or window.end is None else "HISTORICAL_SCOPE_DEFINED",
                "is_oos": "MISSING_TYPED_BOUNDARIES" if window is None or window.split is None else "BOUNDARIES_DEFINED_NOT_EVALUATED"}

    def acquire_goal_history(self, session_id, key, revision_id, request_id, *, retry=False, local_source=None):
        from dataclasses import asdict
        from src.services.trading.execution.mt5_bridge_write_skeleton.client import MT5BridgeWriteSkeletonClient
        from src.services.trading.research.data_integration import (
            historical_requests, inspect_local_bar_export, matching_history, receive_history_export,
        )

        history, _, _, _, _, _, _ = self._goal_research_context(session_id, key)
        with history.research_generation_lock(key):
            history, messages, tail, _, _, _, record = self._goal_research_context(session_id, key)
            proposal = self.inspect_goal_research(session_id)["proposal"]
            if proposal is None or proposal.head.revision_id != revision_id:
                raise ValueError("RESEARCH_REVISION_CONFLICT")
            requests, _ = historical_requests(proposal)
            request = next((item for item in requests if item.request_id == request_id), None)
            if request is None:
                raise ValueError("RESEARCH_HISTORICAL_REQUEST_STALE")
            storage_key, prior = matching_history(record, request)
            if local_source is not None:
                if prior and prior["status"] not in {"FAILED", "ACQUIRED"}:
                    raise ValueError("RESEARCH_HISTORY_ACQUISITION_IN_PROGRESS")
                if prior and prior["status"] == "ACQUIRED":
                    if local_source != (prior["dataset_id"], prior["manifest_sha256"]):
                        raise ValueError("RESEARCH_LOCAL_SOURCE_ALREADY_SELECTED")
                    return self.inspect_goal_historical_data(session_id)
                manifest = inspect_local_bar_export(Config.DATA_DIR / "research", request.export, *local_source,
                                                    now=datetime.now(timezone.utc))
                item = {"request": asdict(request), "status": "ACQUIRED", "dataset_id": manifest["dataset_id"],
                        "manifest_sha256": manifest["manifest_checksum"], "data_sha256": manifest["data_checksum"]}
                updated = {**record, "historical": {**record.get("historical", {}), storage_key: item}}
                if not history.save_research_state(session_id, count=len(messages), tail=tail, key=key, expected=record, record=updated):
                    raise ValueError("RESEARCH_REVISION_CONFLICT")
                return self.inspect_goal_historical_data(session_id)
            if prior and (prior["status"] == "ACQUIRED" or not retry):
                return self.inspect_goal_historical_data(session_id)
            claim = {"request": asdict(request), "status": "ACQUIRING", "attempt_id": uuid.uuid4().hex}
            claimed = {**record, "historical": {**record.get("historical", {}), storage_key: claim}}
            if not history.save_research_state(session_id, count=len(messages), tail=tail, key=key, expected=record, record=claimed):
                raise ValueError("RESEARCH_REVISION_CONFLICT")
            try:
                client = getattr(self, "research_history_client", None) or MT5BridgeWriteSkeletonClient(Config.MT5_BRIDGE_URL, timeout_seconds=120)
                account = client.account_context()
                if account.get("status") != "OK" or account.get("account_environment") != "DEMO":
                    raise ValueError("DEMO_ACCOUNT_REQUIRED")
                response = client.export_research_history(asdict(request.export), Config.TRADING_MT5_CONTROLLED_EXECUTION_AUTH_TOKEN)
                if response.get("status") != "EXPORTED":
                    code = response.get("reason", "")
                    raise ValueError(code if isinstance(code, str) and re.fullmatch(r"[A-Z][A-Z0-9_]{2,80}", code) else "RESEARCH_HISTORY_ACQUISITION_BLOCKED")
                _, manifest = receive_history_export(Config.DATA_DIR / "research", response, request.export)
                completed = {**claim, "status": "ACQUIRED", "dataset_id": manifest["dataset_id"],
                             "manifest_sha256": manifest["manifest_checksum"], "data_sha256": manifest["data_checksum"]}
            except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
                code = str(exc)
                completed = {**claim, "status": "FAILED", "reason": code if re.fullmatch(r"[A-Z][A-Z0-9_]{2,80}", code) else "RESEARCH_HISTORY_DEPENDENCY_UNAVAILABLE"}
            updated = {**record, "historical": {**record.get("historical", {}), storage_key: completed}}
            if not history.save_research_state(session_id, count=len(messages), tail=tail, key=key, expected=claimed, record=updated):
                raise ValueError("RESEARCH_REVISION_CONFLICT")
        return self.inspect_goal_historical_data(session_id)

    def approve_goal_history(self, session_id, key, revision_id, request_id, manifest_sha256, *, delegated_by_operator=False):
        from src.services.trading.research.data_integration import historical_requests, matching_history, dataset_folder, approved_sources
        from src.services.trading.research.evidence_verification import ApprovedHistoricalSource, HistoricalEvidenceVerifier, HISTORICAL_EVALUATION_VERSION
        from src.services.trading.research.proposal import EvidenceReference, ResearchContent
        from src.services.trading.research.historical_dataset import load_dataset

        history, messages, tail, _, scope, _, record = self._goal_research_context(session_id, key)
        current = self.inspect_goal_research(session_id)["proposal"]
        if current is None or current.head.revision_id != revision_id:
            raise ValueError("RESEARCH_REVISION_CONFLICT")
        request = next((r for r in historical_requests(current)[0] if r.request_id == request_id), None)
        if request is None:
            raise ValueError("RESEARCH_HISTORICAL_REQUEST_STALE")
        storage_key, item = matching_history(record, request)
        if not item or item["status"] != "ACQUIRED" or item["manifest_sha256"] != manifest_sha256:
            raise ValueError("RESEARCH_SOURCE_APPROVAL_STALE")
        root = Config.DATA_DIR / "research"
        folder = dataset_folder(root, item["dataset_id"])
        manifest, _ = load_dataset(folder, expected_manifest_checksum=manifest_sha256)
        source = ApprovedHistoricalSource(folder, manifest_sha256, scope)
        sources = {s.folder.name: s for s in (*approved_sources(root, record, scope), source)}
        verifier = HistoricalEvidenceVerifier(scope, tuple(sources.values()))
        reference = EvidenceReference(source_ref="MT5_AUTHENTICATED_LOCAL_TERMINAL", evidence_ref=folder.name,
            kind="HISTORICAL_MARKET_DATA", stance="CONTEXT", window_start=request.start, window_end=request.end)
        retained = tuple(ref for ref in current.head.content.evidence if ref.evidence_ref != reference.evidence_ref)
        def revision(ref):
            content = ResearchContent.model_validate({**current.head.content.model_dump(), "evidence": (*retained, ref)})
            return current.revise(scope=scope, parent_revision_id=revision_id, author="USER_AUTHORED", content=content,
                                  created_at=datetime.now(timezone.utc), verify_evidence=verifier)
        pending = revision(reference)
        proof = verifier.inspect(pending, revision_id=pending.head.revision_id, reference=reference, now=datetime.now(timezone.utc))
        if proof.outcome == "VERIFIED_FOR_DECLARED_SCOPE":
            reference = reference.model_copy(update={"status": "VALIDATED", "data_quality": "VERIFIED",
                                                    "evaluation_version": HISTORICAL_EVALUATION_VERSION})
        updated = revision(reference)
        approval = {"purpose": "READ_ONLY_HISTORICAL_RESEARCH", "scope": scope.model_dump(mode="json"),
                    "dataset_id": folder.name, "manifest_sha256": manifest_sha256, "data_sha256": manifest["data_checksum"],
                    "request_id": request_id, "approved_at": datetime.now(timezone.utc).isoformat()}
        approval = item.get("source_approval") or approval
        if delegated_by_operator is True:
            approval = {**approval, "approval_provenance": "OPERATOR_DELEGATED_CODEX"}
        saved = {**record, "proposal": updated.to_json(), "head_revision_id": updated.head.revision_id,
                 "historical": {**record.get("historical", {}), storage_key: {**item, "source_approval": approval}}}
        if not history.save_research_state(session_id, count=len(messages), tail=tail, key=key, expected=record, record=saved):
            raise ValueError("RESEARCH_REVISION_CONFLICT")
        return self.inspect_goal_historical_data(session_id)

    def review_goal_research(self, session_id, key, revision_id, *, delegated_by_operator=False):
        from src.services.trading.research.data_integration import approved_sources
        from src.services.trading.research.evidence_verification import HistoricalEvidenceVerifier
        history, messages, tail, _, scope, _, record = self._goal_research_context(session_id, key)
        current = self.inspect_goal_research(session_id)["proposal"]
        if current is None or current.head.revision_id != revision_id:
            raise ValueError("RESEARCH_REVISION_CONFLICT")
        readiness = self.inspect_goal_historical_data(session_id)
        if readiness["blockers"] or not readiness["requests"] or any(
            report.get("R2", {}).get("outcome") != "VERIFIED_FOR_DECLARED_SCOPE" for report in readiness["requests"]
        ):
            raise ValueError("RESEARCH_REQUIRED_SOURCES_INCOMPLETE")
        verifier = HistoricalEvidenceVerifier(scope, approved_sources(Config.DATA_DIR / "research", record, scope))
        reviewed = current.review(scope=scope, revision_id=revision_id, decision="ACCEPTED_FOR_NEXT_RESEARCH_STAGE",
                                  reviewed_at=datetime.now(timezone.utc), verify_evidence=verifier)
        saved = {**record, "proposal": reviewed.to_json()}
        if delegated_by_operator is True:
            saved["research_review_provenance"] = {"revision_id": revision_id,
                "decision": "ACCEPTED_FOR_NEXT_RESEARCH_STAGE", "approval_provenance": "OPERATOR_DELEGATED_CODEX"}
        if saved != record and not history.save_research_state(session_id, count=len(messages), tail=tail, key=key,
                                                                  expected=record, record=saved):
            raise ValueError("RESEARCH_REVISION_CONFLICT")
        return self.inspect_goal_historical_data(session_id)

    def prepare_goal_evaluation_input(self, session_id, key, revision_id, request_id, *, feature_only=False):
        from src.services.trading.research.data_integration import historical_requests, matching_history, approved_sources
        from src.services.trading.research.input_package import prepare_evaluation_input
        from src.services.trading.research.historical_dataset import checksum
        history, messages, tail, _, scope, _, record = self._goal_research_context(session_id, key)
        current = self.inspect_goal_research(session_id)["proposal"]
        if current is None or current.head.revision_id != revision_id:
            raise ValueError("RESEARCH_REVISION_CONFLICT")
        request = next((r for r in historical_requests(current)[0] if r.request_id == request_id), None)
        if request is None:
            raise ValueError("RESEARCH_HISTORICAL_REQUEST_STALE")
        storage_key, item = matching_history(record, request)
        root = Config.DATA_DIR / "research"
        source = next((s for s in approved_sources(root, record, scope) if item and s.folder.name == item.get("dataset_id")), None)
        if source is None:
            raise ValueError("RESEARCH_SOURCE_NOT_APPROVED")
        readiness = self.inspect_goal_historical_data(session_id)
        if readiness["blockers"] or any(
            any(code != "RESEARCH_COST_ASSUMPTIONS_REQUIRED" or not feature_only for code in report["blockers"])
            or report.get("R2", {}).get("outcome") != "VERIFIED_FOR_DECLARED_SCOPE"
            for report in readiness["requests"]
        ):
            raise ValueError("RESEARCH_EVALUATION_INPUT_NOT_READY")
        path = prepare_evaluation_input(root, current, request, source, now=datetime.now(timezone.utc), feature_only=feature_only)
        saved = {**record, "historical": {**record.get("historical", {}), storage_key: {
            **item, "input_package": {"path": str(path.relative_to(Config.DATA_DIR)), "sha256": checksum(path.read_bytes()),
                                      "revision_id": current.head.revision_id},
        }}}
        if not history.save_research_state(session_id, count=len(messages), tail=tail, key=key, expected=record, record=saved):
            raise ValueError("RESEARCH_REVISION_CONFLICT")
        return self.inspect_goal_historical_data(session_id)

    def inspect_goal_research_features(self, session_id):
        from src.services.trading.research.historical_features import (
            feature_plan, bound_feature_inputs, inspect_feature_request, load_feature_result,
        )
        _, _, _, _, _, _, record = self._goal_research_context(session_id)
        proposal = self.inspect_goal_research(session_id)["proposal"]
        if proposal is None:
            return {"status": "BLOCKED", "reason": "RESEARCH_PROPOSAL_REQUIRED"}
        plan = feature_plan(proposal)
        report = {**plan, "status": "BLOCKED", "execution_allowed": False}
        try:
            root = Config.DATA_DIR / "research"
            inputs = bound_feature_inputs(root, proposal, record)
            descriptor, _ = inspect_feature_request(root, proposal, inputs, now=datetime.now(timezone.utc))
            prior = record.get("feature_run", {})
            report.update(status="READY_FOR_EXPLICIT_COMPUTATION_APPROVAL", request=descriptor)
            if prior.get("request_sha256") == descriptor["request_sha256"]:
                report.update(status=prior["status"], reason=prior.get("reason", ""))
                if prior["status"] == "PASS":
                    report["result"] = load_feature_result(root, descriptor, prior["result_sha256"])
                    report["result_sha256"] = prior["result_sha256"]
        except (ValueError, RuntimeError, OSError) as exc:
            code = str(exc)
            report.update(status="BLOCKED", reason=code if re.fullmatch(r"[A-Z][A-Z0-9_]{2,90}", code) else "RESEARCH_FEATURE_INPUT_UNAVAILABLE")
        return report

    def compute_goal_research_features(self, session_id, key, revision_id, request_sha256, *, approved=False, retry=False):
        return self._compute_goal_research_artifact(session_id, key, revision_id, request_sha256,
                                                   approved=approved, retry=retry, signals=False)

    def evaluate_goal_research_signals(self, session_id, key, revision_id, request_sha256, *, approved=False, retry=False):
        return self._compute_goal_research_artifact(session_id, key, revision_id, request_sha256,
                                                   approved=approved, retry=retry, signals=True)

    def inspect_goal_research_signals(self, session_id):
        from src.services.trading.research.historical_signals import rule_contract, inspect_signal_request, load_signal_result
        _, _, _, _, _, _, record = self._goal_research_context(session_id)
        try:
            proposal = self.inspect_goal_research(session_id)["proposal"]
        except (ValueError, RuntimeError, OSError):
            return {"status": "BLOCKED", "reason": "RESEARCH_PROPOSAL_OR_EVIDENCE_UNAVAILABLE"}
        if proposal is None:
            return {"status": "BLOCKED", "reason": "RESEARCH_PROPOSAL_REQUIRED"}
        report = {**rule_contract(proposal), "status": "BLOCKED", "execution_allowed": False}
        try:
            root = Config.DATA_DIR / "research"
            descriptor, _ = inspect_signal_request(root, proposal, record, now=datetime.now(timezone.utc))
            report.update(status="READY_FOR_EXPLICIT_COMPUTATION_APPROVAL", request=descriptor)
            prior = record.get("signal_run", {})
            if prior.get("request_sha256") == descriptor["request_sha256"]:
                report.update(status=prior["status"], reason=prior.get("reason", ""))
                if prior["status"] == "PASS":
                    report["result"] = load_signal_result(root, descriptor, prior["result_sha256"])
                    report["result_sha256"] = prior["result_sha256"]
        except (ValueError, RuntimeError, OSError) as exc:
            code = str(exc)
            report.update(status="BLOCKED", reason=code if re.fullmatch(r"[A-Z][A-Z0-9_]{2,90}", code) else "RESEARCH_SIGNAL_INPUT_UNAVAILABLE")
        return report

    def _compute_goal_research_artifact(self, session_id, key, revision_id, request_sha256, *, approved, retry, signals):
        from src.services.trading.research.descriptive_computation import DescriptiveComputationApproval
        from src.services.trading.research.historical_features import (
            ALGORITHM, bound_feature_inputs, inspect_feature_request, run_historical_features,
        )
        from src.services.trading.research.historical_dataset import checksum
        if signals:
            from src.services.trading.research.historical_signals import (
                ALGORITHM, inspect_signal_request, run_historical_signals,
            )
        state_key = "signal_run" if signals else "feature_run"
        failure_prefix = "RESEARCH_SIGNAL" if signals else "RESEARCH_FEATURE"
        inspect = self.inspect_goal_research_signals if signals else self.inspect_goal_research_features
        if approved is not True:
            raise ValueError("RESEARCH_COMPUTATION_OPERATOR_APPROVAL_REQUIRED")
        history, _, _, _, _, _, _ = self._goal_research_context(session_id, key)
        with history.research_generation_lock(key):
            history, messages, tail, _, scope, _, record = self._goal_research_context(session_id, key)
            proposal = self.inspect_goal_research(session_id)["proposal"]
            if proposal is None or proposal.head.revision_id != revision_id:
                raise ValueError("RESEARCH_REVISION_CONFLICT")
            root = Config.DATA_DIR / "research"
            if signals:
                descriptor, _ = inspect_signal_request(root, proposal, record, now=datetime.now(timezone.utc))
                run = lambda approval: run_historical_signals(root, proposal, record, approval=approval, now=datetime.now(timezone.utc))
            else:
                inputs = bound_feature_inputs(root, proposal, record)
                descriptor, _ = inspect_feature_request(root, proposal, inputs, now=datetime.now(timezone.utc))
                run = lambda approval: run_historical_features(root, proposal, inputs, approval=approval, now=datetime.now(timezone.utc))
            if descriptor["request_sha256"] != request_sha256:
                raise ValueError(failure_prefix + "_APPROVAL_STALE")
            prior = record.get(state_key, {})
            if prior.get("request_sha256") == request_sha256:
                if prior["status"] == "PASS":
                    return inspect(session_id)
                if prior["status"] == "RUNNING" or not retry:
                    raise ValueError(failure_prefix + "_ALREADY_CLAIMED_NO_AUTO_RETRY")
            approval = DescriptiveComputationApproval(decision="APPROVED_FOR_DESCRIPTIVE_COMPUTATION",
                proposal_id=proposal.proposal_id, revision_id=revision_id, scope=scope,
                input_sha256=request_sha256, algorithm=ALGORITHM, output_directory=str((root / "results").absolute()))
            claim = {"status": "RUNNING", "request_sha256": request_sha256, "attempt_id": uuid.uuid4().hex}
            claimed = {**record, state_key: claim}
            if not history.save_research_state(session_id, count=len(messages), tail=tail, key=key, expected=record, record=claimed):
                raise ValueError("RESEARCH_REVISION_CONFLICT")
            try:
                path = run(approval)
                completed = {**claim, "status": "PASS", "result_sha256": checksum(path.read_bytes())}
            except Exception as exc:  # Controlled production-computation boundary; never persist raw input/tracebacks.
                code = str(exc)
                completed = {**claim, "status": "FAILED", "exception_type": type(exc).__name__,
                    "reason": code if re.fullmatch(r"[A-Z][A-Z0-9_]{2,90}", code) else failure_prefix + "_CALCULATION_FAILED"}
            saved = {**record, state_key: completed}
            if not history.save_research_state(session_id, count=len(messages), tail=tail, key=key, expected=claimed, record=saved):
                raise ValueError("RESEARCH_REVISION_CONFLICT")
        return inspect(session_id)

    def attach_goal_research_evidence(self, session_id, key, revision_id):
        from src.services.trading.research.evidence_verification import (
            ApprovedHistoricalSource, HistoricalEvidenceVerifier, review_research_readiness,
        )
        from src.services.trading.research.proposal import EvidenceReference, ResearchContent

        history, messages, tail, _, scope, key, record = self._goal_research_context(session_id, key)
        current = self.inspect_goal_research(session_id)["proposal"]
        if current is None or current.head.revision_id != revision_id:
            raise ValueError("RESEARCH_REVISION_CONFLICT")
        root = Config.DATA_DIR / "research"
        binding = os.getenv("RESEARCH_READINESS_BINDING", "")
        readiness = review_research_readiness(
            root=root, binding=binding, trading_scope=scope.trading_scope, now=datetime.now(timezone.utc),
        )
        evidence = readiness["evidence"]
        if evidence["outcome"] != "VERIFIED_FOR_DECLARED_SCOPE":
            return {"outcome": "EVIDENCE_PENDING", "reason": evidence["reason"]}
        pin = json.loads(binding)
        if pin.get("account_ref") != scope.account_ref:
            return {"outcome": "EVIDENCE_PENDING", "reason": "RESEARCH_SCOPE_MISMATCH"}
        reference = EvidenceReference(
            source_ref="MT5_AUTHENTICATED_LOCAL_TERMINAL", evidence_ref=pin["dataset_id"],
            kind="HISTORICAL_MARKET_DATA", stance="CONTEXT", status="PENDING",
            window_start=evidence["window"][0], window_end=evidence["window"][1],
        )
        content = ResearchContent.model_validate({**current.head.content.model_dump(), "evidence": (reference,)})
        updated = current.revise(
            scope=scope, parent_revision_id=revision_id, author="USER_AUTHORED", content=content,
            created_at=datetime.now(timezone.utc),
        )
        if updated is not current and not history.save_research_state(
            session_id, count=len(messages), tail=tail, key=key, expected=record,
            record={**record, "status": "SAVED", "proposal": updated.to_json(), "head_revision_id": updated.head.revision_id},
        ):
            raise ValueError("RESEARCH_REVISION_CONFLICT")
        owner = HistoricalEvidenceVerifier(scope, (
            ApprovedHistoricalSource(root / "mt5" / pin["dataset_id"], pin["manifest_sha256"], scope),
        ))
        proof = owner.inspect(updated, revision_id=updated.head.revision_id, reference=reference, now=datetime.now(timezone.utc))
        self._goal_research_context(session_id, key)
        if self.inspect_goal_research(session_id)["proposal"].head.revision_id != updated.head.revision_id:
            raise ValueError("RESEARCH_REVISION_CONFLICT")
        return {"outcome": proof.outcome, "reason": proof.reason, "claim_support": proof.claim_support,
                "revision_id": proof.revision_id, "execution_allowed": False}

    def inspect_research_readiness(self, session_id: str) -> dict:
        from src.services.trading.research.evidence_verification import review_research_readiness

        return review_research_readiness(
            root=Config.DATA_DIR / "research", binding=os.getenv("RESEARCH_READINESS_BINDING", ""),
            trading_scope=conversation_trading_scope(session_id), now=datetime.now(timezone.utc),
        )

    def inspect_research_result(self, session_id: str) -> dict:
        from src.services.trading.research.descriptive_computation import review_research_result

        return review_research_result(
            root=Config.DATA_DIR / "research", binding=os.getenv("RESEARCH_READINESS_BINDING", ""),
            result_binding=os.getenv("RESEARCH_RESULT_BINDING", ""),
            trading_scope=conversation_trading_scope(session_id),
        )

    def computational_specification_completion_fields(
        self, state: ResolvedSemanticState,
    ) -> tuple[dict[str, tuple[str, tuple[str, ...]]], list[str]]:
        if state.semantic.computational_specification is None:
            return {}, []
        plan = self.decision_context_builder.query_plan_assembler.assemble_resolved("", state)
        missing = plan.constraints[COMPUTATIONAL_SPEC_FIELD]["missing_information"]
        supported = computational_completion_choices(state, missing)
        formula = f"{COMPUTATIONAL_SPEC_FIELD}.formula"
        return {
            path: (_spec_field_label(path).capitalize(), choices)
            for path, choices in supported.items()
        }, [_spec_field_label(gap) for gap in missing if gap not in supported and not (
            gap == formula + "_or_steps" and formula in supported
        )]

    def complete_computational_specification(
        self, state: ResolvedSemanticState, path: str, answer: str,
    ) -> dict:
        """Validate an explicit answer and render a new advisory review, without provider or acquisition."""
        assembler = self.decision_context_builder.query_plan_assembler
        if state.semantic.computational_specification is None:
            raise ValueError("There is no specification to clarify.")
        before = assembler.assemble_resolved("", state).constraints[COMPUTATIONAL_SPEC_FIELD]
        choices = computational_completion_choices(state, before["missing_information"])
        if path not in choices:
            raise ValueError("This field is no longer missing or is not supported by typed clarification.")
        value = computational_completion_value(path, answer)
        if choices[path] and value not in choices[path]:
            raise ValueError("Select one of the supported values for this field.")
        updated = apply_semantic_completion(state, SemanticCompletionPatch((
            SemanticFieldUpdate(path, value, "USER_EXPLICIT"),
        )))
        plan = assembler.assemble_resolved("", updated)
        after = plan.constraints[COMPUTATIONAL_SPEC_FIELD]
        new_conflicts = set(after["conflicting_fields"]) - set(before["conflicting_fields"])
        if new_conflicts:
            labels = ", ".join(_spec_field_label(field) for field in sorted(new_conflicts))
            raise ValueError(f"The answer conflicts with recorded requirements: {labels}.")
        return {
            "role": "assistant",
            "intent": "COMPUTATIONAL_SPECIFICATION",
            "content": _computational_specification_message(plan),
            "resolved_semantic_state": plan.semantic_context,
            "answer_complete": "pass",
        }

    def _interpret_structured_semantics(self, user_query: str):
        interpreter = getattr(self, "structured_semantic_interpreter", None)
        if interpreter is None:
            interpreter = StructuredSemanticInterpreter()
            self.structured_semantic_interpreter = interpreter
        return interpreter.interpret(user_query)

    @classmethod
    def _requires_retrieval_rewrite(cls, context_requirements) -> bool:
        return any(
            need.capability in cls.RETRIEVAL_CAPABILITIES
            for need in getattr(context_requirements, "needs", [])
        )

    def query_financial_advisor(
        self,
        user_query: str,
        chat_history: List[Dict] = None,
        session_id: str = "",
        enable_self_correction: bool = False,
        enable_reranker: Optional[bool] = None,
        use_knowledge_v3: Optional[bool] = None,
        knowledge_v3_fallback_to_legacy: Optional[bool] = None,
        conversational_context: Optional[ConversationalIntentContext] = None,
        previous_structured_context: Optional[ResolvedSemanticState] = None,
    ) -> Tuple[Iterator[str], List[Dict], str, Optional[Dict]]:
        if chat_history is None:
            chat_history = []

        if (
            conversational_context
            and conversational_context.is_strategy_request
            and not ({"current_market", "concept"} & set(conversational_context.intent_families))
        ):
            query_plan = self.decision_context_builder.query_plan_assembler.assemble(
                original_query=user_query,
                conversational_context=conversational_context,
            )
            requirements = self.decision_context_builder.requirement_planner.plan(query_plan)
            execution_plan = self.decision_context_builder.execution_planner.plan(requirements)
            decision_context = self.decision_context_builder.build(
                original_query=user_query,
                query_plan=query_plan,
                context_requirements=requirements,
                context_execution_plan=execution_plan,
            )
            message = strategy_response_message(conversational_context)
            return self._static_stream(message), [], "FINANCIAL_RAG", {
                "is_bounded_response": True,
                "query_plan": query_plan.as_dict(),
                "decision_context": decision_context.as_dict(),
                "response_format": conversational_context.response_format,
                "provider_calls": 0,
            }

        semantic_interpretation = self._interpret_structured_semantics(user_query)
        semantic_provider_calls = semantic_interpretation.provider_calls
        structured_semantics_active = semantic_interpretation.is_valid
        retrieval_rewrite_calls = 0
        canonical_query_plan = None
        context_requirements = None
        context_execution_plan = None

        if structured_semantics_active:
            route_action, static_response = self.router_module.process_structured(
                semantic_interpretation.semantic.primary_intent,
                user_query,
            )
            if route_action != RouteAction.EARLY_EXIT or semantic_interpretation.semantic.has_computational_request:
                canonical_query_plan = self.decision_context_builder.query_plan_assembler.assemble(
                    original_query=user_query,
                    structured_semantics=semantic_interpretation.semantic,
                    previous_structured_context=previous_structured_context,
                )
                canonical_query_plan.constraints["trading_scope"] = conversation_trading_scope(
                    session_id
                )
                if canonical_query_plan.computational_specification is not None:
                    message = _computational_specification_message(canonical_query_plan)
                    return self._static_stream(message), [], "COMPUTATIONAL_SPECIFICATION", {
                        "is_bounded_response": True,
                        "query_plan": canonical_query_plan.as_dict(),
                        "semantic_provider_calls": semantic_provider_calls,
                        "provider_calls": semantic_provider_calls,
                        "retrieval_rewrite_calls": 0,
                    }
                brief = canonical_query_plan.constraints.get("research_brief")
                if brief is not None:
                    return self._static_stream(_research_brief_message(brief)), [], "RESEARCH_BRIEF", {
                        "is_bounded_response": True,
                        "query_plan": canonical_query_plan.as_dict(),
                        "research_brief": brief,
                        "semantic_provider_calls": semantic_provider_calls,
                        "provider_calls": semantic_provider_calls,
                        "retrieval_rewrite_calls": 0,
                    }
                context_requirements = self.decision_context_builder.requirement_planner.plan(canonical_query_plan)
                context_execution_plan = self.decision_context_builder.execution_planner.plan(context_requirements)
                if canonical_query_plan.primary_intent in {"position_state_read", "position_management"}:
                    executor = self._context_acquisition_executor(
                        use_knowledge_v3=Config.USE_KNOWLEDGE_V3 if use_knowledge_v3 is None else use_knowledge_v3,
                        fallback_to_legacy=(
                            Config.KNOWLEDGE_V3_FALLBACK_TO_LEGACY
                            if knowledge_v3_fallback_to_legacy is None
                            else knowledge_v3_fallback_to_legacy
                        ),
                        enable_reranker=enable_reranker,
                    )
                    acquisition_batch = executor.execute(
                        query_plan=canonical_query_plan,
                        requirements=context_requirements,
                        execution_plan=context_execution_plan,
                        registry=self.decision_context_builder.capability_registry,
                        request_id=f"position_read_{int(time.time() * 1000)}",
                    )
                    result = next(
                        (
                            item for item in acquisition_batch.results
                            if item.capability == "position_read"
                        ),
                        None,
                    )
                    from src.services.trading.position_read_model import (
                        PositionReadModel,
                        render_position_read_model,
                    )

                    model = result.data if result and isinstance(result.data, PositionReadModel) else None
                    _bind_selected_position_context(canonical_query_plan, model)
                    if canonical_query_plan.primary_intent == "position_management":
                        from src.services.trading.human_confirmed_management import (
                            HumanConfirmedManagementService,
                        )

                        outcome = HumanConfirmedManagementService(
                            position_read_service=executor.position_read_service,
                        ).create_from_query_plan(canonical_query_plan, model=model)
                        message = (
                            "Management proposal ready for explicit human review."
                            if outcome.proposal is not None
                            else "Management request blocked: " + ", ".join(outcome.blockers)
                        )
                        return self._static_stream(message), [], "FINANCIAL_RAG", {
                            "is_bounded_response": True,
                            "query_plan": canonical_query_plan.as_dict(),
                            "position_read_model": model.to_public_dict() if model else None,
                            "management_proposal": outcome.to_public_dict(),
                            "management_proposal_protected": outcome.proposal,
                            "semantic_provider_calls": semantic_provider_calls,
                            "provider_calls": semantic_provider_calls,
                            "retrieval_rewrite_calls": 0,
                        }
                    message = (
                        render_position_read_model(model)
                        if model is not None
                        else "Position state unavailable: POSITION_READ_UNAVAILABLE"
                    )
                    return self._static_stream(message), [], "FINANCIAL_RAG", {
                        "is_bounded_response": True,
                        "query_plan": canonical_query_plan.as_dict(),
                        "position_read_model": model.to_public_dict() if model else None,
                        "semantic_provider_calls": semantic_provider_calls,
                        "provider_calls": semantic_provider_calls,
                        "retrieval_rewrite_calls": 0,
                    }
                trading_request = project_conversational_trading_request(
                    canonical_query_plan,
                    conversation_id=session_id,
                )
                if trading_request is not None:
                    executor = self._context_acquisition_executor(
                        use_knowledge_v3=Config.USE_KNOWLEDGE_V3 if use_knowledge_v3 is None else use_knowledge_v3,
                        fallback_to_legacy=(
                            Config.KNOWLEDGE_V3_FALLBACK_TO_LEGACY
                            if knowledge_v3_fallback_to_legacy is None
                            else knowledge_v3_fallback_to_legacy
                        ),
                        enable_reranker=enable_reranker,
                    )
                    acquisition_batch = executor.execute(
                        query_plan=canonical_query_plan,
                        requirements=context_requirements,
                        execution_plan=context_execution_plan,
                        registry=self.decision_context_builder.capability_registry,
                        request_id=f"semantic_{int(time.time() * 1000)}",
                    )
                    decision_context = self.decision_context_builder.build(
                        original_query=user_query,
                        query_plan=canonical_query_plan,
                        context_requirements=context_requirements,
                        context_execution_plan=context_execution_plan,
                        acquisition_batch_result=acquisition_batch,
                        task_context_views=acquisition_batch.task_context_views,
                    )
                    message = (
                        "Structured trading semantics normalized.\n\n"
                        f"- Symbol: {trading_request.canonical_symbol or 'missing'}"
                        f" / {trading_request.broker_symbol or 'missing'}\n"
                        f"- Mode: {trading_request.requested_mode}\n"
                        "- Execution: NON_EXECUTABLE"
                        + (
                            f"\n- Required next information: {', '.join(trading_request.blockers)}"
                            if trading_request.blockers
                            else ""
                        )
                    )
                    return self._static_stream(message), [], "FINANCIAL_RAG", {
                        "is_bounded_response": True,
                        "query_plan": canonical_query_plan.as_dict(),
                        "decision_context": decision_context.as_dict(),
                        "trading_request": trading_request.to_public_dict(),
                        "semantic_provider_calls": semantic_provider_calls,
                        "provider_calls": semantic_provider_calls,
                        "retrieval_rewrite_calls": retrieval_rewrite_calls,
                    }
                if self._requires_retrieval_rewrite(context_requirements):
                    current_query = self.rewriter_module.process(user_query, chat_history)
                    retrieval_rewrite_calls = 1
                else:
                    current_query = user_query
        else:
            route_action, static_response = self.router_module.process(user_query, chat_history)

        if route_action == RouteAction.EARLY_EXIT:
            print("⚡ [Agent] EARLY_EXIT kích hoạt. Trả lời ngay lập tức.")
            if isinstance(static_response, str):
                stream = self._static_stream(static_response)
            else:
                stream = static_response
            return stream, [], "EARLY_EXIT", {
                "semantic_provider_calls": semantic_provider_calls,
                "retrieval_rewrite_calls": retrieval_rewrite_calls,
            }

        # =====================================================================
        # TẦNG 2: AGENTIC RAG CONTROLLER (ReAct Loop)
        # =====================================================================
        print("🤖 [Agent] Khởi động Agentic RAG Controller...")

        max_loops = 3 if enable_self_correction else 1
        current_loop = 0
        final_stream = None
        final_sources = []
        feedback_note = ""

        if canonical_query_plan is None:
            current_query = self.rewriter_module.process(user_query, chat_history)
            retrieval_rewrite_calls = 1

        # Lấy thời gian hiện tại một lần cho toàn bộ phiên
        vn_tz = timezone(timedelta(hours=7))
        weekdays = ["Thứ Hai", "Thứ Ba", "Thứ Tư", "Thứ Năm", "Thứ Sáu", "Thứ Bảy", "Chủ Nhật"]
        now = datetime.now(vn_tz)
        weekday_str = weekdays[now.weekday()]
        now_str = f"{weekday_str}, ngày {now.strftime('%d/%m/%Y %H:%M:%S')} (Giờ VN)"

        while current_loop < max_loops:
            current_loop += 1
            if not structured_semantics_active:
                query_plan_kwargs = {
                    "original_query": user_query,
                    "rewritten_query": current_query,
                }
                if conversational_context is not None:
                    query_plan_kwargs["conversational_context"] = conversational_context
                canonical_query_plan = self.decision_context_builder.query_plan_assembler.assemble(
                    **query_plan_kwargs
                )
                context_requirements = self.decision_context_builder.requirement_planner.plan(canonical_query_plan)
                context_execution_plan = self.decision_context_builder.execution_planner.plan(context_requirements)
            canonical_query_intent = QueryPlanAssembler.intent_from_plan(canonical_query_plan)
            print(f"\n🔄 [Agent Loop {current_loop}/{max_loops}] Truy vấn hiện tại: {current_query}")

            if Config.SEMANTIC_CONTEXT_EXECUTOR_ENABLED and Config.SEMANTIC_CONTEXT_EXECUTOR_AUTHORITATIVE:
                print("[Agent Action] Semantic Context Executor authoritative; legacy tool calls skipped for context acquisition.")
                combined_context = f"【THỜI GIAN HỆ THỐNG HIỆN TẠI】\nHôm nay là: {now_str}\n\n"
                executor = self._context_acquisition_executor(
                    use_knowledge_v3=Config.USE_KNOWLEDGE_V3 if use_knowledge_v3 is None else use_knowledge_v3,
                    fallback_to_legacy=(
                        Config.KNOWLEDGE_V3_FALLBACK_TO_LEGACY
                        if knowledge_v3_fallback_to_legacy is None
                        else knowledge_v3_fallback_to_legacy
                    ),
                    enable_reranker=enable_reranker,
                )
                acquisition_batch = executor.execute(
                    query_plan=canonical_query_plan,
                    requirements=context_requirements,
                    execution_plan=context_execution_plan,
                    registry=self.decision_context_builder.capability_registry,
                    request_id=f"rag_{current_loop}_{int(time.time() * 1000)}",
                )
                acquisition_context = executor.render_context(acquisition_batch)
                if acquisition_context:
                    combined_context += acquisition_context + "\n\n"
                current_sources = executor.knowledge_documents(acquisition_batch.results)

                decision_context = self.decision_context_builder.build(
                    original_query=user_query,
                    rewritten_query=current_query,
                    retrieval_results=current_sources,
                    query_intent=canonical_query_intent,
                    query_plan=canonical_query_plan,
                    context_requirements=context_requirements,
                    context_execution_plan=context_execution_plan,
                    acquisition_batch_result=acquisition_batch,
                    task_context_views=acquisition_batch.task_context_views,
                )
                orchestrator_output = self.orchestrator_contract_builder.build(
                    OrchestratorInput(
                        decision_context=decision_context,
                        user_intent=decision_context.query_intent,
                        permissions={"execution": False},
                        available_agents=[
                            "StaticKnowledgeAgent",
                            "MarketDataAgent",
                            "CalendarAgent",
                            "TechnicalAnalysisAgent",
                            "MarketContextAgent",
                            "StrategyAgent",
                            "RiskAgent",
                            "StrategyRiskConsistencyAgent",
                            "ExecutionGateAgent",
                        ],
                    )
                )
                evidence_bundles, answer_contracts, structured_prompt = self._build_evidence_artifacts(
                    query_plan=canonical_query_plan,
                    decision_context=decision_context,
                    acquisition_batch=acquisition_batch,
                    answer_type=orchestrator_output.answer_type,
                    user_query=user_query,
                    executor=executor,
                    requirements=context_requirements,
                    execution_plan=context_execution_plan,
                )
                response_gate = ResponseGate.evaluate(decision_context, orchestrator_output)
                
                runtime_artifacts = {
                    "evidence_bundles": decision_context.evidence_bundles,
                    "answer_contracts": decision_context.answer_contracts,
                    "evidence_sufficiency": decision_context.evidence_sufficiency,
                    "claim_validation": {},
                    "response_gate": response_gate.as_dict() if hasattr(response_gate, "as_dict") else vars(response_gate),
                    "is_bounded_response": False,
                    "agent_runtime": self._build_agent_runtime_artifacts(orchestrator_output, decision_context),
                    "semantic_provider_calls": semantic_provider_calls,
                    "retrieval_rewrite_calls": retrieval_rewrite_calls,
                    "query_plan": canonical_query_plan.as_dict(),
                    "context_capabilities_requested": [need.capability for need in context_requirements.needs],
                }
                structured_prompt = self._append_agent_handoff_to_prompt(
                    structured_prompt,
                    runtime_artifacts.get("agent_runtime") or {},
                )
                
                self._annotate_sources_with_evidence_status(current_sources, decision_context)
                
                if not response_gate.normal_synthesis_allowed:
                    runtime_artifacts["is_bounded_response"] = True
                    self._record_final_answer_artifact(
                        runtime_artifacts,
                        response_gate.message,
                        source="bounded",
                        repair_status="NOT_ATTEMPTED",
                    )
                    return self._static_stream(response_gate.message), current_sources, "FINANCIAL_RAG", runtime_artifacts

                if not combined_context.strip():
                    combined_context = "Không tìm thấy dữ liệu liên quan. Bạn phải trả lời dựa trên suy luận logic."
                short_term_history = chat_history[-10:] if chat_history else []
                if not enable_self_correction:
                    print("🚀 [Agent] Bỏ qua Reflection, trả thẳng kết quả stream ra UI.")
                    draft_answer = ""
                    for token in self._evidence_contract_stream(user_query, structured_prompt, short_term_history):
                        draft_answer += str(token or "")
                    final_answer, _, _, _ = self._validate_and_maybe_repair_answer(
                        draft_answer=draft_answer,
                        user_query=user_query,
                        structured_prompt=structured_prompt,
                        short_term_history=short_term_history,
                        evidence_bundles=evidence_bundles,
                        answer_contracts=answer_contracts,
                        runtime_artifacts=runtime_artifacts,
                    )
                    return self._static_stream(final_answer), current_sources, "FINANCIAL_RAG", runtime_artifacts

                print("🧠 [Agent Reasoning] Sinh câu trả lời ngầm để Evaluator kiểm duyệt (Chưa hiện ra UI)...")
                draft_answer = ""
                for token in self._evidence_contract_stream(user_query, structured_prompt, short_term_history):
                    draft_answer += token
                draft_answer, claim_validation, coverage_val, repair_status = self._validate_and_maybe_repair_answer(
                    draft_answer=draft_answer,
                    user_query=user_query,
                    structured_prompt=structured_prompt,
                    short_term_history=short_term_history,
                    evidence_bundles=evidence_bundles,
                    answer_contracts=answer_contracts,
                    runtime_artifacts=runtime_artifacts,
                )

                runtime_artifacts["claim_validation"] = claim_validation.as_dict()
                decision_context.claim_validation = claim_validation.as_dict()
                
                contract_evaluations = []
                for contract in answer_contracts:
                    contract_task_id = getattr(contract, "task_id", "") or "task"
                    task_topics = []
                    plan = getattr(contract, "synthesis_coverage_plan", None)
                    if plan:
                        task_topics = list(getattr(plan, "required_topics", []) or [])
                    task_coverage = None
                    if task_topics:
                        from src.services.evidence.answer_coverage import AnswerCoverageValidator
                        task_coverage = AnswerCoverageValidator.evaluate(draft_answer, task_topics)
                    c_eval = AnswerContractEvaluator.evaluate(
                        contract,
                        task_coverage or coverage_val,
                        claim_validation,
                        repair_status,
                        task_id=contract_task_id,
                    )
                    contract_evaluations.append(c_eval.as_dict())
                if contract_evaluations:
                    runtime_artifacts["contract_evaluation"] = contract_evaluations[0] # use primary contract
                    runtime_artifacts["contract_evaluations"] = contract_evaluations
                    aggregate_status = self._aggregate_contract_status(contract_evaluations)
                    task_status_text = ", ".join(
                        f"{item.get('task_id')}: {item.get('status')}"
                        for item in contract_evaluations
                    )
                    print(
                        "[MultiIntentContractAggregation] "
                        f"task_statuses={{{task_status_text}}} "
                        f"aggregate_status={aggregate_status}"
                    )

                is_passed, new_feedback = self.evaluator_module.process(draft_answer, structured_prompt)
                if claim_validation.status == "FAIL":
                    is_passed = False
                    new_feedback = ",".join(claim_validation.violations) or "claim_evidence_validation_failed"
                if is_passed:
                    final_stream = self._static_stream(draft_answer)
                    return final_stream, current_sources, "FINANCIAL_RAG", runtime_artifacts
                feedback_note = new_feedback
                if current_loop < max_loops:
                    current_query = self._agent_reflector(user_query, feedback_note, current_query)
                    continue
                warning = (
                    "⚠️ **CẢNH BÁO TỰ ĐỘNG:** Hệ thống không thể xác thực 100% "
                    "số liệu dưới đây do thiếu hụt tài liệu gốc. Vui lòng tham khảo có chọn lọc.\n\n"
                )
                final_stream = self._static_stream(warning + draft_answer)
                return final_stream, current_sources, "FINANCIAL_RAG", runtime_artifacts

            # ── BƯỚC 1: THOUGHT & ACTION (Tool Selection) ──
            tools_to_run = self._agent_tool_selector(current_query, now_str)
            tools_to_run = self._align_tools_to_query_plan(tools_to_run, canonical_query_plan)
            print(f"🛠️ [Agent Action] LLM tự quyết định gọi công cụ: {tools_to_run}")

            # ── BƯỚC 2: OBSERVATION (Tổng hợp Context từ Tools) ──
            combined_context = f"【THỜI GIAN HỆ THỐNG HIỆN TẠI】\nHôm nay là: {now_str}\n\n"
            current_sources = []
            live_price_output = None
            calendar_output = None
            candles_output = None

            # Trích xuất danh sách tên công cụ để kiểm tra logic
            tool_names = [t.get("tool") if isinstance(t, dict) else t for t in tools_to_run]

            if "Live_API" in tool_names:
                # Tìm tham số của Live_API
                live_args = next((t.get("args", {}) for t in tools_to_run if isinstance(t, dict) and t.get("tool") == "Live_API"), {})
                symbol = live_args.get("symbol", "XAUUSD")
                if not symbol or symbol.strip() == "":
                    symbol = "XAUUSD"

                timeframe = live_args.get("timeframe", "1m")
                limit_raw = live_args.get("limit", 100)
                limit = int(limit_raw) if str(limit_raw).isdigit() else 100
                target_date = live_args.get("target_date", None)
                indicators = live_args.get("indicators", [])

                print(f"📡 [Observation] Lấy dữ liệu Live API cho {symbol} ({timeframe}, {limit} nến, target_date={target_date}, indicators={indicators})...")
                live_price = self.live_service.get_live_price(symbol)
                live_cal = self.live_service.get_economic_calendar()

                # Bổ sung lấy nến quá khứ (OHLCV) và các chỉ báo
                candles = self.live_service.get_historical_candles(symbol=symbol, timeframe=timeframe, limit=limit, target_date=target_date, indicators=indicators)
                candles_str = json.dumps(candles) if candles else "Không có dữ liệu nến"

                live_price_output = live_price
                calendar_output = live_cal
                candles_output = candles
                combined_context += f"【DỮ LIỆU THỜI GIAN THỰC】\nGiá hiện tại:\n{live_price}\n\nLịch kinh tế tuần này:\n{live_cal}\n\nDữ liệu nến quá khứ ({timeframe}, {limit} nến):\n{candles_str}\n\n"

            if "Search_Chat_History" in tool_names:
                print("⏳ [Observation] Trích xuất Long-term Memory...")
                history_context = self.vector_service.search_chat_history(session_id, current_query)
                combined_context += f"【KÝ ỨC LỊCH SỬ DÀI HẠN】\n{history_context}\n\n"

            if "VectorDB_Search" in tool_names:
                print("📚 [Observation] Bới tìm VectorDB...")
                retrieval_filters = None
                use_v3_runtime = Config.USE_KNOWLEDGE_V3 if use_knowledge_v3 is None else use_knowledge_v3
                fallback_enabled = (
                    Config.KNOWLEDGE_V3_FALLBACK_TO_LEGACY
                    if knowledge_v3_fallback_to_legacy is None
                    else knowledge_v3_fallback_to_legacy
                )
                if use_v3_runtime and canonical_query_plan.child_plans:
                    print(
                        "[QueryDecomposer] "
                        f"status=multi_intent subqueries={len(canonical_query_plan.child_plans)} "
                        f"reason=canonical_query_plan"
                    )
                    multi_context_parts = []
                    multi_sources = []
                    for subquery_index, child_plan in enumerate(canonical_query_plan.child_plans, start=1):
                        child_query = child_plan.original_query
                        child_intent = QueryPlanAssembler.intent_from_plan(child_plan)
                        sub_filters = self.retrieval_adapter.infer_routing_filters(
                            child_query,
                            query_intent=child_intent,
                        )
                        print(
                            "[QueryDecomposer] "
                            f"subquery={subquery_index} "
                            f"intent={child_plan.primary_intent} "
                            f"query={child_query!r}"
                        )
                        raw_candidates = self.retrieval_adapter.retrieve(
                            child_query,
                            filters=sub_filters,
                            top_k=Config.RETRIEVAL_TOP_K,
                            use_v3=use_v3_runtime,
                            fallback_to_legacy=fallback_enabled,
                            query_intent=child_intent,
                        )
                        if not raw_candidates:
                            multi_context_parts.append(
                                f"[SUBQUESTION {subquery_index}] {child_query}\n"
                                "No relevant Knowledge V3 context was retrieved for this subquestion."
                            )
                            continue
                        db_context, best_docs = self.reranker_module.process(
                            child_query,
                            raw_candidates,
                            enabled=enable_reranker,
                            query_intent=child_intent,
                        )
                        multi_sources.extend(best_docs)
                        multi_context_parts.append(
                            f"[SUBQUESTION {subquery_index}] {child_query}\n{db_context}"
                        )

                    if multi_context_parts:
                        combined_context += "【DỮ LIỆU KHO TRI THỨC - MULTI INTENT】\n"
                        combined_context += "\n\n".join(multi_context_parts) + "\n\n"
                        current_sources = multi_sources
                else:
                    if use_v3_runtime:
                        retrieval_filters = self.retrieval_adapter.infer_routing_filters(
                            user_query,
                            query_intent=canonical_query_intent,
                        )
                    raw_candidates = self.retrieval_adapter.retrieve(
                        user_query,
                        filters=retrieval_filters,
                        top_k=Config.RETRIEVAL_TOP_K,
                        use_v3=use_v3_runtime,
                        fallback_to_legacy=fallback_enabled,
                        query_intent=canonical_query_intent,
                    )
                    if raw_candidates:
                        db_context, best_docs = self.reranker_module.process(
                            user_query,
                            raw_candidates,
                            enabled=enable_reranker,
                            query_intent=canonical_query_intent,
                        )
                        combined_context += f"【DỮ LIỆU KHO TRI THỨC】\n{db_context}\n\n"
                        current_sources = best_docs

            decision_context = self.decision_context_builder.build(
                original_query=user_query,
                rewritten_query=current_query,
                retrieval_results=current_sources,
                live_price_output=live_price_output,
                candles_output=candles_output,
                calendar_output=calendar_output,
                query_intent=canonical_query_intent,
                query_plan=canonical_query_plan,
            )
            orchestrator_output = self.orchestrator_contract_builder.build(
                OrchestratorInput(
                    decision_context=decision_context,
                    user_intent=decision_context.query_intent,
                    permissions={"execution": False},
                    available_agents=[
                        "StaticKnowledgeAgent",
                        "MarketDataAgent",
                        "CalendarAgent",
                        "TechnicalAnalysisAgent",
                        "MarketContextAgent",
                        "StrategyAgent",
                        "RiskAgent",
                        "StrategyRiskConsistencyAgent",
                        "ExecutionGateAgent",
                    ],
                )
            )
            response_gate = ResponseGate.evaluate(decision_context, orchestrator_output)
            if not response_gate.normal_synthesis_allowed:
                return self._static_stream(response_gate.message), current_sources, "FINANCIAL_RAG", {"is_bounded_response": True}

            if not combined_context.strip():
                combined_context = "Không tìm thấy dữ liệu liên quan. Bạn phải trả lời dựa trên suy luận logic."

            # Giới hạn Short-term memory (RAM) gửi cho LLM (chỉ nạp 10 tin nhắn)
            short_term_history = chat_history[-10:] if chat_history else []

            # ── BƯỚC 3: GENERATION ──
            if not enable_self_correction:
                print("🚀 [Agent] Bỏ qua Reflection, trả thẳng kết quả stream ra UI.")
                final_stream = self.llm_service.generate_multihop_stream(user_query, combined_context, short_term_history)
                return final_stream, current_sources, "FINANCIAL_RAG", {}

            print(f"🧠 [Agent Reasoning] Sinh câu trả lời ngầm để Evaluator kiểm duyệt (Chưa hiện ra UI)...")
            draft_answer = ""
            for token in self.llm_service.generate_multihop_stream(user_query, combined_context, short_term_history):
                draft_answer += token

            # ── BƯỚC 4: EVALUATION & REFLECTION ──
            is_passed, new_feedback = self.evaluator_module.process(draft_answer, combined_context)

            if is_passed:
                print("✅ [Agent Reflection] Evaluator phê duyệt. Bắt đầu đẩy kết quả ra Streamlit UI...")
                final_stream = self._static_stream(draft_answer)
                return final_stream, current_sources, "FINANCIAL_RAG", {}
            else:
                feedback_note = new_feedback
                print(f"⚠️ [Agent Reflection] Evaluator bắt lỗi Hallucination: {feedback_note}")

                if current_loop < max_loops:
                    print("💡 [Agent Reflection] Đang tự đọc Feedback và sửa sai, tạo Query mới...")
                    current_query = self._agent_reflector(user_query, feedback_note, current_query)
                else:
                    print("🚨 [Agent] Đã thử hết giới hạn vòng lặp mà vẫn ảo tưởng. Ép in cảnh báo.")
                    warning = (
                        "⚠️ **CẢNH BÁO TỰ ĐỘNG:** Hệ thống không thể xác thực 100% "
                        "số liệu dưới đây do thiếu hụt tài liệu gốc. Vui lòng tham khảo có chọn lọc.\n\n"
                    )
                    final_stream = self._static_stream(warning + draft_answer)
                    return final_stream, current_sources, "FINANCIAL_RAG", {}

    # =========================================================================
    # AGENTIC INTERNAL HELPERS
    # =========================================================================

    def _build_evidence_artifacts(
        self,
        query_plan,
        decision_context,
        acquisition_batch,
        answer_type: str,
        user_query: str,
        executor=None,
        requirements=None,
        execution_plan=None,
    ):
        self._ensure_evidence_components()
        task_views = list(getattr(acquisition_batch, "task_context_views", []) or [])
        if not task_views:
            task_views = [{"task_id": getattr(query_plan, "task_id", "") or "task_1", "subquery": user_query}]
        bundles = []
        contracts = []
        for view in task_views:
            task_id = view.task_id if hasattr(view, "task_id") else view.get("task_id", "")
            task_answer_type = self._task_answer_type(answer_type, view)
            task_query_plan = self._query_plan_for_task(query_plan, task_id)
            task_results = self._results_for_task(list(getattr(acquisition_batch, "results", []) or []), task_id)
            self._log_task_result_routing(view, list(getattr(acquisition_batch, "results", []) or []), task_results, task_id)
            bundle = self.evidence_selector.select(
                query_plan=task_query_plan,
                task_view=view,
                acquisition_results=task_results,
                answer_type=task_answer_type,
                task_id=task_id,
            )
            refinement_request = EvidenceRefinementPlanner.should_refine(bundle)
            if refinement_request:
                execution_status = "insufficient"
                if executor and requirements and execution_plan:
                    EvidenceRefinementPlanner.log_refinement(refinement_request, status="start")
                    
                    import copy
                    import time
                    from src.services.semantic.context_acquisition import RuntimeContextStore
                    
                    refined_query_plan = copy.deepcopy(task_query_plan)
                    if hasattr(refined_query_plan, "original_query"):
                        refined_query_plan.original_query = refinement_request.refined_query
                    if hasattr(refined_query_plan, "normalized_query"):
                        refined_query_plan.normalized_query = refinement_request.refined_query
                    refined_query_plan.refined_topics = refinement_request.topic_descriptions or refinement_request.missing_topics
                    refined_query_plan.refinement_missing_topics = refinement_request.missing_topics
                    refined_query_plan.previous_chunk_ids = refinement_request.previous_chunk_ids
                    refined_query_plan.previous_evidence_ids = refinement_request.previous_evidence_ids
                    refined_query_plan.is_refinement = True
                    refined_query_plan.candidate_pool_size = 30
                    
                    refined_requirements = self._requirements_for_task(requirements, task_id)
                    refined_plan, scope = self._refinement_plan_for_task(execution_plan, refined_requirements, task_id)
                    print(
                        "[TaskRefinementScope] "
                        f"task_id={task_id} "
                        f"allowed_capabilities={scope['allowed_capabilities']} "
                        f"scheduled_capabilities={scope['scheduled_capabilities']} "
                        f"reused_shared={scope['reused_shared']} "
                        f"rejected_sibling_capabilities={scope['rejected_sibling_capabilities']}"
                    )
                    
                    refined_store = RuntimeContextStore()
                    
                    refined_batch = executor.execute(
                        query_plan=refined_query_plan,
                        requirements=refined_requirements,
                        execution_plan=refined_plan,
                        registry=None,
                        runtime_store=refined_store,
                        request_id=f"refine_{bundle.task_id}_{int(time.time()*1000)}"
                    )
                    if refined_batch and getattr(refined_batch, "results", []):
                        base_results = self._results_for_task(list(getattr(acquisition_batch, "results", []) or []), task_id)
                        refined_results = self._results_for_task(list(getattr(refined_batch, "results", []) or []), task_id)
                        foreign_result_ids = [
                            self._result_id(result)
                            for result in list(getattr(refined_batch, "results", []) or [])
                            if result not in refined_results
                        ]
                        all_results = base_results + refined_results
                        refined_result_ids = [self._result_id(result) for result in refined_results]
                        refined_doc_count = 0
                        refined_doc_ids = []
                        for result in refined_results:
                            data = getattr(result, "data", None)
                            docs = data if isinstance(data, list) else [data]
                            for doc in docs:
                                if not isinstance(doc, dict):
                                    continue
                                metadata = doc.get("metadata", {}) if isinstance(doc.get("metadata"), dict) else {}
                                refined_doc_count += 1
                                refined_doc_ids.append(str(metadata.get("chunk_id") or metadata.get("parent_chunk_id") or doc.get("chunk_id") or "unknown"))
                        print(
                            "[TaskRefinementMerge] "
                            f"task_id={task_id} base_result_ids={[self._result_id(result) for result in base_results]} "
                            f"refined_result_ids={refined_result_ids} refined_docs={refined_doc_count} "
                            f"refined_doc_ids={refined_doc_ids[:12]} foreign_result_ids={foreign_result_ids} "
                            f"status={'PASS' if not foreign_result_ids else 'FAIL'}"
                        )
                        
                        before_coverage = bundle.coverage_result.coverage_ratio if bundle.coverage_result else 0.0
                        before_missing = list(bundle.coverage_result.missing_required_topics) if bundle.coverage_result else []
                        
                        bundle = self.evidence_selector.select(
                            query_plan=task_query_plan,
                            task_view=view,
                            acquisition_results=all_results,
                            answer_type=task_answer_type,
                            task_id=task_id,
                            phase="post_refinement"
                        )
                        
                        after_coverage = bundle.coverage_result.coverage_ratio if bundle.coverage_result else 0.0
                        
                        # Calculate Novelty
                        new_evidence_ids = [item.evidence_id for item in bundle.all_items]
                        previous_evidence_ids = refinement_request.previous_evidence_ids
                        novel_ids = [eid for eid in new_evidence_ids if eid not in previous_evidence_ids]
                        repeated_ids = [eid for eid in new_evidence_ids if eid in previous_evidence_ids]
                        novelty_ratio = len(novel_ids) / len(new_evidence_ids) if new_evidence_ids else 0.0
                        
                        print(
                            "[RefinementNovelty] "
                            f"task_id={task_id} new_items={len(novel_ids)} repeated_items={len(repeated_ids)} "
                            f"novelty_ratio={novelty_ratio:.2f} evidence_ids={new_evidence_ids[:12]}"
                        )
                        
                        if after_coverage > before_coverage:
                            execution_status = "COMPLETED_IMPROVED"
                        elif novel_ids:
                            execution_status = "COMPLETED_NO_IMPROVEMENT"
                        else:
                            execution_status = "COMPLETED_NO_IMPROVEMENT"
                            
                        if bundle.coverage_result and bundle.coverage_result.status in {"INSUFFICIENT", "BLOCKED"} and execution_status == "COMPLETED_NO_IMPROVEMENT":
                            execution_status = "COMPLETED_STILL_DEGRADED"
                            
                        print(
                            "[CoverageRefinementResult] "
                            f"task_id={task_id} execution_status={execution_status} before={before_coverage:.2f} after={after_coverage:.2f} coverage_improved={str(after_coverage > before_coverage).lower()}"
                        )
                        
                    EvidenceRefinementPlanner.log_refinement(refinement_request, status=execution_status)
                else:
                    EvidenceRefinementPlanner.log_refinement(refinement_request, status="not_attempted_no_executor_loop")
            contract = self.answer_contract_builder.build(
                bundle,
                context_sufficiency=str((decision_context.sufficiency or {}).get("status") or "UNKNOWN"),
            )
            bundles.append(bundle)
            contracts.append(contract)

        aggregate = self._aggregate_evidence_sufficiency(bundles)
        decision_context.evidence_bundles = [bundle.as_dict() for bundle in bundles]
        decision_context.answer_contracts = [contract.as_dict() for contract in contracts]
        decision_context.evidence_sufficiency = aggregate
        if aggregate.get("status") == "DEGRADED" and aggregate.get("confidence_ceiling") == "medium":
            decision_context.confidence_ceiling = "medium"
        for warning in aggregate.get("warnings", []):
            if warning not in decision_context.warnings:
                decision_context.warnings.append(warning)
        structured_prompt = self.evidence_prompt_assembler.assemble(
            bundles,
            contracts,
            user_query=user_query,
            context_sufficiency=str((decision_context.sufficiency or {}).get("status") or "UNKNOWN"),
        )
        return bundles, contracts, structured_prompt

    @staticmethod
    def _need_name(need) -> str:
        return f"{getattr(need, 'capability', '')}:{getattr(need, 'target', '') or 'default'}"

    @staticmethod
    def _result_id(result) -> str:
        if hasattr(result, "result_id"):
            return result.result_id()
        return f"{getattr(result, 'capability', '')}:{getattr(result, 'target', '') or 'default'}"

    @staticmethod
    def _view_result_ids(view, key: str) -> List[str]:
        view_dict = view.as_dict() if hasattr(view, "as_dict") else dict(view or {})
        ids = []
        for item in view_dict.get(key, []) or []:
            if not isinstance(item, dict):
                continue
            ids.append(str(item.get("result_id") or f"{item.get('capability', '')}:{item.get('target', '') or 'default'}"))
        return ids

    @staticmethod
    def _log_task_result_routing(view, all_results: List[Any], accepted_results: List[Any], task_id: str) -> None:
        required_ids = RAGOrchestrator._view_result_ids(view, "required_context_results")
        optional_ids = RAGOrchestrator._view_result_ids(view, "optional_context_results")
        accepted_ids = [RAGOrchestrator._result_id(result) for result in accepted_results or []]
        foreign_ids = [
            RAGOrchestrator._result_id(result)
            for result in all_results or []
            if RAGOrchestrator._result_id(result) not in set(accepted_ids)
        ]
        missing_ids = [
            result_id
            for result_id in required_ids + optional_ids
            if result_id not in set(accepted_ids)
        ]
        status = "PASS" if not missing_ids else "WARN"
        print(
            "[TaskResultRouting] "
            f"task_id={task_id} required_result_ids={required_ids} "
            f"optional_result_ids={optional_ids} accepted_result_ids={accepted_ids} "
            f"foreign_result_ids={foreign_ids} missing_result_ids={missing_ids} status={status}"
        )

    @staticmethod
    def _query_plan_for_task(query_plan, task_id: str):
        for child in getattr(query_plan, "child_plans", []) or []:
            if getattr(child, "task_id", "") == task_id:
                return child
        return query_plan

    @staticmethod
    def _results_for_task(results: List[Any], task_id: str) -> List[Any]:
        if not task_id:
            return list(results or [])
        scoped = []
        for result in results or []:
            task_ids = list(getattr(result, "requested_by_tasks", None) or getattr(result, "task_ids", None) or [])
            if task_id in task_ids:
                scoped.append(result)
        return scoped if scoped else ([] if task_id else list(results or []))

    @staticmethod
    def _requirements_for_task(requirements, task_id: str):
        if not requirements or not task_id:
            return requirements
        child_requirements = (getattr(requirements, "task_requirements", {}) or {}).get(task_id)
        if not child_requirements:
            if getattr(requirements, "task_id", "") == task_id:
                child_requirements = requirements
            else:
                return requirements
        from src.services.semantic.context_requirements import ContextRequirements

        needs = list(getattr(child_requirements, "needs", []) or [])
        return ContextRequirements(
            query_plan_id=getattr(child_requirements, "query_plan_id", getattr(requirements, "query_plan_id", "")),
            task_id=task_id,
            needs=needs,
            warnings=list(getattr(child_requirements, "warnings", []) or []),
            task_requirements={task_id: child_requirements},
            task_need_mapping={task_id: [RAGOrchestrator._need_name(need) for need in needs]},
        )

    @staticmethod
    def _refinement_plan_for_task(execution_plan, requirements, task_id: str):
        from src.services.semantic.context_execution import ContextExecutionPlan

        refinement_capabilities = {"static_knowledge", "official_report", "market_knowledge"}
        allowed_task_ids = {
            RAGOrchestrator._need_name(need)
            for need in (getattr(requirements, "needs", []) or [])
            if getattr(need, "capability", "") in refinement_capabilities
        }

        def belongs(task) -> bool:
            return task.task_id() in allowed_task_ids and task.capability in refinement_capabilities

        all_tasks = list(getattr(execution_plan, "parallel_tasks", []) or []) + list(getattr(execution_plan, "dependent_tasks", []) or [])
        parallel = [task for task in getattr(execution_plan, "parallel_tasks", []) or [] if belongs(task)]
        dependent = [task for task in getattr(execution_plan, "dependent_tasks", []) or [] if belongs(task)]
        deduplicated = [task for task in getattr(execution_plan, "deduplicated_tasks", []) or [] if belongs(task)]
        scheduled_ids = {task.task_id() for task in parallel + dependent + deduplicated}
        rejected = [
            task.task_id()
            for task in all_tasks
            if task.capability in refinement_capabilities and task.task_id() not in scheduled_ids
        ]
        unavailable = [
            item
            for item in getattr(execution_plan, "unavailable_capabilities", []) or []
            if item in allowed_task_ids
        ]
        scoped_plan = ContextExecutionPlan(
            parallel_tasks=parallel,
            dependent_tasks=dependent,
            unavailable_capabilities=unavailable,
            deduplicated_tasks=deduplicated,
        )
        scope = {
            "allowed_capabilities": sorted(allowed_task_ids),
            "scheduled_capabilities": sorted(task.task_id() for task in parallel + dependent),
            "reused_shared": [],
            "rejected_sibling_capabilities": sorted(dict.fromkeys(rejected)),
            "task_id": task_id,
        }
        return scoped_plan, scope

    def _ensure_evidence_components(self) -> None:
        if not hasattr(self, "evidence_selector"):
            self.evidence_selector = EvidenceSelector()
        if not hasattr(self, "answer_contract_builder"):
            self.answer_contract_builder = AnswerContractBuilder()
        if not hasattr(self, "evidence_prompt_assembler"):
            self.evidence_prompt_assembler = EvidencePromptAssembler()
        if not hasattr(self, "claim_evidence_validator"):
            self.claim_evidence_validator = ClaimEvidenceValidator()

    @staticmethod
    def _task_answer_type(default_answer_type: str, task_view) -> str:
        view_dict = task_view.as_dict() if hasattr(task_view, "as_dict") else dict(task_view or {})
        task_plan = view_dict.get("query_plan") or {}
        primary_intent = str(task_plan.get("primary_intent") or "")
        if primary_intent == "book_concept_explanation":
            return "static_explanation"
        if primary_intent == "macro_report_summary":
            return "report_summary"
        if primary_intent == "macro_market_impact":
            return "scenario_analysis"
        if primary_intent == "market_state_analysis":
            return "market_analysis"
        if primary_intent == "trade_opportunity_analysis":
            return "trade_plan_draft_without_position_size"
        return default_answer_type

    @staticmethod
    def _aggregate_evidence_sufficiency(bundles) -> Dict:
        statuses = []
        for bundle in bundles:
            status = bundle.sufficiency.status if bundle.sufficiency else "UNKNOWN"
            if bundle.coverage_result:
                if bundle.coverage_result.status in {"INSUFFICIENT", "BLOCKED"}:
                    status = bundle.coverage_result.status
                elif bundle.coverage_result.status == "DEGRADED" and status == "COMPLETE":
                    status = "DEGRADED"
            statuses.append(str(status).upper())
            
        missing = []
        warnings = []
        scores = []
        for bundle in bundles:
            if bundle.sufficiency:
                missing.extend([role for role in bundle.sufficiency.missing_roles if role not in missing])
                warnings.extend([warning for warning in bundle.sufficiency.warnings if warning not in warnings])
                scores.append(bundle.sufficiency.completeness_score)
            if bundle.coverage_result:
                warnings.extend([warning for warning in bundle.coverage_result.warnings if warning not in warnings])
                if hasattr(bundle.coverage_result, 'coverage_ratio'):
                    scores.append(bundle.coverage_result.coverage_ratio)
                    
        if any(status in {"INSUFFICIENT", "BLOCKED"} for status in statuses):
            status = "INSUFFICIENT"
            confidence = "low"
        elif any(status == "DEGRADED" for status in statuses):
            status = "DEGRADED"
            confidence = "medium"
        elif statuses:
            status = "COMPLETE"
            confidence = "high"
        else:
            status = "INSUFFICIENT"
            confidence = "low"
        return {
            "status": status,
            "completeness_score": min(scores) if scores else 0.0,
            "confidence_ceiling": confidence,
            "missing_roles": missing,
            "warnings": warnings,
            "task_statuses": {
                bundle.task_id: statuses[i]
                for i, bundle in enumerate(bundles)
            },
        }

    def _validate_and_maybe_repair_answer(
        self,
        draft_answer,
        user_query,
        structured_prompt,
        short_term_history,
        evidence_bundles,
        answer_contracts,
        runtime_artifacts=None,
    ):
        from src.services.evidence.answer_coverage import AnswerCoverageValidator
        from src.services.evidence.evidence_pipeline import TopicRepairDecision, AnswerContractEvaluator

        all_required_topics = []
        required_topics_by_task = {}
        topic_bindings_by_task = {}
        for contract in answer_contracts or []:
            contract_task_id = getattr(contract, "task_id", "") or "task"
            plan = getattr(contract, "synthesis_coverage_plan", None)
            contract_topics = []
            if plan:
                contract_topics = list(getattr(plan, "required_topics", []) or [])
                all_required_topics.extend(contract_topics)
            required_topics_by_task[contract_task_id] = list(dict.fromkeys(contract_topics))
            topic_bindings_by_task[contract_task_id] = {}
            for binding in getattr(contract, "topic_bindings", []) or []:
                topic_bindings_by_task[contract_task_id][binding.topic_role] = binding

        all_required_topics = list(dict.fromkeys(all_required_topics))
        coverage_val = AnswerCoverageValidator.evaluate(draft_answer, all_required_topics) if all_required_topics else None
        coverage_by_task = {
            task_id: AnswerCoverageValidator.evaluate(draft_answer, topics)
            for task_id, topics in required_topics_by_task.items()
            if topics
        }
        claim_validation = self.claim_evidence_validator.validate(draft_answer, evidence_bundles, answer_contracts)
        repair_status = "NOT_ATTEMPTED"
        final_answer = draft_answer

        if coverage_val and coverage_val.status == "WARN":
            repair_targets = []
            for contract_task_id, task_coverage in coverage_by_task.items():
                bindings = topic_bindings_by_task.get(contract_task_id, {})
                for topic, answer_status in self._coverage_topic_statuses(task_coverage).items():
                    if answer_status == "COVERED":
                        continue
                    binding = bindings.get(topic)
                    if not binding or not getattr(binding, "required", True):
                        continue
                    strength = self._topic_evidence_strength(getattr(binding, "topic_support_score", 0.0))
                    task_id = getattr(binding, "task_id", contract_task_id)
                    decision = TopicRepairDecision.evaluate(
                        task_id=task_id,
                        topic_role=topic,
                        answer_status=answer_status,
                        evidence_strength=strength,
                        repair_attempt_count=0,
                    )
                    print(
                        f"[TopicRepairDecision] task_id={task_id} topic={topic} "
                        f"answer_status={answer_status} evidence_strength={strength} "
                        f"repair_allowed={str(decision.repair_allowed).lower()} reason={decision.reason_code}"
                    )
                    if decision.repair_allowed:
                        repair_targets.append({"task_id": task_id, "topic": topic})

            topics_to_repair = list(dict.fromkeys([target["topic"] for target in repair_targets]))

            if topics_to_repair:
                print(f"[AnswerCoverageRepair] task_id=multi_intent attempt=1 topics={repair_targets} status=start")
                repair_prompt = self._build_answer_repair_prompt(
                    topics_to_repair=topics_to_repair,
                    coverage_val=coverage_val,
                )
                repaired_answer = ""
                for token in self._evidence_contract_stream(
                    user_query,
                    structured_prompt + "\n\n" + repair_prompt,
                    short_term_history,
                ):
                    repaired_answer += str(token or "")

                post_coverage_val = AnswerCoverageValidator.evaluate(repaired_answer, all_required_topics)
                post_claim_validation = self.claim_evidence_validator.validate(
                    repaired_answer,
                    evidence_bundles,
                    answer_contracts,
                )

                post_coverage_by_task = {
                    task_id: AnswerCoverageValidator.evaluate(repaired_answer, topics)
                    for task_id, topics in required_topics_by_task.items()
                    if topics
                }
                old_unresolved = sum(self._unresolved_topic_count(item) for item in coverage_by_task.values())
                new_unresolved = sum(self._unresolved_topic_count(item) for item in post_coverage_by_task.values())
                improved = (
                    new_unresolved < old_unresolved
                    or getattr(post_coverage_val, "coverage_ratio", 0.0) > getattr(coverage_val, "coverage_ratio", 0.0)
                )

                if post_claim_validation.status == "FAIL" and claim_validation.status != "FAIL":
                    repair_status = "ATTEMPTED_REGRESSED"
                    print(
                        f"[AnswerCoverageRepair] task_id=task attempt=1 status={repair_status} "
                        "reason=introduced_claim_violations"
                    )
                elif improved:
                    repair_status = "ATTEMPTED_IMPROVED"
                    final_answer = repaired_answer
                    coverage_val = post_coverage_val
                    coverage_by_task = post_coverage_by_task
                    claim_validation = post_claim_validation
                    print(f"[AnswerCoverageRepair] task_id=task attempt=1 status={repair_status}")
                else:
                    repair_status = "ATTEMPTED_NO_IMPROVEMENT"
                    print(f"[AnswerCoverageRepair] task_id=task attempt=1 status={repair_status}")

                if runtime_artifacts is not None:
                    runtime_artifacts["AnswerCoverageRepair"] = {
                        "attempt": 1,
                        "target_topics": repair_targets,
                        "status": repair_status,
                    }

        if runtime_artifacts is not None:
            runtime_artifacts["claim_validation"] = claim_validation.as_dict()
            if coverage_val is not None and hasattr(coverage_val, "as_dict"):
                runtime_artifacts["answer_coverage"] = coverage_val.as_dict()
            if coverage_by_task:
                runtime_artifacts["answer_coverage_by_task"] = {
                    task_id: coverage.as_dict() if hasattr(coverage, "as_dict") else coverage
                    for task_id, coverage in coverage_by_task.items()
                }
            contract_evaluations = []
            for contract in answer_contracts or []:
                contract_task_id = getattr(contract, "task_id", "") or "task"
                task_coverage = coverage_by_task.get(contract_task_id, coverage_val)
                c_eval = AnswerContractEvaluator.evaluate(
                    contract,
                    task_coverage,
                    claim_validation,
                    repair_status,
                    task_id=contract_task_id,
                )
                contract_evaluations.append(c_eval.as_dict())
            if contract_evaluations:
                runtime_artifacts["contract_evaluation"] = contract_evaluations[0]
                runtime_artifacts["contract_evaluations"] = contract_evaluations
                aggregate_status = self._aggregate_contract_status(contract_evaluations)
                task_status_text = ", ".join(
                    f"{item.get('task_id')}: {item.get('status')}"
                    for item in contract_evaluations
                )
                print(
                    "[MultiIntentContractAggregation] "
                    f"task_statuses={{{task_status_text}}} "
                    f"aggregate_status={aggregate_status}"
                )
            self._evaluate_agent_answer_compliance(final_answer, runtime_artifacts, answer_contracts)
            self._record_final_answer_artifact(
                runtime_artifacts,
                final_answer,
                source="repaired" if repair_status == "ATTEMPTED_IMPROVED" else "original",
                repair_status=repair_status,
            )

        return final_answer, claim_validation, coverage_val, repair_status

    @staticmethod
    def _coverage_topic_statuses(coverage_val) -> Dict[str, str]:
        if hasattr(coverage_val, "topic_statuses") and coverage_val.topic_statuses:
            return dict(coverage_val.topic_statuses)
        statuses = {}
        for topic in getattr(coverage_val, "missing_topics", []) or []:
            statuses[topic] = "MISSING"
        for topic in getattr(coverage_val, "partial_topics", []) or []:
            statuses[topic] = "PARTIAL"
        for topic in getattr(coverage_val, "uncertain_topics", []) or []:
            statuses[topic] = "UNCERTAIN"
        return statuses

    @staticmethod
    def _topic_evidence_strength(score: float) -> str:
        if score >= 0.65:
            return "STRONG"
        if score >= 0.45:
            return "ADEQUATE"
        if score > 0.1:
            return "WEAK"
        return "UNSUPPORTED"

    @staticmethod
    def _aggregate_contract_status(contract_evaluations: List[Dict[str, Any]]) -> str:
        statuses = [str(item.get("status") or "UNKNOWN").upper() for item in contract_evaluations or []]
        if any(status == "FAIL" for status in statuses):
            return "FAIL"
        if any(status == "WARN" for status in statuses):
            return "WARN"
        if statuses and all(status == "PASS" for status in statuses):
            return "PASS"
        return "UNKNOWN"

    @staticmethod
    def _unresolved_topic_count(coverage_val) -> int:
        if coverage_val is None:
            return 0
        statuses = RAGOrchestrator._coverage_topic_statuses(coverage_val)
        return sum(1 for item_status in statuses.values() if item_status in {"UNCERTAIN", "PARTIAL", "MISSING"})

    @staticmethod
    def _build_answer_repair_prompt(topics_to_repair: List[str], coverage_val) -> str:
        reasons = []
        topic_reasons = getattr(coverage_val, "topic_reasons", {}) or {}
        for topic in topics_to_repair:
            if topic in topic_reasons:
                reasons.append(f"- {topic}: {topic_reasons[topic]}")
        reason_block = "\n".join(reasons) if reasons else "- No additional diagnostic reason."
        return (
            "ANSWER COVERAGE REPAIR INSTRUCTION\n"
            f"Target topics only: {', '.join(topics_to_repair)}.\n"
            "Revise only what is necessary to clearly express these topics.\n"
            "Use only the structured evidence already provided in this prompt.\n"
            "Do not retrieve more context. Do not call tools. Do not add unsupported numeric data.\n"
            "Do not change source attribution. Preserve already-valid content.\n"
            "Validation diagnostics:\n"
            f"{reason_block}\n"
        )

    @staticmethod
    def _evaluate_agent_answer_compliance(final_answer: str, runtime_artifacts: dict | None, answer_contracts) -> None:
        if runtime_artifacts is None:
            return
        compliance_input = AgentAnswerComplianceInputBuilder.build(
            final_answer_text=final_answer,
            runtime_artifacts=runtime_artifacts,
            answer_contracts=answer_contracts,
        )
        result = AgentAnswerComplianceGate.evaluate(compliance_input)
        runtime_artifacts["agent_answer_compliance"] = result.as_dict()

    def _claim_validated_stream(self, stream, evidence_bundles, answer_contracts, runtime_artifacts=None):
        answer = ""
        for chunk in stream:
            answer += str(chunk or "")
            yield chunk
        answer_hash = self._answer_sha256(answer)
        print(f"[FinalValidation] sha256={answer_hash[:12]} chars={len(answer or '')}")
        claim_validation = self.claim_evidence_validator.validate(answer, evidence_bundles, answer_contracts)
        
        from src.services.evidence.answer_coverage import AnswerCoverageValidator
        from src.services.evidence.evidence_pipeline import AnswerContractEvaluator
        
        all_required_topics = []
        for contract in answer_contracts:
            plan = getattr(contract, "synthesis_coverage_plan", None)
            if plan:
                all_required_topics.extend(plan.required_topics)
                
        coverage_val = AnswerCoverageValidator.evaluate(answer, all_required_topics) if all_required_topics else None
        
        contract_evaluations = []
        for contract in answer_contracts:
            contract_task_id = getattr(contract, "task_id", "") or "task"
            task_topics = []
            plan = getattr(contract, "synthesis_coverage_plan", None)
            if plan:
                task_topics = list(getattr(plan, "required_topics", []) or [])
            task_coverage = AnswerCoverageValidator.evaluate(answer, task_topics) if task_topics else coverage_val
            c_eval = AnswerContractEvaluator.evaluate(
                contract,
                task_coverage,
                claim_validation,
                repair_status="NOT_ATTEMPTED",
                task_id=contract_task_id,
            )
            contract_evaluations.append(c_eval.as_dict())
            
        if runtime_artifacts is not None:
            runtime_artifacts["claim_validation"] = claim_validation.as_dict()
            if coverage_val is not None and hasattr(coverage_val, "as_dict"):
                runtime_artifacts["answer_coverage"] = coverage_val.as_dict()
            if contract_evaluations:
                runtime_artifacts["contract_evaluation"] = contract_evaluations[0]
                runtime_artifacts["contract_evaluations"] = contract_evaluations
                aggregate_status = self._aggregate_contract_status(contract_evaluations)
                task_status_text = ", ".join(
                    f"{item.get('task_id')}: {item.get('status')}"
                    for item in contract_evaluations
                )
                print(
                    "[MultiIntentContractAggregation] "
                    f"task_statuses={{{task_status_text}}} "
                    f"aggregate_status={aggregate_status}"
                )
            self._evaluate_agent_answer_compliance(answer, runtime_artifacts, answer_contracts)
            self._record_final_answer_artifact(
                runtime_artifacts,
                answer,
                source="streamed",
                repair_status="NOT_ATTEMPTED",
            )

    @staticmethod
    def _answer_sha256(answer: str) -> str:
        return hashlib.sha256(str(answer or "").encode("utf-8", errors="ignore")).hexdigest()

    def _record_final_answer_artifact(
        self,
        runtime_artifacts: dict | None,
        content: str,
        source: str,
        repair_status: str = "NOT_ATTEMPTED",
    ) -> None:
        if runtime_artifacts is None:
            return
        answer_hash = self._answer_sha256(content)
        runtime_artifacts["final_answer_artifact"] = {
            "content": str(content or ""),
            "source": source,
            "repair_status": repair_status,
            "chars": len(content or ""),
            "sha256": answer_hash,
        }
        print(
            "[FinalAnswerSelection] "
            f"source={source} chars={len(content or '')} "
            f"sha256={answer_hash[:12]}"
        )

    def _evidence_contract_stream(self, query: str, structured_prompt: str, history):
        if hasattr(self.llm_service, "generate_evidence_contract_stream"):
            return self.llm_service.generate_evidence_contract_stream(query, structured_prompt, history)
        return self.llm_service.generate_multihop_stream(query, structured_prompt, history)

    @staticmethod
    def _annotate_sources_with_evidence_status(sources: List[Dict], decision_context) -> None:
        evidence = decision_context.evidence_sufficiency or {}
        status = str(evidence.get("status") or "")
        
        for source in sources or []:
            if not isinstance(source, dict):
                continue
            metadata = source.setdefault("metadata", {})
            if status:
                metadata["evidence_sufficiency_status"] = status
                reason = ",".join(evidence.get("missing_roles", []) or evidence.get("warnings", []) or [])
                if reason:
                    metadata["evidence_reason"] = reason

    def _context_acquisition_executor(
        self,
        use_knowledge_v3: bool,
        fallback_to_legacy: bool,
        enable_reranker: Optional[bool],
    ) -> ContextAcquisitionExecutor:
        executor = getattr(self, "context_acquisition_executor", None)
        if executor is None:
            market_adapter = getattr(self, "market_adapter", None)
            if market_adapter is None and getattr(self, "live_service", None) is not None:
                market_adapter = ExistingMarketDataAdapter(self.live_service)
                self.market_adapter = market_adapter
            calendar_adapter = getattr(self, "calendar_adapter", None)
            if calendar_adapter is None and getattr(self, "live_service", None) is not None:
                calendar_adapter = ExistingEconomicCalendarAdapter(self.live_service)
                self.calendar_adapter = calendar_adapter
            technical_adapter = getattr(getattr(self, "decision_context_builder", None), "technical_adapter", None)
            executor = ContextAcquisitionExecutor(
                retrieval_adapter=getattr(self, "retrieval_adapter", None),
                reranker_module=getattr(self, "reranker_module", None),
                market_adapter=market_adapter,
                calendar_adapter=calendar_adapter,
                technical_adapter=technical_adapter,
                live_service=getattr(self, "live_service", None),
            )
            self.context_acquisition_executor = executor
        executor.retrieval_adapter = getattr(self, "retrieval_adapter", None)
        executor.reranker_module = getattr(self, "reranker_module", None)
        executor.live_service = getattr(self, "live_service", None)
        executor.use_v3 = use_knowledge_v3
        executor.knowledge_use_v3 = Config.SEMANTIC_CONTEXT_KNOWLEDGE_USE_V3
        executor.knowledge_fallback_to_legacy = Config.SEMANTIC_CONTEXT_KNOWLEDGE_FALLBACK_TO_LEGACY
        executor.fallback_to_legacy = fallback_to_legacy
        executor.enable_reranker = enable_reranker
        return executor

    def _build_agent_runtime_artifacts(self, orchestrator_output, decision_context) -> Dict[str, Any]:
        registry = getattr(self, "agent_runtime_registry", None) or AgentRuntimeRegistry()
        dispatcher = getattr(self, "agent_dispatcher", None) or AgentDispatcher(registry)
        plan = AgentExecutionPlanBuilder(registry).build(
            orchestrator_output,
            decision_context,
            request_id=getattr(decision_context, "request_id", "") or "agent_request",
        )
        runtime_context = AgentRuntimeContext(
            query_plan_ref=getattr(decision_context, "query_plan", None),
            decision_context_ref=decision_context,
            task_context_refs={
                str(item.get("task_id") or ""): item
                for item in (getattr(decision_context, "task_context_views", []) or [])
                if isinstance(item, dict)
            },
            acquisition_result_refs={
                str(item.get("result_id") or f"{item.get('capability', '')}:{item.get('target', '') or 'default'}"): item
                for item in (getattr(decision_context, "acquisition_results", []) or [])
                if isinstance(item, dict)
            },
            evidence_refs={
                str(item.get("task_id") or ""): item
                for item in (getattr(decision_context, "evidence_bundles", []) or [])
                if isinstance(item, dict)
            },
        )
        results = dispatcher.execute(plan, runtime_context) if plan.tasks else []
        aggregate = AgentResultAggregator.aggregate(plan, results)
        handoff = build_agent_handoff(plan, aggregate)
        return {
            "execution_plan": plan.as_dict(),
            "results": [result.as_dict() for result in results],
            "aggregated_result": aggregate.as_dict(),
            "handoff": handoff.as_dict(),
        }

    @staticmethod
    def _append_agent_handoff_to_prompt(structured_prompt: str, agent_runtime_artifacts: Dict[str, Any]) -> str:
        results = ((agent_runtime_artifacts or {}).get("handoff") or {}).get("agent_results") or []
        lines = []
        total_chars = 0
        for result in results:
            if result.get("agent_type") != "MarketContextAgent" or result.get("status") not in {"SUCCESS", "PARTIAL"}:
                continue
            raw_payload = result.get("structured_payload") or {}
            payload = compact_agent_payload("MarketContextAgent", raw_payload)
            assessment_ref = payload.get("assessment_ref", "")
            market_state = payload.get("market_state") or {}
            uncertainty = payload.get("uncertainty") or {}
            dominant = payload.get("dominant_factors") or []
            conflicts = payload.get("conflicting_signals") or []
            parent_task_id = result.get("parent_task_id") or result.get("task_id")
            block = (
                f"AGENT HANDOFF CONTEXT — task_id={parent_task_id} (analysis only; not evidence)\n"
                f"task_id: {parent_task_id}\n"
                f"assessment_ref: {assessment_ref}\n"
                f"symbol: {payload.get('symbol', '')}\n"
                f"as_of: {payload.get('as_of', '')}\n"
                f"market_state: {market_state}\n"
                f"dominant_factors: {dominant[:3]}\n"
                f"conflicting_signals: {conflicts[:3]}\n"
                f"confirmation_conditions: {payload.get('confirmation_conditions', {})}\n"
                f"uncertainty: confidence={uncertainty.get('confidence')} "
                f"missing_context={uncertainty.get('missing_context', [])} "
                f"limitations={uncertainty.get('limitations', [])}\n"
                f"source_refs: {result.get('source_refs', [])}\n"
                f"evidence_refs: {result.get('evidence_refs', [])}\n"
                "Boundary: analysis only. Factual claims still require evidence; no execution.\n"
                f"END AGENT HANDOFF CONTEXT — task_id={parent_task_id}\n"
            )
            total_chars += len(block)
            lines.append(block)
            print(
                "[PromptCompression] "
                f"task_id={parent_task_id} agent_type=MarketContextAgent "
                f"before_chars={len(json.dumps(raw_payload, ensure_ascii=False, default=str))} "
                f"after_chars={len(block)} "
                "included_sections=[market_state,dominant_factors,conflicting_signals,confirmation_conditions,uncertainty,refs]"
            )
            print(
                "[AgentPromptEnrichment] "
                f"task_id={parent_task_id} agent_type=MarketContextAgent "
                f"assessment_ref={assessment_ref} chars={len(block)} "
                "included_sections=[market_state,dominant_factors,conflicting_signals,confirmation_conditions,uncertainty]"
            )
        if not lines:
            return structured_prompt
        print(
            "[AgentPromptEnrichment] "
            f"market_context_assessment=true "
            f"assessment_ref={','.join(str((item.get('structured_payload') or {}).get('assessment_ref', '')) for item in results if item.get('agent_type') == 'MarketContextAgent' and item.get('status') in {'SUCCESS', 'PARTIAL'})} "
            f"chars={total_chars} "
            "included_sections=[market_state,dominant_factors,conflicting_signals,confirmation_conditions,uncertainty]"
        )
        strategy_chars = 0
        for result in results:
            if result.get("agent_type") != "StrategyAgent" or result.get("status") not in {"SUCCESS", "PARTIAL"}:
                continue
            raw_payload = result.get("structured_payload") or {}
            payload = compact_agent_payload("StrategyAgent", raw_payload)
            parent_task_id = result.get("parent_task_id") or result.get("task_id")
            confidence = payload.get("confidence") if isinstance(payload.get("confidence"), dict) else {}
            block = (
                f"AGENT HANDOFF CONTEXT — task_id={parent_task_id} — StrategyThesis (analysis only; not evidence)\n"
                f"task_id: {parent_task_id}\n"
                f"thesis_ref: {payload.get('thesis_ref', '')}\n"
                f"thesis_type: {payload.get('thesis_type', '')}\n"
                f"thesis_direction: {payload.get('thesis_direction', '')}\n"
                f"summary: {payload.get('thesis_summary', '')}\n"
                f"supporting_factors: {(payload.get('supporting_factors') or [])[:3]}\n"
                f"conflicting_factors: {(payload.get('conflicting_factors') or [])[:3]}\n"
                f"activation_conditions: {(payload.get('activation_conditions') or [])[:3]}\n"
                f"invalidation_conditions: {(payload.get('invalidation_conditions') or [])[:3]}\n"
                f"limitations: {payload.get('limitations', [])}\n"
                f"confidence: value={confidence.get('value')} ceiling={confidence.get('ceiling')}\n"
                f"evidence_refs: {result.get('evidence_refs', [])}\n"
                f"market_context_refs: {payload.get('market_context_refs', [])}\n"
                "Boundary: analysis only; evidence remains authoritative; no execution.\n"
                f"END AGENT HANDOFF CONTEXT — task_id={parent_task_id} — StrategyThesis\n"
            )
            strategy_chars += len(block)
            lines.append(block)
            print(
                "[PromptCompression] "
                f"task_id={parent_task_id} agent_type=StrategyAgent "
                f"before_chars={len(json.dumps(raw_payload, ensure_ascii=False, default=str))} "
                f"after_chars={len(block)} "
                "included_sections=[thesis_type,thesis_direction,supporting_factors,conflicting_factors,activation_conditions,invalidation_conditions,confidence,refs]"
            )
            print(
                "[StrategyPromptEnrichment] "
                f"task_id={parent_task_id} strategy_thesis=true "
                f"thesis_ref={payload.get('thesis_ref', '')} chars={len(block)} "
                "included_sections=[thesis_type,thesis_direction,supporting_factors,conflicting_factors,activation_conditions,invalidation_conditions,confidence]"
            )
        if strategy_chars:
            total_chars += strategy_chars
        risk_chars = 0
        for result in results:
            if result.get("agent_type") != "RiskAgent" or result.get("status") not in {"SUCCESS", "PARTIAL"}:
                continue
            raw_payload = result.get("structured_payload") or {}
            payload = compact_agent_payload("RiskAgent", raw_payload)
            parent_task_id = result.get("parent_task_id") or result.get("task_id")
            adjustment = payload.get("confidence_adjustment") if isinstance(payload.get("confidence_adjustment"), dict) else {}
            block = (
                f"AGENT HANDOFF CONTEXT — task_id={parent_task_id} — RiskAssessment (analysis only; not evidence)\n"
                f"task_id: {parent_task_id}\n"
                f"risk_ref: {payload.get('risk_ref', '')}\n"
                f"overall_risk_level: {payload.get('overall_risk_level', '')}\n"
                f"risk_posture: {payload.get('risk_posture', '')}\n"
                f"confidence_adjustment: {adjustment}\n"
                f"key_risks: {(payload.get('key_risks') or [])[:3]}\n"
                f"thesis_fragility: {payload.get('thesis_fragility', {})}\n"
                f"conflicting_factors: {(payload.get('conflicting_factors') or [])[:3]}\n"
                f"missing_or_weak_context: {payload.get('missing_or_weak_context', [])}\n"
                f"confirmation_requirements: {(payload.get('confirmation_requirements') or [])[:3]}\n"
                f"invalidation_risks: {(payload.get('invalidation_risks') or [])[:3]}\n"
                f"limitations: {payload.get('limitations', [])}\n"
                f"evidence_refs: {result.get('evidence_refs', [])}\n"
                f"market_context_refs: {payload.get('market_context_refs', [])}\n"
                f"strategy_thesis_refs: {payload.get('strategy_thesis_refs', [])}\n"
                "Boundary: analysis only; not evidence, sizing, or execution.\n"
                f"END AGENT HANDOFF CONTEXT — task_id={parent_task_id} — RiskAssessment\n"
            )
            risk_chars += len(block)
            lines.append(block)
            print(
                "[PromptCompression] "
                f"task_id={parent_task_id} agent_type=RiskAgent "
                f"before_chars={len(json.dumps(raw_payload, ensure_ascii=False, default=str))} "
                f"after_chars={len(block)} "
                "included_sections=[overall_risk_level,risk_posture,confidence_adjustment,key_risks,thesis_fragility,confirmation_requirements,invalidation_risks,refs]"
            )
            print(
                "[RiskPromptEnrichment] "
                f"task_id={parent_task_id} risk_assessment=true "
                f"risk_ref={payload.get('risk_ref', '')} chars={len(block)} "
                "included_sections=[overall_risk_level,risk_posture,confidence_adjustment,key_risks,thesis_fragility,confirmation_requirements,invalidation_risks]"
            )
        if risk_chars:
            total_chars += risk_chars
        consistency_chars = 0
        for result in results:
            if result.get("agent_type") != "StrategyRiskConsistencyAgent" or result.get("status") not in {"SUCCESS", "PARTIAL"}:
                continue
            raw_payload = result.get("structured_payload") or {}
            payload = compact_agent_payload("StrategyRiskConsistencyAgent", raw_payload)
            parent_task_id = result.get("parent_task_id") or result.get("task_id")
            confidence = payload.get("confidence_reconciliation") if isinstance(payload.get("confidence_reconciliation"), dict) else {}
            block = (
                f"AGENT HANDOFF CONTEXT — task_id={parent_task_id} — StrategyRiskConsistency (analysis only; not evidence)\n"
                f"task_id: {parent_task_id}\n"
                f"consistency_ref: {payload.get('consistency_ref', '')}\n"
                f"consistency_status: {payload.get('consistency_status', '')}\n"
                f"final_presentation_mode: {payload.get('final_presentation_mode', '')}\n"
                f"thesis_strength_after_risk: {payload.get('thesis_strength_after_risk', '')}\n"
                f"confidence_reconciliation: {confidence}\n"
                f"agreement_points: {(payload.get('agreement_points') or [])[:3]}\n"
                f"contradiction_points: {(payload.get('contradiction_points') or [])[:3]}\n"
                f"required_final_answer_emphasis: {payload.get('required_final_answer_emphasis', [])}\n"
                f"prohibited_final_answer_patterns: {payload.get('prohibited_final_answer_patterns', [])}\n"
                f"final_synthesis_guidance: {payload.get('final_synthesis_guidance', '')}\n"
                f"limitations: {payload.get('limitations', [])}\n"
                f"evidence_refs: {result.get('evidence_refs', [])}\n"
                f"market_context_refs: {payload.get('market_context_refs', [])}\n"
                f"strategy_thesis_refs: {payload.get('strategy_thesis_refs', [])}\n"
                f"risk_assessment_refs: {payload.get('risk_assessment_refs', [])}\n"
                "Boundary: analysis only; not evidence, sizing, or execution.\n"
                f"END AGENT HANDOFF CONTEXT — task_id={parent_task_id} — StrategyRiskConsistency\n"
            )
            consistency_chars += len(block)
            lines.append(block)
            print(
                "[PromptCompression] "
                f"task_id={parent_task_id} agent_type=StrategyRiskConsistencyAgent "
                f"before_chars={len(json.dumps(raw_payload, ensure_ascii=False, default=str))} "
                f"after_chars={len(block)} "
                "included_sections=[consistency_status,final_presentation_mode,thesis_strength_after_risk,confidence_reconciliation,agreement_points,contradiction_points,required_final_answer_emphasis,refs]"
            )
            print(
                "[ConsistencyPromptEnrichment] "
                f"task_id={parent_task_id} consistency_assessment=true "
                f"consistency_ref={payload.get('consistency_ref', '')} chars={len(block)} "
                "included_sections=[consistency_status,final_presentation_mode,thesis_strength_after_risk,confidence_reconciliation,agreement_points,contradiction_points,required_final_answer_emphasis]"
            )
        if consistency_chars:
            total_chars += consistency_chars
        return f"{structured_prompt}\n\n" + "\n".join(lines)

    def _align_tools_to_query_plan(self, tools_to_run: List[Dict], query_plan) -> List[Dict]:
        tools = [dict(tool) for tool in (tools_to_run or []) if isinstance(tool, dict)]
        plans = list(getattr(query_plan, "child_plans", []) or []) or [query_plan]
        intents = {getattr(plan, "primary_intent", "unknown") for plan in plans if plan is not None}
        symbols = [
            symbol
            for plan in plans
            for symbol in getattr(getattr(plan, "entities", None), "symbols", [])
        ]

        def has_tool(name: str) -> bool:
            return any(tool.get("tool") == name for tool in tools)

        needs_static = bool(intents & {
            "book_concept_explanation",
            "macro_report_summary",
            "macro_market_impact",
            "market_state_analysis",
            "multi_intent",
        })
        needs_live = bool(intents & {
            "macro_market_impact",
            "market_state_analysis",
            "trade_opportunity_analysis",
            "position_sizing",
        })

        if needs_static and not has_tool("VectorDB_Search"):
            tools.append({"tool": "VectorDB_Search", "args": {}})
        if needs_live and not has_tool("Live_API"):
            tools.append({
                "tool": "Live_API",
                "args": {
                    "symbol": symbols[0] if symbols else "XAUUSD",
                    "timeframe": "1h",
                    "limit": 100,
                },
            })
        return tools

    def _agent_tool_selector(self, query: str, current_time_str: str) -> List[Dict]:
        """Sử dụng LLM để tự quyết định công cụ cần gọi dựa trên câu hỏi."""
        prompt = f"""Bạn là một AI Controller. Bạn có 3 công cụ trong tay:
1. "VectorDB_Search": Dùng khi câu hỏi cần tìm lý thuyết (SMC, FVG), phân tích vĩ mô tĩnh trong quá khứ, báo cáo cũ.
2. "Live_API": Dùng khi câu hỏi cần lấy BẤT KỲ DỮ LIỆU GIÁ, NẾN NÀO hoặc yêu cầu PHÂN TÍCH XU HƯỚNG THỰC TẾ, CÁC CHỈ BÁO KỸ THUẬT (bao gồm: giá hiện tại, giá hôm qua, biểu đồ nến, trung bình động EMA, SMA, chỉ báo RSI, MACD...). Hỗ trợ truyền tham số: symbol (mặc định luôn là "XAUUSD" nếu người dùng không nhắc tên mã), timeframe (ví dụ: 1m, 5m, 15m, 1h, 4h, 1d), limit (số lượng nến), target_date (mốc thời gian cụ thể cần tra cứu, định dạng YYYY-MM-DD HH:MM:SS, nếu có), indicators (mảng cấu hình chỉ báo nếu người dùng yêu cầu, ví dụ: [{{"name": "ema", "period": 50}}, {{"name": "rsi", "period": 14}}]). LƯU Ý: Nếu người dùng hỏi giá tại một THỜI ĐIỂM CỤ THỂ mà KHÔNG nói rõ khung thời gian, BẮT BUỘC gán timeframe là "1m".
3. "Search_Chat_History": Dùng khi người dùng chủ động hỏi vặn, nhắc lại hoặc hồi tưởng về một chi tiết cụ thể nằm trong cuộc trò chuyện ở quá khứ. TUYỆT ĐỐI KHÔNG GỌI công cụ này nếu câu hỏi không mang tính chất lục lọi quá khứ.

THÔNG TIN BỐI CẢNH QUAN TRỌNG:
Thời gian hiện tại của hệ thống: {current_time_str}
Hãy dùng thời gian này để tính toán nếu người dùng hỏi những câu như "10 phút trước", "hôm qua", "vào ngày 12/06/2026 01:30" để truyền target_date, limit và timeframe cho phù hợp.

Nhiệm vụ: CÂU HỎI dưới đây cần gọi công cụ nào? Bạn có thể gọi 1 công cụ hoặc kết hợp nhiều công cụ cùng lúc. Trả về mảng rỗng [] nếu câu hỏi chỉ là chào hỏi xã giao hoặc không cần gọi công cụ.
Output BẮT BUỘC phải là mảng JSON hợp lệ chứa các object. Mỗi object gồm trường "tool" (tên công cụ) và "args" (các tham số cần thiết, nếu không cần tham số thì để trống). Không xuất thêm bất cứ text nào khác.
Ví dụ:
[
  {{"tool": "Live_API", "args": {{"symbol": "XAUUSD", "timeframe": "1m", "limit": 10, "target_date": "2026-06-12 01:30:00"}}}},
  {{"tool": "VectorDB_Search", "args": {{}}}}
]
hoặc []

CÂU HỎI: {query}"""
        try:
            from src.core.llm_client import LLMClient
            openrouter_client = LLMClient(provider_override="groq")
            resp = openrouter_client.chat([{"role": "user", "content": prompt}], stream=False, temperature=0.0)
            clean_resp = resp["message"]["content"].replace("```json", "").replace("```", "").strip()
            tools = json.loads(clean_resp)
            if isinstance(tools, list):
                return tools
        except Exception as e:
            print(f"⚠️ [Agent Tool Selector] Lỗi parse JSON: {e} -> Fallback dùng VectorDB_Search.")
        return [{"tool": "VectorDB_Search", "args": {}}]

    def _agent_reflector(self, original_query: str, feedback: str, previous_query: str) -> str:
        """LLM đọc Feedback từ Evaluator và tự sinh Query mới để tìm bù thông tin."""
        prompt = f"""Hệ thống vừa bị từ chối kết quả với LÝ DO: {feedback}
CÂU HỎI GỐC CỦA NGƯỜI DÙNG: {original_query}
CÂU TRUY VẤN LẦN TRƯỚC BẠN DÙNG: {previous_query}

Nhiệm vụ: Hãy đọc LÝ DO bị từ chối, và viết ra MỘT câu truy vấn TỪ KHÓA MỚI để tìm đúng đoạn kiến thức còn thiếu đó.
CHỈ output câu truy vấn mới, tuyệt đối không giải thích."""
        try:
            from src.core.llm_client import LLMClient
            openrouter_client = LLMClient(provider_override="groq")
            new_q = openrouter_client.chat([{"role": "user", "content": prompt}], stream=False, temperature=0.3)
            return new_q["message"]["content"].strip('"').strip()
        except Exception:
            return f"{previous_query} {feedback}"

    @staticmethod
    def _static_stream(text: str) -> Iterator[str]:
        """Giả lập streaming cho câu trả lời đã tạo sẵn, giúp giao diện UI mượt mà."""
        words = text.split(" ")
        for i, word in enumerate(words):
            yield word + (" " if i < len(words) - 1 else "")

    def _self_correction_pipeline(
        self,
        query: str,
        context: str,
        history: List[Dict],
        sources: List[Dict],
    ) -> Iterator[str]:
        """
        Stream trực tiếp lên UI (Non-blocking), đồng thời thu thập text.
        Sau khi luồng chính kết thúc mới chạy kiểm tra ngầm và đính chính.
        """
        print("⚡ [Pipeline] Đang stream kết quả trực tiếp...")
        full_answer = ""
        for token in self.llm_service.generate_multihop_stream(query, context, history):
            full_answer += token
            yield token

        print("🔍 [SelfCorrect] Chạy kiểm tra ngầm (Background Task)...")
        correction_note = self.llm_service.self_correct(full_answer, context)

        if correction_note and "[OK]" not in correction_note:
            print("⚠️ [SelfCorrect] Phát hiện sai sót, đang thêm đính chính...")
            yield correction_note

    def _find_cache_match(self, query: str) -> Optional[Dict]:
        """
        Tìm kiếm Cache dựa trên cơ sở So khớp mờ (Fuzzy Keyword Match).
        Tránh Cache Miss cứng nhắc do sai khác một vài từ không quan trọng.
        """
        current_time = time.time()

        # Lọc từ khóa: bỏ dấu câu và stop words cơ bản
        def get_keywords(text: str) -> set:
            import re
            clean_text = re.sub(r'[^\w\s]', '', text.lower())
            words = clean_text.split()
            stop_words = {"của", "và", "như", "thế", "nào", "đến", "các", "có", "là", "gì", "cho", "việc", "thì", "sao", "đi", "về", "đâu"}
            return set(w for w in words if w not in stop_words and len(w) > 1)

        q_words = get_keywords(query)
        if not q_words:
            return None

        for cached_q, data in list(self._context_cache.items()):
            if current_time - data["timestamp"] > self._CACHE_TTL:
                del self._context_cache[cached_q]
                continue

            c_words = get_keywords(cached_q)
            if not c_words:
                continue

            # Tính tỷ lệ Overlap (trùng khớp)
            intersection = q_words.intersection(c_words)
            overlap_ratio = len(intersection) / max(len(q_words), len(c_words))

            if overlap_ratio >= 0.75:  # Trùng > 75% từ khóa
                return data

        return None

if __name__ == "__main__":
    print("=== KIỂM THỬ TÍCH HỢP TOÀN PIPELINE ===")
    orch = RAGOrchestrator()

    test_cases = [
        ("Xin chào!",                    "GREETING"),
        ("jdjdjdjddđ",                   "TRASH"),
        ("cách nấu phở",                 "TRASH"),
        ("Lạm phát ảnh hưởng gì đến XAUUSD?", "FINANCIAL_RAG"),
    ]

    for query, expected in test_cases:
        stream, sources, intent, artifacts = orch.query_financial_advisor(query)
        tokens = list(stream)
        answer_preview = "".join(tokens)[:100]
        status = "✅" if intent == expected else "⚠️"
        print(f"\n{status} [{intent}] '{query}'")
        print(f"   Preview: {answer_preview}...")
