import { useState, useEffect } from 'react'
import { Incident, activeAssignment, RouteInfo } from '../lib/api'
import { RouteLine } from './MapView'

// Global cache for live street-level OSRM road coordinates (roads, streets & highways)
const STREET_ROUTE_CACHE = new Map<string, RouteInfo>()
const IN_FLIGHT = new Map<string, Promise<RouteInfo | null>>()
const LISTENERS = new Set<() => void>()

function notifyListeners() {
  LISTENERS.forEach(fn => fn())
}

function routeKey(from: [number, number], to: [number, number]): string {
  return `${from[0].toFixed(5)},${from[1].toFixed(5)}_${to[0].toFixed(5)},${to[1].toFixed(5)}`
}

export function isRealRoadRoute(r?: RouteInfo | null): boolean {
  if (!r || !Array.isArray(r.coords) || r.coords.length < 2) return false
  if (r.simulated) return false
  if (r.road_verified) return true
  if (typeof r.provider === 'string' && (r.provider.includes('OSRM') || r.provider.includes('GraphHopper'))) {
    return true
  }
  return false
}

/**
 * Fetches real shortest driving route from OpenStreetMap OSRM Road Network API.
 * Follows actual streets, arterial roads, and highways with full turn-by-turn geometry.
 */
export async function fetchLiveStreetRoute(
  from: [number, number],
  to: [number, number]
): Promise<RouteInfo | null> {
  const key = routeKey(from, to)
  if (STREET_ROUTE_CACHE.has(key)) {
    return STREET_ROUTE_CACHE.get(key)!
  }
  if (IN_FLIGHT.has(key)) {
    return IN_FLIGHT.get(key)!
  }

  const req = (async () => {
    try {
      const url = `https://router.project-osrm.org/route/v1/driving/${from[1]},${from[0]};${to[1]},${to[0]}?overview=full&geometries=geojson`
      const res = await fetch(url, { headers: { Accept: 'application/json' } })
      if (res.ok) {
        const data = await res.json()
        if (data?.routes?.[0]?.geometry?.coordinates?.length) {
          const roadCoords: [number, number][] = data.routes[0].geometry.coordinates.map(
            ([lng, lat]: [number, number]) => [Number(lat.toFixed(6)), Number(lng.toFixed(6))]
          )
          const distKm = Number((data.routes[0].distance / 1000).toFixed(2))
          const etaMin = Number(Math.max(0.5, data.routes[0].duration / 60).toFixed(1))
          const routeInfo: RouteInfo = {
            coords: roadCoords,
            distance_km: distKm,
            eta_min: etaMin,
            simulated: false,
            road_verified: true,
            provider: 'OSRM (OpenStreetMap Road Network)',
            algorithm: 'OSRM Real Road Network (Driving)',
            label: `Shortest Road Route (${distKm} km · ETA ${etaMin} min via Roads & Highways)`
          }
          STREET_ROUTE_CACHE.set(key, routeInfo)
          notifyListeners()
          return routeInfo
        }
      }
    } catch {
      // offline or network fallback
    } finally {
      IN_FLIGHT.delete(key)
    }
    return null
  })()

  IN_FLIGHT.set(key, req)
  return req
}

function upgradeRoute(route: RouteInfo, asg?: { remaining_eta?: number | null }, isActiveLeg?: boolean): RouteInfo {
  if (isRealRoadRoute(route)) return route
  const coords = route.coords || []
  const from = coords[0]
  const to = coords[coords.length - 1]
  if (from && to) {
    const cached = STREET_ROUTE_CACHE.get(routeKey(from, to))
    if (cached) {
      route.coords = cached.coords
      route.distance_km = cached.distance_km
      route.eta_min = cached.eta_min
      route.simulated = false
      route.road_verified = true
      route.provider = cached.provider
      route.algorithm = cached.algorithm
      route.label = cached.label
      if (asg && isActiveLeg) {
        asg.remaining_eta = cached.eta_min
      }
      return cached
    }
    fetchLiveStreetRoute(from, to)
  }
  return route
}

// Builds real street, road & highway route lines to draw on the map
export function routesFor(inc?: Incident | null, liveEta?: number | null): RouteLine[] {
  const a = activeAssignment(inc)
  if (!inc || !a) return []
  const out: RouteLine[] = []

  // 1. Scene Navigation Route (Nearest Ambulance -> Accident Spot via Roads/Streets/Highways)
  if (a.scene_route && ['offered', 'en_route'].includes(a.status)) {
    const route = upgradeRoute(a.scene_route, a, ['offered', 'en_route'].includes(a.status))
    const isReal = isRealRoadRoute(route)
    const etaVal = liveEta != null && a.status === 'en_route'
      ? Number(liveEta.toFixed(1))
      : route.eta_min

    out.push({
      coords: route.coords,
      color: '#173B68', // Deep Enterprise Blue
      title: `🚑 ${a.ambulance_code} → Incident #${inc.id} Scene`,
      distanceKm: route.distance_km,
      etaMin: etaVal,
      isRoadNetwork: isReal,
      label: `🚑 ${a.ambulance_code} → Incident Scene (${route.distance_km} km · ETA ${etaVal} min · ${isReal ? 'Shortest Road/Highway Route' : 'Resolving Street Route…'})`
    })
  }

  // 2. Hospital Transfer Route (Accident Scene -> Nearest Suitable Hospital via Roads/Streets/Highways)
  if (a.hospital_route && ['on_scene', 'assessed', 'transporting', 'at_hospital'].includes(a.status)) {
    const route = upgradeRoute(a.hospital_route, a, ['on_scene', 'assessed', 'transporting'].includes(a.status))
    const isReal = isRealRoadRoute(route)
    const etaVal = liveEta != null && a.status === 'transporting'
      ? Number(liveEta.toFixed(1))
      : route.eta_min

    out.push({
      coords: route.coords,
      color: '#198754', // Hospital transfer green corridor
      dashed: a.status === 'on_scene' || a.status === 'assessed',
      title: `🏥 Scene → ${a.hospital_name || inc.selected_hospital_name || 'Receiving Hospital'}`,
      distanceKm: route.distance_km,
      etaMin: etaVal,
      isRoadNetwork: isReal,
      label: `🏥 Scene → ${a.hospital_name || inc.selected_hospital_name || 'Designated Hospital'} (${route.distance_km} km · ETA ${etaVal} min · ${isReal ? 'Shortest Road/Highway Route' : 'Resolving Street Route…'})`
    })
  }

  return out
}

/**
 * React hook that returns road-network route lines and automatically re-renders
 * as soon as high-precision street/highway OSRM coordinates are resolved.
 */
export function useLiveStreetRoutes(inc?: Incident | null, liveEta?: number | null): RouteLine[] {
  const [, setTick] = useState(0)

  useEffect(() => {
    const handleUpdate = () => setTick(t => t + 1)
    LISTENERS.add(handleUpdate)
    return () => {
      LISTENERS.delete(handleUpdate)
    }
  }, [])

  return routesFor(inc, liveEta)
}
// ResQRoute AI - repository update (2026-12-31)
