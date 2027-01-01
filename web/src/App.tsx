import { lazy, Suspense, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { sessionCan } from "@vmux/client";
import { useRelay } from "./hooks/useRelay";
import { useLiveKit } from "./hooks/useLiveKit";
import {
  useChime,
  playNotificationChime,
  playDisconnectChime,
} from "./hooks/useChime";
import { useSettings } from "./hooks/useSettings";
import { useTheme } from "./hooks/useTheme";
import { useAuth } from "./hooks/useAuth";
import { SessionList } from "./components/SessionList/SessionList";
import { useSortedSessions } from "./hooks/useSortedSessions";
import { useSessionKeyboardNav } from "./hooks/useSessionKeyboardNav";
import { Transcript } from "./components/Transcript/Transcript";
import { StatusBar } from "./components/StatusBar/StatusBar";
import { Settings } from "./components/Settings/Settings";
import { ParticleNetwork } from "./components/ParticleNetwork/ParticleNetwork";
import { Header } from "./components/Header/Header";
import { PairScreen } from "./components/PairScreen/PairScreen";
import { TerminalOverlay } from "./components/TerminalOverlay/TerminalOverlay";
import { ContextBar } from "./components/ContextBar/ContextBar";
import { useContextUsage } from "./hooks/useContextUsage";
import { VoiceMachineProvider } from "./contexts/VoiceMachine";
import { useKeepAwake } from "./hooks/useKeepAwake";
import { embed } from "./embed";
import styles from "./App.module.scss";

// Lazy-load VoiceControls (pulls in heavy livekit-client bundle)
const VoiceControls = lazy(() =>
  import("./components/VoiceControls/VoiceControls").then((m) => ({
    default: m.VoiceControls,
  })),
);

function InsecureContextBanner() {
  const origin = window.location.origin;
  const [copied, setCopied] = useState(false);

  const copy = () => {
    navigator.clipboard?.writeText(origin).then(() => {
      setCopied(true);
      setTimeout(() => setCopied(false), 2000);
    });
  };

  return (
    <div
      style={{
        width: "100%",
        background: "rgba(255, 180, 0, 0.12)",
        border: "1px solid rgba(255, 180, 0, 0.3)",
        borderRadius: "8px",
        padding: "0.75rem 1rem",
        fontSize: "0.8rem",
        color: "rgba(255, 220, 100, 0.9)",
        lineHeight: "1.5",
        userSelect: "text",
      }}
    >
      <strong style={{ display: "block", marginBottom: "0.25rem" }}>
        ⚠ Microphone unavailable over HTTP
      </strong>
      Browsers block mic access on non-HTTPS connections. To enable:
      <ol style={{ margin: "0.4rem 0 0.4rem 1.2rem", padding: 0 }}>
        <li>
          Open{" "}
          <code style={{ userSelect: "all" }}>
            chrome://flags/#unsafely-treat-insecure-origin-as-secure
          </code>{" "}
          in Chrome
        </li>
        <li>
          Add this URL to the allowlist:&nbsp;
          <code style={{ userSelect: "all" }}>{origin}</code>
          {navigator.clipboard && (
            <button
              onClick={copy}
              style={{
                marginLeft: "0.4rem",
                background: "rgba(255,180,0,0.15)",
                border: "1px solid rgba(255,180,0,0.3)",
                borderRadius: "4px",
                color: "inherit",
                cursor: "pointer",
                fontSize: "0.75rem",
                padding: "0 0.4rem",
              }}
            >
              {copied ? "✓" : "copy"}
            </button>
          )}
        </li>
        <li>Relaunch Chrome and reload this page</li>
      </ol>
    </div>
  );
}

export default function App() {
  const auth = useAuth();
  const relay = useRelay(auth.authenticated);
  const livekit = useLiveKit();
  // Bridge sessions push usage live; others are polled.
  const polledUsage = useContextUsage(relay.connectedSessionId);
  const contextUsage =
    (relay.connectedSessionId ? (relay.usage[relay.connectedSessionId] as typeof polledUsage) : null) ?? polledUsage;
  const { settings, updateSettings } = useSettings();
  // Lifted mic mode: source of truth shared with VoiceBar visualizer and
  // useChime so chime gating reflects the actual user-listening state,
  // not just autoListen which can be transiently toggled mid-turn.
  const [micMode, setMicMode] = useState<import("./types/micMode").MicMode>(
    settings.autoListen ? "active" : "muted",
  );
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [terminalOpen, setTerminalOpen] = useState(false);
  // Increments each time the connected session gets a new user transcript,
  // i.e. the user's utterance committed.  Feeds the voice state machine so a
  // talk-over override clears the moment the spoken input is captured.
  const userCommitSeq = relay.transcript.filter((e) => e.speaker === "user").length;
  // Stable callback so memoized children (e.g. Transcript's EntryRow) can
  // skip re-renders when nothing else changes.  Inline arrow fns get a new
  // identity every render and defeat React.memo.
  const handleCaptureTerminal = useCallback(() => setTerminalOpen(true), []);
  // Hand-started sessions have no tmux pane vmux can show.
  const connectedSession = relay.sessions.find((s) => s.session_id === relay.connectedSessionId);
  const terminalAvailable = sessionCan(connectedSession, "terminal");
  const particleAnalyserRef = useRef<AnalyserNode | null>(null);
  const [sessionsExpanded, setSessionsExpanded] = useState(
    !relay.connectedSessionId,
  );
  // --- Unread message tracking (in-memory only) ---
  const [unreadSessions, setUnreadSessions] = useState<Set<string>>(new Set());
  const prevTranscriptLengths = useRef<Record<string, number>>({});

  // Track new transcript entries arriving in non-viewed sessions
  useEffect(() => {
    const currentLengths: Record<string, number> = {};
    for (const [sid, entries] of Object.entries(relay.transcripts)) {
      currentLengths[sid] = entries.length;
    }
    // Compare with previous lengths to detect new messages
    for (const [sid, len] of Object.entries(currentLengths)) {
      const prevLen = prevTranscriptLengths.current[sid] ?? 0;
      if (len > prevLen && sid !== relay.connectedSessionId) {
        // Check if any new entry is from user/claude (not system/activity)
        const newEntries = relay.transcripts[sid]?.slice(prevLen) ?? [];
        const hasContent = newEntries.some(
          (e) =>
            e.speaker === "user" ||
            e.speaker === "claude" ||
            e.speaker === "code" ||
            e.speaker === "media",
        );
        if (hasContent) {
          setUnreadSessions((prev) => {
            if (prev.has(sid)) return prev;
            const next = new Set(prev);
            next.add(sid);
            return next;
          });
        }
      }
    }
    prevTranscriptLengths.current = currentLengths;
  }, [relay.transcripts, relay.connectedSessionId]);

  // Clear unread when switching to a session
  useEffect(() => {
    if (relay.connectedSessionId) {
      setUnreadSessions((prev) => {
        if (!prev.has(relay.connectedSessionId!)) return prev;
        const next = new Set(prev);
        next.delete(relay.connectedSessionId!);
        return next;
      });
    }
  }, [relay.connectedSessionId]);

  const clearUnread = useCallback((sessionId: string) => {
    setUnreadSessions((prev) => {
      if (!prev.has(sessionId)) return prev;
      const next = new Set(prev);
      next.delete(sessionId);
      return next;
    });
  }, []);

  const listedSessions = useMemo(
    () => (settings.showOtherSessions ? relay.sessions : relay.sessions.filter((s) => s.managed)),
    [relay.sessions, settings.showOtherSessions],
  );
  const sortedSessions = useSortedSessions(
    listedSessions,
    relay.connectedSessionId,
    unreadSessions,
  );

  const connectAndClearUnread = useCallback(
    (sessionId: string) => {
      clearUnread(sessionId);
      relay.connectSession(sessionId);
    },
    [clearUnread, relay.connectSession],
  );

  useSessionKeyboardNav(sortedSessions, relay.connectedSessionId, unreadSessions, connectAndClearUnread);

  useChime(relay.agentStatus, micMode === "active");
  useTheme(settings.theme);
  useKeepAwake(settings.keepAwake && micMode !== "muted");

  // Play notification chime when a new online session appears
  const prevOnlineIds = useRef<Set<string>>(new Set());
  useEffect(() => {
    const currentIds = new Set(
      relay.sessions
        .filter((s) => s.online && s.session_id)
        .map((s) => s.session_id!),
    );
    const isNew = [...currentIds].some((id) => !prevOnlineIds.current.has(id));
    const isGone = [...prevOnlineIds.current].some((id) => !currentIds.has(id));
    // Only chime if we had sessions before (skip initial load).  Embed mode
    // is locked to one session, so other sessions coming and going is noise.
    if (prevOnlineIds.current.size > 0 && !embed.lockedSessionId) {
      if (isNew) playNotificationChime();
      if (isGone) playDisconnectChime();
    }
    prevOnlineIds.current = currentIds;
  }, [relay.sessions]);

  // Server "silence detected" signal — handled inside MicControls so it
  // can route back to "wake" instead of "muted" when the user entered the
  // turn via the wake word.

  // Auto-collapse session list when connected, expand when disconnected
  useEffect(() => {
    setSessionsExpanded((prev) => {
      const shouldExpand = !relay.connectedSessionId;
      return prev === shouldExpand ? prev : shouldExpand;
    });
  }, [relay.connectedSessionId]);

  // Track which room we've requested a token for to avoid re-fetching
  const pendingRoom = useRef<string | null>(null);
  const prevSessionId = useRef<string | null>(null);

  // Fetch LiveKit token for the connected session's room
  useEffect(() => {
    const sessionChanged = relay.connectedSessionId !== prevSessionId.current;
    prevSessionId.current = relay.connectedSessionId;

    if (!relay.connectedSessionId) {
      if (sessionChanged && livekit.token) {
        pendingRoom.current = null;
        livekit.resetToken();
      }
      return;
    }
    const session = relay.sessions.find(
      (s) => s.session_id === relay.connectedSessionId,
    );
    if (!session) return;

    const targetRoom = session.room_name;

    if (livekit.room === targetRoom || pendingRoom.current === targetRoom)
      return;

    pendingRoom.current = targetRoom;
    livekit.resetToken();
    livekit.fetchToken(targetRoom);
  }, [
    relay.connectedSessionId,
    relay.sessions,
    livekit.room,
    livekit.token,
    livekit.fetchToken,
    livekit.resetToken,
  ]);

  // Show nothing while checking auth status
  if (!auth.checked) return null;

  // Auth gate: show pairing screen if auth is enabled and not authenticated
  if (auth.authEnabled && !auth.authenticated) {
    return (
      <>
        {settings.showParticles && <ParticleNetwork />}
        <PairScreen onPair={auth.pairDevice} />
      </>
    );
  }

  return (
    <VoiceMachineProvider
      agentState={relay.agentStatus.state}
      posture={micMode}
      userCommitSeq={userCommitSeq}
      userSpeaking={relay.userSpeaking}
    >
      {settings.showParticles && (
        <ParticleNetwork
          sessionId={relay.connectedSessionId}
          hueOverride={
            relay.sessions.find((s) => s.session_id === relay.connectedSessionId)
              ?.hue_override
          }
          analyserRef={particleAnalyserRef}
          audioReactive={settings.audioReactiveParticles}
        />
      )}
      <div className={styles.Layout}>
        <Header
          onSettingsOpen={() => setSettingsOpen(true)}
          showTitle={settings.showTitle}
        />

        {!embed.lockedSessionId && (
          <SessionList
            sessions={sortedSessions}
            connectedSessionId={relay.connectedSessionId}
            connectedSessionName={relay.connectedSessionName}
            expanded={sessionsExpanded}
            unreadSessions={unreadSessions}
            onToggleExpanded={() => setSessionsExpanded((e) => !e)}
            onConnect={connectAndClearUnread}
            onDisconnect={relay.disconnectSession}
            onClearTranscript={relay.clearTranscript}
            onRemoveSession={relay.removeSession}
            onRenameSession={relay.renameSession}
            onRecolorSession={relay.recolorSession}
            onSetSessionVoice={relay.setSessionVoice}
            onSpawnSession={relay.spawnSession}
            onKillSession={relay.killSession}
            onRestartSession={relay.restartSession}
            onHardInterrupt={relay.hardInterruptSession}
            onClearContext={relay.clearContextSession}
            onCompact={relay.compactSession}
          />
        )}

        {relay.connectedSessionId && !embed.hideTranscript && (
          <Transcript
            entries={relay.transcript}
            tasks={relay.tasks}
            prs={relay.prs}
            cwd={
              relay.sessions.find(
                (s) => s.session_id === relay.connectedSessionId,
              )?.cwd
            }
            sessionId={relay.connectedSessionId}
            hueOverride={
              relay.sessions.find(
                (s) => s.session_id === relay.connectedSessionId,
              )?.hue_override
            }
            onSendText={relay.sendTextMessage}
            onAnswerQuestion={relay.answerQuestion}
            onAnswerPermission={relay.answerPermission}
            onCaptureTerminal={terminalAvailable ? handleCaptureTerminal : undefined}
          />
        )}

        <TerminalOverlay
          open={terminalOpen}
          onClose={() => setTerminalOpen(false)}
          onSendKeys={relay.sendTerminalKeys}
          onSendSpecialKey={relay.sendTerminalSpecialKey}
          onStartStream={relay.startTerminalStream}
          onStopStream={relay.stopTerminalStream}
          onSetTerminalDataCallback={relay.setTerminalDataCallback}
          onResizePane={relay.sendTerminalResize}
        />

        {relay.connectedSessionId && !navigator.mediaDevices && (
          <InsecureContextBanner />
        )}

        {relay.connectedSessionId &&
          livekit.token &&
          livekit.url &&
          navigator.mediaDevices && (
            <Suspense fallback={null}>
              <VoiceControls
                token={livekit.token}
                serverUrl={livekit.url}
                sessionId={relay.connectedSessionId}
                hueOverride={
                  relay.sessions.find(
                    (s) => s.session_id === relay.connectedSessionId,
                  )?.hue_override
                }
                agentStatus={relay.agentStatus}
                autoListen={settings.autoListen}
                speakerMuted={settings.speakerMuted}
                showStatusPill={settings.showStatusPill}
                wakeWordEnabled={settings.wakeWordEnabled}
                wakeWordChime={settings.wakeWordChime}
                wakeWordPhrase={settings.wakeWordPhrase}
                wakeWordThreshold={settings.wakeWordThresholds[settings.wakeWordPhrase]}
                wakeWordDebug={settings.wakeWordDebug}
                micMode={micMode}
                setMicMode={setMicMode}
                disableAutoListenSeq={relay.disableAutoListenSeq}
                onAutoListenChange={(v) => updateSettings({ autoListen: v })}
                onSpeakerMutedChange={(v) =>
                  updateSettings({ speakerMuted: v })
                }
                onConnected={() => livekit.setConnected(true)}
                onDisconnected={() => livekit.setConnected(false)}
                onInterrupt={() => {
                  // Talk-over: stop Claude's TTS AND put the relay back into
                  // listening so it captures the user's speech (during Claude's
                  // turn the relay otherwise ignores the mic).  interruptAgent
                  // cancels the TTS, drains queued chunks, and hands the turn
                  // to the user without killing Claude's background process.
                  relay.interruptAgent();
                  if (relay.connectedSessionId) {
                    relay.cancelTts(relay.connectedSessionId);
                  }
                }}
                onTerminalOpen={terminalAvailable ? () => setTerminalOpen(true) : undefined}
                particleAnalyserRef={particleAnalyserRef}
              />
            </Suspense>
          )}

        {settings.showContextBar && (
          <ContextBar
            usage={contextUsage}
            sessionId={relay.connectedSessionId}
            alwaysShow
            fields={settings.contextBarFields}
            onChangeModel={
              relay.connectedSessionId
                ? (model) => relay.changeModel(relay.connectedSessionId!, model)
                : undefined
            }
            effortLevel={(contextUsage?.effort as typeof settings.effortLevel | undefined) ?? settings.effortLevel}
            onChangeEffort={
              relay.connectedSessionId
                ? async (level) => {
                    const ok = await relay.changeEffort(
                      relay.connectedSessionId!,
                      level,
                    );
                    if (ok) updateSettings({ effortLevel: level });
                  }
                : undefined
            }
          />
        )}

        <StatusBar
          relayStatus={relay.status}
          livekitConnected={livekit.isConnected}
          claudeConnected={!!relay.connectedSessionId}
        />

        <Settings
          open={settingsOpen}
          onClose={() => setSettingsOpen(false)}
          settings={settings}
          onUpdate={updateSettings}
          authEnabled={auth.authEnabled}
          devices={auth.devices}
          connectedClients={
            relay.sessions.find(
              (s) => s.session_id === relay.connectedSessionId,
            )?.connected_clients
          }
          onGenerateCode={auth.generateCode}
          onRevokeDevice={auth.revokeDevice}
          onRespawnAllSessions={relay.restartAllSessions}
        />
      </div>
    </VoiceMachineProvider>
  );
}
