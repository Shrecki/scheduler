"""Read a JSON file describing an acquisition in progress (what is already done and what is left)
and turn it into the inputs of the leftover schedule.

Every field except "modality" is optional; a missing field keeps the program's default. The
per-session minimum/maximum fields, when given, replace the defaults entirely (e.g.
"min_repetitions_per_session": {} means no minimum at all); "task_progress" changes only the
tasks it names. Example, with all the fields:

    {
      "modality": "MEG",
      "planned_sessions": 6,
      "remaining_sessions": 3,
      "session_max_duration_min": 105,
      "min_repetitions_per_session": {"MEG-eye-movements": 1},
      "max_repetitions_per_session": {"Rush Hour -all": 2, "Baba Is Auto -all": 2},
      "task_progress": {
        "Rush Hour -all":      {"target_total_runs": 12, "slot_duration_in_minutes": 10, "runs_done": 4},
        "AI GameStore -game1": {"elapsed_minutes": 20},
        "MEG-ARC":             {"runs_done": 1, "elapsed_minutes": 7.3}
      }
    }

- modality: "meg", "mri" or "fmri" (any case). Picks the MEG or MRI task lists to work on.
- planned_sessions: sessions in the whole study.
- remaining_sessions: sessions still to schedule. They are numbered after the ones already
  done: with 6 planned and 3 remaining, the new sessions are 4, 5 and 6.
- session_max_duration_min: session length in minutes, calibrations included.
- min_repetitions_per_session / max_repetitions_per_session: per task, the minimum / maximum
  number of blocks in every remaining session.
- task_progress: per task, any of these (a task not listed keeps its repetitions from
  task_specs and the length estimated from the task itself):
    target_total_runs         runs wanted over the whole study, done ones included
    slot_duration_in_minutes  length of each run's timeslot (for a game: how long it is played).
                              Used to plan, and written into the session files.
    runs_done                 runs already done
    elapsed_minutes           minutes already done
  Given both, runs_done x slot duration must match elapsed_minutes within 1 minute (or 2%).
  With runs_done, the runs left are target - runs_done. With elapsed_minutes only, the time
  still needed (target x slot - elapsed minutes) is turned into runs and rounded up, so the plan
  never comes out short. The run numbers of the new sessions continue after the runs done
  (estimated from elapsed_minutes, rounded up, when runs_done isn't given).

Task names ignore case and extra spaces, but a task that has levels/options must be named with
its level/option ("AI GameStore -game1", "MEG-retinotopy -(defaults)"). Any problem is reported
as a SpecError, which the command-line program prints as a plain error message.
"""
import difflib
import json
import math
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from .rules import SpecError, resolve_tasks, _norm, _base

MODALITIES = {"meg": "MEG", "mri": "MRI", "fmri": "MRI"}
FIELDS = ["modality", "planned_sessions", "remaining_sessions", "session_max_duration_min",
          "min_repetitions_per_session", "max_repetitions_per_session", "task_progress"]
TASK_FIELDS = ["target_total_runs", "slot_duration_in_minutes", "runs_done", "elapsed_minutes"]
CALIB_LABELS = {"MEG": "EyeTrack Calibration (MEG)", "MRI": "EyeTrack Calibration (MRI)"}
ROUNDING_SLACK = 0.01   # up to 1% of a block is treated as rounding in the minutes, not a block
MATCH_MIN, MATCH_SHARE = 1.0, 0.02   # runs_done x slot vs elapsed_minutes: within 1 min or 2%


def _is_num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _is_count(v):
    return isinstance(v, int) and not isinstance(v, bool) and v >= 0


