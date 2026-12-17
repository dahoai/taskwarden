"""The agent loop: run one task from its saved conversation until it finishes, parks waiting on
the owner, or runs out of rounds.

Four tools are built in, not in the host's catalogue: delegate (the chief only), consult (any
agent asks a teammate), escalate (specialists only: parks the task and asks the chief) and
ask_person (every agent). The three agent-to-agent ones queue an ordinary child task and wait on
it (_ask_agent), which keeps the owner out of the loop; only ask_person reaches them.

Everything the app owns (its tables, tools, words, model, how the owner is told) comes through
the Host (taskwarden.host).
"""
from __future__ import annotations

import hashlib
import json
import math
import logging
import re
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from zoneinfo import ZoneInfo

from sqlalchemy import func, select

from . import code as scripting, gate, replies, scan, triggers
from .triggers import DAILY_TASK_CAP
from .folders import USE_SKILL
from .tools import READ, ROUTINE, NeedsConnect, capture_looks

logger = logging.getLogger(__name__)

# A backstop, not a budget: a run checkpoints when its time is up (budget_seconds) and the
# sweeper carries on with it, so real work is never cut short. What ends a run early is a
# loop (stalled) or a conversation too long for the model even after compact (too_long).
MAX_ROUNDS = 60
STALL_REPEATS = 3  # the same tool calls this many rounds in a row is a loop, not work
# Said once, at the first repeat, so the model can change course before the run is stopped.
REPEATED = ("You just made exactly the same call again. Use what it returned, try another way, "
            "or reply to the owner.")
MAX_HISTORY_CHARS = 400_000  # ~100k tokens
# The last call of a turn offers no tools; this tells the model so, and what to say instead.
WRAP_UP = ("You have used all your steps for this turn. Reply to the owner now, in words: "
           "what you did, what you found, and what is left to do next time. Report only what "
           "a tool actually returned -- if you did not get to read something, say so.")
# A reply that states a figure ("266 leads") is claiming a fact about the business. A model
# that had read nothing could invent a whole snapshot and the loop took it as done. The nudge
# gives the model one chance to go read, or to drop the claim.
UNGROUNDED = ("You just stated figures about the business, but you ran no tool this turn, so "
              "they cannot be yours to state. Call the tool that reads them and answer from "
              "its result, or say plainly that you have not read it. Whatever you write next "
              "is your reply to the owner, so write it to them: do not apologise, and do not "
              "mention this instruction.")
# A self-started reply that announces its next step ("Let me find pictures.") and calls
# nothing ends the run on a promise, and nobody is there to say "go". Self-started only: on an
# owner's chat "I'll wait for your go" is a real answer.
UNFINISHED = ("You said what you will do next but called no tool, so nothing happened. Do it "
              "now by calling the tool, or say plainly why it cannot be done now. Whatever you "
              "write next is your reply to the owner, so write it to them: do not apologise, "
              "and do not mention this instruction.")
# A watch task (triggers.WATCHED) reads and nothing else. These words go under its goal; a reply
# that is exactly QUIET finishes it without a message.
# The model's reply ended at the provider's length limit (finish_reason "length"), not because it
# was done. A cut-off answer is half an answer; a cut-off call has broken arguments. The first is
# asked for again, shorter, once; the second is never run.
CUT_TEXT = ("Your last reply was cut off by the length limit, so the owner would have got half of "
            "it. Write the whole reply again, shorter: the answer first, then only the details the "
            "owner needs. Whatever you write next is your reply to the owner, so write it to them: "
            "do not apologise, and do not mention this instruction.")
CUT_TOOL = ("Not run: your reply was cut off by the length limit before this call was complete. "
            "Make the call again with shorter arguments, or call a different tool.")
MAX_CUT_CALLS = 2  # turns whose calls were cut off, in one run, before it wraps up instead
QUIET = "NOTHING_TO_REPORT"
WATCH_REFUSED = "Refused: you are only watching. Say in your report what should be done."
OVER_BUDGET = "{name} has used today's budget of {limit} tokens, so this stops here until tomorrow."
TASK_OVER_BUDGET = "{name} used the {limit} tokens this task may spend, so it stops here."
WATCHING = ("You are only watching: you can read, nothing else. If nothing here needs the "
            f"owner, reply with exactly {QUIET}. Otherwise tell them, briefly, what needs them.")
# An unattended run (a routine or a trigger nobody is waiting on, host.unattended) ends in one of
# three outcomes: a report, QUIET (nothing worth a message: no post, nobody woken), or COULD_NOT
# (the work wasn't done: the task fails, so a run that gave up never passes for one that worked).
COULD_NOT = "COULD_NOT:"
UNATTENDED = ("Nobody is waiting on this run. When you are done: if nothing here needs the owner, "
              f"reply with exactly {QUIET}. If you could not do the work, start your reply with "
              f"{COULD_NOT} and say why in one sentence. Otherwise report briefly what you did.")
_ANNOUNCES = re.compile(r"\b(?:let me|i'll|i will|i'm going to|je vais|laissez-moi|voy a|déjame)\b",
                        re.IGNORECASE)
_FIGURE = re.compile(r"\d")
# Digits that are not a claim about the business: a phone number, a clock time.
_NOT_A_FIGURE = re.compile(
    r"\+?\d[\d\s().-]{6,}\d|\b\d{1,2}:\d{2}\b|\b\d{1,2}\s?(?:am|pm|h)\b", re.IGNORECASE)
# Tool messages that carry no result: they cannot ground a figure.
_NO_RESULT = ("Refused", "Waiting for your approval", "Not sent", "Owner declined", "Tool error")

MAX_ASK_DEPTH = 2  # a task this deep in a hand-off chain answers; it cannot hand off again
# A send is saved as possibly sent before it runs: if the process dies mid-send, the resumed run
# reads this instead of sending again, and the duplicate guard knows the message.
MAYBE_SENT = ("Unknown: the run stopped while this was being sent, so it may have gone out. "
              "Check before sending it again.")
# The same for any other call that changes something (a refund, a booking, a record): saved
# before it runs, so a resumed run checks instead of doing it again.
MAYBE_DONE = ("Unknown: the run stopped while this was running, so it may have been done. "
              "Check before doing it again.")
# A call the run never reached before it stopped (a restart mid-round).
NOT_RUN = "Not run: the run stopped before this call. Call it again if it is still needed."
# What a call made in practice reads: not run, and the report says what would have been done.
# A call the run had no time left for: answered so the next request carries no open call,
# and the next run (queued at the round's end) makes it again.
OUT_OF_TIME = ("Not run: this run's time is up. The work carries on in a moment; make this call "
               "again then.")
PRACTICE = ("Practice mode: not done, nothing was sent or changed.\n{call}\nCarry on with the "
            "request, and list in your report each action you would have taken.")
MAX_DELEGATIONS_PER_TASK = 5  # across every run of the task, approval resumes and retries included
# A tool whose account isn't connected (tools.NeedsConnect): the owner is asked to connect it
# and the task carries on, instead of the agent saying it can't. A task that can't wait says so.
CONNECT_ASK = "Connect {account} so I can carry on."
NOT_CONNECTED = ("Not done: {account} isn't connected, and this task can't wait for the owner "
                 "to connect it. Put it in your report.")
DONE, WAITING, STOPPED = "done", "waiting", "stopped"
STOPPED_BEFORE = "Not run: the owner stopped the task first."
# A message the owner sent while the task was running (host.take_messages).
ADDED = "The owner adds, while you work: {text}"
THINKING = "thinking"

DELEGATE_SCHEMA = {"type": "function", "function": {
    "name": "delegate",
    "description": "Hand a task to a teammate. They work on it in the background and report back.",
    "parameters": {"type": "object", "properties": {
        "agent": {"type": "string", "description": "Teammate id"},
        "task": {"type": "string", "description": "What they should do, with the details they need"},
    }, "required": ["agent", "task"]},
}}

