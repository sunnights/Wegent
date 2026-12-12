# SPDX-FileCopyrightText: 2026 Weibo, Inc.
#
# SPDX-License-Identifier: Apache-2.0

"""Authorized native knowledge base discovery for web and MCP."""

from collections.abc import Collection
from dataclasses import dataclass, field
from typing import Literal

from sqlalchemy import case, func, or_, select
from sqlalchemy.orm import Query, Session
from sqlalchemy.sql import ColumnElement

from app.models.kind import Kind
from app.models.knowledge import KnowledgeDocument
from app.models.namespace import Namespace
from app.schemas.knowledge import (
    KnowledgeBaseType,
    KnowledgeCatalogId,
    KnowledgeCatalogItem,
    KnowledgeCatalogResponse,
    KnowledgeNavigationCounts,
    KnowledgeNavigationGroup,
    KnowledgeNavigationOrganization,
    KnowledgeNavigationSummaryResponse,
    ResourceScope,
)
from app.services.group_member_helper import get_user_groups_with_roles
from app.services.knowledge.catalog_providers import (
    catalog_level_expression,
    catalog_namespace_level,
    classify_catalog_levels,
    filter_catalog_binding_group,
    resolve_catalog_access,
    uses_default_catalog_levels,
)
from app.services.knowledge.knowledge_visibility_query import (
    DirectAccessPermissionContext,
    approved_group_shares,
    get_manageable_knowledge_base_ids,
    group_library_condition,
    knowledge_base_json_text,
)
from app.services.knowledge.namespace_utils import NamespaceLevel

KnowledgeCategory = Literal["all", "document", "code"]
KnowledgeCatalogSort = Literal["created", "updated", "name", "group"]


@dataclass(frozen=True)
class KnowledgeCatalogFilters:
    scope: ResourceScope = ResourceScope.ALL
    group_name: str | None = None
    keyword: str | None = None
    exact_name: str | None = None
    match_description: bool = False
    owner_user_ids: tuple[int, ...] = ()
    category: KnowledgeCategory = "all"
    include_code: bool = True
    space_level: NamespaceLevel | None = None
    space_namespace: str | None = None
    ownership: Literal["mine", "shared"] | None = None
    level: str | None = None
    binding_group: str | None = None
    candidate_ids: tuple[int, ...] = ()
    sort_by: KnowledgeCatalogSort = "created"
    ascending: bool = False
    offset: int = 0
    limit: int = 50
    include_code_availability: bool = False


@dataclass
class KnowledgeCatalogPage:
    items: list[Kind]
    total: int | None
    space_counts: dict[str, int]
    has_more: bool = False
    manageable_ids: set[int] | None = None
    organization_count: int = 0
    level_counts: dict[str, int] = field(default_factory=dict)
    levels: dict[int, tuple[str, str | None]] = field(default_factory=dict)
    spaces: dict[int, tuple[NamespaceLevel, str | None]] = field(default_factory=dict)
    has_code_knowledge_bases: bool | None = None


def _apply_candidate_filters(query, filters: KnowledgeCatalogFilters):

    if filters.candidate_ids:
        query = query.filter(Kind.id.in_(filters.candidate_ids))
    if filters.owner_user_ids:
        query = query.filter(Kind.user_id.in_(filters.owner_user_ids))
    return query


def _code_condition(db: Session):
    return knowledge_base_json_text(db, "$.spec.kbType") == (
        KnowledgeBaseType.CODE_WIKI.value
    )


