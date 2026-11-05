"""`python -m tenderlens ...` runs the CLI without the generated `tenderlens.exe` launcher.

Some Windows machines block that launcher with an Application Control policy
("An Application Control policy has blocked this file"); the interpreter itself is allowed.
"""

from tenderlens.cli import app

if __name__ == "__main__":
    app(prog_name="tenderlens")