ASK_TEAM_SCHEMA = {"type": "function", "function": {
    "name": "consult",
    "description": "Ask a teammate to do or look up something that needs a tool you do not "
                   "have, and wait for their answer. Never use it to ask who owns what, what "
                   "their job is, or something your own tools can answer.",
    "parameters": {"type": "object", "properties": {
        "agent": {"type": "string", "description": "Teammate id"},
        "question": {"type": "string", "description": "One clear question, with the details they need"},
    }, "required": ["agent", "question"]},
}}

ESCALATE_SCHEMA = {"type": "function", "function": {
    "name": "escalate",
    "description": "Bring a decision you cannot make or a conflict you cannot resolve to the "
                   "Chief, and wait for their guidance. Rare: only for a judgement call or a "
                   "conflict between two sources, never for a fact you could look up.",
    "parameters": {"type": "object", "properties": {
        "question": {"type": "string", "description": "The decision or conflict, stated plainly"},
        "why": {"type": "string", "description": "What you tried, and what you cannot settle"},
    }, "required": ["question"]},
}}

ASK_PERSON_SCHEMA = {"type": "function", "function": {
    "name": "ask_person",
    "description": "Ask the owner a question when a step needs their judgement. Your work pauses until they answer.",
    "parameters": {"type": "object", "properties": {
        "question": {"type": "string", "description": "One clear question"},
        "why": {"type": "string", "description": "What you cannot settle on your own"},
        "choices": {"type": "array", "items": {"type": "string"},
                    "description": "When the answer is one of a few options, up to 4 short "
                                   "answers the owner can tap. They can still type their own."},
    }, "required": ["question"]},
}}

MAX_CHOICES, MAX_CHOICE_CHARS = 4, 80


def states_a_figure(text: str) -> bool:
    """True when a reply carries a number -- the shape an invented snapshot takes.

    ponytail: a fabricated claim with no figure slips past this, which is the ceiling of a
    mechanical check; an eval with a judge is what catches that.
    """
    return bool(_FIGURE.search(_NOT_A_FIGURE.sub("", text or "")))


def announces_a_step(text: str) -> bool:
    """A short reply that says what comes next. A finished report runs longer than this.
    ponytail: phrase list in en/fr/es; a promise worded otherwise slips past."""
    return len(text or "") <= 300 and bool(_ANNOUNCES.search(text or ""))


def fresh_results(history: list) -> bool:
    """True when the loaded history ends in results the model has not answered yet: the calls
    the owner just approved, a teammate's answer, the owner's answer to a question. Those are
    this turn's reading, so a resumed run may report them; older history still is not."""
    for m in reversed(history):
        if m.get("role") != "tool":
            return False
        if not str(m.get("content") or "").startswith(_NO_RESULT):
            return True
    return False


def choices(raw: Any) -> list[str]:
    """The tappable answers an ask_person offered: distinct short strings, at most four."""
    out: list[str] = []
    for c in raw if isinstance(raw, list) else []:
        c = c.strip()[:MAX_CHOICE_CHARS] if isinstance(c, str) else ""
        if c and c not in out:
            out.append(c)
    return out[:MAX_CHOICES]


def answer_dangling(history: list) -> list:
    """Every tool call answered, right after its turn: a run that stopped mid-round left some
    without a result, which providers reject. A call that has one keeps it."""
    out, i = [], 0
    while i < len(history):
        msg = history[i]
        out.append(msg)
        i += 1
        calls = msg.get("tool_calls") if isinstance(msg, dict) and msg.get("role") == "assistant" else None
        if not calls:
            continue
        answered = set()
        while i < len(history) and isinstance(history[i], dict) and history[i].get("role") == "tool":
            answered.add(history[i].get("tool_call_id"))
            out.append(history[i])
            i += 1
        out += [tool_msg(c["id"], NOT_RUN) for c in calls if c.get("id") not in answered]
    return out


def describe_call(tool_name: str, args: dict) -> str:
    """Plain text of exactly what will run. Shown on approval cards."""
    detail = "\n".join(f"{k}: {v}" for k, v in args.items())
    return f"{tool_name}\n{detail}" if detail else tool_name


def pending_calls(pending: dict) -> list[dict]:
    """The approval calls in a pending item. A batch parks several calls under one entry; a
    single call keeps the flat shape."""
    batch = pending.get("batch")
    return list(batch) if batch else [{"tool_call_id": pending.get("tool_call_id", ""),
                                      "tool": pending.get("tool", ""), "args": pending.get("args") or {}}]


def pending_tool(pending: dict) -> dict:
    """The first call: what the one-line summary names."""
    return pending_calls(pending)[0]


def describe_pending(pending: dict) -> str:
    """Card text for one call or a whole batch."""
    return "\n\n".join(describe_call(c["tool"], c.get("args") or {}) for c in pending_calls(pending))


def loaded_skills(host, agent: Any, task: Any, history: list[dict]) -> set[str]:
    """The skills this run starts with: what the host preloads for this task, and every skill
    an earlier run of the task loaded (read back from its own messages, so a resume keeps them)."""
    folder = agent.folder
    if folder is None or not folder.on_demand:
        return set()
    out: set[str] = set(host.preloaded_skills(agent, task))
    for msg in history:
        for call in msg.get("tool_calls") or []:
            fn = call.get("function") or {}
            if fn.get("name") == USE_SKILL:
                name = parse(fn.get("arguments")).get("name")
                if folder.skill(str(name)) is not None:
                    out.add(str(name))
    return out


def use_skill(agent: Any, args: dict, loaded: set[str]) -> tuple[str, tuple[str, ...]]:
    """(what the model reads, the tools the skill adds). Loading one already loaded is fine."""
    name = str(args.get("name", ""))
    skill = agent.folder.skill(name) if agent.folder else None
    if skill is None:
        return f"Refused: '{name}' is not one of your skills.", ()
    loaded.add(name)
    return f"Skill {name} loaded.\n\n{skill.text}", skill.tools


def assistant_turn(msg: Any) -> dict:
    """The model's turn as it is kept, with its reasoning once. any-llm hands DeepSeek's back
    three times (`reasoning`, `reasoning_content` and `extra_content.deepseek`) and replays it
    from `extra_content` only: kept three times, a thinking run's history tripled."""
    turn = msg.model_dump(exclude_none=True)
    replayed = ((turn.get("extra_content") or {}).get("deepseek") or {}).get("reasoning_content")
    if replayed is not None:
        if turn.get("reasoning_content") == replayed:
            turn.pop("reasoning_content")
        if turn.get("reasoning") == replayed or (turn.get("reasoning") or {}) == {"content": replayed}:
            turn.pop("reasoning")
    return turn


def reasoning_of(msg: Any) -> str:
    """The model's thinking on this turn, wherever the provider put it ("" when it had none)."""
    turn = msg.model_dump(exclude_none=True) if hasattr(msg, "model_dump") else {}
    found = (turn.get("reasoning_content")
             or ((turn.get("extra_content") or {}).get("deepseek") or {}).get("reasoning_content")
             or turn.get("reasoning"))
    if isinstance(found, dict):
        found = found.get("content")
    return found.strip() if isinstance(found, str) else ""


def tool_msg(call_id: str, content: str) -> dict:
    return {"role": "tool", "tool_call_id": call_id, "content": content}


def parse(arguments: Optional[str]) -> dict:
    try:
        args = json.loads(arguments or "{}")
    except json.JSONDecodeError:
        return {}
    return args if isinstance(args, dict) else {}


