"""Copy notices provided by the installed Python distributions into the ZIP."""
from importlib.metadata import distributions
from pathlib import Path
from shutil import copyfile
import sys

NOTICE_NAMES = ("license", "licence", "copying", "notice", "copyright", "authors")


def main(destination):
    destination.mkdir(parents=True, exist_ok=True)
    manifest = []
    for dist in sorted(distributions(), key=lambda entry: entry.metadata["Name"].lower()):
        name = dist.metadata["Name"]
        manifest.append(f"{name}=={dist.version}")
        for entry in dist.files or ():
            if not entry.parts or any(part in (".", "..") for part in entry.parts):
                continue
            if not (entry.name.lower().startswith(NOTICE_NAMES)
                    or any(part.lower() == "licenses" for part in entry.parts[:-1])):
                continue
            source = dist.locate_file(entry)
            if not source.is_file():
                continue
            target = destination / name / Path(*entry.parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            copyfile(source, target)

    (destination / "distribution-versions.txt").write_text(
        "\n".join(manifest) + "\n", encoding="utf-8"
    )


if __name__ == "__main__":
    main(Path(sys.argv[1]))
