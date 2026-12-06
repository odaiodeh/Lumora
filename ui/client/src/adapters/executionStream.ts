import type { ExecutionEventRecord, ExecutionFrame, StepOccurrence } from "../contracts";
import type {
  AdmissionPort,
  ExecutionStreamHandle,
  ExecutionStreamPort,
  ExecutionStreamSnapshot,
  StreamConnectionState,
} from "../ports";

function toExecutionFrame(ev: ExecutionEventRecord): ExecutionFrame {
  return {
    sequence: ev.cursor,
    delivery: ev.delivery,
    event_type: ev.event_type,
    occurrence_key: ev.occurrence_key ?? undefined,
    payload: ev.payload,
    emitted_at_epoch_ms: ev.emitted_epoch_ms,
  };
}

export class ResumableExecutionStream implements ExecutionStreamPort {
  private readonly admissions: AdmissionPort;

  constructor(admissions: AdmissionPort) {
    this.admissions = admissions;
  }

  subscribe(
    executionId: string,
    onSnapshot: (snapshot: ExecutionStreamSnapshot) => void,
    options?: { pollIntervalMs?: number; initialCursor?: number },
  ): ExecutionStreamHandle {
    const pollIntervalMs = options?.pollIntervalMs ?? 1200;
    let occurrenceCursor = 0;
    let eventCursor = options?.initialCursor ?? 0;
    let stopped = false;
    let generation = 0;
    let inFlight: Promise<void> | null = null;
    let connectionState: StreamConnectionState = "reconnecting";
    let lastError: string | null = null;
    let timer: ReturnType<typeof setTimeout> | null = null;
    const byKey = new Map<string, StepOccurrence>();
    const framesBySeq = new Map<number, ExecutionFrame>();

    const emit = (): void => {
      const ordered = Array.from(byKey.values()).sort((a, b) => a.cursor - b.cursor);
      const orderedFrames = Array.from(framesBySeq.values())
        .sort((a, b) => a.sequence - b.sequence)
        .slice(-200);
      onSnapshot({
        executionId,
        cursor: eventCursor,
        occurrenceCursor,
        connectionState,
        occurrences: ordered,
        frames: orderedFrames,
        lastError,
      });
    };

    const scheduleNext = (gen: number): void => {
      if (stopped || gen !== generation) return;
      if (timer !== null) clearTimeout(timer);
      timer = setTimeout(() => {
        void runPoll(false, gen);
      }, pollIntervalMs);
    };

    const runPoll = async (isFullResync: boolean, gen: number): Promise<void> => {
      if (stopped || gen !== generation) return;
      const job = (async () => {
        try {
          const [occPage, evPage] = await Promise.all([
            this.admissions.listExecutionOccurrences(
              executionId,
              isFullResync ? 0 : occurrenceCursor,
              200,
            ),
            this.admissions.listExecutionEvents(
              executionId,
              isFullResync ? 0 : eventCursor,
              200,
            ),
          ]);
          if (stopped || gen !== generation) return;
          if (isFullResync) {
            byKey.clear();
            framesBySeq.clear();
          }
          const gapDetected =
            !isFullResync &&
            (evPage.gap_detected ||
              (eventCursor > 0 && evPage.base_cursor > 0 && eventCursor < evPage.base_cursor - 1));
          for (const item of occPage.items) {
            byKey.set(`${item.occurrence_key}::${item.call_key}`, item);
          }
          if (occPage.next_cursor !== null && occPage.next_cursor !== undefined) {
            occurrenceCursor = Math.max(occurrenceCursor, occPage.next_cursor);
          }
          for (const ev of evPage.events) {
            framesBySeq.set(ev.cursor, toExecutionFrame(ev));
          }
          if (evPage.next_cursor !== null && evPage.next_cursor !== undefined) {
            eventCursor = Math.max(eventCursor, evPage.next_cursor);
          }
          lastError = null;
          connectionState = gapDetected ? "gap_detected" : "connected";
          emit();
        } catch (err) {
          if (stopped || gen !== generation) return;
          lastError = err instanceof Error ? err.message : String(err);
          connectionState = byKey.size > 0 || framesBySeq.size > 0 ? "reconnecting" : "disconnected";
          emit();
        }
        scheduleNext(gen);
      })();
      inFlight = job;
      await job;
    };

    void runPoll(eventCursor === 0, generation);

    return {
      async resync(): Promise<void> {
        generation += 1;
        const nextGen = generation;
        if (timer !== null) {
          clearTimeout(timer);
          timer = null;
        }
        if (inFlight !== null) {
          await inFlight.catch(() => undefined);
        }
        if (stopped || nextGen !== generation) return;
        occurrenceCursor = 0;
        eventCursor = 0;
        connectionState = "reconnecting";
        emit();
        await runPoll(true, nextGen);
      },
      stop(): void {
        stopped = true;
        generation += 1;
        if (timer !== null) {
          clearTimeout(timer);
          timer = null;
        }
      },
    };
  }
}
