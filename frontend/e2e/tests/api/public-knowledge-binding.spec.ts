// SPDX-FileCopyrightText: 2026 Weibo, Inc.
//
// SPDX-License-Identifier: Apache-2.0

import { expect, test } from '@playwright/test'
import { ADMIN_USER } from '../../config/test-users'
import { createApiClient } from '../../utils/api-client'

type Library = { id: number; name: string }
type PublicBot = {
  id: number
  ghost_name: string
  json: Record<string, unknown>
  default_knowledge_base_refs: Library[]
  system_prompt: string
}
type PublicGhost = {
  id: number
  name: string
  namespace: string
  json: { spec: { defaultKnowledgeBaseRefs: Library[] } }
}

test('public Bot and Ghost persist only organization knowledge bindings', async ({ request }) => {
  const api = createApiClient(request)
  expect((await api.login(ADMIN_USER.username, ADMIN_USER.password, 1)).status).toBe(200)
  const name = 'kb-public-' + crypto.randomUUID().slice(0, 18)
  const bots = '/api/admin/public-bots'
  const ghosts = '/api/admin/public-ghosts'
  const libraries: Library[] = []
  let bot: PublicBot | undefined
  let ghost: PublicGhost | undefined
  const read = async <T>(path: string, matches: (item: T) => boolean): Promise<T> => {
    for (let page = 1; ; page++) {
      const result = await api.get<{ items: T[]; total: number }>(path + '?limit=50&page=' + page)
      expect(result.status).toBe(200)
      const found = result.data!.items.find(matches)
      if (found) return found
      if (page * 50 >= result.data!.total) throw new Error('Missing public resource in ' + path)
    }
  }
  const readBot = () => read<PublicBot>(bots, item => item.id === bot?.id)
  const readGhost = () =>
    read<PublicGhost>(ghosts, item => item.name === bot?.ghost_name && item.namespace === 'default')
  expect((await api.createGroup({ name, level: 'organization' })).status).toBe(201)
  try {
    for (const namespace of [name, 'default']) {
      const library = await api.post<Library>('/api/knowledge-bases', {
        name: name + '-' + libraries.length,
        namespace,
        kb_type: 'classic',
        rag_config_mode: 'disabled',
        summary_enabled: false,
      })
      expect(library.status).toBe(201)
      libraries.push({ id: library.data!.id, name: library.data!.name })
    }
    const [company, personal] = libraries
    const created = await api.post<PublicBot>(bots, {
      name,
      shell_name: 'Chat',
      system_prompt: name,
      default_knowledge_base_refs: [company],
    })
    expect(created.status).toBe(201)
    bot = created.data!
    ghost = await readGhost()
    expect(ghost.json.spec.defaultKnowledgeBaseRefs).toEqual([company])
    expect((await readBot()).default_knowledge_base_refs).toEqual([company])

    const path = bots + '/' + bot.id
    const denied = await api.put<{ detail: string }>(path, {
      system_prompt: 'rejected',
      default_knowledge_base_refs: [personal],
    })
    expect(denied.status).toBe(400)
    expect(denied.data!.detail).toContain('only bind organization')
    expect(await readBot()).toMatchObject({
      system_prompt: name,
      default_knowledge_base_refs: [company],
    })

    const mixed = await api.put<{ detail: string }>(path, {
      json: bot.json,
      default_knowledge_base_refs: [],
    })
    expect(mixed.status).toBe(400)
    expect(mixed.data!.detail).toContain('only supported in form mode')
    expect((await readBot()).default_knowledge_base_refs).toEqual([company])

    const cleared = await api.put(ghosts + '/' + ghost.id, {
      json: { ...ghost.json, spec: { ...ghost.json.spec, defaultKnowledgeBaseRefs: [] } },
    })
    expect(cleared.status).toBe(200)
    expect((await readGhost()).json.spec.defaultKnowledgeBaseRefs).toEqual([])
    expect((await readBot()).default_knowledge_base_refs).toEqual([])
  } finally {
    if (bot) expect.soft((await api.delete(bots + '/' + bot.id)).status).toBe(204)
    if (ghost) expect.soft((await api.delete(ghosts + '/' + ghost.id)).status).toBe(204)
    for (const library of libraries) {
      expect.soft((await api.delete('/api/knowledge-bases/' + library.id)).status).toBe(204)
    }
    expect.soft((await api.deleteGroup(name)).status).toBe(204)
  }
})