async def _delegate(host, db, parent: Any, args: dict, teammates: list, states: dict,
                    delegations: int, created_today: int, marked: bool = False) -> tuple[str, bool]:
    """`marked`: the parent read outside text that tried to give orders (scan): the hand-off
    carries the mark, so a teammate can't be used to launder it."""
    agent_id = str(args.get("agent", ""))
    goal = str(args.get("task", "")).strip()
    ids = [a.id for a in teammates if a.id != host.chief]
    if agent_id not in ids:
        return f"Refused: choose one of {', '.join(ids)}.", False
    if states.get(agent_id, host.default_state()).paused:
        return f"Refused: {agent_id} is paused by the owner.", False
    if not goal:
        return "Refused: the task was empty.", False
    if delegations >= MAX_DELEGATIONS_PER_TASK:
        return "Refused: delegation limit for this task reached.", False
    if created_today >= DAILY_TASK_CAP:
        return "Refused: the team's daily task limit is reached.", False
    db.add(host.Task(id=uuid.uuid4(), organization_id=parent.organization_id,
                     agent_id=agent_id, parent_id=parent.id, thread=parent.thread,
                     goal=f"{goal}{scan.TAINT_NOTE}" if marked else goal, status="queued",
                     state=[], attempts=0, origin=parent.origin))
    return f"Queued for {host.agent(agent_id).name}.", True


async def _ancestors(host, db, task: Any) -> tuple[list[str], Optional[str]]:
    """(agents up the hand-off chain, nearest first: they are all waiting on this task; and the
    nearest one's status, so a task whose asker has already ended can stop before it acts)."""
    Task = host.Task
    out, cur, nearest = [], task, None
    while cur.parent_id and len(out) < MAX_ASK_DEPTH + 3:
        cur = (await db.execute(select(Task).where(
            Task.id == cur.parent_id, Task.organization_id == task.organization_id
        ))).scalar_one_or_none()
        if cur is None:
            break
        if not out:
            nearest = cur.status
        out.append(cur.agent_id)
    return out, nearest


async def _ask_agent(host, db, parent: Any, target: str, question: str, states: dict,
                     delegations: int, created_today: int,
                     state: gate.AgentState, marked: bool = False) -> tuple[Optional[dict], bool]:
    """Queue a teammate to answer a question and park the parent until they do.

    Returns (pending, queued). The child is an ordinary task with parent_id set, so the
    sweeper runs it; closing the loop is answer_ask() when it finishes. A refusal comes back
    as an ask_failed pending so the model is told now and can try another route.
    """
    if not question.strip():
        return None, False
    if states.get(target, host.default_state()).paused:
        return {"kind": "ask_failed", "agent": target,
                "error": f"{host.agent(target).name} is paused by the owner."}, False
    if delegations >= MAX_DELEGATIONS_PER_TASK:
        return {"kind": "ask_failed", "agent": target,
                "error": "the hand-off limit for this task is reached"}, False
    if created_today >= DAILY_TASK_CAP:
        return {"kind": "ask_failed", "agent": target,
                "error": "the team's daily task limit is reached"}, False
    if state.paused:
        return None, False
    child = host.Task(id=uuid.uuid4(), organization_id=parent.organization_id,
                      agent_id=target, parent_id=parent.id, thread=parent.thread,
                      goal=f"{question}{scan.TAINT_NOTE}" if marked else question,
                      status="queued", state=[], attempts=0, origin=parent.origin)
    db.add(child)
    return {"kind": "ask_agent", "tool_call_id": "", "agent": target,
            "child_id": str(child.id), "question": question}, True


async def answer_ask(host, db, child: Any, text: str) -> Optional[Any]:
    """Deliver a finished child's answer to the parent waiting on it, and wake the parent.

    Returns the parent if it was waiting, so the caller can re-queue it; None if nobody is
    waiting (a stale child, or the owner answered first). The parent's saved state already
    holds the tool_call placeholder, so the answer lands on the exact call the model made.
    """
    if not child.parent_id:
        return None
    Task = host.Task
    parent = (await db.execute(select(Task).where(
        Task.id == child.parent_id, Task.organization_id == child.organization_id
    ))).scalar_one_or_none()
    if parent is None or parent.status != "waiting":
        return None
    pending = parent.pending or {}
    if pending.get("kind") != "ask_agent" or pending.get("child_id") != str(child.id):
        return None  # the parent moved on, or was already answered
    parent.state = [*(parent.state or []),
                    {"role": "tool", "tool_call_id": pending.get("tool_call_id", ""),
                     "content": f"{host.agent(child.agent_id).name} answered: {text or 'no answer'}"}]
    parent.pending, parent.status, parent.attempts = None, "queued", 0
    return parent


async def asked_to_stop(host, task: Any) -> bool:
    """The owner pressed Stop (host.stop_asked, optional: without it nothing stops a run)."""
    check = getattr(host, "stop_asked", None)
    return bool(check is not None and await check(task))


STATE_OLD = ("{name} stopped: this task was started before an update and can't continue. "
             "Ask again to start it fresh.")


async def check_state_version(host, db, task: Any) -> bool:
    """A task saved under another `host.STATE_VERSION` (its parked approval or state may have a
    different shape) goes through `host.migrate_state(task, have, want)` if the host has one,
    else it fails and says so. A task with no version yet is stamped and runs. Needs the
    `state_version` column; without it nothing is checked."""
    if not hasattr(task, "state_version"):
        return True
    want, have = getattr(host, "STATE_VERSION", 1), task.state_version
    if have is not None and have != want and (task.state or task.pending):
        migrate = getattr(host, "migrate_state", None)
        if migrate is None:
            task.status, task.pending = "failed", None
            host.post_message(db, organization_id=task.organization_id, thread=task.thread,
                              sender=task.agent_id, body=getattr(host, "STATE_OLD", STATE_OLD).format(
                                  name=host.agent(task.agent_id).name),
                              task_id=task.id)
            await answer_ask(host, db, task, "no answer (it was started before an update)")
            await cancel_children(host, db, task)
            await db.commit()
            return False
        await migrate(task, have, want)
    task.state_version = want
    return True


async def record_prompt(host, db, task: Any, system: str) -> None:
    """Remember which system prompt this run used: a short hash on the task, and the text itself
    through `host.save_prompt(db, task, hash, text)` when the host has one. Only a change is saved."""
    if not hasattr(task, "prompt_hashes"):
        return
    h = hashlib.sha256(system.encode()).hexdigest()[:16]
    hashes = list(task.prompt_hashes or [])
    if hashes and hashes[-1] == h:
        return
    save = getattr(host, "save_prompt", None)
    if save is not None:
        await save(db, task, h, system)
    task.prompt_hashes = [*hashes, h][-20:]


async def cancel_children(host, db, task: Any) -> None:
    """`task` ended without finishing: stop every teammate task it started that has not run
    to the end (queued or parked), and theirs in turn. A child already running stops itself
    at its next run (`_ancestors`). Not committed: the caller commits with the task."""
    Task = host.Task
    frontier = [task.id]
    for _ in range(MAX_ASK_DEPTH + 3):
        kids = (await db.execute(select(Task).where(
            Task.parent_id.in_(frontier), Task.organization_id == task.organization_id,
            Task.status.in_(("queued", "waiting", "running"))))).scalars().all()
        if not kids:
            return
        for kid in kids:
            if kid.status != "running":
                kid.status, kid.pending = STOPPED, None
        frontier = [k.id for k in kids]


async def take_added(host, task: Any) -> list[dict]:
    """What the owner wrote since the last look, as user turns (host.take_messages, optional)."""
    take = getattr(host, "take_messages", None)
    texts = await take(task) if take is not None else []
    return [{"role": "user", "content": ADDED.format(text=t)} for t in texts]


async def stop(host, db, task: Any, history: list, did: list[str]) -> str:
    """End the run where it is, at the owner's request. What already ran stays done, every
    call it had not reached is answered as not run, and the chat says what was done."""
    state = [*history]
    calls = next((m.get("tool_calls") for m in reversed(state) if isinstance(m, dict)
                  and m.get("role") == "assistant"), None) or []
    answered = {m.get("tool_call_id") for m in state if isinstance(m, dict) and m.get("role") == "tool"}
    state += [tool_msg(c["id"], STOPPED_BEFORE) for c in calls if c.get("id") not in answered]
    task.state, task.pending, task.status = answer_dangling(state), None, STOPPED
    reply = getattr(host, "STOPPED_REPLY", "Stopped.")
    if did:
        reply += " " + getattr(host, "STOPPED_DID", "Done before that: {did}.").format(did="; ".join(did))
    host.post_message(db, organization_id=task.organization_id, thread=task.thread,
                      sender=task.agent_id, body=reply, task_id=task.id)
    await answer_ask(host, db, task, reply)  # a teammate waiting on this one carries on
    await cancel_children(host, db, task)
    await db.flush()
    return STOPPED


