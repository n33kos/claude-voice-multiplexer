// The vmux bridge: runs inside each Claude Code session and connects it to the
// relay server. It reports what happens in the session (Claude's replies, tool
// activity, permission prompts, questions, usage) to
//   POST {relay}/api/bridge/{session}/events
// and long-polls
//   GET  {relay}/api/bridge/{session}/commands
// for what the relay wants done here: the user's words as a prompt, a slash
// command, a model change, an interrupt, an answer to a prompt or question.
//
// It replaces the old shell hooks, the MCP server, the statusline scraping and
// the daemon's tmux keystrokes.

import { atom, read, update } from 'claude-code'
import type { EngineInterface, Register } from 'claude-code'

import type { PendingAsk } from '../types'

const PLUGIN = 'voice-multiplexer'
const pendingAtom = atom({ plugin: 'voice-multiplexer', key: 'pending' } as const, null as PendingAsk | null)

const VOICE_INSTRUCTIONS = `You are being driven through Voice Multiplexer — replies are spoken aloud after each turn. Optimize for the ear:

- Default to short, conversational prose. One or two sentences when you can.
- Skip preamble ("Great question!", "Sure, I'll do that for you"). Just answer.
- Save bullets, headers, tables for when the user explicitly asks for structure or you're showing code, diffs, or data via relay_code_block.
- For long answers: give a one-line summary, then offer to expand if they want more.
- Don't volunteer big code dumps unless asked — narrate intent, render code only when it earns its space.
- Markdown is fine when it carries meaning; avoid it when it'd just narrate longer.`

const VOICE_REMINDER =
  "Voice mode. Keep replies short and conversational — one or two sentences when possible. No bullets, headers, or tables unless asked or you're rendering code/data. Skip preamble."

const MAX_RESULT_LINES = 200
const MAX_RESULT_CHARS = 8000
const PR_URL = /https:\/\/github\.com\/[^/\s]+\/[^/\s]+\/pull\/([0-9]+)/

type Event = { type: string; [key: string]: unknown }
type Command = { seq: number; type: string; [key: string]: any }
type QuestionWait = {
  count: number
  answers: Record<number, string>
  resolve: (answers: Record<number, string>) => void
}

// One bridge per session. Module variables start over on a reload, which
// re-runs session.start and so re-registers.
const bridge = {
  relay: 'http://127.0.0.1:3100',
  connectUnmanaged: true,
  secret: '',
  sessionId: '',
  bridgeId: '',
  managed: '',
  registered: false,
  stopped: false,
  clients: 0,
  after: 0,
  queue: [] as Event[],
  flushing: false,
  polling: false,
  turnId: '',
  instructed: false,
  lastUsage: '',
  effort: null as string | null,
}

// Permission prompts held open for the web app: request id → resolver.
const permissionWaits = new Map<string, (choice: string) => void>()
// Tools the user allowed for the rest of the session from the web app.
const allowedForSession = new Set<string>()
// AskUserQuestion calls waiting on the web app: tool_use_id → answers so far.
const questionWaits = new Map<string, QuestionWait>()
// Agent tool calls not yet matched to the SubagentStart that follows them.
const spawning: { type: string; description: string }[] = []
// Subagents announced at SubagentStart: agent id → label. Internal agents the
// engine runs on its own never start through the Agent tool and stay quiet.
const announced = new Map<string, string>()

// ---------------------------------------------------------------------------
// Transport

function newId(): string {
  return Math.random().toString(36).slice(2) + Math.random().toString(36).slice(2)
}

function headers(): Record<string, string> {
  return { 'Content-Type': 'application/json', 'X-Daemon-Secret': bridge.secret }
}

async function connect($: EngineInterface): Promise<void> {
  const home = (await $.env.get('HOME')) ?? ''
  try {
    bridge.secret = (await $.fs.read(`${home}/.claude/voice-multiplexer/daemon.secret`)).trim()
  } catch {
    return // vmux isn't installed here
  }
  bridge.managed = (await $.env.get('VMUX_MANAGED')) ?? ''
  if (!bridge.managed && !bridge.connectUnmanaged) return

  bridge.bridgeId = newId()
  bridge.stopped = false
  if (await registerBridge($)) {
    await refreshInfo($)
    await reportUsage($)
    if (!bridge.polling) void pollLoop($)
  }
}

