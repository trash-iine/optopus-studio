import { type ClipboardEvent, type DragEvent, type KeyboardEvent, useEffect, useRef, useState } from "react";
import Markdown from "react-markdown";
import remarkGfm from "remark-gfm";
import type { AgentChoice, ChatEntry } from "../generated/server-event";
import { IMAGE_SUFFIXES, imageUrl, isImage, MAX_MESSAGE_IMAGES } from "../images";
import { studioTitle } from "../improve";
import { readsImages, useModels } from "../models";
import { ModelPicker } from "./ModelPicker";

// A .zip is a case exported from a packaged app (docs/adr/0009).
const ACCEPT = [".csv", ".tsv", ".txt", ".xlsx", ".json", ".zip", ...IMAGE_SUFFIXES].join(",");

/** The message the agent receives: the attached files first, as its system prompt expects. */
export function withAttachments(text: string, files: string[]): string {
  if (files.length === 0) return text;
  const head = `Attached: ${files.join(", ")}`;
  return text ? `${head}\n\n${text}` : head;
}

/**
 * Whether a key press sends the message: Enter without Shift, and not the Enter that confirms an
 * IME conversion (Japanese input). Safari, and some IMEs elsewhere, end the composition before
 * that keydown, so `isComposing` is already false; its `keyCode` is still 229.
 */
export function sendsMessage(
  e: Pick<globalThis.KeyboardEvent, "key" | "shiftKey" | "isComposing" | "keyCode">,
): boolean {
  return e.key === "Enter" && !e.shiftKey && !e.isComposing && e.keyCode !== 229;
}

const AGENT_LABELS: Record<AgentChoice["name"], string> = { claude: "Claude", codex: "Codex" };

const EXAMPLES = [
  "15 都市を回る最短の巡回路を求めて",
  "4 つのジョブを 3 台の機械で、全体が最短で終わるように並べて",
  "容量 20 のナップサックに価値が最大になるように詰めて",
];

/** An attached image, small; a click opens it whole. */
function Thumbnail({ project, name }: { project: string; name: string }) {
  const url = imageUrl(project, name);
  return (
    <a href={url} target="_blank" rel="noreferrer" title={name}>
      <img className="thumbnail" src={url} alt={name} />
    </a>
  );
}

interface Props {
  project: string | null;
  chat: ChatEntry[];
  streaming: string;
  busy: boolean;
  connected: boolean;
  error: string | null;
  agent: AgentChoice["name"] | null;
  agents: AgentChoice[];
  onSend: (text: string, images: string[]) => void;
  onStop: () => void;
  onUpload: (file: File) => Promise<string>;
  onSelectAgent: (agent: AgentChoice["name"]) => void;
  /** Whether the agent may search the web, and the switch for it (docs/adr/0016). */
  webSearch: boolean;
  onSetWebSearch: (enabled: boolean) => void;
  /** The model and effort the agent runs on in this project; null for the defaults. */
  model: string | null;
  effort: string | null;
  onSelectModel: (model: string | null, effort: string | null) => void;
}

