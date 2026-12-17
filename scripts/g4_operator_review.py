"""Loopback operator entry point for a staged Goal-Driven replay review."""

from pathlib import Path
import sys
from types import SimpleNamespace

import streamlit as st

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.config import Config
from src.orchestrator import RAGOrchestrator
from src.services.history_service import HistoryService
from src.services.semantic.query_plan import QueryPlanAssembler
from src.ui.tab_chatbot import _render_goal_research


st.set_page_config(page_title="G4 operator review", layout="wide")
if len(sys.argv) != 2:
    st.stop()
session = sys.argv[1]
Config.TRADING_REASONING_LLM_ENABLED = False
subject = RAGOrchestrator.__new__(RAGOrchestrator)
subject.decision_context_builder = SimpleNamespace(query_plan_assembler=QueryPlanAssembler())
# This surface can read existing research files, but cannot acquire broker history.
subject.research_history_client = SimpleNamespace(account_context=lambda: {"status": "UNAVAILABLE"})
snapshot = HistoryService().load_research_snapshot(session)
if not snapshot.get("messages") or not subject.inspect_goal_research(session).get("pilot_review"):
    st.error("No staged G4 review in this conversation.")
    st.stop()
st.session_state.current_session_id = session
st.session_state.messages = snapshot["messages"]
_render_goal_research(subject)