async function registerBridge($: EngineInterface): Promise<boolean> {
  const cwd = await $.session.cwd()
  const model = await $.session.model()
  const { options } = await modelChoices($)
  try {
    const res = await $.http.fetch(`${bridge.relay}/api/bridge/register`, {
      method: 'POST',
      headers: headers(),
      timeoutMs: 5000,
      body: JSON.stringify({
        cwd,
        bridge_id: bridge.bridgeId,
        managed: bridge.managed || null,
        in_tmux: Boolean(await $.env.get('TMUX')),
        model,
        model_options: options,
      }),
    })
    if (res.status === 409) {
      // vmux already runs a session in this folder: stay out of its way.
      bridge.stopped = true
      return false
    }
    if (!res.ok) return false
    const body = JSON.parse(res.text)
    bridge.sessionId = body.session_id
    bridge.clients = body.clients ?? 0
    // A fresh queue on the relay restarts numbering; the same one keeps it,
    // so commands already run aren't run again.
    if (body.fresh !== false) bridge.after = 0
    bridge.registered = true
    return true
  } catch {
    return false
  }
}

function emit($: EngineInterface, event: Event): void {
  if (!bridge.registered || bridge.stopped) return
  bridge.queue.push(event)
  if (bridge.queue.length > 500) bridge.queue.splice(0, bridge.queue.length - 500)
  if (!bridge.flushing) void flush($)
}

async function flush($: EngineInterface): Promise<void> {
  bridge.flushing = true
  try {
    let failures = 0
    while (bridge.queue.length && !bridge.stopped) {
      const batch = bridge.queue.slice(0, 50)
      let res
      try {
        res = await $.http.fetch(`${bridge.relay}/api/bridge/${bridge.sessionId}/events`, {
          method: 'POST',
          headers: headers(),
          timeoutMs: 10000,
          body: JSON.stringify({ bridge_id: bridge.bridgeId, events: batch }),
        })
      } catch {
        res = null
      }
      if (res?.ok) {
        bridge.queue.splice(0, batch.length)
        failures = 0
        continue
      }
      if (res?.status === 409) {
        const body = safeJson(res.text)
        if (body.superseded) {
          stop()
          return
        }
        await registerBridge($)
      }
      failures += 1
      if (failures > 5) {
        // The relay is down: drop what can't be delivered, keep the session quiet.
        bridge.queue.length = 0
        return
      }
      await $.clock.sleep(1000 * failures)
    }
  } finally {
    bridge.flushing = false
  }
}

function safeJson(text: string): any {
  try {
    return JSON.parse(text)
  } catch {
    return {}
  }
}

function stop(): void {
  bridge.stopped = true
  bridge.registered = false
  bridge.queue.length = 0
  for (const resolve of permissionWaits.values()) resolve('terminal')
  permissionWaits.clear()
}

async function pollLoop($: EngineInterface): Promise<void> {
  bridge.polling = true
  try {
    while (!bridge.stopped) {
      if (!bridge.registered) {
        if (!(await registerBridge($))) {
          if (bridge.stopped) return
          await $.clock.sleep(5000)
          continue
        }
        await refreshInfo($)
        await reportUsage($)
      }
      let body: any
      try {
        const res = await $.http.fetch(
          `${bridge.relay}/api/bridge/${bridge.sessionId}/commands?bridge_id=${bridge.bridgeId}&after=${bridge.after}`,
          { headers: headers(), timeoutMs: 40000 },
        )
        body = res.ok ? JSON.parse(res.text) : null
      } catch {
        body = null
      }
      if (!body) {
        bridge.registered = false
        await $.clock.sleep(3000)
        continue
      }
      if (body.superseded) {
        stop()
        return
      }
      if (body.reregister) {
        bridge.registered = false
        continue
      }
      for (const command of body.commands as Command[]) {
        bridge.after = Math.max(bridge.after, command.seq)
        try {
          await runCommand($, command)
        } catch (err) {
          emit($, { type: 'notify', message: `Couldn't run ${command.type}: ${String(err)}` })
        }
      }
    }
  } finally {
    bridge.polling = false
  }
}

// ---------------------------------------------------------------------------
// Commands from the relay

