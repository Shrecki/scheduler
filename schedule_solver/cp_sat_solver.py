"""Plan the MEG or MRI sessions.

    python -m schedule_solver.cp_sat_solver                       # whole study, defaults below
    python -m schedule_solver.cp_sat_solver --spec progress.json --out-dir /some/dir --name sub-01

--spec      JSON file with what is already done and what is left (see progress.py). It also sets
            the modality and can override the session count, session length, the per-session
            minimum/maximum repetitions, and per task the target runs and slot length.
--out-dir   where to write the session files (default: the template folder of the modality).
--name      subject name used in the session files (default: sub-template).
"""
import argparse
import inspect
import sys
from pathlib import Path

from .utils import get_task_durations_and_budgets, compute_and_print_time_shares, print_schedule, schedule_to_tasks, print_task_sequence
from .rules import schedule, number_runs, SpecError
from .progress import read_spec, apply_progress_file, print_plan, runs_already_done, print_runs_done, CALIB_LABELS
from .task_specs import meg_task_n_repetitions, meg_task_priorities, games_allowed_durations, retained_levels, task_options_meg, tasks_meg_dict
from .task_specs import mri_task_n_repetitions, mri_task_priorities, games_allowed_durations, retained_levels, task_options_mri, tasks_mri_dict
from adapters.fmri_gym import SessionScripts
from model import task_definitions as td
from model.session import Session
from .utils import print_task_sequence, export_task_sequence

SESSION_BUDGET = 105*60       # 105 minutes per session (1h45)
N_SESSIONS = 6                # the number of planned sessions to reach our objective
CALIBRATION_TIME = 2*60       # We allow up to two minutes for a given calibration before giving up and proceeding
CALIBRATION_SPACING = 20*60   # We space our calibrations every 20 minutes
N_CALIB = 5                   # calibrations per session at most, the opening one included
TYPE = "MEG"                  # modality
WRITEOUT = True
WRITE_PATH = "/home/guibertf/DBP/DBP_Welcome/DBP_sessionTemplate/{TYPE}/"

MODALITY = {
    "MEG": dict(repetitions=meg_task_n_repetitions, priorities=meg_task_priorities,
                options=task_options_meg, task_dict=tasks_meg_dict,
                min_per_session={'MEG-eye-movements': 1}, max_per_session=[], is_mri=False),
    "MRI": dict(repetitions=mri_task_n_repetitions, priorities=mri_task_priorities,
                options=task_options_mri, task_dict=tasks_mri_dict,
                min_per_session={}, max_per_session=[], is_mri=True),
}


def parse_args(argv=None):
    p = argparse.ArgumentParser(prog="python -m schedule_solver.cp_sat_solver",
                                description="Plan the MEG or MRI sessions.")
    p.add_argument("--progress-file", type=Path, help="JSON file with what is already acquired and what is left")
    p.add_argument("--out-dir", type=Path, help="folder for the session files")
    p.add_argument("--name", default="sub-template", help="subject name in the session files")
    p.add_argument("--modality", default="MRI", choices=["meg", "MEG", "fmri","FMRI", "fMRI", "MRI", "mri"], help="modality to use, can be MEG or MRI/fMRI (case insensitive)")
    return p.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    progress_file = read_spec(args.progress_file) if args.progress_file else None
    modality_arg = args.modality
    if modality_arg.lower() in  ["mri", "fmri"]:
        TYPE = "MRI"
    elif modality_arg.lower() == "meg":
        TYPE = "MEG"
    
    kind = progress_file["modality"] if progress_file else TYPE
    m = MODALITY[kind]
    session_budget, n_sessions = SESSION_BUDGET, N_SESSIONS
    repetitions, min_per_session, max_per_session = m["repetitions"], m["min_per_session"], m["max_per_session"]
    first_session, planned = 1, N_SESSIONS
    runs_before = {}              # runs presented before these sessions, per task (none: start at 1)
    run_durations = {}            # slot lengths set in the spec, seconds per task

    target_budget, durations, types = get_task_durations_and_budgets(
        retained_levels, m["options"], m["priorities"], repetitions, games_allowed_durations, m["task_dict"])
    if progress_file:
        plan = apply_progress_file(progress_file, durations, repetitions, n_sessions, session_budget,
                          min_per_session, max_per_session)
        print_plan(plan, durations, source=str(args.spec))
        durations = plan.durations                     # slot lengths: the spec's, else the tasks' own
        run_durations = {k: durations[k] for k in plan.set_slots}
        session_budget, n_sessions = plan.session_budget, plan.remaining_sessions
        repetitions, min_per_session, max_per_session = plan.repetitions, plan.min_per_session, plan.max_per_session
        first_session, planned = plan.first_session, plan.planned_sessions
        target_budget = {k: durations[k] * repetitions[k] for k in repetitions}   # what's left
        runs_before, estimated = runs_already_done(
            plan, durations, min(session_budget // CALIBRATION_SPACING, N_CALIB), m["is_mri"], exempt_from_fmap=[])
        print_runs_done(runs_before, estimated, CALIB_LABELS[kind])

    compute_and_print_time_shares(session_budget, n_sessions, CALIBRATION_TIME, target_budget, repetitions, types)
    # Schedule according to all specs the sessions
    sessions, remaining = schedule(durations, repetitions, m["priorities"], types, n_sessions=n_sessions,
                                   time_budget_per_session=session_budget, n_calib_per_session=N_CALIB,
                                   calib_time_spacing=CALIBRATION_SPACING,
                                   mandatory_min_repetitions_per_session=min_per_session,
                                   max_per_session=max_per_session, is_mri=m["is_mri"], exempt_from_fmap=[])
    if first_session > 1:
        print(f"\n(The sessions below are sessions {first_session} to "
              f"{first_session + len(sessions) - 1} of {planned}: 'Session 1' is session {first_session}.)")
    print_schedule(sessions, durations)
    # Run number of every item: times its task was presented so far, across sessions, from 1
    # (after the runs already done). runs[s][i] goes with sessions[s][0][i].
    runs = number_runs(sessions, runs_before)

    extra = {}
    extra["run_count"] = runs
    if run_durations:
        extra["run_durations"] = run_durations
    if kind == "MEG":
        task_sequence = schedule_to_tasks(sessions, m["task_dict"], "EyeTrack Calibration (MEG)", games_allowed_durations, **extra)
    else:
        task_sequence = schedule_to_tasks(sessions, m["task_dict"], "EyeTrack Calibration (MRI)", games_allowed_durations, **extra)
    out_dir = args.out_dir or Path(WRITE_PATH.format(TYPE=kind))
    print(out_dir)
    if WRITEOUT:
        out_dir.mkdir(parents=True, exist_ok=True)
        extra = {}
        if first_session > 1:
            if "first_session" in inspect.signature(export_task_sequence).parameters:
                extra["first_session"] = first_session
            else:
                print(f"Warning: export_task_sequence() has no first_session option yet, so the "
                        f"files are numbered from session 1 instead of {first_session}.")
        export_task_sequence(task_sequence, str(out_dir) + "/", args.name, **extra)


if __name__ == "__main__":
    try:
        main()
    except SpecError as e:
        print(f"\nERROR: {e}\n\nNothing was scheduled or written. Fix the above and run again.",
              file=sys.stderr)
        sys.exit(1)