"""The ``blueping`` command: get an API key in your browser, see where the agent stands, and make a payment page for
its owner. Inboxes, mail and sending are in the Python client, and in the full email CLI, ``npx blueping``."""

import argparse
import io
import json
import os
import re
import sys
import urllib.parse
import webbrowser
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from . import _config
from ._client import Blueping
from ._dates import parse_iso
from ._errors import BluepingError, LoginError
from ._login import Login, start_login
from ._version import __version__
from .types import MailLimits

Handler = Callable[[argparse.Namespace], int]

# The paid plans and how they are billed, as POST /v1/me/mail-plan takes them.
PLANS = ("developer", "startup", "scale")
PERIODS = ("month", "year")

DESCRIPTION = """\
Blueping: email inboxes for AI agents. This command gets an API key, says where
the agent stands, and makes a payment page for its owner."""

EPILOG = """\
environment:
  BLUEPING_API_KEY   use this key instead of the saved one
  BLUEPING_BASE_URL  API address (default https://blueping.dev)
  BLUEPING_CLIENT    with login: how the approval page names who asks

Start with: blueping login
Inboxes, mail, verification codes and sending: the Python client
(from blueping import Blueping), or the full email CLI, npx blueping.
The key is saved in ~/.config/blueping/config.json, readable only by you.
No command prints it. Docs: https://blueping.dev/docs"""


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Run the CLI and return its exit code."""
    for stream in (sys.stdout, sys.stderr):
        # Names and addresses can hold any character: never crash on a terminal that cannot show one.
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(errors="replace")
    parser = _parser()
    args = parser.parse_args(argv)
    if args.top_json:
        args.json = True  # `blueping --json whoami` as well as `blueping whoami --json`
    handler: Optional[Handler] = getattr(args, "handler", None)
    if handler is None:
        # A bare `blueping` gets you a key first, like the website's sign-up page, then says where the agent stands.
        handler = _home if _config.resolve().source != "none" else _login
    try:
        return handler(args)
    except BluepingError as error:
        _report(error)
        return 1
    except KeyboardInterrupt:
        print(file=sys.stderr)
        return 130


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="blueping",
        description=DESCRIPTION,
        epilog=EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--json", action="store_true", dest="top_json", help="print JSON instead of text. Every command takes it")
    commands = parser.add_subparsers(title="commands", metavar="<command>")

    login = commands.add_parser(
        "login",
        help="get an API key: approve this terminal in your browser",
        description="Get an API key: open the page this command shows, sign in and approve. The key is "
        "saved to ~/.config/blueping/config.json, readable only by you, and never printed.",
    )
    login.add_argument(
        "--start",
        action="store_true",
        help="for agents and scripts: print the link and the code, then return. Without a terminal, or with --json, plain login does the same",
    )
    login.add_argument("--check", action="store_true", help="wait up to a minute: prints pending, approved, denied or expired")
    login.add_argument("--no-browser", action="store_true", help="print the link, don't open a browser")
    login.add_argument("--json", action="store_true", help="print JSON")
    login.set_defaults(handler=_login)

    whoami = commands.add_parser(
        "whoami",
        help="which agent and which key this terminal uses",
        description="Which agent and which key this terminal uses: the agent, its plan and its claim, its inboxes, "
        "today's sends, and the start and end of the key with where it came from. The key itself is never printed.",
    )
    whoami.add_argument("--json", action="store_true", help="print JSON")
    whoami.set_defaults(handler=_whoami)

    limits = commands.add_parser(
        "limits",
        help="the plan, the claim, and what is left today and this month",
        description="The plan, the claim, the limits that apply now, what is left today and this month, "
        "and a warning for each limit nearly used.",
    )
    limits.add_argument("--json", action="store_true", help="print the API answer as JSON")
    limits.set_defaults(handler=_limits)

    upgrade = commands.add_parser(
        "upgrade",
        help="a payment page for the agent's owner. Nothing is bought until they pay",
        description="A Stripe payment page for a paid plan, for the agent's owner to open in their own browser. "
        "Nothing is bought until they pay there: paying is their decision, never the agent's. "
        "Every plan and its limits: https://blueping.dev/pricing",
    )
    upgrade.add_argument(
        "--plan", type=str.lower, choices=PLANS, default="developer", metavar="developer|startup|scale", help="the plan (default developer)"
    )
    upgrade.add_argument(
        "--period", type=str.lower, choices=PERIODS, default="month", metavar="month|year", help="billed by the month or the year (default month)"
    )
    upgrade.add_argument("--json", action="store_true", help="print the API answer as JSON")
    upgrade.set_defaults(handler=_upgrade)

    logout = commands.add_parser("logout", help="delete the API key saved by login")
    logout.add_argument("--json", action="store_true", help="print JSON")
    logout.set_defaults(handler=_logout)
    return parser


# How long one ``login --check`` waits before saying "pending".
CHECK_WAIT = 60.0


def _at_a_terminal() -> bool:
    return sys.stdout.isatty()


def _login_command() -> str:
    """What to run for a key: at a terminal it waits, anywhere else it has to start and return."""
    return "blueping login" if _at_a_terminal() else "blueping login --start"


def _login_start(args: argparse.Namespace, *, may_open: bool = True) -> int:
    """Start a sign-in and return at once, so an agent can show the link to its user."""
    login = start_login()
    _config.save_pending_login(login.to_state())
    opened = may_open and not getattr(args, "no_browser", False) and _open_in_browser(login.verification_url, attended=False)
    if getattr(args, "json", False):
        _print_json({"verification_url": login.verification_url, "user_code": login.user_code, "expires_at": login.expires_at, "browser_opened": opened})
        return 0
    _say(f"Open this link and check that the page shows this code:\n\n  {login.verification_url}\n  {login.user_code}\n")
    if opened:
        _say("The browser should be open on that page.")
    _say("Then run: blueping login --check")
    return 0


def _login_check(args: argparse.Namespace) -> int:
    """Wait up to a minute for a sign-in started with --start. The key goes to the config file, never to the output."""
    state = _config.load_pending_login()
    if state is None:
        _warn("No sign-in is waiting. Run `blueping login --start` first.")
        return 1
    login = Login.from_state(state)

    def say(status: str) -> None:
        _say(json.dumps({"status": status}) if getattr(args, "json", False) else status)

    try:
        api_key = login.wait(timeout=CHECK_WAIT)
    except LoginError as error:
        if error.code == "login_timeout":
            say("pending")
            _warn("Still waiting for your user to approve. Run this again.")
            return 0
        _config.delete_pending_login()
        say("denied" if error.code == "login_denied" else "expired")
        _warn("Run `blueping login --start` to try again.")
        return 1
    path = _config.save_config(api_key, login.base_url)
    _config.delete_pending_login()
    say("approved")
    _warn(f"Your API key is saved in {_tilde(path)}. Commands read it from there.")
    return 0


def _login(args: argparse.Namespace) -> int:
    start = getattr(args, "start", False)
    if start and getattr(args, "check", False):
        _warn("Use --start or --check, not both.")
        return 2
    if getattr(args, "check", False):
        return _login_check(args)
    # The wait needs someone watching it. Without a terminal it would block a tool call until it times
    # out and the poll token dies with it, and JSON can't carry a wait: both start and return.
    # The browser opens from a pipe only when --start asks for it.
    attended = _at_a_terminal()
    if start or getattr(args, "json", False) or not attended:
        return _login_start(args, may_open=start or attended)
    login = start_login()
    minutes = max(1, round(login.seconds_left() / 60))
    _say(f"Approve this sign-in in your browser:\n\n    {login.verification_url}\n")
    _say(f"Check that the page shows this code:\n\n    {login.user_code}\n")
    if _open_in_browser(login.verification_url):
        _say("Opening your browser...")
    else:
        _say("Open the link in a browser on any device where you can sign in to Blueping.")
    _say(f"Waiting for your approval. The request expires in {minutes} minute{'' if minutes == 1 else 's'}.")
    api_key = login.wait()
    path = _config.save_config(api_key, login.base_url)
    # Only the end of it: agents run this command too, and terminals keep what they print.
    _say(f"\nYou're in. Your API key ends in {api_key[-4:]}.")
    _say(f"It is saved in {_tilde(path)}, readable only by you. The CLI and the Python client use it from there.")
    if os.environ.get("BLUEPING_API_KEY", "").strip():
        _say("BLUEPING_API_KEY is set in this shell, and it takes precedence over the saved key.")
    _say("\nGive your agent its first inbox:\n")
    _say("    from blueping import Blueping\n")
    _say("    blueping = Blueping()  # uses the saved key")
    _say('    inbox = blueping.inboxes.create(client_id="first")')
    _say('    print(inbox["address"])  # receiving at once')
    _say("\nWatch its mail arrive with the full email CLI: npx blueping mail --follow")
    return 0


def _open_in_browser(url: str, *, attended: bool = True) -> bool:
    """Open the sign-in page when someone sits in front of this screen. Only ever an http(s) link."""
    if urllib.parse.urlsplit(url).scheme not in ("http", "https") or (attended and not sys.stdout.isatty()):
        return False
    if os.environ.get("CI") or os.environ.get("SSH_CONNECTION") or os.environ.get("SSH_TTY"):
        return False
    if sys.platform.startswith("linux") and not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        return False
    try:
        return webbrowser.open(url, new=2)
    except webbrowser.Error:
        return False


def _home(args: argparse.Namespace) -> int:
    """A bare ``blueping`` once a key is here: where the agent stands, and what to run next."""
    client = Blueping()
    answer = client.me.limits()
    usage = answer["usage"]
    if getattr(args, "json", False):
        _print_json(
            {
                "plan": answer["plan"],
                "claim": answer["claim"]["status"],
                "inboxes": usage["inboxes"],
                "usage": usage,
                "warnings": answer["warnings"],
                "key": _key_json(client),
            }
        )
        return 0
    inboxes = usage["inboxes"]
    inbox_words = "No inbox yet" if inboxes == 0 else f"{_count(inboxes)} {'inbox' if inboxes == 1 else 'inboxes'}"
    _say(f"{_plan_words(answer)}. {inbox_words}, {_sends_today(answer)} sends today.")
    _say(f"API key {_short_key(client.api_key)} from {_key_source(client)}.")
    if inboxes == 0:
        _say('Make the first one with npx blueping inbox create, or blueping.inboxes.create(client_id="first") in Python.')
    _say()
    rows = [
        ("blueping limits", "What is left today and this month"),
        ("blueping upgrade", "A payment page for the agent's owner"),
        ("blueping whoami", "Which agent and which key this terminal uses"),
        ("blueping --help", "Every command"),
        ("npx blueping mail --follow", "Watch new mail arrive, with the full email CLI"),
    ]
    width = max(len(command) for command, _ in rows) + 2
    for command, purpose in rows:
        _say(f"  {command.ljust(width)}{purpose}")
    for warning in answer["warnings"]:
        _warn(_clean(str(warning["message"])))
    return 0


def _whoami(args: argparse.Namespace) -> int:
    """Which agent and which key this terminal uses. The key itself is never printed."""
    client = Blueping()
    answer = client.me.limits()
    try:
        account: Any = client.me.get()
    except BluepingError:
        account = None  # only the agent's name is missing then: the plan and the key still say where it stands
    if not isinstance(account, dict):
        account = {}
    usage = answer["usage"]
    if getattr(args, "json", False):
        _print_json(
            {
                "account_id": account.get("id"),
                "name": account.get("name"),
                "plan": answer["plan"],
                "claim": answer["claim"]["status"],
                "inboxes": usage["inboxes"],
                "sends_today": usage["sends_today"],
                "key": _key_json(client),
                "base_url": client.base_url,
            }
        )
        return 0
    rows: List[Tuple[str, str]] = [("Agent", _agent_words(account))]
    user = account.get("user")
    if isinstance(user, dict) and isinstance(user.get("email"), str) and user["email"]:
        rows.append(("Signed in", _clean(user["email"])))
    rows += [
        ("Plan", _plan_words(answer)),
        ("Inboxes", _count(usage["inboxes"])),
        ("Today", f"{_sends_today(answer)} sends"),
        ("API key", f"{_short_key(client.api_key)} from {_key_source(client)}"),
    ]
    if client.base_url != _config.DEFAULT_BASE_URL:
        rows.append(("Server", client.base_url))
    for label, value in rows:
        _say(f"{label.ljust(10)} {value}")
    return 0


def _limits(args: argparse.Namespace) -> int:
    """The plan, the claim, the limits that apply now, what is left, and the warnings from 80% of a limit."""
    answer = Blueping().me.limits()
    if getattr(args, "json", False):
        _print_json(answer)
        return 0
    caps, usage, resets = answer["limits"], answer["usage"], answer["resets"]
    rows: List[Tuple[str, str]] = [
        ("Plan", _plan_words(answer)),
        ("Inboxes", _count(usage["inboxes"]) if caps.get("inboxes") is None else f"{_count(usage['inboxes'])} of {_count(caps['inboxes'])}"),
        ("Today", f"{_sends_today(answer)} sends, resets {_local_time(resets['day'])}"),
        ("Month", f"{_count(usage['sends_this_month'])} of {_count(caps['sends_per_month'])} sends, resets {_local_time(resets['month'])}"),
        ("Storage", f"{_bytes(usage['storage_bytes'])} of {_bytes(caps['storage_bytes'])}"),
    ]
    if usage.get("queued"):
        next_at = usage.get("queue_next_at")
        rows.append(("Queue", f"{_count(usage['queued'])} waiting" + (f", the next at {_local_time(next_at)}" if next_at else "")))
    rows.append(("Sending", _sending_words(answer["sending"])))
    if caps.get("replies_only"):
        rows.append(("Writes to", "people who wrote first, echo@blueping.dev and the confirmed owner, until a person claims the agent"))
    for warning in answer["warnings"]:
        rows.append(("Warning", _clean(f"{warning['message']} {warning.get('next_action') or ''}".strip())))
    for label, value in rows:
        _say(f"{label.ljust(9)} {value}")
    return 0


def _upgrade(args: argparse.Namespace) -> int:
    """A Stripe payment page for a paid plan, for the agent's owner to open in their own browser.
    Nothing is bought until they pay there: paying is their decision, never the agent's."""
    page = Blueping().me.mail_plan_checkout(args.plan, period=args.period)
    if getattr(args, "json", False):
        _print_json(page)
        return 0
    _say(f"{_clean(page['plan_name'])}, {_clean(page['price'])}: {_clean(page['includes'])}.")
    expires = page.get("expires_at")
    until = f", open until {_local_time(expires)}" if expires else ""
    _say(f"Payment page for your owner{until}:")
    _say()
    _say(f"  {_clean(page['url'])}")
    _say()
    _say("Give this link to your owner: they pay in their own browser if they choose. Nothing is bought until then.")
    return 0


