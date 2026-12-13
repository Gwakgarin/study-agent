import { tap, track } from "./analytics";
import type {
  AuthConfig,
  ChatMessage,
  Note,
  Project,
  ProjectSummary,
  Quiz,
  ReviewTopic,
  ServerEvent,
  SessionResponse,
  StreamEvent,
  User,
  WeakTopic,
} from "./types";

const BASE = "/api";

export class AuthRequiredError extends Error {}

/** A failed request, with the HTTP status so callers can tell a rate limit (429) from other errors. */
export class ApiError extends Error {
  status?: number;
}

async function failure(res: Response, path: string): Promise<Error> {
  const data = await res.json().catch(() => null);
  const message = data?.detail || `${path} failed: ${res.status}`;
  // A study request without a valid login cookie sends the user back to the login page.
  if (res.status === 401 && !path.startsWith("/auth/")) {
    return new AuthRequiredError(message);
  }
  const error = new ApiError(message);
  error.status = res.status;
  return error;
}

async function request<T>(path: string, options: RequestInit): Promise<T> {
  const res = await fetch(`${BASE}${path}`, {
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  if (!res.ok) throw await failure(res, path);
  return res.json() as Promise<T>;
}

export function fetchMe() {
  return request<User>("/auth/me", { method: "GET" });
}

export function fetchAuthConfig() {
  return request<AuthConfig>("/auth/config", { method: "GET" });
}

export function login(username: string, password: string) {
  return request<User>("/auth/login", { method: "POST", body: JSON.stringify({ username, password }) }).then(tap("login"));
}

export function signup(username: string, password: string, signupCode: string) {
  return request<User>("/auth/signup", {
    method: "POST",
    body: JSON.stringify({ username, password, signup_code: signupCode || null }),
  }).then(tap("sign_up", { method: "new" }));
}

export function startGuest() {
  return request<User>("/auth/guest", { method: "POST" }).then(tap("guest_start"));
}

export function saveGuest(username: string, password: string, signupCode: string) {
  return request<User>("/auth/upgrade", {
    method: "POST",
    body: JSON.stringify({ username, password, signup_code: signupCode || null }),
  }).then(tap("sign_up", { method: "guest_upgrade" }));
}

export function logout() {
  return request<{ ok: boolean }>("/auth/logout", { method: "POST" });
}

export function createProject(name: string) {
  return request<Project>("/projects", {
    method: "POST",
    body: JSON.stringify({ name }),
  }).then(tap("subject_create"));
}

export function fetchProjects() {
  return request<ProjectSummary[]>("/projects", { method: "GET" });
}

function sessionKey(projectId: string) {
  return `recap:session:${projectId}`;
}

function rememberedSession(projectId: string) {
  try {
    return localStorage.getItem(sessionKey(projectId));
  } catch {
    return null;
  }
}

export function rememberSession(projectId: string, sessionId: string | null) {
  try {
    if (sessionId) localStorage.setItem(sessionKey(projectId), sessionId);
    else localStorage.removeItem(sessionKey(projectId));
  } catch {
    // Private mode or blocked storage: the chat still works, it just won't resume.
  }
}

export async function createSession(projectId: string, { fresh = false } = {}) {
  const data = await request<SessionResponse>("/session", {
    method: "POST",
    body: JSON.stringify({ project_id: projectId, resume_session_id: fresh ? null : rememberedSession(projectId) }),
  });
  rememberSession(projectId, data.session_id);
  return data;
}

export function sendMessage(sessionId: string, projectId: string, message: string) {
  return request<{ messages: ChatMessage[] }>("/chat", {
    method: "POST",
    body: JSON.stringify({ session_id: sessionId, project_id: projectId, message }),
  });
}

export function resetConversation(sessionId: string, projectId: string) {
  return request<{ messages: ChatMessage[] }>("/reset", {
    method: "POST",
    body: JSON.stringify({ session_id: sessionId, project_id: projectId }),
  });
}

export function fetchWeakTopics(projectId: string) {
  return request<WeakTopic[]>(`/weak-topics?project_id=${encodeURIComponent(projectId)}`, { method: "GET" });
}

export function fetchNotes(projectId: string) {
  return request<Note[]>(`/notes?project_id=${encodeURIComponent(projectId)}`, { method: "GET" });
}

export async function uploadNotes(projectId: string, fileList: FileList): Promise<Note[]> {
  const body = new FormData();
  body.append("project_id", projectId);
  for (const file of fileList) {
    body.append("files", file);
  }
  const res = await fetch(`${BASE}/notes`, { method: "POST", body });
  if (!res.ok) throw await failure(res, "/notes");
  track("notes_upload", { file_count: fileList.length });
  return res.json();
}

export function answerQuiz(sessionId: string, projectId: string, quizId: string, choice: number) {
  return request<Quiz>("/quiz/answer", {
    method: "POST",
    body: JSON.stringify({ session_id: sessionId, project_id: projectId, quiz_id: quizId, choice }),
  }).then(tap("quiz_answer"));
}

export function fetchReview(projectId: string) {
  return request<ReviewTopic[]>(`/review?project_id=${encodeURIComponent(projectId)}`, { method: "GET" });
}

export function createSampleProject() {
  return request<Project>("/projects/sample", { method: "POST" }).then(tap("sample_subject_start"));
}

// Streams one chat turn. onEvent gets {type: "status"|"delta", text}; resolves with the
// final screen messages, or throws with the server's message if the turn failed.
export async function sendMessageStream(
  sessionId: string,
  projectId: string,
  message: string,
  onEvent: (event: StreamEvent) => void,
): Promise<ChatMessage[]> {
  const res = await fetch(`${BASE}/chat/stream`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ session_id: sessionId, project_id: projectId, message }),
  });
  if (!res.ok) throw await failure(res, "/chat/stream");

  const reader = res.body!.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    const parts = buffer.split("\n\n");
    buffer = parts.pop() ?? "";
    for (const part of parts) {
      if (!part.startsWith("data: ")) continue;
      const event = JSON.parse(part.slice(6)) as ServerEvent;
      if (event.type === "done") {
        track("question_send");
        return event.messages;
      }
      if (event.type === "error") {
        track("question_fail");
        throw new Error(event.detail);
      }
      onEvent(event);
    }
  }
  throw new Error("응답이 중간에 끊겼어요. 다시 보내주세요.");
}
