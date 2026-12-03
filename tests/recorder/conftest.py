"""Suite that needs the homeassistant pytest plugin, enabled via CLI:

`.venv/bin/python -m pytest tests/recorder -p homeassistant -o addopts= -q`

It holds the recorder-backed import tests and the bill PDF tests that need
Home Assistant's real HTTP, auth, and websocket stack.
"""
