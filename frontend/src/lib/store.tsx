import { createContext, useCallback, useContext, useEffect, useRef, useState, ReactNode } from 'react'
import { api, AuthError, IS_DEMO_MODE, setUnauthorizedHandler, TOKEN_KEY, User, Incident, Ambulance, Hospital, Camera } from './api'

export interface Toast { id: number; level: string; message: string }
interface Tracking { remaining_eta: number; lat: number; lng: number; leg: string }
interface Ctx {
  user: User | null; login: (u: string, p: string) => Promise<void>
  register: (data: {
    username: string
    password: string
    name: string
    role: any
    email?: string | null
    phone?: string | null
    ambulance_id?: number | null
    hospital_id?: number | null
    details?: Record<string, any> | null
  }) => Promise<void>
  logout: () => void
  incidents: Incident[]; ambulances: Ambulance[]; hospitals: Hospital[]; cameras: Camera[]
  loading: boolean; error: string | null; connected: boolean; backendConnected: boolean; refresh: () => void; retryLoad: () => Promise<void>
  demoMode: boolean; authNotice: string | null; clearAuthNotice: () => void
  tracking: Record<number, Tracking>; toasts: Toast[]; push: (level: string, message: string) => void
  selectedId: number | null; setSelectedId: (id: number | null) => void
}
const C = createContext<Ctx>(null as any)
export const useApp = () => useContext(C)