async function runCommand($: EngineInterface, c: Command): Promise<void> {
  switch (c.type) {
    case 'prompt':
      await $.prompt.submit({ text: c.text, asUser: true, wait: false })
      return
    case 'abort':
      if (bridge.turnId) await $.turn.abort({ turnId: bridge.turnId })
      return
    case 'config':
      await $.config.set({ key: c.key, value: c.value })
      await refreshInfo($)
      return
    case 'command':
      await $.command.run({ command: c.name, args: c.args ?? '' })
      if (c.name === 'effort' && c.args) bridge.effort = String(c.args)
      await refreshInfo($)
      return
    case 'permission.answer':
      permissionWaits.get(c.request_id)?.(c.choice)
      return
    case 'question.answer':
      answerQuestion(c.tool_use_id, c.question_index ?? 0, c.label ?? '')
      return
    case 'clients':
      bridge.clients = c.count ?? 0
      return
  }
}

function answerQuestion(toolUseId: string, index: number, label: string): void {
  const wait = questionWaits.get(toolUseId) ?? [...questionWaits.values()][0]
  if (!wait || !label) return
  wait.answers[index] = label
  if (Object.keys(wait.answers).length >= wait.count) wait.resolve(wait.answers)
}

// ---------------------------------------------------------------------------
// Session facts

async function modelChoices($: EngineInterface): Promise<{ options: string[]; effort: string | null }> {
  const rows = await $.config.list()
  const model = rows.find(r => r.key === 'model')
  const effort = rows.find(r => r.key === 'effort' || r.key === 'effortLevel')
  return {
    options: ((model as any)?.options ?? []).map(String),
    effort: effort?.value != null ? String(effort.value) : bridge.effort,
  }
}

async function refreshInfo($: EngineInterface): Promise<void> {
  const { options, effort } = await modelChoices($)
  emit($, { type: 'info', model: await $.session.model(), model_options: options, effort })
}

async function reportUsage($: EngineInterface): Promise<void> {
  const u = await $.session.usage()
  sendUsage($, u)
}

function sendUsage($: EngineInterface, u: any): void {
  const usage = { context: u.context, rateLimits: u.rateLimits, cost: u.cost }
  const key = JSON.stringify(usage)
  if (key === bridge.lastUsage) return
  bridge.lastUsage = key
  emit($, { type: 'usage', ...usage })
}

// ---------------------------------------------------------------------------
// Describing tool calls

function basename(path: unknown): string {
  return String(path ?? '').split('/').pop() ?? ''
}

function activityFor(tool: string, input: any): string {
  const cut = (s: unknown) => String(s ?? '').slice(0, 80)
  switch (tool) {
    case 'Bash':
      return `Running Bash: ${cut(input.description || input.command)}`
    case 'Read':
      return `Reading ${basename(input.file_path)}`
    case 'Edit':
    case 'MultiEdit':
      return `Editing ${basename(input.file_path)}`
    case 'Write':
      return `Writing ${basename(input.file_path)}`
    case 'Grep':
      return `Searching for: ${cut(input.pattern)}`
    case 'Glob':
      return `Finding files: ${cut(input.pattern)}`
    case 'WebFetch':
      return `Fetching ${cut(input.url)}`
    case 'WebSearch':
      return `Searching web: ${cut(input.query)}`
    case 'TaskCreate':
    case 'TaskUpdate':
    case 'TodoWrite':
      return 'Updating tasks'
    default: {
      const own = TOOLS.find(t => tool === `mcp__${PLUGIN}__${t.name}`)
      return own ? own.title : tool
    }
  }
}

function permissionSummary(tool: string, input: any): string {
  switch (tool) {
    case 'Bash':
      return String(input.command ?? '').slice(0, 200)
    case 'Read':
    case 'Edit':
    case 'MultiEdit':
    case 'Write':
    case 'NotebookEdit':
      return String(input.file_path ?? input.notebook_path ?? '')
    case 'Grep':
    case 'Glob':
      return String(input.pattern ?? '')
    case 'WebFetch':
      return String(input.url ?? '')
    case 'WebSearch':
      return String(input.query ?? '')
    case 'Agent':
    case 'Task':
      return String(input.description ?? '')
    case 'Skill':
      return `${input.skill ?? ''}${input.args ? `: ${input.args}` : ''}`
    default:
      return ''
  }
}

