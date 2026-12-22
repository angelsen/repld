"""Git-backed gists: parse a source, clone it (git, then gh), read and fast-forward its state.

Shells out to `git` and `gh` and never reads, stores or forwards a credential:
whatever login the user already has is the one that is used. Runs in the
`repld gist` CLI process, never on a kernel's loop. `parse_source` and
`infer_name` say where a gist comes from and what it is called; `clone` is the
auth ladder; `repo_state`, `fetch_state` and `pull_fast_forward` are the
per-checkout view that `repld gist list` and `repld gist pull` print.
"""

import functools
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

GIT_TIMEOUT_S = 120

_GITHUB = "github.com"
_GIST_HOST = "gist.github.com"
_SHORTHAND = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*/[A-Za-z0-9_][A-Za-z0-9_.-]*")
_SCP_LIKE = re.compile(r"[\w.-]+@([\w.-]+):(\S+)")
_GIST_ID = re.compile(r"[0-9a-f]{8,}")
_AUTH_MARKERS = (
    "could not read Username",
    "Permission denied (publickey)",
    "Authentication failed",
    "gh auth login",
)


@dataclass(frozen=True)
class Source:
    """Where a gist is cloned from: the URL git uses and, on GitHub, its `owner/repo`."""

    url: str
    repo: str
    slug: str | None = None
    shorthand: bool = False


@dataclass(frozen=True)
class CloneResult:
    """Outcome of `clone`: `message` is git's own error or the fix text, `via` the tool that worked."""

    ok: bool
    via: str = ""
    message: str = ""


@dataclass(frozen=True)
class RepoState:
    """One checkout as the working tree and its remote-tracking refs show it, without the network."""

    origin: str | None
    branch: str | None
    dirty: int
    ahead: int | None
    behind: int | None


@dataclass(frozen=True)
class PullResult:
    """What `pull_fast_forward` did: `status` is updated, current, skipped or failed."""

    status: str
    detail: str = ""


def parse_source(ref: str) -> Source:
    """The clone source a user typed: `owner/repo`, an https/ssh/scp-like/file URL, a gist URL or an absolute path.

    Raises `ValueError` for anything else, naming the accepted forms.
    """
    ref = ref.strip()
    if ref.startswith(("./", "../", "~/")):
        resolved = Path(ref).expanduser().resolve()
        return Source(url=str(resolved), repo=_repo_name(str(resolved)))
    if ref.startswith(("/", "file://")):
        return Source(url=ref, repo=_repo_name(ref.removeprefix("file://")))
    if _SHORTHAND.fullmatch(ref):
        if Path(ref).is_dir():
            raise ValueError(
                f"'{ref}' is also a local directory: write ./{ref} to clone that, or https://{_GITHUB}/{ref} for the GitHub repo"
            )
        slug = ref.removesuffix(".git")
        return Source(f"https://{_GITHUB}/{slug}.git", slug.split("/")[1], slug, True)
    scp = _SCP_LIKE.fullmatch(ref)
    if scp:
        return _remote_source(ref, scp.group(1), scp.group(2))
    u = urlparse(ref)
    if u.scheme in ("https", "ssh") and u.hostname:
        return _remote_source(ref, u.hostname, u.path.lstrip("/"))
    raise ValueError(
        f"not a gist source: {ref!r}\n"
        "       expected owner/repo, a git URL (https, ssh, git@host:path), a gist.github.com URL or a path (absolute, ./, ../ or ~/)"
    )


def _remote_source(url: str, host: str, path: str) -> Source:
    """A `Source` for a remote URL, with a GitHub slug (or a gist's id as its repo name) where one exists."""
    if host == _GIST_HOST:
        gist_id = path.removesuffix(".git").rstrip("/").split("/")[-1]
        if not _GIST_ID.fullmatch(gist_id):
            raise ValueError(f"no gist id in {url}")
        return Source(f"https://{_GIST_HOST}/{gist_id}.git", gist_id)
    repo = _repo_name(path)
    parts = path.removesuffix(".git").strip("/").split("/")
    slug = "/".join(parts) if host == _GITHUB and len(parts) == 2 else None
    return Source(url=url, repo=repo, slug=slug)


def _repo_name(path: str) -> str:
    """The last path segment of *path* without a trailing `.git`."""
    return Path(path.rstrip("/")).name.removesuffix(".git")


