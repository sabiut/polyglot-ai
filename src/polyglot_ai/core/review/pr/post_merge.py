"""Explicit post-merge operations on the original published checkout."""

from dataclasses import dataclass, replace

from .. import loop_ship as ship
from . import publication as pub


@dataclass(frozen=True)
class Plan:
    action: str
    feature: str
    head: str
    target: str
    local: str
    tip: str
    remote: str
    current: str
    fork: pub.Fork | None
    source_default: str
    source_tip: str
    bindings: tuple[str, str, str]

    def describe(self):
        if self.action == "delete":
            return (
                f"Delete only local {self.feature} at {self.head}. Remote branches stay unchanged."
            )
        sync = (
            f"Push {self.tip} to {self.remote}/{self.source_default} (currently {self.source_tip}).\n"
            if self.fork
            else ""
        )
        return (
            sync
            + f"Switch to local {self.target} and fast-forward from {self.local} to {self.tip}. No branch will be deleted."
        )


def dirty(root):
    return bool(
        ship._git(
            root, "status", "--porcelain", "--untracked-files=all", "--ignore-submodules=none"
        )
    )


def _local_checkout(root, record, status):
    fork = bool(record.get("fork"))
    f = ship.read_facts(root, fork=fork)
    if unread := ship.ssh_problem(f):
        raise ship.ShipError(unread)
    branch, head, target = status.source, status.head, status.target
    if (
        status.state != "merged"
        or not record.get("pushed")
        or (status.url, branch, head, target)
        != (record.get("pr"), record.get("branch"), record.get("commit"), record.get("target"))
        or not f.repo
        or f.busy
        or f.push_problem
        or not f.remote
        or (pub.checkout_id(f), f.remote, f.remote_id, f.target_id)
        != (
            record.get("checkout"),
            record.get("remote"),
            record.get("remote_id"),
            record.get("upstream_id", record.get("target_id")),
        )
        or branch == target
        or f.branch not in (branch, target)
        or not all(ship.valid_branch(root, b) for b in (target, branch))
        or ship._git(root, "rev-parse", "--verify", "refs/heads/" + branch) != head
    ):
        raise ship.ShipError(
            "The checkout or merged request has changed. Inspect the branches manually."
        )
    if dirty(root):
        raise ship.ShipError("Save or stash local changes first.")
    local = ship._git(root, "rev-parse", "--verify", "refs/heads/" + target)
    return f, local


def _check_bindings(facts, bindings):
    if bindings is not None and facts.bindings != bindings:
        raise ship.ShipError("Git transport changed. Refresh and confirm again.")


def prepare(root, record, status, action, *, bindings=None):
    f, local = _local_checkout(root, record, status)
    _check_bindings(f, bindings)
    fork = f.fork
    branch, head, target = status.source, status.head, status.target
    default, tips = pub.advertised(root, f.remote, f)
    if not default or default == branch or not tips.get(default):
        raise ship.ShipError("Cannot verify the source default branch.")
    identity = None
    if fork:
        identity = pub.verify_fork(
            pub.repository(f.remote_url),
            pub.repository(f.target_url),
            bool(pub.gitlab.parse_link(status.url)),
        )
        base, upstream = pub.advertised(root, "upstream", f, push=False)
    else:
        base, upstream = default, tips
        if ship._git(root, "remote", "get-url", f.remote) != ship._git(
            root, "remote", "get-url", "--push", f.remote
        ):
            raise ship.ShipError("Fetch and push destinations differ. Update manually.")
    if base != target or not upstream.get(base) or (fork and default != base):
        raise ship.ShipError("The request must target the matching default branch.")
    if action == "delete":
        if f.branch != target:
            raise ship.ShipError("Switch to the updated default branch first.")
        try:
            ship._git(root, "merge-base", "--is-ancestor", head, local)
        except ship.ShipError as exc:
            raise ship.ShipError(
                f"Nothing deleted. {target} doesn't contain the commits of {branch}, which is "
                "normal after a squash or rebase merge. Check the merged request, then delete "
                f"the branch yourself with: git branch -D {branch}"
            ) from exc
    elif action != "update":
        raise ship.ShipError("Unknown action.")
    return Plan(
        action,
        branch,
        head,
        target,
        local,
        upstream[base],
        f.remote,
        f.branch,
        identity,
        default,
        tips[default],
        f.bindings,
    )