def screen(host, db, task: Any, history: list, tool_name: str, out: Any, actor: str,
           force_ask: bool) -> tuple[Any, bool]:
    """A tool result that tries to give the agent orders (scan.suspicious): a notice goes before
    it, the task is marked, and every outward call from here on asks afresh (force_ask)."""
    why = scan.suspicious(out)
    if why is None:
        return out, force_ask
    scan.taint(history)
    host.audit(db, organization_id=task.organization_id, agent_id=task.agent_id, tool=tool_name,
               risk=None, decision="flag", rule=scan.FLAG_RULE, task_id=task.id, actor=actor)
    return scan.NOTICE.format(why=why) + out, True


def unattended(host, task: Any) -> bool:
    """A run nobody is waiting on: a routine's or a trigger's own task, not a hand-off (a
    teammate who asked always gets an answer). The host can say otherwise (host.unattended)."""
    hook = getattr(host, "unattended", None)
    if hook is not None:
        return hook(task)
    return getattr(task, "parent_id", None) is None and \
        task.origin in (triggers.SCHEDULED, triggers.TRIGGERED)


def opening(host, task: Any) -> str:
    """The first message of a fresh run: the goal, and for a watch or an unattended run the words
    on how it ends."""
    if task.origin == triggers.WATCHED:
        return f"{task.goal}\n\n{getattr(host, 'WATCHING', WATCHING)}"
    if unattended(host, task):
        return f"{task.goal}\n\n{getattr(host, 'UNATTENDED', UNATTENDED)}"
    return task.goal


def mark_from_history(host, db, task: Any, history: list, outside_users: bool) -> bool:
    """Whether the task is marked (scan), checking first what reached its history without
    passing `screen`: a customer's reply, a webhook's goal, a teammate's answer, an approved
    call's result."""
    if scan.tainted(history):
        return True
    if scan.in_history(history, outside_users) is None:
        return False
    scan.taint(history)
    host.audit(db, organization_id=task.organization_id, agent_id=task.agent_id, tool="history",
               risk=None, decision="flag", rule=scan.FLAG_RULE, task_id=task.id, actor="task")
    return True


def quiet(task: Any, text: str, host=None) -> bool:
    """A watch task, or an unattended run, that found nothing: it finishes without a word, and
    wakes nobody."""
    if scan.marker(text).strip(".").upper() != QUIET:
        return False
    return task.origin == triggers.WATCHED or (host is not None and unattended(host, task))


def gave_up(host, task: Any, text: str) -> Optional[str]:
    """An unattended run that says it could not do the work: the why, without the marker."""
    text = scan.marker(text)
    if not unattended(host, task) or not text.upper().startswith(COULD_NOT):
        return None
    return text[len(COULD_NOT):].strip() or "It could not do the work."


async def _finish(host, db, task: Any, history: list, text: str, actor: str,
                  shown: list) -> str:
    history.append({"role": "assistant", "content": text})
    task.state, task.pending, task.status = history, None, DONE
    if quiet(task, text, host):
        await db.flush()
        return DONE
    if (why := gave_up(host, task, text)) is not None:
        task.status = "failed"  # the owner hears why; nobody downstream starts on work not done
        # A gave-up run is not retried the same day (triggers.due): the owner hears it once.
        task.pending = {"gave_up": True}
        await cancel_children(host, db, task)
        await host.finish(db, task, why, list(shown), actor)
        return "failed"
    await host.finish(db, task, text or "Done.", list(shown), actor)
    if triggers.used_by(host):  # whoever waits on this agent's work starts now
        try:  # in a savepoint: a failure there never undoes the finished task
            async with db.begin_nested():
                await triggers.follow(host, db, task, text)
        except Exception:  # noqa: BLE001
            logger.exception("taskwarden_follow_failed task_id=%s", task.id)
    return DONE


async def park(host, db, task: Any, history: list, pending: dict, name: str, actor: str,
               channel: Optional[str] = None, now: Optional[datetime] = None) -> str:
    now = now or datetime.now(timezone.utc)
    # Waiting on a teammate is not the owner's business: no code, no text, no card. The
    # conversation in the thread already shows who was asked.
    internal = pending["kind"] == "ask_agent"
    # `rev`: this proposal's version, new at every park. A decision naming another one (a tab
    # left open while the task resumed and parked again) is refused by decisions.claim.
    pending = {**pending, "parked_at": now.isoformat(), "rev": uuid.uuid4().hex}
    if not internal:
        pending = {**pending, **(await host.owner_fields(db, task))}
    task.state, task.pending, task.status = history, pending, WAITING
    if pending["kind"] == "approval":
        body, summary = describe_pending(pending), \
            f"{name} wants to run {pending_tool(pending)['tool']}."
    elif pending["kind"] == "connect":
        body = CONNECT_ASK.format(account=pending["account"])
        summary = f"{name} needs {pending['account']} connected."
    elif internal:
        asked = host.agent(pending["agent"]).name
        body, summary = f"Asked {asked}: {pending['question']}", f"{name} is waiting on {asked}."
    else:
        body, summary = pending["question"], f"{name} has a question for you."
    host.post_message(db, organization_id=task.organization_id, thread=task.thread,
                      sender=task.agent_id, body=body, kind=pending["kind"], task_id=task.id)
    await db.flush()
    if internal:
        return WAITING  # a teammate is answering; telling the owner would be noise
    await host.notify_parked(db, task, pending, name, actor, channel, summary, body)
    return WAITING


def stalled(history: list, repeats: int = STALL_REPEATS) -> bool:
    """The last `repeats` model turns asked for exactly the same tool calls."""
    calls = [m["tool_calls"] for m in history
             if isinstance(m, dict) and m.get("role") == "assistant" and m.get("tool_calls")]
    if len(calls) < repeats:
        return False

    def sig(tool_calls: list) -> list:
        return sorted((c.get("function", {}).get("name"), c.get("function", {}).get("arguments"))
                      for c in tool_calls)
    last = [sig(c) for c in calls[-repeats:]]
    return all(s == last[0] for s in last)


def too_long(history: list) -> bool:
    return len(json.dumps(seen(history), default=str)) > MAX_HISTORY_CHARS


# A long run is mostly old tool results (97% of the longest runs, 2026-11-04) the model has
# already acted on: those are cut to their opening lines before the run is made to wrap up.
KEEP_RESULTS = 6  # the latest results stay whole
RESULT_HEAD = 500
CLEARED = "\n[The rest was cleared to save room. Call the tool again if you need it.]"


KEEP_TAIL = 8  # the latest messages a summary leaves whole
SUMMARY_PROMPT = ("Summarize the work so far in under 300 words, for yourself to carry on from: what "
                  "was asked, what was done (keep names, numbers and ids exactly), what is left.")
SUMMARY_NOTE = "Summary of your earlier work in this task (the details were cleared to save room):\n"
SUMMARY_INPUT_CHARS = 60_000


async def summarize(client, model: str, host, task: Any, usage, history: list) -> list:
    """Replace the middle of a long history with the model's own summary of it, keeping the
    first message (the goal) and the latest KEEP_TAIL whole. The cut never separates a tool
    result from the call that asked for it. Any failure leaves the history as it was.

    ponytail: the cleared messages are gone from `task.state` (the chat and audit keep what
    mattered); store them and add a search tool if a task ever needs them back."""
    cut = len(history) - KEEP_TAIL
    while cut > 1 and isinstance(history[cut], dict) and history[cut].get("role") == "tool":
        cut -= 1
    if cut <= 1:
        return history
    middle = json.dumps(seen(history[1:cut]), default=str)[-SUMMARY_INPUT_CHARS:]
    try:
        resp = await client.chat.completions.create(
            model=model, extra_body=host.extra_body(model),
            messages=[{"role": "system", "content": SUMMARY_PROMPT},
                      {"role": "user", "content": f"The task: {history[0].get('content')}\n\n"
                                                  f"The messages so far (JSON):\n{middle}"}])
        spend(host, task, usage, resp, model)
        text = host.clean_text(resp.choices[0].message.content or "")
    except Exception:
        logger.exception("taskwarden_summary_failed task_id=%s", task.id)
        return history
    if not text.strip():
        return history
    return [history[0], {"role": "user", "content": SUMMARY_NOTE + text}, *history[cut:]]