export function Chat(props: Props) {
  const { project, chat, streaming, busy, connected, error, agent, agents, webSearch, model, effort } = props;
  const { onSend, onStop, onUpload, onSelectAgent, onSetWebSearch, onSelectModel } = props;
  const [draft, setDraft] = useState("");
  const [attached, setAttached] = useState<string[]>([]);
  const [uploading, setUploading] = useState(false);
  const [uploadError, setUploadError] = useState<string | null>(null);
  const [dropping, setDropping] = useState(false);
  const models = useModels(agent);
  const picker = useRef<HTMLInputElement>(null);
  const end = useRef<HTMLDivElement>(null);
  useEffect(() => {
    end.current?.scrollIntoView({ block: "end" });
  }, [chat, streaming]);
  // What was attached is an upload of the project it was attached in.
  useEffect(() => {
    setAttached([]);
    setUploadError(null);
  }, [project]);

  const images = attached.filter(isImage);
  const problem =
    images.length > MAX_MESSAGE_IMAGES
      ? `A message takes up to ${MAX_MESSAGE_IMAGES} images.`
      : images.length > 0 && !readsImages(models?.models ?? [], model)
        ? "This model does not read images: choose another, or remove them."
        : null;
  const sendable = (draft.trim() !== "" || attached.length > 0) && connected && !uploading && !problem;

  const submit = () => {
    const text = draft.trim();
    if (!sendable || busy) return;
    onSend(withAttachments(text, attached), images);
    setDraft("");
    setAttached([]);
  };
  const attach = async (files: FileList | null) => {
    if (!files?.length || !connected || uploading) return;
    setUploading(true);
    setUploadError(null);
    try {
      for (const file of Array.from(files)) {
        const name = await onUpload(file);
        setAttached((names) => (names.includes(name) ? names : [...names, name]));
      }
    } catch (e) {
      setUploadError((e as Error).message);
    } finally {
      setUploading(false);
      if (picker.current) picker.current.value = "";
    }
  };
  const onKeyDown = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    if (sendsMessage(e.nativeEvent)) {
      e.preventDefault();
      submit();
    }
  };

  const onPaste = (e: ClipboardEvent<HTMLTextAreaElement>) => {
    // Cells copied from a spreadsheet come as text and as a picture of them: the text is meant.
    if (e.clipboardData.files.length === 0 || e.clipboardData.getData("text/plain")) return;
    e.preventDefault();
    attach(e.clipboardData.files);
  };
  const onDragOver = (e: DragEvent) => {
    if (!e.dataTransfer.types.includes("Files")) return;
    e.preventDefault();
    setDropping(true);
  };
  const onDrop = (e: DragEvent) => {
    if (!e.dataTransfer.types.includes("Files")) return;
    // Always, or the browser leaves the studio to open the file.
    e.preventDefault();
    setDropping(false);
    attach(e.dataTransfer.files);
  };

  return (
    <aside
      className={`chat ${dropping ? "dropping" : ""}`}
      onDragOver={onDragOver}
      onDragLeave={(e) => !e.currentTarget.contains(e.relatedTarget as Node | null) && setDropping(false)}
      onDrop={onDrop}
    >
      <div className="messages">
        {chat.length === 0 && (
          <div className="empty">
            <p>Describe what you want to optimize. The model and its result appear on the right.</p>
            {EXAMPLES.map((text) => (
              <button key={text} className="example" onClick={() => setDraft(text)}>
                {text}
              </button>
            ))}
          </div>
        )}
        {chat.map((entry, i) =>
          entry.role === "tool" ? (
            <div key={i} className="tool-line">
              ▸ {entry.text}
            </div>
          ) : entry.role === "studio" ? (
            <details key={i} className="studio-line">
              <summary>{studioTitle(entry.text)}</summary>
              <pre>{entry.text}</pre>
            </details>
          ) : (
            <div key={i} className={`bubble ${entry.role}`}>
              {entry.role === "assistant" ? <Markdown remarkPlugins={[remarkGfm]}>{entry.text}</Markdown> : entry.text}
              {project && entry.images.length > 0 && (
                <div className="thumbnails">
                  {entry.images.map((name) => (
                    <Thumbnail key={name} project={project} name={name} />
                  ))}
                </div>
              )}
            </div>
          ),
        )}
        {streaming && (
          <div className="bubble assistant">
            <Markdown remarkPlugins={[remarkGfm]}>{streaming}</Markdown>
          </div>
        )}
        {busy && !streaming && <div className="tool-line working">working…</div>}
        {error && <div className="chat-error">{error}</div>}
        <div ref={end} />
      </div>
      {(attached.length > 0 || uploading || uploadError) && (
        <div className="attachments">
          {attached.map((name) => (
            <span key={name} className="chip">
              {project && isImage(name) && <Thumbnail project={project} name={name} />}
              {name}
              <button
                aria-label={`remove ${name}`}
                onClick={() => setAttached((names) => names.filter((n) => n !== name))}
              >
                ×
              </button>
            </span>
          ))}
          {uploading && <span className="muted">uploading…</span>}
          {problem && <span className="chat-error">{problem}</span>}
          {uploadError && <span className="chat-error">{uploadError}</span>}
        </div>
      )}
      {agent && (
        <div className="agent-picker">
          <label title="Switching hands the conversation so far to the other agent">
            Agent{" "}
            <select
              value={agent}
              disabled={busy || !connected}
              onChange={(e) => onSelectAgent(e.target.value as AgentChoice["name"])}
            >
              {agents.map((choice) => (
                <option key={choice.name} value={choice.name} disabled={!choice.available} title={choice.reason ?? undefined}>
                  {AGENT_LABELS[choice.name]}
                  {choice.available ? "" : " (unavailable)"}
                </option>
              ))}
            </select>
          </label>
          <ModelPicker
            list={models}
            model={model}
            effort={effort}
            disabled={busy || !connected}
            onSelect={onSelectModel}
          />
          <label title="Lets the agent search the web for methods that work on similar problems. What the pages say becomes the agent's input; the benchmark still judges every change.">
            <input
              type="checkbox"
              checked={webSearch}
              disabled={busy || !connected}
              onChange={(e) => onSetWebSearch(e.target.checked)}
            />{" "}
            Web search
          </label>
        </div>
      )}
      <div className="composer">
        <input
          ref={picker}
          type="file"
          accept={ACCEPT}
          multiple
          hidden
          onChange={(e) => attach(e.target.files)}
        />
        <button
          className="secondary attach"
          title="Attach CSV, TSV, Excel, JSON or images, or a case exported from an app; you can also drop files here or paste an image"
          aria-label="attach a file"
          onClick={() => picker.current?.click()}
          disabled={!connected || uploading}
        >
          +
        </button>
        <textarea
          value={draft}
          onChange={(e) => setDraft(e.target.value)}
          onKeyDown={onKeyDown}
          onPaste={onPaste}
          placeholder={connected ? "Enter to send, Shift+Enter for a new line" : "Connecting…"}
          rows={3}
        />
        {busy ? (
          <button className="secondary" onClick={onStop}>
            Stop
          </button>
        ) : (
          <button
            onClick={submit}
            disabled={!sendable}
          >
            Send
          </button>
        )}
      </div>
    </aside>
  );
}
