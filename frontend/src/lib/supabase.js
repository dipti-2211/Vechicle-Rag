import { timedFetch } from './timedFetch'
import { createClient } from '@supabase/supabase-js'

const url = import.meta.env.VITE_SUPABASE_URL?.trim()
const key = import.meta.env.VITE_SUPABASE_ANON_KEY?.trim()

function createPublicClient() {
  try {
    if (!key || !url || !['http:', 'https:'].includes(new URL(url).protocol)) return null
    if (key.startsWith('sb_secret_')) return null
    if (!key.startsWith('sb_publishable_')) {
      const payload = JSON.parse(atob(key.split('.')[1].replace(/-/g, '+').replace(/_/g, '/')))
      if (payload.role !== 'anon') return null
    }
    return createClient(url, key, {
      global: { fetch: timedFetch },
    })
  } catch {
    return null
  }
}

export const supabase = createPublicClient()

export function authClient() {
  if (!supabase) throw new Error('Sign-in is unavailable. Check the Supabase settings for this site.')
  return supabase.auth
}

export async function boundedSession() {
  let timer
  try {
    return await Promise.race([
      authClient().getSession(),
      new Promise((_, reject) => { timer = setTimeout(() => reject(new Error('Session check timed out. Please retry.')), 12000) }),
    ])
  } finally {
    clearTimeout(timer)
  }
}