def read_spec(path):
    """Load and check the JSON file. Returns the spec dict, with "modality" set to "MEG" or "MRI"."""
    path = Path(path)
    try:
        text = path.read_text()
    except OSError as e:
        raise SpecError(f"Can't read the spec file '{path}': {e.strerror}.")
    try:
        spec = json.loads(text)
    except json.JSONDecodeError as e:
        raise SpecError(f"'{path}' is not valid JSON: {e.msg} (line {e.lineno}, column {e.colno}).")
    if not isinstance(spec, dict):
        raise SpecError(f"'{path}' should contain one JSON object {{...}} with the fields: "
                        f"{', '.join(FIELDS)}.")
    problems = []
    unknown = [f for f in spec if f not in FIELDS]
    for f in unknown:
        close = difflib.get_close_matches(f, FIELDS, n=1)
        problems.append(f"Unknown field '{f}'." + (f" Did you mean '{close[0]}'?" if close else ""))
    mod = spec.get("modality")
    if mod is None:
        problems.append('The "modality" field is missing; add "modality": "MEG" (or "MRI") at the top.')
    elif str(mod).strip().casefold() not in MODALITIES:
        problems.append(f'"modality" is {mod!r}; it must be "meg", "mri" or "fmri".')
    else:
        spec["modality"] = MODALITIES[str(mod).strip().casefold()]
    if problems:
        raise SpecError(f"In '{path}':\n  - " + "\n  - ".join(problems)
                        + (f"\n  Allowed fields: {', '.join(FIELDS)}." if unknown else ""))
    spec["_path"] = str(path)
    return spec


@dataclass
class LeftoverPlan:
    """What is left to schedule, after applying the spec to the program's defaults."""
    modality: str
    planned_sessions: int
    remaining_sessions: int
    first_session: int                         # number of the first session to schedule
    session_budget: int                        # seconds, calibrations included
    requested: dict                            # runs wanted over the whole study, per task
    acquired_s: dict                           # seconds already done, per task (given or derived)
    repetitions: dict                          # runs left to schedule
    min_per_session: dict
    max_per_session: list
    notes: list = field(default_factory=list)
    durations: dict = field(default_factory=dict)        # slot per task, seconds (spec or estimated)
    set_targets: set = field(default_factory=set)        # tasks whose target_total_runs is from the spec
    set_slots: set = field(default_factory=set)          # tasks whose slot is from the spec
    done: dict = field(default_factory=dict)             # runs done per task (given or estimated)
    done_estimated: set = field(default_factory=set)     # tasks whose runs done are estimated