def compact(history: list) -> list:
    tools_at = [i for i, m in enumerate(history) if isinstance(m, dict) and m.get("role") == "tool"]
    old = set(tools_at[:-KEEP_RESULTS])

    def cut(msg: dict) -> dict:
        content = msg.get("content")
        if isinstance(content, str) and len(content) > RESULT_HEAD + len(CLEARED):
            return {**msg, "content": content[:RESULT_HEAD] + CLEARED}
        return msg
    return [cut(m) if i in old else m for i, m in enumerate(history)]


# ── Pictures a tool handed the model (taskwarden.tools.look): shown in the next request only ──
MAX_LOOKS = 4
LOOK_TEXT = "The pictures your last tool call returned:"
LOOK_GONE = "(pictures shown to you earlier)"
# Model families that read pictures. A text-only model gets the URLs in words.
# ponytail: a name check; a capability flag when a fifth family needs it.
SEES = ("deepseek", "gpt", "claude", "gemini")


def with_clock(history: list, note: Optional[str]) -> list:
    """The request's copy of the history with the time at the top of its first message. Not
    stored, and fixed for the run, so each round's request starts like the last one did."""
    if not note:
        return history
    first = history[0] if history else None
    if isinstance(first, dict) and first.get("role") == "user" and isinstance(first.get("content"), str):
        return [{**first, "content": f"{note}\n\n{first['content']}"}, *history[1:]]
    return [{"role": "user", "content": note}, *history]


def sees_pictures(model: str) -> bool:
    return any(family in (model or "").lower() for family in SEES)


def seen(history: list) -> list:
    """The history with every picture replaced by a line: a picture is shown once, in the
    request right after the tool that returned it, and never stored (it is large, and a
    signed URL dies)."""
    out = []
    for msg in history:
        content = msg.get("content") if isinstance(msg, dict) else None
        if isinstance(content, list) and any(p.get("type") == "image_url" for p in content
                                             if isinstance(p, dict)):
            # Words that came with the pictures (the owner's message) stay.
            words = [p.get("text", "") for p in content if isinstance(p, dict)
                     and p.get("type") == "text" and p.get("text") != LOOK_TEXT]
            msg = {**msg, "content": "\n\n".join([*words, LOOK_GONE])}
        out.append(msg)
    return out


async def looks(host, images: list, model: str) -> Optional[dict]:
    """One user message carrying the pictures, after the round's tool messages."""
    if not images:
        return None
    if not sees_pictures(model):
        urls = [i for i in images if isinstance(i, str)]
        return {"role": "user", "content": "Your model can't see pictures. Their addresses: "
                + (", ".join(urls) or "none")} if urls else None
    parts: list[dict] = [{"type": "text", "text": LOOK_TEXT}]
    for image in images[:MAX_LOOKS]:
        if url := await host.picture_url(image):
            parts.append({"type": "image_url", "image_url": {"url": url}})
    return {"role": "user", "content": parts} if len(parts) > 1 else None


class Usage:
    """A run's model calls and tokens; `cached` is the part of the input the provider had seen
    (DeepSeek's prompt cache hits, OpenAI's cached tokens), billed at a fraction."""

    def __init__(self) -> None:
        self.requests = self.prompt = self.cached = self.completion = 0

    def add(self, resp: Any, cached_weight: float = 1.0) -> int:
        """Count one response; returns its tokens, in and out, with each cached input token
        counted as `cached_weight` of one (what the provider charges for it next to a miss)."""
        self.requests += 1
        u = getattr(resp, "usage", None)
        if u is None:
            return 0
        prompt = getattr(u, "prompt_tokens", 0) or 0
        completion = getattr(u, "completion_tokens", 0) or 0
        details = getattr(u, "prompt_tokens_details", None)
        cached = min(prompt, getattr(u, "prompt_cache_hit_tokens", 0)
                     or getattr(details, "cached_tokens", 0) or 0)
        self.prompt += prompt
        self.completion += completion
        self.cached += cached
        weight = min(max(cached_weight, 0.0), 1.0)
        return prompt - cached + math.ceil(cached * weight) + completion


def spend(host: Any, task: Any, usage: Usage, resp: Any, model: str) -> None:
    """Count a response against the run and the task (`tasks.tokens`, what a budget sums).
    Cached input counts at the host's `cached_weight(model)`; a host without one counts it in
    full."""
    weigh = getattr(host, "cached_weight", None)
    weight = weigh(model) if weigh is not None else 1.0
    task.tokens = (getattr(task, "tokens", 0) or 0) + usage.add(resp, weight)


async def over_budget(host, db, task: Any) -> Optional[int]:
    """The agent's daily token budget when it is used up, else None. Optional: a host with
    no `token_budget(db, task)` (or one returning None) has no budget. Sums the tokens of the
    agent's tasks touched in the last day, so its Task needs the `tokens` column.

    ponytail: a task touched today counts all its tokens, yesterday's included, and the run
    that crosses the line finishes its round first; per-day counters if that is too coarse."""
    budget = getattr(host, "token_budget", None)
    limit = await budget(db, task) if budget is not None else None
    if not limit:
        return None
    Task = host.Task
    spent = (await db.execute(select(func.coalesce(func.sum(Task.tokens), 0)).where(
        Task.organization_id == task.organization_id, Task.agent_id == task.agent_id,
        Task.updated_at >= datetime.now(timezone.utc) - timedelta(days=1)))).scalar() or 0
    return limit if spent >= limit else None


async def out_of_budget(host, db, task: Any, history: list, did: list[str], name: str,
                        limit: int, *, per_task: bool = False) -> str:
    """The agent spent its day: the run ends (failed, so nothing retries it today), and the
    chat says so and what it had done."""
    task.state, task.pending, task.status = answer_dangling([*history]), None, "failed"
    words = (getattr(host, "TASK_OVER_BUDGET", TASK_OVER_BUDGET) if per_task
             else getattr(host, "OVER_BUDGET", OVER_BUDGET))
    reply = words.format(name=name, limit=limit)
    if did:
        reply += " " + getattr(host, "STOPPED_DID", "Done before that: {did}.").format(did="; ".join(did))
    host.post_message(db, organization_id=task.organization_id, thread=task.thread,
                      sender=task.agent_id, body=reply, task_id=task.id)
    await answer_ask(host, db, task, reply)  # a teammate waiting on this one carries on
    await db.commit()
    return "failed"


async def run_task(host, db, task: Any, *, actor: str = "task",
                   llm: Optional[tuple[Any, str]] = None, now: Optional[datetime] = None,
                   channel: Optional[str] = None, budget_seconds: Optional[float] = None) -> str:
    """One run of a task. With `budget_seconds`, a run still working when the time is up
    checkpoints (status "queued") instead of being cut off mid-tool by its caller's timeout.
    Logs the run's tokens (`taskwarden_run_usage`) however it ends."""
    usage = Usage()
    try:
        return await _run(host, db, task, usage, actor=actor, llm=llm, now=now, channel=channel,
                          budget_seconds=budget_seconds)
    finally:
        if usage.requests:
            logger.info("taskwarden_run_usage task_id=%s agent=%s requests=%s prompt=%s "
                        "cached=%s completion=%s", task.id, task.agent_id, usage.requests,
                        usage.prompt, usage.cached, usage.completion)


