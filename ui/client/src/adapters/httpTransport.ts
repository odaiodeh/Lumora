import { z } from "zod";

export interface ControlPlaneClientConfig {
  baseUrl?: string;
  getAuthHeaders?: () => Record<string, string> | Promise<Record<string, string>>;
  credentials?: RequestCredentials;
  fetchImpl?: typeof fetch;
}

export class ControlPlaneApiError extends Error {
  readonly status: number;
  readonly detail: string;

  constructor(status: number, detail: string) {
    super(`Control Plane HTTP ${status}: ${detail}`);
    this.name = "ControlPlaneApiError";
    this.status = status;
    this.detail = detail;
  }
}

export function buildQuery(
  params: Record<string, string | number | boolean | undefined>,
): string {
  const qs = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value !== undefined && value !== "") {
      qs.set(key, String(value));
    }
  }
  const encoded = qs.toString();
  return encoded ? `?${encoded}` : "";
}

function extractDetail(raw: string, fallback: string): string {
  if (!raw.trim()) return fallback;
  try {
    const parsed: unknown = JSON.parse(raw);
    if (typeof parsed === "object" && parsed !== null && "detail" in parsed) {
      const detail = (parsed as { detail: unknown }).detail;
      return typeof detail === "string" ? detail : JSON.stringify(detail);
    }
  } catch {
    return raw.slice(0, 300);
  }
  return raw.slice(0, 300);
}

export class HttpTransport {
  private readonly baseUrl: string;
  private readonly getAuthHeaders?: ControlPlaneClientConfig["getAuthHeaders"];
  private readonly credentials: RequestCredentials;
  private readonly fetchImpl: typeof fetch;

  constructor(config: ControlPlaneClientConfig = {}) {
    this.baseUrl = (config.baseUrl ?? "").replace(/\/+$/, "");
    this.getAuthHeaders = config.getAuthHeaders;
    this.credentials = config.credentials ?? "include";
    this.fetchImpl = config.fetchImpl ?? ((input, init) => globalThis.fetch(input, init));
  }

  async request<T>(
    method: string,
    path: string,
    schema: z.ZodType<T> | null,
    body?: unknown,
  ): Promise<T> {
    const authHeaders = this.getAuthHeaders ? await this.getAuthHeaders() : {};
    const headers: Record<string, string> = { Accept: "application/json", ...authHeaders };
    let serializedBody: string | undefined;
    if (body !== undefined) {
      headers["Content-Type"] = "application/json";
      serializedBody = JSON.stringify(body);
    }
    const response = await this.fetchImpl(`${this.baseUrl}${path}`, {
      method,
      headers,
      credentials: this.credentials,
      body: serializedBody,
    });
    if (!response.ok) {
      const text = await response.text();
      throw new ControlPlaneApiError(response.status, extractDetail(text, response.statusText));
    }
    if (schema === null || response.status === 204) {
      return undefined as T;
    }
    const payload: unknown = await response.json();
    return schema.parse(payload);
  }
}
