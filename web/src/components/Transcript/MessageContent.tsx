import { useEffect, useMemo, useState } from "react";
import ReactMarkdown from "react-markdown";
import type { Components } from "react-markdown";
import remarkGfm from "remark-gfm";
import { authFetch } from "../../hooks/useAuth";
import type { MediaItem, MediaKind } from "../../../sdk/src/protocol";
import { hljs } from "./highlight";
import styles from "./Transcript.module.scss";

const MEDIA_URL = /^\/api\/media\/[0-9a-f]{32}(?:\.[a-z0-9]+)?(?:#(\w+))?$/;
const MAX_TEXT_CHARS = 200_000;

/** Check if a filename looks like a real file path (has extension or path separator). */
function isFilePath(name: string): boolean {
  return /\.[a-zA-Z0-9]+$/.test(name) || name.includes("/");
}

function resolveFilePath(filename: string, cwd?: string): string | null {
  if (!filename || !isFilePath(filename)) return null;
  if (filename.startsWith("/")) return filename;
  if (filename.startsWith("~/")) return filename;
  if (cwd) return `${cwd.replace(/\/$/, "")}/${filename}`;
  return null;
}

export function CodeBlock({ code, filename, language, cwd }: { code: string; filename?: string; language?: string; cwd?: string }) {
  const highlighted = useMemo(() => {
    if (language && hljs.getLanguage(language)) {
      return hljs.highlight(code, { language }).value;
    }
    // Auto-detect if no language specified
    const result = hljs.highlightAuto(code);
    return result.value;
  }, [code, language]);

  const absolutePath = filename ? resolveFilePath(filename, cwd) : null;
  const vscodeUrl = absolutePath ? `vscode://file${absolutePath.startsWith("/") ? "" : "/"}${absolutePath}` : null;

  return (
    <div className={styles.CodeBlockRow}>
      {filename && (
        vscodeUrl
          ? <a href={vscodeUrl} className={styles.CodeFilename}>{filename}</a>
          : <span className={styles.CodeFilename}>{filename}</span>
      )}
      <pre className={styles.CodeBlock}>
        <code className="hljs" dangerouslySetInnerHTML={{ __html: highlighted }} />
      </pre>
    </div>
  );
}

function formatSize(bytes: number): string {
  if (!bytes) return "";
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${Math.round(bytes / 1024)} KB`;
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`;
}

/** The contents of a text or markdown file, shown in a box that scrolls. */
function TextFile({ item, cwd }: { item: MediaItem; cwd?: string }) {
  const [text, setText] = useState<string | null>(null);
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    let live = true;
    authFetch(item.url)
      .then((r) => (r.ok ? r.text() : Promise.reject(new Error(String(r.status)))))
      .then((t) => live && setText(t))
      .catch(() => live && setFailed(true));
    return () => {
      live = false;
    };
  }, [item.url]);

  if (failed) return <p className={styles.MediaNote}>This file is no longer available.</p>;
  if (text === null) return <p className={styles.MediaNote}>Loading…</p>;
  const shown = text.slice(0, MAX_TEXT_CHARS);
  const suffix = item.name.split(".").pop()?.toLowerCase() ?? "";
  return (
    <div className={item.kind === "markdown" ? styles.MediaText : styles.MediaCode}>
      {item.kind === "markdown"
        ? <Markdown text={shown} cwd={cwd} />
        : <CodeBlock code={shown} language={hljs.getLanguage(suffix) ? suffix : undefined} cwd={cwd} />}
      {text.length > shown.length && <p className={styles.MediaNote}>Only the start is shown. Open the file for the rest.</p>}
    </div>
  );
}