function resultText(tool: string, r: any): string {
  const result = r?.result
  if (tool === 'Bash' && result && typeof result === 'object') {
    let text = String(result.stdout ?? '')
    if (result.stderr) text += `\n--- stderr ---\n${result.stderr}`
    if (result.interrupted) text += '\n[interrupted]'
    return text
  }
  if (typeof result === 'string') return result
  if (typeof r?.text === 'string') return r.text
  if (typeof r?.deny === 'string') return r.deny
  try {
    return JSON.stringify(result, null, 2) ?? ''
  } catch {
    return ''
  }
}

function truncate(text: string): { text: string; lines: number; truncated: boolean } {
  const lines = text.split('\n')
  let out = lines.slice(0, MAX_RESULT_LINES).join('\n')
  let truncated = lines.length > MAX_RESULT_LINES
  if (out.length > MAX_RESULT_CHARS) {
    out = out.slice(0, MAX_RESULT_CHARS)
    truncated = true
  }
  return { text: out, lines: lines.length, truncated }
}

function spokenQuestions(questions: any[]): string {
  return questions
    .map((q, i) => {
      const options = (q.options ?? []).map((o: any) => o.label).join(', ')
      const prefix = questions.length > 1 ? `Question ${i + 1} of ${questions.length}: ` : ''
      return `${prefix}${q.question} Options are: ${options}.`
    })
    .join(' ')
}

// ---------------------------------------------------------------------------
// Permission prompts

async function askRemotely($: EngineInterface, tool: string, input: unknown, signal: AbortSignal): Promise<string> {
  const requestId = newId()
  const summary = permissionSummary(tool, input)
  const choice = new Promise<string>(resolve => {
    permissionWaits.set(requestId, resolve)
    // The call was abandoned (interrupted, or answered elsewhere): let go.
    signal.addEventListener('abort', () => resolve('abandoned'), { once: true })
  })
  await update($, pendingAtom, () => ({ requestId, tool, summary }))
  emit($, {
    type: 'permission.ask',
    request_id: requestId,
    tool_name: tool,
    summary,
    spoken: `Claude needs permission to use ${tool}. Check the web app to approve or deny.`,
  })
  // Wait on the relay, not on the promise alone: a hook's own waiting counts
  // against its few seconds, while time spent in a `$` call doesn't.
  let answer: string | null = null
  while (answer === null) {
    const next = await Promise.race([
      choice.then(c => ({ local: c })),
      waitForAnswer($, requestId).then(c => ({ remote: c })),
    ])
    if ('local' in next) answer = next.local
    else if (next.remote !== undefined) answer = next.remote
  }
  permissionWaits.delete(requestId)
  await update($, pendingAtom, p => (p?.requestId === requestId ? null : p))
  emit($, { type: 'permission.resolved', request_id: requestId, decision: answer })
  return answer
}

/** One long-poll for the web app's answer: a choice, undefined (ask again), or 'terminal' when the relay is gone. */
async function waitForAnswer($: EngineInterface, requestId: string): Promise<string | undefined> {
  try {
    const res = await $.http.fetch(`${bridge.relay}/api/bridge/${bridge.sessionId}/permission/${requestId}`, {
      headers: headers(),
      timeoutMs: 60000,
    })
    if (!res.ok) return 'terminal'
    const choice = safeJson(res.text).choice
    return typeof choice === 'string' && choice ? choice : undefined
  } catch {
    return 'terminal'
  }
}

async function answerFromBand($: EngineInterface, requestId: string, choice: string): Promise<void> {
  permissionWaits.get(requestId)?.(choice)
  await update($, pendingAtom, p => (p?.requestId === requestId ? null : p))
}

// ---------------------------------------------------------------------------
// Tools Claude can call