def _fast_forward(root, branch, expected, tip, check_local):
    """Both sync paths must validate after slow host calls and verify the actual result."""
    git = ship._git

    def verify(head):
        if (
            dirty(root)
            or git(root, "symbolic-ref", "HEAD") != "refs/heads/" + branch
            or git(root, "rev-parse", "HEAD") != head
        ):
            raise ship.ShipError(
                "Checkout changed during update. Inspect local and remote branches."
            )

    check_local()
    verify(expected)
    git(root, "merge", "--ff-only", "--no-overwrite-ignore", tip)
    verify(tip)


def execute(root, record, status, plan):
    def check():
        if prepare(root, record, status, plan.action, bindings=plan.bindings) != plan:
            raise ship.ShipError("Branches changed after preview. Refresh before continuing.")

    def check_local():
        # Remote queries can take time. Check local facts again after they finish.
        f, local = _local_checkout(root, record, status)
        _check_bindings(f, plan.bindings)
        if (f.branch, local) != (plan.current, plan.local):
            raise ship.ShipError("Checkout changed after preview. Refresh before continuing.")

        return f

    check()
    verified = check_local()
    git = ship._git
    if plan.action == "delete":
        git(root, "branch", "-d", "--", plan.feature)
        return "Local feature branch deleted."
    with ship.network_env(
        root, "upstream" if plan.fork else plan.remote, push=False, expected=verified
    ) as (env, alias):
        git(
            root,
            "fetch",
            "--no-tags",
            "--no-recurse-submodules",
            "--no-write-fetch-head",
            "--refmap=",
            alias,
            f"refs/heads/{plan.target}:refs/remotes/{'upstream' if plan.fork else plan.remote}/{plan.target}",
            timeout=90,
            env=env,
        )
    check()
    git(root, "merge-base", "--is-ancestor", plan.local, plan.tip)
    if status.merge_commit:
        git(root, "merge-base", "--is-ancestor", status.merge_commit, plan.tip)
    if plan.fork and plan.source_tip != plan.tip:
        verified = check_local()
        ship.push(
            root,
            plan.remote,
            plan.source_default,
            sha=plan.tip,
            expected_tip=plan.source_tip,
            set_upstream=False,
            expected=verified,
        )
        plan = replace(plan, source_tip=plan.tip)
        check()
    if plan.current != plan.target:
        check_local()
        git(root, "switch", "--no-overwrite-ignore", plan.target)
        plan = replace(plan, current=plan.target)
    _fast_forward(root, plan.target, plan.local, plan.tip, check_local)
    return (
        f"Updated {plan.target} to {plan.tip[:12]}. Local and remote default branches synchronized."
    )


@dataclass(frozen=True)
class ForkSync:
    checkout: str
    remote: str
    source: str
    target: str
    branch: str
    local: str
    fork_head: str
    upstream_head: str
    identity: pub.Fork
    remote_id: str
    target_id: str
    bindings: tuple[str, str, str]
    provider: str = "automatic"

    def describe(self):
        return (
            f"{self.source} · {self.branch} · {self.fork_head}\n"
            f"Upstream {self.target} · {self.upstream_head}\n"
            f"Local {self.branch} · {self.local}\n"
            "Fast-forward the fork and local default branch to the upstream commit. No history will be rewritten."
        )


def before_work(root, provider="automatic", *, bindings=None):
    f = ship.read_facts(root, fork=True)
    if unread := ship.ssh_problem(f):
        raise ship.ShipError(unread)
    if not f.repo or f.busy or f.push_problem or not f.remote or not f.branch or dirty(root):
        raise ship.ShipError("Open a clean fork checkout with a separate upstream remote.")
    _check_bindings(f, bindings)
    branch, tips = pub.advertised(root, f.remote, f)
    base, refs = pub.advertised(root, "upstream", f, push=False)
    if branch != f.branch or base != branch or not tips.get(branch) or not refs.get(base):
        raise ship.ShipError(
            "Check out the matching default branch of the fork and upstream first."
        )
    source, target = pub.repository(f.remote_url), pub.repository(f.target_url)
    identity = pub.verify_fork(source, target, pub.is_gitlab(target, provider))
    return ForkSync(
        pub.checkout_id(f),
        f.remote,
        source,
        target,
        branch,
        f.head,
        tips[branch],
        refs[base],
        identity,
        f.remote_id,
        f.target_id,
        f.bindings,
        provider,
    )


