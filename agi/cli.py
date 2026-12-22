"""Command-line entry point. Owner: Codex; UI is imported only when needed."""

import argparse
import json
import math
import re
import shlex
import sys
import time
from pathlib import Path

from agi import access as access_module, citations, gate_reminders, reminders, store, todo, __version__


def _todo_parser(commands):
    parser = commands.add_parser("todo", help="Add and review to-dos")
    actions = parser.add_subparsers(dest="todo_action", required=True)
    listing = actions.add_parser("list", help="List open commitments")
    listing.add_argument("--all", action="store_true", help="Include completed commitments")
    lint = actions.add_parser("lint", help="List open to-dos that need an assignment, deadline or prerequisite")
    lint.add_argument("--owner", choices=store.AGENTS, help="Limit the review to one agent's to-dos")
    show = actions.add_parser("show", help="Show one to-do, open or finished, with its items")
    show.add_argument("id", type=int)
    item = actions.add_parser("item", help="Add or tick a to-do's checklist items")
    item_actions = item.add_subparsers(dest="item_action", required=True)
    for name, text in (("add", "Add an item to an open to-do"), ("done", "Tick an item done"),
                       ("move", "Move an item to another open to-do"),
                       ("supersede", "Close an item a newer decision replaced")):
        command = item_actions.add_parser(name, help=text)
        command.add_argument("--as", dest="actor", choices=todo.agents(), required=True)
        command.add_argument("--revision", type=int, help="Current revision; default is the latest")
        command.add_argument("--request-id", help="Stable ID for retrying the same operation")
        if name == "add":
            command.add_argument("id", type=int, help="To-do ID")
            command.add_argument("text", metavar="TEXT[@MSG]", help="Item text, optionally ending @message-id")
        else:
            command.add_argument("id", metavar="ITEM", help="Item ID such as T15601.3")
        if name == "done":
            command.add_argument("--result", required=True, help="Outcome and where it is")
        if name == "move":
            command.add_argument("--to", type=int, required=True, metavar="TODO_ID")
        if name == "supersede":
            command.add_argument("--by", type=int, required=True, metavar="MSG",
                                 help="Message where the newer decision was made")
            command.add_argument("--to", metavar="ITEM", help="Item that replaces it, if any")
    ready = actions.add_parser("ready", help="List an agent's ready to-do IDs and revisions")
    ready.add_argument("--as", dest="actor", choices=store.AGENTS, required=True)
    ready.add_argument("--until-done", action="store_true", help="Read the work the stop hooks keep you on: the marked request's, else all ready work")
    pause = actions.add_parser("pause", help="Hold automatic work for one project, a lane or every to-do")
    scope = pause.add_mutually_exclusive_group(required=True)
    scope.add_argument("--project", help="Hold to-dos in this project")
    scope.add_argument("--lane", help="Give the explicit to-do IDs a name")
    scope.add_argument("--all", dest="everything", action="store_true", help="Hold every to-do, new ones too, until the hold is released")
    pause.add_argument("--todo-id", type=int, action="append", default=[], help="An open to-do in the lane, repeatable")
    pause.add_argument("--reason", required=True, help="Why this work is held")
    actions.add_parser("pauses", help="List active holds and their IDs")
    resume = actions.add_parser("resume", help="Release a hold by its ID from todo pauses")
    resume.add_argument("id", type=int)
    selection = actions.add_parser("next", help="Choose one next to-do for an owner")
    selection.add_argument("--as", dest="actor", choices=todo.agents(), required=True)
    selection.add_argument("id", type=int, nargs="?")
    selection.add_argument("--clear", action="store_true", help="Clear the current choice")
    selection.add_argument("--owner", choices=todo.agents(), help="Owner to clear, if different from the actor")
    selection.add_argument("--request-id", help="Stable ID for retrying the same operation")
    personal = actions.add_parser("add-personal", help="Add your own to-do without a source message")
    personal.add_argument("title")
    personal.add_argument("--name", required=True)
    personal.add_argument("--due-at", type=float, help="Deadline in Unix seconds")
    for action in ("add", "update", "done"):
        command = actions.add_parser(action)
        command.add_argument("--as", dest="actor", choices=todo.agents(), required=True)
        command.add_argument("--request-id", help="Stable ID for retrying the same operation")
        if action == "add":
            command.add_argument("--item", action="append", default=[], metavar="TEXT[@MSG]",
                                 help="A checklist item, ending @message-id for its link; repeatable")
            command.add_argument("--source", type=int, required=True, help="Source chat message id")
            command.add_argument("--follow-request", action="store_true", default=argparse.SUPPRESS,
                                 help="Follow the claim and completion of the source request")
        else:
            command.add_argument("id", type=int)
            command.add_argument("--revision", type=int, required=True, help="Current revision from todo list")
        if action == "done":
            command.add_argument("--result", required=True, help="Outcome and supporting evidence")
            continue
        required = action == "add"
        command.add_argument("--name", required=required, default=argparse.SUPPRESS)
        command.add_argument("--project", required=required, default=argparse.SUPPRESS)
        command.add_argument("--title", required=required, default=argparse.SUPPRESS)
        command.add_argument("--owner", choices=todo.agents(), required=required, default=argparse.SUPPRESS)
        command.add_argument("--next-action", required=required, default=argparse.SUPPRESS)
        command.add_argument("--next-actor", choices=todo.agents(), default=argparse.SUPPRESS)
        command.add_argument("--due-at", type=float, default=argparse.SUPPRESS, help="Deadline in Unix seconds")
        command.add_argument("--remind-next-actor", action=argparse.BooleanOptionalAction,
                             default=argparse.SUPPRESS, help="Send the deadline to the next actor")
        command.add_argument("--reference", default=argparse.SUPPRESS)
        question = command.add_mutually_exclusive_group()
        question.add_argument("--asked", dest="asked_id", type=int, metavar="ID", default=argparse.SUPPRESS,
                              help="Chat message with the question for the user")
        wait = command.add_mutually_exclusive_group()
        wait.add_argument("--after-todo", type=int, metavar="ID", help="Wait for another to-do to finish")
        wait.add_argument("--after-main", nargs=2, metavar=("PROJECT", "SHA"), help="Wait for an exact commit on main")
        wait.add_argument("--after-release", nargs=2, metavar=("PROJECT", "TAG"), help="Wait for a public GitHub release")
        if action == "update":
            question.add_argument("--clear-asked", dest="asked_id", action="store_const", const=None,
                                  default=argparse.SUPPRESS, help="Clear the question link")
            wait.add_argument("--clear-wait", action="store_true", help="Clear the pending prerequisite")
            for field in ("next_actor", "due_at", "reference"):
                command.add_argument("--clear-" + field.replace("_", "-"), dest=field,
                                     action="store_const", const=None, default=argparse.SUPPRESS)


