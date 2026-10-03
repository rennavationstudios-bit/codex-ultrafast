"""Install the public skill without overwriting an existing installation."""
import argparse
from pathlib import Path
import shutil
import sys


def main():
    if sys.version_info < (3, 11):
        raise SystemExit('Python 3.11 or newer is required')
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dest', type=Path, default=Path.home() / '.agents/skills/ultrafast', help='Exact skill installation directory')
    parser.add_argument('--dry-run', action='store_true')
    args = parser.parse_args()
    source = Path(__file__).resolve().parent / 'skills/ultrafast'
    destination = args.dest.expanduser().absolute()
    if destination.exists():
        raise SystemExit('Refusing to overwrite an existing ultrafast skill: ' + str(destination))
    if source.resolve() == destination or source.resolve() in destination.parents:
        raise SystemExit('Destination cannot be inside the source skill')
    print(('Would install to ' if args.dry_run else 'Installing to ') + str(destination))
    if args.dry_run:
        return
    destination.parent.mkdir(parents=True, exist_ok=True)
    # mkdir is exclusive: a racing installer cannot overwrite an existing skill.
    destination.mkdir()
    try:
        for item in source.rglob('*'):
            relative = item.relative_to(source)
            if '__pycache__' in relative.parts or item.suffix in ('.pyc', '.pyo'):
                continue
            target = destination / relative
            if item.is_dir(): target.mkdir(exist_ok=True)
            elif item.is_file(): shutil.copyfile(item, target)
    except Exception:
        print('Installation incomplete; inspect the new destination before retrying.', file=sys.stderr)
        raise
    print('Installed. Create your own local virtual environment and follow README.md. No network or API calls were made.')


if __name__ == '__main__':
    main()
