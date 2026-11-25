import { useMemo, useState } from "react";
import { ReviewQueue } from "./ReviewQueue";
import type { Identity } from "./api";

// The seeded users. The API identifies callers by header, so "signing in" is just choosing one.
const USERS: (Identity & { role: "admin" | "member"; label: string })[] = [
  { userId: "admin_v", workspaceId: "ws_verified", role: "admin", label: "admin_v · ws_verified (verified)" },
  { userId: "member_v", workspaceId: "ws_verified", role: "member", label: "member_v · ws_verified (verified)" },
  { userId: "admin_u", workspaceId: "ws_unverified", role: "admin", label: "admin_u · ws_unverified" },
  { userId: "member_u", workspaceId: "ws_unverified", role: "member", label: "member_u · ws_unverified" },
];

export function App() {
  const [userId, setUserId] = useState(() => {
    try {
      return localStorage.getItem("reviewer") ?? USERS[0].userId;
    } catch {
      return USERS[0].userId;
    }
  });
  const user = USERS.find((u) => u.userId === userId) ?? USERS[0];
  const who = useMemo(() => ({ userId: user.userId, workspaceId: user.workspaceId }), [user.userId, user.workspaceId]);

  function choose(id: string) {
    setUserId(id);
    try {
      localStorage.setItem("reviewer", id);
    } catch {
      // storage blocked: the choice just isn't remembered
    }
  }

  return (
    <div className="page">
      <header className="top">
        <h1>Moderation review</h1>
        <label className="who">
          <span>Acting as</span>
          <select id="acting-as" value={user.userId} onChange={(e) => choose(e.target.value)}>
            {USERS.map((u) => (
              <option key={u.userId} value={u.userId}>
                {u.label} · {u.role}
              </option>
            ))}
          </select>
        </label>
      </header>
      <main>
        <ReviewQueue key={who.userId} who={who} />
      </main>
    </div>
  );
}
