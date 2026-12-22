"""Command-line interface for telcoscope.

Run `telcoscope --help` after installing the package. Each pipeline
command runs the same code as its Makefile target (`make detect` is
`telcoscope detect`, and so on) and is configured by the same
environment variables; the exit code is the stage's own.
"""

from __future__ import annotations

import typer
from rich.console import Console

app = typer.Typer(
    name="telcoscope",
    help="3GPP KPI observability and RCA for mobile networks.",
    no_args_is_help=True,
)
console = Console()


def _exit(code: int | None) -> None:
    """End the command with a stage's exit code (None means success)."""
    raise typer.Exit(code or 0)


@app.command()
def version() -> None:
    """Print the installed version."""
    from telcoscope import __version__

    console.print(f"telcoscope v{__version__}")


@app.command()
def seed(
    days: int = typer.Option(30, "--days", "-d", help="Number of days to generate"),
    cells: int = typer.Option(100, "--cells", "-c", help="Number of cells to model"),
    seed: int = typer.Option(42, "--seed", help="Random seed"),
) -> None:
    """Generate synthetic PM/FM/CM data and load it into the database."""
    from telcoscope.synth.generator import generate_and_load

    generate_and_load(num_cells=cells, num_days=days, seed=seed)


@app.command()
def detect() -> None:
    """Run every detector (statistical, Isolation Forest) over the KPI mart."""
    from telcoscope.detect.run import main

    _exit(main())


@app.command()
def incidents() -> None:
    """Group detections into incidents, upsert them and send notifications.

    Notifier settings come from the INCIDENT_WEBHOOK_* and INCIDENT_NOTIFY_*
    environment variables.
    """
    from telcoscope.incidents.run import main

    _exit(main())


@app.command()
def rca() -> None:
    """Evaluate the RCA rules against incidents and store the top-N hypotheses.

    Configured by RCA_RULES_PATH, RCA_TOP_N, RCA_INCIDENT_SEVERITY_FILTER
    and RCA_MAX_INCIDENTS.
    """
    from telcoscope.rca.run import main

    _exit(main())


@app.command()
def narrate() -> None:
    """Write incident narratives from their top RCA hypotheses.

    Mock unless NARRATE_MODE is live or local; see also NARRATE_TOP_N,
    NARRATE_FORCE_REFRESH and NARRATE_MAX_INCIDENTS.
    """
    from telcoscope.narrate.run import main

    _exit(main())


if __name__ == "__main__":
    app()
