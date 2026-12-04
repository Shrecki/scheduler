"""Read a JSON file describing an acquisition in progress (what is already acquired and what is
left) and turn it into the inputs of the leftover schedule.

Every field except "modality" is optional; a missing field keeps the program's default. A field
that is given replaces the default entirely (e.g. "min_repetitions_per_session": {} means no
minimum at all). Example, with all the fields:

    {
      "modality": "MEG",
      "planned_sessions": 6,
      "remaining_sessions": 3,
      "session_max_duration_min": 105,
      "min_repetitions_per_session": {"MEG-eye-movements": 1},
      "max_repetitions_per_session": {"Rush Hour -all": 2, "Baba Is Auto -all": 2},
      "acquired_minutes": {"AI GameStore -game1": 30, "Rush Hour -all": 45},
      "runs_done": {"MEG-ARC": 2}
    }

- modality: "meg", "mri" or "fmri" (any case). Picks the MEG or MRI task lists to work on.
- planned_sessions: sessions in the whole study.
- remaining_sessions: sessions still to schedule. They are numbered after the ones already
  done: with 6 planned and 3 remaining, the new sessions are 4, 5 and 6.
- session_max_duration_min: session length in minutes, calibrations included.
- min_repetitions_per_session / max_repetitions_per_session: per task, the minimum / maximum
  number of blocks in every remaining session.
- acquired_minutes: per task, the minutes already recorded. For each task, the time still needed
  is (requested repetitions x block length - acquired minutes), turned back into repetitions and
  rounded up, so the plan never comes out short.
- runs_done: per task, how many runs were already presented, so the run numbers of the new
  sessions continue after them. Counted per task without level/option ("AI GameStore" covers
  all its levels; a full name like "AI GameStore -game1" is added to its task's count).
  "fmap" is accepted too. A task left out is estimated: blocks from acquired_minutes (rounded up,
  so no run number is reused), fieldmaps (MRI) as one per finished block that has one.
  Calibrations always keep run "next" (they count up on their own), so they don't go here; a
  calibration entry is ignored, with a note.

Task names ignore case and extra spaces, but a task that has levels/options must be named with
its level/option ("AI GameStore -game1", "MEG-retinotopy -(defaults)"). Any problem is reported
as a SpecError, which the command-line program prints as a plain error message.
"""
import difflib
import json
import math
from dataclasses import dataclass, field
from pathlib import Path

from collections import Counter

from .rules import SpecError, resolve_tasks, _norm, _base

MODALITIES = {"meg": "MEG", "mri": "MRI", "fmri": "MRI"}
FIELDS = ["modality", "planned_sessions", "remaining_sessions", "session_max_duration_min",
          "min_repetitions_per_session", "max_repetitions_per_session", "acquired_minutes",
          "runs_done"]
CALIB_LABELS = {"MEG": "EyeTrack Calibration (MEG)", "MRI": "EyeTrack Calibration (MRI)"}
ROUNDING_SLACK = 0.01   # up to 1% of a block is treated as rounding in the minutes, not a block


def _is_num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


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
    requested: dict                            # repetitions asked for the whole study
    acquired_s: dict                           # seconds already recorded, per task
    repetitions: dict                          # repetitions left to schedule
    min_per_session: dict
    max_per_session: list
    notes: list = field(default_factory=list)
    runs_done: dict = field(default_factory=dict)  # given in the spec, per task without level/option


