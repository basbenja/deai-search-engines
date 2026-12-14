"""Run one or more experiments sequentially.

Each experiment is a TOML file in `experiments/` whose values are deep-merged
over the base `config.toml` (see `src.load_config.load_settings`). The
experiment runs once per engine listed in its mandatory `[experiment] engines`,
with exactly the same settings. Every (experiment, engine) run gets its own
compose project, data directories and results folder, and the engine is fully
started and stopped per run (fixed host ports make parallel runs on one
machine impossible).

Usage (from the repository root):

    uv run python -m src.orchestrate.run_experiments            # all pending runs in experiments/
    uv run python -m src.orchestrate.run_experiments es_1node   # only this experiment (all its engines)
    uv run python -m src.orchestrate.run_experiments --force    # re-run even if results exist
    uv run python -m src.orchestrate.run_experiments --dry-run  # show what would run, without running

A run that already has results (results/<experiment_name>/<engine>/) is
skipped by default; --force disables that. So if one engine of an experiment
failed, only that engine is run again. An experiment that fails to load (e.g.
experiment_name does not match the file name, or engines is missing) or a run
that fails is skipped with a warning and reported at the end; the rest of the
queue still runs.
"""

import argparse
import json
import logging
import sys
from pathlib import Path

from dotenv import load_dotenv

from src.load_config import Settings, load_settings
from src.orchestrate.orchestrator import run_experiment

logger = logging.getLogger(__name__)

# One run = one experiment on one engine
Run = tuple[str, str]  # (experiment name, engine)


def available_experiments(experiments_dir: Path) -> list[str]:
    """Names (without .toml) of all experiment files in `experiments_dir`."""
    if not experiments_dir.is_dir():
        return []
    return sorted(p.stem for p in experiments_dir.glob("*.toml"))


def latest_result(results_dir: Path, run: Run) -> Path | None:
    """Latest timestamped results folder of a run, or None if it never completed.

    load_settings() guarantees experiment_name == file stem, so the stem is
    the results folder name.
    """
    # run[0] = experiment_name, run[1] = engine
    run_dir = results_dir / run[0] / run[1]
    if not run_dir.is_dir():
        return None
    timestamps = sorted(p for p in run_dir.iterdir() if p.is_dir())
    return timestamps[-1] if timestamps else None


def select_runs(
    names: list[str],
    force: bool,
    experiments_dir: Path,
    results_dir: Path,
) -> tuple[list[tuple[Run, Settings]], list[Run], list[tuple[str, str]]]:
    """Resolve which runs to execute.

    Returns (pending, already_done, invalid). No names given: every experiment
    file in `experiments_dir` (the common case — drop a file in the queue and
    run). Each experiment expands into one run per engine. Unless `force`,
    runs that already have results are skipped (returned as already_done).
    Experiments whose file fails to load are returned as invalid, with the reason.
    """
    selected = list(names) if names else available_experiments(experiments_dir)

    missing = [n for n in selected if not (experiments_dir / f"{n}.toml").exists()]
    if missing:
        raise FileNotFoundError(
            f"Experiment file(s) not found in {experiments_dir}: {', '.join(missing)}"
        )

    pending: list[tuple[Run, Settings]] = []
    done: list[Run] = []
    invalid: list[tuple[str, str]] = []
    for name in selected:
        try:
            config = load_settings(name, experiments_dir=experiments_dir)
        except ValueError as e:  # includes pydantic's ValidationError
            logger.warning(f"Skipping '{name}': {e}")
            invalid.append((name, str(e)))
            continue

        for engine in config.experiment.engines:
            run = (name, engine)
            latest = latest_result(results_dir, run)
            if latest is None:
                pending.append((run, config))
            elif force:
                logger.info(
                    f"'{name}' [{engine}] already has results in {latest} — "
                    "re-running anyway (--force); the previous results are kept "
                    "and a new timestamped folder is added"
                )
                pending.append((run, config))
            else:
                logger.info(
                    f"'{name}' [{engine}] already has results in {latest} "
                    "(use --force to re-run)"
                )
                done.append(run)

    logger.info(f"Pending runs: {[f'{n} [{e}]' for (n, e), _ in pending] or 'none'}")
    return pending, done, invalid