def infer_name(source: Source, name: str | None = None) -> str:
    """The import name for a cloned gist: *name*, else the repo name minus a leading `gist-`.

    Raises `ValueError` when none is given and the source is a gist (its id is no name),
    or when the result is no Python identifier, asking for `--name`.
    """
    if name is None and urlparse(source.url).hostname == _GIST_HOST:
        raise ValueError("a gist has no name of its own; pass --name NAME")
    chosen = name or re.sub(r"^gist[-_]", "", source.repo).replace("-", "_")
    if not chosen.isidentifier():
        raise ValueError(f"'{chosen}' is not a usable gist name; pass --name NAME")
    return chosen


def is_auth_failure(returncode: int, stderr: str) -> bool:
    """True when a failed git or gh run was refused for lack of credentials, not for another reason."""
    return returncode in (4, 128) and any(m in stderr for m in _AUTH_MARKERS)


def clone(source: Source, dest: Path, *, interactive: bool) -> CloneResult:
    """Clone *source* into the not yet existing *dest*: git, then gh on an auth refusal.

    A shorthand with `gh` logged in goes through `gh` first, which picks the
    user's own protocol. Without a terminal nothing may prompt: a refusal comes
    back as text naming the fix, never as a hang.
    """
    tried_gh = source.shorthand and _gh_ready()
    if tried_gh:
        via_gh = _clone_with_gh(source, dest, interactive)
        if via_gh.ok:
            return via_gh
    via_git, refused = _clone_with_git(source, dest, interactive)
    if via_git.ok or not refused:
        return via_git
    if source.slug and not tried_gh and _gh_ready():
        via_gh = _clone_with_gh(source, dest, interactive)
        if via_gh.ok:
            return via_gh
    return CloneResult(False, message=_format_fix(source, via_git.message))


def _clone_with_git(
    source: Source, dest: Path, interactive: bool
) -> tuple[CloneResult, bool]:
    """Run `git clone`; the second value says the failure was an auth refusal."""
    rc, _, err = _run(
        ["git", "clone", "--quiet", source.url, str(dest)], interactive=interactive
    )
    if rc == 0:
        return CloneResult(True, "git"), False
    return CloneResult(False, message=err.strip()), is_auth_failure(rc, err)


def _clone_with_gh(source: Source, dest: Path, interactive: bool) -> CloneResult:
    """Run `gh repo clone owner/repo`; `ok` with via `gh`, else gh's error text."""
    rc, _, err = _run(
        ["gh", "repo", "clone", source.slug or "", str(dest)], interactive=interactive
    )
    return (
        CloneResult(True, "gh") if rc == 0 else CloneResult(False, message=err.strip())
    )


@functools.cache
def _gh_ready() -> bool:
    """True when `gh` is installed and logged in (a `gh auth status` that exits 0)."""
    if shutil.which("gh") is None:
        return False
    return _run(["gh", "auth", "status"])[0] == 0


def _format_fix(source: Source, error: str) -> str:
    """The failure text for a refused clone, naming what the human can run."""
    lines = [
        f"could not clone {source.url}",
        error.splitlines()[0] if error else "",
        "",
    ]
    lines.append(
        "GitHub answers 'no access' and 'no such repository' the same way: check the name too."
    )
    if shutil.which("gh") is None:
        lines.append(
            "To authenticate: install the GitHub CLI (gh) and run `gh auth login`, or add an ssh key to your account."
        )
    else:
        lines.append("To authenticate, run one of these yourself (repld never does):")
        lines.append("  gh auth login        sign in; repld then retries through gh")
        lines.append("  gh auth setup-git    let git use that login over https")
    return "\n".join(lines)


def repo_state(path: Path) -> RepoState | None:
    """The git state of the checkout at *path*, or None when it is not one. Never touches the network."""
    if not (path / ".git").exists():
        return None
    branch = _git(path, "symbolic-ref", "--short", "-q", "HEAD")
    counts = _git(path, "rev-list", "--left-right", "--count", "@{u}...HEAD")
    behind, ahead = (int(n) for n in counts.split()) if counts else (None, None)
    porcelain = _git(path, "status", "--porcelain", "--untracked-files=no") or ""
    return RepoState(
        origin=_git(path, "remote", "get-url", "origin"),
        branch=branch,
        dirty=len(porcelain.splitlines()),
        ahead=ahead,
        behind=behind,
    )


def describe_head(path: Path) -> str:
    """`branch shortsha` of the checkout's HEAD, for the review `repld gist add` prints."""
    state = repo_state(path)
    branch = state.branch if state and state.branch else "detached HEAD"
    return f"{branch} {_git(path, 'rev-parse', '--short', 'HEAD') or '?'}"