def _apply_catalog_filters(db: Session, query, filters: KnowledgeCatalogFilters):
    keyword = (filters.keyword or "").strip().lower()
    if filters.exact_name is not None:
        query = query.filter(
            func.lower(knowledge_base_json_text(db, "$.spec.name"))
            == filters.exact_name.lower()
        )
    elif keyword:
        # Use a portable escape character and match SQL wildcards literally.
        pattern = keyword.replace("!", "!!").replace("%", "!%").replace("_", "!_")
        fields = ["$.spec.name"]
        if filters.match_description:
            fields.append("$.spec.description")
        query = query.filter(
            or_(
                *(
                    func.lower(knowledge_base_json_text(db, field)).like(
                        f"%{pattern}%", escape="!"
                    )
                    for field in fields
                )
            )
        )
    code = _code_condition(db)
    if filters.category == "code":
        query = query.filter(code) if filters.include_code else query.filter(False)
    elif filters.category == "document" or not filters.include_code:
        query = query.filter(~code)
    return query


def _team_filter(filters: KnowledgeCatalogFilters, groups: Collection[str]) -> bool:
    # Ownership views filter by original space, even for libraries shared elsewhere.
    return (
        not filters.ownership
        and filters.space_level in (None, "group")
        and filters.space_namespace is not None
        and filters.space_namespace in groups
    )


def _apply_space_filter(
    db: Session,
    query: Query,
    filters: KnowledgeCatalogFilters,
    namespace_level: ColumnElement[str],
    groups: Collection[str],
) -> Query:
    if filters.space_namespace is not None and _team_filter(filters, groups):
        return query.filter(group_library_condition(db, filters.space_namespace))
    if filters.space_namespace is not None:
        query = query.filter(Kind.namespace == filters.space_namespace)
    if filters.space_level is not None:
        query = query.filter(namespace_level == filters.space_level)
    return query


def _apply_ownership(
    query, filters: KnowledgeCatalogFilters, user_id: int, namespace_level
):
    if not filters.ownership:
        return query
    owner = Kind.user_id == user_id
    return query.filter(
        namespace_level != "organization",
        owner if filters.ownership == "mine" else ~owner,
    )


def _namespace_display_name():
    return (
        select(func.coalesce(func.nullif(Namespace.display_name, ""), Namespace.name))
        .where(Namespace.name == Kind.namespace, Namespace.is_active.is_(True))
        .correlate(Kind)
        .scalar_subquery()
    )


def _catalog_namespace():
    canonical = (
        select(Namespace.name)
        .where(Namespace.name == Kind.namespace, Namespace.is_active.is_(True))
        .correlate(Kind)
        .scalar_subquery()
    )
    return case(
        (Kind.namespace == "default", "default"),
        else_=func.coalesce(canonical, Kind.namespace),
    )


def _sort_catalog(db: Session, query, filters: KnowledgeCatalogFilters):
    if filters.sort_by == "group":
        order_by = func.lower(func.coalesce(_namespace_display_name(), Kind.namespace))
    elif filters.sort_by == "name":
        order_by = func.lower(knowledge_base_json_text(db, "$.spec.name"))
    elif filters.sort_by == "updated":
        order_by = Kind.updated_at
    else:
        order_by = Kind.created_at
    return query.order_by(
        order_by.asc() if filters.ascending else order_by.desc(), Kind.id.desc()
    )


def _authorized_query(
    db: Session, user_id: int, filters: KnowledgeCatalogFilters
) -> tuple[Query | None, object]:
    access = resolve_catalog_access(
        db, user_id, filters.candidate_ids, filters.scope, filters.group_name
    )
    query = access.query
    if query is None:
        return None, access.context
    if filters.binding_group:
        query = filter_catalog_binding_group(db, query, access, filters.binding_group)
    return _apply_candidate_filters(query, filters), access.context


def get_binding_access_ids(
    db: Session, user_id: int, ids: set[int], namespace: str
) -> tuple[set[int], set[int]]:
    """Check direct and team access with one permission context and ID-only reads."""
    access = resolve_catalog_access(db, user_id, tuple(ids), ResourceScope.ALL, None)
    if access.query is None:
        return set(), set()
    query = access.query.filter(Kind.id.in_(ids))
    eligible = None
    if namespace != "default":
        bound = filter_catalog_binding_group(db, query, access, namespace)
        eligible = {row.id for row in bound.with_entities(Kind.id)}
        if eligible == ids:
            return eligible, eligible
    # Distinguish a team mismatch from an inaccessible library on rejection.
    accessible = {row.id for row in query.with_entities(Kind.id)}
    return accessible, eligible if eligible is not None else accessible