def apply_progress_file(progress_file, durations, repetitions, n_sessions, session_budget,
               min_per_session=None, max_per_session=None):
    """Apply a spec from read_spec to the defaults. durations/repetitions are per task key."""
    where = f"'{progress_file.get('_path', 'the spec')}'"
    keys = list(repetitions)
    problems = []

    planned = progress_file.get("planned_sessions", n_sessions)
    remaining = progress_file.get("remaining_sessions", planned)
    if not isinstance(planned, int) or isinstance(planned, bool) or planned < 1:
        problems.append(f'"planned_sessions" must be a whole number, 1 or more (got {planned!r}).')
    if not isinstance(remaining, int) or isinstance(remaining, bool) or remaining < 1:
        problems.append(f'"remaining_sessions" must be a whole number, 1 or more (got {remaining!r}).')
    elif isinstance(planned, int) and remaining > planned:
        problems.append(f'"remaining_sessions" ({remaining}) is more than "planned_sessions" ({planned}).')
    budget = session_budget
    if "session_max_duration_min" in progress_file:
        v = progress_file["session_max_duration_min"]
        if not _is_num(v) or v <= 0:
            problems.append(f'"session_max_duration_min" must be a number of minutes above 0 (got {v!r}).')
        else:
            budget = round(v * 60)
    for f in ("min_repetitions_per_session", "max_repetitions_per_session", "task_progress"):
        if f in progress_file and not isinstance(progress_file[f], dict):
            problems.append(f'"{f}" must be an object like {{"Task name": ..., ...}}.')
    if problems:
        raise SpecError(f"In {where}:\n  - " + "\n  - ".join(problems))

    mins = (resolve_tasks(progress_file["min_repetitions_per_session"], keys,
                          f'"min_repetitions_per_session" of {where}')
            if "min_repetitions_per_session" in progress_file else dict(min_per_session or {}))
    maxs = (resolve_tasks(progress_file["max_repetitions_per_session"], keys,
                          f'"max_repetitions_per_session" of {where}')
            if "max_repetitions_per_session" in progress_file else dict(max_per_session or {}))
    calib = {_norm(CALIB_LABELS[progress_file["modality"]]), "calibration", "cal"}
    given = progress_file.get("task_progress", {})
    ignored = [name for name in given if _norm(name) in calib]
    entries = resolve_tasks({n: e for n, e in given.items() if n not in ignored}, keys,
                            f'"task_progress" of {where}')
    for what, d in (("min_repetitions_per_session", mins), ("max_repetitions_per_session", maxs)):
        bad = [f"{k}: {v!r}" for k, v in d.items() if not _is_count(v)]
        if bad:
            problems.append(f'In "{what}", values must be whole numbers, 0 or more: {", ".join(bad)}.')
    clash = [f"{k} (minimum {mins[k]}, maximum {maxs[k]})" for k in mins if k in maxs and mins[k] > maxs[k]]
    if clash:
        problems.append(f"These tasks have a per-session minimum above their maximum: {', '.join(clash)}.")
    rules = {"target_total_runs": (_is_count, "a whole number, 0 or more"),
             "runs_done": (_is_count, "a whole number, 0 or more"),
             "slot_duration_in_minutes": (lambda v: _is_num(v) and v > 0, "a number of minutes above 0"),
             "elapsed_minutes": (lambda v: _is_num(v) and v >= 0, "a number of minutes, 0 or more")}
    for k, e in entries.items():
        if not isinstance(e, dict):
            problems.append(f'In "task_progress", "{k}" must be an object like {{"runs_done": 2, "elapsed_minutes": 20}}.')
            continue
        for sub, v in e.items():
            if sub not in TASK_FIELDS:
                close = difflib.get_close_matches(sub, TASK_FIELDS, n=1)
                problems.append(f'In "task_progress", "{k}" has an unknown setting "{sub}".'
                                + (f' Did you mean "{close[0]}"?' if close else
                                   f' The settings are: {", ".join(TASK_FIELDS)}.'))
            elif not rules[sub][0](v):
                problems.append(f'In "task_progress", "{k}": "{sub}" must be {rules[sub][1]} (got {v!r}).')
    if problems:
        raise SpecError(f"In {where}:\n  - " + "\n  - ".join(problems))

    dur, want = dict(durations), dict(repetitions)
    for k, e in entries.items():
        if "slot_duration_in_minutes" in e:
            dur[k] = round(e["slot_duration_in_minutes"] * 60)
        if "target_total_runs" in e:
            want[k] = e["target_total_runs"]
    for k, e in entries.items():                   # runs_done and elapsed_minutes must agree
        if "runs_done" in e and "elapsed_minutes" in e:
            expected = e["runs_done"] * dur[k] / 60
            if abs(expected - e["elapsed_minutes"]) > max(MATCH_MIN, MATCH_SHARE * expected):
                problems.append(f'"{k}": {e["runs_done"]} runs done x {dur[k] / 60:g} min = {expected:g} min, '
                                f'but "elapsed_minutes" is {e["elapsed_minutes"]:g}. They must match (within '
                                f'1 minute or 2%): fix one of them, or give only one.')
    if problems:
        raise SpecError(f"In {where}:\n  - " + "\n  - ".join(problems))

    left, done, done_est, elapsed, notes = {}, {}, set(), {}, []
    if ignored:
        notes.append(f'"task_progress": {", ".join(repr(x) for x in ignored)} ignored; calibrations are '
                     f'planned automatically and keep run "next".')
    for k in keys:
        e = entries.get(k, {})
        if "runs_done" in e:
            done[k] = e["runs_done"]
            elapsed[k] = e.get("elapsed_minutes", done[k] * dur[k] / 60) * 60
            left[k] = max(0, want[k] - done[k])
            over = done[k] > want[k]
        elif "elapsed_minutes" in e:
            elapsed[k] = e["elapsed_minutes"] * 60
            left[k] = max(0, math.ceil((want[k] * dur[k] - elapsed[k]) / dur[k] - ROUNDING_SLACK))
            done[k] = max(0, math.ceil(elapsed[k] / dur[k] - ROUNDING_SLACK))   # for run numbers
            done_est.add(k)
            over = elapsed[k] > (want[k] + ROUNDING_SLACK) * dur[k]
        else:
            left[k], over = want[k], False
        if over:
            notes.append(f"{k}: more done than the {want[k]} runs wanted; nothing left to schedule.")
    for k, m in mins.items():                  # never underplan: every session gets its minimum
        if left[k] < m * remaining:
            notes.append(f"{k}: raised from {left[k]} to {m * remaining} runs so each of the "
                         f"{remaining} remaining sessions gets its minimum of {m}.")
            left[k] = m * remaining
    for k, m in maxs.items():
        if left[k] > m * remaining:
            notes.append(f"{k}: {left[k]} runs left, but at most {m} per session x {remaining} "
                         f"sessions = {m * remaining}; {left[k] - m * remaining} will stay unscheduled.")
    return LeftoverPlan(progress_file["modality"], planned, remaining, planned - remaining + 1, budget,
                        want, elapsed, left, mins, sorted(maxs.items()), notes, dur,
                        {k for k, e in entries.items() if "target_total_runs" in e},
                        {k for k, e in entries.items() if "slot_duration_in_minutes" in e},
                        done, done_est)


