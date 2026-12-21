// The connection to one project's WebSocket, and the state the GUI draws from it.
import { useCallback, useEffect, useReducer, useRef } from "react";
import type { ClientEvent } from "./generated/client-event";
import type {
  AgentChoice,
  BenchProgress,
  ChatEntry,
  RunSummary,
  ServerEvent,
  ViewSpec,
} from "./generated/server-event";

export interface StudioState {
  connected: boolean;
  chat: ChatEntry[];
  streaming: string;
  busy: boolean;
  files: Record<string, string>;
  revisions: number[];
  rev: number | null;
  summary: RunSummary | null;
  view: ViewSpec | null;
  viewError: string | null;
  solving: { rev: number; runs: number } | null;
  error: string | null;
  /** The agent the project's chat runs on, and the ones it can switch to (docs/adr/0012). */
  agent: AgentChoice["name"] | null;
  agents: AgentChoice[];
  /** Whether the agent may search and read the web (docs/adr/0016). */
  webSearch: boolean;
  /** The model and effort the project chose for the agent; null for the defaults. */
  model: string | null;
  effort: string | null;
  /** Counts the changes to the benchmark, its evaluations, tunings and profiles, to fetch it
   * again. */
  benchVersion: number;
  /** The evaluation, tuning or profile running now, if one is. */
  benchProgress: BenchProgress | null;
}

export const initialState: StudioState = {
  connected: false,
  chat: [],
  streaming: "",
  busy: false,
  files: {},
  revisions: [],
  rev: null,
  summary: null,
  view: null,
  viewError: null,
  solving: null,
  error: null,
  agent: null,
  agents: [],
  webSearch: false,
  model: null,
  effort: null,
  benchVersion: 0,
  benchProgress: null,
};

type Action =
  | { type: "connected"; connected: boolean }
  | { type: "sent"; text: string; images: string[] }
  | { type: "event"; event: ServerEvent };

export function reduce(state: StudioState, action: Action): StudioState {
  if (action.type === "connected") return { ...state, connected: action.connected };
  if (action.type === "sent") {
    return {
      ...state,
      busy: true,
      error: null,
      chat: [...state.chat, { role: "user", text: action.text, images: action.images }],
    };
  }
  const e = action.event;
  switch (e.type) {
    case "snapshot":
      return {
        ...state,
        chat: e.chat,
        streaming: "",
        busy: e.busy,
        files: e.files,
        revisions: e.revisions,
        rev: e.rev,
        summary: e.summary,
        view: e.view,
        viewError: e.view_error,
        agent: e.agent,
        agents: e.agents,
        webSearch: e.web_search,
        model: e.model,
        effort: e.effort,
      };
    case "agent_selected":
      return { ...state, agent: e.agent, model: e.model, effort: e.effort, error: null };
    case "model_selected":
      return { ...state, model: e.model, effort: e.effort, error: null };
    case "web_search_changed":
      return { ...state, webSearch: e.enabled, error: null };
    case "assistant_delta":
      return { ...state, streaming: state.streaming + e.text };
    case "assistant_text":
      return { ...state, streaming: "", chat: [...state.chat, { role: "assistant", text: e.text, images: [] }] };
    case "tool":
      return {
        ...state,
        chat: [...state.chat, { role: "tool", text: `${e.name} ${e.summary}`.trim(), images: [] }],
      };
    case "studio_message":
      // A campaign's brief to the agent, or its end; its state shows in the Improve tab.
      return {
        ...state,
        streaming: "",
        chat: [...state.chat, { role: "studio", text: e.text, images: [] }],
        benchVersion: state.benchVersion + 1,
      };
    case "turn_end":
      return { ...state, busy: false, streaming: "", solving: null, benchProgress: null, error: e.error };
    case "files":
      return { ...state, files: e.files };
    case "solve_started":
      return {
        ...state,
        revisions: [...state.revisions, e.rev],
        rev: e.rev,
        solving: { rev: e.rev, runs: e.runs },
        summary: {
          rev: e.rev,
          runs: [],
          variants: [],
          worker: "python",
          heuristics: [],
          seed: null,
          initial_solution: null,
          native: null,
          live: null,
          best_run: null,
          error: null,
          higher_is_better: null,
          problem: null,
        },
        view: null,
        viewError: null,
      };
    case "solve_progress":
      return e.rev === state.rev ? { ...state, summary: e.summary } : state;
    case "view":
      return {
        ...state,
        solving: null,
        ...(e.rev === state.rev ? { view: e.view, viewError: e.error } : {}),
      };
    case "bench_progress":
      return { ...state, benchProgress: e };
    case "bench_changed":
      return { ...state, benchVersion: state.benchVersion + 1, benchProgress: null };
  }
}

export function useStudio(projectId: string | null) {
  const [state, dispatch] = useReducer(reduce, initialState);
  const socket = useRef<WebSocket | null>(null);

  useEffect(() => {
    if (!projectId) return;
    let closed = false;
    let retry: ReturnType<typeof setTimeout> | undefined;
    const connect = () => {
      const scheme = location.protocol === "https:" ? "wss" : "ws";
      const ws = new WebSocket(`${scheme}://${location.host}/api/projects/${projectId}/ws`);
      socket.current = ws;
      ws.onopen = () => dispatch({ type: "connected", connected: true });
      ws.onmessage = (m) => dispatch({ type: "event", event: JSON.parse(m.data) as ServerEvent });
      ws.onclose = () => {
        dispatch({ type: "connected", connected: false });
        if (!closed) retry = setTimeout(connect, 1000);
      };
    };
    connect();
    return () => {
      closed = true;
      clearTimeout(retry);
      socket.current?.close();
    };
  }, [projectId]);

  const send = useCallback((event: ClientEvent) => {
    socket.current?.send(JSON.stringify(event));
  }, []);

  const say = useCallback(
    (text: string, images: string[] = []) => {
      dispatch({ type: "sent", text, images });
      send({ type: "user_message", text, images });
    },
    [send],
  );

  return { state, say, send };
}
