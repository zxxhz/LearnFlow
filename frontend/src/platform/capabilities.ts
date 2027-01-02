import type { CapabilitiesResponse, CapabilityFeatures } from "../lib/types";

/** 账号级组件树与离线缓存作用域键：必须包含实例、账号、会话代次与访问范围。 */
export function buildSessionScopeKey(cap: CapabilitiesResponse | null | undefined): string | null {
  if (!cap || cap.auth_status !== "authenticated" || !cap.authenticated || !cap.user) {
    return null;
  }
  return JSON.stringify([
    cap.instance_id,
    cap.user.id,
    cap.user.session_gen,
    cap.access_scope,
  ]);
}

export function cloudFeatureEnabled(
  cap: CapabilitiesResponse | null | undefined,
  key: keyof CapabilityFeatures,
  states: string[] = ["ready"]
): boolean {
  if (!cap) return false;
  return states.includes(cap.features[key]);
}
