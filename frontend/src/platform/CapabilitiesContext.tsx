import { createContext, useContext, type ReactNode } from "react";
import type { CapabilitiesResponse, CapabilityFeatures } from "../lib/types";
import { usePlatform } from "./PlatformContext";
import { cloudFeatureEnabled } from "./capabilities";

const CapabilitiesContext = createContext<CapabilitiesResponse | null>(null);

export function CapabilitiesProvider({
  capabilities,
  children,
}: {
  capabilities: CapabilitiesResponse | null;
  children: ReactNode;
}) {
  return (
    <CapabilitiesContext.Provider value={capabilities}>
      {children}
    </CapabilitiesContext.Provider>
  );
}

export function useCapabilities(): CapabilitiesResponse | null {
  return useContext(CapabilitiesContext);
}

export function useIsCloud(): boolean {
  return usePlatform().deployment === "cloud";
}

export function useFeatureEnabled(
  key: keyof CapabilityFeatures,
  states: string[] = ["ready", "needs_model"]
): boolean {
  const platform = usePlatform();
  const cap = useContext(CapabilitiesContext);
  if (platform.deployment !== "cloud") return true;
  return cloudFeatureEnabled(cap, key, states);
}
