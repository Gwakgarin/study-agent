"""Typed application settings, loaded from environment variables / .env."""

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    openai_api_key: str | None = None

    embedding_model: str = "text-embedding-3-small"
    # gpt-4o and gpt-4o-mini shut down on 2027-01-14; docs/luna-evaluation.md compares luna with them.
    chat_model: str = "gpt-6-luna"
    quiz_model: str = "gpt-6-luna"
    # Grades answers in eval/. A different model from chat_model, so the agent does not mark its own work.
    # gpt-4o shuts down on 2027-01-14 too; its replacement is decided separately, by re-grading saved answers.
    judge_model: str = "gpt-4o"

    # Reads retrieved notes and decides whether they can answer; when not, the agent gets no results.
    gate_model: str = "gpt-6-luna"
    # Only for reasoning models (gpt-6-luna and the like), which take no temperature. "none" keeps
    # the gate quick; the chat loop always uses "none" (src/models.py).
    reasoning_effort: str = "none"
    answer_gate: bool = True
    # Start answering while the answerability check is still running; see agent.run_turn_stream.
    parallel_gate: bool = True
    # Last resort when the gate turns the first two searches away: search again with likely
    # textbook terms added (src/expand.py). Costs one extra model call, and only on those misses.
    query_expansion: bool = True
    expand_model: str = "gpt-6-luna"

    # The OpenAI SDK already retries connection errors, 429 and 5xx with backoff.
    openai_timeout_seconds: float = 30.0
    openai_max_retries: int = 2
    max_tool_rounds: int = 6

    chunk_size: int = 800
    chunk_overlap: int = 100

    cors_origins: list[str] = ["http://localhost:5173"]

    # When set, every request except the health check needs HTTP Basic auth with this
    # password (any username). Keeps a public deployment from spending the OpenAI key.
    access_password: str | None = None

    # Accounts. With signup_code set, only people who know it can create an account.
    signup_code: str | None = None
    # Send the login cookie over HTTPS only (on for the Fly.io deployment).
    cookie_secure: bool = False

    # Per-user limits that keep one account from using up the OpenAI budget or disk.
    chat_limit_per_hour: int = 30
    # Guests try the app without signing up: a lower chat limit and no note uploads.
    guest_enabled: bool = True
    guest_chat_limit_per_hour: int = 10
    # Clearing cookies makes a new guest, so cap how many one address can start a day.
    guest_limit_per_ip_per_day: int = 5
    # Rolling 24-hour caps on top of the hourly ones. The cost cap is for every user together:
    # once chat requests logged in the last 24 hours reach it, chat stops until older ones age out.
    # 50 covers a study session; at 100 one long conversation could use up the shared $1 alone.
    chat_limit_per_day: int = 50
    guest_chat_limit_per_day: int = 10
    daily_cost_limit_usd: float = 1.0
    # Each chat request is kept in request_log (question, search results, gate, tokens, cost) this long.
    request_log_retention_days: int = 90
    # USD per million tokens: (input, cached input, output). Update when OpenAI changes prices.
    # A model missing here is billed at the highest price in this table (see reqlog.cost_of) and
    # logged with priced=false, so a misspelled model name cannot get around the daily cost cap.
    model_prices_per_million: dict[str, tuple[float, float, float]] = {
        "gpt-4o-mini": (0.15, 0.075, 0.60),
        "gpt-4o": (2.50, 1.25, 10.00),
        # Replaces gpt-4o and gpt-4o-mini when they shut down on 2027-01-14.
        "gpt-6-luna": (0.10, 0.01, 0.50),
        "text-embedding-3-small": (0.02, 0.02, 0.0),
    }
    max_upload_mb: int = 5
    max_notes_per_project: int = 20

    # Postgres with the pgvector extension. Secret, so it never shows up in a repr or a log.
    database_url: SecretStr | None = None


settings = Settings()
