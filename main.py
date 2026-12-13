#!/usr/bin/env python3
"""orangejuicer — command-line entry point.

Usage examples
--------------
# Fetch workouts and generate all visualisations
python main.py visualize

# Fetch workouts and compare against Reddit data
python main.py compare

# Show summary statistics for your account
python main.py stats

# All-in-one
python main.py all
"""

from __future__ import annotations

import argparse
import hashlib
import logging
import sys
import time
from datetime import date
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("orangejuicer")


def cmd_stats(args: argparse.Namespace) -> None:
    """Print a summary of your OTF statistics to the console."""
    from orangejuicer.auth import OTFAuth
    from orangejuicer.client import OTFClient
    from orangejuicer.comparisons import aggregate_personal

    auth = OTFAuth()
    client = OTFClient(auth)

    print("\n📊 Fetching your OrangeTheory Fitness data …\n")
    workouts = client.get_workouts(limit=args.limit)

    if not workouts:
        print("No workout data found.")
        return

    stats = aggregate_personal(workouts)
    print(f"  Total workouts      : {stats.total_workouts}")
    print(f"  Avg splat points    : {stats.avg_splat_points:.1f}")
    print(f"  Median splat points : {stats.median_splat_points:.1f}")
    print(f"  Avg calories        : {stats.avg_calories:.0f}")
    print(f"  Median calories     : {stats.median_calories:.0f}")
    if stats.avg_heart_rate:
        print(f"  Avg heart rate      : {stats.avg_heart_rate:.0f} bpm")
    print()

    # Member-level stats from the API
    member_stats = client.get_member_stats()
    if member_stats:
        print("  Member stats from API:")
        for key, val in member_stats.items():
            if val is not None:
                print(f"    {key}: {val}")
    print()


def cmd_visualize(args: argparse.Namespace) -> None:
    """Fetch workouts and generate all visualisation charts."""
    from orangejuicer.auth import OTFAuth
    from orangejuicer.client import OTFClient
    from orangejuicer.visualizations import Visualizer

    auth = OTFAuth()
    client = OTFClient(auth)
    viz = Visualizer(output_dir=args.output_dir)

    print("\n📊 Fetching your OrangeTheory Fitness data …\n")
    workouts = client.get_workouts(limit=args.limit)

    if not workouts:
        print("No workout data found.")
        return

    print(f"  Retrieved {len(workouts)} workouts. Generating charts …\n")
    saved = viz.generate_all(workouts)
    for path in saved:
        print(f"  ✅  {path}")
    print()


def cmd_compare(args: argparse.Namespace) -> None:
    """Fetch personal workouts + Reddit posts and generate comparison charts."""
    from orangejuicer.auth import OTFAuth
    from orangejuicer.client import OTFClient
    from orangejuicer.comparisons import compare_with_reddit
    from orangejuicer.reddit import RedditClient

    auth = OTFAuth()
    client = OTFClient(auth)
    reddit = RedditClient()

    print("\n📊 Fetching your OrangeTheory Fitness data …\n")
    workouts = client.get_workouts(limit=args.limit)
    print(f"  Retrieved {len(workouts)} personal workouts.")

    print("\n🔴 Fetching Reddit workout posts …\n")
    posts = reddit.fetch_workout_posts(limit=args.reddit_limit)
    print(f"  Retrieved {len(posts)} Reddit posts with stats.")

    print("\n📈 Generating comparison charts …\n")
    saved = compare_with_reddit(workouts, posts, output_dir=args.output_dir)
    for path in saved:
        print(f"  ✅  {path}")
    print()


def cmd_all(args: argparse.Namespace) -> None:
    """Run stats, visualize, and compare all at once."""
    cmd_stats(args)
    cmd_visualize(args)
    cmd_compare(args)


def cmd_strava_auth(args: argparse.Namespace) -> None:
    """Authorize this user to upload activities to Strava."""
    from orangejuicer.strava_auth import StravaAuth

    auth = StravaAuth()
    print("Open this URL and authorize orangejuicer:")
    print(auth.authorization_url())
    code = input("Paste the authorization code from the redirect URL: ").strip()
    if not code:
        raise ValueError("An authorization code is required.")
    token = auth.exchange_code(code)
    print(f"Save this in your private .env file:\nSTRAVA_REFRESH_TOKEN={token}")


