import { describe, expect, it } from "vitest";
import { initialRelayState, reduceServerMessage } from "./relayState";
import { sessionCan } from "./protocol";

const connected = () => reduceServerMessage(initialRelayState(), { type: "session_connected", session_id: "s1", session_name: "one" });

describe("bridge events", () => {
  it("tracks the user holding the floor in the connected session only", () => {
    let s = connected();
    s = reduceServerMessage(s, { type: "user_speaking", session_id: "s2", speaking: true });
    expect(s.userSpeaking).toBe(false);
    s = reduceServerMessage(s, { type: "user_speaking", session_id: "s1", speaking: true });
    expect(s.userSpeaking).toBe(true);
    s = reduceServerMessage(s, { type: "session_disconnected" });
    expect(s.userSpeaking).toBe(false);
  });

  it("keeps pushed usage per session", () => {
    const s = reduceServerMessage(initialRelayState(), {
      type: "usage",
      session_id: "s1",
      usage: { model: "claude-sonnet-5-6", model_name: "Sonnet 5.6", context_window: 1000, used_tokens: 10, percentage: 1, rate_limit_5h: 40 },
    });
    expect(s.usage.s1.rate_limit_5h).toBe(40);
  });

  it("closes a permission card answered in the terminal", () => {
    let s = connected();
    s = reduceServerMessage(s, {
      type: "transcript", speaker: "permission", text: "Permission requested for Write", session_id: "s1", ts: 1,
      permission: { tool_name: "Write", request_id: "r1" },
    });
    s = reduceServerMessage(s, { type: "permission_resolved", session_id: "s1", request_id: "r1", decision: "terminal" });
    expect(s.transcripts.s1[0].permissionAnswered).toBe("elsewhere");
  });

  it("marks a question answered with the chosen label", () => {
    let s = connected();
    s = reduceServerMessage(s, {
      type: "transcript", speaker: "question", text: "Color?", session_id: "s1", ts: 1,
      question: { question: "Color?", options: [{ label: "Red" }, { label: "Blue" }], tool_use_id: "t1" },
    });
    s = reduceServerMessage(s, { type: "question_resolved", session_id: "s1", tool_use_id: "t1", answers: { "Color?": "Blue" } });
    expect(s.transcripts.s1[0].answered).toEqual({ optionIndex: 1, label: "Blue" });
  });
});

describe("sessionCan", () => {
  it("allows everything when the relay sends no list", () => {
    expect(sessionCan({}, "kill")).toBe(true);
  });
  it("follows the relay's list", () => {
    expect(sessionCan({ capabilities: ["prompt"] }, "kill")).toBe(false);
    expect(sessionCan({ capabilities: ["prompt"] }, "prompt")).toBe(true);
  });
});

describe("files and images", () => {
  const item = { url: "/api/media/" + "a".repeat(32) + ".png", name: "shot.png", mime: "image/png", size: 3, kind: "image" };

  it("keeps the files of a media entry, live and replayed", () => {
    const msg = { type: "transcript", speaker: "media", text: "A shot", session_id: "s1", ts: 1, media: [item] };
    const live = reduceServerMessage(initialRelayState(), msg as never);
    expect(live.transcripts.s1[0]).toMatchObject({ speaker: "media", text: "A shot", media: [item] });
    const replayed = reduceServerMessage(initialRelayState(), { type: "transcript_sync", session_id: "s1", entries: [msg] } as never);
    expect(replayed.transcripts.s1[0].media).toEqual([item]);
  });
});
