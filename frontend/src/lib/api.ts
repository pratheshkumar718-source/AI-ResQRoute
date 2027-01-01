import { handleMockRequest } from './mockEngine'

export const TOKEN_KEY = 'resq_token'
export const API_BASE = (import.meta.env.VITE_API_URL || '').replace(/\/$/, '')
export const IS_DEMO_MODE = import.meta.env.VITE_DEMO_MODE === 'true'

export class AuthError extends Error {
  status = 401
  constructor(message = 'Session expired or invalid. Please sign in again.') {
    super(message)
    this.name = 'AuthError'
  }
}

let unauthorizedHandler: ((msg: string) => void) | null = null
export function setUnauthorizedHandler(fn: ((msg: string) => void) | null) {
  unauthorizedHandler = fn
}

export const ACCIDENT_EVIDENCE_FALLBACK = `data:image/svg+xml;utf8,${encodeURIComponent(
  `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 640 360" width="100%" height="100%">
    <rect width="640" height="360" fill="#181C24"/>
    <rect x="16" y="16" width="608" height="328" rx="8" fill="#1F2430" stroke="#475569" stroke-width="2"/>
    <text x="320" y="170" text-anchor="middle" fill="#F1F5F9" font-family="sans-serif" font-size="22" font-weight="bold">EVIDENCE UNAVAILABLE</text>
    <text x="320" y="204" text-anchor="middle" fill="#94A3B8" font-family="monospace" font-size="13">Image file could not be loaded from storage</text>
  </svg>`
)}`

export function resolveEvidenceUrl(url?: string): string {
  if (!url) return ACCIDENT_EVIDENCE_FALLBACK
  if (url.startsWith('data:')) return url
  if (url.startsWith('http://') || url.startsWith('https://')) return url

  const clean = url.startsWith('/') ? url : `/${url}`
  if (API_BASE) {
    return `${API_BASE}${clean}`
  }
  return clean
}

function prefixEvidence(val: any): any {
  if (!API_BASE) return val
  if (typeof val === 'string') {
    return (val.startsWith('/evidence/') || val.startsWith('/api/evidence/')) ? `${API_BASE}${val}` : val
  }
  if (Array.isArray(val)) {
    return val.map(prefixEvidence)
  }
  if (val && typeof val === 'object') {
    const res: Record<string, any> = {}
    for (const k of Object.keys(val)) {
      res[k] = prefixEvidence(val[k])
    }
    return res
  }
  return val
}

async function req(method: string, url: string, body?: any, form?: FormData) {
  if (IS_DEMO_MODE) {
    return await handleMockRequest(method, url, body, form)
  }

  const targetUrl = url.startsWith('http') ? url : (API_BASE ? `${API_BASE}${url}` : url)
  const headers: Record<string, string> = {}
  const t = localStorage.getItem(TOKEN_KEY)
  if (t) headers.Authorization = 'Bearer ' + t
  if (body !== undefined) headers['Content-Type'] = 'application/json'

  let res: Response
  try {
    res = await fetch(targetUrl, {
      method,
      headers,
      body: form ?? (body !== undefined ? JSON.stringify(body) : undefined),
    })
  } catch (err: any) {
    throw new Error(
      `Cannot reach backend API (${err?.message || 'network error'}). Check that the server is running and retry.`
    )
  }

  const contentType = res.headers.get('content-type') || ''
  let parsed: any = null
  if (contentType.includes('application/json')) {
    try {
      parsed = await res.json()
    } catch {
      parsed = null
    }
  }

  if (res.status === 401) {
    const msg =
      typeof parsed?.detail === 'string'
        ? parsed.detail
        : 'Your session expired or is invalid. Please sign in again.'
    if (!url.includes('/auth/login') && !url.includes('/auth/register')) {
      unauthorizedHandler?.(msg)
    }
    throw new AuthError(msg)
  }

  if (!res.ok) {
    const msg =
      typeof parsed?.detail === 'string'
        ? parsed.detail
        : parsed?.detail
          ? JSON.stringify(parsed.detail)
          : `${res.status} ${res.statusText || 'Request failed'}`
    throw new Error(msg)
  }

  if (parsed === null) {
    throw new Error(`Unexpected response from server for ${url}. Please verify the backend API URL.`)
  }

  return prefixEvidence(parsed)
}

export const api = {
  get: (u: string) => req('GET', u),
  post: (u: string, b: any = {}) => req('POST', u, b),
  patch: (u: string, b: any) => req('PATCH', u, b),
  delete: (u: string) => req('DELETE', u),
  upload: (u: string, f: FormData) => req('POST', u, undefined, f),
}