def _team_names(context: object) -> Collection[str]:
    return (
        context.group_roles.keys()
        if isinstance(context, DirectAccessPermissionContext)
        else ()
    )


def _add_shared_counts(
    db: Session, query: Query, groups: Collection[str], counts: dict[str, int]
) -> None:
    if not groups:
        return
    shares = approved_group_shares(db, groups).subquery()
    rows = (
        query.join(shares, shares.c.resource_id == Kind.id)
        .filter(Kind.namespace != shares.c.name)
        .with_entities(shares.c.name, func.count(func.distinct(Kind.id)))
        .group_by(shares.c.name)
    )
    for name, count in rows:
        counts[name] = counts.get(name, 0) + count


def _catalog_counts(
    query: Query,
    filters: KnowledgeCatalogFilters,
    level: ColumnElement[str],
    namespace_level: ColumnElement[str],
    include_space_counts: bool,
    include_level_counts: bool,
) -> tuple[list[tuple[str, str, int]], dict[str, int]]:
    level_counts: dict[str, int] = {}
    namespace = _catalog_namespace().label("catalog_namespace")
    derive_levels = (
        include_level_counts and include_space_counts and uses_default_catalog_levels()
    )
    if include_level_counts and not derive_levels:
        level_counts = dict(
            query.with_entities(level, func.count())
            .group_by("catalog_level")
            .tuples()
            .all()
        )
    space_rows = []
    if include_space_counts:
        space_query = query
        if filters.level and not derive_levels:
            space_query = query.filter(level == filters.level)
        space_rows = (
            space_query.with_entities(namespace, namespace_level, func.count())
            .group_by("catalog_namespace", "knowledge_level")
            .tuples()
            .all()
        )
        if derive_levels:
            for _, key, count in space_rows:
                level_counts[key] = level_counts.get(key, 0) + count
            if filters.level:
                space_rows = [row for row in space_rows if row[1] == filters.level]
    return space_rows, level_counts