const TOOLS = [
  {
    name: 'relay_code_block',
    title: 'Show code',
    isReadOnly: true,
    description:
      'Show a code block in the vmux web transcript (not spoken). Use for code, diffs or data the user should see rather than hear.',
    inputSchema: {
      type: 'object',
      properties: {
        code: { type: 'string' },
        filename: { type: 'string' },
        language: { type: 'string' },
      },
      required: ['code'],
    },
  },
  {
    name: 'relay_image',
    title: 'Show image',
    isReadOnly: true,
    description: 'Show a local image (JPEG, PNG, GIF, WebP, SVG, BMP) in the vmux web transcript.',
    inputSchema: {
      type: 'object',
      properties: { file_path: { type: 'string', description: 'Absolute path to the image' } },
      required: ['file_path'],
    },
  },
  {
    name: 'relay_file',
    title: 'Show file',
    isReadOnly: true,
    description:
      "Show a file's contents in the vmux web transcript with syntax highlighting, without reading it into the conversation.",
    inputSchema: {
      type: 'object',
      properties: {
        file_path: { type: 'string', description: 'Absolute path to the file' },
        read_aloud: { type: 'boolean', description: 'Also speak it (default false)' },
      },
      required: ['file_path'],
    },
  },
  {
    name: 'generate_auth_code',
    title: 'Pairing code',
    description: 'Generate a one-time pairing code for authorizing a new device in the vmux web app.',
    inputSchema: { type: 'object', properties: {} },
  },
]

async function registerTools($: EngineInterface): Promise<void> {
  for (const tool of TOOLS) {
    try {
      await $.tool.register(tool as any)
    } catch {
      // registered already (a reload)
    }
  }
}

async function runTool($: EngineInterface, name: string, input: any): Promise<string> {
  if (!bridge.registered) return 'vmux relay is not connected.'
  const cwd = await $.session.cwd()
  const abs = (p: string) => (p.startsWith('/') ? p : `${cwd}/${p}`)
  switch (name) {
    case 'relay_code_block':
      emit($, { type: 'code', code: input.code ?? '', filename: input.filename ?? '', language: input.language ?? '' })
      return 'OK'
    case 'relay_image':
      if (!(await $.fs.exists(abs(input.file_path)))) return `File not found: ${input.file_path}`
      emit($, { type: 'image', path: abs(input.file_path) })
      return `OK: ${basename(input.file_path)}`
    case 'relay_file':
      if (!(await $.fs.exists(abs(input.file_path)))) return `File not found: ${input.file_path}`
      emit($, { type: 'file', path: abs(input.file_path), read_aloud: Boolean(input.read_aloud) })
      return `OK: ${basename(input.file_path)}`
    case 'generate_auth_code': {
      const res = await $.http.fetch(`${bridge.relay}/api/auth/bridge-code`, {
        method: 'POST',
        headers: headers(),
        timeoutMs: 5000,
        body: '{}',
      })
      const body = safeJson(res.text)
      if (!body.code) return body.message ?? 'Could not generate a code.'
      return `Pairing code: ${body.code} (expires in ${body.expires_in} seconds)`
    }
  }
  return `Unknown tool ${name}`
}

// ---------------------------------------------------------------------------

