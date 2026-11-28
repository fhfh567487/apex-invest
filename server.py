"""Deprecated compatibility entry point.

The project uses app.py as the single Flask application entry point.
"""
from app import app


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=False)
