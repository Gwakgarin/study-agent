// Shapes of what the FastAPI server returns (server.py, src/display.py, src/tracker.py).

export interface User {
  id: string;
  username: string;
  is_guest: boolean;
}

export interface AuthConfig {
  signup_code_required: boolean;
}

export interface Project {
  id: string;
  name: string;
  created_at: string;
}

/** GET /api/projects adds counts for the project card. */
export interface ProjectSummary extends Project {
  notes: number;
  attempts: number;
  accuracy: number | null;
  due: number;
}

export interface Source {
  source: string;
  snippet: string;
}

export interface QuizAnswer {
  choice: number;
  correct: boolean;
  answer_index: number;
  explanation: string;
}

export interface Quiz {
  id: string;
  topic: string;
  question: string;
  choices: string[];
  answered: QuizAnswer | null;
}

/** A message as the chat screen shows it. status and streaming exist only while an answer streams in. */
export interface ChatMessage {
  role: "user" | "assistant";
  content: string;
  sources?: Source[];
  quiz?: Quiz;
  status?: string;
  streaming?: boolean;
}

export interface SessionResponse {
  session_id: string;
  messages: ChatMessage[];
}

export interface WeakTopic {
  topic: string;
  attempts: number;
  wrong: number;
  wrong_rate: number;
  adjusted_wrong_rate: number;
}

export interface ReviewTopic {
  topic: string;
  next_review_at: string;
}

export interface Note {
  source: string;
  chunks: number;
}

export type StreamEvent = { type: "status" | "delta"; text: string };

/** Every server-sent event of POST /api/chat/stream. */
export type ServerEvent =
  | StreamEvent
  | { type: "done"; messages: ChatMessage[] }
  | { type: "error"; status: number; detail: string };
