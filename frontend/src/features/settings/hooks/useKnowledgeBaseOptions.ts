// SPDX-FileCopyrightText: 2026 Weibo, Inc.
//
// SPDX-License-Identifier: Apache-2.0

import { useEffect, useMemo, useState } from 'react'

import { getKnowledgeCatalogPage, type KnowledgeCatalogRow } from '@/apis/knowledge'

export type KnowledgeBaseOptionSource = 'personal' | 'group' | 'organization'

export interface KnowledgeBaseOption {
  id: number
  name: string
  description: string | null
  namespace: string
  documentCount: number
  updatedAt: string
  groupName: string
  source: KnowledgeBaseOptionSource
  isShared: boolean
  kbType?: KnowledgeCatalogRow['kb_type']
  knowledgeLevel?: KnowledgeCatalogRow['knowledge_level']
  organizationName?: string | null
}

export function toCatalogKnowledgeBaseOption(
  item: KnowledgeCatalogRow,
  userId: number
): KnowledgeBaseOption {
  return {
    id: item.id,
    name: item.name,
    description: item.description,
    namespace: item.namespace,
    documentCount: item.document_count,
    updatedAt: item.updated_at,
    groupName: item.namespace_display_name ?? '',
    source: item.namespace_level,
    isShared: item.namespace_level === 'personal' && item.user_id !== userId,
    kbType: item.kb_type,
    knowledgeLevel: item.knowledge_level,
    organizationName: item.organization_name,
  }
}

const NO_INVALID_KNOWLEDGE_BASES: ReadonlySet<number> = new Set()
const VALIDATION_PAGE_SIZE = 50
const VALIDATION_CONCURRENCY = 2

export interface KnowledgeBindingValidation {
  status: 'pending' | 'ready' | 'failed'
  invalidIds: ReadonlySet<number>
  blocksSave: boolean
  retry: () => void
}

export function knowledgeBindingIdsToValidate(
  refs: { id: number; name: string }[],
  userId: number | undefined,
  bot?: { user_id?: number; default_knowledge_base_refs?: { id: number; name: string }[] } | null
): number[] {
  const retained =
    userId !== undefined && bot?.user_id !== undefined && bot.user_id !== userId
      ? (bot.default_knowledge_base_refs ?? [])
      : []
  if (!retained.length) return refs.map(ref => ref.id)
  const key = (ref: { id: number; name: string }) => `${ref.id}:${ref.name}`
  const saved = new Set(retained.map(key))
  return refs.filter(ref => !saved.has(key(ref))).map(ref => ref.id)
}

export function useKnowledgeBindingValidation(
  ids: number[],
  userId: number | undefined,
  bindingGroup: string | undefined,
  organizationOnly: boolean,
  enabled = true
): KnowledgeBindingValidation {
  const idKey = useMemo(() => [...new Set(ids)].sort((a, b) => a - b).join(','), [ids])
  const scope = JSON.stringify([userId, bindingGroup, organizationOnly])
  const requested = enabled && Boolean(idKey)
  // Retained bindings stay unvalidated while the current user is still loading.
  const userPending = requested && userId === undefined
  const [attempt, setAttempt] = useState(0)
  const key = requested && !userPending ? JSON.stringify([scope, idKey, attempt]) : null
  const [activeKey, setActiveKey] = useState(key)
  const [validation, setValidation] = useState<{
    scope: string
    key: string | null
    invalidIds: ReadonlySet<number>
    status: 'ready' | 'failed'
  }>()
  if (activeKey !== key) {
    setActiveKey(key)
    if (validation?.key) setValidation({ ...validation, key: null })
  }
  useEffect(() => {
    if (key === null) return
    const ids = idKey.split(',').map(Number)
    const controller = new AbortController()
    const validIds = new Set<number>()
    let next = 0
    const validate = async () => {
      while (!controller.signal.aborted && next < ids.length) {
        const start = next
        next += VALIDATION_PAGE_SIZE
        const page = await getKnowledgeCatalogPage(
          {
            query: '',
            category: 'all',
            include_code: true,
            space_level: organizationOnly ? 'organization' : undefined,
            binding_group: bindingGroup,
            candidate_ids: ids.slice(start, next),
            ids_only: true,
          },
          0,
          controller.signal
        )
        for (const row of page.items) validIds.add(row.id)
      }
    }
    Promise.all(Array.from({ length: VALIDATION_CONCURRENCY }, validate))
      .then(() => {
        if (controller.signal.aborted) return
        setValidation({
          scope,
          key,
          invalidIds: new Set(ids.filter(id => !validIds.has(id))),
          status: 'ready',
        })
      })
      .catch(() => {
        if (controller.signal.aborted) return
        controller.abort()
        setValidation(previous => ({
          scope,
          key,
          invalidIds: previous?.scope === scope ? previous.invalidIds : NO_INVALID_KNOWLEDGE_BASES,
          status: 'failed',
        }))
      })
    return () => controller.abort()
  }, [bindingGroup, idKey, key, organizationOnly, scope])

  const status = !requested
    ? 'ready'
    : userPending
      ? 'pending'
      : validation?.key === key
        ? validation.status
        : 'pending'
  const invalidIds =
    requested && validation?.scope === scope ? validation.invalidIds : NO_INVALID_KNOWLEDGE_BASES
  return {
    status,
    invalidIds,
    blocksSave: status !== 'ready' || invalidIds.size > 0,
    retry: () => setAttempt(value => value + 1),
  }
}