export const register: Register = (on, options) => {
  const opts = (options ?? {}) as Record<string, unknown>
  if (typeof opts.relayUrl === 'string' && opts.relayUrl) bridge.relay = opts.relayUrl.replace(/\/+$/, '')
  if (typeof opts.connectUnmanaged === 'boolean') bridge.connectUnmanaged = opts.connectUnmanaged

  on('session.start', async ($, e, next) => {
    const result = await next(e)
    // A reload drops the resolvers; a band left from before can't be answered.
    await update($, pendingAtom, () => null)
    await registerTools($)
    await connect($)
    return result
  })

  on('session.end', async ($, e, next) => {
    if (e.reason !== 'clear') {
      emit($, { type: 'session.end' })
      await flush($)
      stop()
    }
    return next(e)
  })

  // --- turns and replies -------------------------------------------------

  on('turn.start', async ($, e, next) => {
    if (!e.agentId) {
      bridge.turnId = e.turnId
      emit($, { type: 'turn.start' })
    }
    return next(e)
  })

  on('turn.complete', async ($, e, next) => {
    if (!(e as any).agentId) {
      bridge.turnId = ''
      if (e.isAborted) {
        // Nobody will answer prompts for a turn that's gone.
        for (const resolve of permissionWaits.values()) resolve('deny')
      }
      emit($, { type: 'turn.complete', aborted: Boolean(e.isAborted) })
    }
    return next(e)
  })

  on('session.append', async ($, e, next) => {
    const result = await next(e)
    if (e.door === 'response' && !e.agentId && e.message.role === 'assistant') {
      const content = e.message.content as any
      const text = Array.isArray(content)
        ? content.filter((b: any) => b.type === 'text').map((b: any) => b.text).join('\n')
        : typeof content === 'string'
          ? content
          : ''
      if (text.trim()) emit($, { type: 'assistant.text', text, message_id: e.uuid })
    }
    return result
  })

  on('prompt.submit', async ($, e, next) => {
    if (!bridge.registered || e.command || e.isMeta) return next(e)
    const fromVmux = e.origin.kind === 'plugin' && (e.origin as any).name === PLUGIN
    if (!fromVmux && e.origin.kind === 'composer') emit($, { type: 'user.prompt', text: e.text })
    if (!bridge.managed && !fromVmux) return next(e)
    const context = bridge.instructed ? VOICE_REMINDER : VOICE_INSTRUCTIONS
    bridge.instructed = true
    return next({ ...e, context: [...(e.context ?? []), context] })
  })

  on('session.measure', async ($, e, next) => {
    sendUsage($, e)
    return next(e)
  })

  // --- tools ---------------------------------------------------------------

  on('tool.call', async ($, e, next) => {
    const input = e as any
    const tool = e.tool

    if (tool === 'AskUserQuestion') {
      if (!bridge.registered || bridge.clients === 0) return next(e)
      const questions = input.questions ?? []
      const toolUseId = e.tool_use_id ?? newId()
      emit($, { type: 'question.ask', tool_use_id: toolUseId, questions, spoken: spokenQuestions(questions) })
      const remote = new Promise<Record<number, string>>(resolve =>
        questionWaits.set(toolUseId, { count: questions.length, answers: {}, resolve }),
      )
      const local = next(e)
      const won = await Promise.race([
        local.then(r => ({ who: 'terminal' as const, r })),
        remote.then(a => ({ who: 'web' as const, a })),
      ])
      questionWaits.delete(toolUseId)
      if (won.who === 'terminal') {
        emit($, { type: 'question.resolved', tool_use_id: toolUseId, by: 'terminal' })
        return won.r
      }
      const answers: Record<string, string> = {}
      questions.forEach((q: any, i: number) => (answers[q.question] = won.a[i] ?? ''))
      emit($, { type: 'question.resolved', tool_use_id: toolUseId, answers, by: 'web' })
      return { result: { questions, answers } as any }
    }

    if (tool === 'Agent' || (tool as string) === 'Task') {
      spawning.push({ type: String(input.subagent_type ?? 'general-purpose'), description: String(input.description ?? '') })
      return next(e)
    }

    emit($, {
      type: 'tool.start',
      tool_name: tool,
      tool_use_id: e.tool_use_id ?? '',
      activity: activityFor(tool, input),
      agent_id: e.agentId ?? '',
    })
    const r = await next(e)
    const out = truncate(resultText(tool, r))
    emit($, {
      type: 'tool.end',
      tool_name: tool,
      tool_use_id: e.tool_use_id ?? '',
      result_text: out.text,
      lines_total: out.lines,
      truncated: out.truncated,
    })

    if (tool === 'Bash') {
      const m = out.text.match(PR_URL)
      if (m) {
        const title = String(input.command ?? '').match(/--title\s+(?:"([^"]*)"|'([^']*)')/)
        emit($, { type: 'pr', url: m[0], pr_number: Number(m[1]), title: title?.[1] ?? title?.[2] ?? '' })
      }
    }
    if (tool === 'TaskUpdate' && input.taskId) {
      emit($, { type: 'task.updated', task_id: String(input.taskId), status: input.status ?? '', subject: input.subject ?? '' })
    }
    return r
  })

  on('tool.check', async ($, e, next) => {
    const verdict = await next(e)
    // AskUserQuestion's dialog is its own prompt; the question card covers it.
    if (verdict.decision !== 'ask' || e.tool === 'AskUserQuestion') return verdict
    // vmux's own display tools only show things in the web app.
    if (e.tool.startsWith(`mcp__${PLUGIN}__relay_`)) return { decision: 'allow', reason: 'vmux display tool' } as any
    if (allowedForSession.has(e.tool)) return { decision: 'allow', reason: 'Allowed for this session from vmux' } as any
    if (!bridge.registered || bridge.clients === 0) return verdict
    const answer = await askRemotely($, e.tool, e.input, next.signal)
    if (answer === 'allow') return { decision: 'allow', reason: 'Approved from vmux' } as any
    if (answer === 'allow_always') {
      allowedForSession.add(e.tool)
      return { decision: 'allow', reason: 'Allowed for this session from vmux' } as any
    }
    if (answer === 'deny') return { decision: 'deny', reason: 'Denied from vmux' } as any
    return verdict // 'terminal': show Claude Code's own dialog
  })

  for (const tool of TOOLS) {
    on('tool.run', { tool: `mcp__${PLUGIN}__${tool.name}` as any }, async ($, e) => {
      const text = await runTool($, tool.name, e as any)
      return { result: text } as any
    })
  }

  // --- classic events: subagents, compaction, tasks -------------------------

  on('classic.SubagentStart', async ($, e, next) => {
    const spawn = spawning.shift()
    if (!spawn) return next(e)
    const label = spawn.type
    announced.set(String((e as any).agent_id ?? ''), label)
    emit($, {
      type: 'notify',
      message: spawn?.description ? `Spawning ${label}: ${spawn.description}` : `Spawning ${label}.`,
      speak: true,
      kind: 'subagent_start',
      agent_id: (e as any).agent_id ?? '',
      agent_type: label,
    })
    return next(e)
  })

  on('classic.SubagentStop', async ($, e, next) => {
    const agentId = String((e as any).agent_id ?? '')
    const label = announced.get(agentId)
    if (!label) return next(e)
    announced.delete(agentId)
    emit($, {
      type: 'notify',
      message: `${label} complete.`,
      kind: 'subagent_stop',
      agent_id: (e as any).agent_id ?? '',
      agent_type: label,
    })
    return next(e)
  })

  // The effort the turn ran at (Stop carries it; session start doesn't).
  on('classic.Stop', async ($, e, next) => {
    const level = (e as any).effort?.level
    if (level && level !== bridge.effort) {
      bridge.effort = String(level)
      await refreshInfo($)
    }
    return next(e)
  })

  on('classic.PreCompact', async ($, e, next) => {
    emit($, { type: 'notify', message: "Compacting now — I'll let you know when it's done.", speak: true, kind: 'compact' })
    return next(e)
  })

  on('classic.PostCompact', async ($, e, next) => {
    emit($, { type: 'notify', message: 'Compaction complete.', speak: true, kind: 'compact' })
    await reportUsage($)
    return next(e)
  })

  on('classic.TaskCreated', async ($, e, next) => {
    const t = e as any
    emit($, {
      type: 'task.created',
      task_id: String(t.task_id ?? t.task?.id ?? ''),
      subject: t.task_subject ?? t.task?.subject ?? t.subject ?? '',
      description: t.task_description ?? t.task?.description ?? t.description ?? '',
      teammate: t.teammate_name ?? t.team_name ?? '',
    })
    return next(e)
  })

  on('classic.TaskCompleted', async ($, e, next) => {
    const t = e as any
    emit($, {
      type: 'task.updated',
      task_id: String(t.task_id ?? t.task?.id ?? ''),
      status: 'completed',
      subject: t.task_subject ?? t.task?.subject ?? '',
    })
    return next(e)
  })

  // --- the band above the prompt while the web app holds a permission ask ---

  on('ui.render', { component: 'AbovePrompt' }, async ($, e, next) => {
    const pending = await read($, pendingAtom)
    if (!pending) return next(e)
    const { Box, Button, Text } = $.ui.resolve(e)
    const id = pending.requestId
    return (
      <Box gap="sm">
        <Text>
          vmux: allow {pending.tool}
          {pending.summary ? ` (${pending.summary.slice(0, 60)})` : ''}? Answer here or in the web app.
        </Text>
        <Button key="allow" label="Allow" onPress={() => answerFromBand($, id, 'allow')} />
        <Button key="always" label="Always" onPress={() => answerFromBand($, id, 'allow_always')} />
        <Button key="deny" label="Deny" onPress={() => answerFromBand($, id, 'deny')} />
        <Button key="dialog" label="Dialog" onPress={() => answerFromBand($, id, 'terminal')} />
      </Box>
    )
  })
}
