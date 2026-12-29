"""Disarm CLI-active text for control-plane rendering."""

from __future__ import annotations

CLI_BREAK = "\u200b"


def inert_cli_text(text: str) -> str:
    text = text.replace("!`", "!" + CLI_BREAK + "`")
    out: list[str] = []
    runes = list(text)
    fences = 0
    ticks = 0
    for i, r in enumerate(runes):
        if (
            r == "@"
            and (i == 0 or runes[i - 1].isspace())
            and i + 1 < len(runes)
            and not runes[i + 1].isspace()
            and runes[i + 1] != "@"
            and fences % 2 == 0
            and ticks % 2 == 0
        ):
            out.append(CLI_BREAK)
        out.append(r)
        if r == "`":
            if (
                i + 2 < len(runes)
                and runes[i + 1] == "`"
                and runes[i + 2] == "`"
                and (i == 0 or runes[i - 1] != "`")
            ):
                fences += 1
            if (i == 0 or runes[i - 1] != "`") and (i + 1 >= len(runes) or runes[i + 1] != "`"):
                ticks += 1
    return "".join(out)