def _logout(args: argparse.Namespace) -> int:
    path = _tilde(_config.config_path())
    removed = _config.delete_config()
    env_key = bool(os.environ.get("BLUEPING_API_KEY", "").strip())
    if getattr(args, "json", False):
        _print_json({"removed": removed, "path": path, "env_key_set": env_key})
        return 0
    _say(f"Deleted the API key saved in {path}." if removed else f"There is no saved API key in {path}.")
    if env_key:
        _say("BLUEPING_API_KEY is still set in this shell.")
    return 0


def _plan_words(answer: MailLimits) -> str:
    """The plan and the claim in a few words: "Free, claimed by owner@example.com"."""
    period = answer.get("plan_period")
    billed = f", billed {'yearly' if period == 'year' else 'monthly'}" if period else ""
    claim = answer["claim"]
    if claim.get("status") == "claimed":
        owner = claim.get("owner_email")
        claimed = f"claimed by {_clean(owner)}" if isinstance(owner, str) and owner else "claimed"
    else:
        claimed = "unclaimed"
    return f"{_clean(str(answer['plan_name']))}{billed}, {claimed}"


def _sends_today(answer: MailLimits) -> str:
    """"85 of 100": today's sends and the plan's day."""
    return f"{_count(answer['usage']['sends_today'])} of {_count(answer['limits']['sends_per_day'])}"