def runs_already_done(plan, durations=None, calib_per_session=None, is_mri=False, exempt_from_fmap=()):
    """Runs presented before the sessions to schedule, per task without level/option (the
    'already' of rules.number_runs): the tasks' runs_done, or estimated from their
    elapsed_minutes (rounded up, so a run number is never reused); fieldmaps (MRI) as one per
    run of a task that has one. Calibrations aren't counted: they keep run "next".
    (durations and calib_per_session are no longer used.) Returns (counts, estimated tasks)."""
    counts, estimated = Counter(), set()
    for k, n in plan.done.items():
        counts[_base(k)] += n
        if k in plan.done_estimated and n:
            estimated.add(_base(k))
    if is_mri:
        fm = {k: n for k, n in plan.done.items() if k not in set(exempt_from_fmap)}
        counts["fmap"] = sum(fm.values())
        if any(k in plan.done_estimated and n for k, n in fm.items()):
            estimated.add("fmap")
    return {t: v for t, v in counts.items() if v}, estimated


def print_runs_done(done, estimated, calib_label):
    """Print where the run numbers of the new sessions start."""
    if not done:
        print("Run numbers start at 1 for every task.")
        return
    shown = lambda t: calib_label if t == "CAL" else t
    print("Run numbers continue after: " + ", ".join(
        f"{shown(t)} {v}{' (estimated)' if t in estimated else ''}" for t, v in sorted(done.items())))


def _min(seconds):
    return f"{seconds / 60:.1f} min"


def print_plan(plan, durations=None, source=""):
    """Print what was wanted, done and left, per task (* = set in the spec)."""
    last = plan.first_session + plan.remaining_sessions - 1
    print("===============")
    print(f"ACQUISITION IN PROGRESS{f' ({source})' if source else ''} - {plan.modality}")
    print("===============")
    print(f"Sessions done: {plan.first_session - 1} of {plan.planned_sessions} | scheduling sessions "
          f"{plan.first_session}-{last} | {plan.session_budget / 60:g} min per session")
    rows = [k for k in plan.requested if plan.requested[k] or k in plan.acquired_s]
    w = max((len(k) for k in rows), default=10) + 2
    print(f"| {'task':<{w}}{'target runs':>12}{'slot (min)':>12}{'done':>22}{'left':>6}")
    for k in rows:
        target = f"{plan.requested[k]}{'*' if k in plan.set_targets else ' '}"
        slot = f"{plan.durations[k] / 60:.2f}{'*' if k in plan.set_slots else ' '}"
        if k not in plan.acquired_s:
            did = "-"
        elif k in plan.done_estimated:
            did = f"{round(plan.acquired_s[k] / 60, 2):g} min"
        else:
            did = f"{plan.done[k]} run{'s' if plan.done[k] != 1 else ''} / {round(plan.acquired_s[k] / 60, 2):g} min"
        print(f"| {k:<{w}}{target:>12}{slot:>12}{did:>22}{plan.repetitions[k]:>6}")
    total = sum(plan.repetitions[k] * plan.durations[k] for k in plan.repetitions)
    print(f"| Left to schedule: {_min(total)} of blocks over {plan.remaining_sessions} sessions"
          f"   (* = set in the spec)")
    for note in plan.notes:
        print(f"Note: {note}")