"""Test helpers of xomtra: a fake Home Assistant, onboarding of a throwaway Home
Assistant and a client without the read only allowlist.

Never part of a runtime image (ADR 107 point 4): the directory is outside the uv
workspace, pytest finds it through ``pythonpath`` and CI mounts it only into the
throwaway containers that onboard a test Home Assistant.
"""