/** One file or image Claude showed, drawn by what it is. */
export function MediaView({ item, cwd }: { item: MediaItem; cwd?: string }) {
  const [failed, setFailed] = useState(false);
  const url = item.url.split("#")[0];
  const onError = () => setFailed(true);

  let body: React.ReactNode = null;
  if (failed) body = <p className={styles.MediaNote}>This file is no longer available, or this browser can't show it.</p>;
  else if (item.kind === "image") {
    body = (
      <a href={url} target="_blank" rel="noopener noreferrer">
        <img src={url} alt={item.name} className={styles.InlineImage} onError={onError} />
      </a>
    );
  } else if (item.kind === "video") {
    body = <video src={url} controls playsInline preload="metadata" className={styles.InlineImage} onError={onError} />;
  } else if (item.kind === "audio") body = <audio src={url} controls preload="metadata" onError={onError} />;
  else if (item.kind === "html") {
    // No allow-same-origin: the page can run but can't reach this app.
    body = <iframe src={url} title={item.name} sandbox="allow-scripts allow-popups" className={styles.MediaFrame} />;
  } else if (item.kind === "markdown" || item.kind === "text") body = <TextFile item={{ ...item, url }} cwd={cwd} />;

  return (
    <div className={styles.Media}>
      <div className={styles.MediaHeader}>
        <span className={styles.MediaName}>{item.name}</span>
        {item.size > 0 && <span>{formatSize(item.size)}</span>}
        <a href={url} target="_blank" rel="noopener noreferrer" className={styles.InlineLink}>Open</a>
        <a href={url} download={item.name} className={styles.InlineLink}>Download</a>
      </div>
      {body}
    </div>
  );
}

const ALLOWED_URL = /^(https?:|data:image\/|mailto:|tel:|vscode:|#|\/|\.\/|\.\.\/)/;

/** Claude's markdown, as Claude Code writes it: GFM, fenced code, and embedded files. */
export function Markdown({ text, cwd }: { text: string; cwd?: string }) {
  const components = useMemo<Components>(() => ({
    a: ({ href, children }) => (
      <a href={href} target="_blank" rel="noopener noreferrer" className={styles.InlineLink}>
        {children}
      </a>
    ),
    // Embeds draw as blocks, which a <p> can't hold.
    p: ({ node, children }) =>
      node?.children.some((c) => c.type === "element" && c.tagName === "img")
        ? <div className={styles.MarkdownBlock}>{children}</div>
        : <p>{children}</p>,
    img: ({ src, alt }) => {
      const url = typeof src === "string" ? src : "";
      const match = MEDIA_URL.exec(url);
      if (match) {
        return <MediaView item={{ url, name: alt || "file", mime: "", size: 0, kind: (match[1] as MediaKind) || "image" }} cwd={cwd} />;
      }
      if (!/^(https?:|data:image\/)/i.test(url)) return <span className={styles.MediaNote}>[{alt || "image"}: file not found]</span>;
      return <img src={url} alt={alt} className={styles.InlineImage} />;
    },
    table: ({ children }) => <div className={styles.TableScroll}><table>{children}</table></div>,
    // A fenced block is a <pre> around a <code>; CodeBlock draws its own <pre>.
    pre: ({ node, children }) => {
      const code = node?.children[0];
      if (code?.type !== "element" || code.tagName !== "code") return <pre>{children}</pre>;
      const classes = Array.isArray(code.properties.className) ? code.properties.className.map(String) : [];
      const language = classes.find((c) => c.startsWith("language-"))?.slice("language-".length).toLowerCase();
      const source = code.children.map((c) => (c.type === "text" ? c.value : "")).join("").replace(/\n$/, "");
      return <CodeBlock code={source} language={language} cwd={cwd} />;
    },
    code: ({ children }) => <code className={styles.InlineCode}>{children}</code>,
  }), [cwd]);

  return (
    <div className={styles.Markdown}>
      <ReactMarkdown
        remarkPlugins={[remarkGfm]}
        urlTransform={(url) => (ALLOWED_URL.test((url || "").trim().toLowerCase()) ? url : "")}
        components={components}
      >
        {text}
      </ReactMarkdown>
    </div>
  );
}