def apply_spec(spec, durations, repetitions, n_sessions, session_budget,
               min_per_session=None, max_per_session=None):
    """Apply a spec from read_spec to the defaults. durations/repetitions are per task key."""
    where = f"'{spec.get('_path', 'the spec')}'"
    keys = list(repetitions)
    problems = []

    planned = spec.get("planned_sessions", n_sessions)
    remaining = spec.get("remaining_sessions", planned)
    if not isinstance(planned, int) or isinstance(planned, bool) or planned < 1:
        problems.append(f'"planned_sessions" must be a whole number, 1 or more (got {planned!r}).')
    if not isinstance(remaining, int) or isinstance(remaining, bool) or remaining < 1:
        problems.append(f'"remaining_sessions" must be a whole number, 1 or more (got {remaining!r}).')
    elif isinstance(planned, int) and remaining > planned:
        problems.append(f'"remaining_sessions" ({remaining}) is more than "planned_sessions" ({planned}).')
    budget = session_budget
    if "session_max_duration_min" in spec:
        v = spec["session_max_duration_min"]
        if not _is_num(v) or v <= 0:
            problems.append(f'"session_max_duration_min" must be a number of minutes above 0 (got {v!r}).')
        else:
            budget = round(v * 60)
    for f in ("min_repetitions_per_session", "max_repetitions_per_session", "acquired_minutes",
              "runs_done"):
        if f in spec and not isinstance(spec[f], dict):
            problems.append(f'"{f}" must be an object like {{"Task name": value, ...}}.')
    if problems:
        raise SpecError(f"In {where}:\n  - " + "\n  - ".join(problems))

    mins = (resolve_tasks(spec["min_repetitions_per_session"], keys,
                          f'"min_repetitions_per_session" of {where}')
            if "min_repetitions_per_session" in spec else dict(min_per_session or {}))
    maxs = (resolve_tasks(spec["max_repetitions_per_session"], keys,
                          f'"max_repetitions_per_session" of {where}')
            if "max_repetitions_per_session" in spec else dict(max_per_session or {}))
    minutes = resolve_tasks(spec.get("acquired_minutes", {}), keys, f'"acquired_minutes" of {where}')
    for f, d, test, rule in (("min_repetitions_per_session", mins, lambda v: isinstance(v, int)
                              and not isinstance(v, bool) and v >= 0, "whole numbers, 0 or more"),
                             ("max_repetitions_per_session", maxs, lambda v: isinstance(v, int)
                              and not isinstance(v, bool) and v >= 0, "whole numbers, 0 or more"),
                             ("acquired_minutes", minutes, lambda v: _is_num(v) and v >= 0,
                              "numbers of minutes, 0 or more")):
        bad = [f"{k}: {v!r}" for k, v in d.items() if not test(v)]
        if bad:
            problems.append(f'In "{f}", values must be {rule}: {", ".join(bad)}.')
    clash = [f"{k} (minimum {mins[k]}, maximum {maxs[k]})" for k in mins if k in maxs and mins[k] > maxs[k]]
    if clash:
        problems.append(f"These tasks have a per-session minimum above their maximum: {', '.join(clash)}.")
    runs_done, ignored = _resolve_run_counts(spec.get("runs_done", {}), keys, spec["modality"], problems)
    if problems:
        raise SpecError(f"In {where}:\n  - " + "\n  - ".join(problems))

    acquired = {k: m * 60 for k, m in minutes.items()}
    left, notes = {}, []
    if ignored:
        notes.append(f'"runs_done": {", ".join(repr(x) for x in ignored)} ignored; calibrations '
                     f'always keep run "next".')
    for k in keys:
        need = repetitions[k] * durations[k] - acquired.get(k, 0)
        left[k] = max(0, math.ceil(need / durations[k] - ROUNDING_SLACK))
        if k in acquired and acquired[k] > repetitions[k] * durations[k] + ROUNDING_SLACK * durations[k]:
            notes.append(f"{k}: {_min(acquired[k])} acquired, more than the "
                         f"{_min(repetitions[k] * durations[k])} requested; nothing left to schedule.")
    for k, m in mins.items():                  # never underplan: every session gets its minimum
        if left[k] < m * remaining:
            notes.append(f"{k}: raised from {left[k]} to {m * remaining} repetitions so each of the "
                         f"{remaining} remaining sessions gets its minimum of {m}.")
            left[k] = m * remaining
    for k, m in maxs.items():
        if left[k] > m * remaining:
            notes.append(f"{k}: {left[k]} repetitions left, but at most {m} per session x {remaining} "
                         f"sessions = {m * remaining}; {left[k] - m * remaining} will stay unscheduled.")
    return LeftoverPlan(spec["modality"], planned, remaining, planned - remaining + 1, budget,
                        dict(repetitions), acquired, left, mins, sorted(maxs.items()), notes,
                        runs_done)


