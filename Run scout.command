#!/bin/bash
# Double-click to look for new flats: reads Mubawab's first pages, analyses what is new,
# updates the shortlist and publishes it to the deal desk website. Takes a few minutes.
cd "$(dirname "$0")" || exit 1
python3 app/scout.py
echo
echo "Done. You can close this window."