def cmd_push(args: argparse.Namespace) -> None:
    """Render or upload OTF workouts to Strava."""
    from orangejuicer.client import OTFClient
    from orangejuicer.storage import Storage
    from orangejuicer.strava import RateLimitError, StravaClient, build_tcx
    from orangejuicer.strava_auth import StravaAuth

    def show_rotated_token(update):
        print(
            "Strava rotated your refresh token. Update your private .env now:\n"
            f"STRAVA_REFRESH_TOKEN={update.refresh_token}",
            flush=True,
        )

    storage = Storage(args.output_dir)
    otf = OTFClient(storage=storage)
    strava = None if args.dry_run else StravaClient(
        auth=StravaAuth(on_token_update=show_rotated_token), activity_type=args.activity_type
    )
    workouts = otf.get_workouts(limit=args.limit, start_date=args.since)
    attempted = False
    failures = False

    for workout in workouts:
        workout_id = workout.workout_id
        if not workout_id:
            print("  failed: workout has no ID")
            failures = True
            continue
        if not args.dry_run and not args.force and storage.is_pushed(workout_id):
            print(f"  {workout_id}: skipped-duplicate")
            continue
        try:
            try:
                telemetry = otf.get_telemetry(workout_id)
            except Exception as exc:
                logger.warning("Telemetry unavailable for workout %s: %s", workout_id, exc)
                telemetry = []
            if args.dry_run:
                output_dir = Path(args.output_dir)
                output_dir.mkdir(parents=True, exist_ok=True)
                name = hashlib.sha256(workout_id.encode()).hexdigest()
                path = output_dir / f"otf-{name}.tcx"
                path.write_bytes(build_tcx(workout, telemetry, activity_type=args.activity_type))
                print(f"  {workout_id}: rendered {path}")
                continue
            if attempted:
                time.sleep(1)
            attempted = True
            result = strava.upload_workout(workout, telemetry)
            storage.mark_pushed(workout_id, result.activity_id)
            status = "skipped-duplicate" if result.duplicate else "uploaded"
            print(f"  {workout_id}: {status} ({result.activity_id})")
        except RateLimitError:
            print(f"  {workout_id}: failed (Strava rate limit reached)", file=sys.stderr)
            raise
        except Exception as exc:
            print(f"  {workout_id}: failed ({exc})", file=sys.stderr)
            failures = True
    if failures:
        raise RuntimeError("One or more workouts failed.")


def _date_argument(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected YYYY-MM-DD") from exc


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="orangejuicer",
        description="Fetch, visualise, and compare OrangeTheory Fitness data.",
    )
    parser.add_argument(
        "--output-dir",
        default="output",
        metavar="DIR",
        help="Directory where charts are saved (default: output/)",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=100,
        metavar="N",
        help="Maximum number of OTF workouts to retrieve (default: 100)",
    )
    parser.add_argument(
        "--reddit-limit",
        type=int,
        default=200,
        metavar="N",
        help="Maximum number of Reddit posts to fetch (default: 200)",
    )

    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("stats", help="Print summary statistics to the console")
    subparsers.add_parser("visualize", help="Generate workout visualisation charts")
    subparsers.add_parser("compare", help="Compare personal data against Reddit community data")
    subparsers.add_parser("all", help="Run stats + visualize + compare")
    subparsers.add_parser("strava-auth", help="Authorize access to your Strava account")
    push = subparsers.add_parser("push", help="Upload workouts to Strava")
    push.add_argument(
        "--limit", type=int, default=argparse.SUPPRESS, metavar="N",
        help="Maximum number of OTF workouts to retrieve",
    )
    push.add_argument("--since", type=_date_argument, metavar="YYYY-MM-DD")
    push.add_argument(
        "--activity-type", choices=("Workout", "Run", "Elliptical"), default="Workout"
    )
    push.add_argument("--dry-run", action="store_true", help="Save TCX files without uploading")
    push.add_argument("--force", action="store_true", help="Ignore the local upload ledger")

    return parser


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()

    commands = {
        "stats": cmd_stats,
        "visualize": cmd_visualize,
        "compare": cmd_compare,
        "all": cmd_all,
        "strava-auth": cmd_strava_auth,
        "push": cmd_push,
    }

    handler = commands.get(args.command)
    if handler is None:
        parser.print_help()
        sys.exit(1)

    try:
        handler(args)
    except KeyboardInterrupt:
        print("\nInterrupted.")
        sys.exit(0)
    except Exception as exc:
        logger.error("Fatal error: %s", type(exc).__name__)
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
