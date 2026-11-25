import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ApiError, fetchReviewQueue, type HeldMedia } from "./api";
import { ReviewQueue } from "./ReviewQueue";

const who = { userId: "admin_v", workspaceId: "ws_verified" };
const held: HeldMedia = { id: "6859bf9dab2940fc94a71f863fe75d8b", status: "held", reasons: ["minor:0.6@frame0:needs_review"] };

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

function deferred<T>() {
  let resolve!: (v: T) => void;
  let reject!: (e: unknown) => void;
  const promise = new Promise<T>((res, rej) => ((resolve = res), (reject = rej)));
  return { promise, resolve, reject };
}

describe("ReviewQueue states", () => {
  it("shows loading until the first answer arrives", () => {
    const pending = deferred<HeldMedia[]>();
    render(<ReviewQueue who={who} load={() => pending.promise} />);
    expect(screen.getByText(/Loading the review queue/)).toBeTruthy();
    expect(screen.queryByText(/Nothing to review/)).toBeNull();
  });

  it("shows a failure, never 'Nothing to review', when the request fails", async () => {
    render(<ReviewQueue who={who} load={() => Promise.reject(new ApiError("review queue unavailable", 503))} />);
    expect(await screen.findByRole("alert")).toBeTruthy();
    expect(screen.getByText(/Couldn't load the review queue/)).toBeTruthy();
    expect(screen.getByText(/This is not an empty queue/)).toBeTruthy();
    expect(screen.queryByText(/Nothing to review/)).toBeNull();
  });

  it("shows 'Nothing to review' only after a successful empty answer", async () => {
    render(<ReviewQueue who={who} load={() => Promise.resolve([])} />);
    expect(await screen.findByText(/Nothing to review/)).toBeTruthy();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("lists held media with their reasons", async () => {
    render(<ReviewQueue who={who} load={() => Promise.resolve([held])} />);
    expect(await screen.findByText("minor:0.6@frame0:needs_review")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Approve" })).toBeTruthy();
  });

  it("keeps the last list, marked out of date, when a refresh fails", async () => {
    const load = vi.fn().mockResolvedValueOnce([held]).mockRejectedValueOnce(new ApiError("Could not reach the moderation API", null));
    render(<ReviewQueue who={who} load={load} />);
    await screen.findByText("minor:0.6@frame0:needs_review");
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Refresh" })));
    expect(await screen.findByText(/may be out of date/)).toBeTruthy();
    expect(screen.getByText("minor:0.6@frame0:needs_review")).toBeTruthy();
    expect((screen.getByRole("button", { name: "Approve" }) as HTMLButtonElement).disabled).toBe(true);
  });

  it("explains a 403 for members", async () => {
    render(<ReviewQueue who={{ userId: "member_v", workspaceId: "ws_verified" }} load={() => Promise.reject(new ApiError("admins only", 403))} />);
    expect(await screen.findByText(/Only workspace admins can see the review queue/)).toBeTruthy();
  });

  it("removes an item once it is approved", async () => {
    const act_ = vi.fn().mockResolvedValue(undefined);
    const load = vi.fn().mockResolvedValueOnce([held]).mockResolvedValue([]);
    render(<ReviewQueue who={who} load={load} act={act_} />);
    await screen.findByText("minor:0.6@frame0:needs_review");
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Approve" })));
    expect(act_).toHaveBeenCalledWith(who, held.id, "approve");
    await waitFor(() => expect(screen.queryByText("minor:0.6@frame0:needs_review")).toBeNull());
    expect(screen.getByRole("status").textContent).toMatch(/Approved/);
  });

  it("shows a 409 on the item instead of failing silently", async () => {
    const act_ = vi.fn().mockRejectedValue(new ApiError("media is not held", 409));
    render(<ReviewQueue who={who} load={() => Promise.resolve([held])} act={act_} />);
    await screen.findByText("minor:0.6@frame0:needs_review");
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Reject" })));
    expect(await screen.findByText(/Someone already decided this item/)).toBeTruthy();
  });
});

describe("fetchReviewQueue", () => {
  function respond(status: number, body: unknown) {
    vi.spyOn(globalThis, "fetch").mockResolvedValue(new Response(JSON.stringify(body), { status }));
  }

  it("sends the identity headers", async () => {
    respond(200, []);
    await fetchReviewQueue(who);
    const [, init] = (globalThis.fetch as unknown as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(init.headers).toEqual({ "X-User-Id": "admin_v", "X-Workspace-Id": "ws_verified" });
  });

  it("treats a 5xx as an error", async () => {
    respond(503, { error: "review queue unavailable" });
    await expect(fetchReviewQueue(who)).rejects.toMatchObject({ status: 503 });
  });

  it("treats a 200 that is not a list as an error, not an empty queue", async () => {
    respond(200, { items: [] });
    await expect(fetchReviewQueue(who)).rejects.toBeInstanceOf(ApiError);
  });

  it("treats a network failure as an error", async () => {
    vi.spyOn(globalThis, "fetch").mockRejectedValue(new TypeError("Failed to fetch"));
    await expect(fetchReviewQueue(who)).rejects.toMatchObject({ status: null });
  });
});
