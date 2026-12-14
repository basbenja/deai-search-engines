"""Run one or more experiments sequentially.

Each experiment is a TOML file in `experiments/` whose values are deep-merged
over the base `config.toml` (see `src.load_config.load_settings`). Every
experiment gets its own compose project, data directories and results folder,
and the engine is fully started and stopped per experiment (fixed host ports
make parallel runs on one machine impossible).

Usage (from the repository root):

    uv run python -m src.orchestrate.run_experiments            # all pending experiments in experiments/
    uv run python -m src.orchestrate.run_experiments es_1node   # only this one
    uv run python -m src.orchestrate.run_experiments --force    # re-run even if results exist
    uv run python -m src.orchestrate.run_experiments --dry-run  # show what would run, without running

Experiments that already have a results folder (results/<experiment_name>/)
are skipped by default; --force disables that. An experiment that fails to
load (e.g. experiment_name does not match the file name) or to run is skipped
with a warning and reported at the end; the rest of the queue still runs.
"""

import argparse
import json
import logging
import sys
from pathlib import Path

from dotenv import load_dotenv

from src.load_config import load_settings
from src.orchestrate.orchestrator import run_experiment

logger = logging.getLogger(__name__)


def available_experiments(experiments_dir: Path) -> list[str]:
    """Names (without .toml) of all experiment files in `experiments_dir`."""
    if not experiments_dir.is_dir():
        return []
    return sorted(p.stem for p in experiments_dir.glob("*.toml"))


def is_done(experiment_file: Path, results_dir: Path) -> bool:
    """True if this experiment already has a results folder.

    load_settings() guarantees experiment_name == file stem, so the stem is
    the results folder name.
    """
    return (results_dir / experiment_file.stem).is_dir()


def select_experiments(
    names: list[str],
    force: bool,
    experiments_dir: Path,
    results_dir: Path,
) -> tuple[list[str], list[str]]:
    """Resolve which experiments to run.

    Returns (pending, already_done). No names given: every experiment file in
    `experiments_dir` (the common case — drop a file in the queue and run).
    Unless `force`, experiments that already have a results folder are
    skipped (returned as already_done).
    """
    selected = list(names) if names else available_experiments(experiments_dir)

    missing = [n for n in selected if not (experiments_dir / f"{n}.toml").exists()]
    if missing:
        raise FileNotFoundError(
            f"Experiment file(s) not found in {experiments_dir}: {', '.join(missing)}"
        )

    if force:
        for n in selected:
            exp_dir = results_dir / n
            if exp_dir.is_dir():
                latest = sorted(exp_dir.iterdir())[-1].name
                logger.info(
                    f"'{n}' already has results in {exp_dir}/{latest} — "
                    f"re-running anyway (--force); the previous results are kept "
                    f"and a new timestamped folder is added"
                )
        return selected, []

    pending: list[str] = []
    done: list[str] = []
    for n in selected:
        if (results_dir / n).is_dir():
            done.append(n)
            latest = sorted((results_dir / n).iterdir())[-1].name
            logger.info(
                f"'{n}' already has results in {results_dir / n}/{latest} "
                f"(use --force to re-run)"
            )
        else:
            pending.append(n)
    logger.info(f"Pending experiments: {pending or 'none'}")

    return pending, done


def print_queue_status(experiments_dir: Path, results_dir: Path) -> None:
    """Show every available experiment, whether it is done and where its results are."""
    names = available_experiments(experiments_dir)
    if not names:
        logger.info(f"No experiment files in {experiments_dir}/ — add one to run it.")
        return
    print("\nExperiment queue (list of experiments in the experiments/ directory):")
    for n in names:
        exp_dir = results_dir / n
        if exp_dir.is_dir():
            latest = sorted(exp_dir.iterdir())[-1].name
            print(f"  {n:<24} done    results: {exp_dir}/{latest}/summary.json")
        else:
            print(f"  {n:<24} pending")
    print(f"Results root: {results_dir.resolve()}/")


