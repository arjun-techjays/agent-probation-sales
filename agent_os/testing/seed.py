"""Synthetic organisations and members shared by every test suite and the local demo. All identities are fixtures
on reserved `.test` domains; none is a real person."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import select

from agent_os.db import schema as t
from agent_os.db.database import Database
from agent_os.domain.models import Role
from agent_os.ports import Clock
from agent_os.services.members import upsert_member

ORG = "acme"
OTHER_ORG = "globex"


@dataclass(frozen=True)
class People:
    author: str = "jo@acme.test"  # process owner: engineering, finance, support
    reviewer: str = "sam@acme.test"  # reviewer
    reviewer2: str = "rae@acme.test"  # second, independent reviewer
    admin: str = "pat@acme.test"  # IT administrator
    operator: str = "oli@acme.test"  # operator for engineering
    auditor: str = "avi@acme.test"  # usage analyst / auditor
    engineer: str = "engineer@acme.test"  # requester, engineering; run-as for the Engineering Researcher
    ap_clerk: str = "ap@acme.test"  # requester, finance; run-as for the finance inbox agent (a MailSim mailbox)
    support_lead: str = "support@acme.test"  # requester, support; run-as for the support escalation agent
    outsider: str = "mallory@globex.test"  # IT administrator of another tenant


PEOPLE = People()

MEMBERS: tuple[tuple[str, str, tuple[Role, ...], tuple[str, ...], str], ...] = (
    (ORG, PEOPLE.author, (Role.PROCESS_OWNER, Role.REQUESTER), ("engineering", "finance", "support"), "Jo (process owner)"),
    (ORG, PEOPLE.reviewer, (Role.REVIEWER,), ("*",), "Sam (reviewer)"),
    (ORG, PEOPLE.reviewer2, (Role.REVIEWER,), ("*",), "Rae (reviewer)"),
    (ORG, PEOPLE.admin, (Role.IT_ADMIN,), ("*",), "Pat (IT admin)"),
    (ORG, PEOPLE.operator, (Role.OPERATOR,), ("engineering",), "Oli (operator)"),
    (ORG, PEOPLE.auditor, (Role.AUDITOR,), ("*",), "Avi (auditor)"),
    (ORG, PEOPLE.engineer, (Role.REQUESTER,), ("engineering",), "Eng (engineer)"),
    (ORG, PEOPLE.ap_clerk, (Role.REQUESTER,), ("finance",), "AP clerk"),
    (ORG, PEOPLE.support_lead, (Role.REQUESTER,), ("support",), "Support lead"),
    (OTHER_ORG, PEOPLE.outsider, (Role.IT_ADMIN,), ("*",), "Mallory (other tenant)"),
)


def seed(db: Database, clock: Clock, org_cap_usd: float = 50.0) -> People:
    """Idempotent: create both organisations and their members."""
    with db.tx() as conn:
        for org, name in ((ORG, "Acme (synthetic)"), (OTHER_ORG, "Globex (synthetic)")):
            if conn.execute(select(t.org_settings.c.org_id).where(t.org_settings.c.org_id == org)).first() is None:
                conn.execute(t.org_settings.insert().values(org_id=org, name=name, daily_usd_cap=org_cap_usd))
    for org, person, roles, teams, display in MEMBERS:
        upsert_member(db, clock, org, person, roles, teams, display)
    return PEOPLE
