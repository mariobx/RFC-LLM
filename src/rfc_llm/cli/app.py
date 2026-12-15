"""Root Typer CLI application for `rfc-llm` unifying `cpsa`, `think`, `split`, `view`, `dataset`, and `rlvr`."""

from __future__ import annotations

from typing import Dict, List, Optional

import typer
from typer.core import TyperCommand

from rfc_llm.cli.cpsa_cmd import cpsa_command
from rfc_llm.cli.dataset_cmd import dataset_app
from rfc_llm.cli.resume import LAST_RUN_SENTINEL
from rfc_llm.cli.rlvr_cmd import rlvr_app
from rfc_llm.cli.split_cmd import split_command
from rfc_llm.cli.think_cmd import think_command
from rfc_llm.cli.view_cmd import view_command

__all__ = ["app", "main"]


def _looks_like_int(token: str) -> bool:
    """Returns True when `token` parses cleanly as a base-10 integer."""
    if not token:
        return False
    if token[0] in ("+", "-"):
        return len(token) > 1 and token[1:].isdigit()
    return token.isdigit()


class OptionalValueTyperCommand(TyperCommand):
    """TyperCommand supporting optional-value flags (e.g. bare `-r` or bare `--keep-alive`)."""

    OPTIONAL_STR_OPTIONS: Dict[str, str] = {}
    OPTIONAL_INT_OPTIONS: Dict[str, str] = {}

    def parse_args(self, ctx: typer.Context, args: List[str]) -> List[str]:
        rewritten: List[str] = []
        i = 0
        n = len(args)
        while i < n:
            tok = args[i]
            if tok == "--":
                rewritten.extend(args[i:])
                break
            if tok in self.OPTIONAL_STR_OPTIONS:
                const_val = self.OPTIONAL_STR_OPTIONS[tok]
                if i + 1 < n and not args[i + 1].startswith("-"):
                    rewritten.append(tok)
                    rewritten.append(args[i + 1])
                    i += 2
                else:
                    rewritten.append(tok)
                    rewritten.append(const_val)
                    i += 1
            elif tok in self.OPTIONAL_INT_OPTIONS:
                const_val = self.OPTIONAL_INT_OPTIONS[tok]
                if i + 1 < n and _looks_like_int(args[i + 1]):
                    rewritten.append(tok)
                    rewritten.append(args[i + 1])
                    i += 2
                else:
                    rewritten.append(tok)
                    rewritten.append(const_val)
                    i += 1
            else:
                rewritten.append(tok)
                i += 1
        return super().parse_args(ctx, rewritten)


class CpsaCommand(OptionalValueTyperCommand):
    """Click/Typer command class allowing bare `-r`/`--resume` and bare `--keep-alive`."""

    OPTIONAL_STR_OPTIONS = {
        "-r": LAST_RUN_SENTINEL,
        "--resume": LAST_RUN_SENTINEL,
    }
    OPTIONAL_INT_OPTIONS = {
        "--keep-alive": "-1",
    }


class ThinkCommand(OptionalValueTyperCommand):
    """Click/Typer command class allowing bare `--keep-alive` (stay alive until Ctrl+C)."""

    OPTIONAL_INT_OPTIONS = {
        "--keep-alive": "-1",
    }


class ViewCommand(OptionalValueTyperCommand):
    """Click/Typer command class allowing bare `--keep-alive` (stay alive until Ctrl+C)."""

    OPTIONAL_INT_OPTIONS = {
        "--keep-alive": "-1",
    }


app = typer.Typer(
    name="rfc-llm",
    help=(
        "RFC-LLM: End-to-end synthesis of formally verified MITRE CPSA 4.4.9 models from IETF RFCs, "
        "Phase 3 hindsight reasoning (<think>) distillation, multi-task SFT/DPO/GRPO dataset building (`dataset`), "
        "live-compiler RLVR reward scoring (`rlvr`), standards book splitting, and interactive visualization."
    ),
    no_args_is_help=True,
    add_completion=False,
    context_settings={"help_option_names": ["-h", "--help"]},
)

app.command(
    name="cpsa",
    cls=CpsaCommand,
    context_settings={"help_option_names": ["-h", "--help"]},
)(cpsa_command)

app.command(
    name="think",
    cls=ThinkCommand,
    context_settings={"help_option_names": ["-h", "--help"]},
)(think_command)

app.command(
    name="split",
    context_settings={"help_option_names": ["-h", "--help"]},
)(split_command)

app.command(
    name="view",
    cls=ViewCommand,
    context_settings={"help_option_names": ["-h", "--help"]},
)(view_command)

app.add_typer(dataset_app, name="dataset")
app.add_typer(rlvr_app, name="rlvr")


def main(argv: Optional[List[str]] = None) -> None:
    """Entry point registered as the `rfc-llm` console script."""
    if argv is not None:
        app(args=list(argv), prog_name="rfc-llm")
    else:
        app(prog_name="rfc-llm")


if __name__ == "__main__":
    main()
