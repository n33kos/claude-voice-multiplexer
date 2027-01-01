/** A permission prompt the bridge holds open while the web app can answer it. */
export type PendingAsk = {
  requestId: string
  tool: string
  summary: string
}

declare module 'claude-code' {
  interface PluginState {
    'voice-multiplexer': { pending: PendingAsk | null }
  }
}
