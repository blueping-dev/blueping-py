#!/usr/bin/env bash
# Publishes the blueping package to PyPI with one command:
#
#   ./publish.sh           test, build, check, then upload to PyPI
#   ./publish.sh --test    the same, uploaded to TestPyPI to try the release first
#   ./publish.sh --yes     skip the confirmation prompt
#
# Twine asks for credentials. To skip that, set a PyPI API token first:
#   export TWINE_USERNAME=__token__ TWINE_PASSWORD=pypi-...
# Bump the version in src/blueping/_version.py before each new release.
set -euo pipefail
cd "$(dirname "$0")"

repository_url="https://upload.pypi.org/legacy/"
confirm=1
for argument in "$@"; do
  case "$argument" in
    --test) repository_url="https://test.pypi.org/legacy/" ;;
    --yes) confirm=0 ;;
    *) echo "Unknown option: $argument" >&2; exit 2 ;;
  esac
done

if [ ! -x .venv/bin/python ]; then
  python3 -m venv .venv
fi
.venv/bin/python -m pip install --quiet --disable-pip-version-check pytest build twine

version=$(.venv/bin/python -c 'import runpy; print(runpy.run_path("src/blueping/_version.py")["__version__"])')

.venv/bin/python -m pytest -q
rm -rf dist
.venv/bin/python -m build
.venv/bin/python -m twine check --strict dist/*

if [ "$confirm" = 1 ]; then
  read -r -p "Upload blueping $version to $repository_url? [y/N] " answer
  if [ "$answer" != "y" ] && [ "$answer" != "Y" ]; then
    echo "Nothing was uploaded."
    exit 1
  fi
fi
.venv/bin/python -m twine upload --repository-url "$repository_url" dist/*
echo "Published blueping $version. Install it with: pip install blueping==$version"
