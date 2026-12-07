"""Command-line interface. The GUI drives these same commands as a subprocess."""

from __future__ import annotations

import argparse
import logging
import sys
from datetime import datetime

from . import backups, config, history, processor
from .logutil import setup_console, setup_logging
from .paths import BACKUP_DIR
from .plex import PlexClient

logger = logging.getLogger(__name__)


def connect(cfg: config.Config) -> PlexClient:
    """Create a client and verify the server is reachable."""
    plex = PlexClient(cfg.address, cfg.token)
    try:
        logger.info(f"Successfully connected to server: {plex.server_name()}")
    except Exception as err:
        logger.error("Server connection failed. Check config.ini server settings or your network.")
        raise SystemExit(err)
    return plex


def _interactive_one(cfg, plex) -> dict | None:
    title = input("Enter movie title to search: ").strip()
    if not title:
        logger.info("No title entered.")
        return {}
    matches = plex.search_movies(title)
    if not matches:
        logger.info(f"No movies found for '{title}'.")
        return {}

    print(f"\nFound {len(matches)} match(es):")
    for i, m in enumerate(matches, start=1):
        print(f"{i}. {m.get('title', '?')} ({m.get('year', '?')}) — {m.get('library', '')}")
    selection = input("\nSelect a number (or Enter for 1): ").strip() or "1"
    try:
        idx = int(selection) - 1
        chosen = matches[idx]
        if idx < 0:
            raise IndexError
    except (ValueError, IndexError):
        print("Invalid selection.")
        return {}

    confirm = input(
        f"Process '{chosen['title']}' ({chosen.get('year', '?')}) "
        f"from {chosen.get('library', '')}? [y/N]: "
    ).strip().lower()
    if confirm != "y":
        print("Cancelled.")
        return {}
    counts = processor.process_one(cfg, plex, chosen["ratingKey"])
    logger.info("Done." if counts is not None else "Failed.")
    return counts


def _backup(cfg, plex) -> dict:
    path = backups.backup_metadata(plex)
    logger.info("Metadata backup completed.")
    return {"backup_file": path.name}


def _guarded(operation, label):
    """Wrap a bulk operation so it only runs after a complete undo snapshot was saved."""
    def run(cfg, plex):
        logger.info(f"Creating undo snapshot before {label}...")
        if backups.create_undo_snapshot(plex) is None:
            logger.error("Aborted: the undo snapshot could not be saved, so no changes were made. "
                         "Fix the error above and try again.")
            return None
        return operation(cfg, plex)
    return run


def _run_recorded(operation: str, run) -> int:
    """Connect, run one operation, write a run-history record, and return an exit code.

    `run(cfg, plex)` returns a dict of counts on success or None on failure.
    """
    trigger = history.current_trigger()
    started = datetime.now()
    status, counts, detail = "failed", None, ""
    try:
        cfg = config.load()
        plex = connect(cfg)
        counts = run(cfg, plex)
        if counts is None:
            detail = "Operation could not complete; see the log for details."
        else:
            failures = sum(v for k, v in counts.items() if k in ("failed", "invalid") and isinstance(v, int))
            status = "errors" if failures else "success"
    except SystemExit as err:
        detail = str(err.code) if err.code not in (None, 0, 1) else "Could not connect to the Plex server."
    except KeyboardInterrupt:
        status, detail = "cancelled", "Interrupted by user."
    except Exception as err:
        logger.exception(f"Unexpected error: {err}")
        detail = f"{type(err).__name__}: {err}"
    finally:
        history.record(operation, trigger, status, started, counts=counts, detail=detail)

    if status == "failed":
        logger.error(f"Operation '{operation}' failed. {detail}".strip())
        return 1
    logger.info("Script execution completed.")
    return 0


def main(argv=None) -> None:
    setup_console()
    setup_logging()

    parser = argparse.ArgumentParser(description="Manage Plex movie edition titles")
    parser.add_argument("--all", action="store_true", help="Add edition info to all movies")
    parser.add_argument("--one", action="store_true", help="Interactively search and process a single movie")
    parser.add_argument("--one-id", dest="one_id", metavar="RATINGKEY",
                        help="Process a single movie by ratingKey (non-interactive; used by GUI)")
    parser.add_argument("--reset", action="store_true", help="Reset edition info for all movies")
    parser.add_argument("--backup", action="store_true", help="Backup edition metadata")
    parser.add_argument("--restore", action="store_true", help="Restore from the latest backup")
    parser.add_argument("--restore-file", dest="restore_file", metavar="PATH",
                        help="Restore from a specific backup file")
    parser.add_argument("--list-backups", action="store_true", help="List available backup files")
    parser.add_argument("--undo", action="store_true", help="Undo the last bulk operation")
    args = parser.parse_args(argv)

    if args.list_backups:
        files = backups.list_backups()
        if not files:
            print("No backups found in", BACKUP_DIR)
        else:
            print("Available backups:")
            for path in files:
                print(" -", path)
        return

    operations = {
        "one_id": ("one", lambda cfg, plex: processor.process_one(cfg, plex, args.one_id)),
        "one": ("one", _interactive_one),
        "backup": ("backup", _backup),
        "restore_file": ("restore", lambda cfg, plex: backups.restore_metadata(plex, args.restore_file)),
        "restore": ("restore", lambda cfg, plex: backups.restore_metadata(plex)),
        "undo": ("undo", lambda cfg, plex: backups.restore_undo_snapshot(plex)),
        "all": ("all", _guarded(processor.process_all, "processing")),
        "reset": ("reset", _guarded(processor.reset_all, "reset")),
    }
    chosen = next((name for name in operations if getattr(args, name)), None)
    if chosen is None:
        parser.print_help()
        return

    operation, run = operations[chosen]
    sys.exit(_run_recorded(operation, run))


if __name__ == "__main__":
    main()
