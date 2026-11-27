#!/bin/sh
# Start psacc with its config in the app's config folder and the web UI behind HA ingress.
cd "$PSACC_CONFIG_DIR" || exit 1
# sync.ps1 copies the fork's source to /config/src, so a code change needs only a restart, not a rebuild.
# Without it, the copy installed in the image runs.
if [ -f "$PSACC_CONFIG_DIR/src/psa_car_controller/__main__.py" ]; then
    export PYTHONPATH="$PSACC_CONFIG_DIR/src"
    # PSACC_OPTIONS holds several flags, so it is left unquoted.
    exec python -m psa_car_controller -p "$PSACC_PORT" -l 0.0.0.0 -b "$PSACC_BASE_PATH" $PSACC_OPTIONS
fi
exec psa-car-controller -p "$PSACC_PORT" -l 0.0.0.0 -b "$PSACC_BASE_PATH" $PSACC_OPTIONS
