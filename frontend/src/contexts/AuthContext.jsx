/**
 * AuthContext — Supabase Auth state for the entire app.
 *
 * Exposes:
 *   user              — Supabase User object (or null)
 *   session           — Supabase Session object (or null)
 *   loading           — true while initial session is being resolved
 *   isAnonymous       — true if the current user is anonymous
 *   signIn            — email + password sign-in
 *   signUp            — email + password sign-up
 *   signInWithGoogle  — Google OAuth (redirects)
 *   signInAnonymously — always creates a fresh anonymous session
 *   signOut
 *
 * ═══════════════════════════════════════════════════════════════
 * ANONYMOUS ISOLATION DESIGN
 * ═══════════════════════════════════════════════════════════════
 * Supabase persists every session — including anonymous ones — in
 * localStorage. Without intervention, refreshing the page restores
 * the SAME anonymous user_id, so all their old data reappears.
 *
 * Fix — on every app start, if a persisted anonymous session is
 * detected we:
 *   1. Sign out the old anonymous session (scope:'local' — no network
 *      call, just clears localStorage).
 *   2. Immediately call signInAnonymously() to get a brand-new UID.
 *   3. Set the new session as the current auth state.
 *
 * Result:
 *   REFRESH      → old UID gone, new UID, empty workspace
 *   CLOSE+REOPEN → old UID gone, new UID, empty workspace
 *   USER B       → different UID, completely isolated workspace
 *
 * Permanent (email / Google) sessions ARE restored normally.
 * Their data persists across refreshes as expected.
 * ═══════════════════════════════════════════════════════════════
 */

import {
  createContext,
  useEffect,
  useRef,
  useState,
} from 'react'
import { supabase, authClient, boundedSession } from '../lib/supabase'
import api from '../api/axios'

const AuthContext = createContext(null)

// ── OAuth redirect URL ────────────────────────────────────────────────────────
// VITE_SITE_URL is set on Render to the exact production frontend URL.
// In local dev it falls back to window.location.origin.
function getOAuthRedirectUrl() {
  const base =
    (import.meta.env.VITE_SITE_URL || '').replace(/\/$/, '') ||
    (typeof window !== 'undefined' ? window.location.origin : 'http://localhost:5173')
  return `${base}/dashboard`
}

// ── Helper: is this Supabase user anonymous? ──────────────────────────────────
function isAnonUser(user) {
  return Boolean(user?.is_anonymous)
}