def list_knowledge_catalog(
    db: Session,
    user_id: int,
    filters: KnowledgeCatalogFilters,
    *,
    include_space_counts: bool = False,
    include_level_counts: bool = False,
    include_total: bool = True,
    include_spaces: bool = False,
    include_management: bool = False,
) -> KnowledgeCatalogPage:
    """Search the authorized catalog, counting and paging unique native IDs."""
    query, context = _authorized_query(db, user_id, filters)
    has_code = False if filters.include_code_availability else None
    if query is None:
        return KnowledgeCatalogPage(
            [], 0 if include_total else None, {}, has_code_knowledge_bases=has_code
        )
    if filters.include_code_availability and filters.include_code:
        # Availability is for the discovery/binding scope, before UI filters.
        has_code = (
            query.filter(_code_condition(db)).with_entities(Kind.id).first() is not None
        )
    query = _apply_catalog_filters(db, query, filters)
    namespace_level = catalog_namespace_level()
    query = _apply_ownership(query, filters, user_id, namespace_level)
    level = catalog_level_expression(db).label("catalog_level")
    space_rows, level_counts = _catalog_counts(
        query,
        filters,
        level,
        namespace_level,
        include_space_counts,
        include_level_counts,
    )
    if filters.level:
        query = query.filter(level == filters.level)
    groups = _team_names(context)
    space_counts = {name: count for name, _, count in space_rows}
    if include_space_counts and not filters.ownership:
        _add_shared_counts(db, query, groups, space_counts)
    query = _apply_space_filter(db, query, filters, namespace_level, groups)
    total = None
    if include_total:
        if (
            include_space_counts
            and filters.space_namespace is not None
            and _team_filter(filters, groups)
        ):
            total = space_counts.get(filters.space_namespace, 0)
        elif include_space_counts and filters.space_namespace is None:
            total = sum(
                count
                for _, key, count in space_rows
                if not filters.space_level or key == filters.space_level
            )
        else:
            total = query.order_by(None).count()
    page = (
        _sort_catalog(db, query, filters)
        .offset(filters.offset)
        .limit(filters.limit + 1)
    )
    spaces = {}
    page_levels = {}
    if include_spaces or include_space_counts:
        rows = page.with_entities(
            Kind, namespace_level, _namespace_display_name(), level
        ).all()
        items = [kb for kb, _, _, _ in rows]
        spaces = {kb.id: (space, display) for kb, space, display, _ in rows}
        page_levels = {kb.id: catalog_level for kb, _, _, catalog_level in rows}
    else:
        items = page.all()
    has_more = len(items) > filters.limit
    items = items[: filters.limit]
    presentation = (
        classify_catalog_levels(db, [(kb.id, kb.namespace) for kb in items])
        if items and include_spaces and not uses_default_catalog_levels()
        else {}
    )
    return KnowledgeCatalogPage(
        items=items,
        total=total,
        space_counts=space_counts,
        manageable_ids=(
            get_manageable_knowledge_base_ids(
                db,
                user_id,
                [kb.id for kb in items],
                context if isinstance(context, DirectAccessPermissionContext) else None,
            )
            if include_management
            else None
        ),
        has_more=has_more,
        organization_count=sum(
            count for _, level, count in space_rows if level == "organization"
        ),
        level_counts=level_counts,
        levels={
            kb.id: (page_levels[kb.id], presentation.get(kb.id, ("", None))[1])
            for kb in items
            if kb.id in page_levels
        },
        spaces=spaces,
        has_code_knowledge_bases=has_code,
    )


def get_document_counts(db: Session, knowledge_base_ids: list[int]) -> dict[int, int]:
    """Return total document counts for knowledge bases, including inactive docs."""
    if not knowledge_base_ids:
        return {}

    rows = (
        db.query(KnowledgeDocument.kind_id, func.count(KnowledgeDocument.id))
        .filter(KnowledgeDocument.kind_id.in_(knowledge_base_ids))
        .group_by(KnowledgeDocument.kind_id)
        .all()
    )
    return {knowledge_base_id: count for knowledge_base_id, count in rows}


def get_catalog_navigation(
    db: Session, user_id: int, *, include_counts: bool, include_code: bool
) -> KnowledgeNavigationSummaryResponse:
    group_names = [name for name, _ in get_user_groups_with_roles(db, user_id)]
    spaces = (
        db.query(Namespace.name, Namespace.display_name, Namespace.level)
        .filter(
            Namespace.is_active.is_(True),
            or_(Namespace.name.in_(group_names), Namespace.level == "organization"),
        )
        .order_by(Namespace.id)
        .all()
    )
    organization = next(
        (space for space in spaces if space.level == "organization"), None
    )
    filters = KnowledgeCatalogFilters(include_code=include_code)
    query, context = (
        _authorized_query(db, user_id, filters) if include_counts else (None, None)
    )
    counts = {}
    personal_count = 0
    has_code = False
    if query is not None:
        has_code = (
            query.filter(_code_condition(db)).with_entities(Kind.id).first() is not None
        )
        namespace = _catalog_namespace().label("catalog_namespace")
        filtered = _apply_catalog_filters(db, query, filters)
        owned = func.sum(case((Kind.user_id == user_id, 1), else_=0))
        companies = {space.name for space in spaces if space.level == "organization"}
        for name, count, mine in filtered.with_entities(
            namespace, func.count(), owned
        ).group_by("catalog_namespace"):
            counts[name] = count
            if name not in companies:
                personal_count += mine
    company_count = sum(
        counts.get(space.name, 0) for space in spaces if space.level == "organization"
    )
    total_count = sum(counts.values())
    group_count = total_count - counts.get("default", 0) - company_count
    if query is not None:
        _add_shared_counts(db, filtered, _team_names(context), counts)
    return KnowledgeNavigationSummaryResponse(
        kind="navigation",
        groups=[
            KnowledgeNavigationGroup(
                group_name=space.name,
                group_display_name=space.display_name or space.name,
                kb_count=counts.get(space.name, 0) if include_counts else None,
            )
            for space in spaces
            if space.level != "organization"
        ],
        organization=KnowledgeNavigationOrganization(
            namespace=organization.name if organization else None,
            display_name=organization.display_name if organization else None,
            kb_count=company_count if include_counts else None,
        ),
        summary=(
            KnowledgeNavigationCounts(
                total_count=total_count,
                personal_count=personal_count,
                group_count=group_count,
                organization_count=company_count,
                shared_count=total_count - personal_count - company_count,
                has_code_knowledge_bases=has_code,
            )
            if include_counts
            else None
        ),
    )