def print_comparison(results_dir: Path, experiment_names: list[str]) -> None:
    """Print a small table with the summary of each executed experiment."""
    rows = []
    for name in experiment_names:
        exp_dir = results_dir / name
        if not exp_dir.is_dir():
            continue
        latest = sorted(exp_dir.iterdir())[-1]
        summary_file = latest / "summary.json"
        if summary_file.exists():
            rows.append((name, json.loads(summary_file.read_text())))

    if not rows:
        return
    keys = ["engine", "ndcg@10", "p@10", "recall@10", "mrr", "client_ms_mean", "client_ms_p99"]
    header = f"{'experiment':<24}" + "".join(f"{k:>18}" for k in keys)
    print("\n" + header)
    print("-" * len(header))
    for name, summary in rows:
        print(f"{name:<24}" + "".join(f"{str(summary.get(k, '')):>18}" for k in keys))


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("experiments", nargs="*", help="Experiment names (files in experiments/, without .toml). Default: all pending ones")
    parser.add_argument("--force", action="store_true", help="Re-run experiments even if they already have results")
    parser.add_argument("--dry-run", action="store_true", help="Only show which experiments would run (and which are skipped), without running anything")
    parser.add_argument("--experiments-dir", default="experiments", help="Directory with experiment TOML files")
    parser.add_argument("--results-dir", default="results", help="Directory where results are saved")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    load_dotenv(override=True)

    experiments_dir = Path(args.experiments_dir)
    results_dir = Path(args.results_dir)
    selected, already_done = select_experiments(
        args.experiments, args.force, experiments_dir, results_dir
    )

    if args.dry_run:
        print("\nWould run (pending):")
        for n in selected:
            print(f"  - {n}")
        if not selected:
            print("  (none)")
        print("\nWould skip (already have results):")
        for n in already_done:
            exp_dir = results_dir / n
            latest = sorted(exp_dir.iterdir())[-1].name if exp_dir.is_dir() else "?"
            print(f"  - {n}  ({exp_dir}/{latest})")
        if not already_done:
            print("  (none)")
        return

    if not selected:
        logger.info("Nothing to run.")
        print_queue_status(experiments_dir, results_dir)
        return

    executed: list[str] = []
    skipped: list[tuple[str, str]] = []
    for name in selected:
        try:
            config = load_settings(name, experiments_dir=experiments_dir)
        except ValueError as e:
            logger.warning(f"Skipping '{name}': {e}")
            skipped.append((name, str(e)))
            continue
        logger.info(f"=== Running experiment '{config.experiment.experiment_name}' ===")
        try:
            run_experiment(config)
        except Exception as e:
            logger.error(f"Experiment '{name}' failed: {e}")
            skipped.append((name, f"run failed: {e}"))
            continue
        executed.append(config.experiment.experiment_name)

    print_comparison(results_dir, executed)
    print_skipped(skipped)
    print_already_done(results_dir, already_done)


def print_already_done(results_dir: Path, already_done: list[str]) -> None:
    """Remind at the end which experiments were skipped because they already ran."""
    if not already_done:
        return
    print("\nAlready executed before (skipped, use --force to re-run):")
    for name in already_done:
        exp_dir = results_dir / name
        latest = sorted(exp_dir.iterdir())[-1].name if exp_dir.is_dir() else None
        where = f"{latest}/summary.json" if latest else "?"
        print(f"  - {name:<24} results: {exp_dir}/{where}")


def print_skipped(skipped: list[tuple[str, str]]) -> None:
    """Report experiments that were not run, with a hint on how to fix them."""
    if not skipped:
        return
    print("\nNot executed:")
    for name, reason in skipped:
        print(f"  - {name}: {reason}")
        if "experiment_name" in reason:
            print(f"      Fix: rename the file to match experiment_name, or remove/fix "
                  f"the experiment_name field in {name}.toml (the file name is the source of truth).")


if __name__ == "__main__":
    main(sys.argv[1:])