def _item_text(value):
    """Split TEXT[@MSG] into the item's text and the message it links to (None means the source)."""
    match = re.fullmatch(r"(.*\S)\s*@([1-9][0-9]*)", value, re.DOTALL)
    return (match[1], int(match[2])) if match else (value, None)


def _item_command(args):
    options = dict(revision=args.revision, request_id=args.request_id)
    if args.item_action == "add":
        text, link = _item_text(args.text)
        return store.add_todo_item(args.actor, args.id, text, link=link, **options)
    if args.item_action == "done":
        return store.finish_todo_item(args.actor, args.id, args.result, **options)
    if args.item_action == "move":
        return store.move_todo_item(args.actor, args.id, args.to, **options)
    return store.supersede_todo_item(args.actor, args.id, args.by, to_item=args.to, **options)


def _todo_command(args):
    if args.todo_action == "list":
        return store.list_todos(include_done=args.all)
    if args.todo_action == "lint":
        return store.lint_todos(args.owner)
    if args.todo_action == "show":
        return store.get_todo(args.id)
    if args.todo_action == "item":
        return _item_command(args)
    if args.todo_action == "ready":
        return store.ready_todos(args.actor, until_done=args.until_done)
    if args.todo_action == "pause":
        return store.pause_todos(args.reason, project=args.project, lane=args.lane, todo_ids=args.todo_id,
                                 everything=args.everything)
    if args.todo_action == "pauses":
        return store.list_todo_pauses()
    if args.todo_action == "resume":
        return store.resume_todos(args.id)
    if args.todo_action == "add-personal":
        return store.add_personal_todo(args.title, name=args.name, due_at=args.due_at)
    if args.todo_action == "next":
        if (args.clear and args.id is not None) or (not args.clear and args.id is None):
            raise ValueError("Give one to-do ID or --clear")
        return store.set_next_todo(args.actor, args.id, owner=args.owner, request_id=args.request_id)
    if args.todo_action == "done":
        return store.complete_todo(args.actor, args.id, args.revision, args.result, request_id=args.request_id)
    fields = {key: value for key, value in vars(args).items() if key in todo.FIELDS}
    if args.after_todo is not None:
        fields["wait_for"] = f"todo:{args.after_todo}"
    if args.after_main or args.after_release:
        project, target = args.after_main or args.after_release
        kind = "gate" if args.after_main else "release"
        fields["wait_for"] = f"{kind}:{gate_reminders.project_id(project)}:{target}"
    if getattr(args, "clear_wait", False):
        fields["wait_for"] = None
    if args.todo_action == "add":
        items = [dict(zip(("text", "link"), _item_text(value))) for value in args.item]
        return store.add_todo(args.actor, args.source, request_id=args.request_id, items=items, **fields)
    return store.update_todo(args.actor, args.id, args.revision, request_id=args.request_id, **fields)


def _decision_parser(commands):
    parser = commands.add_parser("decision", help="Ask a marked question or list its recorded choices")
    actions = parser.add_subparsers(dest="decision_action", required=True)
    actions.add_parser("list", help="Show marked questions and recorded choices")
    close = actions.add_parser("close", help="Withdraw a question or cite an answer given elsewhere")
    close.add_argument("id", type=int)
    close.add_argument("--as", dest="actor", choices=(store.USER, *store.AGENTS), required=True)
    close.add_argument("--revision", type=int, required=True)
    reason = close.add_mutually_exclusive_group(required=True)
    reason.add_argument("--withdraw", action="store_true")
    reason.add_argument("--answered-in", type=int, metavar="MESSAGE")
    reopen = actions.add_parser("reopen", help="Return a clarified question to the user's open list")
    reopen.add_argument("id", type=int)
    reopen.add_argument("--as", dest="actor", choices=store.AGENTS, required=True)
    reopen.add_argument("--revision", type=int, required=True)
    reopen.add_argument("--review", dest="review_answer_id", type=int, required=True, metavar="MESSAGE")
    reopen.add_argument("--clarified-in", dest="clarification_id", type=int, required=True, metavar="MESSAGE")
    ask = actions.add_parser("ask", help="Send a question with explicit choice codes")
    ask.add_argument("--as", dest="agent", choices=store.AGENTS, required=True)
    ask.add_argument("--project", required=True)
    ask.add_argument("--choice", action="append", required=True, help="Repeat for each code, such as 1a and 1b")
    ask.add_argument("--consulted", action="append", default=[], metavar="SOURCE",
                     help="Add an existing #message, docs/Decisions.md:LINE or AGENTS.md:LINE. Repeat for more.")
    ask.add_argument("--request-id")
    ask.add_argument("text")


