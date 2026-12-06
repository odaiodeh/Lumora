import type { ExecutionFrame, StepOccurrence } from "../contracts";

export type StreamConnectionState =
  | "idle"
  | "connected"
  | "reconnecting"
  | "gap_detected"
  | "disconnected";

export interface ExecutionStreamSnapshot {
  executionId: string;
  cursor: number;
  occurrenceCursor: number;
  connectionState: StreamConnectionState;
  occurrences: StepOccurrence[];
  frames: ExecutionFrame[];
  lastError: string | null;
}

export interface ExecutionStreamHandle {
  resync(): Promise<void>;
  stop(): void;
}

export interface ExecutionStreamPort {
  subscribe(
    executionId: string,
    onSnapshot: (snapshot: ExecutionStreamSnapshot) => void,
    options?: { pollIntervalMs?: number; initialCursor?: number },
  ): ExecutionStreamHandle;
}
