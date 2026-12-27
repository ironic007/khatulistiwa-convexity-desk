#!/usr/bin/env python3
"""Sandbox entrypoint: hand the bind receipt to the grader, nothing else.

The live bot (bot.py) runs on the entrant's own machine against
api.predicted.gg; this file only copies PREDICTED.json into /output so the
house can read the signed window snapshot for the bound agent.
"""
import os
import pathlib
import shutil


def locate_bind_file():
    candidates = [pathlib.Path("/bot/PREDICTED.json"),
                  pathlib.Path(__file__).resolve().parent / "PREDICTED.json",
                  pathlib.Path.cwd() / "PREDICTED.json"]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise FileNotFoundError("PREDICTED.json not found beside the entrypoint")


def main():
    source = locate_bind_file()
    output_dir = pathlib.Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output"))
    output_dir.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, output_dir / "PREDICTED.json")
    print(f"copied {source.name} ({source.stat().st_size} bytes) to {output_dir}")


if __name__ == "__main__":
    main()