async def _run(host, db, task: Any, usage: Usage, *, actor: str, llm: Optional[tuple[Any, str]],
               now: Optional[datetime], channel: Optional[str],
               budget_seconds: Optional[float]) -> str:
    started = time.monotonic()
    ran = 0  # tools run this run: the first always runs, so a run always moves the work on
    now = now or datetime.now(timezone.utc)
    org = task.organization_id
    agent = host.agent(task.agent_id)
    if await host.refuse_run(db, task, actor):
        task.status = "failed"
        await db.commit()
        return task.status
    if not await check_state_version(host, db, task):
        return task.status
    # A trigger's task is never the owner's, whatever the host counts as self-started.
    triggered = task.origin in (triggers.SCHEDULED, triggers.TRIGGERED, triggers.WATCHED)
    # A task that has read a customer's reply carries outside words too: its later runs are
    # self-started, so a reply cannot steer the task into sending or spending on its own.
    replied = replies.woken(task)
    self_started = host.self_started(task) or triggered or replied
    watching = task.origin == triggers.WATCHED  # reads only: enforced here, not in the words
    ctx, company = await host.context(db, org)
    ctx.self_started = self_started
    ctx.agent_id, ctx.task_id = agent.id, str(task.id)  # who runs the tools, for their records
    states = await host.agent_states(db, org)
    state = states.get(agent.id, host.default_state())
    name = state.display_name or agent.name
    business_type = company.get("business_type")
    teammates = host.agents_for(business_type)
    client, model = llm or await host.llm(db, org)

    agent = host.for_business(agent, business_type)  # skills it can't use here drop out
    history = answer_dangling(list(task.state or [])) or [
        {"role": "user", "content": opening(host, task)}]
    # Outside text in this task tried to give orders (scan): every outward call asks afresh.
    force_ask = host.force_ask(task) or mark_from_history(host, db, task, history, self_started)
    loaded = loaded_skills(host, agent, task, history)
    allowed = host.tools_of(agent, business_type)  # a skill never adds a tool this list lacks
    offered = (agent.folder.tools_for(loaded) if agent.folder and agent.folder.on_demand
               else allowed)
    # A task that never waits fixes what it finds under the owner's own rules and hands the
    # rest to teammates: no question and no consult; what needs the owner goes in its report.
    never_waits = host.never_waits(task)

    def connect(tc_id: str, tool_name: str, e: NeedsConnect) -> tuple[Optional[dict], Optional[str]]:
        """(what the task parks on, or the tool message when this task can't wait)."""
        host.audit(db, organization_id=org, agent_id=agent.id, tool=tool_name,
                   risk=host.tools[tool_name].risk, decision="deny", rule="needs_connect",
                   task_id=task.id, actor=actor)
        if never_waits or watching:
            return None, NOT_CONNECTED.format(account=e.account)
        return {"kind": "connect", "tool_call_id": tc_id, "tool": tool_name,
                "account": e.account, "url": e.url}, None

    def offers(n: str) -> bool:  # a watch task is offered its reads, and only those
        return not watching or host.tools[n].risk == READ
    tools = [host.tools[n].schema for n in allowed if n in offered and offers(n)]
    if not never_waits and not watching:
        tools.append(ASK_PERSON_SCHEMA)
    if not watching and agent.folder and (skill_schema := agent.folder.use_skill_schema(loaded)):
        tools.append(skill_schema)  # a watch task reads, loads nothing, and asks no one
    if not watching:
        tools += host.local_schemas(channel, task)
    chain, asker = await _ancestors(host, db, task)
    if asker in ("failed", STOPPED):  # nobody wants the answer any more: no sends, no spends
        return await stop(host, db, task, history, [])
    if watching:
        pass  # no hand-offs: a teammate it woke would act
    elif never_waits:
        tools.append(DELEGATE_SCHEMA)
    elif len(chain) < MAX_ASK_DEPTH:  # deeper than this, the task answers; it never hands off again
        if agent.id == host.chief:
            tools += [DELEGATE_SCHEMA, ASK_TEAM_SCHEMA]
        else:
            tools += [ASK_TEAM_SCHEMA, ESCALATE_SCHEMA]
    # Code mode: a script over the read tools offered here, when the host runs one for this agent.
    scripts = (getattr(host, "code_runner", None) is not None
               and bool(getattr(host, "code_mode", lambda a, t: False)(agent, task)))
    if scripts and (readable := scripting.readable(
            host.tools, {t["function"]["name"] for t in tools})):
        tools.append(scripting.schema(readable))
    else:
        scripts = False
    local_now = now.astimezone(ZoneInfo(ctx.timezone))
    system = {"role": "system", "content": await host.system_prompt(
        db, task, agent, name, teammates, local_now, channel, business_type, self_started, loaded)}
    await record_prompt(host, db, task, system["content"])
    clock = getattr(host, "clock", None)
    note = clock(local_now) if clock else None
    Task = host.Task
    # Work this task already handed to someone counts, so a loop of hand-offs cannot outrun
    # the caps across approval resumes and retries.
    delegations = (await db.execute(select(func.count()).select_from(Task).where(
        Task.parent_id == task.id))).scalar() or 0
    created_today = (await db.execute(select(func.count()).select_from(Task).where(
        Task.organization_id == org,
        Task.created_at >= now - timedelta(days=1)))).scalar() or 0

    # Did a tool actually run this turn (or hand this resumed run a result), and was it asked to go read.
    # A task a trigger started was handed its facts (a teammate's report, an email) in its goal.
    grounded = fresh_results(history) or (task.origin == triggers.TRIGGERED
                                          and task.parent_id is None and len(history) == 1)
    nudged = False
    cut_text = False  # a cut-off reply was already asked for again, shorter
    cut_calls = 0     # turns whose tool calls were cut off, never run
    # What this task has already sent, in every run of it: seeded from the row so a
    # park-and-resume cannot send the same person the same thing again.
    region = host.region(company)
    sent_task: set[str] = set(task.contacted or [])
    # What the agent read in this run, raw, by tool (the last read wins), and what it chose to
    # show from it: posted under its answer, dropped if the run parks instead.
    reads: dict[str, Any] = {}
    shown: list[dict] = []
    did: list[str] = []  # what this run changed or sent, for the owner if they stop it
    summarized = False
    for round_no in range(MAX_ROUNDS):
        if await asked_to_stop(host, task):
            return await stop(host, db, task, history, did)
        history += await take_added(host, task)
        if round_no and too_long(history):
            history = compact(history)
            if too_long(history) and not summarized:  # once a run: a second pass would eat its own summary
                summarized = True
                history = await summarize(client, model, host, task, usage, history)
        if round_no and stalled(history, 2) and not any(
                m.get("content") == REPEATED for m in history if isinstance(m, dict)):
            history.append({"role": "user", "content": REPEATED})
        if round_no and (stalled(history) or too_long(history)):
            logger.warning("team_run_wrapped_up task_id=%s rounds=%s stalled=%s",
                           task.id, round_no, stalled(history))
            break
        if round_no and budget_seconds is not None and time.monotonic() - started > budget_seconds:
            # Out of time but still working: save the run and queue the rest. Not a failure,
            # so the failure count starts over.
            task.state, task.status, task.attempts = list(history), "queued", 0
            return "queued"
        if (cap := getattr(host, "TASK_TOKENS", None)) and (getattr(task, "tokens", 0) or 0) >= cap:
            # One task's ceiling across all its runs: a loop that keeps retrying can't drain the day.
            return await out_of_budget(host, db, task, history, did, name, cap, per_task=True)
        if limit := await over_budget(host, db, task):
            return await out_of_budget(host, db, task, history, did, name, limit)
        await host.mark(org, task.thread, agent.id, THINKING)
        resp = await client.chat.completions.create(
            model=model, extra_body=host.extra_body(model),
            messages=[system, *with_clock(history if sees_pictures(model) else seen(history), note)],
            tools=tools, tool_choice="auto")
        spend(host, task, usage, resp, model)
        history = seen(history)  # the pictures were seen; they are not kept
        msg = resp.choices[0].message
        if (think := getattr(host, "thought", None)) is not None and (text := reasoning_of(msg)):
            await think(org, task.thread, agent.id, text)  # the owner can see why, as it works
        if getattr(resp.choices[0], "finish_reason", None) == "length":
            if msg.tool_calls:
                # The last call's arguments end mid-way, and parse() would have made them {}: a
                # call with nothing in it. None of this turn's calls runs.
                logger.warning("taskwarden_calls_cut_off task_id=%s agent=%s", task.id, agent.id)
                cut_calls += 1
                history.append(assistant_turn(msg))
                history += [tool_msg(tc.id, CUT_TOOL) for tc in msg.tool_calls]
                task.state = list(history)
                if cut_calls >= MAX_CUT_CALLS:
                    break  # to the wrap-up below: a reply with no tools
                continue
            if not cut_text:
                logger.warning("taskwarden_reply_cut_off task_id=%s agent=%s", task.id, agent.id)
                cut_text = True
                kept = host.clean_text(msg.content)
                history += [*([{"role": "assistant", "content": kept}] if kept else []),
                            {"role": "user", "content": CUT_TEXT}]
                task.state = list(history)
                continue
            logger.warning("taskwarden_reply_cut_off_twice task_id=%s agent=%s", task.id, agent.id)
        if not msg.tool_calls:
            text = host.clean_text(msg.content)
            if not grounded and not nudged and states_a_figure(text):
                nudged = True  # one nudge, never a loop
                history += [{"role": "assistant", "content": text},
                            {"role": "user", "content": UNGROUNDED}]
                task.state = list(history)
                continue
            if self_started and not nudged and announces_a_step(text):
                nudged = True  # one nudge per run, whichever it was
                history += [{"role": "assistant", "content": text},
                            {"role": "user", "content": UNFINISHED}]
                task.state = list(history)
                continue
            if not nudged and (check := getattr(host, "unbacked", None)) is not None \
                    and (note := await check(db, task, text)):
                # The report says something was done (sent, booked) and no call behind it did.
                nudged = True
                history += [{"role": "assistant", "content": text}, {"role": "user", "content": note}]
                task.state = list(history)
                continue
            if added := await take_added(host, task):
                # The owner wrote while this was being written: answer that too, in one reply.
                history += [{"role": "assistant", "content": text}, *added]
                task.state = list(history)
                continue
            return await _finish(host, db, task, history, text, actor, shown)
        history.append(assistant_turn(msg))
        parked: Optional[dict] = None
        awaiting: list[dict] = []  # every call in this turn that needs the owner, as one batch
        sent_round: set[str] = set()  # one message per person per response, reworded or not
        pictures: list = []  # what the round's tools handed the model to look at
        for tc in msg.tool_calls:
            if parked is not None:
                history.append(tool_msg(tc.id, "Skipped: waiting on the owner for an "
                                               "earlier step. Call it again later if still needed."))
                continue
            tool_name, args = tc.function.name, parse(tc.function.arguments)
            if (never_waits or watching) and tool_name not in {t["function"]["name"] for t in tools}:
                host.audit(db, organization_id=org, agent_id=agent.id, tool=tool_name, risk=None,
                           decision="deny", rule="watching" if watching else "never_waits",
                           task_id=task.id, actor=actor)
                history.append(tool_msg(tc.id, getattr(host, "WATCH_REFUSED", WATCH_REFUSED)
                                        if watching else host.NEVER_WAITS_REFUSED))
                continue
            if tool_name == "ask_person":
                host.audit(db, organization_id=org, agent_id=agent.id, tool=tool_name,
                           risk=None, decision="allow", rule="asked_owner",
                           task_id=task.id, actor=actor)
                parked = {"kind": "question", "tool_call_id": tc.id,
                          "question": str(args.get("question", "")),
                          "why": str(args.get("why", "")),
                          "choices": choices(args.get("choices"))}
                continue
            if tool_name in ("delegate", "consult", "escalate") and state.setting == gate.OBSERVE:
                # A teammate would act for real: in practice the hand-off is only recorded.
                host.audit(db, organization_id=org, agent_id=agent.id, tool=tool_name,
                           risk=None, decision=gate.OBSERVE, rule="practice",
                           task_id=task.id, actor=actor)
                history.append(tool_msg(tc.id, PRACTICE.format(call=describe_call(tool_name, args))))
                continue
            if tool_name == "delegate" and agent.id == host.chief:
                if state.paused:
                    out, queued, rule = "Refused: agent_paused.", False, "agent_paused"
                else:
                    await host.mark(org, task.thread, agent.id, f"delegate:{args.get('agent', '')}")
                    out, queued = await _delegate(host, db, task, args, teammates, states,
                                                  delegations, created_today, scan.tainted(history))
                    if queued:
                        created_today += 1
                    rule = "delegated" if queued else "delegate_refused"
                delegations += int(queued)
                host.audit(db, organization_id=org, agent_id=agent.id, tool=tool_name,
                           risk=None, decision="allow" if queued else "deny",
                           rule=rule, task_id=task.id, actor=actor)
                history.append(tool_msg(tc.id, out))
                continue
            if tool_name in ("consult", "escalate"):
                # Agent-to-agent: a teammate answers, the owner is not involved unless the
                # team cannot settle it (the model then uses ask_person).
                target = host.chief if tool_name == "escalate" else str(args.get("agent", ""))
                question = str(args.get("question", "")).strip()
                known = [a.id for a in teammates if a.id != agent.id and a.id not in chain]
                if target not in known:
                    out = ("Refused: escalate is for specialists to bring a decision to the "
                           "Chief." if tool_name == "escalate" and agent.id == host.chief
                           else f"Refused: {target} is already waiting on this task. Finish it "
                                f"yourself, or say what is missing." if target in chain
                           else f"Refused: '{target}' is not a teammate you can ask.")
                    history.append(tool_msg(tc.id, out))
                    host.audit(db, organization_id=org, agent_id=agent.id, tool=tool_name,
                               risk=None, decision="deny", rule="ask_target_unknown",
                               task_id=task.id, actor=actor)
                    continue
                await host.mark(org, task.thread, agent.id, f"{tool_name}:{target}")
                pending_ask, queued = await _ask_agent(
                    host, db, task, target, question, states, delegations, created_today, state,
                    scan.tainted(history))
                if queued:
                    created_today += 1
                delegations += int(queued)
                host.audit(db, organization_id=org, agent_id=agent.id, tool=tool_name,
                           risk=None, decision="allow" if queued else "deny",
                           rule=f"{tool_name}d" if queued else f"{tool_name}_refused",
                           task_id=task.id, actor=actor)
                if pending_ask is not None and pending_ask["kind"] == "ask_failed":
                    history.append(tool_msg(tc.id, f"Refused: {pending_ask['error']}."))
                    continue
                if not queued:
                    history.append(tool_msg(tc.id, "Refused: agent_paused."))
                    continue
                pending_ask["tool_call_id"] = tc.id
                parked = pending_ask  # wait for the teammate, not the owner
                continue
            if tool_name == scripting.RUN_CODE and scripts:
                if await asked_to_stop(host, task):
                    return await stop(host, db, task, history, did)
                await host.mark(org, task.thread, agent.id, scripting.RUN_CODE)
                out, calls = await scripting.run(
                    host, db, code=args.get("code"), agent=agent, state=state, task=task,
                    ctx=ctx, offered={t["function"]["name"] for t in tools},
                    self_started=self_started, force_ask=force_ask, actor=actor, reads=reads)
                if calls:
                    grounded = True
                out, force_ask = screen(host, db, task, history, tool_name, out, actor, force_ask)
                history.append(tool_msg(tc.id, out))
                continue
            local = await host.local_call(db, org, tool_name, args, reads, shown)
            if local is not None:
                history.append(tool_msg(tc.id, local))
                continue
            if tool_name == USE_SKILL and agent.folder is not None:
                out, added = host.use_skill(agent, args, loaded)
                skill = str(args.get("name", ""))
                # Counted, so a skill nobody loads shows up stale (folders.SKILLS_HINT, the curator).
                host.audit(db, organization_id=org, agent_id=agent.id, tool=USE_SKILL, risk=READ,
                           decision="allow" if skill in loaded else "deny", rule="skill_loaded"
                           if skill in loaded else "unknown_skill", task_id=task.id, actor=actor,
                           target=skill[:80] or None)
                have = {t["function"]["name"] for t in tools}
                tools[:0] = [host.tools[n].schema for n in allowed
                             if n in added and n not in have and offers(n)]
                history.append(tool_msg(tc.id, out))
                continue
            tool = host.tools.get(tool_name)
            decision = host.decide(agent, tool, state, self_started=self_started, force_ask=force_ask)
            if (decision.outcome == gate.ALLOW and task.origin == triggers.TRIGGERED
                    and tool is not None and tool.risk == ROUTINE):
                # Woken by an email or a teammate's report: words from outside may be steering
                # it, so even routine work that reaches people waits for the owner.
                decision = gate.Decision(gate.ASK, "triggered_needs_owner")
            target = next((str(args[k])[:320] for k in ("to", "phone_number", "contact_info")
                           if isinstance(args, dict) and args.get(k)), None)
            host.audit(db, organization_id=org, agent_id=agent.id, tool=tool_name,
                       risk=tool.risk if tool else None, decision=decision.outcome,
                       rule=decision.rule, task_id=task.id, actor=actor, target=target)
            reach = host.reach_key(tool_name, args, region)
            sent = host.sent_key(tool_name, args, region)
            if decision.outcome in (gate.ASK, gate.ALLOW) and (
                    (sent is not None and sent in sent_task)
                    or (reach is not None and reach in sent_round)):
                host.audit(db, organization_id=org, agent_id=agent.id, tool=tool_name,
                           risk=tool.risk if tool else None, decision="deny",
                           rule="duplicate_send", task_id=task.id, actor=actor)
                history.append(tool_msg(tc.id, "Refused: you already messaged this person in "
                                               "this turn. Do not send it again."))
                continue
            if (decision.outcome in (gate.ASK, gate.ALLOW) and tool is not None
                    and tool.check is not None):
                try:
                    refusal = await host.precheck(tool, ctx, args)
                except NeedsConnect as e:
                    parked, out = connect(tc.id, tool_name, e)
                    if out is not None:
                        history.append(tool_msg(tc.id, out))
                    continue
                if refusal:
                    # Can't work as it stands: say why now, instead of an approval card the
                    # owner would approve only to see it fail, or a send that should not go.
                    host.audit(db, organization_id=org, agent_id=agent.id, tool=tool_name,
                               risk=tool.risk, decision="deny", rule="precheck",
                               task_id=task.id, actor=actor)
                    history.append(tool_msg(tc.id, refusal))
                    continue
            if decision.outcome == gate.OBSERVE:
                history.append(tool_msg(tc.id, PRACTICE.format(
                    call=describe_call(tool_name, host.clean_args(args)))))
                continue
            if decision.outcome == gate.ASK and never_waits:
                history.append(tool_msg(tc.id, host.NEVER_WAITS_NEEDS_OWNER))
                continue
            if decision.outcome == gate.ASK:
                if reach is not None:
                    # Parked: the owner's one click runs the whole batch, so a second send to
                    # the same person would be a second message, not a retry. Not recorded as
                    # sent -- a declined batch sent nothing.
                    sent_round.add(reach)
                # One owner click on the whole batch beats N clicks. A tool message is still
                # owed for every call id, or the next request carries an unanswered call.
                # `rule`: the gate's rule, so the card can tell the owner why they are asked.
                awaiting.append({"tool_call_id": tc.id, "tool": tool_name,
                                 "args": host.clean_args(args), "rule": decision.rule})
                continue
            if decision.outcome == gate.ALLOW:
                if ran and budget_seconds is not None and time.monotonic() - started > budget_seconds:
                    # Out of time mid-round: a tool started now could run past the run's hard
                    # timeout and fail the whole task (2026-12-09, a slow read_page). The round
                    # ends and the check at the next round queues the rest.
                    history.append(tool_msg(tc.id, OUT_OF_TIME))
                    continue
                ran += 1
                if await asked_to_stop(host, task):
                    return await stop(host, db, task, history, did)
                await host.mark(org, task.thread, agent.id, tool_name)
                if sent is not None:
                    # Saved before it runs: a crash mid-send must not lead to a second send.
                    task.state = [*history, tool_msg(tc.id, MAYBE_SENT)]
                    task.contacted = sorted(sent_task | {sent})
                    await db.commit()
                elif tool is not None and tool.risk != READ and not tool.replay_safe:
                    task.state = [*history, tool_msg(tc.id, MAYBE_DONE)]
                    await db.commit()
                try:
                    with capture_looks() as looked:
                        out, ok, raw = await host.execute(tool, ctx, args)
                except NeedsConnect as e:  # nothing ran, so nothing counts as sent
                    # The tool's rollback expired the task: reload it here, where awaiting is
                    # allowed, or the next `task.id` lazy-loads outside the async context.
                    await db.refresh(task)
                    parked, out = connect(tc.id, tool_name, e)
                    if out is not None:
                        history.append(tool_msg(tc.id, out))
                    continue
                pictures += looked
                if ok is not True:  # a timeout or failure rolled the session back
                    await db.refresh(task)
                if tool.risk == READ:
                    if ok and raw is not None:
                        reads[tool_name] = raw
                    else:  # a read that failed must not leave an older one to be shown
                        reads.pop(tool_name, None)
                if ok:
                    grounded = True
                if ok is not False:  # None: stopped at its timeout, it may have gone out
                    if tool.risk != READ:
                        did.append(f"{tool_name} ({target})" if target else tool_name)
                    if reach is not None:
                        # Only a send that (maybe) went out counts: a rejected one leaves
                        # the retry open, which is the whole point of retrying.
                        sent_round.add(reach)
                    if sent is not None:
                        sent_task.add(sent)
                if not ok:
                    host.audit(db, organization_id=org, agent_id=agent.id,
                               tool=tool_name, risk=tool.risk, decision="error",
                               rule="handler_failed", task_id=task.id, actor=actor)
                out, force_ask = screen(host, db, task, history, tool_name, out, actor, force_ask)
            else:
                out = f"Refused: {decision.rule}."
            history.append(tool_msg(tc.id, out))
        if parked is None and not awaiting and (look := await looks(host, pictures, model)):
            # Only when the run goes on: a parked run may resume after the pictures expired.
            history.append(look)
        task.state, task.contacted = list(history), sorted(sent_task)
        if parked is None and not awaiting:
            await db.commit()  # the round's progress survives a restart
        if (parked is not None or awaiting) and await asked_to_stop(host, task):
            return await stop(host, db, task, history, did)
        if parked is not None:
            # A question wins over a batch in the same response: the answer may change what to
            # send. Each held call still needs its tool message; the model proposes it again.
            for call in awaiting:
                history.append(tool_msg(call["tool_call_id"],
                                        "Not sent: you asked a question first. Propose this "
                                        "again once you have the answer."))
            task.state = list(history)
            return await park(host, db, task, history, parked, name, actor, channel, now)
        if awaiting:
            batch = awaiting[0] if len(awaiting) == 1 else {"kind": "approval", "batch": awaiting}
            batch.setdefault("kind", "approval")
            for call in awaiting:
                # Placeholder until the owner decides; the decision overwrites these.
                history.append(tool_msg(call["tool_call_id"], "Waiting for your approval."))
            task.state = list(history)
            return await park(host, db, task, history, batch, name, actor, channel, now)

    if await asked_to_stop(host, task):
        return await stop(host, db, task, history, did)
    wrap_up = {"role": "user", "content": WRAP_UP}
    resp = await client.chat.completions.create(model=model, extra_body=host.extra_body(model),
                                                messages=[system, *with_clock(history, note), wrap_up])
    spend(host, task, usage, resp, model)
    text = resp.choices[0].message.content or ""
    return await _finish(host, db, task, history, host.clean_text(text) or host.OUT_OF_STEPS,
                         actor, shown)
