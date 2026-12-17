"""Write python-semantic-release's release notes for an existing tag to a file, and change nothing else.

The release job creates the GitHub Release itself (draft, upload, publish: release assets can't change once a release
is published), so semantic-release only pushes the tag (`version --no-vcs-release`). This script gets the same notes
semantic-release would have posted, through its own `changelog --post-to-release-tag` command with the two side
effects replaced: no changelog file is written and nothing is posted.

Run from the repo root, so semantic-release reads the root pyproject.toml:
    uv run --project .github/release-tools --frozen python .github/scripts/release_notes.py vX.Y.Z notes.md
"""

import sys
from pathlib import Path

from semantic_release.cli.commands import changelog
from semantic_release.cli.commands.main import main


def run(tag: str, out: Path) -> None:
    def write_notes(release_tag: str, release_notes: str, **_: object) -> None:
        out.write_text(release_notes)

    # AttributeError if a future semantic-release renames these: the release job fails rather than posting anything.
    for name in ("write_changelog_files", "post_release_notes"):
        getattr(changelog, name)
    changelog.write_changelog_files = lambda **_: None
    changelog.post_release_notes = write_notes

    out.unlink(missing_ok=True)
    try:
        main.main(args=["changelog", "--post-to-release-tag", tag], prog_name="semantic-release")
    except SystemExit as exit_:
        if exit_.code not in (0, None):
            raise
    if not out.is_file() or not out.read_text().strip():
        sys.exit(f"semantic-release produced no release notes for {tag}")


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(f"usage: {sys.argv[0]} TAG OUTPUT")
    run(sys.argv[1], Path(sys.argv[2]))
