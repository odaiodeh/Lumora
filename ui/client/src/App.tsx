import { useMemo } from "react";
import { ControlPlaneClient, ResumableExecutionStream } from "./adapters";
import { ControlPlaneProvider } from "./features/shared/ControlPlaneContext";
import type { ControlPlanePort, ExecutionStreamPort } from "./ports";
import { StudioShell } from "./shell/StudioShell";

interface RuntimeWindowConfig {
  controlPlaneUrl?: string;
  authToken?: string;
}

declare global {
  interface Window {
    __LUMORA_CONFIG__?: RuntimeWindowConfig;
  }
}

export interface AppProps {
  client?: ControlPlanePort;
  stream?: ExecutionStreamPort;
}

function createDefaultClient(): ControlPlaneClient {
  const cfg = typeof window !== "undefined" ? window.__LUMORA_CONFIG__ : undefined;
  const envUrl = import.meta.env.VITE_CONTROL_PLANE_URL as string | undefined;
  const baseUrl = cfg?.controlPlaneUrl ?? envUrl ?? "";
  return new ControlPlaneClient({
    baseUrl,
    getAuthHeaders: (): Record<string, string> => {
      const token = cfg?.authToken;
      return token ? { Authorization: `Bearer ${token}` } : {};
    },
  });
}

export function App({ client, stream }: AppProps) {
  const wired = useMemo(() => {
    const resolvedClient = client ?? createDefaultClient();
    const resolvedStream = stream ?? new ResumableExecutionStream(resolvedClient);
    return { client: resolvedClient, stream: resolvedStream };
  }, [client, stream]);

  return (
    <ControlPlaneProvider client={wired.client} stream={wired.stream}>
      <StudioShell />
    </ControlPlaneProvider>
  );
}

export default App;