def format_state(state: RepoState) -> str:
    """One bracket-free line for `repld gist list`: origin, branch, then only what is not clean."""
    parts = [state.branch or "detached HEAD"]
    if state.dirty:
        parts.append(f"{state.dirty} dirty")
    if state.ahead:
        parts.append(f"{state.ahead} ahead")
    if state.behind:
        parts.append(f"{state.behind} behind")
    if state.behind is None and state.branch:
        parts.append("no upstream")
    origin = _origin_label(state.origin)
    return f"{origin} {', '.join(parts)}" if origin else ", ".join(parts)


def _origin_label(url: str | None) -> str:
    """`owner/repo` of an origin URL (its last two path segments), or the URL when it has no such shape."""
    if not url:
        return ""
    tail = re.split(r"[:/]", url.removesuffix(".git"))[-2:]
    return "/".join(tail) if len(tail) == 2 and all(tail) else url


def fetch_state(path: Path) -> bool:
    """Run `git fetch` in the checkout at *path* so ahead and behind are current. True on success."""
    return _run(["git", "-C", str(path), "fetch", "--quiet"])[0] == 0


def pull_fast_forward(path: Path) -> PullResult:
    """Fast-forward the checkout at *path* to its upstream, skipping whatever a pull could damage.

    A dirty tree, a detached HEAD, a branch with no upstream and a diverged
    branch are skipped with the reason; only a clean fast-forward moves files.
    """
    state = repo_state(path)
    if state is None:
        return PullResult("skipped", "not a git checkout")
    if state.branch is None:
        return PullResult("skipped", "detached HEAD")
    if state.behind is None:
        return PullResult("skipped", "no upstream branch")
    if state.dirty:
        return PullResult("skipped", f"{state.dirty} uncommitted change(s)")
    rc, _, err = _run(["git", "-C", str(path), "fetch", "--quiet"])
    if rc != 0:
        return PullResult("failed", err.strip() or "fetch failed")
    state = repo_state(path)
    if state is None or state.behind is None:
        return PullResult("failed", "lost the upstream after fetch")
    if state.behind == 0:
        return PullResult(
            "current", f"{state.ahead} commit(s) not pushed" if state.ahead else ""
        )
    if state.ahead:
        return PullResult(
            "skipped", f"diverged ({state.ahead} ahead, {state.behind} behind)"
        )
    return _fast_forward(path)


def _fast_forward(path: Path) -> PullResult:
    """`git pull --ff-only` and the one-line log of what arrived."""
    before = _git(path, "rev-parse", "HEAD")
    rc, _, err = _run(["git", "-C", str(path), "pull", "--ff-only", "--quiet"])
    if rc != 0:
        return PullResult("failed", err.strip() or "pull failed")
    log = _git(path, "log", "--oneline", f"{before}..HEAD") or ""
    return PullResult("updated", log)


def _git(path: Path, *args: str) -> str | None:
    """Stdout of `git -C path ...` stripped, or None when it exits non-zero."""
    rc, out, _ = _run(["git", "-C", str(path), *args])
    return out.strip() if rc == 0 else None


def _run(args: list[str], *, interactive: bool = False) -> tuple[int, str, str]:
    """Run *args* and return (returncode, stdout, stderr); 124 for a timeout, 127 for a missing program."""
    try:
        r = subprocess.run(
            args,
            check=False,
            env=_build_env(interactive),
            capture_output=True,
            text=True,
            timeout=None if interactive else GIT_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired:
        return 124, "", f"{args[0]} timed out after {GIT_TIMEOUT_S}s"
    except FileNotFoundError:
        return 127, "", f"{args[0]} not found on PATH"
    return r.returncode, r.stdout, r.stderr


def _build_env(interactive: bool) -> dict[str, str]:
    """The environment for a child: prompts off unless a human is at a terminal, ssh in batch mode if the user set no ssh command."""
    env = dict(os.environ)
    if interactive:
        return env
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GH_PROMPT_DISABLED"] = "1"
    if "GIT_SSH_COMMAND" not in env and not _git_ssh_configured():
        env["GIT_SSH_COMMAND"] = "ssh -o BatchMode=yes"
    return env


@functools.cache
def _git_ssh_configured() -> bool:
    """True when git config sets `core.sshCommand`, which an env override would shadow."""
    try:
        r = subprocess.run(
            ["git", "config", "--get", "core.sshCommand"],
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError:
        return False
    return bool(r.stdout.strip())
