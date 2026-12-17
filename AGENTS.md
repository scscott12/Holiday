# Agent guide

## Settings and secrets

Never write MQTT credentials, hostnames, tokens or other settings into code, tests, docs or examples. They come from environment variables, read in `skeleton_project/skeleton_all_in_one_mqtt.py` with `envs("NAME", default)` (for example `MQTT_HOST`, `MQTT_USER`, `MQTT_PASS`). On the Pi they are set in the systemd override (`skeleton_project/systemd/override.conf.example`).

- Add a new setting as a new `envs(...)` call with a safe default, and document only its name.
- In tests, set variables with `unittest.mock.patch.dict(os.environ, {...})` and use obviously fake values such as `test-user`.
- Never commit `.env` or a private `prompts.json`; use `prompts.json.example` for examples.

## Tests

From `skeleton_project/`: `python3 -m unittest discover -s tests`.
