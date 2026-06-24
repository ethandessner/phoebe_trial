"""
Phoebe trial — background CODING agent that lives in iMessage, entirely on Modal.

Flow:
    iMessage (Linq)  -> POST /webhook/linq  (Modal FastAPI web endpoint)
                     -> run_task.spawn(...)  (long-running Modal function)
                     -> OpenCode codes against a GitHub repo, opens a PR
                     -> PR link texted back over iMessage via the Linq API

All conversation/task state lives in a single modal.Dict keyed by iMessage handle.
See docs/DECISIONS.md for the full architecture.

Current state: full loop is REAL — webhook router, run_task (clone -> OpenCode ->
PR), prompt-queue draining, ask_user interrupts, Linq typing indicators, and a
live Tailwind/DaisyUI dashboard (chat bubbles + activity) at /.
"""

import json
import os
import re
import shlex
import subprocess
import time

import modal

# ---------------------------------------------------------------------------
# App + images
# ---------------------------------------------------------------------------

app = modal.App("ethan-phoebe-coding-agent")

OPENCODE_VERSION = "1.17.9"  # pinned to match local dev; bump deliberately

# The image the coding worker runs in: git + gh CLI + opencode (standalone binary).
agent_image = (
    modal.Image.debian_slim()
    .apt_install("git", "curl", "unzip", "ca-certificates")
    # GitHub CLI (official apt repo)
    .run_commands(
        "curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg "
        "| dd of=/usr/share/keyrings/githubcli-archive-keyring.gpg",
        "chmod go+r /usr/share/keyrings/githubcli-archive-keyring.gpg",
        'echo "deb [arch=$(dpkg --print-architecture) '
        'signed-by=/usr/share/keyrings/githubcli-archive-keyring.gpg] '
        'https://cli.github.com/packages stable main" '
        "> /etc/apt/sources.list.d/github-cli.list",
        "apt-get update",
        "apt-get install -y gh",
    )
    # OpenCode standalone binary (pinned), symlinked onto PATH
    .run_commands(
        f"curl -fsSL https://opencode.ai/install | VERSION={OPENCODE_VERSION} bash",
        "ln -sf /root/.opencode/bin/opencode /usr/local/bin/opencode",
        "opencode --version",
    )
    .pip_install("httpx", "pytest")  # httpx: linq outbound; pytest: test-first loop
)

web_image = modal.Image.debian_slim().pip_install("fastapi[standard]", "httpx")

# ---------------------------------------------------------------------------
# State — one modal.Dict for everything, keyed by iMessage handle.
# ---------------------------------------------------------------------------

state = modal.Dict.from_name("ethan-phoebe-agent-state", create_if_missing=True)

DEFAULT_SESSION = {
    "status": "idle",
    "promptQueue": [],
    "answers": [],
    "repo": None,
    "chat_id": None,
    "history": [],
    # dashboard fields
    "stage": "idle",
    "activity": "",          # what the agent is doing right now (e.g. "edit README.md")
    "current_task": "",      # the prompt currently being worked
    "last_question": "",     # the pending ask_user question, if any
    "last_pr": "",           # most recent PR url
    "updated_at": "",        # iso timestamp of last change
    "checklist": [],         # [{text, status: pending|active|done|failed}]
    "tests": "",             # test result summary for the dashboard
}

# SAFETY: this webhook runs on a SHARED/production Linq line (+12055030309). We
# ONLY ever process and reply to messages from this one handle (your phone). Every
# other inbound message — i.e. all production traffic — is ignored.
MY_HANDLE = "+15162549620"

# The Linq virtual line we send FROM (Partner API `from` field).
LINQ_FROM = "+12055030309"

# Which repo the agent works on (until we parse a repo out of the message).
DEFAULT_REPO = os.environ.get("PHOEBE_REPO", "https://github.com/ethandessner/razz_berry")

# Secrets (created by hand; see docs/DECISIONS.md):
#   github-token   -> GITHUB_TOKEN
#   opencode-creds -> ANTHROPIC_API_KEY  (or)  OPENCODE_AUTH_JSON (the auth.json blob)
#                     plus optional OPENCODE_MODEL
#   linq-creds     -> LINQ_API_KEY
# NOTE: this runs in Phoebe's SHARED Modal workspace alongside other people's
# secrets. Namespaced with a unique prefix so we never collide with or clobber a
# company secret (e.g. the pre-existing `github-token`, `linq-secrets`).
github_secret = modal.Secret.from_name("phoebe-trial-github-token")
opencode_secret = modal.Secret.from_name("phoebe-trial-opencode-creds")
linq_secret = modal.Secret.from_name("phoebe-trial-linq-creds")

# Default model. Verify the exact slug for your auth with `opencode models anthropic`
# and override via the OPENCODE_MODEL env on the opencode-creds secret if needed.
DEFAULT_MODEL = "anthropic/claude-sonnet-4-5"


# ---------------------------------------------------------------------------
# Session helpers
# ---------------------------------------------------------------------------

def get_session(handle: str) -> dict:
    return state.get(handle, dict(DEFAULT_SESSION))


def put_session(handle: str, session: dict) -> None:
    state[handle] = session