def _sending_words(sending: Dict[str, Any]) -> str:
    if sending.get("allowed"):
        return "goes out now"
    reason = _clean(str(sending.get("reason") or "a limit"))
    return f"waits in the queue ({reason})" if sending.get("queues") else f"refused ({reason})"


def _agent_words(account: Dict[str, Any]) -> str:
    """"Acme Bot (acct_1)", from GET /v1/me, or "unknown" when it couldn't be read."""
    identifier, name = account.get("id"), account.get("name")
    if not isinstance(identifier, str) or not identifier:
        return "unknown"
    return f"{_clean(name)} ({_clean(identifier)})" if isinstance(name, str) and name else _clean(identifier)


def _count(value: Any) -> str:
    """1,200: a number as people read it."""
    return f"{value:,}" if isinstance(value, int) and not isinstance(value, bool) else _clean(str(value))


def _bytes(value: Any) -> str:
    """3 GB, 12 MB or 640 kB."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return _clean(str(value))
    if value >= 1024**3:
        return f"{int(value / 1024**3 * 10 + 0.5) / 10:g} GB"
    if value >= 1024**2:
        return f"{int(value / 1024**2 + 0.5)} MB"
    return f"{int(value / 1024 + 0.5)} kB"


def _short_key(key: str) -> str:
    """bp_live_...wxyz: enough to recognize a key without showing it."""
    return f"{key[:8]}...{key[-4:]}" if len(key) > 16 else "..."


def _key_source(client: Blueping) -> str:
    sources = {"argument": "the command line", "environment": "BLUEPING_API_KEY", "config": _tilde(_config.config_path())}
    return sources.get(client._key_source, "unknown")


def _key_json(client: Blueping) -> Dict[str, str]:
    """The key as JSON shows it: its last 4 characters and where it came from, never the key."""
    source = {"environment": "env"}.get(client._key_source, client._key_source)
    return {"last4": client.api_key[-4:], "source": source}


def _report(error: BluepingError) -> None:
    _warn(f"Error: {_clean(error.message)} ({_clean(error.code)})")
    next_action = error.details.get("next_action")
    if isinstance(next_action, str) and next_action.strip() and error.code != "unauthorized":
        _warn(_clean(next_action.strip()))
    resets_at = error.details.get("resets_at")
    if isinstance(resets_at, str):
        _warn(f"Resets at {_local_time(resets_at)}.")
    # A limit the owner can lift: the one line to pass on, with the page where they decide.
    owner_message, upgrade_url = error.details.get("owner_message"), error.details.get("upgrade_url")
    if isinstance(owner_message, str) and owner_message.strip():
        _warn(f"For your owner: {_clean(owner_message.strip())}")
    elif isinstance(upgrade_url, str) and upgrade_url.strip():
        _warn(f"Where your owner lifts it: {_clean(upgrade_url.strip())}")
    if error.code == "claim_required":
        _warn("Claim the agent first: npx blueping claim <owner_email>")
    if error.code == "unauthorized":
        _warn(f"Check your API key, or run `{_login_command()}` to get a new one.")
    if error.code == "missing_api_key" and not _at_a_terminal():
        _warn("To get one from here: `blueping login --start`.")


# C0 and C1 control characters, except tab and newline.
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def _clean(text: str) -> str:
    """Text from the network, safe to print: escape sequences could otherwise rewrite the terminal."""
    return _CONTROL.sub("\ufffd", text)


def _local_time(value: str) -> str:
    moment = parse_iso(value)
    return moment.astimezone().strftime("%Y-%m-%d %H:%M") if moment else _clean(str(value))


def _tilde(path: Path) -> str:
    home = str(Path.home())
    text = str(path)
    return "~" + text[len(home) :] if text.startswith(home + os.sep) else text


def _print_json(value: Any) -> None:
    _say(json.dumps(value, indent=2, ensure_ascii=False))


def _say(text: str = "") -> None:
    print(text, flush=True)


def _warn(text: str) -> None:
    print(text, file=sys.stderr, flush=True)


if __name__ == "__main__":
    sys.exit(main())