export type Role = 'admin' | 'driver' | 'hospital' | 'police' | 'citizen'
export interface User {
  id: number
  username: string
  name: string
  role: Role
  ambulance_id: number | null
  hospital_id: number | null
  email?: string | null
  phone?: string | null
  details?: Record<string, any> | null
}

export interface RouteInfo {
  coords: [number, number][]
  distance_km: number
  eta_min: number
  simulated: boolean
  label: string
  provider?: string
  algorithm?: string
  road_verified?: boolean
}
export interface Assignment {
  id: number; incident_id: number; ambulance_id: number; ambulance_code: string; driver_name: string; driver_phone?: string | null; status: string
  explanation: string; ranking: { code: string; eta_min: number; distance_km: number }[]
  scene_route: RouteInfo | null; hospital_route: RouteInfo | null; hospital_id: number | null
  hospital_name?: string | null; hospital_available_beds?: number | null; hospital_icu_beds?: number | null; hospital_phone?: string | null
  leg: string | null
  leg_complete: boolean; remaining_eta: number | null; offered_at: string; responded_at: string | null; completed_at?: string | null
}
export interface AiAnalysis {
  status: string
  category: string
  confidence: number | null
  raw_model_probability?: number | null
  inference_source?: string | null
  error?: string
  video_url?: string
  total_frames_sampled?: number
  analyzed_frames?: number
  top_evidence_frames?: string[]
  summary?: string
  notes?: string
}

export interface GeminiAnalysis {
  incident_summary?: string
  visible_vehicle_count?: number | string
  visible_hazards?: string[]
  observed_collision_indicators?: string[]
  evidence_observations?: string[]
  analysis_limitations?: string[]
  human_review_required?: boolean
  status?: string
  ai_generated?: boolean
  requires_human_review?: boolean
  notes?: string
}

export interface EmergencyContact {
  id: number
  user_id: number
  name: string
  phone: string
  relationship_type?: string
  is_primary: boolean
  created_at: string
}

export interface EvidenceItem {
  id: number
  url: string
  seq: number
  simulated?: boolean
  captured_at: string
}

export interface Incident {
  id: number; camera_id: number | null; camera_name: string | null; lat: number; lng: number; location_name: string
  status: string; priority: string; source: string; confidence: number | null; notes: string; verified_by: string | null
  required_ambulances?: number
  police_notified?: boolean
  green_corridor?: boolean
  verification_answers?: { verified: boolean; ambulances_needed: number; notes: string } | null
  assessment: { severity: string; patients: number; needs: string[]; notes: string } | null
  recommended_hospital_id: number | null; selected_hospital_id: number | null
  selected_hospital_name?: string | null; selected_hospital_beds?: number | null; selected_hospital_icu?: number | null; selected_hospital_phone?: string | null
  hospital_warning: string | null
  created_at: string; completed_at: string | null; evidence: EvidenceItem[]
  assignments: Assignment[]
  // Citizen reporting fields
  reported_by_user_id?: number | null
  reporter_name?: string | null
  reporter_phone?: string | null
  accident_type?: string | null
  vehicles_involved?: number | null
  injured_count?: number | null
  citizen_relationship?: string | null
  video_url?: string | null
  ai_analysis?: AiAnalysis | string | null
  gemini_analysis?: GeminiAnalysis | string | null
}
export interface Ambulance { id: number; code: string; driver_name: string; phone: string; lat: number; lng: number; status: string; crew_level: string; note: string }
export interface Hospital { id: number; name: string; lat: number; lng: number; phone: string; total_beds: number; available_beds: number; icu_beds: number; capabilities: string[]; receiving: boolean; status?: string; last_admission_at?: string | null; updated_at: string }
export interface Camera { id: number; name: string; location_name: string; lat: number; lng: number; status: string }

export const ACTIVE_ASG = ['offered', 'en_route', 'on_scene', 'transporting', 'at_hospital']
export const activeAssignment = (i?: Incident | null) => i?.assignments.slice().reverse().find(a => ACTIVE_ASG.includes(a.status)) ?? null
export const CLOSED = ['completed', 'rejected']
export const fmtTime = (s?: string | null) => (s ? new Date(s).toLocaleTimeString() : '—')
export const fmtDT = (s?: string | null) => (s ? new Date(s).toLocaleString() : '—')
// ResQRoute AI - repository update (2026-12-31)
