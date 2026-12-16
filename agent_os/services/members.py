"""Members: the server-side source of an Actor. Shared by the web layer and every service."""

from __future__ import annotations

from collections.abc import Iterable

from sqlalchemy import Connection, select

from agent_os.db import schema as t
from agent_os.db.database import Database
from agent_os.domain.models import Actor, Role
from agent_os.ports import Clock


def person_key(person: str) -> str:
    return person.strip().lower()


def load_actor(conn: Connection, org_id: str, person: str) -> Actor | None:
    """The active member as an Actor, or None. Roles come only from the members table."""
    row = conn.execute(
        select(t.members).where(t.members.c.org_id == org_id, t.members.c.person == person_key(person))
    ).mappings().first()
    if row is None or not row["active"]:
        return None
    return Actor(
        org_id=org_id,
        person=row["person"],
        roles=frozenset(Role(r) for r in row["roles"]),
        teams=frozenset(row["teams"]),
    )


def upsert_member(
    db: Database, clock: Clock, org_id: str, person: str, roles: Iterable[Role | str], teams: Iterable[str],
    display_name: str = "", active: bool = True,
) -> None:
    """Direct write used by seeding and by ControlPlane.assign_roles (which authorises and audits first)."""
    values = {
        "org_id": org_id, "person": person_key(person), "display_name": display_name,
        "roles": sorted(str(Role(r)) for r in roles), "teams": sorted(teams), "active": active,
        "updated_at": clock.now(),
    }
    with db.tx() as conn:
        exists = conn.execute(
            select(t.members.c.person).where(t.members.c.org_id == org_id, t.members.c.person == values["person"])
        ).first()
        if exists:
            conn.execute(t.members.update().where(
                t.members.c.org_id == org_id, t.members.c.person == values["person"]).values(**values))
        else:
            conn.execute(t.members.insert().values(**values))
