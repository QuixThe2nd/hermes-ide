"""Unit tests for the venv-holder argv classifier (#90778, #91869)."""

import pytest

from hermes_cli.process_identity import _hermes_holder_subcommand


class TestHolderSubcommand:
    @pytest.mark.parametrize(
        ("cmdline", "expected"),
        [
            (r"C:\x\venv\Scripts\python.exe -m hermes_cli.main serve --host 127.0.0.1", "serve"),
            (r"C:\x\venv\Scripts\python.exe -m hermes_cli.main dashboard", "dashboard"),
            (r"python.exe -m hermes_cli.main gateway run", "gateway"),
            # profile selector skipped; its VALUE must not become the subcommand
            (r"python -m hermes_cli.main --profile serve gateway run", "gateway"),
            (r"python -m hermes_cli.main -p work serve", "serve"),
            # 90778: flags containing subcommand words are not subcommands
            (r"python -m hermes_cli.main chat --preserve-cache", "chat"),
            # 91869 review: EVERY top-level value flag must be skipped —
            # a flag VALUE equal to a subcommand must not become the label
            (r"python -m hermes_cli.main --reasoning high serve", "serve"),
            (r"python -m hermes_cli.main -m dashboard serve", "serve"),
            (r"python -m hermes_cli.main -t browser,files gateway run", "gateway"),
            (r"python -m hermes_cli.main --model=dashboard serve", "serve"),
            # A one-shot prompt or session name is free text, and the CLI itself joins the words after
            # -c/-r into one name: this resumes the chat "mysession serve", it starts no server.
            (r"python -m hermes_cli.main -c mysession serve", None),
            (r"hermes -c Fix dashboard layout", None),
            (r"hermes --resume=Fix dashboard layout", None),
            (r"mesmer -z hermes serve", None),
            (r"hermes --profile p --oneshot mesmer dashboard", None),
            (r"/usr/local/bin/hermes serve", "serve"),
            # the entry module run by its path
            (r"/usr/bin/python3 /opt/x/hermes_cli/main.py serve", "serve"),
            (r"python hermes_cli/main.py --profile p dashboard", "dashboard"),
            # ps splits a path containing spaces
            (r"/home/a b/venv/bin/hermes serve", "serve"),
            (r"/home/a b/venv/bin/python /home/a b/venv/bin/hermes serve", "serve"),
            # a wrapper is not the backend: the command it starts has its own process
            (r"/bin/sh -c cd /opt/x && exec hermes serve --port 9119", None),
            (r"sudo -u bob python -m hermes_cli.main dashboard", None),
            # another program whose text names the command
            (r"vim notes about hermes serve", None),
            (r"/usr/bin/vim notes about hermes serve", None),
            (r"node /usr/bin/claude -p why does mesmer serve fail", None),
            (r"python /usr/bin/aider --message hermes serve crashes", None),
            (r"python -m aider --message python -m hermes_cli.main serve", None),
            # a program read from stdin or given with -c: the words after it are its arguments
            (r"python3 - hermes serve", None),
            (r"/usr/bin/python3 -u - mesmer dashboard", None),
            (r"python -c  hermes serve", None),
            # no hermes entry at all
            (r"python -c import time; time.sleep(3)", None),
            # entry but no subcommand
            (r"python -m hermes_cli.main", None),
        ],
    )
    def test_parses_subcommand(self, cmdline, expected):
        assert _hermes_holder_subcommand(cmdline) == expected