def _log_msg(handle: str, role: str, text: str) -> None:
    """Append a message to the conversation history (for the dashboard chat view)."""
    s = get_session(handle)
    h = list(s.get("history") or [])
    h.append({"role": role, "text": text, "ts": _now_iso()})
    s["history"] = h[-60:]
    put_session(handle, s)


def parse_inbound(payload: dict):
    """Pull (handle, text, chat_id) out of a Linq message.received payload.
    Returns None if it's not an inbound text we should handle."""
    if payload.get("event_type") != "message.received":
        return None
    data = payload.get("data") or {}
    if data.get("direction") != "inbound":
        return None
    sender = (data.get("sender_handle") or {}).get("handle")
    text = " ".join(
        p.get("value", "") for p in (data.get("parts") or []) if p.get("type") == "text"
    ).strip()
    chat_id = (data.get("chat") or {}).get("id")
    return {"handle": sender, "text": text, "chat_id": chat_id}


def linq_send(handle: str, text: str, chat_id: str = None) -> None:
    """Send an iMessage to `handle` via the Linq Partner API. SAFE-BY-DEFAULT: if
    the API key isn't configured, this only logs — so no message can go out by
    accident. Confirmed working (201) against the API Playground."""
    _log_msg(handle, "agent", text)
    # Your linq_... API key lives in LINQ_WEBHOOK_SECRET (per your .env).
    key = os.environ.get("LINQ_WEBHOOK_SECRET", "")
    base = os.environ.get("LINQ_BASE_API", "") or "https://api.linqapp.com"
    if not key or key == "placeholder":
        print(f"[linq stub] -> {handle}: {text}")
        return
    import httpx

    # POST /api/partner/v3/chats — sends `message` FROM the Linq line TO handle.
    url = f"{base.rstrip('/')}/api/partner/v3/chats"
    body = {
        "from": LINQ_FROM,
        "to": [handle],
        "message": {"parts": [{"type": "text", "value": text}]},
    }
    try:
        resp = httpx.post(
            url,
            headers={
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            json=body,
            timeout=20,
        )
        print(f"[linq send] {resp.status_code} -> {handle}")
        if resp.status_code >= 300:
            print("[linq send] " + _redact(resp.text)[:400])
    except Exception as e:
        print(f"[linq send] ERROR -> {handle}: {_redact(str(e))}")


def linq_typing(chat_id: str, status: str = "started") -> None:
    """Show/hide the iMessage typing indicator on a chat (status: started|stopped).
    POST /api/partner/v3/chats/{chat_id}/typing -> 204. No-op if unconfigured."""
    if not chat_id:
        return
    key = os.environ.get("LINQ_WEBHOOK_SECRET", "")
    base = os.environ.get("LINQ_BASE_API", "") or "https://api.linqapp.com"
    if not key or key == "placeholder":
        return
    import httpx

    try:
        httpx.post(
            f"{base.rstrip('/')}/api/partner/v3/chats/{chat_id}/typing",
            headers={"Authorization": f"Bearer {key}",
                     "Content-Type": "application/json", "Accept": "application/json"},
            json={"status": status},
            timeout=10,
        )
    except Exception as e:
        print(f"[typing] error: {_redact(str(e))}")


# ---------------------------------------------------------------------------
# run_task internals
# ---------------------------------------------------------------------------

def _redact(s: str) -> str:
    """Strip secrets (tokens, x-access-token URLs) out of anything we log."""
    s = re.sub(r"x-access-token:[^@]+@", "x-access-token:***@", s)
    s = re.sub(r"gh[ps]_[A-Za-z0-9]+", "***", s)
    s = re.sub(r"github_pat_[A-Za-z0-9_]+", "***", s)
    s = re.sub(r"sk-ant-[A-Za-z0-9_\-]+", "***", s)
    s = re.sub(r"linq_[A-Za-z0-9]+", "***", s)
    return s


def _run(cmd, cwd=None, env=None, timeout=None, check=True):
    """Run a subprocess, streaming nothing, returning CompletedProcess. Raises on
    non-zero when check=True, with stdout/stderr attached for debugging."""
    shown = cmd if isinstance(cmd, str) else " ".join(shlex.quote(c) for c in cmd)
    print(f"$ {_redact(shown)}")
    proc = subprocess.run(
        cmd,
        cwd=cwd,
        env=env,
        timeout=timeout,
        capture_output=True,
        text=True,
        shell=isinstance(cmd, str),
    )
    if proc.stdout:
        print(_redact(proc.stdout[-4000:]))
    if proc.stderr:
        print(_redact(proc.stderr[-4000:]))
    if check and proc.returncode != 0:
        raise RuntimeError(f"command failed ({proc.returncode}): {_redact(shown)}")
    return proc


def _setup_opencode_auth():
    """Make OpenCode able to talk to the model provider in this container.

    Two supported paths (set whichever your account allows on the opencode-creds
    secret):
      1. ANTHROPIC_API_KEY  -> OpenCode reads it from the environment directly.
      2. OPENCODE_AUTH_JSON -> the contents of a working ~/.local/share/opencode/
         auth.json (e.g. a Claude Pro/Max OAuth blob), which we write to disk.
    """
    auth_blob = os.environ.get("OPENCODE_AUTH_JSON")
    if auth_blob:
        auth_dir = os.path.expanduser("~/.local/share/opencode")
        os.makedirs(auth_dir, exist_ok=True)
        with open(os.path.join(auth_dir, "auth.json"), "w") as f:
            f.write(auth_blob)
        print("[auth] wrote auth.json from OPENCODE_AUTH_JSON")
    elif os.environ.get("ANTHROPIC_API_KEY"):
        print("[auth] using ANTHROPIC_API_KEY from environment")
    else:
        raise RuntimeError(
            "No model auth: set ANTHROPIC_API_KEY or OPENCODE_AUTH_JSON on the "
            "opencode-creds secret."
        )


def _authed_repo_url(repo_url: str, token: str) -> str:
    """Inject the GitHub token into an https clone URL for non-interactive clone/push."""
    m = re.match(r"https://github\.com/(.+?)(?:\.git)?$", repo_url.strip())
    if not m:
        # assume "owner/repo" shorthand
        slug = repo_url.strip().removesuffix(".git")
        return f"https://x-access-token:{token}@github.com/{slug}.git"
    return f"https://x-access-token:{token}@github.com/{m.group(1)}.git"


def _git_env(token: str) -> dict:
    env = dict(os.environ)
    env["GH_TOKEN"] = token
    env["GITHUB_TOKEN"] = token
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


# ---------------------------------------------------------------------------
# Worker — long-running coding task (REAL)
# ---------------------------------------------------------------------------

def _now_iso():
    # NOTE: scripts can't use new Date(); this is a normal Modal function runtime,
    # so datetime is fine here.
    import datetime
    return datetime.datetime.utcnow().isoformat() + "Z"


def _stage(handle: str, name: str) -> None:
    """Checkpoint progress into the Dict. Since logs are rate-limited in this
    shared workspace, this is how we see where a run is (or where it died)."""
    s = get_session(handle)
    s["stage"] = name
    s["updated_at"] = _now_iso()
    put_session(handle, s)
    print(f"[stage] {handle}: {name}")


def _activity(handle: str, text: str) -> None:
    """Update the live 'currently editing' line shown on the dashboard."""
    s = get_session(handle)
    s["activity"] = text
    s["updated_at"] = _now_iso()
    put_session(handle, s)


def _set_checklist(handle: str, items: list) -> None:
    s = get_session(handle)
    s["checklist"] = items
    s["updated_at"] = _now_iso()
    put_session(handle, s)


def _check(handle: str, idx: int, status: str, text: str = None) -> None:
    """Update one checklist item's status (pending|active|done|failed)."""
    s = get_session(handle)
    cl = list(s.get("checklist") or [])
    if 0 <= idx < len(cl):
        cl[idx]["status"] = status
        if text:
            cl[idx]["text"] = text
    s["checklist"] = cl
    s["updated_at"] = _now_iso()
    put_session(handle, s)
    print(f"[check] {idx} -> {status}")


def _changed_test_files(repo_dir, env):
    """The Python test files the agent just added/modified (so we run ONLY those,
    not the whole repo — fast, and avoids importing heavy deps)."""
    st = _run(["git", "status", "--porcelain"], cwd=repo_dir, env=env, check=False)
    out = []
    for ln in st.stdout.splitlines():
        f = ln[3:].strip().strip('"')
        if not f.endswith(".py"):
            continue
        if (re.search(r"(^|/)test_[^/]*\.py$", f) or re.search(r"(^|/)[^/]*_test\.py$", f)
                or "/tests/" in f or f.startswith("tests/")):
            out.append(f)
    return out


def _run_tests(repo_dir, env):
    """Run ONLY the test files the agent just wrote (scoped pytest) — fast and
    dependency-light. We deliberately do NOT `pip install -r requirements.txt` or
    collect the whole repo, which on heavy repos costs minutes per attempt.
    Returns (passed: bool|None, output: str, ran: bool); passed=None if nothing ran."""
    try:
        py_tests = _changed_test_files(repo_dir, env)
        if py_tests:
            p = _run(["python3", "-m", "pytest", "-q", *py_tests],
                     cwd=repo_dir, env=env, check=False, timeout=300)
            out = (p.stdout or "") + (p.stderr or "")
            if p.returncode == 5 or "no tests ran" in out.lower():
                return (None, out, False)
            return (p.returncode == 0, out, True)

        # Node fallback (only if the repo is JS and the agent added a JS test)
        if os.path.exists(os.path.join(repo_dir, "package.json")):
            p = _run(["npm", "test"], cwd=repo_dir, env=env, check=False, timeout=300)
            out = (p.stdout or "") + (p.stderr or "")
            return (p.returncode == 0, out, True)

        return (None, "no new test files detected", False)
    except Exception as e:
        return (None, f"test run error: {_redact(str(e))}", False)


def drain_queue(handle: str) -> list:
    """Read and clear the handle's promptQueue. Returns the drained prompts.
    (Small read-modify-write race with the webhook's append is acceptable here.)"""
    s = get_session(handle)
    q = list(s.get("promptQueue") or [])
    if q:
        s["promptQueue"] = []
        put_session(handle, s)
    return q


# Appended to every prompt: how to behave autonomously + how to ask for help.
AGENT_RULES = (
    "\n\nRules: Make code changes directly in this repo to accomplish the task; "
    "do NOT commit, push, or open a PR. Proceed using reasonable assumptions for "
    "minor choices.\n"
    "You MUST STOP and ask the user — by outputting a single line exactly in the "
    "form:\nNEED_INPUT: <your one question>\nand making no further changes until "
    "answered — in EITHER of these cases:\n"
    "1. You are genuinely blocked on a decision only the user can make (ambiguous "
    "requirements, a destructive/irreversible action, or missing information you "
    "cannot infer).\n"
    "2. The task EXPLICITLY asks you to check in, confirm, report back, get "
    "approval, or wait for a go-ahead before continuing. Treat this as a hard "
    "pause: do the steps up to that point, then STOP and emit NEED_INPUT. Do NOT "
    "perform the later steps (e.g. an edit that is supposed to happen only 'once I "
    "give the go-ahead') until the user replies."
)


def _parse_opencode(stdout: str, fallback_sid=None):
    """From --format json output, return (session_id, assistant_text)."""
    sid, texts = fallback_sid, []
    for line in stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except Exception:
            continue
        sid = ev.get("sessionID") or (ev.get("part") or {}).get("sessionID") or sid
        part = ev.get("part") or {}
        if part.get("type") == "text" and part.get("text"):
            texts.append(part["text"])
    return sid, "\n".join(texts)


def _extract_need_input(text: str):
    """Return the question after a NEED_INPUT: marker, or None."""
    m = re.search(r"NEED_INPUT:\s*(.+)", text)
    return m.group(1).strip() if m else None


def _opencode_turn(repo_dir, env, model, prompt, handle=None, session_id=None):
    """Run one OpenCode turn (continuing session_id if given), STREAMING events so
    we can update the live 'activity' for the dashboard as files are edited.
    Returns (session_id, assistant_text)."""
    cmd = ["opencode", "run", "--format", "json",
           "--dangerously-skip-permissions", "-m", model]
    if session_id:
        cmd += ["-s", session_id]
    cmd += [prompt + AGENT_RULES]
    print(f"$ opencode run -m {model}" + (f" -s {session_id}" if session_id else "") + " (streaming)")
    chat_id = get_session(handle).get("chat_id") if handle else None
    if chat_id:
        linq_typing(chat_id, "started")
    last_typing = time.time()
    proc = subprocess.Popen(
        cmd, cwd=repo_dir, env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    lines = []
    for line in proc.stdout:
        lines.append(line)
        # keep the iMessage typing bubble alive (indicators time out) ~ every 8s
        if chat_id and time.time() - last_typing > 8:
            linq_typing(chat_id, "started")
            last_typing = time.time()
        s = line.strip()
        if not (handle and s.startswith("{")):
            continue
        try:
            ev = json.loads(s)
        except Exception:
            continue
        part = ev.get("part") or {}
        if part.get("type") == "tool":
            tool = part.get("tool") or "tool"
            inp = (part.get("state") or {}).get("input") or {}
            target = inp.get("filePath") or inp.get("path") or inp.get("command") or ""
            label = os.path.basename(target) if "/" in str(target) else str(target)
            _activity(handle, f"{tool}: {label}"[:80])
    proc.wait()
    return _parse_opencode("".join(lines), fallback_sid=session_id)


def wait_for_answer(handle: str, timeout=900, poll=3):
    """Block until the user texts an answer (webhook pushes it to `answers`), or
    timeout. Returns the answer string, or None on timeout."""
    waited = 0
    while waited < timeout:
        s = get_session(handle)
        ans = list(s.get("answers") or [])
        if ans:
            a = ans.pop(0)
            s["answers"] = ans
            put_session(handle, s)
            return a
        time.sleep(poll)
        waited += poll
    return None


def _resolve_interrupts(handle, text, session_id, repo_dir, genv, model, chat_id):
    """If the agent asked a question (NEED_INPUT), text it to the user, wait for the
    reply, and resume the same session with it — looping until no question remains.
    Returns the updated session_id."""
    while True:
        question = _extract_need_input(text)
        if not question:
            return session_id
        print(f"[ask_user] {question}")
        s = get_session(handle)
        s["status"] = "awaiting_input"
        s["last_question"] = question
        s["activity"] = "waiting for your reply…"
        put_session(handle, s)
        _stage(handle, "awaiting_input")
        linq_send(handle, f"❓ {question}", chat_id)

        answer = wait_for_answer(handle)
        s = get_session(handle)
        s["status"] = "running"
        s["last_question"] = ""
        put_session(handle, s)
        _stage(handle, "coding")
        resume = (
            answer if answer
            else "No answer received in time — proceed using your best judgment."
        )
        print(f"[ask_user] resuming with: {resume[:80]}")
        session_id, text = _opencode_turn(
            repo_dir, genv, model, resume, handle=handle, session_id=session_id
        )


@app.function(
    image=agent_image,
    secrets=[github_secret, opencode_secret, linq_secret],
    timeout=60 * 60,
    memory=2048,  # opencode + node can spike; avoid OOM-kills that strand status
)
def run_task(handle: str, repo_url: str, task_prompt: str) -> str:
    """
    Clone repo -> run OpenCode autonomously on task_prompt -> commit to a new
    branch -> open a PR via `gh pr create` -> return the PR URL.

    Design note: OpenCode does the CODE changes; we do the git branch/commit/push
    and `gh pr create` deterministically in this wrapper. That's more reliable for
    a demo than hoping the model runs the exact right git/gh commands — and it
    gives us one obvious place to read the PR URL from.
    """
    session = get_session(handle)
    session["status"] = "running"
    session["current_task"] = task_prompt
    session["activity"] = "starting up…"
    session["last_question"] = ""
    put_session(handle, session)

    token = os.environ["GITHUB_TOKEN"]
    model = os.environ.get("OPENCODE_MODEL", DEFAULT_MODEL)
    _setup_opencode_auth()

    workdir = f"/tmp/work/{handle}-{int(time.time())}"
    os.makedirs(workdir, exist_ok=True)
    repo_dir = os.path.join(workdir, "repo")
    genv = _git_env(token)

    try:
        # 1. clone
        _run(["git", "clone", "--depth", "50", _authed_repo_url(repo_url, token), repo_dir],
             env=genv)
        _run(["git", "config", "user.name", "Phoebe Agent"], cwd=repo_dir, env=genv)
        _run(["git", "config", "user.email", "agent@phoebe.work"], cwd=repo_dir, env=genv)
        _run(["gh", "auth", "setup-git"], cwd=repo_dir, env=genv, check=False)

        # 2. branch
        branch = f"phoebe/{re.sub(r'[^a-zA-Z0-9]+', '-', handle).strip('-') or 'task'}-{int(time.time())}"
        _run(["git", "checkout", "-b", branch], cwd=repo_dir, env=genv)
        _stage(handle, "cloned")

        # 3. TEST-FIRST pipeline, surfaced as a live dashboard checklist.
        incorporated = [task_prompt]
        chat_id = session.get("chat_id")
        _set_checklist(handle, [
            {"text": "Write a failing test", "status": "pending"},
            {"text": "Implement the change", "status": "pending"},
            {"text": "Run tests & self-heal", "status": "pending"},
            {"text": "Open the pull request", "status": "pending"},
        ])

        def turn(prompt, sid):
            sid2, out = _opencode_turn(repo_dir, genv, model, prompt, handle=handle, session_id=sid)
            return _resolve_interrupts(handle, out, sid2, repo_dir, genv, model, chat_id)

        # 3a. write a FAILING test first (TDD)
        _check(handle, 0, "active")
        _stage(handle, "writing test")
        session_id = turn(
            f"TASK: {task_prompt}\n\n"
            "Use test-driven development. FIRST, write a NEW, small automated test that specifies the "
            "desired behavior for this task. It should currently FAIL because the feature isn't built "
            "yet. Use the project's test runner (pytest for Python, `npm test` for Node) and keep the "
            "test self-contained, runnable without heavy external dependencies. Do NOT implement the "
            "feature yet. When the failing test is written, simply END your turn — do NOT ask whether "
            "to proceed to implementation; this is an automated pipeline that handles the next step for "
            "you. Only use NEED_INPUT if the TASK ITSELF is genuinely ambiguous.",
            None,
        )
        print(f"[opencode] session {session_id}")
        _check(handle, 0, "done")

        # 3b. implement to make the test pass
        _check(handle, 1, "active")
        _stage(handle, "implementing")
        session_id = turn(
            "Now implement the change so the test you just wrote passes. Do NOT weaken, skip, or "
            "delete the test to cheat.",
            session_id,
        )

        # 3c. PROMPT QUEUING: fold in any texts that arrived while it worked
        while True:
            queued = drain_queue(handle)
            if not queued:
                break
            for p in queued:
                incorporated.append(p)
                print(f"[drain] injecting queued prompt: {p[:100]}")
                _stage(handle, "draining")
                session_id = turn(p, session_id)
        _check(handle, 1, "done")

        # 3d. run tests & SELF-HEAL (feed failures back, up to 3 attempts)
        _check(handle, 2, "active")
        test_summary = "no runnable tests found"
        for attempt in range(1, 4):
            _stage(handle, f"running tests (attempt {attempt})")
            _activity(handle, f"running test suite (attempt {attempt})")
            passed, tout, ran = _run_tests(repo_dir, genv)
            if not ran:
                test_summary = "no runnable tests found"
                break
            if passed:
                test_summary = f"all tests passing ✅ (attempt {attempt})"
                break
            test_summary = f"tests failing — self-healing (attempt {attempt})"
            _check(handle, 2, "active", f"Run tests & self-heal (fixing, attempt {attempt})")
            _stage(handle, f"fixing failures (attempt {attempt})")
            session_id = turn(
                "The test suite is failing with this output:\n\n" + tout[-3000:]
                + "\n\nFix the code so ALL tests pass. Do not modify the tests to cheat.",
                session_id,
            )
        else:
            test_summary = "tests still failing after 3 attempts ⚠️"

        ok = ("passing" in test_summary) or ("no runnable" in test_summary)
        _check(handle, 2, "done" if ok else "failed",
               "Run tests & self-heal — " + test_summary)
        s = get_session(handle); s["tests"] = test_summary; put_session(handle, s)
        _stage(handle, "coded")

        # 4. did anything change?
        status = _run(["git", "status", "--porcelain"], cwd=repo_dir, env=genv)
        if not status.stdout.strip():
            msg = "OpenCode made no file changes — nothing to open a PR for."
            print(msg)
            session = get_session(handle)
            session["status"] = "done"
            session["stage"] = "done"
            session["activity"] = "no changes were needed"
            session["updated_at"] = _now_iso()
            put_session(handle, session)
            linq_send(handle, msg, session.get("chat_id"))
            return msg

        # 5. commit + push
        _check(handle, 3, "active")
        _run(["git", "add", "-A"], cwd=repo_dir, env=genv)
        # keep PRs clean: never commit compiled-cache churn (this repo tracks .pyc)
        _run(["git", "reset", "-q", "--", "*.pyc", "*.pyo"], cwd=repo_dir, env=genv, check=False)
        commit_title = task_prompt.strip().splitlines()[0][:72] or "Phoebe agent changes"
        _run(["git", "commit", "-m", commit_title], cwd=repo_dir, env=genv)
        _run(["git", "push", "-u", "origin", branch], cwd=repo_dir, env=genv)
        _stage(handle, "pushed")

        # 6. open PR via gh
        pr_body = (
            "Drafted by the Phoebe iMessage coding agent (test-first).\n\n"
            f"**Tests:** {test_summary}\n\n"
            "Instructions incorporated (in order, including mid-task additions):\n\n"
            + "\n".join(f"- {x}" for x in incorporated)
        )
        pr = _run(
            ["gh", "pr", "create",
             "--title", commit_title,
             "--body", pr_body,
             "--head", branch],
            cwd=repo_dir, env=genv,
        )
        pr_url = pr.stdout.strip().splitlines()[-1] if pr.stdout.strip() else "(PR created)"
        print(f"[pr] {pr_url}")

        _check(handle, 3, "done")
        session = get_session(handle)
        session["status"] = "done"
        session["stage"] = "done"
        session["activity"] = ""
        session["last_pr"] = pr_url
        session["updated_at"] = _now_iso()
        put_session(handle, session)
        linq_send(handle, f"✅ done — {test_summary}\nPR: {pr_url}", session.get("chat_id"))
        return pr_url

    except Exception as e:
        session = get_session(handle)
        session["status"] = "failed"
        session["stage"] = "failed"
        session["activity"] = f"error: {_redact(str(e))[:120]}"
        session["updated_at"] = _now_iso()
        put_session(handle, session)
        print(f"[run_task] failed: {_redact(str(e))}")
        linq_send(handle, f"⚠️ task failed: {_redact(str(e))}", session.get("chat_id"))
        raise


# ---------------------------------------------------------------------------
# Web endpoint — Linq inbound webhook (STUB router)
# ---------------------------------------------------------------------------

@app.function(image=web_image, secrets=[linq_secret])
@modal.fastapi_endpoint(method="POST", label="ethan-linq-webhook")
def webhook_linq(payload: dict):
    """
    Inbound iMessage from Linq (event: message.received) -> status router.

    SAFETY FIRST: ignore anything not from MY_HANDLE so we never touch production
    traffic on this shared line. Then route by session status:
      idle/done/failed -> new task: spawn run_task, reply "on it"
      running          -> queue the text, reply "queued (N pending)"
      awaiting_input   -> record the answer, reply "got it, continuing"
    Always returns 200 fast.
    """
    msg = parse_inbound(payload)
    if not msg or not msg["text"]:
        return {"ok": True}

    handle = msg["handle"]
    if handle != MY_HANDLE:  # <-- the guard: ignore all production senders
        return {"ok": True}

    text, chat_id = msg["text"], msg["chat_id"]
    _log_msg(handle, "user", text)
    session = get_session(handle)
    session["chat_id"] = chat_id
    status = session["status"]

    if status in ("idle", "done", "failed"):
        session["status"] = "running"
        session["repo"] = DEFAULT_REPO
        session["promptQueue"] = []
        session["answers"] = []
        put_session(handle, session)
        linq_send(handle, "on it 👍", chat_id)
        run_task.spawn(handle, DEFAULT_REPO, text)

    elif status == "running":
        session["promptQueue"].append(text)
        put_session(handle, session)
        linq_send(handle, f"queued ({len(session['promptQueue'])} pending)", chat_id)

    elif status == "awaiting_input":
        session["answers"].append(text)
        put_session(handle, session)
        linq_send(handle, "got it, continuing", chat_id)

    return {"ok": True}


# ---------------------------------------------------------------------------
# Dashboard — live status web app (ASGI: HTML page + /status JSON, same origin)
# ---------------------------------------------------------------------------

DASHBOARD_HTML = """<!doctype html>
<html lang="en" data-theme="night">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<title>Phoebe · Coding Agent</title>
<link href="https://cdn.jsdelivr.net/npm/daisyui@4.12.10/dist/full.min.css" rel="stylesheet" type="text/css"/>
<script src="https://cdn.tailwindcss.com"></script>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&display=swap" rel="stylesheet">
<style>
  body { font-family:'Inter',system-ui,sans-serif;
         background:radial-gradient(1100px 500px at 75% -10%, #1d2540 0%, #0a0b10 55%); }
  .glow { box-shadow:0 8px 30px rgba(99,102,241,.30); }
  .mono { font-family:ui-monospace,SFMono-Regular,Menlo,monospace; }
  .conv { max-height:70vh; overflow-y:auto; }
  .conv::-webkit-scrollbar{ width:6px; } .conv::-webkit-scrollbar-thumb{ background:#2a2f45; border-radius:3px; }
</style>
</head>
<body class="min-h-screen text-base-content">
  <div class="max-w-5xl mx-auto px-5 py-8">
    <div class="flex items-center justify-between mb-6">
      <div class="flex items-center gap-3">
        <div class="w-11 h-11 rounded-2xl glow flex items-center justify-center text-2xl"
             style="background:linear-gradient(135deg,#6366f1,#22d3ee)">🤖</div>
        <div>
          <div class="text-lg font-semibold leading-tight">Phoebe · iMessage Coding Agent</div>
          <div class="text-xs opacity-60" id="handle"></div>
        </div>
      </div>
      <div id="badge" class="badge badge-lg gap-2 py-4 font-semibold">
        <span id="badgeSpin"></span><span id="statusText">—</span>
      </div>
    </div>

    <div class="grid md:grid-cols-2 gap-5">
      <div class="flex flex-col gap-5">
        <div class="card bg-base-200/70 backdrop-blur border border-base-300">
          <div class="card-body p-5">
            <div class="text-[11px] uppercase tracking-widest opacity-50 mb-1">Current task</div>
            <div id="task" class="text-[15px] leading-relaxed opacity-90">idle — text the agent to start</div>
          </div>
        </div>

        <div class="card bg-base-200/70 backdrop-blur border border-base-300">
          <div class="card-body p-5">
            <div class="text-[11px] uppercase tracking-widest opacity-50 mb-1">
              Activity · <span id="stage" class="opacity-70">—</span>
            </div>
            <div id="activity" class="mono text-sm text-cyan-300">—</div>
          </div>
        </div>

        <div id="plancard" class="card bg-base-200/70 backdrop-blur border border-base-300" style="display:none">
          <div class="card-body p-5">
            <div class="text-[11px] uppercase tracking-widest opacity-50 mb-3">Plan · test-first</div>
            <div id="checklist" class="flex flex-col gap-2"></div>
            <div id="tests" class="text-xs mt-3 opacity-70"></div>
          </div>
        </div>

        <div id="qcard" class="card border border-amber-600/50 bg-amber-500/10" style="display:none">
          <div class="card-body p-5">
            <div class="text-[11px] uppercase tracking-widest text-amber-400/80 mb-1">⏳ Waiting on you</div>
            <div id="question" class="text-[15px] text-amber-200"></div>
          </div>
        </div>

        <div class="card bg-base-200/70 backdrop-blur border border-base-300">
          <div class="card-body p-5">
            <div class="text-[11px] uppercase tracking-widest opacity-50 mb-2">
              Prompt queue · <span id="qcount" class="opacity-70">0</span>
            </div>
            <div id="queue" class="flex flex-col gap-1.5"><div class="opacity-40 italic text-sm">empty</div></div>
          </div>
        </div>

        <div id="prcard" class="card bg-base-200/70 border border-base-300" style="display:none">
          <div class="card-body p-5">
            <div class="text-[11px] uppercase tracking-widest opacity-50 mb-1">Latest pull request</div>
            <a id="pr" href="#" target="_blank" class="link link-success text-sm break-all">—</a>
          </div>
        </div>
      </div>

      <div class="card bg-base-200/70 backdrop-blur border border-base-300">
        <div class="card-body p-5">
          <div class="text-[11px] uppercase tracking-widest opacity-50 mb-3">Conversation</div>
          <div id="conv" class="conv pr-1">
            <div class="opacity-40 italic text-sm">no messages yet</div>
          </div>
        </div>
      </div>
    </div>

    <div class="text-center text-xs opacity-40 mt-6" id="foot"></div>
  </div>

<script>
const BADGE = { idle:'badge-ghost', running:'badge-info', awaiting_input:'badge-warning', done:'badge-success', failed:'badge-error' };
function esc(s){ return (s||'').replace(/&/g,'&amp;').replace(/</g,'&lt;'); }
async function tick(){
  try{
    const r = await fetch('/status',{cache:'no-store'}); const d = await r.json();
    document.getElementById('handle').textContent = 'replying to ' + d.handle;
    const st = d.status || 'idle';
    document.getElementById('statusText').textContent = st.replace('_',' ');
    const badge = document.getElementById('badge');
    badge.className = 'badge badge-lg gap-2 py-4 font-semibold ' + (BADGE[st]||'badge-ghost');
    document.getElementById('badgeSpin').className =
      (st==='running'||st==='awaiting_input') ? 'loading loading-dots loading-xs' : '';
    document.getElementById('stage').textContent = d.stage || '—';
    document.getElementById('task').textContent = d.current_task || 'idle — text the agent to start';
    document.getElementById('activity').textContent = d.activity || '—';

    const plan = document.getElementById('plancard');
    const cl = d.checklist||[];
    if(cl.length){
      plan.style.display='block';
      document.getElementById('checklist').innerHTML = cl.map(it=>{
        const st=it.status; let icon,cls;
        if(st==='done'){ icon='✓'; cls='text-success'; }
        else if(st==='failed'){ icon='✗'; cls='text-error'; }
        else if(st==='active'){ icon='<span class="loading loading-spinner loading-xs"></span>'; cls='text-info font-medium'; }
        else { icon='○'; cls='opacity-40'; }
        return `<div class="flex items-center gap-2 text-sm ${cls}"><span class="w-4 text-center">${icon}</span><span>${esc(it.text)}</span></div>`;
      }).join('');
      document.getElementById('tests').textContent = d.tests||'';
    } else plan.style.display='none';

    const qc = document.getElementById('qcard');
    if(d.last_question){ qc.style.display='block'; document.getElementById('question').textContent = d.last_question; }
    else qc.style.display='none';

    document.getElementById('qcount').textContent = d.queue_count||0;
    const q = document.getElementById('queue');
    q.innerHTML = (d.queue&&d.queue.length)
      ? d.queue.map((x,i)=>`<div class="flex gap-2 text-sm"><span class="opacity-40">${i+1}.</span><span>${esc(x)}</span></div>`).join('')
      : '<div class="opacity-40 italic text-sm">empty</div>';

    const prc = document.getElementById('prcard');
    if(d.last_pr){ prc.style.display='block'; const a=document.getElementById('pr'); a.href=d.last_pr; a.textContent=d.last_pr; }
    else prc.style.display='none';

    const conv = document.getElementById('conv');
    if(d.history&&d.history.length){
      conv.innerHTML = d.history.map(m=>{
        const me = m.role==='user';
        const side = me?'chat-end':'chat-start';
        const color = me?'chat-bubble-primary':'';
        const who = me?'you':'agent';
        return `<div class="chat ${side}"><div class="chat-header text-[10px] opacity-40 mb-0.5">${who}</div>`
             + `<div class="chat-bubble ${color} text-sm">${esc(m.text)}</div></div>`;
      }).join('');
      conv.scrollTop = conv.scrollHeight;
    } else conv.innerHTML = '<div class="opacity-40 italic text-sm">no messages yet</div>';

    document.getElementById('foot').textContent = d.updated_at ? ('last update '+d.updated_at) : '';
  }catch(e){}
}
tick(); setInterval(tick,1500);
</script>
</body>
</html>"""


@app.function(image=web_image)
@modal.asgi_app(label="ethan-dashboard")
def dashboard():
    from fastapi import FastAPI
    from fastapi.responses import HTMLResponse

    web = FastAPI()

    @web.get("/status")
    def status():
        s = get_session(MY_HANDLE)
        q = s.get("promptQueue") or []
        return {
            "handle": MY_HANDLE,
            "status": s.get("status", "idle"),
            "stage": s.get("stage", ""),
            "activity": s.get("activity", ""),
            "current_task": s.get("current_task", ""),
            "last_question": s.get("last_question", ""),
            "queue": q,
            "queue_count": len(q),
            "last_pr": s.get("last_pr", ""),
            "updated_at": s.get("updated_at", ""),
            "history": (s.get("history") or [])[-40:],
            "checklist": s.get("checklist") or [],
            "tests": s.get("tests", ""),
        }

    @web.get("/")
    def index():
        return HTMLResponse(DASHBOARD_HTML)

    return web


# ---------------------------------------------------------------------------
# Local entrypoint — test the full clone -> code -> PR pipeline standalone
#
#   modal run app.py --repo-url https://github.com/you/your-test-repo \
#                    --task "Fix the typo in README.md"
# ---------------------------------------------------------------------------

@app.function(image=web_image, secrets=[linq_secret])
def debug_send(text: str, chat_id: str):
    """Call linq_send once so we can confirm the real Linq outbound endpoint/body.
    The [linq send] status line prints to your terminal under `modal run`."""
    linq_send(MY_HANDLE, text, chat_id)
    return "done — see [linq send] line above"


@app.local_entrypoint()
def test_send(
    text: str = "✅ outbound test from your phoebe agent",
    # chat id captured during discovery — your iMessage chat with the Linq line
    chat_id: str = "a3c0d695-9b4e-4560-9e59-a3b8c32f77a7",
):
    print(debug_send.remote(text, chat_id))


@app.local_entrypoint()
def main(
    repo_url: str = "https://github.com/CHANGEME/your-test-repo",
    task: str = "Add a friendly one-line tagline under the title in README.md.",
    handle: str = "local-test",
):
    print(f"Running task against {repo_url!r} as {handle!r}")
    result = run_task.remote(handle, repo_url, task)
    print("\n=== RESULT ===")
    print(result)