def _resolve_run_counts(values, keys, modality, problems):
    """runs_done names -> run counters as number_runs keeps them (task without level/option,
    'fmap'), any case. Full names with a level/option add up into their task's count.
    Calibration names are returned apart, as ignored (calibrations keep run "next")."""
    names = {_norm(_base(k)): _base(k) for k in keys}              # 'ai gamestore' -> 'AI GameStore'
    names.update({_norm(k): _base(k) for k in keys})               # full names, any level/option
    names.update({_norm(a): "CAL" for a in (CALIB_LABELS[modality], "calibration", "CAL")})
    names.update({_norm(a): "fmap" for a in ("fmap", "fieldmap")})
    shown = {_norm(x): x for x in [CALIB_LABELS[modality], "fmap"] + list(keys)
             + [_base(k) for k in keys]}                           # names as written in the specs
    out, bad, unknown, ignored = Counter(), [], [], []
    for name, v in values.items():
        target = names.get(_norm(name))
        if target == "CAL":
            ignored.append(name)
        elif target is None:
            close = difflib.get_close_matches(_norm(name), list(shown), n=2, cutoff=0.6)
            unknown.append(f"'{name}'" + (f" (did you mean {' or '.join(repr(shown[c]) for c in close)}?)"
                                         if close else ""))
        elif not isinstance(v, int) or isinstance(v, bool) or v < 0:
            bad.append(f"{name}: {v!r}")
        else:
            out[target] += v
    if unknown:
        problems.append(f'In "runs_done", these are not known tasks: {", ".join(unknown)}.')
    if bad:
        problems.append(f'In "runs_done", values must be whole numbers, 0 or more: {", ".join(bad)}.')
    return dict(out), ignored


def runs_already_done(plan, durations, calib_per_session, is_mri=False, exempt_from_fmap=()):
    """Runs presented before the sessions to schedule, per task without level/option (the
    'already' of rules.number_runs). Taken from "runs_done" where the spec gives it, otherwise
    estimated: blocks from the acquired minutes, rounded up so a run number is never reused;
    fieldmaps (MRI) as one per finished block of a task that has one. Calibrations aren't
    counted: they keep run "next" (calib_per_session is no longer used)."""
    blocks_done = {k: max(0, math.ceil(s / durations[k] - ROUNDING_SLACK))
                   for k, s in plan.acquired_s.items()}
    done = Counter()
    for k, b in blocks_done.items():
        done[_base(k)] += b
    if is_mri:
        done["fmap"] = sum(b for k, b in blocks_done.items() if k not in set(exempt_from_fmap))
    estimated = {t for t in done if t not in plan.runs_done}
    for t, v in plan.runs_done.items():                            # given counts replace estimates
        done[t] = v
    return {t: v for t, v in done.items() if v}, estimated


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


def print_plan(plan, durations, source=""):
    """Print what was acquired and what is left, per task."""
    last = plan.first_session + plan.remaining_sessions - 1
    print("===============")
    print(f"ACQUISITION IN PROGRESS{f' ({source})' if source else ''} - {plan.modality}")
    print("===============")
    print(f"Sessions done: {plan.first_session - 1} of {plan.planned_sessions} | scheduling sessions "
          f"{plan.first_session}-{last} | {plan.session_budget / 60:g} min per session")
    rows = [k for k in plan.requested if plan.requested[k] or k in plan.acquired_s]
    w = max((len(k) for k in rows), default=10) + 2
    print(f"| {'task':<{w}}{'requested':>10}{'acquired (min)':>16}{'left':>6}")
    for k in rows:
        acq = f"{plan.acquired_s[k] / 60:g}" if k in plan.acquired_s else "-"
        print(f"| {k:<{w}}{plan.requested[k]:>10}{acq:>16}{plan.repetitions[k]:>6}")
    total = sum(plan.repetitions[k] * durations[k] for k in plan.repetitions)
    print(f"| Left to schedule: {_min(total)} of blocks over {plan.remaining_sessions} sessions")
    for note in plan.notes:
        print(f"Note: {note}")