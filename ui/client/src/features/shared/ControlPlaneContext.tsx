import { createContext, useContext, type ReactNode } from "react";
import type { ControlPlanePort, ExecutionStreamPort } from "../../ports";

export interface ControlPlaneContextValue {
  client: ControlPlanePort;
  stream: ExecutionStreamPort;
}

const ControlPlaneContext = createContext<ControlPlaneContextValue | null>(null);

export function ControlPlaneProvider({
  client,
  stream,
  children,
}: ControlPlaneContextValue & { children: ReactNode }) {
  return (
    <ControlPlaneContext.Provider value={{ client, stream }}>
      {children}
    </ControlPlaneContext.Provider>
  );
}

export function useControlPlane(): ControlPlaneContextValue {
  const ctx = useContext(ControlPlaneContext);
  if (!ctx) {
    throw new Error("useControlPlane must be used within ControlPlaneProvider");
  }
  return ctx;
}
