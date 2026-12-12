"""Read-only sharing facts for library classification."""

import logging
from collections import defaultdict

from sqlalchemy import String, cast
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import ColumnElement

from app.models.kind import Kind
from app.models.resource_member import (
    APPROVED_MEMBER_STATUS_VALUES,
    KNOWLEDGE_BASE_RESOURCE_TYPE_VALUES,
    ResourceMember,
)
from app.schemas.base_role import BaseRole
from app.services.external_entity_resolver import get_all_entity_types
from app.services.knowledge.namespace_utils import load_active_namespace_map
from shared.telemetry.decorators import trace_sync

logger = logging.getLogger(__name__)


def _share_roles(db: Session, ids: list[int]) -> dict[int, set[tuple[str, str]]]:
    """Collapse relationships to role/entity classes, rather than share lists."""
    owner_identity: ColumnElement[str] = cast(Kind.user_id, String)
    if db.get_bind().dialect.name == "mysql":
        # A numeric-to-text cast inherits the connection collation, which can
        # differ from the historical resource_members table collation.
        owner_identity = owner_identity.collate("utf8mb4_bin")
    rows = (
        db.query(
            ResourceMember.resource_id, ResourceMember.role, ResourceMember.entity_type
        )
        .join(Kind, Kind.id == ResourceMember.resource_id)
        .filter(
            ResourceMember.resource_id.in_(ids),
            ResourceMember.resource_type.in_(KNOWLEDGE_BASE_RESOURCE_TYPE_VALUES),
            ResourceMember.status.in_(APPROVED_MEMBER_STATUS_VALUES),
            ResourceMember.entity_id != "",
            ~(
                (ResourceMember.entity_type == "user")
                & (ResourceMember.entity_id == owner_identity)
            ),
        )
        .distinct()
        .all()
    )
    roles: dict[int, set[tuple[str, str]]] = defaultdict(set)
    for kb_id, role, entity_type in rows:
        roles[kb_id].add((role, entity_type))
    return roles


def _library_shares(
    namespace: str,
    active_namespaces: set[str],
    roles: set[tuple[str, str]],
    entity_types: set[str],
) -> bool | None:
    # An active group grants native access regardless of its current population.
    shared = namespace != "default"
    unknown = shared and namespace not in active_namespaces
    shared = shared and not unknown
    for role, entity_type in roles:
        if entity_type not in entity_types or role not in {r.value for r in BaseRole}:
            unknown = True
            continue
        # Granted reading includes restricted analysis, independently of the
        # separate requirement for discovering or opening the library page.
        shared = True
    return True if shared else None if unknown else False


@trace_sync("knowledge.classification.facts")
def effective_read_shares(
    db: Session,
    ids: list[int],
    *,
    active_namespace_names: set[str] | None = None,
    loaded_library: Kind | None = None,
) -> dict[int, bool | None]:
    """Aggregate the authorized page without projecting or expanding identities."""
    result: dict[int, bool | None] = dict.fromkeys(ids)
    if not ids:
        return result
    try:
        # A metadata failure must not poison the surrounding read transaction.
        with db.begin_nested():
            libraries = (
                [(loaded_library.id, loaded_library.namespace)]
                if loaded_library is not None
                and loaded_library.kind == "KnowledgeBase"
                and ids == [loaded_library.id]
                else (
                    db.query(Kind.id, Kind.namespace)
                    .filter(Kind.id.in_(ids), Kind.kind == "KnowledgeBase")
                    .all()
                )
            )
            if active_namespace_names is None:
                active_namespace_names = set(
                    load_active_namespace_map(db, [name for _, name in libraries])
                )
            roles = _share_roles(db, ids)
            entity_types = {"user", "namespace", *get_all_entity_types()}
            for kb_id, namespace in libraries:
                result[kb_id] = _library_shares(
                    namespace, active_namespace_names, roles[kb_id], entity_types
                )
    except Exception as exc:
        logger.warning(
            "Classification facts unavailable error_type=%s", type(exc).__name__
        )
        return dict.fromkeys(ids)
    return result