export function AuthProvider({ children }) {
  const [user, setUser]       = useState(null)
  const [session, setSession] = useState(null)
  // Start true — we resolve the session before rendering anything.
  const [loading, setLoading] = useState(true)

  // Track which user IDs have already had demo data seeded this browser session.
  const initializedRef = useRef(new Set())
  // Prevent the onAuthStateChange listener from reacting to our own
  // sign-out → sign-in sequence during anonymous refresh.
  const refreshingAnonRef = useRef(false)

  // ── Derived ───────────────────────────────────────────────────────────────
  const isAnonymous = isAnonUser(user)

  // ── Demo-data seeding (permanent accounts only) ───────────────────────────
  useEffect(() => {
    if (!session?.user || session.user.is_anonymous || !session.access_token) return
    const id = session.user.id
    if (initializedRef.current.has(id)) return
    initializedRef.current.add(id)
    api.post('/api/auth/initialize-user', {}, {
      headers: { Authorization: `Bearer ${session.access_token}` },
    }).catch(() => initializedRef.current.delete(id))
  }, [session])

  // ── Create a brand-new anonymous session ──────────────────────────────────
  // Shared by both the startup auto-refresh and the manual "Stay Anonymous" click.
  const _createFreshAnonSession = async () => {
    // Clear the old session from localStorage (no server round-trip needed)
    const { error: signOutError } = await authClient().signOut({ scope: 'local' })
    if (signOutError) throw signOutError
    // Obtain a brand-new anonymous UID from Supabase
    const { data, error } = await authClient().signInAnonymously()
    if (error) throw error
    return data
  }

  const activeAnonymousId = useRef(null)
  const [startupError, setStartupError] = useState('')
  useEffect(() => {
    if (!supabase) { setLoading(false); return }
    let mounted = true
    let eventVersion = 0
    const apply = next => {
      setSession(next)
      setUser(next?.user ?? null)
      setStartupError('')
      setLoading(false)
    }
    const watchdog = setTimeout(() => {
      if (mounted) {
        setStartupError('Session initialization timed out. Reload to reconnect.')
        setLoading(false)
      }
    }, 15000)
    const { data: { subscription } } = authClient().onAuthStateChange((event, next) => {
      if (!mounted || event === 'INITIAL_SESSION' || refreshingAnonRef.current) return
      if (next?.user?.is_anonymous && next.user.id !== activeAnonymousId.current) return
      eventVersion++
      clearTimeout(watchdog)
      apply(next)
    })
    async function restore() {
      try {
        const { data, error } = await boundedSession()
        if (error) throw error
        if (!mounted || eventVersion) return
        let next = data.session
        if (next?.user?.is_anonymous) {
          refreshingAnonRef.current = true
          try {
            next = (await _createFreshAnonSession()).session
            activeAnonymousId.current = next.user.id
          } finally {
            refreshingAnonRef.current = false
          }
        }
        if (mounted && !eventVersion) apply(next)
      } catch {
        if (mounted && !eventVersion) {
          setStartupError('Could not restore your session. Reload to retry.')
          setLoading(false)
        }
      } finally {
        clearTimeout(watchdog)
      }
    }
    restore()
    return () => {
      mounted = false
      clearTimeout(watchdog)
      subscription.unsubscribe()
    }
  }, [])

  // ── Auth actions ──────────────────────────────────────────────────────────

  /** Email + password sign-in */
  const signIn = async (email, password) => {
    const { data, error } = await authClient().signInWithPassword({ email, password })
    if (error) throw error
    return data
  }

  /**
   * Email + password sign-up.
   * "Confirm email" must be OFF in Supabase → Auth → Email for immediate access.
   */
  const signUp = async (email, password) => {
    const { data, error } = await authClient().signUp({ email, password })
    if (error) throw error
    return data
  }

  /**
   * Google OAuth sign-in.
   * Redirects the browser to Google → back to /dashboard.
   * VITE_SITE_URL on Render must match the Supabase redirect URL allowlist.
   */
  const signInWithGoogle = async () => {
    const { error } = await authClient().signInWithOAuth({
      provider: 'google',
      options: {
        redirectTo: getOAuthRedirectUrl(),
      },
    })
    if (error) throw error
  }

  /**
   * Anonymous sign-in — ALWAYS creates a brand-new isolated session.
   *
   * Regardless of whether there is an existing session (anonymous or
   * permanent), this action discards it and creates a fresh anonymous UID.
   * Each click of "Stay Anonymous" = completely new workspace.
   */
  const signInAnonymously = async () => {
    refreshingAnonRef.current = true
    try {
      const freshData = await _createFreshAnonSession()
      activeAnonymousId.current = freshData.user.id
      setStartupError('')
      setSession(freshData.session)
      setUser(freshData.user)
      return freshData
    } finally {
      refreshingAnonRef.current = false
    }
  }

  const signOut = async () => {
    const { error } = await authClient().signOut()
    if (error) throw error
    setSession(null)
    setUser(null)
  }

  const value = {
    user,
    session,
    loading,
    startupError,
    isAnonymous,
    signIn,
    signUp,
    signInWithGoogle,
    signInAnonymously,
    signOut,
  }

  return (
    <AuthContext.Provider value={value}>
      {children}
    </AuthContext.Provider>
  )
}

export { AuthContext }