def sync_before_work(root, plan):
    def check_local():
        f = ship.read_facts(root, fork=True)
        if unread := ship.ssh_problem(f):
            raise ship.ShipError(unread)
        _check_bindings(f, plan.bindings)
        if (
            not f.repo
            or f.busy
            or f.push_problem
            or dirty(root)
            or (pub.checkout_id(f), f.remote, f.remote_id, f.target_id, f.branch, f.head)
            != (plan.checkout, plan.remote, plan.remote_id, plan.target_id, plan.branch, plan.local)
        ):
            raise ship.ShipError("Checkout or fork changed. Inspect both branches before retrying.")

        return f

    def check():
        if before_work(root, plan.provider, bindings=plan.bindings) != plan:
            raise ship.ShipError("Fork or upstream changed. Preview again.")
        return check_local()

    verified = check()
    git = ship._git
    with ship.network_env(root, "upstream", push=False, expected=verified) as (env, alias):
        git(
            root,
            "fetch",
            "--no-tags",
            "--no-recurse-submodules",
            "--no-write-fetch-head",
            "--refmap=",
            alias,
            f"refs/heads/{plan.branch}:refs/remotes/upstream/{plan.branch}",
            timeout=90,
            env=env,
        )
    check()
    try:
        for head in (plan.local, plan.fork_head):
            git(root, "merge-base", "--is-ancestor", head, plan.upstream_head)
    except ship.ShipError as exc:
        raise ship.ShipError(
            "Fork is ahead, diverged or missing history. Fetch both remotes and reconcile manually."
        ) from exc
    if plan.fork_head != plan.upstream_head:
        verified = check()
        ship.push(
            root,
            plan.remote,
            plan.branch,
            sha=plan.upstream_head,
            set_upstream=False,
            expected=verified,
            expected_tip=plan.fork_head,
        )

    if before_work(root, plan.provider, bindings=plan.bindings) != replace(
        plan, fork_head=plan.upstream_head
    ):
        raise ship.ShipError("Checkout changed. Check the fork before updating locally.")
    _fast_forward(root, plan.branch, plan.local, plan.upstream_head, check_local)
    return f"Fork and local {plan.branch} synchronized at {plan.upstream_head[:12]}."


def fetch_history(root, expected, provider="automatic"):
    """Fetch branch objects without moving local branches, HEAD or the index."""

    def check():
        fresh = ship.read_facts(root, fork=expected.fork)
        if unread := ship.ssh_problem(fresh):
            raise ship.ShipError(unread)
        _check_bindings(fresh, expected.bindings)
        if (
            (fresh.remote_id, fresh.remote, fresh.target_id, fresh.git_dir)
            != (expected.remote_id, expected.remote, expected.target_id, expected.git_dir)
            or fresh.busy
            or fresh.push_problem
            or not fresh.remote
        ):
            raise ship.ShipError("Remote or checkout changed. Refresh before fetching.")
        return fresh

    fresh = check()
    remotes = [fresh.remote]
    if fresh.fork:
        source = pub.repository(fresh.remote_url)
        pub.verify_fork(
            source,
            pub.repository(fresh.target_url),
            pub.is_gitlab(pub.repository(fresh.target_url), provider),
        )
        remotes.append("upstream")
    for remote in remotes:
        if (
            ship._git(root, "remote", "get-url", remote)
            != ship._git(root, "remote", "get-url", "--push", remote)
            and remote == fresh.remote
        ):
            raise ship.ShipError("Fetch and push URLs differ. Fetch the intended history manually.")
        check()
        with ship.network_env(root, remote, push=False, expected=expected) as (env, alias):
            ship._git(
                root,
                "fetch",
                "--no-tags",
                "--no-recurse-submodules",
                "--no-write-fetch-head",
                "--refmap=",
                alias,
                "refs/heads/*:refs/remotes/" + remote + "/*",
                timeout=90,
                env=env,
            )
        check()


def compare_fork(root, plan):
    if before_work(root, plan.provider, bindings=plan.bindings) != plan:
        raise ship.ShipError("Fork changed. Refresh before comparing.")
    if ship._git(root, "rev-parse", "--is-shallow-repository") == "true":
        raise ship.ShipError("Shallow history. Fetch complete history before comparing.")
    left = pub.outgoing(root, plan.fork_head, plan.upstream_head)
    right = pub.outgoing(root, plan.upstream_head, plan.fork_head)
    local = pub.outgoing(root, plan.local, plan.upstream_head)
    text = "\n".join(
        [
            f"Fork only ({len(left)})",
            *left,
            f"Local only relative to upstream ({len(local)})",
            *local,
            f"Upstream only relative to fork ({len(right)})",
            *right,
        ]
    )
    return not left and not local, text