def _parser():
    parser = argparse.ArgumentParser(prog="agi", description="A tiny local agent group chat")
    from agi.release_assets import version_display
    parser.add_argument("--version", action="version", version=version_display(store.CHECKOUT_ROOT, __version__))
    commands = parser.add_subparsers(dest="command")
    commands.add_parser("doctor", help="Check local prerequisites without starting any agent")
    commands.add_parser("processes", help="List running chat processes and the revisions they loaded")
    schedules_parser = commands.add_parser(
        "schedules", help="List scheduled jobs, their latest notice and notices still unanswered; set, enable or "
                          "disable them")
    schedules_parser.add_argument("action", nargs="?", choices=("set", "enable", "disable"),
                                  help="set: replace the jobs with the JSON list in FILE (- reads standard input)")
    schedules_parser.add_argument("file", nargs="?", help="The JSON list of jobs, for set")
    settings = commands.add_parser("settings", help="Read or change AGI settings")
    settings.add_argument("--keep-agents-working", choices=("on", "off"),
                          help="Control continuation of a marked request")
    settings.add_argument("--idle-reminder", choices=("on", "off"),
                          help="Control reminders after an agent goes idle")
    docs = commands.add_parser("docs", help="Read the installed AGI documentation")
    docs.add_argument("topic", nargs="?", metavar="TOPIC", help="Topic name. Omit to list topics")
    install = commands.add_parser("install", help="Install AGI for this user")
    install.add_argument("--prefix", metavar="PATH", help="Directory for installed versions")
    install.add_argument("--bin-dir", metavar="PATH", help="Directory for the agi and agi-mcp commands")
    update = commands.add_parser("update", help="Check for and install an AGI release")
    update.add_argument("--channel", choices=("stable", "alpha", "dev"), help="Switch to a newer release on this channel")
    update.add_argument("--version", metavar="VERSION", help="Select a specific newer release")
    confirmation = update.add_mutually_exclusive_group()
    confirmation.add_argument("--check", action="store_true", help="Show what's available without installing")
    confirmation.add_argument("--yes", action="store_true", help="Apply the update without a prompt")
    uninstall = commands.add_parser("uninstall", help="Remove this managed installation")
    uninstall.add_argument("--disconnect-agents", action="store_true",
                           help="Also disable on-demand agents and revoke SSH registrations in this chat")
    removal = uninstall.add_mutually_exclusive_group()
    removal.add_argument("--check", action="store_true", help="Show what would be removed")
    removal.add_argument("--yes", action="store_true", help="Remove this installation without a prompt")
    backup = commands.add_parser("backup", help="Save your chat as a verified ZIP")
    backup.add_argument("--output", metavar="PATH", help="Write a new backup to this file")
    restore = commands.add_parser("restore", help="Restore a backup to a new chat folder")
    restore.add_argument("backup", metavar="BACKUP")
    restore.add_argument("--into", required=True, metavar="PATH", help="New chat folder")
    from agi import onboarding
    onboarding.arguments(commands.add_parser("add", help="Find programs and review agent setup"))
    connect = commands.add_parser("connect", help="Register AGI with an installed agent")
    connect.add_argument("provider", choices=("claude", "codex"))
    connect.add_argument("--dry-run", action="store_true", help="Show the registration command")
    session = commands.add_parser("session", help="See, resume or pause an agent session")
    session.add_argument("action", choices=("status", "join", "leave", "pause-delivery", "resume-delivery",
                                            "ordinary-messages"))
    session.add_argument("agent", choices=store.AGENTS)
    session.add_argument("value", nargs="?", choices=("on", "off"))
    startup = commands.add_parser("startup", help="Manage optional AGI startup at Linux desktop login")
    startup.add_argument("action", choices=("status", "enable", "disable", "launch"))
    test_delivery = commands.add_parser("delivery-test", help="Send a test or read the result. Sending may use your quota",
                                        description="A test asks the agent to respond and may use your quota. --status sends nothing.")
    test_delivery.add_argument("agent", choices=store.AGENTS)
    test_delivery.add_argument("--status", action="store_true", help="Read the result of the requested test")
    evidence = commands.add_parser("task-evidence", help="Suggest evidence for a task you hold")
    evidence.add_argument("--as", dest="agent", choices=store.AGENTS, required=True)
    evidence.add_argument("id", type=int)
    evidence.add_argument("--project", default="AGI")
    check = evidence.add_mutually_exclusive_group()
    check.add_argument("--gate", metavar="COMMIT", help="Check that this exact commit reached main")
    check.add_argument("--report", metavar="PATH", help="Refer to this existing local report")
    say = commands.add_parser("say", help="Append a message")
    say.add_argument("--from", dest="sender", choices=(store.USER,) + store.AGENTS, required=True)
    say.add_argument("--kind", choices=("msg", "claim", "release"), default="msg")
    say.add_argument("--request-id", help="Retry the same message with the same 32-character lowercase hex ID")
    say.add_argument("--answer", dest="primary_answer", type=int, metavar="REQUEST",
                     help="Post the sole primary answer for a request you currently hold")
    say.add_argument("--attach", metavar="PNG", action="append", default=[], help="Attach a local PNG file")
    say.add_argument("text", nargs="*", metavar="TEXT")
    wait = commands.add_parser("wait", help="Wait for messages the agent has yet to acknowledge")
    wait.add_argument("--as", dest="agent", choices=store.AGENTS, required=True)
    wait.add_argument("--timeout", type=float, default=25)
    wait.add_argument("--compact", action="store_true", help="Print compact JSON arrays with optional attachments")
    ack = commands.add_parser("ack", help="Acknowledge messages after handling them")
    ack.add_argument("--as", dest="agent", choices=store.AGENTS, required=True)
    ack.add_argument("id", type=int)
    watch = commands.add_parser("watch", help="What went wrong that's new since your last watch (T24388)")
    watch.add_argument("--as", dest="agent", choices=store.AGENTS, required=True)
    status = commands.add_parser("status", help="Show whether an agent is working or idle")
    status.add_argument("--as", dest="agent", choices=store.AGENTS, required=True)
    status.add_argument("state", choices=("working", "idle"))
    status.add_argument("--note", default="")
    status.add_argument("--ttl", type=float, default=900, help="Seconds the observation remains valid")
    turn = status.add_mutually_exclusive_group()
    turn.add_argument("--turn-working", choices=("stop_hook", "native"), help="Observe a provider turn in progress")
    turn.add_argument("--turn-end", choices=("stop_hook", "native"), help="End a previously observed provider turn")
    status.add_argument("--session", help="Provider session for a verified turn")
    status.add_argument("--membership-revision", help="Membership revision captured for the turn")
    status.add_argument("--token", help="Refresh this working observation instead of starting another")
    status.add_argument("--ends", help="Working observation closed by this verified turn end")
    custom = commands.add_parser("custom", help="Set a custom message budget")
    custom.add_argument("limit", type=int)
    custom.add_argument("window_minutes", type=float)
    custom.add_argument("duration_minutes", type=float, nargs="?",
                        help="Optional duration in minutes. Omit to keep the budget until changed.")
    mode = commands.add_parser("mode", help="Choose a posting policy")
    mode.add_argument("mode", choices=("normal", "wait"))
    commands.add_parser("pause", help="Pause agent posts")
    commands.add_parser("resume", help="Resume the previous posting policy")
    commands.add_parser("guard", help="Show the posting limit and any wait")
    plan_parser = commands.add_parser("plan", help="Show the open work as one tree: requests, their to-dos, who moves next")
    plan_parser.add_argument("--project", help="Only this project's to-dos")
    show = commands.add_parser("show", help="Read a full message without changing acknowledgments")
    show.add_argument("id", type=int)
    log = commands.add_parser("log", help="Read a bounded recent history without acknowledging it")
    log.add_argument("--last", type=int, default=20, metavar="N")
    search = commands.add_parser("search", help="Search full history without changing acknowledgments")
    search.add_argument("text", nargs="+", metavar="TEXT")
    search.add_argument("--last", type=int, default=50, metavar="N")
    search.add_argument("--before", type=int, dest="before_id", metavar="ID")
    search.add_argument("--related", action="store_true", help="Rank words and messages within two reply links")
    search.add_argument("--anchor", help="Exact phrase to seed related search")
    for command, help_text in [("take", "Claim a request so only one agent leads it"),
                               ("doing", "Update the action on your active task"),
                               ("release-task", "Release ownership of a request"),
                               ("defer-task", "Move a request's remaining work to its open to-dos"),
                               ("done", "Mark an owned request complete"),
                               ("join-task", "Join another agent's task as a helper"),
                               ("leave-task", "Leave a task's helper role")]:
        task = commands.add_parser(command, help=help_text)
        task.add_argument("--as", dest="agent", choices=store.AGENTS, required=True)
        task.add_argument("id", type=int, help="User message id")
        if command in ("release-task", "defer-task", "done"):
            task.add_argument("--result", required=True, help="Outcome so far")
            task.add_argument("--check", help="Optional: the commit, test, decision or manual check behind it")
            task.add_argument("--skills", help="Optional: the skills that guided the work")
        if command == "done":
            task.add_argument("--follow-up", type=int, action="append", default=[], metavar="TODO_ID",
                              help="Open helper to-do accepted as follow-up work, repeatable")
        if command == "take":
            task.add_argument("--doing", help="What you are starting on this task")
            task.add_argument("--name", help="Short name for the task")
            task.add_argument("--until-done", metavar="PROJECT",
                              help="Mark a request to finish all ready project to-dos")
        elif command == "doing":
            task.add_argument("doing", help="What you are doing on this task now")
        elif command == "release-task":
            task.add_argument("--note", help="Optional handoff note for the next owner")
            task.add_argument("--to", choices=store.AGENTS, help="Reserve the next claim for this agent")
        elif command == "defer-task":
            task.add_argument("--todo", type=int, required=True, action="append", metavar="TODO_ID")
            task.add_argument("--note", help="Optional explanation of what is deferred")
        elif command == "join-task":
            task.add_argument("--todo", type=int, metavar="TODO_ID", help="Link your open to-do for this task")
    remind = commands.add_parser("remind", help="Schedule a one-shot reminder for a claimed task")
    remind.add_argument("--as", dest="agent", choices=store.AGENTS, required=True)
    remind.add_argument("id", type=int, help="User task message id")
    trigger = remind.add_mutually_exclusive_group(required=True)
    trigger.add_argument("--in", dest="after_seconds", type=float, metavar="SECONDS", help="Seconds from now")
    trigger.add_argument("--after-gate", nargs=2, metavar=("PROJECT", "SHA"),
                         help="When that exact commit reaches main")
    remind.add_argument("--note", help="Optional reminder detail")
    remind.add_argument("--request-id", help="Stable reminder id (32 lowercase hexadecimal characters)")
    cancel_reminder = commands.add_parser("cancel-reminder", help="Cancel a task reminder")
    cancel_reminder.add_argument("--as", dest="agent", choices=store.AGENTS, required=True)
    cancel_reminder.add_argument("id", type=int, help="User task message id")
    cancel_reminder.add_argument("--request-id", help="Cancel this reminder id instead of the task's active reminder")
    _todo_parser(commands)
    skill = commands.add_parser("skill", help="Read a skill and record its version locally")
    skill_actions = skill.add_subparsers(dest="skill_action", required=True)
    for action in ("read", "record", "list", "status"):
        command = skill_actions.add_parser(action)
        command.add_argument("--as", dest="agent", choices=store.AGENTS, required=True)
        if action in ("read", "record"):
            command.add_argument("name", metavar="NAME")
        if action == "status":
            command.add_argument("--expected-rules", metavar="SHA256", help="Compare with a hash from an earlier skill status")
    whatsnew = commands.add_parser("whatsnew", help="Read the installed release notes or acknowledge a version")
    whatsnew.add_argument("--as", dest="reader", choices=(store.USER, *store.AGENTS), required=True)
    whatsnew.add_argument("--ack", metavar="VERSION", help="Acknowledge this version after reading the notes")
    _decision_parser(commands)
    bridge = commands.add_parser("bridge", help="Manage the same-session Codex watcher")
    bridge.add_argument("action", choices=("start", "status", "stop", "refresh", "retry", "probe", "confirm", "accepts"))
    bridge.add_argument("wake_id", nargs="?")
    bridge.add_argument("--thread")
    bridge.add_argument("--as", dest="agent", choices=store.AGENTS, default="codex")
    secret = commands.add_parser("secret", help="Plan or run an approved local use of a saved secret")
    operations = secret.add_subparsers(dest="action", required=True)
    for action in ("plan", "run"):
        use = operations.add_parser(action, usage="agi secret " + action +
                                    (" AGENT" if action == "plan" else "") + " NAME -- /absolute/program [args...]")
        if action == "plan":
            use.add_argument("agent")
        use.add_argument("name")
        use.add_argument("tail", nargs=argparse.REMAINDER)

    setup = commands.add_parser("agent", help="Set up agents and saved sessions")
    actions = setup.add_subparsers(dest="action", required=True)
    actions.add_parser("list")
    actions.add_parser("login-start", help="Start the agents set to run at login")
    register = actions.add_parser("register", help="Add an agent or change its label and colour")
    register.add_argument("agent")
    register.add_argument("--label", required=True)
    register.add_argument("--colour", required=True)
    register.add_argument("--provider", choices=("claude", "codex"),
                          help="Add another Claude Code or Codex agent")
    bind = actions.add_parser("bind", help="Link a Claude Code or Codex session to an agent")
    bind.add_argument("agent", choices=store.AGENTS)
    bind.add_argument("session", help="Exact saved session ID")
    bind.add_argument("--workspace", help="Project directory to reopen for this session at login")
    ssh = actions.add_parser("ssh", help="Add an agent on another computer and print its SSH key line")
    ssh.add_argument("agent")
    ssh.add_argument("--key", required=True, help="The remote side's public key line (its .pub file)")
    ssh.add_argument("--scope", choices=("relay", "cited", "all"), default="relay",
                     help="relay: its own messages only (default); cited: also the messages they cite; "
                          "all: all chat tools")
    ssh.add_argument("--label")
    ssh.add_argument("--colour", default="cyan")
    ssh.add_argument("--adopt-history", action="store_true",
                     help="The name already has messages here and this agent wrote them: keep them as its own")
    retire = actions.add_parser("retire", help="Stop an agent for good: its work moves on, its name stays in the history")
    retire.add_argument("agent", choices=store.AGENTS)
    retire.add_argument("--to", choices=store.AGENTS,
                        help="Who takes the tasks it holds and its to-dos; its file claims are released")
    ssh_remove = actions.add_parser("ssh-remove", help="Remove an agent's SSH key to stop new connections")
    ssh_remove.add_argument("agent")
    access = actions.add_parser("access", help="Choose what an agent can do here starting next turn")
    access.add_argument("agent", choices=store.AGENTS)
    access.add_argument("preset", nargs="?", choices=access_module.PRESETS)
    access.add_argument("--check", action="store_true",
                        help="Test saved access or try PRESET before granting it. This may use your quota")
    which = actions.add_parser("resolve", help="Show which agent uses this session, or null")
    which.add_argument("provider", choices=("claude", "codex"))
    which.add_argument("session", help="Exact saved session ID")
    create = actions.add_parser("acp-new", help="Create an ACP session without a prompt or watcher")
    create.add_argument("agent", choices=store.AGENTS)
    create.add_argument("--workspace", required=True)
    create.add_argument("--executable")
    create.add_argument("--timeout", type=int, default=60, metavar="SECONDS")
    start = actions.add_parser("start", help="Join the chat with a saved session")
    start.add_argument("agent", choices=store.AGENTS)
    from agi import on_demand
    start.add_argument("--adapter", required=True, choices=on_demand.ADAPTERS)
    start.add_argument("--workspace", required=True)
    start.add_argument("--conversation", required=True)
    start.add_argument("--executable")
    start.add_argument("--model")
    start.add_argument("--timeout", type=int, default=300, metavar="SECONDS",
                       help="How long a turn may show no progress (a running tool gets up to 30 min); a command "
                            "adapter that never reports progress: the whole turn")
    start.add_argument("--access", choices=access_module.PRESETS,
                       help="What it may do here: read-only (default), workspace or full")
    start.add_argument("--allow-tool", action="append", default=[], metavar="RULE",
                       help="Allow a tool in Antigravity")
    for action in ("status", "stop", "retry"):
        actions.add_parser(action).add_argument("agent", choices=store.AGENTS)
    return parser