export function AppProvider({ children }: { children: ReactNode }) {
  const [user, setUser] = useState<User | null>(null)
  const [booting, setBooting] = useState(!!localStorage.getItem(TOKEN_KEY))
  const [incidents, setIncidents] = useState<Incident[]>([])
  const [ambulances, setAmbulances] = useState<Ambulance[]>([])
  const [hospitals, setHospitals] = useState<Hospital[]>([])
  const [cameras, setCameras] = useState<Camera[]>([])
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [authNotice, setAuthNotice] = useState<string | null>(null)
  const [connected, setConnected] = useState(false)
  const [backendConnected, setBackendConnected] = useState(false)
  const [tracking, setTracking] = useState<Record<number, Tracking>>({})
  const [toasts, setToasts] = useState<Toast[]>([])
  const [selectedId, setSelectedId] = useState<number | null>(null)
  const userRef = useRef<User | null>(null); userRef.current = user
  const timer = useRef<any>(null)

  const push = useCallback((level: string, message: string) => {
    const id = Date.now() + Math.random()
    setToasts(t => [...t.slice(-4), { id, level, message }])
    setTimeout(() => setToasts(t => t.filter(x => x.id !== id)), 6000)
  }, [])

  const clearAuthNotice = useCallback(() => setAuthNotice(null), [])

  const handleUnauthorized = useCallback((msg: string) => {
    localStorage.removeItem(TOKEN_KEY)
    localStorage.removeItem('resq_current_user')
    setUser(null)
    setConnected(false)
    setAuthNotice(msg || 'Your session expired or is invalid. Please sign in again.')
  }, [])

  useEffect(() => {
    if (IS_DEMO_MODE) return
    setUnauthorizedHandler(handleUnauthorized)
    return () => setUnauthorizedHandler(null)
  }, [handleUnauthorized])

  const load = useCallback(async () => {
    try {
      const d = await api.get('/api/bootstrap')
      if (d && Array.isArray(d.incidents)) {
        setIncidents(d.incidents)
        setAmbulances(d.ambulances || [])
        setHospitals(d.hospitals || [])
        setCameras(d.cameras || [])
        setError(null)
        setBackendConnected(!IS_DEMO_MODE)
      }
    } catch (e: any) {
      if (e instanceof AuthError) {
        return
      }
      setBackendConnected(false)
      setError(e?.message || 'Unable to load live data from the backend.')
    } finally {
      setLoading(false)
    }
  }, [])

  const retryLoad = useCallback(async () => {
    setLoading(true)
    setError(null)
    await load()
  }, [load])

  const refresh = useCallback(() => { clearTimeout(timer.current); timer.current = setTimeout(load, 120) }, [load])

  useEffect(() => {
    const savedToken = localStorage.getItem(TOKEN_KEY)
    const savedUserJson = localStorage.getItem('resq_current_user')
    if (!savedToken && !(IS_DEMO_MODE && savedUserJson)) {
      setBooting(false)
      return
    }

    if (IS_DEMO_MODE && savedUserJson) {
      try {
        setUser(JSON.parse(savedUserJson))
      } catch { }
    }

    api.get('/api/auth/me')
      .then(u => {
        if (u) {
          setUser(u)
          localStorage.setItem('resq_current_user', JSON.stringify(u))
          setAuthNotice(null)
        }
      })
      .catch((err) => {
        if (err instanceof AuthError) {
          handleUnauthorized(err.message)
        } else if (!IS_DEMO_MODE && savedUserJson) {
          try {
            setUser(JSON.parse(savedUserJson))
          } catch { }
          setError(err?.message || 'Cannot verify session with backend.')
        }
      })
      .finally(() => setBooting(false))
  }, [handleUnauthorized])


  // WebSocket with auto-reconnect (skipped in demo mode)
  useEffect(() => {
    if (!user) return
    setLoading(true); load()
    if (IS_DEMO_MODE) {
      setConnected(false)
      return
    }
    const token = localStorage.getItem(TOKEN_KEY)
    if (!token) {
      setConnected(false)
      return
    }

    let ws: WebSocket | null = null, closed = false, retry = 0, rt: any
    const connect = () => {
      try {
        const wsProtocol = location.protocol === 'https:' ? 'wss' : 'ws'
        const wsHost = (import.meta.env.VITE_API_URL || '').replace(/^https?:\/\//, '') || location.host
        ws = new WebSocket(`${wsProtocol}://${wsHost}/ws?token=${encodeURIComponent(token)}`)
        ws.onopen = () => { retry = 0; setConnected(true); load() }
        ws.onclose = (ev) => {
          setConnected(false)
          if (ev.code === 1008) {
            handleUnauthorized('WebSocket authentication expired. Please sign in again.')
            return
          }
          if (!closed) { retry++; rt = setTimeout(connect, Math.min(1000 * retry, 8000)) }
        }
        ws.onerror = () => { setConnected(false) }
        ws.onmessage = ev => {
          try {
            const m = JSON.parse(ev.data)
            if (m.type === 'tracking') {
              setTracking(t => ({ ...t, [m.incident_id]: { remaining_eta: m.remaining_eta, lat: m.lat, lng: m.lng, leg: m.leg } }))
              setAmbulances(a => a.map(x => (x.id === m.ambulance_id ? { ...x, lat: m.lat, lng: m.lng } : x)))
              return
            }
            const u = userRef.current
            const mine = !m.ambulance_id || u?.role !== 'driver' || m.ambulance_id === u.ambulance_id
            if (m.message && mine && m.type !== 'hello') push(m.level || 'info', m.message)
            if (m.type !== 'hello') refresh()
          } catch { }
        }
      } catch {
        setConnected(false)
      }
    }
    connect()
    return () => { closed = true; clearTimeout(rt); ws?.close() }
  }, [user, load, refresh, push, handleUnauthorized])

  const login = async (username: string, password: string) => {
    const r = await api.post('/api/auth/login', { username, password })
    localStorage.setItem(TOKEN_KEY, r.token)
    localStorage.setItem('resq_current_user', JSON.stringify(r.user))
    setAuthNotice(null)
    setError(null)
    setUser(r.user)
  }
  const register = async (data: { username: string; password: string; name: string; role: any; ambulance_id?: number | null; hospital_id?: number | null }) => {
    const r = await api.post('/api/auth/register', data)
    localStorage.setItem(TOKEN_KEY, r.token)
    localStorage.setItem('resq_current_user', JSON.stringify(r.user))
    setAuthNotice(null)
    setError(null)
    setUser(r.user)
  }
  const logout = () => {
    localStorage.removeItem(TOKEN_KEY)
    localStorage.removeItem('resq_current_user')
    setUser(null)
    setConnected(false)
    setError(null)
  }

  if (booting) return <div className="h-screen grid place-items-center text-slate-500">Loading…</div>
  return (
    <C.Provider value={{
      user, login, register, logout,
      incidents, ambulances, hospitals, cameras,
      loading, error, connected, backendConnected, refresh, retryLoad,
      demoMode: IS_DEMO_MODE, authNotice, clearAuthNotice,
      tracking, toasts, push, selectedId, setSelectedId
    }}>
      {children}
    </C.Provider>
  )
}
// ResQRoute AI - repository update (2026-12-31)
