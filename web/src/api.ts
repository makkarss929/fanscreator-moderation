// Talks to the moderation API through the same-origin /api prefix (proxied by Vite or nginx).
// The caller is identified with headers, as the brief specifies; there is no login.

export type Identity = { userId: string; workspaceId: string };

export type HeldMedia = { id: string; status: string; reasons: string[] };

export class ApiError extends Error {
  constructor(message: string, readonly status: number | null) {
    super(message);
  }
}

const BASE = "/api";

function headers(who: Identity): HeadersInit {
  return { "X-User-Id": who.userId, "X-Workspace-Id": who.workspaceId };
}

async function errorFrom(response: Response): Promise<ApiError> {
  let detail = "";
  try {
    const body = await response.json();
    detail = typeof body?.detail === "string" ? body.detail : typeof body?.error === "string" ? body.error : "";
  } catch {
    // not JSON: keep the status text
  }
  return new ApiError(detail || response.statusText || "request failed", response.status);
}

/**
 * Held media for the caller's workspace.
 * Anything other than a 200 with a list is an error, never an empty queue: the incident's
 * "Nothing to review" came from a failed request being shown as an empty list.
 */
export async function fetchReviewQueue(who: Identity, signal?: AbortSignal): Promise<HeldMedia[]> {
  let response: Response;
  try {
    response = await fetch(`${BASE}/review`, { headers: headers(who), signal });
  } catch (err) {
    if ((err as Error).name === "AbortError") throw err;
    throw new ApiError("Could not reach the moderation API", null);
  }
  if (!response.ok) throw await errorFrom(response);

  let body: unknown;
  try {
    body = await response.json();
  } catch {
    throw new ApiError("The API sent a response that is not JSON", response.status);
  }
  if (!Array.isArray(body) || !body.every(isHeldMedia)) {
    throw new ApiError("The API sent a review queue in an unexpected shape", response.status);
  }
  return body;
}

function isHeldMedia(item: unknown): item is HeldMedia {
  const m = item as HeldMedia;
  return !!m && typeof m.id === "string" && typeof m.status === "string" && Array.isArray(m.reasons);
}

export type Decision = "approve" | "reject";

export async function decide(who: Identity, mediaId: string, decision: Decision): Promise<void> {
  let response: Response;
  try {
    response = await fetch(`${BASE}/review/${encodeURIComponent(mediaId)}/${decision}`, {
      method: "POST",
      headers: headers(who),
    });
  } catch {
    throw new ApiError("Could not reach the moderation API", null);
  }
  if (!response.ok) throw await errorFrom(response);
}