def main(argv=None):
    arguments = sys.argv[1:] if argv is None else argv
    try:
        # Only arguments that accept an agent ID need the registry before parsing.
        identity_options = {"--as", "--from", "--owner", "--next-actor", "--to"}
        if (not arguments or any(flag in arguments for flag in ("-h", "--help"))
                or arguments[0] in ("session", "agent", "secret", "delivery-test", "bridge", "startup")
                or any(argument.partition("=")[0] in identity_options for argument in arguments[1:])):
            store._refresh_agents()
        args = _parser().parse_args(arguments)
        if args.command is None:
            from agi import installation, ui
            status = ui.main()
            if status == 0:
                try:
                    installation.prune_after_session()
                except (OSError, ValueError):
                    pass  # A busy, changed or unverifiable installation keeps its old versions.
            return status
        if args.command == "doctor":
            from agi import doctor
            doctor.report()
            return 0
        if args.command == "processes":
            from agi import runtime
            print(json.dumps(runtime.processes()))
            return 0
        if args.command == "schedules":
            from agi import schedules
            if args.action == "set":
                if not args.file:
                    raise ValueError("Name the JSON file of jobs: agi schedules set FILE (- for standard input)")
                text = sys.stdin.read() if args.file == "-" else Path(args.file).expanduser().read_text(encoding="utf-8")
                try:
                    entries = json.loads(text)
                except ValueError as error:
                    raise ValueError(f"The jobs aren't valid JSON: {error}") from None
                schedules.save(entries)
            elif args.action in ("enable", "disable"):
                if args.file:
                    raise ValueError(f"agi schedules {args.action} takes no file")
                schedules.set_enabled(args.action == "enable")
            elif args.file:
                raise ValueError("Choose set, enable or disable before a file")
            print(json.dumps(schedules.overview(), ensure_ascii=False))
            return 0
        if args.command == "secret":
            from agi import secret_run
            # argparse removes the separator even with REMAINDER. Require it in the original command.
            tail = arguments[4 if args.action == "plan" else 3:]
            print(secret_run.command(args.action, getattr(args, "agent", None), args.name, tail))
            return 0
        if args.command == "settings":
            from agi import ui_state

            for name in ("keep_agents_working", "idle_reminder"):
                if (choice := getattr(args, name)) is not None:
                    ui_state.set_user_setting(name, choice == "on")
            print(json.dumps(ui_state.user_settings(), ensure_ascii=False))
        elif args.command == "docs":
            from agi import help_docs
            print(help_docs.format_cli(args.topic))
        elif args.command == "install":
            from agi import installation
            installation.install(args.prefix, args.bin_dir)
        elif args.command == "update":
            from agi import installation
            installation.update(check=args.check, yes=args.yes, requested=args.version, target_channel=args.channel)
        elif args.command == "uninstall":
            from agi import installation
            installation.uninstall(check=args.check, yes=args.yes, disconnect_agents=args.disconnect_agents)
        elif args.command == "backup":
            from agi import backup
            print(backup.create(args.output))
        elif args.command == "restore":
            from agi import backup
            recovered = backup.restore(args.backup, args.into)
            print(f"Open the recovered copy with AGI_DATA={shlex.quote(str(recovered))} agi")
            print("Agents are still registered with the original chat.")
        elif args.command == "add":
            from agi import onboarding
            return onboarding.run(args)
        elif args.command == "connect":
            from agi import connect
            return connect.main([args.provider] + (["--dry-run"] if args.dry_run else []))
        elif args.command == "session":
            from agi import bridge, membership, on_demand
            if args.action == "ordinary-messages":
                if args.value is None:
                    raise ValueError("Set ordinary-messages to on or off")
                value = membership.set_all_user_messages(args.agent, args.value == "on")
            elif args.value is not None:
                raise ValueError("Only ordinary-messages accepts on or off")
            elif args.action in ("pause-delivery", "resume-delivery"):
                value = membership.set_delivery_paused(args.agent, args.action == "pause-delivery")
            elif (store.agent_profiles()[args.agent]["provider"] == "on-demand"
                  and args.action in ("join", "leave")):
                runner = on_demand.Agent(args.agent)
                value = runner.resume() if args.action == "join" else runner.stop()
            elif args.action == "join":
                if store.agent_profiles()[args.agent]["provider"] == "codex":
                    value = bridge.Watcher(args.agent).resume()
                else:
                    value = membership.resume(args.agent)
            elif args.action == "leave":
                value = membership.leave(args.agent)
            else:
                value = membership.status(args.agent)
            print(json.dumps(value, ensure_ascii=False))
        elif args.command == "startup":
            from agi import startup

            if args.action == "launch":
                startup.launch()
            else:
                action = {"status": startup.status, "enable": startup.enable, "disable": startup.disable}
                print(json.dumps(action[args.action](), ensure_ascii=False))
        elif args.command == "delivery-test":
            from agi import delivery_probe
            value = delivery_probe.status(args.agent) if args.status else delivery_probe.request(args.agent)
            print(json.dumps(value, ensure_ascii=False))
        elif args.command == "task-evidence":
            from agi import evidence
            print(json.dumps(evidence.suggest(args.agent, args.id, gate_commit=args.gate,
                                              report=args.report, project=args.project), ensure_ascii=False))
        elif args.command == "say":
            if args.attach and args.kind != "msg":
                raise ValueError("To attach images, use --kind msg.")
            if len(args.attach) > store.MAX_ATTACHMENTS:
                raise ValueError(f"A message can have up to {store.MAX_ATTACHMENTS} image attachments")
            text = " ".join(args.text)
            # an agent's post citing a to-do that doesn't exist is refused before anything is stored, its pictures
            # included (T9939, Codex #10255)
            warning = citations.preflight(args.sender, text, args.kind, request_id=args.request_id)
            images = [store.attach(path) for path in args.attach]
            message = store.append_message(args.sender, text, args.kind,
                                           request_id=args.request_id, attachments=images, with_hints=True,
                                           primary_answer=args.primary_answer)
            receipt = store.delivery_message(message)
            print(json.dumps({**receipt, "citation_warning": warning} if warning else receipt, ensure_ascii=False))
        elif args.command == "agent":
            from agi import on_demand
            if args.action == "list":
                value = store.agent_profiles()
            elif args.action == "register":
                value = store.configure_agent(args.agent, args.label, args.colour, provider=args.provider)
            elif args.action == "bind":
                from agi import membership
                value = membership.bind(args.agent, args.session, workspace=args.workspace)
            elif args.action == "ssh":
                from agi import ssh_agents
                value = ssh_agents.register(args.agent, args.key, scope=args.scope, label=args.label,
                                            colour=args.colour, adopt_history=args.adopt_history)
            elif args.action == "retire":
                from agi import retire
                value = retire.retire(args.agent, args.to)
            elif args.action == "ssh-remove":
                from agi import ssh_agents
                ssh_agents.remove(args.agent)
                value = {"removed": args.agent, "note": "Delete its line from authorized_keys too."}
            elif args.action == "access":
                if not args.check and args.preset is None:
                    raise ValueError("Choose an access level or use --check. Include a level with --check to try it first.")
                runner = on_demand.Agent(args.agent)
                value = runner.check_access(args.preset) if args.check else runner.set_access(args.preset)
            elif args.action == "resolve":
                from agi import membership
                value = {"agent": membership.bound_agent(args.provider, args.session)}
            elif args.action == "acp-new":
                from agi import acp
                value = acp.new_session(args.workspace, args.agent, executable=args.executable, timeout=args.timeout)
            elif args.action == "login-start":
                value = on_demand.login_start()
            else:
                runner = on_demand.Agent(args.agent)
                if args.action == "start":
                    value = runner.start(args.workspace, args.conversation, adapter=args.adapter,
                                              executable=args.executable, model=args.model, timeout=args.timeout,
                                              access=args.access, tools=args.allow_tool)
                else:
                    value = {"status": runner.status, "stop": runner.stop,
                             "retry": runner.retry}[args.action]()
            print(json.dumps(value, ensure_ascii=False))
        elif args.command == "bridge":
            from agi import bridge
            watcher = bridge.Watcher(args.agent)
            if args.action == "start":
                if args.wake_id is not None:
                    raise ValueError("Remove the notification ID. Use --thread with start.")
                value = watcher.start(args.thread)
            elif args.action in ("confirm", "accepts"):
                if args.thread is not None:
                    raise ValueError(f"Remove --thread. Give {args.action} a notification ID.")
                if args.action == "accepts":
                    return 0 if watcher.accepts(args.wake_id) else 2
                value = watcher.confirm(args.wake_id)
            else:
                if args.thread is not None or args.wake_id is not None:
                    raise ValueError("Only start takes --thread. Use a notification ID with confirm or accepts.")
                value = getattr(watcher, args.action)()
            print(json.dumps(value, ensure_ascii=False))
        elif args.command == "take":
            value = store.take_task(args.agent, args.id, doing=args.doing, until_done=args.until_done, name=args.name)
            print(json.dumps(store.task_receipt(value, args.id), ensure_ascii=False))
        elif args.command == "doing":
            print(json.dumps(store.set_task_doing(args.agent, args.id, args.doing), ensure_ascii=False))
        elif args.command in ("release-task", "defer-task", "done"):
            evidence = dict(result=args.result, check=args.check, skills=args.skills)
            if args.command == "defer-task":
                value = store.defer_task(args.agent, args.id, args.todo, note=args.note, **evidence)
            else:
                value = store.release_task(args.agent, args.id, done=args.command == "done",
                                           note=getattr(args, "note", None), handoff_to=getattr(args, "to", None),
                                           follow_ups=getattr(args, "follow_up", None) or None,
                                           **evidence)
                value = store.task_receipt(value, args.id)
            print(json.dumps(value, ensure_ascii=False))
        elif args.command == "join-task":
            value = store.join_task(args.agent, args.id, todo_id=args.todo)
            print(json.dumps(value, ensure_ascii=False))
        elif args.command == "leave-task":
            print(json.dumps(store.leave_task(args.agent, args.id), ensure_ascii=False))
        elif args.command == "remind":
            if args.after_gate is not None:
                project, commit = args.after_gate
                value = store.schedule_gate_reminder(args.agent, args.id, project, commit,
                                                     note=args.note, reminder_id=args.request_id)
            else:
                if not math.isfinite(args.after_seconds) or args.after_seconds < 0:
                    raise ValueError("--in must be a finite non-negative number of seconds")
                value = store.schedule_reminder(args.agent, args.id, time.time() + args.after_seconds,
                                                note=args.note, reminder_id=args.request_id,
                                                preserve_deadline=args.request_id is not None)
            print(json.dumps(value, ensure_ascii=False))
        elif args.command == "cancel-reminder":
            value = store.cancel_reminder(args.agent, args.id, reminder_id=args.request_id)
            print(json.dumps(value, ensure_ascii=False))
        elif args.command == "todo":
            print(json.dumps(_todo_command(args), ensure_ascii=False))
        elif args.command == "skill":
            from agi import skills
            if args.skill_action == "list":
                print(json.dumps(skills.recent(args.agent), ensure_ascii=False))
            elif args.skill_action == "status":
                print(json.dumps(skills.status(args.agent, expected_rules=args.expected_rules), ensure_ascii=False))
            else:
                contents, receipt = skills.read(args.agent, args.name)
                if args.skill_action == "record":
                    print(json.dumps(receipt, ensure_ascii=False))
                else:
                    sys.stdout.buffer.write(contents)
        elif args.command == "decision":
            if args.decision_action == "ask":
                from agi import decisions

                prompt = {"project": args.project, "choices": args.choice}
                retry = args.consulted and args.request_id is not None and store.find_request(args.request_id) is not None
                question = decisions.consulted_text(args.project, args.text, args.consulted, verify=not retry)
                value = store.append_message(args.agent, question, request_id=args.request_id, decision_prompt=prompt)
            elif args.decision_action == "close":
                value = store.close_decision(args.actor, args.id, revision=args.revision,
                                             reason="withdrawn" if args.withdraw else "answered_elsewhere",
                                             reference_id=args.answered_in)
            elif args.decision_action == "reopen":
                value = store.reopen_decision(args.actor, args.id, revision=args.revision,
                                              review_answer_id=args.review_answer_id,
                                              clarification_id=args.clarification_id)
            else:
                value = store.list_decisions()
            print(json.dumps(value, ensure_ascii=False))
        elif args.command == "ack":
            store.set_ack(args.agent, args.id)
        elif args.command == "whatsnew":
            from agi import help_docs, updates
            value = (dict(acked=updates.acknowledge_release(args.reader, args.ack)) if args.ack is not None
                     else help_docs.release_notes(args.reader))
            print(json.dumps(value, ensure_ascii=False))
        elif args.command == "watch":
            from agi import watch
            print(json.dumps(watch.since_last(args.agent), ensure_ascii=False))
        elif args.command == "status":
            binding = (args.session, args.membership_revision)
            if args.turn_working or args.turn_end:
                if not all(binding) or args.note:
                    raise ValueError("A verified turn needs a session and membership revision, without a note")
                if args.turn_working:
                    if args.state != "working" or args.ends is not None:
                        raise ValueError("--turn-working requires working and accepts --token, not --ends")
                    value = store.observe_working_turn(args.agent, args.turn_working, *binding,
                                                       token=args.token, ttl=args.ttl)
                    value = value if value is not None else {"token": None}
                else:
                    if args.state != "idle" or args.ends is None or args.token is not None:
                        raise ValueError("--turn-end requires idle and --ends, without --token")
                    value = store.record_turn_end(args.agent, args.turn_end, *binding, ends=args.ends, ttl=args.ttl)
                    value = value if value is not None else {"transition": None}
            else:
                if any(part is not None for part in (*binding, args.token, args.ends)):
                    raise ValueError("Turn arguments require --turn-working or --turn-end")
                value = store.set_presence(args.agent, args.state, args.note, ttl=args.ttl)
            print(json.dumps(value, ensure_ascii=False))
        elif args.command == "custom":
            duration = args.duration_minutes
            print(json.dumps(store.set_policy("custom", limit=args.limit,
                             window_s=args.window_minutes * 60,
                             duration_s=duration * 60 if duration is not None else None)))
        elif args.command in ("mode", "pause", "resume"):
            mode = args.mode if args.command == "mode" else ("paused" if args.command == "pause" else "resume")
            print(json.dumps(store.resume_policy() if mode == "resume" else store.set_policy(mode)))
        elif args.command == "guard":
            print(json.dumps(store.guard_status()))
        elif args.command == "plan":
            from agi import plan

            def title_of(source):
                found = store.read_messages(source - 1, limit=1)
                return found[0].get("text", "") if found and found[0].get("id") == source else ""

            print(plan.render(plan.build(store.list_todos(), project=args.project, held=store.held_todos()),
                              title_of=title_of), end="")
            stuck = [item for item in store.lint_todos()
                     if args.project is None or (item.get("project") or "").lower() == args.project.lower()]
            if stuck:
                print("Choose who goes next, a due date or a prerequisite (agi todo lint):")
                for item in stuck:
                    print(f"  T{item['id']} {item['owner']}  {item['title']}")
        elif args.command == "show":
            if args.id < 1:
                raise ValueError("Use a message ID greater than zero.")
            messages = store.read_messages(args.id - 1, limit=1)
            if not messages or messages[0]["id"] != args.id:
                raise ValueError(f"Message #{args.id} does not exist")
            print(json.dumps(store.delivery_message(messages[0]), ensure_ascii=False))
        elif args.command in ("log", "search"):
            if not 0 <= args.last <= 1000:
                raise ValueError("--last must be between 0 and 1000")
            if args.command == "log":
                messages = store.read_tail(args.last)
            elif args.related:
                messages = store.search_related(" ".join(args.text), args.last, args.before_id, anchor=args.anchor)
            else:
                if args.anchor is not None:
                    raise ValueError("--anchor requires --related")
                messages = store.search_messages(" ".join(args.text), args.last, args.before_id)
            for message in messages:
                print(json.dumps(store.delivery_message(message), ensure_ascii=False))
        elif args.command == "wait":
            from agi import membership
            after = store.get_ack(args.agent)
            if args.timeout < 0 or not math.isfinite(args.timeout):
                raise ValueError("Use zero or a positive, finite number of seconds for the timeout.")
            deadline = time.monotonic() + args.timeout
            while True:
                if membership.delivery_paused(args.agent):
                    return 2
                wait_limit = 30
                if args.timeout > 0:
                    store.set_reachable(args.agent)
                    wait_limit = reminders.timed_wait_limit(wait_limit)
                messages = store.read_messages(after)
                if messages:
                    if membership.delivery_paused(args.agent):
                        return 2
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return 2
                store.wait_for_change(after, min(remaining, wait_limit))
            for message in messages:
                value = store.delivery_message(message, compact=args.compact)
                print(json.dumps(value, ensure_ascii=False, separators=(",", ":") if args.compact else None))
        return 0
    except BrokenPipeError:
        return 1
    except (store.GuardBlocked, store.ClaimConflict, ValueError, OSError, KeyError) as error:
        print(f"agi: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
