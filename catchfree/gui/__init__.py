"""The unprivileged desktop front-end.

This is the only part of catchfree permitted third-party dependencies, and
bridge.py deliberately is not one of them: it is stdlib-only so the whole GUI
logic can be unit-tested without a webview.
"""
