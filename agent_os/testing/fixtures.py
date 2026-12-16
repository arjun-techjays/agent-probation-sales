"""Loaders for the repository's synthetic fixtures."""

from __future__ import annotations

from pathlib import Path

import yaml

from agent_os.domain.models import ProcedureContent

ROOT = Path(__file__).resolve().parents[3]
FIXTURES = ROOT / "fixtures"
ROLES = ("engineering_research", "finance_inbox_triage", "support_escalation")


def load_procedure(name: str) -> ProcedureContent:
    """A procedure fixture by role name (fixtures/procedures/<name>.yaml)."""
    data = yaml.safe_load((FIXTURES / "procedures" / f"{name}.yaml").read_text())
    return ProcedureContent.from_json(data)