def print_queue_status(experiments_dir: Path, results_dir: Path) -> None:
    """Show every available experiment and engine, whether it is done and where its results are."""
    names = available_experiments(experiments_dir)
    if not names:
        logger.info(f"No experiment files in {experiments_dir}/ — add one to run it.")
        return
    print("\nExperiment queue (list of experiments in the experiments/ directory):")
    for name in names:
        try:
            engines = load_settings(name, experiments_dir=experiments_dir).experiment.engines
        except ValueError:
            print(f"  {name:<24} {'':<16} invalid (see the error when running it)")
            continue
        for engine in engines:
            latest = latest_result(results_dir, (name, engine))
            if latest is not None:
                print(f"  {name:<24} {engine:<16} done    results: {latest}/summary.json")
            else:
                print(f"  {name:<24} {engine:<16} pending")
    print(f"Results root: {results_dir.resolve()}/")


def print_comparison(results_dir: Path, runs: list[Run]) -> None:
    """Print a small table with the summary of each executed run."""
    rows = []
    for run in runs:
        latest = latest_result(results_dir, run)
        if latest is None:
            continue
        summary_file = latest / "summary.json"
        if summary_file.exists():
            rows.append((run, json.loads(summary_file.read_text())))

    if not rows:
        return
    keys = ["ndcg@10", "p@10", "recall@10", "mrr", "client_ms_mean", "client_ms_p99"]
    header = f"{'experiment':<24}{'engine':<16}" + "".join(f"{k:>18}" for k in keys)
    print("\n" + header)
    print("-" * len(header))
    for (name, engine), summary in rows:
        print(f"{name:<24}{engine:<16}" + "".join(f"{str(summary.get(k, '')):>18}" for k in keys))


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("experiments", nargs="*", help="Experiment names (files in experiments/, without .toml). Default: all pending ones")
    parser.add_argument("--force", action="store_true", help="Re-run experiments even if they already have results")
    parser.add_argument("--dry-run", action="store_true", help="Only show which runs would execute (and which are skipped), without running anything")
    parser.add_argument("--experiments-dir", default="experiments", help="Directory with experiment TOML files")
    parser.add_argument("--results-dir", default="results", help="Directory where results are saved")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    load_dotenv(override=True)

    experiments_dir = Path(args.experiments_dir)
    results_dir = Path(args.results_dir)
    pending, already_done, invalid = select_runs(
        args.experiments, args.force, experiments_dir, results_dir
    )

    if args.dry_run:
        print("\nWould run (pending):")
        for (name, engine), _ in pending:
            print(f"  - {name} [{engine}]")
        if not pending:
            print("  (none)")
        print("\nWould skip (already have results):")
        for run in already_done:
            print(f"  - {run[0]} [{run[1]}]  ({latest_result(results_dir, run)})")
        if not already_done:
            print("  (none)")
        print_skipped(invalid)
        return

    if not pending:
        logger.info("Nothing to run.")
        print_queue_status(experiments_dir, results_dir)
        print_skipped(invalid)
        return

    executed: list[Run] = []
    skipped: list[tuple[str, str]] = list(invalid)
    for (name, engine), config in pending:
        logger.info(f"=== Running experiment '{name}' on {engine} ===")
        try:
            run_experiment(config, engine)
        except Exception as e:
            logger.error(f"Experiment '{name}' [{engine}] failed: {e}")
            skipped.append((f"{name} [{engine}]", f"run failed: {e}"))
            continue
        executed.append((name, engine))

    print_comparison(results_dir, executed)
    print_skipped(skipped)
    print_already_done(results_dir, already_done)


def print_already_done(results_dir: Path, already_done: list[Run]) -> None:
    """Remind at the end which runs were skipped because they already ran."""
    if not already_done:
        return
    print("\nAlready executed before (skipped, use --force to re-run):")
    for run in already_done:
        latest = latest_result(results_dir, run)
        print(f"  - {run[0]:<24} {run[1]:<16} results: {latest}/summary.json")


def print_skipped(skipped: list[tuple[str, str]]) -> None:
    """Report experiments or runs that were not executed, with a hint on how to fix them."""
    if not skipped:
        return
    print("\nNot executed:")
    for name, reason in skipped:
        print(f"  - {name}: {reason}")
        if "experiment_name" in reason:
            print(f"      Fix: rename the file to match experiment_name, or remove/fix "
                  f"the experiment_name field in {name}.toml (the file name is the source of truth).")
        if "engines is mandatory" in reason:
            print(f'      Fix: add engines = ["elasticsearch", "manticoresearch"] (or just one) '
                  f"under [experiment] in {name}.toml.")


if __name__ == "__main__":
    main(sys.argv[1:])
