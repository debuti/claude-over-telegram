"""Settings loaded from the environment (and a .env file next to the repo)."""

import logging
import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

from cot import projects as projects_mod

REPO_DIR = Path(__file__).resolve().parent.parent


@dataclass(frozen=True)
class Config:
    telegram_token: str
    allowed_user_ids: frozenset[int]
    workdir: Path
    permission_mode: str
    state_dir: Path
    cli_path: str | None
    sandbox_bash: bool
    docker: bool
    projects: projects_mod.Projects  # each folder's limits, mounts, PATH and variables (projects.toml)
    docker_android: tuple[str, str]  # at least these (cpus, memory) for folders on the Android image
    compact_at: int  # context tokens at which a conversation compacts, also mid-turn; 0: off
    cache_ttl: str  # auto | 5m | 1h: the prompt cache's lifetime (see costguard.cache_ttl)
    api_key: bool  # ANTHROPIC_API_KEY set: billed per use, 5-minute cache by default
    cache_alarms: tuple[int, ...]  # minutes before the cache expires at which to warn; (): off
    debug_ttl: int  # COT_DEBUG_TTL_SECONDS: the TTL the bot assumes, for testing; 0: off
    wake: str  # auto | ask: who decides where a message to a cold conversation goes
    wake_small: int  # context tokens below which such a message just continues it
    eur_per_usd: float  # to show costs in euros
    keepalive: float  # seconds after its last use a big conversation's cache is kept warm
    limit_reserve: bool  # near a plan limit, keep its last bit for keep-alives until it resets
    topic_titles: bool  # keep each topic's name showing its status
    live_usage: float  # seconds between updates of the plan usage kept in General while Claude sleeps; 0: off
    voice_model: str  # Whisper's size, for voice messages
    voice_url: str  # wss:// address the hands-free app reaches the bot at; empty: no app
    voice_listen: str  # host:port the app's server listens on, behind that address


def _limits(spec: str, cpus: str, memory: str) -> dict[str, tuple[str, str]]:
    """"folder=cpus[:memory],…" into {folder: (cpus, memory)}, the defaults filling gaps."""
    limits = {}
    for item in spec.replace(" ", "").split(","):
        if not item:
            continue
        folder, _, value = item.partition("=")
        c, _, m = value.partition(":")
        limits[folder] = (c or cpus, m or memory)
    return limits


def _minutes(spec: str) -> tuple[int, ...]:
    """"30,15,…" into (30, 15, …); empty or "off": ()."""
    if spec.strip().lower() in ("", "off", "0"):
        return ()
    try:
        return tuple(sorted({int(x) for x in spec.replace(" ", "").split(",") if x}, reverse=True))
    except ValueError:
        raise SystemExit(f"CACHE_ALARMS must be minutes separated by commas, not {spec}") from None


def load(workdir: Path) -> Config:
    load_dotenv(REPO_DIR / ".env")

    token = os.environ.get("TELEGRAM_TOKEN", "").strip()
    if not token:
        raise SystemExit("TELEGRAM_TOKEN is not set (see .env.example)")

    ids = frozenset(
        int(x) for x in os.environ.get("ALLOWED_USER_IDS", "").replace(" ", "").split(",") if x
    )
    if not ids:
        # Still start, so the owner can message the bot and read their id from the log.
        logging.getLogger(__name__).warning(
            "ALLOWED_USER_IDS is empty: every message is ignored and its sender id logged"
        )

    state_dir = Path(os.environ.get("STATE_DIR") or REPO_DIR / "state").expanduser()
    state_dir.mkdir(parents=True, exist_ok=True)

    cache_ttl = (os.environ.get("CACHE_TTL") or "auto").strip().lower()
    if cache_ttl not in ("auto", "5m", "1h"):
        raise SystemExit(f"CACHE_TTL must be auto, 5m or 1h, not {cache_ttl}")
    wake = (os.environ.get("WAKE") or "ask").strip().lower()
    if wake not in ("auto", "ask"):
        raise SystemExit(f"WAKE must be auto or ask, not {wake}")

    return Config(
        telegram_token=token,
        allowed_user_ids=ids,
        workdir=workdir.expanduser().resolve(),
        permission_mode=os.environ.get("PERMISSION_MODE") or "auto",
        state_dir=state_dir,
        cli_path=os.environ.get("CLAUDE_CLI_PATH") or None,
        sandbox_bash=os.environ.get("SANDBOX_BASH", "").lower() in ("1", "true", "yes"),
        docker=os.environ.get("SANDBOX_DOCKER", "true").lower() in ("1", "true", "yes"),
        projects=projects_mod.load(
            Path(os.environ.get("PROJECTS_FILE") or REPO_DIR / "projects.toml").expanduser(),
            Path(os.environ.get("SECRETS_FILE") or "~/.config/cot/secrets.env").expanduser(),
        ),
        docker_android=_limits("x=" + (os.environ.get("DOCKER_ANDROID_LIMITS") or "4:8g"), "4", "8g")["x"],
        compact_at=int(os.environ.get("AUTO_COMPACT_TOKENS") or 150_000),
        cache_ttl=cache_ttl,
        api_key=bool(os.environ.get("ANTHROPIC_API_KEY")),
        cache_alarms=_minutes(os.environ.get("CACHE_ALARMS", "30,15,10,5,2,1")),
        debug_ttl=int(os.environ.get("COT_DEBUG_TTL_SECONDS") or 0),
        wake=wake,
        wake_small=int(os.environ.get("WAKE_SMALL_TOKENS") or 30_000),
        eur_per_usd=float(os.environ.get("EUR_PER_USD") or 0.87),
        keepalive=float(os.environ.get("KEEPALIVE_HOURS") or 1) * 3600,
        limit_reserve=os.environ.get("LIMIT_RESERVE", "true").lower() in ("1", "true", "yes"),
        topic_titles=os.environ.get("TOPIC_TITLES", "true").lower() in ("1", "true", "yes"),
        live_usage=max(float(os.environ.get("LIVE_USAGE_MINUTES") or 5), 0) * 60,
        voice_model=os.environ.get("VOICE_MODEL") or "small",
        voice_url=(os.environ.get("VOICE_URL") or "").strip().rstrip("/"),
        voice_listen=os.environ.get("VOICE_LISTEN") or "127.0.0.1:8790",
    )
