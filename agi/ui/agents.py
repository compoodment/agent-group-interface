"""Who is in the chat, as the screen shows them: every agent from the registry (store.agent_profiles), in the
registry's order, with its label, colour and provider. Nothing else in the screen names an agent.

What differs by provider (how a session is started and fixed, the colours Claude and Codex are drawn in until their
profile says otherwise) is kept here, keyed by the profile's provider, with a generic fallback for any other
agent."""

import curses

from agi import connect, membership, agent_registry, store, ui_state

# Per provider: the launch line, where the fix for a stopped connection is, and the
# 256-colour numbers (dark, light background) the name and an @mention are drawn in while the profile keeps the
# provider's default colour. A profile with any other colour is drawn in that colour instead.
PROVIDERS = {
    "claude": {"start": "start {label} with `" + connect.START_CLAUDE + "` and say \"join the chat\"",
               "fix": "in {label}: /mcp → agi → Reconnect", "needs_reachable": True,
               "name": (173, 166), "mention": (180, 137), "basic": curses.COLOR_YELLOW},
    "codex": {"start": "start {label} and say \"join the chat\"", "fix": "reopen {label}",
              "needs_reachable": False, "bridge": True,
              "name": (69, 26), "mention": (69, 26), "basic": curses.COLOR_BLUE},
}
GENERIC_START = "start {label} and say \"join the chat\""
GENERIC_FIX = "reopen {label}"


def read_profiles():
    """{agent: {"label", "colour", "provider"}} in registry order, read from the store: a stat of agents.json.
    Only code off the keyboard and draw thread calls this (the status pass, a command's own thread, startup)."""
    try:
        return store.agent_profiles()
    except (OSError, ValueError):
        return {agent: {"label": agent.capitalize(), "colour": FALLBACK_COLOUR, "provider": "on-demand"}
                for agent in store.AGENTS}


_snapshot = None        # the profiles the last status pass read; the screen draws and types from these
following = False       # True in the running app: profiles() then never reads the store (the drive-stall rule)


def follow():
    """The running screen's input and draw thread never touch the store: from now on profiles() answers
    from the snapshot the status pass hands over (remember), refreshed off that thread."""
    global following
    following = True


def remember(profiles):
    global _snapshot
    _snapshot = dict(profiles)


def profiles():
    """Every agent's profile, in the registry's order. In the app, the status pass's snapshot, so a draw reads
    no disk; otherwise (tests, tools) the store's."""
    if following and _snapshot is not None:
        return _snapshot
    return read_profiles()


FALLBACK_COLOUR = "magenta"


def current_look():
    """What the screen is drawn in: every profile, and the colour you chose for yourself (None: the default). Read
    off the keyboard thread by the status pass (and once at startup); the screen redraws in it when it changes."""
    try:
        mine = ui_state.user_colour()
    except (OSError, ValueError):
        mine = None
    return read_profiles(), mine


def ids():
    """Live choices in registry order. Keep all profiles for names and colours in history."""
    return tuple(agent for agent in store.AGENTS if agent not in store.RETIRED)


def profile(agent):
    return profiles().get(agent) or {"label": agent.capitalize(), "colour": FALLBACK_COLOUR, "provider": "on-demand"}


def label(agent):
    return profile(agent).get("label") or agent.capitalize()


def provider(agent):
    return profile(agent).get("provider") or "on-demand"


def is_native(agent):
    """An agent whose provider has its own session (Claude Code, Codex), as opposed to an on-demand one."""
    return provider(agent) in PROVIDERS


def default_colour(agent):
    """The provider's standard colour for named native sessions, else the shared default."""
    return agent_registry.NATIVE.get(provider(agent), {}).get("colour", FALLBACK_COLOUR)


def provider_look(prof):
    """The hand-tuned look of a provider while the profile still has the provider's default colour, else None."""
    kind = PROVIDERS.get(prof.get("provider"))
    native = agent_registry.NATIVE.get(prof.get("provider"), {})
    if kind and prof.get("colour") == native.get("colour"):
        return kind
    return None


def start_line(agent):
    return PROVIDERS.get(provider(agent), {}).get("start", GENERIC_START).format(label=label(agent))


def fix_line(agent):
    return PROVIDERS.get(provider(agent), {}).get("fix", GENERIC_FIX).format(label=label(agent))


def has_bridge(agent):
    """Whether the session is delivered to through a bridge that also starts its watcher (Codex)."""
    return bool(PROVIDERS.get(provider(agent), {}).get("bridge"))


def resume_function(agent):
    """What rejoins this agent's session: a bridge resumes through its watcher, any other
    through the membership file."""
    if has_bridge(agent):
        def resume(agent, session=None):
            from agi import bridge
            return bridge.Watcher(agent).resume(session=session)
        return resume
    return membership.resume


def has_delivery_test(agent):
    return is_native(agent) or provider(agent) in ("on-demand", "ssh")


def needs_reachable(agent):
    return bool(PROVIDERS.get(provider(agent), {}).get("needs_reachable"))


def clients():
    """The clients AGI can set up for this chat, {client: name}: what /connect offers."""
    return dict(connect.CLIENTS)


def client_agent(client):
    """The agent a client's session joins as: the one whose provider is that client."""
    return next((agent for agent, prof in profiles().items() if not prof.get("retired") and prof.get("provider") == client), None)


def sentence(names):
    """"A", "A and B", "A, B and C"."""
    names = list(names)
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1] if names else ""


def placeholder(joined=None, *, any_joined=False):
    """The empty box's hint: who a message reaches. `joined`, when given, is the agents that can read it now: a
    registered agent that never joined or isn't currently listening isn't named, as if it would answer (#25914,
    #25924, T29378)."""
    all_ids = ids()
    if not all_ids:
        return "No agents yet · /add to invite one"
    names = [label(agent) for agent in (all_ids if joined is None else joined)]
    if not names:
        return "No agents listening · /who" if any_joined else "Waiting for an agent to join"
    who = (sentence(names) if len(names) <= 3
           else "everyone" if len(names) == len(all_ids)
           else f"{len(names)} agents")
    return f"Message {who} · @ to mention"