def get_knowledge_catalog_response(
    db: Session,
    user_id: int,
    filters: KnowledgeCatalogFilters,
    *,
    include_counts: bool = True,
    ids_only: bool = False,
    include_management: bool = False,
) -> KnowledgeCatalogResponse:
    if ids_only:
        query, context = _authorized_query(db, user_id, filters)
        ids: list[KnowledgeCatalogId | KnowledgeCatalogItem] = []
        if query is not None and filters.candidate_ids:
            query = _apply_catalog_filters(db, query, filters)
            namespace_level = catalog_namespace_level()
            query = _apply_space_filter(
                db, query, filters, namespace_level, _team_names(context)
            )
            query = _apply_ownership(query, filters, user_id, namespace_level)
            if filters.level:
                query = query.filter(catalog_level_expression(db) == filters.level)
            ids = [
                KnowledgeCatalogId(id=row.id) for row in query.with_entities(Kind.id)
            ]
        return KnowledgeCatalogResponse(
            items=ids,
            total=None,
            returned_count=len(ids),
            limit=filters.limit,
            offset=0,
            has_more=False,
            space_counts={},
            organization_count=0,
        )
    page = list_knowledge_catalog(
        db,
        user_id,
        filters,
        include_space_counts=include_counts,
        include_level_counts=include_counts,
        include_total=include_counts,
        include_spaces=True,
        include_management=include_management,
    )
    counts = get_document_counts(db, [kb.id for kb in page.items])
    manageable_ids = page.manageable_ids
    items: list[KnowledgeCatalogId | KnowledgeCatalogItem] = []
    for kb in page.items:
        level, display_name = page.spaces[kb.id]
        knowledge_level, organization_name = page.levels.get(kb.id, (level, None))
        spec = kb.json.get("spec") or {}
        items.append(
            KnowledgeCatalogItem(
                id=kb.id,
                name=spec.get("name") or "",
                description=spec.get("description"),
                user_id=kb.user_id,
                namespace=kb.namespace,
                namespace_level=level,
                knowledge_level=knowledge_level,
                organization_name=organization_name,
                namespace_display_name=(
                    display_name
                    if display_name is not None
                    else kb.namespace if level != "personal" else None
                ),
                kb_type=spec.get("kbType") or KnowledgeBaseType.NOTEBOOK,
                document_count=counts.get(kb.id, 0),
                can_manage=(
                    kb.id in manageable_ids if manageable_ids is not None else None
                ),
                created_at=kb.created_at,
                updated_at=kb.updated_at,
            )
        )
    return KnowledgeCatalogResponse(
        items=items,
        total=page.total,
        returned_count=len(items),
        has_more=page.has_more,
        offset=filters.offset,
        limit=filters.limit,
        space_counts=page.space_counts,
        organization_count=page.organization_count,
        level_counts=page.level_counts,
        has_code_knowledge_bases=page.has_code_knowledge_bases,
    )
